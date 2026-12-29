#!/usr/bin/env python3
"""
planner.py — встроенный планировщик агента (без внешней LLM).

Разбирает задачу на естественном языке (regex-правила) и строит
план из вызовов инструментов. Работает мгновенно, без сети и моделей.

Архитектура агента двухуровневая:
  1) planner.py  — детерминированные сценарии (всегда работает)
  2) agent.py    — LLM-цикл ReAct (подключается автоматически, если задан LLM_BASE_URL)
"""

import json
import re
from real_tools import run_tool

try:
    import settings as _settings
except Exception:  # noqa: BLE001
    _settings = None


def _disabled_tools() -> set:
    try:
        return set((_settings.load() if _settings else {}).get("tools_disabled") or [])
    except Exception:
        return set()


def plan_and_execute(message: str, log=print) -> dict:
    """Составить план по сообщению и выполнить его. Возвращает steps+final."""
    msg = message.strip().lower().replace("ё", "е")
    steps: list[dict] = []

    def do(tool: str, args: dict):
        log(f"  🔧 {tool}({json.dumps(args, ensure_ascii=False)})")
        if tool in _disabled_tools():
            result = f"ОШИБКА: инструмент {tool} отключён в настройках"
        else:
            result = run_tool(tool, args)
        steps.append({"tool": tool, "args": args, "result": result})
        log(f"     ↳ {result[:150]}")
        return result

    # ------------------------------------------------------------------ время
    if re.search(r"(врем|который час|дата|сегодня|число)", msg):
        r = do("datetime", {})
        return {"steps": steps, "final": f"Сейчас: {r}"}

    # ------------------------------------------------------------- вычисления
    m = re.search(r"посчита\w+\s*(.+)|вычисл\w+\s*(.+)|(?:^|\s)([\d\.\s\+\-\*/\(\)%]{3,})(?:$|\?)", msg)
    expr = next((g for g in (m.groups() if m else ()) if g and re.search(r"\d", g)), None)
    if expr:
        expr = expr.replace("х", "*").replace("x", "*").strip(" ?")
        r = do("calculate", {"expression": expr})
        return {"steps": steps, "final": f"Результат: {r}"}

    # ------------------------------------------------------- запомнить факт
    m = re.search(r"запомн\w+[:\s]+(.+)|помни[:\s]+(.+)", message, re.IGNORECASE)
    if m:
        text = next(g for g in m.groups() if g).strip(" «»\"'")
        do("remember", {"text": text})
        return {"steps": steps, "final": f"Запомнил: «{text}» 🧠"}

    # ------------------------------------------------------- вспомнить факты
    if re.search(r"(что ты помнишь|вспомни|моя память|память)", msg):
        q = ""
        r = do("recall", {"query": q})
        return {"steps": steps, "final": f"Вот что у меня в памяти:\n{r}" if r != "Память пуста" else "Пока я ничего не запомнил. Скажите: «запомни: ...»"}

    # ---------------------------------------------------------------- поиск
    m = re.search(r"найди\s+(?:файл\w*\s+)?[«'\"]?([\w\.\-\*]+)[»'\"]?", msg)
    if m:
        pat = m.group(1)
        r = do("list_dir", {"path": "."})
        hits = do("search_text", {"pattern": re.escape(pat), "path": "."})
        if "Ничего не найдено" in hits:
            return {"steps": steps, "final": f"В каталоге:\n{r}\n\nФайл «{pat}» не найден."}
        return {"steps": steps, "final": f"Нашёл упоминания «{pat}»:\n{hits}"}

    # ------------------------------------------------------- создать файл
    m = re.search(r"созда\w+\s+(?:файл\s+)?([\w\.\-/]+)(?:\s+с\s+(?:текстом\s+)?[«'\"](.*?)[»'\"])?", msg)
    if m:
        path, content = m.group(1), (m.group(2) or "")
        if not re.search(r"\.\w{1,5}$", path):
            path += ".txt"
        do("write_file", {"path": path, "content": content})
        check = do("read_file", {"path": path})
        return {"steps": steps, "final": f"Файл «{path}» создан. Содержимое: «{check}»"}

    # ------------------------------------------------------- прочитать файл
    m = re.search(r"прочит\w+\s+файл\s+([\w\.\-/]+)|что\s+в\s+файле\s+([\w\.\-/]+)", msg)
    if m:
        path = next(g for g in m.groups() if g)
        r = do("read_file", {"path": path})
        return {"steps": steps, "final": f"Содержимое {path}:\n{r}"}

    # --------------------------------------------------- список файлов проекта
    if re.search(r"(сколько\s+файл|список\s+файл|покажи\s+файл|что\s+в\s+проекте|структура\s+проекта)", msg):
        r = do("list_dir", {"path": "."})
        n = len([l for l in r.splitlines() if l.strip()])
        return {"steps": steps, "final": f"В проекте {n} записей:\n{r}"}

    # ---------------------------------------------------------------- статус системы
    if re.search(r"(статус|система|систем|состояние|здоровье)", msg):
        up = do("shell", {"command": "uptime | sed 's/.*up/up/'"})
        disk = do("shell", {"command": "df -h / | tail -1 | awk '{print \"Диск занят \" $5 \" (свободно \" $4 \")\"}'"})
        mem = do("shell", {"command": "free -h | awk 'NR==2{print \"ОЗУ: \" $3 \" из \" $2 \" занято\"}'"})
        return {"steps": steps, "final": f"Состояние системы:\n• Аптайм: {up}\n• {disk}\n• {mem}"}

    # ------------------------------------------------- генерация изображения
    m = re.search(r"(нарису|сгенерир\w+\s+(картинк|изображ|фото|лого)|сдела\w+\s+(картинк|изображ)|generate\s+(image|picture|logo))", msg)
    if m:
        # Пытаемся вытащить описание после ключевого слова
        m2 = re.search(r"(?:нарису\w+|сгенерир\w+|сдела\w+|generate)\s+(?:мне\s+)?(?:картинку|изображение|фото|лого\w*|image|picture|logo)?\s*(.*)", message, re.IGNORECASE)
        prompt = (m2.group(1) if m2 else "").strip(" «»\"'")
        if not prompt:
            prompt = "abstract neon cyberpunk art"
        wide = bool(re.search(r"(16:9|широк|landscape|wide)", msg))
        r = do("generate_image", {"prompt": prompt, "aspect_ratio": "16:9" if wide else "1:1"})
        return {"steps": steps, "final": r}

    # ------------------------------------------------------------- очистить память
    if re.search(r"(очисти\s+память|забудь\s+всё|сотри\s+память)", msg):
        r = do("forget", {"query": ""})
        return {"steps": steps, "final": r}

    # ------------------------------------------------------------- помощь
    if re.search(r"(помощь|что ты умеешь|команды|help|возможности)", msg):
        return {"steps": steps, "final": (
            "Я агент с 11 инструментами. Примеры задач:\n"
            "• «Сколько времени?» — дата и время\n"
            "• «Посчитай 12*8+40» — вычисления\n"
            "• «Сколько файлов в проекте?» — обзор каталога\n"
            "• «Создай файл note.txt с текстом Привет» — работа с файлами\n"
            "• «Найди note» — поиск по файлам\n"
            "• «Запомни: я люблю кофе» — долговременная память\n"
            "• «Что ты помнишь обо мне?» — воспоминания\n"
            "• «Покажи статус системы» — аптайм, диск, ОЗУ"
        )}

    # ------------------------------------------------------------- приветствие
    if re.search(r"(привет|здравствуй|добрый|hi|hello)", msg):
        return {"steps": steps, "final": "Привет! 👋 Дайте задачу — выполню инструментами. Например: «сколько файлов в проекте?» или «запомни: я тестирую агента»"}

    # ------------------------------------------------------------- fallback
    r = do("shell", {"command": "echo ok"})
    return {"steps": steps, "final": (
        "Не распознал задачу точно. Вот что я умею: время, вычисления, файлы, поиск, память, статус системы.\n"
        "Скажите «помощь» — покажу все команды. Для свободного диалога подключите LLM (LLM_BASE_URL)."
    )}
