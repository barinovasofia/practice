import os
from flask import Flask, render_template, request, redirect, url_for, session
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import pymysql
from config import Config

app = Flask(__name__)
app.config.from_object(Config)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads")
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 МБ
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

CANDIDATE_AUTHOR_COLUMNS = ("user_id", "author_id", "created_by", "creator_id")

CATEGORY_FALLBACK_IDS = {
    "Оборудование": 1,
    "Учётные записи": 2,
    "Доступы и права": 3,
    "Прочее": 4,
}


def get_db_port():
    raw_port = os.environ.get("DB_PORT", app.config.get("DB_PORT", 3306))
    try:
        return int(raw_port)
    except (TypeError, ValueError):
        return 3306


def get_db_connection():
    return pymysql.connect(
        host=app.config["DB_HOST"],
        port=get_db_port(),
        user=app.config["DB_USER"],
        password=app.config["DB_PASSWORD"],
        database=app.config["DB_NAME"],
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
    )


def get_table_columns(cursor, table_name):
    try:
        cursor.execute(f"SHOW COLUMNS FROM `{table_name}`")
        return {row["Field"] for row in cursor.fetchall()}
    except pymysql.MySQLError:
        return set()


def get_name_column(cols):
    for candidate in ("full_name", "name", "username"):
        if candidate in cols:
            return candidate
    return None


def get_dept_name_column(cols):
    for candidate in ("name", "title", "department_name"):
        if candidate in cols:
            return candidate
    return None


def resolve_department_id(cursor, department_name, allow_none=False):
    dept_cols = get_table_columns(cursor, "departments")
    name_col = get_dept_name_column(dept_cols)

    if department_name and name_col:
        try:
            cursor.execute(
                f"SELECT id FROM departments WHERE LOWER({name_col}) = LOWER(%s) LIMIT 1",
                (department_name.strip(),),
            )
            row = cursor.fetchone()
            if row and row.get("id") is not None:
                return int(row["id"])
        except pymysql.MySQLError:
            pass

    if allow_none:
        return None

    if "id" in dept_cols:
        try:
            cursor.execute("SELECT id FROM departments ORDER BY id ASC LIMIT 1")
            row = cursor.fetchone()
            if row and row.get("id") is not None:
                return int(row["id"])
        except pymysql.MySQLError:
            pass

    return 1


def resolve_category_id(cursor, category_name):
    if category_name:
        try:
            cursor.execute(
                "SELECT id FROM categories WHERE name = %s LIMIT 1",
                (category_name,),
            )
            row = cursor.fetchone()
            if row and row.get("id") is not None:
                return int(row["id"])
        except pymysql.MySQLError:
            pass

        if category_name in CATEGORY_FALLBACK_IDS:
            return CATEGORY_FALLBACK_IDS[category_name]

    try:
        cursor.execute("SELECT id FROM categories ORDER BY id ASC LIMIT 1")
        row = cursor.fetchone()
        if row and row.get("id") is not None:
            return int(row["id"])
    except pymysql.MySQLError:
        pass

    return 1


def get_tickets_author_column(cursor):
    columns = get_table_columns(cursor, "tickets")
    for col in CANDIDATE_AUTHOR_COLUMNS:
        if col in columns:
            return col
    return None


def get_tickets_columns(cursor):
    return get_table_columns(cursor, "tickets")


def sync_user_session_from_db():
    user_id = session.get("user_id")
    if user_id is None:
        return

    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            users_cols = get_table_columns(cursor, "users")
            name_col = get_name_column(users_cols)

            select_cols = ["id"]
            if name_col:
                select_cols.append(f"`{name_col}` AS db_full_name")
            if "role" in users_cols:
                select_cols.append("`role`")
            if "department_id" in users_cols:
                select_cols.append("`department_id`")
            elif "department" in users_cols:
                select_cols.append("`department` AS db_department")

            cursor.execute(
                f"SELECT {', '.join(select_cols)} FROM `users` WHERE `id` = %s LIMIT 1",
                (user_id,),
            )
            u = cursor.fetchone()
            if not u:
                return

            if u.get("db_full_name") is not None and str(u.get("db_full_name")).strip() != "":
                session["full_name"] = str(u["db_full_name"]).strip()

            if u.get("role"):
                session["role"] = str(u["role"]).strip()

            if "department_id" in users_cols:
                dept_id = u.get("department_id")
                session["department_id"] = dept_id
                if dept_id is not None:
                    dept_cols = get_table_columns(cursor, "departments")
                    dept_name_col = get_dept_name_column(dept_cols)
                    if dept_name_col:
                        cursor.execute(
                            f"SELECT `{dept_name_col}` AS dname FROM `departments` WHERE `id` = %s LIMIT 1",
                            (dept_id,),
                        )
                        drow = cursor.fetchone()
                        if drow and drow.get("dname"):
                            session["department_name"] = str(drow["dname"]).strip()
            elif "db_department" in u and u.get("db_department"):
                session["department_name"] = str(u["db_department"]).strip()
    except pymysql.MySQLError:
        pass
    finally:
        if conn:
            conn.close()


def get_current_user_info():
    sync_user_session_from_db()
    full_name = (session.get("full_name") or "").strip() or "Пользователь"
    role = session.get("role") or "user"
    user_id = session.get("user_id")

    if role == "admin":
        department_label = "Администратор"
        role_label = "Администратор"
    else:
        department_label = (session.get("department_name") or "").strip() or "Отдел оргтехники"
        role_label = "Сотрудник"

    return {
        "full_name": full_name,
        "role": role,
        "user_id": user_id,
        "role_label": role_label,
        "department_label": department_label,
    }


def build_department_scope_condition(cursor, cols, author_col):
    sync_user_session_from_db()
    dept_id = session.get("department_id")
    dept_name = session.get("department_name")
    user_id = session.get("user_id")

    conditions = []
    params = []

    if "department_id" in cols and dept_id is not None:
        conditions.append("t.department_id = %s")
        params.append(dept_id)

    if "department" in cols and dept_name:
        conditions.append("t.department = %s")
        params.append(dept_name)

    users_cols = get_table_columns(cursor, "users")
    if author_col and "department_id" in users_cols and dept_id is not None:
        conditions.append("u.department_id = %s")
        params.append(dept_id)

    if author_col and "department" in users_cols and dept_name:
        conditions.append("u.department = %s")
        params.append(dept_name)

    if author_col and user_id is not None:
        conditions.append(f"t.{author_col} = %s")
        params.append(user_id)

    if not conditions:
        return "1 = 0", []

    return f"({' OR '.join(conditions)})", params


def can_edit_or_delete_ticket(cursor, ticket_id):
    if session.get("role") != "user":
        return False
    author_col = get_tickets_author_column(cursor)
    if not author_col:
        return False
    cursor.execute(f"SELECT `{author_col}` AS owner_id FROM `tickets` WHERE `id` = %s", (ticket_id,))
    row = cursor.fetchone()
    if not row:
        return False
    return row.get("owner_id") == session.get("user_id")


@app.route("/ping-db")
def ping_db():
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 AS ok, DATABASE() AS current_db")
            row = cursor.fetchone()
        return {
            "status": "connected",
            "host": app.config["DB_HOST"],
            "port": get_db_port(),
            "db": app.config["DB_NAME"],
            "result": row,
        }
    except pymysql.MySQLError as err:
        return {
            "status": "error",
            "host": app.config["DB_HOST"],
            "port": get_db_port(),
            "db": app.config["DB_NAME"],
            "error": str(err),
        }, 500
    finally:
        if conn:
            conn.close()


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        department_name = request.form.get("department", "").strip()
        role = request.form.get("role", "user")
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if role not in ("user", "admin"):
            role = "user"

        form_data = {
            "full_name": full_name,
            "email": email,
            "department": department_name,
            "role": role,
        }

        if not full_name or not email or not password:
            return render_template(
                "register.html",
                error="Заполните все обязательные поля",
                form_data=form_data,
            )

        if role == "user" and not department_name:
            return render_template(
                "register.html",
                error="Выберите отдел для сотрудника",
                form_data=form_data,
            )

        if password != confirm_password:
            return render_template(
                "register.html",
                error="Пароли не совпадают",
                form_data=form_data,
            )

        password_hash = generate_password_hash(password)

        conn = None
        try:
            conn = get_db_connection()
            with conn.cursor() as cursor:
                cursor.execute("SELECT id FROM users WHERE LOWER(email) = %s LIMIT 1", (email,))
                if cursor.fetchone():
                    return render_template(
                        "register.html",
                        error="Пользователь с таким email уже существует",
                        form_data=form_data,
                    )

                if role == "admin":
                    department_id = resolve_department_id(cursor, department_name, allow_none=True)
                else:
                    department_id = int(resolve_department_id(cursor, department_name, allow_none=False) or 1)

                users_cols = get_table_columns(cursor, "users")
                name_col = get_name_column(users_cols) or "full_name"

                cursor.execute(
                    f"""
                    INSERT INTO `users` (`{name_col}`, `email`, `password_hash`, `role`, `department_id`)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (full_name, email, password_hash, role, department_id),
                )
            conn.commit()
        except pymysql.MySQLError as err:
            return render_template(
                "register.html",
                error=f"Ошибка базы данных: {err}",
                form_data=form_data,
            )
        finally:
            if conn:
                conn.close()

        return redirect(url_for("login"))

    return render_template("register.html", form_data={})


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        conn = None
        try:
            conn = get_db_connection()
            with conn.cursor() as cursor:
                users_cols = get_table_columns(cursor, "users")
                name_col = get_name_column(users_cols) or "full_name"

                cursor.execute(
                    f"""
                    SELECT `id`, `{name_col}` AS full_name, `email`, `password_hash`, `role`, `department_id`
                    FROM `users`
                    WHERE LOWER(`email`) = %s
                    LIMIT 1
                    """,
                    (email,),
                )
                user = cursor.fetchone()

                department_name = None
                if user and user.get("department_id") is not None:
                    try:
                        dept_cols = get_table_columns(cursor, "departments")
                        dept_name_col = get_dept_name_column(dept_cols) or "name"
                        cursor.execute(
                            f"SELECT `{dept_name_col}` AS name FROM `departments` WHERE `id` = %s LIMIT 1",
                            (user["department_id"],),
                        )
                        dep_row = cursor.fetchone()
                        if dep_row:
                            department_name = dep_row["name"]
                    except pymysql.MySQLError:
                        department_name = None
        except pymysql.MySQLError as err:
            return render_template("login.html", error=f"Ошибка базы данных: {err}")
        finally:
            if conn:
                conn.close()

        if not user or not check_password_hash(user["password_hash"], password):
            return render_template("login.html", error="Неверный email или пароль")

        session["user_id"] = user["id"]
        session["full_name"] = user["full_name"]
        session["role"] = user["role"]
        session["department_id"] = user["department_id"]
        session["department_name"] = department_name

        return redirect(url_for("index"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/", methods=["GET"])
def index():
    if "user_id" not in session:
        return redirect(url_for("login"))

    search_q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "all").strip()
    priority_filter = request.args.get("priority", "all").strip()
    category_filter = request.args.get("category", "all").strip()

    counts = {"total": 0, "new": 0, "in_progress": 0, "done": 0}
    tickets = []

    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cols = get_tickets_columns(cursor)
            author_col = get_tickets_author_column(cursor)
            users_cols = get_table_columns(cursor, "users")
            user_name_col = get_name_column(users_cols)

            joins = []
            if author_col:
                joins.append(f"LEFT JOIN users u ON t.{author_col} = u.id")

            if "category_id" in cols and "category" not in cols:
                cat_cols = get_table_columns(cursor, "categories")
                if "name" in cat_cols:
                    joins.append("LEFT JOIN categories c ON t.category_id = c.id")
                    cat_expr = "COALESCE(c.name, 'Оборудование')"
                else:
                    cat_expr = "'Оборудование'"
            else:
                cat_expr = "COALESCE(t.category, 'Оборудование')" if "category" in cols else "'Оборудование'"

            dept_cols = get_table_columns(cursor, "departments")
            dept_name_col = get_dept_name_column(dept_cols)
            if "department_id" in cols and "department" not in cols and dept_name_col:
                joins.append("LEFT JOIN departments d ON t.department_id = d.id")
                dept_expr = f"COALESCE(d.{dept_name_col}, 'Отдел оргтехники')"
            elif "department" in cols:
                dept_expr = "COALESCE(t.department, 'Отдел оргтехники')"
            else:
                dept_expr = "'Отдел оргтехники'"

            join_sql = " ".join(joins)

            base_where = []
            base_params = []
            if session.get("role") != "admin":
                dept_cond, dept_params = build_department_scope_condition(cursor, cols, author_col)
                base_where.append(dept_cond)
                base_params.extend(dept_params)

            base_where_sql = f"WHERE {' AND '.join(base_where)}" if base_where else ""

            if "status" in cols:
                cursor.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_cnt,
                        SUM(CASE WHEN t.status IN ('new', 'open', 'Новая', 'Открыта') THEN 1 ELSE 0 END) AS new_cnt,
                        SUM(CASE WHEN t.status IN ('in_progress', 'В работе') THEN 1 ELSE 0 END) AS prog_cnt,
                        SUM(CASE WHEN t.status IN ('closed', 'done', 'resolved', 'Завершена', 'Закрыта') THEN 1 ELSE 0 END) AS done_cnt
                    FROM tickets t
                    {join_sql}
                    {base_where_sql}
                    """,
                    tuple(base_params),
                )
                agg = cursor.fetchone() or {}
                counts["total"] = int(agg.get("total_cnt") or 0)
                counts["new"] = int(agg.get("new_cnt") or 0)
                counts["in_progress"] = int(agg.get("prog_cnt") or 0)
                counts["done"] = int(agg.get("done_cnt") or 0)
            else:
                cursor.execute(
                    f"SELECT COUNT(*) AS total_cnt FROM tickets t {join_sql} {base_where_sql}",
                    tuple(base_params),
                )
                agg = cursor.fetchone() or {}
                counts["total"] = int(agg.get("total_cnt") or 0)

            where_parts = list(base_where)
            params = list(base_params)

            if search_q:
                if "description" in cols:
                    where_parts.append("(t.title LIKE %s OR t.description LIKE %s)")
                    like_val = f"%{search_q}%"
                    params.extend([like_val, like_val])
                else:
                    where_parts.append("t.title LIKE %s")
                    params.append(f"%{search_q}%")

            if status_filter and status_filter != "all" and "status" in cols:
                status_map = {
                    "new": ("new", "open", "Новая", "Открыта"),
                    "in_progress": ("in_progress", "В работе"),
                    "done": ("closed", "done", "resolved", "Завершена", "Закрыта"),
                }
                vals = status_map.get(status_filter, (status_filter,))
                placeholders = ", ".join(["%s"] * len(vals))
                where_parts.append(f"t.status IN ({placeholders})")
                params.extend(vals)

            if priority_filter and priority_filter != "all" and "priority" in cols:
                priority_map = {
                    "low": ("low", "Низкий"),
                    "medium": ("medium", "Средний"),
                    "high": ("high", "Высокий"),
                }
                vals = priority_map.get(priority_filter, (priority_filter,))
                placeholders = ", ".join(["%s"] * len(vals))
                where_parts.append(f"t.priority IN ({placeholders})")
                params.extend(vals)

            if category_filter and category_filter != "all":
                if "category" in cols:
                    where_parts.append("t.category = %s")
                    params.append(category_filter)
                elif "category_id" in cols:
                    cat_id = resolve_category_id(cursor, category_filter)
                    where_parts.append("t.category_id = %s")
                    params.append(cat_id)

            where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

            if author_col and user_name_col:
                author_expr = f"COALESCE(u.{user_name_col}, 'Сотрудник')"
            elif author_col:
                author_expr = "'Сотрудник'"
            else:
                author_expr = "'Сотрудник'"

            owner_id_expr = f"t.{author_col} AS owner_id" if author_col else "NULL AS owner_id"
            prio_expr = "COALESCE(t.priority, 'medium')" if "priority" in cols else "'medium'"
            stat_expr = "COALESCE(t.status, 'new')" if "status" in cols else "'new'"
            order_sql = "ORDER BY t.created_at DESC, t.id DESC" if "created_at" in cols else "ORDER BY t.id DESC"

            cursor.execute(
                f"""
                SELECT
                    t.id,
                    t.title,
                    {cat_expr} AS category,
                    {dept_expr} AS department,
                    {prio_expr} AS priority,
                    {stat_expr} AS status,
                    {author_expr} AS author_name,
                    {owner_id_expr}
                FROM tickets t
                {join_sql}
                {where_sql}
                {order_sql}
                """,
                tuple(params),
            )
            tickets = cursor.fetchall()
    except pymysql.MySQLError as err:
        return f"Ошибка работы с таблицей tickets: {err}", 500
    finally:
        if conn:
            conn.close()

    user_info = get_current_user_info()
    return render_template(
        "index.html",
        tickets=tickets,
        counts=counts,
        search_q=search_q,
        status_filter=status_filter,
        priority_filter=priority_filter,
        category_filter=category_filter,
        **user_info,
    )


@app.route("/tickets/<int:ticket_id>", methods=["GET"])
def view_ticket(ticket_id):
    if "user_id" not in session:
        return redirect(url_for("login"))

    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cols = get_tickets_columns(cursor)
            author_col = get_tickets_author_column(cursor)
            users_cols = get_table_columns(cursor, "users")
            user_name_col = get_name_column(users_cols)

            if session.get("role") != "admin":
                dept_cond, dept_params = build_department_scope_condition(cursor, cols, author_col)
                join_u = f"LEFT JOIN users u ON t.{author_col} = u.id" if author_col else ""
                cursor.execute(
                    f"SELECT t.id FROM tickets t {join_u} WHERE t.id = %s AND {dept_cond}",
                    (ticket_id, *dept_params),
                )
                if not cursor.fetchone():
                    return "Доступ запрещён: вы можете просматривать только заявки своего отдела.", 403

            joins = []
            if author_col:
                joins.append(f"LEFT JOIN users u ON t.{author_col} = u.id")

            if "category_id" in cols and "category" not in cols:
                cat_cols = get_table_columns(cursor, "categories")
                if "name" in cat_cols:
                    joins.append("LEFT JOIN categories c ON t.category_id = c.id")
                    cat_expr = "COALESCE(c.name, 'Оборудование')"
                else:
                    cat_expr = "'Оборудование'"
            else:
                cat_expr = "COALESCE(t.category, 'Оборудование')" if "category" in cols else "'Оборудование'"

            dept_cols = get_table_columns(cursor, "departments")
            dept_name_col = get_dept_name_column(dept_cols)
            if "department_id" in cols and "department" not in cols and dept_name_col:
                joins.append("LEFT JOIN departments d ON t.department_id = d.id")
                dept_expr = f"COALESCE(d.{dept_name_col}, 'Отдел оргтехники')"
            elif "department" in cols:
                dept_expr = "COALESCE(t.department, 'Отдел оргтехники')"
            else:
                dept_expr = "'Отдел оргтехники'"

            desc_expr = "COALESCE(t.description, '')" if "description" in cols else "''"
            att_expr = "t.attachment" if "attachment" in cols else "NULL AS attachment"
            if author_col and user_name_col:
                author_expr = f"COALESCE(u.{user_name_col}, 'Сотрудник')"
            elif author_col:
                author_expr = "'Сотрудник'"
            else:
                author_expr = "'Сотрудник'"
            prio_expr = "COALESCE(t.priority, 'medium')" if "priority" in cols else "'medium'"
            stat_expr = "COALESCE(t.status, 'new')" if "status" in cols else "'new'"

            cursor.execute(
                f"""
                SELECT
                    t.id,
                    t.title,
                    {desc_expr} AS description,
                    {cat_expr} AS category,
                    {dept_expr} AS department,
                    {prio_expr} AS priority,
                    {stat_expr} AS status,
                    {author_expr} AS author_name,
                    {att_expr}
                FROM tickets t
                {" ".join(joins)}
                WHERE t.id = %s
                """,
                (ticket_id,),
            )
            ticket = cursor.fetchone()
    except pymysql.MySQLError as err:
        return f"Ошибка базы данных: {err}", 500
    finally:
        if conn:
            conn.close()

    if not ticket:
        return "Заявка не найдена.", 404

    user_info = get_current_user_info()
    return render_template("ticket_detail.html", ticket=ticket, **user_info)


@app.route("/tickets/<int:ticket_id>/edit", methods=["GET", "POST"])
def edit_ticket(ticket_id):
    if "user_id" not in session:
        return redirect(url_for("login"))

    user_info = get_current_user_info()
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            if not can_edit_or_delete_ticket(cursor, ticket_id):
                return "Доступ запрещён: редактировать заявки может только сотрудник — автор заявки.", 403

            cols = get_tickets_columns(cursor)
            cat_expr = "COALESCE(t.category, 'Оборудование')" if "category" in cols else "'Оборудование'"
            dept_expr = "COALESCE(t.department, 'Отдел оргтехники')" if "department" in cols else "'Отдел оргтехники'"
            desc_expr = "COALESCE(t.description, '')" if "description" in cols else "''"
            prio_expr = "COALESCE(t.priority, 'medium')" if "priority" in cols else "'medium'"

            cursor.execute(
                f"""
                SELECT
                    t.id,
                    t.title,
                    {desc_expr} AS description,
                    {cat_expr} AS category,
                    {dept_expr} AS department,
                    {prio_expr} AS priority
                FROM tickets t
                WHERE t.id = %s
                """,
                (ticket_id,),
            )
            ticket = cursor.fetchone()
            if not ticket:
                return "Заявка не найдена.", 404

            if request.method == "POST":
                title = request.form.get("title", "").strip()
                category = request.form.get("category", "Оборудование").strip()
                department = request.form.get("department", "Отдел оргтехники").strip()
                priority = request.form.get("priority", "medium").strip()
                description = request.form.get("description", "").strip()

                if priority not in ("low", "medium", "high"):
                    priority = "medium"

                form_data = {
                    "title": title,
                    "category": category,
                    "department": department,
                    "priority": priority,
                    "description": description,
                }

                if not title or not description:
                    return render_template(
                        "create_ticket.html",
                        error="Заполните тему заявки и описание проблемы.",
                        form_data=form_data,
                        edit_ticket_id=ticket_id,
                        **user_info,
                    )

                updates = ["title = %s"]
                params = [title]

                if "description" in cols:
                    updates.append("description = %s")
                    params.append(description)
                if "category" in cols:
                    updates.append("category = %s")
                    params.append(category)
                if "category_id" in cols:
                    updates.append("category_id = %s")
                    params.append(resolve_category_id(cursor, category))
                if "department" in cols:
                    updates.append("department = %s")
                    params.append(department)
                if "department_id" in cols:
                    dep_id = resolve_department_id(cursor, department, allow_none=False)
                    updates.append("department_id = %s")
                    params.append(dep_id)
                if "priority" in cols:
                    updates.append("priority = %s")
                    params.append(priority)

                params.append(ticket_id)
                cursor.execute(
                    f"UPDATE tickets SET {', '.join(updates)} WHERE id = %s",
                    tuple(params),
                )
                conn.commit()
                return redirect(url_for("index"))
    except pymysql.MySQLError as err:
        return f"Ошибка базы данных: {err}", 500
    finally:
        if conn:
            conn.close()

    return render_template(
        "create_ticket.html",
        error=None,
        form_data=ticket,
        edit_ticket_id=ticket_id,
        **user_info,
    )


@app.route("/create", methods=["GET", "POST"])
def create_ticket():
    if "user_id" not in session:
        return redirect(url_for("login"))

    user_info = get_current_user_info()

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        category = request.form.get("category", "Оборудование").strip()
        department = request.form.get("department", "Отдел оргтехники").strip()
        priority = request.form.get("priority", "medium").strip()
        description = request.form.get("description", "").strip()

        if priority not in ("low", "medium", "high"):
            priority = "medium"

        if not title or not description:
            return render_template(
                "create_ticket.html",
                error="Заполните тему заявки и описание проблемы.",
                form_data={
                    "title": title,
                    "category": category,
                    "department": department,
                    "priority": priority,
                    "description": description,
                },
                edit_ticket_id=None,
                **user_info,
            )

        attachment_filename = None
        uploaded_file = request.files.get("attachment")
        if uploaded_file and uploaded_file.filename:
            uploaded_file.seek(0, os.SEEK_END)
            file_size = uploaded_file.tell()
            uploaded_file.seek(0)
            if file_size > MAX_FILE_SIZE:
                return render_template(
                    "create_ticket.html",
                    error="Размер файла превышает 5 МБ.",
                    form_data={
                        "title": title,
                        "category": category,
                        "department": department,
                        "priority": priority,
                        "description": description,
                    },
                    edit_ticket_id=None,
                    **user_info,
                )
            safe_name = secure_filename(uploaded_file.filename)
            if safe_name:
                target_path = os.path.join(UPLOAD_FOLDER, safe_name)
                uploaded_file.save(target_path)
                attachment_filename = safe_name

        conn = None
        try:
            conn = get_db_connection()
            with conn.cursor() as cursor:
                cols = get_tickets_columns(cursor)
                author_col = get_tickets_author_column(cursor)

                insert_cols = ["title"]
                insert_vals = [title]

                if "description" in cols:
                    insert_cols.append("description")
                    insert_vals.append(description)
                if "category" in cols:
                    insert_cols.append("category")
                    insert_vals.append(category)
                if "category_id" in cols:
                    insert_cols.append("category_id")
                    insert_vals.append(resolve_category_id(cursor, category))
                if "department" in cols:
                    insert_cols.append("department")
                    insert_vals.append(department)
                if "department_id" in cols:
                    dep_id = resolve_department_id(cursor, department, allow_none=False)
                    if dep_id is not None:
                        insert_cols.append("department_id")
                        insert_vals.append(dep_id)
                if "priority" in cols:
                    insert_cols.append("priority")
                    insert_vals.append(priority)
                if "status" in cols:
                    insert_cols.append("status")
                    insert_vals.append("new")
                if "attachment" in cols and attachment_filename:
                    insert_cols.append("attachment")
                    insert_vals.append(attachment_filename)
                if author_col:
                    insert_cols.append(author_col)
                    insert_vals.append(session["user_id"])

                cols_sql = ", ".join(insert_cols)
                placeholders_sql = ", ".join(["%s"] * len(insert_vals))

                cursor.execute(
                    f"INSERT INTO tickets ({cols_sql}) VALUES ({placeholders_sql})",
                    tuple(insert_vals),
                )
            conn.commit()
        except pymysql.MySQLError as err:
            return render_template(
                "create_ticket.html",
                error=f"Ошибка сохранения заявки в БД: {err}",
                form_data={
                    "title": title,
                    "category": category,
                    "department": department,
                    "priority": priority,
                    "description": description,
                },
                edit_ticket_id=None,
                **user_info,
            )
        finally:
            if conn:
                conn.close()

        return redirect(url_for("index"))

    return render_template(
        "create_ticket.html",
        error=None,
        form_data={"priority": "medium", "category": "Оборудование", "department": "Отдел оргтехники"},
        edit_ticket_id=None,
        **user_info,
    )


@app.route("/tickets/<int:ticket_id>/status", methods=["POST"])
def change_ticket_status(ticket_id):
    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Доступ запрещён: изменять статус заявок может только администратор.", 403

    new_status = request.form.get("status", "").strip()
    if new_status not in ("in_progress", "done"):
        return redirect(url_for("index"))

    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cols = get_tickets_columns(cursor)
            if "status" in cols:
                cursor.execute(
                    "UPDATE tickets SET status = %s WHERE id = %s AND status NOT IN ('closed', 'done', 'resolved', 'Завершена', 'Закрыта')",
                    (new_status, ticket_id),
                )
                conn.commit()
    except pymysql.MySQLError as err:
        return f"Ошибка базы данных: {err}", 500
    finally:
        if conn:
            conn.close()

    return redirect(url_for("index"))


@app.route("/tickets/<int:ticket_id>/delete", methods=["POST"])
def delete_ticket(ticket_id):
    if "user_id" not in session:
        return redirect(url_for("login"))

    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            if not can_edit_or_delete_ticket(cursor, ticket_id):
                return "Доступ запрещён: удалять заявки может только сотрудник — автор заявки.", 403

            cursor.execute("DELETE FROM tickets WHERE id = %s", (ticket_id,))
            conn.commit()
    except pymysql.MySQLError as err:
        return f"Ошибка базы данных: {err}", 500
    finally:
        if conn:
            conn.close()

    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
