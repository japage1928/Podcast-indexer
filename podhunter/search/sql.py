"""SQL search backends: SQLite FTS5 and PostgreSQL tsvector.

Both implement `SearchBackend`. Everything except four full-text touch points --
the match predicate, the relevance expression, relevance normalization, and
index rebuild -- is identical portable SQL and lives on the shared base, because
filters, joins and row mapping do not vary between the two.

`backend_for(conn)` picks the implementation from the connection's dialect, so
no caller has to name a database.
"""

from __future__ import annotations

import time
from typing import List, Optional, Tuple

from ..config import CONFIG
from ..db import utc_now
from ..models import EpisodeHit, PodcastHit, SearchFilters
from ..repo.episodes import CADENCE_BANDS
from .backend import build_match_query


class MatchParts:
    """How one engine expresses a full-text query.

    `match_params` is how many times the query text is bound; SELECT is
    evaluated before WHERE, so the relevance expression's parameter comes first.
    """

    def __init__(self, from_sql: str, relevance: str, predicate: str,
                 match_params: int, descending: bool):
        self.from_sql = from_sql
        self.relevance = relevance
        self.predicate = predicate
        self.match_params = match_params
        self.descending = descending


class SqlSearchBackend:
    """Portable half of the search implementation."""

    def __init__(self, conn, config=CONFIG):
        self.conn = conn
        self.config = config
        self.dialect = conn.dialect

    # -------------------------------------------------- full-text seams --
    # The only things that differ between the two engines. A subclass returns
    # the FROM clause, the relevance expression, the match predicate, and how
    # many bound parameters the query text consumes -- FTS5 binds the query
    # once (in the predicate), tsvector binds it twice (relevance and
    # predicate), and SELECT is evaluated before WHERE, so order matters.

    def _podcast_parts(self) -> "MatchParts":
        raise NotImplementedError

    def _episode_parts(self) -> "MatchParts":
        raise NotImplementedError

    def _normalize(self, raw: float) -> float:
        raise NotImplementedError

    def _reset_index(self) -> None:
        raise NotImplementedError

    # ------------------------------------------------------------ indexing --

    def index_podcast(self, podcast_id: int) -> None:
        row = self.conn.execute(
            """
            SELECT p.id, c.title, c.author, c.description, c.network,
                   (SELECT {agg}
                    FROM podcast_categories pc JOIN categories cat ON cat.id = pc.category_id
                    WHERE pc.podcast_id = p.id) AS categories
            FROM podcasts p
            LEFT JOIN podcast_current c ON c.podcast_id = p.id
            WHERE p.id = ? AND p.merged_into IS NULL
            """.format(agg=self.dialect.group_concat("cat.name")),
            (podcast_id,),
        ).fetchone()

        if row is None or not row["title"]:
            with self.conn:
                self.conn.execute(
                    "DELETE FROM podcast_search_doc WHERE podcast_id = ?", (podcast_id,)
                )
            return

        with self.conn:
            self.conn.execute(
                """
                INSERT INTO podcast_search_doc
                    (podcast_id, title, author, description, categories, network,
                     keywords, indexed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (podcast_id) DO UPDATE SET
                    title = excluded.title, author = excluded.author,
                    description = excluded.description, categories = excluded.categories,
                    network = excluded.network, keywords = excluded.keywords,
                    indexed_at = excluded.indexed_at
                """,
                (podcast_id, row["title"] or "", row["author"] or "",
                 row["description"] or "", row["categories"] or "",
                 row["network"] or "", "", utc_now()),
            )

    def index_episode(self, episode_id: int) -> None:
        row = self.conn.execute(
            """
            SELECT e.id, e.title, e.description, c.title AS podcast_title
            FROM episodes e LEFT JOIN podcast_current c ON c.podcast_id = e.podcast_id
            WHERE e.id = ?
            """,
            (episode_id,),
        ).fetchone()
        if row is None:
            return
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO episode_search_doc
                    (episode_id, title, description, podcast_title, indexed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (episode_id) DO UPDATE SET
                    title = excluded.title, description = excluded.description,
                    podcast_title = excluded.podcast_title, indexed_at = excluded.indexed_at
                """,
                (episode_id, row["title"] or "", (row["description"] or "")[:8000],
                 row["podcast_title"] or "", utc_now()),
            )

    def index_podcast_episodes(self, podcast_id: int) -> int:
        rows = self.conn.execute(
            "SELECT id FROM episodes WHERE podcast_id = ?", (podcast_id,)
        ).fetchall()
        for row in rows:
            self.index_episode(int(row["id"]))
        return len(rows)

    def rebuild(self) -> int:
        """Reindex everything from the canonical tables."""
        with self.conn:
            self.conn.execute("DELETE FROM podcast_search_doc")
            self.conn.execute("DELETE FROM episode_search_doc")
            self._reset_index()
        count = 0
        for row in self.conn.execute(
            "SELECT id FROM podcasts WHERE merged_into IS NULL"
        ).fetchall():
            self.index_podcast(int(row["id"]))
            count += 1
        for row in self.conn.execute("SELECT id FROM episodes").fetchall():
            self.index_episode(int(row["id"]))
            count += 1
        return count

    # ------------------------------------------------------------ querying --

    def search_podcasts(self, query: str, filters: Optional[SearchFilters] = None,
                        limit: int = 20, offset: int = 0) -> Tuple[List[PodcastHit], int]:
        filters = filters or SearchFilters()
        match = build_match_query(query) if not self.dialect.is_postgres else (query or "").strip()
        where, params = self._podcast_filters(filters)

        columns = """
            SELECT p.id, p.public_id, p.slug, p.status,
                   c.title, c.author, c.description, c.artwork_url, c.network,
                   c.episode_count, c.last_published, c.cadence_days,
                   m.popularity, m.trending, m.rating_avg, m.review_count,
        """
        if match:
            parts = self._podcast_parts()
            base = (columns + parts.relevance + " AS raw_rank " + parts.from_sql + """
                LEFT JOIN podcast_current c ON c.podcast_id = p.id
                LEFT JOIN podcast_metrics m ON m.podcast_id = p.id
                WHERE """ + parts.predicate + " " + where)
            query_params = [match] * parts.match_params + params
            order = "ORDER BY raw_rank %s" % ("DESC" if parts.descending else "ASC")
        else:
            # Empty query = browse. Popularity is the sensible default order.
            base = (columns + """ 0.0 AS raw_rank
                FROM podcasts p
                LEFT JOIN podcast_current c ON c.podcast_id = p.id
                LEFT JOIN podcast_metrics m ON m.podcast_id = p.id
                WHERE c.title IS NOT NULL """ + where)
            query_params = list(params)
            order = "ORDER BY m.popularity DESC, p.id DESC"

        total = int(self.conn.scalar("SELECT COUNT(*) FROM (%s) AS hits" % base, query_params))
        rows = self.conn.execute(
            "%s %s LIMIT ? OFFSET ?" % (base, order), query_params + [limit, offset]
        ).fetchall()

        hits = [self._to_podcast_hit(row) for row in rows]
        self._attach_categories(hits)
        return hits, total

    def search_episodes(self, query: str, filters: Optional[SearchFilters] = None,
                        limit: int = 20, offset: int = 0) -> Tuple[List[EpisodeHit], int]:
        filters = filters or SearchFilters()
        match = build_match_query(query) if not self.dialect.is_postgres else (query or "").strip()
        where, params = self._episode_filters(filters)

        columns = """
            SELECT e.id, e.public_id, e.podcast_id, e.title, e.description,
                   e.published_at, e.published_ts, e.duration_s, e.availability,
                   e.image_url, p.slug AS podcast_slug, c.title AS podcast_title,
                   c.artwork_url AS podcast_artwork,
        """
        if match:
            parts = self._episode_parts()
            base = (columns + parts.relevance + " AS raw_rank " + parts.from_sql + """
                JOIN podcasts p ON p.id = e.podcast_id
                LEFT JOIN podcast_current c ON c.podcast_id = e.podcast_id
                WHERE """ + parts.predicate + " " + where)
            query_params = [match] * parts.match_params + params
            order = "ORDER BY raw_rank %s" % ("DESC" if parts.descending else "ASC")
        else:
            base = (columns + """ 0.0 AS raw_rank
                FROM episodes e
                JOIN podcasts p ON p.id = e.podcast_id
                LEFT JOIN podcast_current c ON c.podcast_id = e.podcast_id
                WHERE 1 = 1 """ + where)
            query_params = list(params)
            order = "ORDER BY e.published_ts DESC"

        total = int(self.conn.scalar("SELECT COUNT(*) FROM (%s) AS hits" % base, query_params))
        rows = self.conn.execute(
            "%s %s LIMIT ? OFFSET ?" % (base, order), query_params + [limit, offset]
        ).fetchall()
        return [self._to_episode_hit(row) for row in rows], total

    # ------------------------------------------------------------- filters --

    def _podcast_filters(self, filters: SearchFilters) -> Tuple[str, List]:
        clauses = ["AND p.merged_into IS NULL"]
        params: List = []

        # Rejected and quarantined feeds never surface publicly; inactive ones
        # do, because an inactive podcast is still a real podcast (spec §13).
        if filters.status == "active":
            clauses.append("AND p.status = 'active'")
        elif filters.status == "inactive":
            clauses.append("AND p.status = 'inactive'")
        else:
            clauses.append("AND p.status IN ('active', 'inactive')")

        if filters.category:
            clauses.append(
                "AND EXISTS (SELECT 1 FROM podcast_categories pc "
                "JOIN categories cat ON cat.id = pc.category_id "
                "WHERE pc.podcast_id = p.id AND cat.slug = ?)"
            )
            params.append(filters.category)
        if filters.language:
            clauses.append("AND c.language LIKE ?")
            params.append(filters.language + "%")
        if filters.explicit is not None:
            clauses.append("AND c.explicit = ?")
            params.append(self.dialect.cast_bool(filters.explicit))
        if filters.creator:
            clauses.append("AND c.author LIKE ?")
            params.append("%%%s%%" % filters.creator)
        if filters.network:
            clauses.append("AND c.network LIKE ?")
            params.append("%%%s%%" % filters.network)
        if filters.published_after:
            clauses.append("AND c.last_published >= ?")
            params.append(filters.published_after)
        if filters.published_before:
            clauses.append("AND c.last_published <= ?")
            params.append(filters.published_before)
        if filters.cadence:
            band = dict((name, (low, high)) for name, low, high in CADENCE_BANDS).get(
                filters.cadence
            )
            if band:
                clauses.append("AND c.cadence_days >= ? AND c.cadence_days < ?")
                params.extend([band[0], band[1]])
        if filters.platform:
            clauses.append(
                "AND EXISTS (SELECT 1 FROM platform_links pl WHERE pl.podcast_id = p.id "
                "AND pl.platform = ? AND pl.available = ?)"
            )
            params.extend([filters.platform, self.dialect.cast_bool(True)])
        if filters.trending_only:
            clauses.append("AND m.trending > 0")
        if filters.popular_only:
            clauses.append("AND m.popularity > 0")
        return " ".join(clauses), params

    def _episode_filters(self, filters: SearchFilters) -> Tuple[str, List]:
        clauses = ["AND p.merged_into IS NULL AND p.status IN ('active', 'inactive')"]
        params: List = []
        if filters.category:
            clauses.append(
                "AND EXISTS (SELECT 1 FROM podcast_categories pc "
                "JOIN categories cat ON cat.id = pc.category_id "
                "WHERE pc.podcast_id = p.id AND cat.slug = ?)"
            )
            params.append(filters.category)
        if filters.language:
            clauses.append("AND c.language LIKE ?")
            params.append(filters.language + "%")
        if filters.explicit is not None:
            clauses.append("AND e.explicit = ?")
            params.append(self.dialect.cast_bool(filters.explicit))
        if filters.creator:
            clauses.append("AND c.author LIKE ?")
            params.append("%%%s%%" % filters.creator)
        if filters.network:
            clauses.append("AND c.network LIKE ?")
            params.append("%%%s%%" % filters.network)
        if filters.published_after:
            clauses.append("AND e.published_at >= ?")
            params.append(filters.published_after)
        if filters.published_before:
            clauses.append("AND e.published_at <= ?")
            params.append(filters.published_before)
        if filters.min_duration_s is not None:
            clauses.append("AND e.duration_s >= ?")
            params.append(int(filters.min_duration_s))
        if filters.max_duration_s is not None:
            clauses.append("AND e.duration_s IS NOT NULL AND e.duration_s <= ?")
            params.append(int(filters.max_duration_s))
        if filters.platform:
            clauses.append(
                "AND EXISTS (SELECT 1 FROM platform_links pl WHERE pl.podcast_id = p.id "
                "AND pl.platform = ? AND pl.available = ?)"
            )
            params.extend([filters.platform, self.dialect.cast_bool(True)])
        return " ".join(clauses), params

    # ------------------------------------------------------------- mapping --

    def _to_podcast_hit(self, row) -> PodcastHit:
        return PodcastHit(
            podcast_id=int(row["id"]),
            public_id=row["public_id"],
            slug=row["slug"],
            title=row["title"] or "Untitled",
            author=row["author"],
            description=row["description"],
            artwork_url=row["artwork_url"],
            network=row["network"],
            status=row["status"],
            episode_count=int(row["episode_count"] or 0),
            last_published=row["last_published"],
            rating_avg=row["rating_avg"],
            review_count=int(row["review_count"] or 0),
            popularity=float(row["popularity"] or 0.0),
            trending=float(row["trending"] or 0.0),
            relevance=self._normalize(row["raw_rank"] or 0.0),
        )

    def _to_episode_hit(self, row) -> EpisodeHit:
        return EpisodeHit(
            episode_id=int(row["id"]),
            public_id=row["public_id"],
            podcast_id=int(row["podcast_id"]),
            podcast_slug=row["podcast_slug"],
            podcast_title=row["podcast_title"] or "Unknown podcast",
            title=row["title"] or "Untitled episode",
            description=row["description"],
            published_at=row["published_at"],
            duration_s=row["duration_s"],
            artwork_url=row["image_url"] or row["podcast_artwork"],
            availability=row["availability"],
            relevance=self._normalize(row["raw_rank"] or 0.0),
        )

    def _attach_categories(self, hits: List[PodcastHit]) -> None:
        if not hits:
            return
        ids = [hit.podcast_id for hit in hits]
        rows = self.conn.execute(
            """
            SELECT pc.podcast_id, cat.name FROM podcast_categories pc
            JOIN categories cat ON cat.id = pc.category_id
            WHERE pc.podcast_id IN (%s) ORDER BY pc.is_primary DESC
            """ % ",".join("?" * len(ids)),
            ids,
        ).fetchall()
        grouped: dict = {}
        for row in rows:
            grouped.setdefault(int(row["podcast_id"]), []).append(row["name"])
        for hit in hits:
            hit.categories = grouped.get(hit.podcast_id, [])


class SqliteSearchBackend(SqlSearchBackend):
    """FTS5, external-content over the `_search_doc` projection tables."""

    def _podcast_parts(self) -> MatchParts:
        weights = ", ".join(str(float(w)) for w in self.config.ranking.podcast_columns)
        return MatchParts(
            from_sql="FROM podcast_fts JOIN podcasts p ON p.id = podcast_fts.rowid",
            relevance="bm25(podcast_fts, %s)" % weights,
            predicate="podcast_fts MATCH ?",
            match_params=1,          # bm25() takes no query argument
            descending=False,        # bm25 is negative; smaller is better
        )

    def _episode_parts(self) -> MatchParts:
        weights = ", ".join(str(float(w)) for w in self.config.ranking.episode_columns)
        return MatchParts(
            from_sql="FROM episode_fts JOIN episodes e ON e.id = episode_fts.rowid",
            relevance="bm25(episode_fts, %s)" % weights,
            predicate="episode_fts MATCH ?",
            match_params=1,
            descending=False,
        )

    def _normalize(self, raw: float) -> float:
        """bm25 is negative and unbounded; map to 0..1, higher is better."""
        strength = max(0.0, -float(raw))
        return strength / (strength + 5.0)

    def _reset_index(self) -> None:
        self.conn.execute("INSERT INTO podcast_fts(podcast_fts) VALUES ('rebuild')")
        self.conn.execute("INSERT INTO episode_fts(episode_fts) VALUES ('rebuild')")


class PostgresSearchBackend(SqlSearchBackend):
    """tsvector + GIN, with `ts_rank_cd` standing in for bm25.

    `websearch_to_tsquery` is used deliberately over `to_tsquery`: it accepts
    raw user input, supports quoted phrases and `-negation`, and returns an
    empty query rather than raising on garbage like `C++ (2024)`. That makes
    `backend.build_match_query` unnecessary on this path.
    """

    # {D, C, B, A} — mirrors the FTS5 column weights in config.RankingWeights.
    PODCAST_WEIGHTS = "{0.1, 0.3, 0.6, 1.0}"
    EPISODE_WEIGHTS = "{0.1, 0.2, 0.5, 1.0}"

    def _podcast_parts(self) -> MatchParts:
        return MatchParts(
            from_sql=("FROM podcast_search_doc d "
                      "JOIN podcasts p ON p.id = d.podcast_id"),
            relevance=("ts_rank_cd('%s', d.search_vector, "
                       "websearch_to_tsquery('english', ?))" % self.PODCAST_WEIGHTS),
            predicate="d.search_vector @@ websearch_to_tsquery('english', ?)",
            match_params=2,          # relevance, then predicate
            descending=True,         # ts_rank_cd is positive; bigger is better
        )

    def _episode_parts(self) -> MatchParts:
        return MatchParts(
            from_sql=("FROM episode_search_doc d "
                      "JOIN episodes e ON e.id = d.episode_id"),
            relevance=("ts_rank_cd('%s', d.search_vector, "
                       "websearch_to_tsquery('english', ?))" % self.EPISODE_WEIGHTS),
            predicate="d.search_vector @@ websearch_to_tsquery('english', ?)",
            match_params=2,
            descending=True,
        )

    def _normalize(self, raw: float) -> float:
        """ts_rank_cd is positive and unbounded; saturate to 0..1."""
        strength = max(0.0, float(raw))
        return strength / (strength + 0.5)

    def _reset_index(self) -> None:
        # tsvector columns are generated; deleting the doc rows is the rebuild.
        return None


def backend_for(conn, config=CONFIG) -> SqlSearchBackend:
    return (PostgresSearchBackend if conn.dialect.is_postgres
            else SqliteSearchBackend)(conn, config)


def timed_search(backend, query: str, filters: SearchFilters, limit: int, offset: int,
                 kind: str = "all"):
    """Run both searches and report how long it took, for the results header."""
    started = time.perf_counter()
    podcasts, podcast_total = ([], 0)
    episodes, episode_total = ([], 0)
    if kind in ("all", "podcast"):
        podcasts, podcast_total = backend.search_podcasts(query, filters, limit, offset)
    if kind in ("all", "episode"):
        episodes, episode_total = backend.search_episodes(query, filters, limit, offset)
    return podcasts, podcast_total, episodes, episode_total, int(
        (time.perf_counter() - started) * 1000
    )
