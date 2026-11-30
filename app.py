"""Smart Classroom - Flask web application (Hebrew / RTL).

Run:  python app.py   ->  http://<your-ip>:5000

How the file is organised (top to bottom):
    configuration and security settings
    database helpers (query / execute) and schema migrations
    small helpers (time formatting, permissions, school-network check)
    one section per feature: auth, courses, attendance, lesson notes, polls,
    lecture recordings, homework, announcements, file serving
"""
import csv
import io
import ipaddress
import json
import os
import secrets
import shutil
import socket
import sqlite3
import string
import sys
import threading
import time
import uuid
from datetime import datetime
from functools import wraps
from urllib.parse import unquote, urlsplit

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template,
                   request, send_from_directory, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

# env_loader copies the .env file into os.environ, so it must run before the modules that read
# their settings (for example GEMINI_API_KEY in ai.py) are imported.
import env_loader  # noqa: F401  (imported for its side effect)

import ai
import jobs
import media
import submission_files
import submission_review
import uploads

# ------------------------------------------------------------------- paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("SC_DATA", os.path.join(BASE_DIR, "data"))
UPLOADS = os.path.join(DATA, "uploads")
DB_PATH = os.path.join(DATA, "classroom.db")
PARTIAL = os.path.join(DATA, "partial")  # unfinished chunked uploads (never served)
os.makedirs(UPLOADS, exist_ok=True)
jobs.configure(DB_PATH, UPLOADS, os.path.join(DATA, "jobs"))

# ---------------------------------------------------------- feature settings
ATTENDANCE_SECONDS = 10 * 60          # how long students may press "I'm present"
POLL_ANSWER_SECONDS = 10              # time to answer each poll question
POLL_REVEAL_SECONDS = 5               # time the correct answer is shown afterwards
POLL_START_DELAY_SECONDS = 2          # lets every phone load the poll before question 1
MAX_REQUEST_BYTES = 500 * 1024 * 1024  # one HTTP request (large recordings use chunked upload)
COURSE_CODE_LENGTH = 6
MAX_COMMENT_CHARS = 200
MAX_POLL_OPTIONS = 4
ALLOWED_NETS = [ipaddress.ip_network(net.strip(), strict=False) for net in os.environ.get(
    "ALLOWED_NETWORKS",
    "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16").split(",")]

# Login brute-force protection: after this many wrong passwords for one username from one
# address, logins are refused (even with the right password) until the window has passed.
LOGIN_MAX_FAILURES = 10
LOGIN_WINDOW_SECONDS = 10 * 60
LOGIN_FAILURES = {}  # (ip address, username) -> times of recent failed logins
_login_failures_lock = threading.Lock()


def setting_or_random(name, make_random_value, warning):
    """Reads a secret setting from the environment. When it is missing, a random value is used
    for this run only (never a well-known default that an attacker could guess), and a warning
    is printed so the administrator knows to set it. `warning` may contain %s for the value."""
    value = os.environ.get(name)
    if value:
        return value
    value = make_random_value()
    print("WARNING: %s is not set. %s" % (name, warning.replace("%s", value)), file=sys.stderr)
    return value


# SECRET_KEY signs the session cookie. With a public default anyone could forge a cookie that
# says "I am user 1" and take over any account, so a missing key becomes a random one.
SECRET_KEY = setting_or_random(
    "SECRET_KEY", lambda: secrets.token_hex(32),
    "Using a random key for this run, so everyone is logged out when the server restarts. "
    "Set SECRET_KEY in .env.")
# TEACHER_CODE is the password a new user needs in order to register as a teacher.
TEACHER_CODE = setting_or_random(
    "TEACHER_CODE", lambda: secrets.token_urlsafe(6),
    "Teachers can register during this run with the one-time code: %s  "
    "(set TEACHER_CODE in .env to choose a permanent one).")

app = Flask(__name__)
app.config.update(
    SECRET_KEY=SECRET_KEY,
    MAX_CONTENT_LENGTH=MAX_REQUEST_BYTES,
    # Lax: the browser does not send the session cookie with POST requests that another web
    # site makes, which blocks most cross-site request forgery (CSRF).
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("HTTPS") == "1",
)
if os.environ.get("BEHIND_PROXY") == "1":
    # Only behind a real reverse proxy (nginx, a tunnel...) may X-Forwarded-* headers be trusted:
    # ProxyFix takes the client address that the proxy itself appended.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE, pw TEXT, role TEXT, name TEXT);
CREATE TABLE IF NOT EXISTS courses(id INTEGER PRIMARY KEY, name TEXT, day TEXT, time TEXT, code TEXT UNIQUE, teacher_id INT, end_time TEXT);
CREATE TABLE IF NOT EXISTS enroll(course_id INT, user_id INT, PRIMARY KEY(course_id,user_id));
CREATE TABLE IF NOT EXISTS att_sessions(id INTEGER PRIMARY KEY, course_id INT, started REAL, ends REAL);
CREATE TABLE IF NOT EXISTS att_records(session_id INT, user_id INT, ts REAL, PRIMARY KEY(session_id,user_id));
CREATE TABLE IF NOT EXISTS att_photos(id INTEGER PRIMARY KEY, course_id INT, session_id INT, filename TEXT, taken REAL, ai_count INT, registered INT);
CREATE TABLE IF NOT EXISTS lessons(id INTEGER PRIMARY KEY, course_id INT, topic TEXT, date TEXT, start TEXT);
CREATE TABLE IF NOT EXISTS comments(id INTEGER PRIMARY KEY, lesson_id INT, user_id INT, label TEXT, body TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS polls(id INTEGER PRIMARY KEY, course_id INT, title TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, poll_id INT, started REAL);
CREATE TABLE IF NOT EXISTS answers(run_id INT, qidx INT, user_id INT, opt INT, PRIMARY KEY(run_id,qidx,user_id));
CREATE TABLE IF NOT EXISTS recordings(id INTEGER PRIMARY KEY, course_id INT, filename TEXT, transcript TEXT, summary TEXT, uploaded REAL);
CREATE TABLE IF NOT EXISTS boxes(id INTEGER PRIMARY KEY, course_id INT, name TEXT, due REAL);
CREATE TABLE IF NOT EXISTS submissions(id INTEGER PRIMARY KEY, box_id INT, user_id INT, filename TEXT, orig TEXT, ts REAL, text TEXT);
CREATE TABLE IF NOT EXISTS announcements(id INTEGER PRIMARY KEY, course_id INT, body TEXT, ts REAL);
"""


# ------------------------------------------------------------ database helpers
def db():
    """The SQLite connection of the current request (opened on first use, closed at the end)."""
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row  # rows can be read by column name: row["name"]
    return g.db


@app.teardown_appcontext
def close_db(_error):
    connection = g.pop("db", None)
    if connection:
        connection.close()


def query(sql, *args, one=False):
    """Runs a SELECT. Returns all rows, or with one=True the first row (None if there is none).
    Values are always passed as ? parameters, never pasted into the SQL (no SQL injection)."""
    rows = db().execute(sql, args).fetchall()
    if one:
        return rows[0] if rows else None
    return rows


def execute(sql, *args):
    """Runs one INSERT / UPDATE / DELETE, commits it and returns the id of an inserted row."""
    cursor = db().execute(sql, args)
    db().commit()
    return cursor.lastrowid


DAYS = ["ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת"]
DEFAULT_COURSE_MINUTES = 120  # end time given to courses created before end_time existed
LAST_MINUTE_OF_DAY = 23 * 60 + 59


def hhmm_to_minutes(hhmm_text):
    """'HH:MM' -> minutes since midnight, or None if the text is not a valid time."""
    try:
        hours, minutes = (int(part) for part in (hhmm_text or "").split(":"))
    except ValueError:
        return None
    if 0 <= hours < 24 and 0 <= minutes < 60:
        return hours * 60 + minutes
    return None


def minutes_to_hhmm(minutes):
    """Minutes since midnight -> 'HH:MM'."""
    return "%02d:%02d" % divmod(minutes, 60)


def default_end(start_hhmm):
    """End time for a course that has only a start time (start + 2 hours, at most 23:59)."""
    start = hhmm_to_minutes(start_hhmm)
    if start is None:
        return None
    return minutes_to_hhmm(min(start + DEFAULT_COURSE_MINUTES, LAST_MINUTE_OF_DAY))


def init_db():
    """Creates the tables and upgrades databases made by older versions of the app."""
    connection = sqlite3.connect(DB_PATH)
    connection.executescript(SCHEMA)
    course_columns = [row[1] for row in connection.execute("PRAGMA table_info(courses)")]
    if "end_time" not in course_columns:  # databases from before end_time
        connection.execute("ALTER TABLE courses ADD COLUMN end_time TEXT")
    recording_columns = [row[1] for row in connection.execute("PRAGMA table_info(recordings)")]
    for column, column_type in (("title", "TEXT"), ("status", "TEXT"), ("stage", "TEXT"),
                                ("done", "INT DEFAULT 0"), ("total", "INT DEFAULT 0"),
                                ("error", "TEXT"), ("attempts", "INT DEFAULT 0"),
                                ("next_try", "REAL DEFAULT 0"), ("heartbeat", "REAL DEFAULT 0")):
        if column not in recording_columns:  # databases from before background processing
            connection.execute("ALTER TABLE recordings ADD COLUMN %s %s" % (column, column_type))
    for course_id, start in connection.execute(
            "SELECT id, time FROM courses WHERE end_time IS NULL").fetchall():
        connection.execute("UPDATE courses SET end_time=? WHERE id=?", (default_end(start), course_id))
    connection.commit()
    connection.close()


def format_timestamp(timestamp, pattern="%d/%m/%Y %H:%M"):
    """Unix time -> local date/time text ('' for a missing value)."""
    return datetime.fromtimestamp(timestamp).strftime(pattern) if timestamp else ""


app.jinja_env.filters["format_time"] = format_timestamp  # templates: {{ value|format_time }}


def parse_datetime(text, pattern):
    """strptime that returns None instead of raising on bad / missing input."""
    try:
        return datetime.strptime(text, pattern)
    except (TypeError, ValueError):
        return None


def is_past(when):
    """True if `when` is earlier than the current minute."""
    return when < datetime.now().replace(second=0, microsecond=0)


# ---------------------------------------------------------- users and access
def current_user():
    user_id = session.get("uid")
    return query("SELECT * FROM users WHERE id=?", user_id, one=True) if user_id else None


STATE_CHANGING_METHODS = ("POST", "PUT", "PATCH", "DELETE")


@app.before_request
def reject_cross_site_requests():
    """CSRF protection. A browser sends an Origin (or at least a Referer) header with every
    POST / PUT / DELETE; if it names another web site, a foreign page is trying to act with
    the user's login, so the request is refused. Requests with neither header (tests, scripts)
    are let through - the SameSite=Lax session cookie still protects them in browsers."""
    if request.method not in STATE_CHANGING_METHODS:
        return
    source = request.headers.get("Origin") or request.headers.get("Referer")
    if source and urlsplit(source).netloc != request.host:
        abort(403)


@app.before_request
def load_user():
    g.user = current_user()


def login_required(view):
    """Decorator: sends visitors who are not logged in to the login page."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not g.user:
            # remember where the user was going (e.g. a scanned /join?code=... link)
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)
    return wrapper


def safe_next(default="courses"):
    """The ?next= address to go to after login, but only if it is a page of this site.
    Anything else (another site, '//evil.com', or tricks with control characters such as
    '/\\t/evil.com' that browsers turn into '//evil.com') falls back to `default`."""
    target = request.values.get("next", "")
    # Werkzeug decodes %-escapes when it writes the Location header, so "/%09/evil.com" is
    # just as dangerous: the same rules are checked on the decoded text too.
    for candidate in (target, unquote(target)):
        if any(char < " " or char == "\\" for char in candidate):
            return url_for(default)
        parts = urlsplit(candidate)
        if not candidate.startswith("/") or candidate.startswith("//") or parts.scheme or parts.netloc:
            return url_for(default)
    return target


def lan_ip():
    """The machine's LAN address, so a phone can reach the server (localhost would not work)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))  # no packet is sent; just picks the outgoing interface
            return probe.getsockname()[0]
    except OSError:
        return None


def public_join_url(code):
    """Join link for the QR. If the teacher opened the site via localhost, a student's phone
    could not open it, so swap in the LAN IP. Set PUBLIC_URL to override (e.g. an https tunnel)."""
    path = url_for("join", code=code)
    base = os.environ.get("PUBLIC_URL", "").rstrip("/")
    if base:
        return base + path
    host = request.host.split(":")[0]
    if host in ("localhost", "127.0.0.1", "::1", "[::1]"):
        ip_address = lan_ip()
        if ip_address:
            port = request.host.partition(":")[2]
            return "%s://%s%s%s" % (request.scheme, ip_address, ":" + port if port else "", path)
    return request.host_url.rstrip("/") + path


def course_access(course_id, teacher_only=False):
    """Returns the course row if the logged-in user may open it, else stops with 404 / 403.
    Teachers may open only their own courses; students only courses they are enrolled in,
    and never pages marked teacher_only."""
    course = query("SELECT * FROM courses WHERE id=?", course_id, one=True)
    if not course:
        abort(404)
    if g.user["role"] == "teacher":
        if course["teacher_id"] != g.user["id"]:
            abort(403)
    else:
        enrolled = query("SELECT 1 FROM enroll WHERE course_id=? AND user_id=?",
                         course_id, g.user["id"], one=True)
        if teacher_only or not enrolled:
            abort(403)
    return course


def is_teacher():
    return g.user["role"] == "teacher"


def on_school_network():
    """True if the request comes from the school Wi-Fi (an address in ALLOWED_NETS).

    Only the real network address of the connection is used. The X-Forwarded-For header is
    written by the client, so a student at home could send 'X-Forwarded-For: 10.0.0.5' and
    check in; that header is honoured only through ProxyFix when BEHIND_PROXY=1."""
    try:
        address = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return False
    return any(address in network for network in ALLOWED_NETS)


def save_upload(file):
    """Saves an uploaded file under a unique, safe name and returns that name."""
    name = "%s_%s" % (uuid.uuid4().hex[:10], secure_filename(file.filename) or "file")
    file.save(os.path.join(UPLOADS, name))
    return name


def read_text(path, limit=200000):
    """limit: bytes to read, None = the whole file (lecture transcripts)."""
    try:
        with open(path, "rb") as text_file:
            return text_file.read(-1 if limit is None else limit).decode("utf-8", errors="ignore")
    except OSError:
        return ""


# --------------------------------------------------------------------- auth
def login_key():
    return request.remote_addr or "", request.form.get("username", "").strip().lower()


def recent_login_failures(key):
    """Number of failed logins for `key` within the last LOGIN_WINDOW_SECONDS."""
    cutoff = time.time() - LOGIN_WINDOW_SECONDS
    with _login_failures_lock:
        recent = [when for when in LOGIN_FAILURES.get(key, []) if when > cutoff]
        if recent:
            LOGIN_FAILURES[key] = recent
        else:
            LOGIN_FAILURES.pop(key, None)
        return len(recent)


def note_login_failure(key):
    with _login_failures_lock:
        LOGIN_FAILURES.setdefault(key, []).append(time.time())


@app.route("/")
def index():
    return redirect(url_for("courses") if g.user else url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        key = login_key()
        if recent_login_failures(key) >= LOGIN_MAX_FAILURES:
            flash("יותר מדי ניסיונות כניסה שגויים. נסו שוב בעוד כמה דקות.", "error")
            return render_template("login.html"), 429
        user = query("SELECT * FROM users WHERE username=?", request.form["username"].strip(), one=True)
        if user and check_password_hash(user["pw"], request.form["password"]):
            session.clear()  # start a fresh session for the newly logged-in user
            session["uid"] = user["id"]
            return redirect(safe_next())
        note_login_failure(key)
        flash("שם משתמש או סיסמה שגויים", "error")
    return render_template("login.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        form = request.form
        username, name = form["username"].strip(), form["name"].strip()
        role = "teacher" if form.get("role") == "teacher" else "student"
        if not username or not form["password"] or not name:
            flash("יש למלא את כל השדות", "error")
        elif role == "teacher" and not secrets.compare_digest(form.get("teacher_code", ""), TEACHER_CODE):
            flash("קוד מורה שגוי", "error")
        elif query("SELECT 1 FROM users WHERE username=?", username, one=True):
            flash("שם המשתמש תפוס", "error")
        else:
            user_id = execute("INSERT INTO users(username,pw,role,name) VALUES(?,?,?,?)",
                              username, generate_password_hash(form["password"]), role, name)
            session.clear()
            session["uid"] = user_id
            return redirect(safe_next())
    return render_template("register.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ----------------------------------------------------------------- courses
@app.route("/courses")
@login_required
def courses():
    if is_teacher():
        rows = query("SELECT * FROM courses WHERE teacher_id=?", g.user["id"])
    else:
        rows = query("SELECT c.* FROM courses c JOIN enroll e ON e.course_id=c.id WHERE e.user_id=?",
                     g.user["id"])
    return render_template("courses.html", courses=rows)


def new_course_code():
    """A random join code that no other course uses (secrets = not guessable)."""
    alphabet = string.ascii_uppercase + string.digits
    while True:
        code = "".join(secrets.choice(alphabet) for _ in range(COURSE_CODE_LENGTH))
        if not query("SELECT 1 FROM courses WHERE code=?", code, one=True):
            return code


@app.route("/course/new", methods=["GET", "POST"])
@login_required
def course_new():
    if not is_teacher():
        abort(403)
    form = dict(name="", day=DAYS[0], time="10:00", end_time="12:00")
    if request.method == "POST":
        form = {field: request.form.get(field, "").strip() for field in form}
        form["end_time"] = form["end_time"] or default_end(form["time"]) or ""
        error = course_form_error(form)
        if not error:
            course_id = execute(
                "INSERT INTO courses(name,day,time,end_time,code,teacher_id) VALUES(?,?,?,?,?,?)",
                form["name"], form["day"], form["time"], form["end_time"], new_course_code(),
                g.user["id"])
            return redirect(url_for("course_home", course_id=course_id))
        flash(error, "error")
    return render_template("course_new.html", form=form, days=DAYS)


def course_form_error(form):
    """Validates a new course. The same teacher may not have two courses whose times overlap on
    the same day; back-to-back courses (one ends 14:00, the next starts 14:00) are allowed."""
    start, end = hhmm_to_minutes(form["time"]), hhmm_to_minutes(form["end_time"])
    if not form["name"]:
        return "יש להזין שם לקורס"
    if form["day"] not in DAYS:
        return "יום לא תקין"
    if start is None or end is None:
        return "שעה לא תקינה"
    if end <= start:
        return "שעת הסיום חייבת להיות אחרי שעת ההתחלה"
    my_courses = query("SELECT * FROM courses WHERE teacher_id=? AND day=?", g.user["id"], form["day"])
    for clash in overlapping(my_courses, form["day"], start, end):
        clash_start, clash_end = course_span(clash)
        # ⁦...⁩ keeps "10:00–12:00" left-to-right inside the Hebrew sentence
        return "הקורס \"%s\" כבר קבוע ביום %s בשעות ⁦%s–%s⁩. בחר/י יום או שעה אחרים." % (
            clash["name"], form["day"], minutes_to_hhmm(clash_start), minutes_to_hhmm(clash_end))
    return None


def course_span(course):
    """(start, end) of a course in minutes since midnight; (None, None) if its time is invalid."""
    start = hhmm_to_minutes(course["time"])
    end = hhmm_to_minutes(course["end_time"] or default_end(course["time"]))
    return (start, end) if start is not None and end is not None else (None, None)


def overlapping(course_rows, day, start, end):
    """Courses from `course_rows` held on `day` whose hours overlap [start, end).
    Back-to-back is not an overlap: 12:00-14:00 and 14:00-16:00 are fine."""
    clashes = []
    for course in course_rows:
        other_start, other_end = course_span(course)
        if course["day"] == day and other_start is not None and start < other_end and other_start < end:
            clashes.append(course)
    return clashes


def enrolled_clashes(course):
    """The current student's courses that meet on the same day at overlapping hours."""
    start, end = course_span(course)
    if start is None:
        return []
    my_courses = query("SELECT c.* FROM courses c JOIN enroll e ON e.course_id=c.id "
                       "WHERE e.user_id=? AND c.id!=?", g.user["id"], course["id"])
    return overlapping(my_courses, course["day"], start, end)


@app.route("/join", methods=["GET", "POST"])
@login_required
def join():
    """A student joins a course by its code (typed, or from the QR link /join?code=...).
    If the course meets at the same hours as one they already take, they must confirm first."""
    if is_teacher():
        abort(403)
    code = (request.values.get("code") or "").strip().upper()
    if code:
        course = query("SELECT * FROM courses WHERE code=?", code, one=True)
        if course:
            enrolled = query("SELECT 1 FROM enroll WHERE course_id=? AND user_id=?",
                             course["id"], g.user["id"], one=True)
            if not enrolled and request.values.get("confirm") != "1":
                clashes = enrolled_clashes(course)
                if clashes:  # warn and ask before enrolling in a course at the same hours
                    return render_template("join_confirm.html", course=course, clashes=clashes,
                                           span=course_span(course), format_minutes=minutes_to_hhmm)
            db().execute("INSERT OR IGNORE INTO enroll VALUES(?,?)", (course["id"], g.user["id"]))
            db().commit()
            return redirect(url_for("course_home", course_id=course["id"]))
        flash("קוד קורס לא נמצא", "error")
    return render_template("join.html")


@app.route("/course/<int:course_id>")
@login_required
def course_home(course_id):
    course = course_access(course_id)
    return render_template("course_home.html", course=course, stats=course_stats(course_id))


def percent(part, whole):
    return round(100 * part / whole) if whole else 0


def course_stats(course_id):
    """Attendance and homework numbers for the course dashboard (teacher: whole class,
    student: their own). Attendance counts only checks that have ended or that the
    student already checked into, so a check in progress doesn't count as missed."""
    now = time.time()
    student_count = query("SELECT COUNT(*) n FROM enroll WHERE course_id=?", course_id, one=True)["n"]
    att_sessions = query("""SELECT s.id, s.started, s.ends,
                              (SELECT COUNT(*) FROM att_records r WHERE r.session_id=s.id) cnt
                            FROM att_sessions s WHERE course_id=? ORDER BY s.started""", course_id)
    boxes = query("""SELECT b.*, (SELECT COUNT(*) FROM submissions s WHERE s.box_id=b.id) subs,
                       (SELECT COUNT(*) FROM submissions s WHERE s.box_id=b.id AND s.ts>b.due) late
                     FROM boxes b WHERE course_id=? ORDER BY b.due DESC""", course_id)
    if is_teacher():
        return teacher_stats(att_sessions, boxes, student_count, now)
    return student_stats(course_id, att_sessions, boxes, student_count, now)


def teacher_stats(att_sessions, boxes, student_count, now):
    """Whole-class numbers: attendance per finished check, submission rate per homework box."""
    finished = [att_session for att_session in att_sessions if att_session["ends"] <= now]
    bars = [dict(label=format_timestamp(att_session["started"], "%d/%m"),
                 value=percent(att_session["cnt"], student_count),
                 note="%d/%d" % (att_session["cnt"], student_count))
            for att_session in finished[-8:]]
    attendance = dict(sessions=len(finished), students=student_count, bars=bars,
                      avg=percent(sum(att_session["cnt"] for att_session in finished),
                                  student_count * len(finished)),
                      last=bars[-1] if bars else None)
    submission_total = sum(box["subs"] for box in boxes)
    rows = [dict(box=box, open=box["due"] > now, value=percent(box["subs"], student_count),
                 note="%d/%d" % (box["subs"], student_count), late=box["late"]) for box in boxes[:5]]
    homework_stats = dict(published=len(boxes), open=sum(box["due"] > now for box in boxes),
                          subs=submission_total,
                          rate=percent(submission_total, student_count * len(boxes)), rows=rows)
    return dict(att=attendance, hw=homework_stats, students=student_count)


def student_stats(course_id, att_sessions, boxes, student_count, now):
    """The logged-in student's own attendance and homework status."""
    my_id = g.user["id"]
    present = {row["session_id"] for row in query(
        "SELECT r.session_id FROM att_records r JOIN att_sessions s ON s.id=r.session_id "
        "WHERE s.course_id=? AND r.user_id=?", course_id, my_id)}
    counted = [att_session for att_session in att_sessions
               if att_session["ends"] <= now or att_session["id"] in present]
    attended = sum(att_session["id"] in present for att_session in counted)
    attendance = dict(sessions=len(counted), attended=attended, missed=len(counted) - attended,
                      avg=percent(attended, len(counted)),
                      bars=[dict(label=format_timestamp(att_session["started"], "%d/%m"),
                                 present=att_session["id"] in present)
                            for att_session in counted[-8:]])
    my_submission_times = {row["box_id"]: row["ts"] for row in query(
        "SELECT s.box_id, s.ts FROM submissions s JOIN boxes b ON b.id=s.box_id "
        "WHERE b.course_id=? AND s.user_id=?", course_id, my_id)}
    rows = []
    for box in boxes:
        if box["id"] in my_submission_times:
            status = "late" if my_submission_times[box["id"]] > box["due"] else "done"
        else:
            status = "open" if box["due"] > now else "missed"
        rows.append(dict(box=box, status=status))

    def count_status(status):
        return sum(row["status"] == status for row in rows)
    homework_stats = dict(published=len(boxes), submitted=count_status("done") + count_status("late"),
                          late=count_status("late"), open=count_status("open"),
                          missed=count_status("missed"), rows=rows[:5])
    homework_stats["rate"] = percent(homework_stats["submitted"], len(boxes))
    return dict(att=attendance, hw=homework_stats, students=student_count)


@app.route("/course/<int:course_id>/add-people")
@login_required
def add_people(course_id):
    course = course_access(course_id, teacher_only=True)
    return render_template("add_people.html", course=course, join_url=public_join_url(course["code"]))


# -------------------------------------------------------------- attendance
PHOTOS_SQL = ("SELECT p.id, p.course_id, p.session_id, p.filename, p.taken, p.ai_count, "
              "(SELECT COUNT(*) FROM att_records r WHERE r.session_id=p.session_id) registered "
              "FROM att_photos p WHERE p.course_id=? ORDER BY p.id DESC")


def active_session(course_id):
    """The attendance check of this course whose timer is still running, or None."""
    return query("SELECT * FROM att_sessions WHERE course_id=? AND ends>? ORDER BY id DESC",
                 course_id, time.time(), one=True)


@app.route("/course/<int:course_id>/attendance")
@login_required
def attendance(course_id):
    course = course_access(course_id)
    running = active_session(course_id)
    context = dict(course=course, active=running, wifi_ok=on_school_network(),
                   photos=query(PHOTOS_SQL, course_id))
    if is_teacher():
        context["sessions"] = query(
            """SELECT s.*, (SELECT COUNT(*) FROM att_records r WHERE r.session_id=s.id) cnt
               FROM att_sessions s WHERE course_id=? ORDER BY id DESC""", course_id)
        return render_template("attendance_teacher.html", **context)
    att_sessions = query("SELECT * FROM att_sessions WHERE course_id=? ORDER BY id DESC", course_id)
    present = {row["session_id"] for row in query(
        "SELECT session_id FROM att_records WHERE user_id=?", g.user["id"])}
    # history: finished checks, plus a running one the student already checked into
    context["history"] = [(att_session, att_session["id"] in present) for att_session in att_sessions
                          if att_session["ends"] < time.time() or att_session["id"] in present]
    context["checked"] = bool(running and running["id"] in present)
    return render_template("attendance_student.html", **context)


@app.route("/course/<int:course_id>/attendance/start", methods=["POST"])
@login_required
def attendance_start(course_id):
    course_access(course_id, teacher_only=True)
    if not active_session(course_id):
        now = time.time()
        execute("INSERT INTO att_sessions(course_id,started,ends) VALUES(?,?,?)",
                course_id, now, now + ATTENDANCE_SECONDS)
    return redirect(url_for("attendance", course_id=course_id))


@app.route("/course/<int:course_id>/attendance/checkin", methods=["POST"])
@login_required
def attendance_checkin(course_id):
    course_access(course_id)
    running = active_session(course_id)
    # Per spec: outside the Wi-Fi or the timer window nothing happens.
    if is_teacher() or not running or not on_school_network():
        return jsonify(ok=False)
    db().execute("INSERT OR IGNORE INTO att_records VALUES(?,?,?)",
                 (running["id"], g.user["id"], time.time()))
    db().commit()
    return jsonify(ok=True)


@app.route("/course/<int:course_id>/attendance/status")
@login_required
def attendance_status(course_id):
    """Polled every few seconds by the attendance page: timer and live count."""
    course_access(course_id)
    running = active_session(course_id)
    if not running:
        return jsonify(active=False, remaining=0, count=0)
    checked_in = query("SELECT COUNT(*) n FROM att_records WHERE session_id=?", running["id"], one=True)["n"]
    return jsonify(active=True, remaining=int(running["ends"] - time.time()), count=checked_in)


@app.route("/course/<int:course_id>/attendance/photo", methods=["POST"])
@login_required
def attendance_photo(course_id):
    """The teacher photographs the class; the AI counts the people so the number can be
    compared with how many students checked in."""
    course_access(course_id, teacher_only=True)
    photo = request.files.get("photo")
    if not photo or not photo.filename:
        flash("לא נבחרה תמונה", "error")
        return redirect(url_for("attendance", course_id=course_id))
    name = save_upload(photo)
    latest = query("SELECT * FROM att_sessions WHERE course_id=? ORDER BY id DESC", course_id, one=True)
    people_count, problem = ai.headcount(os.path.join(UPLOADS, name))
    if problem:
        flash(problem, "error")
    registered = query("SELECT COUNT(*) n FROM att_records WHERE session_id=?", latest["id"],
                       one=True)["n"] if latest else 0
    execute("INSERT INTO att_photos(course_id,session_id,filename,taken,ai_count,registered) "
            "VALUES(?,?,?,?,?,?)", course_id, latest["id"] if latest else None, name, time.time(),
            people_count, registered)
    return redirect(url_for("attendance", course_id=course_id))


@app.route("/course/<int:course_id>/attendance/photo/<int:photo_id>/delete", methods=["POST"])
@login_required
def photo_delete(course_id, photo_id):
    course_access(course_id, teacher_only=True)
    execute("DELETE FROM att_photos WHERE id=? AND course_id=?", photo_id, course_id)
    return redirect(url_for("attendance", course_id=course_id))


@app.route("/course/<int:course_id>/attendance/export.csv")
@login_required
def attendance_export(course_id):
    """The 'most important feature': spreadsheet with per-student attendance."""
    course_access(course_id, teacher_only=True)
    att_sessions = query("SELECT * FROM att_sessions WHERE course_id=? ORDER BY id", course_id)
    students = query("SELECT u.* FROM users u JOIN enroll e ON e.user_id=u.id WHERE e.course_id=? "
                     "ORDER BY u.name", course_id)
    present = {(row["session_id"], row["user_id"]) for row in query(
        "SELECT * FROM att_records WHERE session_id IN (SELECT id FROM att_sessions "
        "WHERE course_id=?)", course_id)}
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["שם", "שם משתמש"] + [format_timestamp(att_session["started"])
                                         for att_session in att_sessions] + ["סה\"כ נוכחות", "אחוז"])
    for student in students:
        marks = [(att_session["id"], student["id"]) in present for att_session in att_sessions]
        present_count = sum(marks)
        share = "%d%%" % (100 * present_count / len(att_sessions)) if att_sessions else "0%"
        writer.writerow([student["name"], student["username"]] +
                        ["V" if was_present else "X" for was_present in marks] + [present_count, share])
    data = "\ufeff" + output.getvalue()  # BOM so Excel opens Hebrew correctly
    return Response(data, mimetype="text/csv; charset=utf-8", headers={
        "Content-Disposition": "attachment; filename=attendance_course_%d.csv" % course_id})


# ------------------------------------------------------------------- notes
@app.route("/course/<int:course_id>/notes", methods=["GET", "POST"])
@login_required
def notes(course_id):
    """Teacher schedules lessons; students comment on a lesson once it has started."""
    course = course_access(course_id)
    if request.method == "POST":
        if not is_teacher():
            abort(403)
        form = request.form
        when = parse_datetime("%s %s" % (form.get("date"), form.get("start")), "%Y-%m-%d %H:%M")
        if not when:
            flash("תאריך או שעה לא תקינים", "error")
        elif is_past(when):
            flash("לא ניתן לקבוע שיעור לתאריך או לשעה שכבר עברו", "error")
        else:
            execute("INSERT INTO lessons(course_id,topic,date,start) VALUES(?,?,?,?)",
                    course_id, form["topic"], form["date"], form["start"])
            flash("קבעת שיעור לתאריך %s בנושא %s האפשרות להגיב תתחיל בשעה %s" % (
                when.strftime("%d/%m/%Y"), form["topic"], form["start"]), "ok")
        return redirect(url_for("notes", course_id=course_id))
    lessons = query("SELECT * FROM lessons WHERE course_id=? ORDER BY date DESC, start DESC", course_id)
    return render_template("notes.html", course=course, lessons=lessons)


def lesson_open(lesson_row):
    """True once the lesson's start time has passed (students may comment from then on)."""
    start = datetime.strptime(lesson_row["date"] + " " + lesson_row["start"], "%Y-%m-%d %H:%M")
    return datetime.now() >= start


@app.route("/lesson/<int:lesson_id>")
@login_required
def lesson(lesson_id):
    lesson_row = query("SELECT * FROM lessons WHERE id=?", lesson_id, one=True) or abort(404)
    course = course_access(lesson_row["course_id"])
    return render_template("lesson.html", course=course, lesson=lesson_row,
                           comments_open=lesson_open(lesson_row) or is_teacher())


@app.route("/lesson/<int:lesson_id>/comments", methods=["GET", "POST"])
@login_required
def lesson_comments(lesson_id):
    """GET: the comment feed as JSON (polled by the page). POST: adds a comment;
    a student may post as "student" to stay anonymous to the class."""
    lesson_row = query("SELECT * FROM lessons WHERE id=?", lesson_id, one=True) or abort(404)
    course_access(lesson_row["course_id"])
    if request.method == "POST":
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        body = data.get("body")
        body = body.strip()[:MAX_COMMENT_CHARS] if isinstance(body, str) else ""
        if not body or not (lesson_open(lesson_row) or is_teacher()):
            return jsonify(ok=False), 400
        label = g.user["name"] if (is_teacher() or not data.get("anon")) else "student"
        execute("INSERT INTO comments(lesson_id,user_id,label,body,ts) VALUES(?,?,?,?,?)",
                lesson_id, g.user["id"], label, body, time.time())
        return jsonify(ok=True)
    rows = query("SELECT c.label, c.body, c.ts, u.role FROM comments c JOIN users u ON u.id=c.user_id "
                 "WHERE lesson_id=? ORDER BY c.id", lesson_id)
    return jsonify([dict(label=row["label"], body=row["body"], time=format_timestamp(row["ts"], "%d/%m %H:%M"),
                         teacher=row["role"] == "teacher") for row in rows])


# ------------------------------------------------------------------- polls
# A poll "run" plays the questions one after the other: POLL_ANSWER_SECONDS to answer, then
# POLL_REVEAL_SECONDS showing the right answer. Everything is computed from the run's start
# time, so all phones stay in step without the server keeping any timer.
def poll_run_state(run_row, poll):
    """Where a running poll is now: question index, phase ('answer' / 'reveal'), seconds left."""
    questions = json.loads(poll["data"])
    elapsed = time.time() - run_row["started"]
    seconds_per_question = POLL_ANSWER_SECONDS + POLL_REVEAL_SECONDS
    index = int(elapsed // seconds_per_question)
    if index >= len(questions):
        return dict(finished=True, total=len(questions))
    within_question = elapsed - index * seconds_per_question
    phase = "answer" if within_question < POLL_ANSWER_SECONDS else "reveal"
    phase_end = POLL_ANSWER_SECONDS if phase == "answer" else seconds_per_question
    remaining = int(phase_end - within_question) + 1
    return dict(finished=False, idx=index, phase=phase, remaining=remaining, total=len(questions))


def run_counts(run_id, question_index, option_count):
    """How many students chose each option of one question."""
    rows = query("SELECT opt, COUNT(*) n FROM answers WHERE run_id=? AND qidx=? GROUP BY opt",
                 run_id, question_index)
    counts = [0] * option_count
    for row in rows:
        if 0 <= row["opt"] < option_count:
            counts[row["opt"]] = row["n"]
    return counts


@app.route("/course/<int:course_id>/polls")
@login_required
def polls(course_id):
    course = course_access(course_id)
    saved_polls = query("SELECT * FROM polls WHERE course_id=? ORDER BY id DESC", course_id)
    latest_run = query("SELECT r.*, p.data FROM runs r JOIN polls p ON p.id=r.poll_id "
                       "WHERE p.course_id=? ORDER BY r.id DESC LIMIT 1", course_id, one=True)
    # the joined row holds both the run's 'started' time and the poll's 'data' (its questions)
    live_run = latest_run if latest_run and not poll_run_state(latest_run, latest_run)["finished"] else None
    return render_template("polls.html", course=course, polls=saved_polls, live_run=live_run,
                           question_counts={poll["id"]: len(json.loads(poll["data"]))
                                            for poll in saved_polls})


@app.route("/course/<int:course_id>/polls/new")
@login_required
def poll_new(course_id):
    course = course_access(course_id, teacher_only=True)
    return render_template("poll_new.html", course=course)


@app.route("/course/<int:course_id>/polls/save", methods=["POST"])
@login_required
def poll_save(course_id):
    """Saves a poll sent by the editor as JSON: {title, questions: [{text, options: [...]}]}."""
    course_access(course_id, teacher_only=True)
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    questions = []
    for item in data.get("questions") or []:
        item = item if isinstance(item, dict) else {}
        options = [option for option in item.get("options") or []
                   if isinstance(option, dict) and isinstance(option.get("text"), str)
                   and option["text"].strip()][:MAX_POLL_OPTIONS]
        text = item.get("text").strip() if isinstance(item.get("text"), str) else ""
        if not text or len(options) < 2:
            return jsonify(ok=False, error="לכל שאלה נדרשים טקסט ולפחות שתי תשובות"), 400
        correct = next((index for index, option in enumerate(options) if option.get("correct")), 0)
        questions.append(dict(text=text, options=[option["text"].strip() for option in options],
                              correct=correct))
    if not questions:
        return jsonify(ok=False, error="אין שאלות"), 400
    title = data.get("title").strip() if isinstance(data.get("title"), str) else ""
    execute("INSERT INTO polls(course_id,title,data) VALUES(?,?,?)", course_id,
            title or questions[0]["text"][:40], json.dumps(questions, ensure_ascii=False))
    return jsonify(ok=True, url=url_for("polls", course_id=course_id))


@app.route("/course/<int:course_id>/polls/<int:poll_id>/delete", methods=["POST"])
@login_required
def poll_delete(course_id, poll_id):
    """Deletes a poll together with its runs and answers. Leaving the runs behind made every
    student still on the live page get a server error (500) after the poll was deleted."""
    course_access(course_id, teacher_only=True)
    if query("SELECT 1 FROM polls WHERE id=? AND course_id=?", poll_id, course_id, one=True):
        connection = db()
        connection.execute("DELETE FROM answers WHERE run_id IN (SELECT id FROM runs WHERE poll_id=?)",
                           (poll_id,))
        connection.execute("DELETE FROM runs WHERE poll_id=?", (poll_id,))
        connection.execute("DELETE FROM polls WHERE id=?", (poll_id,))
        connection.commit()
    return redirect(url_for("polls", course_id=course_id))


@app.route("/course/<int:course_id>/polls/<int:poll_id>/start", methods=["POST"])
@login_required
def poll_start(course_id, poll_id):
    course_access(course_id, teacher_only=True)
    query("SELECT 1 FROM polls WHERE id=? AND course_id=?", poll_id, course_id, one=True) or abort(404)
    run_id = execute("INSERT INTO runs(poll_id,started) VALUES(?,?)", poll_id,
                     time.time() + POLL_START_DELAY_SECONDS)
    return redirect(url_for("poll_live", run_id=run_id))


def get_run(run_id):
    """(run, poll, course) of a poll run the user may see; 404 if the run or its poll is gone."""
    run_row = query("SELECT * FROM runs WHERE id=?", run_id, one=True) or abort(404)
    poll = query("SELECT * FROM polls WHERE id=?", run_row["poll_id"], one=True) or abort(404)
    return run_row, poll, course_access(poll["course_id"])


@app.route("/poll-run/<int:run_id>")
@login_required
def poll_live(run_id):
    run_row, poll, course = get_run(run_id)
    return render_template("poll_live.html", poll_run=run_row, poll=poll, course=course)


@app.route("/poll-run/<int:run_id>/state")
@login_required
def poll_state(run_id):
    """Polled every 0.7 s by the live page. Answer counts are shown to the teacher at once and
    to students only in the reveal phase, so students cannot copy the majority."""
    run_row, poll, _course = get_run(run_id)
    questions = json.loads(poll["data"])
    if run_row["started"] > time.time():
        return jsonify(finished=False, waiting=True, total=len(questions))
    state = poll_run_state(run_row, poll)
    if state["finished"]:
        return jsonify(state)
    question = questions[state["idx"]]
    state["question"] = question["text"]
    state["options"] = question["options"]
    mine = query("SELECT opt FROM answers WHERE run_id=? AND qidx=? AND user_id=?",
                 run_id, state["idx"], g.user["id"], one=True)
    state["mine"] = mine["opt"] if mine else None
    if state["phase"] == "reveal" or is_teacher():
        state["counts"] = run_counts(run_id, state["idx"], len(question["options"]))
    if state["phase"] == "reveal":
        state["correct"] = question["correct"]
    return jsonify(state)


@app.route("/poll-run/<int:run_id>/answer", methods=["POST"])
@login_required
def poll_answer(run_id):
    """A student's answer to the current question (may be changed until the time is up)."""
    run_row, poll, _course = get_run(run_id)
    if is_teacher() or run_row["started"] > time.time():
        return jsonify(ok=False), 400
    state = poll_run_state(run_row, poll)
    if state["finished"] or state["phase"] != "answer":
        return jsonify(ok=False), 400
    data = request.get_json(silent=True)
    option = data.get("opt") if isinstance(data, dict) else None
    option_count = len(json.loads(poll["data"])[state["idx"]]["options"])
    # must be a whole number that matches one of the options (bool is an int in Python: refuse it)
    if not isinstance(option, int) or isinstance(option, bool) or not 0 <= option < option_count:
        return jsonify(ok=False), 400
    db().execute("INSERT OR REPLACE INTO answers VALUES(?,?,?,?)",
                 (run_id, state["idx"], g.user["id"], option))
    db().commit()
    return jsonify(ok=True)


@app.route("/poll/<int:poll_id>/review")
@login_required
def poll_review(poll_id):
    """Results of the latest run of a poll, question by question, with the user's own answer."""
    poll = query("SELECT * FROM polls WHERE id=?", poll_id, one=True) or abort(404)
    course = course_access(poll["course_id"])
    last_run = query("SELECT * FROM runs WHERE poll_id=? ORDER BY id DESC LIMIT 1", poll_id, one=True)
    results = []
    for index, question in enumerate(json.loads(poll["data"])):
        option_count = len(question["options"])
        mine = query("SELECT opt FROM answers WHERE run_id=? AND qidx=? AND user_id=?",
                     last_run["id"], index, g.user["id"], one=True) if last_run else None
        counts = run_counts(last_run["id"], index, option_count) if last_run else [0] * option_count
        results.append(dict(text=question["text"], options=question["options"],
                            correct=question["correct"], counts=counts,
                            mine=mine["opt"] if mine else None))
    return render_template("poll_review.html", course=course, poll=poll, questions=results)


# -------------------------------------------------------------- recordings
SYNC_SUMMARY_CHARS = 20000  # longer transcripts are summarized in the background


def job_message(recording):
    """Hebrew status line of a recording, or "" when there is nothing to report."""
    status, stage = recording["status"], recording["stage"]
    if status == "queued":
        if stage == "waiting":
            return "שירות ה-AI עמוס כרגע. העיבוד ימשיך אוטומטית בעוד כמה דקות."
        return "ממתין בתור לעיבוד..."
    if status == "processing":
        if stage == "transcribe":
            return "מתמלל את ההרצאה: חלק %d מתוך %d..." % (recording["done"] + 1, recording["total"])
        if stage == "summary":
            return "כותב את הסיכום..."
        return "מחלץ את האודיו מההקלטה..."
    if status == "error":
        return recording["error"] or "העיבוד נכשל."
    if status == "done":
        return "הסיכום מוכן ✔"
    return ""


def transcript_upload():
    """(saved name or None, error message or None) for the optional transcript field."""
    transcript = request.files.get("transcript")
    if not transcript or not transcript.filename:
        return None, None
    extension = transcript.filename.rsplit(".", 1)[-1].lower()
    if extension not in ("txt", "vtt", "srt"):
        return None, "תמלול חייב להיות קובץ txt, vtt או srt"
    name = "%s_transcript.%s" % (uuid.uuid4().hex[:10], extension)
    transcript.save(os.path.join(UPLOADS, name))
    return name, None


def recording_name(extension):
    return "%s_recording.%s" % (uuid.uuid4().hex[:10], extension)


def add_recording(course_id, filename, original_name, transcript):
    """Saves the row and, when AI is configured, starts summarizing right away."""
    recording_id = execute("INSERT INTO recordings(course_id,filename,transcript,uploaded,title) "
                           "VALUES(?,?,?,?,?)", course_id, filename, transcript, time.time(),
                           original_name[:200])
    if ai.ai_enabled():
        jobs.enqueue(recording_id)
    return recording_id


@app.route("/course/<int:course_id>/summaries", methods=["GET", "POST"])
@login_required
def summaries(course_id):
    course = course_access(course_id)
    if request.method == "POST":  # plain form upload, used when JavaScript is unavailable
        if not is_teacher():
            abort(403)
        recording = request.files.get("recording")
        if not recording or not recording.filename:
            flash("לא נבחרה הקלטה", "error")
        elif not uploads.extension(recording.filename):
            flash("סוג הקובץ לא נתמך. יש לבחור קובץ וידאו או אודיו.", "error")
        else:
            transcript_name, problem = transcript_upload()
            if problem:
                flash(problem, "error")
            else:
                name = recording_name(uploads.extension(recording.filename))
                recording.save(os.path.join(UPLOADS, name))
                add_recording(course_id, name, recording.filename, transcript_name)
        return redirect(url_for("summaries", course_id=course_id))
    recordings = query("SELECT * FROM recordings WHERE course_id=? ORDER BY id DESC", course_id)
    if any(recording["status"] in jobs.ACTIVE for recording in recordings):
        jobs.start_worker()
    return render_template("summaries.html", course=course, recordings=recordings,
                           job_message=job_message, max_mb=uploads.MAX_BYTES // 1048576,
                           ffmpeg_ok=bool(media.ffmpeg_path()))


@app.errorhandler(uploads.UploadError)
def upload_error(error):
    return jsonify(error=str(error), **error.extra), error.status


# Large recordings are uploaded in pieces: start -> chunk, chunk, ... -> finish (see uploads.py).
@app.route("/course/<int:course_id>/upload", methods=["POST"])
@login_required
def upload_start(course_id):
    course_access(course_id, teacher_only=True)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    upload_id, received = uploads.start(PARTIAL, g.user["id"], course_id,
                                        str(data.get("filename", "")), data.get("size"),
                                        data.get("modified"))
    # If the answer to "finish" got lost, the browser asks again: do not upload it all twice.
    done = uploads.finished(PARTIAL, upload_id)
    if done and query("SELECT 1 FROM recordings WHERE id=? AND filename=?", *done, one=True):
        uploads.discard(PARTIAL, upload_id)
        return jsonify(recording=done[0])
    return jsonify(id=upload_id, received=received, chunk=uploads.CHUNK_BYTES)


@app.route("/course/<int:course_id>/upload/<upload_id>", methods=["PUT"])
@login_required
def upload_chunk(course_id, upload_id):
    course_access(course_id, teacher_only=True)
    offset = request.args.get("offset", type=int)
    return jsonify(received=uploads.append(PARTIAL, upload_id, g.user["id"], offset,
                                           request.stream, request.content_length))


@app.route("/course/<int:course_id>/upload/<upload_id>/finish", methods=["POST"])
@login_required
def upload_finish(course_id, upload_id):
    course_access(course_id, teacher_only=True)
    upload_info = uploads.info(PARTIAL, upload_id, g.user["id"])
    if upload_info["cid"] != course_id:
        abort(404)
    transcript_name, problem = transcript_upload()
    if problem:
        return jsonify(error=problem), 400
    name = recording_name(uploads.extension(upload_info["filename"]))
    try:
        uploads.finish(PARTIAL, upload_id, g.user["id"], os.path.join(UPLOADS, name))
    except uploads.UploadError:
        if transcript_name:
            os.remove(os.path.join(UPLOADS, transcript_name))
        raise
    recording_id = add_recording(course_id, name, upload_info["filename"], transcript_name)
    uploads.remember(PARTIAL, upload_id, recording_id, name)
    return jsonify(recording=recording_id)


@app.route("/course/<int:course_id>/summaries/status")
@login_required
def summaries_status(course_id):
    course_access(course_id)
    recordings = query("SELECT * FROM recordings WHERE course_id=?", course_id)
    if any(recording["status"] in jobs.ACTIVE for recording in recordings):
        jobs.start_worker()  # also resumes jobs left over from before a restart
    return jsonify({str(recording["id"]): dict(status=recording["status"], message=job_message(recording))
                    for recording in recordings})


def get_recording(recording_id):
    """(recording, course) for a recording the user may see."""
    recording = query("SELECT * FROM recordings WHERE id=?", recording_id, one=True) or abort(404)
    return recording, course_access(recording["course_id"])


@app.route("/recording/<int:recording_id>/summary", methods=["POST"])
@login_required
def recording_summary(recording_id):
    """Returns the saved summary, or starts / runs the summarization when there is none yet."""
    recording, _course = get_recording(recording_id)
    if recording["summary"] and not ai.is_failed_summary(recording["summary"]):
        return jsonify(summary=recording["summary"], saved=True)
    # Long work runs in the background. It starts here for recordings without a transcript
    # (such as ones uploaded before this feature); after a failure only the teacher restarts it.
    if recording["status"] in jobs.ACTIVE or recording["status"] == "error":
        return jsonify(summary=job_message(recording), saved=False)
    if ai.ai_enabled() and not recording["transcript"]:
        jobs.enqueue(recording_id)
        return jsonify(summary="העיבוד התחיל. בהרצאה ארוכה הוא נמשך כמה דקות; "
                               "ההתקדמות מוצגת ליד ההקלטה.", saved=False)
    text = read_text(os.path.join(UPLOADS, recording["transcript"]), None) if recording["transcript"] else ""
    if ai.ai_enabled() and len(text) > SYNC_SUMMARY_CHARS:  # too slow for a waiting request
        jobs.enqueue(recording_id)
        return jsonify(summary="הסיכום בהכנה. ההתקדמות מוצגת ליד ההקלטה.", saved=False)
    summary = ai.summarize_lecture(text)
    # the "no transcript" notice and AI-failure stand-ins are not cached as real summaries
    saved = bool(text.strip()) and not ai.is_failed_summary(summary)
    if saved:
        execute("UPDATE recordings SET summary=? WHERE id=?", summary, recording_id)
    return jsonify(summary=summary, saved=saved)


@app.route("/recording/<int:recording_id>/retry", methods=["POST"])
@login_required
def recording_retry(recording_id):
    recording, course = get_recording(recording_id)
    course_access(course["id"], teacher_only=True)
    if recording["status"] == "error" and ai.ai_enabled():
        jobs.enqueue(recording_id)
    return redirect(url_for("summaries", course_id=course["id"]))


@app.route("/recording/<int:recording_id>/summary.txt")
@login_required
def recording_summary_download(recording_id):
    recording, _course = get_recording(recording_id)
    return Response((recording["summary"] or "").encode("utf-8"), mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=summary_%d.txt" % recording_id})


@app.route("/recording/<int:recording_id>/delete", methods=["POST"])
@login_required
def recording_delete(recording_id):
    recording, course = get_recording(recording_id)
    course_access(course["id"], teacher_only=True)
    execute("DELETE FROM recordings WHERE id=?", recording_id)
    # recordings are large: free the disk space too (a running job notices the missing row)
    for name in (recording["filename"], recording["transcript"]):
        if name:
            try:
                os.remove(os.path.join(UPLOADS, name))
            except OSError:
                pass
    shutil.rmtree(jobs.work_dir(recording_id, recording["filename"]), ignore_errors=True)
    return redirect(url_for("summaries", course_id=course["id"]))


# ---------------------------------------------------------------- homework
@app.route("/course/<int:course_id>/homework", methods=["GET", "POST"])
@login_required
def homework(course_id):
    """Lists the homework boxes; the teacher creates new ones (unique name, future deadline)."""
    course = course_access(course_id)
    if request.method == "POST":
        if not is_teacher():
            abort(403)
        name = request.form.get("name", "").strip()
        due = parse_datetime(request.form.get("due"), "%Y-%m-%dT%H:%M")
        if not name:
            flash("יש להזין שם למטלה", "error")
        elif query("SELECT 1 FROM boxes WHERE course_id=? AND lower(trim(name))=lower(?)",
                   course_id, name, one=True):
            flash("כבר קיימת מטלה בשם \"%s\" בקורס הזה" % name, "error")
        elif not due:
            flash("תאריך או שעה לא תקינים", "error")
        elif is_past(due):
            flash("לא ניתן לקבוע מועד הגשה שכבר עבר", "error")
        else:
            execute("INSERT INTO boxes(course_id,name,due) VALUES(?,?,?)", course_id, name, due.timestamp())
        return redirect(url_for("homework", course_id=course_id))
    boxes = query("SELECT * FROM boxes WHERE course_id=? ORDER BY id DESC", course_id)
    return render_template("homework.html", course=course, boxes=boxes)


def get_box(box_id):
    """(box, course) for a homework box the user may see."""
    box_row = query("SELECT * FROM boxes WHERE id=?", box_id, one=True) or abort(404)
    return box_row, course_access(box_row["course_id"])


@app.route("/box/<int:box_id>/delete", methods=["POST"])
@login_required
def box_delete(box_id):
    box_row, course = get_box(box_id)
    course_access(course["id"], teacher_only=True)
    for submission_row in query("SELECT filename FROM submissions WHERE box_id=?", box_id):
        try:
            os.remove(os.path.join(UPLOADS, submission_row["filename"]))
        except OSError:
            pass
    db().execute("DELETE FROM submissions WHERE box_id=?", (box_id,))
    execute("DELETE FROM boxes WHERE id=?", box_id)
    flash("המטלה \"%s\" נמחקה" % box_row["name"], "ok")
    return redirect(url_for("homework", course_id=course["id"]))


def late_label(box_row, submitted_at):
    """(Hebrew text, is_late) - "on time", or "late (N hours)" rounded up."""
    if submitted_at <= box_row["due"]:
        return "המטלה הוגשה בזמן", False
    late_seconds = int(submitted_at - box_row["due"])
    hours = max(1, -(-late_seconds // 3600))  # -(-x // y) rounds up; at least 1 hour
    return "המטלה הוגשה באיחור (%d שעות)" % hours, True


@app.route("/box/<int:box_id>", methods=["GET", "POST"])
@login_required
def box(box_id):
    """A homework box. Teacher: change the deadline, see every submission.
    Student: upload (or replace) their own work and see only it."""
    box_row, course = get_box(box_id)
    if request.method == "POST":
        if is_teacher():
            if "due" in request.form:  # "שינוי" (change deadline)
                due = parse_datetime(request.form["due"], "%Y-%m-%dT%H:%M")
                if not due:
                    flash("תאריך או שעה לא תקינים", "error")
                elif is_past(due):
                    flash("לא ניתן לקבוע מועד הגשה שכבר עבר", "error")
                else:
                    execute("UPDATE boxes SET due=? WHERE id=?", due.timestamp(), box_id)
        else:
            work = request.files.get("work")
            if work and work.filename:
                try:
                    text = submission_review.text_of_upload(work)
                except submission_review.SubmissionFileError as error:
                    flash(str(error), "error")
                    return redirect(url_for("box", box_id=box_id))
                name = save_upload(work)
                db().execute("DELETE FROM submissions WHERE box_id=? AND user_id=?", (box_id, g.user["id"]))
                execute("INSERT INTO submissions(box_id,user_id,filename,orig,ts,text) VALUES(?,?,?,?,?,?)",
                        box_id, g.user["id"], name, work.filename, time.time(), text)
                flash("העבודה הוגשה בהצלחה", "ok")
        return redirect(url_for("box", box_id=box_id))
    if is_teacher():
        submissions = query("SELECT s.*, u.name FROM submissions s JOIN users u ON u.id=s.user_id "
                            "WHERE box_id=? ORDER BY s.ts", box_id)
    else:
        submissions = query("SELECT s.*, u.name FROM submissions s JOIN users u ON u.id=s.user_id "
                            "WHERE box_id=? AND user_id=?", box_id, g.user["id"])
    items = [dict(submission=submission_row, lateness=late_label(box_row, submission_row["ts"]))
             for submission_row in submissions]
    return render_template("box.html", course=course, box=box_row, items=items,
                           due_input=datetime.fromtimestamp(box_row["due"]).strftime("%Y-%m-%dT%H:%M"))


def get_submission(submission_id):
    """(submission, box, course); students may open only their own submission."""
    submission_row = query("SELECT * FROM submissions WHERE id=?", submission_id, one=True) or abort(404)
    box_row, course = get_box(submission_row["box_id"])
    if not is_teacher() and submission_row["user_id"] != g.user["id"]:
        abort(403)
    return submission_row, box_row, course


@app.route("/submission/<int:submission_id>")
@login_required
def submission(submission_id):
    submission_row, box_row, course = get_submission(submission_id)
    owner = query("SELECT name FROM users WHERE id=?", submission_row["user_id"], one=True)["name"]
    return render_template("submission.html", submission=submission_row, box=box_row, course=course,
                           owner=owner, lateness=late_label(box_row, submission_row["ts"]),
                           kind=submission_review.kind_of(submission_row))


@app.route("/submission/<int:submission_id>/review", methods=["POST"], endpoint="submission_review")
@login_required
def submission_ai_review(submission_id):
    """AI deep review of one submission, compared with the other submissions in the box."""
    submission_row, _box, _course = get_submission(submission_id)
    peers = query("SELECT id, filename, orig, text FROM submissions WHERE box_id=? AND id!=? ORDER BY ts",
                  submission_row["box_id"], submission_id)
    try:
        review = submission_review.deep_review(submission_row, peers, UPLOADS)
    except submission_review.ReviewInputError as error:
        return jsonify(error=str(error)), error.status
    return jsonify(review=review)


# ------------------------------------------------- tab 6: participants/export
@app.route("/course/<int:course_id>/more", methods=["GET", "POST"])
@login_required
def more(course_id):
    course = course_access(course_id)
    if request.method == "POST" and is_teacher() and request.form.get("body", "").strip():
        execute("INSERT INTO announcements(course_id,body,ts) VALUES(?,?,?)", course_id,
                request.form["body"].strip(), time.time())
        return redirect(url_for("more", course_id=course_id))
    announcements = query("SELECT * FROM announcements WHERE course_id=? ORDER BY id DESC", course_id)
    people = query("SELECT u.name, u.username FROM users u JOIN enroll e ON e.user_id=u.id "
                   "WHERE e.course_id=? ORDER BY u.name", course_id)
    return render_template("more.html", course=course, announcements=announcements, people=people)


@app.route("/course/<int:course_id>/announcement/<int:announcement_id>/delete", methods=["POST"])
@login_required
def announcement_delete(course_id, announcement_id):
    course_access(course_id, teacher_only=True)
    execute("DELETE FROM announcements WHERE id=? AND course_id=?", announcement_id, course_id)
    return redirect(url_for("more", course_id=course_id))


@app.route("/media/<name>", endpoint="media")
@login_required
def media_file(name):
    """Serves an uploaded file, but only to users of the course it belongs to
    (and a homework file only to the teacher and the student who submitted it)."""
    name = secure_filename(name)
    for table in ("att_photos", "recordings"):
        row = query("SELECT course_id FROM %s WHERE filename=?" % table, name, one=True)
        if row:
            course_access(row["course_id"])
            return send_from_directory(UPLOADS, name)
    row = query("SELECT b.course_id, s.user_id FROM submissions s JOIN boxes b ON b.id=s.box_id "
                "WHERE s.filename=?", name, one=True)
    if row:
        course_access(row["course_id"])
        if not is_teacher() and row["user_id"] != g.user["id"]:
            abort(403)
        return send_from_directory(UPLOADS, name)
    abort(404)


@app.errorhandler(413)
def too_large(_error):
    message = "הקובץ גדול מדי להעלאה בדרך זו."
    return ("<!doctype html><html lang='he' dir='rtl'><meta charset='utf-8'>"
            "<p>%s <a href='javascript:history.back()'>חזרה</a></p>" % message), 413


@app.route("/sw.js")
def service_worker():
    response = send_from_directory(os.path.join(BASE_DIR, "static"), "sw.js")
    response.headers["Service-Worker-Allowed"] = "/"
    return response


@app.context_processor
def inject_template_globals():
    """Values every template can use."""
    return dict(ai_on=ai.ai_enabled(), work_accept=submission_files.ACCEPT_ATTR)


init_db()

if __name__ == "__main__":
    jobs.start_worker()  # continue jobs that a restart interrupted
    ssl_context = "adhoc" if os.environ.get("HTTPS") == "1" else None  # needs: pip install cryptography
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False, ssl_context=ssl_context)
