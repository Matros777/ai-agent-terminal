#!/usr/bin/env python3
"""cdp_browser.py — CDP-браузер: видимое окно Chrome/Edge на компьютере пользователя.

Браузер запускается на хосте хост-мостом AAT Bridge (bridge/aat_bridge.py для Linux/WSL,
windows/Bridge.cs для Windows: exe собирается в релизе). Мост слушает порт 9222 на
docker-шлюзе / host.docker.internal / loopback и умеет:

  GET  /_aat/ping     — проверка, что это мост
  GET  /_aat/status   — статус (запущен ли браузер, pid, профиль, версия)
  POST /_aat/launch   — открыть окно Chrome/Edge ({"url": "..."} — необязательно)
  POST /_aat/stop     — закрыть окно браузера
  всё остальное       — прокси в Chrome DevTools Protocol (браузер слушает 127.0.0.1:9223)

Модуль сам находит мост (настройка chrome_cdp_url или env AAT_CDP_BROWSER_URL,
иначе авто: host.docker.internal → docker-шлюз → 127.0.0.1), включает/выключает браузер
и работает с ним по CDP: вкладки, текст, JS, скриншот, клик, ввод, клавиши.
Внешних зависимостей нет — WebSocket-клиент для CDP реализован на стандартной библиотеке.
"""

import base64
import json
import os
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import settings

BASE_DIR = Path(__file__).parent.resolve()
GENERATED_DIR = BASE_DIR / "generated"
_LAST_TARGET_FILE = BASE_DIR / "data" / "cdp_last_target.json"

DEFAULT_PORT = 9222
HTTP_TIMEOUT = 2.5
DETECT_TTL = 8.0
DETECT_TTL_NEG = 2.0

_ALLOWED_PREFIXES = ("http://", "https://", "file://", "about:")


class BrowserError(Exception):
    """Ошибка работы с CDP-браузером (текст показывается пользователю/модели)."""


# ---------------------------------------------------------------------------
# HTTP к мосту / CDP
# ---------------------------------------------------------------------------

def _request(base: str, path: str, method: str = "GET", payload=None, timeout: float = 3.0):
    """→ (http_code, dict). code=0 — сеть недоступна."""
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(1024 * 1024)
            try:
                return r.status, json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                return r.status, {"raw": raw[:300].decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(4096)
        except Exception:
            raw = b""
        try:
            j = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            j = {"error": "HTTP %s" % e.code}
        return e.code, j
    except Exception as e:
        return 0, {"error": str(e)}


def _norm_url(u: str) -> str:
    u = str(u or "").strip().rstrip("/")
    if not u:
        return ""
    low = u.lower()
    if low.startswith("ws://"):
        u = "http://" + u[5:]
    elif low.startswith("wss://"):
        u = "https://" + u[6:]
    elif "://" not in u:
        u = "http://" + u
    return u


def _default_gateway() -> str:
    """Шлюз docker-сети, видимый из контейнера (обычно 172.17.0.1)."""
    try:
        with open("/proc/net/route", "r", encoding="ascii", errors="ignore") as f:
            lines = f.read().splitlines()[1:]
        for line in lines:
            p = line.split()
            if len(p) < 4:
                continue
            if p[1] == "00000000" and (int(p[3], 16) & 0x2):
                b = bytes.fromhex(p[2])
                if len(b) == 4:
                    return "%d.%d.%d.%d" % (b[3], b[2], b[1], b[0])
    except Exception:
        pass
    return ""


def _candidates() -> list:
    """Адреса, где может отвечать хост-мост (по порядку приоритета)."""
    env = _norm_url(os.environ.get("AAT_CDP_BROWSER_URL") or "")
    if env:
        return [env]
    try:
        cfg_url = _norm_url((settings.load() or {}).get("chrome_cdp_url") or "")
    except Exception:
        cfg_url = ""
    if cfg_url:
        return [cfg_url]
    out = []
    gw = _default_gateway()
    for host in ("host.docker.internal", gw, "127.0.0.1"):
        if not host:
            continue
        u = "http://%s:%d" % (host, DEFAULT_PORT)
        if u not in out:
            out.append(u)
    return out


_detect_lock = threading.Lock()
_detect_cache = {"key": None, "ts": 0.0, "base": "", "mode": "", "info": {}}


def reset_cache() -> None:
    with _detect_lock:
        _detect_cache.update({"key": None, "ts": 0.0, "base": "", "mode": "", "info": {}})


def detect(force: bool = False):
    """Найти мост/CDP. → (base_url, mode, info); mode: 'bridge' | 'direct' | ''."""
    cands = tuple(_candidates())
    now = time.time()
    with _detect_lock:
        c = dict(_detect_cache)
    if not force and c["key"] == cands:
        ttl = DETECT_TTL if c["base"] else DETECT_TTL_NEG
        if (now - c["ts"]) < ttl:
            return c["base"], c["mode"], c["info"]
    base, mode, info = "", "", {}
    for cand in cands:
        code, j = _request(cand, "/_aat/ping", timeout=HTTP_TIMEOUT)
        if code == 200 and isinstance(j, dict) and j.get("bridge"):
            base, mode, info = cand, "bridge", j
            break
        code, j = _request(cand, "/json/version", timeout=HTTP_TIMEOUT)
        if code == 200 and isinstance(j, dict) and j.get("webSocketDebuggerUrl"):
            base, mode, info = cand, "direct", j
            break
    with _detect_lock:
        _detect_cache.update({"key": cands, "ts": time.time(), "base": base, "mode": mode, "info": info})
    return base, mode, info


# ---------------------------------------------------------------------------
# Статус / включение / выключение
# ---------------------------------------------------------------------------

def status() -> dict:
    """Живой статус CDP-браузера (без запуска)."""
    try:
        cfg = settings.load() or {}
    except Exception:
        cfg = {}
    base, mode, info = detect()
    out = {
        "ok": True,
        "enabled": bool(cfg.get("chrome_cdp_enabled")),
        "url_setting": cfg.get("chrome_cdp_url") or "",
        "base": base,
        "mode": mode,
        "bridge": (mode == "bridge"),
        "reachable": bool(base),
        "running": False,
        "browser": "",
        "profile": "",
        "instance": "",
    }
    if mode == "bridge":
        code, st = _request(base, "/_aat/status", timeout=3.0)
        if code == 200 and isinstance(st, dict):
            out["running"] = bool(st.get("running"))
            out["browser"] = str(st.get("browser") or "")
            out["profile"] = str(st.get("profile") or "")
            out["instance"] = str(st.get("instance") or "")
    elif mode == "direct":
        out["running"] = True
        out["browser"] = str(info.get("Browser") or "")
    return out


def _no_bridge_error() -> str:
    return ("хост-мост CDP-браузера не найден (проверены адреса: %s). Мост AAT Bridge должен быть "
            "запущен на компьютере пользователя (ставится вместе с приложением и стартует при входе в систему)."
            % ", ".join(_candidates()))


def launch(url: str = "") -> dict:
    """Открыть видимое окно браузера на компьютере пользователя (через мост)."""
    base, mode, _info = detect(force=True)
    if not base:
        return {"ok": False, "running": False, "error": _no_bridge_error()}
    if mode == "direct":
        reset_cache()
        return {"ok": True, "running": True, "base": base, "mode": mode}
    payload = {}
    if url:
        payload["url"] = url
    code, res = _request(base, "/_aat/launch", "POST", payload, timeout=30.0)
    reset_cache()
    if code == 200 and isinstance(res, dict) and res.get("ok"):
        out = {"ok": True, "running": True, "base": base, "mode": mode}
        for k in ("pid", "browser", "profile"):
            if res.get(k):
                out[k] = res.get(k)
        return out
    err = (res.get("error") if isinstance(res, dict) else "") or ("HTTP %s" % code)
    return {"ok": False, "running": False, "base": base, "error": "не удалось открыть браузер: %s" % err}


def stop() -> dict:
    """Закрыть окно браузера на компьютере пользователя."""
    base, mode, _info = detect(force=True)
    if not base:
        return {"ok": True, "running": False, "note": "хост-мост недоступен — браузер и так не запущен"}
    if mode == "direct":
        return {"ok": False, "running": True,
                "error": "CDP доступен напрямую (без моста) — закрыть окно можно только вручную"}
    code, res = _request(base, "/_aat/stop", "POST", {}, timeout=15.0)
    reset_cache()
    if code == 200 and isinstance(res, dict) and res.get("ok"):
        return {"ok": True, "running": False, "base": base}
    err = (res.get("error") if isinstance(res, dict) else "") or ("HTTP %s" % code)
    return {"ok": False, "running": True, "base": base, "error": "не удалось закрыть браузер: %s" % err}


def toggle(enabled: bool, url=None) -> dict:
    """Кнопка Вкл/Выкл: сохранить настройку и запустить/закрыть браузер."""
    patch = {"chrome_cdp_enabled": bool(enabled)}
    if url is not None:
        patch["chrome_cdp_url"] = url
    try:
        settings.save(patch)
    except Exception:
        pass
    reset_cache()
    if enabled:
        r = launch()
        if not r.get("ok"):
            try:
                settings.save({"chrome_cdp_enabled": False})
            except Exception:
                pass
            r["enabled"] = False
            return r
        r["enabled"] = True
        try:
            r["status"] = status()
        except Exception:
            pass
        return r
    r = stop()
    r["enabled"] = False
    return r


def autostart() -> None:
    """При старте сервера: если CDP-браузер был включён — поднять окно (в фоне)."""
    try:
        cfg = settings.load() or {}
    except Exception:
        return
    if not cfg.get("chrome_cdp_enabled"):
        return
    for _attempt in range(3):
        try:
            if status().get("running"):
                return
            r = launch()
            if r.get("ok"):
                print("   CDP браузер: включён (%s)" % (r.get("base") or ""))
                return
        except Exception:
            pass
        time.sleep(5)


WATCH_INTERVAL = 2.5


def watcher() -> None:
    """Фон: если браузер включён, а мост перезапустился (или появился) — окно поднимается само.

    Смена instance моста = мост остановили и снова запустили (systemctl restart/stop+start,
    перезагрузка компьютера): окно и вкладки Chrome умерли вместе с мостом — открываем окно заново,
    профиль (куки/логины) остаётся на диске. Ручное закрытие окна (крестиком) не трогаем:
    instance тот же, running=false — окно не открываем.
    """
    last_instance = None
    while True:
        try:
            time.sleep(WATCH_INTERVAL)
            try:
                cfg = settings.load() or {}
            except Exception:
                cfg = {}
            if not cfg.get("chrome_cdp_enabled"):
                last_instance = None
                continue
            st = status()
            if not st.get("bridge"):
                last_instance = None
                continue
            inst = str(st.get("instance") or "")
            if last_instance is not None and inst != last_instance and not st.get("running"):
                r = launch()
                if r.get("ok"):
                    print("   CDP браузер: мост перезапущен — окно открыто (%s)" % (r.get("base") or ""))
            last_instance = inst
        except Exception:
            try:
                time.sleep(2.0)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Мини WebSocket-клиент (RFC 6455, только то, что нужно для CDP)
# ---------------------------------------------------------------------------

class _WS:
    def __init__(self, url: str, timeout: float = 25.0):
        u = urllib.parse.urlsplit(url)
        if u.scheme != "ws":
            raise BrowserError("поддерживается только ws:// (%s)" % url)
        host = u.hostname or "127.0.0.1"
        port = u.port or 80
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = ("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key))
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise BrowserError("WebSocket: соединение закрыто на рукопожатии")
            buf += chunk
            if len(buf) > 65536:
                raise BrowserError("WebSocket: слишком большой ответ рукопожатия")
        head, _, rest = buf.partition(b"\r\n\r\n")
        first = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 101 " not in first:
            raise BrowserError("WebSocket: рукопожатие не удалось (%s)" % first)
        self.buf = rest

    def _send_frame(self, opcode: int, payload: bytes = b""):
        mask = os.urandom(4)
        b0 = 0x80 | (opcode & 0x0F)
        n = len(payload)
        if n < 126:
            hdr = bytes([b0, 0x80 | n])
        elif n < 65536:
            hdr = bytes([b0, 0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr = bytes([b0, 0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(hdr + mask + masked)

    def send(self, text: str):
        self._send_frame(0x1, text.encode("utf-8"))

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise BrowserError("WebSocket: соединение закрыто")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self, timeout: float = 25.0) -> str:
        self.sock.settimeout(timeout)
        msg = b""
        while True:
            h = self._read(2)
            fin = bool(h[0] & 0x80)
            opcode = h[0] & 0x0F
            masked = bool(h[1] & 0x80)
            ln = h[1] & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            if ln > 128 * 1024 * 1024:
                raise BrowserError("WebSocket: слишком большой кадр")
            mk = self._read(4) if masked else None
            data = self._read(ln) if ln else b""
            if mk:
                data = bytes(b ^ mk[i & 3] for i, b in enumerate(data))
            if opcode == 0x9:      # ping → pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:      # pong — игнор
                continue
            if opcode == 0x8:
                raise BrowserError("WebSocket: соединение закрыто браузером")
            if opcode in (0x1, 0x2, 0x0):
                msg += data
                if fin:
                    return msg.decode("utf-8", "replace")

    def close(self):
        try:
            self._send_frame(0x8)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def _rewrite_ws(ws_url: str, base: str) -> str:
    """webSocketDebuggerUrl Chrome указывает 127.0.0.1:<chrome-port> — заменяем на адрес моста."""
    try:
        b = urllib.parse.urlsplit(base)
        w = urllib.parse.urlsplit(ws_url)
        scheme = "wss" if b.scheme == "https" else "ws"
        host = b.hostname or "127.0.0.1"
        port = b.port or (443 if scheme == "wss" else 80)
        path = w.path or "/"
        if w.query:
            path += "?" + w.query
        return "%s://%s:%d%s" % (scheme, host, port, path)
    except Exception:
        return ws_url


class _CDP:
    """Мини-клиент Chrome DevTools Protocol (browser-level WebSocket, flatten-сессии)."""

    def __init__(self, base: str, timeout: float = 25.0):
        code, ver = _request(base, "/json/version", timeout=3.0)
        if code != 200 or not isinstance(ver, dict) or not ver.get("webSocketDebuggerUrl"):
            err = ""
            if isinstance(ver, dict):
                err = str(ver.get("error") or ver.get("raw") or "")
            raise BrowserError("CDP недоступен (%s)" % (err or ("HTTP %s" % code)))
        ws_url = _rewrite_ws(str(ver["webSocketDebuggerUrl"]), base)
        self.ws = _WS(ws_url, timeout=timeout)
        self._id = 0

    def send(self, method: str, params=None, session: str = "", timeout: float = 25.0) -> dict:
        self._id += 1
        mid = self._id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        try:
            self.ws.send(json.dumps(msg))
        except Exception as e:
            raise BrowserError("CDP: ошибка отправки (%s)" % e)
        deadline = time.time() + timeout
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise BrowserError("CDP: таймаут %s" % method)
            try:
                raw = self.ws.recv(timeout=left)
            except socket.timeout:
                raise BrowserError("CDP: таймаут %s" % method)
            except BrowserError:
                raise
            except OSError as e:
                raise BrowserError("CDP: соединение потеряно (%s)" % e)
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            if obj.get("id") == mid:
                if "error" in obj:
                    err = obj["error"]
                    msg_e = err.get("message") if isinstance(err, dict) else str(err)
                    raise BrowserError("CDP %s: %s" % (method, msg_e or "error"))
                return obj.get("result") or {}

    def close(self):
        self.ws.close()


# ---------------------------------------------------------------------------
# Вкладки и действия
# ---------------------------------------------------------------------------

def _int(v, default: int, lo: int, hi: int) -> int:
    try:
        n = int(float(v))
    except Exception:
        n = default
    return max(lo, min(hi, n))


def _load_last_target() -> str:
    try:
        obj = json.loads(_LAST_TARGET_FILE.read_text(encoding="utf-8"))
        return str(obj.get("target") or "")
    except Exception:
        return ""


def _save_last_target(target: str) -> None:
    try:
        _LAST_TARGET_FILE.parent.mkdir(parents=True, exist_ok=True)
        _LAST_TARGET_FILE.write_text(json.dumps({"target": target}), encoding="utf-8")
    except Exception:
        pass


def _pages(cdp: _CDP) -> list:
    r = cdp.send("Target.getTargets", timeout=10.0)
    out = []
    for t in (r.get("targetInfos") or []):
        if t.get("type") != "page":
            continue
        out.append({
            "id": str(t.get("targetId") or ""),
            "url": str(t.get("url") or ""),
            "title": str(t.get("title") or ""),
        })
    return out


def _pages_brief(pages: list) -> str:
    return "; ".join("%s — %s" % (p["id"][:8], (p["title"] or p["url"] or "?")[:60]) for p in pages[:10])


def _resolve_target(cdp: _CDP, target: str = "") -> str:
    pages = _pages(cdp)
    if not pages:
        raise BrowserError("в браузере нет открытых вкладок (сначала action=open с url)")
    t = str(target or "").strip()
    if t:
        for p in pages:
            if p["id"] == t or p["id"].startswith(t):
                return p["id"]
        raise BrowserError("вкладка «%s» не найдена. Открытые вкладки: %s" % (t, _pages_brief(pages)))
    last = _load_last_target()
    if last:
        for p in pages:
            if p["id"] == last:
                return last
    for p in pages:
        if p["url"] and p["url"] not in ("about:blank", "chrome://newtab/"):
            return p["id"]
    return pages[0]["id"]


def _attach(cdp: _CDP, target: str = ""):
    tid = _resolve_target(cdp, target)
    r = cdp.send("Target.attachToTarget", {"targetId": tid, "flatten": True}, timeout=15.0)
    sid = r.get("sessionId")
    if not sid:
        raise BrowserError("не удалось подключиться к вкладке")
    return str(sid), tid


def _eval(cdp: _CDP, sid: str, expr: str, timeout: float = 25.0, user_gesture: bool = False):
    r = cdp.send("Runtime.evaluate", {
        "expression": expr,
        "returnByValue": True,
        "awaitPromise": True,
        "userGesture": bool(user_gesture),
    }, session=sid, timeout=timeout)
    if r.get("exceptionDetails"):
        d = r["exceptionDetails"]
        msg = str(d.get("text") or "JS error")
        try:
            msg = str((d.get("exception") or {}).get("description") or msg)
        except Exception:
            pass
        raise BrowserError("JS: %s" % msg)
    res = r.get("result") or {}
    if "value" in res:
        return res.get("value")
    return res.get("description") or ""


def _wait_ready(cdp: _CDP, sid: str, timeout: float = 12.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        try:
            st = _eval(cdp, sid, "document.readyState", timeout=5.0)
        except BrowserError:
            st = ""
        if st == "complete":
            return
        time.sleep(0.3)


def _page_info(cdp: _CDP, sid: str) -> dict:
    try:
        v = _eval(cdp, sid, "JSON.stringify({title: document.title || '', url: location.href || ''})")
        d = json.loads(v or "{}")
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    return {}


def normalize_url(url: str) -> str:
    u = str(url or "").strip().strip('"').strip("'")
    if not u:
        return ""
    low = u.lower()
    if "://" not in low and not low.startswith("about:"):
        u = "https://" + u
        low = u.lower()
    if not any(low.startswith(p) for p in _ALLOWED_PREFIXES):
        raise BrowserError("недопустимая ссылка (разрешены http/https/file/about): %s" % url)
    return u


def _ensure_browser():
    """→ (status_dict, error_text). Если браузер выключен — включает его."""
    st = status()
    if st.get("running") and st.get("base"):
        return st, None
    r = toggle(True)
    if not r.get("ok"):
        return None, str(r.get("error") or "браузер недоступен")
    st = status()
    if not st.get("running"):
        return None, "браузер не запустился (мост отвечает, но CDP не поднялся)"
    return st, None


def _do_open(args: dict) -> str:
    url = normalize_url(args.get("url") or "")
    if not url:
        raise BrowserError("для open нужен параметр url")
    st, err = _ensure_browser()
    if err:
        raise BrowserError(err)
    cdp = _CDP(st["base"])
    try:
        r = cdp.send("Target.createTarget", {"url": url, "background": False}, timeout=20.0)
        tid = str(r.get("targetId") or "")
        if not tid:
            raise BrowserError("не удалось открыть вкладку")
        _save_last_target(tid)
        sid = ""
        try:
            s = cdp.send("Target.attachToTarget", {"targetId": tid, "flatten": True}, timeout=15.0)
            sid = str(s.get("sessionId") or "")
        except BrowserError:
            sid = ""
        if sid:
            _wait_ready(cdp, sid, timeout=12.0)
        try:
            cdp.send("Target.activateTarget", {"targetId": tid}, timeout=5.0)
        except BrowserError:
            pass
        info = _page_info(cdp, sid) if sid else {}
        title = info.get("title") or ""
        final_url = info.get("url") or url
        return "OK: вкладка открыта в окне браузера на компьютере пользователя\nURL: %s%s\ntarget: %s" % (
            final_url, (" | Title: " + title) if title else "", tid)
    finally:
        cdp.close()


def _do_tabs(args: dict) -> str:
    st, err = _ensure_browser()
    if err:
        raise BrowserError(err)
    cdp = _CDP(st["base"])
    try:
        pages = _pages(cdp)
        if not pages:
            return "Вкладок нет."
        last = _load_last_target()
        lines = []
        for p in pages:
            mark = "*" if p["id"] == last else " "
            lines.append("%s %s | %s | %s" % (
                mark, p["id"][:12], (p["title"] or "?")[:80], (p["url"] or "")[:160]))
        return ("Вкладки (* — текущая для агента; target можно указывать началом id):\n"
                + "\n".join(lines))
    finally:
        cdp.close()


def _do_text(args: dict) -> str:
    st, err = _ensure_browser()
    if err:
        raise BrowserError(err)
    limit = _int(args.get("limit"), 6000, 500, 20000)
    cdp = _CDP(st["base"])
    try:
        sid, tid = _attach(cdp, str(args.get("target") or ""))
        _save_last_target(tid)
        _wait_ready(cdp, sid, timeout=6.0)
        info = _page_info(cdp, sid)
        txt = str(_eval(cdp, sid, "document.body ? String(document.body.innerText || '') : ''", timeout=15.0) or "")
        txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
        if len(txt) > limit:
            txt = txt[:limit] + "\n… (обрезано; всего символов: %d)" % len(txt)
        head = "URL: %s | Title: %s\n" % (info.get("url") or "", info.get("title") or "")
        return head + (txt or "(текста на странице нет)")
    finally:
        cdp.close()


def _do_eval(args: dict) -> str:
    expr = str(args.get("expression") or args.get("js") or "").strip()
    if not expr:
        raise BrowserError("для eval нужен параметр expression (JS-код)")
    st, err = _ensure_browser()
    if err:
        raise BrowserError(err)
    cdp = _CDP(st["base"])
    try:
        sid, tid = _attach(cdp, str(args.get("target") or ""))
        _save_last_target(tid)
        val = _eval(cdp, sid, expr, timeout=30.0, user_gesture=True)
        if isinstance(val, (dict, list)):
            out = json.dumps(val, ensure_ascii=False)
        elif val is None:
            out = "null"
        elif isinstance(val, bool):
            out = "true" if val else "false"
        else:
            out = str(val)
        if len(out) > 6000:
            out = out[:6000] + "…"
        return "OK: " + out
    finally:
        cdp.close()


def _do_screenshot(args: dict) -> str:
    st, err = _ensure_browser()
    if err:
        raise BrowserError(err)
    cdp = _CDP(st["base"])
    try:
        sid, tid = _attach(cdp, str(args.get("target") or ""))
        _save_last_target(tid)
        _wait_ready(cdp, sid, timeout=6.0)
        fmt = "jpeg" if str(args.get("format") or "").lower() in ("jpeg", "jpg") else "png"
        params = {"format": fmt}
        if fmt == "jpeg":
            params["quality"] = 70
        r = cdp.send("Page.captureScreenshot", params, session=sid, timeout=30.0)
        b64 = r.get("data")
        if not b64:
            raise BrowserError("скриншот не получен")
        raw = base64.b64decode(b64)
        GENERATED_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        name = "cdp_%s.%s" % (ts, "jpg" if fmt == "jpeg" else "png")
        (GENERATED_DIR / name).write_bytes(raw)
        info = _page_info(cdp, sid)
        alt = re.sub(r"[\[\]\n\r]", " ", str(info.get("title") or "screenshot")).strip()[:60] or "screenshot"
        return "Скриншот страницы (%s):\n\n![%s](/generated/%s)" % (info.get("url") or "", alt, name)
    finally:
        cdp.close()


def _do_click(args: dict) -> str:
    st, err = _ensure_browser()
    if err:
        raise BrowserError(err)
    cdp = _CDP(st["base"])
    try:
        sid, tid = _attach(cdp, str(args.get("target") or ""))
        _save_last_target(tid)
        sel = str(args.get("selector") or "").strip()
        x, y = args.get("x"), args.get("y")
        if sel:
            js = ("(function(){var e=document.querySelector(%s); if(!e) return ''; "
                  "try{e.scrollIntoView({block:'center',inline:'center'});}catch(_e){} "
                  "var r=e.getBoundingClientRect(); "
                  "return JSON.stringify({x:r.left+r.width/2, y:r.top+r.height/2, w:r.width, h:r.height});})()"
                  % json.dumps(sel))
            v = _eval(cdp, sid, js)
            if not v:
                raise BrowserError("элемент не найден: %s" % sel)
            try:
                pt = json.loads(v)
            except Exception:
                raise BrowserError("не удалось вычислить координаты элемента %s" % sel)
            if not pt.get("w") or not pt.get("h"):
                raise BrowserError("элемент невидим (размер 0×0): %s" % sel)
            x, y = pt.get("x"), pt.get("y")
        try:
            x = float(x)
            y = float(y)
        except Exception:
            raise BrowserError("для click нужен selector или координаты x, y")
        cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, session=sid)
        cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y,
                                              "button": "left", "clickCount": 1}, session=sid)
        cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y,
                                              "button": "left", "clickCount": 1}, session=sid)
        time.sleep(0.25)
        where = ("«%s»" % sel) if sel else ("координатам (%d, %d)" % (int(x), int(y)))
        return "OK: клик по %s" % where
    finally:
        cdp.close()


def _do_type(args: dict) -> str:
    text = args.get("text")
    if text is None:
        text = args.get("value")
    text = "" if text is None else str(text)
    if not text:
        raise BrowserError("для type нужен параметр text")
    st, err = _ensure_browser()
    if err:
        raise BrowserError(err)
    cdp = _CDP(st["base"])
    try:
        sid, tid = _attach(cdp, str(args.get("target") or ""))
        _save_last_target(tid)
        sel = str(args.get("selector") or "").strip()
        if sel:
            js = ("(function(){var e=document.querySelector(%s); if(!e) return 'NOTFOUND'; "
                  "e.focus(); "
                  "try{ if (e.isContentEditable) { var r=document.createRange(); r.selectNodeContents(e); "
                  "var s=window.getSelection(); s.removeAllRanges(); s.addRange(r); } "
                  "else if (e.select) { e.select(); } "
                  "else if (e.tagName === 'INPUT' || e.tagName === 'TEXTAREA') { e.value=''; } }catch(_e){} "
                  "return 'OK';})()" % json.dumps(sel))
            v = _eval(cdp, sid, js)
            if v != "OK":
                raise BrowserError("элемент не найден: %s" % sel)
        cdp.send("Input.insertText", {"text": text}, session=sid)
        time.sleep(0.15)
        return "OK: введён текст (%d симв.)%s" % (len(text), (" в «%s»" % sel) if sel else "")
    finally:
        cdp.close()


_KEYMAP = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "space": (" ", "Space", 32, " "),
}


def _do_key(args: dict) -> str:
    name = str(args.get("key") or args.get("name") or "").strip()
    k = _KEYMAP.get(name.lower())
    if not k:
        raise BrowserError("неизвестная клавиша «%s». Доступны: %s" % (
            name, ", ".join(sorted(set(v[0] for v in _KEYMAP.values())))))
    st, err = _ensure_browser()
    if err:
        raise BrowserError(err)
    cdp = _CDP(st["base"])
    try:
        sid, tid = _attach(cdp, str(args.get("target") or ""))
        _save_last_target(tid)
        key, code, vk, text = k
        base = {"key": key, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
        down = dict(base)
        down["type"] = "keyDown"
        if text:
            down["text"] = text
        cdp.send("Input.dispatchKeyEvent", down, session=sid)
        up = dict(base)
        up["type"] = "keyUp"
        cdp.send("Input.dispatchKeyEvent", up, session=sid)
        time.sleep(0.15)
        return "OK: нажата клавиша %s" % key
    finally:
        cdp.close()


# ---------------------------------------------------------------------------
# Форматирование статуса и диспетчер действий (инструмент agent-а)
# ---------------------------------------------------------------------------

def format_status(st: dict) -> str:
    lines = []
    if not st.get("reachable"):
        lines.append("CDP-браузер: недоступен — хост-мост AAT Bridge не отвечает (проверены: %s)."
                     % ", ".join(_candidates()))
        lines.append("Окно браузера на компьютере: выключено.")
        return "\n".join(lines)
    if st.get("running"):
        lines.append("CDP-браузер: ВКЛЮЧЁН — окно открыто на компьютере пользователя (%s, %s)."
                     % (st.get("base"), st.get("mode")))
        extra = st.get("browser") or "Chrome/Edge"
        if st.get("profile"):
            extra += " | профиль: %s" % st.get("profile")
        lines.append("Браузер: %s" % extra)
        try:
            cdp = _CDP(st["base"], timeout=10.0)
            try:
                pages = _pages(cdp)
                if pages:
                    last = _load_last_target()
                    lines.append("Вкладки (%d):" % len(pages))
                    for p in pages[:10]:
                        lines.append("%s %s | %s | %s" % (
                            "*" if p["id"] == last else " ",
                            p["id"][:12], (p["title"] or "?")[:70], (p["url"] or "")[:120]))
            finally:
                cdp.close()
        except Exception as e:
            lines.append("Вкладки: не удалось получить (%s)" % e)
    else:
        lines.append("CDP-браузер: мост на связи (%s), но окно браузера закрыто." % st.get("base"))
        lines.append("Включить: action=start (или любое действие, например open).")
    return "\n".join(lines)


def run_action(args: dict) -> str:
    """Диспетчер инструмента browser (все действия возвращают текст для модели)."""
    a = args if isinstance(args, dict) else {}
    action = str(a.get("action") or a.get("cmd") or "status").strip().lower()
    try:
        if action in ("status", "state", "info"):
            return format_status(status())
        if action in ("start", "on", "enable", "launch"):
            r = toggle(True)
            if not r.get("ok"):
                return "ОШИБКА: " + str(r.get("error"))
            if a.get("url"):
                return _do_open(a)
            return format_status(status())
        if action in ("stop", "off", "disable", "close"):
            r = toggle(False)
            if not r.get("ok"):
                return "ОШИБКА: " + str(r.get("error"))
            return "OK: браузер выключен (окно на компьютере закрыто)."
        if action in ("open", "goto", "navigate"):
            return _do_open(a)
        if action in ("tabs", "list"):
            return _do_tabs(a)
        if action in ("text", "content"):
            return _do_text(a)
        if action in ("eval", "js", "evaluate"):
            return _do_eval(a)
        if action in ("screenshot", "shot", "screen"):
            return _do_screenshot(a)
        if action in ("click",):
            return _do_click(a)
        if action in ("type", "fill", "insert"):
            return _do_type(a)
        if action in ("key", "press"):
            return _do_key(a)
        return ("ОШИБКА: неизвестное action «%s». Доступны: status, start, stop, open, tabs, text, eval, "
                "screenshot, click, type, key." % action)
    except BrowserError as e:
        return "ОШИБКА: " + str(e)
    except Exception as e:
        return "ОШИБКА: %s" % e
