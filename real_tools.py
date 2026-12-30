#!/usr/bin/env python3
"""
real_tools.py — реальные инструменты агента.

Каждый инструмент выполняет настоящее действие в системе:
shell, файлы, поиск, HTTP, память. Никаких заглушек.
"""

import subprocess
import shlex
import time
import shutil
import json
import os
import re
import sys
import stat
import base64
import difflib
import hashlib
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from datetime import datetime
from typing import Callable, Any

# --- ????: ???????????? IPv4 (? ?????????? IPv6 ????? ??? ????????) ---
import socket as _socket

_orig_getaddrinfo = _socket.getaddrinfo


def _getaddrinfo_ipv4(host, port, family=0, type=0, proto=0, flags=0):
    try:
        infos = _orig_getaddrinfo(host, port, family, type, proto, flags)
    except _socket.gaierror:
        raise
    v4 = [i for i in infos if i[0] == _socket.AF_INET]
    return v4 or infos


_socket.getaddrinfo = _getaddrinfo_ipv4

BASE_DIR = Path(__file__).parent.resolve()
WORKSPACE_DIR = BASE_DIR / "workspace"
WORKSPACE_DIR.mkdir(exist_ok=True)
MEMORY_FILE = BASE_DIR / "memory.json"
SANDBOX_USER = os.environ.get("SANDBOX_USER", "sandbox")

# Служебные каталоги, в которые не заходим при рекурсивном обходе (search_text, glob).
# Явно указанный path не ограничивается (исключение — .secrets, см. DENY_PATH_PARTS).
SKIP_DIRS = {".git", ".secrets", "node_modules", "__pycache__", ".venv", "venv",
             "dist", "build", ".mypy_cache", ".pytest_cache"}
# Секреты (SSH-ключи, токены) — запрещены для всех файловых инструментов.
DENY_PATH_PARTS = {".secrets"}
# Глобальные правила (data/rules/*.md) — читает и меняет только владелец в UI;
# агенту файловые инструменты их не дают (даже при выключенном «Только рабочая папка»).
GLOBAL_RULES_DIR = BASE_DIR / "data" / "rules"
# Лимиты чтения больших файлов (общие для file_info и search_text)
TEXT_HEAD_LIMIT = 2 * 1024 * 1024   # file_info: сколько байт читать для статистики текста
SEARCH_FILE_MAX = 2_000_000         # search_text: файлы больше этого размера пропускаются


def _in_skip_dir(root: Path, p: Path) -> bool:
    """True, если файл лежит внутри служебной папки из SKIP_DIRS (относительно root)."""
    try:
        parts = p.relative_to(root).parts[:-1]
    except Exception:
        parts = p.parts[:-1]
    return any(part in SKIP_DIRS for part in parts)


def _glob_to_regex(pattern: str):
    """Glob-маска (*, ?, [...], **) → regex для пути относительно корня (как в Path.glob)."""
    i, n, res = 0, len(pattern), []
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern[i:i + 3] == "**/":
                res.append("(?:.*/)?")
                i += 3
                continue
            if pattern[i:i + 2] == "**":
                res.append(".*")
                i += 2
                continue
            res.append("[^/]*")
            i += 1
            continue
        if c == "?":
            res.append("[^/]")
            i += 1
            continue
        if c == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j < n:
                stuff = pattern[i + 1:j]
                if stuff[:1] in ("!", "^"):
                    stuff = "^" + stuff[1:]
                res.append("[" + stuff + "]")
                i = j + 1
                continue
            res.append(r"\[")
            i += 1
            continue
        res.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(res) + "$")


def _setting_flag(key: str, default: bool) -> bool:
    try:
        import settings as _st
        return bool(_st.load().get(key, default))
    except Exception:
        return default


def _full_access() -> bool:
    return _setting_flag("full_access", False)


def _workspace_only() -> bool:
    if _full_access():
        return False
    return _setting_flag("workspace_only", True)


def _isolate_shell_on() -> bool:
    if _full_access():
        return False
    return _setting_flag("isolate_shell", True)


def _deny_secret_msg(raw: str) -> str:
    return ("ОШИБКА: доступ запрещён — папка .secrets содержит ключи и токены "
            "и не доступна файловым инструментам: " + raw)


def _is_global_rules_path(p: Path) -> bool:
    try:
        rp = p.resolve()
        rd = GLOBAL_RULES_DIR.resolve()
    except Exception:
        return False
    return rp == rd or rd in rp.parents


def _deny_rules_msg(raw: str) -> str:
    return ("ОШИБКА: доступ запрещён — глобальные правила (data/rules) агент не читает и не меняет "
            "файловыми инструментами; их редактирует только владелец в Settings → Промпт → Глобальные правила: " + raw)


def _guard_path(raw: str, base: Path = None):
    """Путь с учётом настройки «Только рабочая папка». → (Path, None) или (None, 'ОШИБКА...')."""
    raw = (raw or "").strip()
    if raw and any(part in DENY_PATH_PARTS for part in Path(raw.replace("\\", "/")).parts):
        return None, _deny_secret_msg(raw)
    if _workspace_only():
        if raw:
            p = Path(raw).expanduser()
            if not p.is_absolute():
                s0 = raw.replace("\\", "/")
                if s0 == "workspace":
                    s0 = ""
                elif s0.startswith("workspace/"):
                    s0 = s0[len("workspace/"):]
                p = WORKSPACE_DIR / s0
            try:
                root = WORKSPACE_DIR.resolve()
                rp = p.resolve()
                # симлинк внутри workspace может вести в .secrets — проверяем и разрешённый путь
                if any(part in DENY_PATH_PARTS for part in rp.parts):
                    return None, _deny_secret_msg(raw)
                if _is_global_rules_path(p):
                    return None, _deny_rules_msg(raw)
                if rp != root and root not in rp.parents:
                    return None, ("ОШИБКА: доступ запрещён настройкой «Только рабочая папка» — "
                                  f"можно работать только внутри workspace ({root}). Путь: {raw}")
            except Exception as e:
                return None, f"ОШИБКА: недопустимый путь: {e}"
            return p, None
        return (base or WORKSPACE_DIR), None
    b = base or BASE_DIR
    p = Path(raw).expanduser() if raw else Path(b)
    if not p.is_absolute():
        p = b / p
    try:
        if any(part in DENY_PATH_PARTS for part in p.resolve().parts):
            return None, _deny_secret_msg(raw)
    except Exception:
        pass
    if _is_global_rules_path(p):
        return None, _deny_rules_msg(raw)
    return p, None


def _sandbox_check():
    """Доступен ли изолированный пользователь для shell. → (имя|'', причина)."""
    if os.name != "posix":
        return "", "только Linux/Docker"
    try:
        import pwd
        ent = pwd.getpwnam(SANDBOX_USER)
    except Exception:
        return "", f"пользователь {SANDBOX_USER} не создан"
    if os.geteuid() == ent.pw_uid:
        return SANDBOX_USER, ""
    try:
        res = subprocess.run(["sudo", "-n", "-u", SANDBOX_USER, "true"],
                             capture_output=True, text=True, timeout=10)
        if res.returncode == 0:
            return SANDBOX_USER, ""
        return "", (res.stderr or "sudo недоступен").strip()[:200]
    except Exception as e:
        return "", str(e)


# --- Совместный доступ к workspace (пользователь сервера + sandbox shell) ---
_WORKSPACE_SHARE_MODE = "group"   # "group" — общая группа (664/775); "world" — общий доступ внутри контейнера


def _share_bits(is_dir: bool, world: bool, mode: int = 0) -> int:
    """Доп. биты прав, чтобы файл/папку в workspace могли менять оба пользователя."""
    if is_dir:
        return (0o077 if world else 0o070) | 0o2000
    add = 0o066 if world else 0o060
    if mode & 0o111:
        add |= 0o011 if world else 0o010
    return add


def _workspace_umask() -> str:
    """umask для shell: новые файлы/папки в workspace доступны обоим пользователям."""
    return "0000" if _WORKSPACE_SHARE_MODE == "world" else "0002"


def _chmod_shared_tree(root: Path, only_uid=None, world: bool = False):
    """Выставить общие права на файлы/папки workspace (владельца only_uid или все подряд)."""
    for dirpath, dirnames, filenames in os.walk(str(root)):
        paths = [dirpath] + [os.path.join(dirpath, n) for n in (dirnames + filenames)]
        for p in paths:
            try:
                st = os.lstat(p)
                if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                    continue
                if only_uid is not None and st.st_uid != only_uid:
                    continue
                mode = stat.S_IMODE(st.st_mode)
                new = mode | _share_bits(stat.S_ISDIR(st.st_mode), world, mode)
                if new != mode:
                    os.chmod(p, new)
            except Exception:
                continue


_SB_CHMOD_CODE = (
    "import os, stat, sys\n"
    "root, uid, world = sys.argv[1], int(sys.argv[2]), sys.argv[3] == '1'\n"
    "for dirpath, dirnames, filenames in os.walk(root):\n"
    "    for p in [dirpath] + [os.path.join(dirpath, n) for n in (dirnames + filenames)]:\n"
    "        try:\n"
    "            st = os.lstat(p)\n"
    "            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):\n"
    "                continue\n"
    "            if st.st_uid != uid:\n"
    "                continue\n"
    "            mode = stat.S_IMODE(st.st_mode)\n"
    "            if stat.S_ISDIR(st.st_mode):\n"
    "                add = (0o077 if world else 0o070) | 0o2000\n"
    "            else:\n"
    "                add = 0o066 if world else 0o060\n"
    "                if mode & 0o111:\n"
    "                    add |= 0o011 if world else 0o010\n"
    "            new = mode | add\n"
    "            if new != mode:\n"
    "                os.chmod(p, new)\n"
    "        except Exception:\n"
    "            pass\n"
)


def _chmod_tree_as_sandbox(sandbox_user: str, root: Path, uid: int, world: bool = False):
    """То же для файлов, принадлежащих sandbox (он владелец — chmod через sudo от его имени)."""
    try:
        subprocess.run(
            ["sudo", "-n", "-H", "-u", sandbox_user, "python3", "-c", _SB_CHMOD_CODE,
             str(root), str(uid), "1" if world else "0"],
            capture_output=True, text=True, timeout=120,
        )
    except Exception:
        pass


def _workspace_dirs_writable(root: Path) -> bool:
    try:
        for dirpath, _dn, _fn in os.walk(str(root)):
            if not os.access(dirpath, os.W_OK | os.X_OK):
                return False
        return True
    except Exception:
        return True


def ensure_workspace_shared():
    """Идемпотентно: workspace должен быть доступен на запись и серверу, и sandbox (shell).
    Вызывается при старте сервера. data/ и .env не затрагиваются.
    Если общая группа недоступна (например, sandbox не в группе пользователя сервера) —
    автоматически включает общий доступ внутри контейнера (world) только для workspace."""
    global _WORKSPACE_SHARE_MODE
    try:
        WORKSPACE_DIR.mkdir(exist_ok=True)
        if os.name != "posix" or not hasattr(os, "geteuid"):
            _WORKSPACE_SHARE_MODE = "group"
            return
        me = os.geteuid()
        _chmod_shared_tree(WORKSPACE_DIR, only_uid=me, world=False)
        sb = ""
        try:
            sb, _why = _sandbox_check()
        except Exception:
            sb = ""
        sb_uid = None
        if sb:
            try:
                import pwd as _pwd
                sb_uid = _pwd.getpwnam(sb).pw_uid
            except Exception:
                sb_uid = None
        if sb and sb_uid is not None:
            _chmod_tree_as_sandbox(sb, WORKSPACE_DIR, sb_uid, world=False)
        need_world = False
        if sb and sb_uid is not None:
            pid = os.getpid()
            try:
                r = subprocess.run(
                    ["sudo", "-n", "-H", "-u", sb, "sh", "-c",
                     "touch .perm_probe_%d && rm -f .perm_probe_%d" % (pid, pid)],
                    cwd=str(WORKSPACE_DIR), capture_output=True, text=True, timeout=15,
                )
                if r.returncode != 0:
                    need_world = True
            except Exception:
                pass
        if not need_world and not _workspace_dirs_writable(WORKSPACE_DIR):
            need_world = True
        if need_world:
            _chmod_shared_tree(WORKSPACE_DIR, only_uid=me, world=True)
            if sb and sb_uid is not None:
                _chmod_tree_as_sandbox(sb, WORKSPACE_DIR, sb_uid, world=True)
            _WORKSPACE_SHARE_MODE = "world"
        else:
            _WORKSPACE_SHARE_MODE = "group"
    except Exception as e:
        print("[workspace] ensure_workspace_shared warning:", e, file=sys.stderr)


GIT_SECRETS_DIR = WORKSPACE_DIR / ".secrets" / "git"
GIT_IDENTITY_NAME = "AI Agent Terminal"
GIT_IDENTITY_EMAIL = "agent@localhost"

# GitHub classic / fine-grained PAT (works over HTTPS for any repo) + готовые HTTPS-креды
GIT_TOKEN_RE = re.compile(r"^(?:gh[pousr]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255})$")
GIT_CRED_LINE_RE = re.compile(r"^https://[^\s/@]+(?::[^\s/@]+)?@github\.com/?$")


def git_secret_kind(text: str) -> str:
    """'token' для GitHub PAT (ghp_...), 'credentials' для строки https://user:token@github.com, иначе ''."""
    t = str(text or "").strip()
    if GIT_TOKEN_RE.match(t):
        return "token"
    if GIT_CRED_LINE_RE.match(t):
        return "credentials"
    return ""


def _sandbox_pwd(sandbox_user: str):
    try:
        import pwd
        return pwd.getpwnam(sandbox_user)
    except Exception:
        return None


def _read_secret_bytes(path: Path, sandbox_user: str):
    try:
        return path.read_bytes()
    except Exception:
        pass
    try:
        r = subprocess.run(["sudo", "-n", "-H", "-u", sandbox_user, "cat", str(path)],
                           capture_output=True, timeout=8)
        if r.returncode == 0 and r.stdout:
            return r.stdout
    except Exception:
        pass
    return None


def _sandbox_cat(sandbox_user: str, dest: str):
    try:
        r = subprocess.run(["sudo", "-n", "-H", "-u", sandbox_user, "cat", dest],
                           capture_output=True, timeout=8)
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


def _sandbox_write_private(sandbox_user: str, data: bytes, sh_tail: str):
    try:
        r = subprocess.run(
            ["sudo", "-n", "-H", "-u", sandbox_user, "sh", "-c", sh_tail],
            input=data, capture_output=True, timeout=10,
        )
        return r.returncode == 0
    except Exception:
        return False


def _prepare_sandbox_git_creds(sandbox_user: str) -> dict:
    """Скопировать SSH-ключ/credentials из workspace/.secrets/git в дом sandbox (chmod 600).
    Возвращает {'ssh_key': path|'', 'credentials': path|''} (пути внутри sandbox)."""
    out = {"ssh_key": "", "credentials": ""}
    ent = _sandbox_pwd(sandbox_user)
    if not ent:
        return out
    home = ent.pw_dir
    try:
        key_src = ""
        for nm in ("id_ed25519", "id_ecdsa", "id_rsa", "id_dsa"):
            p = GIT_SECRETS_DIR / nm
            if p.exists():
                key_src = str(p)
                break
        if key_src:
            data = _read_secret_bytes(Path(key_src), sandbox_user)
            if data:
                dest = home + "/.ssh/agent_id"
                cur = _sandbox_cat(sandbox_user, dest)
                if cur == data:
                    out["ssh_key"] = dest
                else:
                    sh = ('umask 077; mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh" && '
                          'touch "$HOME/.ssh/known_hosts" && chmod 600 "$HOME/.ssh/known_hosts" && '
                          'cat > "$HOME/.ssh/agent_id" && chmod 600 "$HOME/.ssh/agent_id"')
                    if _sandbox_write_private(sandbox_user, data, sh):
                        out["ssh_key"] = dest
        else:
            try:
                subprocess.run(["sudo", "-n", "-H", "-u", sandbox_user, "rm", "-f", home + "/.ssh/agent_id"],
                               capture_output=True, timeout=8)
            except Exception:
                pass
        cred_src = ""
        for nm in ("credentials", ".git-credentials"):
            p = GIT_SECRETS_DIR / nm
            if p.exists():
                cred_src = str(p)
                break
        if cred_src:
            data = _read_secret_bytes(Path(cred_src), sandbox_user)
            if data:
                dest = home + "/.git-credentials"
                cur = _sandbox_cat(sandbox_user, dest)
                if cur == data:
                    out["credentials"] = dest
                else:
                    sh = 'umask 077; cat > "$HOME/.git-credentials" && chmod 600 "$HOME/.git-credentials"'
                    if _sandbox_write_private(sandbox_user, data, sh):
                        out["credentials"] = dest
        else:
            try:
                subprocess.run(["sudo", "-n", "-H", "-u", sandbox_user, "rm", "-f", home + "/.git-credentials"],
                               capture_output=True, timeout=8)
            except Exception:
                pass
        # Приоритет у SSH: если сохранён SSH-ключ — git@github.com: идут по SSH (insteadOf НЕ ставим).
        # Токен при этом работает для https://github.com/... ремоутов.
        # Если ключа нет, а токен есть — SSH-адреса переписываем на HTTPS.
        try:
            def _sb_git(*gargs):
                return subprocess.run(["sudo", "-n", "-H", "-u", sandbox_user, "git", *gargs],
                                      capture_output=True, text=True, timeout=10)
            if out.get("ssh_key"):
                _sb_git("config", "--global", "--unset-all", "url.https://github.com/.insteadOf")
            elif out.get("credentials"):
                _sb_git("config", "--global", "--replace-all",
                        "url.https://github.com/.insteadOf", "git@github.com:")
                cur = (_sb_git("config", "--global", "--get-all",
                               "url.https://github.com/.insteadOf").stdout or "").splitlines()
                if "ssh://git@github.com/" not in cur:
                    _sb_git("config", "--global", "--add",
                            "url.https://github.com/.insteadOf", "ssh://git@github.com/")
            else:
                _sb_git("config", "--global", "--unset-all", "url.https://github.com/.insteadOf")
            if out.get("credentials"):
                _sb_git("config", "--global", "--replace-all",
                        "credential.https://github.com.helper",
                        "store --file=" + home + "/.git-credentials")
            else:
                _sb_git("config", "--global", "--unset-all", "credential.https://github.com.helper")
        except Exception:
            pass
    except Exception:
        pass
    return out


def _sandbox_git_env_prefix(sandbox_user: str) -> str:
    """Экспорт для shell (sandbox): safe.directory, GIT_TERMINAL_PROMPT=0,
    SSH-ключ / HTTPS credentials из workspace/.secrets/git."""
    entries = [("safe.directory", "*")]
    try:
        creds = _prepare_sandbox_git_creds(sandbox_user)
    except Exception:
        creds = {}
    if creds.get("credentials"):
        entries.append(("credential.helper", "store --file=" + creds["credentials"]))
    exports = ["export GIT_TERMINAL_PROMPT=0",
               "export GIT_CONFIG_COUNT=%d" % len(entries)]
    for i, (k, v) in enumerate(entries):
        exports.append("export GIT_CONFIG_KEY_%d=%s" % (i, shlex.quote(k)))
        exports.append("export GIT_CONFIG_VALUE_%d=%s" % (i, shlex.quote(v)))
    if creds.get("ssh_key"):
        kh = os.path.join(os.path.dirname(creds["ssh_key"]), "known_hosts")
        cmd = ("ssh -i %s -o IdentitiesOnly=yes -o UserKnownHostsFile=%s -o StrictHostKeyChecking=accept-new"
               % (creds["ssh_key"], kh))
        exports.append("export GIT_SSH_COMMAND=" + shlex.quote(cmd))
    return "; ".join(exports) + "; "


def ensure_git_defaults():
    """Идемпотентно настроить git для пользователя сервера и sandbox:
    safe.directory=*, автор коммитов по умолчанию, ~/.ssh/known_hosts у sandbox."""
    try:
        if os.name != "posix" or not hasattr(os, "geteuid"):
            return
        try:
            import pwd as _pwd
            env = os.environ.copy()
            env["HOME"] = _pwd.getpwuid(os.geteuid()).pw_dir
        except Exception:
            env = os.environ.copy()

        def _g(args):
            try:
                return subprocess.run(["git", *args], capture_output=True, text=True,
                                      timeout=10, env=env).stdout or ""
            except Exception:
                return ""

        if "*" not in _g(["config", "--global", "--get-all", "safe.directory"]).splitlines():
            _g(["config", "--global", "--add", "safe.directory", "*"])
        if not _g(["config", "--global", "--get", "user.name"]).strip():
            _g(["config", "--global", "user.name", GIT_IDENTITY_NAME])
        if not _g(["config", "--global", "--get", "user.email"]).strip():
            _g(["config", "--global", "user.email", GIT_IDENTITY_EMAIL])
        if not _g(["config", "--global", "--get", "init.defaultBranch"]).strip():
            _g(["config", "--global", "init.defaultBranch", "main"])

        try:
            sb, _why = _sandbox_check()
        except Exception:
            sb = ""
        if not sb:
            return

        def _sb(sh_code):
            try:
                r = subprocess.run(["sudo", "-n", "-H", "-u", sb, "sh", "-c", sh_code],
                                   capture_output=True, text=True, timeout=15, env=env)
                return (r.stdout or "") if r.returncode == 0 else ""
            except Exception:
                return ""

        _sb('mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh" && '
            'touch "$HOME/.ssh/known_hosts" && chmod 600 "$HOME/.ssh/known_hosts"')
        if "*" not in _sb("git config --global --get-all safe.directory 2>/dev/null").splitlines():
            _sb("git config --global --add safe.directory '*'")
        if not _sb("git config --global --get user.name 2>/dev/null").strip():
            _sb("git config --global user.name " + shlex.quote(GIT_IDENTITY_NAME))
        if not _sb("git config --global --get user.email 2>/dev/null").strip():
            _sb("git config --global user.email " + shlex.quote(GIT_IDENTITY_EMAIL))
        if not _sb("git config --global --get init.defaultBranch 2>/dev/null").strip():
            _sb("git config --global init.defaultBranch main")
        try:
            _prepare_sandbox_git_creds(sb)
        except Exception:
            pass
    except Exception as e:
        print("[git] ensure_git_defaults warning:", e, file=sys.stderr)


def git_key_status() -> dict:
    """Статус ключей git в workspace/.secrets/git (без выдачи секретов)."""
    name = ""
    try:
        for nm in ("id_ed25519", "id_ecdsa", "id_rsa", "id_dsa"):
            if (GIT_SECRETS_DIR / nm).exists():
                name = nm
                break
    except Exception:
        pass
    has_creds = False
    try:
        has_creds = any((GIT_SECRETS_DIR / nm).exists() for nm in ("credentials", ".git-credentials"))
    except Exception:
        pass
    kind = "both" if (name and has_creds) else ("ssh" if name else ("token" if has_creds else ""))
    return {"ok": True, "installed": bool(name), "name": name, "kind": kind,
            "has_credentials": bool(has_creds), "dir": "workspace/.secrets/git"}


def save_git_key(key_text: str) -> dict:
    """Сохранить доступ к GitHub: классический токен (ghp_...) / строку https://user:token@github.com
    в workspace/.secrets/git/credentials, либо приватный SSH-ключ в workspace/.secrets/git/id_ed25519 (600)."""
    try:
        key = str(key_text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not key:
            return {"ok": False, "error": "нужен токен или приватный ключ", "error_code": "no_key"}
        if len(key) > 32768:
            return {"ok": False, "error": "слишком длинный секрет", "error_code": "bad_key"}
        kind = git_secret_kind(key)
        if kind:
            line = ("https://x-access-token:" + key + "@github.com") if kind == "token" else key.rstrip("/")
            GIT_SECRETS_DIR.mkdir(parents=True, exist_ok=True)
            dst = GIT_SECRETS_DIR / "credentials"
            tmp = GIT_SECRETS_DIR / (".credentials.tmp." + str(os.getpid()))
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
            try:
                os.chmod(str(tmp), 0o600)
            except Exception:
                pass
            os.replace(str(tmp), str(dst))
            try:
                p = GIT_SECRETS_DIR / ".git-credentials"
                if p.exists():
                    p.unlink()
            except Exception:
                pass
            try:
                sb, _why = _sandbox_check()
                if sb:
                    _prepare_sandbox_git_creds(sb)
            except Exception:
                pass
            return {"ok": True, "installed": False, "kind": kind, "has_credentials": True, "name": "credentials"}
        if ("-----BEGIN" not in key or "PRIVATE KEY-----" not in key or "-----END" not in key
                or ("-----END" in key and key.find("-----BEGIN") > key.find("-----END"))):
            return {"ok": False, "error": "это не похоже на приватный SSH-ключ", "error_code": "bad_key"}
        if re.search(r"[^\x09\x0a\x20-\x7e]", key):
            return {"ok": False, "error": "ключ содержит недопустимые символы", "error_code": "bad_key"}
        key = key + "\n"
        GIT_SECRETS_DIR.mkdir(parents=True, exist_ok=True)
        dst = GIT_SECRETS_DIR / "id_ed25519"
        tmp = GIT_SECRETS_DIR / (".id_ed25519.tmp." + str(os.getpid()))
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(key)
        try:
            os.chmod(str(tmp), 0o600)
        except Exception:
            pass
        os.replace(str(tmp), str(dst))
        for nm in ("id_ecdsa", "id_rsa", "id_dsa"):
            try:
                p = GIT_SECRETS_DIR / nm
                if p.exists():
                    p.unlink()
            except Exception:
                pass
        try:
            sb, _why = _sandbox_check()
            if sb:
                _prepare_sandbox_git_creds(sb)
        except Exception:
            pass
        return {"ok": True, "installed": True, "name": "id_ed25519"}
    except Exception as e:
        return {"ok": False, "error": str(e), "error_code": "write_failed"}


def delete_git_key() -> dict:
    """Удалить сохранённый секрет GitHub (SSH-ключ и/или токен) и его копии в sandbox."""
    try:
        removed = []
        for nm in ("id_ed25519", "id_ecdsa", "id_rsa", "id_dsa", "credentials", ".git-credentials"):
            try:
                p = GIT_SECRETS_DIR / nm
                if p.exists():
                    p.unlink()
                    removed.append(nm)
            except Exception:
                pass
        try:
            sb, _why = _sandbox_check()
            if sb:
                _prepare_sandbox_git_creds(sb)
        except Exception:
            pass
        return {"ok": True, "removed": removed}
    except Exception as e:
        return {"ok": False, "error": str(e), "error_code": "write_failed"}


def _sandbox_write_text(sandbox_user: str, path: Path, content: str, append: bool = False, enc: str = "utf-8"):
    """Записать файл от имени sandbox-пользователя. → (ok, error)."""
    um = "0o000" if _WORKSPACE_SHARE_MODE == "world" else "0o002"
    code = (
        "import json,os,sys\n"
        "os.umask(" + um + ")\n"
        "d=json.load(sys.stdin)\n"
        "p=d['path']\n"
        "par=os.path.dirname(p)\n"
        "if par: os.makedirs(par, exist_ok=True)\n"
        "open(p,d.get('mode','w'),encoding=d.get('enc','utf-8')).write(d['content'])\n"
        "print('OK')\n"
    )
    try:
        import json as _json
        r = subprocess.run(
            ["sudo", "-n", "-H", "-u", sandbox_user, "python3", "-c", code],
            input=_json.dumps({"path": str(path), "content": content,
                               "mode": "a" if append else "w", "enc": enc or "utf-8"}, ensure_ascii=False),
            capture_output=True, text=True, timeout=30, cwd=str(WORKSPACE_DIR),
        )
        if r.returncode == 0 and "OK" in (r.stdout or ""):
            return True, ""
        return False, ((r.stderr or r.stdout or "").strip() or "sandbox write failed")
    except Exception as e:
        return False, str(e)


def _write_text_direct(path: Path, content: str, append: bool = False, enc: str = "utf-8"):
    """Записать файл от текущего пользователя сервера. → (ok, error|exception)."""
    world = (_WORKSPACE_SHARE_MODE == "world")
    try:
        missing = []
        cur = path.parent
        while cur and not cur.exists() and cur != cur.parent:
            missing.append(cur)
            cur = cur.parent
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a" if append else "w", encoding=enc or "utf-8", newline="") as f:
            f.write(content)
        try:
            for d in reversed(missing):
                st = os.stat(d)
                os.chmod(d, stat.S_IMODE(st.st_mode) | _share_bits(True, world))
            st = os.stat(path)
            mode = stat.S_IMODE(st.st_mode)
            os.chmod(path, mode | _share_bits(False, world, mode))
        except Exception:
            pass
        return True, None
    except Exception as e:
        return False, e


def _decode_text_auto(raw: bytes, partial: bool = False):
    """Декодировать байты с автоопределением кодировки (utf-8-sig / utf-8 / cp1251).
    Переводы строк нормализуются к \n. → (text, encoding).
    partial=True — байты прочитаны не целиком (обрезаны по лимиту): пробуем отбросить
    до 3 байт в конце, чтобы не сломать многобайтовый символ UTF-8 на границе."""
    if partial:
        for cut in range(0, 4):
            chunk = raw[:len(raw) - cut] if cut else raw
            if not chunk:
                break
            try:
                e = "utf-8-sig" if chunk.startswith(b"\xef\xbb\xbf") else "utf-8"
                return chunk.decode(e).replace("\r\n", "\n").replace("\r", "\n"), e
            except UnicodeDecodeError:
                continue
    text, enc = None, "utf-8"
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            text, enc = raw.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            text = None
    if text is None:
        for e in ("utf-8", "cp1251"):
            try:
                text, enc = raw.decode(e), e
                break
            except (UnicodeDecodeError, LookupError):
                continue
    if text is None:
        text, enc = raw.decode("utf-8", errors="replace"), "utf-8"
    return text.replace("\r\n", "\n").replace("\r", "\n"), enc


def _read_text_auto(path: Path):
    """Прочитать текст целиком с автоопределением кодировки. → (text, encoding)."""
    return _decode_text_auto(path.read_bytes())


def _write_text_shared(path: Path, content: str, append: bool = False, enc: str = "utf-8"):
    """Записать текст в файл (создаёт каталоги).
    При включённой «Изоляции shell» пишет от того же пользователя (sandbox), что и shell,
    чтобы файлы инструментов и shell были доступны обоим (с откатом на пользователя сервера).
    При выключенной изоляции пишет от пользователя сервера, а при Permission denied
    (файлы/папки, принадлежащие sandbox) — повторяет запись через sandbox. → (ok, error)."""
    enc = enc or "utf-8"
    isolate = False
    try:
        isolate = _isolate_shell_on()
    except Exception:
        isolate = False
    if isolate:
        try:
            sb, _why = _sandbox_check()
        except Exception:
            sb = ""
        if sb:
            ok, _err = _sandbox_write_text(sb, path, content, append, enc)
            if ok:
                return True, ""
        ok, err = _write_text_direct(path, content, append, enc)
        return (True, "") if ok else (False, str(err))
    ok, err = _write_text_direct(path, content, append, enc)
    if ok:
        return True, ""
    if isinstance(err, PermissionError):
        try:
            sb, _why = _sandbox_check()
        except Exception:
            sb = ""
        if sb:
            ok2, _err2 = _sandbox_write_text(sb, path, content, append, enc)
            if ok2:
                return True, ""
    return False, str(err)

# ----------------------------------------------------------------------------
# Инструменты
# ----------------------------------------------------------------------------

DANGEROUS_CMD = (
    r"\brm\s+-(rf|fr)\b",
    r"git\s+push\s+.*--force",
    r"\bcurl\b[^|]*\|\s*(sh|bash)\b",
    r"\bwget\b[^|]*\|\s*(sh|bash)\b",
    r"\bmkfs\b",
    r"\bdd\s+if=",
    r"\bdocker\s+(rm|rmi|system)\b",
    r"\bchmod\s+777\b",
    r"\bshutdown\b|\breboot\b",
)


SHELL_OUTPUT_CAP = 200_000   # символов на поток (stdout / stderr) — защита памяти от yes / find /


def _kill_proc_group(proc) -> None:
    """Убить процесс вместе с дочерними (своя сессия через start_new_session; на Windows — taskkill /T)."""
    try:
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        else:
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    except Exception:
        pass


def _popen_capture(argv, shell: bool, timeout: int, cwd=None, env=None, cap: int = SHELL_OUTPUT_CAP):
    """Запуск команды в отдельной сессии; вывод читается с потолком cap символов на поток.
    По таймауту убивается вся группа процессов (sh и фоновые дети).
    Возвращает (returncode, stdout, stderr, timed_out, truncated)."""
    import threading as _thr
    proc = subprocess.Popen(
        argv, shell=shell, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, errors="replace",
        cwd=cwd, env=env,
        start_new_session=(os.name == "posix"),
    )
    out_chunks, err_chunks = [], []
    state = {"out": 0, "err": 0, "trunc": False}

    def _reader(stream, chunks, key):
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                if state[key] < cap:
                    take = chunk[: cap - state[key]]
                    chunks.append(take)
                    state[key] += len(take)
                    if len(take) < len(chunk):
                        state["trunc"] = True
                else:
                    state["trunc"] = True
        except Exception:
            pass

    t_out = _thr.Thread(target=_reader, args=(proc.stdout, out_chunks, "out"), daemon=True)
    t_err = _thr.Thread(target=_reader, args=(proc.stderr, err_chunks, "err"), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_proc_group(proc)
        try:
            proc.wait(timeout=3)
        except Exception:
            pass
    t_out.join(timeout=2)
    t_err.join(timeout=2)
    for _st in (proc.stdout, proc.stderr):
        try:
            _st.close()
        except Exception:
            pass
    return proc.returncode, "".join(out_chunks), "".join(err_chunks), timed_out, bool(state["trunc"])



# ================= ФОНОВЫЕ ОБОЛОЧКИ (background / persistent shell, как в OpenCode) =================
BG_SHELL_MAX = 1                 # одновременно можно держать только ОДНУ фоновую оболочку
BG_LOG_READ_CAP = 200_000        # символов лога, читаемых за раз (хвост)
_BG_SHELLS: dict = {}            # id -> {id, pid, proc, cmd, started, log, persistent}
_BG_SEQ = [0]
_BG_LOCK = None


def _bg_lock():
    global _BG_LOCK
    if _BG_LOCK is None:
        import threading as _thr
        _BG_LOCK = _thr.Lock()
    return _BG_LOCK


def _bg_logs_dir():
    d = WORKSPACE_DIR / ".shells"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d


def _bg_kill_group(pid) -> None:
    """Убить группу процессов фоновой оболочки.
    Сервер работает от user, а дети — от sandbox: killpg от user по ним не проходит (EPERM).
    Поэтому сначала kill группы от sandbox (как _term_kill_group в server.py), затем прямой killpg."""
    try:
        pid = int(pid)
    except Exception:
        return
    if pid <= 0:
        return
    try:
        subprocess.run(
            ["sudo", "-n", "-H", "-u", SANDBOX_USER, "sh", "-c",
             "kill -9 -%d 2>/dev/null || true" % pid],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4,
        )
    except Exception:
        pass
    try:
        os.killpg(pid, 9)          # pid = лидер сессии/группы (start_new_session)
    except Exception:
        try:
            os.kill(pid, 9)
        except Exception:
            pass


def _bg_state_path():
    return _bg_logs_dir() / "state.json"


def _bg_state_save() -> None:
    """Сохранить список фоновых оболочек и счётчик id на диск (переживает перезапуск сервера)."""
    try:
        items = []
        with _bg_lock():
            snapshot = list(_BG_SHELLS.values())
            seq = _BG_SEQ[0]
        for s in snapshot:
            proc = s.get("proc")
            alive = False
            try:
                if proc is not None:
                    alive = proc.poll() is None
                else:
                    alive = _pid_alive(int(s.get("pid") or 0))
            except Exception:
                alive = False
            if not alive:
                continue            # мёртвые/убитые в state.json не пишем (вкладка не должна воскресать)
            items.append({"id": s["id"], "pid": s.get("pid"), "cmd": s.get("cmd") or "",
                          "log": s.get("log"), "started": s.get("started"),
                          "persistent": bool(s.get("persistent"))})
        _bg_state_path().write_text(json.dumps({"seq": seq, "items": items}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _bg_state_load() -> None:
    """Подхватить записи о фоновых оболочках с диска (после перезапуска сервера): id, pid, лог, команда."""
    p = _bg_state_path()
    if not p.is_file():
        return
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(d, dict):
        return
    try:
        _BG_SEQ[0] = max(_BG_SEQ[0], int(d.get("seq") or 0))
    except Exception:
        pass
    for it in d.get("items") or []:
        try:
            sid = str(it.get("id") or "")
            if not sid:
                continue
            try:
                _BG_SEQ[0] = max(_BG_SEQ[0], int(str(sid).split("-")[-1]))
            except Exception:
                pass
            try:
                if not _pid_alive(int(it.get("pid") or 0)):
                    continue        # процесс умер/убит — запись не подхватываем (и убираем из state при следующем сохранении)
            except Exception:
                continue
            with _bg_lock():
                if sid in _BG_SHELLS:
                    continue
                _BG_SHELLS[sid] = {"id": sid, "pid": it.get("pid"), "proc": None,
                                   "cmd": it.get("cmd") or "", "started": it.get("started"),
                                   "log": it.get("log"), "persistent": bool(it.get("persistent"))}
        except Exception:
            continue
    try:
        _bg_state_save()        # подчистить state.json от мёртвых записей
    except Exception:
        pass


try:
    _bg_state_load()
except Exception:
    pass


BG_DEAD_SHOW_SEC = 8            # сколько секунд UI ещё видит только что остановленную оболочку (без свечения)


def bg_shell_snapshot(only_running: bool = False) -> list:
    """Список фоновых оболочек (id, pid, cmd, started, persistent, running, exit, log).
    only_running=True (для UI/API): только работающие + только что остановленные (BG_DEAD_SHOW_SEC секунд)."""
    out = []
    now = time.time()
    with _bg_lock():
        items = list(_BG_SHELLS.values())
    for s in items:
        proc = s.get("proc")
        rc = None
        running = False
        try:
            if proc is not None:
                rc = proc.poll()
                running = rc is None
            else:
                running = _pid_alive(int(s.get("pid") or 0))
        except Exception:
            running = False
        if running:
            s["_dead_at"] = None
        elif s.get("_dead_at") is None:
            s["_dead_at"] = now
        rec = {"id": s["id"], "pid": s.get("pid"), "cmd": s.get("cmd") or "",
               "started": s.get("started"), "persistent": bool(s.get("persistent")),
               "running": bool(running), "exit": rc, "log": s.get("log")}
        if only_running and not running:
            continue        # UI/API видят только работающие оболочки — после «Стоп» вкладка исчезает сразу
        out.append(rec)
    out.sort(key=lambda x: x.get("started") or 0)
    if only_running and len(out) > 1:
        out = [out[-1]]    # вкладка оболочки в чате — всегда одна (самая новая, если вдруг осталось несколько)
    return out


def bg_shell_kill(sid: str) -> str:
    """Остановить фоновую оболочку: убить всю группу процессов (включая детей под sandbox)."""
    sid = str(sid or "").strip()
    with _bg_lock():
        s = _BG_SHELLS.get(sid)
    if not s:
        return "ОШИБКА: фоновая оболочка %r не найдена. Список: shell({\"action\": \"list\"})" % sid
    proc = s.get("proc")
    pid = s.get("pid")
    try:
        if os.name == "posix" and pid:
            _bg_kill_group(pid)       # сначала от sandbox, потом напрямую — сносит и сирот
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
        else:
            try:
                _bg_kill_group(pid)
            except Exception:
                pass
    except Exception as e:
        return "ОШИБКА остановки %s: %s" % (sid, e)
    rc = None
    try:
        rc = proc.poll() if proc is not None else None
    except Exception:
        rc = None
    # удалить запись: из памяти и из state.json (и для кнопки Стоп в UI, и для shell {id, action: kill} — одна и та же функция)
    try:
        with _bg_lock():
            _BG_SHELLS.pop(sid, None)
    except Exception:
        pass
    try:
        _bg_state_save()
    except Exception:
        pass
    return "Фоновая оболочка %s остановлена." % sid + (" (код выхода: %s)" % rc if rc is not None else "")


def bg_shell_logs(sid: str, lines: int = 0) -> dict:
    """Текст лога фоновой оболочки (для UI и инструмента). lines>0 — только последние N строк."""
    sid = str(sid or "").strip()
    with _bg_lock():
        s = _BG_SHELLS.get(sid)
    if not s:
        return {"ok": False, "error": "not found", "id": sid}
    proc = s.get("proc")
    rc = None
    running = False
    try:
        if proc is not None:
            rc = proc.poll()
            running = rc is None
        else:
            running = _pid_alive(int(s.get("pid") or 0))
    except Exception:
        pass
    text = ""
    try:
        p = Path(s.get("log") or "")
        if p.is_file():
            data = p.read_bytes()[-BG_LOG_READ_CAP:]
            text = data.decode("utf-8", "replace")
            if lines and lines > 0:
                text = "\n".join(text.splitlines()[-lines:])
    except Exception as e:
        text = "(ошибка чтения лога: %s)" % e
    return {"ok": True, "id": sid, "cmd": s.get("cmd") or "", "running": bool(running), "exit": rc, "text": text}


def _bg_is_running(s) -> bool:
    """Жива ли фоновая оболочка (proc.poll или _pid_alive для подхваченных из state.json)."""
    try:
        proc = s.get("proc")
        if proc is not None:
            return proc.poll() is None
        return _pid_alive(int(s.get("pid") or 0))
    except Exception:
        return False


def bg_shell_kill_ephemeral() -> list:
    """Погасить фоновые оболочки с persistent=False — вызывается по завершении ответа агента."""
    ids = []
    with _bg_lock():
        for s in _BG_SHELLS.values():
            if not s.get("persistent"):
                ids.append(s.get("id"))
    for sid in ids:
        try:
            bg_shell_kill(sid)
        except Exception:
            pass
    return ids


def _bg_shell_start(cmd: str, persistent: bool = False) -> str:
    """Запустить команду в фоне (отдельная сессия, вывод в лог-файл) и вернуть id/pid/лог сразу."""
    with _bg_lock():
        cur_ids = []
        for s in _BG_SHELLS.values():
            try:
                if _bg_is_running(s):
                    cur_ids.append(s["id"])
            except Exception:
                pass
        alive = len(cur_ids)
        if alive >= BG_SHELL_MAX:
            return ("ОШИБКА: можно запустить только ОДНУ фоновую оболочку, а сейчас уже работает: %s. "
                    "Останови её: shell({\"id\": \"%s\", \"action\": \"kill\"}) — или посмотри: "
                    "shell({\"id\": \"%s\", \"action\": \"logs\"}) — и запусти новую." % (
                        ", ".join(cur_ids) or "sh", (cur_ids or ["sh-1"])[0], (cur_ids or ["sh-1"])[0]))
        _BG_SEQ[0] += 1
        sid = "sh-%d" % _BG_SEQ[0]
    log_dir = _bg_logs_dir()
    log_path = log_dir / (sid + ".log")
    sandbox_user = ""
    if _isolate_shell_on():
        sandbox_user, why = _sandbox_check()
        if not sandbox_user:
            return ("ОШИБКА: включена настройка «Изоляция shell», но изолированный пользователь "
                    "недоступен в этом окружении (%s). Запусти агента в Docker-образе AI Agent Terminal "
                    "или отключи настройку в Настройках → Общие." % why)
    fh = None
    try:
        fh = open(log_path, "wb")
        env = None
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
            try:
                _git_pref = _sandbox_git_env_prefix(sandbox_user)
            except Exception:
                _git_pref = "export GIT_TERMINAL_PROMPT=0; "
            argv = ["sudo", "-n", "-H", "-u", sandbox_user, "sh", "-c",
                    "umask " + _workspace_umask() + "; export PYTHONUNBUFFERED=1; " + _git_pref + cmd]
            use_shell = False
        else:
            argv = (("umask " + _workspace_umask() + "; export GIT_TERMINAL_PROMPT=0; export PYTHONUNBUFFERED=1; ") + cmd) if os.name == "posix" else cmd
            use_shell = True
        proc = subprocess.Popen(
            argv, shell=use_shell, stdin=subprocess.DEVNULL,
            stdout=fh, stderr=subprocess.STDOUT, cwd=str(WORKSPACE_DIR), env=env,
            start_new_session=(os.name == "posix"),
        )
        fh.close()
    except Exception as e:
        try:
            if fh is not None:
                fh.close()
        except Exception:
            pass
        return "ОШИБКА запуска в фоне: %s" % e
    with _bg_lock():
        _BG_SHELLS[sid] = {"id": sid, "pid": proc.pid, "proc": proc, "cmd": cmd,
                           "started": time.time(), "log": str(log_path), "persistent": bool(persistent)}
    try:
        _bg_state_save()
    except Exception:
        pass
    rel_log = ".shells/%s.log" % sid
    return ("Запущено в фоне: id=%s, pid=%s%s\n"
            "Лог: workspace/%s\n"
            "Статус: shell({\"id\": \"%s\", \"action\": \"status\"}) | лог: shell({\"id\": \"%s\", \"action\": \"logs\"}) | "
            "стоп: shell({\"id\": \"%s\", \"action\": \"kill\"}) | список: shell({\"action\": \"list\"})\n"
            "Процесс живёт после ответа%s; в чате у пользователя вкладка с кнопкой «Стоп»." % (
                sid, proc.pid, (" (persistent)" if persistent else ""), rel_log, sid, sid, sid,
                ", пока его не остановить или не перезапустится контейнер" if persistent else ""))


def _bg_shell_action(args: dict) -> str:
    """Действия с фоновыми оболочками: list / status / logs / kill."""
    action = str(args.get("action") or "").strip().lower()
    sid = str(args.get("id") or "").strip()
    if not action:
        action = "status" if sid else "list"
    if action == "list":
        snap = bg_shell_snapshot()
        if not snap:
            return "Фоновых оболочек нет."
        lines = ["Фоновые оболочки (%d):" % len(snap)]
        for s in snap:
            st = "работает" if s["running"] else ("завершена (код %s)" % s["exit"])
            lines.append("- %s | pid %s | %s | %s | %s" % (s["id"], s["pid"], st, (s.get("cmd") or "")[:120], s.get("log")))
        return "\n".join(lines)
    if not sid:
        return "ОШИБКА: нужен id фоновой оболочки (например \"sh-1\"). Список: shell({\"action\": \"list\"})"
    with _bg_lock():
        s = _BG_SHELLS.get(sid)
    if not s:
        return "ОШИБКА: фоновая оболочка %s не найдена. Список: shell({\"action\": \"list\"})" % sid
    proc = s.get("proc")
    rc = None
    running = False
    try:
        if proc is not None:
            rc = proc.poll()
            running = rc is None
        else:
            running = _pid_alive(int(s.get("pid") or 0))
    except Exception:
        pass
    if action == "status":
        return "%s: %s | pid %s | %s | лог: %s" % (
            sid, "работает" if running else ("завершена (код %s)" % rc), s.get("pid"), (s.get("cmd") or "")[:160], s.get("log"))
    if action == "logs":
        try:
            lines_n = int(args.get("lines") or 0)
        except Exception:
            lines_n = 0
        res = bg_shell_logs(sid, lines_n)
        if not res.get("ok"):
            return "ОШИБКА: фоновая оболочка %s не найдена." % sid
        txt = res.get("text") or ""
        if not txt.strip():
            txt = "(пусто)"
        head = "Лог %s (%s, %s):" % (sid, "работает" if res.get("running") else ("завершена (код %s)" % res.get("exit")), s.get("log"))
        return head + "\n" + txt[-BG_LOG_READ_CAP:]
    if action == "kill":
        return bg_shell_kill(sid)
    return "ОШИБКА: неизвестное action=%r (можно: list, status, logs, kill)" % action


_PORT_SCAN_CODE = r"""
import os, sys
inodes = set(sys.argv[1:])
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    d = "/proc/%s/fd" % pid
    try:
        fds = os.listdir(d)
    except Exception:
        continue
    for fd in fds:
        try:
            link = os.readlink(d + "/" + fd)
        except Exception:
            continue
        if link.startswith("socket:[") and link[8:-1] in inodes:
            try:
                cmd = open("/proc/%s/cmdline" % pid, "rb").read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
            except Exception:
                cmd = ""
            print("pid %s: %s" % (pid, cmd[:160] or "?"))
            sys.exit(0)
print("")
"""


def _port_holder(port) -> str:
    """Кто слушает TCP-порт (pid + команда): через /proc (без ss/lsof); ищем от текущего пользователя, затем от sandbox."""
    try:
        port = int(port)
    except Exception:
        return ""
    if port <= 0 or os.name != "posix":
        return ""
    inodes = set()
    for fn in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(fn, "r", encoding="ascii", errors="ignore") as f:
                next(f, None)
                for line in f:
                    parts = line.split()
                    if len(parts) < 10 or parts[3] != "0A":
                        continue
                    try:
                        p = int(parts[1].split(":")[1], 16)
                    except Exception:
                        continue
                    if p == port:
                        inodes.add(parts[9])
        except Exception:
            continue
    if not inodes:
        return ""
    args = ["python3", "-c", _PORT_SCAN_CODE] + sorted(inodes)
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=6)
        out = (r.stdout or "").strip()
        if out:
            return out
    except Exception:
        pass
    try:
        r = subprocess.run(["sudo", "-n", "-H", "-u", SANDBOX_USER] + args, capture_output=True, text=True, timeout=8)
        out = (r.stdout or "").strip()
        if out:
            return out
    except Exception:
        pass
    return ""


def tool_shell(args: dict) -> str:
    """Выполнить shell-команду (обычный или фоновый режим) и вернуть вывод."""
    _act = str(args.get("action") or "").strip().lower()
    if _act in ("list", "status", "logs", "kill") or (args.get("id") and not args.get("command")):
        return _bg_shell_action(args)
    cmd = args.get("command", "").strip()
    if not cmd:
        return "ОШИБКА: пустая команда"

    # защита опасных команд
    try:
        import settings as _st
        approvals = bool(_st.load().get("approvals", True))
    except Exception:
        approvals = True
    if approvals:
        for _pat in DANGEROUS_CMD:
            if re.search(_pat, cmd, re.IGNORECASE):
                return ("ЗАБЛОКИРОВАНО (Approvals): команда выглядит опасной — "
                        "нужно подтверждение пользователя. Попроси подтвердить вручную "
                        "или отключи Approvals в Настройках → Общие.")

    if args.get("background"):
        return _bg_shell_start(cmd, bool(args.get("persistent")))

    timeout = min(int(args.get("timeout", 30)), 300)

    sandbox_user = ""
    if _isolate_shell_on():
        sandbox_user, why = _sandbox_check()
        if not sandbox_user:
            return ("ОШИБКА: включена настройка «Изоляция shell», но изолированный пользователь "
                    f"недоступен в этом окружении ({why}). Запусти агента в Docker-образе AI Agent Terminal "
                    "или отключи настройку в Настройках → Общие.")
    try:
        if sandbox_user:
            import pwd as _pwd
            _ent = _pwd.getpwnam(sandbox_user)
            _safe_env = {
                "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "HOME": _ent.pw_dir,
                "USER": sandbox_user,
                "LOGNAME": sandbox_user,
                "LANG": "C.UTF-8",
                "TERM": "xterm",
            }
            try:
                _git_pref = _sandbox_git_env_prefix(sandbox_user)
            except Exception:
                _git_pref = "export GIT_TERMINAL_PROMPT=0; "
            _rc, _out_s, _err_s, _tmo, _trunc = _popen_capture(
                ["sudo", "-n", "-H", "-u", sandbox_user, "sh", "-c",
                 "umask " + _workspace_umask() + "; " + _git_pref + cmd],
                False, timeout, cwd=str(WORKSPACE_DIR), env=_safe_env,
            )
        else:
            _cmd = (("umask " + _workspace_umask() + "; export GIT_TERMINAL_PROMPT=0; ") + cmd) if os.name == "posix" else cmd
            _rc, _out_s, _err_s, _tmo, _trunc = _popen_capture(
                _cmd, True, timeout, cwd=str(WORKSPACE_DIR),
            )
        if _tmo:
            return (f"ОШИБКА: команда превысила таймаут {timeout}s — если она может идти дольше, запусти её в фоне: "
                    "shell {\"command\": \"...\", \"background\": true} (и потом проверь логи/останови: \"action\": \"logs\" / \"kill\").")
        out = (_out_s or "").strip()
        err = (_err_s or "").strip()
        result = ""
        if out:
            result += out + "\n"
        if err:
            result += "STDERR: " + err + "\n"
        if _trunc:
            result += f"[вывод обрезан: лимит {SHELL_OUTPUT_CAP} симв. на поток]\n"
        if "Address already in use" in (out or "") or "Address already in use" in (err or ""):
            try:
                _pm = re.search(r"http\.server\s+(\d{2,5})", cmd) or re.search(r"(?:-p|--port)\s+(\d{2,5})", cmd)
                if _pm:
                    _prt = int(_pm.group(1))
                    _hold = _port_holder(_prt)
                    result += ("порт %d уже занят: %s\n" % (_prt, _hold)) if _hold else ("порт %d уже занят другим процессом\n" % _prt)
            except Exception:
                pass
        result += f"[код выхода: {_rc}]"
        return result.strip()
    except Exception as e:
        return f"ОШИБКА: {e}"


def _pdf_extract_text(path, max_pages=None):
    """Текст PDF через pypdf: (число страниц, [(номер, текст), ...]) или (None, ошибка)."""
    try:
        from pypdf import PdfReader
    except Exception:
        try:
            from PyPDF2 import PdfReader
        except Exception:
            return None, "pypdf не установлен"
    try:
        r = PdfReader(str(path))
        n = len(r.pages)
        lim = n if not max_pages else min(n, max_pages)
        pages = []
        for i in range(lim):
            try:
                t = r.pages[i].extract_text() or ""
            except Exception:
                t = ""
            pages.append((i + 1, t))
        return (n, pages), ""
    except Exception as e:
        return None, str(e)


def tool_read_file(args: dict) -> str:
    """Прочитать текстовый файл или PDF (текст извлекается pypdf, по страницам).
    Можно диапазон строк: offset (с 1) и lines (сколько строк); без них — первые limit символов (по умолчанию 4000).
    Кодировка определяется автоматически (utf-8 / utf-8-sig / cp1251)."""
    path, perr = _guard_path(args.get("path", ""), BASE_DIR)
    if perr:
        return perr
    try:
        if not path.is_file():
            return f"ОШИБКА: файл не найден: {path}"
        if path.suffix.lower() == ".pdf":
            res, perr2 = _pdf_extract_text(path)
            if res is None:
                return f"ОШИБКА: не удалось прочитать PDF: {perr2}"
            npages, pages = res
            text = "\n\n".join(
                "--- страница %d ---\n%s" % (num, (t or "").strip()) for num, t in pages
            ).strip()
            enc_note = f", PDF, страниц {npages}"
        else:
            text, enc = _read_text_auto(path)
            enc_note = (f", кодировка {enc}" if enc != "utf-8" else "")
        lines = text.splitlines()
        total = len(lines)
        # диапазон строк: offset (1-based) + lines (кол-во строк)
        has_range = ("offset" in args and args.get("offset") not in (None, "")) or ("lines" in args and args.get("lines") not in (None, ""))
        if has_range:
            try:
                off = int(args.get("offset") or 1)
            except Exception:
                off = 1
            if off < 1:
                off = 1
            try:
                n = int(args.get("lines") or 200)
            except Exception:
                n = 200
            if n < 1:
                n = 1
            chunk = lines[off - 1: off - 1 + n]
            end = off - 1 + len(chunk)
            note = f"[строки {off}–{end} из {total}{enc_note}]"
            if not total:
                return f"{note}\n(пустой файл)"
            if not chunk:
                return f"{note}\n(за пределами файла — всего строк: {total})"
            return note + "\n" + "\n".join(chunk)
        limit = int(args.get("limit", 4000))
        if len(text) > limit:
            return text[:limit] + f"\n... [обрезано, всего {len(text)} символов, строк {total}{enc_note}]"
        return text or "(пустой файл)"
    except FileNotFoundError:
        return f"ОШИБКА: файл не найден: {path}"
    except Exception as e:
        return f"ОШИБКА: {e}"


def tool_write_file(args: dict) -> str:
    """Записать текст в файл (создаёт каталоги автоматически). append=true — дописать в конец.
    При перезаписи существующего файла возвращает короткий дифф изменений."""
    path, perr = _guard_path(args.get("path", ""), BASE_DIR)
    if perr:
        return perr
    content = args.get("content", "")
    append = bool(args.get("append"))
    existed = path.is_file()
    old_text, enc = "", "utf-8"
    if existed:
        try:
            old_text, enc = _read_text_auto(path)
        except Exception:
            old_text, enc = "", "utf-8"
    ok, err = _write_text_shared(path, content, append=append, enc=enc)
    if not ok:
        return f"ОШИБКА: {err}"
    if not existed:
        return f"OK: записано {len(content)} символов в {path} (новый файл)"
    if append:
        return f"OK: дописано {len(content)} символов в {path} (итого {len(old_text) + len(content)})"
    if old_text == content:
        return f"OK: {path} без изменений (содержимое совпадает)"
    diff = list(difflib.unified_diff(old_text.splitlines(), content.splitlines(),
                                     fromfile="было", tofile="стало", lineterm="", n=1))
    if not diff:
        return f"OK: перезаписан {path} ({len(old_text)} → {len(content)} символов, изменений в строках нет)"
    shown = diff[:40]
    diff_txt = "\n".join(shown)
    if len(diff) > 40:
        diff_txt += f"\n... [дифф обрезан: всего {len(diff)} строк]"
    return f"OK: перезаписан {path} ({len(old_text)} → {len(content)} символов)\n{diff_txt}"


def tool_list_dir(args: dict) -> str:
    """Список файлов в каталоге."""
    path, perr = _guard_path(args.get("path", ".") or ".", BASE_DIR)
    if perr:
        return perr
    try:
        limit = max(1, int(args.get("limit") or 200))
    except Exception:
        limit = 200
    show_hidden = bool(args.get("hidden", False))
    try:
        entries = sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        if not show_hidden:
            entries = [e for e in entries if not e.name.startswith(".") and e.name not in SKIP_DIRS]
        if not entries:
            return "(каталог пуст)"
        lines = []
        for e in entries[:limit]:
            if e.is_dir():
                lines.append(f"  {e.name}/")
            else:
                size = e.stat().st_size
                lines.append(f"  {e.name}  ({size} байт)")
        if len(entries) > limit:
            lines.append(f"  …ещё объектов: {len(entries) - limit} (показано {limit} из {len(entries)}; "
                         "увеличьте limit или смотрите подпапки)")
        return "\n".join(lines)
    except FileNotFoundError:
        return f"ОШИБКА: каталог не найден: {path}"


def tool_search_text(args: dict) -> str:
    """Поиск текста в файле или в файлах каталога (рекурсивно)."""
    pattern = args.get("pattern", "")
    root, perr = _guard_path(args.get("path", ".") or ".", BASE_DIR)
    if perr:
        return perr
    if not pattern:
        return "ОШИБКА: пустой шаблон"
    try:
        rx = re.compile(pattern)
    except re.error as e:
        return f"ОШИБКА regex: {e}"
    if not root.exists():
        return f"ОШИБКА: путь не найден: {root}"
    try:
        limit = max(1, int(args.get("limit") or 40))
    except Exception:
        limit = 40
    # path может быть как каталогом, так и отдельным файлом
    if root.is_file():
        candidates = [root]
    else:
        candidates = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for fn in sorted(filenames):
                candidates.append(Path(dirpath) / fn)
    hits = []
    truncated = False
    try:
        for p in candidates:
            try:
                if not p.is_file() or p.stat().st_size > SEARCH_FILE_MAX:
                    continue
                with open(p, "rb") as f:
                    if b"\x00" in f.read(4096):
                        continue
                txt, _enc = _read_text_auto(p)
                for i, line in enumerate(txt.splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{p}:{i}: {line.strip()[:160]}")
                        if len(hits) >= limit:
                            truncated = True
                            break
            except Exception:
                continue
            if truncated:
                break
    except FileNotFoundError:
        return f"ОШИБКА: путь не найден: {root}"
    if not hits:
        return "Ничего не найдено"
    if truncated:
        hits.append(f"…показано {limit} совпадений (лимит; увеличьте limit)")
    return "\n".join(hits)


def tool_http_get(args: dict) -> str:
    """Выполнить HTTP GET-запрос, вернуть первые символы ответа."""
    url = args.get("url", "")
    if not url.startswith(("http://", "https://")):
        return "ОШИБКА: URL должен начинаться с http:// или https://"
    limit = int(args.get("limit", 2000))
    try:
        req = urllib.request.Request(url, headers=API_HEADERS)
        with urllib.request.urlopen(req, timeout=15) as resp:
            _cap = max(4096, min(limit * 4 + 64, 2_000_000))   # не тянем гигабайтный ответ целиком
            raw = resp.read(_cap)
            body = raw.decode("utf-8", errors="replace")
            more = len(body) > limit or len(raw) >= _cap
            return f"HTTP {resp.status}: {body[:limit]}" + ("..." if more else "")
    except urllib.error.HTTPError as e:
        return f"ОШИБКА HTTP {e.code}: {e.reason}"
    except Exception as e:
        return f"ОШИБКА: {e}"


def tool_remember(args: dict) -> str:
    """Сохранить факт в долговременную память (memory.json)."""
    text = args.get("text", "").strip()
    if not text:
        return "ОШИБКА: пустой текст для запоминания"
    mem = _load_memory()
    mem["facts"].append({
        "text": text,
        "time": datetime.now().isoformat(timespec="seconds"),
    })
    _save_memory(mem)
    return f"OK: запомнил — «{text}» (всего фактов: {len(mem['facts'])})"


def tool_recall(args: dict) -> str:
    """Вспомнить факты из памяти (с фильтром по слову)."""
    mem = _load_memory()
    facts = mem["facts"]
    if not facts:
        return "Память пуста"
    query = args.get("query", "").strip().lower()
    if query:
        facts = [f for f in facts if query in f["text"].lower()]
    if not facts:
        return "Ничего не найдено в памяти"
    return "\n".join(f"[{f['time']}] {f['text']}" for f in facts[-20:])


def tool_forget(args: dict) -> str:
    """Очистить память (полностью или по фильтру)."""
    mem = _load_memory()
    query = args.get("query", "").strip().lower()
    if not query:
        n = len(mem["facts"])
        mem["facts"] = []
        _save_memory(mem)
        return f"OK: память очищена (удалено {n} фактов)"
    before = len(mem["facts"])
    mem["facts"] = [f for f in mem["facts"] if query not in f["text"].lower()]
    removed = before - len(mem["facts"])
    _save_memory(mem)
    return f"OK: удалено {removed} фактов по фильтру «{query}»"


IMAGE_API_URL = (os.environ.get("IMAGE_API_URL") or "https://api.asi1.ai/v1/image/generate").strip()
GENERATED_DIR = BASE_DIR / "generated"


def _publish_generated(src: Path) -> str:
    """Копия сгенерированного файла в workspace/generated/ — её видит агент (shell и файловые инструменты
    в workspace) и может использовать в проектах (сайт, assets и т.п.). Возвращает путь от корня проекта."""
    try:
        dst_dir = WORKSPACE_DIR / "generated"
        dst_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(dst_dir, 0o2775)   # setgid + group write, как у остального workspace
        except Exception:
            pass
        dst = dst_dir / src.name
        shutil.copyfile(src, dst)
        try:
            os.chmod(dst, 0o664)
        except Exception:
            pass
        return "workspace/generated/" + src.name
    except Exception:
        return ""


def tool_generate_image(args: dict) -> str:
    """Сгенерировать изображение через ASI1 image API. Возвращает markdown с картинкой."""
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        return "ОШИБКА: пустой prompt"

    ratio = (args.get("aspect_ratio") or "1:1").strip().replace(" ", "")
    if ratio in ("16:9", "16x9", "169", "wide", "landscape"):
        sizes = ["1792x1024", "1536x864", "1280x720", "1024x576"]
    else:
        sizes = ["1024x1024"]

    try:
        import settings as _st
        _scfg = _st.load()
    except Exception:
        _scfg = {}
    api_url = (_scfg.get("image_api_url") or os.environ.get("IMAGE_API_URL") or IMAGE_API_URL).strip()
    img_model = (_scfg.get("image_model") or os.environ.get("IMAGE_MODEL") or "asi1").strip()

    api_key = (_scfg.get("image_api_key") or os.environ.get("IMAGE_API_KEY") or os.environ.get("LLM_API_KEY") or "").strip()
    if not api_key:
        # ключ ASI1 мог быть добавлен в Настройках → Провайдеры
        try:
            import providers as _pv
            for _p in _pv.list_providers():
                if "asi1.ai" in (_p.get("base_url") or ""):
                    _full = _pv.get_provider(_p["id"]) or {}
                    api_key = (_full.get("api_key") or "").strip()
                    if api_key:
                        break
        except Exception:
            pass
    if not api_key:
        return ("ОШИБКА: нет ключа для генерации изображений. Укажи ключ в "
                "Настройки → Общие → «Ключ изображений» (подойдёт ASI1 или любой совместимый сервис), "
                "либо добавь ASI1 в Провайдеры — тогда используется тот же ключ, что и для чата.")
    headers = {
        "Authorization": "Bearer " + api_key,
        "Content-Type": "application/json",
    }
    alt = re.sub(r"[^\w ,.\-]", "", prompt)[:60] or "image"
    errors = []

    for size in sizes:
        payload = json.dumps({
            "model": img_model,
            "prompt": prompt,
            "size": size,
        }).encode("utf-8")
        try:
            req = urllib.request.Request(api_url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=150) as resp:
                j = json.loads(read_capped(resp).decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            try:
                body = read_capped(e, 4096).decode("utf-8", errors="replace")[:150]
            except Exception:
                body = str(e.reason)
            errors.append(f"{size}: HTTP {e.code} {body}")
            continue
        except Exception as e:
            errors.append(f"{size}: {e}")
            continue

        # Достаём картинку: прямой URL или base64
        url = j.get("image_url") or j.get("url") or ""
        b64 = ""
        items = j.get("data") or j.get("images") or []
        if isinstance(items, dict):
            items = [items]
        if isinstance(items, list) and items:
            first = items[0] if isinstance(items[0], dict) else {}
            url = url or first.get("url") or first.get("image_url") or ""
            b64 = first.get("b64_json") or ""

        if url:
            return f"Изображение {ratio} (size={size}):\n\n![{alt}]({url})"

        if b64:
            try:
                raw = base64.b64decode(b64)
            except Exception as e:
                errors.append(f"{size}: base64 сломан ({e})")
                continue
            GENERATED_DIR.mkdir(exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = GENERATED_DIR / f"img_{ts}.png"
            path.write_bytes(raw)
            try:
                os.chmod(path, 0o644)
            except Exception:
                pass
            ws_rel = _publish_generated(path)
            # Абсолютный путь от корня сайта — браузер гарантированно загрузит /generated/...png
            out = f"Изображение {ratio} (size={size}):\n\n![{alt}](/generated/{path.name})"
            if ws_rel:
                out += f"\n\nФайл для проекта (копия в workspace): {ws_rel}"
            return out

        errors.append(f"{size}: нет картинки в ответе")

    fallback = BASE_DIR / "assets" / "ai-agent-16x9.png"
    reason = "; ".join(errors[-2:]) if errors else "неизвестная ошибка"
    if fallback.exists():
        return (
            "⚠ Провайдер изображений недоступен или исчерпан лимит.\n"
            f"Причина: {reason}\n\n"
            "Показываю фирменную картинку агента (fallback):\n\n"
            "![AI Agent Terminal](/assets/ai-agent-16x9.png)"
        )
    return "Не удалось сгенерировать. Попытки:\n" + "\n".join(errors)


def tool_datetime(args: dict) -> str:
    """Текущие дата и время."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S (%A)")


def tool_calculate(args: dict) -> str:
    """Безопасно вычислить арифметическое выражение."""
    if isinstance(args, str):
        args = {"expression": args}
    elif not isinstance(args, dict):
        args = {}
    expr = args.get("expression") or args.get("expr") or args.get("formula") or args.get("value") or ""
    expr = str(expr).strip()
    if not expr:
        return 'ОШИБКА: пустое выражение — передай args: {"expression": "2+2*2"}'
    if not re.fullmatch(r"[\d\s\+\-\*/\.\(\)%]+", expr):
        return "ОШИБКА: допустимы только числа и + - * / . ( ) %"
    try:
        result = eval(expr, {"__builtins__": {}}, {})
        return f"{expr} = {result}"
    except Exception as e:
        return f"ОШИБКА: {e}"


# ----------------------------------------------------------------------------
# Веб: поиск и чтение страниц
# ----------------------------------------------------------------------------

API_HEADERS = {
    "User-Agent": "AIAgentTerminal/1.0 (+https://github.com/Matros777/ai-agent-terminal)",
    "Accept": "application/json,text/plain,*/*",
}

WEB_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml,text/plain,*/*",
    "Accept-Language": "ru,en;q=0.8",
}


def _html_to_text(html: str) -> str:
    """Грубое, но надёжное превращение HTML в читаемый текст."""
    import html as _h
    h = re.sub(r"(?is)<(script|style|noscript|svg|template)[^>]*>.*?</\1>", " ", html)
    h = re.sub(r"(?is)<!--.*?-->", " ", h)
    h = re.sub(r"(?is)<br\s*/?>|</p>|</div>|</li>|</tr>|</h[1-6]>", "\n", h)
    h = re.sub(r"(?s)<[^>]+>", " ", h)
    h = _h.unescape(h)
    h = re.sub(r"[ \t\r\f\v]+", " ", h)
    h = re.sub(r"\n\s*\n+", "\n", h)
    return h.strip()


def tool_web_fetch(args: dict) -> str:
    """Загрузить страницу/файл по URL и вернуть читаемый текст (или исходник кода)."""
    url = (args.get("url") or "").strip()
    if not re.match(r"^https?://", url):
        return "ОШИБКА: URL должен начинаться с http:// или https://"

    try:
        limit = int(args.get("limit") or 8000)
    except Exception:
        limit = 8000
    limit = max(500, min(30000, limit))

    # github blob -> raw (чтобы видеть код, а не HTML-обёртку)
    m = re.match(r"https?://github\.com/([^/]+)/([^/]+)/blob/(.+)", url)
    if m:
        url = f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3)}"

    # MCP-эндпоинт: открывать бессмысленно (только POST JSON-RPC)
    if url.rstrip("/").endswith("/mcp"):
        return ("Это MCP-эндпоинт (JSON-RPC, только POST) — web_fetch его открыть не может.\n"
                "Для него есть нативные инструменты: btc_report, btc_price, btc_etf, "
                "btc_klines, btc_forecast. Вызывай их.")

    try:
        req = urllib.request.Request(url, headers=WEB_HEADERS)
        with urllib.request.urlopen(req, timeout=30) as resp:
            ctype = resp.headers.get("Content-Type", "") or ""
            charset = resp.headers.get_content_charset() or "utf-8"
            raw = resp.read(limit * 8)
    except urllib.error.HTTPError as e:
        return f"ОШИБКА HTTP {e.code} при загрузке {url}"
    except Exception as e:
        return f"ОШИБКА загрузки {url}: {e}"

    text = raw.decode(charset, errors="replace")
    is_plain = any(k in ctype for k in ("json", "text/plain", "javascript", "xml", "markdown"))
    body = text if is_plain else _html_to_text(text)

    body = body.strip()
    if not body:
        return f"Пустая страница: {url}"

    out = body[:limit]
    if len(body) > limit:
        out += f"\n\n[...обрезано: показано {limit} из {len(body)} символов]"
    return f"URL: {url}\nContent-Type: {ctype.split(';')[0]}\n\n{out}"


def _decode_bing(href: str) -> str:
    """Bing прячет ссылки в редирект ck/a?u=a1<base64>."""
    m = re.search(r"[?&]u=a1([^&]+)", href)
    if not m:
        return href
    s = m.group(1)
    s += "=" * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s).decode("utf-8", errors="replace")
    except Exception:
        return href


def tool_web_search(args: dict) -> str:
    """Поиск в интернете (Bing) — заголовки, ссылки, сниппеты."""
    query = (args.get("query") or "").strip()
    if not query:
        return "ОШИБКА: пустой query"
    try:
        limit = int(args.get("limit") or 5)
    except Exception:
        limit = 5
    limit = max(1, min(10, limit))

    url = "https://www.bing.com/search?q=" + urllib.parse.quote(query) + "&setlang=en"
    try:
        req = urllib.request.Request(url, headers=WEB_HEADERS)
        with urllib.request.urlopen(req, timeout=30) as resp:
            page = read_capped(resp).decode("utf-8", errors="replace")
    except Exception as e:
        return f"ОШИБКА поиска: {e}"

    blocks = re.findall(r'(?is)<li class="b_algo".*?</li>', page)
    items = []
    for b in blocks:
        am = re.search(r'(?is)<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', b)
        if not am:
            continue
        title = _html_to_text(am.group(2))
        href = _decode_bing(am.group(1).replace("&amp;", "&"))
        pm = re.search(r'(?is)<p[^>]*>(.*?)</p>', b)
        snippet = _html_to_text(pm.group(1)) if pm else ""
        if not title or not href.startswith("http"):
            continue
        items.append(f"{len(items)+1}. {title}\n   {href}\n   {snippet}".rstrip())
        if len(items) >= limit:
            break

    if not items:
        return (f"Поиск не дал результатов.\n"
                f"Можно открыть вручную: https://www.bing.com/search?q={urllib.parse.quote(query)}")
    return f"Поиск (Bing): {query}\n\n" + "\n\n".join(items)


# ----------------------------------------------------------------------------
# BTC Observer (REST API)
# ----------------------------------------------------------------------------

BTC_API = (os.environ.get("BTC_API_BASE") or "https://btc-observer.ivanbenks7-e96.workers.dev").strip().rstrip("/")


def _btc_get(path: str) -> Any:
    req = urllib.request.Request(BTC_API + path, headers=WEB_HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(read_capped(resp).decode("utf-8", errors="replace"))


def _num(v, digits=2):
    try:
        return round(float(v), digits)
    except Exception:
        return v


def tool_btc_price(args: dict) -> str:
    """Текущая цена BTC и суточная динамика (Binance через BTC Observer)."""
    d = _btc_get("/api/ticker")
    lines = [
        f"BTC/USDT: {_num(d.get('lastPrice'))}",
        f"изменение: {_num(d.get('priceChange'))} ({_num(d.get('priceChangePercent'))}%)",
        f"24ч: high {_num(d.get('highPrice'))} / low {_num(d.get('lowPrice'))}",
        f"объём: {_num(d.get('volume'), 2)} BTC",
    ]
    return "\n".join(lines)


def tool_btc_klines(args: dict) -> str:
    """Свечи BTC: interval (1m,5m,15m,1h,4h,1d), limit (до 500)."""
    interval = (args.get("interval") or "1h").strip()
    try:
        limit = int(args.get("limit") or 24)
    except Exception:
        limit = 24
    limit = max(1, min(500, limit))
    d = _btc_get(f"/api/klines?interval={urllib.parse.quote(interval)}&limit={limit}")

    rows = d if isinstance(d, list) else (d.get("klines") or d.get("data") or d.get("candles") or [])
    if not rows:
        return f"Свечей нет. Ответ: {str(d)[:300]}"

    def fmt_ts(ts):
        try:
            ts = int(ts)
            if ts > 10**12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")
        except Exception:
            return str(ts)

    out = [f"BTC {interval} × {len(rows)}:"]
    for r in rows[-min(len(rows), 40):]:
        if isinstance(r, dict):
            t = r.get("t") or r.get("time") or r.get("openTime")
            o, h, l, c = r.get("o"), r.get("h"), r.get("l"), r.get("c")
            if o is None:
                o, h, l, c = r.get("open"), r.get("high"), r.get("low"), r.get("close")
        elif isinstance(r, (list, tuple)) and len(r) >= 5:
            t, o, h, l, c = r[0], r[1], r[2], r[3], r[4]
        else:
            continue
        out.append(f"{fmt_ts(t)}: O {_num(o)} H {_num(h)} L {_num(l)} C {_num(c)}")
    return "\n".join(out)


def tool_btc_etf(args: dict) -> str:
    """Потоки средств в BTC-ETF (спот): последние дни, итог за окно, оценка."""
    d = _btc_get("/api/etf")
    if not isinstance(d, dict):
        return str(d)[:1500]

    def dt(ts):
        try:
            return datetime.fromtimestamp(int(ts) / 1000).strftime("%d.%m %H:%M")
        except Exception:
            return ""

    window = d.get("window") or {}
    daily = d.get("daily") or []
    summ = d.get("summary") or {}

    lines = ["=== BTC ETF (спот, потоки в $M) ==="]
    if window:
        lines.append(f"Окно: {window.get('start', '?')} — {window.get('end', '?')} "
                     f"({window.get('days', '?')} торговых дней)")
    if summ:
        lines.append(
            f"Итог за окно: чисто {_num(summ.get('net'), 1)}M · "
            f"притоки {_num(summ.get('inflows'), 1)}M · оттоки {_num(summ.get('outflows'), 1)}M · "
            f"среднее {_num(summ.get('avgDaily'), 1)}M/день"
        )
        lines.append(f"Дни: зелёных {summ.get('greenDays', '?')}, красных {summ.get('redDays', '?')} · "
                     f"IBIT {_num(summ.get('ibitNet'), 1)}M, FBTC {_num(summ.get('fbtcNet'), 1)}M")
    if d.get("score") is not None:
        lines.append(f"Оценка потока: {_num(d.get('score'), 1)} · {d.get('label', '')}")

    if isinstance(daily, list) and daily:
        lines.append("По дням (последние 7):")
        for row in daily[-7:]:
            if not isinstance(row, dict):
                continue
            lines.append(f"  {row.get('date', '?')}: {_num(row.get('total'), 1)}M "
                         f"(IBIT {_num(row.get('ibit'), 1)}, FBTC {_num(row.get('fbtc'), 1)}) — {row.get('verdict', '')}")
        last = daily[-1]
        lines.append(f"Свежесть: последний день данных — {last.get('date')}; "
                     f"обновлено {dt(d.get('updatedAt'))}; источник {d.get('source', '?')}")
    else:
        lines.append("Дневных данных нет.")

    if d.get("disclaimer"):
        lines.append(f"({d['disclaimer']})")
    return "\n".join(lines)


def tool_btc_report(args: dict) -> str:
    """Полный отчёт: цена, индикаторы, 21 сигнал, композит, прогноз, уровни, ETF, longTerm."""
    d = _btc_get("/api/market")
    if not isinstance(d, dict):
        return str(d)[:2000]

    price = d.get("price")
    ticker = d.get("ticker") or {}
    ind = d.get("indicators") or {}
    sig = d.get("signals") or []
    comp = d.get("composite") or {}
    pred = d.get("prediction") or {}
    levels = d.get("levels") or {}
    lt = d.get("longTerm") or {}

    def label(sig_item):
        return str((sig_item or {}).get("signal") or (sig_item or {}).get("label") or "").lower()

    sig_list = sig if isinstance(sig, list) else list(sig.values())
    bulls = sum(1 for s in sig_list if label(s) in ("buy", "long", "bullish"))
    bears = sum(1 for s in sig_list if label(s) in ("sell", "short", "bearish"))

    lines = ["=== BTC REPORT (btc-observer) ==="]
    lines.append(f"Цена: {_num(price)}  · 24ч: {_num(ticker.get('change24h'))}% "
                 f"(high {_num(ticker.get('high24h'))} / low {_num(ticker.get('low24h'))})")
    if comp:
        lines.append(f"Композит: {_num(comp.get('score'))} · {comp.get('label', '')} "
                     f"(уверенность {_num(comp.get('confidence'))})")
    if sig_list:
        lines.append(f"Сигналы: {len(sig_list)} → бычьих {bulls}, медвежьих {bears}")
    ind_parts = [f"{k}={_num(ind.get(k))}" for k in
                 ("rsi14", "ema20", "ema50", "ema200", "macd", "macd_signal") if ind.get(k) is not None]
    if ind_parts:
        lines.append("Индикаторы: " + ", ".join(ind_parts))
    if pred:
        lines.append(f"Прогноз ({pred.get('horizon', '?')}): медиана {_num(pred.get('median'))}, "
                     f"p10 {_num(pred.get('p10'))}, p90 {_num(pred.get('p90'))}, "
                     f"вероятность роста {_num(pred.get('probUp'), 3)}")
    if levels:
        lines.append(f"Поддержка: {json.dumps(levels.get('support'), ensure_ascii=False)[:160]}")
        lines.append(f"Сопротивление: {json.dumps(levels.get('resistance'), ensure_ascii=False)[:160]}")
    if lt:
        lines.append(f"Long-term: {_num(lt.get('score'))} · {lt.get('label', '')} "
                     f"(уверенность {_num(lt.get('confidence'))})")
    return "\n".join(lines)


def tool_btc_forecast(args: dict) -> str:
    """Прогноз (prediction), долгосрочная картина (longTerm) и уровни."""
    d = _btc_get("/api/market")
    if not isinstance(d, dict):
        return str(d)[:1500]
    parts = []
    if d.get("prediction"):
        parts.append("prediction: " + json.dumps(d["prediction"], ensure_ascii=False)[:600])
    if d.get("longTerm"):
        parts.append("longTerm: " + json.dumps(d["longTerm"], ensure_ascii=False)[:700])
    if d.get("levels"):
        parts.append("levels: " + json.dumps(d["levels"], ensure_ascii=False)[:700])
    if d.get("composite"):
        parts.append("composite: " + json.dumps(d["composite"], ensure_ascii=False)[:200])
    return "\n\n".join(parts) or json.dumps(d, ensure_ascii=False)[:1500]


def _parse_rss(xml: str, source: str = ""):
    """Разобрать RSS/Atom в список новостей."""
    import email.utils
    items = []
    for block in re.findall(r"(?is)<item>(.*?)</item>", xml):
        tm = re.search(r"(?is)<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", block)
        lm = re.search(r"(?is)<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", block)
        dm = re.search(r"(?is)<pubDate>(.*?)</pubDate>", block)
        title = _html_to_text(tm.group(1)) if tm else ""
        link = (lm.group(1) or "").strip() if lm else ""
        when = 0
        if dm:
            try:
                when = email.utils.parsedate_to_datetime(dm.group(1).strip()).timestamp()
            except Exception:
                when = 0
        if title:
            items.append({"title": title, "link": link, "ts": when, "source": source})
    return items


def _fmt_age(ts: float) -> str:
    if not ts:
        return ""
    import time as _t
    delta = max(0, int(_t.time() - ts))
    if delta < 3600:
        return f"{delta // 60} мин назад"
    if delta < 86400:
        return f"{delta // 3600} ч назад"
    return f"{delta // 86400} дн назад"


def tool_crypto_news(args: dict) -> str:
    """Свежие новости крипты из RSS (Cointelegraph, Decrypt, Bitcoin.com)."""
    try:
        hours = int(args.get("hours") or 24)
    except Exception:
        hours = 24
    try:
        limit = int(args.get("limit") or 10)
    except Exception:
        limit = 10
    hours = max(1, min(168, hours))
    limit = max(1, min(30, limit))

    feeds = [
        ("https://cointelegraph.com/rss", "Cointelegraph"),
        ("https://decrypt.co/feed", "Decrypt"),
        ("https://news.bitcoin.com/feed/", "Bitcoin.com"),
    ]
    cutoff = __import__("time").time() - hours * 3600
    items = []
    for url, name in feeds:
        try:
            req = urllib.request.Request(url, headers=WEB_HEADERS)
            with urllib.request.urlopen(req, timeout=25) as resp:
                xml = read_capped(resp).decode("utf-8", errors="replace")
            items.extend(_parse_rss(xml, name))
        except Exception:
            continue

    fresh = [i for i in items if not i["ts"] or i["ts"] >= cutoff]
    fresh.sort(key=lambda x: x["ts"], reverse=True)
    fresh = fresh[:limit]
    if not fresh:
        return f"Свежих новостей за {hours} ч не нашлось (фиды могли не ответить)."

    lines = [f"Криптоновости за {hours} ч (RSS):"]
    for i, it in enumerate(fresh, 1):
        age = _fmt_age(it["ts"])
        lines.append(f"{i}. [{it['source']}{' · ' + age if age else ''}] {it['title']}\n   {it['link']}")
    return "\n".join(lines)


def tool_news_search(args: dict) -> str:
    """Поиск новостей по запросу (Google News RSS) с фильтром по свежести."""
    query = (args.get("query") or "").strip()
    if not query:
        return "ОШИБКА: пустой query"
    try:
        hours = int(args.get("hours") or 24)
    except Exception:
        hours = 24
    try:
        limit = int(args.get("limit") or 10)
    except Exception:
        limit = 10
    hours = max(1, min(336, hours))
    limit = max(1, min(20, limit))

    import time as _t
    q = urllib.parse.quote(query)
    sources = [
        f"https://news.google.com/rss/search?q={q}&hl=ru&gl=RU&ceid=RU:ru",
        f"https://www.bing.com/news/search?q={q}&format=RSS",
    ]
    cutoff = _t.time() - hours * 3600
    items = []
    for url in sources:
        try:
            req = urllib.request.Request(url, headers=WEB_HEADERS)
            with urllib.request.urlopen(req, timeout=25) as resp:
                xml = read_capped(resp).decode("utf-8", errors="replace")
            items.extend(_parse_rss(xml, "news"))
        except Exception:
            continue
        if len(items) >= limit:
            break

    fresh = [i for i in items if not i["ts"] or i["ts"] >= cutoff]
    fresh.sort(key=lambda x: x["ts"], reverse=True)
    fresh = fresh[:limit]
    if not fresh:
        return f"Новостей по «{query}» за {hours} ч не найдено."

    lines = [f"Новости: {query} (за {hours} ч):"]
    for i, it in enumerate(fresh, 1):
        age = _fmt_age(it["ts"])
        lines.append(f"{i}. {it['title']}{' · ' + age if age else ''}\n   {it['link']}")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# История чатов (база)
# ----------------------------------------------------------------------------

import chats as chat_store


def _fmt_ts(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%d.%m %H:%M")
    except Exception:
        return ""


def tool_chat_history(args: dict) -> str:
    """Поиск по сохранённым чатам. Без query — последние сообщения (что делали раньше).

    Дополнительно:
      summaries=true — список блоков-саммари (сжатая история);
      chat_id="..." — саммари и сжатые сообщения этого чата (полные тексты);
      query — поиск по сообщениям и по блокам-саммари.
    """
    query = (args.get("query") or "").strip()
    chat_id = (args.get("chat_id") or "").strip()
    want_summaries = bool(args.get("summaries"))
    try:
        limit = int(args.get("limit") or 5)
    except Exception:
        limit = 5
    limit = max(1, min(30, limit))

    if chat_id:
        lines = []
        sm = chat_store.get_summary(chat_id)
        if sm and (sm.get("text") or "").strip():
            lines.append("Саммари чата (сообщения до #%s, %s):\n%s" % (
                sm.get("up_to_msg_id"), _fmt_ts(sm.get("created_at")), sm.get("text")))
        else:
            lines.append("У этого чата нет блока-саммари (сжатой истории).")
        comp = chat_store.compacted_messages(chat_id, limit=limit)
        if comp:
            lines.append("Сжатые сообщения чата (последние %d, полный текст):" % len(comp))
            for m in comp:
                who = "Я" if m.get("role") == "assistant" else "БОСС"
                txt = (m.get("content") or "").strip()
                if len(txt) > 2000:
                    txt = txt[:2000] + " …[обрезано]"
                lines.append("[#%s %s] %s:\n%s" % (m.get("id"), _fmt_ts(m.get("ts")), who, txt))
        else:
            lines.append("Сжатых сообщений в этом чате нет.")
        return "\n".join(lines)

    if want_summaries:
        rows = chat_store.list_summaries(limit=limit)
        if not rows:
            return "Блоков-саммари (сжатой истории) пока нет."
        lines = ["Блоки-саммари (сжатая история, новые сверху) — %d:" % len(rows)]
        for r in rows:
            txt = (r.get("text") or "").strip()
            if len(txt) > 1500:
                txt = txt[:1500] + " …[обрезано]"
            lines.append("[%s] «%s» (chat_id=%s, до #%s, %s)\n%s" % (
                _fmt_ts(r.get("created_at")), r.get("title") or "чат", r.get("chat_id"),
                r.get("up_to_msg_id"), r.get("model") or "-", txt))
        return "\n".join(lines)

    if query:
        rows = chat_store.search(query, limit)
        sms = chat_store.search_summaries(query, limit)
        if not rows and not sms:
            return f"По запросу «{query}» в истории чатов ничего не найдено."
        lines = [f"История чатов — найдено {len(rows)} сообщений и {len(sms)} саммари по «{query}»:"]
        for r in sms:
            txt = (r.get("text") or "").strip()
            if len(txt) > 600:
                txt = txt[:600] + " …"
            lines.append(f"[{_fmt_ts(r.get('created_at'))}] САММАРИ · «{r.get('title') or 'чат'}» "
                         f"(chat_id={r.get('chat_id')}, до #{r.get('up_to_msg_id')})\n   {txt}")
        for r in rows:
            who = "Я" if r.get("role") == "assistant" else "БОСС"
            title = r.get("title") or "чат"
            lines.append(f"[{_fmt_ts(r.get('ts'))}] {who} · «{title}»\n   {r.get('snippet', '')}")
        return "\n".join(lines)

    rows = chat_store.recent(limit)
    if not rows:
        return "История чатов пуста."
    lines = [f"Последние {len(rows)} сообщений из истории:"]
    for r in rows:
        who = "Я" if r.get("role") == "assistant" else "БОСС"
        title = r.get("title") or "чат"
        lines.append(f"[{_fmt_ts(r.get('ts'))}] {who} · «{title}»\n   {r.get('snippet', '')}")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# Семантическое ядро (Google/Yandex suggest) + Exa
# ----------------------------------------------------------------------------

def _suggest_google(q: str, lang: str = "ru", limit: int = 10) -> list:
    url = ("https://suggestqueries.google.com/complete/search?client=firefox"
           f"&hl={lang}&q=" + urllib.parse.quote(q))
    try:
        req = urllib.request.Request(url, headers=WEB_HEADERS)
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(read_capped(r).decode("utf-8", errors="replace"))
        return [s for s in (data[1] if len(data) > 1 else [])][:limit]
    except Exception:
        return []


def _suggest_yandex(q: str, limit: int = 10) -> list:
    url = "https://suggest.yandex.ru/suggest-ff.cgi?part=" + urllib.parse.quote(q)
    try:
        req = urllib.request.Request(url, headers=WEB_HEADERS)
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(read_capped(r).decode("utf-8", errors="replace"))
        return [s for s in (data[1] if len(data) > 1 else [])][:limit]
    except Exception:
        return []


def tool_semantic_core(args: dict) -> str:
    """
    Собрать семантическое ядро по теме/проекту: реальные поисковые запросы
    из подсказок Google и Яндекс (без ключей и без нагрузки на локальную модель).
    """
    seed = (args.get("seed") or "").strip()
    if not seed:
        return "ОШИБКА: нужен seed — тема или название проекта"
    lang = (args.get("lang") or "ru").strip().lower()
    try:
        limit = int(args.get("limit") or 40)
    except Exception:
        limit = 40
    limit = max(5, min(120, limit))

    mods = args.get("modifiers")
    if not isinstance(mods, list) or not mods:
        mods = ["", "как", "что такое", "купить", "цена", "лучший", "обзор", "скачать",
                "для", "отзывы", "альтернатива", "vs", "бесплатно", "онлайн"]

    seed_words = [w for w in re.findall(r"[\w\-]{3,}", seed.lower())]
    found = {}

    def coverage(text: str) -> float:
        if not seed_words:
            return 1.0
        hits = sum(1 for w in seed_words if w in text)
        return hits / len(seed_words)

    def add(items, group):
        for s in items:
            key = (s or "").strip().lower()
            if not key or key in found:
                continue
            # требуем, чтобы запрос реально содержал слова темы (не меньше 60%)
            if coverage(key) < 0.6:
                continue
            found[key] = group

    for m in mods[:14]:
        variants = [seed] if not m else [f"{m} {seed}", f"{seed} {m}"]
        for q in variants:
            add(_suggest_google(q, lang, 10), m or "seed")
            add(_suggest_yandex(q, 10), m or "seed")

    if not found:
        return f"Подсказки пусты для «{seed}». Проверь формулировку."

    items = list(found.items())[:limit]
    lines = [f"Семантическое ядро по «{seed}» — {len(items)} запросов:"]
    groups = {}
    for q, g in items:
        groups.setdefault(g, []).append(q)
    for g, qs in groups.items():
        title = "базовые" if g == "seed" else f"с «{g}»"
        lines.append(f"\n[{title}]")
        for q in qs:
            lines.append("  • " + q)
    return "\n".join(lines)


def tool_exa_search(args: dict) -> str:
    """
    Семантический поиск Exa по канону build-with-exa:
    запрос = query + type:"auto" + contents.highlights, плюс objective
    (обязателен, когда поиск — шаг задачи или инструмент агента).
    """
    key = (os.environ.get("EXA_API_KEY") or "").strip()
    if not key:
        try:
            import settings as _st
            key = (_st.load().get("exa_api_key") or "").strip()
        except Exception:
            key = ""
    if not key:
        return ("Exa не настроен: нет EXA_API_KEY. Добавь строку EXA_API_KEY=... в .env "
                "рядом с agent.py и перезапусти сервер.")
    query = (args.get("query") or "").strip()
    if not query:
        return "ОШИБКА: пустой query"
    objective = (args.get("objective") or "").strip()

    body = {"query": query, "type": "auto", "contents": {"highlights": True}}
    if objective:
        body["objective"] = objective

    req = urllib.request.Request(
        "https://api.exa.ai/search",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-api-key": key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            data = json.loads(read_capped(r).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        return f"Exa HTTP {e.code}: {read_capped(e, 4096).decode('utf-8', errors='replace')[:200]}"
    except Exception as e:
        return f"Exa ошибка: {e}"

    rows = data.get("results") or []
    if not rows:
        return f"Exa: по «{query}» ничего не найдено."

    lines = [f"Exa · поиск: {query}"]
    for i, r in enumerate(rows, 1):
        title = r.get("title") or "(без названия)"
        url = r.get("url") or ""
        pub = (r.get("publishedDate") or "")[:10]
        head = f"{i}. {title}" + (f" ({pub})" if pub else "")
        hl = r.get("highlights") or []
        if isinstance(hl, str):
            hl = [hl]
        snippet = " ".join(x.strip() for x in hl if isinstance(x, str))[:400]
        lines.append(f"{head}\n   {url}")
        if snippet:
            lines.append(f"   {snippet}")
    return "\n".join(lines)


def tool_svg_create(args: dict) -> str:
    """
    Сохранить SVG-изображение (код), сделать PNG-превью и показать в чате.
    Используется, когда просят иконку/логотип/вектор и модель пишет SVG-код.
    """
    code = (args.get("code") or args.get("svg") or args.get("content") or args.get("source") or "").strip()
    name = (args.get("name") or args.get("title") or "image").strip()
    given_prompt = (args.get("prompt") or args.get("description") or args.get("query")
                    or args.get("text") or "").strip()
    if not code:
        if given_prompt:
            return (
                "ОШИБКА: svg_create принимает ТОЛЬКО готовый SVG-код, а не описание. "
                f"Ты передал описание: «{given_prompt[:140]}». "
                "Сейчас напиши SVG-код сам (полный, от <svg до </svg>) и вызови "
                'svg_create {"code": "<svg ...>...</svg>", "name": "имя"}. '
                "generate_image для SVG, иконок, логотипов и векторов НЕ использовать."
            )
        return "ОШИБКА: нужен SVG-код в поле code"
    low = code.lower()
    if "<svg" not in low or "</svg>" not in low:
        return ("ОШИБКА: в поле code нет SVG-разметки. Нужен полный код: <svg ...>...</svg>. "
                "Напиши его сам, описание вместо кода не принимается.")

    GENERATED_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = re.sub(r"[^\w\-]", "_", name)[:40] or "svg"
    svg_path = GENERATED_DIR / f"{safe}_{ts}.svg"
    svg_path.write_text(code, encoding="utf-8")
    try:
        os.chmod(svg_path, 0o644)
    except Exception:
        pass

    png_path = svg_path.with_suffix(".png")
    converted = False
    # rsvg-convert рисует градиенты, тени и фильтры корректно (convert — нет)
    try:
        subprocess.run(
            ["rsvg-convert", "-w", "1024", "-h", "1024", "-o", str(png_path), str(svg_path)],
            check=True, timeout=90, capture_output=True,
        )
        converted = png_path.exists() and png_path.stat().st_size > 0
    except Exception:
        converted = False
    if not converted:
        try:
            subprocess.run(
                ["convert", str(svg_path), "-background", "none", str(png_path)],
                check=True, timeout=90, capture_output=True,
            )
            converted = png_path.exists() and png_path.stat().st_size > 0
        except Exception:
            converted = False

    alt = re.sub(r"[^\w ,.\-]", "", name)[:60] or "image"
    if converted:
        try:
            os.chmod(png_path, 0o644)
        except Exception:
            pass
    ws_files = [_publish_generated(svg_path)]
    if converted:
        ws_files.append(_publish_generated(png_path))
    ws_files = [x for x in ws_files if x]
    ws_line = ("\n\nФайлы для проекта (копии в workspace): " + ", ".join(ws_files)) if ws_files else ""
    if converted:
        return (
            "SVG сохранён в галерею.\n\n"
            f"![{alt}](/generated/{png_path.name})\n\n"
            f"Исходник: /generated/{svg_path.name}\n"
            f"Превью: /generated/{png_path.name}" + ws_line
        )
    return (
        "SVG сохранён (превью не удалось).\n\n"
        f"![{alt}](/generated/{svg_path.name})\n\n"
        f"Исходник: /generated/{svg_path.name}" + ws_line
    )


def tool_art_search(args: dict) -> str:
    """
    Поиск работ художника в Met Museum одним вызовом:
    search (artistOrCulture) + проверка карточек по artistDisplayName.
    """
    query = (args.get("query") or args.get("artist") or "").strip()
    artist = (args.get("artist") or query).strip()
    if not query:
        return "ОШИБКА: нужен query (имя художника или тема)"
    try:
        limit = int(args.get("limit") or 5)
    except Exception:
        limit = 5
    limit = max(1, min(12, limit))

    base = "https://collectionapi.metmuseum.org/public/collection/v1.1"
    obj_base = "https://collectionapi.metmuseum.org/public/collection/v1"

    def get_json(url):
        req = urllib.request.Request(url, headers=API_HEADERS)
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(read_capped(resp).decode("utf-8", "replace"))

    def search_ids(extra: str, pages: int = 2):
        ids = []
        for page in range(pages):
            url = (f"{base}/search?q={urllib.parse.quote(query)}&hasImages=true"
                   f"&offset={page * 40}&limit=40{extra}")
            try:
                data = get_json(url)
            except Exception as e:
                if page == 0:
                    raise
                break
            chunk = data.get("objectIDs") or []
            ids.extend(chunk)
            if len(chunk) < 40:
                break
        return ids

    try:
        ids = search_ids("&artistOrCulture=true") if artist else []
        if not ids:
            ids = search_ids("")
    except Exception as e:
        return f"ОШИБКА поиска Met: {e}"

    if not ids:
        return f"Met: по «{query}» ничего не найдено"

    found, others = [], []
    alow = artist.lower()
    for oid in ids[:80]:
        if len(found) >= limit:
            break
        try:
            obj = get_json(f"{obj_base}/objects/{oid}")
        except Exception:
            continue
        name = (obj.get("artistDisplayName") or "").strip()
        item = {
            "title": (obj.get("title") or "").strip(),
            "date": (obj.get("objectDate") or "").strip(),
            "artist": name,
            "image": obj.get("primaryImageSmall") or obj.get("primaryImage") or "",
            "link": obj.get("objectURL") or "",
        }
        if alow and alow in name.lower():
            found.append(item)
        elif len(others) < 5:
            others.append(item)

    if not found:
        lines = [f"Met: работ, где artistDisplayName содержит «{artist}», не нашлось.",
                 "Ближайшие результаты поиска (другие авторы):"]
        for it in others:
            lines.append(f"- {it['title']} ({it['date']}) — {it['artist'] or 'автор не указан'}")
        return "\n".join(lines)

    lines = [f"Met Museum · {artist}: найдено {len(found)} работ"]
    for i, it in enumerate(found, 1):
        lines.append(f"{i}. {it['title']} — {it['date'] or 'дата не указана'}")
        if it["image"]:
            lines.append(f"   ![]({it['image']})")
        if it["link"]:
            lines.append(f"   {it['link']}")
    return "\n".join(lines)


TUNNEL_STATE = BASE_DIR / "data" / "tunnel.json"
TUNNEL_LOG = BASE_DIR / "data" / "tunnel.log"
TUNNEL_HOSTS = {
    "localhost.run": "nokey@localhost.run",
    "serveo.net": "serveo.net",
}
TUNNEL_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TUNNEL_URL_RE = re.compile(
    r"https://([a-z0-9]+(?:-[a-z0-9]+)*\.(?:lhr\.life|serveo\.net|serveousercontent\.com))", re.I)
TUNNEL_BAD_HOSTS = ("admin.", "console.", "www.", "api.", "docs.", "blog.")


def _tunnel_state() -> dict:
    try:
        return json.loads(TUNNEL_STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _tunnel_save(state: dict):
    TUNNEL_STATE.parent.mkdir(exist_ok=True)
    TUNNEL_STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def tool_ssh_tunnel(args: dict) -> str:
    """
    Публичный SSH-туннель к локальному порту: start / status / stop.
    Если основной провайдер занят — пробует второй автоматически.
    """
    action = (args.get("action") or "status").strip().lower()
    provider = (args.get("provider") or "localhost.run").strip()
    try:
        port = int(args.get("port") or 8020)
    except Exception:
        port = 8020
    if not (1 <= port <= 65535):
        return "ОШИБКА: неверный порт"
    if provider not in TUNNEL_HOSTS:
        return f"ОШИБКА: провайдер {provider} не поддерживается (есть: {', '.join(TUNNEL_HOSTS)})"

    state = _tunnel_state()
    running = bool(_pid_alive(int(state.get("pid") or 0)) and state.get("url"))

    if action == "status":
        if not running:
            return "Туннель не запущен. Действие start поднимет его."
        return (f"Туннель работает: {state.get('url')} → 127.0.0.1:{state.get('port')}\n"
                f"провайдер: {state.get('provider')}, pid: {state.get('pid')}, "
                f"запущен: {state.get('started')}")

    if action == "stop":
        if not running:
            return "Туннель и не был запущен."
        try:
            os.killpg(os.getpgid(int(state["pid"])), 15)
        except Exception:
            try:
                os.kill(int(state["pid"]), 15)
            except Exception:
                pass
        _tunnel_save({})
        return "Туннель остановлен."

    if action != "start":
        return "ОШИБКА: action должен быть start, status или stop"

    if running:
        return f"Туннель уже работает: {state.get('url')}"

    if not shutil.which("ssh"):
        return ("ОШИБКА: ssh не установлен в этом окружении — туннель невозможен. "
                "В Docker-образе он есть по умолчанию (openssh-client).")

    order = [provider] + [p for p in TUNNEL_HOSTS if p != provider]
    errors = []
    TUNNEL_STATE.parent.mkdir(exist_ok=True)

    for prov in order[:2]:
        host = TUNNEL_HOSTS[prov]
        log = open(TUNNEL_LOG, "w", encoding="utf-8")
        cmd = [
            "ssh", "-o", "StrictHostKeyChecking=no", "-o", "ServerAliveInterval=20",
            "-o", "ServerAliveCountMax=3", "-o", "ExitOnForwardFailure=yes", "-T",
            "-R", f"80:127.0.0.1:{port}", host,
        ]
        try:
            proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        except Exception as e:
            errors.append(f"{prov}: {e}")
            continue

        url = ""
        for _ in range(35):
            time.sleep(1)
            try:
                text = TUNNEL_ANSI_RE.sub("", TUNNEL_LOG.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                text = ""
            for m in TUNNEL_URL_RE.finditer(text):
                host = m.group(1).lower()
                if any(host.startswith(bad) for bad in TUNNEL_BAD_HOSTS):
                    continue
                url = "https://" + host
                break
            if url:
                break
            if proc.poll() is not None:
                break

        if url:
            _tunnel_save({
                "pid": proc.pid, "url": url, "port": port, "provider": prov,
                "started": datetime.now().strftime("%d.%m %H:%M"),
            })
            return (f"Туннель поднят: {url} → 127.0.0.1:{port} (провайдер: {prov})\n"
                    "Проверь ссылку в браузере. Остановить: action=stop.")

        try:
            if proc.poll() is None:
                os.killpg(os.getpgid(proc.pid), 15)
        except Exception:
            pass
        try:
            tail = TUNNEL_ANSI_RE.sub("", TUNNEL_LOG.read_text(encoding="utf-8", errors="replace")).strip()[-200:]
        except Exception:
            tail = ""
        errors.append(f"{prov}: {tail or 'нет ответа'}")

    return "ОШИБКА: туннель не поднялся.\n" + "\n".join(errors)


def _resolve_path(path: str) -> Path:
    p = Path(path)
    if not p.is_absolute():
        p = WORKSPACE_DIR / p
    return p


def tool_edit_file(args: dict) -> str:
    """Точечная правка файла: заменить old на new.
    Можно одной парой old/new или массивом edits: [{"old": "...", "new": "..."}, ...] (несколько правок за один вызов).
    Все замены проверяются до записи: если хоть одна не находится — файл не меняется."""
    path = (args.get("path") or "").strip()
    if not path:
        return "ОШИБКА: нужен path"
    edits = args.get("edits")
    if edits is None:
        if args.get("old") is None or args.get("new") is None:
            return "ОШИБКА: нужны поля old и new (или edits: [{old, new}, ...])"
        edits = [{"old": args.get("old"), "new": args.get("new"), "all": args.get("all")}]
    if not isinstance(edits, list) or not edits:
        return "ОШИБКА: edits должен быть непустым списком вида [{\"old\": \"...\", \"new\": \"...\"}]"
    p, perr = _guard_path(path, BASE_DIR)
    if perr:
        return perr
    if not p.exists():
        return f"ОШИБКА: файла нет: {p}"
    try:
        text, enc = _read_text_auto(p)
    except Exception as e:
        return f"ОШИБКА чтения: {e}"

    # применяем все правки к копии текста; при ошибке — ничего не пишем (атомарно)
    work = text
    total = 0
    for i, ed in enumerate(edits, 1):
        if not isinstance(ed, dict) or ed.get("old") is None or ed.get("new") is None:
            return f"ОШИБКА: edits[{i}]: нужны поля old и new"
        old = str(ed.get("old"))
        new = str(ed.get("new"))
        if old == "":
            return f"ОШИБКА: edits[{i}]: пустой old"
        cnt = work.count(old)
        if cnt == 0:
            return (f"ОШИБКА: edits[{i}]: фрагмент не найден. Скопируй его из файла точно, "
                    "включая отступы (или используй read_file), либо write_file для полной перезаписи. "
                    "Файл не изменён.")
        allf = bool(ed.get("all") if ed.get("all") is not None else args.get("all"))
        if cnt > 1 and not allf:
            return (f"ОШИБКА: edits[{i}]: фрагмент встречается {cnt} раз. Уточни контекст "
                    "или передай all=true для замены всех вхождений. Файл не изменён.")
        work = work.replace(old, new) if allf else work.replace(old, new, 1)
        total += cnt if allf else 1

    ok, err = _write_text_shared(p, work, enc=enc)
    if not ok:
        return f"ОШИБКА записи: {err}"
    if len(edits) == 1:
        return f"OK: изменён {p} (заменено вхождений: {total})"
    return f"OK: изменён {p} (правок: {len(edits)}, заменено вхождений: {total})"


def tool_file_info(args: dict) -> str:
    """Мета-информация о файле (без чтения содержимого целиком): размер, тип, sha256,
    для текста — кодировка и число строк, для изображений — размеры, для PDF — страницы,
    для архивов — список файлов."""
    path, perr = _guard_path(args.get("path", ""), BASE_DIR)
    if perr:
        return perr
    try:
        if not path.exists():
            return f"ОШИБКА: файла нет: {path}"
        if path.is_dir():
            n = sum(1 for _ in path.iterdir())
            return f"каталог: {path}\nобъектов: {n}"
        st = path.stat()
        out = [f"файл: {path}", f"размер: {st.st_size} байт"]
        try:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            out.append("sha256: " + h.hexdigest())
        except Exception:
            pass
        try:
            import mimetypes
            mt = mimetypes.guess_type(str(path))[0]
            if mt:
                out.append("mime: " + mt)
        except Exception:
            pass
        ext = path.suffix.lower()
        # изображения
        try:
            from PIL import Image
            with Image.open(path) as im:
                extra = ""
                try:
                    extra = f", {len(getattr(im, 'n_frames', [1]) or [1])} кадров" if getattr(im, "n_frames", 1) > 1 else ""
                except Exception:
                    extra = ""
                out.append(f"изображение: {im.width}x{im.height}, формат {im.format}{extra}")
        except Exception:
            pass
        # PDF
        if ext == ".pdf":
            pages = None
            try:
                from pypdf import PdfReader
                pages = len(PdfReader(str(path)).pages)
            except Exception:
                try:
                    from PyPDF2 import PdfReader
                    pages = len(PdfReader(str(path)).pages)
                except Exception:
                    pages = None
            if pages is not None:
                out.append(f"pdf: страниц {pages} (текст читается через read_file)")
        # архивы
        if ext == ".zip":
            try:
                import zipfile
                with zipfile.ZipFile(path) as z:
                    names = z.namelist()
                out.append(f"zip: {len(names)} файлов: " + ", ".join(names[:10]) + (" ..." if len(names) > 10 else ""))
            except Exception as e:
                out.append(f"zip: не открылся ({e})")
        elif path.name.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
            try:
                import tarfile
                with tarfile.open(path) as t:
                    names = t.getnames()
                out.append(f"tar: {len(names)} файлов: " + ", ".join(names[:10]) + (" ..." if len(names) > 10 else ""))
            except Exception as e:
                out.append(f"tar: не открылся ({e})")
        # текст или бинарник
        try:
            with open(path, "rb") as f:
                head = f.read(4096)
            if b"\x00" in head:
                out.append("тип: бинарный (не текст)")
            else:
                # статистику текста считаем по первым TEXT_HEAD_LIMIT байт — большие файлы не читаем целиком
                partial = st.st_size > TEXT_HEAD_LIMIT
                with open(path, "rb") as f:
                    raw_head = f.read(TEXT_HEAD_LIMIT)
                txt, enc = _decode_text_auto(raw_head, partial=partial)
                nl = txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)
                if partial:
                    _mb = TEXT_HEAD_LIMIT // (1024 * 1024)
                    out.append(f"текст: первые {TEXT_HEAD_LIMIT} байт — {len(txt)} символов, {nl} строк, "
                               f"кодировка {enc} (файл больше {_mb} МБ: оценка по первым {_mb} МБ)")
                else:
                    out.append(f"текст: {len(txt)} символов, {nl} строк, кодировка {enc}")
        except Exception:
            pass
        return "\n".join(out)
    except Exception as e:
        return f"ОШИБКА: {e}"


def tool_glob(args: dict) -> str:
    """Список файлов по маске (например **/*.py)."""
    pattern = (args.get("pattern") or "**/*").strip()
    root, perr = _guard_path((args.get("path") or ".").strip(), BASE_DIR)
    if perr:
        return perr
    try:
        limit = int(args.get("limit") or 200)
    except Exception:
        limit = 200
    if not root.exists():
        return f"ОШИБКА: папки нет: {root}"
    files = []
    try:
        pat = pattern.replace("\\", "/")
        rx = _glob_to_regex(pat)
        # если маска явно указывает на служебную папку (например node_modules/**) — туда заходим
        explicit = {seg for seg in pat.split("/") if seg in SKIP_DIRS}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS or d in explicit)
            d = Path(dirpath)
            for fn in sorted(filenames):
                rel = (d / fn).relative_to(root).as_posix()
                if rx.match(rel):
                    files.append(rel)
    except Exception as e:
        return f"ОШИБКА: {e}"
    if not files:
        return f"Ничего не найдено по маске {pattern} в {root}"
    files.sort()
    head = f"{root}: найдено {len(files)} файлов"
    if len(files) > limit:
        head += f", показаны первые {limit} (увеличьте limit)"
    return head + "\n" + "\n".join(files[:limit])


def tool_mcp_propose(args: dict) -> str:
    """Предложить подключить MCP-сервер (карточка подтверждения в чате)."""
    try:
        import mcp_client
        res = mcp_client.propose_mcp(args or {})
        return res.get("text") or "ОШИБКА mcp_propose"
    except Exception as e:
        return f"ОШИБКА mcp_propose: {e}"


def tool_remove_mcp(args: dict) -> str:
    """Предложить удалить MCP-сервер (подтверждение карточкой в чате)."""
    try:
        import mcp_client
        res = mcp_client.propose_remove_mcp(args or {})
        return res.get("text") or "ОШИБКА remove_mcp"
    except Exception as e:
        return f"ОШИБКА remove_mcp: {e}"


def _git_repos_in_workspace() -> list:
    """Найти git-репозитории внутри workspace (для подсказки, если path не репо)."""
    out = []
    try:
        base = WORKSPACE_DIR.resolve()
        for root, dirs, files in os.walk(base):
            rp = Path(root)
            rel = rp.relative_to(base).as_posix()
            depth = 0 if rel == "." else len(Path(rel).parts)
            if depth > 3:
                dirs[:] = []
                continue
            if ".git" in dirs or ".git" in files:
                if rel != ".":
                    out.append(rel)
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if d not in ("node_modules", "__pycache__", ".secrets", "uploads", "media")]
            if len(out) >= 10:
                break
    except Exception:
        pass
    return out


def _git(args_list, cwd=None):
    try:
        res = subprocess.run(["git", "-c", "safe.directory=*", *args_list],
                             cwd=str(cwd or WORKSPACE_DIR),
                             capture_output=True, text=True, timeout=60)
        out = (res.stdout or "").strip()
        err = (res.stderr or "").strip()
        text = out + (("\n" + err) if err else "") + f"\n[код {res.returncode}]"
        if "not a git repository" in text.lower():
            repos = _git_repos_in_workspace()
            if repos:
                text += ("\nПодсказка: workspace не является git-репозиторием; найденные репозитории: "
                         + ", ".join(repos) + f' — передай path (например, path="{repos[0]}").')
        return text
    except FileNotFoundError:
        return "ОШИБКА: git не установлен в этом окружении"
    except Exception as e:
        return f"ОШИБКА git: {e}"


def tool_git_status(args: dict) -> str:
    """git status --short в репозитории (path — папка от workspace)."""
    repo, perr = _guard_path((args.get("path") or ".").strip(), WORKSPACE_DIR)
    if perr:
        return perr
    return _git(["status", "--short", "--branch"], repo)


def tool_git_diff(args: dict) -> str:
    """git diff в репозитории. path — папка репозитория, file — конкретный файл."""
    repo, perr = _guard_path((args.get("path") or ".").strip(), WORKSPACE_DIR)
    if perr:
        return perr
    a = ["diff"]
    if args.get("staged"):
        a.append("--cached")
    if args.get("file"):
        a += ["--", str(args["file"])]
    return _git(a, repo)


def _ensure_workspace_secret_exclude(repo: Path):
    """Если репозиторий — корень workspace, не даём git add -A закоммитить .secrets/."""
    try:
        r = subprocess.run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return
        top = Path(r.stdout.strip()).resolve()
        if top != WORKSPACE_DIR.resolve():
            return
        gd = top / ".git"
        if not gd.is_dir():
            return
        ex = gd / "info" / "exclude"
        ex.parent.mkdir(parents=True, exist_ok=True)
        txt = ex.read_text(encoding="utf-8") if ex.exists() else ""
        lines = [x.strip() for x in txt.splitlines()]
        add = [".secrets/", ".secrets", ".git-credentials"]
        new = [x for x in add if x not in lines]
        if new:
            with open(ex, "a", encoding="utf-8", newline="\n") as f:
                if txt and not txt.endswith("\n"):
                    f.write("\n")
                f.write("\n".join(new) + "\n")
    except Exception:
        pass


def tool_git_commit(args: dict) -> str:
    """Закоммитить изменения в репозитории (push не делает)."""
    msg = (args.get("message") or "").strip()
    if not msg:
        return "ОШИБКА: нужен message"
    repo, perr = _guard_path((args.get("path") or ".").strip(), WORKSPACE_DIR)
    if perr:
        return perr
    try:
        _ensure_workspace_secret_exclude(repo)
    except Exception:
        pass
    ident = []
    em = _git(["config", "user.email"], repo)
    if "[код 0]" not in em or not em.split("\n")[0].strip():
        ident = ["-c", "user.name=AI Agent Terminal", "-c", "user.email=agent@localhost"]
    add = _git(["add", "-A"], repo)
    res = _git(ident + ["commit", "-m", msg], repo)
    return f"{add}\n\n{res}"


# ----------------------------------------------------------------------------
# Реестр инструментов
# ----------------------------------------------------------------------------

TOOLS: dict[str, dict[str, Any]] = {
    "shell": {
        "fn": tool_shell,
        "description": "Выполнить shell-команду (cwd = workspace; пути относительно workspace, без префикса workspace/). Обычный запуск ждёт конца (timeout 30 по умолчанию, макс 300с). background=true — запустить в фоне (HTTP-сервер, долгое скачивание, сборка) и сразу получить id/pid/лог; одновременно допускается только ОДНА фоновая оболочка (сначала останови текущую: action=kill); persistent=true — не убивать после задачи. Управление фоновой оболочкой: action=list (список), action=status/logs/kill + id. В чате у пользователя появляется вкладка с кнопкой «Стоп».",
        "args": '{"command": "...", "timeout": 30} | {"command": "...", "background": true, "persistent": false} | {"action": "list"} | {"id": "sh-1", "action": "status"|"logs"|"kill"}',
    },
    "read_file": {
        "fn": tool_read_file,
        "description": "Прочитать файл (текст или PDF — текст извлекается pypdf по страницам). Для больших файлов — диапазон строк: offset (с 1) и lines (сколько строк); без них — первые limit символов. Кодировка определяется сама (utf-8 / BOM / cp1251)",
        "args": '{"path": "...", "offset": 1, "lines": 120}',
    },
    "write_file": {
        "fn": tool_write_file,
        "description": "Записать файл (append=true — дописать в конец). При перезаписи существующего файла возвращает короткий дифф (что изменилось)",
        "args": '{"path": "...", "content": "...", "append": false}',
    },
    "list_dir": {
        "fn": tool_list_dir,
        "description": "Список файлов каталога (limit — сколько показать, hidden=true — включая скрытые)",
        "args": '{"path": ".", "limit": 200, "hidden": false}',
    },
    "search_text": {
        "fn": tool_search_text,
        "description": "Найти текст/regex в файлах (path — папка или отдельный файл; служебные папки .git/.secrets/node_modules пропускаются, limit — лимит совпадений)",
        "args": '{"pattern": "...", "path": ".", "limit": 40}',
    },
    "file_info": {
        "fn": tool_file_info,
        "description": "Мета-информация о файле без чтения содержимого целиком: размер, mime, sha256, для текста — кодировка/строки (для больших файлов — по первым 2 МБ), для изображений — размеры, для PDF — страницы, для архивов — список файлов",
        "args": '{"path": "..."}',
    },
    "http_get": {
        "fn": tool_http_get,
        "description": "HTTP GET-запрос",
        "args": '{"url": "...", "limit": 2000}',
    },
    "web_fetch": {
        "fn": tool_web_fetch,
        "description": "Открыть страницу или файл кода по URL и вернуть текст",
        "args": '{"url": "https://...", "limit": 8000}',
    },
    "crypto_news": {
        "fn": tool_crypto_news,
        "description": "Свежие криптоновости из RSS (Cointelegraph, Decrypt, Bitcoin.com)",
        "args": '{"hours": 24, "limit": 10}',
    },
    "news_search": {
        "fn": tool_news_search,
        "description": "Поиск новостей по запросу (Google News RSS), фильтр по часам",
        "args": '{"query": "биткоин", "hours": 24, "limit": 10}',
    },
    "chat_history": {
        "fn": tool_chat_history,
        "description": ("Поиск по сохранённым чатам: о чём говорили раньше (без query — последние сообщения). "
                        "summaries=true — блоки-саммари (сжатая история), chat_id=... — саммари и сжатые сообщения чата"),
        "args": '{"query": "о чём речь", "limit": 5}',
    },
    "semantic_core": {
        "fn": tool_semantic_core,
        "description": "Семантическое ядро: реальные запросы из подсказок Google/Яндекс по теме или проекту",
        "args": '{"seed": "тема или проект", "lang": "ru", "limit": 40}',
    },
    "exa_search": {
        "fn": tool_exa_search,
        "description": ("Семантический веб-поиск (Exa): страницы по смыслу + цитаты. "
                        "Вызывай до ответа, если факт мог измениться после обучения модели"),
        "args": ('{"query": "что искать (смысл запроса)", "objective": "Goal for this search turn; '
                 'say which documents should rank first, which should be excluded, and what '
                 'specific facts or figures to pull from them."}'),
    },
    "btc_price": {
        "fn": tool_btc_price,
        "description": "Курс BTC/USDT и суточная динамика",
        "args": '{}',
    },
    "btc_report": {
        "fn": tool_btc_report,
        "description": "Полный анализ BTC: цена, индикаторы, 21 сигнал, композит, прогноз, уровни",
        "args": '{}',
    },
    "btc_klines": {
        "fn": tool_btc_klines,
        "description": "Свечи BTC (OHLC): interval 1m/5m/15m/1h/4h/1d, limit до 500",
        "args": '{"interval": "1h", "limit": 24}',
    },
    "btc_etf": {
        "fn": tool_btc_etf,
        "description": "Потоки средств в BTC-ETF",
        "args": '{}',
    },
    "btc_forecast": {
        "fn": tool_btc_forecast,
        "description": "Прогноз и долгосрочные уровни BTC",
        "args": '{}',
    },
    "remember": {
        "fn": tool_remember,
        "description": "Сохранить факт в память",
        "args": '{"text": "..."}',
    },
    "recall": {
        "fn": tool_recall,
        "description": "Вспомнить факты",
        "args": '{"query": "слово"}',
    },
    "forget": {
        "fn": tool_forget,
        "description": "Забыть факты",
        "args": '{"query": "слово или пусто"}',
    },
    "datetime": {
        "fn": tool_datetime,
        "description": "Текущие дата и время",
        "args": '{}',
    },
    "calculate": {
        "fn": tool_calculate,
        "description": "Вычислить выражение",
        "args": '{"expression": "2+2*2"}',
    },
    "art_search": {
        "fn": tool_art_search,
        "description": "Поиск работ художника в Met Museum одним вызовом (с фильтром по автору)",
        "args": '{"query": "Ribera", "artist": "Ribera", "limit": 5}',
    },
    "ssh_tunnel": {
        "fn": tool_ssh_tunnel,
        "description": "SSH-туннель: поднять/остановить публичный доступ к локальному порту (start / status / stop)",
        "args": '{"action": "start", "port": 8020, "provider": "localhost.run"}',
    },
    "edit_file": {
        "fn": tool_edit_file,
        "description": "Точная правка файла: заменить фрагмент old на new (не перезаписывает файл целиком). Несколько правок за один вызов — массив edits: [{\"old\": \"...\", \"new\": \"...\"}, ...]; all=true — заменить все вхождения",
        "args": '{"path": "file.py", "edits": [{"old": "старый фрагмент", "new": "новый фрагмент"}], "all": false}',
    },
    "glob": {
        "fn": tool_glob,
        "description": "Список файлов по маске (например **/*.py) — быстро увидеть структуру проекта",
        "args": '{"pattern": "**/*.py", "path": ".", "limit": 200}',
    },
    "git_status": {
        "fn": tool_git_status,
        "description": "git status --short в workspace",
        "args": '{"path": "."}',
    },
    "git_diff": {
        "fn": tool_git_diff,
        "description": "git diff в workspace (staged=true — проиндексированные изменения)",
        "args": '{"staged": false}',
    },
    "git_commit": {
        "fn": tool_git_commit,
        "description": "git add -A и git commit -m (без push)",
        "args": '{"message": "что изменено"}',
    },
    "generate_image": {
        "fn": tool_generate_image,
        "description": "Сгенерировать СТАТИЧНОЕ изображение (PNG) по текстовому описанию (ASI1); GIF/анимацию/видео НЕ умеет — для них Pillow/ffmpeg",
        "args": '{"prompt": "подробное описание картинки (английский лучше)", "aspect_ratio": "1:1 или 16:9"}',
    },
    "propose_mcp": {
        "fn": tool_mcp_propose,
        "description": ("Предложить пользователю подключить MCP-сервер (пресет filesystem/memory/sequential-thinking/"
                        "everything/btc-observer или свой: name, transport, command, args, url, env, headers). "
                        "Сам НЕ устанавливает: в чате появится карточка подтверждения с кнопками Подключить/Отмена "
                        "(если в настройках MCP не включена автоустановка). Используй, когда пользователь просит "
                        "установить/подключить MCP-сервер или дать тебе доступ к бирже/файлам через MCP."),
        "args": ('{"preset": "filesystem|memory|sequential-thinking|everything|btc-observer (необязательно)", '
                 '"name": "имя сервера", "transport": "stdio|http", "command": "npx или python3 (для stdio)", '
                 '"args": ["аргументы"], "url": "https://... (для http)", "env": {"KEY": "VAL"}, '
                 '"headers": {"Name": "value"}, "reason": "коротко 1–2 фразы: зачем подключаем (покажется пользователю в карточке; без инструкций и паролей)"}'),
    },
    "remove_mcp": {
        "fn": tool_remove_mcp,
        "description": ("Предложить удалить подключённый MCP-сервер по имени или id. Сам НЕ удаляет: в чате появится "
                        "карточка подтверждения «Удалить MCP-сервер?» с кнопками Удалить/Отмена. Используй, когда "
                        "пользователь просит удалить/убрать/отключить MCP-сервер."),
        "args": '{"name": "имя или id MCP-сервера (напр. memory)", "reason": "коротко 1–2 фразы: зачем удаляем (необязательно, покажется в карточке)"}',
    },
}


NET_CAP = 2_000_000        # байт: максимум, сколько читаем из сетевого ответа (защита памяти от гигантских ответов)


def read_capped(resp, cap: int = NET_CAP) -> bytes:
    """Прочитать из HTTP-ответа не больше cap байт (вместо безлимитного resp.read())."""
    return resp.read(cap)


# ---- предохранитель на вызов инструмента: зависание не блокирует агента навсегда ----
TOOL_TIMEOUT_DEFAULT = 180      # сек на любой вызов инструмента
TOOL_TIMEOUTS = {               # у каких инструментов легитимно долгие прогоны
    "generate_image": 600,      # 4 размера x 150 с (fallback по размерам)
    "shell": 330,               # shell: свой таймаут до 300 с — обёртке даём запас
}


def _run_with_timeout(fn, timeout: int):
    """Выполнить fn в отдельном daemon-потоке; по таймауту бросить TimeoutError (поток не держит процесс)."""
    import threading as _thr
    box = {}

    def _target():
        try:
            box["result"] = fn()
        except BaseException as e:  # noqa: BLE001 — ошибку вернём вызывающему
            box["error"] = e

    t = _thr.Thread(target=_target, daemon=True, name="tool-call")
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"нет ответа за {timeout}s — вызов прерван")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def run_tool(name: str, args: dict) -> str:
    """Выполнить инструмент по имени."""
    if name not in TOOLS:
        return f"ОШИБКА: неизвестный инструмент «{name}». Доступны: {', '.join(TOOLS)}"
    timeout = int(TOOL_TIMEOUTS.get(name, TOOL_TIMEOUT_DEFAULT))
    try:
        return str(_run_with_timeout(lambda: TOOLS[name]["fn"](args or {}), timeout))
    except TimeoutError as e:
        return f"ОШИБКА выполнения {name}: таймаут {timeout}s — {e}"
    except Exception as e:
        return f"ОШИБКА выполнения {name}: {e}"


# ----------------------------------------------------------------------------
# Память (JSON-файл)
# ----------------------------------------------------------------------------

def _load_memory() -> dict:
    if MEMORY_FILE.exists():
        try:
            return json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"facts": [], "chat_log": []}


def _save_memory(mem: dict) -> None:
    MEMORY_FILE.write_text(json.dumps(mem, ensure_ascii=False, indent=2), encoding="utf-8")


def append_chat_log(role: str, content: str) -> None:
    mem = _load_memory()
    mem["chat_log"].append({"role": role, "content": content,
                            "time": datetime.now().isoformat(timespec="seconds")})
    mem["chat_log"] = mem["chat_log"][-200:]
    _save_memory(mem)


def load_chat_log() -> list:
    return _load_memory()["chat_log"]


# ----------------------------------------------------------------------------
# Скиллы (workspace/skills/*.md) — пошаговые инструкции для агента
# ----------------------------------------------------------------------------
SKILLS_DIR = WORKSPACE_DIR / "skills"


def _skill_meta(path: Path):
    """(name, description) из front matter --- ... --- или из имени/первой строки."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return path.stem, ""
    name, desc = path.stem, ""
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    if m:
        for line in m.group(1).splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            k = k.strip().lower()
            v = v.strip().strip('"').strip("'")
            if k == "name" and v:
                name = v
            elif k in ("description", "desc") and v:
                desc = v
    if not desc:
        for line in text.splitlines():
            st = line.strip()
            if st and not st.startswith("---") and not st.startswith("#") and not st.startswith("```"):
                desc = st[:180]
                break
    return name, desc


def skills_catalog() -> list:
    """Список скиллов: [{name, description, file, path}]."""
    out = []
    try:
        SKILLS_DIR.mkdir(parents=True, exist_ok=True)
        files = sorted(SKILLS_DIR.rglob("*.md"))
    except Exception:
        return out
    for p in files[:200]:
        try:
            if not p.is_file():
                continue
            name, desc = _skill_meta(p)
            out.append({
                "name": name,
                "description": desc,
                "file": str(p.relative_to(SKILLS_DIR)).replace("\\", "/"),
                "path": p,
            })
        except Exception:
            continue
    return out


def tool_skills_list(args: dict) -> str:
    cat = skills_catalog()
    if not cat:
        return ("Скиллов пока нет. Папка: workspace/skills/ (файлы *.md). "
                "Создай скилл через write_file: workspace/skills/<name>.md с front matter "
                "---\nname: ...\ndescription: ...\n--- и текстом инструкции.")
    lines = ["Скиллы (%d):" % len(cat)]
    for x in cat[:100]:
        lines.append("- %s — %s (skills/%s)" % (x["name"], x["description"] or "без описания", x["file"]))
    lines.append('Перед работой по теме скилла вызови skill_view {"name": "<имя>"} и следуй инструкции.')
    return "\n".join(lines)


def tool_skill_view(args: dict) -> str:
    raw = str((args or {}).get("name") or "").strip()
    if not raw:
        return "ОШИБКА: нужен name скилла. Список — skills_list."
    norm = raw.replace("\\", "/").lower()
    if norm.startswith("workspace/"):
        norm = norm[len("workspace/"):]
    if norm.startswith("skills/"):
        norm = norm[len("skills/"):]
    if norm.endswith(".md"):
        norm = norm[:-3]
    cat = skills_catalog()
    match = None
    for x in cat:
        f = x["file"].lower()
        if f.endswith(".md"):
            f = f[:-3]
        if f == norm or x["name"].lower() == norm or f.split("/")[-1] == norm.split("/")[-1]:
            match = x
            break
    if match is None:
        names = ", ".join(x["name"] for x in cat[:40]) or "нет скиллов"
        return "ОШИБКА: скилл «%s» не найден. Доступны: %s" % (raw, names)
    try:
        text = match["path"].read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return "ОШИБКА чтения скилла: %s" % e
    if len(text) > 12000:
        text = text[:12000] + "\n... [скилл обрезан до 12000 символов]"
    return "=== SKILL: %s (%s) ===\n%s" % (match["name"], match["file"], text)


# ----------------------------------------------------------------------------
# Планировщик задач (cron) + Telegram
# ----------------------------------------------------------------------------

def tool_cronjob_manage(args: dict) -> str:
    """Создание/управление регулярными задачами агента."""
    import cronjobs
    a = args or {}
    action = str(a.get("action") or "list").strip().lower()
    if action in ("list", "ls"):
        jobs = cronjobs.list_jobs()
        if not jobs:
            return "Задач пока нет. Создай: cronjob_manage action=create, name, schedule, prompt, telegram=true."
        lines = ["Задачи (%d):" % len(jobs)]
        for j in jobs:
            lines.append(
                "- [%s] %s | расписание: %s | след. запуск: %s | %s | telegram: %s%s%s" % (
                    j.get("id"), j.get("name"), j.get("schedule"),
                    j.get("next_run_iso") or "выкл",
                    "вкл" if j.get("enabled", True) else "пауза",
                    "да" if j.get("telegram", True) else "нет",
                    (" | chat_id: " + j.get("chat_id")) if j.get("chat_id") else "",
                    (" | последний статус: " + str(j.get("last_status"))) if j.get("last_status") else "",
                )
            )
            pr = str(j.get("prompt") or "")
            if pr:
                lines.append("  prompt: " + pr.replace("\n", "\n  "))
        return "\n".join(lines)
    if action in ("show", "get", "view"):
        jid = str(a.get("id") or a.get("name") or "").strip()
        job = cronjobs.get_job(jid) if jid else None
        if not job and jid:
            for j in cronjobs.list_jobs():
                if (j.get("name") or "").lower() == jid.lower():
                    job = j
                    break
        if not job:
            return "ОШИБКА: задача %s не найдена (смотри action=list)" % (jid or "—")
        return ("Задача [%s] %s | расписание: %s | след. запуск: %s | %s | telegram: %s | chat_id: %s%s\nPROMPT:\n%s" % (
            job.get("id"), job.get("name"), job.get("schedule"),
            job.get("next_run_iso") or "выкл",
            "вкл" if job.get("enabled", True) else "пауза",
            "да" if job.get("telegram", True) else "нет",
            job.get("chat_id") or "",
            (" | последний статус: " + str(job.get("last_status"))) if job.get("last_status") else "",
            str(job.get("prompt") or ""),
        ))
    if action in ("create", "add", "update", "edit"):
        tg = a.get("telegram", True)
        if isinstance(tg, str):
            tg = tg.strip().lower() not in ("false", "0", "no", "нет", "off")
        data = {
            "id": a.get("id") or "",
            "name": a.get("name") or "",
            "schedule": a.get("schedule") or "",
            "prompt": a.get("prompt") or a.get("task") or "",
            "telegram": bool(tg),
            "chat_id": a.get("chat_id") or "",
            "enabled": bool(a.get("enabled", True)),
        }
        if action in ("update", "edit") and not data["id"]:
            return "ОШИБКА: для update нужен id задачи (смотри action=list)."
        if action in ("update", "edit"):
            old = cronjobs.get_job(data["id"])
            if not old:
                return "ОШИБКА: задача %s не найдена" % data["id"]
            data["name"] = a.get("name", old.get("name"))
            data["schedule"] = a.get("schedule", old.get("schedule"))
            data["prompt"] = a.get("prompt", a.get("task", old.get("prompt")))
            if "telegram" not in a:
                data["telegram"] = bool(old.get("telegram", True))
            if "chat_id" not in a:
                data["chat_id"] = old.get("chat_id", "")
            if "enabled" not in a:
                data["enabled"] = bool(old.get("enabled", True))
        res = cronjobs.save_job(data)
        if not res.get("ok"):
            return "ОШИБКА: " + str(res.get("error"))
        j = res.get("job") or {}
        extra = ""
        try:
            import settings
            cfg = settings.load()
            if j.get("telegram", True) and not (cfg.get("telegram_bot_token") or "").strip():
                extra = " Внимание: токен Telegram-бота не задан (Настройки → Задачи) — отчёт пока некуда отправить."
        except Exception:
            pass
        return ("OK: задача %s «%s» | id: %s | cron: %s | след. запуск: %s | telegram: %s%s" % (
            "обновлена" if action in ("update", "edit") else "создана",
            j.get("name"), j.get("id"), j.get("schedule"), j.get("next_run_iso") or "выкл",
            "да" if j.get("telegram", True) else "нет", extra))
    if action in ("delete", "remove", "del"):
        res = cronjobs.delete_job(a.get("id") or a.get("name") or "")
        if not res.get("ok") and a.get("name"):
            for j in cronjobs.list_jobs():
                if (j.get("name") or "").lower() == str(a.get("name")).strip().lower():
                    res = cronjobs.delete_job(j.get("id"))
                    break
        return "OK: задача удалена" if res.get("ok") else "ОШИБКА: " + str(res.get("error"))
    if action in ("pause", "disable", "resume", "enable"):
        res = cronjobs.toggle_job(a.get("id") or "", action in ("resume", "enable"))
        if not res.get("ok"):
            return "ОШИБКА: " + str(res.get("error"))
        j = res.get("job") or {}
        return "OK: задача %s — %s" % (j.get("name"), "включена" if j.get("enabled") else "на паузе")
    if action in ("run", "run_now", "now"):
        res = cronjobs.run_job_now(a.get("id") or "")
        return "OK: задача запущена сейчас" if res.get("ok") else "ОШИБКА: " + str(res.get("error"))
    return "ОШИБКА: неизвестное action «%s». Доступны: list, show, create, update, delete, pause, resume, run." % action


TOOLS["skills_list"] = {
    "fn": tool_skills_list,
    "description": "Список скиллов агента (workspace/skills/*.md): накопленные пошаговые инструкции",
    "args": "{}",
}
TOOLS["skill_view"] = {
    "fn": tool_skill_view,
    "description": "Прочитать скилл целиком по имени — перед задачей, для которой есть подходящий скилл",
    "args": '{"name": "имя скилла"}',
}
TOOLS["cronjob_manage"] = {
    "fn": tool_cronjob_manage,
    "description": ("Планировщик задач (cron): создавать/менять/удалять/запускать регулярные задачи агента. "
                   "Расписание — cron из 5 полей: минута час день месяц день_недели ('0 9 * * *' = каждый день 09:00, "
                   "по часовому поясу из настроек cron_tz). У каждой задачи свой prompt-текст; отчёт сохраняется "
                   "в отдельный чат и отправляется в Telegram (нужны токен бота в настройках и chat_id). "
                   "Действия: list (список задач вместе с их prompt-текстом), show (одна задача целиком: prompt, "
                   "chat_id, статус), create, update, delete, pause, resume, run."),
    "args": ('{"action": "create|list|show|update|delete|pause|resume|run", "id": "c_...", "name": "утренний BTC-отчёт", '
             '"schedule": "0 9 * * *", "prompt": "текст задания агенту", "telegram": true, "chat_id": "123456789"}'),
}


# ----------------------------------------------------------------------------
# CDP-браузер: видимое окно Chrome/Edge на компьютере пользователя
# ----------------------------------------------------------------------------

def tool_browser(args: dict) -> str:
    """CDP-браузер (хост-мост AAT Bridge + окно Chrome/Edge на компьютере)."""
    try:
        import cdp_browser
    except Exception as e:
        return "ОШИБКА: модуль CDP-браузера недоступен (%s)" % e
    return cdp_browser.run_action(args or {})


TOOLS["browser"] = {
    "fn": tool_browser,
    "description": ("CDP-браузер: настоящее видимое окно Chrome/Edge на компьютере пользователя (управление по "
                    "DevTools Protocol через хост-мост). Действия: status — состояние; start — включить (окно откроется "
                    "на компьютере); stop — закрыть окно; open — открыть url в новой вкладке; tabs — список вкладок; "
                    "text — текст страницы; eval — выполнить JS на странице; screenshot — скриншот страницы (картинка для "
                    "чата); click — клик по selector или координатам x,y; type — ввести текст (selector — куда); "
                    "key — нажать клавишу (Enter, Tab, Escape, Backspace...). Любое действие кроме status/stop само "
                    "включает браузер, если он выключен. Пользователь может сам войти в сайты в окне на компьютере "
                    "(пароль, 2FA) — агент дальше работает в той же сессии (куки сохраняются). target — id вкладки "
                    "(необязательно; по умолчанию текущая вкладка агента)."),
    "args": ('{"action": "status|start|stop|open|tabs|text|eval|screenshot|click|type|key", "url": "https://example.com", '
             '"target": "id вкладки", "expression": "document.title", "selector": "button.submit", "text": "hello", '
             '"x": 100, "y": 200, "key": "Enter", "limit": 6000}'),
}
