# Student Grade Management System

The application backend has been migrated from Express to Flask. The current
dashboard and browser-side grade calculator remain in `templates/index.html`;
the Python app serves that page and its JSON API.

## Features

- Local class-record calculator, browser storage, sample records, statistics,
  ranking, and grade equivalents.
- Teacher login and management of sections, subjects, student accounts, and
  grades.
- Student login and read-only personal grade portal.
- Existing relational SQLite schema, IDs, constraints, and records are retained.
- Same-origin JSON API, role checks, CSRF tokens, revocable 12-hour HTTP-only
  SameSite sessions, password hashing, IP-hash-based login throttling, and security headers.

The original Node server does not contain registration, password recovery, email,
file upload/download, or notification endpoints. Those features are not present
in the migrated application and are not represented as working features.

## Local development

Use Python 3.10 or later:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
flask --app app run --debug
```

Open `http://127.0.0.1:5000`. The development app uses a random process-local
secret if `SECRET_KEY` is blank; sessions are invalidated when the app restarts.
The existing database is `data/database.sqlite`. Startup only creates missing
tables/indexes and adds the default section/subject only if those tables are
empty; existing rows are not replaced.
Before creating the additional session and login-throttling tables, startup makes
a one-time SQLite backup named `data/database.sqlite.pre-flask-migration.bak`.

There are no accounts in the current SQLite file. To create a teacher account,
set `BOOTSTRAP_TEACHER_EMAIL`, `BOOTSTRAP_TEACHER_NAME`, and
`BOOTSTRAP_TEACHER_PASSWORD` in `.env` (password must have at least 8 characters),
then run:

```powershell
flask --app app create-teacher
```

The password is hashed using the same scrypt parameters and stored format as the
former Node backend. Create student accounts from the teacher dashboard.
Remove the bootstrap password from `.env` after account creation.

Run the test suite with `python -m pytest`.

## Production / WSGI deployment

Install the requirements in the hosting provider's Python environment, set
`APP_ENV=production`, set `SECRET_KEY` to a unique random value (for example
`python -c "import secrets; print(secrets.token_hex(32))"`), and set
`COOKIE_SECURE=1`. Serve the exported WSGI object `application` from `wsgi.py`
behind HTTPS. Point `DATABASE_PATH` at a persistent writable SQLite file and
ensure the hosting process can write to its parent directory. Back up the
database before deployment and regularly thereafter. Do not run Flask's
development server in production.

`data/database.sqlite` is not replaced when the application starts. The old
Node JSON datastore (`data/database.json`) was not present in this workspace;
therefore there was no JSON data file to convert. The SQLite database found
here contains the existing section/subject data but no user or grade rows.