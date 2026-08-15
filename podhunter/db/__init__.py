"""Database connection, migrations and the seed taxonomy.

`connect()` takes either a file path (SQLite) or a `postgres://` URL and returns
a `Database` that behaves the same either way, so every repository above this
layer is written once. See `dialect.py` for what actually differs.

    connect("podhunter.db")                       -> SQLite, local development
    connect(os.environ["DATABASE_URL"])           -> Postgres / Supabase

SQLite needs 3.35+ (for RETURNING) and FTS5; both are checked on connect.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple, Union

from .dialect import POSTGRES, SQLITE, Row, dialect_for, split_dsn
from .schema import MIGRATIONS

SUPABASE_SQL = Path(__file__).resolve().parent.parent.parent / "supabase"


class Fts5Unavailable(RuntimeError):
    pass


class DriverMissing(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_ts() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def as_datetime(value) -> Optional[datetime]:
    """Coerce a timestamp column to an aware datetime, whatever the backend.

    SQLite stores timestamps as ISO text and hands back `str`; Postgres has a
    real `timestamptz` and hands back `datetime`. Anything reading a timestamp
    out of the database goes through here rather than assuming one of the two.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        text = str(value).strip().replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(str(value)[:19], "%Y-%m-%dT%H:%M:%S")
        except (ValueError, TypeError):
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ wrapper --


class Database:
    """A connection that speaks one SQL dialect to two databases.

    Quacks like `sqlite3.Connection` on purpose — `execute`, `executemany` and
    `with conn:` — because that is the surface every repository already uses.
    """

    def __init__(self, raw, dialect):
        self._raw = raw
        self.dialect = dialect
        self._depth = 0
        self._transaction = None

    # Transactions nest. SQLite tolerates a nested `with conn:` by committing
    # twice; psycopg would commit the outer transaction early. Counting depth
    # so only the outermost commits gives both the semantics the code assumes.
    #
    # On Postgres the connection runs in autocommit and writes open an explicit
    # transaction here. That matters in production: with autocommit off,
    # psycopg opens a transaction on the first read and holds it until someone
    # commits, so a read-mostly web app accumulates "idle in transaction"
    # connections that block DDL, VACUUM and TRUNCATE.
    def __enter__(self) -> "Database":
        if self._depth == 0 and self._transaction is None and self.is_postgres:
            self._transaction = self._raw.transaction()
            self._transaction.__enter__()
        self._depth += 1
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self._depth -= 1
        if self._depth > 0:
            return False
        self._depth = 0
        if self._transaction is not None:
            transaction, self._transaction = self._transaction, None
            transaction.__exit__(exc_type, exc, traceback)
            return False
        if exc_type is not None:
            self._raw.rollback()
        else:
            self._raw.commit()
        return False

    def execute(self, sql: str, params: Sequence[Any] = ()):
        return self._raw.execute(self.dialect.sql(sql), tuple(params))

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]):
        rows = [tuple(p) for p in seq_of_params]
        if not rows:
            return _EmptyCursor()
        cursor = self._raw.cursor()
        cursor.executemany(self.dialect.sql(sql), rows)
        return cursor

    def insert_id(self, sql: str, params: Sequence[Any] = (),
                  column: str = "id") -> int:
        """Run an INSERT and return the new primary key.

        `RETURNING` rather than `lastrowid`: supported by Postgres and by
        SQLite since 3.35, and unlike `lastrowid` it is correct when the
        insert is a no-op under ON CONFLICT (it returns no row).
        """
        cursor = self.execute("%s RETURNING %s" % (sql.rstrip().rstrip(";"), column),
                              params)
        row = cursor.fetchone()
        return int(row[0]) if row else 0

    def scalar(self, sql: str, params: Sequence[Any] = (), default=0):
        row = self.execute(sql, params).fetchone()
        return default if row is None or row[0] is None else row[0]

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        try:
            self._raw.close()
        except Exception:
            pass

    @property
    def is_postgres(self) -> bool:
        return self.dialect.is_postgres

    @property
    def raw(self):
        return self._raw


class _EmptyCursor:
    rowcount = 0

    def fetchone(self):
        return None

    def fetchall(self):
        return []


# --------------------------------------------------------------- connecting --


def connect(target: Union[str, Path, None] = None) -> Database:
    target = str(target or os.environ.get("DATABASE_URL") or "podhunter.db")
    kind, dsn = split_dsn(target)
    if kind == POSTGRES:
        return _connect_postgres(dsn)
    return _connect_sqlite(dsn)


def _connect_sqlite(path: str) -> Database:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
    raw.row_factory = _sqlite_row_factory
    raw.execute("PRAGMA foreign_keys = ON")
    raw.execute("PRAGMA busy_timeout = 30000")
    try:
        raw.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    raw.execute("PRAGMA synchronous = NORMAL")

    if sqlite3.sqlite_version_info < (3, 35):
        raise RuntimeError(
            "SQLite 3.35+ required for RETURNING (found %s). Install Python "
            "from python.org or Homebrew, or use Postgres." % sqlite3.sqlite_version
        )
    _require_fts5(raw)

    database = Database(raw, dialect_for(SQLITE))
    migrate(database)
    return database


def _sqlite_row_factory(cursor, values):
    return Row([column[0] for column in cursor.description], values)


def _connect_postgres(dsn: str) -> Database:
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise DriverMissing(
            "Postgres support needs psycopg 3: pip install 'psycopg[binary]'"
        ) from exc

    from .dialect import postgres_row_factory

    # autocommit: reads must not leave a transaction open. Writes take an
    # explicit transaction via Database.__enter__.
    raw = psycopg.connect(dsn, row_factory=postgres_row_factory, autocommit=True)
    database = Database(raw, dialect_for(POSTGRES))
    migrate(database)
    return database


def _require_fts5(raw: sqlite3.Connection) -> None:
    try:
        raw.execute("CREATE VIRTUAL TABLE temp.__fts_probe USING fts5(x)")
        raw.execute("DROP TABLE temp.__fts_probe")
    except sqlite3.OperationalError as exc:
        raise Fts5Unavailable(
            "SQLite was built without FTS5 (found %s). Install Python from "
            "python.org or Homebrew, or pip install pysqlite3-binary."
            % sqlite3.sqlite_version
        ) from exc


# --------------------------------------------------------------- migrations --


def migrate(database: Database) -> int:
    """Bring the database up to the current schema.

    SQLite is migrated from `schema.py` via `PRAGMA user_version`. Postgres is
    provisioned from `supabase/*.sql`, which is the same DDL Supabase itself
    is given — one source of truth per backend, rather than a generated
    translation that can drift.
    """
    if database.is_postgres:
        return _migrate_postgres(database)

    current = database.execute("PRAGMA user_version").fetchone()[0]
    fresh = current == 0
    for version, statements in MIGRATIONS:
        if version <= current:
            continue
        with database:
            for statement in statements:
                database.execute(statement)
            database.execute("PRAGMA user_version = %d" % version)
        current = version
    if fresh:
        seed_categories(database)
    return current


def _migrate_postgres(database: Database) -> int:
    exists = database.scalar(
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_name = 'podcasts'"
    )
    if exists:
        return 1

    schema_sql = SUPABASE_SQL / "001_schema.sql"
    policies_sql = SUPABASE_SQL / "002_policies.sql"
    if not schema_sql.exists():
        raise RuntimeError(
            "Postgres schema not found at %s. Apply supabase/001_schema.sql and "
            "002_policies.sql to your database first." % schema_sql
        )

    with database:
        # psycopg executes a multi-statement script in one call.
        database.raw.execute(schema_sql.read_text(encoding="utf-8"))
        if policies_sql.exists() and _has_supabase_auth(database):
            database.raw.execute(policies_sql.read_text(encoding="utf-8"))
    return 1


def _has_supabase_auth(database: Database) -> bool:
    """RLS policies reference auth.uid(); skip them on a plain Postgres."""
    return bool(database.scalar(
        "SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name = 'auth'"
    ))


SEED_CATEGORIES = [
    ("technology", "Technology", True), ("business", "Business", True),
    ("comedy", "Comedy", True), ("news", "News", True),
    ("sports", "Sports", True), ("health-fitness", "Health & Fitness", True),
    ("science", "Science", True), ("history", "History", True),
    ("true-crime", "True Crime", True), ("society-culture", "Society & Culture", True),
    ("arts", "Arts", True), ("education", "Education", True),
    ("music", "Music", True), ("tv-film", "TV & Film", True),
    ("religion-spirituality", "Religion & Spirituality", True),
    ("kids-family", "Kids & Family", True), ("leisure", "Leisure", True),
    ("government", "Government", False), ("fiction", "Fiction", True),
]


def seed_categories(database: Database) -> None:
    now = utc_now()
    with database:
        for order, (slug, name, is_interest) in enumerate(SEED_CATEGORIES):
            database.execute(
                "INSERT INTO categories (slug, name, is_interest, sort_order) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (slug) DO NOTHING",
                (slug, name, database.dialect.cast_bool(is_interest), order),
            )
        database.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO NOTHING",
            ("schema_seeded_at", now, now),
        )


def table_counts(database: Database, tables: Optional[List[str]] = None
                 ) -> List[Tuple[str, int]]:
    tables = tables or [
        "podcasts", "episodes", "feeds", "users", "events",
        "reviews", "reports", "creator_claims", "sponsored_campaigns",
    ]
    return [(name, int(database.scalar("SELECT COUNT(*) FROM %s" % name)))
            for name in tables]
