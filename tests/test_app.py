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
        db.execute(
            """
            INSERT INTO users
                (role, username_or_email, student_id, full_name, section_id, password_hash)
            VALUES ('admin', ?, NULL, ?, NULL, ?)
            """,
            ("admin@example.test", "Test Admin", hash_password("AdminPass123!")),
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
    assert 'id="admin-users-panel"' in html
    assert "Create Instructor Account" in html
    assert 'id="instructor-signup-form"' in html
    assert html.count('data-password-confirmation>') == 3
    assert html.count('class="password-toggle"') == 7
    for confirmation_id in (
        "acct-password-confirm",
        "instructor-password-confirm",
        "signup-instructor-password-confirm",
    ):
        assert f'id="{confirmation_id}" data-password-confirm' in html
    assert "Passwords do not match." in html
    assert "An administrator must approve your request before you can sign in." in html
    assert "Pending Instructor Account Requests" in html
    assert html.index('id="admin-users-panel"') < html.index('id="view-student"')
    assert html.index('id="admin-requests-tbody"') > html.index('id="admin-users-panel"')
    assert 'id="calculator-workspace" class="main-grid hidden"' in html
    assert 'id="nav-calculator-tab"' in html
    assert "Prelim Grade" not in html
    assert "Quiz Avg" in html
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
            "quizScores": "86, 90, 82",
            "activityScores": "90, 94",
            "dropLowestQuiz": True,
            "midtermGrade": 88,
            "finalGrade": 90,
        },
        headers={"X-CSRF-Token": token},
    )
    assert grade.status_code == 200
    assert grade.json["grade"]["quizAvg"] == 88
    assert grade.json["grade"]["activityAvg"] == 92
    assert grade.json["grade"]["gradePercent"] == 89.4
    assert grade.json["grade"]["equivalent"] == "1.75"

    overview = client.get("/api/teacher/overview")
    assert overview.status_code == 200
    assert len(overview.json["students"]) == 1
    assert len(overview.json["grades"]) == 1
    assert overview.json["grades"][0]["studentCode"] == "2026-00202"
    assert overview.json["grades"][0]["quizScores"] == [86, 90, 82]
    assert overview.json["grades"][0]["dropLowestQuiz"] is True

    # Verify an update replaces the existing student/subject grade record.
    updated = client.put(
        "/api/teacher/grades",
        json={
            "studentUserId": student_id,
            "subjectId": subject_id,
            "quizScores": "90, 90",
            "activityScores": "90",
            "midtermGrade": 90,
            "finalGrade": 90,
        },
        headers={"X-CSRF-Token": token},
    )
    assert updated.status_code == 200
    assert updated.json["grade"]["gradePercent"] == 90
    with sqlite3.connect(application.config["DATABASE"]) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM grades WHERE student_user_id = ? AND subject_id = ?",
            (student_id, subject_id),
        ).fetchone()[0] == 1

    student_client = application.test_client()
    student_token = csrf_token(student_client)
    student_login = login(
        student_client,
        student_token,
        "student",
        "2026-00202",
        "StudentPass123!",
    )
    assert student_login.status_code == 200
    student_grades = student_client.get("/api/student/portal").json["grades"]
    assert len(student_grades) == 1
    assert student_grades[0]["quizAvg"] == 90
    assert student_grades[0]["activityAvg"] == 90
    assert student_grades[0]["gradePercent"] == 90
    assert "prelimGrade" not in student_grades[0]


def test_admin_can_create_instructor_accounts(client, application):
    token = csrf_token(client)
    authenticated = login(
        client, token, "staff", "admin@example.test", "AdminPass123!"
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

    teacher_client = application.test_client()
    teacher_token = csrf_token(teacher_client)
    teacher_login = login(
        teacher_client,
        teacher_token,
        "staff",
        "teacher@example.test",
        "TeacherPass123!",
    )
    assert teacher_login.status_code == 200
    teacher_token = teacher_login.json["csrfToken"]
    blocked = teacher_client.post(
        "/api/teacher/instructors",
        json={
            "email": "blocked.teacher@example.test",
            "fullName": "Blocked Teacher",
            "password": "SecureTeacherPass123!",
        },
        headers={"X-CSRF-Token": teacher_token},
    )
    assert blocked.status_code == 403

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


def test_instructor_signup_requires_admin_approval(client, application):
    token = csrf_token(client)
    requested = client.post(
        "/api/auth/instructor-signup",
        json={
            "email": "pending.instructor@example.test",
            "fullName": "Pending Instructor",
            "password": "NewInstructorPass123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert requested.status_code == 201
    assert "after an administrator approves" in requested.json["message"]
    blocked_login = login(
        client,
        token,
        "staff",
        "pending.instructor@example.test",
        "NewInstructorPass123!",
    )
    assert blocked_login.status_code == 403
    assert "awaiting administrator approval" in blocked_login.json["message"]

    authenticated = login(
        client, csrf_token(client), "staff", "teacher@example.test", "TeacherPass123!"
    )
    assert authenticated.status_code == 200
    token = authenticated.json["csrfToken"]
    assert client.get("/api/admin/instructor-requests").status_code == 403

    admin_client = application.test_client()
    admin_token = csrf_token(admin_client)
    admin_login = login(
        admin_client, admin_token, "staff", "admin@example.test", "AdminPass123!"
    )
    assert admin_login.status_code == 200
    token = admin_login.json["csrfToken"]
    pending = admin_client.get("/api/admin/instructor-requests")
    assert pending.status_code == 200
    assert len(pending.json["requests"]) == 1
    request_id = pending.json["requests"][0]["id"]
    approved = admin_client.post(
        f"/api/admin/instructor-requests/{request_id}/approve",
        json={},
        headers={"X-CSRF-Token": token},
    )
    assert approved.status_code == 200
    assert approved.json["account"]["role"] == "teacher"

    approved_login = login(
        client,
        csrf_token(client),
        "staff",
        "pending.instructor@example.test",
        "NewInstructorPass123!",
    )
    assert approved_login.status_code == 200
    assert approved_login.json["user"]["role"] == "teacher"


def test_admin_can_reject_instructor_requests(client, application):
    token = csrf_token(client)
    request_response = client.post(
        "/api/auth/instructor-signup",
        json={
            "email": "rejected.instructor@example.test",
            "fullName": "Rejected Instructor",
            "password": "NewInstructorPass123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert request_response.status_code == 201
    admin_token = csrf_token(client)
    admin_login = login(
        client, admin_token, "staff", "admin@example.test", "AdminPass123!"
    )
    admin_token = admin_login.json["csrfToken"]
    request_id = client.get("/api/admin/instructor-requests").json["requests"][0]["id"]
    rejected = client.post(
        f"/api/admin/instructor-requests/{request_id}/reject",
        json={},
        headers={"X-CSRF-Token": admin_token},
    )
    assert rejected.status_code == 200
    denied_login = login(
        client,
        csrf_token(client),
        "staff",
        "rejected.instructor@example.test",
        "NewInstructorPass123!",
    )
    assert denied_login.status_code == 401


def test_admin_can_manage_roles_and_prevent_self_or_last_admin_changes(
    client, application
):
    token = csrf_token(client)
    assert client.get("/api/admin/users").status_code == 401
    teacher_login = login(
        client, token, "staff", "teacher@example.test", "TeacherPass123!"
    )
    assert teacher_login.status_code == 200
    token = teacher_login.json["csrfToken"]
    assert client.get("/api/admin/users").status_code == 403

    admin_client = application.test_client()
    admin_token = csrf_token(admin_client)
    admin_login = login(
        admin_client, admin_token, "staff", "admin@example.test", "AdminPass123!"
    )
    assert admin_login.status_code == 200
    admin_token = admin_login.json["csrfToken"]
    accounts = admin_client.get("/api/admin/users")
    assert accounts.status_code == 200
    assert {user["role"] for user in accounts.json["users"]} == {"admin", "teacher"}

    student = admin_client.post(
        "/api/teacher/students",
        json={
            "studentId": "2026-00155",
            "fullName": "Promoted Student",
            "password": "StudentPass123!",
        },
        headers={"X-CSRF-Token": admin_token},
    )
    assert student.status_code == 201
    student_id = student.json["id"]
    promoted = admin_client.put(
        f"/api/admin/users/{student_id}",
        json={
            "fullName": "Promoted Instructor",
            "role": "teacher",
            "email": "promoted@example.test",
            "studentId": "2026-00155",
        },
        headers={"X-CSRF-Token": admin_token},
    )
    assert promoted.status_code == 200
    assert promoted.json["user"]["role"] == "teacher"
    promoted_client = application.test_client()
    promoted_login = login(
        promoted_client,
        csrf_token(promoted_client),
        "staff",
        "promoted@example.test",
        "StudentPass123!",
    )
    assert promoted_login.status_code == 200

    self_change = admin_client.put(
        f"/api/admin/users/{admin_login.json['user']['id']}",
        json={
            "fullName": "Test Admin",
            "role": "teacher",
            "email": "admin@example.test",
            "studentId": "",
        },
        headers={"X-CSRF-Token": admin_token},
    )
    assert self_change.status_code == 400
    with sqlite3.connect(application.config["DATABASE"]) as db:
        db.execute(
            """
            INSERT INTO users
                (role, username_or_email, student_id, full_name, section_id, password_hash)
            VALUES ('admin', ?, NULL, ?, NULL, ?)
            """,
            ("second.admin@example.test", "Second Admin", hash_password("SecondPass123!")),
        )
        second_admin_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        db.commit()
    deleted = admin_client.delete(
        f"/api/admin/users/{second_admin_id}",
        headers={"X-CSRF-Token": admin_token},
    )
    assert deleted.status_code == 200
    last_admin_delete = admin_client.delete(
        f"/api/admin/users/{admin_login.json['user']['id']}",
        headers={"X-CSRF-Token": admin_token},
    )
    assert last_admin_delete.status_code == 400


def test_admin_deleting_student_removes_grades(client, application):
    token = csrf_token(client)
    authenticated = login(
        client, token, "staff", "admin@example.test", "AdminPass123!"
    )
    assert authenticated.status_code == 200
    token = authenticated.json["csrfToken"]
    student = client.post(
        "/api/teacher/students",
        json={
            "studentId": "2026-00444",
            "fullName": "Delete Me",
            "password": "StudentPass123!",
        },
        headers={"X-CSRF-Token": token},
    )
    assert student.status_code == 201
    grade = client.put(
        "/api/teacher/grades",
        json={
            "studentUserId": student.json["id"],
            "subjectId": application.config["TEST_SUBJECT_ID"],
            "quizScores": "85, 90",
            "activityScores": "80",
            "midtermGrade": 88,
            "finalGrade": 91,
        },
        headers={"X-CSRF-Token": token},
    )
    assert grade.status_code == 200
    deleted = client.delete(
        f"/api/admin/users/{student.json['id']}",
        headers={"X-CSRF-Token": token},
    )
    assert deleted.status_code == 200
    with sqlite3.connect(application.config["DATABASE"]) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM users WHERE id = ?", (student.json["id"],)
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT COUNT(*) FROM grades WHERE student_user_id = ?",
            (student.json["id"],),
        ).fetchone()[0] == 0


def test_promote_admin_cli_resets_password_without_echoing_it(application):
    runner = application.test_cli_runner()
    new_password = "ResetAdminPass123!"
    promoted = runner.invoke(
        args=["promote-admin", "teacher@example.test"],
        input=f"{new_password}\n{new_password}\n",
    )
    assert promoted.exit_code == 0
    assert "Administrator account updated" in promoted.output
    assert new_password not in promoted.output
    from app import verify_password

    with sqlite3.connect(application.config["DATABASE"]) as db:
        row = db.execute(
            "SELECT role, password_hash FROM users WHERE username_or_email = ?",
            ("teacher@example.test",),
        ).fetchone()
    assert row[0] == "admin"
    assert verify_password(new_password, row[1])


def test_legacy_pending_instructor_requests_remain_unapproved(application):
    database_path = application.config["DATABASE"]
    password = "PendingInstructorPass123!"
    with sqlite3.connect(database_path) as db:
        db.execute("DROP TABLE instructor_signup_requests")
        db.execute(
            """
            CREATE TABLE instructor_signup_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL COLLATE NOCASE UNIQUE,
                full_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                requested_at INTEGER NOT NULL
            )
            """
        )
        db.execute(
            """
            INSERT INTO instructor_signup_requests
                (email, full_name, password_hash, requested_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                "pending.instructor@example.test",
                "Pending Instructor",
                hash_password(password),
                1,
            ),
        )

    migrated_app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret-key",
            "DATABASE": database_path,
            "SESSION_COOKIE_SECURE": False,
        }
    )
    migrated_client = migrated_app.test_client()
    token = csrf_token(migrated_client)
    authenticated = login(
        migrated_client,
        token,
        "staff",
        "pending.instructor@example.test",
        password,
    )
    assert authenticated.status_code == 403
    assert "awaiting administrator approval" in authenticated.json["message"]

    with sqlite3.connect(database_path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM instructor_signup_requests"
        ).fetchone()[0] == 1
        assert db.execute(
            "SELECT COUNT(*) FROM users WHERE username_or_email = ?",
            ("pending.instructor@example.test",),
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT status FROM instructor_signup_requests"
        ).fetchone()[0] == "pending"


def test_instructor_signup_requests_are_rate_limited(client):
    token = csrf_token(client)
    for _ in range(5):
        response = client.post(
            "/api/auth/instructor-signup",
            json={
                "email": "invalid",
                "fullName": "Invalid Request",
                "password": "LongEnoughPassword123!",
            },
            headers={"X-CSRF-Token": token},
        )
        assert response.status_code == 400

    limited = client.post(
        "/api/auth/instructor-signup",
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
    token = response.json["csrfToken"]
    assert client.get("/api/teacher/overview").status_code == 403
    assert client.get("/api/teacher/instructor-requests").status_code == 404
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
    blocked_grade = client.put(
        "/api/teacher/grades",
        json={
            "studentUserId": student_user_id,
            "subjectId": 1,
            "quizScores": "90, 95",
            "activityScores": "88, 92",
            "midtermGrade": 90,
            "finalGrade": 91,
        },
        headers={"X-CSRF-Token": token},
    )
    assert blocked_grade.status_code == 403
    assert client.post(
        "/api/teacher/instructor-requests/1/approve",
        headers={"X-CSRF-Token": token},
    ).status_code == 404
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
    assert client.put(
        "/api/teacher/grades",
        json={},
        headers={"X-CSRF-Token": token},
    ).status_code == 401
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
            "quizScores": "101",
            "activityScores": "90",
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


def test_legacy_prelim_grades_migrate_to_quiz_and_activity_scores(tmp_path):
    database = tmp_path / "legacy-grades.sqlite"
    with sqlite3.connect(database) as db:
        db.executescript(
            """
            CREATE TABLE sections (
                id INTEGER PRIMARY KEY,
                code TEXT NOT NULL,
                term TEXT NOT NULL
            );
            CREATE TABLE subjects (
                id INTEGER PRIMARY KEY,
                code TEXT NOT NULL,
                title TEXT NOT NULL,
                section_id INTEGER REFERENCES sections(id)
            );
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                role TEXT NOT NULL,
                username_or_email TEXT,
                student_id TEXT,
                full_name TEXT NOT NULL,
                section_id INTEGER REFERENCES sections(id),
                password_hash TEXT NOT NULL
            );
            CREATE TABLE grades (
                id INTEGER PRIMARY KEY,
                student_user_id INTEGER NOT NULL REFERENCES users(id),
                subject_id INTEGER NOT NULL REFERENCES subjects(id),
                prelim_grade REAL NOT NULL,
                midterm_grade REAL NOT NULL,
                final_grade REAL NOT NULL,
                updated_by INTEGER NOT NULL REFERENCES users(id)
            );
            INSERT INTO sections VALUES (1, 'CpE-1A', '2026-2027');
            INSERT INTO subjects VALUES (1, 'CPE101', 'Programming', 1);
            INSERT INTO users VALUES (1, 'teacher', 'teacher@example.test', NULL, 'Teacher', NULL, 'hash');
            INSERT INTO users VALUES (2, 'student', NULL, '2026-00001', 'Student', 1, 'hash');
            INSERT INTO grades VALUES (1, 2, 1, 84, 88, 90, 1);
            """
        )

    create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "legacy-grade-migration",
            "DATABASE": str(database),
        }
    )

    with sqlite3.connect(database) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(grades)")}
        migrated = db.execute(
            """
            SELECT quiz_scores, activity_scores, drop_lowest_quiz,
                   midterm_grade, final_grade
            FROM grades WHERE id = 1
            """
        ).fetchone()
    assert "prelim_grade" not in columns
    assert migrated == ("[84.0]", "[84.0]", 0, 88.0, 90.0)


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