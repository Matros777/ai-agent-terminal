#!/usr/bin/env python3
"""
telegram_bot.py — полноценный Telegram-бот для AI Agent Terminal.

- long polling getUpdates (без внешних зависимостей, только stdlib)
- работает, когда в Настройки → Общие заданы Telegram Bot Token и Chat ID владельца
- сообщения из Telegram запускают того же агента со всеми инструментами (MCP, Playwright,
  generate_image, skills, cron, память и т.д.)
- сессия сохраняется в общий chats.db с пометкой source='telegram' и видна в веб-истории
- статусные сообщения бота — на английском; финальный ответ агента на языке пользователя
- Markdown → Telegram HTML, картинки (generate_image, Playwright screenshots, /generated, /assets)
  отправляются как фото; входящие фото поддерживаются как вложения (vision)
"""

import hashlib
import html
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA = BASE_DIR / "data"
WORKSPACE = BASE_DIR / "workspace"
UPLOADS = WORKSPACE / "uploads"
STATE_FILE = DATA / "telegram_bot.json"
TG_API = "https://api.telegram.org/bot%s/%s"
UA = "AI-Agent-Terminal/1.0"

_LOCK = threading.RLock()
_STARTED = False
_TOKEN_SIG = {"sig": ""}
MAX_TG_TEXT = 3800

# ----------------------------------------------------------------------------
# State (offset + mapping telegram chat id -> local chat id)
# ----------------------------------------------------------------------------
NET_CAP = 2_000_000        # байт: максимум, сколько читаем из сетевого ответа (защита памяти)


def read_capped(resp, cap: int = NET_CAP) -> bytes:
    """Прочитать из HTTP-ответа не больше cap байт (вместо безлимитного resp.read())."""
    return resp.read(cap)


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                d.setdefault("offset", 0)
                d.setdefault("chats", {})
                return d
        except Exception:
            pass
    return {"offset": 0, "chats": {}}


def _save_state(st: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    tmp.replace(STATE_FILE)


def _remember_chat(tg_id_s: str) -> None:
    """Запомнить chat id последнего написавшего боту — для кнопки «Узнать chat ID» в Настройках."""
    try:
        with _LOCK:
            st = _load_state()
            if str(st.get("last_chat") or "") != str(tg_id_s or ""):
                st["last_chat"] = str(tg_id_s or "")
                _save_state(st)
    except Exception:
        pass


def last_seen_chat() -> str:
    """Chat id последнего написавшего боту (пусто, если ещё никто не писал)."""
    with _LOCK:
        st = _load_state()
        return str(st.get("last_chat") or "")


def detect_chat_id() -> dict:
    """Найти chat id для кнопки «Узнать chat ID»: getUpdates (offset=-1) → last_chat → сохранённый в настройках."""
    token = _token()
    if token:
        try:
            r = api_call(token, "getUpdates", {"offset": -1, "limit": 1, "timeout": 0}, timeout=15)
            if r.get("ok"):
                ups = r.get("result")
                if isinstance(ups, list):
                    for u in reversed(ups):
                        msg = u.get("message") or u.get("edited_message") or ((u.get("callback_query") or {}).get("message") or {})
                        ch = msg.get("chat") or {}
                        cid = ch.get("id")
                        if cid is not None:
                            _remember_chat(str(cid))
                            return {"ok": True, "chat_id": str(cid), "source": "telegram"}
        except Exception:
            pass
    cid = last_seen_chat()
    if cid:
        return {"ok": True, "chat_id": cid, "source": "last"}
    try:
        saved = str(_cfg().get("telegram_chat_id") or "").strip()
    except Exception:
        saved = ""
    if saved:
        return {"ok": True, "chat_id": saved, "source": "saved"}
    return {"ok": False, "error": "No messages yet — send /start to the bot in Telegram, then press again."}


# ----------------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------------
def _cfg() -> dict:
    try:
        import settings
        return settings.load()
    except Exception:
        return {}


def _token() -> str:
    return str(_cfg().get("telegram_bot_token") or "").strip()


def _allowed_chat() -> str:
    return str(_cfg().get("telegram_chat_id") or "").strip()


# ----------------------------------------------------------------------------
# Telegram API
# ----------------------------------------------------------------------------
def _parse_api_response(raw: str) -> dict:
    try:
        d = json.loads(raw)
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    return {"ok": False, "error": "bad response"}


def api_call(token: str, method: str, params: dict = None, timeout: int = 30) -> dict:
    url = TG_API % (token, method)
    data = json.dumps(params or {}, ensure_ascii=False).encode("utf-8")
    last = {"ok": False, "error": "unknown"}
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                parsed = _parse_api_response(read_capped(resp).decode("utf-8", "replace"))
            if parsed.get("ok") or parsed.get("error") != "bad response":
                return parsed
            last = parsed
        except urllib.error.HTTPError as e:
            try:
                body = read_capped(e).decode("utf-8", "replace")
                d = json.loads(body)
                if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                    last = {"ok": False, "error": d.get("description") or body[:200], "code": e.code}
                    try:
                        ra = float((d.get("parameters") or {}).get("retry_after") or 0)
                    except Exception:
                        ra = 0
                    time.sleep(min(max(ra, 0.5 * (attempt + 1)), 3.0))
                    continue
                return {"ok": False, "error": d.get("description") or body[:200], "code": e.code}
            except Exception:
                return {"ok": False, "error": "HTTP %s" % e.code, "code": e.code}
        except Exception as e:
            # ConnectionResetError / URLError / timeout — api.telegram.org периодически рвёт соединение
            last = {"ok": False, "error": str(e)[:200]}
        if attempt < 2:
            time.sleep(0.6 * (attempt + 1))
    return last

def _get_updates(token: str, offset: int, timeout: int = 25) -> dict:
    url = TG_API % (token, "getUpdates")
    data = json.dumps({"offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"]}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout + 12) as resp:
            return _parse_api_response(read_capped(resp).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            body = read_capped(e).decode("utf-8", "replace")
            d = json.loads(body)
            return {"ok": False, "error": d.get("description") or body[:200], "code": e.code}
        except Exception:
            return {"ok": False, "error": "HTTP %s" % e.code, "code": e.code}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def _send_raw(token: str, chat_id, text: str, parse_mode: str = None, reply_markup=None) -> dict:
    params = {"chat_id": chat_id, "text": str(text or ""), "disable_web_page_preview": True}
    if parse_mode:
        params["parse_mode"] = parse_mode
    if reply_markup is not None:
        params["reply_markup"] = reply_markup
    return api_call(token, "sendMessage", params, timeout=30)


def _edit_raw(token: str, chat_id, message_id, text: str, reply_markup=None) -> dict:
    params = {"chat_id": chat_id, "message_id": message_id, "text": str(text or ""),
              "disable_web_page_preview": True}
    if reply_markup is not None:
        params["reply_markup"] = reply_markup
    return api_call(token, "editMessageText", params, timeout=30)


def _delete_msg(token: str, chat_id, message_id) -> dict:
    return api_call(token, "deleteMessage", {"chat_id": chat_id, "message_id": message_id}, timeout=20)


# ----------------------------------------------------------------------------
# Runs / commands control: /stop (button), /model, /status
# ----------------------------------------------------------------------------
STOP_MARKUP = {"inline_keyboard": [[{"text": "⏹ Stop", "callback_data": "stop"}]]}
NO_MARKUP = {"inline_keyboard": []}


class _RunCtl:
    """Управление текущим прогоном агента в Telegram-чате (отмена через /stop или кнопку Stop)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancelled = False

    def cancel(self):
        with self._lock:
            self._cancelled = True

    def is_cancelled(self) -> bool:
        with self._lock:
            return bool(self._cancelled)

    def has_pending(self) -> bool:
        return False

    def drain(self):
        return []


_RUNS = {}            # tg_id_s -> _RunCtl (идёт ответ агентом)
_RUNS_LOCK = threading.Lock()
_MODEL_CHOICES = {}   # tg_id_s -> [model_id, ...] для inline-кнопок /model


def _active_run(tg_id_s: str):
    with _RUNS_LOCK:
        return _RUNS.get(tg_id_s)


def _cmd_stop(token: str, tg_id, tg_id_s: str) -> None:
    ctl = _active_run(tg_id_s)
    if not ctl:
        _send_raw(token, tg_id, "Nothing is running.")
        return
    ctl.cancel()
    _send_raw(token, tg_id, "⏹ Stopping…")


def _cmd_status(token: str, tg_id, tg_id_s: str) -> None:
    import agent
    import settings
    try:
        cur = agent.get_model()
    except Exception:
        cur = "?"
    try:
        cfg = settings.load()
        cl = cfg.get("context_limit", 2)
        cs = cfg.get("context_scope") or "all"
    except Exception:
        cl, cs = "?", "?"
    lines = [
        "⚙ Status",
        "Model: %s" % cur,
        "Chat ID: %s" % tg_id_s,
        "Working now: %s" % ("yes" if _active_run(tg_id_s) else "no"),
        "Context: %s messages (%s)" % (cl, cs),
    ]
    _send_raw(token, tg_id, "\n".join(lines))


def _cmd_model(token: str, tg_id, tg_id_s: str, text: str) -> None:
    import agent
    parts = text.split(None, 1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    if arg:
        res = agent.set_model(arg)
        if res.get("ok"):
            m = res.get("model") or {}
            _send_raw(token, tg_id, "✅ Model: %s" % (m.get("name") or arg))
            return
        # не точный id — поиск по подстроке (id или имя)
        needle = arg.lower()
        try:
            models = agent.get_models_list()
        except Exception:
            models = []
        hits = [m for m in models if needle in (str(m.get("id") or "").lower()) or needle in (str(m.get("name") or "").lower())]
        if len(hits) == 1:
            res2 = agent.set_model(hits[0]["id"])
            if res2.get("ok"):
                _send_raw(token, tg_id, "✅ Model: %s" % (hits[0].get("name") or hits[0]["id"]))
                return
        if len(hits) > 1:
            lines = ["Several models match «%s» — send /model <id>:" % arg[:40]]
            for m in hits[:12]:
                lines.append("• %s" % m.get("id"))
            _send_raw(token, tg_id, "\n".join(lines))
        else:
            _send_raw(token, tg_id, "Unknown model: %s\nSend /model to see the list." % arg[:80])
        return
    try:
        models = agent.get_models_list()
    except Exception as e:
        _send_raw(token, tg_id, "Could not load models: %s" % str(e)[:150])
        return
    cur = agent.get_model()
    cur_name = cur
    cur_m = None
    for m in models:
        if m.get("current"):
            cur_m = m
            cur_name = "%s (%s)" % (m.get("name") or m.get("id"), m.get("provider_name") or "")
            break
    # кнопки: текущая модель + до 19 других (по 2 в ряд)
    ordered = ([cur_m] if cur_m else []) + [m for m in models if m is not cur_m]
    ids, buttons, row = [], [], []
    for m in ordered:
        mid = m.get("id") or ""
        if not mid:
            continue
        ids.append(mid)
        label = ("✅ " if m.get("current") else "") + (m.get("name") or mid)
        if len(label) > 40:
            label = label[:39] + "…"
        row.append({"text": label, "callback_data": "mdl:%d" % (len(ids) - 1)})
        if len(row) == 2:
            buttons.append(row)
            row = []
        if len(ids) >= 20:
            break
    if row:
        buttons.append(row)
    with _RUNS_LOCK:
        _MODEL_CHOICES[tg_id_s] = ids
    total = len(models)
    note = "Model: %s" % cur_name
    if total > len(ids):
        note += "\n(%d models total — send /model <id or part of name> for the rest)" % total
    _send_raw(token, tg_id, note + "\nPick a model:", reply_markup={"inline_keyboard": buttons})


COMPACT_MARKUP = {"inline_keyboard": [[
    {"text": "✅ Compact", "callback_data": "cmp:ok"},
    {"text": "🆕 New chat", "callback_data": "cmp:new"},
    {"text": "✖ Don't compact", "callback_data": "cmp:no"},
]]}


def _tg_cid(tg_id_s: str) -> str:
    """Текущий локальный чат Telegram-сессии (без создания нового)."""
    import chats
    with _LOCK:
        st = _load_state()
        cid = (st.get("chats") or {}).get(tg_id_s) or ""
    if cid and chats.chat_exists(cid):
        return cid
    return ""


def _tg_set_cid(tg_id_s: str, cid: str) -> None:
    with _LOCK:
        st = _load_state()
        st.setdefault("chats", {})[tg_id_s] = cid
        _save_state(st)


def _maybe_compact_notice(token: str, tg_id, cid: str) -> None:
    """Если в чате >= порога несжатых — прислать в Telegram предложение сжать (как карточка в веб-чате)."""
    try:
        import chats
        import compactor
        if not chats.get_compact_pending(cid):
            return
        n = len(chats.uncompacted_messages(cid))
        b = compactor.batch_size()
        txt = ("💾 This chat has %d messages. The oldest %d can be compacted into a short summary "
               "(hidden from the chat, kept in the database) — or move the last 16 messages to a new chat." % (n, b))
        _send_raw(token, tg_id, txt, reply_markup=COMPACT_MARKUP)
    except Exception as e:
        print("[telegram] compact notice error:", type(e).__name__, str(e)[:200], file=sys.stderr)


def _compact_bg(token: str, tg_id, cid: str) -> None:
    """Сжатие пачки сообщений в фоне (долгий вызов модели), потом отчёт в чат."""
    def _work():
        import agent
        import compactor
        try:
            st = compactor.compact_chat(cid, model=agent.get_model())
            if st.get("error"):
                _send_raw(token, tg_id, "⚠ Compaction failed: %s" % str(st["error"])[:180])
            else:
                _send_raw(token, tg_id, "✅ Compacted %d messages into a summary." % int(st.get("compacted") or 0))
        except Exception as e:
            print("[telegram] compact error:", type(e).__name__, str(e)[:200], file=sys.stderr)
            try:
                _send_raw(token, tg_id, "⚠ Compaction failed: %s" % str(e)[:180])
            except Exception:
                pass
    threading.Thread(target=_work, daemon=True, name="tg-compact").start()


def _cmd_compact(token: str, tg_id, tg_id_s: str) -> None:
    import chats
    import compactor
    cid = _tg_cid(tg_id_s)
    if not cid:
        _send_raw(token, tg_id, "No chat yet — send a message first.")
        return
    msgs = chats.uncompacted_messages(cid)
    b = compactor.batch_size()
    if len(msgs) < b:
        _send_raw(token, tg_id, "Nothing to compact yet: %d of %d messages." % (len(msgs), b))
        return
    _send_raw(token, tg_id, "⏳ Compacting the oldest %d messages…" % b)
    _compact_bg(token, tg_id, cid)


def _handle_callback(token: str, cb: dict) -> None:
    cb_id = cb.get("id") or ""
    try:
        if cb_id:
            api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id}, timeout=10)
    except Exception:
        pass
    data = str(cb.get("data") or "")
    msg = cb.get("message") or {}
    chat = msg.get("chat") or {}
    tg_id = chat.get("id")
    if tg_id is None:
        return
    tg_id_s = str(tg_id)
    _remember_chat(tg_id_s)
    allowed = _allowed_chat()
    if not allowed or tg_id_s != allowed:
        return
    if data == "stop":
        ctl = _active_run(tg_id_s)
        if ctl:
            ctl.cancel()
        return
    if data.startswith("cmp:"):
        action = data.split(":", 1)[1]
        cid = _tg_cid(tg_id_s)
        if not cid:
            return
        import chats
        import compactor
        if action == "ok":
            _send_raw(token, tg_id, "⏳ Compacting the oldest %d messages…" % compactor.batch_size())
            _compact_bg(token, tg_id, cid)
            return
        if action == "no":
            compactor.cancel(cid)
            _send_raw(token, tg_id, "OK, no compaction. I will ask again after %d more messages." % compactor.batch_size())
            return
        if action == "new":
            try:
                res = chats.carry_to_new_chat(cid, 16)
                _tg_set_cid(tg_id_s, res["chat"]["id"])
                try:
                    compactor.cancel(cid)
                except Exception:
                    pass
                _send_raw(token, tg_id, "🆕 New chat started. The last %d messages are remembered as context." % int(res.get("carried") or 0))
            except Exception as e:
                _send_raw(token, tg_id, "⚠ Could not start a new chat: %s" % str(e)[:150])
            return
    if data.startswith("mdl:"):
        try:
            idx = int(data.split(":", 1)[1])
        except Exception:
            return
        with _RUNS_LOCK:
            ids = list(_MODEL_CHOICES.get(tg_id_s) or [])
        if not (0 <= idx < len(ids)):
            return
        import agent
        res = agent.set_model(ids[idx])
        if res.get("ok"):
            m = res.get("model") or {}
            _send_raw(token, tg_id, "✅ Model: %s" % (m.get("name") or ids[idx]))
        else:
            _send_raw(token, tg_id, "Could not switch the model.")
        return


def _multipart_api(token: str, method: str, fields: dict, file_field: str,
                   filename: str, file_bytes: bytes, mime: str, timeout: int = 60) -> dict:
    boundary = "----AAT" + uuid.uuid4().hex
    buf = []
    for k, v in (fields or {}).items():
        buf.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                    % (boundary, k, v)).encode("utf-8"))
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename or "file")
    buf.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                "Content-Type: %s\r\n\r\n" % (boundary, file_field, safe_name, mime or "application/octet-stream")).encode("utf-8"))
    buf.append(file_bytes)
    buf.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
    body = b"".join(buf)
    last = {"ok": False, "error": "unknown"}
    for attempt in range(2):
        req = urllib.request.Request(TG_API % (token, method), data=body, method="POST",
                                     headers={"Content-Type": "multipart/form-data; boundary=" + boundary,
                                              "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return _parse_api_response(read_capped(resp).decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            try:
                body_s = read_capped(e).decode("utf-8", "replace")
                d = json.loads(body_s)
                return {"ok": False, "error": d.get("description") or body_s[:200], "code": e.code}
            except Exception:
                return {"ok": False, "error": "HTTP %s" % e.code, "code": e.code}
        except Exception as e:
            last = {"ok": False, "error": str(e)[:200]}
            if attempt == 0:
                time.sleep(0.6)
                continue
            return last
    return last

def _multipart_fields(token: str, method: str, fields: dict, timeout: int = 60) -> dict:
    """Multipart-запрос, где значение поля — str (текст) или (filename, bytes, mime) (файл)."""
    boundary = "----AAT" + uuid.uuid4().hex
    buf = []
    for k, v in (fields or {}).items():
        if isinstance(v, tuple) and len(v) == 3:
            fname, data, mime = v
            sname = re.sub(r"[^A-Za-z0-9._-]", "_", fname or "file")
            buf.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                        "Content-Type: %s\r\n\r\n" % (boundary, k, sname, mime or "application/octet-stream")).encode("utf-8"))
            buf.append(data)
            buf.append(b"\r\n")
        else:
            buf.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                        % (boundary, k, v)).encode("utf-8"))
    buf.append(("--%s--\r\n" % boundary).encode("utf-8"))
    body = b"".join(buf)
    req = urllib.request.Request(TG_API % (token, method), data=body, method="POST",
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary,
                                          "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _parse_api_response(read_capped(resp).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            body_s = read_capped(e).decode("utf-8", "replace")
            d = json.loads(body_s)
            return {"ok": False, "error": d.get("description") or body_s[:200], "code": e.code}
        except Exception:
            return {"ok": False, "error": "HTTP %s" % e.code, "code": e.code}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


# ----------------------------------------------------------------------------
# Bot profile (description / short description / commands / avatar logo)
# ----------------------------------------------------------------------------
PROFILE_VERSION = "7"
BOT_NAME = "AI Agent Terminal"
BOT_SHORT_DESCRIPTION = (
    "Self-hosted AI agent: 37 tools, Playwright, images, voice. Token & chat ID live in Settings, not in code."
)
BOT_UNIFIED_TEXT = (
    "🤖 AI Agent Terminal — self-hosted AI agent in Telegram.\n\n"
    "🛠 37 tools: web search, Playwright browser, image generation, MCP, crypto, SEO, skills, cron.\n"
    "🖼 Send text, photos (vision) or voice messages (speech recognition) — replies with Markdown and images.\n"
    "🗂 Sessions are saved to History with a Telegram badge.\n"
    "⚙️ Token and chat ID are set in Settings → General, not in code; only your chat ID is allowed.\n"
    "🔒 Self-hosted: your keys and data stay on your machine.\n\n"
    "Commands: /new · /model · /stop · /status · /compact · /help"
)
BOT_DESCRIPTION = BOT_UNIFIED_TEXT
BOT_COMMANDS = [
    {"command": "start", "description": "Start the bot"},
    {"command": "new", "description": "Start a new session"},
    {"command": "model", "description": "Pick the model"},
    {"command": "stop", "description": "Stop the current answer"},
    {"command": "status", "description": "Current model and state"},
    {"command": "compact", "description": "Compact old messages into a summary"},
    {"command": "help", "description": "How to use the bot"},
]


def _sync_bot_profile(token: str, sig: str) -> None:
    """Один раз применить описание, short description, команды и аватар (лого) бота."""
    try:
        with _LOCK:
            st = _load_state()
            if st.get("profile_ver") == PROFILE_VERSION and st.get("profile_token_sig") == sig:
                return
            photo_done = (st.get("profile_photo_sig") == sig)
        core_ok = True
        for method, params in (
            ("setMyName", {"name": BOT_NAME[:64]}),
            ("setMyDescription", {"description": BOT_DESCRIPTION[:512]}),
            ("setMyShortDescription", {"short_description": BOT_SHORT_DESCRIPTION[:120]}),
            ("setMyCommands", {"commands": BOT_COMMANDS}),
        ):
            r = api_call(token, method, params, timeout=25)
            if not r.get("ok"):
                core_ok = False
                print("[telegram] %s failed: %s" % (method, str(r.get("error"))[:160]), file=sys.stderr)
        photo_ok = photo_done
        avatar = BASE_DIR / "assets" / "telegram-avatar.jpg"
        if avatar.exists() and not photo_done:
            try:
                data = avatar.read_bytes()
                r = _multipart_fields(token, "setMyProfilePhoto", {
                    "photo": json.dumps({"type": "static", "photo": "attach://avatar"}),
                    "avatar": ("telegram-avatar.jpg", data, "image/jpeg"),
                }, timeout=60)
                if r.get("ok"):
                    photo_ok = True
                else:
                    print("[telegram] setMyProfilePhoto failed:", str(r.get("error"))[:160], file=sys.stderr)
            except Exception as e:
                print("[telegram] avatar error:", e, file=sys.stderr)
        if core_ok:
            with _LOCK:
                st = _load_state()
                st["profile_ver"] = PROFILE_VERSION
                st["profile_token_sig"] = sig
                if photo_ok:
                    st["profile_photo_sig"] = sig
                _save_state(st)
            print("[telegram] bot profile synced (description, commands, avatar)", file=sys.stderr)
    except Exception as e:
        print("[telegram] profile sync error:", type(e).__name__, str(e)[:200], file=sys.stderr)


def on_settings_saved():
    """Вызывается после сохранения настроек: если появился новый токен — сразу синхронизировать профиль бота."""
    try:
        token = _token()
        if not token:
            return False
        sig = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
        with _LOCK:
            st = _load_state()
            if st.get("profile_ver") == PROFILE_VERSION and st.get("profile_token_sig") == sig:
                return False
        threading.Thread(target=_sync_bot_profile, args=(token, sig), daemon=True, name="telegram-profile").start()
        return True
    except Exception:
        return False


# ----------------------------------------------------------------------------
# Voice recognition (pydub + SpeechRecognition)
# ----------------------------------------------------------------------------
SR_LANGS = {
    "ru": "ru-RU", "en": "en-US", "uk": "uk-UA", "kk": "kk-KZ", "de": "de-DE", "fr": "fr-FR",
    "es": "es-ES", "it": "it-IT", "pt": "pt-BR", "pl": "pl-PL", "tr": "tr-TR", "zh": "zh-CN",
    "ar": "ar-SA", "hi": "hi-IN", "ja": "ja-JP", "ko": "ko-KR", "nl": "nl-NL", "he": "he-IL",
    "cs": "cs-CZ", "sv": "sv-SE", "ro": "ro-RO", "bg": "bg-BG", "sr": "sr-RS", "el": "el-GR",
    "vi": "vi-VN", "id": "id-ID", "fa": "fa-IR", "th": "th-TH",
}


def _sr_lang(lang_code: str) -> str:
    code = (lang_code or "").lower().replace("_", "-").split("-")[0]
    return SR_LANGS.get(code, "en-US")


def transcribe_voice(data: bytes, lang_code: str = "ru"):
    """OGG/audio bytes → text. Возвращает (text, err) где err: '' | no_speech | unavailable | network | bad_audio | too_long | error."""
    try:
        import speech_recognition as sr
        from pydub import AudioSegment
    except Exception as e:
        print("[telegram] voice libs missing:", e, file=sys.stderr)
        return "", "unavailable"
    tmpdir = tempfile.mkdtemp(prefix="tgvoice_")
    try:
        src = os.path.join(tmpdir, "voice.oga")
        wav = os.path.join(tmpdir, "voice.wav")
        try:
            with open(src, "wb") as f:
                f.write(data)
            seg = AudioSegment.from_file(src)
        except Exception as e:
            print("[telegram] voice decode error:", type(e).__name__, str(e)[:160], file=sys.stderr)
            return "", "bad_audio"
        try:
            if seg.duration_seconds > 180:
                return "", "too_long"
            seg = seg.set_channels(1).set_frame_rate(16000)
            seg.export(wav, format="wav")
        except Exception as e:
            print("[telegram] voice convert error:", type(e).__name__, str(e)[:160], file=sys.stderr)
            return "", "bad_audio"
        try:
            r = sr.Recognizer()
            with sr.AudioFile(wav) as source:
                audio = r.record(source)
            try:
                text = r.recognize_google(audio, language=_sr_lang(lang_code))
                return (text or "").strip(), ""
            except sr.UnknownValueError:
                return "", "no_speech"
            except sr.RequestError as e:
                print("[telegram] speech api error:", str(e)[:160], file=sys.stderr)
                return "", "network"
            except Exception as e:
                print("[telegram] speech error:", type(e).__name__, str(e)[:160], file=sys.stderr)
                return "", "error"
        except Exception as e:
            print("[telegram] speech audio error:", type(e).__name__, str(e)[:160], file=sys.stderr)
            return "", "error"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ----------------------------------------------------------------------------
# Markdown helpers
# ----------------------------------------------------------------------------
IMG_MD_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")


def extract_images(md: str):
    """Вынуть markdown-картинки из ответа: (текст без них, [(alt, url), ...])."""
    imgs = []

    def repl(m):
        imgs.append((m.group(1) or "", m.group(2) or ""))
        return ""

    txt = IMG_MD_RE.sub(repl, str(md or ""))
    txt = re.sub(r"[ \t]+\n", "\n", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    return txt, imgs


def split_text(text: str, limit: int = 3500):
    """Разбить markdown на куски <= limit, не ломая блоки ```."""
    text = str(text or "")
    if len(text) <= limit:
        return [text]
    chunks = []
    lines = text.split("\n")
    cur = []
    cur_len = 0
    in_fence = False
    fence_lang = ""

    def flush(close_fence: bool):
        nonlocal cur, cur_len
        if close_fence:
            cur.append("```")
        part = "\n".join(cur).strip("\n")
        if part:
            chunks.append(part)
        cur = []
        cur_len = 0
        if close_fence:
            cur = ["```" + fence_lang]
            cur_len = len(cur[0]) + 1

    for line in lines:
        add_len = len(line) + 1
        if cur_len + add_len > limit and cur:
            flush(in_fence)
        cur.append(line)
        cur_len += add_len
        st = line.strip()
        if st.startswith("```"):
            if not in_fence:
                in_fence = True
                fence_lang = st[3:].strip().split()[0] if len(st) > 3 and st[3:].strip() else ""
            else:
                in_fence = False
                fence_lang = ""
    if cur:
        part = "\n".join(cur).strip("\n")
        if part:
            chunks.append(part)
    return chunks or [""]


def _short_url(url: str, max_len: int = 40) -> str:
    """Короткая читаемая подпись для ссылки: домен + короткий путь (без схемы/www/query)."""
    try:
        raw = html.unescape(url or "")
        u = urllib.parse.urlparse(raw)
        if u.scheme in ("http", "https"):
            net = u.netloc or ""
            if net.startswith("www."):
                net = net[4:]
            path = u.path or ""
            if path == "/":
                path = ""
            disp = (net + path).rstrip("/")
            if not disp:
                disp = raw
        else:
            disp = raw
        if len(disp) > max_len:
            disp = disp[:max_len - 1].rstrip("/") + "…"
        return disp or raw
    except Exception:
        return (url or "")[:max_len]


def md_to_tg_html(md: str) -> str:
    """Markdown → HTML для Telegram parse_mode=HTML (жирный, курсив, код, ссылки, заголовки)."""
    md = str(md or "")
    code_blocks = []
    inline_codes = []
    link_ph = []

    def save_block(s):
        code_blocks.append(s)
        return "\x00CB%d\x00" % (len(code_blocks) - 1)

    def repl_fence(m):
        lang = (m.group(1) or "").strip().split()
        lang = lang[0] if lang else ""
        code = m.group(2) or ""
        esc = html.escape(code)
        if lang:
            lang = re.sub(r"[^A-Za-z0-9_+#.-]", "", lang)
            return save_block('<pre><code class="language-%s">%s</code></pre>' % (lang, esc))
        return save_block("<pre>%s</pre>" % esc)

    md = re.sub(r"```([^\n`]*)\n(.*?)```", repl_fence, md, flags=re.S)

    def repl_inline(m):
        inline_codes.append("<code>%s</code>" % html.escape(m.group(1)))
        return "\x00IC%d\x00" % (len(inline_codes) - 1)

    md = re.sub(r"`([^`\n]+)`", repl_inline, md)
    h = html.escape(md, quote=False)

    def save_link(m):
        txt = m.group(1)
        url = m.group(2)
        plain = html.unescape(txt)
        if plain.strip().rstrip("/") == urllib.parse.unquote(html.unescape(url)).rstrip("/") or len(plain) > 48:
            disp = html.escape(_short_url(url), quote=False)
        else:
            disp = txt
        link_ph.append('<a href="%s">%s</a>' % (url, disp))
        return "\x00LK%d\x00" % (len(link_ph) - 1)

    h = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", save_link, h)

    def save_bare(m):
        raw = m.group(0)
        trail = ""
        url = raw
        while url and url[-1] in ".,;:!?)\"'»”":
            trail = url[-1] + trail
            url = url[:-1]
        disp = html.escape(_short_url(url), quote=False)
        link_ph.append('<a href="%s">%s</a>' % (url, disp))
        return "\x00LK%d\x00" % (len(link_ph) - 1) + trail

    h = re.sub(r"https?://[^\s<]+", save_bare, h)

    h = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", h)
    h = re.sub(r"__([^_\n]+)__", r"<b>\1</b>", h)
    h = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", h)
    h = re.sub(r"(?m)^#{1,6}\s+(.+?)\s*$", r"<b>\1</b>", h)
    h = re.sub(r"(?m)^\s*[-*]\s+", "• ", h)

    def restore(m):
        try:
            return inline_codes[int(m.group(1))]
        except Exception:
            return ""

    h = re.sub(r"\x00IC(\d+)\x00", restore, h)

    def restore_link(m):
        try:
            return link_ph[int(m.group(1))]
        except Exception:
            return ""

    h = re.sub(r"\x00LK(\d+)\x00", restore_link, h)

    def restore_block(m):
        try:
            return code_blocks[int(m.group(1))]
        except Exception:
            return ""

    h = re.sub(r"\x00CB(\d+)\x00", restore_block, h)
    return h


def send_formatted(token: str, chat_id, md_text: str) -> None:
    """Отправить markdown как Telegram HTML (с фолбэком на простой текст)."""
    md_text = str(md_text or "").strip()
    if not md_text:
        return
    for chunk in split_text(md_text, 3500):
        if not chunk.strip():
            continue
        h = md_to_tg_html(chunk)
        if len(h) > 4090:
            # слишком раздулось после HTML-тегов — шлём частями по строкам
            pieces = split_text(chunk, 2000)
        else:
            pieces = [chunk]
        for pc in pieces:
            if not pc.strip():
                continue
            html_part = md_to_tg_html(pc) if pc is not chunk else h
            r = _send_raw(token, chat_id, html_part, parse_mode="HTML")
            if not r.get("ok"):
                _send_raw(token, chat_id, pc)


# ----------------------------------------------------------------------------
# Media (images send + incoming photos)
# ----------------------------------------------------------------------------
def _mime_for_ext(ext: str) -> str:
    return {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
        ".svg": "image/svg+xml",
        ".html": "text/html", ".htm": "text/html", ".txt": "text/plain", ".pdf": "application/pdf",
        ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
        ".m4v": "video/mp4", ".ogv": "video/ogg",
        ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
        ".oga": "audio/ogg", ".m4a": "audio/mp4", ".flac": "audio/flac", ".aac": "audio/aac",
    }.get((ext or "").lower(), "application/octet-stream")


def _safe_under(base: Path, rel: str):
    rel = (rel or "").replace("\\", "/").lstrip("/")
    p = (base / rel)
    try:
        rp = p.resolve()
        rb = base.resolve()
        if rp != rb and rb not in rp.parents:
            return None
        return p
    except Exception:
        return None


def _resolve_local_url(url: str):
    """Локальный URL из ответа агента → Path (или None)."""
    try:
        u = urllib.parse.urlparse(url)
        path = urllib.parse.unquote(u.path or "")
        if path == "/api/files/raw":
            qs = urllib.parse.parse_qs(u.query or "")
            rel = (qs.get("path") or [""])[0].replace("\\", "/")
            if rel.lower().startswith("workspace/"):
                rel = rel[len("workspace/"):]
            return _safe_under(WORKSPACE, rel)
        if path.startswith("/generated/"):
            return _safe_under(BASE_DIR / "generated", path[len("/generated/"):])
        if path.startswith("/assets/"):
            return _safe_under(BASE_DIR / "assets", path[len("/assets/"):])
        if path.startswith("/workspace/"):
            path = path[len("/workspace/"):]
        if not u.scheme and path and not path.startswith("/"):
            rel = path.replace("\\", "/")
            while rel.startswith("./"):
                rel = rel[2:]
            if rel.lower().startswith("workspace/"):
                rel = rel[len("workspace/"):]
            return _safe_under(WORKSPACE, rel)
    except Exception:
        pass
    return None


def _load_media(url: str):
    """(bytes, filename, mime) для локального или внешнего URL."""
    try:
        p = _resolve_local_url(url)
        if p is not None and p.is_file():
            data = p.read_bytes()
            if len(data) > 25 * 1024 * 1024:
                return None
            return data, p.name, _mime_for_ext(p.suffix)
        if url.startswith("http://") or url.startswith("https://"):
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=35) as resp:
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
                data = resp.read(25 * 1024 * 1024 + 1)
            if not data or len(data) > 25 * 1024 * 1024:
                return None
            name = os.path.basename(urllib.parse.urlparse(url).path) or "image"
            ext = os.path.splitext(name)[1]
            if not ext:
                ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
                       "image/gif": ".gif", "video/mp4": ".mp4", "video/webm": ".webm"}.get(ctype, ".png")
                name += ext
            mime = _mime_for_ext(ext) if (not ctype or ctype == "application/octet-stream") else ctype
            return data, name, mime
    except Exception:
        return None
    return None


_VIDEO_EXTS = (".mp4", ".webm", ".mov", ".m4v", ".ogv")
_AUDIO_EXTS = (".mp3", ".wav", ".ogg", ".oga", ".m4a", ".flac", ".aac")
_PHOTO_MIMES = ("image/png", "image/jpeg", "image/jpg", "image/webp")
_PREVIEW_EXTS = (".html", ".htm", ".svg")


def _media_route(ext: str, mime: str):
    """(method, file_field, extra_fields) по расширению/MIME."""
    e = (ext or "").lower()
    m = (mime or "").lower()
    if e == ".gif" or m == "image/gif":
        return "sendAnimation", "animation", None
    if e in _VIDEO_EXTS or m.startswith("video/"):
        return "sendVideo", "video", {"supports_streaming": "true"}
    if e in _AUDIO_EXTS or m.startswith("audio/"):
        return "sendAudio", "audio", None
    if m in _PHOTO_MIMES:
        return "sendPhoto", "photo", None
    return "sendDocument", "document", None


def _media_upload(token: str, chat_id, method: str, file_field: str, fname: str,
                  data: bytes, mime: str, caption: str = None, parse_mode: str = None,
                  extra: dict = None) -> dict:
    fields = {"chat_id": chat_id}
    if caption:
        fields["caption"] = str(caption)[:1024]
        if parse_mode:
            fields["parse_mode"] = parse_mode
    for k, v in (extra or {}).items():
        fields[k] = v
    return _multipart_api(token, method, fields, file_field, fname, data,
                          mime or "application/octet-stream", timeout=120)


def _send_external_url_media(token: str, chat_id, url: str, caption: str = None, parse_mode: str = None) -> bool:
    uext = os.path.splitext(urllib.parse.urlparse(url).path.lower())[1]
    if uext == ".gif":
        method, field = "sendAnimation", "animation"
    elif uext in _VIDEO_EXTS:
        method, field = "sendVideo", "video"
    elif uext in _AUDIO_EXTS:
        method, field = "sendAudio", "audio"
    else:
        method, field = "sendPhoto", "photo"
    params = {"chat_id": chat_id, field: url}
    if field == "video":
        params["supports_streaming"] = True
    if caption:
        params["caption"] = str(caption)[:1024]
        if parse_mode:
            params["parse_mode"] = parse_mode
    r = api_call(token, method, params, timeout=60)
    return bool(r.get("ok"))


def send_image(token: str, chat_id, url: str, caption: str = None, parse_mode: str = None) -> bool:
    """Медиа из ответа: фото → sendPhoto, .gif → sendAnimation, видео → sendVideo (streaming),
    аудио → sendAudio, остальное → sendDocument (с фолбэком на документ)."""
    media = _load_media(url)
    if not media:
        if url.startswith("http://") or url.startswith("https://"):
            return _send_external_url_media(token, chat_id, url, caption, parse_mode)
        return False
    data, fname, mime = media
    ext = os.path.splitext(fname)[1].lower()
    method, field, extra = _media_route(ext, mime)
    r = _media_upload(token, chat_id, method, field, fname, data, mime, caption, parse_mode, extra)
    if r.get("ok"):
        return True
    if method != "sendDocument":
        r = _media_upload(token, chat_id, "sendDocument", "document", fname, data, mime, caption, parse_mode)
        return bool(r.get("ok"))
    return False


def _public_base_url() -> str:
    env = (os.environ.get("SITE_URL") or "").strip()
    if not env:
        try:
            for line in (BASE_DIR / ".env").read_text(encoding="utf-8", errors="ignore").splitlines():
                t = line.strip()
                if t.startswith("SITE_URL="):
                    env = t.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        except Exception:
            env = ""
    env = env.rstrip("/")
    if env.startswith("http") and "localhost" not in env and "127.0.0.1" not in env:
        return env
    return ""


def _preview_maker():
    fn = None
    try:
        import __main__
        fn = getattr(__main__, "_preview_make_token", None)
    except Exception:
        fn = None
    if fn is None:
        try:
            import server as _srv
            fn = getattr(_srv, "_preview_make_token", None)
        except Exception:
            fn = None
    return fn


def _preview_url_for_path(p) -> str:
    """Абсолютный URL живого предпросмотра (токен 2 ч) для .html/.htm/.svg из workspace."""
    try:
        p = Path(p)
        if not p.is_file() or p.suffix.lower() not in _PREVIEW_EXTS:
            return None
        root = WORKSPACE.resolve()
        rp = p.resolve()
        if root not in rp.parents:
            return None
        make_tok = _preview_maker()
        base = _public_base_url()
        if make_tok is None or not base:
            return None
        rel = rp.relative_to(root).as_posix()
        prefix = rel.rsplit("/", 1)[0] if "/" in rel else ""
        tok = make_tok(prefix)
        return base + "/api/preview/" + tok + "/" + urllib.parse.quote(rel)
    except Exception:
        return None


def prepare_links(md: str):
    """Markdown-ссылки на локальные HTML/SVG → URL живого предпросмотра (токен 2 ч).
    Возвращает (новый markdown, [rel-пути html-файлов для отправки документом])."""
    docs = []
    seen = set()

    def repl(m):
        txt, href = m.group(1), m.group(2)
        if href.startswith("http://") or href.startswith("https://"):
            return m.group(0)
        try:
            p = _resolve_local_url(href)
        except Exception:
            p = None
        if p is None or not p.is_file() or p.suffix.lower() not in _PREVIEW_EXTS:
            return m.group(0)
        url = _preview_url_for_path(p)
        if url:
            return "[%s](%s)" % (txt, url)
        try:
            rel = p.resolve().relative_to(WORKSPACE.resolve()).as_posix()
            key = str(p.resolve())
            if key not in seen:
                seen.add(key)
                docs.append(rel)
        except Exception:
            pass
        return m.group(0)

    new_md = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", repl, str(md or ""))
    return new_md, docs


def send_document_rel(token: str, chat_id, rel: str, caption: str = None) -> bool:
    """Отправить файл workspace документом (фолбэк для HTML, когда ссылку-превью собрать нельзя)."""
    try:
        p = _safe_under(WORKSPACE, rel)
        if p is None or not p.is_file():
            return False
        data = p.read_bytes()
        if len(data) > 25 * 1024 * 1024:
            return False
    except Exception:
        return False
    fields = {"chat_id": chat_id}
    if caption:
        fields["caption"] = str(caption)[:1024]
    r = _multipart_api(token, "sendDocument", fields, "document", p.name, data,
                       _mime_for_ext(p.suffix), timeout=90)
    return bool(r.get("ok"))

def _send_welcome(token: str, tg_id) -> None:
    """One combined welcome/description message: logo photo + caption (fallback to text)."""
    cap = md_to_tg_html(BOT_UNIFIED_TEXT)
    ok = send_image(token, tg_id, "/assets/logo.png", caption=cap, parse_mode="HTML")
    if not ok:
        send_formatted(token, tg_id, BOT_UNIFIED_TEXT)


def _download_tg_file(token: str, file_id: str, max_bytes: int = 20 * 1024 * 1024):
    r = api_call(token, "getFile", {"file_id": file_id}, timeout=25)
    if not r.get("ok"):
        return None
    res = r.get("result") or {}
    fp = res.get("file_path")
    fs = res.get("file_size") or 0
    if not fp or (fs and fs > max_bytes):
        return None
    url = "https://api.telegram.org/file/bot%s/%s" % (token, fp)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None
        return data, fp
    except Exception:
        return None


# ----------------------------------------------------------------------------
# Tool labels (English, short — for progress/summary messages)
# ----------------------------------------------------------------------------
TOOL_LABELS = {
    "shell": ("⚡", "Terminal"), "read_file": ("📖", "Read file"), "write_file": ("✍️", "Write file"),
    "edit_file": ("✏️", "Edit file"), "list_dir": ("📂", "Directory"), "search_text": ("🔎", "Search files"),
    "glob": ("🗂️", "Find files"), "http_get": ("🌐", "HTTP"), "web_fetch": ("🌍", "Fetching page"),
    "exa_search": ("🔍", "Exa search"), "news_search": ("🗞️", "Searching news"),
    "crypto_news": ("📰", "Crypto news"), "semantic_core": ("📊", "SEO keywords"),
    "chat_history": ("💬", "Chat history"), "btc_price": ("₿", "BTC price"), "btc_report": ("📊", "BTC analysis"),
    "btc_klines": ("📈", "BTC candles"), "btc_etf": ("🏦", "ETF flows"), "btc_forecast": ("🔮", "BTC forecast"),
    "remember": ("🧠", "Remembering"), "recall": ("💭", "Recalling"), "forget": ("🗑️", "Forgetting"),
    "datetime": ("🕐", "Time"), "calculate": ("🧮", "Calculating"), "generate_image": ("🎨", "Drawing image"),
    "art_search": ("🖼️", "Art search"), "ssh_tunnel": ("🔗", "SSH tunnel"), "git_status": ("🌿", "Git status"),
    "git_diff": ("📑", "Git diff"), "git_commit": ("💾", "Git commit"), "propose_mcp": ("🔌", "Propose MCP"),
    "remove_mcp": ("🗑️", "Remove MCP"), "skills_list": ("🧩", "Skills list"), "skill_view": ("🧩", "Read skill"),
    "cronjob_manage": ("⏰", "Scheduled task"), "browser": ("🌐", "Browser"),
}
MCP_ACTION_LABELS = {
    "navigate": ("🧭", "Open page"), "navigate_back": ("↩️", "Back"), "snapshot": ("🗺️", "DOM snapshot"),
    "click": ("🖱️", "Click"), "type": ("⌨️", "Type text"), "press_key": ("⌨️", "Key press"),
    "hover": ("👆", "Hover"), "drag": ("🧲", "Drag & drop"), "select_option": ("🎯", "Select option"),
    "fill_form": ("🧾", "Fill form"), "find": ("🔎", "Find in page"), "evaluate": ("⚡", "Run JS"),
    "take_screenshot": ("📸", "Screenshot"), "console_messages": ("📜", "Console log"),
    "network_requests": ("🌐", "Network"), "network_request": ("🌐", "Network detail"),
    "tabs": ("🗂️", "Tabs"), "resize": ("📐", "Resize"), "handle_dialog": ("💬", "Dialog"),
    "emulate_media": ("🎛️", "Emulate media"), "file_upload": ("📤", "Upload file"), "drop": ("📥", "Drop files"),
    "wait_for": ("⏳", "Wait"), "run_code_unsafe": ("🧪", "Playwright code"), "close": ("⏹️", "Close browser"),
}


def tool_label(tool_name: str) -> str:
    t = str(tool_name or "")
    if t in TOOL_LABELS:
        ic, nm = TOOL_LABELS[t]
        return "%s %s" % (ic, nm)
    if t.startswith("mcp_"):
        rest = t[4:]
        us = rest.find("_")
        action = rest[us + 1:] if us >= 0 else rest
        if action.startswith("browser_"):
            action = action[8:]
        if action in MCP_ACTION_LABELS:
            ic, nm = MCP_ACTION_LABELS[action]
            return "%s %s" % (ic, nm)
        if action.startswith("git_"):
            return "🌿 Git %s" % action[4:]
        return "🔌 %s" % (action or rest)
    return "🧩 %s" % (t or "tool")


def _progress_text(labels) -> str:
    lines = ["⏳ Working..."]
    if labels:
        lines.append("")
        for lab in labels[-25:]:
            lines.append("• " + lab)
    return "\n".join(lines)


def _summary_text(labels) -> str:
    if not labels:
        return ""
    part = " · ".join(labels[:30])
    if len(labels) > 30:
        part += " · … +%d" % (len(labels) - 30)
    s = "🛠 Tools: " + part
    return s[:3500]


# ----------------------------------------------------------------------------
# Chat/history helpers
# ----------------------------------------------------------------------------
def _store_steps(steps) -> list:
    out = []
    for st in (steps or []):
        try:
            out.append({"tool": str(st.get("tool") or ""), "args": st.get("args") or {},
                        "result": str(st.get("result") or "")[:20000]})
        except Exception:
            pass
    return out


def _context_history(chat_id: str, exclude_id: int):
    try:
        import chats
        import settings
        cfg = settings.load()
        scope = cfg.get("context_scope") or "all"
        limit = cfg.get("context_limit", 2)
        return chats.context_messages(chat_id, scope=scope, limit=limit, exclude_id=exclude_id or 0)
    except Exception:
        return []


def _get_session_chat(tg_chat_id: str, first_text: str) -> str:
    """Найти/создать локальный чат с источником telegram для данного tg-чата."""
    import chats
    with _LOCK:
        st = _load_state()
        cid = (st.get("chats") or {}).get(tg_chat_id)
        if cid and not chats.chat_exists(cid):
            cid = None
        if not cid:
            txt = re.sub(r"\s+", " ", (first_text or "").strip())[:40] or "Chat"
            ch = chats.new_chat("Telegram · " + txt, source="telegram")
            cid = ch["id"]
            st.setdefault("chats", {})[tg_chat_id] = cid
            _save_state(st)
        return cid


# ----------------------------------------------------------------------------
# Commands / messages
# ----------------------------------------------------------------------------
HELP_TEXT = BOT_UNIFIED_TEXT


def _reset_session(tg_chat_id: str) -> None:
    with _LOCK:
        st = _load_state()
        st.setdefault("chats", {})[tg_chat_id] = None
        _save_state(st)


def _save_incoming_image(token: str, file_id: str):
    got = _download_tg_file(token, file_id)
    if not got:
        return None
    data, fp = got
    ext = os.path.splitext(fp)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        ext = ".jpg"
    UPLOADS.mkdir(parents=True, exist_ok=True)
    name = "tg_%s_%s%s" % (time.strftime("%Y%m%d_%H%M%S"), uuid.uuid4().hex[:5], ext)
    p = UPLOADS / name
    try:
        p.write_bytes(data)
        os.chmod(p, 0o664)
    except Exception as e:
        print("[telegram] image save error:", e, file=sys.stderr)
        return None
    return {"path": "uploads/" + name, "name": name}


def _handle_update(token: str, update: dict) -> None:
    cb = update.get("callback_query")
    if isinstance(cb, dict):
        _handle_callback(token, cb)
        return
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    tg_id = chat.get("id")
    if tg_id is None:
        return
    tg_id_s = str(tg_id)
    _remember_chat(tg_id_s)
    allowed = _allowed_chat()
    if not allowed:
        _send_raw(token, tg_id, "⚙ This bot is not configured yet. Add your Telegram chat ID in AI Agent Terminal → Settings → General.")
        return
    if tg_id_s != allowed:
        _send_raw(token, tg_id, "⛔ This bot is private.")
        return

    text = (msg.get("text") or msg.get("caption") or "").strip()
    if text.startswith("/"):
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/help"):
            _send_welcome(token, tg_id)
        elif cmd == "/new":
            _reset_session(tg_id_s)
            _send_raw(token, tg_id, "New session started. Your next message will create a new Telegram chat in history.")
        elif cmd == "/stop":
            _cmd_stop(token, tg_id, tg_id_s)
        elif cmd == "/model":
            _cmd_model(token, tg_id, tg_id_s, text)
        elif cmd == "/status":
            _cmd_status(token, tg_id, tg_id_s)
        elif cmd == "/compact":
            _cmd_compact(token, tg_id, tg_id_s)
        else:
            _send_raw(token, tg_id, "Unknown command. Send a task as text, or use /new, /model, /stop, /status, /compact, /help.")
        return

    # voice / audio message → speech recognition (pydub + SpeechRecognition)
    voice = msg.get("voice") or msg.get("audio")
    if isinstance(voice, dict):
        file_id = voice.get("file_id") or ""
        dur = voice.get("duration") or 0
        lang_code = str((msg.get("from") or {}).get("language_code") or "en")
        vr = _send_raw(token, tg_id, "🎤 Recognizing voice...")
        vmid = ((vr.get("result") or {}).get("message_id")) if vr.get("ok") else None
        tr = ""
        err_txt = ""
        if not file_id:
            err_txt = "⚠ Could not download the voice message."
        elif dur and int(dur) > 180:
            err_txt = "Voice message is too long (max 3 minutes)."
        else:
            got = _download_tg_file(token, file_id, max_bytes=25 * 1024 * 1024)
            if not got:
                err_txt = "⚠ Could not download the voice message."
            else:
                tr, verr = transcribe_voice(got[0], lang_code)
                if verr or not tr:
                    err_txt = {
                        "unavailable": "⚠ Voice recognition is not available on this server.",
                        "no_speech": "🎤 Could not recognize speech in the voice message. Please try again or type the task.",
                        "network": "⚠ Speech recognition service is temporarily unavailable. Please try again or type the task.",
                        "too_long": "Voice message is too long (max 3 minutes).",
                        "bad_audio": "⚠ Could not decode the voice message.",
                    }.get(verr, "⚠ Could not recognize the voice message. Please try again or type the task.")
        if err_txt:
            if vmid:
                _edit_raw(token, tg_id, vmid, err_txt)
            else:
                _send_raw(token, tg_id, err_txt)
            return
        tx = "🎤 " + tr[:3800]
        if vmid:
            _edit_raw(token, tg_id, vmid, tx)
        else:
            _send_raw(token, tg_id, tx)
        text = tr
        cap = (msg.get("caption") or "").strip()
        if cap:
            text = cap + "\n\n" + tr

    image_item = None
    photos = msg.get("photo")
    doc = msg.get("document")
    if isinstance(photos, list) and photos:
        image_item = _save_incoming_image(token, photos[-1].get("file_id") or "")
    elif isinstance(doc, dict) and str(doc.get("mime_type") or "").startswith("image/"):
        image_item = _save_incoming_image(token, doc.get("file_id") or "")

    if not text and not image_item:
        _send_raw(token, tg_id, "Send a text task or an image.")
        return
    if not text and image_item:
        text = "Look at this image."

    if _active_run(tg_id_s):
        _send_raw(token, tg_id, "⏳ Still working on the previous task. Send /stop to cancel it.")
        return
    threading.Thread(target=_process_task, args=(token, tg_id, tg_id_s, text, image_item),
                     daemon=True, name="tg-task").start()


def _process_task(token: str, tg_id, tg_id_s: str, text: str, image_item) -> None:
    """Выполнить задачу в отдельном потоке (чтобы бот продолжал читать команды: /stop, /model, /status)."""
    ctl = _RunCtl()
    with _RUNS_LOCK:
        _RUNS[tg_id_s] = ctl
    try:
        _process_task_inner(token, tg_id, tg_id_s, text, image_item, ctl)
    except Exception as e:
        print("[telegram] task error:", type(e).__name__, str(e)[:300], file=sys.stderr)
        try:
            _send_raw(token, tg_id, "⚠ Error while running the agent.")
        except Exception:
            pass
    finally:
        with _RUNS_LOCK:
            if _RUNS.get(tg_id_s) is ctl:
                _RUNS.pop(tg_id_s, None)


def _process_task_inner(token: str, tg_id, tg_id_s: str, text: str, image_item, ctl) -> None:
    import chats
    import files as file_store
    import agent

    cid = _get_session_chat(tg_id_s, text)
    att_items = [image_item] if image_item else []
    stored = text
    att = {}
    if att_items:
        rel = att_items[0]["path"]
        name = att_items[0]["name"]
        stored = text + "\n\n![%s](/api/files/raw?path=%s)" % (name, urllib.parse.quote(rel))
        try:
            att = file_store.prepare_attachments(att_items)
        except Exception as e:
            print("[telegram] prepare attachments error:", e, file=sys.stderr)
            att = {}

    user_mid = chats.add_message(cid, "user", stored)
    history = _context_history(cid, user_mid)

    # initial progress message with a Stop button (api_call сам ретраит обрывы сети)
    pr = _send_raw(token, tg_id, "⏳ Working...", reply_markup=STOP_MARKUP)
    if not pr.get("ok"):
        print("[telegram] progress send error:", str(pr.get("error"))[:200], file=sys.stderr)
    progress_mid = ((pr.get("result") or {}).get("message_id")) if pr.get("ok") else None
    labels = []
    last_edit = [0.0]

    def emit(ev):
        nonlocal progress_mid
        try:
            if ev.get("type") == "step":
                st = ev.get("step") or {}
                labels.append(tool_label(st.get("tool")))
                now = time.time()
                if not progress_mid:
                    pr2 = _send_raw(token, tg_id, _progress_text(labels), reply_markup=STOP_MARKUP)
                    if pr2.get("ok"):
                        progress_mid = (pr2.get("result") or {}).get("message_id")
                        last_edit[0] = now
                    return
                if now - last_edit[0] >= 1.2:
                    last_edit[0] = now
                    r_ed = _edit_raw(token, tg_id, progress_mid, _progress_text(labels), reply_markup=STOP_MARKUP)
                    if not r_ed.get("ok"):
                        print("[telegram] progress edit error:", str(r_ed.get("error"))[:200], file=sys.stderr)
        except Exception:
            pass

    try:
        result = agent.run_agent_stream(text, emit, log=lambda *a, **k: None,
                                        attachments=att, history=history, lang="en", steer=ctl)
        final = str(result.get("final") or "").strip()
        steps = result.get("steps") or []
    except Exception as e:
        print("[telegram] agent error:", type(e).__name__, str(e)[:300], file=sys.stderr)
        labels = []
        if progress_mid:
            _edit_raw(token, tg_id, progress_mid, "⚠ Error while running the agent.", reply_markup=NO_MARKUP)
        else:
            _send_raw(token, tg_id, "⚠ Error while running the agent.")
        return

    cancelled = ctl.is_cancelled() or bool(result.get("cancelled"))
    chats.add_message(cid, "assistant", final, steps=_store_steps(steps))
    try:
        import compactor
        compactor.maybe_request(cid)
    except Exception as e:
        print("[compact] request error:", e, file=sys.stderr)

    # turn progress message into compact tool summary (or "Stopped"), or delete it if no tools
    if progress_mid:
        if cancelled:
            try:
                _edit_raw(token, tg_id, progress_mid, "⏹ Stopped", reply_markup=NO_MARKUP)
            except Exception:
                pass
        else:
            summ = _summary_text(labels)
            if summ:
                r_sum = _edit_raw(token, tg_id, progress_mid, summ, reply_markup=NO_MARKUP)
                if not r_sum.get("ok"):
                    print("[telegram] summary edit error:", str(r_sum.get("error"))[:200], file=sys.stderr)
            else:
                _delete_msg(token, tg_id, progress_mid)

    clean, imgs = extract_images(final)
    clean, html_docs = prepare_links(clean)
    if clean:
        send_formatted(token, tg_id, clean)
    sent_img = 0
    for alt, url in imgs[:10]:
        if send_image(token, tg_id, url, caption=(None if clean else (alt or None))):
            sent_img += 1
    for rel in html_docs[:5]:
        try:
            send_document_rel(token, tg_id, rel, caption="Open in browser")
        except Exception:
            pass
    if cancelled and not clean and not imgs and not html_docs:
        _send_raw(token, tg_id, "⏹ Stopped.")
    elif not clean and not imgs and not html_docs:
        _send_raw(token, tg_id, "(empty response)")
    # как карточка в веб-чате: если набралось >= порога несжатых — предложить сжать (кнопки)
    try:
        _maybe_compact_notice(token, tg_id, cid)
    except Exception:
        pass



# ----------------------------------------------------------------------------
# Polling loop
# ----------------------------------------------------------------------------
def _loop():
    last_err_log = 0.0
    while True:
        try:
            token = _token()
            if not token:
                time.sleep(5)
                continue
            sig = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
            with _LOCK:
                st = _load_state()
                if _TOKEN_SIG["sig"] != sig:
                    _TOKEN_SIG["sig"] = sig
                    if st.get("token_sig") != sig:
                        st["offset"] = 0
                        st["token_sig"] = sig
                        _save_state(st)
                offset = int(st.get("offset") or 0)
                need_profile = (st.get("profile_ver") != PROFILE_VERSION or st.get("profile_token_sig") != sig)
            if need_profile:
                _sync_bot_profile(token, sig)
            r = _get_updates(token, offset, timeout=25)
            if not r.get("ok"):
                now = time.time()
                if now - last_err_log > 30:
                    print("[telegram] getUpdates error:", str(r.get("error"))[:200], file=sys.stderr)
                    last_err_log = now
                time.sleep(2)
                continue
            updates = r.get("result") or []
            if updates:
                new_off = offset
                for u in updates:
                    try:
                        new_off = max(new_off, int(u.get("update_id") or 0) + 1)
                    except Exception:
                        pass
                with _LOCK:
                    st = _load_state()
                    st["offset"] = new_off
                    _save_state(st)
                for u in updates:
                    try:
                        _handle_update(token, u)
                    except Exception as e:
                        print("[telegram] handle error:", type(e).__name__, str(e)[:300], file=sys.stderr)
            else:
                time.sleep(0.4)
        except Exception as e:
            print("[telegram] loop error:", type(e).__name__, str(e)[:200], file=sys.stderr)
            time.sleep(3)


def start():
    """Запустить фоновый поток бота (один раз при старте сервера)."""
    global _STARTED
    with _LOCK:
        if _STARTED:
            return False
        _STARTED = True
    threading.Thread(target=_loop, daemon=True, name="telegram-bot").start()
    return True
