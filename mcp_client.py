#!/usr/bin/env python3
"""mcp_client.py — поддержка MCP-серверов (Model Context Protocol) для AI Agent Terminal.

Транспорты: stdio (JSON-RPC 2.0, newline-delimited) и HTTP (streamable HTTP, JSON / SSE).
Инструменты подключённых серверов становятся отдельными инструментами модели:
    mcp_<сервер>_<тул>   (напр. mcp_pionex_get_balance)
Они НЕ добавляются в встроенную таблицу TOOLS — показываются в Настройках → MCP
и в системном промпте отдельным блоком «MCP-ИНСТРУМЕНТЫ».
"""

import atexit
import base64
import json
import os
import queue
import re
import shlex
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

BASE_DIR = Path(__file__).parent.resolve()
DATA = BASE_DIR / "data"
MCP_FILE = DATA / "mcp.json"
CACHE_FILE = DATA / "mcp_tools_cache.json"
WORKSPACE_DIR = BASE_DIR / "workspace"

NET_CAP = 2_000_000        # байт: максимум, сколько читаем из сетевого ответа


def read_capped(resp, cap: int = NET_CAP) -> bytes:
    """Прочитать из HTTP-ответа не больше cap байт (вместо безлимитного resp.read())."""
    return resp.read(cap)


PROTO = "2025-06-18"
INIT_TIMEOUT = 40
CALL_TIMEOUT = 60
MAX_RESULT = 8000
MASK = "••••••••"


# ----------------------------------------------------------------------------
# Конфиг data/mcp.json
# ----------------------------------------------------------------------------

def _load_raw() -> dict:
    if not MCP_FILE.exists():
        return {"servers": []}
    try:
        obj = json.loads(MCP_FILE.read_text(encoding="utf-8"))
        if isinstance(obj, dict) and isinstance(obj.get("servers"), list):
            return obj
    except Exception:
        pass
    return {"servers": []}


def _save_raw(obj: dict):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = MCP_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    tmp.replace(MCP_FILE)


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s or ("mcp-" + str(int(time.time())))


def _arg_list(v):
    if isinstance(v, list):
        return [str(x) for x in v if str(x) != ""]
    if isinstance(v, str):
        return [x for x in v.splitlines() if x.strip()]
    return []


def _resolve_masked(d: dict, existing: dict) -> dict:
    """Значения MASK в env/headers заменяем на сохранённые у existing."""
    out = dict(d or {})
    ex = existing or {}
    for field in ("env", "headers"):
        src = out.get(field)
        if not isinstance(src, dict):
            src = {}
        old = ex.get(field) or {}
        fixed = {}
        for k, v in src.items():
            k = str(k)
            if not k:
                continue
            v = "" if v is None else str(v)
            if v == MASK and k in old:
                fixed[k] = old[k]
            else:
                fixed[k] = v
        out[field] = fixed
    return out


def list_servers(masked: bool = True) -> dict:
    obj = _load_raw()
    reg = get_registry()
    info = reg.get("servers") or {}
    tools_all = reg.get("tools") or []
    out = []
    for s in obj.get("servers", []):
        sid = s.get("id") or ""
        disabled_tools = set(s.get("disabled_tools") or [])
        entry = {
            "id": sid,
            "name": s.get("name") or sid,
            "enabled": bool(s.get("enabled", True)),
            "transport": s.get("transport") or "stdio",
            "command": s.get("command") or "",
            "args": list(s.get("args") or []),
            "url": s.get("url") or "",
            "env": {},
            "headers": {},
            "tools": [],
            "error": (info.get(sid) or {}).get("error") or "",
            "icon": str(s.get("icon") or "")[:32],
        }
        for field in ("env", "headers"):
            for k, v in (s.get(field) or {}).items():
                entry[field][str(k)] = (MASK if (masked and v) else str(v or ""))
        for t in tools_all:
            if t.get("server") == sid:
                entry["tools"].append({
                    "name": t.get("name"), "tool": t.get("tool"),
                    "description": t.get("description") or "", "args": t.get("args") or "",
                    "disabled": (t.get("tool") in disabled_tools) or bool(t.get("disabled")),
                })
        out.append(entry)
    return {"servers": out, "updated": reg.get("updated") or 0}


def save_server(data: dict) -> dict:
    name = (data.get("name") or "").strip()
    sid = (data.get("id") or "").strip() or _slug(name)
    transport = "http" if str(data.get("transport") or "").lower() == "http" else "stdio"
    command = (data.get("command") or "").strip()
    args = _arg_list(data.get("args"))
    url = (data.get("url") or "").strip()
    if not name:
        return {"ok": False, "error": "нужно название", "error_code": "need_name"}
    if transport == "stdio" and not command:
        return {"ok": False, "error": "для stdio нужна команда", "error_code": "need_command"}
    if transport == "http" and not url.startswith(("http://", "https://")):
        return {"ok": False, "error": "для HTTP нужен URL http(s)://", "error_code": "need_url"}
    obj = _load_raw()
    servers = obj.setdefault("servers", [])
    existing = next((s for s in servers if s.get("id") == sid), None)
    d = dict(data)
    d["id"] = sid
    d["env"] = d.get("env") if isinstance(d.get("env"), dict) else {}
    d["headers"] = d.get("headers") if isinstance(d.get("headers"), dict) else {}
    d = _resolve_masked(d, existing)
    rec = {
        "id": sid,
        "name": name,
        "enabled": bool(data.get("enabled", True)) if existing is None else bool(data.get("enabled", existing.get("enabled", True))),
        "transport": transport,
        "command": command,
        "args": args,
        "url": url,
        "env": d["env"],
        "headers": d["headers"],
        "disabled_tools": list((existing or {}).get("disabled_tools") or []),
        "icon": str((data.get("icon") if data.get("icon") is not None else ((existing or {}).get("icon") or "")) or "")[:32],
    }
    if existing is not None:
        existing.update(rec)
    else:
        servers.append(rec)
    _save_raw(obj)
    _drop_session(sid)
    refresh_registry()
    return {"ok": True, "id": sid}


def delete_server(sid: str) -> dict:
    sid = (sid or "").strip()
    if not sid:
        return {"ok": False, "error": "нет id", "error_code": "need_id"}
    obj = _load_raw()
    before = len(obj.get("servers", []))
    obj["servers"] = [s for s in obj.get("servers", []) if s.get("id") != sid]
    if len(obj["servers"]) == before:
        return {"ok": False, "error": "сервер не найден", "error_code": "server_not_found"}
    _save_raw(obj)
    _drop_session(sid)
    refresh_registry()
    return {"ok": True}


def toggle_server(sid: str, enabled: bool) -> dict:
    sid = (sid or "").strip()
    obj = _load_raw()
    found = False
    for s in obj.get("servers", []):
        if s.get("id") == sid:
            s["enabled"] = bool(enabled)
            found = True
            break
    if not found:
        return {"ok": False, "error": "сервер не найден", "error_code": "server_not_found"}
    _save_raw(obj)
    if not enabled:
        _drop_session(sid)
    refresh_registry()
    return {"ok": True, "id": sid, "enabled": bool(enabled)}


# ----------------------------------------------------------------------------
# Запуск процесса: sandbox-пользователь (если включена изоляция shell)
# ----------------------------------------------------------------------------

def _sandbox_argv_env(argv, extra_env=None):
    import settings as _st
    cfg = _st.load()
    full = bool(cfg.get("full_access", False))
    iso = bool(cfg.get("isolate_shell", True)) and not full
    base_env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    env = dict(base_env)
    # переменные из env сервера (ключи и т.п.): в окружение процесса и отдельно для `env K=V`
    extra = []
    for k, v in (extra_env or {}).items():
        if k:
            env[str(k)] = str(v)
            extra.append("%s=%s" % (str(k), str(v)))
    if iso and os.name == "posix":
        user = os.environ.get("SANDBOX_USER", "sandbox")
        import pwd
        try:
            ent = pwd.getpwnam(user)
        except Exception:
            raise RuntimeError(f"изоляция shell включена, но пользователь {user} не создан — выключи изоляцию или используй Docker-образ")
        try:
            r = subprocess.run(["sudo", "-n", "-u", user, "true"], capture_output=True, timeout=10)
            if r.returncode != 0:
                raise RuntimeError("sandbox недоступен: " + (r.stderr or b"").decode("utf-8", "replace").strip()[:160])
        except FileNotFoundError:
            raise RuntimeError("изоляция shell включена, но sudo не установлен")
        env["HOME"] = ent.pw_dir
        env["USER"] = user
        env["LOGNAME"] = user
        # sudo сбрасывает окружение (env_reset) — переменные из env сервера передаём явно через `env K=V`
        full_argv = ["sudo", "-n", "-H", "-u", user, "--"] + (["env"] + extra if extra else []) + list(argv)
    else:
        env["HOME"] = os.path.expanduser("~")
        full_argv = list(argv)
    return full_argv, env


# Playwright MCP limits every action (including browser_type with slowly=true) to 5 s by default
# (--timeout-action / PLAYWRIGHT_MCP_TIMEOUT_ACTION). A long character-by-character tweet takes ~10 s,
# so the call timed out mid-typing and the text in the field got duplicated / glued together.
# Raise the action timeout to 60 s for any @playwright/mcp stdio server unless the server sets its own.
PLAYWRIGHT_ACTION_TIMEOUT_MS = "60000"


def _is_playwright_mcp(argv) -> bool:
    joined = " ".join(str(x) for x in (argv or [])).lower()
    return ("@playwright/mcp" in joined) or ("playwright-mcp" in joined) or ("playwright/mcp" in joined)


def _mcp_extra_env(argv, extra_env=None) -> dict:
    """env сервера + значения по умолчанию для Playwright MCP: таймаут действия 60 с."""
    env = dict(extra_env or {})
    args = [str(x) for x in (argv or [])]
    if _is_playwright_mcp(args):
        low = " ".join(args).lower()
        if "PLAYWRIGHT_MCP_TIMEOUT_ACTION" not in env and "--timeout-action" not in low:
            env["PLAYWRIGHT_MCP_TIMEOUT_ACTION"] = PLAYWRIGHT_ACTION_TIMEOUT_MS
    return env


# ----------------------------------------------------------------------------
# STDIO сессия
# ----------------------------------------------------------------------------

class StdioSession:
    def __init__(self, srv: dict):
        self.srv = srv
        self.proc = None
        self.pgid = None            # id группы процессов (start_new_session): убиваем всю группу, а не только sudo/npx
        self.q = queue.Queue()
        self.err = []
        self.lock = threading.Lock()
        self.next_id = 0
        self._waiters = {}          # rid -> queue.Queue (per-request ответы: параллельные вызовы не перехватывают чужой id)
        self._waiters_lock = threading.Lock()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        cmd = (self.srv.get("command") or "").strip()
        if not cmd:
            raise RuntimeError("не задана команда")
        argv = [cmd] + [str(a) for a in (self.srv.get("args") or [])]
        argv, env = _sandbox_argv_env(argv, _mcp_extra_env(argv, self.srv.get("env")))
        try:
            self.proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=str(WORKSPACE_DIR), env=env, bufsize=0,
                start_new_session=True,   # своя группа процессов: потомки (sudo → npx → node) убиваются вместе с ней
            )
        except Exception:
            self.proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=str(WORKSPACE_DIR), env=env, bufsize=0,
            )
        try:
            self.pgid = os.getpgid(self.proc.pid)
        except Exception:
            self.pgid = None
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._err_reader, daemon=True).start()
        self.request("initialize", {
            "protocolVersion": PROTO,
            "capabilities": {},
            "clientInfo": {"name": "ai-agent-terminal", "version": "1.0"},
        }, timeout=INIT_TIMEOUT)
        self.notify("notifications/initialized", {})

    def _reader(self):
        try:
            for line in iter(self.proc.stdout.readline, b""):
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except Exception:
                    continue
                if isinstance(msg, dict) and msg.get("id") is not None:
                    with self._waiters_lock:
                        _w = self._waiters.get(msg.get("id"))
                    if _w is not None:
                        _w.put(msg)
                        continue
                self.q.put(msg)
        except Exception:
            pass

    def _err_reader(self):
        try:
            for line in iter(self.proc.stderr.readline, b""):
                self.err.append(line.decode("utf-8", "replace").rstrip())
                if len(self.err) > 50:
                    self.err = self.err[-50:]
        except Exception:
            pass

    def _send(self, obj):
        if not self.alive():
            tail = " | ".join(self.err[-4:])[:300]
            raise RuntimeError("MCP-процесс не запущен/завершился" + ((" — " + tail) if tail else ""))
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(self, method, params=None, timeout=30):
        # per-request очередь: ответ приходит ровно тому, кто спросил (параллельные вызовы не воруют чужой id)
        waiter = queue.Queue()
        with self.lock:
            self.next_id += 1
            rid = self.next_id
            with self._waiters_lock:
                self._waiters[rid] = waiter
            try:
                self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
            except Exception:
                with self._waiters_lock:
                    self._waiters.pop(rid, None)
                raise
        try:
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    msg = waiter.get(timeout=max(0.05, deadline - time.time()))
                except queue.Empty:
                    break
                if isinstance(msg, dict) and msg.get("id") == rid:
                    if "error" in msg:
                        err = msg.get("error")
                        if isinstance(err, dict):
                            raise RuntimeError(str(err.get("message") or err))
                        raise RuntimeError(str(err))
                    return msg.get("result") or {}
            tail = " | ".join(self.err[-5:])[:300]
            raise RuntimeError(f"MCP timeout: {method}" + ((" — " + tail) if tail else ""))
        finally:
            with self._waiters_lock:
                self._waiters.pop(rid, None)

    def _kill_group(self, sig):
        """Сигнал всей группе процессов MCP-сервера.

        При изоляции команда запускается как `sudo -n -H -u sandbox -- npx ...`, и self.proc — это sudo.
        terminate() убивал только sudo, а дочерние node (playwright-mcp) оставались сиротами и висели
        часами, съедая память. Группа создаётся через start_new_session=True, поэтому убиваем её целиком.
        """
        if not self.pgid:
            return False
        try:
            os.killpg(self.pgid, sig)
            return True
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        except Exception:
            pass
        # процессы группы принадлежат другому пользователю (sandbox) — добиваем через sudo
        try:
            flag = "-KILL" if sig == getattr(signal, "SIGKILL", None) else "-TERM"
            subprocess.run(["sudo", "-n", "kill", flag, "--", "-%d" % self.pgid],
                           capture_output=True, timeout=5)
            return True
        except Exception:
            return False

    def close(self):
        try:
            if self.proc is None:
                return
            if self.proc.poll() is None:
                # вежливо: закрыть stdin (MCP stdio-серверы обычно завершаются сами) и SIGTERM
                try:
                    self.proc.stdin.close()
                except Exception:
                    pass
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=2)
                except Exception:
                    pass
                if self.proc.poll() is None:
                    self._kill_group(signal.SIGTERM)
                    deadline = time.time() + 2
                    while time.time() < deadline and self.proc.poll() is None:
                        time.sleep(0.05)
                if self.proc.poll() is None:
                    self._kill_group(getattr(signal, "SIGKILL", signal.SIGTERM))
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
            # даже если лидер группы уже вышел, его потомки могли остаться — добиваем группу
            self._kill_group(getattr(signal, "SIGKILL", signal.SIGTERM))
        except Exception:
            pass
        finally:
            self.pgid = None


# ----------------------------------------------------------------------------
# HTTP (streamable HTTP) сессия
# ----------------------------------------------------------------------------

class HttpSession:
    def __init__(self, srv: dict):
        self.srv = srv
        self.session_id = None
        self.next_id = 0
        self.lock = threading.Lock()

    def alive(self) -> bool:
        return True

    def _headers(self):
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "AI-Agent-Terminal/1.0",
        }
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        for k, v in (self.srv.get("headers") or {}).items():
            if k:
                h[str(k)] = str(v)
        return h

    def _post(self, body, timeout=30):
        url = (self.srv.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise RuntimeError("не задан URL")
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     headers=self._headers(), method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
            if sid:
                self.session_id = sid
            raw = read_capped(resp).decode("utf-8", "replace")
            ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/event-stream" in ctype or raw.lstrip().startswith("data:"):
            out = []
            for line in raw.splitlines():
                if line.startswith("data:"):
                    try:
                        out.append(json.loads(line[5:].strip()))
                    except Exception:
                        pass
            return out
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else [data]
        except Exception:
            return []

    def start(self):
        self.request("initialize", {
            "protocolVersion": PROTO,
            "capabilities": {},
            "clientInfo": {"name": "ai-agent-terminal", "version": "1.0"},
        }, timeout=INIT_TIMEOUT)
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, timeout=10)
        except Exception:
            pass

    def notify(self, method, params):
        self._post({"jsonrpc": "2.0", "method": method, "params": params or {}}, timeout=10)

    def request(self, method, params=None, timeout=30):
        with self.lock:
            self.next_id += 1
            rid = self.next_id
        msgs = self._post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}, timeout=timeout)
        for m in msgs:
            if isinstance(m, dict) and m.get("id") == rid:
                if "error" in m:
                    err = m.get("error")
                    if isinstance(err, dict):
                        raise RuntimeError(str(err.get("message") or err))
                    raise RuntimeError(str(err))
                return m.get("result") or {}
        raise RuntimeError("MCP HTTP: нет ответа на " + method)

    def close(self):
        pass


# ----------------------------------------------------------------------------
# Менеджер сессий и реестр инструментов
# ----------------------------------------------------------------------------

_sessions = {}
_sessions_lock = threading.Lock()
_registry = None
_registry_lock = threading.Lock()


def _drop_session(sid: str):
    with _sessions_lock:
        sess = _sessions.pop(sid, None)
    if sess:
        try:
            sess.close()
        except Exception:
            pass


def _close_all_sessions():
    """Закрыть все MCP-процессы при выходе приложения (иначе они остаются сиротами)."""
    for sid in list(_sessions.keys()):
        _drop_session(sid)


atexit.register(_close_all_sessions)


def _get_session(srv: dict):
    sid = srv.get("id") or ""
    with _sessions_lock:
        sess = _sessions.get(sid)
        if sess and sess.alive():
            return sess
        if sess:
            try:
                sess.close()
            except Exception:
                pass
        if (srv.get("transport") or "stdio").lower() == "http":
            sess = HttpSession(srv)
        else:
            sess = StdioSession(srv)
        sess.start()
        _sessions[sid] = sess
        return sess


def _tool_prefixed(server_id: str, tool_name: str) -> str:
    sid = re.sub(r"[^a-zA-Z0-9]+", "_", server_id or "").strip("_")[:24] or "srv"
    tn = re.sub(r"[^a-zA-Z0-9]+", "_", tool_name or "").strip("_")[:52] or "tool"
    return f"mcp_{sid}_{tn}"


def _schema_args_hint(schema) -> str:
    if not isinstance(schema, dict):
        return "{...}"
    props = schema.get("properties") or {}
    if not isinstance(props, dict) or not props:
        return "{}"
    req = set(schema.get("required") or [])
    parts = []
    for k, v in list(props.items())[:24]:
        v = v if isinstance(v, dict) else {}
        t = v.get("type") or "any"
        if isinstance(t, list):
            t = "|".join(str(x) for x in t)
        enum = v.get("enum")
        if isinstance(enum, list) and enum:
            ev = "|".join(str(x) for x in enum[:12])
            t = ev if t in ("any", "string") else (t + ":" + ev)
        desc = (v.get("description") or "")
        mark = "*" if k in req else "?"
        parts.append(f"{k}: {t}{mark}" + ((" — " + desc[:100]) if desc else ""))
    return "{" + ", ".join(parts) + "}"


def _fetch_tools(srv: dict):
    sess = _get_session(srv)
    res = sess.request("tools/list", {}, timeout=INIT_TIMEOUT + 10)
    return res.get("tools") or []


def _cache_save(obj: dict):
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def refresh_registry() -> dict:
    """Опросить все включённые MCP-серверы, собрать список инструментов и сохранить кэш."""
    global _registry
    servers = [s for s in _load_raw().get("servers", []) if s.get("enabled", True)]
    tools_out = []
    info = {}
    for srv in servers:
        sid = srv.get("id") or ""
        name = srv.get("name") or sid
        if not sid:
            continue
        try:
            tools = _fetch_tools(srv)
            disabled_names = set(srv.get("disabled_tools") or [])
            for t in tools:
                tname = t.get("name") or ""
                if not tname:
                    continue
                tools_out.append({
                    "name": _tool_prefixed(sid, tname),
                    "server": sid,
                    "server_name": name,
                    "tool": tname,
                    "description": (t.get("description") or "")[:600],
                    "args": _schema_args_hint(t.get("inputSchema") or {}),
                    "disabled": tname in disabled_names,
                })
            info[sid] = {"ok": True, "count": len(tools)}
        except Exception as e:
            info[sid] = {"ok": False, "error": str(e)[:300]}
            _drop_session(sid)
    obj = {"updated": time.time(), "servers": info, "tools": tools_out}
    with _registry_lock:
        _registry = obj
    _cache_save(obj)
    return obj


def get_registry(refresh: bool = False) -> dict:
    global _registry
    need = bool(refresh)
    with _registry_lock:
        if _registry is None:
            try:
                _registry = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
                if not isinstance(_registry, dict):
                    _registry = {"tools": [], "servers": {}, "updated": 0}
            except Exception:
                _registry = {"tools": [], "servers": {}, "updated": 0}
            if not _registry.get("tools") and any(s.get("enabled", True) for s in _load_raw().get("servers", [])):
                need = True
        if not need:
            return _registry
    return refresh_registry()


def _save_mcp_image(data_b64: str, mime: str):
    """Сохранить base64-картинку из MCP в workspace/uploads и вернуть markdown-ссылку."""
    try:
        raw = base64.b64decode(data_b64)
        if not raw:
            return None
        mime = (mime or "image/png").lower()
        ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg",
               "image/webp": ".webp", "image/gif": ".gif", "image/bmp": ".bmp"}.get(mime, ".png")
        up = WORKSPACE_DIR / "uploads"
        up.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(up, 0o2775)
        except Exception:
            pass
        name = "mcp_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6] + ext
        p = up / name
        p.write_bytes(raw)
        try:
            os.chmod(p, 0o664)
        except Exception:
            pass
        rel = "uploads/" + name
        return "![MCP image](/api/files/raw?path=" + urllib.parse.quote(rel) + ")"
    except Exception:
        return None


def _format_result(res) -> str:
    if not isinstance(res, dict):
        return str(res)[:MAX_RESULT]
    parts = []
    for c in (res.get("content") or []):
        if not isinstance(c, dict):
            continue
        t = c.get("type")
        if t == "text":
            parts.append(str(c.get("text") or ""))
        elif t == "image":
            data = c.get("data") or ""
            md = _save_mcp_image(data, c.get("mimeType") or "image/png")
            parts.append(md or f"[image {c.get('mimeType') or ''}; base64 {len(str(data))} символов]")
        elif t == "resource":
            r = c.get("resource") or {}
            parts.append(str(r.get("text") or f"[resource {r.get('uri', '')}]"))
        elif t == "resource_link":
            parts.append(f"[resource {c.get('uri', '')}]")
        else:
            parts.append(json.dumps(c, ensure_ascii=False)[:400])
    if not parts and res.get("structuredContent") is not None:
        parts.append(json.dumps(res.get("structuredContent"), ensure_ascii=False))
    txt = "\n".join(p for p in parts if p).strip()
    # Fallback: если инструмент вернул только ссылку на файл-картинку в workspace
    # (например Playwright MCP с параметром filename), прикрепляем её как markdown-картинку.
    if txt and "![MCP image]" not in txt and "![MCP image]" not in json.dumps(parts, ensure_ascii=False):
        try:
            ws = WORKSPACE_DIR.resolve()
            for _m in re.finditer(r"\]\((?:\./)?([^)\s]+\.(?:png|jpe?g|webp|gif|bmp))\)", txt, re.I):
                _rel = _m.group(1).lstrip("./")
                _cand = (ws / _rel).resolve()
                if str(_cand).startswith(str(ws)) and _cand.is_file():
                    _rel2 = "uploads/" + _cand.name
                    _dst = ws / "uploads" / _cand.name
                    if _cand != _dst:
                        _dst.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            _dst.write_bytes(_cand.read_bytes())
                            os.chmod(_dst, 0o664)
                        except Exception:
                            _rel2 = str(_cand.relative_to(ws)).replace("\\", "/")
                    txt = txt + "\n![MCP image](/api/files/raw?path=" + urllib.parse.quote(_rel2) + ")"
                    break
        except Exception:
            pass
    if res.get("isError"):
        txt = "ОШИБКА MCP: " + (txt or "ошибка инструмента")
    if len(txt) > MAX_RESULT:
        txt = txt[:MAX_RESULT] + "\n... [обрезано]"
    return txt or "(пустой ответ MCP)"


def call_tool(server_id: str, tool_name: str, args: dict, timeout: int = None) -> str:
    srv = next((s for s in _load_raw().get("servers", []) if s.get("id") == server_id), None)
    if not srv:
        return f"ОШИБКА MCP: сервер «{server_id}» не найден"
    if not srv.get("enabled", True):
        return f"ОШИБКА MCP: сервер «{srv.get('name') or server_id}» выключен в настройках"
    try:
        sess = _get_session(srv)
        res = sess.request("tools/call", {"name": tool_name, "arguments": args or {}}, timeout=(int(timeout) if timeout else CALL_TIMEOUT))
        return _format_result(res)
    except Exception as e:
        _drop_session(server_id)
        return f"ОШИБКА MCP ({srv.get('name') or server_id}): {e}"


def call_tool_by_name(prefixed: str, args: dict, timeout: int = None) -> str:
    reg = get_registry()
    entry = next((t for t in (reg.get("tools") or []) if t.get("name") == prefixed), None)
    if not entry:
        reg = get_registry(refresh=True)
        entry = next((t for t in (reg.get("tools") or []) if t.get("name") == prefixed), None)
    if not entry:
        return f"ОШИБКА MCP: инструмент «{prefixed}» не найден среди подключённых MCP-серверов"
    if entry.get("disabled"):
        return f"ОШИБКА MCP: инструмент «{prefixed}» отключён в настройках MCP"
    return call_tool(entry.get("server") or "", entry.get("tool") or "", args if isinstance(args, dict) else {}, timeout=timeout)


def toggle_tool(sid: str, tool_name: str, enabled: bool) -> dict:
    """Включить/выключить отдельный инструмент MCP-сервера."""
    sid = (sid or "").strip()
    tool_name = (tool_name or "").strip()
    if not sid or not tool_name:
        return {"ok": False, "error": "нужны id и tool", "error_code": "need_id_tool"}
    obj = _load_raw()
    found = None
    for s in obj.get("servers", []):
        if s.get("id") == sid:
            found = s
            break
    if not found:
        return {"ok": False, "error": "сервер не найден", "error_code": "server_not_found"}
    dis = set(found.get("disabled_tools") or [])
    if enabled:
        dis.discard(tool_name)
    else:
        dis.add(tool_name)
    found["disabled_tools"] = sorted(dis)
    _save_raw(obj)
    refresh_registry()
    return {"ok": True, "id": sid, "tool": tool_name, "enabled": bool(enabled)}


# ----------------------------------------------------------------------------
# Предложение MCP-сервера моделью → подтверждение пользователем в чате
# ----------------------------------------------------------------------------

_pending = {}
_pending_lock = threading.Lock()
PENDING_TTL = 3600


def _clean_reason(value, limit: int = 600) -> str:
    """Однострочный reason для карточки: без обрыва посреди слова (многоточие в конце)."""
    s = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(s) <= limit:
        return s
    cut = s[:limit]
    sp = cut.rfind(" ")
    if sp >= max(40, limit // 2):
        cut = cut[:sp]
    cut = cut.rstrip(" ,.;:—-–()[]{}\"'«»")
    return cut + "…"


def _prune_pending():
    now = time.time()
    with _pending_lock:
        for pid in list(_pending.keys()):
            p = _pending[pid]
            if now - p.get("created", 0) > PENDING_TTL:
                _pending.pop(pid, None)


def proposal_public(p: dict) -> dict:
    s = p.get("config") or {}
    action = p.get("action") or "install"
    out = {
        "id": p.get("id"),
        "action": action,
        "name": s.get("name") or p.get("name") or "",
        "transport": s.get("transport") or "stdio",
        "command": s.get("command") or "",
        "args": list(s.get("args") or []),
        "url": s.get("url") or "",
        "env_keys": sorted((s.get("env") or {}).keys()),
        "header_keys": sorted((s.get("headers") or {}).keys()),
        "reason": p.get("reason") or "",
        "update": bool(p.get("update")),
    }
    if action == "remove":
        out["server_id"] = p.get("server_id") or ""
        out["tool_count"] = int(p.get("tool_count") or 0)
    return out


def _find_server(name_or_id: str):
    key = (name_or_id or "").strip().lower()
    if not key:
        return None
    for s in _load_raw().get("servers", []):
        if str(s.get("id") or "").lower() == key or str(s.get("name") or "").lower() == key or _slug(s.get("name") or "") == key:
            return s
    return None


def propose_remove_mcp(args: dict) -> dict:
    """Модель предлагает удалить MCP-сервер. Удаление — только после подтверждения в чате (всегда)."""
    data = dict(args or {})
    key = str(data.get("name") or data.get("id") or data.get("server") or "").strip()
    if not key:
        return {"text": "ОШИБКА: укажи name или id MCP-сервера для удаления", "proposal": None}
    srv = _find_server(key)
    if not srv:
        servers = _load_raw().get("servers", [])
        if not servers:
            return {"text": "ОШИБКА: MCP-серверы не подключены — удалять нечего.", "proposal": None}
        avail = ", ".join(f"{s.get('name') or s.get('id')} (id: {s.get('id')})" for s in servers)
        return {"text": f"ОШИБКА: MCP-сервер «{key}» не найден. Подключённые серверы: {avail}.", "proposal": None}
    sid = srv.get("id") or ""
    reg = get_registry()
    tools = [t.get("name") for t in (reg.get("tools") or []) if t.get("server") == sid]
    _prune_pending()
    pid = uuid.uuid4().hex[:10]
    p = {
        "id": pid,
        "action": "remove",
        "server_id": sid,
        "name": srv.get("name") or sid,
        "tool_count": len(tools),
        "config": {"name": srv.get("name") or sid, "transport": srv.get("transport") or "stdio", "id": sid},
        "reason": _clean_reason(data.get("reason")),
        "created": time.time(),
        "status": "pending",
        "announced": False,
    }
    with _pending_lock:
        _pending[pid] = p
    text = (f"ОЖИДАЕТ ПОДТВЕРЖДЕНИЯ ПОЛЬЗОВАТЕЛЯ: в чат отправлена карточка удаления MCP-сервера «{p['name']}» "
            f"(инструментов: {len(tools)}). Сервер ещё НЕ удалён и его инструменты пока доступны. "
            "НЕ говори, что сервер уже удалён — попроси пользователя нажать «Удалить» в карточке в чате.")
    return {"text": text, "proposal": proposal_public(p)}


def propose_mcp(args: dict) -> dict:
    """Модель предлагает подключить MCP-сервер. Без подтверждения НЕ запускает (если выкл. автоустановка)."""
    data = dict(args or {})
    preset_id = str(data.get("preset") or data.get("preset_id") or "").strip()
    cfg = {}
    if preset_id:
        pr = next((x for x in presets() if x["id"].lower() == preset_id.lower() or x["name"].lower() == preset_id.lower()), None)
        if not pr:
            names = ", ".join(x["id"] for x in presets())
            return {"text": f"ОШИБКА: неизвестный пресет «{preset_id}». Доступные пресеты: {names}. Можно передать свои поля name/transport/command/args/url.", "proposal": None, "installed": False}
        cfg = {"name": pr["name"], "transport": pr["transport"], "command": pr.get("command") or "",
               "args": list(pr.get("args") or []), "url": pr.get("url") or ""}
    for f in ("name", "transport", "command", "url"):
        if data.get(f):
            cfg[f] = str(data.get(f)).strip()
    if data.get("args") is not None:
        cfg["args"] = _arg_list(data.get("args"))
    cfg["env"] = data.get("env") if isinstance(data.get("env"), dict) else (cfg.get("env") or {})
    cfg["headers"] = data.get("headers") if isinstance(data.get("headers"), dict) else (cfg.get("headers") or {})
    tr = str(cfg.get("transport") or "").lower()
    if tr not in ("stdio", "http"):
        tr = "http" if str(cfg.get("url") or "").startswith(("http://", "https://")) else "stdio"
    cfg["transport"] = tr
    cfg["name"] = (cfg.get("name") or "").strip() or "MCP"
    if tr == "stdio" and not (cfg.get("command") or "").strip():
        return {"text": "ОШИБКА: для stdio нужна команда command (или укажи preset)", "proposal": None, "installed": False}
    if tr == "http" and not str(cfg.get("url") or "").startswith(("http://", "https://")):
        return {"text": "ОШИБКА: для HTTP нужен url http(s):// (или укажи preset)", "proposal": None, "installed": False}
    existing = next((s for s in _load_raw().get("servers", [])
                     if s.get("id") == _slug(cfg["name"]) or s.get("name") == cfg["name"]), None)
    cfg["id"] = existing.get("id") if existing else _slug(cfg["name"])
    try:
        import settings as _st
        auto = bool(_st.load().get("mcp_auto_install", False))
    except Exception:
        auto = False
    if auto:
        res = save_server(cfg)
        if not res.get("ok"):
            return {"text": "ОШИБКА: " + str(res.get("error")), "proposal": None, "installed": False}
        reg = get_registry()
        tools = [t["name"] for t in (reg.get("tools") or []) if t.get("server") == cfg["id"] and not t.get("disabled")]
        return {"text": f"OK: MCP-сервер «{cfg['name']}» подключён (автоустановка без подтверждения). Инструменты ({len(tools)}): {', '.join(tools) or 'нет'}. Можно вызывать их по именам.",
                "proposal": None, "installed": True, "id": cfg["id"]}
    _prune_pending()
    pid = uuid.uuid4().hex[:10]
    p = {"id": pid, "action": "install", "config": cfg, "reason": _clean_reason(data.get("reason")),
         "update": bool(existing), "created": time.time(), "status": "pending", "announced": False}
    with _pending_lock:
        _pending[pid] = p
    desc = (f"{cfg['command']} " + " ".join(cfg.get("args") or [])).strip() if tr == "stdio" else cfg["url"]
    text = (f"ОЖИДАЕТ ПОДТВЕРЖДЕНИЯ ПОЛЬЗОВАТЕЛЯ: в чат отправлена карточка подключения MCP-сервера «{cfg['name']}» ({tr}: {desc}). "
            "Сервер ещё НЕ подключён и НЕ запущен. НЕ утверждай, что он уже работает — попроси пользователя нажать «Подключить» в карточке в чате. "
            "После подтверждения инструменты mcp_<сервер>_* появятся автоматически.")
    return {"text": text, "proposal": proposal_public(p), "installed": False, "id": cfg["id"]}


def take_unannounced_proposal():
    with _pending_lock:
        for pid, p in list(_pending.items()):
            if p.get("status") == "pending" and not p.get("announced"):
                p["announced"] = True
                return proposal_public(p)
    return None


def confirm_proposal(pid: str, accept: bool) -> dict:
    pid = (pid or "").strip()
    with _pending_lock:
        p = _pending.get(pid)
        if not p:
            return {"ok": False, "error": "заявка не найдена или устарела", "error_code": "proposal_not_found"}
        if p.get("status") != "pending":
            return {"ok": False, "error": "заявка уже обработана", "error_code": "proposal_processed"}
        p["status"] = "accepted" if accept else "rejected"
    if not accept:
        return {"ok": True, "accepted": False, "action": p.get("action") or "install", "name": p["config"].get("name")}
    if (p.get("action") or "install") == "remove":
        sid = p.get("server_id") or p["config"].get("id") or ""
        res = delete_server(sid)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error") or "ошибка удаления", "error_code": res.get("error_code") or "delete_failed"}
        return {"ok": True, "accepted": True, "action": "remove", "id": sid, "name": p.get("name") or sid, "tools": []}
    res = save_server(p["config"])
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "ошибка сохранения", "error_code": res.get("error_code") or "save_failed"}
    sid = res.get("id")
    reg = get_registry()
    tools = [{"name": t.get("name"), "description": t.get("description") or ""}
             for t in (reg.get("tools") or []) if t.get("server") == sid]
    info = (reg.get("servers") or {}).get(sid) or {}
    out = {"ok": True, "accepted": True, "action": "install", "id": sid, "name": p["config"].get("name"), "tools": tools}
    if info.get("ok") is False:
        out["warning"] = str(info.get("error") or "failed to start MCP server")[:400]
    return out


def _playwright_args() -> list:
    ws = str(WORKSPACE_DIR)
    return ["-y", "@playwright/mcp@latest", "--headless", "--no-sandbox",
            "--executable-path", "/usr/bin/chromium", "--isolated",
            "--output-dir", ws + "/uploads"]


def _default_server() -> dict:
    return {
        "id": "playwright", "name": "playwright", "enabled": True, "transport": "stdio",
        "command": "npx", "args": _playwright_args(), "url": "", "env": {}, "headers": {},
        "disabled_tools": [],
    }


def ensure_defaults() -> bool:
    """Первый запуск: добавить Playwright MCP (headless Chromium в контейнере) в коробку."""
    obj = _load_raw()
    if obj.get("defaults_seeded"):
        return False
    servers = obj.setdefault("servers", [])
    if not any(s.get("id") == "playwright" for s in servers):
        servers.append(_default_server())
    obj["defaults_seeded"] = True
    _save_raw(obj)
    try:
        CACHE_FILE.unlink()
    except Exception:
        pass
    return True


def presets() -> list:
    """Готовые пресеты популярных MCP-серверов (подставляются в форму)."""
    ws = str(WORKSPACE_DIR)
    return [
        {"id": "playwright", "name": "playwright", "transport": "stdio",
         "command": "npx", "args": _playwright_args(),
         "desc": "Playwright browser (headless Chromium in container)"},
        {"id": "filesystem", "name": "filesystem", "transport": "stdio",
         "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", ws],
         "desc": "Files inside workspace (npx)"},
        {"id": "memory", "name": "memory", "transport": "stdio",
         "command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"],
         "desc": "Knowledge-graph memory (npx)"},
        {"id": "sequential-thinking", "name": "sequential-thinking", "transport": "stdio",
         "command": "npx", "args": ["-y", "@modelcontextprotocol/server-sequential-thinking"],
         "desc": "Step-by-step reasoning (npx)"},
        {"id": "everything", "name": "everything", "transport": "stdio",
         "command": "npx", "args": ["-y", "@modelcontextprotocol/server-everything"],
         "desc": "MCP test server (npx)"},
        {"id": "btc-observer", "name": "btc-observer", "transport": "http",
         "command": "", "args": [],
         "url": "https://btc-observer.ivanbenks7-e96.workers.dev/mcp",
         "desc": "BTC analytics (remote HTTP MCP)"},
    ]


def test_server(data: dict) -> dict:
    """Проверить конфиг MCP-сервера (можно несохранённый) и вернуть список инструментов."""
    d = dict(data or {})
    sid = (d.get("id") or "").strip()
    existing = None
    if sid:
        existing = next((s for s in _load_raw().get("servers", []) if s.get("id") == sid), None)
    if existing:
        merged = dict(existing)
        merged.update({k: v for k, v in d.items() if v not in (None, "")})
        merged = _resolve_masked(merged, existing)
    else:
        merged = _resolve_masked(d, None)
    merged["id"] = sid or "__test__"
    merged["transport"] = "http" if str(merged.get("transport") or "").lower() == "http" else "stdio"
    merged["args"] = _arg_list(merged.get("args"))
    command = (merged.get("command") or "").strip()
    url = (merged.get("url") or "").strip()
    if merged["transport"] == "stdio" and not command:
        return {"ok": False, "error": "для stdio нужна команда", "error_code": "need_command"}
    if merged["transport"] == "http" and not url.startswith(("http://", "https://")):
        return {"ok": False, "error": "для HTTP нужен URL http(s)://", "error_code": "need_url"}
    sess = None
    try:
        if merged["transport"] == "http":
            sess = HttpSession(merged)
        else:
            sess = StdioSession(merged)
        sess.start()
        res = sess.request("tools/list", {}, timeout=INIT_TIMEOUT + 10)
        tools = res.get("tools") or []
        out = []
        for t in tools:
            out.append({
                "name": t.get("name") or "",
                "prefixed": _tool_prefixed(merged["id"], t.get("name") or ""),
                "description": (t.get("description") or "")[:400],
                "args": _schema_args_hint(t.get("inputSchema") or {}),
            })
        return {"ok": True, "tools": out}
    except Exception as e:
        return {"ok": False, "error": str(e)[:400]}
    finally:
        if sess:
            try:
                sess.close()
            except Exception:
                pass
