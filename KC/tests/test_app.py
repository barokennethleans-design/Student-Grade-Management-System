import re
import sqlite3

import pytest

from app import create_app, hash_password, round_to_two


@pytest.fixture
def application(tmp_path):
    database = tmp_path / "database.sqlite"
    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret-key",
            "DATABASE": str(database),
            "SESSION_COOKIE_SECURE": False,
        }
    )
    with app.app_context():
        from app import get_db

        db = get_db()
        section_id = db.execute("SELECT id FROM sections ORDER BY id LIMIT 1").fetchone()["id"]
        subject_id = db.execute("SELECT id FROM subjects ORDER BY id LIMIT 1").fetchone()["id"]
        db.execute(
            """
            INSERT INTO users
                (role, username_or_email, student_id, full_name, section_id, password_hash)
            VALUES ('teacher', ?, NULL, ?, NULL, ?)
            """,
            ("teacher@example.test", "Test Teacher", hash_password("TeacherPass123!")),
        )
        db.commit()
        app.config["TEST_SECTION_ID"] = section_id
        app.config["TEST_SUBJECT_ID"] = subject_id
    yield app


@pytest.fixture
def client(application):
    return application.test_client()


def csrf_token(client):
    response = client.get("/")
    assert response.status_code == 200
    match = re.search(
        r'<meta name="csrf-token" content="([^"]+)"',
        response.get_data(as_text=True),
    )
    assert match
    return match.group(1)


def login(client, token, role_mode, identifier, password):
    return client.post(
        "/api/auth/login",
        json={
            "roleMode": role_mode,
            "identifier": identifier,
            "password": password,
        },
        headers={"X-CSRF-Token": token},
    )


def test_home_page_sets_csrf_and_security_headers(client):
    response = client.get("/")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Welcome to Student Grade Management System" in html
    assert 'id="app-interface" class="hidden" aria-hidden="true"' in html
    assert 'id="enter-app-btn"' in html
    assert 'id="portal-login-screen" class="login-screen hidden"' in html
    assert "Back to Dashboard" in html
    assert "Class Record Calculator" in html
    assert 'id="instructor-account-form"' in html
    assert 'id="open-instructor-signup-btn"' in html
    assert 'id="instructor-signup-form"' in html
    assert 'id="instructor-requests-tbody"' in html
    assert "Python / Flask backend" in html
    assert "nonce-" in response.headers["Content-Security-Policy"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert re.search(r'<meta name="csrf-token" content="[^"]+"', html)


def test_teacher_manages_student_sections_subjects_and_grades(client, application):
    token = csrf_token(client)
    response = login(client, token, "staff", "TEACHER@example.test", "TeacherPass123!")
    assert response.status_code == 200
    assert response.json["user"]["role"] == "teacher"
    initial_token = token
    token = response.json["csrfToken"]
    assert "mco2_session" in response.headers.get("Set-Cookie", "")
    assert token != initial_token
    assert client.post(
        "/api/teacher/sections",
        json={"code": "invalid", "term": "invalid"},
        headers={"X-CSRF-Token": initial_token},
    ).status_code == 403

    section = client.post(
        "/api/teacher/sections",
        json={"code": "CpE-2B", "term": "2nd Sem 2026-2027"},
        headers={"X-CSRF-Token": token},
    )
    assert section.status_code == 201
    section_id = section.json["section"]["id"]

    subject = client.post(
        "/api/teacher/subjects",
        json={"code": "CPE202", "title": "Data Structures", "sectionId": section_id},
        headers={"X-CSRF-Token": token},
    )
    assert subject.status_code == 201
    subject_id = subject.json["subject"]["id"]

    student = client.post(
        "/api/teacher/students",
        json={
            "studentId": "2026-00202",
            "fullName": "Test Student",
            "sectionId": section_id,
            "password": "StudentPass123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert student.status_code == 201
    student_id = student.json["id"]

    grade = client.put(
        "/api/teacher/grades",
        json={
            "studentUserId": student_id,
            "subjectId": subject_id,
            "prelimGrade": 86,
            "midtermGrade": 88,
            "finalGrade": 90,
        },
        headers={"X-CSRF-Token": token},
    )
    assert grade.status_code == 200
    assert grade.json["grade"]["gradePercent"] == 88.3
    assert grade.json["grade"]["equivalent"] == "1.75"

    overview = client.get("/api/teacher/overview")
    assert overview.status_code == 200
    assert len(overview.json["students"]) == 1
    assert len(overview.json["grades"]) == 1
    assert overview.json["grades"][0]["studentCode"] == "2026-00202"

    # Verify an update replaces the existing student/subject grade record.
    updated = client.put(
        "/api/teacher/grades",
        json={
            "studentUserId": student_id,
            "subjectId": subject_id,
            "prelimGrade": 90,
            "midtermGrade": 90,
            "finalGrade": 90,
        },
        headers={"X-CSRF-Token": token},
    )
    assert updated.status_code == 200
    with sqlite3.connect(application.config["DATABASE"]) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM grades WHERE student_user_id = ? AND subject_id = ?",
            (student_id, subject_id),
        ).fetchone()[0] == 1


def test_teacher_can_create_instructor_accounts(client, application):
    token = csrf_token(client)
    authenticated = login(
        client, token, "staff", "teacher@example.test", "TeacherPass123!"
    )
    assert authenticated.status_code == 200
    token = authenticated.json["csrfToken"]

    created = client.post(
        "/api/teacher/instructors",
        json={
            "email": "  Second.Teacher@example.test ",
            "fullName": "Second Teacher",
            "password": "SecureTeacherPass123!",
            "role": "admin",
        },
        headers={"X-CSRF-Token": token},
    )
    assert created.status_code == 201
    assert created.json["id"] > 0
    assert created.json["role"] == "teacher"
    assert created.json["email"] == "second.teacher@example.test"
    assert created.json["fullName"] == "Second Teacher"
    assert "password" not in created.json

    with sqlite3.connect(application.config["DATABASE"]) as db:
        row = db.execute(
            "SELECT role, username_or_email, password_hash FROM users WHERE id = ?",
            (created.json["id"],),
        ).fetchone()
    assert row[0:2] == ("teacher", "second.teacher@example.test")
    from app import verify_password

    assert verify_password("SecureTeacherPass123!", row[2])

    duplicate = client.post(
        "/api/teacher/instructors",
        json={
            "email": "SECOND.TEACHER@example.test",
            "fullName": "Duplicate Teacher",
            "password": "SecureTeacherPass123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert duplicate.status_code == 409

    invalid = client.post(
        "/api/teacher/instructors",
        json={
            "email": "not-an-email",
            "fullName": "Invalid Teacher",
            "password": "short",
        },
        headers={"X-CSRF-Token": token},
    )
    assert invalid.status_code == 400

    second_client = application.test_client()
    second_token = csrf_token(second_client)
    second_login = login(
        second_client,
        second_token,
        "staff",
        "second.teacher@example.test",
        "SecureTeacherPass123!",
    )
    assert second_login.status_code == 200
    assert second_login.json["user"]["role"] == "teacher"


def test_instructor_signup_requests_require_staff_approval(client, application):
    token = csrf_token(client)
    first_request = client.post(
        "/api/auth/instructor-requests",
        json={
            "email": "new.instructor@example.test",
            "fullName": "New Instructor",
            "password": "NewInstructorPass123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert first_request.status_code == 202
    assert "after an instructor approves it" in first_request.json["message"]
    assert client.get("/api/teacher/instructor-requests").status_code == 401

    second_request = client.post(
        "/api/auth/instructor-requests",
        json={
            "email": "rejected.instructor@example.test",
            "fullName": "Rejected Instructor",
            "password": "RejectedInstructorPass123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert second_request.status_code == 202

    duplicate = client.post(
        "/api/auth/instructor-requests",
        json={
            "email": "NEW.INSTRUCTOR@example.test",
            "fullName": "Duplicate Instructor",
            "password": "AnotherInstructorPass123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert duplicate.status_code == 409

    with sqlite3.connect(application.config["DATABASE"]) as db:
        pending = db.execute(
            """
            SELECT email, password_hash FROM instructor_signup_requests
            WHERE email = ?
            """,
            ("new.instructor@example.test",),
        ).fetchone()
        assert db.execute(
            "SELECT COUNT(*) FROM users WHERE username_or_email = ?",
            ("new.instructor@example.test",),
        ).fetchone()[0] == 0
    from app import verify_password

    assert pending[0] == "new.instructor@example.test"
    assert "NewInstructorPass123!" not in pending[1]
    assert verify_password("NewInstructorPass123!", pending[1])

    authenticated = login(
        client, token, "staff", "teacher@example.test", "TeacherPass123!"
    )
    assert authenticated.status_code == 200
    token = authenticated.json["csrfToken"]
    requests = client.get("/api/teacher/instructor-requests")
    assert requests.status_code == 200
    assert [item["email"] for item in requests.json["requests"]] == [
        "new.instructor@example.test",
        "rejected.instructor@example.test",
    ]
    assert all(
        "password" not in item and "passwordHash" not in item
        for item in requests.json["requests"]
    )

    first_request_id = requests.json["requests"][0]["id"]
    approved = client.post(
        f"/api/teacher/instructor-requests/{first_request_id}/approve",
        headers={"X-CSRF-Token": token},
    )
    assert approved.status_code == 201
    assert approved.json["role"] == "teacher"
    duplicate_approval = client.post(
        f"/api/teacher/instructor-requests/{first_request_id}/approve",
        headers={"X-CSRF-Token": token},
    )
    assert duplicate_approval.status_code == 404

    second_request_id = requests.json["requests"][1]["id"]
    rejected = client.post(
        f"/api/teacher/instructor-requests/{second_request_id}/reject",
        headers={"X-CSRF-Token": token},
    )
    assert rejected.status_code == 200

    with sqlite3.connect(application.config["DATABASE"]) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM instructor_signup_requests"
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT COUNT(*) FROM users WHERE username_or_email = ?",
            ("new.instructor@example.test",),
        ).fetchone()[0] == 1
        assert db.execute(
            "SELECT COUNT(*) FROM users WHERE username_or_email = ?",
            ("rejected.instructor@example.test",),
        ).fetchone()[0] == 0

    new_instructor = application.test_client()
    new_token = csrf_token(new_instructor)
    new_login = login(
        new_instructor,
        new_token,
        "staff",
        "new.instructor@example.test",
        "NewInstructorPass123!",
    )
    assert new_login.status_code == 200


def test_instructor_signup_requests_are_rate_limited(client):
    token = csrf_token(client)
    for _ in range(5):
        response = client.post(
            "/api/auth/instructor-requests",
            json={
                "email": "invalid",
                "fullName": "Invalid Request",
                "password": "LongEnoughPassword123!",
            },
            headers={"X-CSRF-Token": token},
        )
        assert response.status_code == 400

    limited = client.post(
        "/api/auth/instructor-requests",
        json={
            "email": "later@example.test",
            "fullName": "Later Request",
            "password": "LongEnoughPassword123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) > 0


def test_student_only_sees_own_grades_and_cannot_use_teacher_api(client):
    token = csrf_token(client)
    teacher_login = login(
        client, token, "staff", "teacher@example.test", "TeacherPass123!"
    )
    assert teacher_login.status_code == 200
    token = teacher_login.json["csrfToken"]
    student = client.post(
        "/api/teacher/students",
        json={
            "studentId": "2026-00101",
            "fullName": "Portal Student",
            "sectionId": None,
            "password": "StudentPass123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert student.status_code == 201
    student_user_id = student.json["id"]

    portal_login = client.post(
        "/api/auth/logout", headers={"X-CSRF-Token": token}
    )
    assert portal_login.status_code == 200
    token = portal_login.json["csrfToken"]
    response = login(
        client, token, "student", "2026-00101", "StudentPass123!"
    )
    assert response.status_code == 200
    assert response.json["user"]["role"] == "student"
    assert response.json["user"]["id"] == student_user_id
    assert client.get("/api/teacher/overview").status_code == 403
    assert client.get("/api/teacher/instructor-requests").status_code == 403
    create_instructor = client.post(
        "/api/teacher/instructors",
        json={
            "email": "another.teacher@example.test",
            "fullName": "Another Teacher",
            "password": "TeacherPassword123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert create_instructor.status_code == 403
    assert client.post(
        "/api/teacher/instructor-requests/1/approve",
        headers={"X-CSRF-Token": token},
    ).status_code == 403
    assert client.get("/api/student/portal").json == {"grades": []}


def test_logout_revokes_server_side_session(client):
    token = csrf_token(client)
    response = login(
        client, token, "staff", "teacher@example.test", "TeacherPass123!"
    )
    assert response.status_code == 200
    token = response.json["csrfToken"]
    cookie = client.get_cookie("mco2_session")
    assert cookie is not None

    logout = client.post("/api/auth/logout", headers={"X-CSRF-Token": token})
    assert logout.status_code == 200
    client.set_cookie("mco2_session", cookie.value)

    assert client.get("/api/auth/me").json == {"user": None}


def test_expired_session_is_invalidated_without_bypassing_csrf(
    client, application
):
    token = csrf_token(client)
    assert (
        login(client, token, "staff", "teacher@example.test", "TeacherPass123!").status_code
        == 200
    )
    with client.session_transaction() as session:
        session_id = session["session_id"]
    with sqlite3.connect(application.config["DATABASE"]) as db:
        db.execute(
            "UPDATE active_sessions SET expires_at = 0 WHERE session_id = ?",
            (session_id,),
        )

    assert client.get("/api/auth/me").json == {"user": None}
    assert client.post("/api/auth/logout").status_code == 403


def test_https_cookie_configuration_adds_secure_flag(tmp_path):
    application = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "secure-cookie-test",
            "DATABASE": str(tmp_path / "secure.sqlite"),
            "SESSION_COOKIE_SECURE": True,
        }
    )
    response = application.test_client().get("/")
    assert "Secure" in response.headers["Set-Cookie"]


def test_api_requires_authentication_csrf_and_valid_grade_values(client):
    token = csrf_token(client)
    assert client.get("/api/teacher/overview").status_code == 401
    assert client.post("/api/auth/login", json={}).status_code == 403
    response = login(client, token, "staff", "teacher@example.test", "wrong")
    assert response.status_code == 401
    authenticated = login(
        client, token, "staff", "teacher@example.test", "TeacherPass123!"
    )
    assert authenticated.status_code == 200
    token = authenticated.json["csrfToken"]

    invalid_grade = client.put(
        "/api/teacher/grades",
        json={
            "studentUserId": 1,
            "subjectId": 1,
            "prelimGrade": 101,
            "midtermGrade": 88,
            "finalGrade": 90,
        },
        headers={"X-CSRF-Token": token},
    )
    assert invalid_grade.status_code == 400


def test_login_is_rate_limited_per_client_address(client):
    token = csrf_token(client)
    for _ in range(10):
        response = login(
            client, token, "staff", "teacher@example.test", "wrong-password"
        )
        assert response.status_code == 401

    limited = login(
        client, token, "staff", "teacher@example.test", "TeacherPass123!"
    )
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) > 0


def test_teacher_bootstrap_requires_explicit_environment_credentials(
    application, monkeypatch
):
    for key in (
        "BOOTSTRAP_TEACHER_EMAIL",
        "BOOTSTRAP_TEACHER_NAME",
        "BOOTSTRAP_TEACHER_PASSWORD",
    ):
        monkeypatch.delenv(key, raising=False)
    runner = application.test_cli_runner()
    missing_credentials = runner.invoke(args=["create-teacher"])
    assert missing_credentials.exit_code != 0

    monkeypatch.setenv("BOOTSTRAP_TEACHER_EMAIL", "first.teacher@example.test")
    monkeypatch.setenv("BOOTSTRAP_TEACHER_NAME", "First Teacher")
    monkeypatch.setenv("BOOTSTRAP_TEACHER_PASSWORD", "SecureTeacherPass123!")
    created = runner.invoke(args=["create-teacher"])
    assert created.exit_code == 0
    assert "SecureTeacherPass123!" not in created.output

    with sqlite3.connect(application.config["DATABASE"]) as db:
        row = db.execute(
            "SELECT role, password_hash FROM users WHERE username_or_email = ?",
            ("first.teacher@example.test",),
        ).fetchone()
    assert row[0] == "teacher"
    from app import verify_password

    assert verify_password("SecureTeacherPass123!", row[1])


def test_database_initialization_is_idempotent(application):
    with sqlite3.connect(application.config["DATABASE"]) as db:
        original_sections = db.execute("SELECT id, code, term FROM sections").fetchall()
        original_subjects = db.execute(
            "SELECT id, code, title, section_id FROM subjects"
        ).fetchall()

    create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "another-test-secret",
            "DATABASE": application.config["DATABASE"],
        }
    )

    with sqlite3.connect(application.config["DATABASE"]) as db:
        assert db.execute("SELECT id, code, term FROM sections").fetchall() == original_sections
        assert db.execute(
            "SELECT id, code, title, section_id FROM subjects"
        ).fetchall() == original_subjects


def test_startup_backs_up_existing_database_before_additive_schema(tmp_path):
    database = tmp_path / "preexisting.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE sections (id INTEGER PRIMARY KEY, code TEXT NOT NULL, term TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO sections (id, code, term) VALUES (7, 'CpE-7A', 'Existing term')"
        )

    create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "backup-test-secret",
            "DATABASE": str(database),
        }
    )

    backup = sqlite3.connect(str(database) + ".pre-flask-migration.bak")
    try:
        assert backup.execute(
            "SELECT id, code, term FROM sections"
        ).fetchone() == (7, "CpE-7A", "Existing term")
        assert backup.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = 'login_attempts'"
        ).fetchone()[0] == 0
    finally:
        backup.close()


def test_grade_rounding_matches_javascript_math_round():
    assert round_to_two(1.125) == 1.13