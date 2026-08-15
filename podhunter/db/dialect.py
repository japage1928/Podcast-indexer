"""One SQL surface over SQLite and PostgreSQL.

Pod Hunter runs on SQLite locally and PostgreSQL (Supabase) in production. The
alternative — port everything to Postgres and keep testing on SQLite — means the
tests stop testing what actually ships, which is exactly the gap that bites.

So: repository code writes one dialect, and this module reconciles the two.
The differences worth abstracting turn out to be small, because both databases
support `ON CONFLICT ... DO NOTHING/DO UPDATE` and `RETURNING`:

    placeholders     `?` everywhere; translated to `%s` for psycopg
    null-safe equals  `IS ?` vs `IS NOT DISTINCT FROM %s`
    string_agg        `GROUP_CONCAT` vs `string_agg`
    day bucketing     `substr(ts,1,10)` vs `to_char(ts,'YYYY-MM-DD')`

Anything not on that list is written once and works on both.
"""

from __future__ import annotations

import re
from typing import Any, List, Sequence, Tuple

SQLITE = "sqlite"
POSTGRES = "postgres"


class Row(dict):
    """Dict access by column name, plus integer indexing.

    `sqlite3.Row` supports both `row["title"]` and `row[0]`; psycopg's row
    factories support one or the other. This keeps existing call sites --
    including the many `fetchone()[0]` scalar reads -- working unchanged on
    both backends.
    """

    __slots__ = ("_values",)

    def __init__(self, columns: Sequence[str], values: Sequence[Any]):
        super().__init__(zip(columns, values))
        self._values = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        if isinstance(key, slice):
            return self._values[key]
        return dict.__getitem__(self, key)

    def __iter__(self):
        # sqlite3.Row iterates values, and callers rely on tuple unpacking
        # (e.g. `dict(cursor.fetchall())` over two-column results).
        return iter(self._values)

    def keys(self):
        return list(dict.keys(self))


def postgres_row_factory(cursor):
    """psycopg row factory producing `Row`."""
    columns = [column.name for column in (cursor.description or [])]

    def make(values):
        return Row(columns, values)

    return make


# --------------------------------------------------------------- translation --

_PLACEHOLDER_RE = re.compile(
    r"""
      '(?:[^']|'')*'      # single-quoted literal, '' escapes a quote
    | "(?:[^"]|"")*"      # double-quoted identifier
    | --[^\n]*            # line comment
    | \?                  # the placeholder we care about
    | %                   # literal percent, must be doubled for psycopg
    """,
    re.VERBOSE,
)


def to_postgres(sql: str) -> str:
    """Rewrite `?` placeholders to `%s` and double every literal `%`.

    Two traps, both of which bit during the port:

    A naive `sql.replace('?', '%s')` corrupts a `?` inside a string literal,
    so this scans and leaves quoted text alone.

    But `%` must be doubled *even inside* a quoted literal. psycopg scans the
    whole statement for placeholders without tracking quoting, so
    `LIKE '%' || x || '%'` -- perfectly ordinary SQL -- raises
    "only '%s', '%b', '%t' are allowed as placeholders" unless the percent
    signs are escaped first.
    """
    out: List[str] = []
    position = 0
    for match in _PLACEHOLDER_RE.finditer(sql):
        out.append(sql[position:match.start()])
        token = match.group(0)
        if token == "?":
            out.append("%s")
        elif token == "%":
            out.append("%%")
        else:
            # A literal, identifier or comment: `?` stays as written, but any
            # percent inside it still has to be escaped for the driver.
            out.append(token.replace("%", "%%"))
        position = match.end()
    out.append(sql[position:])
    return "".join(out)


class Dialect:
    """SQL fragments that genuinely differ between the two backends."""

    name = SQLITE

    @property
    def is_postgres(self) -> bool:
        return self.name == POSTGRES

    def sql(self, statement: str) -> str:
        return statement

    # `col IS ?` matches NULL to NULL, which plain `=` does not.
    def null_safe_eq(self, column: str) -> str:
        return "%s IS ?" % column

    def group_concat(self, expression: str, separator: str = " ") -> str:
        return "GROUP_CONCAT(%s, '%s')" % (expression, separator)

    def day_bucket(self, column: str) -> str:
        return "substr(%s, 1, 10)" % column


    def cast_bool(self, value) -> Any:
        return 1 if value else 0


class SqliteDialect(Dialect):
    name = SQLITE


class PostgresDialect(Dialect):
    name = POSTGRES

    def sql(self, statement: str) -> str:
        return to_postgres(statement)

    def null_safe_eq(self, column: str) -> str:
        return "%s IS NOT DISTINCT FROM ?" % column

    def group_concat(self, expression: str, separator: str = " ") -> str:
        return "string_agg(%s, '%s')" % (expression, separator)

    def day_bucket(self, column: str) -> str:
        return "to_char(%s, 'YYYY-MM-DD')" % column


    def cast_bool(self, value) -> Any:
        return bool(value)


def dialect_for(name: str) -> Dialect:
    return PostgresDialect() if name == POSTGRES else SqliteDialect()


def split_dsn(target: str) -> Tuple[str, str]:
    """Classify a connection target as (dialect, dsn-or-path)."""
    lowered = str(target).lower()
    if lowered.startswith(("postgres://", "postgresql://")):
        return POSTGRES, str(target)
    # A DSN that has been through pathlib loses one slash. Silently treating
    # that as a filename creates a SQLite database named after the DSN and
    # everything "works" against the wrong store, so refuse it instead.
    if lowered.startswith(("postgres:/", "postgresql:/")):
        raise ValueError(
            "Malformed Postgres DSN %r -- it looks like it was passed through "
            "pathlib.Path, which collapses '//' to '/'. Keep the DSN a str."
            % target
        )
    return SQLITE, str(target)
