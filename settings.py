#!/usr/bin/env python3
"""settings.py — пользовательские настройки агента (data/settings.json)."""
import json
import os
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
    "steps_limit": 10,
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
    "mcp_auto_install": False,  # True = модель может ставить MCP без подтверждения в чате
    "exa_api_key": "",
    "image_api_key": "",
    "image_api_url": "",
    "image_model": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "cron_tz": "Europe/Minsk",
}


def load() -> dict:
    out = dict(DEFAULTS)
    if PATH.exists():
        try:
            data = json.loads(PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in DEFAULTS:
                    if k in data:
                        out[k] = data[k]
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
            cur["steps_limit"] = max(1, min(30, int(patch["steps_limit"])))
        except Exception:
            pass
    if "max_tokens" in patch:
        try:
            cur["max_tokens"] = max(0, min(32000, int(patch["max_tokens"])))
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
    if "context_limit" in patch:
        v = patch.get("context_limit")
        if str(v) == "-1" or str(v).lower() == "full":
            cur["context_limit"] = -1
        else:
            try:
                cur["context_limit"] = max(0, min(1000000, int(v)))
            except Exception:
                pass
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
        tz = str(patch.get("cron_tz") or "").strip()[:64] or "Europe/Minsk"
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
            cur["cron_tz"] = tz
        except Exception:
            cur["cron_tz"] = "Europe/Minsk"
    if "tools_disabled" in patch and isinstance(patch["tools_disabled"], list):
        cur["tools_disabled"] = [str(x) for x in patch["tools_disabled"]][:200]
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(PATH)
    return cur
