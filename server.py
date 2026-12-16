#!/usr/bin/env python3
"""
server.py — веб-сервер агента на порту 8020.

  GET  /                — веб-чат (index.html)
  POST /api/agent       — {"message": "задача"} → {"steps": [...], "final": "..."}
  GET  /api/tools       — список инструментов
  GET  /api/memory      — память агента
  POST /api/memory/clear — очистить память
"""

import base64
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import datetime
import sys

from agent import run_agent, run_agent_stream, get_models_list, set_model, get_model
from real_tools import TOOLS, load_chat_log, _load_memory, _save_memory, GENERATED_DIR
import chats as chat_store
from domino import DominoGame
from agent import llm_chat_as
import auth
import files as file_store
import mcp_client
import providers
import settings
import cronjobs
import telegram_bot

SESSION_COOKIE = "ai_session"

GAME = {"g": None}
BRAIN = {"brain": "algo", "model": None}


def _store_steps(steps) -> list:
    """Шаги инструментов для сохранения в историю чата (результат обрезаем до 20000 символов)."""
    out = []
    for st in (steps or []):
        try:
            out.append({"tool": str(st.get("tool") or ""), "args": st.get("args") or {},
                        "result": str(st.get("result") or "")[:20000]})
        except Exception:
            pass
    return out


def _parse_loose_json(raw: str):
    """Вырезать первый JSON-объект из ответа модели."""
    if not raw:
        return None
    s = raw.strip()
    if s.startswith("```"):
        s = s.strip("`")
        if s.lower().startswith("json"):
            s = s[4:]
    a, b = s.find("{"), s.rfind("}")
    if a == -1 or b <= a:
        return None
    try:
        return json.loads(s[a:b + 1])
    except Exception:
        return None


def _domino_llm_move(g, model: str, attempts: int = 2):
    """Ход агента, который выбирает LLM. С арбитром и форс-ходом."""
    legal = g.agent_legal_moves()
    if not legal:
        return g.agent_draw() if g.boneyard else g.agent_pass()

    hand = ", ".join(f"{a}:{b}" for a, b in g.agent)
    field_txt = " | ".join(f"{a}:{b}" for a, b in g.board) or "пусто"
    history = g.history[-6:]
    hist_txt = "; ".join(
        ("ВЫ" if h["who"] == "player" else "ТЫ") + f" {h['tile'][0]}:{h['tile'][1]} " +
        ("влево" if h.get("side") == "left" else "вправо")
        for h in history
    ) or "ходов ещё не было"

    prompt = (
        "Партия в домино. Числа — это точки на половинах кости (0..6).\n"
        f"Поле слева направо: {field_txt}\n"
        f"Открытые концы: слева {g.left}, справа {g.right}.\n"
        f"Последние ходы: {hist_txt}\n"
        f"Твоя рука: {hand}\n"
        "Твои допустимые ходы: " + json.dumps(legal, ensure_ascii=False) + "\n"
        'Ответь СТРОГО одним JSON без текста: {"tile":[a,b],"side":"left"} '
        'или {"action":"draw"} или {"action":"pass"}.'
    )
    messages = [
        {"role": "system", "content": "Ты игрок в домино. Отвечай только JSON, без пояснений."},
        {"role": "user", "content": prompt},
    ]
    g.agent_last_prompt = prompt

    for _ in range(attempts):
        try:
            raw = llm_chat_as(model, messages, timeout=120)
        except Exception as e:
            g.agent_errors += 1
            g.agent_last_raw = f"error: {e}"
            continue
        g.agent_last_raw = (raw or "")[:400]
        data = _parse_loose_json(raw)
        if not data:
            g.agent_errors += 1
            continue
        act = str(data.get("action", "")).lower()
        if act == "draw":
            return g.agent_draw()
        if act == "pass":
            return g.agent_pass()
        tile = data.get("tile")
        side = data.get("side", "auto")
        if isinstance(tile, (list, tuple)) and len(tile) == 2:
            try:
                tile = (int(tile[0]), int(tile[1]))
            except Exception:
                g.agent_errors += 1
                continue
            r = g.apply_agent_move(tile, side if side in ("left", "right") else "auto")
            if r.get("ok"):
                return r
        g.agent_errors += 1

    first = legal[0]
    return g.apply_agent_move(first["tile"], first["side"])


def _safe_image_name(name: str) -> str:
    """Только имя файла из generated/: без путей, только png/svg."""
    name = (name or "").strip().replace("\\", "/").split("/")[-1]
    if not name or name.startswith("."):
        return ""
    if not re.match(r"^[\w\-. ]+\.(png|svg)$", name, re.IGNORECASE):
        return ""
    return name


def _context_history(chat_id: str, exclude_id: int):
    """История для контекста модели по настройкам context_scope / context_limit."""
    try:
        cfg = settings.load()
        scope = cfg.get("context_scope") or "all"
        limit = cfg.get("context_limit", 2)
        return chat_store.context_messages(chat_id, scope=scope, limit=limit, exclude_id=exclude_id or 0)
    except Exception as e:
        print("[ctx] error:", e, file=sys.stderr)
        return []


def _attachments_markdown(files_list):
    """Markdown-ссылки на вложения для сохранённого сообщения пользователя."""
    parts = []
    for f in files_list or []:
        rel = f.get("path") or ""
        if not rel:
            continue
        q = urllib.parse.quote(rel)
        name = (f.get("name") or rel).replace("[", "(").replace("]", ")")
        if f.get("kind") == "image":
            parts.append(f"![{name}](/api/files/raw?path={q})")
        else:
            parts.append(f"📎 [{name}](/api/files/raw?path={q})")
    return ("\n\n" + "\n\n".join(parts)) if parts else ""


def _images_delete(name: str):
    """Удалить изображение и его пару (.svg/.png с тем же именем)."""
    safe = _safe_image_name(name)
    if not safe:
        return {"ok": False, "error": "недопустимое имя файла"}
    base = GENERATED_DIR.resolve()
    stem = (base / safe).stem
    deleted = []
    for ext in (".png", ".svg"):
        p = base / (stem + ext)
        try:
            if base not in p.resolve().parents:
                continue
            if p.exists():
                p.unlink()
                deleted.append(p.name)
        except Exception as e:
            return {"ok": False, "error": f"{p.name}: {e}"}
    if not deleted:
        return {"ok": False, "error": "файл не найден"}
    return {"ok": True, "deleted": deleted}


def _autosave_svg(text: str) -> str:
    """Если модель написала SVG-код в ответе — сохранить в галерею и показать картинку."""
    if not text or "/generated/" in text:
        return text

    blocks = re.findall(r"(<svg[\s\S]*?</svg>)", text, re.IGNORECASE)
    if not blocks:
        # незакрытый SVG (оборвался по лимиту) — пробуем закрыть и отрендерить, что есть
        m = re.search(r"(<svg[\s\S]*)$", text, re.IGNORECASE)
        if not m:
            return text
        blocks = [m.group(1).rstrip() + "\n</svg>"]

    previews = []
    try:
        GENERATED_DIR.mkdir(parents=True, exist_ok=True)
        for idx, svg in enumerate(blocks[:3]):
            svg = svg.strip()
            if not svg.lower().startswith("<svg"):
                continue
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
            svg_path = GENERATED_DIR / f"svg_{ts}_{idx}.svg"
            svg_path.write_text(svg, encoding="utf-8")
            png_path = svg_path.with_suffix(".png")
            ok = False
            try:
                subprocess.run(["rsvg-convert", "-w", "1600", "-o", str(png_path), str(svg_path)],
                               check=True, timeout=90, capture_output=True)
                ok = png_path.exists() and png_path.stat().st_size > 0
            except Exception:
                ok = False
            if not ok:
                try:
                    subprocess.run(["convert", str(svg_path), "-background", "none", str(png_path)],
                                   check=True, timeout=90, capture_output=True)
                    ok = png_path.exists() and png_path.stat().st_size > 0
                except Exception:
                    ok = False
            previews.append(png_path.name if ok else svg_path.name)
    except Exception:
        return text

    if not previews:
        return text
    extra = "\n\n" + "\n\n".join(f"![SVG-изображение](/generated/{n})" for n in previews)
    return text + extra


def _agent_step(g):
    if g.brain == "algo" or not g.model:
        return g.play_agent()
    return _domino_llm_move(g, g.model)


def _after_player_move():
    """После хода игрока — серия ходов агента (алгоритм или модель)."""
    g = GAME["g"]
    actions = []
    for _ in range(16):
        if g.turn != "agent" or g.winner:
            break
        r = _agent_step(g)
        if not r.get("ok"):
            break
        actions.append({k: r[k] for k in ("action", "tile", "side") if k in r})
    return actions

BASE_DIR = Path(__file__).parent.resolve()

# пути, доступные без входа
PUBLIC_PATHS = {
    "/login", "/login.html", "/auth/request", "/auth/verify", "/auth/pin",
    "/auth/logout", "/auth/state", "/favicon.ico", "/robots.txt",
    "/assets/ai-agent-16x9.png",
    "/assets/og-cover.jpg",
    "/assets/logo.png",
    "/manifest.webmanifest", "/assets/icon-192.png", "/assets/icon-512.png",
    "/icon.svg", "/icon-192.png", "/icon-512.png",
    "/favicon-16x16.png", "/favicon-32x32.png", "/favicon-48x48.png",
    "/favicon-96x96.png", "/favicon-192x192.png",
    "/assets/apple-touch-icon.png",
    "/assets/icon-192-v4.png", "/assets/icon-512-v4.png",
    "/assets/icon-192-v5.png", "/assets/icon-512-v5.png",
}


class Handler(SimpleHTTPRequestHandler):
    directory = str(BASE_DIR)

    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".html": "text/html; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".webmanifest": "application/manifest+json",
    }

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache, no-store")
        super().end_headers()

    def log_message(self, fmt, *args):
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {fmt % args}", file=sys.stderr)

    # ---------------- API ----------------

    def _base_url(self):
        env = (os.environ.get("SITE_URL") or "").strip().rstrip("/")
        # ????????? ?????? ?? ??????? ??? ????????: ????? ???????? Host ???????
        if env.startswith("http") and "localhost" not in env and "127.0.0.1" not in env:
            return env
        proto = (self.headers.get("X-Forwarded-Proto") or "http").lower()
        host = self.headers.get("Host") or "localhost"
        return f"{proto}://{host}"

    def _serve_html_dynamic(self, name: str):
        p = BASE_DIR / name
        if not p.exists():
            return self._json({"error": f"{name} missing"}, 500)
        body = p.read_text(encoding="utf-8").replace("{{BASE_URL}}", self._base_url()).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self, max_bytes: int = 60 * 1024 * 1024):
        try:
            n = int(self.headers.get("Content-Length", 0))
        except Exception:
            n = 0
        if not n:
            return {}
        if n > max_bytes:
            raise ValueError("body too large")
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    # ---------------- AUTH ----------------

    def _is_https(self):
        return (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"

    def _client_ip(self):
        xff = self.headers.get("X-Forwarded-For")
        if xff:
            return xff.split(",")[0].strip()
        return (self.client_address[0] if self.client_address else "") or ""

    def _cookie(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip() == name:
                    return v.strip()
        return ""

    def _session(self):
        return auth.get_session(self._cookie(SESSION_COOKIE))

    def _json_cookie(self, obj, token=None, code=200, clear=False):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if clear:
            self.send_header(
                "Set-Cookie",
                f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict",
            )
        elif token:
            secure = "; Secure" if self._is_https() else ""
            self.send_header(
                "Set-Cookie",
                f"{SESSION_COOKIE}={token}; Path=/; Max-Age={auth.SESSION_TTL}; "
                f"HttpOnly; SameSite=Strict{secure}",
            )
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location, code=302):
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _guard(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path or "/"
        host_hdr = self.headers.get("Host") or ""
        host = host_hdr.split(":")[0]

        # снаружи — только https
        if (not self._is_https()
                and host and "." in host
                and not host.replace(".", "").isdigit()
                and host != "localhost"):
            target = "https://" + host + (path or "/")
            if parsed.query:
                target += "?" + parsed.query
            return self._redirect(target, 301) or False

        # CSRF: POST на /auth/* только со своего origin
        if self.command == "POST" and path.startswith("/auth/"):
            origin = self.headers.get("Origin") or ""
            if origin:
                ohost = urllib.parse.urlparse(origin).netloc.lower()
                if ohost and ohost != host_hdr.lower():
                    self._json({"ok": False, "error": "bad origin"}, 403)
                    return False

        if not auth.enabled():
            return True
        if path in PUBLIC_PATHS:
            return True
        if self._session():
            return True
        if path.startswith("/api/"):
            self._json({"error": "unauthorized", "login": "/login"}, 401)
        else:
            self._redirect("/login")
        return False

    def _serve_login(self):
        if not auth.enabled():
            return self._redirect("/")
        if self._session():
            return self._redirect("/")
        p = BASE_DIR / "login.html"
        if not p.exists():
            return self._json({"error": "login.html missing"}, 500)
        body = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        if not self._guard():
            return
        return super().do_HEAD()

    def do_POST(self):
        if not self._guard():
            return

        if self.path in ("/auth/request", "/auth/verify", "/auth/pin"):
            try:
                data = self._body()
                if self.path == "/auth/request":
                    res = auth.request_code(data.get("email") or "", self._client_ip())
                    return self._json(res, 200 if res.get("ok") else 429)
                if self.path == "/auth/verify":
                    res = auth.verify_code(
                        data.get("email") or "", data.get("code") or "", self._client_ip()
                    )
                    return self._json(res, 200 if res.get("ok") else 400)
                res = auth.confirm_pin(
                    data.get("pending") or "", data.get("pin") or "",
                    self._client_ip(), self.headers.get("User-Agent") or "",
                )
                if res.get("ok"):
                    return self._json_cookie({"ok": True, "pin_set": True}, token=res.get("session"))
                return self._json(res, 429 if res.get("blocked") else 400)
            except Exception as e:
                print("[auth] error:", type(e).__name__, str(e)[:200], file=sys.stderr)
                return self._json({"ok": False, "error": "Внутренняя ошибка входа"}, 500)

        if self.path == "/auth/logout":
            auth.revoke(self._cookie(SESSION_COOKIE))
            return self._json_cookie({"ok": True}, clear=True)

        if self.path == "/api/settings":
            _patch = self._body()
            _s_res = settings.save(_patch)
            if isinstance(_patch, dict) and "cron_tz" in _patch:
                try:
                    cronjobs.recalc()
                except Exception:
                    pass
            try:
                telegram_bot.on_settings_saved()
            except Exception:
                pass
            return self._json(_s_res)

        if self.path.startswith("/api/providers/"):
            data = self._body()
            action = self.path.split("/api/providers/", 1)[1].strip("/")
            if action == "save":
                return self._json(providers.upsert_provider(data))
            if action == "delete":
                return self._json(providers.delete_provider((data.get("id") or "").strip()))
            if action == "test":
                return self._json(providers.test_provider(
                    data.get("base_url") or "", data.get("api_key") or ""))
            if action == "models":
                return self._json(providers.fetch_models((data.get("id") or "").strip()))
            if action == "model/add":
                return self._json(providers.add_model(
                    (data.get("id") or "").strip(), data.get("model") or ""))
            if action == "model/remove":
                return self._json(providers.remove_model(
                    (data.get("id") or "").strip(), data.get("model") or ""))
            return self._json({"ok": False, "error": "unknown action"}, 404)

        if self.path == "/api/cron/save":
            data = self._body()
            res = cronjobs.save_job(data)
            return self._json(res, 200 if res.get("ok") else 400)
        if self.path == "/api/cron/delete":
            data = self._body()
            res = cronjobs.delete_job((data.get("id") or "").strip())
            return self._json(res, 200 if res.get("ok") else 400)
        if self.path == "/api/cron/toggle":
            data = self._body()
            res = cronjobs.toggle_job((data.get("id") or "").strip(), bool(data.get("enabled")))
            return self._json(res, 200 if res.get("ok") else 400)
        if self.path == "/api/cron/run":
            data = self._body()
            res = cronjobs.run_job_now((data.get("id") or "").strip())
            return self._json(res, 200 if res.get("ok") else 400)
        if self.path == "/api/telegram/test":
            data = self._body()
            res = cronjobs.telegram_send("AI Agent Terminal: тестовое сообщение — связь с Telegram работает.",
                                         chat_id=(data.get("chat_id") or "").strip() or None)
            return self._json(res, 200 if res.get("ok") else 400)

        if self.path == "/api/mcp/save":
            data = self._body()
            res = mcp_client.save_server(data)
            return self._json(res, 200 if res.get("ok") else 400)
        if self.path == "/api/mcp/delete":
            data = self._body()
            res = mcp_client.delete_server((data.get("id") or "").strip())
            return self._json(res, 200 if res.get("ok") else 400)
        if self.path == "/api/mcp/toggle":
            data = self._body()
            res = mcp_client.toggle_server((data.get("id") or "").strip(), bool(data.get("enabled")))
            return self._json(res, 200 if res.get("ok") else 400)
        if self.path == "/api/mcp/tool_toggle":
            data = self._body()
            res = mcp_client.toggle_tool((data.get("id") or "").strip(),
                                         (data.get("tool") or "").strip(),
                                         bool(data.get("enabled")))
            return self._json(res, 200 if res.get("ok") else 400)
        if self.path == "/api/mcp/confirm":
            data = self._body()
            res = mcp_client.confirm_proposal((data.get("id") or "").strip(), bool(data.get("accept")))
            return self._json(res, 200 if res.get("ok") else 400)
        if self.path == "/api/mcp/test":
            data = self._body()
            res = mcp_client.test_server(data)
            return self._json(res, 200 if res.get("ok") else 400)

        if self.path == "/api/server/restart":
            self._json({"ok": True, "message": "restarting"})
            try:
                def _do_restart():
                    time.sleep(1.0)
                    script = os.path.abspath(sys.argv[0])
                    os.execv(sys.executable, [sys.executable, script])
                threading.Thread(target=_do_restart, daemon=True).start()
            except Exception as e:
                print("[restart] error:", e, file=sys.stderr)
            return

        if self.path == "/api/files/save":
            try:
                data = self._body()
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 413)
            res = file_store.save_text(data.get("path") or "", data.get("content"))
            return self._json(res, 200 if res.get("ok") else 400)

        if self.path == "/api/files/upload":
            try:
                data = self._body()
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 413)
            name = data.get("name") or "file"
            raw = data.get("data") or ""
            if isinstance(raw, str) and raw.startswith("data:") and "," in raw:
                raw = raw.split(",", 1)[1]
            try:
                blob = base64.b64decode(raw)
            except Exception:
                return self._json({"ok": False, "error": "bad base64"}, 400)
            res = file_store.save_upload(name, blob)
            return self._json(res, 200 if res.get("ok") else 400)

        if self.path == "/api/files/delete":
            data = self._body()
            res = file_store.delete_path(data.get("path") or "")
            return self._json(res, 200 if res.get("ok") else 400)

        if self.path == "/api/images/delete":
            data = self._body()
            res = _images_delete(data.get("name") or "")
            return self._json(res, 200 if res.get("ok") else 400)

        if self.path == "/api/domino/new":
            GAME["g"] = DominoGame()
            g = GAME["g"]
            g.brain = BRAIN["brain"]
            g.model = BRAIN["model"]
            actions = _after_player_move() if g.turn == "agent" else []
            return self._json({"ok": True, "state": g.state(), "actions": actions})

        if self.path == "/api/domino/brain":
            data = self._body()
            brain = (data.get("brain") or "algo").strip()
            model = data.get("model") or None
            if brain != "algo" and not model:
                return self._json({"ok": False, "error": "Для модели нужен model id"}, 400)
            BRAIN["brain"] = brain
            BRAIN["model"] = model if brain != "algo" else None
            g = GAME["g"]
            if g is not None:
                g.brain = BRAIN["brain"]
                g.model = BRAIN["model"]
            return self._json({
                "ok": True,
                "brain": BRAIN["brain"],
                "model": BRAIN["model"],
                "state": g.state() if g is not None else None,
            })

        if self.path == "/api/domino/play":
            g = GAME["g"]
            if g is None:
                return self._json({"ok": False, "error": "Игра не начата"}, 400)
            data = self._body()
            tile = data.get("tile")
            side = data.get("side", "auto")
            if not tile or len(tile) != 2:
                return self._json({"ok": False, "error": "Нужна кость [a,b]"}, 400)
            res = g.play_player(tuple(tile), side)
            if not res.get("ok"):
                return self._json({"ok": False, "error": res.get("error"), "state": g.state()}, 400)
            actions = _after_player_move()
            return self._json({"ok": True, "state": g.state(), "actions": actions})

        if self.path == "/api/domino/draw":
            g = GAME["g"]
            if g is None:
                return self._json({"ok": False, "error": "Игра не начата"}, 400)
            res = g.draw_player()
            return self._json({"ok": res.get("ok"), "error": res.get("error"), "state": g.state()},
                              200 if res.get("ok") else 400)

        if self.path == "/api/domino/pass":
            g = GAME["g"]
            if g is None:
                return self._json({"ok": False, "error": "Игра не начата"}, 400)
            res = g.pass_player()
            if not res.get("ok"):
                return self._json({"ok": False, "error": res.get("error"), "state": g.state()}, 400)
            actions = _after_player_move()
            return self._json({"ok": True, "state": g.state(), "actions": actions})

        if self.path == "/api/chats/new":
            chat = chat_store.new_chat()
            return self._json({"ok": True, "chat": chat})

        if self.path == "/api/chats/delete":
            cid = (self._body().get("chat_id") or "").strip()
            if not cid:
                return self._json({"ok": False, "error": "Нужен chat_id"}, 400)
            n = chat_store.delete_chat(cid)
            return self._json({"ok": True, "deleted_messages": n})

        if self.path == "/api/chats/rename":
            data = self._body()
            cid = (data.get("chat_id") or "").strip()
            title = (data.get("title") or "").strip()
            if not cid:
                return self._json({"ok": False, "error": "Нужен chat_id"}, 400)
            chat_store.rename_chat(cid, title)
            return self._json({"ok": True})

        if self.path == "/api/messages/delete":
            mid = self._body().get("id")
            try:
                mid = int(mid)
            except Exception:
                return self._json({"ok": False, "error": "Нужен id"}, 400)
            return self._json({"ok": chat_store.delete_message(mid)})

        if self.path == "/api/agent/stream":
            data = self._body()
            msg = (data.get("message") or "").strip()
            att = file_store.prepare_attachments(data.get("attachments") or [])
            if not msg and att.get("files"):
                msg = "Посмотри вложение"
            if not msg:
                return self._json({"error": "empty message"}, 400)
            chat_id = (data.get("chat_id") or "").strip()
            if not chat_id:
                chat_id = chat_store.new_chat()["id"]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            def sse(obj):
                try:
                    self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                except Exception:
                    pass

            try:
                stored = msg + _attachments_markdown(att.get("files"))
                user_mid = chat_store.add_message(chat_id, "user", stored)
                sse({"type": "start", "chat_id": chat_id, "user_mid": user_mid})
                history = _context_history(chat_id, user_mid)
                _lang = str(data.get("lang") or "en").lower()
                if _lang not in ("ru", "en"):
                    _lang = "en"
                result = run_agent_stream(msg, sse, attachments=att, history=history, lang=_lang)
                final = _autosave_svg(result.get("final") or "")
                result["final"] = final
                asst_mid = chat_store.add_message(chat_id, "assistant", final, steps=_store_steps(result.get("steps")))
                sse({"type": "done", "chat_id": chat_id, "assistant_mid": asst_mid, "final": final})
            except Exception as e:
                sse({"type": "error", "message": str(e)})
            return

        if self.path == "/api/agent":
            data = self._body()
            msg = (data.get("message") or "").strip()
            att = file_store.prepare_attachments(data.get("attachments") or [])
            if not msg and att.get("files"):
                msg = "Посмотри вложение"
            if not msg:
                return self._json({"error": "Пустое сообщение"}, 400)
            chat_id = (data.get("chat_id") or "").strip()
            if not chat_id:
                chat_id = chat_store.new_chat()["id"]
            try:
                user_mid = chat_store.add_message(chat_id, "user", msg + _attachments_markdown(att.get("files")))
                history = _context_history(chat_id, user_mid)
                _lang = str(data.get("lang") or "en").lower()
                if _lang not in ("ru", "en"):
                    _lang = "en"
                result = run_agent(msg, attachments=att, history=history, lang=_lang)
                result["final"] = _autosave_svg(result.get("final") or "")
                asst_mid = chat_store.add_message(chat_id, "assistant", result.get("final") or "", steps=_store_steps(result.get("steps")))
                result["chat_id"] = chat_id
                result["message_ids"] = {"user": user_mid, "assistant": asst_mid}
                self._json(result)
            except Exception as e:
                self._json({"error": str(e)}, 500)

        elif self.path == "/api/model/set":
            model_id = self._body().get("model", "").strip()
            if not model_id:
                return self._json({"ok": False, "error": "Пустой model"}, 400)
            res = set_model(model_id)
            if not res["ok"]:
                return self._json({"ok": False, "error": f"Неизвестная модель: {model_id}"}, 404)
            return self._json({**res, "message": f"Модель переключена: {res['model']['name']}"})

        elif self.path == "/api/memory/clear":
            mem = _load_memory()
            mem["facts"] = []
            mem["chat_log"] = []
            _save_memory(mem)
            self._json({"ok": True, "message": "Память очищена"})

        else:
            self._json({"error": "Неизвестный эндпоинт"}, 404)

    def do_GET(self):
        if not self._guard():
            return

        _path = urllib.parse.urlparse(self.path).path
        if _path in ("/", "/index.html"):
            return self._serve_html_dynamic("index.html")
        if _path == "/domino.html":
            return self._serve_html_dynamic("domino.html")
        if _path in ("/login", "/login.html"):
            return self._serve_login()
        if _path == "/auth/state":
            s = self._session()
            return self._json({
                "authed": (not auth.enabled()) or bool(s),
                "pin_set": auth.pin_is_set(),
                "expires": (s or {}).get("expires"),
            })

        if _path == "/api/prompt":
            from agent import SYSTEM_PROMPT as _DEF
            return self._json({"default": _DEF,
                               "current": (settings.load().get("system_prompt") or "")})

        if _path == "/api/settings":
            return self._json(settings.load())

        if _path == "/api/providers":
            return self._json({"providers": providers.list_providers()})

        if _path == "/api/images/download":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = _safe_image_name((qs.get("name") or [""])[0])
            if not name:
                return self._json({"ok": False, "error": "недопустимое имя"}, 400)
            p = GENERATED_DIR / name
            if not p.exists():
                return self._json({"ok": False, "error": "не найдено"}, 404)
            blob = p.read_bytes()
            ctype = "image/svg+xml" if name.lower().endswith(".svg") else "image/png"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)
            return

        if _path == "/api/cron":
            cfg = settings.load()
            return self._json({"ok": True, "jobs": cronjobs.list_jobs(),
                               "tz": cfg.get("cron_tz") or "",
                               "tz_effective": settings.effective_cron_tz(cfg),
                               "telegram_token_set": bool((cfg.get("telegram_bot_token") or "").strip()),
                               "telegram_chat_id": cfg.get("telegram_chat_id") or ""})
        if _path == "/api/mcp":
            return self._json(mcp_client.list_servers())
        if _path == "/api/mcp/presets":
            return self._json({"presets": mcp_client.presets()})
        if _path == "/api/mcp/tools":
            return self._json(mcp_client.get_registry())

        if _path == "/api/files":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rel = (qs.get("path") or [""])[0]
            res = file_store.list_files(rel)
            return self._json(res, 200 if res.get("ok") else 400)

        if _path == "/api/files/raw":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rel = (qs.get("path") or [""])[0]
            dl = (qs.get("download") or [""])[0] == "1"
            p, ctype, inline = file_store.raw_file(rel)
            if p is None:
                return self._json({"error": "not found"}, 404)
            try:
                blob = p.read_bytes()
            except Exception as e:
                return self._json({"error": str(e)}, 500)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("X-Content-Type-Options", "nosniff")
            disp = "inline" if (inline and not dl) else "attachment"
            ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", p.name) or "file"
            fn = urllib.parse.quote(p.name)
            self.send_header("Content-Disposition",
                             f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{fn}")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)
            return

        if self.path.startswith("/api/chats/messages"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cid = (qs.get("chat_id") or [""])[0]
            if not cid:
                return self._json({"ok": False, "error": "Нужен chat_id"}, 400)
            return self._json({"ok": True, "messages": chat_store.get_messages(cid)})

        if self.path.startswith("/api/chats/search"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            q = (qs.get("q") or [""])[0]
            return self._json({"ok": True, "results": chat_store.search(q, 8) if q else []})

        if self.path == "/api/chats":
            return self._json({"ok": True, "chats": chat_store.list_chats()})

        if self.path == "/api/domino":
            g = GAME["g"]
            if g is None:
                return self._json({"ok": False, "error": "Игра не начата"}, 404)
            return self._json({"ok": True, "state": g.state()})

        if self.path == "/api/models":
            return self._json({
                "models": get_models_list(),
                "current": get_model(),
            })

        if self.path == "/api/tools":
            return self._json({
                name: {"description": spec["description"], "args": spec["args"]}
                for name, spec in TOOLS.items()
            })
        if self.path == "/api/images":
            items = []
            if GENERATED_DIR.exists():
                for p in sorted(GENERATED_DIR.glob("*.png"), key=lambda x: x.stat().st_mtime, reverse=True):
                    st = p.stat()
                    items.append({
                        "name": p.name,
                        "url": "/generated/" + p.name,
                        "size": st.st_size,
                        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%d.%m %H:%M"),
                    })
            return self._json({"images": items})
        if self.path == "/api/memory":
            return self._json(_load_memory())
        if _path.startswith(("/css/", "/assets/", "/generated/")) or _path in (
            "/favicon.ico", "/robots.txt", "/manifest.webmanifest",
            "/icon.svg", "/icon-192.png", "/icon-512.png",
            "/favicon-16x16.png", "/favicon-32x32.png", "/favicon-48x48.png",
            "/favicon-96x96.png", "/favicon-192x192.png",
        ):
            if ".." in _path:
                return self._json({"error": "not found"}, 404)
            if _path.startswith("/generated/") and not re.search(r"\.(png|svg)$", _path, re.IGNORECASE):
                return self._json({"error": "not found"}, 404)
            return super().do_GET()
        return self._json({"error": "not found"}, 404)


def main():
    port = 8020
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("=" * 56)
    print("🤖 AI AGENT SERVER")
    print(f"   http://localhost:{port}")
    print(f"   Инструментов: {len(TOOLS)} | Память: memory.json")
    print("=" * 56)
    try:
        cronjobs.start()
    except Exception as e:
        print("[cron] start error:", e, file=sys.stderr)
    try:
        telegram_bot.start()
    except Exception as e:
        print("[telegram] start error:", e, file=sys.stderr)
    try:
        providers.refresh_contexts_async()
    except Exception as e:
        print("[providers] ctx refresh start error:", e, file=sys.stderr)
    try:
        if mcp_client.ensure_defaults():
            print("   MCP: добавлен Playwright (headless Chromium) по умолчанию")
            threading.Thread(target=mcp_client.refresh_registry, daemon=True).start()
    except Exception as e:
        print("[mcp] ensure_defaults error:", e, file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
