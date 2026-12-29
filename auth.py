#!/usr/bin/env python3
"""
Авторизация AI Agent: одноразовый код на почту (Resend) + PIN.
Только один разрешённый адрес. Сессия — 3 суток.
В базе хранятся только хеши: кода (SHA-256), PIN (PBKDF2), токена сессии (SHA-256).
"""
import hashlib
import re
import hmac
import json
import os
import secrets
import sqlite3
import time
import urllib.request
import urllib.error
from pathlib import Path

BASE = Path(__file__).parent.resolve()
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
DB_PATH = DATA / "auth.db"

SESSION_TTL = 3 * 24 * 3600      # 3 суток — «запомнить вход»
CODE_TTL = 10 * 60               # код живёт 10 минут
PENDING_TTL = 15 * 60            # окно после ввода кода
MAX_CODE_TRIES = 5
MAX_PIN_TRIES = 5
MAX_PIN_FAILS_BEFORE_BLOCK = 3     # 3 неверных PIN → блок IP
BLOCK_SECONDS = 3 * 24 * 3600      # блок на 3 суток
MAX_FAIL_PER_HOUR = 10


def _load_env():
    p = BASE / ".env"
    if not p.exists():
        return
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())
    except Exception:
        pass


_load_env()

RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
AUTH_EMAIL = (os.environ.get("AUTH_EMAIL") or "").strip().lower()
AUTH_FROM = os.environ.get("AUTH_FROM") or "AI Agent <onboarding@resend.dev>"
SITE_URL = (os.environ.get("SITE_URL") or "").strip().rstrip("/")


def _cfg_setting(name: str) -> str:
    try:
        import settings as _st
        return (_st.load().get(name) or "").strip()
    except Exception:
        return ""


def cfg_email() -> str:
    return (os.environ.get("AUTH_EMAIL") or _cfg_setting("auth_email") or "").strip().lower()


def cfg_resend_key() -> str:
    return (os.environ.get("RESEND_API_KEY") or _cfg_setting("resend_api_key") or "").strip()


def _conn():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def init():
    with _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS codes(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              email TEXT NOT NULL, code_hash TEXT NOT NULL,
              created REAL NOT NULL, expires REAL NOT NULL,
              tries INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS pendings(
              token_hash TEXT PRIMARY KEY, email TEXT NOT NULL,
              created REAL NOT NULL, expires REAL NOT NULL,
              tries INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS sessions(
              token_hash TEXT PRIMARY KEY, created REAL NOT NULL, expires REAL NOT NULL,
              ip TEXT, ua TEXT);
            CREATE TABLE IF NOT EXISTS attempts(
              id INTEGER PRIMARY KEY AUTOINCREMENT, ip TEXT, kind TEXT, ts REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS blocks(
              ip TEXT PRIMARY KEY, until REAL NOT NULL, reason TEXT, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_attempts ON attempts(kind, ip, ts);
            """
        )
    try:
        DB_PATH.chmod(0o600)   # auth.db (коды входа, сессии, PIN) — только владелец, sandbox не читает
    except Exception:
        pass


# ---------- служебное ----------

def _h(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _pin_hash(pin: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), 200_000).hex()


def _setting(key, value=None):
    with _conn() as c:
        if value is None:
            row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None
        c.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        return value


def enabled() -> bool:
    """Вход включён, только если заданы почта владельца и ключ Resend (env или настройки)."""
    return bool(cfg_email() and cfg_resend_key())


def email_allowed(email: str) -> bool:
    target = cfg_email()
    return bool(target) and (email or "").strip().lower() == target


def pin_is_set() -> bool:
    return bool(_setting("pin_hash"))


def set_pin(pin: str):
    salt = secrets.token_hex(16)
    _setting("pin_salt", salt)
    _setting("pin_hash", _pin_hash(pin, salt))


def check_pin(pin: str) -> bool:
    ph = _setting("pin_hash")
    salt = _setting("pin_salt")
    if not ph or not salt:
        return False
    return hmac.compare_digest(ph, _pin_hash(pin, salt))


def _count(kind: str, ip: str, window: float) -> int:
    with _conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n FROM attempts WHERE kind=? AND ip=? AND ts>?",
            (kind, ip, time.time() - window),
        ).fetchone()
        return int(row["n"]) if row else 0


def _add_attempt(kind: str, ip: str):
    with _conn() as c:
        c.execute("INSERT INTO attempts(kind,ip,ts) VALUES(?,?,?)", (kind, ip, time.time()))
        c.execute("DELETE FROM attempts WHERE ts<?", (time.time() - 7 * 86400,))


# ---------- блокировка IP ----------
def _tr(lang, ru: str, en: str) -> str:
    return en if str(lang or "").strip().lower() == "en" else ru



def _fmt_ts(ts: float) -> str:
    return time.strftime("%d.%m %H:%M", time.localtime(ts))


def block_ip(ip: str, seconds: int = BLOCK_SECONDS, reason: str = ""):
    now = time.time()
    with _conn() as c:
        c.execute(
            "INSERT INTO blocks(ip,until,reason,created) VALUES(?,?,?,?) "
            "ON CONFLICT(ip) DO UPDATE SET until=excluded.until, reason=excluded.reason",
            (ip, now + seconds, reason, now),
        )


def unblock_ip(ip: str) -> int:
    with _conn() as c:
        cur = c.execute("DELETE FROM blocks WHERE ip=?", (ip,))
        return cur.rowcount


def unblock_all() -> int:
    with _conn() as c:
        cur = c.execute("DELETE FROM blocks")
        return cur.rowcount


def get_block(ip: str):
    """Возвращает {'until': ts, 'reason': str} если IP заблокирован, иначе None."""
    if not ip:
        return None
    now = time.time()
    with _conn() as c:
        row = c.execute("SELECT * FROM blocks WHERE ip=?", (ip,)).fetchone()
        if not row:
            return None
        if row["until"] <= now:
            c.execute("DELETE FROM blocks WHERE ip=?", (ip,))
            return None
        return {"until": row["until"], "reason": row["reason"]}


def _blocked_response(ip: str, lang: str = "ru"):
    blk = get_block(ip)
    if not blk:
        return None
    reason = blk["reason"] or ""
    if str(lang or "").lower() == "en":
        m = re.match(r"^(\d+) неверных PIN$", reason)
        if m:
            reason = f"{m.group(1)} wrong PINs"
        reason = reason or "suspicious activity"
        err = f"IP blocked until {_fmt_ts(blk['until'])} ({reason})"
    else:
        err = f"IP заблокирован до {_fmt_ts(blk['until'])} ({reason or 'подозрительная активность'})"
    return {"ok": False, "blocked": True, "until": blk["until"], "error": err}


# ---------- письмо ----------

def _mail_html(code: str, lang: str = "ru") -> str:
    en = str(lang or "").lower() == "en"
    brand = "AI Agent &middot; access" if en else "AI Agent &middot; доступ"
    label = "Sign-in code:" if en else "Код входа:"
    line1 = "The code is valid for 10 minutes and works once.<br>" if en else "Код действует 10 минут и срабатывает один раз.<br>"
    line2 = "If you didn't request it — just ignore this email." if en else "Если запрос не твой — просто игнорируй письмо."
    return f"""<!doctype html>
<html><body style="margin:0;background:#070910;padding:32px 16px;font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif">
  <div style="max-width:480px;margin:0 auto;background:#0d1320;border:1px solid #1e2a3d;border-radius:14px;padding:28px">
    <div style="font-size:11px;letter-spacing:3px;color:#22d3ee;text-transform:uppercase">{brand}</div>
    <div style="color:#e8fbff;font-size:15px;line-height:1.6;margin:18px 0 10px">{label}</div>
    <div style="font-family:Consolas,monospace;font-size:34px;letter-spacing:10px;color:#ffffff;background:#070910;border:1px solid #22d3ee44;border-radius:10px;padding:16px 0;text-align:center">{code}</div>
    <div style="color:#7d8da4;font-size:13px;line-height:1.7;margin-top:18px">
      {line1}
      {line2}
    </div>
    <div style="color:#3d4a5c;font-size:11px;margin-top:22px;border-top:1px solid #1e2a3d;padding-top:14px">
      {SITE_URL}
    </div>
  </div>
</body></html>"""


def send_email(to: str, code: str, lang: str = "ru") -> bool:
    en = str(lang or "").lower() == "en"
    api_key = cfg_resend_key()
    if not api_key:
        print("[auth] RESEND_API_KEY не задан")
        return False
    payload = json.dumps({
        "from": AUTH_FROM,
        "to": [to],
        "subject": (f"Sign-in code: {code}" if en else f"Код входа: {code}"),
        "html": _mail_html(code, lang),
        "text": ((f"Sign-in code: {code}\nValid for 10 minutes." if en else f"Код входа: {code}\nДействует 10 минут.") + (f"\n{SITE_URL}" if SITE_URL else "")),
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "aiagent-auth/1.0 (+https://github.com/Matros777/ai-agent-terminal)",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return 200 <= r.status < 300
    except urllib.error.HTTPError as e:
        try:
            body = e.read(4096).decode("utf-8", "replace")[:300]
        except Exception:
            body = ""
        print(f"[auth] resend HTTP {e.code}: {body}")
        return False
    except Exception as e:
        print(f"[auth] resend error: {type(e).__name__}")
        return False


# ---------- шаг 1: запрос кода ----------

def request_code(email: str, ip: str, lang: str = "ru"):
    email = (email or "").strip().lower()
    # ответ одинаковый для любого адреса — не раскрываем, какой разрешён
    generic = {"ok": True, "sent": True, "message": _tr(lang, "Если адрес разрешён, код отправлен", "If the address is allowed, the code has been sent")}

    blk = _blocked_response(ip, lang)
    if blk:
        return blk

    if not email_allowed(email):
        return generic

    if _count("fail", ip, 3600) >= MAX_FAIL_PER_HOUR:
        return {"ok": False, "error": _tr(lang, "Слишком много попыток. Повтори через час.", "Too many attempts. Try again in an hour.")}
    if _count("code_req", ip, 600) >= 3 or _count("code_req", ip, 3600) >= 10:
        return {"ok": False, "error": _tr(lang, "Лимит отправок: 3 за 10 минут. Подожди немного.", "Send limit: 3 per 10 minutes. Please wait a bit.")}
    if _count("code_req_all", "all", 3600) >= 20:
        return {"ok": False, "error": _tr(lang, "Общий лимит писем на час исчерпан. Подожди.", "Hourly email limit reached. Please wait.")}

    code = f"{secrets.randbelow(1000000):06d}"
    now = time.time()
    with _conn() as c:
        c.execute("UPDATE codes SET used=1 WHERE email=? AND used=0", (email,))
        c.execute(
            "INSERT INTO codes(email,code_hash,created,expires,tries,used) VALUES(?,?,?,?,0,0)",
            (email, _h(code), now, now + CODE_TTL),
        )
    _add_attempt("code_req", ip)
    _add_attempt("code_req_all", "all")

    if not send_email(email, code, lang):
        return {"ok": False, "error": _tr(lang, "Не удалось отправить письмо. Проверь почту/ключ Resend.", "Could not send the email. Check the address / Resend key.")}
    return generic


# ---------- шаг 2: проверка кода ----------

def verify_code(email: str, code: str, ip: str, lang: str = "ru"):
    email = (email or "").strip().lower()
    code = (code or "").strip()

    blk = _blocked_response(ip, lang)
    if blk:
        return blk

    if not email_allowed(email):
        _add_attempt("fail", ip)
        return {"ok": False, "error": _tr(lang, "Неверный код", "Invalid code")}
    if _count("fail", ip, 3600) >= MAX_FAIL_PER_HOUR:
        return {"ok": False, "error": _tr(lang, "Слишком много попыток. Блок на час.", "Too many attempts. Blocked for an hour.")}

    now = time.time()
    with _conn() as c:
        row = c.execute(
            "SELECT * FROM codes WHERE email=? AND used=0 ORDER BY id DESC LIMIT 1", (email,)
        ).fetchone()
        row = dict(row) if row else None

    if not row:
        _add_attempt("fail", ip)
        return {"ok": False, "error": _tr(lang, "Код не запрашивался. Запроси новый.", "No code was requested. Request a new one.")}
    if row["expires"] < now:
        return {"ok": False, "error": _tr(lang, "Код истёк. Запроси новый.", "Code expired. Request a new one.")}
    if row["tries"] >= MAX_CODE_TRIES:
        with _conn() as c:
            c.execute("UPDATE codes SET used=1 WHERE id=?", (row["id"],))
        _add_attempt("fail", ip)
        return {"ok": False, "error": _tr(lang, "Попытки кончились. Запроси новый код.", "No attempts left. Request a new code.")}

    if not hmac.compare_digest(row["code_hash"], _h(code)):
        with _conn() as c:
            c.execute("UPDATE codes SET tries=tries+1 WHERE id=?", (row["id"],))
        _add_attempt("fail", ip)
        return {"ok": False, "error": _tr(lang, "Неверный код", "Invalid code")}

    token = secrets.token_urlsafe(32)
    with _conn() as c:
        c.execute("UPDATE codes SET used=1 WHERE id=?", (row["id"],))
        c.execute(
            "INSERT INTO pendings(token_hash,email,created,expires,tries,used) VALUES(?,?,?,?,0,0)",
            (_h(token), email, now, now + PENDING_TTL),
        )
    return {"ok": True, "pending": token, "pin_set": pin_is_set()}


# ---------- шаг 3: PIN ----------

def confirm_pin(pending: str, pin: str, ip: str, ua: str = "", lang: str = "ru"):
    pending = (pending or "").strip()
    pin = (pin or "").strip()

    blk = _blocked_response(ip, lang)
    if blk:
        return blk

    if not (pin.isdigit() and len(pin) == 6):
        return {"ok": False, "error": _tr(lang, "PIN — ровно 6 цифр", "PIN must be exactly 6 digits")}

    was_set = pin_is_set()
    now = time.time()
    with _conn() as c:
        row = c.execute("SELECT * FROM pendings WHERE token_hash=?", (_h(pending),)).fetchone()
        row = dict(row) if row else None

    if not row or row["used"] or row["expires"] < now:
        return {"ok": False, "error": _tr(lang, "Время входа истекло. Запроси новый код.", "Sign-in session expired. Request a new code.")}
    if row["tries"] >= MAX_PIN_TRIES:
        with _conn() as c:
            c.execute("UPDATE pendings SET used=1 WHERE token_hash=?", (_h(pending),))
        _add_attempt("fail", ip)
        return {"ok": False, "error": _tr(lang, "Много неверных PIN. Запроси новый код.", "Too many wrong PINs. Request a new code.")}

    if was_set and not check_pin(pin):
        with _conn() as c:
            c.execute("UPDATE pendings SET tries=tries+1 WHERE token_hash=?", (_h(pending),))
        _add_attempt("fail", ip)
        _add_attempt("pin_fail", ip)
        fails = _count("pin_fail", ip, BLOCK_SECONDS)
        if fails >= MAX_PIN_FAILS_BEFORE_BLOCK:
            with _conn() as c:
                c.execute("UPDATE pendings SET used=1 WHERE token_hash=?", (_h(pending),))
            block_ip(ip, BLOCK_SECONDS, _tr(lang, f"{fails} неверных PIN", f"{fails} wrong PINs"))
            until = now + BLOCK_SECONDS
            blk = get_block(ip)
            if blk:
                until = blk["until"]
            return {
                "ok": False,
                "blocked": True,
                "until": until,
                "error": _tr(lang, f"3 неверных PIN — IP заблокирован на 3 суток, до {_fmt_ts(until)}", f"3 wrong PINs — IP blocked for 3 days, until {_fmt_ts(until)}"),
            }
        left = min(MAX_PIN_TRIES - int(row["tries"]) - 1, MAX_PIN_FAILS_BEFORE_BLOCK - fails)
        return {"ok": False, "error": _tr(lang, f"Неверный PIN. Осталось попыток: {max(left, 0)}", f"Wrong PIN. Attempts left: {max(left, 0)}")}

    if not was_set:
        set_pin(pin)

    token = create_session(ip, ua)
    with _conn() as c:
        c.execute("UPDATE pendings SET used=1 WHERE token_hash=?", (_h(pending),))
        c.execute("DELETE FROM attempts WHERE kind='pin_fail' AND ip=?", (ip,))
    return {"ok": True, "session": token, "pin_set": True, "first_time": not was_set}


# ---------- сессии ----------

def create_session(ip: str, ua: str = "") -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _conn() as c:
        c.execute("DELETE FROM sessions WHERE expires<?", (now,))
        c.execute(
            "INSERT INTO sessions(token_hash,created,expires,ip,ua) VALUES(?,?,?,?,?)",
            (_h(token), now, now + SESSION_TTL, ip, ua[:200]),
        )
    return token


def get_session(token: str):
    if not token:
        return None
    now = time.time()
    with _conn() as c:
        row = c.execute("SELECT * FROM sessions WHERE token_hash=?", (_h(token),)).fetchone()
        if not row:
            return None
        if row["expires"] < now:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (_h(token),))
            return None
        return {"created": row["created"], "expires": row["expires"], "ip": row["ip"]}


def revoke(token: str):
    if not token:
        return
    with _conn() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (_h(token),))


init()


# ---------- CLI: python3 auth.py status | setpin 123456 | unblock <ip> | unblock-all | logout-all ----------

def _cli():
    import sys
    args = sys.argv[1:]
    cmd = (args[0] if args else "status").lower()

    if cmd == "setpin":
        if len(args) < 2 or not (args[1].isdigit() and len(args[1]) == 6):
            print("нужно: setpin 123456")
            return 1
        set_pin(args[1])
        print("PIN обновлён")
        return 0

    if cmd == "unblock":
        if len(args) < 2:
            print("нужно: unblock <ip>")
            return 1
        print("снято блокировок:", unblock_ip(args[1]))
        return 0

    if cmd == "unblock-all":
        print("снято блокировок:", unblock_all())
        return 0

    if cmd == "logout-all":
        with _conn() as c:
            n = c.execute("DELETE FROM sessions").rowcount
        print("сессий закрыто:", n)
        return 0

    with _conn() as c:
        sess = c.execute("SELECT COUNT(*) n FROM sessions WHERE expires>?", (time.time(),)).fetchone()["n"]
        blocks = c.execute("SELECT * FROM blocks WHERE until>?", (time.time(),)).fetchall()
    print("email:", AUTH_EMAIL or "не задан")
    print("PIN установлен:", "да" if pin_is_set() else "нет")
    print("активных сессий:", sess)
    if blocks:
        for b in blocks:
            print(f"блок: {b['ip']} до {_fmt_ts(b['until'])} ({b['reason']})")
    else:
        print("блокировок: нет")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
