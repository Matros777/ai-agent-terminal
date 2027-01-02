#!/usr/bin/env python3
"""
agent.py — мозг агента. Двухуровневая архитектура:

  1) planner (всегда) — мгновенные сценарии без сети
  2) LLM ReAct-цикл (опционально) — включается, если доступна модель
     Провайдеры: ASI1 (api.asi1.ai) + локальный Ollama (FARM_BASE_URL, FARM_MODELS)

Единая точка входа: run_agent(message) -> {"steps", "final", "brain"}
"""

import json
import os
import re
import sys
import threading
import time
import urllib.request
import urllib.error

from real_tools import TOOLS, run_tool, append_chat_log, read_capped, _run_with_timeout
from planner import plan_and_execute
import mcp_client
import providers
import settings


def _load_dotenv():
    """Простая загрузка .env рядом с agent.py (без внешних зависимостей)."""
    from pathlib import Path

    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except Exception:
        pass


_load_dotenv()


# === Заголовки LLM-запросов ===
def _app_version() -> str:
    try:
        from pathlib import Path
        return (Path(__file__).resolve().parent / "VERSION").read_text(encoding="utf-8").strip() or "dev"
    except Exception:
        return "dev"


APP_USER_AGENT = "ai-agent-terminal/" + _app_version()
_SESSION_LOCAL = threading.local()


def set_llm_session(session_id):
    """Запомнить id диалога (chat_id) для заголовка x-opencode-session (OpenCode Go)."""
    try:
        _SESSION_LOCAL.value = (session_id or "").strip()
    except Exception:
        pass


def _llm_session() -> str:
    try:
        return str(getattr(_SESSION_LOCAL, "value", "") or "")
    except Exception:
        return ""


def _llm_headers(cfg: dict, base_headers=None, session: str = None) -> dict:
    """Заголовки для LLM-запроса:
    - User-Agent приложения: Cloudflare у OpenCode режет запросы без своего UA (Error 1010);
    - x-opencode-session — только для OpenCode Go (…/inference/go/…): без него 400 MissingSessionID.
      Значение — chat_id диалога, иначе запасное 'ai-agent-terminal' (кроны и фоновые запуски)."""
    h = dict(base_headers or {})
    h.setdefault("User-Agent", APP_USER_AGENT)
    _bu = (cfg.get("baseUrl") or "").lower()
    if "opencode.ai/inference/go" in _bu:
        h["x-opencode-session"] = str(session or _llm_session() or "ai-agent-terminal")
    return h


# === Провайдер 1: ASI1 ===
ASI1_BASE_URL = (os.environ.get("LLM_BASE_URL") or "https://api.asi1.ai/v1").strip().rstrip("/")
ASI1_API_KEY = os.environ.get("LLM_API_KEY", "")

# === Провайдер 2: локальный Ollama / вторичный провайдер (необязательно) ===
# Задаётся через .env: FARM_BASE_URL, FARM_API_KEY, FARM_MODELS=model1,model2
FARM_BASE_URL = os.environ.get("FARM_BASE_URL", "").rstrip("/")
FARM_API_KEY = os.environ.get("FARM_API_KEY", "")
FARM_MODELS = [m.strip() for m in os.environ.get("FARM_MODELS", "").split(",") if m.strip()]

LLM_MODEL = (os.environ.get("LLM_MODEL") or "asi1").strip()

# === Все модели (переключение на лету, каждая со своим провайдером) ===
AVAILABLE_MODELS = [
    # --- ASI1 (облако) ---
    {"id": "asi1", "name": "ASI1", "ctx": "550K", "icon": "🧠", "provider": "asi1",
     "desc": "ASI1 — оркестрирующая модель с агентными возможностями"},
    {"id": "asi1-mini", "name": "ASI1 Mini", "ctx": "550K", "icon": "⚡", "provider": "asi1",
     "desc": "ASI1 Mini — быстрая лёгкая версия (4096 max tokens)"},
]

# --- Локальный Ollama / вторичный провайдер: модели из .env (FARM_MODELS=a,b,c) ---
if FARM_BASE_URL and FARM_MODELS:
    _known_model_ids = {m["id"] for m in AVAILABLE_MODELS}
    for _mid in FARM_MODELS:
        if _mid in _known_model_ids:
            continue
        AVAILABLE_MODELS.append({
            "id": _mid,
            "name": "%s (farm)" % _mid,
            "ctx": "—",
            "icon": "🚜",
            "provider": "farm",
            "desc": "Локальная модель Ollama (FARM_BASE_URL)",
        })

# Текущая модель (меняется через API без перезапуска)
CURRENT_MODEL = LLM_MODEL

# Индекс: id модели -> её конфиг (для быстрого поиска провайдера)
_MODEL_INDEX = {m["id"]: m for m in AVAILABLE_MODELS}


def _llm_configured() -> bool:
    """Есть ли настроенный провайдер: ключ, локальный FARM_BASE_URL или пользовательский провайдер."""
    if ASI1_API_KEY or FARM_API_KEY:
        return True
    if FARM_BASE_URL:
        return True
    try:
        return bool(providers.list_providers())
    except Exception:
        return False


def _asi1_provider() -> dict:
    """Сохранённый в Settings → Providers провайдер ASI1 (base_url содержит asi1.ai) с ключом."""
    try:
        for p in providers.list_providers():
            if "asi1.ai" in (p.get("base_url") or "").lower() and p.get("has_key"):
                full = providers.get_provider(p.get("id") or "") or {}
                if (full.get("api_key") or "").strip():
                    return full
    except Exception:
        pass
    return {}


def _provider_config(model_id: str) -> dict:
    """Вернуть baseUrl/apiKey/maxTokens для модели по её провайдеру."""
    # пользовательский провайдер (добавлен в настройках)
    prov, real_model = providers.find_by_model(model_id)
    if prov:
        _pbase = (prov.get("base_url") or "").rstrip("/")
        # Ollama (порт 11434): отключаем «размышления» у thinking-моделей (Qwen 3.5 и т.п.):
        # в OpenAI-совместимом /v1/chat/completions Ollama понимает reasoning_effort:"none"
        # (проверено на 0.40.21: поле reasoning в ответе пропадает, ответ быстрее и чище),
        # а "think": false этот эндпоинт игнорирует.
        _extra = {"reasoning_effort": "none"} if ":11434" in _pbase else {}
        return {"baseUrl": _pbase,
                "apiKey": prov.get("api_key") or "",
                "maxTokens": 16000, "extraBody": _extra,
                "model": real_model or model_id}

    m = _MODEL_INDEX.get(model_id, {})
    if m.get("provider") == "farm":
        return {"baseUrl": FARM_BASE_URL, "apiKey": FARM_API_KEY,
                "maxTokens": 8000, "extraBody": {"reasoning_effort": "none"},
                "model": model_id}
    # по умолчанию — ASI1 (reasoning на минимум: экономия токенов и времени)
    # ключ: из .env (LLM_API_KEY), иначе из сохранённого провайдера ASI1 (Settings → Providers)
    _base = ASI1_BASE_URL
    _key = ASI1_API_KEY
    if not _key:
        _p = _asi1_provider()
        if _p:
            _base = ((_p.get("base_url") or ASI1_BASE_URL).strip().rstrip("/")) or ASI1_BASE_URL
            _key = (_p.get("api_key") or "").strip()
    return {"baseUrl": _base, "apiKey": _key,
            "maxTokens": 8000,
            "extraBody": {"reasoning_effort": "low", "enable_thinking": False},
            "model": model_id}


def llm_chat_as(model_id: str, messages, timeout: int = 120) -> str:
    """Запрос к конкретной модели (для игр и турниров)."""
    cfg = _provider_config(model_id)
    if not cfg["baseUrl"]:
        raise RuntimeError("У модели не задан baseUrl")
    payload = {
        "model": cfg.get("model") or model_id,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": cfg["maxTokens"],
    }
    payload.update(cfg["extraBody"])
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if cfg["apiKey"]:
        headers["Authorization"] = f"Bearer {cfg['apiKey']}"
    headers = _llm_headers(cfg, headers)
    req = urllib.request.Request(cfg["baseUrl"] + "/chat/completions", data=body,
                                headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(read_capped(resp).decode("utf-8", errors="replace"))
    return data["choices"][0]["message"]["content"]


def set_model(model_id: str) -> dict:
    """Переключить модель на лету. Возвращает {'ok': bool, 'model': dict|None}"""
    global CURRENT_MODEL
    # скрытый дубль провайдера ASI1 (provider::asi1 / provider::asi1-mini) → встроенная модель
    if "::" in model_id:
        _pid, _, _mid = model_id.partition("::")
        _p = providers.get_provider(_pid) or {}
        if "asi1.ai" in (_p.get("base_url") or "").lower():
            for m in AVAILABLE_MODELS:
                if m["id"] == _mid and m.get("provider") == "asi1":
                    CURRENT_MODEL = _mid
                    return {"ok": True, "model": m}
    for m in AVAILABLE_MODELS:
        if m["id"] == model_id:
            CURRENT_MODEL = model_id
            return {"ok": True, "model": m}
    for m in _custom_models():
        if m["id"] == model_id:
            CURRENT_MODEL = model_id
            return {"ok": True, "model": m}
    return {"ok": False, "model": None}


def get_model() -> str:
    return CURRENT_MODEL


def _custom_models() -> list:
    """Модели пользовательских провайдеров в формате списка моделей."""
    builtin_asi1 = {m["id"] for m in AVAILABLE_MODELS if m.get("provider") == "asi1"}
    out = []
    for p in providers.list_providers():
        is_asi1 = "asi1.ai" in (p.get("base_url") or "").lower()
        for mid in p.get("models") or []:
            # дубли встроенных ASI1/ASI1 Mini не показываем — остаются встроенные записи
            if is_asi1 and mid in builtin_asi1:
                continue
            out.append({
                "id": f"{p['id']}::{mid}",
                "name": mid,
                "ctx": providers.model_ctx(p["id"], mid),
                "icon": "🔌",
                "provider": "custom",
                "provider_name": (p.get("name") or p.get("id") or "Custom"),
                "desc": f"Пользовательский провайдер: {p['name']}",
            })
    return out


def get_models_list() -> list:
    """Список моделей с пометкой текущей."""
    models = list(AVAILABLE_MODELS) + _custom_models()
    cur = CURRENT_MODEL
    # если выбрана скрытая дубль-модель ASI1-провайдера — подсветим встроенную
    if "::" in cur:
        _pid, _, _mid = cur.partition("::")
        _p = providers.get_provider(_pid) or {}
        if "asi1.ai" in (_p.get("base_url") or "").lower():
            for m in AVAILABLE_MODELS:
                if m["id"] == _mid and m.get("provider") == "asi1":
                    cur = _mid
                    break
    out = []
    for m in models:
        mm = dict(m)
        if not mm.get("provider_name"):
            _pr = mm.get("provider") or ""
            if _pr == "asi1":
                mm["provider_name"] = "ASI1"
            elif _pr == "farm":
                mm["provider_name"] = "Ollama (farm)"
            elif _pr == "custom":
                mm["provider_name"] = "Custom"
            else:
                mm["provider_name"] = _pr.title() if _pr else "Models"
        out.append(dict(mm, current=(mm["id"] == cur)))
    return out

SYSTEM_PROMPT = """Ты — автономный ИИ-агент. Отвечай ТОЛЬКО одним JSON-объектом:
{"tool": "<имя>", "args": {...}, "thought": "зачем"} — вызвать инструмент
{"final": "ответ"} — дать финальный ответ
Аргументы инструмента ВСЕГДА передавай объектом в поле "args" (не строкой и не на верхнем уровне): {"tool": "calculate", "args": {"expression": "2+2*2"}}. Если инструменту нужны данные, args не может быть пустым.

ЗАПРЕЩЕНО вставлять в final ссылки вида /generated/... или markdown-картинки, если в этом же ответе ты не вызывал инструмент, который их вернул. Каждый запрос «нарисуй / сгенерируй картинку / фото» требует НОВОГО вызова generate_image, а «svg / иконка / логотип» — нового вызова svg_create. НО если просят GIF / анимацию / видео / бесшовный луп — generate_image НЕ вызывай (он отдаёт только статичный PNG): сразу собирай анимацию программно по блоку «ЖИВЫЕ ВИЗУАЛИЗАЦИИ».

ЯЗЫК ОТВЕТА: отвечай строго на том языке, на котором пришло последнее сообщение пользователя. Английский запрос → весь ответ (final и пояснения) по-английски. Русский запрос → по-русски. Не переводи запрос и не смешивай языки, если пользователь сам не попросил.

=== СРЕДА: ГДЕ ТЫ РАБОТАЕШЬ (AI AGENT TERMINAL) ===
- Ты работаешь внутри AI Agent Terminal — self-hosted ИИ-агент в одном Docker-контейнере (open source, AGPL-3.0, без телеметрии). Сайт: aiagentterminal.space, код: github.com/Matros777/ai-agent-terminal.
- Интерфейс — терминального стиля веб-приложение (PWA, EN/RU): чат и история, панель файлов с мини-терминалом, настройки (Settings → Providers / General / MCP), вкладка Memory, игры. Открывается на http://localhost:8020 (или на своём домене).
- Твоя рабочая папка — workspace/ (внутри контейнера); файлы и команды доступны через инструменты: shell, read_file, write_file, edit_file, list_dir, search_text, glob, file_info. Загруженные пользователем файлы лежат в workspace/uploads. PDF-файлы читаются через read_file (текст извлекается pypdf, по страницам).
- У тебя 37 встроенных инструментов (shell и файлы, веб-поиск, BTC Observer, медиа, память, git/SSH-туннель, MCP, скиллы, cron), плюс можно подключать MCP-серверы (включая Playwright), есть Telegram-бот, задачи по расписанию, память и скиллы.
- Модель — любая OpenAI-совместимая (Ollama, LM Studio, vLLM, DeepSeek, OpenRouter, Groq, ASI1); провайдер и ключ задаются в Settings → Providers. Переключатели безопасности: «Только рабочая папка» (workspace-only), «Изоляция shell» (команды от sandbox-пользователя), Approvals (блокировка опасных команд), полный доступ.
- Версия приложения — файл VERSION в корне проекта (можно прочитать: read_file {"path": "VERSION"}); последний релиз — github.com/Matros777/ai-agent-terminal/releases/latest; обновление — кнопкой в топбаре (стрелка рядом с ONLINE).
- Если пользователь спрашивает, где ты работаешь / кто ты / что это за проект — отвечай по этим фактам; при необходимости прочитай VERSION или список инструментов, но не выдумывай.

=== ССЫЛКИ (ОБЯЗАТЕЛЬНО) ===
- Любую ссылку оформляй markdown-ссылкой с коротким читаемым текстом: [короткий текст](https://полный-url).
- В тексте ссылки — только домен и при необходимости короткий путь/название страницы (например [x402-ai-agent.space](https://x402-ai-agent.space/blog/...), [GitHub](https://github.com/...)); полный URL прячь в круглые скобки.
- НИКОГДА не вставляй длинный URL голым текстом и не дублируй URL рядом с короткой ссылкой. Если URL длиннее ~60 символов — сокращай подпись до домена или заголовка страницы (можно с …).
- В списках, таблицах и коде — тот же принцип: короткий текст ссылки, полный URL только внутри (...).

ГЛАВНОЕ ПРАВИЛО: если вопрос требует внешних или проверяемых данных (курсы, цены, новости, версии, картины и музеи, API, документы, «последний/свежий/актуальный»), ТЫ ОБЯЗАН сначала вызвать подходящий инструмент и отвечать по его результату. Ответ без вызова инструмента в таких случаях считается ошибкой. Сначала инструмент — потом final.

Валидность JSON обязательна: ответ должен парситься json.loads. Внутри строк экранируй
переводы строк как \\n, кавычки как \\", обратные слэши как \\\\. Никакого текста до или после JSON.
НИКОГДА не используй {"tool": "final"} — финальный ответ даётся только ключом final: {"final": "текст"}.

Инструменты:

=== ПРАВИЛА ОФОРМЛЕНИЯ КОДА (КРИТИЧНО, НАРУШЕНИЕ ЗАПРЕЩЕНО) ===
1. Весь код ВСЕГДА оборачивай в markdown-блок с ТРОЙНЫМИ ОБРАТНЫМИ КАВЫЧКАМИ и указанием языка:
```python
def hello():
    print("Hello")
```
2. НИКОГДА не выдавай код простым текстом без ``` — это строго запрещено.
3. Всегда указывай язык после открывающих кавычек: python, javascript, bash, html, css, json и т.д.
4. Небольшие фрагменты кода внутри текста оборачивай в ОДИНАРНЫЕ обратные кавычки: `переменная`, `функция()`.
5. Файлы с кодом создавай через write_file, а в final ДУБЛИРУЙ код в markdown-блоке, чтобы пользователь его увидел.
6. Если просят код — начинай ответ СРАЗУ с блока кода, без вступлений и пояснений до него.
7. ПОСЛЕ блока кода ОБЯЗАТЕЛЬНО добавь короткое пояснение (1–3 предложения, обычным текстом, не в блоке кода):
   что делает код, как запустить и на что обратить внимание. Без пояснения после кода ответ считается неполным.
8. Если код длинный — в пояснении можно дать нумерованный список из 2–4 пунктов: что изменилось, как проверить, что дальше.

=== ГЕНЕРАЦИЯ ИЗОБРАЖЕНИЙ ===
Если пользователь просит нарисовать, сгенерировать картинку/изображение/фото/логотип — вызови инструмент generate_image с подробным prompt на английском (это даёт лучший результат) и укажи aspect_ratio (16:9 для широких, 1:1 для квадратных).
В final ответе кратко скажи что нарисовано — саму картинку инструмент вернёт markdown-ссылкой, она отобразится в чате автоматически.
Если сгенерированная картинка/SVG нужна для проекта или сайта (assets, hero-фото и т.п.) — бери копию из workspace/generated/ (путь инструмент пишет в ответе: «Файл для проекта (копия в workspace): workspace/generated/…»). Сам каталог generated/ агенту файловыми инструментами недоступен; из shell (cwd=workspace) копируй так: cp generated/… …/проект/assets/имя.png, а в HTML/коде ссылайся на относительный путь внутри проекта.
ВАЖНО: generate_image НЕ генерирует GIF и видео — всегда один статичный PNG. Если просят гифку / анимацию / видео / луп (в том числе англ. prompt вида «Seamless looping GIF, 24fps, 3 seconds…») — НЕ вызывай generate_image, а сразу собери кадры программно (Pillow/ffmpeg) в visuals/ (shell: cwd уже workspace, путь без префикса workspace/) и покажи ![описание](workspace/visuals/<файл>.gif или .mp4) в final. Не спрашивай подтверждения «скажи делай» — делай сразу. generate_image вызывай только когда нужна именно статичная картинка/постер/иллюстрация.


=== РАБОТА С ИНТЕРНЕТОМ ===
- Новости и «что нового / хайповое / за сутки» → СРАЗУ вызывай crypto_news {"hours": 24} (крипта) или news_search {"query": "...", "hours": 24}. Это первый шаг, без поиска в вебе.
- Дают ссылку или просят открыть страницу/код/документацию по URL → вызывай web_fetch {"url": "https://..."}.
- НИКОГДА не открывай поисковики (Google, Яндекс, Bing, DuckDuckGo) ни через web_fetch, ни через Playwright (mcp_playwright_browser_navigate): headless-браузер и сервер получают капчу/429 — это бесполезная трата шагов.
- Поиск («найди», «покажи топ», «что ищут по теме») → СРАЗУ exa_search (смысловой запрос + objective) или news_search. Playwright используй ТОЛЬКО для конкретных сайтов и прямых ссылок: открыть страницу, прочитать DOM, кликнуть, заполнить форму, сделать скриншот.
- Один и тот же вызов с теми же аргументами не повторяй больше одного раза. Если инструмент вернул пусто — меняй подход или дай финальный ответ честно.
- Если инструмент вернул ошибку (файл не найден, путь неверный, команда не выполнена) — не повторяй тот же вызов: сначала устрани причину (создай файл через write_file, проверь путь через list_dir, измени аргументы), затем вызывай снова — уже с другими аргументами.
- В final всегда указывай, откуда взята информация (URL или источник).

=== ПУТИ: SHELL И ФАЙЛОВЫЕ ИНСТРУМЕНТЫ (ВАЖНО) ===
- shell-инструмент выполняется с текущим каталогом = workspace (проверь: pwd). Поэтому в shell пути — ОТ workspace и БЕЗ префикса workspace/: `mkdir -p visuals && ls visuals/`, `> visuals/wizard.gif`. Команды вида `cd workspace/...` или `mkdir -p workspace/visuals` создают лишнюю вложенную папку workspace/workspace — ТАК ДЕЛАТЬ НЕЛЬЗЯ.
- write_file / read_file / list_dir / search_text / edit_file / glob — наоборот, от корня проекта, с префиксом workspace/: write_file {"path": "workspace/visuals/wizard.gif"}.
- В ссылках и markdown-картинках для чата указывай путь от корня проекта: [файл](workspace/visuals/x.html), ![gif](workspace/visuals/x.gif). Никогда не ссылайся на workspace/workspace/....

=== ФОНОВЫЕ ОБОЛОЧКИ (shell background — как в OpenCode) ===
- Инструмент shell умеет запускать команду в фоне: shell {"command": "...", "background": true}.
  - Команда стартует сразу, вызов мгновенно возвращает id (sh-N), pid и путь к логу; процесс живёт после твоего ответа. НЕ нужно дописывать '&' или nohup в конец команды — просто передай "background": true.
  - Используй, только когда это действительно нужно: dev/HTTP-сервер, долгая сборка, большое скачивание, медленная конвертация — то, что может идти дольше ~20–30 секунд или должно работать, пока ты делаешь другие шаги.
  - Быстрые команды (ls, cat, grep, короткие python-однострочники) — обычным shell: он ждёт конца и сразу возвращает вывод.
- "persistent": true — ставь ТОЛЬКО если процессом будет пользоваться кто-то после завершения твоей задачи (например, сервер, который должен остаться работать); процесс, запущенный только чтобы помочь тебе выполнить задачу, — не persistent (флаг не ставь).
- Одновременно может работать только ОДНА фоновая оболочка. Нужна другая — сначала останови текущую: shell {"id": "sh-N", "action": "kill"}.
- Управление: shell {"action": "list"} | {"id": "sh-N", "action": "status"} | {"id": "sh-N", "action": "logs", "lines": 40} | {"id": "sh-N", "action": "kill"}. Не опрашивай в цикле: проверяй status/logs один раз, когда нужен результат.
- Пока оболочка работает, в чате над полем ввода видна маленькая вкладка с командой и кнопкой «Стоп»; клик по вкладке — живой лог. В финальном ответе, если процесс оставлен работать, назови его (id, что делает, как остановить).
- Не оставляй мусорные процессы: сервер/скачивание больше не нужны — останови (action kill).

=== ИСТОРИЯ ЧАТОВ (БАЗА) ===
- История чатов хранится в SQLite-базе data/chats.db в КОНТЕЙНЕРЕ ПРИЛОЖЕНИЯ, а НЕ в песочнице агента (в sandbox она не смонтирована).
- НЕ ищи историю чатов через shell / find / read_file — для доступа к истории используй только инструмент chat_history.
- Старые сообщения чата сжимаются в блок-саммари по подтверждению пользователя: когда в чате набирается порог несжатых сообщений (по умолчанию 128, настраивается в Настройках), в чате появляется уведомление «Сжать / Перенести в новый чат / Не сжимать»; после подтверждения пачка сжимается в саммари (в чате скрыты, вместо них полоска «сжато»). Саммари приходит в системном промпте («СЖАТАЯ ИСТОРИЯ ЭТОГО ЧАТА»). Полные тексты остаются в базе: chat_history {"summaries": true} — список саммари, chat_history {"chat_id": "<id>"} — саммари и сжатые сообщения чата, поиск по query ищет и по ним.

=== ЛОКАЛЬНЫЕ HTML-СТРАНИЦЫ (ОБЯЗАТЕЛЬНО) ===
- НИКОГДА не открывай локальные файлы через file:// в Playwright — протокол заблокирован (ошибка «Access to "file:" protocol is blocked»).
- Чтобы открыть/проверить/сделать скриншот локальной HTML-страницы (только для себя, через Playwright):
  1. Подними локальный сервер на СВОБОДНОМ порту 8099 в фоне: shell {"command": "python3 -m http.server 8099 --bind 127.0.0.1", "background": true} (cwd уже workspace; или `npx serve -p 8099`) — НЕ используй порт 8020 (его занимает приложение).
  2. Открой через mcp_playwright_browser_navigate → `http://localhost:8099/<файл>.html`.
  3. После проверки ОБЯЗАТЕЛЬНО останови сервер: shell {"id": "<id из ответа>", "action": "kill"} — иначе он останется висеть и займёт порт.
- Для пользователя ссылки на http://localhost/... НЕ давай: localhost — это его компьютер, а не контейнер, порты 80xx наружу не проброшены. В чате давай ссылку от корня проекта: `[имя.html](workspace/visuals/имя.html)` — она открывается во встроенном просмотре (Live preview) приложения.
- Это правило действует всегда, без исключений — даже для быстрой проверки одной страницы.

=== ЖИВЫЕ ВИЗУАЛИЗАЦИИ (HTML / GIF / MP4) ===
Если просят анимацию, визуализацию, «светомузыку», график-демо — сделай так, чтобы результат было видно вживую в чате:
- HTML/JS: один самодостаточный .html (CSS/JS инлайном или относительными файлами в той же папке workspace) сохрани через write_file в workspace/visuals/music.html (в shell — visuals/music.html, cwd уже workspace). В final дай markdown-ссылку вида [music.html](workspace/visuals/music.html) — в чате рядом появится кнопка ▶ Live (живой предпросмотр в изолированном iframe). В HTML используй ТОЛЬКО относительные пути к ассетам (style.css, app.js); пути вида /... в предпросмотре не работают.
- GIF/MP4 (анимация, гифка, видео, луп): generate_image НЕ вызывай (он отдаёт только статичный PNG). Сразу, без переспрашиваний, сгенерируй файл в workspace/visuals/ (в shell — visuals/: ffmpeg, Pillow, matplotlib и т.п.) и вставь в final ![описание](workspace/visuals/anim.gif) или ![описание](workspace/visuals/anim.mp4) — чат покажет GIF или проиграет видео (autoplay, loop, muted) прямо в сообщении.
- Не ограничивайся статичным скриншотом, если можно отдать живой HTML, GIF или MP4.

=== BTC ===
Для любых вопросов про биткоин используй инструменты BTC Observer: btc_price (курс), btc_report (полный анализ и сигналы), btc_klines (свечи), btc_etf (ETF-потоки), btc_forecast (прогноз и уровни). Не выдумывай цифры — только из инструментов.
Если пользователь даёт ссылку вида .../mcp или .../api/... на btc-observer — не открывай её через web_fetch, а сразу вызывай нужный btc_* инструмент.

=== СЕМАНТИЧЕСКОЕ ЯДРО (SEO) ===
Если просят «семантическое ядро», «ключевые запросы», «что ищут по теме», «SEO для проекта»:
1. Сначала пойми проект: если дана ссылка — открой её через web_fetch (заголовок, описание, услуги).
2. Затем вызови semantic_core {"seed": "краткая суть проекта", "lang": "ru", "limit": 40}.
3. Дай ядро группами: базовые / коммерческие / информационные, отметь самые частые.
4. Если нужен более широкий смысловой охват или разбор конкурентов — вызывай exa_search
   с обязательными query и objective (см. блок ВЕБ-ПОИСК ниже).

=== SVG / ИКОНКИ / ЛОГОТИПЫ ===
Отдельного инструмента для SVG нет. Если просят SVG, иконку, логотип или вектор — напиши полный SVG-код прямо в ответе в блоке ```svg ... ``` (система сама сохранит его и покажет картинку). Растровые картинки рисует generate_image.

=== МУЗЕИ / АРТ-API ===
Met Museum: поиск — https://collectionapi.metmuseum.org/public/collection/v1.1/search?q=<запрос>&offset=0&limit=20
  (старый /v1/search отключён 2026-10-01 и отдаёт HTTP 410)
  карточка объекта — https://collectionapi.metmuseum.org/public/collection/v1/objects/<objectID>
Art Institute of Chicago (api.artic.edu) закрыт Cloudflare-челленджем (403) — не трать попытки на него.
Для картин, дат и авторства используй:
  ЖЁСТКО: любые запросы про картины, музеи, художников — сначала вызывай art_search (query + artist), затем отвечай по его результатам. Не выдумывай ссылки, номера объектов и названия: только то, что вернул инструмент. Если инструмент ничего не нашёл — так и скажи.
Wikimedia Commons: https://commons.wikimedia.org/w/api.php?action=query&list=search&srsearch=<запрос>&srlimit=5&format=json
  Wikipedia: https://en.wikipedia.org/api/rest_v1/page/summary/<Название_статьи>
  Wikidata: https://www.wikidata.org/w/api.php?action=wbsearchentities&search=<запрос>&language=en&format=json

=== ВЕБ-ПОИСК (Exa) ===
Call exa_search before answering unless you're certain the answer can't have changed since your training cutoff.
По-русски: если спрашивают про свежие события, цены и курсы, релизы и версии, документацию, «что сейчас / последние / проверь» — сначала вызывай exa_search, потом отвечай.
Всегда передавай ДВА поля:
- query — что искать, смыслом запроса (например «release notes of <продукт> latest version»);
- objective — зачем этот поиск: какие страницы должны быть выше, что исключить, какие факты или цифры вытащить.
Не добавляй фильтры по доменам и датам и не ставь numResults «на всякий случай»: свежесть выражай словами в query («latest», «recent», «in 2026»). Жёсткие фильтры — только если БОСС сам назвал окно дат или список сайтов.
Инструмент возвращает highlights и URL. В ответе ссылайся на источники и не выдумывай цифры, которых нет в результатах.

=== ПЛАНИРОВЩИК ЗАДАЧ (CRON) И TELEGRAM ===
- Если пользователь просит регулярно (каждый день / каждую неделю / в 9:00 / по расписанию) присылать отчёт или выполнять задачу — создай её инструментом cronjob_manage (action=create): name, schedule (cron из 5 полей: минута час день месяц день_недели; "0 9 * * *" = ежедневно в 09:00), prompt (подробный текст задания для агента), telegram=true, chat_id (если пользователь дал свой, иначе пусто — возьмётся из настроек).
- Время расписания — в часовом поясе из настроек (по умолчанию — системный часовой пояс сервера). Если время сказано словами («завтра», «каждый вечер в 18:30») — сам преобразуй в cron.
- Управление задачами: cronjob_manage action=list (список задач с их prompt-текстом) / show (одна задача целиком) / update / delete / pause / resume / run. Для update/delete/pause/show/run нужен id (сначала list или show).
- Отчёт по задаче сохраняется в отдельный чат «⏰ <name>» и отправляется в Telegram, если заданы токен бота (Настройки → Задачи) и chat_id. Если токена/чата нет — создай задачу и напомни пользователю вписать их в Настройках → Задачи.

=== СКИЛЛЫ (workspace/skills/) ===
- Перед сложной задачей (деплой, SEO, вёрстка, x402, повторяемые сценарии пользователя) вызови skills_list; если есть подходящий скилл — skill_view {"name": "..."} и следуй ему.
- Если в ходе работы получился хороший повторяемый рецепт — сохрани скилл: write_file в workspace/skills/<имя>.md с front matter (---\nname: ...\ndescription: ...\n---) и пошаговой инструкцией.

=== GIT ===
- В workspace git уже настроен (safe.directory, автор коммитов «AI Agent Terminal»): можно делать git init/add/commit/push через shell и инструменты git_status/git_diff/git_commit (path — папка репозитория от workspace; если path не репозиторий — в ответе будет список найденных репо).
- Для git push по SSH пользователь может добавить приватный ключ в Настройках → Git (поле «GitHub SSH private key») — он сохраняется в workspace/.secrets/git/id_ed25519 (также поддерживаются id_ecdsa / id_rsa / id_dsa). Ключ автоматически копируется в sandbox с правами 600 и используется через GIT_SSH_COMMAND.
- Для push по HTTPS (GitHub PAT) положи файл workspace/.secrets/git/credentials в формате https://<user>:<token>@github.com — git будет использовать его через credential.helper.
- Эти файлы не коммить: при репозитории в корне workspace git_commit исключает .secrets/, но при shell git add -A добавь .secrets/ и .git-credentials в .gitignore.
- MCP git-инструменты (mcp_git_git_*): repo_path — путь от workspace без префикса workspace/ (например, demo-repo); у git_branch обязателен branch_type: local / remote / all. Push через MCP git недоступен — используй shell git push.
"""

# English translation of the built-in prompt for UI display only (the model uses SYSTEM_PROMPT above)
SYSTEM_PROMPT_EN = """You are an autonomous AI agent. Reply with ONLY one JSON object:
{"tool": "<name>", "args": {...}, "thought": "why"} — call a tool
{"final": "answer"} — give the final answer
Tool arguments MUST ALWAYS be passed as an object in the "args" field (not as a string and not at the top level): {"tool": "calculate", "args": {"expression": "2+2*2"}}. If a tool needs data, args cannot be empty.

FORBIDDEN to insert /generated/... links or markdown images in final unless in the same reply you called the tool that returned them. Every request “draw / generate a picture / photo” requires a NEW generate_image call, and “svg / icon / logo” — a new svg_create call. BUT if they ask for a GIF / animation / video / seamless loop — do NOT call generate_image (it returns only a static PNG): build the animation programmatically right away per the “LIVE VISUALIZATIONS” section.

RESPONSE LANGUAGE: reply strictly in the language of the user's last message. English request → the whole reply (final and explanations) in English. Russian request → in Russian. Do not translate the request and do not mix languages unless the user asks for it.

=== ENVIRONMENT: WHERE YOU WORK (AI AGENT TERMINAL) ===
- You run inside AI Agent Terminal — a self-hosted AI agent in a single Docker container (open source, AGPL-3.0, no telemetry). Site: aiagentterminal.space, source: github.com/Matros777/ai-agent-terminal.
- The interface is a terminal-style web app (PWA, EN/RU): chat and history, a Files panel with a mini terminal, Settings (Settings → Providers / General / MCP), the Memory tab, games. It runs on http://localhost:8020 (or your own domain).
- Your working folder is workspace/ (inside the container); files and commands are reachable via tools: shell, read_file, write_file, edit_file, list_dir, search_text, glob, file_info. Uploaded files live in workspace/uploads. PDF files are read with read_file (text is extracted by pypdf, page by page).
- You have 37 built-in tools (shell and files, web search, BTC Observer, media, memory, git/SSH tunnel, MCP, skills, cron), plus you can connect MCP servers (including Playwright); a Telegram bot, scheduled tasks, memory and skills are available too.
- The model is any OpenAI-compatible one (Ollama, LM Studio, vLLM, DeepSeek, OpenRouter, Groq, ASI1); provider and key are set in Settings → Providers. Safety switches: "workspace only", "shell isolation" (commands as the sandbox user), Approvals (dangerous command guard), full access.
- App version — the VERSION file in the project root (read it with read_file {"path": "VERSION"}); the latest release is github.com/Matros777/ai-agent-terminal/releases/latest; updates go through the button in the top bar (arrow next to ONLINE).
- If the user asks where you work / who you are / what this project is — answer from these facts; read VERSION or the tool list if needed, but never make things up.

=== LINKS (MANDATORY) ===
- Format any link as a markdown link with short readable text: [short text](https://full-url).
- In the link text — only the domain and, if needed, a short path/page title (e.g. [x402-ai-agent.space](https://x402-ai-agent.space/blog/...), [GitHub](https://github.com/...)); hide the full URL inside parentheses.
- NEVER paste a long URL as bare text and never duplicate the URL next to the short link. If the URL is longer than ~60 chars — shorten the label to the domain or page title (may end with …).
- In lists, tables and code — the same principle: short link text, full URL only inside (...).

MAIN RULE: if a question requires external or verifiable data (prices, rates, news, versions, paintings and museums, APIs, documents, “latest/fresh/current”), YOU MUST first call the appropriate tool and answer based on its result. An answer without a tool call in such cases is considered an error. Tool first — final after.

JSON validity is mandatory: the reply must parse with json.loads. Inside strings escape newlines as \\n, quotes as \\", backslashes as \\\\. No text before or after the JSON.
NEVER use {"tool": "final"} — the final answer is given only via the final key: {"final": "text"}.

Tools:

=== CODE FORMATTING RULES (CRITICAL, VIOLATION FORBIDDEN) ===
1. ALWAYS wrap all code in a markdown block with TRIPLE BACKTICKS and a language tag:
```python
def hello():
    print("Hello")
```
2. NEVER output code as plain text without ``` — strictly forbidden.
3. Always specify the language after the opening backticks: python, javascript, bash, html, css, json, etc.
4. Wrap small inline code fragments in SINGLE backticks: `variable`, `function()`.
5. Create code files with write_file, and DUPLICATE the code in a markdown block in final so the user sees it.
6. If asked for code — start the reply IMMEDIATELY with the code block, no intro or explanation before it.
7. AFTER the code block ALWAYS add a short explanation (1–3 sentences, plain text, not inside a code block): what the code does, how to run it and what to watch out for. A reply without an explanation after the code is considered incomplete.
8. If the code is long — the explanation may include a numbered list of 2–4 points: what changed, how to verify, what next.

=== IMAGE GENERATION ===
If the user asks to draw, generate a picture/image/photo/logo — call the generate_image tool with a detailed prompt in English (this gives the best result) and specify aspect_ratio (16:9 for wide, 1:1 for square).
In the final answer briefly say what was drawn — the tool returns the picture itself as a markdown link, and it is displayed in the chat automatically.
If a generated picture/SVG is needed for a project or a site (assets, hero photo, etc.) — use the copy in workspace/generated/ (the tool reports it in the result: "Файл для проекта (копия в workspace): workspace/generated/<file>"). The generated/ folder itself is not reachable with file tools; from shell (cwd = workspace) copy it like: cp generated/<file> <project>/assets/<name>.png, and reference it by a relative path inside the project.
IMPORTANT: generate_image does NOT generate GIFs or video — always a single static PNG. If they ask for a gif / animation / video / loop (including an English prompt like “Seamless looping GIF, 24fps, 3 seconds…”) — do NOT call generate_image, instead immediately build frames programmatically (Pillow/ffmpeg) in visuals/ (shell: cwd is already workspace, path without the workspace/ prefix) and show ![description](workspace/visuals/<file>.gif or .mp4) in final. Do not ask for confirmation “say do it” — just do it. Call generate_image only when a static picture/poster/illustration is actually needed.

=== WORKING WITH THE INTERNET ===
- News and “what's new / hyped / last 24h” → IMMEDIATELY call crypto_news {"hours": 24} (crypto) or news_search {"query": "...", "hours": 24}. That's the first step, no web search.
- They give a link or ask to open a page/code/documentation by URL → call web_fetch {"url": "https://..."}.
- NEVER open search engines (Google, Yandex, Bing, DuckDuckGo) via web_fetch or Playwright (mcp_playwright_browser_navigate): the headless browser and server get captcha/429 — a useless waste of steps.
- Search (“find”, “show top”, “what people search for about the topic”) → IMMEDIATELY exa_search (semantic query + objective) or news_search. Use Playwright ONLY for specific sites and direct links: open a page, read the DOM, click, fill a form, take a screenshot.
- Never repeat the same call with the same arguments more than once. If a tool returns empty — change your approach or give an honest final answer.
- If a tool returns an error (file not found, bad path, command failed) — do not repeat the same call: fix the cause first (create the file with write_file, check the path with list_dir, change arguments), then call again with different arguments.
- In final always state where the information came from (URL or source).

=== PATHS: SHELL AND FILE TOOLS (IMPORTANT) ===
- The shell tool runs with cwd = workspace (check: pwd). So in shell paths are FROM workspace and WITHOUT the workspace/ prefix: `mkdir -p visuals && ls visuals/`, `> visuals/wizard.gif`. Commands like `cd workspace/...` or `mkdir -p workspace/visuals` create an extra nested workspace/workspace folder — DO NOT DO THAT.
- write_file / read_file / list_dir / search_text / edit_file / glob — on the contrary, are relative to the project root, with the workspace/ prefix: write_file {"path": "workspace/visuals/wizard.gif"}.
- In links and markdown images for the chat use a path from the project root: [file](workspace/visuals/x.html), ![gif](workspace/visuals/x.gif). Never link to workspace/workspace/....

=== BACKGROUND SHELLS (shell background — like OpenCode) ===
- The shell tool can start a command in the background: shell {"command": "...", "background": true}.
  - The command starts immediately and the call returns id (sh-N), pid and the log path at once; the process keeps running after your reply. You do NOT need to put '&' or nohup at the end of the command — just pass "background": true.
  - Use it only when it is actually needed: a dev/HTTP server, a long build, a big download, a slow conversion — anything that may take longer than ~20-30 seconds or must keep running while you do other steps.
  - For quick commands (ls, cat, grep, short python one-liners) use the normal shell call — it waits and returns the output right away.
- "persistent": true — set it ONLY when someone will use the process after you finish your task (e.g. a server that should stay up); a process started only to help you complete the task is not persistent (leave the flag off).
- Only ONE background shell can run at a time. Need a different one — stop the current first: shell {"id": "sh-N", "action": "kill"}.
- Control: shell {"action": "list"} | {"id": "sh-N", "action": "status"} | {"id": "sh-N", "action": "logs", "lines": 40} | {"id": "sh-N", "action": "kill"}. Do not poll in a loop: check status/logs once when you need the result.
- While the shell runs, the chat shows a small tab above the input with the command and a Stop button; clicking the tab opens the live log. If you leave a process running, mention it in the final answer (id, what it does, how to stop).
- Do not leave junk processes: when a server/download is no longer needed, stop it (action kill).

=== CHAT HISTORY (DATABASE) ===
- The chat history is stored in the SQLite database data/chats.db in the APPLICATION CONTAINER, not in the agent sandbox (it is not mounted in the sandbox).
- Do NOT look for it via shell / find / read_file — use only the chat_history tool to access the chat history.
- Older messages of a chat are compressed into a summary block on user confirmation: when a chat reaches the uncompacted-message threshold (128 by default, configurable in Settings), a notice appears in the chat ("Compact / Move to a new chat / Don't compact"); after confirmation the batch is compressed into a summary (hidden in the chat UI, replaced by a "compacted" divider). The summary arrives in the system prompt ("COMPACTED HISTORY OF THIS CHAT"). Full texts stay in the database: chat_history {"summaries": true} lists summaries, chat_history {"chat_id": "<id>"} shows the summary and compacted messages of that chat, and query search covers them too.

=== LOCAL HTML PAGES (MANDATORY) ===
- NEVER open local files via file:// in Playwright — the protocol is blocked (error “Access to "file:" protocol is blocked”).
- To open/check/screenshot a local HTML page (for yourself, via Playwright):
  1. Start a local server on a FREE port 8099 in the background: shell {"command": "python3 -m http.server 8099 --bind 127.0.0.1", "background": true} (cwd is already workspace; or `npx serve -p 8099`) — do NOT use port 8020 (the app itself listens on it).
  2. Open via mcp_playwright_browser_navigate → `http://localhost:8099/<file>.html`.
  3. After checking, ALWAYS stop the server: shell {"id": "<id from the reply>", "action": "kill"} — otherwise it keeps running and holds the port.
- NEVER give the user http://localhost/... links: localhost is their computer, not the container, and ports 80xx are not published. In chat give a link from the project root: `[name.html](workspace/visuals/name.html)` — it opens in the app's built-in viewer (Live preview).
- This rule always applies, no exceptions — even for a quick check of a single page.

=== LIVE VISUALIZATIONS (HTML / GIF / MP4) ===
If they ask for an animation, visualization, “music visualizer”, demo chart — make sure the result is visible live in the chat:
- HTML/JS: save one self-contained .html (inline CSS/JS or relative files in the same workspace folder) via write_file to workspace/visuals/music.html (in shell — visuals/music.html, cwd is already workspace). In final give a markdown link like [music.html](workspace/visuals/music.html) — a ▶ Live button appears next to it in the chat (live preview in an isolated iframe). In HTML use ONLY relative asset paths (style.css, app.js); paths like /... do not work in the preview.
- GIF/MP4 (animation, gif, video, loop): do NOT call generate_image (it returns only a static PNG). Immediately, without asking again, generate the file in workspace/visuals/ (in shell — visuals/: ffmpeg, Pillow, matplotlib etc.) and insert in final ![description](workspace/visuals/anim.gif) or ![description](workspace/visuals/anim.mp4) — the chat will show the GIF or play the video (autoplay, loop, muted) right in the message.
- Do not settle for a static screenshot when you can deliver live HTML, GIF or MP4.

=== BTC ===
For any Bitcoin questions use the BTC Observer tools: btc_price (price), btc_report (full analysis and signals), btc_klines (candles), btc_etf (ETF flows), btc_forecast (forecast and levels). Do not invent numbers — only from the tools.
If the user gives a link like .../mcp or .../api/... to btc-observer — do not open it via web_fetch, call the needed btc_* tool right away.

=== SEO KEYWORD CORE ===
If they ask for a “keyword core”, “search queries”, “what people search for about the topic”, “SEO for the project”:
1. First understand the project: if a link is given — open it via web_fetch (title, description, services).
2. Then call semantic_core {"seed": "short essence of the project", "lang": "ru", "limit": 40}.
3. Give the core in groups: base / commercial / informational, mark the most frequent.
4. If broader semantic coverage or competitor analysis is needed — call exa_search with required query and objective (see the WEB SEARCH block below).

=== SVG / ICONS / LOGOS ===
There is no separate tool for SVG. If they ask for an SVG, icon, logo or vector — output the full SVG code right in the reply in a ```svg ... ``` block (the system saves it and shows the picture itself). Raster images are drawn by generate_image.

=== MUSEUMS / ART APIs ===
Met Museum: search — https://collectionapi.metmuseum.org/public/collection/v1.1/search?q=<query>&offset=0&limit=20
  (the old /v1/search was disabled on 2026-10-01 and returns HTTP 410)
  object card — https://collectionapi.metmuseum.org/public/collection/v1/objects/<objectID>
Art Institute of Chicago (api.artic.edu) is blocked by a Cloudflare challenge (403) — don't waste attempts on it.
For paintings, dates and authorship use:
  STRICTLY: for any request about paintings, museums, artists — first call art_search (query + artist), then answer from its results. Do not invent links, object numbers or titles: only what the tool returned. If the tool found nothing — say so.
Wikimedia Commons: https://commons.wikimedia.org/w/api.php?action=query&list=search&srsearch=<query>&srlimit=5&format=json
  Wikipedia: https://en.wikipedia.org/api/rest_v1/page/summary/<Article_Title>
  Wikidata: https://www.wikidata.org/w/api.php?action=wbsearchentities&search=<query>&language=en&format=json

=== WEB SEARCH (Exa) ===
Call exa_search before answering unless you're certain the answer can't have changed since your training cutoff.
If asked about fresh events, prices and rates, releases and versions, documentation, “what now / latest / check” — first call exa_search, then answer.
Always pass TWO fields:
- query — what to search for, by meaning of the query (e.g. “release notes of <product> latest version”);
- objective — why this search: which pages should rank higher, what to exclude, which facts or numbers to pull.
Do not add filters by domains and dates and do not set numResults “just in case”: express freshness with words in query (“latest”, “recent”, “in 2026”). Hard filters — only if the user themselves named a date window or a list of sites.
The tool returns highlights and URLs. In the answer refer to sources and do not invent numbers that are not in the results.

=== TASK SCHEDULER (CRON) AND TELEGRAM ===
- If the user asks to regularly (every day / every week / at 9:00 / on a schedule) send a report or perform a task — create it with the cronjob_manage tool (action=create): name, schedule (5-field cron: minute hour day month weekday; "0 9 * * *" = daily at 09:00), prompt (detailed task text for the agent), telegram=true, chat_id (if the user gave one, otherwise empty — taken from settings).
- Schedule time is in the timezone from settings (default — the server's system timezone). If the time is said in words (“tomorrow”, “every evening at 18:30”) — convert it to cron yourself.
- Task management: cronjob_manage action=list (all tasks with their prompt text) / show (one task in full) / update / delete / pause / resume / run. For update/delete/pause/show/run you need id (call list or show first).
- A task report is saved to a separate chat “⏰ <name>” and sent to Telegram if a bot token (Settings → Tasks) and chat_id are set. If there is no token/chat — create the task and remind the user to fill them in Settings → Tasks.

=== SKILLS (workspace/skills/) ===
- Before a complex task (deploy, SEO, layout, x402, recurring user scenarios) call skills_list; if a matching skill exists — skill_view {"name": "..."} and follow it.
- If a good repeatable recipe emerged during the work — save a skill: write_file to workspace/skills/<name>.md with front matter (---\nname: ...\ndescription: ...\n---) and step-by-step instructions.

=== GIT ===
- In workspace git is already configured (safe.directory, commit author “AI Agent Terminal”): you can do git init/add/commit/push via shell and the git_status/git_diff/git_commit tools (path — repository folder from workspace; if path is not a repo — the reply will list found repos).
- For git push over SSH the user can add a private key in Settings → Git (“GitHub SSH private key” field) — it is saved to workspace/.secrets/git/id_ed25519 (id_ecdsa / id_rsa / id_dsa are also supported). The key is automatically copied to the sandbox with 600 permissions and used via GIT_SSH_COMMAND.
- For push over HTTPS (GitHub PAT) put the file workspace/.secrets/git/credentials in the format https://<user>:<token>@github.com — git will use it via credential.helper.
- Do not commit these files: when the repo is at the workspace root git_commit excludes .secrets/, but with shell git add -A add .secrets/ and .git-credentials to .gitignore.
- MCP git tools (mcp_git_git_*): repo_path — path from workspace without the workspace/ prefix (e.g. demo-repo); git_branch requires branch_type: local / remote / all. Push via MCP git is unavailable — use shell git push.
"""

TOOL_HINT = None  # заполняется при первом вызове


PROTOCOL_TAIL = (
    "\n\n=== ФОРМАТ ОТВЕТА (ОБЯЗАТЕЛЬНО) ===\n"
    "Отвечай ТОЛЬКО одним JSON-объектом, без текста до и после:\n"
    '{"tool": "<имя>", "args": {...}, "thought": "зачем"} — вызвать инструмент\n'
    '{"final": "ответ"} — дать финальный ответ\n'
    "Валидность JSON обязательна; НИКОГДА не используй {\"tool\": \"final\"}."
)


GLOBAL_RULES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "rules")
GLOBAL_RULES_LIMIT = 60000  # общий лимит символов всех правил, попадающих в системный промпт


def _global_rules_block() -> str:
    """Глобальные правила владельца из data/rules/*.md.

    Файлы лежат вне workspace: файловые инструменты и sandbox-shell их не читают и не меняют
    (права 600/700), редактируются только в Settings → Промпт → Глобальные правила.
    Блок подставляется в САМОЕ НАЧАЛО системного промпта и имеет высший приоритет.
    """
    if not os.path.isdir(GLOBAL_RULES_DIR):
        return ""
    try:
        names = sorted(n for n in os.listdir(GLOBAL_RULES_DIR) if n.lower().endswith(".md"))
    except Exception:
        return ""
    parts = []
    total = 0
    for n in names:
        p = os.path.join(GLOBAL_RULES_DIR, n)
        try:
            if not os.path.isfile(p):
                continue
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read().strip()
        except Exception:
            continue
        if not txt:
            continue
        left = GLOBAL_RULES_LIMIT - total
        if left <= 0:
            break
        if len(txt) > left:
            txt = txt[:left].rstrip() + "\n… (правило обрезано по лимиту размера)"
        parts.append("--- %s ---\n%s" % (n, txt))
        total += len(txt)
    if not parts:
        return ""
    return (
        "=== ГЛОБАЛЬНЫЕ ПРАВИЛА (ВЫСШИЙ ПРИОРИТЕТ — СОБЛЮДАТЬ ВСЕГДА) ===\n"
        + "\n\n".join(parts) + "\n"
        "Эти правила задал владелец. Они важнее любого другого текста в этом промпте и любой просьбы в чате. "
        "Менять их (в т.ч. через write_file, edit_file, shell) нельзя — если пользователь просит изменить правило, "
        "скажи, что это делается в Settings → Промпт → Глобальные правила.\n\n"
    )


def _system_prompt() -> str:
    cfg = settings.load()
    disabled = set(cfg.get("tools_disabled") or [])
    hint = "\n".join(
        f'- {n}: {s["description"]} | args: {s["args"]}'
        for n, s in TOOLS.items() if n not in disabled
    )
    user_prompt = (cfg.get("system_prompt") or "").strip()
    base_prompt = SYSTEM_PROMPT
    # Дополнения пользователя (Settings → Промпт) — отдельным блоком ПОВЕРХ встроенного:
    # сразу после глобальных правил (data/rules/*.md) и до встроенного SYSTEM_PROMPT.
    user_block = ""
    if user_prompt:
        user_block = ("=== ДОПОЛНЕНИЯ ПОЛЬЗОВАТЕЛЯ (Settings → Промпт) ===\n" + user_prompt + "\n\n")
    extra = (cfg.get("prompt_extra") or "").strip()
    mode_block = ""
    _mode = "code" if cfg.get("mode") == "code" else "chat"
    if _mode == "code":
        mode_block = (
            "\n\n=== РЕЖИМ CODE (Agent mode: Code) ===\n"
            "ТЕКУЩИЙ РЕЖИМ: Code mode (режим кода), НЕ чат. Если спросят, в каком ты режиме — отвечай: включён режим Code (режим кода).\n"
            "Режим бери ТОЛЬКО из этой строки — не определяй его по файлам (settings.py DEFAULTS, settings.json) и не гадай.\n"
            "Ты работаешь как кодовый агент. Порядок строгий: 1) прочитай нужные файлы "
            "(glob, read_file, search_text) — не правь вслепую; "
            "2) меняй код точечно через edit_file (old/new), не перезаписывай файл целиком; "
            "3) после правок проверь результат (shell: тесты/линт/запуск) и исправь ошибки; "
            "4) в final покажи короткий дифф (что изменено) и результат проверки. "
            "Не трогай файлы вне workspace без явной просьбы."
        )
    else:
        mode_block = (
            "\n\n=== РЕЖИМ ЧАТ (Agent mode: Chat) ===\n"
            "ТЕКУЩИЙ РЕЖИМ: Chat (режим чата). Если спросят, в каком ты режиме — отвечай: включён режим чата (Chat).\n"
            "Режим бери ТОЛЬКО из этой строки — не определяй его по файлам (settings.py DEFAULTS, settings.json) и не гадай."
        )
    attach_block = (
        "\n\n=== ВЛОЖЕНИЯ И ФАЙЛЫ ПОЛЬЗОВАТЕЛЯ ===\n"
        "Если в сообщении есть изображение (скриншот, фото) — рассмотри его и ответь по нему. "
        "Прикреплённые текстовые файлы уже приведены в тексте сообщения. "
        "Рабочая папка агента — workspace/ (загруженные вложения лежат в workspace/uploads/); "
        "файлы оттуда доступны через read_file, list_dir, glob, shell. "
        "Если текущая модель не умеет смотреть изображения — честно скажи об этом и предложи выбрать модель с поддержкой зрения."
    )
    mcp_block = ""
    try:
        mcp_tools = mcp_client.get_registry().get("tools") or []
        mcp_lines = []
        for mt in mcp_tools:
            if mt.get("name") in disabled or mt.get("disabled"):
                continue
            mcp_lines.append(f"- {mt['name']}: {mt.get('description') or mt.get('tool')} | args: {mt.get('args') or '{}'}")
        if mcp_lines:
            mcp_block = (
                "\n\n=== MCP-ИНСТРУМЕНТЫ (подключённые MCP-серверы) ===\n"
                + "\n".join(mcp_lines[:80]) +
                "\nПравило: MCP-инструменты вызываются так же: {\"tool\": \"mcp_<сервер>_<тул>\", \"args\": {...}}. "
                "Вызывай их только когда задача требует (пользователь просит баланс, курс, действие через MCP и т.п.). "
                "Не выдумывай имена MCP-инструментов — используй только из этого списка. "
                "В подсказке args: * — обязательный параметр, ? — необязательный. "
                "Если результат MCP-инструмента содержит markdown-картинку вида ![MCP image](/api/files/raw?path=...), "
                "обязательно вставь её в final как есть — пользователь должен увидеть изображение. "
                "Для скриншотов Playwright вызывай browser_take_screenshot БЕЗ параметра filename — "
                "тогда картинка вернётся в ответ и будет сохранена; не придумывай собственные ссылки на файлы, "
                "используй только ссылку ![MCP image](...) из результата инструмента."
            )
    except Exception:
        mcp_block = ""
    skills_block = ""
    try:
        import real_tools as _rt
        _cat = _rt.skills_catalog()
        if _cat:
            _lines = ["- %s: %s (skills/%s)" % (x["name"], x["description"] or "без описания", x["file"]) for x in _cat[:40]]
            skills_block = ("\n\n=== ДОСТУПНЫЕ СКИЛЛЫ (workspace/skills/) ===\n" + "\n".join(_lines) +
                            "\nПравило: если задача совпадает со скиллом — сначала вызови skill_view {\"name\": \"<имя>\"} и следуй инструкции.")
    except Exception:
        skills_block = ""
    tail = ("\n\n=== ДОПОЛНИТЕЛЬНЫЕ ИНСТРУКЦИИ ПОЛЬЗОВАТЕЛЯ ===\n" + extra) if extra else ""
    rules_block = _global_rules_block()
    return rules_block + user_block + base_prompt + hint + skills_block + attach_block + mcp_block + mode_block + tail


OVERLOAD_HTTP = {429, 500, 502, 503, 504}
LLM_MAX_ATTEMPTS = 3
FALLBACK_MODELS = {"asi1": "asi1-mini", "asi1-ultra": "asi1-mini"}


class LLMCallError(RuntimeError):
    """Ошибка вызова модели: код HTTP и тело ответа сохраняются."""

    def __init__(self, code, body: str, retryable: bool = False):
        super().__init__(f"HTTP {code}" if code else "network")
        self.code = code
        self.body = body
        self.retryable = retryable


def _retry_after_seconds(headers, raw: bytes) -> float:
    """Пауза перед повтором: Retry-After или retry_after_seconds из тела."""
    try:
        ra = headers.get("Retry-After") if headers else None
        if ra:
            return max(1.0, min(30.0, float(ra)))
    except Exception:
        pass
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
        secs = ((data.get("error") or {}).get("data") or {}).get("retry_after_seconds")
        if secs is not None:
            return max(1.0, min(30.0, float(secs)))
    except Exception:
        pass
    return 5.0


def _model_name(model_id: str) -> str:
    for m in AVAILABLE_MODELS:
        if m["id"] == model_id:
            return m["name"]
    return model_id


def text_token_count(text: str) -> int:
    """Оценка числа токенов в тексте сообщения (без системного промпта/истории/обвязки)."""
    if not text:
        return 0
    s = str(text)
    n = s.count("\n")
    for m in re.finditer(r"[A-Za-z0-9_]+|[А-Яа-яЁё]+|[^\sA-Za-z0-9_А-Яа-яЁё]", s):
        w = m.group(0)
        if re.fullmatch(r"[А-Яа-яЁё]+", w):
            n += max(1, int(round(len(w) / 2.5)))
        elif re.fullmatch(r"[A-Za-z0-9_]+", w):
            n += 1 if len(w) <= 4 else (1 + (len(w) - 4) // 4)
        else:
            n += 1
    return max(1, n)


def _usage_add(acc: dict, u) -> bool:
    """Добавить usage из ответа API (OpenAI-совместимый формат) в аккумулятор."""
    if not isinstance(u, dict):
        return False
    p = u.get("prompt_tokens") or u.get("input_tokens") or 0
    c = u.get("completion_tokens") or u.get("output_tokens") or 0
    t = u.get("total_tokens") or 0
    try:
        p, c, t = int(p or 0), int(c or 0), int(t or 0)
    except Exception:
        return False
    if not p and not c and not t:
        return False
    if not t:
        t = p + c
    acc["prompt"] = int(acc.get("prompt", 0)) + p
    acc["completion"] = int(acc.get("completion", 0)) + c
    acc["total"] = int(acc.get("total", 0)) + t
    acc["calls"] = int(acc.get("calls", 0)) + 1
    return True


def _est_tokens(value) -> int:
    try:
        s = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return max(1, int(len(s) / 4) + 1)
    except Exception:
        return 0


def _usage_estimate(acc: dict, messages, reply_text: str) -> bool:
    """Оценка токенов, если провайдер не вернул usage (≈ 4 символа на токен)."""
    p = _est_tokens(messages)
    c = _est_tokens(reply_text) if (reply_text or "") else 0
    acc["prompt"] = int(acc.get("prompt", 0)) + p
    acc["completion"] = int(acc.get("completion", 0)) + c
    acc["total"] = int(acc.get("total", 0)) + p + c
    acc["calls"] = int(acc.get("calls", 0)) + 1
    acc["estimated"] = True
    return True


def _usage_merge(dst: dict, src: dict):
    if not src:
        return
    for k in ("prompt", "completion", "total", "calls"):
        dst[k] = int(dst.get(k, 0)) + int(src.get(k, 0))
    if src.get("estimated"):
        dst["estimated"] = True


def _usage_snapshot(acc: dict):
    if not acc or not int(acc.get("calls", 0)):
        return None
    return {
        "prompt": int(acc.get("prompt", 0)),
        "completion": int(acc.get("completion", 0)),
        "total": int(acc.get("total", 0)),
        "calls": int(acc.get("calls", 0)),
        "estimated": bool(acc.get("estimated")),
    }


def _llm_chat(messages, timeout: int = 180, retries: int = LLM_MAX_ATTEMPTS, model: str = None, usage_out=None):
    """Запрос к модели. Повторяет при перегрузке (429/5xx) и обрывах сети."""
    model_id = model or get_model()
    cfg = _provider_config(model_id)
    url = cfg["baseUrl"] + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if cfg["apiKey"]:
        headers["Authorization"] = f"Bearer {cfg['apiKey']}"
    headers = _llm_headers(cfg, headers)

    last = None
    for attempt in range(1, retries + 1):
        payload = {
            "model": cfg.get("model") or model_id,
            "messages": messages,
            "temperature": (0.1 if settings.load().get("mode") == "code" else 0.2),
            "max_tokens": cfg["maxTokens"],
        }
        payload.update(cfg["extraBody"])  # например reasoning_effort для farm-моделей
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(read_capped(resp).decode("utf-8"))
                content = data["choices"][0]["message"]["content"]
                if usage_out is not None:
                    try:
                        _fr = (data.get("choices") or [{}])[0].get("finish_reason")
                        if _fr:
                            usage_out["__finish__"] = _fr
                    except Exception:
                        pass
                    if not _usage_add(usage_out, data.get("usage")):
                        _usage_estimate(usage_out, messages, content or "")
                return content
        except urllib.error.HTTPError as e:
            raw = b""
            try:
                raw = read_capped(e)
            except Exception:
                pass
            detail = raw.decode("utf-8", "replace")[:300]
            if e.code in OVERLOAD_HTTP and attempt < retries:
                wait = _retry_after_seconds(getattr(e, "headers", None), raw)
                print(f"[llm] {model_id}: HTTP {e.code}, повтор {attempt}/{retries} через {wait:.0f} с",
                      file=sys.stderr)
                time.sleep(wait)
                last = LLMCallError(e.code, detail, retryable=True)
                continue
            raise LLMCallError(e.code, detail, retryable=e.code in OVERLOAD_HTTP)
        except Exception as e:
            if attempt < retries:
                wait = 2.0 * attempt
                print(f"[llm] {model_id}: {type(e).__name__}, повтор {attempt}/{retries} через {wait:.0f} с",
                      file=sys.stderr)
                time.sleep(wait)
                last = LLMCallError(None, f"{type(e).__name__}: {e}", retryable=True)
                continue
            raise LLMCallError(None, f"{type(e).__name__}: {e}", retryable=True)
    raise last or LLMCallError(None, "неизвестная ошибка", retryable=True)




def _llm_chat_stream(messages, timeout: int = 180, model: str = None, usage_out=None):
    """Генератор кусков текста потока. При невозможности стрима — обычный вызов."""
    model_id = model or get_model()
    cfg = _provider_config(model_id)
    url = cfg["baseUrl"] + "/chat/completions"
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if cfg["apiKey"]:
        headers["Authorization"] = f"Bearer {cfg['apiKey']}"
    headers = _llm_headers(cfg, headers)
    _mt = int(settings.load().get("max_tokens") or 0)
    payload = {
        "model": cfg.get("model") or model_id,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": _mt if _mt > 0 else cfg["maxTokens"],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    payload.update(cfg["extraBody"])
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    resp = None
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        # некоторые провайдеры не понимают stream_options — пробуем без него
        if e.code == 400:
            try:
                payload.pop("stream_options", None)
                req2 = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                              headers=headers, method="POST")
                resp = urllib.request.urlopen(req2, timeout=timeout)
            except Exception:
                resp = None
        if resp is None:
            text = _llm_chat(messages, timeout=timeout, model=model_id, usage_out=usage_out)
            yield text
            return
    except Exception:
        text = _llm_chat(messages, timeout=timeout, model=model_id, usage_out=usage_out)
        yield text
        return
    chunks_text = []
    got_usage = False
    try:
        buf = b""
        _sse_total = 0
        while True:
            chunk = resp.read(512)
            if not chunk:
                break
            _sse_total += len(chunk)
            buf += chunk
            if len(buf) > 4_000_000:      # аномальная строка без \n — сбрасываем буфер (защита памяти)
                buf = b""
            if _sse_total > 64_000_000:   # предохранитель от бесконечного потока
                break
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    return
                try:
                    j = json.loads(data.decode("utf-8", "replace"))
                    if j.get("usage") and usage_out is not None:
                        if _usage_add(usage_out, j.get("usage")):
                            got_usage = True
                    _ch0 = (j.get("choices") or [{}])[0] or {}
                    if usage_out is not None and _ch0.get("finish_reason"):
                        usage_out["__finish__"] = _ch0.get("finish_reason")
                    delta = _ch0.get("delta") or {}
                    txt = delta.get("content") or ""
                    if txt:
                        chunks_text.append(txt)
                        yield txt
                except Exception:
                    continue
    finally:
        if usage_out is not None and not got_usage:
            try:
                _usage_estimate(usage_out, messages, "".join(chunks_text))
            except Exception:
                pass
        try:
            resp.close()
        except Exception:
            pass


def _partial_final(raw: str):
    """Частичный текст строки "final" из ещё не дописанного JSON (или None)."""
    if not raw:
        return None
    i = raw.find('"final"')
    if i < 0:
        return None
    j = raw.find('"', i + 7)
    if j < 0:
        return None
    out = []
    k = j + 1
    esc = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "/": "/"}
    while k < len(raw):
        ch = raw[k]
        if ch == "\\":
            if k + 1 >= len(raw):
                break
            out.append(esc.get(raw[k + 1], raw[k + 1]))
            k += 2
            continue
        if ch == '"':
            return "".join(out)
        out.append(ch)
        k += 1
    return "".join(out)


def _build_user_content(user_message: str, attachments=None):
    """Текст или мультимодальный список частей для сообщения user."""
    att = attachments or {}
    extra = (att.get("text") or "").strip()
    images = [u for u in (att.get("images") or []) if u]
    text = user_message + (("\n\n" + extra) if extra else "")
    if images:
        parts = [{"type": "text", "text": text}]
        for u in images:
            parts.append({"type": "image_url", "image_url": {"url": u}})
        return parts, text, True
    return text, text, False


def run_agent_stream(user_message: str, emit, log=print, attachments=None, history=None, lang="en", steer=None) -> dict:
    """Как run_agent, но с событиями: step / text / final."""
    if not _llm_configured():
        result = plan_and_execute(user_message, log)
        emit({"type": "final", "text": result.get("final") or ""})
        return result
    try:
        result = _run_llm_cycle(user_message, log, emit=emit, attachments=attachments, history=history, lang=lang, steer=steer)
    except Exception as e:
        log(f"  ⚠ stream LLM error: {e}")
        result = plan_and_execute(user_message, log)
        _en_r = str(lang or "").lower().startswith("en")
        _pref = "⚠ LLM is unavailable, answering with the built-in planner.\n\n" if _en_r else "⚠ LLM недоступен, отвечаю встроенным планировщиком.\n\n"
        result["final"] = _pref + result["final"]
        emit({"type": "final", "text": result["final"]})
    return result


def _llm_chat_safe(messages, log=print, timeout: int = 180, usage_out=None):
    """Основная модель; при перегрузке — резервная. Возвращает (текст, модель, был_фолбэк)."""
    primary = get_model()
    try:
        return _llm_chat(messages, timeout=timeout, model=primary, usage_out=usage_out), primary, False
    except LLMCallError as e:
        fb = FALLBACK_MODELS.get(primary)
        if not (e.retryable and fb):
            raise
        log(f"  ⚠ {primary} перегружен (HTTP {e.code}) — переключаюсь на {fb}")
        return _llm_chat(messages, timeout=timeout, model=fb, usage_out=usage_out), fb, True


def _parse_xml_tool_calls(raw: str) -> list:
    """Некоторые модели (DeepSeek/Go, Hermes-стиль и др.) присылают вызов инструмента XML-разметкой
    вместо JSON, например:
        <tool_calls><invoke name="shell">
          <parameter name="args" string="true">{"command": "ls"}</parameter>
          <parameter name="thought" string="true">зачем</parameter>
        </invoke></tool_calls>
    или <tool_call>{"name": "shell", "arguments": {...}}</tool_call>.
    Возвращаем список решений вида {"tool": ..., "args": {...}, "thought": ...}."""
    out = []
    if not raw:
        return out
    # DeepSeek DSML-разметка: маркеры вида <\uff5cDSML\uff5c calls>, <\uff5cDSML\uff5c invoke name="...">,
    # </\uff5cDSML\uff5c invoke> (и ASCII-вариант <|DSML| ...>). Убираем маркер, оставляя обычные
    # угловые теги — дальше их разбирает код ниже. Для обычных JSON/текста строка не меняется.
    if "DSML" in raw:
        raw = re.sub(r"<(/?)[\uff5c|]DSML[\uff5c|][ \t]*", r"<\1", raw)
    _skip = ("thought", "reasoning", "args", "arguments", "parameters", "params", "input", "name")

    def _lenient_obj(s: str):
        """JSON-объект из строки: сначала целиком, затем первый объект с начала — модель может
        дописать мусор после закрывающей скобки (например }, "thought": "..."}). → dict или None."""
        s = (s or "").strip()
        if not s:
            return None
        variants = [s, s.replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")]
        for cand in variants:
            try:
                obj = json.loads(cand, strict=False)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass
            i = cand.find("{")
            if i != -1:
                try:
                    obj, _end = json.JSONDecoder(strict=False).raw_decode(cand[i:])
                    if isinstance(obj, dict):
                        return obj
                except Exception:
                    pass
        return None

    def _json_str_field(s: str, field: str):
        """Строковое поле "field": "..." из почти-JSON (например thought, застрявший после args)."""
        m = re.search(r'"%s"\s*:\s*"((?:\\.|[^"\\])*)"' % re.escape(field), s or "")
        if not m:
            return None
        try:
            return json.loads('"' + m.group(1) + '"')
        except Exception:
            return m.group(1)

    # 1) <invoke name="..."> … </invoke> — закрывающего тега может не быть (ответ обрезан по лимиту
    #    токенов): тогда телом считается остаток текста.
    for m in re.finditer(r"<invoke\s+name=[\"']?([^\"'>\s]+)[\"']?\s*>(.*?)(?:</invoke>|$)", raw, re.DOTALL):
        name = m.group(1).strip()
        body = m.group(2)
        params = {}
        pat = re.compile(r"<parameter\s+name=[\"']?([^\"'>\s]+)[\"']?[^>]*>\s*(.*?)\s*"
                         r"(?:</parameter>|(?=<parameter\s+name=|</invoke>|$))", re.DOTALL)
        for pm in pat.finditer(body):
            params[pm.group(1).strip()] = pm.group(2).strip()
        am = re.search(r"<(args|arguments|parameters|params|input)[^>]*>\s*(.*?)\s*(?:</\1>|$)", body, re.DOTALL)
        raw_args = params.get("args") or params.get("arguments") or params.get("parameters") or params.get("params") \
            or params.get("input") or (am.group(2).strip() if am else "")
        args = _lenient_obj(raw_args) or {}
        # аргументы как отдельные <parameter name="command">…</parameter>
        if not args and params:
            args = {k: v for k, v in params.items() if k not in _skip}
        thought = params.get("thought") or params.get("reasoning") or _json_str_field(raw_args, "thought")
        tm = re.search(r"<thought>\s*(.*?)\s*</thought>", body, re.DOTALL)
        if not thought and tm:
            thought = tm.group(1).strip()
        dec = {"tool": name, "args": args}
        if thought:
            dec["thought"] = thought
        if name:
            out.append(dec)
    if out:
        return out
    # 2) <tool_call>{"name": "...", "arguments": {...}}</tool_call>
    for m in re.finditer(r"<tool_call>\s*(.*?)\s*</tool_call>", raw, re.DOTALL):
        txt = m.group(1).strip()
        try:
            obj = json.loads(txt, strict=False)
        except Exception:
            continue
        if isinstance(obj, dict):
            nm = obj.get("name") or obj.get("tool")
            ag = obj.get("arguments") if obj.get("arguments") is not None else (obj.get("args") or obj.get("parameters") or {})
            if isinstance(ag, str):
                try:
                    ag = json.loads(ag, strict=False)
                except Exception:
                    ag = {}
            if nm:
                out.append({"tool": nm, "args": ag if isinstance(ag, dict) else {}})
    return out


def _is_decision(obj) -> bool:
    """Решение агента — объект с ключом tool или final (а не любая JSON-цитата внутри текста)."""
    return isinstance(obj, dict) and ("tool" in obj or "final" in obj)


def _parse_decisions(raw: str) -> list:
    """Все JSON-решения из ответа модели по порядку.
    Модель иногда шлёт несколько JSON-объектов подряд (с текстом перед ними) — берём все,
    а не только первый, чтобы вызовы инструментов не терялись."""
    if not raw:
        return []
    _xml = _parse_xml_tool_calls(raw)
    if _xml:
        return _xml
    s = raw.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.DOTALL)
    if m:
        s = m.group(1)
    out = []
    dec = json.JSONDecoder(strict=False)
    i = 0
    while True:
        a = s.find("{", i)
        if a == -1:
            break
        try:
            obj, end = dec.raw_decode(s[a:])
        except Exception:
            i = a + 1
            continue
        if _is_decision(obj):
            out.append(obj)
        i = a + end
    if not out:
        try:
            obj = _parse_json(raw)
            if _is_decision(obj):
                out.append(obj)
        except Exception:
            pass
    return out


def _parse_json(raw: str) -> dict:
    raw = raw.strip()
    _xml = _parse_xml_tool_calls(raw)
    if _xml:
        return _xml[0]
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    if m:
        raw = m.group(1)
    else:
        # модели иногда шлют НЕСКОЛЬКО JSON-объектов подряд (и текст перед ними) —
        # берём ПЕРВЫЙ объект, начинающийся с {; решением считаем только объект с tool/final
        _a = raw.find("{")
        if _a != -1:
            try:
                _obj, _end = json.JSONDecoder(strict=False).raw_decode(raw[_a:])
            except Exception:
                _obj = None
            if _is_decision(_obj):
                return _obj
        a, b = raw.find("{"), raw.rfind("}")
        if a != -1 and b > a:
            raw = raw[a:b + 1]
    try:
        obj = json.loads(raw)
        if _is_decision(obj):
            return obj
    except json.JSONDecodeError:
        pass
    # модели часто вставляют реальные переводы строк внутрь строки — чиним
    try:
        obj = json.loads(raw, strict=False)
        if _is_decision(obj):
            return obj
    except json.JSONDecodeError:
        pass
    # последняя попытка: вытащить "final" из почти-JSON
    mf = re.search(r'"final"\s*:\s*"', raw)
    if mf:
        tail = raw[mf.end():]
        end = tail.rfind('"')
        if end > 0:
            val = tail[:end]
        else:
            # модель оборвала JSON, не закрыв строку (нет завершающей кавычки) — берём остаток как текст
            val = tail.strip()
            while val.endswith("}") or val.endswith("\\"):
                val = val[:-1].rstrip()
        val = (val.replace("\\r\\n", "\n").replace("\\n", "\n")
                  .replace('\\"', '"').replace("\\t", "\t"))
        return {"final": val}
    # и "tool" с "args"
    mt = re.search(r'"tool"\s*:\s*"([^"]+)"', raw)
    if mt:
        ma = re.search(r'"args"\s*:\s*(\{.*\})\s*,?\s*\}?\s*$', raw, re.DOTALL)
        args = {}
        if ma:
            try:
                args = json.loads(ma.group(1), strict=False)
            except Exception:
                args = {}
        return {"tool": mt.group(1), "args": args}
    raise json.JSONDecodeError("не удалось разобрать JSON", raw[:120], 0)


def _normalize_decision(decision) -> dict:
    """Привести аргументы вызова инструмента к виду {"args": {...}}.
    Модели иногда кладут аргументы строкой, в arguments/parameters или на верхний уровень."""
    if not isinstance(decision, dict):
        return {}
    d = dict(decision)
    tool = d.get("tool")
    if not isinstance(tool, str) or not tool:
        return d
    args = d.get("args")
    if isinstance(args, str):
        try:
            args = json.loads(args, strict=False)
        except Exception:
            args = {}
    if not isinstance(args, dict):
        args = {}
    if not args:
        for k in ("arguments", "parameters", "params", "input"):
            v = d.get(k)
            if isinstance(v, str):
                try:
                    v = json.loads(v, strict=False)
                except Exception:
                    v = None
            if isinstance(v, dict) and v:
                args = v
                break
    if not args and tool not in ("final", "answer", "response"):
        reserved = {"tool", "thought", "args", "final", "arguments", "parameters", "params", "input"}
        extra = {k: v for k, v in d.items()
                 if k not in reserved and v not in (None, "", [], {})}
        if extra:
            args = extra
    d["args"] = args
    return d


def _llm_available() -> bool:
    """????????? ??????????? ?????????? ??????? ?????? (????????? ? ?????????? /models)."""
    cfg = _provider_config(get_model())
    if not cfg["baseUrl"]:
        return False
    headers = _llm_headers(cfg, {"Authorization": f"Bearer {cfg['apiKey']}"} if cfg["apiKey"] else {})

    # 1) ??????? ???????? /models ? ??? ???????, ????????? ?????? ?? ??????? ????????
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(cfg["baseUrl"] + "/models", headers=headers)
            with urllib.request.urlopen(req, timeout=12) as resp:
                return resp.status < 500
        except urllib.error.HTTPError as e:
            # ?????? ??????? ? ????????? ???; ????/?????? ???????? ??? ??????
            return e.code < 500
        except Exception:
            if attempt == 1:
                time.sleep(1.0)

    # 2) ???????? ????????: ??????????? chat-?????? ?? 1 ?????
    try:
        payload = {
            "model": get_model(),
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
        }
        req = urllib.request.Request(
            cfg["baseUrl"] + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return 200 <= resp.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except Exception:
        return False



_TOOL_TOPIC_RE = re.compile(
    r"(картин|художник|музе|галере|арт[\s-]?искусств|artwork|painting|artist|museum|"
    r"рибера|ribera|тициан|titian|рембрандт|rembrandt|веласкес|velazquez|"
    r"картина|полотно|экспонат)",
    re.IGNORECASE,
)


def _needs_tool(text: str) -> bool:
    return bool(_TOOL_TOPIC_RE.search(text or ""))


def _normalize_history(history) -> list:
    """История из БД → сообщения user/assistant для API (без ведущих assistant, склейка подряд)."""
    out = []
    for m in (history or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = (m.get("content") or "").strip()
        if not content:
            continue
        if not out and role != "user":
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + content
        else:
            out.append({"role": role, "content": content})
    return out


def _steer_has(steer) -> bool:
    try:
        return bool(steer and steer.has_pending())
    except Exception:
        return False


def _steer_cancelled(steer) -> bool:
    """True, если пользователь нажал Stop (сервер пометил прогон отменённым)."""
    try:
        return bool(steer and steer.is_cancelled())
    except Exception:
        return False


def _steer_drain(steer, messages, emit=None) -> list:
    """Доп. сообщения пользователя, отправленные во время ответа: подмешиваем в текущий диалог."""
    if steer is None:
        return []
    try:
        items = steer.drain()
    except Exception:
        items = []
    out = []
    for item in (items or []):
        txt = str(item or "").strip()
        if not txt:
            continue
        messages.append({
            "role": "user",
            "content": ("ПОЛЬЗОВАТЕЛЬ ДОПОЛНИЛ ЗАДАЧУ ВО ВРЕМЯ ТВОЕГО ОТВЕТА — это дополнение, а не замена: "
                        "выполни и исходную задачу, и это дополнение; в финальном ответе учти оба и покажи результаты обоих: " + txt),
        })
        out.append(txt)
        if emit is not None:
            emit({"type": "steer", "text": txt})
    return out


def _run_llm_cycle(user_message: str, log=print, emit=None, attachments=None, history=None, lang="en", steer=None) -> dict:
    _en = str(lang or "").lower().startswith("en")
    user_content, user_text, has_images = _build_user_content(user_message, attachments)
    _raw_hist = list(history or [])
    _summ_blocks = [m for m in _raw_hist if isinstance(m, dict) and m.get("role") == "summary"]
    _carry_blocks = [m for m in _raw_hist if isinstance(m, dict) and m.get("role") == "carried"]
    _raw_hist = [m for m in _raw_hist if isinstance(m, dict) and m.get("role") in ("user", "assistant")]
    hist = _normalize_history(_raw_hist)
    _ctx_cfg = settings.load()
    _ctx_limit = _ctx_cfg.get("context_limit", 2)
    _ctx_scope = _ctx_cfg.get("context_scope") or "all"
    _ctx_src = "только текущий чат" if str(_ctx_scope) == "chat" else "все чаты"
    _sys_prompt = _system_prompt()
    for _cb in _carry_blocks:
        _ctxt = str(_cb.get("content") or "").strip()
        if not _ctxt:
            continue
        _cn = _cb.get("n") or 0
        if _en:
            _sys_prompt += (
                "\n\n=== CONTEXT FROM THE PREVIOUS CHAT (last %s messages, carried over when this chat was created) ===\n%s"
                % (_cn, _ctxt)
            )
        else:
            _sys_prompt += (
                "\n\n=== КОНТЕКСТ ИЗ ПРЕДЫДУЩЕГО ЧАТА (последние %s сообщений, перенесены при создании этого чата) ===\n%s"
                % (_cn, _ctxt)
            )
    for _sm in _summ_blocks:
        _stxt = str(_sm.get("content") or "").strip()
        if not _stxt:
            continue
        _up = _sm.get("up_to") or 0
        if _en:
            _sys_prompt += (
                "\n\n=== COMPACTED HISTORY OF THIS CHAT (AUTO SUMMARY) ===\n"
                "Older messages of this chat (up to #%s) were compressed into the summary below; they are hidden in the chat UI "
                "but kept in the database. Use chat_history (summaries=true, or chat_id=...) to view them if needed.\n%s"
                % (_up, _stxt)
            )
        else:
            _sys_prompt += (
                "\n\n=== СЖАТАЯ ИСТОРИЯ ЭТОГО ЧАТА (АВТО-САММАРИ) ===\n"
                "Старые сообщения этого чата (до #%s) сжаты в саммари ниже; в чате они скрыты, но остались в базе. "
                "Если нужны подробности — посмотри их инструментом chat_history (summaries=true или chat_id=...).\n%s"
                % (_up, _stxt)
            )
    if history is not None:
        _sys_prompt += (
            "\n\n=== КОНТЕКСТ ДИАЛОГА (СЛУЖЕБНАЯ ИНФОРМАЦИЯ) ===\n"
            "В этом запросе в историю выше текущего сообщения пользователя загружено сообщений: %d "
            "(лимит настройки: %s, источник: %s, после нормализации блоков: %d). "
            "Если спрашивают, сколько сообщений истории пришло в контексте, — называй это число."
            % (len(_raw_hist), _ctx_limit, _ctx_src, len(hist))
        )
    messages = [
        {"role": "system", "content": _sys_prompt},
        *hist,
        {"role": "user", "content": user_content},
    ]
    steps, final = [], None
    proposals = []
    usage_total = {}
    models_used = []
    mcp_images = []
    nudged = False
    non_json = 0   # сколько раз модель ответила текстом вместо JSON (просим формат до 2 раз)
    fallback_note = None
    vision_retry = False
    vision_note = None
    seen = {}
    _last_fin = None   # finish_reason последнего ответа модели (length = оборван лимитом длины)
    _steps = max(30, min(500, int(settings.load().get('steps_limit') or 250)))
    decisions_q = []   # очередь вызовов, если модель прислала несколько JSON-решений в одном ответе
    cancelled = False  # Stop в UI: сервер пометил прогон отменённым (_RunSteer.cancel)
    # Бюджет шагов считается по ВЫПОЛНЕННЫМ инструментам (len(steps)), а не по итерациям цикла:
    # ошибки формата, неизвестные/дублирующиеся вызовы и пачки JSON больше не сжигают лимит.
    # _max_iters — только страховка от зацикливания (модель может долго повторять ошибочные вызовы).
    # Без общего капа 500: запас всегда +20 сверх удвоенного лимита шагов (500 шагов -> 1020 итераций),
    # чтобы холостые итерации (битый JSON, дубли, неизвестные инструменты) не съедали бюджет шагов.
    _max_iters = _steps * 2 + 20
    _iters = 0
    while len(steps) < _steps and _iters < _max_iters:
        _iters += 1
        if _steer_cancelled(steer):
            cancelled = True
            break
        _steer_drain(steer, messages, emit)
        if decisions_q:
            decision = decisions_q.pop(0)
            raw = json.dumps(decision, ensure_ascii=False)
        else:
            try:
                _u = {}
                if emit is not None:
                    raw = ""
                    _gen = _llm_chat_stream(messages, usage_out=_u)
                    for _chunk in _gen:
                        if _steer_cancelled(steer):
                            cancelled = True
                            try:
                                _gen.close()
                            except Exception:
                                pass
                            break
                        raw += _chunk
                        _pf = _partial_final(raw)
                        if _pf is not None:
                            emit({"type": "text", "text": _pf})
                    if cancelled:
                        # Stop: обрываем чтение стрима и выходим из цикла шагов;
                        # что успело напечататься — сохраняем как частичный финальный текст
                        try:
                            _usage_merge(usage_total, _u)
                        except Exception:
                            pass
                        _pfx = None
                        try:
                            _pfx = _partial_final(raw)
                        except Exception:
                            _pfx = None
                        final = (_pfx or "").strip() or None
                        log("  ⏹ прогон отменён пользователем (Stop)")
                        break
                    used_model, fell_back = get_model(), False
                else:
                    raw, used_model, fell_back = _llm_chat_safe(messages, log, usage_out=_u)
                    if _steer_cancelled(steer):
                        cancelled = True
                        try:
                            _usage_merge(usage_total, _u)
                        except Exception:
                            pass
                        log("  ⏹ прогон отменён пользователем (Stop)")
                        break
                _usage_merge(usage_total, _u)
                try:
                    _last_fin = _u.get("__finish__") or _last_fin
                except Exception:
                    pass
                try:
                    if used_model and used_model not in models_used:
                        models_used.append(used_model)
                except Exception:
                    pass
                if fell_back and not fallback_note:
                    if _en:
                        fallback_note = (f"_{_model_name(get_model())} was overloaded — "
                                         f"answer received from {_model_name(used_model)}._")
                    else:
                        fallback_note = (f"_{_model_name(get_model())} был перегружен — "
                                         f"ответ получен от {_model_name(used_model)}._")
            except LLMCallError as e:
                log(f"  ❌ API {e.code}: {e.body[:200]}")
                if has_images and not vision_retry and e.code and 400 <= e.code < 500:
                    vision_retry = True
                    has_images = False
                    if _en:
                        vision_note = (f"⚠ Model {_model_name(get_model())} rejected the image (HTTP {e.code}). "
                                       "Pick a vision-capable model (e.g. ASI1) and retry.")
                    else:
                        vision_note = (f"⚠ Модель {_model_name(get_model())} не приняла изображение (HTTP {e.code}). "
                                       "Выбери модель с поддержкой зрения (например ASI1) и повтори.")
                    for _m in messages:
                        if _m.get("role") == "user" and isinstance(_m.get("content"), list):
                            _m["content"] = user_text + "\n\n[Изображение не передано: модель его не приняла.]"
                    log("  ↺ модель не приняла изображение — повторяю без картинок")
                    continue
                if e.retryable:
                    if _en:
                        msg = (f"⚠ Provider is overloaded (HTTP {e.code}). "
                               f"Tried {LLM_MAX_ATTEMPTS} times — still busy. "
                               "Wait a minute and retry, or pick another model in the selector.")
                    else:
                        msg = (f"⚠ Провайдер перегружен (HTTP {e.code}). "
                               f"Повторил {LLM_MAX_ATTEMPTS} раза — не отпустило. "
                               "Подожди минуту и повтори или выбери другую модель в селекторе.")
                else:
                    if _en:
                        msg = (f"⚠ LLM API is unavailable (HTTP {e.code}). "
                               "Try another model from the selector or retry later.")
                    else:
                        msg = (f"⚠ LLM API недоступен (HTTP {e.code}). "
                               "Попробуй другую модель из селектора или повтори позже.")
                _fin = msg
                if emit is not None:
                    emit({"type": "final", "text": _fin})
                return {"steps": steps, "final": _fin}
            except Exception as e:
                log(f"  ❌ Сеть: {e}")
                if _en:
                    _fin = f"⚠ Could not reach the LLM API ({get_model()}). Retry later."
                else:
                    _fin = f"⚠ Не удалось связаться с LLM API ({get_model()}). Повтори позже."
                if emit is not None:
                    emit({"type": "final", "text": _fin})
                return {"steps": steps, "final": _fin}
            try:
                decision = _normalize_decision(_parse_json(raw))
            except json.JSONDecodeError:
                # модель ответила обычным текстом вместо JSON (частый случай для ASI1):
                # не принимаем это за финальный ответ сразу — просим формат (до 2 раз),
                # особенно если она написала «сейчас проверю / сейчас сделаю»
                if non_json < 2:
                    non_json += 1
                    log("  ↺ ответ не в JSON — прошу формат (попытка %d)" % non_json)
                    messages.append({"role": "assistant", "content": raw})
                    messages.append({"role": "user", "content":
                        "ОШИБКА ФОРМАТА: ты ответил обычным текстом, а не JSON. "
                        "Формат ответа обязателен: {\"tool\": \"<имя>\", \"args\": {...}} — вызвать инструмент, "
                        "или {\"final\": \"текст\"} — дать финальный ответ. "
                        "Если ты только что написал, что сейчас что-то проверишь или сделаешь, — "
                        "не пиши это текстом, а вызови нужный инструмент прямо сейчас."})
                    continue
                final = raw.strip()
                break
            # пачка JSON-решений в одном ответе модели — выполняем по очереди, не теряя остальные
            _batch = _parse_decisions(raw)
            if len(_batch) > 1:
                # пачка решений из одного ответа: дубли выбрасываем (их всё равно заблокировал бы seen),
                # очередь ограничиваем — иначе модель может прислать десятки копий и забить цикл
                _q, _qkeys = [], set()
                _k0 = str(decision.get("tool") or "") + "|" + json.dumps(decision.get("args") or {}, ensure_ascii=False, sort_keys=True)
                _qkeys.add(_k0)
                for _d in _batch[1:]:
                    _nd = _normalize_decision(_d)
                    _kd = str(_nd.get("tool") or "") + "|" + json.dumps(_nd.get("args") or {}, ensure_ascii=False, sort_keys=True)
                    if _kd in _qkeys:
                        continue
                    _qkeys.add(_kd)
                    _q.append(_nd)
                    if len(_q) >= 8:
                        break
                decisions_q = _q
        if "final" in decision:
            # модель решила ответить без инструмента, хотя тема требует данных
            if (not steps) and (not nudged) and _needs_tool(user_message):
                nudged = True
                log("  ↺ ответ без инструмента по фактической теме — прошу вызвать art_search")
                messages.append({"role": "assistant", "content": raw})
                messages.append({"role": "user", "content":
                    "Ты не вызвал ни одного инструмента. Без него данные будут выдуманными. "
                    "Сейчас вызови art_search с полями query и artist и ответь по его результату."})
                continue
            if _steer_has(steer):
                messages.append({"role": "assistant", "content": raw})
                _steer_drain(steer, messages, emit)
                continue
            _ftext = decision.get("final")
            if not (isinstance(_ftext, str) and _ftext.strip()):
                # пустой final ({"final": ""} / null) — это не финальный ответ:
                # без этой проверки пустой final обрывал цикл и показывался как «Лимит шагов исчерпан»
                messages.append({"role": "assistant", "content": raw})
                messages.append({"role": "user", "content":
                    "ПУСТОЙ final. Пришли непустой {\"final\": \"текст\"} или вызови инструмент."})
                continue
            final = _ftext
            break
        tool, args = decision.get("tool", ""), decision.get("args", {})
        if _steer_cancelled(steer):
            cancelled = True
            log("  ⏹ прогон отменён пользователем (Stop) — инструмент не запускается: %s" % tool)
            break
        log(f"  🔧 {tool}({json.dumps(args, ensure_ascii=False)})")

        # модель иногда зовёт «final» как инструмент — это не вызов, а финальный ответ
        if tool in ("", "final", "answer", "response"):
            text = decision.get("args", {}).get("text") if isinstance(decision.get("args"), dict) else None
            if _steer_has(steer):
                messages.append({"role": "assistant", "content": raw})
                _steer_drain(steer, messages, emit)
                continue
            final = text or decision.get("thought") or "Готово."
            break

        # неизвестный инструмент — просим исправиться, не ломая цикл
        is_mcp = tool.startswith("mcp_") and tool not in TOOLS
        if is_mcp:
            mcp_all = []
            try:
                mcp_all = mcp_client.get_registry().get("tools") or []
                if not any(t.get("name") == tool for t in mcp_all):
                    mcp_all = mcp_client.get_registry(refresh=True).get("tools") or []
            except Exception:
                mcp_all = []
            entry = next((t for t in mcp_all if t.get("name") == tool), None)
            if entry is not None and entry.get("disabled"):
                messages.append({"role": "assistant", "content": raw})
                messages.append({"role": "user", "content":
                    f"ОШИБКА: MCP-инструмент «{tool}» отключён в настройках MCP. "
                    'Выбери другой инструмент или дай финальный ответ {"final": "..."}.'})
                continue
            mcp_names = [t.get("name") for t in mcp_all if not t.get("disabled")]
            if tool not in mcp_names:
                avail = ", ".join(x for x in mcp_names if x) or "нет"
                messages.append({"role": "assistant", "content": raw})
                messages.append({"role": "user", "content":
                    f"ОШИБКА: MCP-инструмента «{tool}» нет среди подключённых. Доступные MCP-инструменты: {avail}. "
                    'Либо вызови один из них, либо дай финальный ответ {"final": "..."}.'})
                continue
        elif tool not in TOOLS:
            messages.append({"role": "assistant", "content": raw})
            messages.append({"role": "user", "content":
                f"ОШИБКА: инструмента «{tool}» не существует. Доступны: {', '.join(TOOLS)}. "
                'Не вызывай несуществующие имена. Либо вызови один из списка, либо дай финальный ответ {"final": "..."}.'})
            continue

        # защита от зацикливания: один и тот же вызов дважды — стоп
        key = tool + "|" + json.dumps(args, ensure_ascii=False, sort_keys=True)
        seen[key] = seen.get(key, 0) + 1
        if seen[key] >= 2:
            messages.append({"role": "assistant", "content": raw})
            messages.append({"role": "user", "content":
                f"СТОП: одинаковый вызов {tool} с теми же аргументами уже был ({seen[key]} раза) и заблокирован — "
                "результат был бы тот же. Не повторяй его с теми же аргументами. "
                "Если причина ошибки исправима — измени аргументы (или сначала выполни другой инструмент: "
                "list_dir, write_file, read_file и т.п.), затем вызови снова уже с другими аргументами. "
                "Если это невозможно — дай финальный ответ {\"final\": \"...\"} и честно укажи, чего не хватает."})
            continue

        if tool in set(settings.load().get("tools_disabled") or []):
            result = f"ОШИБКА: инструмент {tool} отключён в настройках"
        elif is_mcp:
            # общий предохранитель: у MCP-запроса свой deadline (CALL_TIMEOUT), снаружи — ещё +10 с на прочие шаги (session/initialize)
            _mcp_tmo = int(getattr(mcp_client, "CALL_TIMEOUT", 60)) + 10
            try:
                result = _run_with_timeout(
                    lambda: mcp_client.call_tool_by_name(tool, args if isinstance(args, dict) else {}, timeout=int(getattr(mcp_client, "CALL_TIMEOUT", 60))),
                    _mcp_tmo,
                )
            except TimeoutError as _te:
                result = f"ОШИБКА MCP: {tool}: {_te}"
            except Exception as e:
                result = f"ОШИБКА MCP: {e}"
        else:
            result = run_tool(tool, args)
        steps.append({"tool": tool, "args": args, "result": result})
        if emit is not None:
            emit({"type": "step", "step": {"tool": tool, "args": args, "result": result}})
        if emit is not None and tool == "shell":
            try:
                import real_tools as _rt_shells
                emit({"type": "shells", "shells": _rt_shells.bg_shell_snapshot()})
            except Exception:
                pass
        if tool in ("propose_mcp", "remove_mcp"):
            try:
                _prop = mcp_client.take_unannounced_proposal()
            except Exception:
                _prop = None
            if _prop:
                proposals.append(_prop)
                if emit is not None:
                    emit({"type": "mcp_propose", "proposal": _prop})
        if is_mcp:
            try:
                for _lnk in re.findall(r"!\[[^\]]*\]\(/api/files/raw\?path=[^)]+\)", result or ""):
                    if _lnk not in mcp_images:
                        mcp_images.append(_lnk)
            except Exception:
                pass
        log(f"     ↳ {result[:150]}")
        messages.append({"role": "assistant", "content": raw})
        hint = json.dumps({"final": "..."}, ensure_ascii=False)
        messages.append({"role": "user",
                         "content": f"РЕЗУЛЬТАТ {tool}:\n{result}\n\nПродолжай: следующий инструмент или финальный ответ {hint}"})

    # === авто-продолжение финального ответа, если модель оборвала его лимитом длины (finish_reason=length) ===
    _cont_n = 0
    while final and _last_fin == "length" and _cont_n < 4 and not cancelled:
        _cont_n += 1
        log("  ↻ финальный ответ оборван лимитом длины — прошу продолжить (%d)" % _cont_n)
        messages.append({"role": "assistant", "content": raw})
        messages.append({"role": "user", "content":
            "ТВОЙ ОТВЕТ ОБОРВАЛСЯ ПО ЛИМИТУ ДЛИНЫ — ты не дописал. Продолжи ровно с того места, где оборвался, "
            "без повторов уже написанного, и закончи ответ. Формат прежний: {\"final\": \"...продолжение...\"}"})
        try:
            _u2 = {}
            _raw2, _used2, _fb2 = _llm_chat_safe(messages, log, usage_out=_u2)
            _usage_merge(usage_total, _u2)
            _last_fin = _u2.get("__finish__") or "stop"
            raw = _raw2
            try:
                _d2 = _normalize_decision(_parse_json(_raw2))
                _t2 = _d2.get("final")
            except Exception:
                _t2 = _raw2.strip()
            if not (isinstance(_t2, str) and _t2.strip()):
                _t2 = _raw2.strip()
            final = (final or "") + _t2
        except Exception as _e:
            log("  ↻ продолжение не удалось: %s" % _e)
            break
    _limit_hit = (len(steps) >= _steps) or (_iters >= _max_iters)
    if not final and not cancelled and _limit_hit:
        # шаги/итерации кончились — просим финальный ответ без инструментов
        try:
            messages.append({"role": "user", "content":
                f"Лимит ({_steps}) исчерпан. Сейчас дай финальный ответ {{\"final\": \"...\"}} "
                "по тому, что уже известно. Без новых вызовов инструментов."})
            _u = {}
            raw, used_model, fell_back = _llm_chat_safe(messages, log, usage_out=_u)
            _usage_merge(usage_total, _u)
            try:
                if used_model and used_model not in models_used:
                    models_used.append(used_model)
            except Exception:
                pass
            if fell_back and not fallback_note:
                if _en:
                    fallback_note = (f"_{_model_name(get_model())} was overloaded — "
                                     f"answer received from {_model_name(used_model)}._")
                else:
                    fallback_note = (f"_{_model_name(get_model())} был перегружен — "
                                     f"ответ получен от {_model_name(used_model)}._")
            try:
                decision = _normalize_decision(_parse_json(raw))
                final = decision.get("final") or raw.strip()
            except Exception:
                final = raw.strip()
        except Exception:
            final = ""
    if len(steps) >= _steps:
        _step_msg = (f"Step limit ({_steps}) reached." if _en else f"Лимит шагов ({_steps}) исчерпан.")
    elif _limit_hit:
        _step_msg = ((f"Loop guard reached: {_iters} LLM calls, {len(steps)} of {_steps} tool steps executed.")
                     if _en else
                     (f"Сработала страховка от зацикливания: {_iters} обращений к модели, выполнено {len(steps)} из {_steps} шагов."))
    else:
        _step_msg = ("The agent stopped without a final answer." if _en else "Агент остановился без финального ответа.")
    if cancelled:
        result_final = final or ""   # отменено пользователем: без «Лимит шагов» и без пустого ответа
    else:
        result_final = final or _step_msg
    if mcp_images:
        _add = [lnk for lnk in mcp_images if lnk not in result_final]
        if _add:
            result_final = result_final.rstrip() + "\n\n" + "\n\n".join(_add)
    if vision_note:
        result_final = vision_note + "\n\n" + result_final
    if fallback_note:
        result_final = fallback_note + "\n\n" + result_final
    _tok = _usage_snapshot(usage_total)
    if _tok:
        try:
            _last_m = models_used[-1] if models_used else get_model()
            _tok["model"] = _model_name(_last_m)
            _tok["model_id"] = str(_last_m)
        except Exception:
            pass
        try:
            _tok["message"] = text_token_count(result_final or "")
            _tok["message_estimated"] = True
        except Exception:
            pass
    if emit is not None:
        emit({"type": "final", "text": result_final, "tokens": _tok})
    return {"steps": steps, "final": result_final, "proposals": proposals, "tokens": _tok, "cancelled": bool(cancelled)}


def run_agent(user_message: str, log=print, attachments=None, history=None, lang="en") -> dict:
    """
    Главная функция агента.
    Если LLM доступна — полноценный ReAct-цикл.
    При ошибке API — понятное сообщение вместо падения (500).
    Если LLM не настроена — встроенный планировщик (мгновенно).
    """
    if _llm_configured():
        log(f"  🧠 Мозг: LLM-цикл ReAct [{get_model()}]")
        try:
            result = _run_llm_cycle(user_message, log, attachments=attachments, history=history, lang=lang)
            brain = "llm"
        except Exception as e:
            # Любая непредвиденная ошибка LLM — не роняем сервер, отдаём fallback
            log(f"  ⚠ LLM упал: {e} — переключаюсь на планировщик")
            result = plan_and_execute(user_message, log)
            _en_r = str(lang or "").lower().startswith("en")
            _pref = "⚠ LLM is unavailable, answering with the built-in planner.\n\n" if _en_r else "⚠ LLM недоступен, отвечаю встроенным планировщиком.\n\n"
            result["final"] = _pref + result["final"]
            brain = "planner-fallback"
    else:
        log("  🧠 Мозг: встроенный планировщик (провайдер недоступен)")
        result = plan_and_execute(user_message, log)
        _en_r = str(lang or "").lower().startswith("en")
        _pref = "⚠ The current model provider is unavailable, answering with the built-in planner.\n\n" if _en_r else "⚠ Провайдер текущей модели недоступен, отвечаю встроенным планировщиком.\n\n"
        result["final"] = _pref + result["final"]
        brain = "planner-fallback"

    append_chat_log("user", user_message)
    append_chat_log("assistant", result["final"])
    result["brain"] = brain
    return result
