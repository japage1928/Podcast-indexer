"""Accounts, sessions, and everything a signed-in user owns.

Accounts are optional (spec §16). Nothing in the browse or search path calls
into this module -- anonymous users get the full directory, and an account only
adds persistence.
"""

from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence

from werkzeug.security import check_password_hash, generate_password_hash

from ..db import utc_now


def new_public_id() -> str:
    return "usr_%s" % secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:12]


class UserRepo:
    def __init__(self, conn):
        self.conn = conn
        # `podcast_id IS ?` matches NULL to NULL on SQLite; Postgres spells
        # the same thing `IS NOT DISTINCT FROM`.
        self._pod_is = conn.dialect.null_safe_eq("podcast_id")
        self._ep_is = conn.dialect.null_safe_eq("episode_id")

    # -------------------------------------------------------------- accounts --

    def create(self, email: str, password: str, display_name: Optional[str] = None,
               role: str = "user") -> int:
        email = email.strip().lower()
        now = utc_now()
        with self.conn:
            new_id = self.conn.insert_id(
                "INSERT INTO users (public_id, email, password_hash, display_name, role, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (new_public_id(), email, generate_password_hash(password),
                 display_name or email.split("@")[0], role, now),
            )
        return new_id

    def get(self, user_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    def get_by_email(self, email: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM users WHERE email = ?", (email.strip().lower(),)
        ).fetchone()

    def verify(self, email: str, password: str) -> Optional[sqlite3.Row]:
        user = self.get_by_email(email)
        if not user or user["status"] != "active":
            return None
        if not check_password_hash(user["password_hash"], password):
            return None
        return user

    def set_password(self, user_id: int, password: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (generate_password_hash(password), user_id),
            )

    def update_settings(self, user_id: int, **fields) -> None:
        allowed = {
            "display_name", "personalization_enabled", "notify_new_episodes",
            "notify_discovery", "notify_frequency", "onboarded_at", "status", "role",
        }
        boolean = {"personalization_enabled", "notify_new_episodes", "notify_discovery"}
        updates = {
            key: (bool(value) if key in boolean else value)
            for key, value in fields.items() if key in allowed
        }
        if not updates:
            return
        assignments = ", ".join("%s = ?" % key for key in updates)
        with self.conn:
            self.conn.execute(
                "UPDATE users SET %s WHERE id = ?" % assignments,
                list(updates.values()) + [user_id],
            )

    def touch(self, user_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE users SET last_seen_at = ? WHERE id = ?", (utc_now(), user_id)
            )

    def delete(self, user_id: int) -> None:
        """Full account deletion. Cascades remove every trace (spec §41)."""
        with self.conn:
            self.conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    def clear_history(self, user_id: int) -> int:
        """Erase behavioural history without deleting the account (spec §41)."""
        with self.conn:
            cursor = self.conn.execute("DELETE FROM events WHERE user_id = ?", (user_id,))
        return cursor.rowcount

    # -------------------------------------------------------------- sessions --

    def create_session(self, user_id: int, days: int = 30,
                       user_agent: Optional[str] = None) -> str:
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        with self.conn:
            self.conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at, user_agent) "
                "VALUES (?, ?, ?, ?, ?)",
                (token, user_id, now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                 (now + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 (user_agent or "")[:300]),
            )
        return token

    def user_for_session(self, token: Optional[str]) -> Optional[sqlite3.Row]:
        if not token:
            return None
        return self.conn.execute(
            """
            SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token = ? AND s.expires_at > ? AND u.status = 'active'
            """,
            (token, utc_now()),
        ).fetchone()

    def destroy_session(self, token: Optional[str]) -> None:
        if not token:
            return
        with self.conn:
            self.conn.execute("DELETE FROM sessions WHERE token = ?", (token,))

    def purge_expired_sessions(self) -> int:
        with self.conn:
            cursor = self.conn.execute(
                "DELETE FROM sessions WHERE expires_at <= ?", (utc_now(),)
            )
        return cursor.rowcount

    # ------------------------------------------------------------- interests --

    def set_interests(self, user_id: int, category_ids: Sequence[int]) -> None:
        now = utc_now()
        with self.conn:
            self.conn.execute("DELETE FROM user_interests WHERE user_id = ?", (user_id,))
            self.conn.executemany(
                "INSERT INTO user_interests (user_id, category_id, created_at) "
                "VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                [(user_id, int(cid), now) for cid in category_ids],
            )
            self.conn.execute(
                "UPDATE users SET onboarded_at = COALESCE(onboarded_at, ?) WHERE id = ?",
                (now, user_id),
            )

    def interests(self, user_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT c.id, c.slug, c.name, ui.weight FROM user_interests ui "
            "JOIN categories c ON c.id = ui.category_id WHERE ui.user_id = ? ORDER BY c.name",
            (user_id,),
        ).fetchall()

    def interest_ids(self, user_id: int) -> List[int]:
        return [
            int(row["category_id"])
            for row in self.conn.execute(
                "SELECT category_id FROM user_interests WHERE user_id = ?", (user_id,)
            )
        ]

    # ------------------------------------------------------- saves & follows --

    def save(self, user_id: int, podcast_id: Optional[int] = None,
             episode_id: Optional[int] = None) -> bool:
        """Bookmark a podcast or episode. Returns True if newly saved."""
        if not podcast_id and not episode_id:
            raise ValueError("save needs a podcast_id or episode_id")
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO saves (user_id, podcast_id, episode_id, created_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (user_id, podcast_id, episode_id, utc_now()),
            )
        return cursor.rowcount > 0

    def unsave(self, user_id: int, podcast_id: Optional[int] = None,
               episode_id: Optional[int] = None) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM saves WHERE user_id = ? AND %s AND %s" % (self._pod_is, self._ep_is),
                (user_id, podcast_id, episode_id),
            )

    def is_saved(self, user_id: int, podcast_id: Optional[int] = None,
                 episode_id: Optional[int] = None) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM saves WHERE user_id = ? AND %s AND %s" % (self._pod_is, self._ep_is),
            (user_id, podcast_id, episode_id),
        ).fetchone() is not None

    def follow(self, user_id: int, podcast_id: int) -> bool:
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO follows (user_id, podcast_id, created_at) "
                "VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (user_id, podcast_id, utc_now()),
            )
        return cursor.rowcount > 0

    def unfollow(self, user_id: int, podcast_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM follows WHERE user_id = ? AND podcast_id = ?",
                (user_id, podcast_id),
            )

    def is_following(self, user_id: int, podcast_id: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM follows WHERE user_id = ? AND podcast_id = ?",
            (user_id, podcast_id),
        ).fetchone() is not None

    def followed_ids(self, user_id: int) -> List[int]:
        return [
            int(row["podcast_id"])
            for row in self.conn.execute(
                "SELECT podcast_id FROM follows WHERE user_id = ?", (user_id,)
            )
        ]

    def saved_podcasts(self, user_id: int, limit: int = 50) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT p.id, p.slug, p.public_id, c.title, c.artwork_url, c.author,
                   c.episode_count, s.created_at AS saved_at
            FROM saves s
            JOIN podcasts p ON p.id = s.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = p.id
            WHERE s.user_id = ? AND s.podcast_id IS NOT NULL
            ORDER BY s.created_at DESC LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()

    def saved_episodes(self, user_id: int, limit: int = 50) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT e.id, e.public_id, e.title, e.published_at, e.duration_s,
                   e.availability, p.slug AS podcast_slug, c.title AS podcast_title,
                   c.artwork_url AS podcast_artwork, s.created_at AS saved_at
            FROM saves s
            JOIN episodes e ON e.id = s.episode_id
            JOIN podcasts p ON p.id = e.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = p.id
            WHERE s.user_id = ? AND s.episode_id IS NOT NULL
            ORDER BY s.created_at DESC LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()

    def followed_podcasts(self, user_id: int, limit: int = 100) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT p.id, p.slug, p.public_id, c.title, c.artwork_url, c.author,
                   c.last_published, c.episode_count, f.created_at AS followed_at
            FROM follows f
            JOIN podcasts p ON p.id = f.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = p.id
            WHERE f.user_id = ?
            ORDER BY c.last_published DESC LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()

    # -------------------------------------------------- reviews and ratings --

    def upsert_review(self, user_id: int, rating: int, podcast_id: Optional[int] = None,
                      episode_id: Optional[int] = None, title: Optional[str] = None,
                      body: Optional[str] = None) -> int:
        """One active review per user per target (spec §24); editing replaces it."""
        if not 1 <= int(rating) <= 5:
            raise ValueError("rating must be 1-5")
        if not podcast_id and not episode_id:
            raise ValueError("review needs a target")
        now = utc_now()
        # Explicit read-then-write rather than ON CONFLICT: uniqueness here is
        # enforced by two *partial* indexes (see the note in db/schema.py), and
        # a single ON CONFLICT clause cannot target both of them.
        existing = self.conn.execute(
            "SELECT id FROM reviews WHERE user_id = ? AND %s AND %s" % (self._pod_is, self._ep_is),
            (user_id, podcast_id, episode_id),
        ).fetchone()

        with self.conn:
            if existing:
                self.conn.execute(
                    "UPDATE reviews SET rating = ?, title = ?, body = ?, updated_at = ?, "
                    "status = 'published' WHERE id = ?",
                    (int(rating), title, body, now, int(existing["id"])),
                )
                review_id = int(existing["id"])
            else:
                review_id = self.conn.insert_id(
                    "INSERT INTO reviews (user_id, podcast_id, episode_id, rating, title, "
                    "body, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (user_id, podcast_id, episode_id, int(rating), title, body, now, now),
                )

        self.refresh_rating(podcast_id=podcast_id, episode_id=episode_id)
        return review_id

    def delete_review(self, user_id: int, review_id: int) -> bool:
        row = self.conn.execute(
            "SELECT podcast_id, episode_id FROM reviews WHERE id = ? AND user_id = ?",
            (review_id, user_id),
        ).fetchone()
        if not row:
            return False
        with self.conn:
            self.conn.execute("DELETE FROM reviews WHERE id = ?", (review_id,))
        self.refresh_rating(podcast_id=row["podcast_id"], episode_id=row["episode_id"])
        return True

    def my_review(self, user_id: int, podcast_id: Optional[int] = None,
                  episode_id: Optional[int] = None) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM reviews WHERE user_id = ? AND %s AND %s" % (self._pod_is, self._ep_is),
            (user_id, podcast_id, episode_id),
        ).fetchone()

    def reviews_for(self, podcast_id: Optional[int] = None,
                    episode_id: Optional[int] = None, limit: int = 20) -> List[sqlite3.Row]:
        column = "podcast_id" if podcast_id else "episode_id"
        target = podcast_id or episode_id
        return self.conn.execute(
            """
            SELECT r.*, u.display_name FROM reviews r
            JOIN users u ON u.id = r.user_id
            WHERE r.%s = ? AND r.status = 'published'
            ORDER BY r.created_at DESC LIMIT ?
            """ % column,
            (target, limit),
        ).fetchall()

    def refresh_rating(self, podcast_id: Optional[int] = None,
                       episode_id: Optional[int] = None) -> None:
        """Recompute the aggregate after any review change."""
        if podcast_id:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n, AVG(rating) AS avg FROM reviews "
                "WHERE podcast_id = ? AND status = 'published'",
                (podcast_id,),
            ).fetchone()
            with self.conn:
                self.conn.execute(
                    "INSERT INTO podcast_metrics (podcast_id, review_count, rating_avg) "
                    "VALUES (?, ?, ?) ON CONFLICT(podcast_id) DO UPDATE SET "
                    "review_count = excluded.review_count, rating_avg = excluded.rating_avg",
                    (podcast_id, int(row["n"] or 0), row["avg"]),
                )
        if episode_id:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n, AVG(rating) AS avg FROM reviews "
                "WHERE episode_id = ? AND status = 'published'",
                (episode_id,),
            ).fetchone()
            with self.conn:
                self.conn.execute(
                    "INSERT INTO episode_metrics (episode_id, review_count, rating_avg) "
                    "VALUES (?, ?, ?) ON CONFLICT(episode_id) DO UPDATE SET "
                    "review_count = excluded.review_count, rating_avg = excluded.rating_avg",
                    (episode_id, int(row["n"] or 0), row["avg"]),
                )

    # -------------------------------------------- recommendation correction --

    def add_feedback(self, user_id: int, action: str, podcast_id: Optional[int] = None,
                     category_id: Optional[int] = None) -> None:
        """Record 'not interested' / 'hide podcast' / 'hide topic' (spec §20)."""
        if action not in ("not_interested", "hide_podcast", "hide_topic"):
            raise ValueError("unknown feedback action: %s" % action)
        with self.conn:
            self.conn.execute(
                "INSERT INTO recommendation_feedback "
                "(user_id, podcast_id, category_id, action, created_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (user_id, podcast_id, category_id, action, utc_now()),
            )

    def remove_feedback(self, user_id: int, feedback_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM recommendation_feedback WHERE id = ? AND user_id = ?",
                (feedback_id, user_id),
            )

    def feedback(self, user_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT rf.*, c.title AS podcast_title, cat.name AS category_name
            FROM recommendation_feedback rf
            LEFT JOIN podcast_current c ON c.podcast_id = rf.podcast_id
            LEFT JOIN categories cat ON cat.id = rf.category_id
            WHERE rf.user_id = ? ORDER BY rf.created_at DESC
            """,
            (user_id,),
        ).fetchall()

    def suppressed(self, user_id: int) -> Dict[str, set]:
        """Podcast and category ids the user asked not to see again."""
        podcasts, categories = set(), set()
        for row in self.conn.execute(
            "SELECT podcast_id, category_id, action FROM recommendation_feedback "
            "WHERE user_id = ?",
            (user_id,),
        ):
            if row["podcast_id"]:
                podcasts.add(int(row["podcast_id"]))
            if row["category_id"]:
                categories.add(int(row["category_id"]))
        return {"podcasts": podcasts, "categories": categories}

    # --------------------------------------------------------- notifications --

    def add_notification(self, user_id: int, kind: str, title: str,
                         body: Optional[str] = None, podcast_id: Optional[int] = None,
                         episode_id: Optional[int] = None) -> int:
        with self.conn:
            new_id = self.conn.insert_id(
                "INSERT INTO notifications (user_id, kind, podcast_id, episode_id, title, "
                "body, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, kind, podcast_id, episode_id, title, body, utc_now()),
            )
        return new_id

    def notifications(self, user_id: int, limit: int = 50,
                      unread_only: bool = False) -> List[sqlite3.Row]:
        sql = ("SELECT n.*, p.slug AS podcast_slug, e.public_id AS episode_public_id "
               "FROM notifications n "
               "LEFT JOIN podcasts p ON p.id = n.podcast_id "
               "LEFT JOIN episodes e ON e.id = n.episode_id WHERE n.user_id = ?")
        if unread_only:
            sql += " AND n.read_at IS NULL"
        sql += " ORDER BY n.created_at DESC LIMIT ?"
        return self.conn.execute(sql, (user_id, limit)).fetchall()

    def unread_count(self, user_id: int) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND read_at IS NULL",
            (user_id,),
        ).fetchone()[0])

    def mark_notifications_read(self, user_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL",
                (utc_now(), user_id),
            )
