"""Podcast identity, current metadata, and history.

The three-table split (`podcasts` / `podcast_current` / `podcast_revisions`) is
the core of the data model. Writes go through `upsert_current`, which diffs the
incoming metadata against what is on file and records a revision for every
meaningful change. That is what makes "this show was renamed and changed
networks in 2024" a query rather than an archaeology project.
"""

from __future__ import annotations

import re
import secrets
import sqlite3
import unicodedata
from typing import Dict, Iterable, List, Optional, Sequence

from ..db import utc_now
from ..ingest.platforms import sort_platforms

# Changes to these fields are worth remembering (spec §7, §25).
TRACKED_FIELDS = (
    "title", "description", "artwork_url", "author", "network",
    "website_url", "language", "primary_category",
)

# Fields a revision should show prominently in the UI history panel.
NOTABLE_FIELDS = ("title", "artwork_url", "author", "network", "website_url")

CURRENT_FIELDS = TRACKED_FIELDS + (
    "explicit", "copyright", "owner_name", "owner_email",
    "episode_count", "first_published", "last_published",
    "cadence_days", "quality_score",
)


def new_public_id(prefix: str = "pod") -> str:
    return "%s_%s" % (prefix, secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:12])


def slugify(value: str, fallback: str = "podcast") -> str:
    text = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    text = re.sub(r"[^\w\s-]", "", text).strip().lower()
    text = re.sub(r"[\s_-]+", "-", text).strip("-")
    return text[:70] or fallback


class PodcastRepo:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ------------------------------------------------------------- reading --

    def get(self, podcast_id: int, follow_merge: bool = True) -> Optional[sqlite3.Row]:
        row = self.conn.execute(
            """
            SELECT p.*, c.title, c.description, c.artwork_url, c.author, c.network,
                   c.website_url, c.language, c.explicit, c.primary_category,
                   c.owner_name, c.owner_email, c.episode_count, c.first_published,
                   c.last_published, c.cadence_days, c.quality_score,
                   m.popularity, m.trending, m.rating_avg, m.review_count,
                   m.follows_total, m.saves_total
            FROM podcasts p
            LEFT JOIN podcast_current c ON c.podcast_id = p.id
            LEFT JOIN podcast_metrics m ON m.podcast_id = p.id
            WHERE p.id = ?
            """,
            (podcast_id,),
        ).fetchone()
        if row and follow_merge and row["merged_into"]:
            return self.get(int(row["merged_into"]), follow_merge=False)
        return row

    def get_by_slug(self, slug: str) -> Optional[sqlite3.Row]:
        row = self.conn.execute("SELECT id FROM podcasts WHERE slug = ?", (slug,)).fetchone()
        return self.get(int(row["id"])) if row else None

    def get_by_public_id(self, public_id: str) -> Optional[sqlite3.Row]:
        row = self.conn.execute(
            "SELECT id FROM podcasts WHERE public_id = ?", (public_id,)
        ).fetchone()
        return self.get(int(row["id"])) if row else None

    def get_many(self, podcast_ids: Sequence[int]) -> List[sqlite3.Row]:
        """Batch load, preserving the given order (rankers hand us an order)."""
        ids = [int(i) for i in podcast_ids]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        rows = self.conn.execute(
            """
            SELECT p.id, p.public_id, p.slug, p.status,
                   c.title, c.description, c.artwork_url, c.author, c.network,
                   c.language, c.episode_count, c.last_published, c.explicit,
                   c.primary_category, c.cadence_days,
                   m.popularity, m.trending, m.rating_avg, m.review_count
            FROM podcasts p
            LEFT JOIN podcast_current c ON c.podcast_id = p.id
            LEFT JOIN podcast_metrics m ON m.podcast_id = p.id
            WHERE p.id IN (%s) AND p.merged_into IS NULL
            """ % placeholders,
            ids,
        ).fetchall()
        by_id = {int(row["id"]): row for row in rows}
        return [by_id[i] for i in ids if i in by_id]

    def categories(self, podcast_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT c.id, c.slug, c.name, pc.is_primary
            FROM podcast_categories pc JOIN categories c ON c.id = pc.category_id
            WHERE pc.podcast_id = ? ORDER BY pc.is_primary DESC, c.name
            """,
            (podcast_id,),
        ).fetchall()

    def category_names(self, podcast_id: int) -> List[str]:
        return [row["name"] for row in self.categories(podcast_id)]

    def platform_links(self, podcast_id: int, include_unavailable: bool = False) -> List[dict]:
        sql = ("SELECT platform, url, source, available FROM platform_links "
               "WHERE podcast_id = ? AND episode_id IS NULL")
        if not include_unavailable:
            sql += " AND available = TRUE"
        rows = self.conn.execute(sql, (podcast_id,)).fetchall()
        return sort_platforms([dict(row) for row in rows])

    def social_links(self, podcast_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT network, url FROM social_links WHERE podcast_id = ? ORDER BY network",
            (podcast_id,),
        ).fetchall()

    def feeds(self, podcast_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, url, role, status, last_success_at, last_error, quality_score "
            "FROM feeds WHERE podcast_id = ? ORDER BY role, id",
            (podcast_id,),
        ).fetchall()

    def history(self, podcast_id: int, limit: int = 50,
                notable_only: bool = False) -> List[sqlite3.Row]:
        sql = ("SELECT field, old_value, new_value, source, observed_at "
               "FROM podcast_revisions WHERE podcast_id = ?")
        params: List = [podcast_id]
        if notable_only:
            placeholders = ",".join("?" * len(NOTABLE_FIELDS))
            sql += " AND field IN (%s)" % placeholders
            params.extend(NOTABLE_FIELDS)
        sql += " ORDER BY observed_at DESC, id DESC LIMIT ?"
        params.append(limit)
        return self.conn.execute(sql, params).fetchall()

    def publishing_gaps(self, podcast_id: int, min_days: int = 60) -> List[dict]:
        """Stretches where a show went quiet (spec §25).

        Computed on read from episode dates rather than stored, so it stays
        correct when back-catalogue episodes arrive out of order.
        """
        rows = self.conn.execute(
            "SELECT published_ts, title FROM episodes "
            "WHERE podcast_id = ? AND published_ts IS NOT NULL AND availability != 'removed' "
            "ORDER BY published_ts",
            (podcast_id,),
        ).fetchall()
        gaps = []
        for previous, current in zip(rows, rows[1:]):
            days = (current["published_ts"] - previous["published_ts"]) / 86400.0
            if days >= min_days:
                gaps.append({
                    "days": int(days),
                    "from_ts": previous["published_ts"],
                    "to_ts": current["published_ts"],
                })
        return gaps

    # ------------------------------------------------------------- writing --

    def create(self, title: str, status: str = "pending") -> int:
        now = utc_now()
        slug = self._unique_slug(slugify(title))
        with self.conn:
            podcast_id = self.conn.insert_id(
                "INSERT INTO podcasts (public_id, slug, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (new_public_id(), slug, status, now, now),
            )
            self.conn.execute(
                "INSERT INTO podcast_current (podcast_id, title, updated_at) VALUES (?, ?, ?)",
                (podcast_id, title, now),
            )
            self.conn.execute(
                "INSERT INTO podcast_metrics (podcast_id) VALUES (?) ON CONFLICT DO NOTHING", (podcast_id,)
            )
        return podcast_id

    def _unique_slug(self, base: str) -> str:
        slug = base
        suffix = 2
        while self.conn.execute(
            "SELECT 1 FROM podcasts WHERE slug = ?", (slug,)
        ).fetchone():
            slug = "%s-%d" % (base[:66], suffix)
            suffix += 1
        return slug

    def upsert_current(self, podcast_id: int, values: Dict,
                       source: str = "rss", feed_id: Optional[int] = None) -> List[str]:
        """Update current metadata and record a revision per changed field.

        Returns the names of the fields that changed. A field is only
        overwritten when the incoming value is non-empty: a feed that
        temporarily drops its artwork should not erase what we know.
        """
        now = utc_now()
        existing = self.conn.execute(
            "SELECT * FROM podcast_current WHERE podcast_id = ?", (podcast_id,)
        ).fetchone()
        if existing is None:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO podcast_current (podcast_id, title, updated_at) "
                    "VALUES (?, ?, ?)",
                    (podcast_id, values.get("title") or "Untitled", now),
                )
            existing = self.conn.execute(
                "SELECT * FROM podcast_current WHERE podcast_id = ?", (podcast_id,)
            ).fetchone()

        updates: Dict[str, object] = {}
        revisions: List[tuple] = []
        for field in CURRENT_FIELDS:
            if field not in values:
                continue
            new_value = values[field]
            if new_value is None or new_value == "":
                continue
            old_value = existing[field] if field in existing.keys() else None
            if _same(old_value, new_value):
                continue
            updates[field] = new_value
            if field in TRACKED_FIELDS and old_value not in (None, ""):
                revisions.append((podcast_id, field, str(old_value), str(new_value),
                                  source, feed_id, now))

        if not updates:
            return []

        assignments = ", ".join("%s = ?" % name for name in updates)
        with self.conn:
            self.conn.execute(
                "UPDATE podcast_current SET %s, updated_at = ? WHERE podcast_id = ?"
                % assignments,
                list(updates.values()) + [now, podcast_id],
            )
            self.conn.execute(
                "UPDATE podcasts SET updated_at = ? WHERE id = ?", (now, podcast_id)
            )
            if revisions:
                self.conn.executemany(
                    "INSERT INTO podcast_revisions "
                    "(podcast_id, field, old_value, new_value, source, feed_id, observed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    revisions,
                )
        return list(updates)

    def set_status(self, podcast_id: int, status: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE podcasts SET status = ?, updated_at = ? WHERE id = ?",
                (status, utc_now(), podcast_id),
            )

    def set_categories(self, podcast_id: int, names: Iterable[str]) -> List[int]:
        """Map free-text feed categories onto the internal taxonomy."""
        category_ids = []
        with self.conn:
            self.conn.execute(
                "DELETE FROM podcast_categories WHERE podcast_id = ?", (podcast_id,)
            )
            for position, name in enumerate(names):
                category_id = self._resolve_category(name)
                if category_id is None or category_id in category_ids:
                    continue
                category_ids.append(category_id)
                self.conn.execute(
                    "INSERT INTO podcast_categories "
                    "(podcast_id, category_id, is_primary) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                    (podcast_id, category_id, position == 0),
                )
        if category_ids:
            primary = self.conn.execute(
                "SELECT name FROM categories WHERE id = ?", (category_ids[0],)
            ).fetchone()
            if primary:
                self.upsert_current(podcast_id, {"primary_category": primary["name"]})
        return category_ids

    def _resolve_category(self, name: str) -> Optional[int]:
        if not name or not name.strip():
            return None
        slug = slugify(name)
        row = self.conn.execute(
            "SELECT id FROM categories WHERE slug = ? OR LOWER(name) = ?",
            (slug, name.strip().lower()),
        ).fetchone()
        if row:
            return int(row["id"])
        # Feed categories are messy ("Tech News", "Society & Culture:History").
        # Fall back to a prefix match against the known taxonomy before giving up.
        head = slugify(re.split(r"[:>|/]", name)[0])
        if head:
            row = self.conn.execute(
                "SELECT id FROM categories WHERE slug = ?", (head,)
            ).fetchone()
            if row:
                return int(row["id"])
        return None

    def replace_platform_links(self, podcast_id: int, links: Sequence[dict]) -> int:
        now = utc_now()
        written = 0
        with self.conn:
            for link in links:
                url = (link.get("url") or "").strip()
                platform = (link.get("platform") or "").strip()
                if not url or not platform:
                    continue
                # INSERT OR IGNORE + UPDATE rather than ON CONFLICT: uniqueness
                # is a partial index (see db/schema.py), which ON CONFLICT
                # cannot infer here.
                self.conn.execute(
                    "INSERT INTO platform_links "
                    "(podcast_id, episode_id, platform, url, source, available, created_at) "
                    "VALUES (?, NULL, ?, ?, ?, TRUE, ?) ON CONFLICT DO NOTHING",
                    (podcast_id, platform, url, link.get("source", "rss"), now),
                )
                self.conn.execute(
                    "UPDATE platform_links SET available = TRUE, source = ? "
                    "WHERE podcast_id = ? AND platform = ? AND url = ?",
                    (link.get("source", "rss"), podcast_id, platform, url),
                )
                written += 1
        return written

    def mark_link_unavailable(self, link_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE platform_links SET available = FALSE, last_checked = ? WHERE id = ?",
                (utc_now(), link_id),
            )

    def replace_social_links(self, podcast_id: int, links: Sequence[dict]) -> None:
        with self.conn:
            for link in links:
                if not link.get("url"):
                    continue
                self.conn.execute(
                    "INSERT INTO social_links (podcast_id, network, url) "
                    "VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                    (podcast_id, link.get("network", "web"), link["url"]),
                )

    # --------------------------------------------------------------- merge --

    def merge(self, source_id: int, target_id: int, actor_id: Optional[int] = None) -> Dict:
        """Fold `source_id` into `target_id`, keeping both rows.

        The source row survives with `merged_into` set so old URLs, saved
        items and historical analytics still resolve to the surviving show.
        Reversible via `split`.
        """
        if source_id == target_id:
            raise ValueError("cannot merge a podcast into itself")
        now = utc_now()
        moved = {"episodes": 0, "feeds": 0, "follows": 0, "saves": 0}
        with self.conn:
            # Episodes move unless the target already has that GUID.
            # Portable equivalent of SQLite's UPDATE OR IGNORE: skip rows whose
            # move would collide with one the target already has.
            cursor = self.conn.execute(
                """
                UPDATE episodes SET podcast_id = ?
                WHERE podcast_id = ? AND NOT EXISTS (
                    SELECT 1 FROM episodes other
                    WHERE other.podcast_id = ? AND other.guid = episodes.guid)
                """,
                (target_id, source_id, target_id),
            )
            moved["episodes"] = cursor.rowcount
            cursor = self.conn.execute(
                "UPDATE feeds SET podcast_id = ?, role = 'alternate' WHERE podcast_id = ?",
                (target_id, source_id),
            )
            moved["feeds"] = cursor.rowcount
            cursor = self.conn.execute(
                "UPDATE follows SET podcast_id = ? WHERE podcast_id = ? AND NOT EXISTS ("
                "  SELECT 1 FROM follows other WHERE other.user_id = follows.user_id "
                "  AND other.podcast_id = ?)",
                (target_id, source_id, target_id),
            )
            moved["follows"] = cursor.rowcount
            cursor = self.conn.execute(
                "UPDATE saves SET podcast_id = ? WHERE podcast_id = ? AND NOT EXISTS ("
                "  SELECT 1 FROM saves other WHERE other.user_id = saves.user_id "
                "  AND other.podcast_id = ?)",
                (target_id, source_id, target_id),
            )
            moved["saves"] = cursor.rowcount
            self.conn.execute(
                "UPDATE reviews SET podcast_id = ? WHERE podcast_id = ? AND NOT EXISTS ("
                "  SELECT 1 FROM reviews other WHERE other.user_id = reviews.user_id "
                "  AND other.podcast_id = ?)",
                (target_id, source_id, target_id),
            )
            self.conn.execute(
                "UPDATE events SET podcast_id = ? WHERE podcast_id = ?",
                (target_id, source_id),
            )
            self.conn.execute(
                "INSERT INTO podcast_revisions "
                "(podcast_id, field, old_value, new_value, source, observed_at) "
                "VALUES (?, 'merged_into', ?, ?, 'admin', ?)",
                (source_id, str(source_id), str(target_id), now),
            )
            self.conn.execute(
                "UPDATE podcasts SET merged_into = ?, status = 'merged', updated_at = ? "
                "WHERE id = ?",
                (target_id, now, source_id),
            )
            self.conn.execute(
                "DELETE FROM podcast_search_doc WHERE podcast_id = ?", (source_id,)
            )
            self.conn.execute(
                "UPDATE duplicate_candidates SET state = 'merged', resolved_by = ?, "
                "resolved_at = ? WHERE (podcast_id = ? AND other_id = ?) "
                "OR (podcast_id = ? AND other_id = ?)",
                (actor_id, now, source_id, target_id, target_id, source_id),
            )
        return moved

    def split(self, source_id: int, actor_id: Optional[int] = None) -> None:
        """Undo a merge. Episodes stay with the target; the identity is restored.

        Deliberately conservative: it re-activates the source podcast and
        detaches its feeds so the next crawl repopulates it from the source of
        truth, rather than guessing which episodes originally belonged where.
        """
        now = utc_now()
        with self.conn:
            row = self.conn.execute(
                "SELECT merged_into FROM podcasts WHERE id = ?", (source_id,)
            ).fetchone()
            if not row or not row["merged_into"]:
                raise ValueError("podcast %d is not merged" % source_id)
            target_id = int(row["merged_into"])
            self.conn.execute(
                "UPDATE podcasts SET merged_into = NULL, status = 'active', updated_at = ? "
                "WHERE id = ?",
                (now, source_id),
            )
            self.conn.execute(
                "UPDATE feeds SET podcast_id = ?, role = 'primary' "
                "WHERE podcast_id = ? AND role = 'alternate'",
                (source_id, target_id),
            )
            self.conn.execute(
                "INSERT INTO podcast_revisions "
                "(podcast_id, field, old_value, new_value, source, observed_at) "
                "VALUES (?, 'merged_into', ?, NULL, 'admin', ?)",
                (source_id, str(target_id), now),
            )

    # ------------------------------------------------------------ browsing --

    def list_admin(self, query: Optional[str] = None, status: Optional[str] = None,
                   limit: int = 50, offset: int = 0) -> List[sqlite3.Row]:
        sql = [
            """
            SELECT p.id, p.public_id, p.slug, p.status, p.merged_into,
                   c.title, c.author, c.episode_count, c.last_published, c.quality_score,
                   m.popularity, m.trending
            FROM podcasts p
            LEFT JOIN podcast_current c ON c.podcast_id = p.id
            LEFT JOIN podcast_metrics m ON m.podcast_id = p.id
            WHERE 1 = 1
            """
        ]
        params: List = []
        if query:
            sql.append("AND (c.title LIKE ? OR c.author LIKE ? OR p.slug LIKE ?)")
            params.extend(["%%%s%%" % query] * 3)
        if status:
            sql.append("AND p.status = ?")
            params.append(status)
        sql.append("ORDER BY m.popularity DESC, p.id DESC LIMIT ? OFFSET ?")
        params.extend([limit, offset])
        return self.conn.execute(" ".join(sql), params).fetchall()

    def count_admin(self, query: Optional[str] = None, status: Optional[str] = None) -> int:
        sql = ["SELECT COUNT(*) FROM podcasts p LEFT JOIN podcast_current c "
               "ON c.podcast_id = p.id WHERE 1 = 1"]
        params: List = []
        if query:
            sql.append("AND (c.title LIKE ? OR c.author LIKE ? OR p.slug LIKE ?)")
            params.extend(["%%%s%%" % query] * 3)
        if status:
            sql.append("AND p.status = ?")
            params.append(status)
        return int(self.conn.execute(" ".join(sql), params).fetchone()[0])


def _same(old, new) -> bool:
    if old is None and new is None:
        return True
    if isinstance(old, float) or isinstance(new, float):
        try:
            return abs(float(old or 0) - float(new or 0)) < 1e-9
        except (TypeError, ValueError):
            return False
    return str(old) == str(new)
