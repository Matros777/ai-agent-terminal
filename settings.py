#!/usr/bin/env python3
"""settings.py — пользовательские настройки агента (data/settings.json)."""
import json
import os
import re
from pathlib import Path

BASE = Path(__file__).parent.resolve()
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
PATH = DATA / "settings.json"

DEFAULTS = {
    "prompt_extra": "",
    "system_prompt": "",
    "auth_email": "",
    "resend_api_key": "",
    "steps_limit": 250,   # макс. шагов инструментов за одну задачу (30..500); дефолт 250 — средние задачи не упираются в лимит
    "steps_limit_migrated": False,   # внутр. флаг: однократная миграция старых дефолтов (10 / 30) -> 250
    "max_tokens": 0,     # 0 = по умолчанию провайдера
    "timeout": 180,
    "tools_disabled": [],
    "mode": "chat",
    "approvals": True,
    "workspace_only": True,
    "isolate_shell": True,
    "full_access": False,
    "context_scope": "all",   # all = вся история (все чаты), chat = только текущий чат
    "context_limit": 2,       # 0 = выкл, N = последние N сообщений, -1 = полный контекст
    "compact_batch": 128,     # после скольких несжатых сообщений предлагать сжатие (128 / 256 / 500 ...)
    "autoread": 1,            # автопрокрутка ответа (авто-чтение): 0 = выкл (стриминговая печать), 1 = 1×, 1.5, 2, 3, 4 = быстрее
    "field_glow": True,       # подсветка рамки поля ввода (по умолчанию включена; кнопки Stop/микрофон не зависят)
    "chat_indicator": "cube2gd",  # индикатор «работает» в чате (по умолчанию — кубик Рубика V22, стальные грани, золото под рамку, 19px): scan (V12) | face (V14 глаза) | facecode (V14 глаза → код) | grid (V11 METAL GRID) | classic (шарик) | cortex (V7 CORTEX) | quantum (V8 QUANTUM) | globe (V9 GLOBE 3D) | goldorb (V19 GOLD ORB) | ds4 (Death Star D4 PULSE) | dstalk (D4 TALK — глаза) | ds8 (ACTOR TERMINAL — прямоугольник с глазами)
    "chat_indicator_migrated": False,  # внутр. флаг: однократная миграция старого дефолта индикатора dstalk -> rubikgd2
    "theme": "gold",           # тема акцента: gold (золото, по умолчанию) | metal (металлик)
    "mcp_auto_install": False,  # True = модель может ставить MCP без подтверждения в чате
    "chrome_cdp_enabled": False,  # CDP-браузер: видимое окно Chrome/Edge на компьютере (кнопка в Настройках → Общие)
    "chrome_cdp_url": "",         # пусто = авто (host.docker.internal → docker-шлюз → 127.0.0.1, порт 9222)
    "exa_api_key": "",
    "image_api_key": "",
    "image_api_url": "",
    "image_model": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "cron_tz": "",   # пусто = системный часовой пояс машины/контейнера (auto)
}


def _valid_tz(name: str) -> bool:
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(name)
        return True
    except Exception:
        return False


def _tz_from_localtime() -> str:
    """Имя зоны из /etc/localtime (симлинк или файл — поиск совпадения в /usr/share/zoneinfo)."""
    try:
        p = Path("/etc/localtime")
        if not p.exists():
            return ""
        if p.is_symlink():
            m = re.search(r"zoneinfo/(.+)$", os.path.realpath(str(p)))
            if m:
                return m.group(1)
        if not p.is_file():
            return ""
        data = p.read_bytes()
        root = Path("/usr/share/zoneinfo")
        if not root.is_dir():
            return ""
        for f in sorted(root.rglob("*")):
            if not f.is_file() or f.is_symlink():
                continue
            rel = f.relative_to(root).as_posix()
            if rel.startswith(("posix/", "right/")) or rel in ("posixrules", "localtime", "Factory"):
                continue
            try:
                if f.stat().st_size == len(data) and f.read_bytes() == data:
                    return rel
            except Exception:
                continue
    except Exception:
        pass
    return ""


_SYS_TZ_CACHE = {}


def system_tz_name() -> str:
    """Системный часовой пояс (IANA): TZ → /etc/timezone → /etc/localtime → UTC (с кэшем)."""
    env = (os.environ.get("TZ") or "").strip().lstrip(":")
    try:
        t = Path("/etc/timezone").read_text(encoding="utf-8").strip()
    except Exception:
        t = ""
    try:
        lp = Path("/etc/localtime")
        lst = lp.stat()
        loc_sig = (str(lp.resolve()), lst.st_size, lst.st_mtime_ns)
    except Exception:
        loc_sig = ("", 0, 0)
    key = (env, t, loc_sig)
    if key in _SYS_TZ_CACHE:
        return _SYS_TZ_CACHE[key]
    cands = []
    if env:
        cands.append(env)
    if t:
        cands.append(t)
    loc = _tz_from_localtime()
    if loc:
        cands.append(loc)
    out = "UTC"
    for c in cands:
        if c and _valid_tz(c):
            if c in ("Etc/UTC", "Etc/GMT", "GMT", "GMT0", "Etc/Universal", "Universal", "Zulu", "Etc/Zulu"):
                out = "UTC"
            else:
                out = c
            break
    _SYS_TZ_CACHE.clear()
    _SYS_TZ_CACHE[key] = out
    return out


def effective_cron_tz(cfg: dict = None) -> str:
    """Действующая зона расписания cron: из настроек; пусто/local/auto = системный пояс."""
    if cfg is None:
        try:
            cfg = load()
        except Exception:
            cfg = {}
    name = str((cfg or {}).get("cron_tz") or "").strip()
    if not name or name.lower() in ("auto", "local", "system"):
        return system_tz_name()
    return name if _valid_tz(name) else system_tz_name()


def load() -> dict:
    out = dict(DEFAULTS)
    if PATH.exists():
        try:
            data = json.loads(PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in DEFAULTS:
                    if k in data:
                        out[k] = data[k]
                # однократная миграция старых дефолтов индикатора (dstalk, rubikgd2) -> новый дефолт cube2gd
                if out.get("chat_indicator") in ("dstalk", "rubikgd2") and not data.get("chat_indicator_migrated"):
                    out["chat_indicator"] = DEFAULTS["chat_indicator"]
                # однократная миграция старых дефолтов лимита шагов -> 250, если пользователь не менял вручную:
                # 10 — дефолт v0.1.0–0.1.93, 30 — дефолт v0.1.94–0.1.171
                try:
                    if int(out.get("steps_limit") or 0) in (10, 30) and not data.get("steps_limit_migrated"):
                        out["steps_limit"] = DEFAULTS["steps_limit"]
                except Exception:
                    pass
        except Exception:
            pass
    return out


def save(patch: dict) -> dict:
    cur = load()
    if "auth_email" in patch:
        cur["auth_email"] = str(patch.get("auth_email") or "").strip()[:200]
    if "resend_api_key" in patch:
        cur["resend_api_key"] = str(patch.get("resend_api_key") or "").strip()[:200]
    if "system_prompt" in patch:
        cur["system_prompt"] = str(patch.get("system_prompt") or "")[:20000]
    if "prompt_extra" in patch:
        cur["prompt_extra"] = str(patch.get("prompt_extra") or "")[:4000]
    if "steps_limit" in patch:
        try:
            cur["steps_limit"] = max(30, min(500, int(patch["steps_limit"])))
            cur["steps_limit_migrated"] = True   # значение выбрано явно — миграцию дефолта больше не применяем
        except Exception:
            pass
    if "chat_indicator" in patch:
        _ci = str(patch.get("chat_indicator") or "")
        if _ci == "globe":
            _ci = "goldgrid"            # старый ключ Globe 3D (V9) -> Gold grid (V20)
        elif _ci == "rubik":
            _ci = "rubikgd"             # ключ из v0.1.139 -> кубик с гранями под рамку
        if _ci in ("scan", "face", "facecode", "grid", "classic", "cortex", "quantum",
                   "goldgrid", "rubiksv", "rubikgd", "rubiksv2", "rubikgd2",
                   "cube2sv", "cube2gd",
                   "goldorb", "ds4", "dstalk", "ds8"):
            cur["chat_indicator"] = _ci
        else:
            cur["chat_indicator"] = DEFAULTS["chat_indicator"]
        cur["chat_indicator_migrated"] = True   # выбор сделан явно — миграцию дефолта больше не применяем
    if "theme" in patch:
        _th = str(patch.get("theme") or "gold")
        cur["theme"] = _th if _th in ("gold", "metal") else "gold"
    if "max_tokens" in patch:
        try:
            cur["max_tokens"] = max(0, min(128000, int(patch["max_tokens"])))
        except Exception:
            pass
    if "timeout" in patch:
        try:
            cur["timeout"] = max(10, min(600, int(patch["timeout"])))
        except Exception:
            pass
    if "mode" in patch:
        cur["mode"] = "code" if str(patch.get("mode")) == "code" else "chat"
    if "approvals" in patch:
        cur["approvals"] = bool(patch.get("approvals"))
    if "workspace_only" in patch:
        cur["workspace_only"] = bool(patch.get("workspace_only"))
    if "isolate_shell" in patch:
        cur["isolate_shell"] = bool(patch.get("isolate_shell"))
    if "full_access" in patch:
        cur["full_access"] = bool(patch.get("full_access"))
    if "context_scope" in patch:
        cur["context_scope"] = "chat" if str(patch.get("context_scope")) == "chat" else "all"
    if "mcp_auto_install" in patch:
        cur["mcp_auto_install"] = bool(patch.get("mcp_auto_install"))
    if "chrome_cdp_enabled" in patch:
        cur["chrome_cdp_enabled"] = bool(patch.get("chrome_cdp_enabled"))
    if "chrome_cdp_url" in patch:
        _u = str(patch.get("chrome_cdp_url") or "").strip()[:300]
        if _u.lower().startswith("ws://"):
            _u = "http://" + _u[5:]
        elif _u.lower().startswith("wss://"):
            _u = "https://" + _u[6:]
        elif _u and "://" not in _u:
            _u = "http://" + _u
        cur["chrome_cdp_url"] = _u
    if "context_limit" in patch:
        v = patch.get("context_limit")
        if str(v) == "-1" or str(v).lower() == "full":
            cur["context_limit"] = -1
        else:
            try:
                cur["context_limit"] = max(0, min(1000000, int(v)))
            except Exception:
                pass
    if "compact_batch" in patch:
        try:
            cur["compact_batch"] = max(16, min(100000, int(patch.get("compact_batch"))))
        except Exception:
            pass
    if "autoread" in patch:
        try:
            _ar = float(patch.get("autoread"))
        except Exception:
            _ar = 1.0
        cur["autoread"] = _ar if _ar in (0.0, 1.0, 1.5, 2.0, 3.0, 4.0) else 1
    if "field_glow" in patch:
        cur["field_glow"] = bool(patch.get("field_glow"))
    if "image_api_key" in patch:
        cur["image_api_key"] = str(patch.get("image_api_key") or "").strip()[:200]
    if "image_api_url" in patch:
        cur["image_api_url"] = str(patch.get("image_api_url") or "").strip()[:300]
    if "image_model" in patch:
        cur["image_model"] = str(patch.get("image_model") or "").strip()[:100]
    if "exa_api_key" in patch:
        cur["exa_api_key"] = str(patch.get("exa_api_key") or "").strip()[:200]
    if "telegram_bot_token" in patch:
        cur["telegram_bot_token"] = str(patch.get("telegram_bot_token") or "").strip()[:200]
    if "telegram_chat_id" in patch:
        cur["telegram_chat_id"] = str(patch.get("telegram_chat_id") or "").strip()[:100]
    if "cron_tz" in patch:
        tz = str(patch.get("cron_tz") or "").strip()[:64]
        if not tz or tz.lower() in ("auto", "local", "system"):
            cur["cron_tz"] = ""
        elif _valid_tz(tz):
            cur["cron_tz"] = tz
        else:
            cur["cron_tz"] = ""
    if "tools_disabled" in patch and isinstance(patch["tools_disabled"], list):
        cur["tools_disabled"] = [str(x) for x in patch["tools_disabled"]][:200]
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(PATH)
    return cur
