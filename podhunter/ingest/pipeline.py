"""The crawler (spec §9, §10).

    Discovery -> Fetch -> Validate -> Quality Score -> Deduplicate
             -> Ingest -> Update -> Index -> Analytics

Each stage is a method with a clean input and output, and each one records a
`crawl_jobs` row. It runs in a single process today because that is what the
current volume needs; the boundaries are drawn so a stage can be lifted onto a
queue later without touching the ones around it.

What keeps this cheap at scale: conditional GET means an unchanged feed
transfers nothing, a body-hash check means an unchanged body is not reparsed,
and failing feeds back off exponentially instead of being retried daily
forever.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence
from urllib.parse import urljoin, urlparse

from ..config import CONFIG
from ..db import utc_now
from ..models import ParsedFeed, QualityResult
from ..repo.admin import AuditRepo, DiscoveryRepo, FeedRepo, JobRepo, ModerationRepo
from ..repo.episodes import EpisodeRepo
from ..repo.podcasts import PodcastRepo
from ..search.sqlite_fts import SqliteSearchBackend
from . import dedupe, quality
from .http import HttpClient, HttpError
from .platforms import classify_platform, search_links
from .rss import FeedParseError, parse_feed

# <link rel="alternate" type="application/rss+xml" href="...">
_FEED_LINK_RE = re.compile(
    rb"""<link[^>]+type=["']application/(?:rss|atom)\+xml["'][^>]*>""", re.IGNORECASE
)
_HREF_RE = re.compile(rb"""href=["']([^"']+)["']""", re.IGNORECASE)


@dataclass
class CrawlResult:
    feed_id: int
    url: str
    outcome: str  # ingested | unchanged | rejected | review | error | not_modified
    podcast_id: Optional[int] = None
    detail: Optional[str] = None
    episodes: Dict[str, int] = field(default_factory=dict)
    quality: Optional[QualityResult] = None


@dataclass
class CrawlSummary:
    results: List[CrawlResult] = field(default_factory=list)
    discovered: int = 0
    duplicates_found: int = 0

    def counts(self) -> Dict[str, int]:
        tally: Dict[str, int] = {}
        for result in self.results:
            tally[result.outcome] = tally.get(result.outcome, 0) + 1
        return tally

    def summary(self) -> str:
        tally = self.counts()
        parts = ["%d feed(s)" % len(self.results)]
        parts += ["%s: %d" % (name, count) for name, count in sorted(tally.items())]
        if self.discovered:
            parts.append("discovered: %d" % self.discovered)
        if self.duplicates_found:
            parts.append("duplicate candidates: %d" % self.duplicates_found)
        return ", ".join(parts)


class Crawler:
    def __init__(self, conn: sqlite3.Connection, transport=None, config=CONFIG,
                 progress: Optional[Callable[[str], None]] = None):
        self.conn = conn
        self.config = config
        self.transport = transport or HttpClient(
            user_agent=config.user_agent, timeout=config.request_timeout,
            max_bytes=config.max_feed_bytes,
        )
        self.say = progress or (lambda message: None)
        self.feeds = FeedRepo(conn)
        self.discovery = DiscoveryRepo(conn)
        self.jobs = JobRepo(conn)
        self.podcasts = PodcastRepo(conn)
        self.episodes = EpisodeRepo(conn)
        self.moderation = ModerationRepo(conn)
        self.audit = AuditRepo(conn)
        self.search = SqliteSearchBackend(conn, config)

    # ---------------------------------------------------------- 1. discovery --

    def discover(self, limit: int = 50) -> int:
        """Assess queued candidate URLs and promote the real feeds.

        A candidate may be a feed itself or a website that advertises one, so
        each entry is fetched once and sniffed before being promoted.
        """
        job_id = self.jobs.start("discovery")
        promoted = 0
        started = time.perf_counter()
        try:
            for entry in self.discovery.claim(limit):
                url = entry["url"]
                try:
                    response = self.transport.get(url, accept="application/rss+xml, text/html")
                except HttpError as exc:
                    self.discovery.resolve(int(entry["id"]), "failed", str(exc))
                    continue

                body = response.body
                if _looks_like_feed(body, response.content_type):
                    self.feeds.add(url, source=entry["source"])
                    self.discovery.resolve(int(entry["id"]), "promoted")
                    promoted += 1
                    continue

                found = extract_feed_links(body, response.url)
                if found:
                    for feed_url in found:
                        self.feeds.add(feed_url, source="html:%s" % entry["source"])
                        promoted += 1
                    self.discovery.resolve(int(entry["id"]), "promoted")
                else:
                    self.discovery.resolve(int(entry["id"]), "rejected", "no feed found")
            self.jobs.finish(job_id, "ok", promoted,
                             duration_ms=int((time.perf_counter() - started) * 1000))
        except Exception as exc:
            self.jobs.finish(job_id, "error", promoted, str(exc))
            raise
        return promoted

    def seed(self, urls: Sequence[str], source: str = "manual") -> int:
        """Add candidate URLs to the discovery queue."""
        return self.discovery.enqueue_many(urls, source)

    # ------------------------------------------------- 2-9. the feed pipeline --

    def crawl_due(self, limit: int = 100, workers: Optional[int] = None) -> CrawlSummary:
        """Crawl every feed whose schedule has come due."""
        feeds = self.feeds.due(limit)
        return self.crawl_feeds([int(row["id"]) for row in feeds], workers)

    def crawl_feeds(self, feed_ids: Sequence[int],
                    workers: Optional[int] = None) -> CrawlSummary:
        summary = CrawlSummary()
        if not feed_ids:
            return summary
        workers = workers or self.config.crawl_workers

        # Fetch in parallel (network bound), then process serially so every
        # database write stays on one thread. No locking ceremony needed.
        rows = [self.feeds.get(feed_id) for feed_id in feed_ids]
        rows = [row for row in rows if row is not None]

        if workers > 1 and len(rows) > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fetched = list(pool.map(self._fetch, rows))
        else:
            fetched = [self._fetch(row) for row in rows]

        for row, payload in zip(rows, fetched):
            summary.results.append(self._process(row, payload))

        summary.duplicates_found = self.detect_duplicates()
        return summary

    def _fetch(self, feed_row: sqlite3.Row):
        """Stage 2. Returns (response, error). Runs on a worker thread."""
        try:
            response = self.transport.get(
                feed_row["url"],
                etag=feed_row["etag"],
                last_modified=feed_row["last_modified"],
                accept="application/rss+xml, application/xml;q=0.9, */*;q=0.8",
            )
            return response, None
        except HttpError as exc:
            return None, exc

    def _process(self, feed_row: sqlite3.Row, payload) -> CrawlResult:
        feed_id = int(feed_row["id"])
        url = feed_row["url"]
        response, error = payload
        job_id = self.jobs.start("fetch", feed_id)
        started = time.perf_counter()

        if error is not None:
            self.feeds.record_failure(feed_id, str(error), getattr(error, "status", None),
                                      self.config.crawl_interval_s)
            self.jobs.finish(job_id, "error", 0, str(error))
            self._mark_podcast_if_dead(feed_row)
            return CrawlResult(feed_id, url, "error", detail=str(error))

        if response.not_modified:
            self.feeds.record_success(feed_id, 304, feed_row["etag"],
                                      feed_row["last_modified"], None,
                                      self.config.crawl_interval_s)
            self.jobs.finish(job_id, "ok", 0,
                             duration_ms=int((time.perf_counter() - started) * 1000))
            return CrawlResult(feed_id, url, "not_modified")

        body_hash = hashlib.sha256(response.body).hexdigest()
        self.feeds.save_snapshot(feed_id, response.body, body_hash, response.status)

        if body_hash == feed_row["body_hash"]:
            # Bytes identical to last time: skip parsing entirely.
            self.feeds.record_success(feed_id, response.status, response.etag,
                                      response.last_modified, body_hash,
                                      self.config.crawl_interval_s)
            self.jobs.finish(job_id, "ok", 0,
                             duration_ms=int((time.perf_counter() - started) * 1000))
            return CrawlResult(feed_id, url, "unchanged")

        # Stage 3: validate.
        try:
            parsed = parse_feed(response.body)
        except FeedParseError as exc:
            verdict = quality.assess(None, self.config.quality, parse_error=str(exc))
            self.feeds.record_validation(feed_id, verdict.verdict, verdict.score,
                                         verdict.signals, verdict.reason)
            self.feeds.record_failure(feed_id, "parse error: %s" % exc, response.status,
                                      self.config.crawl_interval_s)
            self.feeds.set_status(feed_id, "invalid")
            self.jobs.finish(job_id, "error", 0, str(exc))
            return CrawlResult(feed_id, url, "rejected", detail=str(exc), quality=verdict)

        # Stage 4: quality score.
        verdict = quality.assess(parsed, self.config.quality)
        self.feeds.record_validation(feed_id, verdict.verdict, verdict.score,
                                     verdict.signals, verdict.reason)

        if verdict.verdict == "reject":
            self.feeds.set_status(feed_id, "rejected")
            self.feeds.record_success(feed_id, response.status, response.etag,
                                      response.last_modified, body_hash,
                                      self.config.crawl_interval_s * 7)
            self.jobs.finish(job_id, "ok", 0, "rejected: %s" % verdict.reason)
            return CrawlResult(feed_id, url, "rejected", detail=verdict.reason,
                               quality=verdict)

        # Stages 5-8: dedupe, ingest, update, index.
        podcast_id = self._resolve_podcast(feed_row, parsed, verdict)
        episode_stats = self._ingest(podcast_id, parsed, verdict, feed_id)

        # A 'review' verdict still ingests, it just is not published yet.
        status = "active" if verdict.verdict == "publish" else "review"
        current = self.conn.execute(
            "SELECT status FROM podcasts WHERE id = ?", (podcast_id,)
        ).fetchone()
        if current and current["status"] in ("pending", "review"):
            self.podcasts.set_status(podcast_id, status)
        self.feeds.set_status(feed_id, "active" if verdict.verdict == "publish" else "review")

        self.feeds.record_success(feed_id, response.status, response.etag,
                                  response.last_modified, body_hash,
                                  self.config.crawl_interval_s)
        self.jobs.finish(job_id, "ok", episode_stats.get("inserted", 0),
                         duration_ms=int((time.perf_counter() - started) * 1000))

        return CrawlResult(
            feed_id, url, "ingested" if verdict.verdict == "publish" else "review",
            podcast_id=podcast_id, episodes=episode_stats, quality=verdict,
        )

    # ------------------------------------------------------- 5. deduplicate --

    def _resolve_podcast(self, feed_row: sqlite3.Row, parsed: ParsedFeed,
                         verdict: QualityResult) -> int:
        """Attach this feed to an existing podcast, or create one."""
        if feed_row["podcast_id"]:
            return int(feed_row["podcast_id"])

        channel = parsed.channel
        record = {
            "title": channel.title,
            "author": channel.author,
            "website_url": channel.website_url,
            "artwork_url": channel.artwork_url,
            "owner_email": channel.owner_email,
            "new_feed_url": channel.new_feed_url,
            "feed_url": feed_row["url"],
            "episode_guids": [e.guid for e in parsed.episodes[:25]],
        }

        best_id, best_confidence, best_signals = self._find_duplicate(record)
        if best_id and dedupe.verdict(best_confidence) == "merge":
            self.feeds.attach(int(feed_row["id"]), best_id, role="alternate")
            self.audit.log(None, "feed.auto_attached", "feed", feed_row["id"],
                           {"podcast_id": best_id, "confidence": best_confidence})
            return best_id

        podcast_id = self.podcasts.create(channel.title or "Untitled podcast")
        self.feeds.attach(int(feed_row["id"]), podcast_id, role="primary")

        if best_id and dedupe.verdict(best_confidence) == "review":
            self.moderation.add_duplicate_candidate(
                podcast_id, best_id, best_confidence, best_signals
            )
        return podcast_id

    def _find_duplicate(self, record: dict):
        """Blocked candidate search: only compare records sharing a cheap key."""
        keys = dedupe.blocking_keys(record)
        if not keys:
            return None, 0.0, {}

        title = dedupe.normalize_title(record.get("title"))
        candidates = self.conn.execute(
            """
            SELECT p.id, c.title, c.author, c.website_url, c.artwork_url, c.owner_email,
                   (SELECT url FROM feeds f WHERE f.podcast_id = p.id LIMIT 1) AS feed_url
            FROM podcasts p JOIN podcast_current c ON c.podcast_id = p.id
            WHERE p.merged_into IS NULL
              AND (LOWER(c.title) LIKE ? OR c.owner_email = ? OR c.website_url = ?)
            LIMIT 40
            """,
            ("%%%s%%" % (title.split(" ")[0] if title else "\x00"),
             (record.get("owner_email") or "\x00"),
             (record.get("website_url") or "\x00")),
        ).fetchall()

        best_id, best_confidence, best_signals = None, 0.0, {}
        for row in candidates:
            other = dict(row)
            other["episode_guids"] = self.episodes.latest_guids(int(row["id"]))
            confidence, signals = dedupe.compare(record, other)
            if confidence > best_confidence:
                best_id, best_confidence, best_signals = int(row["id"]), confidence, signals
        return best_id, best_confidence, best_signals

    def detect_duplicates(self, limit: int = 200) -> int:
        """Sweep recently touched podcasts for duplicate pairs."""
        rows = self.conn.execute(
            """
            SELECT p.id, c.title, c.author, c.website_url, c.artwork_url, c.owner_email
            FROM podcasts p JOIN podcast_current c ON c.podcast_id = p.id
            WHERE p.merged_into IS NULL AND c.title IS NOT NULL
            ORDER BY p.updated_at DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()

        by_key: Dict[str, List[dict]] = {}
        for row in rows:
            record = dict(row)
            for key in dedupe.blocking_keys(record):
                by_key.setdefault(key, []).append(record)

        found = 0
        compared = set()
        for bucket in by_key.values():
            if len(bucket) < 2:
                continue
            for i, left in enumerate(bucket):
                for right in bucket[i + 1:]:
                    pair = tuple(sorted((int(left["id"]), int(right["id"]))))
                    if pair in compared:
                        continue
                    compared.add(pair)
                    confidence, signals = dedupe.compare(left, right)
                    if dedupe.verdict(confidence) != "distinct":
                        self.moderation.add_duplicate_candidate(
                            pair[0], pair[1], confidence, signals
                        )
                        found += 1
        return found

    # -------------------------------------------------- 6-8. ingest & index --

    def _ingest(self, podcast_id: int, parsed: ParsedFeed, verdict: QualityResult,
                feed_id: int) -> Dict[str, int]:
        channel = parsed.channel
        language, _ = quality.detect_language(channel)

        self.podcasts.upsert_current(podcast_id, {
            "title": channel.title,
            "description": channel.description,
            "artwork_url": channel.artwork_url,
            "author": channel.author,
            "network": channel.network,
            "website_url": channel.website_url,
            "language": channel.language or (language if language != "und" else None),
            "explicit": 1 if channel.explicit else 0,
            "copyright": channel.copyright,
            "owner_name": channel.owner_name,
            "owner_email": channel.owner_email,
            "quality_score": verdict.score,
        }, source="rss", feed_id=feed_id)

        if channel.categories:
            self.podcasts.set_categories(podcast_id, channel.categories)

        links = list(channel.platform_links)
        if channel.website_url:
            links.append({"platform": "website", "url": channel.website_url, "source": "rss"})
        feed_row = self.feeds.get(feed_id)
        if feed_row:
            links.append({"platform": "rss", "url": feed_row["url"], "source": "rss"})
        # Honest fallback: search URLs, labelled as such (spec §15).
        if channel.title:
            known = {classify_platform(link["url"]) for link in links}
            links.extend(
                link for link in search_links(channel.title)
                if link["platform"] not in known
            )
        self.podcasts.replace_platform_links(podcast_id, links)
        if channel.social_links:
            self.podcasts.replace_social_links(podcast_id, channel.social_links)

        # Only the primary feed may retire episodes; see EpisodeRepo.sync_from_feed.
        is_primary = not feed_row or feed_row["role"] == "primary"
        stats = self.episodes.sync_from_feed(
            podcast_id, parsed.episodes, feed_id=feed_id, prune=is_primary
        )

        # A show that has not published in a year is inactive, not gone (spec §13).
        self._refresh_activity_status(podcast_id)

        # Stage 8: index.
        self.search.index_podcast(podcast_id)
        self.search.index_podcast_episodes(podcast_id)
        return stats

    def _refresh_activity_status(self, podcast_id: int) -> None:
        row = self.conn.execute(
            "SELECT p.status, c.last_published FROM podcasts p "
            "LEFT JOIN podcast_current c ON c.podcast_id = p.id WHERE p.id = ?",
            (podcast_id,),
        ).fetchone()
        if not row or row["status"] in ("rejected", "merged", "review", "pending"):
            return
        last = row["last_published"]
        if not last:
            return
        from datetime import datetime, timedelta, timezone

        try:
            published = datetime.strptime(last[:19], "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=timezone.utc
            )
        except (ValueError, TypeError):
            return
        stale = published < datetime.now(timezone.utc) - timedelta(days=365)
        target = "inactive" if stale else "active"
        if row["status"] != target:
            self.podcasts.set_status(podcast_id, target)

    def _mark_podcast_if_dead(self, feed_row: sqlite3.Row) -> None:
        """After repeated failures, reflect it on the podcast (never delete).

        Reads the counter back from the database rather than trusting the row
        we loaded before the fetch, which is already stale by this point.
        """
        podcast_id = feed_row["podcast_id"]
        if not podcast_id:
            return
        current = self.feeds.get(int(feed_row["id"]))
        if current and int(current["consecutive_fails"] or 0) >= 3:
            self.podcasts.set_status(int(podcast_id), "feed_unavailable")

    # ------------------------------------------------------- 9. analytics --

    def recompute_analytics(self) -> int:
        from ..repo.events import EventRepo

        job_id = self.jobs.start("analytics")
        try:
            count = EventRepo(self.conn, self.config).recompute_metrics()
            self.jobs.finish(job_id, "ok", count)
            return count
        except Exception as exc:
            self.jobs.finish(job_id, "error", 0, str(exc))
            raise

    def run_once(self, limit: int = 100, discover_limit: int = 50) -> CrawlSummary:
        """One full pass: discovery, crawl, analytics."""
        summary = CrawlSummary()
        summary.discovered = self.discover(discover_limit)
        crawled = self.crawl_due(limit)
        summary.results = crawled.results
        summary.duplicates_found = crawled.duplicates_found
        self.recompute_analytics()
        return summary


def _looks_like_feed(body: bytes, content_type: Optional[str]) -> bool:
    if content_type and any(
        marker in content_type.lower()
        for marker in ("rss+xml", "atom+xml", "application/xml", "text/xml")
    ):
        return True
    head = body[:2000].lstrip().lower()
    return b"<rss" in head or b"<feed" in head or b"<channel" in head


def extract_feed_links(body: bytes, base_url: str) -> List[str]:
    """Find feed URLs advertised by an HTML page."""
    found: List[str] = []
    for tag in _FEED_LINK_RE.findall(body[:200_000]):
        href = _HREF_RE.search(tag)
        if not href:
            continue
        url = urljoin(base_url, href.group(1).decode("utf-8", errors="replace"))
        if urlparse(url).scheme in ("http", "https") and url not in found:
            found.append(url)
    return found
