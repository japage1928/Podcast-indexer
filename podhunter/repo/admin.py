"""Feeds, moderation queues, creator claims, sponsorship, and the audit log.

Everything an operator touches lives here. The rule from spec §31 -- every
meaningful administrative action is auditable -- is enforced by `AuditRepo.log`
being called from the admin views on each mutation.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence

from ..db import utc_now


def _iso_in(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


class FeedRepo:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def add(self, url: str, source: str = "manual", podcast_id: Optional[int] = None,
            role: str = "primary") -> int:
        now = utc_now()
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO feeds (url, podcast_id, role, discovered_via, "
                "discovered_at, next_crawl_at) VALUES (?, ?, ?, ?, ?, ?)",
                (url, podcast_id, role, source, now, now),
            )
        row = self.conn.execute("SELECT id FROM feeds WHERE url = ?", (url,)).fetchone()
        return int(row["id"])

    def get(self, feed_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM feeds WHERE id = ?", (feed_id,)).fetchone()

    def get_by_url(self, url: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM feeds WHERE url = ?", (url,)).fetchone()

    def due(self, limit: int = 100, include_failed: bool = False) -> List[sqlite3.Row]:
        """Feeds whose next scheduled crawl has arrived."""
        sql = [
            "SELECT * FROM feeds WHERE (next_crawl_at IS NULL OR next_crawl_at <= ?)",
            "AND status NOT IN ('rejected', 'quarantined')",
        ]
        params: List = [utc_now()]
        if not include_failed:
            sql.append("AND consecutive_fails < 10")
        sql.append("ORDER BY COALESCE(next_crawl_at, discovered_at) LIMIT ?")
        params.append(limit)
        return self.conn.execute(" ".join(sql), params).fetchall()

    def record_success(self, feed_id: int, status: int, etag: Optional[str],
                       last_modified: Optional[str], body_hash: Optional[str],
                       interval_s: int) -> None:
        now = utc_now()
        with self.conn:
            self.conn.execute(
                """
                UPDATE feeds SET last_fetched_at = ?, last_success_at = ?, last_status = ?,
                    last_error = NULL, consecutive_fails = 0, etag = ?, last_modified = ?,
                    body_hash = COALESCE(?, body_hash), crawl_interval_s = ?, next_crawl_at = ?
                WHERE id = ?
                """,
                (now, now, status, etag, last_modified, body_hash, interval_s,
                 _iso_in(interval_s), feed_id),
            )

    def record_failure(self, feed_id: int, error: str, status: Optional[int] = None,
                       base_interval_s: int = 86_400) -> None:
        """Back off exponentially so a dead feed is not hammered daily forever."""
        row = self.conn.execute(
            "SELECT consecutive_fails FROM feeds WHERE id = ?", (feed_id,)
        ).fetchone()
        fails = int(row["consecutive_fails"] if row else 0) + 1
        backoff = min(base_interval_s * (2 ** min(fails, 5)), 30 * 86_400)
        new_status = "unavailable" if fails >= 3 else None
        with self.conn:
            self.conn.execute(
                """
                UPDATE feeds SET last_fetched_at = ?, last_status = ?, last_error = ?,
                    consecutive_fails = ?, next_crawl_at = ?,
                    status = COALESCE(?, status)
                WHERE id = ?
                """,
                (utc_now(), status, error[:500], fails, _iso_in(backoff), new_status, feed_id),
            )

    def set_status(self, feed_id: int, status: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE feeds SET status = ? WHERE id = ?", (status, feed_id))

    def attach(self, feed_id: int, podcast_id: int, role: str = "primary") -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE feeds SET podcast_id = ?, role = ? WHERE id = ?",
                (podcast_id, role, feed_id),
            )

    def schedule_now(self, feed_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE feeds SET next_crawl_at = ?, consecutive_fails = 0 WHERE id = ?",
                (utc_now(), feed_id),
            )

    def save_snapshot(self, feed_id: int, body: bytes, body_hash: str,
                      status: Optional[int]) -> bool:
        with self.conn:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO feed_snapshots (feed_id, fetched_at, http_status, "
                "body_hash, body) VALUES (?, ?, ?, ?, ?)",
                (feed_id, utc_now(), status, body_hash, body),
            )
        return cursor.rowcount > 0

    def record_validation(self, feed_id: int, verdict: str, score: float,
                          signals: Dict, reason: Optional[str]) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO feed_validations (feed_id, verdict, score, signals, reason, "
                "checked_at) VALUES (?, ?, ?, ?, ?, ?)",
                (feed_id, verdict, score, json.dumps(signals, default=str), reason, utc_now()),
            )
            self.conn.execute(
                "UPDATE feeds SET quality_score = ?, quality_verdict = ? WHERE id = ?",
                (score, verdict, feed_id),
            )

    def validations(self, feed_id: int, limit: int = 10) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM feed_validations WHERE feed_id = ? ORDER BY checked_at DESC LIMIT ?",
            (feed_id, limit),
        ).fetchall()

    def list_admin(self, status: Optional[str] = None, query: Optional[str] = None,
                   failing: bool = False, limit: int = 50, offset: int = 0):
        sql = ["SELECT f.*, c.title AS podcast_title FROM feeds f "
               "LEFT JOIN podcast_current c ON c.podcast_id = f.podcast_id WHERE 1 = 1"]
        params: List = []
        if status:
            sql.append("AND f.status = ?")
            params.append(status)
        if failing:
            sql.append("AND f.consecutive_fails > 0")
        if query:
            sql.append("AND (f.url LIKE ? OR c.title LIKE ?)")
            params.extend(["%%%s%%" % query] * 2)
        sql.append("ORDER BY f.consecutive_fails DESC, f.last_fetched_at DESC LIMIT ? OFFSET ?")
        params.extend([limit, offset])
        return self.conn.execute(" ".join(sql), params).fetchall()

    def health_summary(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM feeds GROUP BY status"
        ).fetchall()
        summary = {row["status"]: int(row["n"]) for row in rows}
        summary["failing"] = int(self.conn.execute(
            "SELECT COUNT(*) FROM feeds WHERE consecutive_fails > 0"
        ).fetchone()[0])
        summary["due"] = int(self.conn.execute(
            "SELECT COUNT(*) FROM feeds WHERE next_crawl_at IS NULL OR next_crawl_at <= ?",
            (utc_now(),),
        ).fetchone()[0])
        return summary


class DiscoveryRepo:
    """The queue of candidate URLs waiting to be assessed (spec §9)."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def enqueue(self, url: str, source: str, referrer: Optional[str] = None) -> bool:
        url = url.strip()
        if not url.startswith("http"):
            return False
        # Already a known feed? Nothing to discover.
        if self.conn.execute("SELECT 1 FROM feeds WHERE url = ?", (url,)).fetchone():
            return False
        with self.conn:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO discovery_queue (url, source, referrer, queued_at) "
                "VALUES (?, ?, ?, ?)",
                (url, source, referrer, utc_now()),
            )
        return cursor.rowcount > 0

    def enqueue_many(self, urls: Sequence[str], source: str,
                     referrer: Optional[str] = None) -> int:
        return sum(1 for url in urls if self.enqueue(url, source, referrer))

    def claim(self, limit: int = 50) -> List[sqlite3.Row]:
        rows = self.conn.execute(
            "SELECT * FROM discovery_queue WHERE status = 'queued' "
            "ORDER BY queued_at LIMIT ?",
            (limit,),
        ).fetchall()
        if rows:
            ids = [int(row["id"]) for row in rows]
            with self.conn:
                self.conn.execute(
                    "UPDATE discovery_queue SET status = 'processing' WHERE id IN (%s)"
                    % ",".join("?" * len(ids)),
                    ids,
                )
        return rows

    def resolve(self, entry_id: int, status: str, error: Optional[str] = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE discovery_queue SET status = ?, last_error = ?, processed_at = ?, "
                "attempts = attempts + 1 WHERE id = ?",
                (status, (error or None), utc_now(), entry_id),
            )

    def summary(self) -> Dict[str, int]:
        return {
            row["status"]: int(row["n"])
            for row in self.conn.execute(
                "SELECT status, COUNT(*) AS n FROM discovery_queue GROUP BY status"
            )
        }


class JobRepo:
    """Crawler job records, for the operations dashboard (spec §31)."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def start(self, stage: str, feed_id: Optional[int] = None) -> int:
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO crawl_jobs (stage, feed_id, status, started_at) "
                "VALUES (?, ?, 'running', ?)",
                (stage, feed_id, utc_now()),
            )
        return int(cursor.lastrowid)

    def finish(self, job_id: int, status: str, items: int = 0,
               error: Optional[str] = None, duration_ms: Optional[int] = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE crawl_jobs SET status = ?, finished_at = ?, items = ?, error = ?, "
                "duration_ms = ? WHERE id = ?",
                (status, utc_now(), items, (error or None)[:500] if error else None,
                 duration_ms, job_id),
            )

    def recent(self, limit: int = 50, status: Optional[str] = None) -> List[sqlite3.Row]:
        sql = ["SELECT j.*, f.url AS feed_url FROM crawl_jobs j "
               "LEFT JOIN feeds f ON f.id = j.feed_id WHERE 1 = 1"]
        params: List = []
        if status:
            sql.append("AND j.status = ?")
            params.append(status)
        sql.append("ORDER BY j.started_at DESC LIMIT ?")
        params.append(limit)
        return self.conn.execute(" ".join(sql), params).fetchall()

    def summary(self, hours: int = 24) -> Dict[str, int]:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        return {
            row["status"]: int(row["n"])
            for row in self.conn.execute(
                "SELECT status, COUNT(*) AS n FROM crawl_jobs WHERE started_at >= ? "
                "GROUP BY status",
                (cutoff,),
            )
        }


class ModerationRepo:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ---------------------------------------------------------- user reports --

    def add_report(self, reason: str, detail: Optional[str] = None,
                   reporter_id: Optional[int] = None, podcast_id: Optional[int] = None,
                   episode_id: Optional[int] = None, review_id: Optional[int] = None) -> int:
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO reports (reporter_id, podcast_id, episode_id, review_id, "
                "reason, detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (reporter_id, podcast_id, episode_id, review_id, reason,
                 (detail or "")[:2000], utc_now()),
            )
        return int(cursor.lastrowid)

    def reports(self, status: str = "open", limit: int = 50) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT r.*, c.title AS podcast_title, e.title AS episode_title,
                   u.email AS reporter_email, p.slug AS podcast_slug
            FROM reports r
            LEFT JOIN podcasts p ON p.id = r.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = r.podcast_id
            LEFT JOIN episodes e ON e.id = r.episode_id
            LEFT JOIN users u ON u.id = r.reporter_id
            WHERE r.status = ? ORDER BY r.created_at DESC LIMIT ?
            """,
            (status, limit),
        ).fetchall()

    def resolve_report(self, report_id: int, actor_id: int, resolution: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE reports SET status = 'resolved', resolved_by = ?, resolved_at = ?, "
                "resolution = ? WHERE id = ?",
                (actor_id, utc_now(), resolution, report_id),
            )

    def open_counts(self) -> Dict[str, int]:
        return {
            "reports": int(self.conn.execute(
                "SELECT COUNT(*) FROM reports WHERE status = 'open'").fetchone()[0]),
            "claims": int(self.conn.execute(
                "SELECT COUNT(*) FROM creator_claims WHERE status = 'pending'").fetchone()[0]),
            "submissions": int(self.conn.execute(
                "SELECT COUNT(*) FROM metadata_submissions WHERE status = 'pending'"
            ).fetchone()[0]),
            "duplicates": int(self.conn.execute(
                "SELECT COUNT(*) FROM duplicate_candidates WHERE state = 'open'"
            ).fetchone()[0]),
            "feeds_review": int(self.conn.execute(
                "SELECT COUNT(*) FROM feeds WHERE status = 'review'").fetchone()[0]),
            "campaigns": int(self.conn.execute(
                "SELECT COUNT(*) FROM sponsored_campaigns WHERE status = 'pending'"
            ).fetchone()[0]),
        }

    # -------------------------------------------------------------- reviews --

    def flagged_reviews(self, limit: int = 50) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT r.*, u.email, u.display_name, c.title AS podcast_title
            FROM reviews r
            JOIN users u ON u.id = r.user_id
            LEFT JOIN podcast_current c ON c.podcast_id = r.podcast_id
            WHERE r.status != 'published' OR r.id IN (
                SELECT review_id FROM reports WHERE review_id IS NOT NULL AND status = 'open'
            )
            ORDER BY r.created_at DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()

    def set_review_status(self, review_id: int, status: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE reviews SET status = ? WHERE id = ?", (status, review_id)
            )

    # ---------------------------------------------------------- duplicates --

    def add_duplicate_candidate(self, podcast_id: int, other_id: int,
                                confidence: float, signals: Dict) -> None:
        low, high = sorted((int(podcast_id), int(other_id)))
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO duplicate_candidates (podcast_id, other_id, "
                "confidence, signals, created_at) VALUES (?, ?, ?, ?, ?)",
                (low, high, confidence, json.dumps(signals, default=str), utc_now()),
            )

    def duplicate_candidates(self, state: str = "open", limit: int = 50):
        return self.conn.execute(
            """
            SELECT d.*, a.title AS left_title, b.title AS right_title,
                   pa.slug AS left_slug, pb.slug AS right_slug
            FROM duplicate_candidates d
            JOIN podcasts pa ON pa.id = d.podcast_id
            JOIN podcasts pb ON pb.id = d.other_id
            LEFT JOIN podcast_current a ON a.podcast_id = d.podcast_id
            LEFT JOIN podcast_current b ON b.podcast_id = d.other_id
            WHERE d.state = ? ORDER BY d.confidence DESC LIMIT ?
            """,
            (state, limit),
        ).fetchall()

    def resolve_duplicate(self, candidate_id: int, state: str, actor_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE duplicate_candidates SET state = ?, resolved_by = ?, resolved_at = ? "
                "WHERE id = ?",
                (state, actor_id, utc_now(), candidate_id),
            )


class ClaimRepo:
    """Creator ownership claims (spec §27).

    The verification *method* is deliberately open. `method` and `evidence` are
    free-form and `verification_token` is available for whichever mechanism
    gets built first -- an email to the RSS owner address, a DNS TXT record, a
    tag added to the feed. The workflow around them does not change.
    """

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def create(self, podcast_id: int, user_id: int, method: Optional[str] = None,
               evidence: Optional[str] = None) -> int:
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO creator_claims (podcast_id, user_id, method, evidence, "
                "verification_token, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (podcast_id, user_id, method, (evidence or "")[:2000],
                 secrets.token_urlsafe(16), utc_now()),
            )
        row = self.conn.execute(
            "SELECT id FROM creator_claims WHERE podcast_id = ? AND user_id = ?",
            (podcast_id, user_id),
        ).fetchone()
        return int(row["id"])

    def get(self, claim_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT cc.*, c.title AS podcast_title, p.slug AS podcast_slug,
                   u.email, u.display_name
            FROM creator_claims cc
            JOIN podcasts p ON p.id = cc.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = cc.podcast_id
            JOIN users u ON u.id = cc.user_id
            WHERE cc.id = ?
            """,
            (claim_id,),
        ).fetchone()

    def for_user(self, user_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT cc.*, c.title AS podcast_title, p.slug AS podcast_slug
            FROM creator_claims cc
            JOIN podcasts p ON p.id = cc.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = cc.podcast_id
            WHERE cc.user_id = ? ORDER BY cc.created_at DESC
            """,
            (user_id,),
        ).fetchall()

    def pending(self, limit: int = 50) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT cc.*, c.title AS podcast_title, p.slug AS podcast_slug,
                   u.email, u.display_name
            FROM creator_claims cc
            JOIN podcasts p ON p.id = cc.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = cc.podcast_id
            JOIN users u ON u.id = cc.user_id
            WHERE cc.status = 'pending' ORDER BY cc.created_at LIMIT ?
            """,
            (limit,),
        ).fetchall()

    def decide(self, claim_id: int, approve: bool, reviewer_id: int,
               note: Optional[str] = None) -> None:
        claim = self.conn.execute(
            "SELECT podcast_id, user_id FROM creator_claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if not claim:
            raise ValueError("no such claim")
        now = utc_now()
        with self.conn:
            self.conn.execute(
                "UPDATE creator_claims SET status = ?, reviewed_by = ?, reviewed_at = ?, "
                "review_note = ? WHERE id = ?",
                ("verified" if approve else "rejected", reviewer_id, now, note, claim_id),
            )
            if approve:
                self.conn.execute(
                    "INSERT OR IGNORE INTO podcast_owners (podcast_id, user_id, granted_at, "
                    "claim_id) VALUES (?, ?, ?, ?)",
                    (int(claim["podcast_id"]), int(claim["user_id"]), now, claim_id),
                )

    def owns(self, user_id: int, podcast_id: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM podcast_owners WHERE user_id = ? AND podcast_id = ?",
            (user_id, podcast_id),
        ).fetchone() is not None

    def owned_podcasts(self, user_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT p.id, p.slug, c.title, c.artwork_url, c.episode_count
            FROM podcast_owners o
            JOIN podcasts p ON p.id = o.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = p.id
            WHERE o.user_id = ?
            """,
            (user_id,),
        ).fetchall()

    # Creator edits to canonical fields queue for review (spec §28).
    def submit_metadata(self, podcast_id: int, user_id: int, field: str,
                        value: str, requires_review: bool = True) -> int:
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO metadata_submissions (podcast_id, user_id, field, value, "
                "requires_review, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (podcast_id, user_id, field, value, 1 if requires_review else 0,
                 "pending" if requires_review else "applied", utc_now()),
            )
        return int(cursor.lastrowid)

    def pending_submissions(self, limit: int = 50) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT s.*, c.title AS podcast_title, p.slug AS podcast_slug, u.email
            FROM metadata_submissions s
            JOIN podcasts p ON p.id = s.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = s.podcast_id
            JOIN users u ON u.id = s.user_id
            WHERE s.status = 'pending' ORDER BY s.created_at LIMIT ?
            """,
            (limit,),
        ).fetchall()

    def decide_submission(self, submission_id: int, approve: bool, reviewer_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE metadata_submissions SET status = ?, reviewed_by = ?, reviewed_at = ? "
                "WHERE id = ?",
                ("approved" if approve else "rejected", reviewer_id, utc_now(), submission_id),
            )


class SponsorRepo:
    """Sponsored placement (spec §29).

    Nothing here is ever read by the organic ranker. Sponsored results are
    fetched separately and merged into the response as labelled slots, which is
    what makes "never allowed to secretly manipulate organic relevance" a
    structural property rather than a promise.
    """

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def create(self, podcast_id: int, name: str, placement: str = "search",
               advertiser_id: Optional[int] = None, target_query: Optional[str] = None,
               target_category_id: Optional[int] = None, starts_at: Optional[str] = None,
               ends_at: Optional[str] = None, daily_cap: Optional[int] = None) -> int:
        with self.conn:
            cursor = self.conn.execute(
                """
                INSERT INTO sponsored_campaigns (podcast_id, advertiser_id, name, placement,
                    target_category_id, target_query, starts_at, ends_at, daily_cap, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (podcast_id, advertiser_id, name, placement, target_category_id,
                 (target_query or None), starts_at, ends_at, daily_cap, utc_now()),
            )
        return int(cursor.lastrowid)

    def active_for(self, placement: str, query: Optional[str] = None,
                   category_id: Optional[int] = None, limit: int = 1) -> List[sqlite3.Row]:
        now = utc_now()
        sql = [
            """
            SELECT sc.*, p.slug, p.public_id, c.title, c.artwork_url, c.author,
                   c.description, c.episode_count
            FROM sponsored_campaigns sc
            JOIN podcasts p ON p.id = sc.podcast_id
            LEFT JOIN podcast_current c ON c.podcast_id = sc.podcast_id
            WHERE sc.status = 'active' AND sc.placement = ?
              AND (sc.starts_at IS NULL OR sc.starts_at <= ?)
              AND (sc.ends_at IS NULL OR sc.ends_at >= ?)
              AND p.status = 'active' AND p.merged_into IS NULL
            """
        ]
        params: List = [placement, now, now]
        if query:
            sql.append("AND (sc.target_query IS NULL OR LOWER(?) LIKE "
                       "'%' || LOWER(sc.target_query) || '%')")
            params.append(query)
        else:
            sql.append("AND sc.target_query IS NULL")
        if category_id:
            sql.append("AND (sc.target_category_id IS NULL OR sc.target_category_id = ?)")
            params.append(category_id)
        sql.append("ORDER BY sc.created_at DESC LIMIT ?")
        params.append(limit)
        return self.conn.execute(" ".join(sql), params).fetchall()

    def record_impression(self, campaign_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE sponsored_campaigns SET impressions = impressions + 1 WHERE id = ?",
                (campaign_id,),
            )

    def record_click(self, campaign_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE sponsored_campaigns SET clicks = clicks + 1 WHERE id = ?",
                (campaign_id,),
            )

    def list_all(self, status: Optional[str] = None, limit: int = 100):
        sql = ["SELECT sc.*, c.title AS podcast_title, p.slug AS podcast_slug "
               "FROM sponsored_campaigns sc "
               "JOIN podcasts p ON p.id = sc.podcast_id "
               "LEFT JOIN podcast_current c ON c.podcast_id = sc.podcast_id WHERE 1 = 1"]
        params: List = []
        if status:
            sql.append("AND sc.status = ?")
            params.append(status)
        sql.append("ORDER BY sc.created_at DESC LIMIT ?")
        params.append(limit)
        return self.conn.execute(" ".join(sql), params).fetchall()

    def set_status(self, campaign_id: int, status: str,
                   approver_id: Optional[int] = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE sponsored_campaigns SET status = ?, approved_by = ?, approved_at = ? "
                "WHERE id = ?",
                (status, approver_id, utc_now() if approver_id else None, campaign_id),
            )


class AuditRepo:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def log(self, actor_id: Optional[int], action: str, entity_type: str,
            entity_id: Optional[object] = None, detail: Optional[object] = None) -> None:
        if detail is not None and not isinstance(detail, str):
            detail = json.dumps(detail, default=str)
        with self.conn:
            self.conn.execute(
                "INSERT INTO audit_log (actor_id, action, entity_type, entity_id, detail, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (actor_id, action, entity_type,
                 str(entity_id) if entity_id is not None else None, detail, utc_now()),
            )

    def recent(self, limit: int = 100, entity_type: Optional[str] = None):
        sql = ["SELECT a.*, u.email AS actor_email FROM audit_log a "
               "LEFT JOIN users u ON u.id = a.actor_id WHERE 1 = 1"]
        params: List = []
        if entity_type:
            sql.append("AND a.entity_type = ?")
            params.append(entity_type)
        sql.append("ORDER BY a.created_at DESC, a.id DESC LIMIT ?")
        params.append(limit)
        return self.conn.execute(" ".join(sql), params).fetchall()


class CategoryRepo:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def all(self, interests_only: bool = False) -> List[sqlite3.Row]:
        sql = "SELECT * FROM categories"
        if interests_only:
            sql += " WHERE is_interest = 1"
        sql += " ORDER BY sort_order, name"
        return self.conn.execute(sql).fetchall()

    def by_slug(self, slug: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM categories WHERE slug = ?", (slug,)
        ).fetchone()

    def with_counts(self) -> List[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT c.*, COUNT(pc.podcast_id) AS podcast_count
            FROM categories c
            LEFT JOIN podcast_categories pc ON pc.category_id = c.id
            GROUP BY c.id ORDER BY c.sort_order, c.name
            """
        ).fetchall()

    def create(self, name: str, slug: str, is_interest: bool = True) -> int:
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO categories (slug, name, is_interest, sort_order) "
                "VALUES (?, ?, ?, (SELECT COALESCE(MAX(sort_order), 0) + 1 FROM categories))",
                (slug, name, 1 if is_interest else 0),
            )
        return int(cursor.lastrowid)

    def update(self, category_id: int, name: str, is_interest: bool) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE categories SET name = ?, is_interest = ? WHERE id = ?",
                (name, 1 if is_interest else 0, category_id),
            )

    def delete(self, category_id: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
