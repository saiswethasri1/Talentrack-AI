import json, os, re, sqlite3, time, urllib.request, urllib.error
from collections import defaultdict
from contextlib import closing
from flask import Flask, request, jsonify, send_file
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 60_000
MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]
hits = defaultdict(list)          # per visitor, last minute
auth_hits = defaultdict(list)     # sign-in / sign-up attempts, last minute
day = {"date": "", "count": 0}    # everyone together
DAILY_LIMIT = 200

# Accounts: online, set DATABASE_URL to a Postgres database so they survive restarts.
# On your own computer, with no DATABASE_URL, they go in users.db.
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
DB = os.environ.get("USERS_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.db"))
EMAIL = re.compile(r"^(?=[^@]*[a-z])(?=[^@]*\d)[a-z0-9._+-]+@gmail\.com$", re.I)
if DATABASE_URL:
    import psycopg
    DUPLICATE = psycopg.IntegrityError
else:
    DUPLICATE = sqlite3.IntegrityError
    if os.environ.get("RENDER"):   # Render erases local files, so refuse to lose accounts silently
        raise RuntimeError("Set DATABASE_URL, or accounts will be erased on every restart.")


def db():
    if DATABASE_URL:
        c = psycopg.connect(DATABASE_URL, client_encoding="utf8")
        key = "SERIAL PRIMARY KEY"
    else:
        c = sqlite3.connect(DB)
        key = "INTEGER PRIMARY KEY AUTOINCREMENT"
    c.execute(f"CREATE TABLE IF NOT EXISTS users(id {key}, email TEXT UNIQUE NOT NULL, "
              "pw TEXT NOT NULL, year INTEGER NOT NULL)")
    c.commit()
    return c


def sql(c, query, values):
    return c.execute(query.replace("?", "%s") if DATABASE_URL else query, values)


def visitor():
    return request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[-1].strip()


def auth_limited():
    who, now = visitor(), time.time()
    auth_hits[who] = [t for t in auth_hits[who] if now - t < 60]
    if len(auth_hits[who]) >= 10:
        return True
    auth_hits[who].append(now)
    return False


def user_id(email, num, year):
    name = re.sub(r"\d", "", email.split("@")[0]) or "user"
    return f"{name}-{year}@{num}"


def pw_ok(p):
    return len(p) >= 7 and re.search(r"[A-Z]", p) and re.search(r"\d", p) and re.search(r"[^A-Za-z0-9\s]", p)


def creds():
    d = request.get_json(silent=True) or {}
    return (str(d.get("email", "")).strip().lower(), str(d.get("password", "")),
            str(d.get("id", "")).strip().lower())


def api_key():
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key and key != "paste_your_key_here":
        return key
    # or put the key alone in key.txt next to this file
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "key.txt"), encoding="utf-8-sig") as f:
            return f.read().strip()
    except OSError:
        return ""


@app.get("/api/status")
def status():
    return jsonify(ai=bool(api_key()))


@app.get("/")
def home():
    return send_file("index.html")


@app.post("/api/signup")
def signup():
    if auth_limited():
        return jsonify(error="Too many attempts. Please wait a minute."), 429
    email, pw, _ = creds()
    if not EMAIL.match(email):
        return jsonify(error="Gmail must look like name@gmail.com and contain both letters and numbers."), 400
    if not pw_ok(pw):
        return jsonify(error="Please follow the password note above."), 400
    year = time.localtime().tm_year
    with closing(db()) as c:
        try:
            num = sql(c, "INSERT INTO users(email, pw, year) VALUES(?,?,?) RETURNING id",
                      (email, generate_password_hash(pw), year)).fetchone()[0]
            c.commit()
        except DUPLICATE:
            return jsonify(error="This Gmail already has an account. Please sign in."), 409
    return jsonify(user={"email": email, "year": year, "num": num, "id": user_id(email, num, year)})


@app.post("/api/signin")
def signin():
    if auth_limited():
        return jsonify(error="Too many attempts. Please wait a minute."), 429
    email, pw, ident = creds()
    if not EMAIL.match(email):
        return jsonify(error="Gmail must look like name@gmail.com and contain both letters and numbers."), 400
    if not ident or not pw:
        return jsonify(error="Enter your Gmail, ID and password."), 400
    with closing(db()) as c:
        row = sql(c, "SELECT id, pw, year FROM users WHERE email=?", (email,)).fetchone()
    if not row:
        return jsonify(error="No account found for this Gmail. Please sign up."), 404
    num, pw_hash, year = row
    if ident != user_id(email, num, year).lower():
        return jsonify(error="This ID does not match this Gmail."), 401
    if not check_password_hash(pw_hash, pw):
        return jsonify(error="Wrong password for this Gmail."), 401
    return jsonify(user={"email": email, "year": year, "num": num, "id": user_id(email, num, year)})


@app.post("/api/chat")
def chat():
    key = api_key()
    if not key:
        return jsonify(error="No Gemini key found. Put it in key.txt next to app.py and try again."), 500
    who = visitor()
    now, today = time.time(), time.strftime("%Y-%m-%d")
    if day["date"] != today:
        day.update(date=today, count=0)
    hits[who] = [t for t in hits[who] if now - t < 60]
    if len(hits[who]) >= 5 or day["count"] >= DAILY_LIMIT:
        return jsonify(error="Too many AI requests. Please wait a minute."), 429
    hits[who].append(now)
    day["count"] += 1

    data = request.get_json(silent=True) or {}
    body = {k: data[k] for k in ("systemInstruction", "contents") if k in data}
    body["generationConfig"] = {"maxOutputTokens": 8192}
    status, why = 502, "Could not reach Google. Check the internet connection."
    for model in MODELS:
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                return app.response_class(res.read(), mimetype="application/json")
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                why = json.loads(e.read())["error"]["message"]
            except (ValueError, KeyError, TypeError):
                why = f"Google returned error {e.code}."
        except OSError:
            status, why = 502, "Could not reach Google. Check the internet connection."
    return jsonify(error=why), status


if __name__ == "__main__":
    import threading, webbrowser
    threading.Timer(1.5, webbrowser.open, ["http://127.0.0.1:5000"]).start()
    app.run(port=5000)
