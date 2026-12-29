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


NET_CAP = 2_000_000        # байт: максимум, сколько читаем из сетевого ответа (защита памяти)


def read_capped(resp, cap: int = NET_CAP) -> bytes:
    """Прочитать из HTTP-ответа не больше cap байт (вместо безлимитного resp.read())."""
    return resp.read(cap)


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
    # "binary" context sizes (4096..1048576): 65536 -> 64K, 131072 -> 128K, 1048576 -> 1M
    if n % 1024 == 0:
        k = n // 1024
        if k and (k & (k - 1)) == 0:
            if k >= 1024:
                return ("%g" % (k / 1024.0)) + "M"
            return str(k) + "K"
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
    """Отформатированный контекст модели: кэш contexts[pid][model], иначе ctx провайдера, иначе '—'."""
    try:
        obj = _load()
        ctx = (obj.get("contexts") or {}).get(pid) or {}
        n = ctx.get(model)
        if not n:
            for x in (obj.get("providers") or []):
                if x.get("id") == pid:
                    n = x.get("ctx")
                    break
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
            "ctx": int(p.get("ctx") or 0),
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
    try:
        ctx_val = int(data.get("ctx") or 0)
    except Exception:
        ctx_val = 0
    if existing:
        existing["name"] = name or existing.get("name") or pid
        existing["base_url"] = base_url
        if api_key and api_key != "***":
            existing["api_key"] = api_key
        existing.setdefault("models", [])
        if ctx_val > 0:
            existing["ctx"] = ctx_val
        elif "ctx" in data:
            existing.pop("ctx", None)
    else:
        _new = {
            "id": pid,
            "name": name or pid,
            "base_url": base_url,
            "api_key": api_key,
            "models": list(data.get("models") or []),
        }
        if ctx_val > 0:
            _new["ctx"] = ctx_val
        items.append(_new)
    # если контекст провайдера задан — сразу прописать его в кэш contexts для всех его моделей
    if ctx_val > 0:
        _pr = next((x for x in items if x["id"] == pid), None)
        if _pr:
            _cx = obj.setdefault("contexts", {}).setdefault(pid, {})
            for _mid in (_pr.get("models") or []):
                _cx[_mid] = ctx_val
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
        return json.loads(read_capped(resp).decode("utf-8", "replace"))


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
            j = json.loads(read_capped(resp).decode("utf-8", "replace"))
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
            j = json.loads(read_capped(resp).decode("utf-8", "replace"))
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


def _ollama_ps_ctx(base_url: str, key: str = ""):
    """Реальный контекст загруженных моделей Ollama через /api/ps → {model: context_length}.
    Это и есть OLLAMA_CONTEXT_LENGTH, который выставляет сервер (не архитектурный максимум)."""
    root = _ollama_root(base_url)
    out = {}
    if not root:
        return out
    try:
        headers = {"Accept": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(root + "/api/ps", headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            j = json.loads(read_capped(resp).decode("utf-8", "replace"))
        for m in (j.get("models") or []) if isinstance(j, dict) else []:
            name = m.get("name") or m.get("model") or ""
            try:
                cl = int(m.get("context_length") or 0)
            except Exception:
                cl = 0
            if name and cl > 0:
                out[name] = cl
    except Exception:
        pass
    return out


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
    # Ollama: /v1/models не отдаёт контекст — берём реальный контекст сервера из /api/ps (OLLAMA_CONTEXT_LENGTH),
    # а для незагруженных моделей — из /api/show (только если сервер действительно Ollama)
    auto_ctx = 0
    missing = [mid for mid in models if mid not in ctxs]
    if missing and _is_ollama(p["base_url"], p.get("api_key") or ""):
        ps = _ollama_ps_ctx(p["base_url"], p.get("api_key") or "")
        if ps:
            for mid in missing:
                if mid in ps:
                    ctxs[mid] = ps[mid]
                elif (mid + ":latest") in ps:
                    ctxs[mid] = ps[mid + ":latest"]
            vals = set(ps.values())
            if len(vals) == 1:
                auto_ctx = list(vals)[0]
        still = [mid for mid in missing if mid not in ctxs]
        for mid in still[:80]:
            c = _ollama_ctx(p["base_url"], mid, p.get("api_key") or "")
            if c:
                ctxs[mid] = c
    # явный контекст провайдера (то, что мы выставляем) — приоритетнее автоопределения
    try:
        _ov = int(p.get("ctx") or 0)
    except Exception:
        _ov = 0
    if _ov > 0:
        for mid in models:
            ctxs[mid] = _ov
    if ctxs or auto_ctx:
        try:
            obj = _load()
            if auto_ctx and not _ov:
                for x in (obj.get("providers") or []):
                    if x.get("id") == pid and not x.get("ctx"):
                        x["ctx"] = auto_ctx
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
