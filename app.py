"""
College attendance tracker — Flask + SQLite (Turso in production).

Two independent buckets must each stay >= 50%:
  * "lt": Lectures + Tutorials combined
  * "pr": Practicals
Every timetable slot on every date is one class (back-to-back repeats are NOT merged).

Run locally:  flask --app app run --debug
"""
import base64
import calendar
import hashlib
import json
import math
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta
from fractions import Fraction
from functools import wraps
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)

import db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "public", "static")  # Vercel serves public/ from its CDN

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static",
            template_folder=os.path.join(BASE_DIR, "templates"))

_secret = os.environ.get("SECRET_KEY")
if not _secret:
    if os.environ.get("VERCEL"):
        raise RuntimeError("SECRET_KEY environment variable must be set in production")
    _secret = "dev-only-insecure-key"
app.config.update(
    SECRET_KEY=_secret,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("VERCEL")),
    PERMANENT_SESSION_LIFETIME=timedelta(days=180),
    SEND_FILE_MAX_AGE_DEFAULT=7 * 86400,
)

TZ = ZoneInfo(os.environ.get("APP_TZ", "Asia/Kolkata"))  # decides what "today" is
REQUIRED = Fraction(min(99, max(1, int(os.environ.get("REQUIRED_PERCENT", "50")))), 100)
REQ_PCT = int(REQUIRED * 100)

# Google is the only way to sign in, so both values are required.
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_ENABLED = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
TYPES = {"lecture": "Lecture", "tutorial": "Tutorial", "practical": "Practical"}
BUCKET_OF = {"lecture": "lt", "tutorial": "lt", "practical": "pr"}
BUCKETS = [("lt", "Lectures + Tutorials"), ("pr", "Practicals")]
NAV = [("dashboard", "Dashboard"), ("attendance", "Attendance"), ("timetable", "Timetable"),
       ("holidays", "Holidays"), ("settings", "Settings")]
# Timetable grid: Monday–Saturday, hourly slots 8:00–8:50 … 18:00–18:50.
# A practical fills two slots in a row (e.g. 14:00–15:50) but is still ONE class.
GRID_DAYS = range(6)
GRID_HOURS = range(8, 19)
SPAN = {"lecture": 1, "tutorial": 1, "practical": 2}


def _asset_version():
    """Tag added to CSS/JS links so browsers fetch new files after an update.

    On Vercel, public/ goes to the CDN and isn't visible to this function, so the
    files can't be hashed there: use the deployed commit instead."""
    deploy = os.environ.get("VERCEL_GIT_COMMIT_SHA") or os.environ.get("VERCEL_DEPLOYMENT_ID")
    if deploy:
        return hashlib.md5(deploy.encode()).hexdigest()[:8]
    h = hashlib.md5()
    for name in ("style.css", "app.js"):
        try:
            with open(os.path.join(STATIC_DIR, name), "rb") as f:
                h.update(f.read())
        except OSError:
            h.update(secrets.token_bytes(8))  # unknown version: never reuse an old tag
    return h.hexdigest()[:8]


ASSET_V = _asset_version()


# =============================================================================
# Attendance math  (the tricky part — all integer/Fraction arithmetic, no floats)
# =============================================================================
def bucket_stats(present, held, remaining, req=REQUIRED):
    """
    Work out where one bucket stands.

    present   – slot-instances marked 1 (present)
    held      – slot-instances marked 1 or 0. Unmarked (NULL) classes are ignored,
                so "held so far" means "classes you have recorded".
                Cancelled classes are left out of all three numbers.
    remaining – scheduled slot-instances from today to semester end (holidays
                skipped) that are not yet marked. This is the most classes that
                can still happen, so it caps every answer below.
    req       – required fraction, 1/2 for 50%.

    Let p = present, h = held, R = remaining, T = req.

    1) Current %:  p / h   (undefined while h == 0).

    2) Below T — classes needed ("need"):
       the smallest x of consecutive future presents with (p + x) / (h + x) >= T
           p + x >= T*h + T*x
           x*(1 - T) >= T*h - p
           x >= (T*h - p) / (1 - T)          -> x = ceil(...)
       For T = 1/2 this is simply x = h - 2p.
       If x > R it can't be done this semester; the best you can reach by
       attending everything is (p + R) / (h + R).

    3) At/above T — classes you can skip right now ("skip_now"):
       the largest y of consecutive future absences with p / (h + y) >= T
           p >= T*h + T*y
           y <= p/T - h                      -> y = floor(...)
       For T = 1/2 this is y = 2p - h. Capped at R (you can't miss classes
       that don't exist). Skipping these keeps you >= T at every moment.

    4) Semester-end view ("attend_min" / "can_miss_by_end"):
       if you attend a of the R remaining classes, the final % is
       (p + a) / (h + R). It reaches T when a >= T*(h + R) - p, so
           attend_min      = max(0, ceil(T*(h + R) - p))
           can_miss_by_end = R - attend_min   (if attend_min <= R)
       This is a looser budget than (3): it only cares about the final number,
       and assumes you attend the rest. Shown as secondary info.
    """
    p, h, R, T = present, held, remaining, req
    s = {"present": p, "held": h, "absent": h - p, "remaining": R}
    s["pct"] = (p / h * 100) if h else None
    s["ok"] = h == 0 or Fraction(p, h) >= T

    # (2) classes needed to climb back to T
    if s["ok"]:
        s["need"] = 0
    else:
        s["need"] = math.ceil((T * h - p) / (1 - T))
    s["need_feasible"] = s["need"] <= R
    s["max_pct"] = ((p + R) / (h + R) * 100) if (h + R) else None

    # (3) consecutive classes you can miss and still be >= T throughout
    s["skip_now"] = min(R, max(0, math.floor(p / T - h))) if s["ok"] else 0

    # (4) semester-end budget, assuming you attend whatever you don't skip
    attend_min = max(0, math.ceil(T * (h + R) - p))
    s["attend_min"] = attend_min
    s["end_feasible"] = attend_min <= R
    s["can_miss_by_end"] = R - attend_min if s["end_feasible"] else 0
    return s


def plural(n, word="class", plural_word=None):
    return f"{n} {word if n == 1 else (plural_word or word + 'es')}"


def more(n):
    return f"{n} more class{'' if n == 1 else 'es'}"


def describe(s):
    """Turn bucket_stats() numbers into the headline + detail lines on a card."""
    R = s["remaining"]
    if s["held"] == 0:
        if R == 0:
            return "No classes yet", "Add classes to your timetable to start tracking."
        return ("Nothing marked yet",
                f"Attend at least {s['attend_min']} of the {plural(R)} remaining to finish ≥{REQ_PCT}%.")
    if s["ok"]:
        if R == 0:
            return "Requirement met", "No classes left this semester."
        if s["skip_now"] == 0:
            head = f"Right at {REQ_PCT}% — don't miss the next class"
        else:
            head = f"You can miss {more(s['skip_now'])}"
        if s["can_miss_by_end"] > s["skip_now"]:
            detail = (f"If you attend the rest, you can miss up to {s['can_miss_by_end']} of the "
                      f"{plural(R)} remaining by semester end.")
        else:
            detail = f"{plural(R)} remaining this semester."
        return head, detail
    # below the line
    if R == 0:
        return f"Ended below {REQ_PCT}%", "No classes left this semester."
    if not s["need_feasible"]:
        return (f"Can't reach {REQ_PCT}% this semester",
                f"Even attending all {plural(R)} left gets you to {fmt_pct(s['max_pct'])}.")
    return (f"You need to attend {more(s['need'])} to hit {REQ_PCT}%",
            f"Attend them back-to-back. {plural(R)} remaining this semester.")


def fmt_pct(pct):
    if pct is None:
        return "—"
    floored = math.floor(pct * 10) / 10  # never show 50.0% when it's really 49.96%
    return f"{floored:g}%"


# =============================================================================
# Helpers
# =============================================================================
def today():
    return datetime.now(TZ).date()


def parse_date(s):
    try:
        return date.fromisoformat(s or "")
    except ValueError:
        return None


def iter_days(a, b):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)


def slots_by_weekday(timetable):
    by = {i: [] for i in range(7)}
    for s in timetable:
        by[s["weekday"]].append(s)
    for lst in by.values():
        lst.sort(key=lambda s: (s["start_time"], s["end_time"], s["id"]))
    return by


def count_scheduled(by_wd, holidays, a, b):
    """Scheduled slot-instances per bucket on days a..b inclusive, skipping holidays.
    Each slot on each day is one class — two back-to-back Physics lectures count as 2."""
    per_wd = [{"lt": 0, "pr": 0} for _ in range(7)]
    for wd in range(7):
        for s in by_wd[wd]:
            per_wd[wd][BUCKET_OF[s["class_type"]]] += 1
    total = {"lt": 0, "pr": 0}
    for d in iter_days(a, b):
        if d.isoformat() in holidays:
            continue
        c = per_wd[d.weekday()]
        total["lt"] += c["lt"]
        total["pr"] += c["pr"]
    return total


def neighbor_class_day(d, step, by_wd, holidays, start, end):
    """Nearest day before/after d (step = -1/+1) that has classes and isn't a holiday."""
    x = d + timedelta(days=step)
    while start <= x <= end:
        if by_wd[x.weekday()] and x.isoformat() not in holidays:
            return x
        x += timedelta(days=step)
    return None


SEM_SQL = "SELECT * FROM semester WHERE user_id = ? AND is_active = 1 ORDER BY id DESC LIMIT 1"
TT_SQL = "SELECT * FROM timetable WHERE user_id = ? ORDER BY weekday, start_time, id"
HOL_SQL = "SELECT * FROM holidays WHERE user_id = ? ORDER BY date"

# Marks per subject/type for the active semester. Filters out marks that no longer
# line up with the timetable (slot moved to another weekday) or fall on a holiday.
STATS_SQL = """
SELECT t.subject, t.class_type,
       SUM(CASE WHEN a.status = 1 THEN 1 ELSE 0 END) AS present,
       COUNT(a.status) AS held,
       SUM(CASE WHEN (a.status IS NOT NULL OR a.cancelled = 1) AND a.date >= ?
                THEN 1 ELSE 0 END) AS settled_from_today
FROM attendance a
JOIN timetable t ON t.id = a.timetable_id AND t.user_id = a.user_id
JOIN semester s  ON s.user_id = a.user_id AND s.is_active = 1
WHERE a.user_id = ?
  AND a.date BETWEEN s.start_date AND s.end_date
  AND (CAST(strftime('%w', a.date) AS INTEGER) + 6) % 7 = t.weekday
  AND a.date NOT IN (SELECT date FROM holidays WHERE user_id = a.user_id)
GROUP BY t.subject, t.class_type
"""

MARKED_PER_DATE_SQL = """
SELECT a.date, COUNT(*) AS n
FROM attendance a JOIN timetable t ON t.id = a.timetable_id AND t.user_id = a.user_id
WHERE a.user_id = ? AND (a.status IS NOT NULL OR a.cancelled = 1) AND a.date < ?
  AND (CAST(strftime('%w', a.date) AS INTEGER) + 6) % 7 = t.weekday
GROUP BY a.date
"""


def load(*stmts):
    """Fetch the active semester plus any extra queries in ONE database round trip."""
    res = db.batch([(SEM_SQL, (g.uid,))] + list(stmts))
    sem = res[0].rows[0] if res[0].rows else None
    if sem:
        sem["start"] = parse_date(sem["start_date"])
        sem["end"] = parse_date(sem["end_date"])
    return sem, [r.rows for r in res[1:]]


def subject_breakdown(timetable, stat_rows):
    """Per-subject numbers for each bucket. A subject's lectures and tutorials are added
    together, matching the Lectures + Tutorials total. Subjects with nothing marked yet
    are included with pct = None."""
    groups = {key: {} for key, _ in BUCKETS}

    def entry(r):
        return groups[BUCKET_OF[r["class_type"]]].setdefault(
            r["subject"].lower(), {"subject": r["subject"], "present": 0, "held": 0})

    for slot in timetable:
        entry(slot)
    for r in stat_rows:
        e = entry(r)
        e["present"] += r["present"] or 0
        e["held"] += r["held"] or 0
    out = []
    for key, name in BUCKETS:
        rows = [groups[key][k] for k in sorted(groups[key])]
        for e in rows:
            e["pct"] = e["present"] / e["held"] * 100 if e["held"] else None
        out.append({"key": key, "name": name, "rows": rows})
    return out


def compute_buckets(sem, timetable, holidays, stat_rows, t):
    """Aggregate per-subject rows into the two buckets and run the math."""
    # settled_future: classes from today on that are already marked or cancelled,
    # so they no longer count as "remaining".
    present, held, settled_future = ({"lt": 0, "pr": 0} for _ in range(3))
    for r in stat_rows:
        b = BUCKET_OF[r["class_type"]]
        present[b] += r["present"] or 0
        held[b] += r["held"] or 0
        settled_future[b] += r["settled_from_today"] or 0
    if t <= sem["end"]:
        sched = count_scheduled(slots_by_weekday(timetable), holidays, max(t, sem["start"]), sem["end"])
    else:
        sched = {"lt": 0, "pr": 0}
    cards = []
    for key, name in BUCKETS:
        s = bucket_stats(present[key], held[key], max(0, sched[key] - settled_future[key]))
        s["headline"], s["detail"] = describe(s)
        s.update(key=key, name=name, pct_str=fmt_pct(s["pct"]))
        cards.append(s)
    return cards


# =============================================================================
# Request plumbing: schema, auth, CSRF
# =============================================================================
_schema_ready = False


@app.before_request
def before():
    global _schema_ready
    if request.endpoint == "static":
        return
    if not _schema_ready:
        db.init_schema(os.path.join(BASE_DIR, "schema.sql"))
        _schema_ready = True
    g.uid = session.get("uid")
    if request.method == "POST":
        token = request.form.get("csrf") or request.headers.get("X-CSRF-Token") or ""
        if not secrets.compare_digest(token, session.get("csrf", "")):
            abort(400, "Your session expired. Go back, reload the page and try again.")


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


@app.context_processor
def inject():
    return {"csrf_token": csrf_token, "NAV": NAV, "asset_v": ASSET_V, "WEEKDAYS": WEEKDAYS,
            "TYPES": TYPES, "REQ_PCT": REQ_PCT, "google_enabled": GOOGLE_ENABLED, "fmt_pct": fmt_pct}


@app.template_filter("nice_date")
def nice_date(d):
    if isinstance(d, str):
        d = parse_date(d)
    return f"{d:%a}, {d.day} {d:%b %Y}" if d else ""


@app.template_filter("clock")
def clock(hhmm):
    """'14:50' -> '2:50 PM'"""
    h, m = int(hhmm[:2]), hhmm[3:5]
    return f"{h % 12 or 12}:{m} {'AM' if h < 12 else 'PM'}"


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not g.uid:
            return redirect(url_for("login", next=request.path))
        return f(*a, **kw)
    return wrapper


def wants_json():
    return request.accept_mimetypes.best == "application/json"


def start_session(uid, username):
    session.clear()
    session.permanent = True
    session.update(uid=uid, username=username, csrf=secrets.token_urlsafe(24))


def safe_next(nxt):
    """Only ever redirect to a path on this site."""
    if nxt and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
        return nxt
    return url_for("dashboard")


@app.errorhandler(400)
def bad_request(e):
    if wants_json():
        return jsonify(ok=False, error=e.description), 400
    return render_template("message.html", title="Something went wrong", text=e.description), 400


# =============================================================================
# Auth
# =============================================================================
@app.get("/login")
def login():
    return render_template("login.html")


@app.get("/privacy")
def privacy():
    """Public page: Google requires a privacy policy URL before the app can be published."""
    return render_template("privacy.html")


# ---- Google sign-in (OpenID Connect authorization-code flow)
#   1. /auth/google           -> send the browser to Google with a one-time state + nonce
#   2. Google                 -> sends it back to /auth/google/callback with a code
#   3. /auth/google/callback  -> swap the code for an ID token, then sign in
def google_redirect_uri():
    """Must exactly match a redirect URI registered in Google Cloud."""
    scheme = "https" if os.environ.get("VERCEL") else request.scheme
    return url_for("google_callback", _external=True, _scheme=scheme)


@app.get("/auth/google")
def google_login():
    if not GOOGLE_ENABLED:
        return redirect(url_for("login"))
    flow = {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24),
            "next": request.args.get("next", "")[:200]}
    session["google"] = flow
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": GOOGLE_CLIENT_ID, "redirect_uri": google_redirect_uri(),
        "response_type": "code", "scope": "openid email",
        "state": flow["state"], "nonce": flow["nonce"], "prompt": "select_account"}))


def fetch_google_claims(code, nonce):
    """Swap the one-time code for an ID token and return its claims, or None if invalid.

    The token comes straight from Google over HTTPS, so per the OpenID Connect spec
    TLS vouches for it and its signature needn't be checked separately."""
    try:
        r = requests.post("https://oauth2.googleapis.com/token", timeout=8, data={
            "code": code, "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": google_redirect_uri(), "grant_type": "authorization_code"})
        if not r.ok:
            app.logger.warning("Google token exchange failed: HTTP %s", r.status_code)
            return None
        payload = r.json()["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        valid = (claims["aud"] == GOOGLE_CLIENT_ID
                 and claims["iss"] in ("https://accounts.google.com", "accounts.google.com")
                 and claims["exp"] > time.time() - 60
                 and claims["nonce"] == nonce and claims["sub"])
        return claims if valid else None
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as e:
        app.logger.warning("Google sign-in failed: %s", type(e).__name__)
        return None


GOOGLE_USER_SQL = ("SELECT u.id, u.username FROM google_accounts ga JOIN users u ON u.id = ga.user_id "
                   "WHERE ga.google_sub = ?")
LINK_SQL = "INSERT INTO google_accounts (google_sub, user_id, email) VALUES (?, ?, ?)"


def create_google_user(sub, email):
    """New account for a first-time Google user, with a username based on their email."""
    base = re.sub(r"[^a-z0-9_.-]", "", email.split("@")[0].lower())[:24]
    if len(base) < 3:
        base = "student"
    for name in [base] + [f"{base}-{secrets.token_hex(3)}" for _ in range(4)]:
        try:
            uid = db.execute("INSERT INTO users (username, password_hash) VALUES (?, '')", (name,)).lastrowid
        except db.IntegrityError:
            continue  # username taken: never attach to that account, just try another name
        try:
            db.execute(LINK_SQL, (sub, uid, email))
        except db.IntegrityError:  # a simultaneous sign-in already created this account
            db.execute("DELETE FROM users WHERE id = ?", (uid,))
            return db.one(GOOGLE_USER_SQL, (sub,))
        return {"id": uid, "username": name}
    raise RuntimeError("Could not create a username")


@app.get("/auth/google/callback")
def google_callback():
    if not GOOGLE_ENABLED:
        return redirect(url_for("login"))
    flow = session.pop("google", None) or {}  # single use
    back = url_for("login")
    # The state proves this reply belongs to a sign-in started in this same browser.
    if not flow or not secrets.compare_digest(request.args.get("state", "").encode(), flow["state"].encode()):
        flash("That Google sign-in expired. Please try again.", "error")
        return redirect(back)
    if request.args.get("error") or not request.args.get("code"):
        flash("Google sign-in was cancelled.", "error")
        return redirect(back)
    claims = fetch_google_claims(request.args["code"], flow["nonce"])
    if not claims:
        flash("Couldn't sign in with Google. Please try again.", "error")
        return redirect(back)

    sub, email = claims["sub"], claims.get("email", "")
    user = db.one(GOOGLE_USER_SQL, (sub,))
    user = user or create_google_user(sub, email)
    start_session(user["id"], user["username"])
    return redirect(safe_next(flow.get("next")))


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# =============================================================================
# Setup (step 1: semester dates → step 2: timetable → step 3: holidays)
# =============================================================================
def read_semester_form():
    s, e = parse_date(request.form.get("start_date")), parse_date(request.form.get("end_date"))
    if not s or not e:
        return None, None, "Enter both dates."
    if e < s:
        return None, None, "End date must be after the start date."
    if (e - s).days > 400:
        return None, None, "A semester can't be longer than 400 days."
    return s, e, None


@app.route("/setup", methods=["GET", "POST"])
@login_required
def setup():
    sem, _ = load()
    if sem:
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        s, e, error = read_semester_form()
        if not error:
            try:
                db.execute("INSERT INTO semester (user_id, start_date, end_date, is_active) VALUES (?, ?, ?, 1)",
                           (g.uid, s.isoformat(), e.isoformat()))
            except db.IntegrityError:
                pass  # double submit: a semester already exists
            session["onboarding"] = True
            return redirect(url_for("timetable"))
    return render_template("setup.html", error=error, today=today())


@app.get("/setup/done")
@login_required
def setup_done():
    session.pop("onboarding", None)
    return redirect(url_for("dashboard"))


# =============================================================================
# Dashboard
# =============================================================================
@app.get("/")
@login_required
def dashboard():
    t = today()
    sem, (tt, hol, stat_rows, marked) = load(
        (TT_SQL, (g.uid,)), (HOL_SQL, (g.uid,)),
        (STATS_SQL, (t.isoformat(), g.uid)), (MARKED_PER_DATE_SQL, (g.uid, t.isoformat())))
    if not sem:
        return redirect(url_for("setup"))
    holidays = {h["date"] for h in hol}
    by_wd = slots_by_weekday(tt)
    cards = compute_buckets(sem, tt, holidays, stat_rows, t)

    # Past classes the student forgot to mark (so the numbers above may be stale).
    marked_on = {r["date"]: r["n"] for r in marked}
    unmarked, first_unmarked = 0, None
    for d in iter_days(sem["start"], min(t - timedelta(days=1), sem["end"])):
        iso = d.isoformat()
        if iso in holidays:
            continue
        missing = len(by_wd[d.weekday()]) - marked_on.get(iso, 0)
        if missing > 0:
            unmarked += missing
            first_unmarked = first_unmarked or d

    in_range = sem["start"] <= t <= sem["end"]
    today_count = len(by_wd[t.weekday()]) if in_range and t.isoformat() not in holidays else 0

    return render_template("dashboard.html", sem=sem, cards=cards, ended=t > sem["end"],
                           not_started=t < sem["start"], today_count=today_count,
                           unmarked=unmarked, first_unmarked=first_unmarked,
                           subject_groups=subject_breakdown(tt, stat_rows), has_timetable=bool(tt))


# =============================================================================
# Attendance (day view)
# =============================================================================
def mark_value(row):
    """A stored mark as one value: "1" present, "0" absent, "c" cancelled, "" not marked."""
    return "c" if row["cancelled"] else {1: "1", 0: "0"}.get(row["status"], "")


@app.get("/attendance")
@login_required
def attendance():
    d = parse_date(request.args.get("date")) or today()
    sem, (tt, hol, marks) = load(
        (TT_SQL, (g.uid,)), (HOL_SQL, (g.uid,)),
        ("SELECT timetable_id, status, cancelled FROM attendance WHERE user_id = ? AND date = ?", (g.uid, d.isoformat())))
    if not sem:
        return redirect(url_for("setup"))
    if d < sem["start"] or d > sem["end"]:  # keep navigation inside the semester
        clamped = min(max(d, sem["start"]), sem["end"])
        return redirect(url_for("attendance", date=clamped.isoformat()))

    holidays = {h["date"]: h["reason"] for h in hol}
    by_wd = slots_by_weekday(tt)
    status = {m["timetable_id"]: mark_value(m) for m in marks}
    iso = d.isoformat()
    slots = [] if iso in holidays else [{**s, "status": status.get(s["id"], "")} for s in by_wd[d.weekday()]]
    t = today()
    return render_template(
        "attendance.html", sem=sem, day=d, slots=slots, is_today=d == t, is_future=d > t,
        holiday=iso in holidays, holiday_reason=holidays.get(iso, ""),
        prev_day=neighbor_class_day(d, -1, by_wd, holidays, sem["start"], sem["end"]),
        next_day=neighbor_class_day(d, +1, by_wd, holidays, sem["start"], sem["end"]))


def build_report(sem, timetable, holidays, marks):
    """One calendar per semester month. holidays maps date -> reason; marks maps
    (date, timetable_id) -> "1", "0" or "c". Follows the current timetable, like the totals."""
    by_wd = slots_by_weekday(timetable)
    months, first = [], sem["start"].replace(day=1)
    while first <= sem["end"]:
        weeks = []
        for week in calendar.Calendar().monthdatescalendar(first.year, first.month):
            row = []
            for d in week:
                iso = d.isoformat()
                if d.month != first.month or not sem["start"] <= d <= sem["end"]:
                    row.append(None)  # blank: another month, or outside the semester
                    continue
                off = iso in holidays
                row.append({"date": d, "holiday": off, "reason": holidays.get(iso, ""), "slots": [] if off else
                            [{**s, "status": marks.get((iso, s["id"]), "")} for s in by_wd[d.weekday()]]})
            if any(row):
                weeks.append(row)
        months.append({"id": f"{first:%Y-%m}", "name": f"{first:%B %Y}", "short": f"{first:%b}", "weeks": weeks})
        first = (first + timedelta(days=32)).replace(day=1)
    return months


@app.get("/attendance/report")
@login_required
def attendance_report():
    sem, (tt, hol, rows) = load(
        (TT_SQL, (g.uid,)), (HOL_SQL, (g.uid,)),
        ("SELECT date, timetable_id, status, cancelled FROM attendance WHERE user_id = ?", (g.uid,)))
    if not sem:
        return redirect(url_for("setup"))
    marks = {(r["date"], r["timetable_id"]): mark_value(r) for r in rows}
    return render_template("report.html", sem=sem, today=today(),
                           months=build_report(sem, tt, {h["date"]: h["reason"] for h in hol}, marks))


# Button value -> (status, cancelled) as stored. Cancelled classes keep status NULL,
# so they never reach the present or held counts.
MARKS = {"1": (1, 0), "0": (0, 0), "c": (None, 1), "": (None, 0)}


UPSERT_SQL = ("INSERT INTO attendance (user_id, date, timetable_id, status, cancelled) VALUES {values} "
              "ON CONFLICT (user_id, date, timetable_id) DO UPDATE SET status = excluded.status, "
              "cancelled = excluded.cancelled")


@app.post("/attendance/mark")
@login_required
def mark():
    """Set one slot on one date to present, absent, cancelled or not marked."""
    d = parse_date(request.form.get("date"))
    raw = request.form.get("status", "")
    try:
        tid = int(request.form.get("timetable_id", ""))
    except ValueError:
        abort(400, "Unknown class.")
    if not d or raw not in MARKS:
        abort(400, "Invalid date or status.")
    sem, (slot, hol) = load(
        ("SELECT weekday FROM timetable WHERE id = ? AND user_id = ?", (tid, g.uid)),
        ("SELECT 1 AS x FROM holidays WHERE user_id = ? AND date = ?", (g.uid, d.isoformat())))
    if not sem or not slot or hol or not (sem["start"] <= d <= sem["end"]) or slot[0]["weekday"] != d.weekday():
        abort(400, "That class isn't scheduled on this date.")
    db.execute(UPSERT_SQL.format(values="(?, ?, ?, ?, ?)"), (g.uid, d.isoformat(), tid, *MARKS[raw]))
    if wants_json():
        return jsonify(ok=True, status=raw)
    return redirect(url_for("attendance", date=d.isoformat()))


@app.post("/attendance/mark-day")
@login_required
def mark_day():
    """Mark every class on a date at once (present / absent / cancelled / clear)."""
    d = parse_date(request.form.get("date"))
    raw = request.form.get("status", "")
    if not d or raw not in MARKS:
        abort(400, "Invalid date or status.")
    sem, (slots, hol) = load(
        ("SELECT id FROM timetable WHERE user_id = ? AND weekday = ?", (g.uid, d.weekday())),
        ("SELECT 1 AS x FROM holidays WHERE user_id = ? AND date = ?", (g.uid, d.isoformat())))
    if sem and slots and not hol and sem["start"] <= d <= sem["end"]:
        args = []
        for s in slots:
            args += [g.uid, d.isoformat(), s["id"], *MARKS[raw]]
        db.execute(UPSERT_SQL.format(values=", ".join(["(?, ?, ?, ?, ?)"] * len(slots))), args)
    return redirect(url_for("attendance", date=d.isoformat()))


# =============================================================================
# Timetable
# =============================================================================
def build_grid(timetable):
    """Place classes on the weekly grid.

    Returns (cells, others). cells holds every class plus every free hour, each with its
    day, hour and span. others are classes from the older free-form timetable that don't
    line up with the grid (e.g. Sunday, or a 9:30 start); they still count as normal."""
    taken, cells, others = set(), [], []
    for s in sorted(timetable, key=lambda s: (s["weekday"], s["start_time"], s["id"])):
        hour, minute = int(s["start_time"][:2]), int(s["start_time"][3:])
        end = int(s["end_time"][:2]) * 60 + int(s["end_time"][3:])
        span = max(1, math.ceil((end - hour * 60) / 60))
        hours = {(s["weekday"], h) for h in range(hour, hour + span)}
        if (s["weekday"] in GRID_DAYS and minute == 0 and hour in GRID_HOURS
                and hour + span - 1 in GRID_HOURS and not hours & taken):
            taken |= hours
            cells.append({"day": s["weekday"], "hour": hour, "span": span, "slot": s})
        else:
            others.append(s)
    for hour in GRID_HOURS:
        for day in GRID_DAYS:
            if (day, hour) not in taken:
                cells.append({"day": day, "hour": hour, "span": 1, "slot": None,
                              "fits_two": hour + 1 in GRID_HOURS and (day, hour + 1) not in taken})
    cells.sort(key=lambda c: (c["hour"], c["day"]))
    return cells, others


@app.get("/timetable")
@login_required
def timetable():
    sem, (tt,) = load((TT_SQL, (g.uid,)))
    if not sem:
        return redirect(url_for("setup"))
    cells, others = build_grid(tt)
    subjects = sorted({s["subject"] for s in tt}, key=str.lower)
    return render_template("timetable.html", cells=cells, others=others, subjects=subjects,
                           days=GRID_DAYS, hours=GRID_HOURS, onboarding=session.get("onboarding"), count=len(tt))


@app.post("/timetable/save")
@login_required
def timetable_save():
    """Add a class at a grid position, or update an existing one (when id is given)."""
    f = request.form
    subject = " ".join(f.get("subject", "").split())[:60]
    ctype = f.get("class_type", "")
    day, hour, slot_id = (int(f.get(k, "")) if re.fullmatch(r"[0-9]{1,9}", f.get(k, "")) else None
                          for k in ("weekday", "hour", "id"))
    span = SPAN.get(ctype)
    problem = None
    if not subject:
        problem = "Enter a subject name."
    elif not span:
        problem = "Choose a class type."
    elif day not in GRID_DAYS or hour not in GRID_HOURS:
        problem = "Pick a slot on the timetable."
    elif hour + span - 1 not in GRID_HOURS:
        problem = "A practical needs two hours, so it can't start in the last slot."
    else:
        start, end = f"{hour:02d}:00", f"{hour + span - 1:02d}:50"
        clash = db.one("SELECT subject FROM timetable WHERE user_id = ? AND weekday = ? AND id <> ? "
                       "AND start_time < ? AND end_time > ?", (g.uid, day, slot_id or 0, end, start))
        if clash:
            problem = f"That overlaps with {clash['subject']} on {WEEKDAYS[day]}."
            if span == 2:
                problem += " A practical needs two free hours in a row."
    if problem:
        flash(problem, "error")
        return redirect(url_for("timetable"))

    if slot_id:
        db.execute("UPDATE timetable SET weekday = ?, subject = ?, class_type = ?, start_time = ?, end_time = ? "
                   "WHERE id = ? AND user_id = ?", (day, subject, ctype, start, end, slot_id, g.uid))
    else:
        db.execute("INSERT INTO timetable (user_id, weekday, subject, class_type, start_time, end_time) "
                   "VALUES (?, ?, ?, ?, ?, ?)", (g.uid, day, subject, ctype, start, end))
    return redirect(url_for("timetable", _anchor="grid"))


@app.post("/timetable/<int:slot_id>/delete")
@login_required
def timetable_delete(slot_id):
    # Marks for a deleted class are removed too, so they stop counting.
    db.batch([("DELETE FROM attendance WHERE user_id = ? AND timetable_id = ?", (g.uid, slot_id)),
              ("DELETE FROM timetable WHERE user_id = ? AND id = ?", (g.uid, slot_id))])
    return redirect(url_for("timetable", _anchor="grid"))


# =============================================================================
# Holidays
# =============================================================================
def group_holidays(rows):
    """Collapse consecutive dates with the same reason into ranges for display."""
    groups = []
    for h in rows:
        d = parse_date(h["date"])
        if groups and groups[-1]["reason"] == h["reason"] and groups[-1]["end"] + timedelta(days=1) == d:
            groups[-1]["end"] = d
            groups[-1]["days"] += 1
        else:
            groups.append({"start": d, "end": d, "reason": h["reason"], "days": 1})
    return groups


@app.get("/holidays")
@login_required
def holidays():
    sem, (hol,) = load((HOL_SQL, (g.uid,)))
    if not sem:
        return redirect(url_for("setup"))
    return render_template("holidays.html", sem=sem, groups=group_holidays(hol),
                           onboarding=session.get("onboarding"))


@app.post("/holidays/add")
@login_required
def holidays_add():
    sem, _ = load()
    if not sem:
        return redirect(url_for("setup"))
    a = parse_date(request.form.get("start_date"))
    b = parse_date(request.form.get("end_date")) or a
    reason = " ".join(request.form.get("reason", "").split())[:80]
    if not a:
        flash("Pick a date.", "error")
        return redirect(url_for("holidays"))
    a, b = min(a, b), max(a, b)
    a, b = max(a, sem["start"]), min(b, sem["end"])  # only days inside the semester matter
    if a > b:
        flash("Those dates are outside the semester.", "error")
        return redirect(url_for("holidays"))
    days = list(iter_days(a, b))
    args = []
    for d in days:
        args += [g.uid, d.isoformat(), reason]
    db.execute("INSERT INTO holidays (user_id, date, reason) VALUES " + ", ".join(["(?, ?, ?)"] * len(days))
               + " ON CONFLICT (user_id, date) DO UPDATE SET reason = excluded.reason", args)
    flash(f"Added {len(days)} holiday{'s' if len(days) > 1 else ''}.", "ok")
    return redirect(url_for("holidays"))


@app.post("/holidays/delete")
@login_required
def holidays_delete():
    a, b = parse_date(request.form.get("start_date")), parse_date(request.form.get("end_date"))
    if a and b:
        db.execute("DELETE FROM holidays WHERE user_id = ? AND date BETWEEN ? AND ?",
                   (g.uid, a.isoformat(), b.isoformat()))
        flash("Holiday removed.", "ok")
    return redirect(url_for("holidays"))


# =============================================================================
# Settings & reset
# =============================================================================
@app.get("/settings")
@login_required
def settings():
    sem, (past, account) = load(
        ("SELECT * FROM semester WHERE user_id = ? AND is_active = 0 ORDER BY id DESC", (g.uid,)),
        ("SELECT ga.email FROM users u LEFT JOIN google_accounts ga ON ga.user_id = u.id WHERE u.id = ?", (g.uid,)))
    if not account:  # signed-in cookie for a user that no longer exists
        session.clear()
        return redirect(url_for("login"))
    for p in past:
        p["lt_pct"] = fmt_pct(p["lt_present"] / p["lt_held"] * 100 if p["lt_held"] else None)
        p["pr_pct"] = fmt_pct(p["pr_present"] / p["pr_held"] * 100 if p["pr_held"] else None)
    return render_template("settings.html", sem=sem, past=past, account=account[0], ended=bool(sem) and today() > sem["end"])


@app.post("/settings/semester")
@login_required
def settings_semester():
    s, e, error = read_semester_form()
    if error:
        flash(error, "error")
    else:
        db.execute("UPDATE semester SET start_date = ?, end_date = ? WHERE user_id = ? AND is_active = 1",
                   (s.isoformat(), e.isoformat(), g.uid))
        flash("Semester dates saved.", "ok")
    return redirect(url_for("settings"))


@app.post("/reset")
@login_required
def reset():
    """Archive the semester (keeping final numbers) and wipe timetable, holidays, attendance."""
    t = today()
    sem, (tt, hol, stat_rows) = load((TT_SQL, (g.uid,)), (HOL_SQL, (g.uid,)),
                                     (STATS_SQL, (t.isoformat(), g.uid)))
    if sem:
        cards = {c["key"]: c for c in compute_buckets(sem, tt, {h["date"] for h in hol}, stat_rows, t)}
        db.batch([
            ("DELETE FROM attendance WHERE user_id = ?", (g.uid,)),
            ("DELETE FROM holidays WHERE user_id = ?", (g.uid,)),
            ("DELETE FROM timetable WHERE user_id = ?", (g.uid,)),
            ("UPDATE semester SET is_active = 0, archived_at = datetime('now'), lt_present = ?, lt_held = ?, "
             "pr_present = ?, pr_held = ? WHERE id = ? AND user_id = ?",
             (cards["lt"]["present"], cards["lt"]["held"], cards["pr"]["present"], cards["pr"]["held"],
              sem["id"], g.uid)),
        ])
    session.pop("onboarding", None)
    return redirect(url_for("setup"))


if __name__ == "__main__":
    app.run(debug=True)
