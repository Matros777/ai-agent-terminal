#!/usr/bin/env python3
"""providers.py — пользовательские OpenAI-совместимые провайдеры и их модели."""
import json
import os
import re
import secrets
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).parent.resolve()
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
PATH = DATA / "providers.json"


def _load() -> dict:
    if not PATH.exists():
        return {"providers": []}
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"providers": []}


def _save(obj: dict):
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(PATH)


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s or secrets.token_hex(4)


def mask(key: str) -> str:
    key = key or ""
    if len(key) <= 8:
        return "***" if key else ""
    return key[:5] + "…" + key[-4:]




def _extract_ctx(m):
    """Достать размер контекста (токены) из объекта модели OpenAI-совместимого /models."""
    if not isinstance(m, dict):
        return None
    cands = [m.get("context_length"), m.get("context_window"), m.get("max_context_length"),
             m.get("max_model_len"), m.get("max_input_tokens"), m.get("context")]
    # вложенные формы: top_provider/architecture (OpenRouter и др.), limit/limits (openkode: {"limit":{"context":...}})
    for sub in ("top_provider", "architecture", "limit", "limits", "meta", "meta_info"):
        subd = m.get(sub)
        if isinstance(subd, dict):
            cands += [subd.get("context_length"), subd.get("context_window"),
                      subd.get("max_input_tokens"), subd.get("max_context_length"),
                      subd.get("context"), subd.get("context_size"), subd.get("max_model_len")]
    for v in cands:
        try:
            n = int(v)
            if n > 0:
                return n
        except Exception:
            pass
    return None


def _fmt_ctx(n):
    try:
        n = int(n)
    except Exception:
        return "—"
    if n <= 0:
        return "—"
    if n >= 1_000_000:
        s = ("%.2f" % (n / 1_000_000.0)).rstrip("0").rstrip(".")
        return s + "M"
    if n >= 1000:
        k = int(round(n / 1000.0))
        if k >= 1000:
            s = ("%.2f" % (n / 1_000_000.0)).rstrip("0").rstrip(".")
            return s + "M"
        return str(k) + "K"
    return str(n)


def model_ctx(pid: str, model: str) -> str:
    """Отформатированный контекст модели из кэша (или '—')."""
    try:
        obj = _load()
        ctx = (obj.get("contexts") or {}).get(pid) or {}
        n = ctx.get(model)
        return _fmt_ctx(n) if n else "—"
    except Exception:
        return "—"


def refresh_contexts_async():
    """В фоне обновить размеры контекстов у всех провайдеров (data/providers.json → contexts)."""
    def work():
        try:
            items = _load().get("providers", [])
        except Exception:
            items = []
        for p in items:
            try:
                fetch_models(p.get("id") or "")
            except Exception as e:
                print("[providers] ctx refresh error:", p.get("id"), e, file=sys.stderr)
    threading.Thread(target=work, daemon=True, name="providers-ctx").start()


def list_providers() -> list:
    out = []
    for p in _load().get("providers", []):
        out.append({
            "id": p["id"],
            "name": p.get("name") or p["id"],
            "base_url": p.get("base_url") or "",
            "api_key_mask": mask(p.get("api_key") or ""),
            "has_key": bool(p.get("api_key")),
            "models": list(p.get("models") or []),
        })
    return out


def get_provider(pid: str):
    for p in _load().get("providers", []):
        if p["id"] == pid:
            return p
    return None


def find_by_model(model_id: str):
    """model_id вида 'pid::model' → (provider, model)."""
    if "::" in (model_id or ""):
        pid, _, mid = model_id.partition("::")
        p = get_provider(pid)
        if p:
            return p, mid
    for p in _load().get("providers", []):
        if model_id in (p.get("models") or []):
            return p, model_id
    return None, None


def upsert_provider(data: dict) -> dict:
    name = (data.get("name") or "").strip()
    base_url = (data.get("base_url") or "").strip().rstrip("/")
    api_key = (data.get("api_key") or "").strip()
    pid = (data.get("id") or "").strip() or _slug(name)

    if not base_url.startswith(("http://", "https://")):
        return {"ok": False, "error": "base_url должен начинаться с http:// или https://"}

    obj = _load()
    items = obj.setdefault("providers", [])
    existing = next((p for p in items if p["id"] == pid), None)
    if existing:
        existing["name"] = name or existing.get("name") or pid
        existing["base_url"] = base_url
        if api_key and api_key != "***":
            existing["api_key"] = api_key
        existing.setdefault("models", [])
    else:
        items.append({
            "id": pid,
            "name": name or pid,
            "base_url": base_url,
            "api_key": api_key,
            "models": list(data.get("models") or []),
        })
    _save(obj)
    return {"ok": True, "id": pid}


def delete_provider(pid: str) -> dict:
    obj = _load()
    before = len(obj.get("providers", []))
    obj["providers"] = [p for p in obj.get("providers", []) if p["id"] != pid]
    if len(obj["providers"]) == before:
        return {"ok": False, "error": "провайдер не найден"}
    _save(obj)
    return {"ok": True}


def add_model(pid: str, model_id: str) -> dict:
    model_id = (model_id or "").strip()
    if not model_id:
        return {"ok": False, "error": "нужно имя модели"}
    obj = _load()
    p = next((x for x in obj.get("providers", []) if x["id"] == pid), None)
    if not p:
        return {"ok": False, "error": "провайдер не найден"}
    models = p.setdefault("models", [])
    if model_id in models:
        return {"ok": True, "already": True}
    models.append(model_id)
    _save(obj)
    return {"ok": True}


def remove_model(pid: str, model_id: str) -> dict:
    obj = _load()
    p = next((x for x in obj.get("providers", []) if x["id"] == pid), None)
    if not p:
        return {"ok": False, "error": "провайдер не найден"}
    p["models"] = [m for m in p.get("models", []) if m != model_id]
    _save(obj)
    return {"ok": True}


def _request(url: str, key: str, timeout: int = 20):
    headers = {"Accept": "application/json",
               "User-Agent": "AIAgentTerminal/1.0 (+https://github.com/Matros777/ai-agent-terminal)"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _ollama_root(base_url: str) -> str:
    root = (base_url or "").strip().rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return root


def _is_ollama(base_url: str, key: str = "") -> bool:
    """Сервер — Ollama? (GET /api/version → {"version": "..."})."""
    root = _ollama_root(base_url)
    if not root:
        return False
    try:
        headers = {"Accept": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(root + "/api/version", headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            j = json.loads(resp.read().decode("utf-8", "replace"))
        return isinstance(j, dict) and bool(j.get("version"))
    except Exception:
        return False


def _ollama_ctx(base_url: str, model_id: str, key: str = ""):
    """Контекст модели Ollama через /api/show: model_info["<arch>.context_length"] или parameters num_ctx."""
    root = _ollama_root(base_url)
    if not root or not model_id:
        return None
    try:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        payload = json.dumps({"model": model_id}).encode("utf-8")
        req = urllib.request.Request(root + "/api/show", data=payload, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            j = json.loads(resp.read().decode("utf-8", "replace"))
        mi = j.get("model_info") if isinstance(j, dict) else None
        if isinstance(mi, dict):
            arch = str(mi.get("general.architecture") or "")
            if arch:
                try:
                    n = int(mi.get(arch + ".context_length") or 0)
                    if n > 0:
                        return n
                except Exception:
                    pass
            for k, v in mi.items():
                if str(k).endswith(".context_length"):
                    try:
                        n = int(v)
                        if n > 0:
                            return n
                    except Exception:
                        pass
        params = str(j.get("parameters") or "") if isinstance(j, dict) else ""
        m = re.search(r"num_ctx\s+(\d+)", params)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def fetch_models(pid: str) -> dict:
    p = get_provider(pid)
    if not p:
        return {"ok": False, "error": "провайдер не найден"}
    try:
        data = _request(p["base_url"].rstrip("/") + "/models", p.get("api_key") or "")
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code} при запросе /models"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    items = data.get("data") if isinstance(data, dict) else None
    models = []
    ctxs = {}
    if isinstance(items, list):
        for m in items:
            if isinstance(m, dict):
                mid = m.get("id")
                if mid:
                    models.append(mid)
                    c = _extract_ctx(m)
                    if c:
                        ctxs[mid] = c
            else:
                mid = str(m)
                if mid:
                    models.append(mid)
    # Ollama: /v1/models не отдаёт контекст — берём из /api/show (только если сервер действительно Ollama)
    missing = [mid for mid in models if mid not in ctxs]
    if missing and _is_ollama(p["base_url"], p.get("api_key") or ""):
        for mid in missing[:80]:
            c = _ollama_ctx(p["base_url"], mid, p.get("api_key") or "")
            if c:
                ctxs[mid] = c
    if ctxs:
        try:
            obj = _load()
            contexts = obj.setdefault("contexts", {})
            cur = contexts.setdefault(pid, {})
            cur.update(ctxs)
            _save(obj)
        except Exception as e:
            print("[providers] ctx save error:", e, file=sys.stderr)
    return {"ok": True, "models": sorted(set(models))}


def test_provider(base_url: str, api_key: str) -> dict:
    base_url = (base_url or "").strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        return {"ok": False, "error": "base_url должен начинаться с http:// или https://"}
    try:
        data = _request(base_url + "/models", api_key)
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    items = data.get("data") if isinstance(data, dict) else []
    return {"ok": True, "count": len(items) if isinstance(items, list) else 0}
