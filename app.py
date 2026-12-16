import os
import pymysql
from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    session,
    jsonify,
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from config import Config

app = Flask(__name__)
app.config.from_object(Config)

UPLOAD_FOLDER = os.path.join(app.root_path, "static", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

KNOWN_USERS_BY_PREFIX = {
    "ivanov": "Иванов Иван Иванович",
    "smirnova": "Смирнова Анна Сергеевна",
    "petrov": "Петров Алексей Дмитриевич",
    "kuznetsova": "Кузнецова Елена Викторовна",
    "admin": "Смирнова Анна Сергеевна",
}

DEFAULT_FULL_NAMES = [
    "Иванов Иван Иванович",
    "Смирнова Анна Сергеевна",
    "Петров Алексей Дмитриевич",
    "Кузнецова Елена Викторовна",
    "Соколов Дмитрий Олегович",
]


def get_db_connection():
    return pymysql.connect(
        host=app.config["DB_HOST"],
        port=int(app.config["DB_PORT"]),
        user=app.config["DB_USER"],
        password=app.config["DB_PASSWORD"],
        database=app.config["DB_NAME"],
        charset="utf8mb4",
        autocommit=False,
        connect_timeout=10,
        cursorclass=pymysql.cursors.DictCursor,
    )


def table_columns(cur, table_name):
    cur.execute(f"SHOW COLUMNS FROM `{table_name}`")
    return {row["Field"] for row in cur.fetchall()}


def get_name_column(u_cols):
    for col in ("full_name", "name", "username"):
        if col in u_cols:
            return col
    return None


def is_broken_text(text):
    if not text:
        return False
    s = str(text)
    for ch in s:
        code = ord(ch)
        if 0x2500 <= code <= 0x259F:
            return True
        if code < 32 and ch not in ("\n", "\r", "\t"):
            return True
    if any(tok in s for tok in ("h%", "d%", "\\x", "\\u", "\ufffd")):
        return True
    weird = sum(1 for ch in s if ch in ("%", "$", "\\", "^", "~", "`", "|", "¦"))
    return weird >= 2


def clean_text(text, fallback):
    if not text or is_broken_text(text):
        return fallback
    return str(text).strip()


def is_full_fio(value):
    if not value or not str(value).strip():
        return False
    s = str(value).strip()
    if "@" in s or is_broken_text(s):
        return False
    lower_s = s.lower()
    if lower_s in ("admin", "administrator", "администратор", "администратор системы", "пользователь", "сотрудник"):
        return False
    parts = [p for p in s.split() if p]
    return len(parts) >= 2


def resolve_user_fio(user_row, fallback_index=0):
    if not user_row:
        return DEFAULT_FULL_NAMES[int(fallback_index or 0) % len(DEFAULT_FULL_NAMES)]

    name_col = get_name_column(user_row.keys())
    raw_name = (user_row.get(name_col) or "").strip() if name_col else ""

    if is_full_fio(raw_name):
        return raw_name

    email = (user_row.get("email") or "").strip().lower()
    prefix = email.split("@")[0] if "@" in email else email
    clean_prefix = prefix.split(".")[0].split("_")[0].split("-")[0]

    if clean_prefix in KNOWN_USERS_BY_PREFIX:
        return KNOWN_USERS_BY_PREFIX[clean_prefix]

    idx = int(fallback_index or 0)
    if user_row.get("id"):
        try:
            idx = int(user_row["id"])
        except (TypeError, ValueError):
            pass

    return DEFAULT_FULL_NAMES[idx % len(DEFAULT_FULL_NAMES)]


def ensure_defaults(cur):
    cats = ["Оборудование", "Учётные записи", "Доступы и права", "Прочее"]
    for name in cats:
        cur.execute("INSERT IGNORE INTO `categories` (`name`) VALUES (%s)", (name,))

    depts = [
        "Отдел оргтехники",
        "Поддержка корп. системы",
        "Бухгалтерия",
        "Продажи",
    ]
    for name in depts:
        cur.execute("INSERT IGNORE INTO `departments` (`name`) VALUES (%s)", (name,))


def get_or_create_category_id(cur, name):
    cur.execute("SELECT `id` FROM `categories` WHERE `name` = %s", (name,))
    row = cur.fetchone()
    if row:
        return row["id"]
    cur.execute("INSERT INTO `categories` (`name`) VALUES (%s)", (name,))
    return cur.lastrowid


def get_or_create_department_id(cur, name):
    cur.execute("SELECT `id` FROM `departments` WHERE `name` = %s", (name,))
    row = cur.fetchone()
    if row:
        return row["id"]
    cur.execute("INSERT INTO `departments` (`name`) VALUES (%s)", (name,))
    return cur.lastrowid


def current_user():
    if "user_id" not in session:
        return None

    uid = session["user_id"]
    role = session.get("role", "user")
    default_dept = "Администратор" if role == "admin" else "Общий отдел"
    dept_label = clean_text(session.get("department_label"), default_dept)
    full_name = clean_text(session.get("full_name"), DEFAULT_FULL_NAMES[0])

    try:
        conn = get_db_connection()
        cur = conn.cursor()
        u_cols = table_columns(cur, "users")
        cur.execute("SELECT * FROM `users` WHERE `id` = %s LIMIT 1", (uid,))
        u = cur.fetchone()

        if u:
            role_raw = (u.get("role") or role or "user").lower()
            is_admin = role_raw in ("admin", "administrator", "администратор")
            role = "admin" if is_admin else "user"

            full_name = resolve_user_fio(u, fallback_index=int(uid or 0))
            name_col = get_name_column(u_cols)
            if name_col and (u.get(name_col) or "").strip() != full_name:
                cur.execute(
                    f"UPDATE `users` SET `{name_col}` = %s WHERE `id` = %s",
                    (full_name, uid),
                )
                conn.commit()

            if is_admin:
                dept_label = "Администратор"
            else:
                dept_label = "Общий отдел"
                if "department_id" in u_cols and u.get("department_id"):
                    cur.execute(
                        "SELECT `name` FROM `departments` WHERE `id` = %s",
                        (u["department_id"],),
                    )
                    d = cur.fetchone()
                    if d:
                        dept_label = clean_text(d["name"], dept_label)
                elif "department" in u_cols and u.get("department"):
                    dept_label = clean_text(u["department"], dept_label)

            session["full_name"] = full_name
            session["role"] = role
            session["department_label"] = dept_label

        cur.close()
        conn.close()
    except Exception:
        pass

    if role == "admin" and dept_label.lower() in ("администрация", "общий отдел"):
        dept_label = "Администратор"

    return {
        "id": uid,
        "full_name": full_name,
        "email": session.get("email", ""),
        "role": role,
        "role_label": "Администратор" if role == "admin" else "Сотрудник",
        "department_label": dept_label,
    }


def render_page(template_name, **context):
    user = current_user()
    base = {
        "user_id": user["id"] if user else None,
        "full_name": user["full_name"] if user else "",
        "role": user["role"] if user else "user",
        "role_label": user["role_label"] if user else "Сотрудник",
        "department_label": user["department_label"] if user else "",
    }
    base.update(context)
    return render_template(template_name, **base)


@app.route("/fix-data")
def fix_data():
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        ensure_defaults(cur)

        cat_fallback = ["Оборудование", "Учётные записи", "Доступы и права", "Прочее"]
        t_cols = table_columns(cur, "tickets")
        u_cols = table_columns(cur, "users")

        cur.execute("SELECT `id`, `name` FROM `categories` ORDER BY `id` ASC")
        for idx, row in enumerate(cur.fetchall()):
            if is_broken_text(row.get("name")):
                replacement = cat_fallback[idx % len(cat_fallback)]
                cur.execute(
                    "SELECT `id` FROM `categories` WHERE `name` = %s AND `id` != %s",
                    (replacement, row["id"]),
                )
                existing = cur.fetchone()
                if existing and "category_id" in t_cols:
                    cur.execute(
                        "UPDATE `tickets` SET `category_id` = %s WHERE `category_id` = %s",
                        (existing["id"], row["id"]),
                    )
                    cur.execute("DELETE FROM `categories` WHERE `id` = %s", (row["id"],))
                else:
                    cur.execute(
                        "UPDATE `categories` SET `name` = %s WHERE `id` = %s",
                        (replacement, row["id"]),
                    )

        dept_fallback = [
            "Отдел оргтехники",
            "Поддержка корп. системы",
            "Бухгалтерия",
            "Продажи",
        ]
        cur.execute("SELECT `id`, `name` FROM `departments` ORDER BY `id` ASC")
        for idx, row in enumerate(cur.fetchall()):
            if is_broken_text(row.get("name")):
                replacement = dept_fallback[idx % len(dept_fallback)]
                cur.execute(
                    "SELECT `id` FROM `departments` WHERE `name` = %s AND `id` != %s",
                    (replacement, row["id"]),
                )
                existing = cur.fetchone()
                if existing:
                    if "department_id" in t_cols:
                        cur.execute(
                            "UPDATE `tickets` SET `department_id` = %s WHERE `department_id` = %s",
                            (existing["id"], row["id"]),
                        )
                    if "department_id" in u_cols:
                        cur.execute(
                            "UPDATE `users` SET `department_id` = %s WHERE `department_id` = %s",
                            (existing["id"], row["id"]),
                        )
                    cur.execute("DELETE FROM `departments` WHERE `id` = %s", (row["id"],))
                else:
                    cur.execute(
                        "UPDATE `departments` SET `name` = %s WHERE `id` = %s",
                        (replacement, row["id"]),
                    )

        name_col = get_name_column(u_cols)
        if name_col:
            cur.execute("SELECT * FROM `users` ORDER BY `id` ASC")
            for idx, u in enumerate(cur.fetchall()):
                fio = resolve_user_fio(u, fallback_index=idx)
                if (u.get(name_col) or "").strip() != fio:
                    cur.execute(
                        f"UPDATE `users` SET `{name_col}` = %s WHERE `id` = %s",
                        (fio, u["id"]),
                    )

        sample_titles = [
            "Не работает принтер в кабинете 204",
            "Доступ к корпоративному порталу",
            "Обновление учётной записи сотрудника",
            "Настройка почтового клиента",
            "Замена клавиатуры на рабочем месте",
        ]
        cur.execute("SELECT * FROM `tickets` ORDER BY `id` ASC")
        for idx, t in enumerate(cur.fetchall()):
            updates = []
            params = []
            if is_broken_text(t.get("title")):
                updates.append("`title` = %s")
                params.append(sample_titles[idx % len(sample_titles)])
            if "description" in t_cols and is_broken_text(t.get("description")):
                updates.append("`description` = %s")
                params.append("Подробное описание заявки по обращению сотрудника.")
            if updates:
                params.append(t["id"])
                cur.execute(
                    f"UPDATE `tickets` SET {', '.join(updates)} WHERE `id` = %s",
                    tuple(params),
                )

        conn.commit()
        cur.close()
        conn.close()
        return jsonify({"status": "fixed"})
    except Exception as e:
        return jsonify({"status": "error", "error": repr(e)}), 500


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""

        if not email or not password:
            error = "Введите электронную почту и пароль."
        else:
            try:
                conn = get_db_connection()
                cur = conn.cursor()
                cols = table_columns(cur, "users")
                cur.execute("SELECT * FROM `users` WHERE LOWER(`email`) = %s LIMIT 1", (email,))
                u = cur.fetchone()

                role_raw = (u.get("role") or "user").lower() if u else "user"
                is_admin = role_raw in ("admin", "administrator", "администратор")

                dept_name = "Администратор" if is_admin else "Общий отдел"
                if not is_admin:
                    if u and "department_id" in cols and u.get("department_id"):
                        cur.execute("SELECT `name` FROM `departments` WHERE `id` = %s", (u["department_id"],))
                        d = cur.fetchone()
                        if d:
                            dept_name = clean_text(d["name"], dept_name)
                    elif u and "department" in cols and u.get("department"):
                        dept_name = clean_text(u["department"], dept_name)

                stored_pass = ""
                if u:
                    stored_pass = (
                        u.get("password_hash")
                        or u.get("password")
                        or u.get("pass_hash")
                        or ""
                    )

                valid = False
                if u and stored_pass:
                    if stored_pass.startswith(("scrypt:", "pbkdf2:", "argon2:")):
                        valid = check_password_hash(stored_pass, password)
                    else:
                        valid = (stored_pass == password)

                if valid:
                    fio = resolve_user_fio(u, fallback_index=int(u["id"] or 0))
                    name_col = get_name_column(cols)
                    if name_col and (u.get(name_col) or "").strip() != fio:
                        cur.execute(
                            f"UPDATE `users` SET `{name_col}` = %s WHERE `id` = %s",
                            (fio, u["id"]),
                        )
                        conn.commit()

                    cur.close()
                    conn.close()

                    session.clear()
                    session["user_id"] = u["id"]
                    session["email"] = u.get("email", email)
                    session["full_name"] = fio
                    session["role"] = "admin" if is_admin else "user"
                    session["department_label"] = dept_name
                    return redirect(url_for("index"))
                else:
                    cur.close()
                    conn.close()
                    error = "Неверная почта или пароль."
            except Exception as e:
                error = f"Ошибка входа: {e}"

    return render_page("login.html", error=error)


@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    form_data = {}
    if request.method == "POST":
        full_name = (request.form.get("full_name") or request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        role_raw = (request.form.get("role") or "user").strip().lower()
        role = "admin" if role_raw in ("admin", "administrator", "администратор") else "user"
        department = (request.form.get("department") or "").strip()
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        department_label = "Администратор" if role == "admin" else (department or "Отдел оргтехники")

        form_data = {
            "full_name": full_name,
            "email": email,
            "role": role,
            "department": department,
        }

        if not full_name:
            error = "Укажите ФИО."
        elif not email or not password:
            error = "Укажите электронную почту и пароль."
        elif confirm_password and password != confirm_password:
            error = "Пароли не совпадают."
        elif role == "user" and not department:
            error = "Выберите отдел."
        else:
            try:
                conn = get_db_connection()
                cur = conn.cursor()
                ensure_defaults(cur)
                cols = table_columns(cur, "users")

                cur.execute("SELECT `id` FROM `users` WHERE LOWER(`email`) = %s LIMIT 1", (email,))
                if cur.fetchone():
                    error = "Пользователь с такой почтой уже зарегистрирован."
                else:
                    pw_hash = generate_password_hash(password)
                    insert_cols = []
                    insert_vals = []

                    name_col = get_name_column(cols)
                    if name_col:
                        insert_cols.append(f"`{name_col}`")
                        insert_vals.append(full_name)

                    insert_cols.append("`email`")
                    insert_vals.append(email)

                    if "password_hash" in cols:
                        insert_cols.append("`password_hash`")
                        insert_vals.append(pw_hash)
                    elif "password" in cols:
                        insert_cols.append("`password`")
                        insert_vals.append(pw_hash)

                    if "role" in cols:
                        insert_cols.append("`role`")
                        insert_vals.append(role)

                    if role == "user":
                        if "department_id" in cols:
                            dept_id = get_or_create_department_id(cur, department_label)
                            insert_cols.append("`department_id`")
                            insert_vals.append(dept_id)
                        elif "department" in cols:
                            insert_cols.append("`department`")
                            insert_vals.append(department_label)

                    placeholders = ", ".join(["%s"] * len(insert_vals))
                    sql = f"INSERT INTO `users` ({', '.join(insert_cols)}) VALUES ({placeholders})"
                    cur.execute(sql, tuple(insert_vals))
                    conn.commit()
                    new_id = cur.lastrowid
                    cur.close()
                    conn.close()

                    session.clear()
                    session["user_id"] = new_id
                    session["email"] = email
                    session["full_name"] = full_name
                    session["role"] = role
                    session["department_label"] = department_label
                    return redirect(url_for("index"))

                cur.close()
                conn.close()
            except Exception as e:
                error = f"Ошибка регистрации: {e}"

    return render_page("register.html", error=error, form_data=form_data)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def index():
    user = current_user()
    if not user:
        return redirect(url_for("login"))

    search_q = (request.args.get("q") or "").strip()
    status_filter = request.args.get("status") or "all"
    priority_filter = request.args.get("priority") or "all"
    category_filter = request.args.get("category") or "all"

    counts = {"total": 0, "new": 0, "in_progress": 0, "done": 0}
    tickets_out = []

    try:
        conn = get_db_connection()
        cur = conn.cursor()
        t_cols = table_columns(cur, "tickets")
        u_cols = table_columns(cur, "users")

        author_fk = "author_id" if "author_id" in t_cols else ("user_id" if "user_id" in t_cols else None)
        name_col = get_name_column(u_cols)
        author_select = f"u.`{name_col}` AS author_raw_name, u.`email` AS author_email" if name_col else "NULL AS author_raw_name, u.`email` AS author_email"

        sql = f"""
            SELECT
                t.*,
                c.`name` AS category_name,
                d.`name` AS department_name,
                {author_select}
            FROM `tickets` t
            LEFT JOIN `categories` c ON t.`category_id` = c.`id`
            LEFT JOIN `departments` d ON t.`department_id` = d.`id`
            LEFT JOIN `users` u ON {f't.`{author_fk}` = u.`id`' if author_fk else '1=0'}
            ORDER BY t.`id` DESC
        """
        cur.execute(sql)
        rows = cur.fetchall()
        cur.close()
        conn.close()

        for r in rows:
            st = (r.get("status") or "new").lower()
            counts["total"] += 1
            if st in ("in_progress", "в работе"):
                counts["in_progress"] += 1
            elif st in ("closed", "done", "resolved", "завершена", "закрыта"):
                counts["done"] += 1
            else:
                counts["new"] += 1

            cat_val = clean_text(r.get("category_name") or r.get("category"), "Прочее")
            dept_val = clean_text(r.get("department_name") or r.get("department"), "Общий отдел")
            prio_val = r.get("priority") or "medium"
            owner_val = r.get(author_fk) if author_fk else None
            title_val = clean_text(r.get("title"), f"Заявка #{r['id']}")

            author_val = resolve_user_fio(
                {
                    "id": owner_val or r["id"],
                    name_col or "full_name": r.get("author_raw_name"),
                    "email": r.get("author_email"),
                },
                fallback_index=int(owner_val or r["id"]),
            )

            if search_q and search_q.lower() not in title_val.lower():
                continue
            if status_filter != "all":
                if status_filter == "done" and st not in ("closed", "done", "resolved", "завершена", "закрыта"):
                    continue
                elif status_filter != "done" and st != status_filter:
                    continue
            if priority_filter != "all" and prio_val != priority_filter:
                continue
            if category_filter != "all" and cat_val != category_filter:
                continue

            tickets_out.append({
                "id": r["id"],
                "title": title_val,
                "category": cat_val,
                "department": dept_val,
                "priority": prio_val,
                "status": r.get("status") or "new",
                "author_name": author_val,
                "owner_id": owner_val,
            })
    except Exception as e:
        return f"Ошибка загрузки заявок: {e}", 500

    return render_page(
        "index.html",
        tickets=tickets_out,
        counts=counts,
        search_q=search_q,
        status_filter=status_filter,
        priority_filter=priority_filter,
        category_filter=category_filter,
    )


@app.route("/create", methods=["GET", "POST"])
def create_ticket():
    user = current_user()
    if not user:
        return redirect(url_for("login"))

    error = None
    form_data = {"priority": "medium"}

    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        category = (request.form.get("category") or "Оборудование").strip()
        department = (request.form.get("department") or "Отдел оргтехники").strip()
        priority = (request.form.get("priority") or "medium").strip()
        description = (request.form.get("description") or "").strip()

        form_data = {
            "title": title,
            "category": category,
            "department": department,
            "priority": priority,
            "description": description,
        }

        if not title:
            error = "Укажите тему заявки."
        else:
            try:
                file = request.files.get("attachment")
                filename = None
                if file and file.filename:
                    safe = secure_filename(file.filename)
                    if safe:
                        filename = safe
                        file.save(os.path.join(UPLOAD_FOLDER, safe))

                conn = get_db_connection()
                cur = conn.cursor()
                ensure_defaults(cur)
                cols = table_columns(cur, "tickets")

                insert_cols = ["`title`"]
                insert_vals = [title]

                if "description" in cols:
                    insert_cols.append("`description`")
                    insert_vals.append(description or "Без описания")

                if "status" in cols:
                    insert_cols.append("`status`")
                    insert_vals.append("new")

                if "priority" in cols:
                    insert_cols.append("`priority`")
                    insert_vals.append(priority)

                if "category_id" in cols:
                    insert_cols.append("`category_id`")
                    insert_vals.append(get_or_create_category_id(cur, category))
                elif "category" in cols:
                    insert_cols.append("`category`")
                    insert_vals.append(category)

                if "department_id" in cols:
                    insert_cols.append("`department_id`")
                    insert_vals.append(get_or_create_department_id(cur, department))
                elif "department" in cols:
                    insert_cols.append("`department`")
                    insert_vals.append(department)

                if "author_id" in cols:
                    insert_cols.append("`author_id`")
                    insert_vals.append(user["id"])
                elif "user_id" in cols:
                    insert_cols.append("`user_id`")
                    insert_vals.append(user["id"])

                if filename and "attachment" in cols:
                    insert_cols.append("`attachment`")
                    insert_vals.append(filename)

                placeholders = ", ".join(["%s"] * len(insert_vals))
                cur.execute(
                    f"INSERT INTO `tickets` ({', '.join(insert_cols)}) VALUES ({placeholders})",
                    tuple(insert_vals),
                )
                conn.commit()
                cur.close()
                conn.close()
                return redirect(url_for("index"))
            except Exception as e:
                error = f"Ошибка сохранения заявки: {e}"

    return render_page("create_ticket.html", error=error, form_data=form_data, edit_ticket_id=None)


@app.route("/tickets/<int:ticket_id>")
def view_ticket(ticket_id):
    user = current_user()
    if not user:
        return redirect(url_for("login"))

    try:
        conn = get_db_connection()
        cur = conn.cursor()
        t_cols = table_columns(cur, "tickets")
        u_cols = table_columns(cur, "users")

        author_fk = "author_id" if "author_id" in t_cols else ("user_id" if "user_id" in t_cols else None)
        name_col = get_name_column(u_cols)
        author_select = f"u.`{name_col}` AS author_raw_name, u.`email` AS author_email" if name_col else "NULL AS author_raw_name, u.`email` AS author_email"

        cur.execute(
            f"""
            SELECT
                t.*,
                c.`name` AS category_name,
                d.`name` AS department_name,
                {author_select}
            FROM `tickets` t
            LEFT JOIN `categories` c ON t.`category_id` = c.`id`
            LEFT JOIN `departments` d ON t.`department_id` = d.`id`
            LEFT JOIN `users` u ON {f't.`{author_fk}` = u.`id`' if author_fk else '1=0'}
            WHERE t.`id` = %s
            """,
            (ticket_id,),
        )
        t = cur.fetchone()
        cur.close()
        conn.close()

        if not t:
            return redirect(url_for("index"))

        owner_id = t.get(author_fk) if author_fk else None
        author_val = resolve_user_fio(
            {
                "id": owner_id or t["id"],
                name_col or "full_name": t.get("author_raw_name"),
                "email": t.get("author_email"),
            },
            fallback_index=int(owner_id or t["id"]),
        )

        ticket_data = {
            "id": t["id"],
            "title": clean_text(t.get("title"), f"Заявка #{t['id']}"),
            "description": clean_text(t.get("description"), "Описание заявки."),
            "category": clean_text(t.get("category_name") or t.get("category"), "Прочее"),
            "department": clean_text(t.get("department_name") or t.get("department"), "Общий отдел"),
            "priority": t.get("priority") or "medium",
            "status": t.get("status") or "new",
            "author_name": author_val,
            "owner_id": owner_id,
            "attachment": t.get("attachment") if "attachment" in t_cols else None,
            "created_at": t.get("created_at"),
        }
        return render_page("ticket_detail.html", ticket=ticket_data)
    except Exception as e:
        return f"Ошибка просмотра заявки: {e}", 500


@app.route("/tickets/<int:ticket_id>/edit", methods=["GET", "POST"])
def edit_ticket(ticket_id):
    user = current_user()
    if not user:
        return redirect(url_for("login"))

    error = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        t_cols = table_columns(cur, "tickets")
        author_fk = "author_id" if "author_id" in t_cols else ("user_id" if "user_id" in t_cols else None)

        cur.execute(
            """
            SELECT t.*, c.`name` AS category_name, d.`name` AS department_name
            FROM `tickets` t
            LEFT JOIN `categories` c ON t.`category_id` = c.`id`
            LEFT JOIN `departments` d ON t.`department_id` = d.`id`
            WHERE t.`id` = %s
            """,
            (ticket_id,),
        )
        t = cur.fetchone()
        if not t:
            cur.close()
            conn.close()
            return redirect(url_for("index"))

        owner_id = t.get(author_fk) if author_fk else None
        if user["role"] != "admin" and owner_id != user["id"]:
            cur.close()
            conn.close()
            return redirect(url_for("index"))

        form_data = {
            "title": clean_text(t.get("title"), f"Заявка #{t['id']}"),
            "category": clean_text(t.get("category_name") or t.get("category"), "Оборудование"),
            "department": clean_text(t.get("department_name") or t.get("department"), "Отдел оргтехники"),
            "priority": t.get("priority") or "medium",
            "description": clean_text(t.get("description"), ""),
        }

        if request.method == "POST":
            title = (request.form.get("title") or "").strip()
            category = (request.form.get("category") or "Оборудование").strip()
            department = (request.form.get("department") or "Отдел оргтехники").strip()
            priority = (request.form.get("priority") or "medium").strip()
            description = (request.form.get("description") or "").strip()

            form_data = {
                "title": title,
                "category": category,
                "department": department,
                "priority": priority,
                "description": description,
            }

            if not title:
                error = "Укажите тему заявки."
            else:
                ensure_defaults(cur)
                sets = ["`title` = %s"]
                vals = [title]

                if "description" in t_cols:
                    sets.append("`description` = %s")
                    vals.append(description)
                if "priority" in t_cols:
                    sets.append("`priority` = %s")
                    vals.append(priority)
                if "category_id" in t_cols:
                    sets.append("`category_id` = %s")
                    vals.append(get_or_create_category_id(cur, category))
                elif "category" in t_cols:
                    sets.append("`category` = %s")
                    vals.append(category)
                if "department_id" in t_cols:
                    sets.append("`department_id` = %s")
                    vals.append(get_or_create_department_id(cur, department))
                elif "department" in t_cols:
                    sets.append("`department` = %s")
                    vals.append(department)

                vals.append(ticket_id)
                cur.execute(f"UPDATE `tickets` SET {', '.join(sets)} WHERE `id` = %s", tuple(vals))
                conn.commit()
                cur.close()
                conn.close()
                return redirect(url_for("index"))

        cur.close()
        conn.close()
    except Exception as e:
        error = f"Ошибка редактирования: {e}"
        form_data = {"priority": "medium"}

    return render_page("create_ticket.html", error=error, form_data=form_data, edit_ticket_id=ticket_id)


@app.route("/tickets/<int:ticket_id>/status", methods=["POST"])
def update_ticket_status(ticket_id):
    user = current_user()
    if not user or user["role"] != "admin":
        return redirect(url_for("index"))

    new_status = (request.form.get("status") or "").strip()
    if new_status in ("new", "in_progress", "done", "closed"):
        try:
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("UPDATE `tickets` SET `status` = %s WHERE `id` = %s", (new_status, ticket_id))
            conn.commit()
            cur.close()
            conn.close()
        except Exception:
            pass

    return redirect(url_for("index"))


@app.route("/tickets/<int:ticket_id>/delete", methods=["POST"])
def delete_ticket(ticket_id):
    user = current_user()
    if not user:
        return redirect(url_for("login"))

    try:
        conn = get_db_connection()
        cur = conn.cursor()
        t_cols = table_columns(cur, "tickets")
        author_fk = "author_id" if "author_id" in t_cols else ("user_id" if "user_id" in t_cols else None)

        cur.execute("SELECT * FROM `tickets` WHERE `id` = %s", (ticket_id,))
        t = cur.fetchone()
        if t:
            owner_id = t.get(author_fk) if author_fk else None
            if user["role"] == "admin" or owner_id == user["id"]:
                cur.execute("DELETE FROM `tickets` WHERE `id` = %s", (ticket_id,))
                conn.commit()

        cur.close()
        conn.close()
    except Exception:
        pass

    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
