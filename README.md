# Student Grade Management System

Live app: [kennethleansbaro.pythonanywhere.com](https://kennethleansbaro.pythonanywhere.com)

The application backend has been migrated from Express to Flask. The current
dashboard and browser-side grade calculator remain in `templates/index.html`;
the Python app serves that page and its JSON API.

## Features

- Teacher/Admin-only class-record calculator, browser storage, sample records,
  statistics, ranking, and grade equivalents.
- Teacher login and management of sections, subjects, student accounts, and
  grades.
- Student login and read-only personal grade portal.
- Grades use Quiz Avg (30%), Activity Avg (20%), Midterm (20%), and Final (30%);
  quizzes can optionally drop the lowest score.
- Existing account, section, and subject IDs and records are retained. Legacy
  preliminary scores are migrated as the initial quiz and activity scores.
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
The existing database is `data/database.sqlite`. Startup creates missing
tables/indexes, migrates legacy preliminary grade records to the current
score-list schema, and adds the default section/subject only if those tables are
empty; existing account, section, and subject rows are not replaced.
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
former Node backend. Instructors can create student and additional instructor
accounts from the dashboard. The Portal Login screen also allows public
instructor self-registration. A successful registration is immediately active
with the teacher role, so anyone who can reach the site can create an instructor
account. Keep this enabled only if open instructor registration is intended.
There is no student self-registration. Remove the bootstrap password from `.env`
after creating the initial account.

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

### PythonAnywhere

The app can run on PythonAnywhere using its WSGI configuration. Create a
PythonAnywhere account and add a web app using **Manual configuration** with
Python 3.13. Upload the project files to `/home/yourusername/puyet` (including
`data/database.sqlite`, but not `.env`), then in a Bash console run:

```bash
mkvirtualenv --python=/usr/bin/python3.13 puyet-venv
pip install -r /home/yourusername/puyet/requirements.txt
```

Create `/home/yourusername/puyet/.env` with production settings. Replace the
username and generate a unique secret with
`python -c "import secrets; print(secrets.token_hex(32))"`:

```dotenv
APP_ENV=production
SECRET_KEY=replace-with-a-unique-random-secret
COOKIE_SECURE=1
DATABASE_PATH=/home/yourusername/puyet/data/database.sqlite
```

In the WSGI configuration file linked from the PythonAnywhere Web tab, set the
project path and load the application's WSGI object:

```python
import sys

path = "/home/yourusername/puyet"
if path not in sys.path:
    sys.path.insert(0, path)

from wsgi import application
```

Set the web app's virtualenv to
`/home/yourusername/.virtualenvs/puyet-venv`, then reload it. The public URL is
`https://yourusername.pythonanywhere.com`.

The bundled database has no teacher accounts. To provision an initial owner or
teacher account, add
`BOOTSTRAP_TEACHER_EMAIL`, `BOOTSTRAP_TEACHER_NAME`, and
`BOOTSTRAP_TEACHER_PASSWORD` to `.env`, run
`flask --app app create-teacher` from the project directory while the virtualenv
is active, then remove those bootstrap settings from `.env`. Public instructor
sign-up creates active teacher accounts immediately. Keep `.env` private and
back up the database regularly. See the
[PythonAnywhere Flask guide](https://help.pythonanywhere.com/pages/Flask/) for
their current setup details.

`data/database.sqlite` is not replaced when the application starts. The old
Node JSON datastore (`data/database.json`) was not present in this workspace;
therefore there was no JSON data file to convert. The SQLite database found
here contains the existing section/subject data but no user or grade rows.