#!/usr/bin/env python3
"""AAT Bridge — хост-мост CDP-браузера для AI Agent Terminal.

Запускается на компьютере пользователя (там, где должно открываться видимое окно
Chrome/Edge; для Windows есть отдельный exe — windows/Bridge.cs). Слушает порт 9222
на docker-шлюзе и loopback и делает две вещи:

  1) управление окном браузера по HTTP:
       GET  /_aat/ping     — {"ok": true, "bridge": true, ...}
       GET  /_aat/status   — запущен ли браузер, pid, профиль, версия
       POST /_aat/launch   — открыть окно Chrome/Edge ({"url": "..."} — необязательно)
       POST /_aat/stop     — закрыть окно браузера
  2) прокси в Chrome DevTools Protocol (браузер слушает 127.0.0.1:<chrome-port>, по умолчанию 9223):
       HTTP-запросы и WebSocket-соединения проксируются как есть;
       в ответах /json, /json/version, /json/list, /json/new адрес 127.0.0.1:<chrome-port>
       заменяется на адрес, по которому пришёл запрос (Host), — тогда webSocketDebuggerUrl
       работает из контейнера через мост.

Примеры:
  python3 aat_bridge.py                          # 172.17.0.1:9222 + 127.0.0.1:9222 -> Chrome 127.0.0.1:9223
  python3 aat_bridge.py --bind 127.0.0.1,172.17.0.1 --profile ~/.aat-chrome-profile
  python3 aat_bridge.py --chrome /usr/bin/chromium --chrome-extra "--proxy-server=http://127.0.0.1:8080"
"""

import argparse
import json
import os
import platform
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

DEFAULT_PORT = 9222
DEFAULT_CHROME_PORT = 9223
DEFAULT_BIND = "172.17.0.1,127.0.0.1"
CHROME_LOG = "/tmp/aat-bridge-chrome.log"


def default_binds() -> list:
    """Адреса для прослушивания по умолчанию: шлюзы docker-мостов (docker0, br-*) + 127.0.0.1.

    Docker-сеть может быть не 172.17.0.0/16, а, например, 172.18.0.0/16 (если 172.17 занят) —
    тогда контейнер стучится на 172.18.0.1, и мост должен слушать именно этот адрес.
    """
    out = []
    try:
        r = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=3)
        for line in (r.stdout or "").splitlines():
            parts = line.split()
            # "2: docker0    inet 172.17.0.1/16 scope global docker0"
            if len(parts) >= 4 and parts[2] == "inet":
                iface = parts[1].rstrip(":")
                if iface == "docker0" or iface.startswith("br-"):
                    ip = parts[3].split("/")[0]
                    if ip and ip not in out:
                        out.append(ip)
    except Exception:
        pass
    if not out:
        out = ["172.17.0.1"]
    if "127.0.0.1" not in out:
        out.append("127.0.0.1")
    return out

CHROME_CANDIDATES = [
    "google-chrome-stable",
    "google-chrome",
    "chromium",
    "chromium-browser",
    "microsoft-edge-stable",
    "microsoft-edge",
    "brave-browser",
]


def is_wsl() -> bool:
    try:
        with open("/proc/version", "r", encoding="utf-8", errors="ignore") as f:
            if "microsoft" in f.read().lower():
                return True
    except Exception:
        pass
    return bool(os.environ.get("WSL_DISTRO_NAME"))


def find_chrome() -> str:
    env = (os.environ.get("AAT_CHROME") or "").strip()
    cands = ([env] if env else []) + CHROME_CANDIDATES
    for c in cands:
        if not c:
            continue
        if os.path.isabs(c) and os.path.exists(c):
            return c
        p = shutil.which(c)
        if p:
            return p
    return ""


def display_env() -> dict:
    """Окружение с DISPLAY/WAYLAND (для systemd-юнита, где их может не быть)."""
    env = dict(os.environ)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    if not env.get("XDG_RUNTIME_DIR"):
        rt = "/run/user/%d" % uid
        if os.path.isdir(rt):
            env["XDG_RUNTIME_DIR"] = rt
    rt = env.get("XDG_RUNTIME_DIR") or ""
    if not env.get("WAYLAND_DISPLAY") and rt and os.path.exists(os.path.join(rt, "wayland-0")):
        env["WAYLAND_DISPLAY"] = "wayland-0"
    if not env.get("DISPLAY") and os.path.exists("/tmp/.X11-unix/X0"):
        env["DISPLAY"] = ":0"
    return env


def probe_cdp(port: int, timeout: float = 1.5):
    """→ dict из /json/version, если CDP отвечает, иначе None."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=timeout) as r:
            j = json.loads(r.read(2_000_000).decode("utf-8", "replace"))
            if isinstance(j, dict) and j.get("webSocketDebuggerUrl"):
                return j
    except Exception:
        pass
    return None


def profile_pids(profile: str) -> list:
    """PID-ы процессов браузера, запущенных с этим профилем (скан /proc, без pkill)."""
    out = []
    me = os.getpid()
    try:
        names = os.listdir("/proc")
    except Exception:
        return out
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == me:
            continue
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                cmd = f.read().decode("utf-8", "replace").replace("\x00", " ")
        except Exception:
            continue
        if profile not in cmd:
            continue
        low = cmd.lower()
        if ("chrome" in low) or ("chromium" in low) or ("edge" in low) or ("brave" in low):
            out.append(pid)
    return out


def read_head(conn, limit: int = 65536):
    """Читает HTTP-заголовки до пустой строки. → (head_bytes|None, rest_bytes)."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return None, b""
        buf += chunk
        if len(buf) > limit:
            return None, b""
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head, rest


def pipe(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except Exception:
        pass
    finally:
        for s in (a, b):
            try:
                s.close()
            except Exception:
                pass


def respond(conn, code: int, obj: dict):
    reason = {200: "OK", 503: "Service Unavailable"}.get(code, "OK")
    try:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        head = ("HTTP/1.1 %d %s\r\nContent-Type: application/json; charset=utf-8\r\n"
                "Content-Length: %d\r\nConnection: close\r\nCache-Control: no-store\r\n\r\n"
                % (code, reason, len(raw))).encode("ascii")
        conn.sendall(head + raw)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


class Bridge:
    def __init__(self, port: int, chrome_port: int, profile: str, binds: list,
                 chrome: str, extra_args: str):
        self.port = port
        self.chrome_port = chrome_port
        self.profile = profile
        self.binds = binds
        self.chrome = chrome
        self.extra_args = extra_args
        self.proc = None
        self.spawned_pid = None
        self.lock = threading.Lock()
        # уникальный id этого запуска моста (приложение замечает перезапуск моста и поднимает окно)
        self.instance = "%d-%d" % (os.getpid(), int(time.time()))

    # ---------------- управление браузером ----------------

    def _cmd(self, url: str = "") -> list:
        args = [
            self.chrome,
            "--remote-debugging-port=%d" % self.chrome_port,
            "--remote-debugging-address=127.0.0.1",
            "--user-data-dir=%s" % self.profile,
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-dev-shm-usage",
            "--window-size=1500,950",
        ]
        if is_wsl():
            # WSLg: без этих флагов Chrome падает ("GPU process isn't usable")
            args += ["--no-sandbox", "--disable-gpu", "--disable-gpu-sandbox"]
        elif hasattr(os, "geteuid") and os.geteuid() == 0:
            args.append("--no-sandbox")
        if self.extra_args:
            try:
                args += shlex.split(self.extra_args)
            except Exception:
                args += self.extra_args.split()
        if url:
            args.append(url)   # без URL Chrome/Edge откроет обычную новую вкладку
        return args

    def status(self) -> dict:
        ver = probe_cdp(self.chrome_port)
        running = bool(ver)
        pid = None
        if self.proc is not None and self.proc.poll() is None:
            pid = self.proc.pid
        if running and not pid:
            pids = profile_pids(self.profile)
            pid = pids[0] if pids else None
        return {
            "ok": True,
            "bridge": True,
            "instance": self.instance,
            "platform": platform.system().lower(),
            "running": running,
            "pid": pid or 0,
            "port": self.chrome_port,
            "profile": self.profile,
            "chrome": self.chrome,
            "browser": (ver or {}).get("Browser") or "",
        }

    def launch(self, url: str = "") -> dict:
        with self.lock:
            if probe_cdp(self.chrome_port):
                return self.status()
            if not self.chrome or not os.path.exists(self.chrome):
                self.chrome = find_chrome()
            if not self.chrome:
                return {"ok": False, "bridge": True,
                        "error": "Chrome/Edge не найден на этом компьютере (установи Google Chrome)"}
            try:
                os.makedirs(self.profile, exist_ok=True)
            except Exception:
                pass
            try:
                logf = open(CHROME_LOG, "ab")
            except Exception:
                logf = subprocess.DEVNULL
            try:
                self.proc = subprocess.Popen(
                    self._cmd(url), stdout=logf, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, env=display_env(), start_new_session=True)
                self.spawned_pid = self.proc.pid
            except Exception as e:
                return {"ok": False, "bridge": True, "error": "не удалось запустить браузер: %s" % e}
            deadline = time.time() + 25.0
            while time.time() < deadline:
                if probe_cdp(self.chrome_port, timeout=1.0):
                    return self.status()
                if self.proc.poll() is not None:
                    time.sleep(0.5)
                    if probe_cdp(self.chrome_port, timeout=1.0):
                        return self.status()
                    return {"ok": False, "bridge": True,
                            "error": "браузер завершился сразу после запуска (лог: %s)" % CHROME_LOG}
                time.sleep(0.3)
            return {"ok": False, "bridge": True, "error": "браузер не открыл порт CDP за 25 секунд"}

    def _kill(self, pid: int, sig: int):
        try:
            if self.spawned_pid and pid == self.spawned_pid:
                os.killpg(pid, sig)      # мы запускали в новой сессии (start_new_session=True)
                return
        except Exception:
            pass
        try:
            os.kill(pid, sig)
        except Exception:
            pass

    def stop(self) -> dict:
        with self.lock:
            pids = profile_pids(self.profile)
            if self.proc is not None and self.proc.poll() is None and self.proc.pid not in pids:
                pids.append(self.proc.pid)
            for sig in (signal.SIGTERM, signal.SIGKILL):
                if not pids:
                    break
                for pid in pids:
                    self._kill(pid, sig)
                deadline = time.time() + 4.0
                while time.time() < deadline:
                    if not probe_cdp(self.chrome_port, timeout=0.6):
                        break
                    time.sleep(0.3)
                if not probe_cdp(self.chrome_port, timeout=0.6):
                    break
            self.proc = None
            self.spawned_pid = None
            if probe_cdp(self.chrome_port, timeout=0.7):
                return {"ok": False, "bridge": True, "running": True,
                        "error": "браузер не закрылся (возможно, запущен вручную с другим профилем)"}
            return {"ok": True, "bridge": True, "running": False, "port": self.chrome_port}

    # ---------------- HTTP-сервер ----------------

    def serve(self):
        socks = []
        for b in self.binds:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((b, self.port))
                s.listen(128)
                socks.append(s)
                print("[aat-bridge] listening on %s:%d -> chrome 127.0.0.1:%d (chrome: %s)"
                      % (b, self.port, self.chrome_port, self.chrome or "not found"), flush=True)
            except Exception as e:
                print("[aat-bridge] bind %s:%d failed: %s" % (b, self.port, e), flush=True)
        if not socks:
            print("[aat-bridge] no listening sockets — exit", flush=True)
            sys.exit(1)
        for s in socks:
            threading.Thread(target=self._accept_loop, args=(s,), daemon=True).start()
        while True:
            time.sleep(3600)

    def _accept_loop(self, srv):
        while True:
            try:
                conn, _addr = srv.accept()
            except Exception:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.settimeout(30)
            head, rest = read_head(conn)
            if head is None:
                conn.close()
                return
            lines = head.split(b"\r\n")
            parts = lines[0].decode("latin-1", "replace").split(" ")
            if len(parts) < 2:
                conn.close()
                return
            method, path = parts[0].upper(), parts[1]
            headers = {}
            for ln in lines[1:]:
                k, _, v = ln.partition(b":")
                headers[k.strip().lower().decode("latin-1")] = v.strip().decode("latin-1")
            body = rest
            try:
                cl = int(headers.get("content-length") or "0")
            except Exception:
                cl = 0
            while len(body) < cl:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                body += chunk
            if path.split("?")[0].startswith("/_aat/"):
                self._control(conn, path.split("?")[0], body)
                return
            self._proxy(conn, head, headers, body, path.split("?")[0])
        except Exception:
            try:
                conn.close()
            except Exception:
                pass

    def _control(self, conn, path: str, body: bytes):
        name = path[len("/_aat/"):]
        if name == "ping":
            respond(conn, 200, {"ok": True, "bridge": True, "instance": self.instance,
                                "platform": platform.system().lower(), "port": self.chrome_port})
        elif name == "status":
            respond(conn, 200, self.status())
        elif name == "launch":
            url = ""
            if body:
                try:
                    url = str((json.loads(body.decode("utf-8", "replace")) or {}).get("url") or "")
                except Exception:
                    url = ""
            respond(conn, 200, self.launch(url))
        elif name == "stop":
            respond(conn, 200, self.stop())
        else:
            respond(conn, 200, {"ok": False, "error": "unknown bridge method"})

    def _proxy(self, conn, head: bytes, headers: dict, body: bytes, path: str):
        is_ws = (headers.get("upgrade") or "").lower() == "websocket"
        rewrite = (not is_ws) and path in ("/json", "/json/version", "/json/list", "/json/new")
        try:
            up = socket.create_connection(("127.0.0.1", self.chrome_port), timeout=5)
        except Exception:
            if is_ws:
                try:
                    conn.close()
                except Exception:
                    pass
                return
            respond(conn, 503, {"ok": False, "error": "browser not running", "aat_bridge": True})
            return
        try:
            up.sendall(head + b"\r\n\r\n" + body)
            if rewrite:
                self._proxy_rewrite(up, conn, headers)
                return
            up.settimeout(None)
            conn.settimeout(None)
            threading.Thread(target=pipe, args=(conn, up), daemon=True).start()
            pipe(up, conn)
        except Exception:
            try:
                up.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def _proxy_rewrite(self, up, conn, req_headers: dict):
        """Ответ /json/*: 127.0.0.1:<chrome-port> → адрес моста (Host запроса)."""
        try:
            up.settimeout(15)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = up.recv(65536)
                if not chunk:
                    break
                data += chunk
                if len(data) > 4 * 1024 * 1024:
                    break
            head, _, body = data.partition(b"\r\n\r\n")
            if not head:
                respond(conn, 503, {"ok": False, "error": "empty CDP response", "aat_bridge": True})
                return
            lines = head.split(b"\r\n")
            hdrs = {}
            for ln in lines[1:]:
                k, _, v = ln.partition(b":")
                hdrs[k.strip().lower().decode("latin-1")] = v.strip().decode("latin-1")
            cl = None
            try:
                cl = int(hdrs.get("content-length") or "")
            except Exception:
                cl = None
            if cl is None or (hdrs.get("transfer-encoding") or "").lower() == "chunked":
                conn.sendall(data)
                conn.settimeout(None)
                threading.Thread(target=pipe, args=(conn, up), daemon=True).start()
                return
            while len(body) < cl:
                chunk = up.recv(65536)
                if not chunk:
                    break
                body += chunk
            host = (req_headers.get("host") or "").strip()
            if not host:
                try:
                    sip, sport = conn.getsockname()[:2]
                    host = "%s:%d" % (sip, sport)
                except Exception:
                    host = "127.0.0.1:%d" % self.chrome_port
            txt = body[:cl].decode("utf-8", "replace")
            for old in ("127.0.0.1:%d" % self.chrome_port, "localhost:%d" % self.chrome_port):
                txt = txt.replace(old, host)
            new_body = txt.encode("utf-8")
            out = [lines[0]]
            for ln in lines[1:]:
                k = ln.partition(b":")[0].strip().lower()
                if k in (b"content-length", b"connection", b"transfer-encoding"):
                    continue
                out.append(ln)
            out.append(b"Content-Length: %d" % len(new_body))
            out.append(b"Connection: close")
            conn.sendall(b"\r\n".join(out) + b"\r\n\r\n" + new_body)
            try:
                conn.close()
            except Exception:
                pass
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
        finally:
            try:
                up.close()
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser(description="AAT Bridge — хост-мост CDP-браузера для AI Agent Terminal")
    ap.add_argument("--port", type=int, default=int(os.environ.get("AAT_BRIDGE_PORT") or DEFAULT_PORT))
    ap.add_argument("--chrome-port", type=int,
                    default=int(os.environ.get("AAT_BRIDGE_CHROME_PORT") or DEFAULT_CHROME_PORT))
    ap.add_argument("--bind", default=os.environ.get("AAT_BRIDGE_BIND") or "",
                    help="адреса через запятую (по умолчанию: шлюзы docker-мостов + 127.0.0.1)")
    ap.add_argument("--profile", default=os.environ.get("AAT_CHROME_PROFILE")
                    or os.path.join(os.path.expanduser("~"), ".aat-chrome-profile"))
    ap.add_argument("--chrome", default=os.environ.get("AAT_CHROME") or "")
    ap.add_argument("--chrome-extra", default=os.environ.get("AAT_CHROME_EXTRA") or "",
                    help="доп. флаги браузера (строка)")
    a = ap.parse_args()
    binds = [x.strip() for x in (a.bind or "").split(",") if x.strip()] or default_binds()
    profile = os.path.abspath(os.path.expanduser(a.profile))
    br = Bridge(a.port, a.chrome_port, profile, binds, a.chrome or find_chrome(), a.chrome_extra)
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    except Exception:
        pass
    br.serve()


if __name__ == "__main__":
    main()
