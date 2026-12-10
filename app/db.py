"""Postgres storage: agents, seen items (no repeats), knowledge chunks, digests."""
import json
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agents (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('youtube', 'articles')),
    description TEXT NOT NULL DEFAULT '',
    queries JSONB NOT NULL DEFAULT '[]',
    feeds JSONB NOT NULL DEFAULT '[]',
    languages TEXT NOT NULL DEFAULT 'ar,en',
    active BOOLEAN NOT NULL DEFAULT TRUE,
    knowledge TEXT NOT NULL DEFAULT '',
    last_run TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS items (
    id SERIAL PRIMARY KEY,
    agent_id INT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    published_at TIMESTAMPTZ,
    content TEXT NOT NULL DEFAULT '',
    content_method TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    score INT,
    status TEXT NOT NULL DEFAULT 'new',
    error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (agent_id, source_id)
);
CREATE INDEX IF NOT EXISTS items_agent_idx ON items(agent_id, created_at DESC);
ALTER TABLE items ADD COLUMN IF NOT EXISTS attempts INT NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS items_source_idx ON items(source_id);
CREATE TABLE IF NOT EXISTS chunks (
    id SERIAL PRIMARY KEY,
    item_id INT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    agent_id INT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    embedding REAL[]
);
CREATE INDEX IF NOT EXISTS chunks_agent_idx ON chunks(agent_id);
CREATE TABLE IF NOT EXISTS digests (
    id SERIAL PRIMARY KEY,
    agent_id INT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


@contextmanager
def conn():
    url = config.DATABASE_URL
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as c:
        yield c


def init():
    with conn() as c:
        c.execute(SCHEMA)


# ---------- settings ----------
def get_setting(key, default=None):
    with conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key=%s", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    with conn() as c:
        c.execute(
            "INSERT INTO settings(key, value) VALUES (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (key, str(value)),
        )


# ---------- agents ----------
def list_agents(active_only=False):
    q = "SELECT * FROM agents"
    if active_only:
        q += " WHERE active"
    q += " ORDER BY id"
    with conn() as c:
        return c.execute(q).fetchall()


def get_agent(agent_id):
    with conn() as c:
        return c.execute("SELECT * FROM agents WHERE id=%s", (agent_id,)).fetchone()


def create_agent(name, kind, description="", queries=None, feeds=None, languages="ar,en"):
    with conn() as c:
        return c.execute(
            "INSERT INTO agents(name, kind, description, queries, feeds, languages) "
            "VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
            (name, kind, description, json.dumps(queries or [], ensure_ascii=False),
             json.dumps(feeds or []), languages),
        ).fetchone()


def update_agent(agent_id, **fields):
    if not fields:
        return
    cols, vals = [], []
    for k, v in fields.items():
        if k in ("queries", "feeds"):
            v = json.dumps(v, ensure_ascii=False)
        cols.append(f"{k}=%s")
        vals.append(v)
    vals.append(agent_id)
    with conn() as c:
        c.execute(f"UPDATE agents SET {', '.join(cols)} WHERE id=%s", vals)


def delete_agent(agent_id):
    with conn() as c:
        c.execute("DELETE FROM agents WHERE id=%s", (agent_id,))


def agent_count():
    with conn() as c:
        return c.execute("SELECT count(*) AS n FROM agents").fetchone()["n"]


# ---------- items ----------
def seen_source_ids(agent_id, source_ids, max_attempts=3):
    """Return the source_ids that must not be processed again by this agent:
    - learned (or judged low value / duplicate) by ANY agent → never read twice;
    - rejected by this agent;
    - failed for this agent max_attempts times (earlier failures are retried)."""
    if not source_ids:
        return set()
    with conn() as c:
        rows = c.execute(
            """SELECT source_id FROM items WHERE source_id = ANY(%s) AND (
                   status IN ('done', 'low_value', 'duplicate')
                   OR (agent_id = %s AND status = 'rejected')
                   OR (agent_id = %s AND status = 'failed' AND attempts >= %s))""",
            (list(source_ids), agent_id, agent_id, max_attempts),
        ).fetchall()
    return {r["source_id"] for r in rows}


def gemini_uses_today():
    with conn() as c:
        return c.execute(
            "SELECT count(*) AS n FROM items WHERE content_method='gemini' "
            "AND created_at > now() - interval '24 hours'").fetchone()["n"]


def save_item(agent_id, source_id, url, title="", author="", published_at=None,
              content="", content_method="", summary="", score=None, status="done", error=""):
    with conn() as c:
        return c.execute(
            """INSERT INTO items(agent_id, source_id, url, title, author, published_at, content,
                                 content_method, summary, score, status, error, attempts)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (agent_id, source_id) DO UPDATE SET
                 content=EXCLUDED.content, content_method=EXCLUDED.content_method,
                 summary=EXCLUDED.summary, score=EXCLUDED.score,
                 status=EXCLUDED.status, error=EXCLUDED.error,
                 attempts=items.attempts + %s, created_at=now()
               RETURNING id""",
            (agent_id, source_id, url, title[:500], author[:300], published_at, content,
             content_method, summary, score, status, error[:1000],
             1 if status == "failed" else 0, 1 if status == "failed" else 0),
        ).fetchone()["id"]


def recent_items(agent_id=None, limit=40):
    q = "SELECT id, agent_id, url, title, summary, created_at FROM items WHERE status='done'"
    args = []
    if agent_id:
        q += " AND agent_id=%s"
        args.append(agent_id)
    q += " ORDER BY created_at DESC LIMIT %s"
    args.append(limit)
    with conn() as c:
        return c.execute(q, args).fetchall()


def agent_stats(agent_id):
    with conn() as c:
        return c.execute(
            "SELECT count(*) FILTER (WHERE status='done') AS done, "
            "count(*) FILTER (WHERE status<>'done') AS skipped FROM items WHERE agent_id=%s",
            (agent_id,),
        ).fetchone()


# ---------- chunks (knowledge base for Q&A) ----------
def save_chunks(item_id, agent_id, texts, embeddings):
    with conn() as c:
        with c.cursor() as cur:
            cur.executemany(
                "INSERT INTO chunks(item_id, agent_id, text, embedding) VALUES (%s,%s,%s,%s)",
                [(item_id, agent_id, t, e) for t, e in zip(texts, embeddings)],
            )


def all_chunks(agent_id=None):
    q = ("SELECT ch.id, ch.agent_id, ch.text, ch.embedding, i.url, i.title "
         "FROM chunks ch JOIN items i ON i.id = ch.item_id WHERE ch.embedding IS NOT NULL")
    args = []
    if agent_id:
        q += " AND ch.agent_id=%s"
        args.append(agent_id)
    with conn() as c:
        return c.execute(q, args).fetchall()


# ---------- digests ----------
def save_digest(agent_id, text):
    with conn() as c:
        c.execute("INSERT INTO digests(agent_id, text) VALUES (%s,%s)", (agent_id, text))
