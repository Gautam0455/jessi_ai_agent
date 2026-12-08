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
TRIGGERS = ("remember", "yaad rakh", "याद रख", "યાદ રાખ")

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


def remember(text):
    _get_facts().add(documents=[text], ids=[str(uuid.uuid4())])


def save_message(role, content):
    _run("INSERT INTO messages (role, content) VALUES (?, ?)", (role, content))
    if role == "user" and any(t in content.lower() for t in TRIGGERS):
        remember(content)


def history(limit=10):
    rows = _run("SELECT role, content FROM messages ORDER BY id DESC LIMIT ?", (limit,))
    return [{"role": r, "content": c} for r, c in reversed(rows)]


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
