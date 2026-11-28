"""Habit Quest - Flask backend. Secrets come only from environment variables."""
import os, hashlib, datetime as dt
from functools import wraps
from flask import Flask, request, jsonify, send_file, g
import psycopg2, psycopg2.extras
from werkzeug.security import generate_password_hash, check_password_hash
from itsdangerous import URLSafeTimedSerializer, BadSignature
from dotenv import load_dotenv

load_dotenv()
BASE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)
DB_URL = os.getenv("NEON_DB_STRING")
SECRET = os.getenv("SECRET_KEY") or hashlib.sha256((DB_URL or "habit-quest").encode()).hexdigest()
signer = URLSafeTimedSerializer(SECRET)
XP = {"easy": 10, "medium": 20, "hard": 40}
FOCUS_XP = 15
_ready = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS hq_users(
 id SERIAL PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL, pw TEXT NOT NULL,
 xp INT DEFAULT 0, streak INT DEFAULT 0, best_streak INT DEFAULT 0, last_active DATE,
 focus_count INT DEFAULT 0, created TIMESTAMPTZ DEFAULT now());
CREATE TABLE IF NOT EXISTS hq_quests(
 id SERIAL PRIMARY KEY, user_id INT REFERENCES hq_users(id) ON DELETE CASCADE,
 title TEXT NOT NULL, difficulty TEXT DEFAULT 'easy', xp INT DEFAULT 10,
 done BOOLEAN DEFAULT FALSE, done_at TIMESTAMPTZ, created TIMESTAMPTZ DEFAULT now());
"""

def q(sql, args=(), mode="none"):
    """Run one query on a fresh Neon connection. mode: one | all | none."""
    global _ready
    if not DB_URL:
        raise RuntimeError("NEON_DB_STRING is not set")
    con = psycopg2.connect(DB_URL)
    try:
        with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if not _ready:
                cur.execute(SCHEMA); _ready = True
            cur.execute(sql, args)
            out = cur.fetchone() if mode == "one" else cur.fetchall() if mode == "all" else None
        con.commit()
        return out
    finally:
        con.close()

def auth(f):
    @wraps(f)
    def w(*a, **k):
        tok = request.headers.get("Authorization", "").replace("Bearer ", "")
        try:
            g.uid = signer.loads(tok, max_age=60 * 60 * 24 * 30)
        except BadSignature:
            return jsonify(error="Please sign in again."), 401
        return f(*a, **k)
    return w

@app.errorhandler(Exception)
def fail(e):
    code = getattr(e, "code", 500)
    if code == 404 and not request.path.startswith("/api"):
        return send_file(os.path.join(BASE, "index.html"))
    app.logger.exception(e)
    return jsonify(error=str(e) if code != 500 else "Server error. Check your environment variables."), code

def profile(uid):
    u = q("SELECT id,name,email,xp,streak,best_streak,focus_count,last_active FROM hq_users WHERE id=%s", (uid,), "one")
    c = q("SELECT COUNT(*) n FROM hq_quests WHERE user_id=%s AND done", (uid,), "one")["n"]
    today = dt.date.today()
    if u["last_active"] and (today - u["last_active"]).days > 1:
        u["streak"] = 0  # streak lapsed
    u["last_active"] = str(u["last_active"] or "")
    u.update(level=u["xp"] // 100 + 1, level_xp=u["xp"] % 100, completed=c)
    return u

def add_xp(uid, amount, focus=False):
    u = q("SELECT streak,best_streak,last_active FROM hq_users WHERE id=%s", (uid,), "one")
    today, la, s = dt.date.today(), u["last_active"], u["streak"]
    if la != today:
        s = s + 1 if la and (today - la).days == 1 else 1
    q("UPDATE hq_users SET xp=xp+%s, streak=%s, best_streak=GREATEST(best_streak,%s), last_active=%s, focus_count=focus_count+%s WHERE id=%s",
      (amount, s, s, today, 1 if focus else 0, uid))

@app.get("/")
def home():
    return send_file(os.path.join(BASE, "index.html"))

@app.get("/health")
@app.get("/api/health")
def health():
    return jsonify(ok=True, db=bool(DB_URL), ai=bool(os.getenv("GEMINI_API_KEY")))

@app.post("/api/register")
def register():
    d = request.get_json(force=True)
    name, email, pw = d.get("name", "").strip(), d.get("email", "").strip().lower(), d.get("password", "")
    if not name or "@" not in email or len(pw) < 6:
        return jsonify(error="Enter a name, a valid email and a password of 6+ characters."), 400
    if q("SELECT 1 FROM hq_users WHERE email=%s", (email,), "one"):
        return jsonify(error="That email already has an account. Log in instead."), 409
    u = q("INSERT INTO hq_users(name,email,pw) VALUES(%s,%s,%s) RETURNING id", (name, email, generate_password_hash(pw)), "one")
    return jsonify(token=signer.dumps(u["id"]), user=profile(u["id"]))

@app.post("/api/login")
def login():
    d = request.get_json(force=True)
    u = q("SELECT id,pw FROM hq_users WHERE email=%s", (d.get("email", "").strip().lower(),), "one")
    if not u or not check_password_hash(u["pw"], d.get("password", "")):
        return jsonify(error="Wrong email or password."), 401
    return jsonify(token=signer.dumps(u["id"]), user=profile(u["id"]))

@app.get("/api/me")
@auth
def me():
    return jsonify(user=profile(g.uid))

@app.get("/api/quests")
@auth
def quests():
    rows = q("SELECT id,title,difficulty,xp,done FROM hq_quests WHERE user_id=%s ORDER BY done, id DESC LIMIT 100", (g.uid,), "all")
    return jsonify(quests=rows)

@app.post("/api/quests")
@auth
def new_quest():
    d = request.get_json(force=True)
    t, diff = d.get("title", "").strip()[:140], d.get("difficulty", "easy")
    if not t or diff not in XP:
        return jsonify(error="Give your quest a title."), 400
    q("INSERT INTO hq_quests(user_id,title,difficulty,xp) VALUES(%s,%s,%s,%s)", (g.uid, t, diff, XP[diff]))
    return jsonify(ok=True)

@app.post("/api/quests/<int:qid>/complete")
@auth
def complete(qid):
    r = q("UPDATE hq_quests SET done=TRUE, done_at=now() WHERE id=%s AND user_id=%s AND NOT done RETURNING xp", (qid, g.uid), "one")
    if not r:
        return jsonify(error="Quest already completed."), 400
    add_xp(g.uid, r["xp"])
    return jsonify(gained=r["xp"], user=profile(g.uid))

@app.delete("/api/quests/<int:qid>")
@auth
def drop(qid):
    q("DELETE FROM hq_quests WHERE id=%s AND user_id=%s", (qid, g.uid))
    return jsonify(ok=True)

@app.post("/api/focus/complete")
@auth
def focus():
    add_xp(g.uid, FOCUS_XP, focus=True)
    return jsonify(gained=FOCUS_XP, user=profile(g.uid))

@app.post("/api/coach")
@auth
def coach():
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        return jsonify(error="GEMINI_API_KEY is not set on the server."), 503
    import google.generativeai as genai
    genai.configure(api_key=key)
    model = genai.GenerativeModel(os.getenv("GEMINI_MODEL", "gemini-3.5-flash"))
    u = profile(g.uid)
    recent = q("SELECT title,difficulty,done FROM hq_quests WHERE user_id=%s ORDER BY id DESC LIMIT 15", (g.uid,), "all")
    ask = (request.get_json(force=True).get("message") or "Coach me for today.")[:600]
    prompt = (
        "You are Quest Master, a warm, concise habit coach for students who procrastinate. "
        "Analyse the data, then give: 1) a one-line pattern insight, 2) a short routine for today, "
        "3) three achievable quests (small, specific). Plain text, under 180 words, light emoji.\n"
        f"Student: {u['name']}, level {u['level']}, streak {u['streak']} days, quests done {u['completed']}, "
        f"focus sessions {u['focus_count']}.\nRecent quests: "
        + "; ".join(f"{r['title']} ({r['difficulty']}, {'done' if r['done'] else 'open'})" for r in recent)
        + f"\nStudent says: {ask}"
    )
    res = model.generate_content(prompt)
    return jsonify(reply=res.text)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=True)
