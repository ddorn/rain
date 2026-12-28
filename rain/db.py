"""SQLite storage for rain: sources, droplets, runs, usage, settings."""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id            INTEGER PRIMARY KEY,
    kind          TEXT NOT NULL,               -- 'url' | 'block'
    key           TEXT NOT NULL UNIQUE,        -- normalized url, or 'block:<crashpad datetime>'
    url           TEXT,
    title         TEXT,                        -- as reported by the model, not the fetcher
    author        TEXT,                        -- person, "First Author et al.", or organisation
    block_text    TEXT,
    text_hash     TEXT,
    summary       TEXT,
    status        TEXT NOT NULL DEFAULT 'pending',  -- pending|ok|failed|skipped
    error         TEXT,
    attempts      INTEGER NOT NULL DEFAULT 0,
    content_chars INTEGER,
    content_path  TEXT,
    first_seen    TEXT,                        -- earliest crashpad datetime mentioning it
    last_seen     TEXT,                        -- latest crashpad datetime mentioning it
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sources_status ON sources(status);
CREATE INDEX IF NOT EXISTS idx_sources_last_seen ON sources(last_seen);

CREATE TABLE IF NOT EXISTS mentions (
    id          INTEGER PRIMARY KEY,
    source_id   INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    crashpad_at TEXT NOT NULL,                 -- 'YYYY-MM-DD HH:MM'
    created_at  TEXT NOT NULL,
    UNIQUE(source_id, crashpad_at)
);
CREATE INDEX IF NOT EXISTS idx_mentions_source ON mentions(source_id);

CREATE TABLE IF NOT EXISTS droplets (
    id             INTEGER PRIMARY KEY,
    source_id      INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    title          TEXT NOT NULL,
    body           TEXT NOT NULL,
    priority       REAL NOT NULL,              -- raw 1-10 from the model
    rank_in_source INTEGER NOT NULL,           -- 1 = highest priority within its source
    adj_priority   REAL NOT NULL,              -- rank-normalised, boosts tails of small sources
    links          TEXT,                       -- JSON [{title,url}]
    run_id         INTEGER,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_droplets_source ON droplets(source_id, rank_in_source);

-- Full-text index over everything the search box should match. This keeps its own
-- copy of the text (rather than content='') so that DELETE and snippet() both work.
CREATE VIRTUAL TABLE IF NOT EXISTS droplet_fts USING fts5(
    title, body, source_title, block_text,
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,                 -- 'daily' | 'backfill' | 'manual'
    status      TEXT NOT NULL,                 -- running|ok|failed|aborted|skipped
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    duration_s  REAL,
    stats       TEXT,                          -- JSON
    error       TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES runs(id) ON DELETE CASCADE,
    ts     TEXT NOT NULL,
    level  TEXT NOT NULL,                      -- info|warn|error
    msg    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, id);
CREATE INDEX IF NOT EXISTS idx_events_level ON events(level, id);

CREATE TABLE IF NOT EXISTS usage_snapshots (
    id             INTEGER PRIMARY KEY,
    ts             TEXT NOT NULL,
    phase          TEXT,                       -- 'before' | 'after' | 'poll'
    run_id         INTEGER,
    five_hour      REAL,
    seven_day      REAL,
    five_hour_reset TEXT,
    seven_day_reset TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_snapshots(ts);

CREATE TABLE IF NOT EXISTS claude_calls (
    id          INTEGER PRIMARY KEY,
    run_id      INTEGER,
    source_id   INTEGER,
    ts          TEXT NOT NULL,
    kind        TEXT NOT NULL,                 -- 'url' | 'block'
    model       TEXT,
    ok          INTEGER NOT NULL,
    duration_ms REAL,
    cost_usd    REAL,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    thinking_tokens INTEGER,
    error       TEXT
);
CREATE INDEX IF NOT EXISTS idx_calls_ts ON claude_calls(ts);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Droplets you have read. Kept out of the feed, but still fully searchable, so this
-- is a separate table from `droplets`: generated content on one side, your state on
-- the other. ON DELETE CASCADE because a reprocessed source writes brand-new droplets
-- that you have not read.
CREATE TABLE IF NOT EXISTS reads (
    droplet_id INTEGER PRIMARY KEY REFERENCES droplets(id) ON DELETE CASCADE,
    read_at    TEXT NOT NULL,
    dwell_ms   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_reads_at ON reads(read_at);

-- Letters written by Opus: the daily newsletter and the occasional essay.
CREATE TABLE IF NOT EXISTS digests (
    id           INTEGER PRIMARY KEY,
    kind         TEXT NOT NULL,                -- 'daily' | 'essay'
    status       TEXT NOT NULL,                -- ok | failed | empty
    title        TEXT,
    topic        TEXT,                         -- essay: the thread it follows, to avoid repeats
    body         TEXT,                         -- markdown
    status_md    TEXT,                         -- pipeline status block (daily)
    period_start TEXT,                         -- crashpad time window covered (daily)
    period_end   TEXT,
    source_ids   TEXT,                         -- JSON list
    run_id       INTEGER,
    cost_usd     REAL,
    error        TEXT,
    emailed_at   TEXT,
    email_error  TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_digests_kind ON digests(kind, id);

-- What Readeck knows about each link: which bookmark holds its text, and its byline.
CREATE TABLE IF NOT EXISTS readeck_items (
    url         TEXT PRIMARY KEY,              -- normalised, the same as sources.key
    bookmark_id TEXT NOT NULL,
    title       TEXT,
    authors     TEXT,                          -- "; "-separated
    site        TEXT,
    is_feed     INTEGER NOT NULL DEFAULT 0,    -- carries the label Miniflux pushes with
    has_article INTEGER NOT NULL DEFAULT 0,
    is_read     INTEGER NOT NULL DEFAULT 0,    -- finished or archived in Readeck
    published   TEXT,                          -- YYYY-MM-DD, when Readeck knows it
    updated_at  TEXT NOT NULL
);

-- Persistent manual feed ordering: droplet pinned directly after another droplet.
CREATE TABLE IF NOT EXISTS feed_order (
    droplet_id       INTEGER PRIMARY KEY REFERENCES droplets(id) ON DELETE CASCADE,
    after_droplet_id INTEGER NOT NULL REFERENCES droplets(id) ON DELETE CASCADE,
    created_at       TEXT NOT NULL
);
"""

DEFAULT_SETTINGS: dict[str, str] = {
    "rank.gravity": "1.8",
    "rank.source_fatigue": "0.3",
    "rank.day_fatigue": "0.6",
    "ui.show_priority": "0",
    "pipeline.max_five_hour_pct": "85",
    "pipeline.max_seven_day_pct": "92",
    "pipeline.min_content_chars": "1500",
    "pipeline.backfill_days": "30",
    "pipeline.daily_days": "14",
    "pipeline.pause_seconds": "5",
    "pipeline.max_sources_per_run": "40",
    # 0 = never idle. Upstream holds back the archive top-up when nothing was read on the
    # website for this many days; this fork ships without the website, so nothing ever is.
    "pipeline.idle_days": "0",
    "pipeline.topup_target": "6",
    "pipeline.topup_recency_ratio": "10",
    "pipeline.revisit_per_run": "1",           # already-read bookmarks brought back each day
    "letters.daily_enabled": "1",
    "letters.essay_every_days": "7",
    "letters.essay_weekday": "5",              # 0 = Monday; 5 = Saturday; -1 = any day
    "letters.essay_window_days": "180",
    "letters.essay_n_sources": "5",
    "letters.model": "claude-opus-5-5",
    # Retried with when the letter model's safeguards refuse a prompt; empty = no retry.
    "letters.fallback_model": "claude-sonnet-5-5",
    # 0 = letters only: links are still fetched for the letter, but no droplets are
    # generated for the feed, which saves the Sonnet calls.
    "pipeline.make_droplets": "1",
    # A daily run stops taking new sources after this long, so the letter is on time.
    "pipeline.max_minutes": "50",
}


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _score(adj_priority: float | None, age_hours: float | None,
           gravity: float | None) -> float:
    """Feed weight: S / (T + 2)^g, registered as a SQL function.

    S is the adjusted priority, T the age in hours, g the gravity exponent. The +2
    keeps a brand-new droplet finite and softens the first couple of hours.
    """
    if adj_priority is None:
        return 0.0
    t = max(0.0, age_hours or 0.0)
    g = 1.8 if gravity is None else gravity
    return adj_priority / math.pow(t + 2.0, g)


def connect(path=None) -> sqlite3.Connection:
    # FastAPI opens a request's connection in a worker thread and then runs an async
    # handler on the event loop, so one request can touch it from two threads. Each
    # connection still belongs to a single request and is never used concurrently.
    conn = sqlite3.connect(str(path or config.DB_PATH), timeout=30.0,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.create_function("rain_score", 3, _score, deterministic=True)
    return conn


def init(conn: sqlite3.Connection) -> None:
    _migrate_fts(conn)
    conn.executescript(SCHEMA)
    _migrate_columns(conn)
    _migrate_prompt_copies(conn)
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
    # The first deploy stored the old default of 5. Moved once, so a 5 set on purpose
    # afterwards stays.
    if conn.execute("SELECT 1 FROM settings WHERE key = 'migrated.topup_8'").fetchone() is None:
        conn.execute("UPDATE settings SET value = '8' WHERE key = 'pipeline.topup_target' "
                     "AND value = '5'")
        conn.execute("INSERT INTO settings(key, value) VALUES ('migrated.topup_8', '1')")
    # Eight made the letter a little long in use. Moved once, like the step before.
    if conn.execute("SELECT 1 FROM settings WHERE key = 'migrated.topup_6'").fetchone() is None:
        conn.execute("UPDATE settings SET value = '6' WHERE key = 'pipeline.topup_target' "
                     "AND value = '8'")
        conn.execute("INSERT INTO settings(key, value) VALUES ('migrated.topup_6', '1')")
    conn.commit()


def _migrate_fts(conn: sqlite3.Connection) -> None:
    """Early builds used a contentless FTS table, which supports neither DELETE
    nor snippet(). Rebuild it in place if that is what is on disk."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='droplet_fts'"
    ).fetchone()
    if row is None or "content=''" not in (row["sql"] or ""):
        return
    conn.execute("DROP TABLE droplet_fts")
    conn.commit()
    conn.executescript(SCHEMA)
    fts_rebuild(conn)


def _migrate_columns(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created.

    CREATE TABLE IF NOT EXISTS silently does nothing on an existing table, so new
    columns have to be added explicitly.
    """
    wanted = {
        "sources": {"author": "TEXT", "hidden_at": "TEXT",
                    "report": "TEXT",          # #rain: the deep-research report, markdown
                    "images": "TEXT",          # tweets: JSON list of local image paths
                    "origin": "TEXT"},         # NULL = saved by hand; else the feed's site
        "digests": {"vcard_json": "TEXT"},     # daily: the vcard or highlight atop it
        "readeck_items": {"is_read": "INTEGER NOT NULL DEFAULT 0", "published": "TEXT"},
        "claude_calls": {"thinking_tokens": "INTEGER"},
    }
    for table, columns in wanted.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns.items():
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    # Settings from the previous additive scoring model, now unused.
    for stale in ("rank.w_priority", "rank.w_age", "rank.half_life_days"):
        conn.execute("DELETE FROM settings WHERE key = ?", (stale,))
    conn.commit()


def get_setting(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return DEFAULT_SETTINGS.get(key, default)
    return row["value"]


def get_float(conn: sqlite3.Connection, key: str, default: float) -> float:
    try:
        return float(get_setting(conn, key, default))
    except (TypeError, ValueError):
        return default


def get_int(conn: sqlite3.Connection, key: str, default: int) -> int:
    try:
        return int(float(get_setting(conn, key, default)))
    except (TypeError, ValueError):
        return default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn.commit()


def save_prompt(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Store an edited prompt - or nothing, when it is the default.

    Browsers submit textareas with CRLF line endings, so an untouched prompt used to be
    saved as a "custom" copy of the default and then shadowed every later improvement
    to it. Only a real edit is stored now.
    """
    from . import prompts

    value = value.replace("\r\n", "\n")
    if value.strip() == prompts.DEFAULTS.get(key, "").strip() or not value.strip():
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        conn.commit()
    else:
        set_setting(conn, key, value)


def _migrate_prompt_copies(conn: sqlite3.Connection) -> None:
    """Drop stored prompts that are only CRLF copies of the default (see save_prompt)."""
    from . import prompts

    for key in prompts.PROMPT_KEYS:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            continue
        value = row["value"].replace("\r\n", "\n")
        if value.strip() == prompts.DEFAULTS[key].strip():
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        elif value != row["value"]:
            conn.execute("UPDATE settings SET value = ? WHERE key = ?", (value, key))
    conn.commit()


def all_settings(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}


# --- runs and logging -------------------------------------------------------

def start_run(conn: sqlite3.Connection, kind: str) -> int:
    cur = conn.execute(
        "INSERT INTO runs(kind, status, started_at) VALUES (?, 'running', ?)", (kind, now())
    )
    conn.commit()
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection, run_id: int, status: str, stats: dict, error: str | None = None
) -> None:
    row = conn.execute("SELECT started_at FROM runs WHERE id = ?", (run_id,)).fetchone()
    duration = None
    if row:
        started = datetime.strptime(row["started_at"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
        duration = (datetime.now(timezone.utc) - started).total_seconds()
    conn.execute(
        "UPDATE runs SET status = ?, finished_at = ?, duration_s = ?, stats = ?, error = ? "
        "WHERE id = ?",
        (status, now(), duration, json.dumps(stats), error, run_id),
    )
    conn.commit()


def log(conn: sqlite3.Connection, run_id: int | None, level: str, msg: str) -> None:
    conn.execute(
        "INSERT INTO events(run_id, ts, level, msg) VALUES (?, ?, ?, ?)",
        (run_id, now(), level, msg),
    )
    conn.commit()


# --- FTS --------------------------------------------------------------------

def fts_upsert(conn: sqlite3.Connection, droplet_ids: Iterable[int]) -> None:
    """Rewrite FTS rows for the given droplets (contentless table needs manual delete)."""
    for did in droplet_ids:
        row = conn.execute(
            """SELECT d.id, d.title, d.body, s.title AS source_title, s.block_text
               FROM droplets d JOIN sources s ON s.id = d.source_id WHERE d.id = ?""",
            (did,),
        ).fetchone()
        if row is None:
            continue
        conn.execute("DELETE FROM droplet_fts WHERE rowid = ?", (did,))
        conn.execute(
            "INSERT INTO droplet_fts(rowid, title, body, source_title, block_text) "
            "VALUES (?, ?, ?, ?, ?)",
            (did, row["title"] or "", row["body"] or "", row["source_title"] or "",
             row["block_text"] or ""),
        )
    conn.commit()


def fts_rebuild(conn: sqlite3.Connection) -> int:
    conn.execute("DELETE FROM droplet_fts")
    rows = conn.execute("SELECT id FROM droplets").fetchall()
    fts_upsert(conn, [r["id"] for r in rows])
    return len(rows)
