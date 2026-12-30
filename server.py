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
import gzip
import getpass
import hashlib
import hmac
import json
import os
import posixpath
import queue
import re
import shutil
import signal
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import datetime
import sys

from agent import run_agent, run_agent_stream, get_models_list, set_model, get_model, set_llm_session
from real_tools import TOOLS, load_chat_log, _load_memory, _save_memory, GENERATED_DIR, read_capped
import chats as chat_store
from domino import DominoGame
import cards as cardgames
from agent import llm_chat_as
import auth
import cdp_browser
import files as file_store
import mcp_client
import providers
import settings
import cronjobs
import telegram_bot

SESSION_COOKIE = "ai_session"

# Активные SSE-прогоны агента: chat_id -> очередь доп. сообщений (follow-up во время ответа)
_ACTIVE_RUNS = {}
_ACTIVE_RUNS_LOCK = threading.Lock()


class _RunSteer:
    def __init__(self):
        self._lock = threading.Lock()
        self._q = []
        self._cancelled = False

    def push(self, text: str):
        with self._lock:
            self._q.append(str(text))

    def drain(self):
        with self._lock:
            if not self._q:
                return []
            items = self._q[:]
            self._q.clear()
            return items

    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._q)

    def cancel(self):
        """Отменить прогон: агент досрочно выходит из цикла (Stop в UI)."""
        with self._lock:
            self._cancelled = True

    def is_cancelled(self) -> bool:
        with self._lock:
            return bool(self._cancelled)

# Живой предпросмотр HTML в sandbox-iframe: доступ по краткоживущему токену в пути
# (sandbox-iframe имеет opaque origin и не отправляет SameSite=Strict cookie сессии).
PREVIEW_TTL = 7200
_PREVIEW_SECRET = os.urandom(32).hex()


def _preview_make_token(prefix: str) -> str:
    exp = int(time.time()) + PREVIEW_TTL
    pb = base64.urlsafe_b64encode((prefix or "").encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(_PREVIEW_SECRET.encode("ascii"),
                   ("%s|%d" % (prefix or "", exp)).encode("utf-8"),
                   hashlib.sha256).hexdigest()[:40]
    return "%s.%d.%s" % (pb, exp, sig)


def _preview_check_token(tok: str):
    """Вернуть prefix каталога из токена или None (истёк/подделан)."""
    try:
        pb, exp_s, sig = tok.split(".", 2)
        exp = int(exp_s)
    except Exception:
        return None
    if exp < int(time.time()):
        return None
    pad = "=" * ((4 - len(pb) % 4) % 4)
    try:
        prefix = base64.urlsafe_b64decode((pb + pad).encode("ascii")).decode("utf-8") if pb else ""
    except Exception:
        return None
    good = hmac.new(_PREVIEW_SECRET.encode("ascii"),
                    ("%s|%d" % (prefix, exp)).encode("utf-8"),
                    hashlib.sha256).hexdigest()[:40]
    if not hmac.compare_digest(good, sig):
        return None
    return prefix

GAME = {"g": None}
BRAIN = {"brain": "algo", "model": None}
CARDS = {"g": None}


def _cards_model_action(g, actor) -> bool:
    """Ask the model for one legal card-game action; fall back to the algorithm."""
    model = (g.models[actor] or "").strip()
    msgs = g.model_messages(actor)
    for attempt in range(2):
        raw = ""
        if model:
            try:
                raw = llm_chat_as(model, msgs, timeout=90)
            except Exception as e:
                print("[cards] model error:", type(e).__name__, str(e)[:160], file=sys.stderr)
                raw = ""
        data = _parse_loose_json(raw)
        cand = None
        if isinstance(data, dict):
            act = data.get("action") if isinstance(data.get("action"), dict) else data
            typ = str(act.get("type") or act.get("action") or "").strip().lower()
            if typ in ("take", "hit", "stand", "done"):
                cand = {"type": typ}
            elif typ in ("attack", "defend"):
                cand = {"type": typ, "card": act.get("card")}
        if cand:
            res = g.apply_action(actor, cand)
            if res.get("ok"):
                return True
            if attempt == 0 and raw:
                msgs = msgs + [
                    {"role": "assistant", "content": str(raw)[:2000]},
                    {"role": "user", "content": "Invalid action: " + str(res.get("error")) + ". Reply with ONE legal JSON action from the list above."},
                ]
                continue
        elif attempt == 0 and raw:
            msgs = msgs + [
                {"role": "assistant", "content": str(raw)[:2000]},
                {"role": "user", "content": "Reply with ONE legal JSON object only, no extra text."},
            ]
            continue
    fallback = g.algo_action(actor)
    if fallback:
        try:
            g.apply_action(actor, fallback)
        except Exception:
            pass
    return False


def _dom_lang(data=None, qs=None):
    v = ""
    if isinstance(data, dict):
        v = str(data.get("lang") or "")
    if not v and isinstance(qs, dict):
        q = qs.get("lang")
        if isinstance(q, list):
            q = q[0] if q else ""
        v = str(q or "")
    return "ru" if v.strip().lower() == "ru" else "en"


def _dom_t(lang, ru, en):
    return en if lang == "en" else ru


def _store_steps(steps) -> list:
    """Шаги инструментов для сохранения в историю чата (результат обрезаем до 20000 символов)."""
    out = []
    for st in (steps or []):
        try:
            out.append({"tool": str(st.get("tool") or ""), "args": st.get("args") or {},
                        "result": str(st.get("result") or "")[:60000]})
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
        turn = data.get("turn", "auto")
        if isinstance(tile, (list, tuple)) and len(tile) == 2:
            try:
                tile = (int(tile[0]), int(tile[1]))
            except Exception:
                g.agent_errors += 1
                continue
            r = g.apply_agent_move(
                tile,
                side if side in ("left", "right") else "auto",
                turn if turn in ("straight", "left", "right", "auto", "cross") else "auto",
            )
            if r.get("ok"):
                return r
        g.agent_errors += 1

    first = legal[0]
    return g.apply_agent_move(first["tile"], first.get("side", "auto"), first.get("turn", "auto"))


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


def _schedule_compaction(chat_id: str):
    """После ответа ассистента: если в чате >= 128 несжатых — поставить запрос на сжатие (уведомление в чате)."""
    try:
        import compactor
        compactor.maybe_request(chat_id)
    except Exception as e:
        print("[compact] request error:", e, file=sys.stderr)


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


# ================= SELF-UPDATE (GitHub Releases) =================
UPDATE_REPO = "Matros777/ai-agent-terminal"
UPDATE_CHECK_TTL = 180           # сек: кэш результата проверки (опрос из UI каждые 45 с — новый релиз виден ≤ ~3 мин)
UPDATE_SKIP_TOP = {"data", "generated", "workspace", ".git", ".env", "__pycache__", "node_modules", "memory.json"}
UPDATE_BACKUPS_KEEP = 5          # сколько бэкапов data/update-backup/<ts>/ хранить

# Офлайн-проверка подписи релиза (без GitHub API): SSH-подпись файла SHA256SUMS.txt (ассет SHA256SUMS.txt.sig).
# Публичный ключ вшит в код; приватный ключ — только у владельца репозитория (WSL ~/.ssh/github_signing).
UPDATE_SIGN_PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICWW9HSdECPzc5z6/uZWANYjIlAEZaTDSvPqVCikx/A4"
UPDATE_SIGN_PRINCIPAL = "69822306+Matros777@users.noreply.github.com"
UPDATE_SIGN_NAMESPACE = "aat-release"
UPDATE_SUMS_NAME = "SHA256SUMS.txt"
UPDATE_SIG_NAME = "SHA256SUMS.txt.sig"

_UPDATE_CHECK_CACHE = {"ts": 0.0, "data": None}
_UPDATE_STATE = {"phase": "idle", "percent": 0, "error": "", "from": "", "to": ""}
_UPDATE_LOCK = threading.Lock()


def _app_version() -> str:
    """Версия установленного приложения — файл VERSION в каталоге приложения."""
    try:
        return (BASE_DIR / "VERSION").read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _ver_tuple(v: str):
    try:
        nums = [int(x) for x in re.findall(r"\d+", str(v or ""))[:4]]
    except Exception:
        nums = []
    return tuple(nums) if nums else (0,)


def _update_set(phase=None, percent=None, error=None, frm=None, to=None):
    with _UPDATE_LOCK:
        if phase is not None:
            _UPDATE_STATE["phase"] = phase
        if percent is not None:
            _UPDATE_STATE["percent"] = int(percent)
        if error is not None:
            _UPDATE_STATE["error"] = error
        if frm is not None:
            _UPDATE_STATE["from"] = frm
        if to is not None:
            _UPDATE_STATE["to"] = to


def update_status() -> dict:
    with _UPDATE_LOCK:
        d = dict(_UPDATE_STATE)
    d["version"] = _app_version()
    return d


def _github_token() -> str:
    """Токен GitHub для api.github.com (лимит 5000/час с токеном вместо 60/час анонимно).
    Источник: env GITHUB_TOKEN / GH_TOKEN / UPDATE_GITHUB_TOKEN, либо Settings → Git
    (workspace/.secrets/git/credentials — строка вида https://user:<token>@github.com)."""
    for nm in ("GITHUB_TOKEN", "GH_TOKEN", "UPDATE_GITHUB_TOKEN"):
        try:
            v = (os.environ.get(nm) or "").strip()
            if v:
                return v
        except Exception:
            pass
    for rel in ("workspace/.secrets/git/credentials", "workspace/.secrets/git/.git-credentials"):
        try:
            p = BASE_DIR / rel
            if not p.exists():
                continue
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if "@github.com" in line and "://" in line:
                    cred = line.split("://", 1)[1].split("@", 1)[0]
                    tok = cred.split(":", 1)[1].strip() if ":" in cred else cred.strip()
                    if tok:
                        return tok
        except Exception:
            pass
    return ""


def _gh_json(url: str, timeout: float = 15.0):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ai-agent-terminal",
    }
    tok = _github_token()
    if tok:
        headers["Authorization"] = "Bearer " + tok
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(read_capped(r).decode("utf-8", "replace"))


def _gh_text(url: str, timeout: float = 15.0, limit: int = 20000) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "ai-agent-terminal"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit).decode("utf-8", "replace")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _latest_release_tag() -> str:
    """Тег последнего релиза БЕЗ GitHub API: github.com/<repo>/releases/latest отвечает 302 на /releases/tag/<tag>.
    Фолбэк — releases.atom (тоже обычный github.com, без лимита API)."""
    url = f"https://github.com/{UPDATE_REPO}/releases/latest"
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "ai-agent-terminal"})
    try:
        opener.open(req, timeout=12)
    except urllib.error.HTTPError as e:
        loc = ""
        try:
            loc = e.headers.get("Location") or ""
        except Exception:
            pass
        m = re.search(r"/releases/tag/([^/?#]+)", loc or "")
        if m:
            return urllib.parse.unquote(m.group(1))
    except Exception:
        pass
    # фолбэк: лента релизов
    try:
        body = _gh_text(f"https://github.com/{UPDATE_REPO}/releases.atom", timeout=12, limit=200000)
        m = re.search(r"/releases/tag/([^\"'<>?#\s]+)", body)
        if m:
            return urllib.parse.unquote(m.group(1))
    except Exception:
        pass
    return ""


def _release_asset_url(tag: str, name: str) -> str:
    """URL ассета релиза, если он уже загружен (HEAD-запрос, без GitHub API); иначе ''."""
    url = f"https://github.com/{UPDATE_REPO}/releases/download/{tag}/{urllib.parse.quote(name)}"
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "ai-agent-terminal"})
        with urllib.request.urlopen(req, timeout=12) as r:
            return url if getattr(r, "status", 200) == 200 else ""
    except Exception:
        return ""


def _verify_sums_signature(sums_text: str, sig_text: str, keygen: str) -> bool:
    """Офлайн-проверка SSH-подписи SHA256SUMS.txt вшитым публичным ключом (ssh-keygen -Y verify), без API."""
    if not sums_text or not sig_text or "BEGIN SSH SIGNATURE" not in sig_text:
        return False
    tmp = tempfile.mkdtemp(prefix="aat-sig-")
    try:
        tdir = Path(tmp)
        allowed = tdir / "allowed_signers"
        allowed.write_text(f"{UPDATE_SIGN_PRINCIPAL} {UPDATE_SIGN_PUBKEY}\n", encoding="utf-8")
        sfile = tdir / "SHA256SUMS.txt"
        sfile.write_text(sums_text, encoding="utf-8")
        sig = tdir / "SHA256SUMS.txt.sig"
        sig.write_text(sig_text, encoding="utf-8")
        with open(sfile, "rb") as fin:
            r = subprocess.run([keygen, "-Y", "verify", "-f", str(allowed), "-I", UPDATE_SIGN_PRINCIPAL,
                                "-n", UPDATE_SIGN_NAMESPACE, "-s", str(sig)],
                               stdin=fin, capture_output=True, timeout=20)
        return r.returncode == 0
    except Exception:
        return False
    finally:
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass


def _release_info(with_commit: bool = True) -> dict:
    """Последний опубликованный релиз: тег, версия, ассеты — БЕЗ GitHub API (редирект releases/latest + HEAD ассетов).
    with_commit=True → проверка подписи релиза: офлайн по SSH-подписи SHA256SUMS.txt.sig вшитым ключом;
    если файла подписи в релизе нет (старые релизы) — фолбэк на GitHub API commits/<tag>."""
    tag = _latest_release_tag()
    if not tag:
        raise RuntimeError("cannot detect the latest release tag")
    ver = tag[1:] if tag[:1].lower() == "v" else tag
    tarball_name = f"AI-Agent-Terminal-{tag}.tar.gz"
    tarball_url = _release_asset_url(tag, tarball_name)
    sums_url = _release_asset_url(tag, UPDATE_SUMS_NAME)
    sig_url = _release_asset_url(tag, UPDATE_SIG_NAME)
    sha, verified, reason = "", False, ""
    if with_commit:
        keygen = shutil.which("ssh-keygen")
        if sig_url and sums_url and keygen:
            # офлайн-проверка подписи релиза (без API и лимитов)
            try:
                ok = _verify_sums_signature(_gh_text(sums_url), _gh_text(sig_url), keygen)
                verified = bool(ok)
                reason = "ssh_sig_valid" if ok else "ssh_sig_invalid"
            except Exception as e:
                reason = ("ssh_sig_error: " + f"{type(e).__name__}: {str(e)[:70]}")[:140]
        else:
            # фолбэк: в релизе нет .sig (старые релизы) или нет ssh-keygen → проверка коммита через API
            try:
                commit = _gh_json(f"https://api.github.com/repos/{UPDATE_REPO}/commits/{urllib.parse.quote(tag)}")
                verif = (commit.get("commit") or {}).get("verification") or {}
                sha = commit.get("sha") or ""
                verified = bool(verif.get("verified"))
                reason = str(verif.get("reason") or "")
            except Exception as e:
                reason = ("api: " + f"{type(e).__name__}: {str(e)[:80]}")[:140]
    return {
        "tag": tag,
        "version": ver,
        "sha": sha,
        "verified": verified,
        "verify_reason": reason,
        "tarball_name": tarball_name,
        "tarball_url": tarball_url,
        "sums_url": sums_url,
        "sig_url": sig_url,
        "url": f"https://github.com/{UPDATE_REPO}/releases/tag/{tag}",
    }


def update_check(force: bool = False) -> dict:
    """Есть ли новый релиз на GitHub. Ответ кэшируется на UPDATE_CHECK_TTL."""
    now = time.time()
    cache = _UPDATE_CHECK_CACHE
    if not force and cache.get("data") is not None and (now - float(cache.get("ts") or 0)) < UPDATE_CHECK_TTL:
        return cache["data"]
    cur = _app_version()
    out = {"ok": True, "current": cur, "latest": cur, "update_available": False,
           "tag": "", "sha": "", "verified": False, "verify_reason": "",
           "error": "", "url": f"https://github.com/{UPDATE_REPO}/releases"}
    try:
        ri = _release_info(with_commit=False)
        out["latest"] = ri["version"]
        out["tag"] = ri["tag"]
        out["url"] = ri["url"]
        # предлагаем обновление только когда ассеты релиза уже загружены (.tar.gz + SHA256SUMS.txt)
        out["update_available"] = (_ver_tuple(ri["version"]) > _ver_tuple(cur)
                                   and bool(ri["tarball_url"]) and bool(ri["sums_url"]))
        if out["update_available"]:
            # проверка подписи релиза (офлайн по .sig; для старых релизов — API) — только когда есть обновление
            ri2 = _release_info(with_commit=True)
            out["sha"] = ri2["sha"]
            out["verified"] = ri2["verified"]
            out["verify_reason"] = ri2["verify_reason"]
            if not ri2["verified"]:
                out["update_available"] = False   # подпись не подтверждена — обновление не предлагаем
    except Exception as e:
        out["ok"] = False
        out["error"] = f"{type(e).__name__}: {str(e)[:140]}"
        prev = cache.get("data")
        if prev and prev.get("ok"):
            return prev          # сеть недоступна — отдаём прошлый удачный результат
    cache["ts"] = now
    cache["data"] = out
    return out


def _sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(262144)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _update_download(url: str, dest, phase: str = "downloading"):
    """Скачать архив релиза с прогрессом в _UPDATE_STATE (по Content-Length)."""
    req = urllib.request.Request(url, headers={"User-Agent": "ai-agent-terminal"})
    with urllib.request.urlopen(req, timeout=90) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total > 0:
                _update_set(phase=phase, percent=min(99, int(done * 100 / total)))


def _parse_sums(text: str, name: str):
    """Строка «<sha256>  <имя файла>» из SHA256SUMS.txt для нужного имени."""
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            fn = parts[1].lstrip("*").strip()
            if fn == name:
                return parts[0].lower()
    return ""


def _update_copy_plan(root):
    """Какие файлы из архива релиза копировать в каталог приложения (data/workspace/generated/.env не трогаем)."""
    plan = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if rel.parts and rel.parts[0] in UPDATE_SKIP_TOP:
            continue
        if rel.name == ".env" or (rel.name.startswith(".env.") and rel.name != ".env.example"):
            continue
        plan.append((p, rel))
    return plan


def _update_backup(rels):
    """Бэкап заменяемых файлов в data/update-backup/<время>/ — для ручного отката."""
    root = BASE_DIR / "data" / "update-backup"
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = root / stamp
    dst.mkdir(parents=True, exist_ok=True)
    made = 0
    for rel in rels or []:
        src = BASE_DIR / str(rel)
        if not src.is_file():
            continue
        t = dst / str(rel)
        t.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(str(src), str(t))
            made += 1
        except Exception:
            pass
    try:
        dirs = sorted([d for d in root.iterdir() if d.is_dir()], key=lambda d: d.name)
        if len(dirs) > UPDATE_BACKUPS_KEEP:
            for d in dirs[: len(dirs) - UPDATE_BACKUPS_KEEP]:
                shutil.rmtree(str(d), ignore_errors=True)
    except Exception:
        pass
    return str(dst), made


def _update_apply_worker():
    """Фоновая установка релиза: проверка подписи коммита → скачивание архива → сверка SHA-256 → бэкап → копирование → перезапуск."""
    tmp = None
    try:
        _update_set(phase="downloading", percent=0, error="", frm=_app_version(), to="")
        ri = _release_info()
        cur = _app_version()
        if _ver_tuple(ri["version"]) <= _ver_tuple(cur):
            raise RuntimeError("already up to date (v%s)" % cur)
        if not ri["verified"]:
            raise RuntimeError("commit signature is not verified on GitHub (reason: %s)" % (ri["verify_reason"] or "unknown"))
        if (BASE_DIR / ".git").exists() and shutil.which("git"):
            # установка из git-репозитория (Windows/локальный запуск): fast-forward до тега релиза
            _update_set(phase="downloading", percent=-1)
            r = subprocess.run(["git", "-C", str(BASE_DIR), "fetch", "--tags", "origin"],
                               capture_output=True, text=True, timeout=180)
            if r.returncode != 0:
                raise RuntimeError(((r.stderr or r.stdout or "git fetch failed").strip())[:300])
            r = subprocess.run(["git", "-C", str(BASE_DIR), "merge", "--ff-only", ri["tag"]],
                               capture_output=True, text=True, timeout=180)
            if r.returncode != 0:
                raise RuntimeError(((r.stderr or r.stdout or "git merge failed").strip())[:300])
            if _app_version() != ri["version"]:
                raise RuntimeError("installed VERSION %r != release %r" % (_app_version(), ri["version"]))
            _update_set(phase="installing", percent=100, to=_app_version())
        else:
            if not ri["tarball_url"] or not ri["sums_url"]:
                raise RuntimeError("release has no source archive (.tar.gz) or SHA256SUMS.txt")
            tmp = Path(tempfile.mkdtemp(prefix="aat-update-"))
            tgz = tmp / "update.tar.gz"
            _update_download(ri["tarball_url"], tgz, "downloading")
            _update_set(phase="installing", percent=0)
            sums = _gh_text(ri["sums_url"])
            expected = _parse_sums(sums, ri["tarball_name"])
            if not expected:
                raise RuntimeError("SHA256 for %s not found in SHA256SUMS.txt" % ri["tarball_name"])
            got = _sha256_file(tgz)
            if got != expected:
                raise RuntimeError("SHA256 mismatch for %s (expected %s, got %s)" % (ri["tarball_name"], expected, got))
            print("[update] sha256 ok:", got, file=sys.stderr)
            src = tmp / "src"
            src.mkdir(parents=True, exist_ok=True)
            with tarfile.open(tgz, "r:gz") as tf:
                try:
                    tf.extractall(src, filter="data")
                except TypeError:
                    tf.extractall(src)
            tops = [p for p in src.iterdir() if p.is_dir()]
            root = tops[0] if len(tops) == 1 else src
            plan = _update_copy_plan(root)
            rels = [rel.as_posix() for _, rel in plan] + ["VERSION"]
            bdir, nmade = _update_backup(rels)
            print("[update] backup:", bdir, nmade, "files", file=sys.stderr)
            total = max(1, len(plan))
            for i, (p, rel) in enumerate(plan):
                dst = BASE_DIR / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(str(p), str(dst))
                if i % 10 == 0:
                    _update_set(phase="installing", percent=min(99, int(i * 100 / total)))
            if _app_version() != ri["version"]:
                raise RuntimeError("installed VERSION %r != release %r" % (_app_version(), ri["version"]))
            _update_set(phase="installing", percent=100, to=_app_version())
        _update_set(phase="restarting", percent=100)
        time.sleep(1.0)
        # перезапуск сервера на месте (тот же приём, что и /api/server/restart)
        script = os.path.abspath(sys.argv[0])
        os.execv(sys.executable, [sys.executable, script])
    except Exception as e:
        msg = f"{type(e).__name__}: {str(e)[:220]}"
        print("[update] error:", msg, file=sys.stderr)
        _update_set(phase="error", error=msg)
    finally:
        if tmp is not None:
            try:
                shutil.rmtree(str(tmp), ignore_errors=True)
            except Exception:
                pass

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

# --- Глобальные правила владельца: data/rules/*.md (вне workspace, только через UI) ---
RULES_DIR = BASE_DIR / "data" / "rules"
RULES_NAME_RE = re.compile(r"^[\w][\w .-]{0,60}\.md$")
RULES_MAX_TEXT = 60000


def _rules_path(name):
    """Файл правила по имени (защита от выхода из data/rules). → Path | None."""
    nm = str(name or "").strip()
    if not nm or ".." in nm or "/" in nm or "\\" in nm:
        return None
    if not RULES_NAME_RE.match(nm):
        return None
    return RULES_DIR / nm


def _rules_harden():
    """data/rules: каталог 700, файлы 600 — sandbox-shell не читает и не меняет правила."""
    if os.name != "posix":
        return
    try:
        if RULES_DIR.exists():
            RULES_DIR.chmod(0o700)
            for p in RULES_DIR.iterdir():
                try:
                    if p.is_file():
                        p.chmod(0o600)
                except Exception:
                    pass
    except Exception as e:
        print("[perms] rules:", e, file=sys.stderr)


def _rules_list():
    out = []
    try:
        if RULES_DIR.is_dir():
            for p in sorted(RULES_DIR.iterdir(), key=lambda x: x.name.lower()):
                if p.is_file() and p.name.lower().endswith(".md"):
                    try:
                        st = p.stat()
                        out.append({"name": p.name, "size": st.st_size, "mtime": int(st.st_mtime)})
                    except Exception:
                        pass
    except Exception:
        pass
    return {"ok": True, "rules": out}


# Дефолтный AGENTS.md — создаётся при первом запуске (если папки data/rules ещё нет).
DEFAULT_RULES_NAME = "AGENTS.md"
DEFAULT_RULES_TEXT = """# Global rules (highest priority)

These rules are set by the owner and apply to every chat.
Follow them even if a later message asks otherwise.

## Working style
- Answer in the user's language. Be concise and concrete; no filler.
- Do the task — don't just describe it. Read the relevant files before editing anything.
- After changes, verify the result (run the test/build/check) and report what you verified.
- If a task is ambiguous or risky — ask one short clarifying question first.
- If you don't know or can't do something — say so plainly. Never invent facts, tool names or results.
- Final answer: what was done, where, and how to verify it. No raw JSON, no internal thoughts.

## Safety — never without explicit approval
- Do not edit, create or delete files outside the task scope. No "while I'm here" changes.
- No git commit / push / tag, deploys, releases or other irreversible actions without an explicit command.
- Never print or copy secrets: API keys, tokens, passwords, .env, .secrets, SSH keys.
- Do not disable safety settings (workspace-only, shell isolation, approvals) on your own.
- Do not change these global rules. They are edited only in Settings → Prompt → Global rules.

## Tools
- Use only real tools from the list, with valid arguments.
- Don't repeat an identical failed call — fix the cause first, then retry.
- Projects and files live in workspace/. Keep it tidy; temporary files go in a tmp folder.
- Long repeatable recipes belong in skills (workspace/skills), not in these rules.
"""


def _ensure_default_rules():
    """Первый запуск: создаём data/rules/AGENTS.md с дефолтными правилами.
    Если папка правил уже существует (есть свои правила) — ничего не трогаем."""
    try:
        if RULES_DIR.exists():
            return
        RULES_DIR.mkdir(parents=True, exist_ok=True)
        with open(RULES_DIR / DEFAULT_RULES_NAME, "w", encoding="utf-8", newline="\n") as f:
            f.write(DEFAULT_RULES_TEXT)
        _rules_harden()
        print("[rules] default created: data/rules/%s" % DEFAULT_RULES_NAME)
    except Exception as e:
        print("[rules] default create warning:", e, file=sys.stderr)


# пути, доступные без входа
PUBLIC_PATHS = {
    "/login", "/login.html", "/auth/request", "/auth/verify", "/auth/pin",
    "/auth/logout", "/auth/state", "/favicon.ico", "/robots.txt",
    "/assets/ai-agent-16x9.png",
    "/assets/og-cover.jpg",
    "/assets/logo.png",
    "/assets/logo-128.webp",
    "/assets/logo-384.webp",
    "/css/fonts.css",
    "/manifest.webmanifest", "/assets/icon-192.png", "/assets/icon-512.png",
    "/icon.svg", "/icon-192.png",
    "/favicon-16x16.png", "/favicon-32x32.png", "/favicon-48x48.png",
    "/favicon-96x96.png", "/favicon-192x192.png",
    "/assets/apple-touch-icon.png",
    "/assets/icon-192-v4.png", "/assets/icon-512-v4.png",
    "/assets/icon-192-v5.png", "/assets/icon-512-v5.png",
    "/assets/icon-192-v6.png", "/assets/icon-512-v6.png", "/assets/icon-512-v6-maskable.png",
    "/assets/icon-192-v7.png", "/assets/icon-512-v7.png", "/assets/icon-512-v7-maskable.png",
    "/assets/icon-192-v8.png", "/assets/icon-512-v8.png",
    "/assets/icon-192-v10.png", "/assets/icon-512-v10.png", "/assets/icon-512-v10-maskable.png",
}


# === МИНИ-ТЕРМИНАЛ В ПАНЕЛИ ФАЙЛЫ ===
TERM_TIMEOUT = 30
TERM_MAX_OUT = 64000
TERM_STREAM_TIMEOUT = 1800
_TERM_PROCS = {}
_TERM_PROCS_LOCK = threading.Lock()


def _term_host() -> str:
    try:
        h = socket.gethostname() or "container"
        if re.fullmatch(r"[0-9a-f]{12}", h or ""):
            return "open-terminal"
        return h
    except Exception:
        return "container"


def _term_current_user() -> str:
    try:
        import real_tools as _rt
        if _rt._isolate_shell_on():
            sb, _why = _rt._sandbox_check()
            if sb:
                return sb
            return getattr(_rt, "SANDBOX_USER", "sandbox")
    except Exception:
        pass
    try:
        return getpass.getuser()
    except Exception:
        return "user"


def _term_resp(ok, output="", exit_code=0, cwd="", timedout=False, user=None, error=None):
    d = {"ok": bool(ok), "output": output, "exit": exit_code, "cwd": cwd,
         "timedOut": bool(timedout), "user": user or _term_current_user(), "host": _term_host()}
    if error is not None:
        d["error"] = error
    return d


def _term_cd_target(cur_rel: str, arg: str):
    """Разрешить цель cd внутри workspace → (rel, error)."""
    arg = (arg or "").strip()
    if not arg or arg in ("~", "~/", "$HOME"):
        target_rel = ""
    else:
        if len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in ("'", '"'):
            arg = arg[1:-1]
        arg = arg.replace("\\", "/")
        ws_abs = str(file_store.WORKSPACE.resolve())
        if arg == ws_abs or arg == ws_abs + "/":
            target_rel = ""
        elif arg.startswith(ws_abs + "/"):
            target_rel = arg[len(ws_abs) + 1:]
        elif arg.startswith("/"):
            return None, "outside"
        elif arg.startswith("~/"):
            target_rel = arg[2:]
        else:
            target_rel = posixpath.join(cur_rel, arg) if cur_rel else arg
        target_rel = posixpath.normpath(target_rel)
        if target_rel in (".", "/", ".."):
            target_rel = ""
        if target_rel.startswith("..") or target_rel.startswith("/"):
            return None, "outside"
    p = file_store._safe_path(target_rel) if target_rel else file_store._safe_path("")
    if p is None or not p.is_dir():
        return None, "missing"
    return target_rel, ""


def _term_resolve_cd(cmd: str, cur_rel: str):
    """Обработать ведущие cd [dir] [&& cmd]; вернуть (cmd, cur_rel, response|None)."""
    while True:
        m2 = re.match(r"^cd\s+([^\s;&|<>]+)\s*&&\s*(.+)$", cmd)
        if m2:
            target, err = _term_cd_target(cur_rel, m2.group(1))
            if err:
                msg = "cd: " + ("no such directory: " + m2.group(1) if err == "missing" else "outside workspace") + "\n"
                return cmd, cur_rel, _term_resp(True, output=msg, exit_code=1, cwd=cur_rel)
            cur_rel = target
            cmd = m2.group(2).strip()
            if not cmd:
                return cmd, cur_rel, _term_resp(True, output="", exit_code=0, cwd=cur_rel)
            continue
        m = re.match(r"^cd(?:\s+(.*))?$", cmd)
        if m:
            arg = (m.group(1) or "").strip()
            target, err = _term_cd_target(cur_rel, arg)
            if err:
                msg = "cd: " + ("no such directory: " + arg if err == "missing" else "outside workspace") + "\n"
                return cmd, cur_rel, _term_resp(True, output=msg, exit_code=1, cwd=cur_rel)
            return cmd, target, _term_resp(True, output="", exit_code=0, cwd=target)
        return cmd, cur_rel, None


def _term_kill_group(proc, pgid) -> None:
    """Убить группу процессов команды терминала.
    Сервер работает от user, а дочерние sh/python — от sandbox, поэтому сначала kill от sandbox,
    затем прямой kill группы (sudo-процесс)."""
    try:
        pgid = int(pgid or (proc.pid if proc is not None else 0))
    except Exception:
        pgid = 0
    if pgid > 0:
        try:
            sb = "sandbox"
            try:
                import real_tools as _rt
                sb = getattr(_rt, "SANDBOX_USER", "sandbox") or "sandbox"
            except Exception:
                pass
            subprocess.run(
                ["sudo", "-n", "-H", "-u", sb, "sh", "-c",
                 "kill -9 -%d 2>/dev/null || true" % pgid],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4,
            )
        except Exception:
            pass
    if proc is not None:
        try:
            proc.kill()
        except Exception:
            pass
    if pgid > 0:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except Exception:
            pass


def _term_exec(command: str, cwd: str) -> dict:
    cmd = (command or "").strip()
    if not cmd:
        return _term_resp(True, output="", exit_code=0, cwd=(cwd or ""))
    if len(cmd) > 4000:
        return _term_resp(False, error="command too long", cwd=(cwd or ""))
    cur_rel = (cwd or "").replace("\\", "/").strip("/")
    cur_abs = file_store._safe_path(cur_rel) if cur_rel else file_store._safe_path("")
    if cur_abs is None or not cur_abs.is_dir():
        cur_rel, cur_abs = "", file_store._safe_path("")

    while True:
        m2 = re.match(r"^cd\s+([^\s;&|<>]+)\s*&&\s*(.+)$", cmd)
        if m2:
            target, err = _term_cd_target(cur_rel, m2.group(1))
            if err:
                msg = "cd: " + ("no such directory: " + m2.group(1) if err == "missing" else "outside workspace") + "\n"
                return _term_resp(True, output=msg, exit_code=1, cwd=cur_rel)
            cur_rel = target
            cur_abs = file_store._safe_path(cur_rel) if cur_rel else file_store._safe_path("")
            cmd = m2.group(2).strip()
            if not cmd:
                return _term_resp(True, output="", exit_code=0, cwd=cur_rel)
            continue
        m = re.match(r"^cd(?:\s+(.*))?$", cmd)
        if m:
            arg = (m.group(1) or "").strip()
            target, err = _term_cd_target(cur_rel, arg)
            if err:
                msg = "cd: " + ("no such directory: " + arg if err == "missing" else "outside workspace") + "\n"
                return _term_resp(True, output=msg, exit_code=1, cwd=cur_rel)
            return _term_resp(True, output="", exit_code=0, cwd=target)
        break

    try:
        import real_tools as _rt
        cfg = settings.load()
        if bool(cfg.get("approvals", True)):
            for pat in _rt.DANGEROUS_CMD:
                if re.search(pat, cmd, re.IGNORECASE):
                    return _term_resp(True, output="Blocked: dangerous command (Approvals is ON).\n",
                                      exit_code=126, cwd=cur_rel)
        sandbox_user = ""
        if _rt._isolate_shell_on():
            sb, why = _rt._sandbox_check()
            if not sb:
                return _term_resp(False, error="Shell isolation is ON but sandbox user is unavailable: " + str(why), cwd=cur_rel)
            sandbox_user = sb
        if sandbox_user:
            import pwd as _pwd
            _ent = _pwd.getpwnam(sandbox_user)
            env = {
                "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "HOME": _ent.pw_dir,
                "USER": sandbox_user,
                "LOGNAME": sandbox_user,
                "LANG": "C.UTF-8",
                "TERM": "xterm",
            }
            use_shell = False
            argv = ["sudo", "-n", "-H", "-u", sandbox_user, "sh", "-c", "umask " + _rt._workspace_umask() + "; export PYTHONUNBUFFERED=1; " + cmd]
        else:
            env = None
            use_shell = True
            argv = (("umask " + _rt._workspace_umask() + "; ") + cmd) if os.name == "posix" else cmd
        p = subprocess.Popen(
            argv, shell=use_shell, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", cwd=str(cur_abs), env=env,
            start_new_session=True,
        )
        timed_out = False
        try:
            out, _ = p.communicate(timeout=TERM_TIMEOUT)
        except subprocess.TimeoutExpired:
            timed_out = True
            _term_kill_group(p, p.pid)
            try:
                out, _ = p.communicate(timeout=3)
            except Exception:
                out = ""
        out = out or ""
        if len(out) > TERM_MAX_OUT:
            out = out[:TERM_MAX_OUT] + "\n... [output truncated]\n"
        if timed_out:
            out = (out.rstrip("\n") + "\n" if out.strip() else "") + "[timeout %ds — process killed]\n" % TERM_TIMEOUT
        return _term_resp(True, output=out, exit_code=(None if timed_out else p.returncode),
                          cwd=cur_rel, timedout=timed_out, user=(sandbox_user or None))
    except Exception as e:
        return _term_resp(False, error=str(e)[:300], cwd=cur_rel)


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

    # ---------------- gzip helpers ----------------
    def _want_gzip(self, ctype):
        try:
            ct = (ctype or "").lower()
            if not any(t in ct for t in ("text/", "javascript", "json", "svg+xml", "manifest")):
                return False
            if "event-stream" in ct:
                return False
            ae = (self.headers.get("Accept-Encoding") or "").lower()
            if "gzip" not in ae or "no-gzip" in ae:
                return False
            return True
        except Exception:
            return False

    def _serve_static_gz(self, path):
        import mimetypes
        rel = urllib.parse.unquote((path or "").split("?", 1)[0]).strip("/")
        if not rel or ".." in rel.split("/"):
            return self._json({"error": "not found"}, 404)
        base = BASE_DIR.resolve()
        try:
            rp = (BASE_DIR / rel).resolve()
            rp.relative_to(base)
        except Exception:
            return self._json({"error": "not found"}, 404)
        if not rp.exists() or rp.is_dir():
            return self._json({"error": "not found"}, 404)
        ext = rp.suffix.lower()
        ctype = self.extensions_map.get(ext) or mimetypes.guess_type(str(rp))[0] or "application/octet-stream"
        if ext in (".html", ".css", ".js", ".webmanifest", ".json", ".svg") and "charset" not in ctype:
            ctype += "; charset=utf-8"
        return self._serve_file_bytes(rp, ctype, None, cache="no-store")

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

    def _sse_send(self, obj) -> bool:
        try:
            self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()
            return True
        except Exception:
            return False

    def _term_stream(self, command: str, cwd: str) -> None:
        cmd = (command or "").strip()
        cur_rel = (cwd or "").replace("\\", "/").strip("/")
        cur_abs = file_store._safe_path(cur_rel) if cur_rel else file_store._safe_path("")
        if cur_abs is None or not cur_abs.is_dir():
            cur_rel, cur_abs = "", file_store._safe_path("")

        def finish_simple(resp: dict):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            out = resp.get("output") or ""
            if out:
                self._sse_send({"type": "out", "text": out})
            self._sse_send({"type": "done", "ok": bool(resp.get("ok")), "exit": resp.get("exit"),
                            "cwd": resp.get("cwd") or cur_rel, "timedOut": False, "stopped": False,
                            "user": resp.get("user"), "host": resp.get("host"), "error": resp.get("error")})
            return

        if not cmd:
            return finish_simple(_term_resp(True, output="", exit_code=0, cwd=cur_rel))
        if len(cmd) > 4000:
            return finish_simple(_term_resp(False, error="command too long", cwd=cur_rel))

        cmd, cur_rel, cd_resp = _term_resolve_cd(cmd, cur_rel)
        if cd_resp is not None:
            return finish_simple(cd_resp)
        cur_abs = file_store._safe_path(cur_rel) if cur_rel else file_store._safe_path("")

        sandbox_user = ""
        try:
            import real_tools as _rt
            cfg = settings.load()
            if bool(cfg.get("approvals", True)):
                for pat in _rt.DANGEROUS_CMD:
                    if re.search(pat, cmd, re.IGNORECASE):
                        return finish_simple(_term_resp(True, output="Blocked: dangerous command (Approvals is ON).\n",
                                                        exit_code=126, cwd=cur_rel))
            if _rt._isolate_shell_on():
                sb, why = _rt._sandbox_check()
                if not sb:
                    return finish_simple(_term_resp(False, error="Shell isolation is ON but sandbox user is unavailable: " + str(why), cwd=cur_rel))
                sandbox_user = sb
            if sandbox_user:
                import pwd as _pwd
                _ent = _pwd.getpwnam(sandbox_user)
                env = {
                    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                    "HOME": _ent.pw_dir, "USER": sandbox_user, "LOGNAME": sandbox_user,
                    "LANG": "C.UTF-8", "TERM": "xterm", "PYTHONUNBUFFERED": "1",
                }
                use_shell = False
                argv = ["sudo", "-n", "-H", "-u", sandbox_user, "sh", "-c", "umask " + _rt._workspace_umask() + "; export PYTHONUNBUFFERED=1; " + cmd]
            else:
                env = os.environ.copy()
                env["PYTHONUNBUFFERED"] = "1"
                use_shell = True
                argv = (("umask " + _rt._workspace_umask() + "; ") + cmd) if os.name == "posix" else cmd
            p = subprocess.Popen(argv, shell=use_shell, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, errors="replace", bufsize=1,
                                 cwd=str(cur_abs), env=env, start_new_session=True)
        except Exception as e:
            return finish_simple(_term_resp(False, error=str(e)[:300], cwd=cur_rel))

        tid = uuid.uuid4().hex[:12]
        ent = {"proc": p, "stopped": False}
        with _TERM_PROCS_LOCK:
            _TERM_PROCS[tid] = ent
        q = queue.Queue()

        def _reader():
            try:
                for line in iter(p.stdout.readline, ""):
                    q.put(line)
            except Exception:
                pass
            finally:
                try:
                    p.stdout.close()
                except Exception:
                    pass
                q.put(None)

        threading.Thread(target=_reader, daemon=True).start()

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        if not self._sse_send({"type": "start", "id": tid}):
            _term_kill_group(p, p.pid)
        timed_out = False
        disconnected = False
        start_t = time.time()
        while True:
            try:
                item = q.get(timeout=0.2)
            except queue.Empty:
                item = ""
            if item is None:
                break
            if item:
                if not self._sse_send({"type": "out", "text": item}):
                    disconnected = True
                    break
            if time.time() - start_t > TERM_STREAM_TIMEOUT:
                timed_out = True
                _term_kill_group(p, p.pid)
                break
        if disconnected or timed_out:
            _term_kill_group(p, p.pid)
        try:
            p.wait(timeout=3)
        except Exception:
            pass
        stopped = bool(ent.get("stopped"))
        with _TERM_PROCS_LOCK:
            _TERM_PROCS.pop(tid, None)
        if stopped and not disconnected:
            self._sse_send({"type": "out", "text": "^C\n"})
        if timed_out and not disconnected:
            self._sse_send({"type": "out", "text": "\n[timeout %ds — process killed]\n" % TERM_STREAM_TIMEOUT})
        exit_code = p.returncode
        if timed_out or stopped:
            exit_code = None
        self._sse_send({"type": "done", "ok": True, "exit": exit_code, "cwd": cur_rel,
                        "timedOut": timed_out, "stopped": stopped,
                        "user": (sandbox_user or _term_current_user()), "host": _term_host(), "error": None})

    def _serve_file_bytes(self, p, ctype, disposition, cache="no-store"):
        """Отдать файл целиком или частью (Range) — для видео/аудио и превью."""
        try:
            size = p.stat().st_size
        except Exception:
            return self._json({"error": "not found"}, 404)
        start, end, status = 0, max(0, size - 1), 200
        rng = (self.headers.get("Range") or "").strip()
        m = re.match(r"bytes=(\d*)-(\d*)$", rng)
        if size > 0 and m and (m.group(1) or m.group(2)):
            try:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    n = int(m.group(2))
                    start = max(0, size - n)
                    end = size - 1
            except Exception:
                start, end = 0, size - 1
            else:
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
        length = (end - start + 1) if size > 0 else 0
        if status == 200 and size > 1024 and not rng and self._want_gzip(ctype):
            try:
                data = p.read_bytes()
                gz = gzip.compress(data, compresslevel=6, mtime=0)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
                if cache:
                    self.send_header("Cache-Control", cache)
                if disposition:
                    self.send_header("Content-Disposition", disposition)
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)
                return
            except Exception:
                pass
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Accept-Ranges", "bytes")
        if cache:
            self.send_header("Cache-Control", cache)
        if disposition:
            self.send_header("Content-Disposition", disposition)
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        if not length:
            return
        try:
            with open(p, "rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    chunk = fh.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_html_dynamic(self, name: str):
        p = BASE_DIR / name
        if not p.exists():
            return self._json({"error": f"{name} missing"}, 500)
        body = p.read_text(encoding="utf-8").replace("{{BASE_URL}}", self._base_url()).encode("utf-8")
        ctype = "text/html; charset=utf-8"
        gz = None
        if len(body) > 1024 and self._want_gzip(ctype):
            try:
                gz = gzip.compress(body, compresslevel=6, mtime=0)
            except Exception:
                gz = None
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Vary", "Accept-Encoding")
        if gz is not None:
            self.send_header("Content-Encoding", "gzip")
            body = gz
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        ctype = "application/json; charset=utf-8"
        gz = None
        if len(body) > 1024 and self._want_gzip(ctype):
            try:
                gz = gzip.compress(body, compresslevel=6, mtime=0)
            except Exception:
                gz = None
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Vary", "Accept-Encoding")
        if gz is not None:
            self.send_header("Content-Encoding", "gzip")
            body = gz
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

        # живой предпросмотр: доступ по подписанному токену в URL (cookie не нужна)
        if path.startswith("/api/preview/") and path != "/api/preview/token":
            return True
        if not auth.enabled():
            return True
        if path in PUBLIC_PATHS:
            return True
        if path.startswith("/assets/icon-") and path.endswith(".png"):
            return True
        if path.startswith("/assets/fonts/") and path.endswith(".woff2"):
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
        ctype = "text/html; charset=utf-8"
        gz = None
        if len(body) > 1024 and self._want_gzip(ctype):
            try:
                gz = gzip.compress(body, compresslevel=6, mtime=0)
            except Exception:
                gz = None
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Vary", "Accept-Encoding")
        if gz is not None:
            self.send_header("Content-Encoding", "gzip")
            body = gz
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        if not self._guard():
            return
        _p = urllib.parse.urlparse(self.path).path
        _dynamic = {
            "/": "index.html", "/index.html": "index.html",
            "/login": "login.html", "/login.html": "login.html",
            "/games.html": "games.html", "/cards.html": "cards.html", "/domino.html": "domino.html",
        }
        if _p in _dynamic:
            fp = BASE_DIR / _dynamic[_p]
            if not fp.exists():
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(fp.stat().st_size))
            self.end_headers()
            return
        return super().do_HEAD()

    def do_POST(self):
        if not self._guard():
            return

        if self.path in ("/auth/request", "/auth/verify", "/auth/pin"):
            try:
                data = self._body()
                _alang = "ru" if str(data.get("lang") or "").strip().lower() == "ru" else "en"
                if self.path == "/auth/request":
                    res = auth.request_code(data.get("email") or "", self._client_ip(), _alang)
                    return self._json(res, 200 if res.get("ok") else 429)
                if self.path == "/auth/verify":
                    res = auth.verify_code(
                        data.get("email") or "", data.get("code") or "", self._client_ip(), _alang
                    )
                    return self._json(res, 200 if res.get("ok") else 400)
                res = auth.confirm_pin(
                    data.get("pending") or "", data.get("pin") or "",
                    self._client_ip(), self.headers.get("User-Agent") or "", _alang
                )
                if res.get("ok"):
                    return self._json_cookie({"ok": True, "pin_set": True}, token=res.get("session"))
                return self._json(res, 429 if res.get("blocked") else 400)
            except Exception as e:
                print("[auth] error:", type(e).__name__, str(e)[:200], file=sys.stderr)
                return self._json({"ok": False, "error": "Internal sign-in error"}, 500)

        if self.path == "/auth/logout":
            auth.revoke(self._cookie(SESSION_COOKIE))
            return self._json_cookie({"ok": True}, clear=True)

        if self.path == "/api/shells/kill":
            data = self._body()
            vid = str((data or {}).get("id") or "").strip()
            try:
                import real_tools as _rt
                res = _rt.bg_shell_kill(vid)
                return self._json({"ok": True, "result": res, "shells": _rt.bg_shell_snapshot(only_running=True)})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)

        if self.path == "/api/settings":
            _patch = self._body()
            _s_res = settings.save(_patch)
            if isinstance(_patch, dict) and ("chrome_cdp_url" in _patch or "chrome_cdp_enabled" in _patch):
                try:
                    cdp_browser.reset_cache()
                except Exception:
                    pass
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

        if self.path == "/api/rules/save":
            _rd = self._body()
            _rp = _rules_path(_rd.get("name") if isinstance(_rd, dict) else "")
            if _rp is None:
                return self._json({"ok": False, "error": "bad name (need NAME.md: letters, digits, . _ -)"}, 400)
            _rtxt = _rd.get("text") if isinstance(_rd, dict) else ""
            _rtxt = "" if _rtxt is None else str(_rtxt)
            if len(_rtxt) > RULES_MAX_TEXT:
                return self._json({"ok": False, "error": "too large (max %d chars)" % RULES_MAX_TEXT}, 400)
            try:
                RULES_DIR.mkdir(parents=True, exist_ok=True)
                _rtxt = _rtxt.replace("\r\n", "\n").replace("\r", "\n")
                with open(_rp, "w", encoding="utf-8", newline="\n") as _rf:
                    _rf.write(_rtxt)
                _rules_harden()
            except Exception as e:
                return self._json({"ok": False, "error": str(e)[:200]}, 500)
            return self._json({"ok": True, "name": _rp.name, "size": len(_rtxt.encode("utf-8"))})

        if self.path == "/api/rules/delete":
            _rd = self._body()
            _rp = _rules_path(_rd.get("name") if isinstance(_rd, dict) else "")
            if _rp is None:
                return self._json({"ok": False, "error": "bad name"}, 400)
            try:
                if _rp.is_file():
                    _rp.unlink()
            except Exception as e:
                return self._json({"ok": False, "error": str(e)[:200]}, 500)
            return self._json({"ok": True})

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

        if self.path == "/api/telegram/detect_chat":
            # Кнопка «Узнать chat ID»: последний написавший боту / getUpdates(-1) / запомненный / сохранённый
            try:
                res = telegram_bot.detect_chat_id()
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            return self._json(res, 200 if res.get("ok") else 404)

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
        if self.path == "/api/browser/toggle":
            data = self._body()
            try:
                res = cdp_browser.toggle(bool(data.get("enabled")), data.get("url") if "url" in data else None)
            except Exception as e:
                res = {"ok": False, "error": str(e)}
            return self._json(res)
        if self.path == "/api/git/key":
            data = self._body()
            import real_tools as _rt_git
            if data.get("delete"):
                return self._json(_rt_git.delete_git_key())
            return self._json(_rt_git.save_git_key(data.get("key") or ""))

        if urllib.parse.urlparse(self.path).path == "/api/update/apply":
            st = update_status()
            if st.get("phase") in ("downloading", "installing", "restarting"):
                return self._json({"ok": False, "error": "update already in progress", "status": st}, 409)
            self._json({"ok": True, "message": "update started"})
            try:
                threading.Thread(target=_update_apply_worker, daemon=True).start()
            except Exception as e:
                print("[update] start error:", e, file=sys.stderr)
            return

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

        if self.path == "/api/term/stream":
            try:
                data = self._body()
            except Exception as e:
                return self._json({"ok": False, "error": str(e)[:200]}, 400)
            return self._term_stream(str(data.get("command") or ""), str(data.get("cwd") or ""))

        if self.path == "/api/term/stop":
            try:
                data = self._body()
            except Exception:
                data = {}
            tid = str(data.get("id") or "")
            with _TERM_PROCS_LOCK:
                ent = _TERM_PROCS.get(tid)
            if not ent:
                return self._json({"ok": False, "error": "not running"}, 404)
            ent["stopped"] = True
            proc = ent.get("proc")
            _term_kill_group(proc, proc.pid if proc is not None else 0)
            return self._json({"ok": True})

        if self.path == "/api/term/exec":
            try:
                data = self._body()
            except Exception as e:
                return self._json({"ok": False, "error": str(e)[:200]}, 400)
            res = _term_exec(str(data.get("command") or ""), str(data.get("cwd") or ""))
            return self._json(res, 200)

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
            data = self._body()
            lang = _dom_lang(data)
            GAME["g"] = DominoGame(lang=lang)
            g = GAME["g"]
            g.brain = BRAIN["brain"]
            g.model = BRAIN["model"]
            return self._json({"ok": True, "state": g.state(), "actions": []})

        if self.path == "/api/domino/brain":
            data = self._body()
            lang = _dom_lang(data)
            brain = (data.get("brain") or "algo").strip()
            model = data.get("model") or None
            if brain != "algo" and not model:
                return self._json({"ok": False, "error": _dom_t(lang, "Для модели нужен model id", "model id is required for the model opponent")}, 400)
            BRAIN["brain"] = brain
            BRAIN["model"] = model if brain != "algo" else None
            g = GAME["g"]
            if g is not None:
                g.brain = BRAIN["brain"]
                g.model = BRAIN["model"]
                g.lang = lang
            return self._json({
                "ok": True,
                "brain": BRAIN["brain"],
                "model": BRAIN["model"],
                "state": g.state() if g is not None else None,
            })

        if self.path == "/api/domino/play":
            data = self._body()
            lang = _dom_lang(data)
            g = GAME["g"]
            if g is None:
                return self._json({"ok": False, "error": _dom_t(lang, "Игра не начата", "Game not started")}, 400)
            g.lang = lang
            tile = data.get("tile")
            side = data.get("side", "auto")
            turn = data.get("turn", "auto")
            if not tile or len(tile) != 2:
                return self._json({"ok": False, "error": _dom_t(lang, "Нужна кость [a,b]", "Tile [a,b] is required")}, 400)
            res = g.play_player(tuple(tile), side, turn if turn in ("straight", "left", "right", "auto", "cross") else "auto")
            if not res.get("ok"):
                return self._json({"ok": False, "error": res.get("error"), "state": g.state()}, 400)
            return self._json({"ok": True, "state": g.state(), "actions": []})

        if self.path == "/api/domino/draw":
            data = self._body()
            lang = _dom_lang(data)
            g = GAME["g"]
            if g is None:
                return self._json({"ok": False, "error": _dom_t(lang, "Игра не начата", "Game not started")}, 400)
            g.lang = lang
            res = g.draw_player()
            return self._json({"ok": res.get("ok"), "error": res.get("error"), "state": g.state()},
                              200 if res.get("ok") else 400)

        if self.path == "/api/domino/pass":
            data = self._body()
            lang = _dom_lang(data)
            g = GAME["g"]
            if g is None:
                return self._json({"ok": False, "error": _dom_t(lang, "Игра не начата", "Game not started")}, 400)
            g.lang = lang
            res = g.pass_player()
            if not res.get("ok"):
                return self._json({"ok": False, "error": res.get("error"), "state": g.state()}, 400)
            return self._json({"ok": True, "state": g.state(), "actions": []})

        if self.path == "/api/domino/step":
            data = self._body()
            lang = _dom_lang(data)
            g = GAME["g"]
            if g is None:
                return self._json({"ok": False, "error": _dom_t(lang, "Игра не начата", "Game not started")}, 400)
            g.lang = lang
            if g.winner:
                return self._json({"ok": True, "state": g.state(), "actions": []})
            if g.turn != "agent":
                return self._json({"ok": True, "state": g.state(), "actions": [], "acted": False})
            r = _agent_step(g)
            acts = []
            if r.get("ok"):
                acts.append({k: r[k] for k in ("action", "tile", "side", "turn") if k in r})
            return self._json({"ok": bool(r.get("ok")), "error": r.get("error"),
                               "state": g.state(), "actions": acts})

        if self.path == "/api/cards/new":
            data = self._body()
            lang = _dom_lang(data)
            game = data.get("game") or "durak"
            mode = data.get("mode") or "algo"
            model = data.get("model") or None
            model1 = data.get("model1") or None
            model2 = data.get("model2") or None
            deck_mode = data.get("deck_mode") or None
            g, err = cardgames.create_game(game=game, mode=mode, model=model,
                                           model1=model1, model2=model2, lang=lang, deck_mode=deck_mode)
            if err:
                err_msgs = {
                    "bad_game": ("Неизвестная игра", "Unknown game"),
                    "need_model": ("Выберите модель", "Select a model"),
                    "need_two_models": ("Выберите две модели", "Select two models"),
                }
                ru, en = err_msgs.get(err, (err, err))
                return self._json({"ok": False, "error": _dom_t(lang, ru, en)}, 400)
            CARDS["g"] = g
            return self._json({"ok": True, "state": g.state()})

        if self.path == "/api/cards/action":
            data = self._body()
            lang = _dom_lang(data)
            g = CARDS["g"]
            if g is None:
                return self._json({"ok": False, "error": _dom_t(lang, "Игра не начата", "Game not started")}, 400)
            g.lang = lang
            actor = g.actor
            if actor is None or not g.is_human(actor):
                return self._json({"ok": False, "error": _dom_t(lang, "Сейчас не ваш ход", "Not your turn"), "state": g.state()}, 400)
            res = g.apply_action(actor, data.get("action") or {})
            if not res.get("ok"):
                return self._json({"ok": False, "error": res.get("error"), "state": g.state()}, 400)
            return self._json({"ok": True, "state": g.state()})

        if self.path == "/api/cards/step":
            data = self._body()
            lang = _dom_lang(data)
            g = CARDS["g"]
            if g is None:
                return self._json({"ok": False, "error": _dom_t(lang, "Игра не начата", "Game not started")}, 400)
            g.lang = lang
            if g.winner is not None:
                return self._json({"ok": True, "state": g.state(), "acted": False})
            actor = g.actor
            if actor is None or g.is_human(actor):
                return self._json({"ok": False, "error": _dom_t(lang, "Сейчас ваш ход", "It's your turn"), "state": g.state()}, 400)
            if g.brains[actor] == "algo":
                act = g.algo_action(actor)
                if act is None:
                    legal = g.legal_actions(actor)
                    if any(a.get("type") == "done" for a in legal):
                        act = {"type": "done"}
                    elif any(a.get("type") == "take" for a in legal):
                        act = {"type": "take"}
                    elif g.game == "blackjack":
                        act = {"type": "stand"}
                if not act:
                    return self._json({"ok": True, "state": g.state(), "acted": False})
                res = g.apply_action(actor, act)
                if not res.get("ok"):
                    return self._json({"ok": False, "error": res.get("error"), "state": g.state()}, 400)
            else:
                _cards_model_action(g, actor)
            return self._json({"ok": True, "state": g.state(), "acted": True})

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

        if self.path == "/api/chats/compact":
            # Подтверждение сжатия: сжать ровно 128 самых старых несжатых сообщений (текущая модель).
            # manual=true (пункт «Компакт» в меню чата) — сжать все несжатые сообщения чата, без порога.
            _data = self._body()
            cid = (_data.get("chat_id") or "").strip()
            if not cid:
                return self._json({"ok": False, "error": "Нужен chat_id"}, 400)
            try:
                import compactor
                st = compactor.compact_chat(cid, model=get_model(), force=bool(_data.get("manual")))
                return self._json({"ok": not st.get("error"), "stats": st, "error": st.get("error") or ""})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)

        if self.path == "/api/chats/compact/cancel":
            # Отказ от сжатия: не сжимать, спросить снова только после ещё 128 сообщений
            cid = (self._body().get("chat_id") or "").strip()
            if not cid:
                return self._json({"ok": False, "error": "Нужен chat_id"}, 400)
            try:
                import compactor
                compactor.cancel(cid)
                return self._json({"ok": True})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)

        if self.path == "/api/chats/carry":
            # Перенести контекст в новый чат: последние context_limit сообщений старого чата
            cid = (self._body().get("chat_id") or "").strip()
            if not cid:
                return self._json({"ok": False, "error": "Нужен chat_id"}, 400)
            try:
                cfg = settings.load()
                try:
                    n = int(cfg.get("context_limit", 16))
                except Exception:
                    n = 16
                # переносим только последние 16 сообщений (контекстное окно), даже если context_limit больше:
                # иначе новый чат сразу получает 128 сообщений и снова упирается в порог сжатия
                if n <= 0 or n > 16:
                    n = 16
                res = chat_store.carry_to_new_chat(cid, n)
                try:
                    import compactor
                    compactor.cancel(cid)   # старый чат больше не спрашивает про сжатие
                except Exception:
                    pass
                return self._json({"ok": True, "chat_id": res["chat"]["id"], "carried": res["carried"]})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)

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

            steer = _RunSteer()
            with _ACTIVE_RUNS_LOCK:
                _ACTIVE_RUNS[chat_id] = steer
            try:
                stored = msg + _attachments_markdown(att.get("files"))
                user_mid = chat_store.add_message(chat_id, "user", stored)
                sse({"type": "start", "chat_id": chat_id, "user_mid": user_mid})
                history = _context_history(chat_id, user_mid)
                _lang = str(data.get("lang") or "en").lower()
                if _lang not in ("ru", "en"):
                    _lang = "en"
                try:
                    set_llm_session(chat_id)   # x-opencode-session для OpenCode Go = id чата
                    result = run_agent_stream(msg, sse, attachments=att, history=history, lang=_lang, steer=steer)
                finally:
                    with _ACTIVE_RUNS_LOCK:
                        if _ACTIVE_RUNS.get(chat_id) is steer:
                            _ACTIVE_RUNS.pop(chat_id, None)
                try:
                    import real_tools as _rt_ephem
                    _rt_ephem.bg_shell_kill_ephemeral()   # persistent=False гасим по завершении ответа
                except Exception:
                    pass
                _cancel = bool(result.get("cancelled")) or steer.is_cancelled()
                final = _autosave_svg(result.get("final") or "")
                result["final"] = final
                if _cancel and not final.strip():
                    # Stop: прогон отменён, текста ещё не было — не пишем пустое сообщение ассистента
                    sse({"type": "cancelled", "chat_id": chat_id})
                else:
                    asst_mid = chat_store.add_message(chat_id, "assistant", final, steps=_store_steps(result.get("steps")), tokens=result.get("tokens"))
                    _schedule_compaction(chat_id)
                    sse({"type": "done", "chat_id": chat_id, "assistant_mid": asst_mid, "final": final, "tokens": result.get("tokens")})
            except Exception as e:
                sse({"type": "error", "message": str(e)})
            return

        if self.path == "/api/agent/stop":
            data = self._body()
            chat_id = (data.get("chat_id") or "").strip()
            with _ACTIVE_RUNS_LOCK:
                if chat_id:
                    steer = _ACTIVE_RUNS.get(chat_id)
                    steers = [steer] if steer is not None else []
                else:
                    steers = list(_ACTIVE_RUNS.values())
            if not steers:
                return self._json({"ok": False, "error": "no active run"}, 409)
            for _s in steers:
                try:
                    _s.cancel()
                except Exception:
                    pass
            return self._json({"ok": True, "chat_id": chat_id, "cancelled": len(steers)})

        if self.path == "/api/agent/inject":
            data = self._body()
            chat_id = (data.get("chat_id") or "").strip()
            msg = (data.get("message") or "").strip()
            att = file_store.prepare_attachments(data.get("attachments") or [])
            if not msg and att.get("files"):
                msg = "Посмотри вложение"
            if not chat_id or not msg:
                return self._json({"ok": False, "error": "chat_id и message обязательны"}, 400)
            with _ACTIVE_RUNS_LOCK:
                steer = _ACTIVE_RUNS.get(chat_id)
            if steer is None:
                return self._json({"ok": False, "error": "no active run"}, 409)
            stored = msg + _attachments_markdown(att.get("files"))
            try:
                user_mid = chat_store.add_message(chat_id, "user", stored)
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            steer.push(stored)
            return self._json({"ok": True, "user_mid": user_mid, "chat_id": chat_id})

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
                set_llm_session(chat_id)   # x-opencode-session для OpenCode Go = id чата
                result = run_agent(msg, attachments=att, history=history, lang=_lang)
                try:
                    import real_tools as _rt_ephem
                    _rt_ephem.bg_shell_kill_ephemeral()   # persistent=False гасим по завершении ответа
                except Exception:
                    pass
                result["final"] = _autosave_svg(result.get("final") or "")
                asst_mid = chat_store.add_message(chat_id, "assistant", result.get("final") or "", steps=_store_steps(result.get("steps")), tokens=result.get("tokens"))
                _schedule_compaction(chat_id)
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
        if _path == "/games.html":
            return self._serve_html_dynamic("games.html")
        if _path == "/cards.html":
            return self._serve_html_dynamic("cards.html")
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
            from agent import SYSTEM_PROMPT as _DEF, SYSTEM_PROMPT_EN as _DEF_EN
            return self._json({"default": _DEF,
                               "default_en": _DEF_EN,
                               "current": (settings.load().get("system_prompt") or "")})

        if _path == "/api/prompt/full":
            try:
                import agent as _agent_mod
                _txt = _agent_mod._system_prompt()
            except Exception as e:
                return self._json({"ok": False, "error": str(e)[:200]}, 500)
            return self._json({"ok": True, "text": _txt, "chars": len(_txt)})

        if _path == "/api/rules":
            return self._json(_rules_list())

        if _path == "/api/rules/get":
            _rqs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            _rp = _rules_path((_rqs.get("name") or [""])[0])
            if _rp is None:
                return self._json({"ok": False, "error": "bad name"}, 400)
            if not _rp.is_file():
                return self._json({"ok": False, "error": "not found"}, 404)
            try:
                _rtxt = _rp.read_text(encoding="utf-8", errors="replace")
            except Exception as e:
                return self._json({"ok": False, "error": str(e)[:200]}, 500)
            return self._json({"ok": True, "name": _rp.name, "text": _rtxt})

        if _path == "/api/settings":
            return self._json(settings.load())

        if _path == "/api/shells":
            try:
                import real_tools as _rt
                return self._json({"shells": _rt.bg_shell_snapshot(only_running=True)})
            except Exception as e:
                return self._json({"shells": [], "error": str(e)})

        if _path == "/api/shells/logs":
            _qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            _sid = ((_qs.get("id") or [""])[0] or "").strip()
            try:
                _ln = int((_qs.get("lines") or ["200"])[0])
            except Exception:
                _ln = 200
            try:
                import real_tools as _rt
                return self._json(_rt.bg_shell_logs(_sid, _ln))
            except Exception as e:
                return self._json({"ok": False, "error": str(e)})

        if _path == "/api/update/check":
            _uqs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            _force = (_uqs.get("force") or [""])[0] in ("1", "true", "yes")
            return self._json(update_check(force=_force))

        if _path == "/api/update/status":
            return self._json(update_status())

        if _path == "/api/preview/token":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rel = (qs.get("path") or [""])[0]
            info = file_store.preview_target(rel)
            if info is None:
                return self._json({"ok": False, "error": "not found or not previewable"}, 404)
            _p, rp, prefix = info
            tok = _preview_make_token(prefix)
            return self._json({"ok": True,
                               "url": "/api/preview/" + tok + "/" + urllib.parse.quote(rp),
                               "ttl": PREVIEW_TTL})

        if _path.startswith("/api/preview/"):
            rest = _path[len("/api/preview/"):]
            if "/" not in rest:
                return self._json({"ok": False, "error": "bad preview url"}, 400)
            tok, rel_enc = rest.split("/", 1)
            prefix = _preview_check_token(tok)
            if prefix is None:
                return self._json({"ok": False, "error": "preview token expired"}, 403)
            rel = urllib.parse.unquote(rel_enc).replace("\\", "/").strip("/")
            if prefix and not (rel == prefix or rel.startswith(prefix + "/")):
                return self._json({"ok": False, "error": "forbidden"}, 403)
            p = file_store.resolve_preview(rel)
            if p is None:
                return self._json({"error": "not found"}, 404)
            return self._serve_file_bytes(p, file_store.preview_mime(p), None, cache="no-store")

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
        if _path == "/api/git":
            import real_tools as _rt_git
            return self._json(_rt_git.git_key_status())
        if _path == "/api/browser/status":
            return self._json(cdp_browser.status())

        if _path == "/api/term/info":
            return self._json({"ok": True, "user": _term_current_user(), "host": _term_host()})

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
            if not p.exists():
                return self._json({"error": "not found"}, 404)
            disp = "inline" if (inline and not dl) else "attachment"
            ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", p.name) or "file"
            fn = urllib.parse.quote(p.name)
            disposition = f'{disp}; filename="{ascii_name}"; filename*=UTF-8\'\'{fn}'
            return self._serve_file_bytes(p, ctype, disposition)

        if self.path.startswith("/api/chats/messages"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cid = (qs.get("chat_id") or [""])[0]
            if not cid:
                return self._json({"ok": False, "error": "Нужен chat_id"}, 400)
            msgs = chat_store.get_messages(cid)
            try:
                import agent as _agent_mod
                for _m in msgs:
                    if _m.get("role") != "assistant":
                        continue
                    _tk = _m.get("tokens")
                    if not isinstance(_tk, dict):
                        _tk = {}
                    if _tk.get("message") is None:
                        _tk["message"] = _agent_mod.text_token_count(_m.get("content") or "")
                        _tk["message_estimated"] = True
                        _m["tokens"] = _tk
            except Exception:
                pass
            try:
                _cs = chat_store.compacted_stats(cid)
            except Exception:
                _cs = {"count": 0, "up_to": 0}
            _cp, _cc = False, 0
            try:
                _cp = chat_store.get_compact_pending(cid)
                if _cp:
                    _cc = len(chat_store.uncompacted_messages(cid))
            except Exception:
                pass
            return self._json({"ok": True, "messages": msgs,
                               "compacted_count": _cs["count"], "compacted_up_to": _cs["up_to"],
                               "compact_pending": _cp, "compact_count": _cc})

        if self.path.startswith("/api/chats/search"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            q = (qs.get("q") or [""])[0]
            return self._json({"ok": True, "results": chat_store.search(q, 8) if q else []})

        if self.path == "/api/chats":
            return self._json({"ok": True, "chats": chat_store.list_chats()})

        if self.path == "/api/domino":
            lang = _dom_lang(None, qs)
            g = GAME["g"]
            if g is None:
                return self._json({"ok": False, "error": _dom_t(lang, "Игра не начата", "Game not started")}, 404)
            g.lang = lang
            return self._json({"ok": True, "state": g.state()})

        if _path == "/api/cards/state":
            cqs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            lang = _dom_lang(None, cqs)
            g = CARDS["g"]
            if g is None:
                return self._json({"ok": False, "error": _dom_t(lang, "Игра не начата", "Game not started")}, 404)
            g.lang = lang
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
            "/icon.svg", "/icon-192.png",
            "/favicon-16x16.png", "/favicon-32x32.png", "/favicon-48x48.png",
            "/favicon-96x96.png", "/favicon-192x192.png",
        ):
            if ".." in _path:
                return self._json({"error": "not found"}, 404)
            if _path.startswith("/generated/") and not re.search(r"\.(png|svg)$", _path, re.IGNORECASE):
                return self._json({"error": "not found"}, 404)
            return self._serve_static_gz(_path)
        return self._json({"error": "not found"}, 404)


def _harden_data_perms():
    """Права на data/: вход без листинга (711), база chats.db — 644 (sandbox читает для бэкапа),
    секреты (настройки, ключи, MCP, cron, Telegram, auth) — 600 (sandbox не читает)."""
    if os.name != "posix":
        return
    d = BASE_DIR / "data"
    try:
        d.chmod(0o711)
    except Exception as e:
        print("[perms] data:", e, file=sys.stderr)
    db = d / "chats.db"
    try:
        if db.exists():
            db.chmod(0o644)
    except Exception as e:
        print("[perms] chats.db:", e, file=sys.stderr)
    for name in ("auth.db", "settings.json", "mcp.json", "providers.json", "cron.json",
                 "telegram_bot.json", "tunnel.json"):
        try:
            p = d / name
            if p.exists():
                p.chmod(0o600)
        except Exception as e:
            print("[perms] %s: %s" % (name, e), file=sys.stderr)
    _rules_harden()


def main():
    try:
        _harden_data_perms()
    except Exception as e:
        print("[perms] warning:", e, file=sys.stderr)
    try:
        _ensure_default_rules()
    except Exception as e:
        print("[rules] warning:", e, file=sys.stderr)
    try:
        import real_tools as _rt_init
        _rt_init.ensure_workspace_shared()
        if os.name == "posix":
            os.umask(0o000 if getattr(_rt_init, "_WORKSPACE_SHARE_MODE", "group") == "world" else 0o002)
        try:
            _rt_init.ensure_git_defaults()
        except Exception as _ge:
            print("[git] init warning:", _ge, file=sys.stderr)
    except Exception as e:
        print("[workspace] init warning:", e, file=sys.stderr)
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
    try:
        if (settings.load() or {}).get("chrome_cdp_enabled"):
            threading.Thread(target=cdp_browser.autostart, daemon=True).start()
        threading.Thread(target=cdp_browser.watcher, daemon=True).start()
    except Exception as e:
        print("[cdp] autostart error:", e, file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
