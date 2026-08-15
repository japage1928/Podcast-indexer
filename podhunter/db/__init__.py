"""Database connection, migrations and the seed taxonomy.

SQLite is the V1 store. That is a deliberate choice, not a shortcut: a single
file handles millions of rows for a read-mostly directory, it needs no
operations, and FTS5 gives real full-text search. Everything the application
does goes through the repository layer in `podhunter.repo`, and all search goes
through `podhunter.search.backend.SearchBackend`, so moving to Postgres +
OpenSearch means writing two new implementations, not touching the routes.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Union

from .schema import MIGRATIONS


class Fts5Unavailable(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_ts() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def connect(db_path: Union[str, Path]) -> sqlite3.Connection:
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        # WAL lets the crawler write while the web app reads.
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    conn.execute("PRAGMA synchronous = NORMAL")
    _require_fts5(conn)
    migrate(conn)
    return conn


def _require_fts5(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("CREATE VIRTUAL TABLE temp.__fts_probe USING fts5(x)")
        conn.execute("DROP TABLE temp.__fts_probe")
    except sqlite3.OperationalError as exc:
        raise Fts5Unavailable(
            "SQLite was built without FTS5 (found %s). Install Python from "
            "python.org or Homebrew, or pip install pysqlite3-binary."
            % sqlite3.sqlite_version
        ) from exc


def migrate(conn: sqlite3.Connection) -> int:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    fresh = current == 0
    for version, statements in MIGRATIONS:
        if version <= current:
            continue
        with conn:
            for statement in statements:
                conn.execute(statement)
            conn.execute("PRAGMA user_version = %d" % version)
        current = version
    if fresh:
        seed_categories(conn)
    return current


# Apple's top-level podcast categories, trimmed to the set that works as an
# onboarding interest picker (spec §18). `is_interest` marks the ones shown
# during onboarding; the rest still exist for classifying feeds.
SEED_CATEGORIES = [
    ("technology", "Technology", True),
    ("business", "Business", True),
    ("comedy", "Comedy", True),
    ("news", "News", True),
    ("sports", "Sports", True),
    ("health-fitness", "Health & Fitness", True),
    ("science", "Science", True),
    ("history", "History", True),
    ("true-crime", "True Crime", True),
    ("society-culture", "Society & Culture", True),
    ("arts", "Arts", True),
    ("education", "Education", True),
    ("music", "Music", True),
    ("tv-film", "TV & Film", True),
    ("religion-spirituality", "Religion & Spirituality", True),
    ("kids-family", "Kids & Family", True),
    ("leisure", "Leisure", True),
    ("government", "Government", False),
    ("fiction", "Fiction", True),
]


def seed_categories(conn: sqlite3.Connection) -> None:
    now = utc_now()
    with conn:
        for order, (slug, name, is_interest) in enumerate(SEED_CATEGORIES):
            conn.execute(
                "INSERT OR IGNORE INTO categories (slug, name, is_interest, sort_order) "
                "VALUES (?, ?, ?, ?)",
                (slug, name, 1 if is_interest else 0, order),
            )
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
            ("schema_seeded_at", now, now),
        )


def table_counts(conn: sqlite3.Connection, tables: Optional[list] = None):
    tables = tables or [
        "podcasts", "episodes", "feeds", "users", "events",
        "reviews", "reports", "creator_claims", "sponsored_campaigns",
    ]
    return [
        (name, conn.execute("SELECT COUNT(*) FROM %s" % name).fetchone()[0])
        for name in tables
    ]
