"""Sample data, loaded through the real pipeline.

`podhunter.cli demo` generates RSS feeds in memory and runs them through the
actual crawler -- discovery, validation, quality scoring, deduplication,
ingestion and indexing all execute exactly as they would against the network.
That makes this both a way to click around the UI and a working end-to-end
exercise of the ingest path with no internet access.

It deliberately includes the awkward cases: a spam feed that should be
rejected, a duplicate of a real show under a second feed, and a podcast that
stopped publishing years ago.
"""

from __future__ import annotations

import hashlib
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from .ingest.http import HttpError, HttpResponse
from .ingest.pipeline import Crawler
from .repo.events import EventRepo
from .repo.users import UserRepo

DEMO_EMAIL = "demo@podhunter.local"
DEMO_PASSWORD = "demodemo"

SHOWS = [
    {
        "slug": "signal-and-noise", "title": "Signal & Noise",
        "author": "Dana Whitfield", "network": "Meridian Audio",
        "category": "Technology", "cadence": 7,
        "description": "A weekly look at the technology decisions that quietly shape "
                       "everything else — infrastructure, search, and the unglamorous "
                       "systems the internet actually runs on.",
        "topics": ["search infrastructure", "database design", "the cost of scale",
                   "why caching is hard", "observability", "distributed systems"],
    },
    {
        "slug": "the-long-game", "title": "The Long Game",
        "author": "Priya Raman", "network": "Meridian Audio",
        "category": "Business", "cadence": 7,
        "description": "Founders and operators on the decisions that took years to pay "
                       "off, and the ones that never did.",
        "topics": ["pricing changes nobody noticed", "hiring your first ten",
                   "the acquisition that fell through", "unit economics",
                   "when to raise", "saying no to revenue"],
    },
    {
        "slug": "cold-open", "title": "Cold Open",
        "author": "Marcus Bell", "network": None,
        "category": "Comedy", "cadence": 3,
        "description": "Three comedians, one terrible premise, no preparation whatsoever.",
        "topics": ["the worst job we ever had", "airport etiquette",
                   "reviewing our own reviews", "a bad idea for a business",
                   "arguing about breakfast", "the group chat"],
    },
    {
        "slug": "field-notes-history", "title": "Field Notes",
        "author": "Eleanor Sackville", "network": "Ordinary Press",
        "category": "History", "cadence": 14,
        "description": "Small histories of large things. Each episode follows one "
                       "object, road, or argument further than it deserves.",
        "topics": ["the standard shipping container", "how time zones were argued into being",
                   "a bridge that took forty years", "the first weather forecast",
                   "lighthouse keepers", "the history of the index"],
    },
    {
        "slug": "second-opinion", "title": "Second Opinion",
        "author": "Dr. Amara Osei", "network": None,
        "category": "Health & Fitness", "cadence": 7,
        "description": "A physician reads the study everyone is citing and tells you "
                       "what it actually found.",
        "topics": ["sleep tracking", "what a meta-analysis can't tell you",
                   "protein, revisited", "the placebo problem", "screening tests",
                   "reading a p-value"],
    },
    {
        "slug": "deep-water", "title": "Deep Water",
        "author": "Tom Vasquez", "network": "Ordinary Press",
        "category": "Science", "cadence": 14,
        "description": "Ocean science, told by the people who go out and get wet.",
        "topics": ["mapping the seafloor", "whale acoustics", "the twilight zone",
                   "sampling in a storm", "coral restoration", "underwater volcanoes"],
    },
    {
        "slug": "the-quiet-part", "title": "The Quiet Part",
        "author": "Renata Cole", "network": None,
        "category": "Society & Culture", "cadence": 7,
        "description": "Interviews about the things people usually leave out.",
        "topics": ["money and friendship", "leaving a career", "the family business",
                   "moving home", "what nobody says about caregiving", "starting over at fifty"],
    },
    {
        "slug": "casefile-archive", "title": "Casefile Archive",
        "author": "Jonah Pike", "network": None,
        "category": "True Crime", "cadence": 7,
        "description": "Cold cases reconstructed from the public record, with the "
                       "gaps left visible.",
        "topics": ["the missing ledger", "an alibi that held", "the second witness",
                   "forensics before DNA", "a town that closed ranks", "the appeal"],
    },
    {
        "slug": "morning-brief-daily", "title": "The Morning Brief",
        "author": "Aisha Nwosu", "network": "Meridian Audio",
        "category": "News", "cadence": 1,
        "description": "Fifteen minutes on what happened and why it matters. Every weekday.",
        "topics": ["markets open", "the vote", "the storm", "what the ruling means",
                   "the trade deal", "the resignation"],
    },
    {
        "slug": "ended-show", "title": "Between Takes",
        "author": "Sam Ortega", "network": None,
        "category": "Arts", "cadence": 7, "ended_years_ago": 3,
        "description": "Conversations with film crews about the work that never makes "
                       "the credits. Concluded after four seasons.",
        "topics": ["the gaffer", "location scouting", "sound on a windy day",
                   "the last day of a shoot", "continuity", "the edit"],
    },
]

SPAM_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>WATCH FULL MOVIE FREE DOWNLOAD HD 2024</title>
  <description>free download watch online full movie streaming free hd</description>
  <link>http://example.invalid/spam</link>
  <item><title>Watch Online Free</title><guid>s1</guid>
    <enclosure url="http://example.invalid/1.mp3" type="audio/mpeg" length="1"/></item>
  <item><title>Watch Online Free</title><guid>s2</guid>
    <enclosure url="http://example.invalid/2.mp3" type="audio/mpeg" length="1"/></item>
  <item><title>Watch Online Free</title><guid>s3</guid>
    <enclosure url="http://example.invalid/3.mp3" type="audio/mpeg" length="1"/></item>
  <item><title>Watch Online Free</title><guid>s4</guid>
    <enclosure url="http://example.invalid/4.mp3" type="audio/mpeg" length="1"/></item>
  <item><title>Watch Online Free</title><guid>s5</guid>
    <enclosure url="http://example.invalid/5.mp3" type="audio/mpeg" length="1"/></item>
  <item><title>Watch Online Free</title><guid>s6</guid>
    <enclosure url="http://example.invalid/6.mp3" type="audio/mpeg" length="1"/></item>
  <item><title>Watch Online Free</title><guid>s7</guid>
    <enclosure url="http://example.invalid/7.mp3" type="audio/mpeg" length="1"/></item>
  <item><title>Watch Online Free</title><guid>s8</guid>
    <enclosure url="http://example.invalid/8.mp3" type="audio/mpeg" length="1"/></item>
</channel></rss>
"""


def build_feed(show: Dict, episode_count: int = 24, guid_prefix: Optional[str] = None,
               title_override: Optional[str] = None) -> bytes:
    """Generate a realistic RSS 2.0 feed for one show."""
    slug = show["slug"]
    prefix = guid_prefix or slug
    ended = show.get("ended_years_ago", 0)
    latest = datetime.now(timezone.utc) - timedelta(days=365 * ended + 2)
    cadence = show["cadence"]
    rng = random.Random(slug)

    items: List[str] = []
    for index in range(episode_count):
        published = latest - timedelta(days=cadence * index, hours=rng.randint(0, 12))
        topic = show["topics"][index % len(show["topics"])]
        number = episode_count - index
        duration = rng.choice([1_140, 1_820, 2_400, 2_950, 3_600, 4_310])
        items.append("""
    <item>
      <title>{number}: {topic_title}</title>
      <guid isPermaLink="false">{prefix}-{number:04d}</guid>
      <pubDate>{published}</pubDate>
      <link>https://{slug}.example.com/{number}</link>
      <description>{description}</description>
      <enclosure url="https://cdn.example.com/{slug}/{number}.mp3" type="audio/mpeg" length="{size}"/>
      <itunes:duration>{duration}</itunes:duration>
      <itunes:episode>{number}</itunes:episode>
      <itunes:explicit>no</itunes:explicit>
    </item>""".format(
            number=number,
            topic_title=topic.title(),
            prefix=prefix,
            published=published.strftime("%a, %d %b %Y %H:%M:%S +0000"),
            slug=slug,
            description=(
                "This week: %s. %s digs into the details, with the usual detours."
                % (topic, show["author"].split()[0])
            ),
            size=duration * 16_000,
            duration=duration,
        ))

    return """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:podcast="https://podcastindex.org/namespace/1.0"
     xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>{title}</title>
    <description>{description}</description>
    <link>https://{slug}.example.com</link>
    <language>en-us</language>
    <copyright>© {year} {author}</copyright>
    <itunes:author>{author}</itunes:author>
    <itunes:image href="https://cdn.example.com/{slug}/cover.jpg"/>
    <itunes:explicit>no</itunes:explicit>
    <itunes:category text="{category}"/>
    <itunes:owner>
      <itunes:name>{author}</itunes:name>
      <itunes:email>hello@{slug}.example.com</itunes:email>
    </itunes:owner>
    {network}
    <atom:link xmlns:atom="http://www.w3.org/2005/Atom"
               href="https://open.spotify.com/show/{hashed}" rel="alternate"/>
    {items}
  </channel>
</rss>
""".format(
        title=title_override or show["title"],
        description=show["description"],
        slug=slug,
        year=datetime.now(timezone.utc).year,
        author=show["author"],
        category=show["category"],
        network=("<podcast:publisher>%s</podcast:publisher>" % show["network"])
        if show.get("network") else "",
        hashed=hashlib.sha1(slug.encode()).hexdigest()[:22],
        items="".join(items),
    ).encode("utf-8")


class FixtureTransport:
    """Serves generated feeds, including conditional GET, with no network."""

    def __init__(self, routes: Dict[str, Tuple[bytes, str]]):
        self.routes = routes
        self.calls: List[str] = []

    def get(self, url, etag=None, last_modified=None, accept=None) -> HttpResponse:
        self.calls.append(url)
        if url not in self.routes:
            raise HttpError("HTTP 404 for %s" % url, status=404)
        body, content_type = self.routes[url]
        current = '"%s"' % hashlib.sha1(body).hexdigest()[:16]
        if etag and etag == current:
            return HttpResponse(url=url, status=304, headers={"etag": current})
        return HttpResponse(url=url, status=200, body=body,
                            headers={"content-type": content_type, "etag": current})


def demo_routes() -> Dict[str, Tuple[bytes, str]]:
    routes: Dict[str, Tuple[bytes, str]] = {}
    for show in SHOWS:
        routes["https://%s.example.com/feed.xml" % show["slug"]] = (
            build_feed(show), "application/rss+xml"
        )
    # A duplicate of the first show under a second feed, with a slightly
    # different name -- exactly what a network migration leaves behind.
    routes["https://feeds.meridian.example.com/signal-and-noise.rss"] = (
        build_feed(SHOWS[0], episode_count=18, title_override="Signal and Noise Podcast"),
        "application/rss+xml",
    )
    routes["https://spam.example.invalid/feed.xml"] = (
        SPAM_FEED.encode("utf-8"), "application/rss+xml"
    )
    return routes


def load_demo_data(conn: sqlite3.Connection, with_activity: bool = True) -> str:
    """Run the demo feeds through the real crawler, then simulate some traffic."""
    routes = demo_routes()
    transport = FixtureTransport(routes)
    crawler = Crawler(conn, transport=transport)

    from .repo.admin import FeedRepo

    feeds = FeedRepo(conn)
    feed_ids = [feeds.add(url, source="demo") for url in routes]
    summary = crawler.crawl_feeds(feed_ids, workers=1)

    users = UserRepo(conn)
    if not users.get_by_email(DEMO_EMAIL):
        user_id = users.create(DEMO_EMAIL, DEMO_PASSWORD, display_name="Demo", role="admin")
        categories = [
            int(row["id"])
            for row in conn.execute(
                "SELECT id FROM categories WHERE slug IN ('technology','history','science')"
            )
        ]
        users.set_interests(user_id, categories)
    else:
        user_id = int(users.get_by_email(DEMO_EMAIL)["id"])

    if with_activity:
        _simulate_activity(conn, user_id)

    crawler.recompute_analytics()
    return summary.summary()


def _simulate_activity(conn: sqlite3.Connection, demo_user_id: int) -> None:
    """Generate plausible traffic so charts and recommendations have substance.

    Weighted so a couple of shows are clearly popular and a different one is
    clearly *rising* -- which is the distinction the charts exist to show.
    """
    events = EventRepo(conn)
    users = UserRepo(conn)
    rng = random.Random(7)

    rows = conn.execute(
        "SELECT p.id, c.title FROM podcasts p JOIN podcast_current c ON c.podcast_id = p.id "
        "WHERE p.merged_into IS NULL AND p.status IN ('active', 'inactive')"
    ).fetchall()
    if not rows:
        return
    podcast_ids = [int(row["id"]) for row in rows]

    # Established favourites: lots of activity spread over the whole period.
    established = podcast_ids[:3]
    # A newcomer whose activity is concentrated in the last few days.
    rising = podcast_ids[-2] if len(podcast_ids) > 3 else podcast_ids[0]

    queries = ["search", "history", "true crime", "business", "science podcast",
               "comedy", "ocean", "sleep", "startups", "database"]

    now = int(datetime.now(timezone.utc).timestamp())
    batch = []
    for _ in range(900):
        podcast_id = rng.choice(
            established * 4 + podcast_ids + ([rising] * 2)
        )
        kind = rng.choices(
            ["podcast_view", "episode_view", "search", "search_click", "clickout"],
            weights=[38, 26, 18, 10, 8],
        )[0]
        if podcast_id == rising:
            age_seconds = rng.randint(0, 5 * 86400)
        else:
            age_seconds = rng.randint(0, 27 * 86400)
        batch.append((
            None, "anon_demo_%d" % rng.randint(1, 220), kind, podcast_id,
            rng.choice(queries) if kind in ("search", "search_click") else None,
            rng.choice(["spotify", "apple", "youtube"]) if kind == "clickout" else None,
            now - age_seconds,
        ))

    with conn:
        conn.executemany(
            """
            INSERT INTO events (user_id, anon_id, kind, podcast_id, query, platform,
                                weight, created_at, created_ts)
            VALUES (?, ?, ?, ?, ?, ?, 1.0, ?, ?)
            """,
            # created_at is formatted in Python rather than by the database:
            # strftime(..., 'unixepoch') is SQLite-only.
            [(u, a, k, p, q, pl,
              datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), ts)
             for u, a, k, p, q, pl, ts in batch],
        )

    # Give the demo account a believable library.
    for podcast_id in podcast_ids[:3]:
        users.follow(demo_user_id, podcast_id)
        events.record("follow", demo_user_id, podcast_id=podcast_id)
    for podcast_id in podcast_ids[3:5]:
        users.save(demo_user_id, podcast_id=podcast_id)

    # A few reviews so ratings are not all empty.
    reviewers = []
    for index in range(6):
        email = "listener%d@podhunter.local" % index
        existing = users.get_by_email(email)
        reviewers.append(int(existing["id"]) if existing
                         else users.create(email, "password%d" % index,
                                           display_name="Listener %d" % (index + 1)))
    for podcast_id in podcast_ids[:5]:
        for reviewer_id in rng.sample(reviewers, rng.randint(2, 4)):
            users.upsert_review(
                reviewer_id, rng.randint(3, 5), podcast_id=podcast_id,
                title=rng.choice(["Consistently good", "A regular listen",
                                  "Worth your time", "Got me through a commute"]),
                body=rng.choice([
                    "Well produced and it respects your time.",
                    "The interviews go somewhere, which is rarer than it should be.",
                    "Occasionally uneven but the good episodes are very good.",
                    "Found this through a friend and have not missed one since.",
                ]),
            )
