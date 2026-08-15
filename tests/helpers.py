"""Shared test scaffolding: an in-memory Pod Hunter with a fake network."""

from __future__ import annotations

import hashlib
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from podhunter.db import connect  # noqa: E402
from podhunter.ingest.http import HttpError, HttpResponse  # noqa: E402


def rfc2822(when: datetime) -> str:
    return when.strftime("%a, %d %b %Y %H:%M:%S +0000")


def days_ago(days: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def feed_xml(title="Test Show", author="Test Author", episodes=None, link=None,
             artwork="https://cdn.example.com/art.jpg", categories=("Technology",),
             owner_email="owner@example.com", network=None, language="en-us",
             new_feed_url=None, extra_channel="", explicit="no") -> bytes:
    """Build an RSS feed. `episodes` is a list of dicts; sensible defaults apply."""
    if episodes is None:
        episodes = [
            {"guid": "ep-1", "title": "First episode", "days_ago": 7},
            {"guid": "ep-2", "title": "Second episode", "days_ago": 14},
            {"guid": "ep-3", "title": "Third episode", "days_ago": 21},
        ]

    items = []
    for episode in episodes:
        published = episode.get("published") or days_ago(episode.get("days_ago", 7))
        items.append("""
    <item>
      <title>{title}</title>
      <guid isPermaLink="false">{guid}</guid>
      <pubDate>{published}</pubDate>
      <description>{description}</description>
      {audio}
      <itunes:duration>{duration}</itunes:duration>
    </item>""".format(
            title=episode.get("title", "Untitled"),
            guid=episode["guid"],
            published=rfc2822(published),
            description=episode.get("description", "An episode about things."),
            audio="" if episode.get("no_audio") else
            '<enclosure url="%s" type="audio/mpeg" length="1000"/>'
            % episode.get("audio_url", "https://cdn.example.com/%s.mp3" % episode["guid"]),
            duration=episode.get("duration", 1800),
        ))

    return """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:podcast="https://podcastindex.org/namespace/1.0">
  <channel>
    <title>{title}</title>
    <description>The show about the thing, with the people, every week for you.</description>
    <link>{link}</link>
    <language>{language}</language>
    <itunes:author>{author}</itunes:author>
    <itunes:explicit>{explicit}</itunes:explicit>
    {artwork}
    {categories}
    <itunes:owner><itunes:name>{author}</itunes:name>
      <itunes:email>{owner_email}</itunes:email></itunes:owner>
    {network}
    {new_feed_url}
    {extra}
    {items}
  </channel>
</rss>
""".format(
        title=title, author=author, language=language, explicit=explicit,
        link=link or "https://show.example.com",
        artwork='<itunes:image href="%s"/>' % artwork if artwork else "",
        categories="".join('<itunes:category text="%s"/>' % c for c in categories),
        owner_email=owner_email,
        network="<podcast:publisher>%s</podcast:publisher>" % network if network else "",
        new_feed_url="<itunes:new-feed-url>%s</itunes:new-feed-url>" % new_feed_url
        if new_feed_url else "",
        extra=extra_channel,
        items="".join(items),
    ).encode("utf-8")


class FakeTransport:
    """Serves fixtures, honours conditional GET, and records every request."""

    def __init__(self, routes: Optional[Dict[str, Tuple[bytes, str]]] = None):
        self.routes: Dict[str, Tuple[bytes, str]] = routes or {}
        self.calls: List[str] = []
        self.failures: Dict[str, Exception] = {}

    def set(self, url: str, body: bytes, content_type: str = "application/rss+xml") -> None:
        self.routes[url] = (body, content_type)
        self.failures.pop(url, None)

    def fail(self, url: str, error: Exception) -> None:
        self.failures[url] = error

    def get(self, url, etag=None, last_modified=None, accept=None) -> HttpResponse:
        self.calls.append(url)
        if url in self.failures:
            raise self.failures[url]
        if url not in self.routes:
            raise HttpError("HTTP 404 for %s" % url, status=404)
        body, content_type = self.routes[url]
        current = '"%s"' % hashlib.sha1(body).hexdigest()[:16]
        if etag and etag == current:
            return HttpResponse(url=url, status=304, headers={"etag": current})
        return HttpResponse(url=url, status=200, body=body,
                            headers={"content-type": content_type, "etag": current})

    def reset(self) -> None:
        self.calls = []


def fresh_db(tmp_path=None):
    """A migrated, seeded, empty database.

    In-memory SQLite by default. Set PODHUNTER_TEST_DSN to a Postgres URL and
    the whole suite runs against Postgres instead -- which is the point of the
    dialect layer: the same 180 tests decide whether the port is correct.
    """
    dsn = os.environ.get("PODHUNTER_TEST_DSN")
    if dsn:
        return _fresh_postgres(dsn)
    return connect(tmp_path or ":memory:")


_PG = {"conn": None, "tables": None}


def _fresh_postgres(dsn):
    """Truncate rather than recreate: the schema is expensive, the rows are not.

    One connection is reused for the whole run. Opening a fresh one per test
    deadlocks: tests do not close their connections, psycopg leaves each one
    idle-in-transaction after a read, and TRUNCATE needs an ACCESS EXCLUSIVE
    lock that those idle transactions never release.
    """
    from podhunter.db import seed_categories

    conn = _PG["conn"]
    if conn is None:
        conn = connect(dsn)
        _PG["conn"] = conn
        _PG["tables"] = [
            row["tablename"] for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        ]
    conn.rollback()          # discard whatever the previous test left open
    if _PG["tables"]:
        with conn:
            conn.execute("TRUNCATE %s RESTART IDENTITY CASCADE"
                         % ", ".join('"%s"' % t for t in _PG["tables"]))
        seed_categories(conn)
    return conn


def crawl(conn, transport, urls, workers=1):
    """Add feeds and run the pipeline over them."""
    from podhunter.ingest.pipeline import Crawler
    from podhunter.repo.admin import FeedRepo

    repo = FeedRepo(conn)
    feed_ids = [repo.add(url, source="test") for url in urls]
    return Crawler(conn, transport=transport).crawl_feeds(feed_ids, workers=workers)
