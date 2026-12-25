#!/usr/bin/env python3
"""
compactor.py — автоматическое сжатие старой истории чата в блок-саммари.

Когда в чате больше COMPACT_KEEP (128) несжатых сообщений, самые старые сжимаются
текущей выбранной моделью в краткое саммари (таблица summaries в chats.db),
помечаются compacted=1 (в UI-чате не показываются) и больше не идут в контекст
модели — вместо них в системный промпт подставляется блок «СЖАТАЯ ИСТОРИЯ».
Полные тексты остаются в базе и доступны агенту через chat_history.
"""

import sys
import threading

import chats

COMPACT_KEEP = 128            # сколько последних несжатых сообщений оставлять
COMPACT_MIN_BATCH = 32        # минимум сообщений за один проход (чтобы не дёргать модель на каждом сообщении)
COMPACT_BATCH_CHARS = 40000   # максимум символов исходников в одном запросе к модели
COMPACT_MAX_BATCHES = 3       # максимум батчей за один запуск
COMPACT_MSG_CHARS = 6000      # обрезка одного сообщения в запросе к модели

_LOCK = threading.Lock()
_RUNNING = set()


def _log(msg):
    print("[compact] " + str(msg), file=sys.stderr)


def _fmt_msgs(msgs):
    parts = []
    for m in msgs:
        who = "ПОЛЬЗОВАТЕЛЬ" if m.get("role") == "user" else "АГЕНТ"
        txt = (m.get("content") or "").strip()
        if len(txt) > COMPACT_MSG_CHARS:
            txt = txt[:COMPACT_MSG_CHARS] + " …[обрезано]"
        parts.append("#%s %s: %s" % (m.get("id"), who, txt))
    return "\n\n".join(parts)


def _summary_prompt(prev_text, batch):
    sys_msg = (
        "Ты сжимаешь историю диалога между пользователем (БОСС) и ИИ-агентом в один краткий блок-саммари. "
        "Сохрани всё важное: факты, решения и договорённости, имена/пути/URL/команды/идентификаторы, "
        "что сделано и что не сделано, открытые вопросы и следующие шаги. Ничего не выдумывай. "
        "Пиши на языке диалога (обычно русский), компактно, списком или короткими абзацами, "
        "без вступлений и без markdown-заголовков. Объём — до ~800 слов."
    )
    user_msg = ""
    if prev_text:
        user_msg += ("УЖЕ ЕСТЬ САММАРИ ПРЕДЫДУЩИХ СООБЩЕНИЙ (объедини его с новыми, не теряя важное):\n"
                     + prev_text.strip() + "\n\n")
    user_msg += "НОВЫЕ СООБЩЕНИЯ ДЛЯ СЖАТИЯ:\n" + _fmt_msgs(batch)
    return [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}]


def compact_chat(chat_id, model=None, keep=COMPACT_KEEP, log=_log):
    """Сжать старые сообщения чата, если их больше keep. Возвращает статистику."""
    import agent
    stats = {"chat_id": chat_id, "compacted": 0, "summaries": 0, "left": 0, "error": ""}
    msgs = chats.uncompacted_messages(chat_id)
    stats["left"] = len(msgs)
    if len(msgs) <= keep:
        return stats
    excess = len(msgs) - keep
    take_n = max(excess, COMPACT_MIN_BATCH)
    take_n = min(take_n, max(0, len(msgs) - 1))  # хотя бы последнее сообщение оставляем
    if take_n <= 0:
        return stats
    todo = msgs[:take_n]
    model_id = model or agent.get_model()
    for _ in range(COMPACT_MAX_BATCHES):
        if not todo:
            break
        batch = []
        chars = 0
        while todo:
            m = todo[0]
            c = len(m.get("content") or "")
            if batch and chars + c > COMPACT_BATCH_CHARS:
                break
            batch.append(todo.pop(0))
            chars += c
        prev = chats.get_summary(chat_id)
        prev_text = (prev or {}).get("text") or ""
        try:
            text = agent._llm_chat(_summary_prompt(prev_text, batch), timeout=240, model=model_id)
        except Exception as e:
            stats["error"] = "%s: %s" % (type(e).__name__, str(e)[:200])
            log("ошибка сжатия чата %s: %s" % (chat_id, stats["error"]))
            break
        text = (text or "").strip()
        if not text:
            stats["error"] = "пустой ответ модели"
            log("пустой ответ модели при сжатии чата %s" % chat_id)
            break
        up_to = int(batch[-1].get("id") or 0)
        chats.save_summary(chat_id, up_to, text, model=model_id)
        n = chats.mark_compacted(chat_id, up_to)
        stats["summaries"] += 1
        stats["compacted"] += n
        log("чат %s: сжато %d сообщений (до #%d) → саммари %d симв. (%s)" % (
            chat_id, n, up_to, len(text), model_id))
    stats["left"] = len(chats.uncompacted_messages(chat_id))
    return stats


def _worker(chat_id, model):
    try:
        compact_chat(chat_id, model=model)
    except Exception as e:
        _log("worker error %s: %s: %s" % (chat_id, type(e).__name__, str(e)[:200]))
    finally:
        with _LOCK:
            _RUNNING.discard(chat_id)


def schedule(chat_id, model=None):
    """Запустить сжатие в фоне (не блокирует ответ). Повторный запуск для того же чата игнорируется."""
    cid = (chat_id or "").strip()
    if not cid:
        return False
    with _LOCK:
        if cid in _RUNNING:
            return False
        _RUNNING.add(cid)
    t = threading.Thread(target=_worker, args=(cid, model), daemon=True, name="compact-" + cid[:8])
    t.start()
    return True
