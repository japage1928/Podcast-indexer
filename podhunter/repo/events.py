"""Behavioural event log and the metric rollups computed from it.

`events` is append-only and is the only place behaviour is recorded. Every
derived number -- popularity, trending, personalization -- is computed from it,
so a scoring change is a recompute rather than a migration.

Two things this module deliberately does not do:

  * It never claims knowledge of what happened after a click-out. A `clickout`
    event means "the user left for Spotify", not "the user listened".
  * It never overwrites raw events when rolling up. `podcast_metrics` is a
    cache of `events`, and `recompute_metrics` can rebuild it from scratch.
"""

from __future__ import annotations

import math
import sqlite3
from typing import Dict, List, Optional, Sequence

from ..config import CONFIG, TrendingConfig
from ..db import utc_now, utc_ts

# Event kinds. Kept as a closed set so a typo does not silently create a new
# signal that nothing scores.
EVENT_KINDS = frozenset({
    "search", "search_click", "impression", "browse",
    "podcast_view", "episode_view",
    "save_podcast", "save_episode", "unsave", "follow", "unfollow",
    "clickout", "rating", "review",
    "not_interested", "hide_podcast", "hide_topic",
})


class EventRepo:
    def __init__(self, conn: sqlite3.Connection, config=CONFIG):
        self.conn = conn
        self.config = config

    def record(self, kind: str, user_id: Optional[int] = None, anon_id: Optional[str] = None,
               podcast_id: Optional[int] = None, episode_id: Optional[int] = None,
               category_id: Optional[int] = None, query: Optional[str] = None,
               platform: Optional[str] = None, position: Optional[int] = None) -> None:
        """Append one observation. Never raises into a request path."""
        if kind not in EVENT_KINDS:
            return
        try:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO events (user_id, anon_id, kind, podcast_id, episode_id,
                                        category_id, query, platform, position, weight,
                                        created_at, created_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (user_id, anon_id, kind, podcast_id, episode_id, category_id,
                     (query or None), platform, position,
                     self.config.signals.weight(kind), utc_now(), utc_ts()),
                )
        except sqlite3.Error:
            # Analytics must never break a page render.
            pass

    def record_impressions(self, podcast_ids: Sequence[int], user_id: Optional[int] = None,
                           anon_id: Optional[str] = None) -> None:
        """Bulk-log what was shown, so click-through rate is computable."""
        if not podcast_ids:
            return
        now, stamp = utc_now(), utc_ts()
        weight = self.config.signals.weight("impression")
        try:
            with self.conn:
                self.conn.executemany(
                    "INSERT INTO events (user_id, anon_id, kind, podcast_id, position, "
                    "weight, created_at, created_ts) VALUES (?, ?, 'impression', ?, ?, ?, ?, ?)",
                    [(user_id, anon_id, int(pid), position, weight, now, stamp)
                     for position, pid in enumerate(podcast_ids)],
                )
        except sqlite3.Error:
            pass

    # ------------------------------------------------------------- reading --

    def recent_for_actor(self, user_id: Optional[int], anon_id: Optional[str],
                         limit: Optional[int] = None,
                         lookback_days: Optional[int] = None) -> List[sqlite3.Row]:
        """This actor's recent behaviour, newest first."""
        personalization = self.config.personalization
        limit = limit or personalization.max_events
        lookback = lookback_days or personalization.lookback_days
        cutoff = utc_ts() - lookback * 86400

        if user_id:
            where, params = "user_id = ?", [user_id]
        elif anon_id:
            where, params = "anon_id = ?", [anon_id]
        else:
            return []
        return self.conn.execute(
            "SELECT kind, podcast_id, episode_id, category_id, query, weight, created_ts "
            "FROM events WHERE %s AND created_ts >= ? ORDER BY created_ts DESC LIMIT ?"
            % where,
            params + [cutoff, limit],
        ).fetchall()

    def recent_searches(self, user_id: Optional[int], anon_id: Optional[str],
                        limit: int = 10) -> List[str]:
        if user_id:
            where, params = "user_id = ?", [user_id]
        elif anon_id:
            where, params = "anon_id = ?", [anon_id]
        else:
            return []
        rows = self.conn.execute(
            # MIN(query) picks a representative spelling for the group. SQLite
            # allows a bare column here and silently picks one; Postgres does
            # not, and being explicit is right either way.
            "SELECT MIN(query) AS query, MAX(created_ts) AS seen FROM events "
            "WHERE %s AND kind = 'search' AND query IS NOT NULL AND query != '' "
            "GROUP BY LOWER(query) ORDER BY seen DESC LIMIT ?" % where,
            params + [limit],
        ).fetchall()
        return [row["query"] for row in rows]

    def top_queries(self, days: int = 7, limit: int = 20) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT MIN(query) AS query, COUNT(*) AS searches,
                   SUM(CASE WHEN kind = 'search_click' THEN 1 ELSE 0 END) AS clicks
            FROM events
            WHERE kind IN ('search', 'search_click') AND created_ts >= ?
              AND query IS NOT NULL AND query != ''
            GROUP BY LOWER(query) ORDER BY searches DESC LIMIT ?
            """,
            (utc_ts() - days * 86400, limit),
        ).fetchall()

    def platform_distribution(self, days: int = 30) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT platform, COUNT(*) AS clicks FROM events "
            "WHERE kind = 'clickout' AND platform IS NOT NULL AND created_ts >= ? "
            "GROUP BY platform ORDER BY clicks DESC",
            (utc_ts() - days * 86400,),
        ).fetchall()

    def activity_summary(self, days: int = 7) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT kind, COUNT(*) AS n FROM events WHERE created_ts >= ? GROUP BY kind",
            (utc_ts() - days * 86400,),
        ).fetchall()
        return {row["kind"]: int(row["n"]) for row in rows}

    def daily_counts(self, kind: Optional[str] = None, days: int = 30) -> List[sqlite3.Row]:
        sql = ["SELECT %s AS day, COUNT(*) AS n FROM events "
               % self.conn.dialect.day_bucket("created_at"),
               "WHERE created_ts >= ?"]
        params: List = [utc_ts() - days * 86400]
        if kind:
            sql.append("AND kind = ?")
            params.append(kind)
        sql.append("GROUP BY day ORDER BY day")
        return self.conn.execute(" ".join(sql), params).fetchall()

    # ------------------------------------------------- popularity & trending --

    def recompute_metrics(self, trending: Optional[TrendingConfig] = None) -> int:
        """Rebuild `podcast_metrics` and `episode_metrics` from `events`.

        Popular = total observed activity, weighted by signal strength.
        Trending = *acceleration*: this week's rate against the preceding
        weeks' baseline rate. A small show doubling its activity outranks a
        large flat one, which is the entire point of separating the two.
        """
        trending = trending or self.config.trending
        now = utc_ts()
        recent_cutoff = now - trending.recent_days * 86400
        baseline_cutoff = now - trending.baseline_days * 86400
        stamp = utc_now()

        rows = self.conn.execute(
            """
            SELECT podcast_id,
                   SUM(CASE WHEN kind = 'podcast_view' AND created_ts >= ?
                            THEN 1 ELSE 0 END) AS views_7d,
                   SUM(CASE WHEN kind = 'podcast_view' AND created_ts >= ?
                            THEN 1 ELSE 0 END) AS views_30d,
                   SUM(CASE WHEN kind = 'clickout' AND created_ts >= ?
                            THEN 1 ELSE 0 END) AS clickouts_7d,
                   SUM(CASE WHEN kind = 'clickout' THEN 1 ELSE 0 END) AS clickouts_total,
                   SUM(CASE WHEN kind = 'search_click' AND created_ts >= ?
                            THEN 1 ELSE 0 END) AS searches_7d,
                   SUM(CASE WHEN created_ts >= ? AND weight > 0
                            THEN weight ELSE 0 END) AS recent_weight,
                   SUM(CASE WHEN created_ts >= ? AND created_ts < ? AND weight > 0
                            THEN weight ELSE 0 END) AS baseline_weight,
                   SUM(CASE WHEN weight > 0 THEN weight ELSE 0 END) AS total_weight
            FROM events
            WHERE podcast_id IS NOT NULL
            GROUP BY podcast_id
            """,
            (recent_cutoff, now - 30 * 86400, recent_cutoff, recent_cutoff,
             recent_cutoff, baseline_cutoff, recent_cutoff),
        ).fetchall()

        # Saves and follows come from the state tables, not the event log:
        # a user who saves then unsaves should not count.
        saves = dict(self.conn.execute(
            "SELECT podcast_id, COUNT(*) FROM saves WHERE podcast_id IS NOT NULL "
            "GROUP BY podcast_id"
        ).fetchall())
        follows = dict(self.conn.execute(
            "SELECT podcast_id, COUNT(*) FROM follows GROUP BY podcast_id"
        ).fetchall())

        baseline_weeks = max(
            1.0, (trending.baseline_days - trending.recent_days) / float(trending.recent_days)
        )
        updates = []
        for row in rows:
            podcast_id = int(row["podcast_id"])
            save_count = int(saves.get(podcast_id, 0))
            follow_count = int(follows.get(podcast_id, 0))

            total = float(row["total_weight"] or 0.0)
            total += save_count * self.config.signals.weight("save_podcast")
            total += follow_count * self.config.signals.weight("follow")
            # Log so one viral week cannot permanently dwarf every other show.
            popularity = math.log1p(max(0.0, total)) * 10.0

            recent_rate = float(row["recent_weight"] or 0.0)
            baseline_rate = float(row["baseline_weight"] or 0.0) / baseline_weeks
            if recent_rate < trending.min_recent_activity:
                trend = 0.0
            else:
                # Smoothed ratio: +smoothing on both sides keeps a jump from
                # zero from being an infinite multiple.
                ratio = (recent_rate + trending.smoothing) / (baseline_rate + trending.smoothing)
                trend = math.log1p(recent_rate) * min(ratio, 10.0)

            updates.append((
                podcast_id, int(row["views_7d"] or 0), int(row["views_30d"] or 0),
                save_count, follow_count, int(row["clickouts_7d"] or 0),
                int(row["clickouts_total"] or 0), int(row["searches_7d"] or 0),
                round(popularity, 4), round(trend, 4), stamp,
            ))

        # Podcasts with saves/follows but no events still deserve a row.
        for podcast_id in set(list(saves) + list(follows)) - {u[0] for u in updates}:
            total = (int(saves.get(podcast_id, 0)) * self.config.signals.weight("save_podcast")
                     + int(follows.get(podcast_id, 0)) * self.config.signals.weight("follow"))
            updates.append((
                int(podcast_id), 0, 0, int(saves.get(podcast_id, 0)),
                int(follows.get(podcast_id, 0)), 0, 0, 0,
                round(math.log1p(total) * 10.0, 4), 0.0, stamp,
            ))

        with self.conn:
            self.conn.executemany(
                """
                INSERT INTO podcast_metrics (
                    podcast_id, views_7d, views_30d, saves_total, follows_total,
                    clickouts_7d, clickouts_total, searches_7d, popularity, trending, computed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(podcast_id) DO UPDATE SET
                    views_7d = excluded.views_7d, views_30d = excluded.views_30d,
                    saves_total = excluded.saves_total, follows_total = excluded.follows_total,
                    clickouts_7d = excluded.clickouts_7d,
                    clickouts_total = excluded.clickouts_total,
                    searches_7d = excluded.searches_7d, popularity = excluded.popularity,
                    trending = excluded.trending, computed_at = excluded.computed_at
                """,
                updates,
            )
        self._recompute_episode_metrics(recent_cutoff, stamp)
        return len(updates)

    def _recompute_episode_metrics(self, recent_cutoff: int, stamp: str) -> None:
        rows = self.conn.execute(
            """
            SELECT episode_id,
                   SUM(CASE WHEN kind = 'episode_view' AND created_ts >= ?
                            THEN 1 ELSE 0 END) AS views_7d,
                   SUM(CASE WHEN kind = 'clickout' THEN 1 ELSE 0 END) AS clickouts,
                   SUM(CASE WHEN weight > 0 THEN weight ELSE 0 END) AS total_weight,
                   SUM(CASE WHEN created_ts >= ? AND weight > 0
                            THEN weight ELSE 0 END) AS recent_weight
            FROM events WHERE episode_id IS NOT NULL GROUP BY episode_id
            """,
            (recent_cutoff, recent_cutoff),
        ).fetchall()
        saves = dict(self.conn.execute(
            "SELECT episode_id, COUNT(*) FROM saves WHERE episode_id IS NOT NULL "
            "GROUP BY episode_id"
        ).fetchall())

        updates = []
        for row in rows:
            episode_id = int(row["episode_id"])
            save_count = int(saves.get(episode_id, 0))
            total = float(row["total_weight"] or 0.0) + save_count * 3.0
            updates.append((
                episode_id, int(row["views_7d"] or 0), save_count,
                int(row["clickouts"] or 0),
                round(math.log1p(max(0.0, total)) * 10.0, 4),
                round(math.log1p(float(row["recent_weight"] or 0.0)) * 10.0, 4),
                stamp,
            ))
        if not updates:
            return
        with self.conn:
            self.conn.executemany(
                """
                INSERT INTO episode_metrics (episode_id, views_7d, saves_total,
                                             clickouts_total, popularity, trending, computed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(episode_id) DO UPDATE SET
                    views_7d = excluded.views_7d, saves_total = excluded.saves_total,
                    clickouts_total = excluded.clickouts_total,
                    popularity = excluded.popularity, trending = excluded.trending,
                    computed_at = excluded.computed_at
                """,
                updates,
            )

    # ------------------------------------------------------------- charts --

    def top_podcasts(self, metric: str = "popularity", limit: int = 12,
                     category_id: Optional[int] = None,
                     exclude: Optional[set] = None) -> List[int]:
        """Ids for the Popular / Trending shelves.

        The two metrics behave differently when there is no data yet, and that
        asymmetry is deliberate:

          popularity  falls back to recently-active shows, so a freshly
                      installed Pod Hunter with real podcasts and zero traffic
                      still has a usable home page.
          trending    returns nothing until something is genuinely accelerating.
                      An empty trending shelf is honest; a fabricated one is not.
        """
        if metric not in ("popularity", "trending"):
            raise ValueError("metric must be popularity or trending")

        sql = [
            "SELECT p.id FROM podcasts p",
            "LEFT JOIN podcast_metrics m ON m.podcast_id = p.id",
            "LEFT JOIN podcast_current c ON c.podcast_id = p.id",
        ]
        params: List = []
        if category_id:
            sql.append("JOIN podcast_categories pc ON pc.podcast_id = p.id "
                       "AND pc.category_id = ?")
            params.append(category_id)
        sql.append("WHERE p.status = 'active' AND p.merged_into IS NULL "
                   "AND c.title IS NOT NULL")
        if metric == "trending":
            sql.append("AND m.trending > 0")
        if exclude:
            sql.append("AND p.id NOT IN (%s)" % ",".join("?" * len(exclude)))
            params.extend(list(exclude))

        if metric == "trending":
            sql.append("ORDER BY m.trending DESC, p.id LIMIT ?")
        else:
            sql.append("ORDER BY COALESCE(m.popularity, 0) DESC, "
                       "c.last_published DESC, p.id LIMIT ?")
        params.append(limit)
        return [int(row[0]) for row in self.conn.execute(" ".join(sql), params)]

    def newest_episodes(self, limit: int = 12, podcast_ids: Optional[Sequence[int]] = None,
                        category_id: Optional[int] = None) -> List[int]:
        sql = [
            "SELECT e.id FROM episodes e JOIN podcasts p ON p.id = e.podcast_id",
        ]
        params: List = []
        if category_id:
            sql.append("JOIN podcast_categories pc ON pc.podcast_id = p.id "
                       "AND pc.category_id = ?")
            params.append(category_id)
        sql.append("WHERE p.status = 'active' AND p.merged_into IS NULL "
                   "AND e.availability = 'available' AND e.published_ts IS NOT NULL")
        if podcast_ids:
            sql.append("AND e.podcast_id IN (%s)" % ",".join("?" * len(podcast_ids)))
            params.extend([int(i) for i in podcast_ids])
        sql.append("ORDER BY e.published_ts DESC LIMIT ?")
        params.append(limit)
        return [int(row[0]) for row in self.conn.execute(" ".join(sql), params)]
