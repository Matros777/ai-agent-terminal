#!/usr/bin/env python3
"""
compactor.py — сжатие старой истории чата в блок-саммари ПО ПОДТВЕРЖДЕНИЮ пользователя.

Как только в чате набирается COMPACT_BATCH (128) несжатых сообщений, сжатие НЕ запускается
само: в чате появляется уведомление (флаг compact_pending в таблице chats) с кнопками
«Сжать» / «Не сжимать». Если пользователь подтвердил — ровно 128 самых старых сообщений
сжимаются текущей выбранной моделью в ОДНО саммари (таблица summaries в chats.db) и
помечаются compacted=1 (в UI-чате не показываются, вместо них — полоска «сжато»).
Если отказался — сжатия нет, спросим снова только когда наберётся ещё 128 сообщений.
В контекст модели вместо сжатых сообщений уходит блок «СЖАТАЯ ИСТОРИЯ» (последнее саммари
чата) + последние несжатые сообщения. Полные тексты остаются в базе (chat_history).
"""

import sys

import chats

COMPACT_BATCH = 128           # порог по умолчанию (настраивается: settings.compact_batch — 128 / 256 / 500 ...)
COMPACT_BATCH_CHARS = 40000   # максимум символов исходников в одном запросе к модели (пачка может дробиться)
COMPACT_MSG_CHARS = 6000      # обрезка одного сообщения в запросе к модели


def batch_size() -> int:
    """Порог сжатия из настроек (compact_batch, по умолчанию 128; 16..100000)."""
    try:
        import settings
        v = int((settings.load() or {}).get("compact_batch", COMPACT_BATCH))
        if v < 16:
            v = 16
        if v > 100000:
            v = 100000
        return v
    except Exception:
        return COMPACT_BATCH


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


def maybe_request(chat_id):
    """После ответа ассистента: если в чате >= 128 несжатых — поставить запрос на сжатие (уведомление в чате).

    Само сжатие не запускается — ждём подтверждения пользователя («Сжать» / «Не сжимать»).
    После отказа не спрашиваем, пока не наберётся ещё 128 сообщений.
    """
    cid = (chat_id or "").strip()
    if not cid:
        return False
    try:
        b = batch_size()
        n = len(chats.uncompacted_messages(cid))
        if n < b:
            return False
        if chats.get_compact_pending(cid):
            return True
        declined = chats.get_compact_declined(cid)
        if declined and n < declined + b:
            return False
        chats.set_compact_pending(cid, True)
        _log("чат %s: %d несжатых сообщений (порог %d) — ждём подтверждения сжатия" % (cid, n, b))
        return True
    except Exception as e:
        _log("maybe_request error %s: %s" % (cid, e))
        return False


def cancel(chat_id):
    """Пользователь отказался от сжатия: снять запрос, не спрашивать до следующих 128 сообщений."""
    cid = (chat_id or "").strip()
    if not cid:
        return False
    try:
        n = len(chats.uncompacted_messages(cid))
        chats.set_compact_declined(cid, n)
        _log("чат %s: сжатие отменено пользователем (%d несжатых)" % (cid, n))
        return True
    except Exception as e:
        _log("cancel error %s: %s" % (cid, e))
        return False


def compact_chat(chat_id, model=None, log=_log, force=False):
    """Сжать ровно batch_size() самых старых несжатых сообщений в ОДНО саммари (запускается по подтверждению).
    force=True — ручной «Компакт» из меню чата: сжать ВСЕ несжатые сообщения чата (без порога batch_size)."""
    import agent
    stats = {"chat_id": chat_id, "compacted": 0, "summaries": 0, "left": 0, "error": ""}
    chats.set_compact_pending(chat_id, False)
    b = batch_size()
    msgs = chats.uncompacted_messages(chat_id)
    if force:
        b = len(msgs)
    stats["left"] = len(msgs)
    if force and b < 2:
        stats["error"] = "недостаточно сообщений для сжатия (нужно хотя бы 2)"
        return stats
    if len(msgs) < b:
        return stats
    batch = msgs[:b]
    model_id = model or agent.get_model()
    created = []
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
        sid = chats.save_summary(chat_id, up_to, text, model=model_id)
        created.append(sid)
        stats["compacted"] += chats.mark_compacted(chat_id, up_to)
    # промежуточные саммари батча не нужны: последнее кумулятивное покрывает все 128 сообщений
    for sid in created[:-1]:
        try:
            chats.delete_summary(sid)
        except Exception:
            pass
    if created:
        # у чата остаётся одно (последнее кумулятивное) саммари
        try:
            chats.prune_summaries(chat_id, created[-1])
        except Exception:
            pass
        stats["summaries"] = 1
        last = chats.get_summary(chat_id)
        log("чат %s: сжато %d сообщений (до #%d) → саммари %d симв. (%s)" % (
            chat_id, stats["compacted"], int(batch[-1].get("id") or 0),
            len((last or {}).get("text") or ""), model_id))
    stats["left"] = len(chats.uncompacted_messages(chat_id))
    if not failed and stats["left"] >= b:
        # осталось ещё >= порога — снова спросим подтверждение (ровно по пачке за раз)
        chats.set_compact_pending(chat_id, True)
    return stats
