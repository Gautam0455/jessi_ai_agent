import logging
import os
import sqlite3
import threading
import uuid
from pathlib import Path
import chromadb
from chromadb.utils import embedding_functions

DB = os.getenv("JESSI_DB", "jessi_memory.db")
CHROMA_DIR = os.getenv("JESSI_CHROMA_DIR", "chroma_db")
TRIGGERS = ("remember", "yaad rakh", "याद रख", "યાદ રાખ", "always use", "my preference", "note that")

logger = logging.getLogger("jessi")
_facts = None
_facts_lock = threading.Lock()
_facts_ready = threading.Event()
_preloading = False


def _get_facts():
    """Lazily initialize ChromaDB and the multilingual embedding model."""
    global _facts
    if _facts is None:
        with _facts_lock:
            if _facts is None:
                embed = embedding_functions.SentenceTransformerEmbeddingFunction(
                    model_name="intfloat/multilingual-e5-small"
                )
                _facts = chromadb.PersistentClient(path=CHROMA_DIR).get_or_create_collection(
                    "facts", embedding_function=embed
                )
                _facts_ready.set()
    return _facts


def preload_async():
    """Warm up ChromaDB and embedding model in the background without blocking startup or chat."""
    global _preloading
    if _facts is not None or _preloading:
        return
    _preloading = True

    def _loader():
        try:
            _get_facts()
        except Exception as exc:
            logger.warning("Background memory preload failed: %s", exc)
        finally:
            _facts_ready.set()

    threading.Thread(target=_loader, daemon=True).start()


def _run(sql, args=()):
    con = sqlite3.connect(DB)
    try:
        with con:
            rows = con.execute(sql, args).fetchall()
    finally:
        con.close()
    return rows


def init_db():
    _run(
        "CREATE TABLE IF NOT EXISTS messages ("
        "id INTEGER PRIMARY KEY, role TEXT, content TEXT, "
        "ts TEXT DEFAULT CURRENT_TIMESTAMP)"
    )
    _run(
        "CREATE TABLE IF NOT EXISTS work_steps ("
        "id INTEGER PRIMARY KEY, tool TEXT, args_json TEXT, "
        "status TEXT, result TEXT, ts TEXT DEFAULT (datetime('now', 'localtime')))"
    )
    _run(
        "CREATE TABLE IF NOT EXISTS session_notes ("
        "key TEXT PRIMARY KEY, value TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)"
    )
    _run(
        "UPDATE work_steps SET status = 'error', result = 'Interrupted' WHERE status = 'running'"
    )


def save_work_step(tool: str, args_json: str, status: str = "running", result: str = "") -> int:
    con = sqlite3.connect(DB)
    try:
        with con:
            cur = con.execute(
                "INSERT INTO work_steps (tool, args_json, status, result) VALUES (?, ?, ?, ?)",
                (tool, args_json, status, result),
            )
            return int(cur.lastrowid or 0)
    finally:
        con.close()


def update_work_step(step_id: int, status: str, result: str = "") -> None:
    if not step_id:
        return
    _run(
        "UPDATE work_steps SET status = ?, result = ? WHERE id = ?",
        (status, result, int(step_id)),
    )


def get_work_steps(limit: int = 200) -> list[dict]:
    rows = _run(
        "SELECT id, tool, args_json, status, result, ts FROM work_steps ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    return [
        {
            "id": r[0],
            "tool": r[1],
            "args_json": r[2],
            "status": r[3],
            "result": r[4],
            "ts": r[5],
        }
        for r in reversed(rows)
    ]


def remember(text):
    _get_facts().add(documents=[text], ids=[str(uuid.uuid4())])


def save_message(role, content):
    _run("INSERT INTO messages (role, content) VALUES (?, ?)", (role, content))
    if role == "user" and any(t in content.lower() for t in TRIGGERS):
        try:
            remember(content)
        except Exception as exc:
            logger.warning("Auto-remember failed: %s", exc)


def save_session_note(key: str, value: str) -> None:
    k = str(key or "").strip()[:120]
    v = str(value or "").strip()[:1000]
    if not k:
        return
    if not v:
        _run("DELETE FROM session_notes WHERE key = ?", (k,))
        return
    _run(
        "INSERT INTO session_notes (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP",
        (k, v),
    )


def get_session_notes(limit: int = 10) -> list[dict]:
    rows = _run(
        "SELECT key, value FROM session_notes ORDER BY updated_at DESC LIMIT ?",
        (max(1, int(limit or 10)),),
    )
    return [{"key": r[0], "value": r[1]} for r in rows]


def history(limit=10):
    rows = _run("SELECT role, content FROM messages ORDER BY id DESC LIMIT ?", (limit,))
    return [{"role": r, "content": c} for r, c in reversed(rows)]


def clean_history(limit: int = 12, max_chars: int = 8000, max_msg_chars: int = 1500) -> list[dict]:
    """Return balanced recent conversation history within a character budget, pruning stale orphaned user prompts."""
    raw = history(max(limit * 2, limit))
    if not raw:
        return []

    # Drop trailing unanswered user prompts left by interrupted turns so they don't hijack new commands,
    # and collapse consecutive user turns cleanly keeping the completed (user -> assistant) pairs.
    balanced: list[dict] = []
    for msg in raw:
        role = str(msg.get("role") or "").strip().lower()
        content = str(msg.get("content") or "").strip()
        if not content or role not in ("user", "assistant"):
            continue
        if len(content) > max_msg_chars:
            content = content[:max_msg_chars] + "\n...[truncated]"
        if role == "user":
            if balanced and balanced[-1]["role"] == "user":
                balanced[-1] = {"role": "user", "content": content}
            else:
                balanced.append({"role": "user", "content": content})
        else:
            balanced.append({"role": "assistant", "content": content})

    while balanced and balanced[-1]["role"] == "user":
        balanced.pop()

    if limit > 0 and len(balanced) > limit:
        balanced = balanced[-limit:]

    selected: list[dict] = []
    total = 0
    for msg in reversed(balanced):
        cost = len(msg["content"])
        if selected and total + cost > max_chars:
            break
        selected.append(msg)
        total += cost
    selected.reverse()
    return selected


def recall(query, n=5):
    if _facts is None:
        if _preloading and not _facts_ready.wait(timeout=0.2):
            return ""
        if not _preloading and not Path(CHROMA_DIR).exists():
            return ""
    facts = _get_facts()
    count = facts.count()
    if not count:
        return ""
    docs = facts.query(query_texts=[query], n_results=min(n, count))["documents"][0]
    return "\n".join(f"- {d}" for d in docs)


def recall_context(query: str, n: int = 5, max_chars: int = 1500) -> str:
    """Safely retrieve deduplicated semantic memories capped within max_chars."""
    q = str(query or "").strip()
    if not q:
        return ""
    try:
        raw = recall(q, n=n)
    except Exception as exc:
        logger.warning("Semantic recall failed: %s", exc)
        return ""
    if not raw:
        return ""
    seen: set[str] = set()
    lines: list[str] = []
    used = 0
    for line in raw.splitlines():
        norm = line.strip()
        if not norm or norm in seen:
            continue
        seen.add(norm)
        if lines and used + len(norm) + 1 > max_chars:
            break
        lines.append(norm[:max_chars])
        used += len(norm) + 1
    return "\n".join(lines)
