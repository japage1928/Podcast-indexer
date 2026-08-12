"""Database setup: connection, pragmas, schema, migrations.

Schema is split into two layers on purpose:

  RAW (never rewritten by indexing)
    feeds, feed_snapshots, raw_episodes, transcript_refs, raw_transcripts
    -- everything fetched from the network, kept as close to the wire as
       practical. `sync` writes here.

  DERIVED (throw away and rebuild at will)
    chunks, chunks_fts, index_state
    -- everything computed from RAW. `index` writes here, and
       `index --rebuild` recreates it from RAW with zero network calls.

Migrations are applied by `PRAGMA user_version`. To change the schema, append a
new (version, statements) pair to MIGRATIONS -- never edit an existing one.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import List, Sequence, Tuple, Union

SCHEMA_V1: Sequence[str] = (
    # ---------------------------------------------------------------- raw ---
    """
    CREATE TABLE feeds (
        id              INTEGER PRIMARY KEY,
        feed_url        TEXT    NOT NULL UNIQUE,
        title           TEXT,
        description     TEXT,
        link            TEXT,
        image_url       TEXT,
        language        TEXT,
        raw_channel_xml TEXT,
        etag            TEXT,
        last_modified   TEXT,
        last_fetched_at TEXT,
        last_status     INTEGER,
        last_error      TEXT,
        created_at      TEXT NOT NULL
    )
    """,
    # Byte-exact copies of feed bodies. A new row only appears when the bytes
    # actually change, so repeated syncs of a quiet feed cost nothing.
    """
    CREATE TABLE feed_snapshots (
        id            INTEGER PRIMARY KEY,
        feed_id       INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
        fetched_at    TEXT    NOT NULL,
        http_status   INTEGER,
        etag          TEXT,
        last_modified TEXT,
        body_hash     TEXT    NOT NULL,
        body          BLOB    NOT NULL,
        UNIQUE (feed_id, body_hash)
    )
    """,
    "CREATE INDEX idx_feed_snapshots_feed ON feed_snapshots(feed_id, fetched_at DESC)",
    # UNIQUE(feed_id, guid) is the dedup rule: re-running sync updates an
    # existing episode in place, it never inserts a second copy.
    """
    CREATE TABLE raw_episodes (
        id             INTEGER PRIMARY KEY,
        feed_id        INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
        guid           TEXT    NOT NULL,
        title          TEXT,
        description    TEXT,
        published_at   TEXT,
        published_ts   INTEGER,
        audio_url      TEXT,
        audio_type     TEXT,
        audio_bytes    INTEGER,
        link           TEXT,
        duration_s     INTEGER,
        episode_number INTEGER,
        season         INTEGER,
        raw_item_xml   TEXT    NOT NULL,
        item_hash      TEXT    NOT NULL,
        first_seen_at  TEXT    NOT NULL,
        last_seen_at   TEXT    NOT NULL,
        UNIQUE (feed_id, guid)
    )
    """,
    "CREATE INDEX idx_raw_episodes_pub ON raw_episodes(published_ts DESC)",
    # What the feed *declared*, separate from what we actually downloaded.
    """
    CREATE TABLE transcript_refs (
        id         INTEGER PRIMARY KEY,
        episode_id INTEGER NOT NULL REFERENCES raw_episodes(id) ON DELETE CASCADE,
        url        TEXT    NOT NULL,
        mime_type  TEXT,
        language   TEXT,
        rel        TEXT,
        UNIQUE (episode_id, url, mime_type)
    )
    """,
    # `source` is the fetcher that produced this body: 'rss' today, 'whisper'
    # later. Both land in the same table and index identically.
    """
    CREATE TABLE raw_transcripts (
        id            INTEGER PRIMARY KEY,
        episode_id    INTEGER NOT NULL REFERENCES raw_episodes(id) ON DELETE CASCADE,
        source        TEXT    NOT NULL,
        url           TEXT,
        mime_type     TEXT,
        language      TEXT,
        rel           TEXT,
        body          TEXT    NOT NULL,
        body_hash     TEXT    NOT NULL,
        etag          TEXT,
        last_modified TEXT,
        fetched_at    TEXT    NOT NULL,
        UNIQUE (episode_id, source, body_hash)
    )
    """,
    "CREATE INDEX idx_raw_transcripts_ep ON raw_transcripts(episode_id)",
    """
    CREATE TABLE transcript_status (
        episode_id INTEGER PRIMARY KEY REFERENCES raw_episodes(id) ON DELETE CASCADE,
        state      TEXT NOT NULL,
        detail     TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    # ------------------------------------------------------------ derived ---
    """
    CREATE TABLE chunks (
        id            INTEGER PRIMARY KEY,
        episode_id    INTEGER NOT NULL REFERENCES raw_episodes(id) ON DELETE CASCADE,
        transcript_id INTEGER NOT NULL REFERENCES raw_transcripts(id) ON DELETE CASCADE,
        seq           INTEGER NOT NULL,
        start_ms      INTEGER,
        end_ms        INTEGER,
        speaker       TEXT,
        text          TEXT    NOT NULL,
        word_count    INTEGER NOT NULL,
        UNIQUE (transcript_id, seq)
    )
    """,
    "CREATE INDEX idx_chunks_episode ON chunks(episode_id, start_ms)",
    # External-content FTS5: the index stores terms, `chunks` stores the text
    # once. `porter` stemming makes "negotiating" match a search for
    # "negotiate"; remove_diacritics folds accents.
    """
    CREATE VIRTUAL TABLE chunks_fts USING fts5(
        text,
        speaker,
        content='chunks',
        content_rowid='id',
        tokenize='porter unicode61 remove_diacritics 2'
    )
    """,
    """
    CREATE TRIGGER chunks_ai AFTER INSERT ON chunks BEGIN
        INSERT INTO chunks_fts(rowid, text, speaker)
        VALUES (new.id, new.text, new.speaker);
    END
    """,
    """
    CREATE TRIGGER chunks_ad AFTER DELETE ON chunks BEGIN
        INSERT INTO chunks_fts(chunks_fts, rowid, text, speaker)
        VALUES ('delete', old.id, old.text, old.speaker);
    END
    """,
    """
    CREATE TRIGGER chunks_au AFTER UPDATE ON chunks BEGIN
        INSERT INTO chunks_fts(chunks_fts, rowid, text, speaker)
        VALUES ('delete', old.id, old.text, old.speaker);
        INSERT INTO chunks_fts(rowid, text, speaker)
        VALUES (new.id, new.text, new.speaker);
    END
    """,
    """
    CREATE TABLE index_state (
        transcript_id   INTEGER PRIMARY KEY REFERENCES raw_transcripts(id) ON DELETE CASCADE,
        chunker_version TEXT    NOT NULL,
        chunk_count     INTEGER NOT NULL,
        cue_count       INTEGER NOT NULL,
        has_timing      INTEGER NOT NULL,
        status          TEXT    NOT NULL,
        error           TEXT,
        indexed_at      TEXT    NOT NULL
    )
    """,
)

MIGRATIONS: Sequence[Tuple[int, Sequence[str]]] = ((1, SCHEMA_V1),)


class Fts5Unavailable(RuntimeError):
    """Raised when the bundled SQLite has no FTS5 support."""


def check_fts5(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("CREATE VIRTUAL TABLE temp.__fts5_probe USING fts5(x)")
        conn.execute("DROP TABLE temp.__fts5_probe")
    except sqlite3.OperationalError as exc:
        raise Fts5Unavailable(
            "This Python's SQLite was built without FTS5 "
            f"(sqlite {sqlite3.sqlite_version}).\n"
            "Fixes: install Python from python.org or Homebrew (`brew install python`), "
            "or `pip install pysqlite3-binary` and import it as sqlite3."
        ) from exc


def connect(db_path: Union[str, Path], *, read_only: bool = False) -> sqlite3.Connection:
    """Open the database with sane pragmas and the schema applied."""
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    if not read_only:
        # WAL keeps a long sync from blocking a concurrent search.
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError:
            pass
        conn.execute("PRAGMA synchronous = NORMAL")
    check_fts5(conn)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    """Bring the database up to the newest schema version. Idempotent."""
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    target = MIGRATIONS[-1][0]
    if current >= target:
        return current
    for version, statements in MIGRATIONS:
        if version <= current:
            continue
        with conn:
            for statement in statements:
                conn.execute(statement)
            conn.execute("PRAGMA user_version = %d" % version)
        current = version
    return current


def drop_derived(conn: sqlite3.Connection) -> None:
    """Wipe everything computed, keep everything fetched.

    This is what makes `index --rebuild` safe: no network, no data loss.
    """
    with conn:
        conn.execute("DELETE FROM chunks")
        conn.execute("DELETE FROM index_state")
        conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('rebuild')")


def table_counts(conn: sqlite3.Connection) -> List[Tuple[str, int]]:
    tables = (
        "feeds",
        "feed_snapshots",
        "raw_episodes",
        "transcript_refs",
        "raw_transcripts",
        "chunks",
    )
    out = []
    for table in tables:
        count = conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        out.append((table, count))
    return out
