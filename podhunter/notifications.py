"""Notification fan-out (spec §26).

Two kinds in V1: a new episode from a followed show, and occasional discovery
suggestions. Both respect the user's per-account preferences, and both are
rate-limited by design -- `follows.last_notified_episode_id` means a back-catalogue
import cannot produce two hundred alerts for one show.

Delivery is deliberately not implemented here. Rows land in `notifications`,
which the in-app alerts page reads; wiring email or push is a matter of draining
that table.
"""

from __future__ import annotations

import sqlite3
from typing import List

from .db import utc_now
from .repo.users import UserRepo


def fan_out_new_episodes(conn: sqlite3.Connection, max_per_user: int = 20) -> int:
    """Queue one notification per followed show that has published since last time.

    Per show, not per episode: someone following a daily news podcast gets
    "3 new episodes", never three alerts.
    """
    users = UserRepo(conn)
    created = 0

    rows = conn.execute(
        """
        SELECT f.user_id, f.podcast_id, f.last_notified_episode_id,
               c.title AS podcast_title
        FROM follows f
        JOIN users u ON u.id = f.user_id
        LEFT JOIN podcast_current c ON c.podcast_id = f.podcast_id
        WHERE f.notify = TRUE AND u.notify_new_episodes = TRUE AND u.status = 'active'
        """
    ).fetchall()

    per_user: dict = {}
    for row in rows:
        user_id = int(row["user_id"])
        if per_user.get(user_id, 0) >= max_per_user:
            continue

        episodes = conn.execute(
            """
            SELECT id, public_id, title FROM episodes
            WHERE podcast_id = ? AND availability = 'available'
              -- COALESCE rather than `? IS NULL OR id > ?`: Postgres cannot
              -- infer a type for a parameter that only appears in `IS NULL`.
              AND id > COALESCE(?, 0)
            ORDER BY published_ts DESC LIMIT 25
            """,
            (int(row["podcast_id"]), row["last_notified_episode_id"]),
        ).fetchall()
        if not episodes:
            continue

        newest = episodes[0]
        if row["last_notified_episode_id"] is None:
            # First sync after following: record the watermark, stay quiet.
            _set_watermark(conn, user_id, int(row["podcast_id"]), int(newest["id"]))
            continue

        count = len(episodes)
        users.add_notification(
            user_id, "new_episode",
            title="%s published %s" % (
                row["podcast_title"] or "A show you follow",
                "a new episode" if count == 1 else "%d new episodes" % count,
            ),
            body=newest["title"],
            podcast_id=int(row["podcast_id"]),
            episode_id=int(newest["id"]),
        )
        _set_watermark(conn, user_id, int(row["podcast_id"]), int(newest["id"]))
        per_user[user_id] = per_user.get(user_id, 0) + 1
        created += 1

    return created


def _set_watermark(conn: sqlite3.Connection, user_id: int, podcast_id: int,
                   episode_id: int) -> None:
    with conn:
        conn.execute(
            "UPDATE follows SET last_notified_episode_id = ? "
            "WHERE user_id = ? AND podcast_id = ?",
            (episode_id, user_id, podcast_id),
        )


def fan_out_discovery(conn: sqlite3.Connection, limit: int = 50) -> int:
    """Suggest a show to users who opted into discovery notifications."""
    from .recommend.engine import Recommender

    recommender = Recommender(conn)
    users = UserRepo(conn)
    created = 0

    candidates = conn.execute(
        "SELECT id FROM users WHERE notify_discovery = TRUE AND status = 'active' "
        "AND personalization_enabled = TRUE LIMIT ?",
        (limit,),
    ).fetchall()

    for row in candidates:
        user_id = int(row["id"])
        # Do not repeat a suggestion this user already received.
        already = {
            int(r["podcast_id"])
            for r in conn.execute(
                "SELECT podcast_id FROM notifications WHERE user_id = ? "
                "AND kind = 'discovery' AND podcast_id IS NOT NULL",
                (user_id,),
            )
        }
        profile = recommender.build_profile(user_id)
        picks: List[int] = [
            pid for pid in recommender.for_you(profile, limit=5) if pid not in already
        ]
        if not picks:
            continue
        podcast = conn.execute(
            "SELECT title FROM podcast_current WHERE podcast_id = ?", (picks[0],)
        ).fetchone()
        if not podcast:
            continue
        users.add_notification(
            user_id, "discovery",
            title="You might like %s" % podcast["title"],
            body="Based on what you've been listening to.",
            podcast_id=picks[0],
        )
        created += 1
    return created
