"""Episodes as first-class, permanent objects (spec §8).

The rule that shapes this module: an episode that leaves the feed does not
leave Pod Hunter. Feeds commonly expose only the last 50 items; the back
catalogue still existed and people still search for it.

When an episode disappears we mark it `unavailable`, stamp `removed_at`, and
deactivate its listening links -- the metadata stays searchable, but nothing in
the UI implies you can still play it.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import statistics
from datetime import timezone
from typing import Dict, List, Optional, Sequence, Tuple

from ..db import utc_now
from ..ingest.platforms import sort_platforms
from ..models import ParsedEpisode

TRACKED_FIELDS = ("title", "description", "published_at", "duration_s", "audio_url")


def new_public_id() -> str:
    return "ep_%s" % secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:12]


class EpisodeRepo:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ------------------------------------------------------------- reading --

    def get(self, episode_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT e.*, p.slug AS podcast_slug, p.public_id AS podcast_public_id,
                   c.title AS podcast_title, c.artwork_url AS podcast_artwork,
                   c.author AS podcast_author,
                   m.rating_avg, m.review_count
            FROM episodes e
            JOIN podcasts p ON p.id = e.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = e.podcast_id
            LEFT JOIN episode_metrics m ON m.episode_id = e.id
            WHERE e.id = ?
            """,
            (episode_id,),
        ).fetchone()

    def get_by_public_id(self, public_id: str) -> Optional[sqlite3.Row]:
        row = self.conn.execute(
            "SELECT id FROM episodes WHERE public_id = ?", (public_id,)
        ).fetchone()
        return self.get(int(row["id"])) if row else None

    def get_many(self, episode_ids: Sequence[int]) -> List[sqlite3.Row]:
        ids = [int(i) for i in episode_ids]
        if not ids:
            return []
        rows = self.conn.execute(
            """
            SELECT e.id, e.public_id, e.podcast_id, e.title, e.description,
                   e.published_at, e.published_ts, e.duration_s, e.availability,
                   e.image_url, e.episode_number, e.season,
                   p.slug AS podcast_slug, c.title AS podcast_title,
                   c.artwork_url AS podcast_artwork
            FROM episodes e
            JOIN podcasts p ON p.id = e.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = e.podcast_id
            WHERE e.id IN (%s)
            """ % ",".join("?" * len(ids)),
            ids,
        ).fetchall()
        by_id = {int(row["id"]): row for row in rows}
        return [by_id[i] for i in ids if i in by_id]

    def for_podcast(self, podcast_id: int, limit: int = 20, offset: int = 0,
                    include_unavailable: bool = True,
                    order: str = "newest") -> List[sqlite3.Row]:
        sql = ["SELECT * FROM episodes WHERE podcast_id = ?"]
        params: List = [podcast_id]
        if not include_unavailable:
            sql.append("AND availability = 'available'")
        # NULL sorts below everything in SQLite, so DESC puts undated last.
        sql.append("ORDER BY published_ts DESC, id DESC" if order == "newest"
                   else "ORDER BY published_ts ASC, id ASC")
        sql.append("LIMIT ? OFFSET ?")
        params.extend([limit, offset])
        return self.conn.execute(" ".join(sql), params).fetchall()

    def count_for_podcast(self, podcast_id: int, available_only: bool = False) -> int:
        sql = "SELECT COUNT(*) FROM episodes WHERE podcast_id = ?"
        if available_only:
            sql += " AND availability = 'available'"
        return int(self.conn.execute(sql, (podcast_id,)).fetchone()[0])

    def platform_links(self, episode_id: int) -> List[dict]:
        rows = self.conn.execute(
            "SELECT platform, url, source FROM platform_links "
            "WHERE episode_id = ? AND available = TRUE",
            (episode_id,),
        ).fetchall()
        return sort_platforms([dict(row) for row in rows])

    def history(self, episode_id: int, limit: int = 20) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT field, old_value, new_value, observed_at FROM episode_revisions "
            "WHERE episode_id = ? ORDER BY observed_at DESC LIMIT ?",
            (episode_id, limit),
        ).fetchall()

    def latest_guids(self, podcast_id: int, limit: int = 25) -> List[str]:
        """Recent GUIDs, used as a duplicate-detection signal."""
        rows = self.conn.execute(
            "SELECT guid FROM episodes WHERE podcast_id = ? "
            "ORDER BY published_ts DESC LIMIT ?",
            (podcast_id, limit),
        ).fetchall()
        return [row["guid"] for row in rows]

    # ------------------------------------------------------------- writing --

    def sync_from_feed(self, podcast_id: int, parsed: Sequence[ParsedEpisode],
                       feed_id: Optional[int] = None,
                       prune: bool = True) -> Dict[str, int]:
        """Reconcile a podcast's episodes against what this feed now contains.

        Returns counts of inserted / updated / unchanged / removed. Episodes
        missing from the feed are marked unavailable, never deleted.

        `prune` must be False for a non-primary feed. A mirror or a superseded
        network feed usually carries a shorter window than the primary one, and
        letting it prune would mark the real back catalogue as removed.
        """
        now = utc_now()
        stats = {"inserted": 0, "updated": 0, "unchanged": 0, "removed": 0, "restored": 0}
        seen_guids = set()

        for episode in parsed:
            if not episode.guid:
                continue
            if episode.guid in seen_guids:
                # A feed listing the same GUID twice is malformed; first wins.
                continue
            seen_guids.add(episode.guid)
            action = self._upsert(podcast_id, episode, now, feed_id)
            stats[action] = stats.get(action, 0) + 1

        if prune:
            stats["removed"] = self._mark_missing(podcast_id, seen_guids, now, feed_id)
        self._refresh_rollup(podcast_id)
        return stats

    def _upsert(self, podcast_id: int, episode: ParsedEpisode, now: str,
                feed_id: Optional[int] = None) -> str:
        published_at = published_ts = None
        if episode.published_at is not None:
            moment = episode.published_at
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            published_at = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            published_ts = int(moment.timestamp())

        item_hash = hashlib.sha256(
            (episode.raw_item_xml or repr(episode)).encode("utf-8")
        ).hexdigest()

        existing = self.conn.execute(
            "SELECT id, item_hash, availability, title, description, published_at, "
            "duration_s, audio_url FROM episodes WHERE podcast_id = ? AND guid = ?",
            (podcast_id, episode.guid),
        ).fetchone()

        values = (
            episode.title, episode.description, published_at, published_ts,
            episode.duration_s, episode.episode_number, episode.season,
            episode.episode_type, bool(episode.explicit),
            episode.audio_url, episode.audio_type, episode.audio_bytes,
            episode.page_url, episode.image_url,
        )

        if existing is None:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO episodes (
                        public_id, podcast_id, source_feed_id, guid, title, description,
                        published_at, published_ts, duration_s, episode_number, season,
                        episode_type, explicit, audio_url, audio_type, audio_bytes,
                        page_url, image_url, availability, first_seen_at, last_seen_at,
                        item_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                              'available', ?, ?, ?)
                    """,
                    (new_public_id(), podcast_id, feed_id, episode.guid) + values
                    + (now, now, item_hash),
                )
            return "inserted"

        episode_id = int(existing["id"])
        was_unavailable = existing["availability"] != "available"

        if existing["item_hash"] == item_hash and not was_unavailable:
            with self.conn:
                self.conn.execute(
                    "UPDATE episodes SET last_seen_at = ? WHERE id = ?", (now, episode_id)
                )
            return "unchanged"

        revisions = []
        incoming = {
            "title": episode.title, "description": episode.description,
            "published_at": published_at, "duration_s": episode.duration_s,
            "audio_url": episode.audio_url,
        }
        for field in TRACKED_FIELDS:
            old_value = existing[field]
            new_value = incoming.get(field)
            if new_value not in (None, "") and str(old_value) != str(new_value):
                revisions.append((episode_id, field, _short(old_value), _short(new_value), now))

        with self.conn:
            self.conn.execute(
                """
                UPDATE episodes SET
                    title = ?, description = ?, published_at = ?, published_ts = ?,
                    duration_s = ?, episode_number = ?, season = ?, episode_type = ?,
                    explicit = ?, audio_url = ?, audio_type = ?, audio_bytes = ?,
                    page_url = ?, image_url = ?,
                    availability = 'available', removed_at = NULL,
                    source_feed_id = COALESCE(?, source_feed_id),
                    last_seen_at = ?, item_hash = ?
                WHERE id = ?
                """,
                values + (feed_id, now, item_hash, episode_id),
            )
            if revisions:
                self.conn.executemany(
                    "INSERT INTO episode_revisions "
                    "(episode_id, field, old_value, new_value, observed_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    revisions,
                )
            if was_unavailable:
                self.conn.execute(
                    "UPDATE platform_links SET available = TRUE WHERE episode_id = ?",
                    (episode_id,),
                )
        return "restored" if was_unavailable else "updated"

    def _mark_missing(self, podcast_id: int, seen_guids: set, now: str,
                      feed_id: Optional[int] = None) -> int:
        """Mark episodes absent from this feed pass as unavailable.

        Two guards: if the feed returned nothing we assume a broken fetch rather
        than a show that deleted its whole catalogue, and we only consider
        episodes this feed is responsible for (or that predate feed tracking).
        """
        if not seen_guids:
            return 0
        sql = ("SELECT id, guid FROM episodes "
               "WHERE podcast_id = ? AND availability = 'available'")
        params: List = [podcast_id]
        if feed_id is not None:
            sql += " AND (source_feed_id IS NULL OR source_feed_id = ?)"
            params.append(feed_id)
        rows = self.conn.execute(sql, params).fetchall()
        missing = [int(row["id"]) for row in rows if row["guid"] not in seen_guids]
        if not missing:
            return 0
        placeholders = ",".join("?" * len(missing))
        with self.conn:
            self.conn.execute(
                "UPDATE episodes SET availability = 'unavailable', removed_at = ? "
                "WHERE id IN (%s)" % placeholders,
                [now] + missing,
            )
            # Do not keep offering links to something that is gone (spec §8).
            self.conn.execute(
                "UPDATE platform_links SET available = FALSE, last_checked = ? "
                "WHERE episode_id IN (%s)" % placeholders,
                [now] + missing,
            )
            self.conn.executemany(
                "INSERT INTO episode_revisions "
                "(episode_id, field, old_value, new_value, observed_at) "
                "VALUES (?, 'availability', 'available', 'unavailable', ?)",
                [(episode_id, now) for episode_id in missing],
            )
        return len(missing)

    def _refresh_rollup(self, podcast_id: int) -> None:
        """Recompute the denormalized counters on `podcast_current`.

        `first_published` spans everything we have ever seen -- when the archive
        starts is a historical fact. `last_published` counts only episodes still
        in the feed, because it answers "is this show still publishing", and a
        show that deleted its latest episode has not published more recently
        than the one before it.
        """
        row = self.conn.execute(
            "SELECT COUNT(*) AS total, MIN(published_at) AS first_pub "
            "FROM episodes WHERE podcast_id = ? AND published_at IS NOT NULL",
            (podcast_id,),
        ).fetchone()
        last = self.conn.execute(
            "SELECT MAX(published_at) AS last_pub FROM episodes "
            "WHERE podcast_id = ? AND published_at IS NOT NULL "
            "AND availability = 'available'",
            (podcast_id,),
        ).fetchone()
        last_pub = last["last_pub"] if last and last["last_pub"] else None
        if last_pub is None:
            # Nothing currently available: fall back so the field is never blank.
            fallback = self.conn.execute(
                "SELECT MAX(published_at) AS last_pub FROM episodes "
                "WHERE podcast_id = ? AND published_at IS NOT NULL",
                (podcast_id,),
            ).fetchone()
            last_pub = fallback["last_pub"] if fallback else None
        with self.conn:
            self.conn.execute(
                "UPDATE podcast_current SET episode_count = ?, first_published = ?, "
                "last_published = ?, cadence_days = ? WHERE podcast_id = ?",
                (
                    int(row["total"] or 0), row["first_pub"], last_pub,
                    self.cadence_days(podcast_id), podcast_id,
                ),
            )

    def cadence_days(self, podcast_id: int, sample: int = 20) -> Optional[float]:
        """Median gap between recent episodes, in days.

        Median rather than mean so one three-month hiatus does not make a
        weekly show look monthly.
        """
        rows = self.conn.execute(
            "SELECT published_ts FROM episodes WHERE podcast_id = ? "
            "AND published_ts IS NOT NULL ORDER BY published_ts DESC LIMIT ?",
            (podcast_id, sample),
        ).fetchall()
        stamps = [int(row["published_ts"]) for row in rows]
        if len(stamps) < 3:
            return None
        gaps = [(a - b) / 86400.0 for a, b in zip(stamps, stamps[1:]) if a > b]
        return round(statistics.median(gaps), 2) if gaps else None

    def replace_platform_links(self, episode_id: int, links: Sequence[dict]) -> None:
        now = utc_now()
        with self.conn:
            for link in links:
                if not link.get("url") or not link.get("platform"):
                    continue
                self.conn.execute(
                    "INSERT INTO platform_links "
                    "(podcast_id, episode_id, platform, url, source, available, created_at) "
                    "VALUES (NULL, ?, ?, ?, ?, TRUE, ?) ON CONFLICT DO NOTHING",
                    (episode_id, link["platform"], link["url"], link.get("source", "rss"), now),
                )
                self.conn.execute(
                    "UPDATE platform_links SET available = TRUE "
                    "WHERE episode_id = ? AND platform = ? AND url = ?",
                    (episode_id, link["platform"], link["url"]),
                )


CADENCE_BANDS: Tuple[Tuple[str, float, float], ...] = (
    ("daily", 0.0, 2.0),
    ("weekly", 2.0, 10.0),
    ("biweekly", 10.0, 20.0),
    ("monthly", 20.0, 45.0),
    ("rare", 45.0, 1e9),
)


def cadence_band(days: Optional[float]) -> Optional[str]:
    if days is None:
        return None
    for name, low, high in CADENCE_BANDS:
        if low <= days < high:
            return name
    return "rare"


def cadence_label(days: Optional[float]) -> str:
    band = cadence_band(days)
    return {
        "daily": "Daily", "weekly": "Weekly", "biweekly": "Every 2 weeks",
        "monthly": "Monthly", "rare": "Occasionally",
    }.get(band, "Unknown")


def _short(value, limit: int = 400) -> Optional[str]:
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "..."
