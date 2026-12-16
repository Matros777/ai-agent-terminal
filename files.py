#!/usr/bin/env python3
"""files.py — рабочая директория агента (workspace): список, загрузка, удаление, вложения для LLM."""

import base64
import os
import re
import shutil
import subprocess
import urllib.parse
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).parent.resolve()
WORKSPACE = BASE_DIR / "workspace"
WORKSPACE.mkdir(parents=True, exist_ok=True)
UPLOADS = WORKSPACE / "uploads"

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
VIDEO_EXT = {".mp4", ".webm", ".mov", ".m4v", ".ogv"}
AUDIO_EXT = {".mp3", ".wav", ".ogg", ".oga", ".m4a", ".flac", ".aac"}
# SVG намеренно не считается изображением: не отдаём его инлайном (XSS) и не шлём в vision
TEXT_EXT = {
    ".txt", ".md", ".markdown", ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx",
    ".json", ".html", ".htm", ".css", ".csv", ".tsv", ".log", ".yml", ".yaml",
    ".xml", ".ini", ".cfg", ".conf", ".sh", ".bash", ".ps1", ".bat", ".cmd",
    ".c", ".h", ".cpp", ".hpp", ".java", ".go", ".rs", ".sql", ".toml",
}
TEXT_NAMES = {".env", ".gitignore", "dockerfile", "makefile"}
MAX_UPLOAD = 30 * 1024 * 1024
MAX_TEXT_CHARS = 8000
MAX_IMAGE_BYTES = 2_500_000

_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".m4v": "video/mp4",
    ".ogv": "video/ogg",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
}


def _ws_root() -> Path:
    return WORKSPACE.resolve()


def _safe_path(rel: str):
    """Относительный путь внутри workspace → Path (или None, если путь недопустим)."""
    raw = (rel or "").replace("\\", "/").strip()
    parts = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    p = WORKSPACE.joinpath(*parts)
    try:
        rp = p.resolve()
    except Exception:
        return None
    root = _ws_root()
    if rp != root and root not in rp.parents:
        return None
    return p


def _rel(p: Path) -> str:
    rp = p.resolve()
    root = _ws_root()
    if rp == root:
        return ""
    return rp.relative_to(root).as_posix()


def kind_of(name: str) -> str:
    n = Path(name or "")
    ext = n.suffix.lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in TEXT_EXT or n.name.lower() in TEXT_NAMES:
        return "text"
    return "file"


def _entry(p: Path) -> dict:
    rp = _rel(p)
    is_dir = p.is_dir()
    st = p.stat()
    d = {
        "name": p.name,
        "path": rp,
        "type": "dir" if is_dir else "file",
        "kind": "dir" if is_dir else kind_of(p.name),
        "size": 0 if is_dir else st.st_size,
        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%d.%m %H:%M"),
    }
    if d["kind"] == "image":
        d["url"] = "/api/files/raw?path=" + urllib.parse.quote(rp)
    return d


def list_files(rel: str = "") -> dict:
    """Список файлов и папок внутри workspace (скрытые не показываем)."""
    p = _safe_path(rel)
    if p is None or not p.exists() or not p.is_dir():
        return {"ok": False, "error": "каталог не найден"}
    root = _ws_root()
    items = []
    try:
        children = list(p.iterdir())
    except Exception as e:
        return {"ok": False, "error": str(e)}
    for e in children:
        if e.name.startswith("."):
            continue
        try:
            rp = e.resolve()
            if rp != root and root not in rp.parents:
                continue
            items.append(_entry(e))
        except Exception:
            continue
    items.sort(key=lambda x: (x["type"] != "dir", x["name"].lower()))
    rel_out = _rel(p)
    parent = ""
    if rel_out:
        parent = "/".join(rel_out.split("/")[:-1])
    return {"ok": True, "path": rel_out, "parent": parent, "entries": items}


def _clean_name(name: str) -> str:
    name = (name or "").replace("\\", "/").split("/")[-1].strip()
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name)
    name = name.strip(" .")
    if not name:
        name = "file"
    if len(name) > 120:
        stem, ext = os.path.splitext(name)
        name = stem[:100] + ext[:19]
    return name


def save_upload(name: str, data: bytes) -> dict:
    """Сохранить файл в workspace/uploads/ (имя очищается, дубликаты получают суффикс)."""
    if not data:
        return {"ok": False, "error": "пустой файл"}
    if len(data) > MAX_UPLOAD:
        return {"ok": False, "error": "файл больше 30 МБ"}
    try:
        UPLOADS.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(UPLOADS, 0o2775)
        except Exception:
            pass
    except Exception as e:
        return {"ok": False, "error": str(e)}
    name = _clean_name(name)
    p = UPLOADS / name
    if p.exists():
        stem, ext = os.path.splitext(name)
        for i in range(1, 1000):
            cand = UPLOADS / f"{stem}_{i}{ext}"
            if not cand.exists():
                p = cand
                break
    try:
        p.write_bytes(data)
        try:
            os.chmod(p, 0o664)
        except Exception:
            pass
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "file": _entry(p)}


def delete_path(rel: str) -> dict:
    p = _safe_path(rel)
    if p is None:
        return {"ok": False, "error": "недопустимый путь"}
    try:
        if p.resolve() == _ws_root():
            return {"ok": False, "error": "нельзя удалить корень workspace"}
    except Exception:
        return {"ok": False, "error": "недопустимый путь"}
    if not p.exists():
        return {"ok": False, "error": "файл не найден"}
    try:
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "deleted": rel}


MAX_TEXT_SAVE = 512 * 1024


def save_text(rel: str, content) -> dict:
    """Сохранить текст/код в существующий файл внутри workspace (редактор в просмотрщике)."""
    p = _safe_path(rel)
    if p is None:
        return {"ok": False, "error": "Недопустимый путь"}
    try:
        root = _ws_root()
        rp = p.resolve()
    except Exception:
        return {"ok": False, "error": "Недопустимый путь"}
    if rp == root or root not in rp.parents or not rp.is_file():
        return {"ok": False, "error": "Файл не найден"}
    if kind_of(rp.name) != "text":
        return {"ok": False, "error": "Редактировать можно только текстовые файлы"}
    if not isinstance(content, str):
        return {"ok": False, "error": "Нужен текст"}
    data = content.encode("utf-8")
    if len(data) > MAX_TEXT_SAVE:
        return {"ok": False, "error": "Файл слишком большой (максимум 512 КБ)"}
    try:
        tmp = rp.with_name(rp.name + ".save-tmp")
        tmp.write_bytes(data)
        os.replace(str(tmp), str(rp))
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "size": len(data)}


def _workspace_fallback(p: Path):
    """Совместимость: файл случайно создан в workspace/workspace/... — найти его по обычному пути."""
    try:
        root = _ws_root()
        nested = root / "workspace"
        if not nested.is_dir():
            return None
        rp = p.resolve()
        if root not in rp.parents:
            return None
        rel = rp.relative_to(root).as_posix()
        if not rel or rel.startswith("workspace/"):
            return None
        cand = nested / rel
        cr = cand.resolve()
        nroot = nested.resolve()
        if cr.is_file() and (nroot == cr or nroot in cr.parents):
            return cand
    except Exception:
        return None
    return None


def raw_file(rel: str):
    """(path, content_type, is_inline_image) для отдачи через /api/files/raw."""
    p = _safe_path(rel)
    if p is None:
        return None, None, False
    if not p.exists() or p.is_dir():
        alt = _workspace_fallback(p)
        if alt is not None:
            p = alt
    if not p.exists() or p.is_dir():
        return None, None, False
    ext = p.suffix.lower()
    if ext in IMAGE_EXT:
        return p, _MIME.get(ext, "application/octet-stream"), True
    if ext in VIDEO_EXT or ext in AUDIO_EXT:
        return p, _MIME.get(ext, "application/octet-stream"), True
    if ext in TEXT_EXT or p.name.lower() in TEXT_NAMES:
        return p, "text/plain; charset=utf-8", False
    return p, "application/octet-stream", False


def _image_to_data_url(p: Path):
    data = p.read_bytes()
    ext = p.suffix.lower()
    mime = _MIME.get(ext, "image/png")
    if len(data) > MAX_IMAGE_BYTES:
        # увеличить/сжать через ImageMagick, если есть
        out = Path("/tmp") / ("att_" + datetime.now().strftime("%Y%m%d%H%M%S%f") + ".jpg")
        for cmd in (
            ["convert", str(p) + "[0]", "-auto-orient", "-resize", "1600x1600>", "-quality", "82", str(out)],
            ["magick", str(p) + "[0]", "-auto-orient", "-resize", "1600x1600>", "-quality", "82", str(out)],
        ):
            try:
                subprocess.run(cmd, check=True, timeout=60, capture_output=True)
                if out.exists() and out.stat().st_size > 0:
                    data = out.read_bytes()
                    mime = "image/jpeg"
                    break
            except Exception:
                continue
        try:
            if out.exists():
                out.unlink()
        except Exception:
            pass
    return "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")


def prepare_attachments(items) -> dict:
    """Подготовить вложения для LLM: картинки → data URL, текст → в текст сообщения."""
    text_blocks, images, files_out = [], [], []
    for it in items or []:
        if isinstance(it, str):
            rel = it
        elif isinstance(it, dict):
            rel = it.get("path") or it.get("rel") or ""
        else:
            continue
        p = _safe_path(rel)
        if p is None or not p.exists() or p.is_dir():
            continue
        rel_norm = _rel(p)
        kind = kind_of(p.name)
        size = p.stat().st_size
        if kind == "image":
            try:
                url = _image_to_data_url(p)
                images.append(url)
                files_out.append({"name": p.name, "path": rel_norm, "kind": "image"})
                continue
            except Exception:
                pass
        if kind == "text":
            try:
                content = p.read_text(encoding="utf-8", errors="replace")
            except Exception as e:
                content = f"(не удалось прочитать: {e})"
            truncated = len(content) > MAX_TEXT_CHARS
            text_blocks.append(
                f"=== ВЛОЖЕННЫЙ ФАЙЛ: {p.name} (путь: workspace/{rel_norm}, {size} байт) ===\n"
                + content[:MAX_TEXT_CHARS]
                + ("\n... [обрезано]" if truncated else "")
                + "\n=== КОНЕЦ ФАЙЛА ==="
            )
            files_out.append({"name": p.name, "path": rel_norm, "kind": "text"})
        else:
            text_blocks.append(
                f"=== ВЛОЖЕННЫЙ ФАЙЛ: {p.name} (путь: workspace/{rel_norm}, {size} байт, бинарный) ===\n"
                "(содержимое не показано — при необходимости открой его через read_file / shell по этому пути)"
            )
            files_out.append({"name": p.name, "path": rel_norm, "kind": "file"})
    return {"text": "\n\n".join(text_blocks), "images": images, "files": files_out}


# === ЖИВОЙ ПРЕДПРОСМОТР HTML (sandbox iframe) ===
_PREVIEW_MIME = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".m4v": "video/mp4",
    ".ogv": "video/ogg",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".wasm": "application/wasm",
    ".xml": "application/xml; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
}
PREVIEW_EXT = {".html", ".htm", ".svg"}


def preview_mime(p: Path) -> str:
    ext = p.suffix.lower()
    return _PREVIEW_MIME.get(ext, _MIME.get(ext, "application/octet-stream"))


def resolve_preview(rel: str):
    """Файл workspace для отдачи в живом предпросмотре (каталог → index.html)."""
    p = _safe_path(rel)
    if p is None:
        return None
    try:
        if p.is_dir():
            p = p / "index.html"
        if not p.is_file():
            return None
        rp = p.resolve()
        root = _ws_root()
        if root not in rp.parents:
            return None
        return p
    except Exception:
        return None


def preview_target(rel: str):
    """(Path, workspace-rel путь, prefix-каталог) для HTML/SVG в живом предпросмотре; иначе None."""
    p = resolve_preview(rel)
    if p is None or p.suffix.lower() not in PREVIEW_EXT:
        return None
    rp = _rel(p)
    prefix = rp.rsplit("/", 1)[0] if "/" in rp else ""
    return p, rp, prefix
