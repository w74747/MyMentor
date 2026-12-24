"""Postgres storage: agents, seen items (no repeats), knowledge chunks, digests, usage/costs, app audio & progress."""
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
ALTER TABLE agents ADD COLUMN IF NOT EXISTS topic TEXT NOT NULL DEFAULT '';
ALTER TABLE agents ADD COLUMN IF NOT EXISTS channels JSONB NOT NULL DEFAULT '[]';
ALTER TABLE agents ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'learn';
UPDATE agents SET topic = split_part(name, ' — ', 1) WHERE topic = '';
UPDATE agents SET feeds = '["https://www.imf.org/en/Blogs/rss", "https://www.brookings.edu/topic/economics/feed/"]'
  WHERE feeds::text LIKE '%economist.com%';
UPDATE agents SET feeds = feeds - 'https://hbrarabic.com/feed/' WHERE feeds ? 'https://hbrarabic.com/feed/';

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
ALTER TABLE items ADD COLUMN IF NOT EXISTS one_line TEXT NOT NULL DEFAULT '';
ALTER TABLE items ADD COLUMN IF NOT EXISTS image_url TEXT NOT NULL DEFAULT '';
ALTER TABLE items ADD COLUMN IF NOT EXISTS channel_id TEXT NOT NULL DEFAULT '';
ALTER TABLE items ADD COLUMN IF NOT EXISTS feedback INT;
CREATE INDEX IF NOT EXISTS items_source_idx ON items(source_id);
CREATE INDEX IF NOT EXISTS items_done_idx ON items(status, created_at DESC);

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
    agent_id INT REFERENCES agents(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE digests ALTER COLUMN agent_id DROP NOT NULL;
ALTER TABLE digests ADD COLUMN IF NOT EXISTS topic TEXT NOT NULL DEFAULT '';
ALTER TABLE digests ADD COLUMN IF NOT EXISTS item_ids JSONB NOT NULL DEFAULT '[]';

CREATE TABLE IF NOT EXISTS editions (
    id SERIAL PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'daily',
    brief TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE digests ADD COLUMN IF NOT EXISTS edition_id INT REFERENCES editions(id) ON DELETE SET NULL;
CREATE TABLE IF NOT EXISTS lists (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '#f5b301',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS list_entries (
    list_id INT NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    ref_id INT NOT NULL,
    added_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (list_id, kind, ref_id)
);

CREATE TABLE IF NOT EXISTS usage (
    id SERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    provider TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    input_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    units INT NOT NULL DEFAULT 0,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    batch BOOLEAN NOT NULL DEFAULT FALSE,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS usage_ts_idx ON usage(ts);

CREATE TABLE IF NOT EXISTS audio (
    kind TEXT NOT NULL,
    ref_id INT NOT NULL,
    mp3 BYTEA NOT NULL,
    duration DOUBLE PRECISION NOT NULL,
    peaks JSONB NOT NULL DEFAULT '[]',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, ref_id)
);
CREATE TABLE IF NOT EXISTS progress (
    kind TEXT NOT NULL,
    ref_id INT NOT NULL,
    position DOUBLE PRECISION NOT NULL DEFAULT 0,
    duration DOUBLE PRECISION NOT NULL DEFAULT 0,
    scroll DOUBLE PRECISION NOT NULL DEFAULT 0,
    opened BOOLEAN NOT NULL DEFAULT TRUE,
    done BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, ref_id)
);

-- العقل: story threads, dated key points with official checks, and what changed each time
CREATE TABLE IF NOT EXISTS threads (
    id SERIAL PRIMARY KEY,
    topic TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    entities JSONB NOT NULL DEFAULT '[]',
    embedding REAL[],
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS threads_topic_idx ON threads(topic, updated_at DESC);
CREATE TABLE IF NOT EXISTS facts (
    id SERIAL PRIMARY KEY,
    thread_id INT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    item_id INT REFERENCES items(id) ON DELETE SET NULL,
    fact TEXT NOT NULL,
    happened TEXT NOT NULL DEFAULT '',
    needs_check BOOLEAN NOT NULL DEFAULT FALSE,
    verdict TEXT NOT NULL DEFAULT '',
    ref_title TEXT NOT NULL DEFAULT '',
    ref_url TEXT NOT NULL DEFAULT '',
    ref_note TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS facts_thread_idx ON facts(thread_id, created_at);
CREATE TABLE IF NOT EXISTS thread_links (
    thread_id INT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    item_id INT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    analysis TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (thread_id, item_id)
);
"""


@contextmanager
def conn():
    with psycopg.connect(config.DATABASE_URL, row_factory=dict_row, autocommit=True) as c:
        yield c


def init():
    with conn() as c:
        c.execute(SCHEMA)
    _group_old_digests()
    _speech_migration()
    import sys
    from . import seeds
    seeds.add_news_topics(sys.modules[__name__])


def _speech_migration():
    if get_setting("speech_version") != "madar-1":   # once per voice engine change: regenerate audio
        q("DELETE FROM audio")
        set_setting("speech_version", "madar-1")
    q("DELETE FROM usage WHERE provider='azure-speech'")
    if (get_setting("tts_voice") or "").startswith("ar-"):
        q("DELETE FROM settings WHERE key='tts_voice'")


def _group_old_digests():
    """Digests written before editions existed: one edition per day (Muscat time)."""
    days = q("""SELECT (created_at AT TIME ZONE %s)::date AS d, min(created_at) AS t, array_agg(id) AS ids
                FROM digests WHERE edition_id IS NULL GROUP BY 1 ORDER BY 1""", (config.TIMEZONE,))
    for day in days:
        eid = q("INSERT INTO editions(kind, created_at) VALUES ('daily', %s) RETURNING id", (day["t"],), one=True)["id"]
        q("UPDATE digests SET edition_id=%s WHERE id = ANY(%s)", (eid, day["ids"]))


def q(sql, args=(), one=False):
    with conn() as c:
        cur = c.execute(sql, args)
        if cur.description is None:
            return None
        return cur.fetchone() if one else cur.fetchall()


# ---------- settings ----------
def get_setting(key, default=None):
    row = q("SELECT value FROM settings WHERE key=%s", (key,), one=True)
    return row["value"] if row else default


def set_setting(key, value):
    q("INSERT INTO settings(key, value) VALUES (%s, %s) "
      "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, str(value)))


# ---------- agents ----------
def list_agents(active_only=False):
    return q("SELECT * FROM agents" + (" WHERE active" if active_only else "") + " ORDER BY id")


def get_agent(agent_id):
    return q("SELECT * FROM agents WHERE id=%s", (agent_id,), one=True)


def create_agent(name, kind, description="", queries=None, feeds=None, languages="ar,en", topic="", mode="learn"):
    return q(
        "INSERT INTO agents(name, kind, description, queries, feeds, languages, topic, mode) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (name, kind, description, json.dumps(queries or [], ensure_ascii=False),
         json.dumps(feeds or []), languages, topic or name, mode), one=True)


def update_agent(agent_id, **fields):
    if not fields:
        return
    cols, vals = [], []
    for k, v in fields.items():
        if k in ("queries", "feeds", "channels"):
            v = json.dumps(v, ensure_ascii=False)
        cols.append(f"{k}=%s")
        vals.append(v)
    vals.append(agent_id)
    q(f"UPDATE agents SET {', '.join(cols)} WHERE id=%s", vals)


def delete_agent(agent_id):
    q("DELETE FROM agents WHERE id=%s", (agent_id,))


def agent_count():
    return q("SELECT count(*) AS n FROM agents", one=True)["n"]


# ---------- items ----------
def seen_source_ids(agent_id, source_ids, max_attempts=3):
    """Source ids this agent must not process again:
    learned / low value / duplicate by ANY agent (never read twice), rejected by this agent,
    or failed for this agent max_attempts times (earlier failures are retried)."""
    if not source_ids:
        return set()
    rows = q(
        """SELECT source_id FROM items WHERE source_id = ANY(%s) AND (
               status IN ('done', 'low_value', 'duplicate')
               OR (agent_id = %s AND status = 'rejected')
               OR (agent_id = %s AND status = 'failed' AND attempts >= %s))""",
        (list(source_ids), agent_id, agent_id, max_attempts))
    return {r["source_id"] for r in rows}


def gemini_uses_today():
    return q("SELECT count(*) AS n FROM items WHERE content_method='gemini' "
             "AND created_at > now() - interval '24 hours'", one=True)["n"]


def save_item(agent_id, source_id, url, title="", author="", published_at=None, content="",
              content_method="", summary="", score=None, status="done", error="",
              one_line="", image_url="", channel_id=""):
    failed = 1 if status == "failed" else 0
    return q(
        """INSERT INTO items(agent_id, source_id, url, title, author, published_at, content,
                             content_method, summary, score, status, error, attempts,
                             one_line, image_url, channel_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (agent_id, source_id) DO UPDATE SET
             content=EXCLUDED.content, content_method=EXCLUDED.content_method,
             summary=EXCLUDED.summary, score=EXCLUDED.score, status=EXCLUDED.status,
             error=EXCLUDED.error, one_line=EXCLUDED.one_line,
             image_url=COALESCE(NULLIF(EXCLUDED.image_url, ''), items.image_url),
             attempts=items.attempts + %s, created_at=now()
           RETURNING id""",
        (agent_id, source_id, url, (title or "")[:500], (author or "")[:300], published_at, content,
         content_method, summary, score, status, (error or "")[:1000], failed,
         one_line or "", image_url or "", channel_id or "", failed), one=True)["id"]


def get_item(item_id):
    return q("SELECT i.*, a.topic, a.kind FROM items i JOIN agents a ON a.id=i.agent_id WHERE i.id=%s",
             (item_id,), one=True)


def recent_items(agent_id=None, limit=40):
    sql = "SELECT id, agent_id, url, title, summary, created_at FROM items WHERE status='done'"
    args = []
    if agent_id:
        sql += " AND agent_id=%s"
        args.append(agent_id)
    sql += " ORDER BY created_at DESC LIMIT %s"
    args.append(limit)
    return q(sql, args)


def agent_stats(agent_id):
    return q("SELECT count(*) FILTER (WHERE status='done') AS done, "
             "count(*) FILTER (WHERE status<>'done') AS skipped FROM items WHERE agent_id=%s",
             (agent_id,), one=True)


def set_feedback(item_id, value):
    q("UPDATE items SET feedback=%s WHERE id=%s", (value, item_id))


def feedback_examples(topic, limit=12):
    """Titles/sources the owner liked or disliked in this topic: used to steer selection."""
    rows = q("""SELECT i.title, i.author, i.feedback FROM items i JOIN agents a ON a.id=i.agent_id
                WHERE a.topic=%s AND i.feedback IS NOT NULL ORDER BY i.created_at DESC LIMIT %s""",
             (topic, limit * 2))
    liked = [f"{r['title']} ({r['author']})" for r in rows if r["feedback"] > 0][:limit]
    disliked = [f"{r['title']} ({r['author']})" for r in rows if r["feedback"] < 0][:limit]
    return liked, disliked


def channel_candidates(agent_id, min_items=2, min_score=8):
    """Channels that produced several high-value videos for this agent."""
    return q("""SELECT channel_id, max(author) AS title, count(*) AS n FROM items
                WHERE agent_id=%s AND status='done' AND score >= %s AND channel_id <> ''
                GROUP BY channel_id HAVING count(*) >= %s""", (agent_id, min_score, min_items))


# ---------- chunks (knowledge base for Q&A) ----------
def save_chunks(item_id, agent_id, texts, embeddings):
    with conn() as c, c.cursor() as cur:
        cur.executemany(
            "INSERT INTO chunks(item_id, agent_id, text, embedding) VALUES (%s,%s,%s,%s)",
            [(item_id, agent_id, t, e) for t, e in zip(texts, embeddings)])


def all_chunks(agent_id=None):
    sql = ("SELECT ch.id, ch.agent_id, ch.text, ch.embedding, i.url, i.title "
           "FROM chunks ch JOIN items i ON i.id = ch.item_id WHERE ch.embedding IS NOT NULL")
    args = []
    if agent_id:
        sql += " AND ch.agent_id=%s"
        args.append(agent_id)
    return q(sql, args)


# ---------- digests ----------
def save_digest(topic, text, item_ids, agent_id=None):
    return q("INSERT INTO digests(agent_id, topic, text, item_ids) VALUES (%s,%s,%s,%s) RETURNING id",
             (agent_id, topic, text, json.dumps(item_ids)), one=True)["id"]


def get_digest(digest_id):
    return q("SELECT * FROM digests WHERE id=%s", (digest_id,), one=True)


# ---------- editions (one inbox message per day, plus extras on demand) ----------
def create_edition(kind, brief, digest_ids):
    eid = q("INSERT INTO editions(kind, brief) VALUES (%s,%s) RETURNING id", (kind, brief), one=True)["id"]
    q("UPDATE digests SET edition_id=%s WHERE id = ANY(%s)", (eid, list(digest_ids)))
    return eid


def get_edition(eid):
    e = q("SELECT * FROM editions WHERE id=%s", (eid,), one=True)
    if not e:
        return None
    e["digests"] = q("SELECT id, topic, text, item_ids FROM digests WHERE edition_id=%s ORDER BY id", (eid,))
    return e


# ---------- favourite lists ----------
def lists_all():
    return q("""SELECT l.id, l.name, l.color, count(e.ref_id) AS count FROM lists l
                LEFT JOIN list_entries e ON e.list_id = l.id GROUP BY l.id ORDER BY l.created_at""")


def list_create(name, color):
    return q("INSERT INTO lists(name, color) VALUES (%s,%s) RETURNING id, name, color", (name[:60], color), one=True)


def list_update(list_id, name=None, color=None):
    if name:
        q("UPDATE lists SET name=%s WHERE id=%s", (name[:60], list_id))
    if color:
        q("UPDATE lists SET color=%s WHERE id=%s", (color, list_id))


def list_delete(list_id):
    q("DELETE FROM lists WHERE id=%s", (list_id,))


def list_toggle(list_id, kind, ref_id, on):
    if on:
        q("INSERT INTO list_entries(list_id, kind, ref_id) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
          (list_id, kind, ref_id))
    else:
        q("DELETE FROM list_entries WHERE list_id=%s AND kind=%s AND ref_id=%s", (list_id, kind, ref_id))


def lists_of(kind, ref_id):
    return [r["list_id"] for r in q("SELECT list_id FROM list_entries WHERE kind=%s AND ref_id=%s", (kind, ref_id))]


# ---------- usage ----------
def add_usage(provider, model="", input_tokens=0, output_tokens=0, units=0, cost_usd=0.0,
              batch=False, note=""):
    q("INSERT INTO usage(provider, model, input_tokens, output_tokens, units, cost_usd, batch, note) "
      "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
      (provider, model, int(input_tokens or 0), int(output_tokens or 0), int(units or 0),
       float(cost_usd or 0), batch, note[:200]))


def spend_by_provider(since_sql):
    return q(f"""SELECT provider, sum(cost_usd) AS cost, sum(units) AS units,
                        sum(input_tokens) AS inp, sum(output_tokens) AS out
                 FROM usage WHERE ts >= {since_sql} GROUP BY provider ORDER BY 2 DESC""")


def spend_since(ts=None, provider=None, since_sql=None):
    sql = "SELECT COALESCE(sum(cost_usd),0) AS c, COALESCE(sum(units),0) AS u FROM usage WHERE TRUE"
    args = []
    if ts:
        sql += " AND ts >= %s"
        args.append(ts)
    if since_sql:
        sql += f" AND ts >= {since_sql}"
    if provider:
        sql += " AND provider=%s"
        args.append(provider)
    return q(sql, args, one=True)


# ---------- app: audio + progress ----------
def get_audio_meta(kind, ref_id):
    return q("SELECT duration, peaks FROM audio WHERE kind=%s AND ref_id=%s", (kind, ref_id), one=True)


def get_audio_bytes(kind, ref_id):
    row = q("SELECT mp3 FROM audio WHERE kind=%s AND ref_id=%s", (kind, ref_id), one=True)
    return bytes(row["mp3"]) if row else None


def save_audio(kind, ref_id, mp3, duration, peaks):
    q("""INSERT INTO audio(kind, ref_id, mp3, duration, peaks) VALUES (%s,%s,%s,%s,%s)
         ON CONFLICT (kind, ref_id) DO UPDATE SET mp3=EXCLUDED.mp3, duration=EXCLUDED.duration,
         peaks=EXCLUDED.peaks, created_at=now()""", (kind, ref_id, mp3, duration, json.dumps(peaks)))


def clear_audio():
    q("DELETE FROM audio")


def get_progress(kind, ref_id):
    return q("SELECT position, duration, scroll, done FROM progress WHERE kind=%s AND ref_id=%s",
             (kind, ref_id), one=True)


def save_progress(kind, ref_id, position=0, duration=0, scroll=0, done=False):
    q("""INSERT INTO progress(kind, ref_id, position, duration, scroll, done) VALUES (%s,%s,%s,%s,%s,%s)
         ON CONFLICT (kind, ref_id) DO UPDATE SET position=EXCLUDED.position,
           duration=GREATEST(EXCLUDED.duration, progress.duration), scroll=EXCLUDED.scroll,
           done=progress.done OR EXCLUDED.done, updated_at=now()""",
      (kind, ref_id, position, duration, scroll, done))


def _filters(alias, kind, topic, list_id, date_from, date_to):
    where, args = [], []
    if date_from:
        where.append(f"{alias}.created_at >= (%s::date::timestamp AT TIME ZONE %s)")
        args += [date_from, config.TIMEZONE]
    if date_to:
        where.append(f"{alias}.created_at < ((%s::date + 1)::timestamp AT TIME ZONE %s)")
        args += [date_to, config.TIMEZONE]
    if list_id:
        where.append(f"EXISTS (SELECT 1 FROM list_entries le WHERE le.list_id=%s AND le.kind=%s AND le.ref_id={alias}.id)")
        args += [list_id, kind]
    if topic:
        if kind == "edition":
            where.append(f"EXISTS (SELECT 1 FROM digests dd WHERE dd.edition_id={alias}.id AND dd.topic=%s)")
        else:
            where.append("a.topic=%s")
        args.append(topic)
    return (" AND " + " AND ".join(where)) if where else "", args


def _stars(kind, alias):
    return f"""(SELECT COALESCE(json_agg(json_build_object('id', l.id, 'color', l.color, 'name', l.name)), '[]')
               FROM list_entries le JOIN lists l ON l.id=le.list_id WHERE le.kind='{kind}' AND le.ref_id={alias}.id) AS lists"""


def feed_items(page=1, size=10, topic=None, list_id=None, date_from=None, date_to=None):
    cond, args = _filters("i", "item", topic, list_id, date_from, date_to)
    base = f"FROM items i JOIN agents a ON a.id = i.agent_id WHERE i.status='done'{cond}"
    total = q(f"SELECT count(*) AS n {base}", args, one=True)["n"]
    rows = q(f"""SELECT i.id, i.title, i.author, i.url, i.image_url, i.one_line, i.created_at, i.score,
                       i.feedback, a.kind, a.topic, p.position, p.duration, p.done, (p.kind IS NOT NULL) AS opened,
                       EXISTS (SELECT 1 FROM audio au WHERE au.kind='item' AND au.ref_id=i.id) AS has_audio,
                       {_stars('item', 'i')}
                {base.replace("WHERE i.status", "LEFT JOIN progress p ON p.kind='item' AND p.ref_id=i.id WHERE i.status")}
                ORDER BY i.created_at DESC, i.id DESC LIMIT %s OFFSET %s""", args + [size, (page - 1) * size])
    return rows, total


def feed_editions(page=1, size=10, topic=None, list_id=None, date_from=None, date_to=None):
    cond, args = _filters("e", "edition", topic, list_id, date_from, date_to)
    total = q(f"SELECT count(*) AS n FROM editions e WHERE TRUE{cond}", args, one=True)["n"]
    rows = q(f"""SELECT e.id, e.kind, e.created_at, left(e.brief, 400) AS brief,
                   (SELECT COALESCE(json_agg(d.topic ORDER BY d.id), '[]') FROM digests d WHERE d.edition_id=e.id) AS topics,
                   (SELECT COALESCE(sum(jsonb_array_length(d.item_ids)), 0) FROM digests d WHERE d.edition_id=e.id) AS count,
                   (SELECT left(d.text, 300) FROM digests d WHERE d.edition_id=e.id ORDER BY d.id LIMIT 1) AS first_text,
                   (SELECT i.image_url FROM digests d, jsonb_array_elements_text(d.item_ids) x(iid)
                      JOIN items i ON i.id = x.iid::int WHERE d.edition_id=e.id AND i.image_url<>'' LIMIT 1) AS image,
                   p.position, p.duration, p.done, (p.kind IS NOT NULL) AS opened,
                   EXISTS (SELECT 1 FROM audio au WHERE au.kind='edition' AND au.ref_id=e.id) AS has_audio,
                   {_stars('edition', 'e')}
                FROM editions e LEFT JOIN progress p ON p.kind='edition' AND p.ref_id=e.id
                WHERE TRUE{cond} ORDER BY e.created_at DESC, e.id DESC LIMIT %s OFFSET %s""",
             args + [size, (page - 1) * size])
    return rows, total


def topics():
    return [r["topic"] for r in q("SELECT DISTINCT topic FROM agents WHERE topic<>'' ORDER BY topic")]
