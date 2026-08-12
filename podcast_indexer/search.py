"""The query function.

    from podcast_indexer import search
    for moment in search("prompt caching"):
        print(moment.timestamp, moment.episode_title, moment.snippet)

User input is never passed to FTS5 raw: `build_match_query` turns free text
into a safe MATCH expression, so a search for `C++ (2024)` finds results
instead of raising a syntax error. Double-quoted phrases and the operators
AND / OR / NOT survive; everything else is treated as literal terms.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Union

from .config import DEFAULT_DB_PATH
from .db import connect
from .models import Moment

# bm25 weights, one per FTS column: text matters far more than speaker name.
BM25_WEIGHTS = (10.0, 1.0)
OPERATORS = ("AND", "OR", "NOT")

_TERM_STRIP_RE = re.compile(r"[^\w'*\-]+", re.UNICODE)


def search(
    query: str,
    *,
    db_path: Union[str, Path, None] = None,
    conn: Optional[sqlite3.Connection] = None,
    limit: int = 20,
    podcast: Optional[str] = None,
    since: Union[str, datetime, None] = None,
    per_episode_limit: Optional[int] = None,
    prefix: bool = False,
    raw_query: bool = False,
    snippet_tokens: int = 14,
    highlight: Tuple[str, str] = ("[", "]"),
) -> List[Moment]:
    """Find transcript moments matching `query`.

    query             free text; `"quoted phrases"` and AND/OR/NOT work
    limit             maximum moments returned
    podcast           substring of the podcast title or feed URL
    since             only episodes published on/after this date
    per_episode_limit at most N moments from any one episode
    prefix            treat every term as a prefix ("hallucin" finds
                      "hallucination"); useful for search-as-you-type
    raw_query         pass `query` to FTS5 untouched (advanced syntax)
    """
    owns_connection = conn is None
    if conn is None:
        conn = connect(db_path or DEFAULT_DB_PATH)
    try:
        match = query if raw_query else build_match_query(query, prefix=prefix)
        if not match:
            return []
        rows = _fts_rows(
            conn,
            match,
            limit=limit,
            podcast=podcast,
            since=since,
            per_episode_limit=per_episode_limit,
            snippet_tokens=snippet_tokens,
            highlight=highlight,
        )
        return [_row_to_moment(row) for row in rows]
    finally:
        if owns_connection:
            conn.close()


def search_one_line(query: str, **kwargs) -> List[str]:
    """`search()` formatted for a terminal."""
    return [
        "%s  %s - %s\n    %s"
        % (moment.timestamp, moment.podcast or "?", moment.episode_title or "?", moment.snippet)
        for moment in search(query, **kwargs)
    ]


# ------------------------------------------------------------------- query --


def build_match_query(query: str, prefix: bool = False) -> Optional[str]:
    """Turn free text into a safe FTS5 MATCH expression.

    Every bare term is quoted, so FTS5 syntax characters in user input are
    literal rather than explosive. Returns None when nothing searchable is left.
    """
    if not query or not query.strip():
        return None

    rendered: List[Tuple[str, str]] = []
    for kind, value in _tokenize(query):
        if kind == "word" and value in OPERATORS:
            rendered.append(("op", value))
            continue
        if kind == "phrase":
            text = value.strip()
            if text:
                rendered.append(("term", '"%s"' % text.replace('"', '""')))
            continue
        term = _TERM_STRIP_RE.sub(" ", value).strip()
        wants_prefix = prefix or term.endswith("*")
        term = term.replace("*", " ").strip()
        if not term:
            continue
        rendered.append(
            ("term", '"%s"%s' % (term.replace('"', '""'), "*" if wants_prefix else ""))
        )

    parts: List[str] = []
    for kind, value in rendered:
        if kind == "op":
            # Drop operators that would dangle (leading, or doubled up).
            if not parts or parts[-1] in OPERATORS:
                continue
            parts.append(value)
        else:
            if parts and parts[-1] not in OPERATORS:
                parts.append("AND")
            parts.append(value)
    while parts and parts[-1] in OPERATORS:
        parts.pop()

    return " ".join(parts) or None


def _tokenize(query: str) -> List[Tuple[str, str]]:
    tokens: List[Tuple[str, str]] = []
    buffer: List[str] = []
    in_quote = False
    for char in query:
        if char == '"':
            if in_quote:
                tokens.append(("phrase", "".join(buffer)))
            elif buffer:
                tokens.append(("word", "".join(buffer)))
            buffer = []
            in_quote = not in_quote
        elif char.isspace() and not in_quote:
            if buffer:
                tokens.append(("word", "".join(buffer)))
                buffer = []
        else:
            buffer.append(char)
    if buffer:
        tokens.append(("phrase" if in_quote else "word", "".join(buffer)))
    return tokens


def format_timestamp(start_ms: Optional[int]) -> str:
    if start_ms is None:
        return "--:--"
    total_seconds = max(0, int(start_ms // 1000))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return "%d:%02d:%02d" % (hours, minutes, seconds)
    return "%02d:%02d" % (minutes, seconds)


# ---------------------------------------------------------------- retrieval --


def _fts_rows(
    conn: sqlite3.Connection,
    match: str,
    limit: int,
    podcast: Optional[str],
    since: Union[str, datetime, None],
    per_episode_limit: Optional[int],
    snippet_tokens: int,
    highlight: Tuple[str, str],
) -> List[sqlite3.Row]:
    # snippet()'s column index and token count are inlined as validated
    # integers; only the marker strings are bound.
    tokens = max(1, min(64, int(snippet_tokens)))
    weights = ", ".join(str(float(w)) for w in BM25_WEIGHTS)

    where = ["chunks_fts MATCH ?"]
    params: List = [match]
    if podcast:
        where.append("(f.title LIKE ? OR f.feed_url LIKE ?)")
        params.extend(["%%%s%%" % podcast, "%%%s%%" % podcast])
    since_ts = _to_epoch(since)
    if since_ts is not None:
        where.append("e.published_ts >= ?")
        params.append(since_ts)

    base = """
        SELECT
            c.id           AS chunk_id,
            c.episode_id   AS episode_id,
            c.start_ms     AS start_ms,
            c.end_ms       AS end_ms,
            c.speaker      AS speaker,
            c.text         AS text,
            e.title        AS episode_title,
            e.published_at AS published_at,
            e.audio_url    AS audio_url,
            e.link         AS episode_link,
            f.title        AS podcast,
            bm25(chunks_fts, {weights}) AS rank_score,
            snippet(chunks_fts, 0, ?, ?, '...', {tokens}) AS snip
        FROM chunks_fts
        JOIN chunks c       ON c.id = chunks_fts.rowid
        JOIN raw_episodes e ON e.id = c.episode_id
        JOIN feeds f        ON f.id = e.feed_id
        WHERE {where}
    """.format(weights=weights, tokens=tokens, where=" AND ".join(where))

    # The snippet markers bind ahead of the WHERE parameters.
    params = [highlight[0], highlight[1]] + params

    if per_episode_limit and per_episode_limit > 0:
        # Window functions need SQLite 3.25+, so only take this path when the
        # caller actually asks for per-episode collapsing.
        sql = """
            WITH hits AS (%s),
            ranked AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY episode_id ORDER BY rank_score ASC
                ) AS episode_rank
                FROM hits
            )
            SELECT * FROM ranked WHERE episode_rank <= ?
            ORDER BY rank_score ASC LIMIT ?
        """ % base
        params.extend([int(per_episode_limit), int(limit)])
    else:
        sql = base + " ORDER BY rank_score ASC LIMIT ?"
        params.append(int(limit))

    return conn.execute(sql, params).fetchall()


def _row_to_moment(row: sqlite3.Row) -> Moment:
    start_ms = row["start_ms"]
    return Moment(
        chunk_id=int(row["chunk_id"]),
        episode_id=int(row["episode_id"]),
        podcast=row["podcast"],
        episode_title=row["episode_title"],
        published_at=row["published_at"],
        start_ms=start_ms,
        end_ms=row["end_ms"],
        timestamp=format_timestamp(start_ms),
        snippet=row["snip"],
        text=row["text"],
        # bm25 returns a smaller (more negative) number for a better match;
        # flip it so a bigger score reads as "better".
        score=-float(row["rank_score"]),
        speaker=row["speaker"],
        audio_url=row["audio_url"],
        episode_link=row["episode_link"],
        deep_link=_deep_link(row["episode_link"], row["audio_url"], start_ms),
    )


def _deep_link(
    episode_link: Optional[str], audio_url: Optional[str], start_ms: Optional[int]
) -> Optional[str]:
    if start_ms is None:
        return episode_link or audio_url
    seconds = int(start_ms // 1000)
    if episode_link:
        separator = "&" if "?" in episode_link else "?"
        return "%s%st=%d" % (episode_link, separator, seconds)
    if audio_url:
        return "%s#t=%d" % (audio_url, seconds)
    return None


def _to_epoch(value: Union[str, datetime, None]) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return int(moment.timestamp())
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y/%m/%d"):
        try:
            return int(datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            continue
    return None


# ------------------------------------------------- seam: hybrid retrieval --


def rrf_fuse(*rankings: Sequence[int], k: int = 60) -> List[int]:
    """Reciprocal Rank Fusion over several ranked lists of chunk ids.

    This is where vector search plugs in. Once a `chunk_embeddings` table
    exists, retrieval becomes:

        fts_ids    = [row["chunk_id"] for row in _fts_rows(...)]
        vector_ids = nearest_chunk_ids(conn, embed(query), limit=100)
        for chunk_id in rrf_fuse(fts_ids, vector_ids)[:limit]:
            ...

    RRF needs no score calibration between the two systems -- it only reads
    rank position -- which is why it survives swapping the embedding model.
    """
    scores: Dict[int, float] = {}
    for ranking in rankings:
        for position, chunk_id in enumerate(ranking):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + position + 1)
    return [chunk_id for chunk_id, _ in sorted(scores.items(), key=lambda kv: -kv[1])]


def chunks_by_id(conn: sqlite3.Connection, chunk_ids: Iterable[int]) -> List[sqlite3.Row]:
    """Hydrate chunk ids into full moment rows, preserving the given order."""
    ids = list(chunk_ids)
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        """
        SELECT c.id AS chunk_id, c.episode_id, c.start_ms, c.end_ms, c.speaker, c.text,
               e.title AS episode_title, e.published_at, e.audio_url,
               e.link AS episode_link, f.title AS podcast
        FROM chunks c
        JOIN raw_episodes e ON e.id = c.episode_id
        JOIN feeds f        ON f.id = e.feed_id
        WHERE c.id IN (%s)
        """
        % placeholders,
        ids,
    ).fetchall()
    by_id = {int(row["chunk_id"]): row for row in rows}
    return [by_id[i] for i in ids if i in by_id]
