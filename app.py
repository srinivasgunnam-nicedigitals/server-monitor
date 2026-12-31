"""AiVastra Server Monitor — production backend."""
import logging, os, smtplib, sqlite3, threading, time, uuid
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlparse

import psutil, requests
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware

# ---------- env loading (no external dep) ----------
def load_env():
    p = Path(__file__).parent / ".env"
    if not p.exists(): return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line: continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
load_env()

# ---------- config ----------
BASE = Path(__file__).parent
HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "8001"))
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "30"))
CHECK_TIMEOUT = int(os.getenv("CHECK_TIMEOUT", "3"))
DB_PATH = Path(os.getenv("DB_PATH", str(BASE / "monitor.db")))
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")  # set to require token for add/remove; leave empty = local-only
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

# smtp / whatsapp
ALERT_TO = os.getenv("ALERT_TO", "")
MAIL_USER = os.getenv("MAIL_USER", "")
MAIL_PASS = os.getenv("MAIL_PASS", "")
WA_PHONE = os.getenv("WA_PHONE", "")
WA_APIKEY = os.getenv("WA_APIKEY", "")
WA_META_TOKEN = os.getenv("WA_META_TOKEN", "")
WA_PHONE_ID = os.getenv("WA_PHONE_ID", "")
WA_TO = os.getenv("WA_TO", WA_PHONE)
WA_TEMPLATE = os.getenv("WA_TEMPLATE", "")
WA_LANG = os.getenv("WA_LANG", "en")
WEBHOOK_VERIFY_TOKEN = os.getenv("WEBHOOK_VERIFY_TOKEN", "whatsapp-verify-123")

logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("monitor")

templates = Jinja2Templates(directory=str(BASE / "templates"))
app = FastAPI(title="AiVastra Server Monitor", version="1.0", docs_url=None, redoc_url=None)
_db_lock = threading.Lock()

# ---------- middleware ----------
class HeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        resp = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

class LogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        rid = uuid.uuid4().hex[:8]
        start = time.time()
        resp = await call_next(request)
        log.info("%s %s %s %d %.0fms", rid, request.method, request.url.path, resp.status_code, (time.time()-start)*1000)
        return resp

app.add_middleware(HeadersMiddleware)
app.add_middleware(LogMiddleware)

# ---------- db ----------
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS apps
            (id INTEGER PRIMARY KEY, name TEXT, url TEXT, timeout INTEGER DEFAULT 3, last_status TEXT DEFAULT 'UP')""")
        cols = [r[1] for r in c.execute("PRAGMA table_info(apps)")]
        if "last_status" not in cols:
            c.execute("ALTER TABLE apps ADD COLUMN last_status TEXT DEFAULT 'UP'")
        c.execute("""CREATE TABLE IF NOT EXISTS checks
            (id INTEGER PRIMARY KEY, app_id INTEGER, status TEXT, latency_ms INTEGER, code INTEGER, ts INTEGER)""")
        c.execute("CREATE INDEX IF NOT EXISTS ix_checks_app_ts ON checks(app_id, ts)")
        c.execute("""CREATE TABLE IF NOT EXISTS recipients
            (id INTEGER PRIMARY KEY, kind TEXT, value TEXT, UNIQUE(kind, value))""")
        # seed recipients from env only once
        if c.execute("SELECT COUNT(*) FROM recipients").fetchone()[0] == 0:
            for v in [x.strip() for x in (WA_TO or WA_PHONE).split(",") if x.strip()]:
                c.execute("INSERT OR IGNORE INTO recipients (kind,value) VALUES ('whatsapp',?)", (v.lstrip("+"),))
            for v in [x.strip() for x in ALERT_TO.split(",") if x.strip()]:
                c.execute("INSERT OR IGNORE INTO recipients (kind,value) VALUES ('email',?)", (v,))
        if c.execute("SELECT COUNT(*) FROM apps").fetchone()[0] == 0:
            c.executemany("INSERT INTO apps (name,url) VALUES (?,?)", [
                ("This Monitor", f"http://127.0.0.1:{PORT}"),
                ("Staging AI Vastra", "https://staging-admin.aivastra.com/muse?tab=couple"),
                ("AI VAstra", "https://app.aivastra.com/"),
            ])

# ---------- validation / auth ----------
def require_admin(token: str):
    if ADMIN_TOKEN and token != ADMIN_TOKEN:
        raise HTTPException(403, detail="Admin token required")

def valid_url(url: str) -> str:
    url = url.strip()
    if not url.startswith(("http://", "https://")): url = "http://" + url
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        raise HTTPException(400, detail="Invalid URL")
    if len(url) > 500: raise HTTPException(400, detail="URL too long")
    return url

# ---------- health checks ----------
def check_app(row):
    start = time.time()
    try:
        r = requests.get(row["url"], timeout=CHECK_TIMEOUT, allow_redirects=True)
        lat = int((time.time()-start)*1000)
        return ("UP" if r.status_code < 400 else "DOWN", lat, r.status_code)
    except Exception as e:
        log.debug("check failed %s: %s", row["url"], e)
        return ("DOWN", int((time.time()-start)*1000), None)

# ---------- alerts ----------
def _db_recipients(kind):
    try:
        with db() as c:
            rows = c.execute("SELECT value FROM recipients WHERE kind=? ORDER BY id", (kind,)).fetchall()
            if rows: return [r["value"] for r in rows]
    except Exception: pass
    return []

def send_alert(name, url, status="DOWN"):
    recipients = _db_recipients("email") or [x.strip() for x in ALERT_TO.split(",") if x.strip()]
    if not recipients or not MAIL_PASS:
        log.warning("email skipped (%s) — MAIL_PASS/ALERT_TO not set", name); return False
    msg = EmailMessage(); msg["Subject"] = f"[{status}] {name}"
    msg["From"], msg["To"] = MAIL_USER, ", ".join(recipients)
    msg.set_content(f"App is {status}:\n{name}\n{url}\nTime: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
            s.login(MAIL_USER, MAIL_PASS); s.send_message(msg)
        log.info("email -> %s [%s]", recipients, name); return True
    except Exception as e:
        log.error("email failed: %s", e); return False

def _wa_recipients():
    db_vals = _db_recipients("whatsapp")
    if db_vals: return [x.lstrip("+") for x in db_vals]
    return [x.strip().lstrip("+") for x in (WA_TO or WA_PHONE).split(",") if x.strip()]

def send_whatsapp(name, url, status="DOWN"):
    tos = _wa_recipients()
    if WA_META_TOKEN and WA_PHONE_ID and tos:
        ok = True
        for to in tos:
            text = f"{status} Alert: {name} ({url}) at {time.strftime('%H:%M')}"
            if WA_TEMPLATE and status == "DOWN":
                payload = {"messaging_product": "whatsapp", "to": to, "type": "template",
                    "template": {"name": WA_TEMPLATE, "language": {"code": WA_LANG},
                        "components": [{"type": "body", "parameters": [{"type": "text", "text": name}, {"type": "text", "text": url}]}]}}
            else:
                payload = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "text", "text": {"body": text}}
            try:
                r = requests.post(f"https://graph.facebook.com/v21.0/{WA_PHONE_ID}/messages",
                    headers={"Authorization": f"Bearer {WA_META_TOKEN}", "Content-Type": "application/json"}, json=payload, timeout=10)
                log.info("whatsapp meta -> %s HTTP %d", to, r.status_code)
                ok = ok and r.status_code == 200
            except Exception as e:
                log.error("whatsapp failed %s: %s", to, e); ok = False
        return ok
    log.warning("whatsapp skipped (%s) — not configured", name); return False

# ---------- status loop ----------
def _get_status_locked():
    out = []
    with db() as c:
        for row in c.execute("SELECT * FROM apps ORDER BY id"):
            status, lat, code = check_app(row)
            prev = row["last_status"] or "UP"
            c.execute("INSERT INTO checks (app_id,status,latency_ms,code,ts) VALUES (?,?,?,?,?)",
                      (row["id"], status, lat, code, int(time.time())))
            c.execute("UPDATE apps SET last_status=? WHERE id=?", (status, row["id"]))
            if prev != status:
                threading.Thread(target=send_alert, args=(row["name"], row["url"], status), daemon=True).start()
                threading.Thread(target=send_whatsapp, args=(row["name"], row["url"], status), daemon=True).start()
            uptime = c.execute("SELECT COUNT(*) FROM checks WHERE app_id=? AND status='UP'", (row["id"],)).fetchone()[0]
            total = c.execute("SELECT COUNT(*) FROM checks WHERE app_id=?", (row["id"],)).fetchone()[0]
            out.append({**dict(row), "status": status, "latency_ms": lat, "code": code,
                        "uptime": round(100*uptime/total,1) if total else 100.0})
        c.execute("DELETE FROM checks WHERE ts < ?", (int(time.time()) - 7*24*3600,))
    return out

def get_status():
    with _db_lock:
        return _get_status_locked()

def _loop():
    while True:
        time.sleep(CHECK_INTERVAL)
        try: get_status()
        except Exception as e: log.exception("monitor loop: %s", e)

init_db()
threading.Thread(target=_loop, daemon=True).start()

# ---------- routes ----------
@app.get("/healthz")
def healthz():
    return {"ok": True}

# ---------- WhatsApp webhook (button clicks) ----------
@app.get("/whatsapp/webhook")
def webhook_verify(request: Request):
    qs = request.query_params
    if qs.get("hub.mode") == "subscribe" and qs.get("hub.verify_token") == WEBHOOK_VERIFY_TOKEN:
        return int(qs.get("hub.challenge", "0"))
    raise HTTPException(403, detail="Forbidden")

@app.post("/whatsapp/webhook")
async def webhook_post(request: Request):
    try: payload = await request.json()
    except Exception: return {"ok": True}
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for msg in change.get("value", {}).get("messages", []):
                if msg.get("type") == "interactive":
                    button = (msg.get("interactive", {}).get("button_reply") or {}).get("title", "")
                    if "working" in button.lower() or "on it" in button.lower():
                        who = msg.get("from", "unknown")
                        log.info("whatsapp button click: %s by %s", button, who)
                        threading.Thread(target=broadcast_working, args=(who, button), daemon=True).start()
    return {"ok": True}

def broadcast_working(who, button="I'm working on it"):
    text = f"{who} is working on it ({button})"
    # notify everyone via WhatsApp free-text + email
    for to in _wa_recipients():
        try:
            r = requests.post(f"https://graph.facebook.com/v21.0/{WA_PHONE_ID}/messages",
                headers={"Authorization": f"Bearer {WA_META_TOKEN}", "Content-Type": "application/json"},
                json={"messaging_product":"whatsapp","to":to,"type":"text","text":{"body":text}}, timeout=10)
            log.info("whatsapp broadcast -> %s HTTP %d", to, r.status_code)
        except Exception as e:
            log.error("broadcast failed %s: %s", to, e)
    threading.Thread(target=send_alert, args=("Working on it", f"User {who} clicked '{button}'", "UP"), daemon=True).start()

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(request, "index.html", {})

@app.get("/api/status")
def api_status():
    apps = get_status()
    with db() as c:
        recipients = [dict(r) for r in c.execute("SELECT id,kind,value FROM recipients ORDER BY kind,id")]
    return {"apps": apps, "recipients": recipients, "system": {
        "cpu": psutil.cpu_percent(interval=0.1), "ram": psutil.virtual_memory().percent,
        "disk": psutil.disk_usage("C:\\" if BASE.drive == "C:" else "/").percent}}

@app.post("/api/apps")
def add(name: str = Form(...), url: str = Form(...), token: str = Form("")):
    require_admin(token)
    name = name.strip()[:100]
    if not name: raise HTTPException(400, detail="Name required")
    url = valid_url(url)
    with db() as c: c.execute("INSERT INTO apps (name,url) VALUES (?,?)", (name, url))
    log.info("added app %s -> %s", name, url)
    return RedirectResponse("/", 303)

@app.post("/api/apps/{app_id}/delete")
def delete(app_id: int, token: str = Form("")):
    require_admin(token)
    with db() as c:
        c.execute("DELETE FROM apps WHERE id=?", (app_id,))
        c.execute("DELETE FROM checks WHERE app_id=?", (app_id,))
    return RedirectResponse("/", 303)

@app.post("/api/recipients")
def add_rec(kind: str = Form(...), value: str = Form(...), token: str = Form("")):
    require_admin(token)
    kind = kind.strip().lower()
    value = value.strip().lstrip("+") if kind == "whatsapp" else value.strip()
    if kind not in ("whatsapp", "email") or not value:
        raise HTTPException(400, detail="kind must be whatsapp/email")
    with db() as c: c.execute("INSERT OR IGNORE INTO recipients (kind,value) VALUES (?,?)", (kind, value))
    return RedirectResponse("/", 303)

@app.post("/api/recipients/{rid}/delete")
def del_rec(rid: int, token: str = Form("")):
    require_admin(token)
    with db() as c: c.execute("DELETE FROM recipients WHERE id=?", (rid,))
    return RedirectResponse("/", 303)

if __name__ == "__main__":
    import uvicorn
    log.info("starting on %s:%d (interval %ds)", HOST, PORT, CHECK_INTERVAL)
    uvicorn.run(app, host=HOST, port=PORT, workers=1, log_level=LOG_LEVEL.lower())
