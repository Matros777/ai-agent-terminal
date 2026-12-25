#!/usr/bin/env python3
"""
compactor.py — автоматическое сжатие старой истории чата в блок-саммари.

Как только в чате набирается COMPACT_BATCH (128) несжатых сообщений, ровно эти 128
самых старых сообщений сжимаются текущей выбранной моделью в краткое саммари
(таблица summaries в chats.db) и помечаются compacted=1 (в UI-чате не показываются,
вместо них — полоска «сжато»). В контекст модели вместо сжатых сообщений уходит
блок «СЖАТАЯ ИСТОРИЯ» (последнее саммари чата) + последние несжатые сообщения.
Полные тексты остаются в базе и доступны агенту через chat_history.
"""

import sys
import threading

import chats

COMPACT_BATCH = 128           # ровно столько сообщений сжимается за один проход (и порог запуска)
COMPACT_BATCH_CHARS = 40000   # максимум символов исходников в одном запросе к модели (128 сообщений могут дробиться)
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


def _chunks(batch):
    """Разбить 128 сообщений на запросы к модели по лимиту символов (порядок сохраняется)."""
    out, cur, chars = [], [], 0
    for m in batch:
        c = len(m.get("content") or "")
        if cur and chars + c > COMPACT_BATCH_CHARS:
            out.append(cur)
            cur, chars = [], 0
        cur.append(m)
        chars += c
    if cur:
        out.append(cur)
    return out


def compact_chat(chat_id, model=None, log=_log):
    """Пока в чате >= 128 несжатых сообщений — сжимать ровно по 128 самых старых в саммари."""
    import agent
    stats = {"chat_id": chat_id, "compacted": 0, "summaries": 0, "left": 0, "error": ""}
    msgs = chats.uncompacted_messages(chat_id)
    stats["left"] = len(msgs)
    if len(msgs) < COMPACT_BATCH:
        return stats
    model_id = model or agent.get_model()
    while len(msgs) >= COMPACT_BATCH:
        batch = msgs[:COMPACT_BATCH]
        failed = False
        for chunk in _chunks(batch):
            prev = chats.get_summary(chat_id)
            prev_text = (prev or {}).get("text") or ""
            try:
                text = agent._llm_chat(_summary_prompt(prev_text, chunk), timeout=240, model=model_id)
            except Exception as e:
                stats["error"] = "%s: %s" % (type(e).__name__, str(e)[:200])
                log("ошибка сжатия чата %s: %s" % (chat_id, stats["error"]))
                failed = True
                break
            text = (text or "").strip()
            if not text:
                stats["error"] = "пустой ответ модели"
                log("пустой ответ модели при сжатии чата %s" % chat_id)
                failed = True
                break
            up_to = int(chunk[-1].get("id") or 0)
            chats.save_summary(chat_id, up_to, text, model=model_id)
            n = chats.mark_compacted(chat_id, up_to)
            stats["summaries"] += 1
            stats["compacted"] += n
            log("чат %s: сжато %d сообщений (до #%d) → саммари %d симв. (%s)" % (
                chat_id, n, up_to, len(text), model_id))
        if failed:
            break
        msgs = chats.uncompacted_messages(chat_id)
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
