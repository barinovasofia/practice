import os
import pymysql
from flask import Flask, jsonify
from config import Config

app = Flask(__name__)
app.config.from_object(Config)


def get_db_connection():
    return pymysql.connect(
        host=app.config["DB_HOST"],
        port=app.config["DB_PORT"],
        user=app.config["DB_USER"],
        password=app.config["DB_PASSWORD"],
        database=app.config["DB_NAME"],
        charset="utf8mb4",
        autocommit=False,
        connect_timeout=10,
        cursorclass=pymysql.cursors.DictCursor,
    )


@app.route("/ping-db")
def ping_db():
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT 1 AS ok")
        row = cur.fetchone()
        cur.close()
        conn.close()
        return jsonify({"status": "connected", "result": row})
    except Exception as e:
        return jsonify({"status": "error", "error": repr(e)}), 500


@app.route("/init-db")
def init_db():
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        with open("helpdesk_dump.sql", encoding="utf-8") as f:
            sql = f.read()

        errors = []
        for stmt in sql.split(";"):
            s = stmt.strip()
            if not s:
                continue
            try:
                cur.execute(s)
            except Exception as e:
                errors.append(f"{e} -> {s[:120]}")

        conn.commit()
        cur.close()
        conn.close()
        return jsonify({"status": "done", "errors": errors})
    except Exception as e:
        return jsonify({"status": "fatal", "error": repr(e)}), 500


@app.route("/")
def index():
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SHOW TABLES")
        tables = cur.fetchall()
        cur.close()
        conn.close()
        return jsonify({"status": "ok", "tables": tables})
    except Exception as e:
        return jsonify({"status": "error", "error": repr(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
