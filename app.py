import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import time
from datetime import timedelta
from functools import wraps
from pathlib import Path

import click
from dotenv import load_dotenv
from flask import Flask, current_app, g, jsonify, render_template, request, session


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
LOGIN_RATE_LIMIT = 10
LOGIN_RATE_WINDOW_SECONDS = 15 * 60
INSTRUCTOR_SIGNUP_RATE_LIMIT = 5


def _env_flag(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _database_path(value):
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def _connect_database(path):
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _backup_existing_database(path):
    if not path.exists():
        return
    backup_path = path.with_name(f"{path.name}.pre-flask-migration.bak")
    if backup_path.exists():
        return
    temporary_path = path.with_name(
        f".{backup_path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    )
    source = sqlite3.connect(path)
    backup = sqlite3.connect(temporary_path)
    try:
        source.backup(backup)
    finally:
        backup.close()
        source.close()
    try:
        if not backup_path.exists():
            os.replace(temporary_path, backup_path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def initialize_database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = _connect_database(path)
    try:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS app_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                term TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS subjects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                title TEXT NOT NULL,
                section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                username_or_email TEXT,
                student_id TEXT,
                full_name TEXT NOT NULL,
                section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL,
                password_hash TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS instructor_signup_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL COLLATE NOCASE UNIQUE,
                full_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                requested_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                reviewed_at INTEGER,
                reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS grades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_user_id INTEGER NOT NULL REFERENCES users(id),
                subject_id INTEGER NOT NULL REFERENCES subjects(id),
                quiz_scores TEXT NOT NULL,
                activity_scores TEXT NOT NULL,
                drop_lowest_quiz INTEGER NOT NULL DEFAULT 0,
                midterm_grade REAL NOT NULL,
                final_grade REAL NOT NULL,
                updated_by INTEGER NOT NULL REFERENCES users(id)
            );
            CREATE INDEX IF NOT EXISTS idx_users_student_id ON users(student_id);
            CREATE INDEX IF NOT EXISTS idx_users_username_or_email ON users(username_or_email);
            CREATE TABLE IF NOT EXISTS login_attempts (
                ip_hash TEXT NOT NULL,
                attempted_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_login_attempts_ip_time
                ON login_attempts(ip_hash, attempted_at);
            CREATE TABLE IF NOT EXISTS instructor_signup_attempts (
                ip_hash TEXT NOT NULL,
                attempted_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_instructor_signup_attempts_ip_time
                ON instructor_signup_attempts(ip_hash, attempted_at);
            CREATE TABLE IF NOT EXISTS active_sessions (
                session_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_active_sessions_user_id
                ON active_sessions(user_id);
            """
        )
        grade_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(grades)").fetchall()
        }
        if "prelim_grade" in grade_columns:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("ALTER TABLE grades RENAME TO grades_legacy")
            connection.execute(
                """
                CREATE TABLE grades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    student_user_id INTEGER NOT NULL REFERENCES users(id),
                    subject_id INTEGER NOT NULL REFERENCES subjects(id),
                    quiz_scores TEXT NOT NULL,
                    activity_scores TEXT NOT NULL,
                    drop_lowest_quiz INTEGER NOT NULL DEFAULT 0,
                    midterm_grade REAL NOT NULL,
                    final_grade REAL NOT NULL,
                    updated_by INTEGER NOT NULL REFERENCES users(id)
                )
                """
            )
            legacy_grades = connection.execute(
                """
                SELECT id, student_user_id, subject_id, prelim_grade, midterm_grade,
                       final_grade, updated_by
                FROM grades_legacy
                """
            ).fetchall()
            connection.executemany(
                """
                INSERT INTO grades
                    (id, student_user_id, subject_id, quiz_scores,
                     activity_scores, drop_lowest_quiz, midterm_grade,
                     final_grade, updated_by)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                [
                    (
                        row["id"],
                        row["student_user_id"],
                        row["subject_id"],
                        json.dumps([row["prelim_grade"]]),
                        json.dumps([row["prelim_grade"]]),
                        row["midterm_grade"],
                        row["final_grade"],
                        row["updated_by"],
                    )
                    for row in legacy_grades
                ],
            )
            connection.execute("DROP TABLE grades_legacy")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_grades_student_user_id ON grades(student_user_id)"
        )
        request_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(instructor_signup_requests)"
            ).fetchall()
        }
        if "status" not in request_columns:
            connection.execute(
                """
                ALTER TABLE instructor_signup_requests
                ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'
                """
            )
        if "reviewed_at" not in request_columns:
            connection.execute(
                "ALTER TABLE instructor_signup_requests ADD COLUMN reviewed_at INTEGER"
            )
        if "reviewed_by" not in request_columns:
            connection.execute(
                """
                ALTER TABLE instructor_signup_requests
                ADD COLUMN reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL
                """
            )
        if connection.execute("SELECT COUNT(*) FROM sections").fetchone()[0] == 0:
            connection.execute(
                "INSERT INTO sections (code, term) VALUES (?, ?)",
                ("CpE-2A", "1st Sem 2026-2027"),
            )
        if connection.execute("SELECT COUNT(*) FROM subjects").fetchone()[0] == 0:
            section = connection.execute(
                "SELECT id FROM sections ORDER BY id LIMIT 1"
            ).fetchone()
            connection.execute(
                "INSERT INTO subjects (code, title, section_id) VALUES (?, ?, ?)",
                ("CPE201", "Programming Logic and Design", section["id"] if section else None),
            )
        connection.commit()
    finally:
        connection.close()


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=16384,
        r=8,
        p=1,
        dklen=64,
        maxmem=128 * 1024 * 1024,
    )
    return f"{salt}:{derived.hex()}"


def verify_password(password, stored_hash):
    try:
        salt, expected_hex = stored_hash.split(":", 1)
        expected = bytes.fromhex(expected_hex)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt.encode("utf-8"),
            n=16384,
            r=8,
            p=1,
            dklen=64,
            maxmem=128 * 1024 * 1024,
        )
    except (AttributeError, ValueError, TypeError):
        return False
    return len(expected) == len(actual) and hmac.compare_digest(expected, actual)


def _normalize_role(role):
    normalized = (role or "").strip().lower()
    return "teacher" if normalized == "instructor" else normalized


def _instructor_account_values(body):
    email = body.get("email")
    full_name = body.get("fullName")
    password = body.get("password")
    if (
        not isinstance(email, str)
        or not email.strip()
        or not isinstance(full_name, str)
        or not full_name.strip()
        or not isinstance(password, str)
        or len(password) < 8
    ):
        return None

    email = email.strip().lower()
    full_name = full_name.strip()
    if (
        len(email) > 254
        or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
        or len(full_name) > 160
        or len(password) > 1024
    ):
        return None
    return email, full_name, password


def _public_user(row):
    if row is None:
        return None
    return {
        "id": row["id"],
        "role": _normalize_role(row["role"]),
        "studentId": row["student_id"],
        "fullName": row["full_name"],
        "sectionId": row["section_id"],
        "sectionCode": row["section_code"],
    }


def _json_body():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _optional_id(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if str(value).strip() != str(parsed):
        return None
    return parsed if parsed > 0 else None


def _score(value):
    if isinstance(value, bool):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return score if math.isfinite(score) and 0 <= score <= 100 else None


def _score_list(value):
    if not isinstance(value, str) or not value.strip():
        return None
    scores = []
    for token in value.split(","):
        token = token.strip()
        score = _score(token) if token else None
        if score is None:
            return None
        scores.append(score)
    return scores


def round_to_two(value):
    return math.floor((float(value) + 2.220446049250313e-16) * 100 + 0.5) / 100


def compute_grade(quiz_scores, activity_scores, midterm, final_exam, drop_lowest_quiz):
    effective_quizzes = list(quiz_scores)
    if drop_lowest_quiz and len(effective_quizzes) >= 2:
        effective_quizzes.remove(min(effective_quizzes))
    quiz_avg = round_to_two(sum(effective_quizzes) / len(effective_quizzes))
    activity_avg = round_to_two(sum(activity_scores) / len(activity_scores))
    grade_percent = round_to_two(
        quiz_avg * 0.30
        + activity_avg * 0.20
        + midterm * 0.20
        + final_exam * 0.30
    )
    return quiz_avg, activity_avg, grade_percent


def to_equivalent(percentage):
    for boundary, equivalent in (
        (97, "1.00"),
        (94, "1.25"),
        (91, "1.50"),
        (88, "1.75"),
        (85, "2.00"),
        (82, "2.25"),
        (79, "2.50"),
        (76, "2.75"),
        (75, "3.00"),
    ):
        if percentage >= boundary:
            return equivalent
    return "5.00"


def to_remark(percentage):
    return "Passed" if percentage >= 75 else "Failed"


def create_app(test_config=None):
    app = Flask(__name__, template_folder=str(ROOT / "templates"))
    app_env = os.getenv("APP_ENV", "development").strip().lower()
    secret_key = os.getenv("SECRET_KEY")
    if app_env == "production" and not secret_key:
        raise RuntimeError("SECRET_KEY must be configured in production.")

    app.config.from_mapping(
        SECRET_KEY=secret_key or secrets.token_hex(32),
        DATABASE=str(_database_path(os.getenv("DATABASE_PATH", "data/database.sqlite"))),
        APP_ENV=app_env,
        SESSION_COOKIE_NAME="mco2_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=_env_flag("COOKIE_SECURE", app_env == "production"),
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    if test_config:
        app.config.update(test_config)
    app.config["DATABASE"] = str(Path(app.config["DATABASE"]).resolve())
    _backup_existing_database(Path(app.config["DATABASE"]))
    initialize_database(Path(app.config["DATABASE"]))

    def csrf_token():
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    @app.before_request
    def load_request_context():
        g.csp_nonce = secrets.token_urlsafe(18)
        g.user = None
        user_id = session.get("user_id")
        session_id = session.get("session_id")
        if user_id is not None:
            if not session_id:
                csrf = session.get("csrf_token")
                session.clear()
                if csrf:
                    session["csrf_token"] = csrf
            else:
                now = int(time.time())
                db = get_db()
                active_session = db.execute(
                    """
                    SELECT expires_at FROM active_sessions
                    WHERE session_id = ? AND user_id = ?
                    """,
                    (session_id, user_id),
                ).fetchone()
                if active_session is None or active_session["expires_at"] <= now:
                    if active_session is not None:
                        db.execute(
                            "DELETE FROM active_sessions WHERE session_id = ?",
                            (session_id,),
                        )
                        db.commit()
                    csrf = session.get("csrf_token")
                    session.clear()
                    if csrf:
                        session["csrf_token"] = csrf
                else:
                    row = db.execute(
                        """
                        SELECT u.id, u.role, u.student_id, u.full_name, u.section_id,
                               s.code AS section_code
                        FROM users AS u
                        LEFT JOIN sections AS s ON s.id = u.section_id
                        WHERE u.id = ?
                        """,
                        (user_id,),
                    ).fetchone()
                    if row:
                        g.user = _public_user(row)
                    else:
                        session.pop("user_id", None)
                        session.pop("session_id", None)
                        db.execute(
                            "DELETE FROM active_sessions WHERE session_id = ?",
                            (session_id,),
                        )
                        db.commit()

        if request.path.startswith("/api/") and request.method in {
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        }:
            expected = session.get("csrf_token")
            supplied = request.headers.get("X-CSRF-Token", "")
            if not expected or not hmac.compare_digest(expected, supplied):
                return jsonify(message="CSRF token missing or invalid."), 403

    @app.teardown_appcontext
    def close_database(_error=None):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    @app.after_request
    def add_security_headers(response):
        nonce = getattr(g, "csp_nonce", "")
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            f"style-src 'self' 'nonce-{nonce}'; "
            "img-src 'self' data:; connect-src 'self'; "
            "base-uri 'self'; object-src 'none'; "
            "frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if app.config["SESSION_COOKIE_SECURE"]:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    @app.context_processor
    def template_security_context():
        return {"csrf_token": csrf_token, "csp_nonce": lambda: g.csp_nonce}

    def require_role(*allowed_roles):
        def decorator(view):
            @wraps(view)
            def wrapped(*args, **kwargs):
                if g.user is None:
                    return jsonify(message="Authentication required."), 401
                if g.user["role"] not in allowed_roles:
                    message = (
                        "Forbidden: Teacher or Admin role required."
                        if "teacher" in allowed_roles
                        else "Forbidden: Student role required."
                    )
                    return jsonify(message=message), 403
                return view(*args, **kwargs)

            return wrapped

        return decorator

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.post("/api/auth/login")
    def login():
        body = _json_body()
        identifier = body.get("identifier")
        password = body.get("password")
        role_mode = body.get("roleMode")
        if not isinstance(identifier, str) or not identifier.strip() or not isinstance(
            password, str
        ) or not password:
            return jsonify(message="Identifier and password are required."), 400

        now = int(time.time())
        remote_addr = request.remote_addr or "unknown"
        rate_key = hmac.new(
            str(app.config["SECRET_KEY"]).encode("utf-8"),
            remote_addr.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        db = get_db()
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "DELETE FROM login_attempts WHERE attempted_at < ?",
            (now - LOGIN_RATE_WINDOW_SECONDS,),
        )
        recent = db.execute(
            """
            SELECT COUNT(*) AS attempt_count, MIN(attempted_at) AS oldest_attempt
            FROM login_attempts
            WHERE ip_hash = ? AND attempted_at >= ?
            """,
            (rate_key, now - LOGIN_RATE_WINDOW_SECONDS),
        ).fetchone()
        if recent["attempt_count"] >= LOGIN_RATE_LIMIT:
            retry_after = max(
                1,
                recent["oldest_attempt"] + LOGIN_RATE_WINDOW_SECONDS - now,
            )
            db.commit()
            response = jsonify(
                message="Too many login attempts. Please try again later."
            )
            response.headers["Retry-After"] = str(retry_after)
            return response, 429
        db.commit()

        normalized_id = identifier.strip().lower()
        if role_mode == "staff":
            row = db.execute(
                """
                SELECT id, role, username_or_email, student_id, full_name, section_id,
                       password_hash
                FROM users
                WHERE lower(role) IN ('admin', 'teacher', 'instructor')
                  AND lower(coalesce(username_or_email, '')) = ?
                LIMIT 1
                """,
                (normalized_id,),
            ).fetchone()
        else:
            row = db.execute(
                """
                SELECT id, role, username_or_email, student_id, full_name, section_id,
                       password_hash
                FROM users
                WHERE lower(role) = 'student'
                  AND lower(coalesce(student_id, '')) = ?
                LIMIT 1
                """,
                (normalized_id,),
            ).fetchone()

        if row is None or not verify_password(password, row["password_hash"]):
            pending = None
            if role_mode == "staff":
                pending = db.execute(
                    """
                    SELECT password_hash FROM instructor_signup_requests
                    WHERE status = 'pending' AND lower(email) = ?
                    """,
                    (normalized_id,),
                ).fetchone()
            db.execute(
                "INSERT INTO login_attempts (ip_hash, attempted_at) VALUES (?, ?)",
                (rate_key, now),
            )
            db.commit()
            if pending and verify_password(password, pending["password_hash"]):
                return (
                    jsonify(
                        message="Your instructor account request is awaiting administrator approval."
                    ),
                    403,
                )
            app.logger.info("Rejected portal login")
            return jsonify(message="Invalid credentials."), 401

        db.execute("DELETE FROM login_attempts WHERE ip_hash = ?", (rate_key,))
        db.commit()
        section = db.execute(
            "SELECT code FROM sections WHERE id = ?", (row["section_id"],)
        ).fetchone()
        csrf = secrets.token_urlsafe(32)
        session_id = secrets.token_urlsafe(32)
        db.execute("DELETE FROM active_sessions WHERE expires_at <= ?", (now,))
        db.execute(
            "INSERT INTO active_sessions (session_id, user_id, expires_at) VALUES (?, ?, ?)",
            (
                session_id,
                row["id"],
                now + int(app.permanent_session_lifetime.total_seconds()),
            ),
        )
        db.commit()
        session.clear()
        session.permanent = True
        session["csrf_token"] = csrf
        session["user_id"] = row["id"]
        session["session_id"] = session_id
        public_user = _public_user(
            {
                "id": row["id"],
                "role": row["role"],
                "student_id": row["student_id"],
                "full_name": row["full_name"],
                "section_id": row["section_id"],
                "section_code": section["code"] if section else None,
            }
        )
        return jsonify(user=public_user, csrfToken=csrf)

    @app.post("/api/auth/logout")
    def logout():
        session_id = session.get("session_id")
        if session_id:
            db = get_db()
            db.execute(
                "DELETE FROM active_sessions WHERE session_id = ?", (session_id,)
            )
            db.commit()
        session.clear()
        csrf = secrets.token_urlsafe(32)
        session["csrf_token"] = csrf
        return jsonify(ok=True, csrfToken=csrf)

    @app.get("/api/auth/me")
    def current_user():
        return jsonify(user=g.user)

    @app.get("/api/teacher/overview")
    @require_role("teacher", "admin")
    def teacher_overview():
        db = get_db()
        sections = [
            dict(row)
            for row in db.execute(
                "SELECT id, code, term FROM sections ORDER BY id"
            ).fetchall()
        ]
        subjects = [
            {
                "id": row["id"],
                "code": row["code"],
                "title": row["title"],
                "sectionId": row["section_id"],
            }
            for row in db.execute(
                "SELECT id, code, title, section_id FROM subjects ORDER BY id"
            ).fetchall()
        ]
        students = [
            {
                "id": row["id"],
                "studentId": row["student_id"],
                "fullName": row["full_name"],
                "sectionId": row["section_id"],
                "sectionCode": row["section_code"],
            }
            for row in db.execute(
                """
                SELECT u.id, u.student_id, u.full_name, u.section_id,
                       s.code AS section_code
                FROM users AS u
                LEFT JOIN sections AS s ON s.id = u.section_id
                WHERE lower(u.role) = 'student'
                ORDER BY u.id
                """
            ).fetchall()
        ]
        grades = []
        rows = db.execute(
            """
            SELECT g.id, g.student_user_id, u.student_id, u.full_name,
                   sec.code AS section_code, g.subject_id, sub.code AS subject_code,
                   sub.title AS subject_title, g.quiz_scores, g.activity_scores,
                   g.drop_lowest_quiz, g.midterm_grade, g.final_grade
            FROM grades AS g
            JOIN users AS u ON u.id = g.student_user_id
            JOIN subjects AS sub ON sub.id = g.subject_id
            LEFT JOIN sections AS sec ON sec.id = u.section_id
            ORDER BY g.id
            """
        ).fetchall()
        for row in rows:
            quiz_scores = json.loads(row["quiz_scores"])
            activity_scores = json.loads(row["activity_scores"])
            quiz_avg, activity_avg, grade_percent = compute_grade(
                quiz_scores,
                activity_scores,
                row["midterm_grade"],
                row["final_grade"],
                bool(row["drop_lowest_quiz"]),
            )
            grades.append(
                {
                    "id": row["id"],
                    "studentUserId": row["student_user_id"],
                    "studentCode": row["student_id"] or "",
                    "studentName": row["full_name"] or "",
                    "sectionCode": row["section_code"] or "",
                    "subjectId": row["subject_id"],
                    "subjectCode": row["subject_code"] or "",
                    "subjectTitle": row["subject_title"] or "",
                    "quizScores": quiz_scores,
                    "activityScores": activity_scores,
                    "dropLowestQuiz": bool(row["drop_lowest_quiz"]),
                    "quizAvg": quiz_avg,
                    "activityAvg": activity_avg,
                    "midtermGrade": row["midterm_grade"],
                    "finalGrade": row["final_grade"],
                    "gradePercent": grade_percent,
                    "equivalent": to_equivalent(grade_percent),
                    "remarks": to_remark(grade_percent),
                }
            )
        return jsonify(sections=sections, subjects=subjects, students=students, grades=grades)

    @app.post("/api/teacher/sections")
    @require_role("teacher", "admin")
    def create_section():
        body = _json_body()
        code = body.get("code")
        term = body.get("term")
        if not isinstance(code, str) or not code.strip() or not isinstance(
            term, str
        ) or not term.strip():
            return jsonify(message="Section code and term are required."), 400
        code, term = code.strip(), term.strip()
        if len(code) > 80 or len(term) > 120:
            return jsonify(message="Section code or term is too long."), 400
        db = get_db()
        cursor = db.execute(
            "INSERT INTO sections (code, term) VALUES (?, ?)", (code, term)
        )
        db.commit()
        return jsonify(section={"id": cursor.lastrowid, "code": code, "term": term}), 201

    @app.post("/api/teacher/subjects")
    @require_role("teacher", "admin")
    def create_subject():
        body = _json_body()
        code, title = body.get("code"), body.get("title")
        section_value = body.get("sectionId")
        section_id = _optional_id(section_value)
        if not isinstance(code, str) or not code.strip() or not isinstance(
            title, str
        ) or not title.strip():
            return jsonify(message="Subject code and title are required."), 400
        if section_value not in (None, "") and section_id is None:
            return jsonify(message="A valid section is required."), 400
        code, title = code.strip(), title.strip()
        if len(code) > 80 or len(title) > 200:
            return jsonify(message="Subject code or title is too long."), 400
        db = get_db()
        if section_id is not None and not db.execute(
            "SELECT 1 FROM sections WHERE id = ?", (section_id,)
        ).fetchone():
            return jsonify(message="Referenced section does not exist."), 404
        cursor = db.execute(
            "INSERT INTO subjects (code, title, section_id) VALUES (?, ?, ?)",
            (code, title, section_id),
        )
        db.commit()
        return (
            jsonify(
                subject={
                    "id": cursor.lastrowid,
                    "code": code,
                    "title": title,
                    "sectionId": section_id,
                }
            ),
            201,
        )

    @app.post("/api/teacher/students")
    @require_role("teacher", "admin")
    def save_student():
        body = _json_body()
        student_id = body.get("studentId")
        full_name = body.get("fullName")
        password = body.get("password")
        section_value = body.get("sectionId")
        section_id = _optional_id(section_value)
        if (
            not isinstance(student_id, str)
            or not student_id.strip()
            or not isinstance(full_name, str)
            or not full_name.strip()
            or not isinstance(password, str)
            or len(password) < 8
        ):
            return (
                jsonify(
                    message="Student ID, full name, and a password of at least 8 characters are required."
                ),
                400,
            )
        if len(student_id.strip()) > 80 or len(full_name.strip()) > 160 or len(password) > 1024:
            return jsonify(message="Student details exceed the allowed length."), 400
        if section_value not in (None, "") and section_id is None:
            return jsonify(message="A valid section is required."), 400

        student_id, full_name = student_id.strip(), full_name.strip()
        db = get_db()
        if section_id is not None and not db.execute(
            "SELECT 1 FROM sections WHERE id = ?", (section_id,)
        ).fetchone():
            return jsonify(message="Referenced section does not exist."), 404
        existing = db.execute(
            """
            SELECT id FROM users
            WHERE lower(role) = 'student' AND lower(coalesce(student_id, '')) = ?
            LIMIT 1
            """,
            (student_id.lower(),),
        ).fetchone()
        password_hash = hash_password(password)
        if existing:
            db.execute(
                """
                UPDATE users
                SET full_name = ?, section_id = ?, password_hash = ?
                WHERE id = ?
                """,
                (full_name, section_id, password_hash, existing["id"]),
            )
            db.execute(
                "DELETE FROM active_sessions WHERE user_id = ?", (existing["id"],)
            )
            db.commit()
            return jsonify(
                id=existing["id"], studentId=student_id, fullName=full_name
            )

        cursor = db.execute(
            """
            INSERT INTO users
                (role, username_or_email, student_id, full_name, section_id, password_hash)
            VALUES ('student', NULL, ?, ?, ?, ?)
            """,
            (student_id, full_name, section_id, password_hash),
        )
        db.commit()
        return (
            jsonify(id=cursor.lastrowid, studentId=student_id, fullName=full_name),
            201,
        )

    @app.post("/api/auth/instructor-signup")
    def signup_instructor_account():
        now = int(time.time())
        remote_addr = request.remote_addr or "unknown"
        rate_key = hmac.new(
            str(app.config["SECRET_KEY"]).encode("utf-8"),
            remote_addr.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        db = get_db()
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "DELETE FROM instructor_signup_attempts WHERE attempted_at < ?",
            (now - LOGIN_RATE_WINDOW_SECONDS,),
        )
        recent = db.execute(
            """
            SELECT COUNT(*) AS attempt_count, MIN(attempted_at) AS oldest_attempt
            FROM instructor_signup_attempts
            WHERE ip_hash = ? AND attempted_at >= ?
            """,
            (rate_key, now - LOGIN_RATE_WINDOW_SECONDS),
        ).fetchone()
        if recent["attempt_count"] >= INSTRUCTOR_SIGNUP_RATE_LIMIT:
            retry_after = max(
                1,
                recent["oldest_attempt"] + LOGIN_RATE_WINDOW_SECONDS - now,
            )
            db.commit()
            response = jsonify(
                message="Too many instructor account requests. Please try again later."
            )
            response.headers["Retry-After"] = str(retry_after)
            return response, 429
        db.execute(
            "INSERT INTO instructor_signup_attempts (ip_hash, attempted_at) VALUES (?, ?)",
            (rate_key, now),
        )
        db.commit()

        values = _instructor_account_values(_json_body())
        if values is None:
            return (
                jsonify(
                    message="Enter a valid email, full name, and password between 8 and 1024 characters."
                ),
                400,
            )
        email, full_name, password = values
        db.execute("BEGIN IMMEDIATE")
        if db.execute(
            """
            SELECT 1 FROM users
            WHERE lower(coalesce(username_or_email, '')) = ?
            LIMIT 1
            """,
            (email,),
        ).fetchone():
            db.rollback()
            return jsonify(message="An account already uses that email address."), 409

        existing_request = db.execute(
            """
            SELECT id, status FROM instructor_signup_requests
            WHERE lower(email) = ?
            """,
            (email,),
        ).fetchone()
        if existing_request and existing_request["status"] == "pending":
            db.rollback()
            return jsonify(message="An instructor account request is already pending."), 409

        if existing_request:
            db.execute(
                """
                UPDATE instructor_signup_requests
                SET full_name = ?, password_hash = ?, requested_at = ?,
                    status = 'pending', reviewed_at = NULL, reviewed_by = NULL
                WHERE id = ?
                """,
                (full_name, hash_password(password), now, existing_request["id"]),
            )
        else:
            db.execute(
                """
                INSERT INTO instructor_signup_requests
                    (email, full_name, password_hash, requested_at)
                VALUES (?, ?, ?, ?)
                """,
                (email, full_name, hash_password(password), now),
            )
        db.commit()
        return (
            jsonify(
                email=email,
                fullName=full_name,
                message="Instructor account request submitted. You can sign in after an administrator approves it.",
            ),
            201,
        )

    @app.post("/api/teacher/instructors")
    @require_role("admin")
    def create_instructor():
        values = _instructor_account_values(_json_body())
        if values is None:
            return (
                jsonify(
                    message="Enter a valid email, full name, and password between 8 and 1024 characters."
                ),
                400,
            )
        email, full_name, password = values
        password_hash = hash_password(password)
        db = get_db()
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            """
            SELECT 1 FROM users
            WHERE lower(coalesce(username_or_email, '')) = ?
            LIMIT 1
            """,
            (email,),
        ).fetchone()
        if existing:
            db.rollback()
            return jsonify(message="An account already uses that email address."), 409

        cursor = db.execute(
            """
            INSERT INTO users
                (role, username_or_email, student_id, full_name, section_id, password_hash)
            VALUES ('teacher', ?, NULL, ?, NULL, ?)
            """,
            (email, full_name, password_hash),
        )
        db.commit()
        return (
            jsonify(
                id=cursor.lastrowid,
                role="teacher",
                email=email,
                fullName=full_name,
            ),
            201,
        )

    @app.get("/api/admin/users")
    @require_role("admin")
    def list_users():
        rows = get_db().execute(
            """
            SELECT id, role, username_or_email, student_id, full_name, section_id
            FROM users
            ORDER BY lower(full_name), id
            """
        ).fetchall()
        return jsonify(
            users=[
                {
                    "id": row["id"],
                    "role": _normalize_role(row["role"]),
                    "email": row["username_or_email"] or "",
                    "studentId": row["student_id"] or "",
                    "fullName": row["full_name"],
                    "sectionId": row["section_id"],
                }
                for row in rows
            ]
        )

    @app.get("/api/admin/instructor-requests")
    @require_role("admin")
    def list_instructor_requests():
        rows = get_db().execute(
            """
            SELECT id, email, full_name, requested_at
            FROM instructor_signup_requests
            WHERE status = 'pending'
            ORDER BY requested_at, id
            """
        ).fetchall()
        return jsonify(
            requests=[
                {
                    "id": row["id"],
                    "email": row["email"],
                    "fullName": row["full_name"],
                    "requestedAt": row["requested_at"],
                }
                for row in rows
            ]
        )

    @app.post("/api/admin/instructor-requests/<int:request_id>/approve")
    @require_role("admin")
    def approve_instructor_request(request_id):
        db = get_db()
        db.execute("BEGIN IMMEDIATE")
        signup = db.execute(
            """
            SELECT id, email, full_name, password_hash
            FROM instructor_signup_requests
            WHERE id = ? AND status = 'pending'
            """,
            (request_id,),
        ).fetchone()
        if signup is None:
            db.rollback()
            return jsonify(message="Pending instructor request not found."), 404
        if db.execute(
            """
            SELECT 1 FROM users
            WHERE lower(coalesce(username_or_email, '')) = ?
            LIMIT 1
            """,
            (signup["email"].lower(),),
        ).fetchone():
            db.rollback()
            return jsonify(message="An account already uses this email address."), 409
        cursor = db.execute(
            """
            INSERT INTO users
                (role, username_or_email, student_id, full_name, section_id, password_hash)
            VALUES ('teacher', ?, NULL, ?, NULL, ?)
            """,
            (signup["email"], signup["full_name"], signup["password_hash"]),
        )
        db.execute(
            """
            UPDATE instructor_signup_requests
            SET status = 'approved', reviewed_at = ?, reviewed_by = ?,
                password_hash = ''
            WHERE id = ?
            """,
            (int(time.time()), g.user["id"], request_id),
        )
        db.commit()
        return jsonify(
            account={
                "id": cursor.lastrowid,
                "role": "teacher",
                "email": signup["email"],
                "fullName": signup["full_name"],
            }
        )

    @app.post("/api/admin/instructor-requests/<int:request_id>/reject")
    @require_role("admin")
    def reject_instructor_request(request_id):
        db = get_db()
        cursor = db.execute(
            """
            DELETE FROM instructor_signup_requests
            WHERE id = ? AND status = 'pending'
            """,
            (request_id,),
        )
        db.commit()
        if cursor.rowcount == 0:
            return jsonify(message="Pending instructor request not found."), 404
        return jsonify(ok=True)

    @app.put("/api/admin/users/<int:user_id>")
    @require_role("admin")
    def update_user(user_id):
        body = _json_body()
        role = body.get("role")
        email = body.get("email", "")
        student_id = body.get("studentId", "")
        full_name = body.get("fullName")
        if (
            not isinstance(role, str)
            or role not in {"admin", "teacher", "student"}
            or not isinstance(email, str)
            or not isinstance(student_id, str)
            or not isinstance(full_name, str)
            or not full_name.strip()
            or len(full_name.strip()) > 160
        ):
            return jsonify(message="Provide a valid role, name, email, and student ID."), 400

        email = email.strip().lower()
        student_id = student_id.strip()
        full_name = full_name.strip()
        if role in {"admin", "teacher"} and (
            len(email) > 254
            or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
        ):
            return jsonify(message="Admin and instructor accounts require a valid email."), 400
        if role == "student" and (
            not student_id or len(student_id) > 80
        ):
            return jsonify(message="Student accounts require a student ID."), 400

        db = get_db()
        db.execute("BEGIN IMMEDIATE")
        target = db.execute(
            "SELECT id, role FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if target is None:
            db.rollback()
            return jsonify(message="Account not found."), 404
        if target["id"] == g.user["id"] and role != target["role"]:
            db.rollback()
            return jsonify(message="You cannot change your own account role."), 400
        if target["role"] == "admin" and role != "admin":
            admin_count = db.execute(
                "SELECT COUNT(*) FROM users WHERE lower(role) = 'admin'"
            ).fetchone()[0]
            if admin_count <= 1:
                db.rollback()
                return jsonify(message="The last administrator cannot be demoted."), 409

        if role in {"admin", "teacher"}:
            duplicate = db.execute(
                """
                SELECT 1 FROM users
                WHERE id != ? AND lower(coalesce(username_or_email, '')) = ?
                LIMIT 1
                """,
                (user_id, email),
            ).fetchone()
            if duplicate:
                db.rollback()
                return jsonify(message="Another account already uses that email."), 409
            stored_email = email
            stored_student_id = None
        else:
            duplicate = db.execute(
                """
                SELECT 1 FROM users
                WHERE id != ? AND lower(role) = 'student'
                  AND lower(coalesce(student_id, '')) = ?
                LIMIT 1
                """,
                (user_id, student_id.lower()),
            ).fetchone()
            if duplicate:
                db.rollback()
                return jsonify(message="Another student account already uses that student ID."), 409
            stored_email = None
            stored_student_id = student_id

        db.execute(
            """
            UPDATE users
            SET role = ?, username_or_email = ?, student_id = ?, full_name = ?
            WHERE id = ?
            """,
            (role, stored_email, stored_student_id, full_name, user_id),
        )
        if target["id"] != g.user["id"]:
            db.execute("DELETE FROM active_sessions WHERE user_id = ?", (user_id,))
        db.commit()
        return jsonify(
            user={
                "id": user_id,
                "role": role,
                "email": stored_email or "",
                "studentId": stored_student_id or "",
                "fullName": full_name,
            }
        )

    @app.delete("/api/admin/users/<int:user_id>")
    @require_role("admin")
    def delete_user(user_id):
        db = get_db()
        db.execute("BEGIN IMMEDIATE")
        target = db.execute(
            "SELECT id, role FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if target is None:
            db.rollback()
            return jsonify(message="Account not found."), 404
        if target["id"] == g.user["id"]:
            db.rollback()
            return jsonify(message="You cannot delete your own account."), 400
        if target["role"] == "admin":
            admin_count = db.execute(
                "SELECT COUNT(*) FROM users WHERE lower(role) = 'admin'"
            ).fetchone()[0]
            if admin_count <= 1:
                db.rollback()
                return jsonify(message="The last administrator cannot be deleted."), 409

        db.execute(
            "DELETE FROM grades WHERE student_user_id = ?", (user_id,)
        )
        db.execute(
            "UPDATE grades SET updated_by = ? WHERE updated_by = ?",
            (g.user["id"], user_id),
        )
        db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        db.commit()
        return jsonify(ok=True)

    @app.put("/api/teacher/grades")
    @require_role("teacher", "admin")
    def save_grade():
        body = _json_body()
        student_id = _optional_id(body.get("studentUserId"))
        subject_id = _optional_id(body.get("subjectId"))
        quiz_scores = _score_list(body.get("quizScores"))
        activity_scores = _score_list(body.get("activityScores"))
        drop_lowest_quiz = body.get("dropLowestQuiz", False)
        midterm = _score(body.get("midtermGrade"))
        final_exam = _score(body.get("finalGrade"))
        if (
            student_id is None
            or subject_id is None
            or quiz_scores is None
            or activity_scores is None
            or not isinstance(drop_lowest_quiz, bool)
            or midterm is None
            or final_exam is None
        ):
            return (
                jsonify(
                    message="Valid student and subject, at least one 0–100 quiz and activity score, and 0–100 midterm and final grades are required."
                ),
                400,
            )

        db = get_db()
        student = db.execute(
            "SELECT 1 FROM users WHERE id = ? AND lower(role) = 'student'",
            (student_id,),
        ).fetchone()
        subject = db.execute(
            "SELECT 1 FROM subjects WHERE id = ?", (subject_id,)
        ).fetchone()
        if not student or not subject:
            return jsonify(message="Referenced student or subject does not exist."), 404

        grade = db.execute(
            "SELECT id FROM grades WHERE student_user_id = ? AND subject_id = ? LIMIT 1",
            (student_id, subject_id),
        ).fetchone()
        if grade:
            grade_id = grade["id"]
            db.execute(
                """
                UPDATE grades
                SET quiz_scores = ?, activity_scores = ?, drop_lowest_quiz = ?,
                    midterm_grade = ?, final_grade = ?, updated_by = ?
                WHERE id = ?
                """,
                (
                    json.dumps(quiz_scores),
                    json.dumps(activity_scores),
                    int(drop_lowest_quiz),
                    midterm,
                    final_exam,
                    g.user["id"],
                    grade_id,
                ),
            )
        else:
            cursor = db.execute(
                """
                INSERT INTO grades
                    (student_user_id, subject_id, quiz_scores, activity_scores,
                     drop_lowest_quiz, midterm_grade, final_grade, updated_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    student_id,
                    subject_id,
                    json.dumps(quiz_scores),
                    json.dumps(activity_scores),
                    int(drop_lowest_quiz),
                    midterm,
                    final_exam,
                    g.user["id"],
                ),
            )
            grade_id = cursor.lastrowid
        db.commit()
        quiz_avg, activity_avg, grade_percent = compute_grade(
            quiz_scores,
            activity_scores,
            midterm,
            final_exam,
            drop_lowest_quiz,
        )
        return jsonify(
            grade={
                "id": grade_id,
                "studentUserId": student_id,
                "subjectId": subject_id,
                "quizScores": quiz_scores,
                "activityScores": activity_scores,
                "dropLowestQuiz": drop_lowest_quiz,
                "quizAvg": quiz_avg,
                "activityAvg": activity_avg,
                "midtermGrade": midterm,
                "finalGrade": final_exam,
                "updatedBy": g.user["id"],
                "gradePercent": grade_percent,
                "equivalent": to_equivalent(grade_percent),
                "remarks": to_remark(grade_percent),
            }
        )

    @app.get("/api/student/portal")
    @require_role("student")
    def student_portal():
        rows = get_db().execute(
            """
            SELECT g.subject_id, sub.code AS subject_code, sub.title AS subject_title,
                   g.quiz_scores, g.activity_scores, g.drop_lowest_quiz,
                   g.midterm_grade, g.final_grade
            FROM grades AS g
            JOIN subjects AS sub ON sub.id = g.subject_id
            WHERE g.student_user_id = ?
            ORDER BY g.id
            """,
            (g.user["id"],),
        ).fetchall()
        grades = []
        for row in rows:
            quiz_scores = json.loads(row["quiz_scores"])
            activity_scores = json.loads(row["activity_scores"])
            quiz_avg, activity_avg, grade_percent = compute_grade(
                quiz_scores,
                activity_scores,
                row["midterm_grade"],
                row["final_grade"],
                bool(row["drop_lowest_quiz"]),
            )
            grades.append(
                {
                    "subjectId": row["subject_id"],
                    "subjectCode": row["subject_code"] or "",
                    "subjectTitle": row["subject_title"] or "",
                    "quizAvg": quiz_avg,
                    "activityAvg": activity_avg,
                    "midtermGrade": row["midterm_grade"],
                    "finalGrade": row["final_grade"],
                    "gradePercent": grade_percent,
                    "equivalent": to_equivalent(grade_percent),
                    "remarks": to_remark(grade_percent),
                }
            )
        return jsonify(grades=grades)

    @app.errorhandler(413)
    def request_too_large(_error):
        return jsonify(message="Request body is too large."), 413

    @app.cli.command("create-teacher")
    def create_teacher():
        """Create the first teacher account using BOOTSTRAP_TEACHER_PASSWORD."""
        email = os.getenv("BOOTSTRAP_TEACHER_EMAIL", "").strip()
        full_name = os.getenv("BOOTSTRAP_TEACHER_NAME", "").strip()
        password = os.getenv("BOOTSTRAP_TEACHER_PASSWORD", "")
        if not email or not full_name or len(password) < 8:
            raise click.ClickException(
                "Set BOOTSTRAP_TEACHER_EMAIL, BOOTSTRAP_TEACHER_NAME, and "
                "BOOTSTRAP_TEACHER_PASSWORD (at least 8 characters) before running."
            )
        db = _connect_database(app.config["DATABASE"])
        try:
            exists = db.execute(
                """
                SELECT 1 FROM users
                WHERE lower(coalesce(username_or_email, '')) = ?
                """,
                (email.lower(),),
            ).fetchone()
            if exists:
                raise click.ClickException("An account already uses that email address.")
            db.execute(
                """
                INSERT INTO users
                    (role, username_or_email, student_id, full_name, section_id, password_hash)
                VALUES ('teacher', ?, NULL, ?, NULL, ?)
                """,
                (email, full_name, hash_password(password)),
            )
            db.commit()
        finally:
            db.close()
        print("Teacher account created.")

    @app.cli.command("promote-admin")
    @click.argument("email")
    def promote_admin(email):
        """Promote an existing instructor account and securely reset its password."""
        normalized_email = email.strip().lower()
        password = click.prompt(
            "New admin password",
            hide_input=True,
            confirmation_prompt=True,
        )
        if len(password) < 8 or len(password) > 1024:
            raise click.ClickException(
                "Password must be between 8 and 1024 characters."
            )
        db = _connect_database(app.config["DATABASE"])
        try:
            db.execute("BEGIN IMMEDIATE")
            account = db.execute(
                """
                SELECT id, role FROM users
                WHERE lower(coalesce(username_or_email, '')) = ?
                """,
                (normalized_email,),
            ).fetchone()
            if account is None or account["role"] not in {"teacher", "admin", "instructor"}:
                db.rollback()
                raise click.ClickException(
                    "No existing instructor account uses that email."
                )
            db.execute(
                "UPDATE users SET role = 'admin', password_hash = ? WHERE id = ?",
                (hash_password(password), account["id"]),
            )
            db.execute(
                "DELETE FROM active_sessions WHERE user_id = ?", (account["id"],)
            )
            db.commit()
        finally:
            db.close()
        print("Administrator account updated. Sign in with the new password.")

    return app


def get_db():
    if "db" not in g:
        g.db = _connect_database(current_app.config["DATABASE"])
    return g.db


app = create_app()
