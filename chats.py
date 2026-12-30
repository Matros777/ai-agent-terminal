#!/usr/bin/env python3
"""
chats.py — хранилище чатов агента (SQLite + FTS5).

Таблицы:
  chats(id, title, created_at, updated_at)
  messages(id, chat_id, role, content, ts, compacted)
  messages_fts(content, chat_id UNINDEXED, ts UNINDEXED) — полнотекстовый индекс
  summaries(id, chat_id, up_to_msg_id, text, created_at, model) — сжатые блоки истории

Контекст модели грузится из этой базы по настройкам context_scope / context_limit;
старую историю агент ищет инструментом chat_history.

Сжатие истории (compactor.py): когда в чате больше COMPACT_KEEP (128) несжатых
сообщений, самые старые сжимаются моделью в блок-саммари (таблица summaries),
помечаются compacted=1 и в чате (UI) не показываются. В контекст модели уходит
последний блок-саммари + последние несжатые сообщения.
"""

import json
import re
import sqlite3
import time
import uuid
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "chats.db"


def _conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init():
    with _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS chats (
                id TEXT PRIMARY KEY,
                title TEXT,
                created_at REAL,
                updated_at REAL,
                source TEXT DEFAULT 'web'
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT,
                role TEXT,
                content TEXT,
                ts REAL,
                steps TEXT,
                tokens TEXT,
                compacted INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id);
            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts
                USING fts5(content, chat_id UNINDEXED, ts UNINDEXED);
            CREATE TABLE IF NOT EXISTS summaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT,
                up_to_msg_id INTEGER,
                text TEXT,
                created_at REAL,
                model TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_summaries_chat ON summaries(chat_id);
            CREATE TABLE IF NOT EXISTS chat_context (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT,
                text TEXT,
                n INTEGER,
                created_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_chat_context_chat ON chat_context(chat_id);
            """
        )
        # миграция для существующих баз: колонка steps (JSON шагов инструментов)
        cols = [r[1] for r in c.execute("PRAGMA table_info(messages)").fetchall()]
        if "steps" not in cols:
            c.execute("ALTER TABLE messages ADD COLUMN steps TEXT")
        if "tokens" not in cols:
            c.execute("ALTER TABLE messages ADD COLUMN tokens TEXT")
        if "compacted" not in cols:
            c.execute("ALTER TABLE messages ADD COLUMN compacted INTEGER DEFAULT 0")
        if "carried" not in cols:
            c.execute("ALTER TABLE messages ADD COLUMN carried INTEGER DEFAULT 0")
        ccols = [r[1] for r in c.execute("PRAGMA table_info(chats)").fetchall()]
        if "source" not in ccols:
            c.execute("ALTER TABLE chats ADD COLUMN source TEXT DEFAULT 'web'")
        # сжатие по подтверждению: флаг «ждём подтверждения» и порог отказа (сколько было несжатых при отказе)
        if "compact_pending" not in ccols:
            c.execute("ALTER TABLE chats ADD COLUMN compact_pending INTEGER DEFAULT 0")
        if "compact_declined" not in ccols:
            c.execute("ALTER TABLE chats ADD COLUMN compact_declined INTEGER DEFAULT 0")


def _short_title(text: str, limit: int = 56) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip())
    return (t[:limit] + "…") if len(t) > limit else (t or "Новый чат")


def new_chat(title: str = "", source: str = "web") -> dict:
    cid = uuid.uuid4().hex[:12]
    now = time.time()
    src = "telegram" if str(source or "").lower() == "telegram" else "web"
    with _conn() as c:
        c.execute(
            "INSERT INTO chats(id, title, created_at, updated_at, source) VALUES (?,?,?,?,?)",
            (cid, title or "Новый чат", now, now, src),
        )
    return {"id": cid, "title": title or "Новый чат", "created_at": now, "updated_at": now, "source": src}


def chat_exists(chat_id: str) -> bool:
    with _conn() as c:
        row = c.execute("SELECT 1 FROM chats WHERE id=?", (chat_id,)).fetchone()
    return bool(row)


def add_message(chat_id: str, role: str, content: str, steps=None, tokens=None, carried: bool = False) -> int:
    now = time.time()
    steps_json = None
    if steps:
        try:
            steps_json = json.dumps(steps, ensure_ascii=False)
        except Exception:
            steps_json = None
    tokens_json = None
    if tokens:
        try:
            tokens_json = json.dumps(tokens, ensure_ascii=False)
        except Exception:
            tokens_json = None
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO messages(chat_id, role, content, ts, steps, tokens, carried) VALUES (?,?,?,?,?,?,?)",
            (chat_id, role, content, now, steps_json, tokens_json, 1 if carried else 0),
        )
        c.execute(
            "INSERT INTO messages_fts(content, chat_id, ts) VALUES (?,?,?)",
            (content, chat_id, now),
        )
        c.execute("UPDATE chats SET updated_at=? WHERE id=?", (now, chat_id))
        if role == "user":
            row = c.execute(
                "SELECT title FROM chats WHERE id=?", (chat_id,)
            ).fetchone()
            if row and row["title"] in ("", "Новый чат"):
                c.execute(
                    "UPDATE chats SET title=? WHERE id=?",
                    (_short_title(content), chat_id),
                )
        return int(cur.lastrowid)


def list_chats(limit: int = 100) -> list:
    with _conn() as c:
        rows = c.execute(
            """
            SELECT ch.id, ch.title, ch.created_at, ch.updated_at, COALESCE(ch.source, 'web') AS source,
                   (SELECT COUNT(*) FROM messages m WHERE m.chat_id = ch.id AND COALESCE(m.compacted, 0) = 0) AS cnt,
                   (SELECT content FROM messages m WHERE m.chat_id = ch.id AND COALESCE(m.compacted, 0) = 0
                     ORDER BY m.id DESC LIMIT 1) AS last
            FROM chats ch
            ORDER BY ch.updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_messages(chat_id: str, limit: int = 500, include_compacted: bool = False) -> list:
    """Сообщения чата. По умолчанию сжатые (compacted=1) скрыты — их заменяет блок-саммари."""
    where = "chat_id=?" if include_compacted else "chat_id=? AND COALESCE(compacted, 0)=0"
    with _conn() as c:
        rows = c.execute(
            "SELECT id, role, content, ts, steps, tokens FROM messages WHERE " + where + " ORDER BY id ASC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        st = d.get("steps")
        if st:
            try:
                d["steps"] = json.loads(st)
            except Exception:
                d["steps"] = None
        else:
            d["steps"] = None
        tk = d.get("tokens")
        if tk:
            try:
                d["tokens"] = json.loads(tk)
            except Exception:
                d["tokens"] = None
        else:
            d["tokens"] = None
        out.append(d)
    return out


_ATT_RE = re.compile(r"!?\[([^\]]*)\]\(/api/files/raw\?[^)]+\)")


def _ctx_clean(text: str) -> str:
    s = (text or "").strip()
    return _ATT_RE.sub(lambda m: "[вложение: " + (m.group(1) or "файл") + "]", s)


def context_messages(chat_id: str, scope: str = "all", limit: int = 2, exclude_id: int = 0) -> list:
    """Сообщения истории для контекста модели.

    scope: 'all' — последние из всей базы (все чаты), 'chat' — только из chat_id.
    limit: 0 — пусто (контекст выключен), N > 0 — последние N, -1 — все сообщения.
    exclude_id — id текущего сообщения пользователя (его в историю не включаем).
    Сжатые сообщения (compacted=1) в контекст не идут — вместо них первым элементом
    возвращается блок-саммари чата {"role": "summary", "content": ..., "up_to": N}.
    """
    try:
        limit = int(limit)
    except Exception:
        limit = 2
    if limit == 0:
        return []
    with _conn() as c:
        # перенесённые из старого чата сообщения (carried=1) — всегда в контексте, не вытесняются лимитом
        carried = c.execute(
            "SELECT id, role, content FROM messages WHERE chat_id=? AND COALESCE(carried, 0)=1 "
            "AND COALESCE(compacted, 0)=0 AND id<>? ORDER BY id ASC",
            (chat_id, exclude_id or 0),
        ).fetchall()
        if scope == "chat":
            q = ("SELECT id, role, content FROM messages WHERE chat_id=? AND id<>? "
                 "AND COALESCE(compacted, 0)=0 AND COALESCE(carried, 0)=0 ORDER BY id DESC")
            args = [chat_id, exclude_id or 0]
        else:
            q = ("SELECT id, role, content FROM messages WHERE id<>? "
                 "AND COALESCE(compacted, 0)=0 AND COALESCE(carried, 0)=0 ORDER BY id DESC")
            args = [exclude_id or 0]
        if limit > 0:
            q += " LIMIT ?"
            args.append(limit)
        rows = c.execute(q, args).fetchall()
        sm = c.execute(
            "SELECT up_to_msg_id, text FROM summaries WHERE chat_id=? ORDER BY id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
        cc = c.execute(
            "SELECT text, n FROM chat_context WHERE chat_id=? ORDER BY id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
    out = []
    if cc and (cc["text"] or "").strip():
        out.append({"role": "carried", "content": cc["text"], "n": int(cc["n"] or 0)})
    if sm and (sm["text"] or "").strip():
        out.append({"role": "summary", "content": sm["text"], "up_to": int(sm["up_to_msg_id"] or 0)})
    for r in carried:
        role = r["role"]
        if role not in ("user", "assistant"):
            continue
        content = _ctx_clean(r["content"])
        if not content:
            continue
        out.append({"role": role, "content": content})
    for r in reversed(rows):
        role = r["role"]
        if role not in ("user", "assistant"):
            continue
        content = _ctx_clean(r["content"])
        if not content:
            continue
        out.append({"role": role, "content": content})
    return out


# ----------------------------------------------------------------------------
# Сжатие истории: сжатые сообщения и блоки-саммари
# ----------------------------------------------------------------------------

def uncompacted_messages(chat_id: str) -> list:
    """Несжатые сообщения чата (по возрастанию id) — для компактора."""
    with _conn() as c:
        rows = c.execute(
            "SELECT id, role, content, ts FROM messages WHERE chat_id=? AND COALESCE(compacted, 0)=0 "
            "ORDER BY id ASC",
            (chat_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def compacted_messages(chat_id: str, limit: int = 50) -> list:
    """Сжатые сообщения чата (последние limit, по возрастанию id) — для просмотра агентом."""
    try:
        limit = max(1, min(500, int(limit or 50)))
    except Exception:
        limit = 50
    with _conn() as c:
        rows = c.execute(
            "SELECT id, role, content, ts FROM messages WHERE chat_id=? AND COALESCE(compacted, 0)=1 "
            "ORDER BY id DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def set_compact_pending(chat_id: str, on: bool = True) -> None:
    """Флаг «в чате >= 128 несжатых — ждём подтверждения сжатия от пользователя»."""
    with _conn() as c:
        c.execute("UPDATE chats SET compact_pending=? WHERE id=?", (1 if on else 0, chat_id))


def get_compact_pending(chat_id: str) -> bool:
    with _conn() as c:
        row = c.execute("SELECT compact_pending FROM chats WHERE id=?", (chat_id,)).fetchone()
    return bool(row and row["compact_pending"])


def set_compact_declined(chat_id: str, count: int) -> None:
    """Пользователь отказался от сжатия: запомнить число несжатых и снять запрос."""
    with _conn() as c:
        c.execute("UPDATE chats SET compact_declined=?, compact_pending=0 WHERE id=?",
                  (int(count or 0), chat_id))


def get_compact_declined(chat_id: str) -> int:
    with _conn() as c:
        row = c.execute("SELECT compact_declined FROM chats WHERE id=?", (chat_id,)).fetchone()
    return int((row and row["compact_declined"]) or 0)


def delete_summary(summary_id: int) -> None:
    with _conn() as c:
        c.execute("DELETE FROM summaries WHERE id=?", (int(summary_id or 0),))


def prune_summaries(chat_id: str, keep_id: int) -> None:
    """Оставить у чата только одно (последнее кумулятивное) саммари."""
    with _conn() as c:
        c.execute("DELETE FROM summaries WHERE chat_id=? AND id<>?", (chat_id, int(keep_id or 0)))


def set_chat_context(chat_id: str, text: str, n: int = 0) -> int:
    """Сохранить контекст из предыдущего чата (последние n сообщений) — в системный промпт, не в чат."""
    now = time.time()
    with _conn() as c:
        c.execute("DELETE FROM chat_context WHERE chat_id=?", (chat_id,))
        cur = c.execute(
            "INSERT INTO chat_context(chat_id, text, n, created_at) VALUES (?,?,?,?)",
            (chat_id, text or "", int(n or 0), now),
        )
    return int(cur.lastrowid)


def get_chat_context(chat_id: str):
    with _conn() as c:
        row = c.execute(
            "SELECT id, chat_id, text, n, created_at FROM chat_context WHERE chat_id=? ORDER BY id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
    return dict(row) if row else None


def carry_to_new_chat(old_chat_id: str, n: int = 16) -> dict:
    """Создать новый чат (0 сообщений) и запомнить последние n сообщений старого чата как контекст.

    Сообщения НЕ копируются в чат (новый чат пустой) — они сохраняются в chat_context и
    подставляются в системный промпт модели («КОНТЕКСТ ИЗ ПРЕДЫДУЩЕГО ЧАТА»).
    """
    try:
        n = int(n)
    except Exception:
        n = 16
    if n <= 0:
        n = 16
    with _conn() as c:
        old = c.execute("SELECT id, title FROM chats WHERE id=?", (old_chat_id,)).fetchone()
        rows = c.execute(
            "SELECT role, content FROM messages WHERE chat_id=? AND COALESCE(compacted, 0)=0 "
            "ORDER BY id DESC LIMIT ?",
            (old_chat_id, n),
        ).fetchall()
    rows = list(reversed(rows))
    parts = []
    for r in rows:
        if r["role"] not in ("user", "assistant"):
            continue
        txt = (r["content"] or "").strip()
        if not txt:
            continue
        if len(txt) > 20000:
            txt = txt[:20000] + " …[обрезано]"
        who = "ПОЛЬЗОВАТЕЛЬ" if r["role"] == "user" else "АГЕНТ"
        parts.append("%s: %s" % (who, txt))
    base_title = ((old["title"] if old else "") or "Чат").strip()
    ch = new_chat(base_title + " · продолжение")
    cid = ch["id"]
    if parts:
        set_chat_context(cid, "\n\n".join(parts), len(parts))
    return {"chat": ch, "carried": len(parts)}


def compacted_stats(chat_id: str) -> dict:
    """Сколько сообщений чата сжато и до какого id (для полоски «сжато N сообщений» в UI)."""
    with _conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS up_to FROM messages "
            "WHERE chat_id=? AND COALESCE(compacted, 0)=1",
            (chat_id,),
        ).fetchone()
    return {"count": int(row["n"] or 0), "up_to": int(row["up_to"] or 0)}


def mark_compacted(chat_id: str, up_to_msg_id: int) -> int:
    """Пометить сжатыми все несжатые сообщения чата с id <= up_to_msg_id."""
    with _conn() as c:
        cur = c.execute(
            "UPDATE messages SET compacted=1 WHERE chat_id=? AND id<=? AND COALESCE(compacted, 0)=0",
            (chat_id, int(up_to_msg_id or 0)),
        )
    return int(cur.rowcount or 0)


def get_summary(chat_id: str):
    """Последний блок-саммари чата (или None)."""
    with _conn() as c:
        row = c.execute(
            "SELECT id, chat_id, up_to_msg_id, text, created_at, model FROM summaries "
            "WHERE chat_id=? ORDER BY id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
    return dict(row) if row else None


def save_summary(chat_id: str, up_to_msg_id: int, text: str, model: str = "") -> int:
    now = time.time()
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO summaries(chat_id, up_to_msg_id, text, created_at, model) VALUES (?,?,?,?,?)",
            (chat_id, int(up_to_msg_id or 0), text or "", now, model or ""),
        )
    return int(cur.lastrowid)


def list_summaries(limit: int = 10, chat_id: str = "") -> list:
    """Блоки-саммари (новые сверху). chat_id — только этого чата."""
    try:
        limit = max(1, min(100, int(limit or 10)))
    except Exception:
        limit = 10
    with _conn() as c:
        if chat_id:
            rows = c.execute(
                "SELECT s.id, s.chat_id, s.up_to_msg_id, s.text, s.created_at, s.model, ch.title "
                "FROM summaries s LEFT JOIN chats ch ON ch.id = s.chat_id "
                "WHERE s.chat_id=? ORDER BY s.id DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT s.id, s.chat_id, s.up_to_msg_id, s.text, s.created_at, s.model, ch.title "
                "FROM summaries s LEFT JOIN chats ch ON ch.id = s.chat_id "
                "ORDER BY s.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


def search_summaries(query: str, limit: int = 5) -> list:
    """Поиск по блокам-саммари (LIKE)."""
    q = (query or "").strip()
    if not q:
        return []
    try:
        limit = max(1, min(20, int(limit or 5)))
    except Exception:
        limit = 5
    with _conn() as c:
        rows = c.execute(
            "SELECT s.id, s.chat_id, s.up_to_msg_id, s.text, s.created_at, s.model, ch.title "
            "FROM summaries s LEFT JOIN chats ch ON ch.id = s.chat_id "
            "WHERE s.text LIKE ? ORDER BY s.id DESC LIMIT ?",
            (f"%{q}%", limit),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_chat(chat_id: str) -> int:
    with _conn() as c:
        cur = c.execute("DELETE FROM messages WHERE chat_id=?", (chat_id,))
        n = cur.rowcount
        c.execute("DELETE FROM messages_fts WHERE chat_id=?", (chat_id,))
        c.execute("DELETE FROM chats WHERE id=?", (chat_id,))
    return n


def delete_message(msg_id: int) -> bool:
    with _conn() as c:
        row = c.execute("SELECT chat_id, ts FROM messages WHERE id=?", (msg_id,)).fetchone()
        if not row:
            return False
        c.execute("DELETE FROM messages WHERE id=?", (msg_id,))
        c.execute("DELETE FROM messages_fts WHERE chat_id=? AND ts=?", (row["chat_id"], row["ts"]))
    return True


def rename_chat(chat_id: str, title: str) -> bool:
    with _conn() as c:
        cur = c.execute(
            "UPDATE chats SET title=? WHERE id=?", (_short_title(title or "", 80), chat_id)
        )
    return cur.rowcount > 0


def _fts_query(q: str) -> str:
    """Аккуратный запрос для FTS5: экранируем спецсимволы, добавляем префикс."""
    words = re.findall(r"[\w\-]{2,}", (q or "").lower())
    if not words:
        return ""
    return " OR ".join(f'"{w}"*' for w in words[:8])


def recent(limit: int = 8) -> list:
    """Последние сообщения по всем чатам (для «что я делал раньше»)."""
    limit = max(1, min(30, int(limit or 8)))
    with _conn() as c:
        rows = c.execute(
            """
            SELECT m.chat_id, m.ts, m.role, m.content, ch.title
            FROM messages m LEFT JOIN chats ch ON ch.id = m.chat_id
            ORDER BY m.ts DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    out = []
    for r in rows:
        txt = re.sub(r"\s+", " ", r["content"] or "")
        out.append(
            {
                "chat_id": r["chat_id"],
                "title": r["title"] or "",
                "role": r["role"],
                "ts": r["ts"],
                "snippet": txt[:220],
            }
        )
    return out


def search(query: str, limit: int = 5) -> list:
    """Поиск по всей истории. FTS5, при неудаче — LIKE."""
    limit = max(1, min(20, int(limit or 5)))
    out = []
    fts = _fts_query(query)

    with _conn() as c:
        if fts:
            try:
                rows = c.execute(
                    """
                    SELECT f.chat_id, f.ts, f.content,
                           snippet(messages_fts, 0, '«', '»', '…', 24) AS snip
                    FROM messages_fts f
                    WHERE messages_fts MATCH ?
                    ORDER BY f.ts DESC
                    LIMIT ?
                    """,
                    (fts, limit),
                ).fetchall()
                for r in rows:
                    chat = c.execute(
                        "SELECT title FROM chats WHERE id=?", (r["chat_id"],)
                    ).fetchone()
                    role = c.execute(
                        "SELECT role FROM messages WHERE chat_id=? AND ts=? LIMIT 1",
                        (r["chat_id"], r["ts"]),
                    ).fetchone()
                    out.append(
                        {
                            "chat_id": r["chat_id"],
                            "title": (chat["title"] if chat else ""),
                            "role": (role["role"] if role else ""),
                            "ts": r["ts"],
                            "snippet": r["snip"],
                        }
                    )
            except Exception:
                out = []

        if not out:
            like = f"%{query.strip()}%"
            rows = c.execute(
                """
                SELECT chat_id, ts, role, content FROM messages
                WHERE content LIKE ? ORDER BY ts DESC LIMIT ?
                """,
                (like, limit),
            ).fetchall()
            for r in rows:
                chat = c.execute(
                    "SELECT title FROM chats WHERE id=?", (r["chat_id"],)
                ).fetchone()
                txt = re.sub(r"\s+", " ", r["content"])
                i = txt.lower().find((query or "").lower()[:40])
                frag = txt[max(0, i - 60): i + 120] if i >= 0 else txt[:160]
                out.append(
                    {
                        "chat_id": r["chat_id"],
                        "title": (chat["title"] if chat else ""),
                        "role": r["role"],
                        "ts": r["ts"],
                        "snippet": frag,
                    }
                )
    return out


init()
