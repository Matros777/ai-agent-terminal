#!/usr/bin/env python3
"""
cronjobs.py — планировщик задач (cron) для агента + отправка отчётов в Telegram.

Хранение: data/cron.json (chmod 600)
Расписание: классический cron из 5 полей: минута час день месяц день_недели
  (например "0 9 * * *" — каждый день в 09:00 в часовом поясе из настроек cron_tz; пусто — системный пояс).
Каждая задача: name, schedule, prompt, telegram(bool), chat_id(override), enabled.
Отчёт: сохраняется в отдельный чат "⏰ <name>" и (если задано) отправляется в Telegram.
"""

import json
import os
import threading
import time
import urllib.request
import urllib.error
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA = BASE_DIR / "data"
CRON_FILE = DATA / "cron.json"

_LOCK = threading.RLock()
_RUNNING = set()
_STARTED = False

DOW_NAMES = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
MON_NAMES = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
             "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}


# ----------------------------------------------------------------------------
# Часовой пояс
# ----------------------------------------------------------------------------
NET_CAP = 2_000_000        # байт: максимум, сколько читаем из сетевого ответа (защита памяти)


def read_capped(resp, cap: int = NET_CAP) -> bytes:
    """Прочитать из HTTP-ответа не больше cap байт (вместо безлимитного resp.read())."""
    return resp.read(cap)


def _tz():
    name = ""
    try:
        import settings
        name = settings.effective_cron_tz()
    except Exception:
        name = ""
    try:
        from zoneinfo import ZoneInfo
        if name:
            return ZoneInfo(name)
    except Exception:
        pass
    try:
        return datetime.now().astimezone().tzinfo or timezone.utc
    except Exception:
        return timezone.utc


# ----------------------------------------------------------------------------
# Парсер cron (5 полей)
# ----------------------------------------------------------------------------
def _parse_int(tok: str, names=None) -> int:
    t = tok.strip().lower()
    if names and t in names:
        return names[t]
    return int(t)


def _expand_field(field: str, lo: int, hi: int, names=None, dow: bool = False):
    field = (field or "").strip()
    if not field:
        raise ValueError("пустое поле")
    out = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError("пустой элемент")
        step = 1
        if "/" in part:
            base, st = part.split("/", 1)
            step = int(st)
            if step <= 0:
                raise ValueError("шаг <= 0")
        else:
            base = part
        if base == "*":
            a, b = lo, hi
        elif "-" in base:
            x, y = base.split("-", 1)
            a, b = _parse_int(x, names), _parse_int(y, names)
        else:
            a = b = _parse_int(base, names)
        if dow and a == 7:
            a = 0
        if dow and b == 7:
            b = 0
        if a < lo or b > hi or a > b:
            raise ValueError("вне диапазона %s-%s: %s" % (lo, hi, base))
        for v in range(a, b + 1, step):
            out.add(0 if (dow and v == 7) else v)
    if not out:
        raise ValueError("пустое поле")
    return sorted(out)


def parse_cron(expr: str) -> dict:
    parts = (expr or "").strip().split()
    if len(parts) != 5:
        raise ValueError("нужно 5 полей: минута час день месяц день_недели")
    return {
        "minutes": _expand_field(parts[0], 0, 59),
        "hours": _expand_field(parts[1], 0, 23),
        "doms": _expand_field(parts[2], 1, 31),
        "months": _expand_field(parts[3], 1, 12, MON_NAMES),
        "dows": _expand_field(parts[4], 0, 6, DOW_NAMES, dow=True),
        "raw_dom": parts[2], "raw_dow": parts[4],
    }


def validate_schedule(expr: str):
    try:
        parse_cron(expr)
        return True, ""
    except Exception as e:
        return False, "некорректное расписание cron (%s). Пример: '0 9 * * *' — каждый день в 09:00" % e


def _day_match(c: dict, d: datetime) -> bool:
    if d.month not in c["months"]:
        return False
    dom_ok = d.day in c["doms"]
    dow_ok = (d.isoweekday() % 7) in c["dows"]
    if c["raw_dom"] != "*" and c["raw_dow"] != "*":
        return dom_ok or dow_ok          # стандартный cron: если заданы оба — OR
    return dom_ok and dow_ok


def next_fire(schedule: str, after: datetime = None) -> datetime:
    """Ближайшее срабатывание расписания ПОСЛЕ after (в том же tz)."""
    c = parse_cron(schedule)
    tz = after.tzinfo if after is not None else _tz()
    start = after if after is not None else datetime.now(tz)
    start = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = start.date()
    limit = start + timedelta(days=366 * 5)
    while datetime(day.year, day.month, day.day, tzinfo=tz) <= limit:
        probe = datetime(day.year, day.month, day.day, tzinfo=tz)
        if _day_match(c, probe):
            for h in c["hours"]:
                for m in c["minutes"]:
                    cand = datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
                    if cand >= start:
                        return cand
        day += timedelta(days=1)
    raise ValueError("расписание не сработает в ближайшие 5 лет")


def _next_ts(schedule: str, after_ts: float = None) -> float:
    tz = _tz()
    after = datetime.fromtimestamp(after_ts, tz) if after_ts else datetime.now(tz)
    return next_fire(schedule, after).timestamp()


def _fmt_ts(ts, tz=None) -> str:
    if not ts:
        return ""
    try:
        tz = tz or _tz()
        return datetime.fromtimestamp(float(ts), tz).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


# ----------------------------------------------------------------------------
# Хранилище
# ----------------------------------------------------------------------------
def _load() -> dict:
    DATA.mkdir(parents=True, exist_ok=True)
    if CRON_FILE.exists():
        try:
            obj = json.loads(CRON_FILE.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("jobs"), list):
                return obj
        except Exception:
            pass
    return {"jobs": []}


def _save(obj: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = CRON_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    tmp.replace(CRON_FILE)


def _public(job: dict) -> dict:
    tz = _tz()
    out = dict(job)
    out["next_run_iso"] = _fmt_ts(job.get("next_run"), tz)
    out["last_run_iso"] = _fmt_ts(job.get("last_run"), tz)
    out["has_telegram"] = bool(job.get("telegram", True))
    return out


def list_jobs() -> list:
    with _LOCK:
        obj = _load()
        changed = False
        for j in obj["jobs"]:
            if j.get("enabled", True) and not j.get("next_run"):
                try:
                    j["next_run"] = _next_ts(j.get("schedule") or "")
                    changed = True
                except Exception:
                    j["next_run"] = 0
        if changed:
            _save(obj)
        return [_public(j) for j in obj["jobs"]]


def recalc() -> int:
    """Пересчитать next_run включённых задач (например, после смены часового пояса)."""
    n = 0
    with _LOCK:
        obj = _load()
        for j in obj["jobs"]:
            if j.get("enabled", True):
                try:
                    j["next_run"] = _next_ts(j.get("schedule") or "")
                except Exception:
                    j["next_run"] = 0
                n += 1
        if n:
            _save(obj)
    return n


def get_job(job_id: str):
    with _LOCK:
        for j in _load()["jobs"]:
            if j.get("id") == job_id:
                return _public(j)
    return None


def save_job(data: dict):
    data = dict(data or {})
    job_id = str(data.get("id") or "").strip()
    with _LOCK:
        obj = _load()
        job = None
        if job_id:
            for j in obj["jobs"]:
                if j.get("id") == job_id:
                    job = j
                    break
            if job is None:
                return {"ok": False, "error": "задача не найдена"}
            # частичное обновление: недостающие поля берём из старой версии
            for k in ("name", "schedule", "prompt", "telegram", "chat_id", "enabled"):
                if k not in data:
                    data[k] = job.get(k, True if k in ("telegram", "enabled") else "")
    name = str(data.get("name") or "").strip()[:120] or "Задача"
    schedule = " ".join(str(data.get("schedule") or "").split())
    ok, err = validate_schedule(schedule)
    if not ok:
        return {"ok": False, "error": err}
    prompt = str(data.get("prompt") or "").strip()[:12000]
    if not prompt:
        return {"ok": False, "error": "Нужен текст задания (prompt)"}
    telegram = bool(data.get("telegram", True))
    chat_id = str(data.get("chat_id") or "").strip()[:64]
    enabled = bool(data.get("enabled", True))
    with _LOCK:
        obj = _load()
        job = None
        if job_id:
            for j in obj["jobs"]:
                if j.get("id") == job_id:
                    job = j
                    break
            if job is None:
                return {"ok": False, "error": "задача не найдена"}
        else:
            job = {"id": "c_" + uuid.uuid4().hex[:8], "created": time.time(),
                   "last_run": 0, "last_status": "", "last_result": "", "cron_chat_id": ""}
            obj["jobs"].append(job)
        job.update({
            "name": name, "schedule": schedule, "prompt": prompt,
            "telegram": telegram, "chat_id": chat_id, "enabled": enabled,
        })
        try:
            job["next_run"] = _next_ts(schedule) if enabled else 0
        except Exception as e:
            return {"ok": False, "error": "расписание: %s" % e}
        _save(obj)
        return {"ok": True, "job": _public(job)}


def delete_job(job_id: str):
    job_id = str(job_id or "").strip()
    with _LOCK:
        obj = _load()
        before = len(obj["jobs"])
        obj["jobs"] = [j for j in obj["jobs"] if j.get("id") != job_id]
        if len(obj["jobs"]) == before:
            return {"ok": False, "error": "задача не найдена"}
        _save(obj)
        return {"ok": True}


def toggle_job(job_id: str, enabled: bool):
    job_id = str(job_id or "").strip()
    with _LOCK:
        obj = _load()
        for j in obj["jobs"]:
            if j.get("id") == job_id:
                j["enabled"] = bool(enabled)
                if j["enabled"]:
                    try:
                        j["next_run"] = _next_ts(j.get("schedule") or "")
                    except Exception as e:
                        return {"ok": False, "error": str(e)}
                else:
                    j["next_run"] = 0
                _save(obj)
                return {"ok": True, "job": _public(j)}
    return {"ok": False, "error": "задача не найдена"}


def run_job_now(job_id: str):
    job_id = str(job_id or "").strip()
    with _LOCK:
        obj = _load()
        if not any(j.get("id") == job_id for j in obj["jobs"]):
            return {"ok": False, "error": "задача не найдена"}
        if job_id in _RUNNING:
            return {"ok": False, "error": "задача уже выполняется"}
        _RUNNING.add(job_id)
    threading.Thread(target=_execute_job, args=(job_id,), daemon=True).start()
    return {"ok": True, "started": True}


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------
def telegram_send(text: str, chat_id: str = None, token: str = None) -> dict:
    """Отправить текст в Telegram (Bot API sendMessage). Токен/чат по умолчанию — из настроек."""
    try:
        import settings
        cfg = settings.load()
    except Exception:
        cfg = {}
    token = (token or cfg.get("telegram_bot_token") or "").strip()
    chat_id = (chat_id or cfg.get("telegram_chat_id") or "").strip()
    if not token:
        return {"ok": False, "error": "не задан токен Telegram-бота (Настройки → Задачи)"}
    if not chat_id:
        return {"ok": False, "error": "не задан chat_id (Настройки → Задачи или поле чата в задаче)"}
    text = str(text or "").strip()
    if not text:
        return {"ok": False, "error": "пустой текст"}
    chunks = []
    while text:
        if len(text) <= 3900:
            chunks.append(text)
            break
        cut = text.rfind("\n", 0, 3900)
        if cut < 1500:
            cut = 3900
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    try:
        import telegram_bot as _tg
        _md2html = _tg.md_to_tg_html
    except Exception:
        _md2html = None

    def _post(payload_obj):
        """→ (ok, desc). Одна отправка sendMessage."""
        payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendMessage" % token,
            data=payload, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "AI-Agent-Terminal/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = read_capped(resp).decode("utf-8", "replace")
            try:
                d = json.loads(raw)
            except Exception:
                d = {}
            if not d.get("ok"):
                return False, str(d.get("description") or raw[:200])
            return True, ""
        except urllib.error.HTTPError as e:
            try:
                body = read_capped(e).decode("utf-8", "replace")
                d = json.loads(body)
                desc = d.get("description") or body[:200]
            except Exception:
                desc = "HTTP %s" % e.code
            return False, str(desc)[:200]
        except Exception as e:
            return False, str(e)[:200]

    sent = 0
    for chunk in chunks:
        ok, desc = False, ""
        # Markdown → Telegram HTML (жирный, код-блоки, ссылки), как в чате с ботом; при ошибке — обычный текст
        html_chunk = ""
        if _md2html:
            try:
                html_chunk = _md2html(chunk)
            except Exception:
                html_chunk = ""
        if html_chunk and html_chunk != chunk and len(html_chunk) <= 4096:
            ok, desc = _post({"chat_id": chat_id, "text": html_chunk, "parse_mode": "HTML",
                              "disable_web_page_preview": True})
        if not ok:
            ok, desc = _post({"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True})
        if not ok:
            return {"ok": False, "error": "Telegram: " + str(desc)[:200]}
        sent += 1
    return {"ok": True, "chunks": sent}


# ----------------------------------------------------------------------------
# Выполнение задачи
# ----------------------------------------------------------------------------
def _execute_job(job_id: str):
    job = None
    with _LOCK:
        for j in _load()["jobs"]:
            if j.get("id") == job_id:
                job = dict(j)
                break
    if not job:
        _RUNNING.discard(job_id)
        return
    started = time.time()
    final = ""
    err = ""
    try:
        import agent
        res = agent.run_agent(job.get("prompt") or "", log=lambda *a, **k: print("[cron]", *a[:1]))
        final = str((res or {}).get("final") or "").strip()
        if not final:
            err = "пустой ответ агента"
    except Exception as e:
        err = "%s: %s" % (type(e).__name__, str(e)[:300])
        final = ""
    print("[cron] job %s (%s): %s" % (job_id, job.get("name"), "ok" if not err else err))

    # сохранить в отдельный чат
    try:
        import chats as _ch
        cid = job.get("cron_chat_id") or ""
        if not cid:
            ch = _ch.new_chat("⏰ " + (job.get("name") or "Задача"))
            cid = ch["id"]
        _ch.add_message(cid, "user", job.get("prompt") or "")
        _ch.add_message(cid, "assistant", final or ("⚠ " + err))
        try:
            import compactor
            compactor.maybe_request(cid)
        except Exception as e:
            print("[compact] request error:", e)
        with _LOCK:
            obj = _load()
            for j in obj["jobs"]:
                if j.get("id") == job_id:
                    j["cron_chat_id"] = cid
            _save(obj)
    except Exception as e:
        print("[cron] chat save error:", e)

    status = "ok" if not err else ("error: " + err)
    tg_info = ""
    if job.get("telegram", True):
        if final:
            title = "⏰ %s\n\n%s" % (job.get("name") or "Задача", final)
            r = telegram_send(title, chat_id=job.get("chat_id") or None)
            if r.get("ok"):
                tg_info = " | telegram: ok"
            else:
                tg_info = " | telegram: " + str(r.get("error") or "ошибка")[:180]
        else:
            tg_info = " | telegram: не отправлено (нет ответа)"

    with _LOCK:
        obj = _load()
        for j in obj["jobs"]:
            if j.get("id") == job_id:
                j["last_run"] = started
                j["last_status"] = (status + tg_info)[:500]
                j["last_result"] = (final or err)[:800]
                # next_run уже пересчитан при запуске; если нет — считаем от старта
                if j.get("enabled", True) and not j.get("next_run"):
                    try:
                        j["next_run"] = _next_ts(j.get("schedule") or "", started)
                    except Exception:
                        j["next_run"] = 0
        _save(obj)
    _RUNNING.discard(job_id)


def _tick():
    now = time.time()
    to_run = []
    with _LOCK:
        obj = _load()
        changed = False
        for j in obj["jobs"]:
            if not j.get("enabled", True):
                continue
            nr = j.get("next_run") or 0
            if not nr:
                try:
                    j["next_run"] = _next_ts(j.get("schedule") or "")
                    changed = True
                except Exception:
                    j["next_run"] = 0
                continue
            if now >= nr:
                # если просрочено больше чем на 15 минут (сервер был выключен) — просто пропускаем
                late = now - nr
                try:
                    j["next_run"] = _next_ts(j.get("schedule") or "", nr if late <= 900 else now)
                except Exception:
                    j["next_run"] = 0
                changed = True
                if late <= 900:
                    jid = j.get("id")
                    if jid and jid not in _RUNNING:
                        _RUNNING.add(jid)
                        to_run.append(jid)
        if changed:
            _save(obj)
    for jid in to_run:
        threading.Thread(target=_execute_job, args=(jid,), daemon=True).start()


def _loop():
    while True:
        try:
            _tick()
        except Exception as e:
            print("[cron] tick error:", e)
        time.sleep(15)


def start():
    """Запустить фоновый планировщик (один раз при старте сервера)."""
    global _STARTED
    with _LOCK:
        if _STARTED:
            return False
        _STARTED = True
    try:
        _tick()
    except Exception:
        pass
    threading.Thread(target=_loop, daemon=True, name="cron-scheduler").start()
    return True
