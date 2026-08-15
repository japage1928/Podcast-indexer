"""Ingestion QA (spec §41): malformed feeds, renames, removals, duplicates, spam."""

from __future__ import annotations

import unittest

from tests.helpers import FakeTransport, crawl, days_ago, feed_xml, fresh_db

from podhunter.ingest import dedupe, quality  # noqa: F401  (submodules, not re-exports)
from podhunter.ingest.http import HttpError
from podhunter.ingest.pipeline import Crawler, extract_feed_links
from podhunter.ingest.rss import FeedParseError, parse_feed
from podhunter.repo.admin import DiscoveryRepo, FeedRepo
from podhunter.repo.episodes import EpisodeRepo, cadence_band
from podhunter.repo.podcasts import PodcastRepo

FEED = "https://show.example.com/feed.xml"


class FeedParsingTest(unittest.TestCase):
    def test_parses_a_normal_feed(self):
        parsed = parse_feed(feed_xml(network="Big Network"))
        self.assertEqual(parsed.channel.title, "Test Show")
        self.assertEqual(parsed.channel.author, "Test Author")
        self.assertEqual(parsed.channel.network, "Big Network")
        self.assertEqual(parsed.channel.owner_email, "owner@example.com")
        self.assertEqual(parsed.channel.categories, ["Technology"])
        self.assertEqual(len(parsed.episodes), 3)
        self.assertEqual(parsed.episodes[0].duration_s, 1800)

    def test_bare_ampersand_is_repaired(self):
        # The single most common malformation in real feeds.
        parsed = parse_feed(feed_xml(title="Health & Fitness Weekly"))
        self.assertEqual(parsed.channel.title, "Health & Fitness Weekly")

    def test_undefined_html_entity_is_repaired(self):
        parsed = parse_feed(feed_xml(title="Spaced&nbsp;Out"))
        self.assertIn("Spaced", parsed.channel.title)

    def test_unknown_entity_becomes_literal_text(self):
        parsed = parse_feed(feed_xml(title="A&bogus;B"))
        self.assertIn("bogus", parsed.channel.title)

    def test_control_characters_are_stripped(self):
        raw = feed_xml().replace(b"<title>Test Show</title>",
                                 b"<title>Test\x08 Show</title>")
        self.assertEqual(parse_feed(raw).channel.title, "Test Show")

    def test_html_is_stripped_from_descriptions(self):
        raw = feed_xml().replace(
            b"<description>An episode about things.</description>",
            b"<description>&lt;p&gt;Bold &lt;b&gt;text&lt;/b&gt;&lt;/p&gt;</description>",
        )
        parsed = parse_feed(raw)
        self.assertNotIn("<b>", parsed.episodes[0].description)
        self.assertIn("Bold", parsed.episodes[0].description)

    def test_completely_invalid_xml_raises(self):
        with self.assertRaises(FeedParseError):
            parse_feed(b"this is not xml at all <<<")

    def test_empty_body_raises(self):
        with self.assertRaises(FeedParseError):
            parse_feed(b"")

    def test_html_page_is_not_a_feed(self):
        with self.assertRaises(FeedParseError):
            parse_feed(b"<html><body><h1>Not a feed</h1></body></html>")

    def test_atom_feeds_are_supported(self):
        atom = b"""<?xml version="1.0"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Atom Show</title><subtitle>Described</subtitle>
          <entry><id>a1</id><title>Ep one</title>
            <published>2024-03-05T09:00:00Z</published>
            <link rel="enclosure" href="https://cdn.example.com/1.mp3" type="audio/mpeg"/>
          </entry>
        </feed>"""
        parsed = parse_feed(atom)
        self.assertEqual(parsed.channel.title, "Atom Show")
        self.assertEqual(len(parsed.episodes), 1)
        self.assertEqual(parsed.episodes[0].audio_url, "https://cdn.example.com/1.mp3")

    def test_guid_falls_back_when_missing(self):
        raw = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>X</title>
        <item><title>No guid</title>
        <enclosure url="https://cdn.example.com/a.mp3" type="audio/mpeg"/></item>
        </channel></rss>"""
        self.assertEqual(parse_feed(raw).episodes[0].guid, "https://cdn.example.com/a.mp3")

    def test_duration_formats(self):
        for value, expected in ((b"3723", 3723), (b"01:02:03", 3723), (b"62:03", 3723)):
            raw = feed_xml().replace(b"<itunes:duration>1800</itunes:duration>",
                                     b"<itunes:duration>" + value + b"</itunes:duration>", 1)
            self.assertEqual(parse_feed(raw).episodes[0].duration_s, expected)

    def test_channel_fields_do_not_leak_from_items(self):
        # A descendant search on <channel> would wrongly pick an item's value.
        parsed = parse_feed(feed_xml())
        self.assertEqual(parsed.channel.title, "Test Show")
        self.assertNotEqual(parsed.channel.title, "First episode")

    def test_finds_feed_links_in_html(self):
        html = (b'<html><head><link rel="alternate" type="application/rss+xml" '
                b'href="/feed.xml"></head></html>')
        self.assertEqual(extract_feed_links(html, "https://site.example.com/page"),
                         ["https://site.example.com/feed.xml"])


class QualityScoringTest(unittest.TestCase):
    def test_good_feed_auto_publishes(self):
        result = quality.assess(parse_feed(feed_xml()))
        self.assertEqual(result.verdict, "publish")
        self.assertGreaterEqual(result.score, 0.7)

    def test_spam_is_rejected(self):
        raw = feed_xml(title="WATCH FULL MOVIE FREE DOWNLOAD")
        result = quality.assess(parse_feed(raw))
        self.assertEqual(result.verdict, "reject")
        self.assertIn("spam", result.reason)

    def test_identical_episode_titles_read_as_generated(self):
        episodes = [{"guid": "g%d" % i, "title": "Same Title"} for i in range(10)]
        result = quality.assess(parse_feed(feed_xml(episodes=episodes)))
        self.assertEqual(result.verdict, "reject")

    def test_feed_without_audio_is_rejected(self):
        episodes = [{"guid": "g1", "title": "Text post", "no_audio": True}]
        result = quality.assess(parse_feed(feed_xml(episodes=episodes)))
        self.assertEqual(result.verdict, "reject")
        self.assertIn("playable", result.reason)

    def test_thin_metadata_goes_to_review(self):
        raw = feed_xml(artwork=None, categories=(), owner_email="",
                       author="", language="")
        result = quality.assess(parse_feed(raw))
        self.assertEqual(result.verdict, "review")
        self.assertIsNotNone(result.reason)

    def test_unparseable_feed_scores_zero(self):
        result = quality.assess(None, parse_error="broken")
        self.assertEqual(result.verdict, "reject")
        self.assertEqual(result.score, 0.0)

    def test_language_detection_prefers_the_tag(self):
        self.assertEqual(quality.detect_language(
            parse_feed(feed_xml(language="es-es")).channel)[0], "es")

    def test_language_detection_falls_back_to_text(self):
        channel = parse_feed(feed_xml(language="")).channel
        self.assertEqual(quality.detect_language(channel)[0], "en")

    def test_every_decision_is_recorded(self):
        conn = fresh_db()
        transport = FakeTransport({FEED: (feed_xml(), "application/rss+xml")})
        crawl(conn, transport, [FEED])
        rows = conn.execute("SELECT verdict, score, signals FROM feed_validations").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["verdict"], "publish")
        self.assertIn("has_artwork", rows[0]["signals"])


class DedupeTest(unittest.TestCase):
    def test_identical_shows_match(self):
        left = {"title": "The Daily Show About Things", "author": "Ana Ruiz",
                "website_url": "https://x.example.com", "owner_email": "a@x.example.com"}
        confidence, _ = dedupe.compare(left, dict(left))
        self.assertEqual(dedupe.verdict(confidence), "merge")

    def test_different_shows_from_one_studio_stay_separate(self):
        # Same author, website and artwork — but genuinely different shows.
        base = {"author": "Big Network", "website_url": "https://net.example.com",
                "artwork_url": "https://net.example.com/logo.png"}
        left = dict(base, title="Crime Tuesdays")
        right = dict(base, title="Cooking With Fire")
        confidence, signals = dedupe.compare(left, right)
        self.assertEqual(dedupe.verdict(confidence), "distinct")
        self.assertTrue(signals.get("title_veto"))

    def test_declared_feed_move_is_conclusive(self):
        left = {"title": "Show A", "new_feed_url": "https://new.example.com/feed.xml"}
        right = {"title": "Totally Different", "feed_url": "https://new.example.com/feed.xml"}
        confidence, signals = dedupe.compare(left, right)
        self.assertEqual(confidence, 1.0)
        self.assertTrue(signals["declared_move"])

    def test_noise_words_are_ignored_in_titles(self):
        self.assertGreater(dedupe.title_similarity("The Daily Podcast", "Daily"), 0.9)

    def test_shared_episode_guids_are_strong_evidence(self):
        guids = ["a", "b", "c", "d"]
        left = {"title": "Show One", "episode_guids": guids}
        right = {"title": "Show One Rebranded", "episode_guids": guids}
        confidence, _ = dedupe.compare(left, right)
        self.assertGreaterEqual(confidence, dedupe.REVIEW_AT)

    def test_duplicate_feed_is_merged_automatically(self):
        conn = fresh_db()
        second = "https://mirror.example.com/feed.xml"
        transport = FakeTransport({
            FEED: (feed_xml(), "application/rss+xml"),
            second: (feed_xml(title="Test Show Podcast"), "application/rss+xml"),
        })
        crawl(conn, transport, [FEED, second])

        podcasts = conn.execute(
            "SELECT COUNT(*) FROM podcasts WHERE merged_into IS NULL"
        ).fetchone()[0]
        self.assertEqual(podcasts, 1, "the mirror feed should attach to the same podcast")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM feeds WHERE role = 'alternate'").fetchone()[0], 1
        )

    def test_alternate_feed_does_not_retire_the_back_catalogue(self):
        """A mirror feed carries a shorter window; it must not prune the primary."""
        conn = fresh_db()
        mirror = "https://mirror.example.com/feed.xml"
        full = [{"guid": "ep-%d" % n, "title": "Episode %d" % n, "days_ago": 7 * n}
                for n in range(1, 9)]
        transport = FakeTransport({
            FEED: (feed_xml(episodes=full), "application/rss+xml"),
            # Same show, same GUIDs, but only the three most recent episodes.
            mirror: (feed_xml(title="Test Show Podcast", episodes=full[:3]),
                     "application/rss+xml"),
        })
        crawl(conn, transport, [FEED, mirror])

        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM podcasts WHERE merged_into IS NULL"
                         ).fetchone()[0], 1)
        unavailable = conn.execute(
            "SELECT COUNT(*) FROM episodes WHERE availability != 'available'"
        ).fetchone()[0]
        self.assertEqual(unavailable, 0,
                         "the mirror's short window must not retire real episodes")

    def test_primary_feed_still_retires_episodes(self):
        conn = fresh_db()
        transport = FakeTransport({FEED: (feed_xml(), "application/rss+xml")})
        crawl(conn, transport, [FEED])
        feed_id = int(conn.execute("SELECT id FROM feeds").fetchone()["id"])

        transport.set(FEED, feed_xml(episodes=[{"guid": "ep-1", "title": "First episode"}]))
        Crawler(conn, transport=transport).crawl_feeds([feed_id], workers=1)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM episodes WHERE availability = 'unavailable'"
                         ).fetchone()[0], 2)

    def test_uncertain_pairs_go_to_the_admin_queue(self):
        conn = fresh_db()
        podcasts = PodcastRepo(conn)
        for title in ("Morning Coffee Chat", "Morning Coffee Chats"):
            podcast_id = podcasts.create(title)
            podcasts.upsert_current(podcast_id, {"title": title, "author": "Someone Else"})
        found = Crawler(conn, transport=FakeTransport()).detect_duplicates()
        self.assertGreaterEqual(found, 1)
        self.assertGreaterEqual(
            conn.execute("SELECT COUNT(*) FROM duplicate_candidates").fetchone()[0], 1
        )


class IngestLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db()
        self.transport = FakeTransport({FEED: (feed_xml(), "application/rss+xml")})
        crawl(self.conn, self.transport, [FEED])
        self.podcasts = PodcastRepo(self.conn)
        self.episodes = EpisodeRepo(self.conn)
        self.podcast_id = int(
            self.conn.execute("SELECT id FROM podcasts LIMIT 1").fetchone()["id"]
        )

    def recrawl(self, body: bytes):
        self.transport.set(FEED, body)
        feed_id = int(self.conn.execute("SELECT id FROM feeds LIMIT 1").fetchone()["id"])
        FeedRepo(self.conn).schedule_now(feed_id)
        return Crawler(self.conn, transport=self.transport).crawl_feeds([feed_id], workers=1)

    def test_first_crawl_creates_podcast_and_episodes(self):
        podcast = self.podcasts.get(self.podcast_id)
        self.assertEqual(podcast["title"], "Test Show")
        self.assertEqual(podcast["status"], "active")
        self.assertEqual(self.episodes.count_for_podcast(self.podcast_id), 3)

    def test_recrawl_is_idempotent(self):
        self.recrawl(feed_xml())
        self.assertEqual(self.episodes.count_for_podcast(self.podcast_id), 3)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM podcasts").fetchone()[0], 1
        )

    def test_unchanged_feed_transfers_nothing(self):
        self.transport.reset()
        self.recrawl(feed_xml())
        # One conditional request that comes back 304; nothing reparsed.
        self.assertEqual(len(self.transport.calls), 1)

    def test_rename_is_recorded_in_history(self):
        self.recrawl(feed_xml(title="Test Show Renamed"))
        self.assertEqual(self.podcasts.get(self.podcast_id)["title"], "Test Show Renamed")
        history = self.podcasts.history(self.podcast_id)
        titles = [row for row in history if row["field"] == "title"]
        self.assertEqual(len(titles), 1)
        self.assertEqual(titles[0]["old_value"], "Test Show")
        self.assertEqual(titles[0]["new_value"], "Test Show Renamed")

    def test_artwork_and_network_changes_are_recorded(self):
        # Learning a field for the first time is not a "change", so establish
        # the network first, then move the show to a different one.
        self.recrawl(feed_xml(network="Old Network"))
        self.recrawl(feed_xml(artwork="https://cdn.example.com/new.jpg",
                              network="New Network"))
        history = self.podcasts.history(self.podcast_id)
        fields = {row["field"] for row in history}
        self.assertIn("artwork_url", fields)
        self.assertIn("network", fields)
        network_change = next(row for row in history if row["field"] == "network")
        self.assertEqual(network_change["old_value"], "Old Network")
        self.assertEqual(network_change["new_value"], "New Network")

    def test_learning_a_field_for_the_first_time_is_not_a_change(self):
        self.recrawl(feed_xml(network="First Network"))
        networks = [row for row in self.podcasts.history(self.podcast_id)
                    if row["field"] == "network"]
        self.assertEqual(networks, [], "unknown -> known is not a history event")

    def test_empty_incoming_value_does_not_erase_what_we_know(self):
        self.recrawl(feed_xml(artwork=None))
        self.assertIsNotNone(self.podcasts.get(self.podcast_id)["artwork_url"])

    def test_removed_episode_is_preserved_and_marked_unavailable(self):
        self.recrawl(feed_xml(episodes=[
            {"guid": "ep-1", "title": "First episode"},
            {"guid": "ep-2", "title": "Second episode"},
        ]))
        row = self.conn.execute(
            "SELECT availability, removed_at FROM episodes WHERE guid = 'ep-3'"
        ).fetchone()
        self.assertEqual(row["availability"], "unavailable")
        self.assertIsNotNone(row["removed_at"])
        # Still on file, not deleted.
        self.assertEqual(self.episodes.count_for_podcast(self.podcast_id), 3)

    def test_removed_episode_loses_its_listening_links(self):
        episode_id = int(self.conn.execute(
            "SELECT id FROM episodes WHERE guid = 'ep-3'").fetchone()["id"])
        self.episodes.replace_platform_links(
            episode_id, [{"platform": "spotify", "url": "https://open.spotify.com/e/1"}]
        )
        self.assertTrue(self.episodes.platform_links(episode_id))

        self.recrawl(feed_xml(episodes=[{"guid": "ep-1", "title": "First episode"}]))
        self.assertEqual(self.episodes.platform_links(episode_id), [],
                         "dead episodes must not keep offering links")

    def test_returning_episode_is_restored(self):
        self.recrawl(feed_xml(episodes=[{"guid": "ep-1", "title": "First episode"}]))
        self.recrawl(feed_xml())
        row = self.conn.execute(
            "SELECT availability, removed_at FROM episodes WHERE guid = 'ep-3'"
        ).fetchone()
        self.assertEqual(row["availability"], "available")
        self.assertIsNone(row["removed_at"])

    def test_empty_feed_does_not_wipe_the_catalogue(self):
        # A feed that returns zero items is a broken fetch, not a deletion.
        self.recrawl(feed_xml(episodes=[]))
        available = self.conn.execute(
            "SELECT COUNT(*) FROM episodes WHERE availability = 'available'"
        ).fetchone()[0]
        self.assertEqual(available, 3)

    def test_duplicate_guids_in_one_feed_insert_once(self):
        self.recrawl(feed_xml(episodes=[
            {"guid": "dup", "title": "One"},
            {"guid": "dup", "title": "Two"},
        ]))
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM episodes WHERE guid = 'dup'").fetchone()[0], 1
        )

    def test_episode_edits_are_recorded(self):
        self.recrawl(feed_xml(episodes=[{"guid": "ep-1", "title": "Retitled episode"}]))
        episode_id = int(self.conn.execute(
            "SELECT id FROM episodes WHERE guid = 'ep-1'").fetchone()["id"])
        fields = {row["field"] for row in self.episodes.history(episode_id)}
        self.assertIn("title", fields)

    def test_stale_show_becomes_inactive_but_stays_searchable(self):
        self.recrawl(feed_xml(episodes=[
            {"guid": "old-1", "title": "Ancient", "days_ago": 900},
            {"guid": "old-2", "title": "Older", "days_ago": 930},
        ]))
        self.assertEqual(self.podcasts.get(self.podcast_id)["status"], "inactive")
        from podhunter.search.sqlite_fts import SqliteSearchBackend

        hits, _ = SqliteSearchBackend(self.conn).search_podcasts("Test Show", None, 10, 0)
        self.assertTrue(hits, "inactive podcasts must remain findable")

    def test_publishing_cadence_is_computed(self):
        cadence = self.episodes.cadence_days(self.podcast_id)
        self.assertAlmostEqual(cadence, 7.0, delta=1.0)
        self.assertEqual(cadence_band(cadence), "weekly")

    def test_publishing_gaps_are_detected(self):
        self.recrawl(feed_xml(episodes=[
            {"guid": "g1", "title": "Before", "days_ago": 700},
            {"guid": "g2", "title": "After", "days_ago": 30},
        ]))
        gaps = self.podcasts.publishing_gaps(self.podcast_id)
        self.assertTrue(gaps)
        self.assertGreater(gaps[0]["days"], 300)

    def test_platform_links_include_labelled_search_fallbacks(self):
        links = self.podcasts.platform_links(self.podcast_id)
        platforms = {link["platform"] for link in links}
        self.assertIn("rss", platforms)
        self.assertTrue(any(link["source"] == "search" for link in links),
                        "we should offer a labelled search link when none is declared")

    def test_only_one_button_per_platform_is_shown(self):
        # A merged show accumulates several links per platform; the listener
        # should still see one button each.
        self.podcasts.replace_platform_links(self.podcast_id, [
            {"platform": "spotify", "url": "https://open.spotify.com/show/a",
             "source": "search"},
            {"platform": "spotify", "url": "https://open.spotify.com/show/b",
             "source": "rss"},
            {"platform": "rss", "url": "https://other.example.com/feed.xml"},
        ])
        links = self.podcasts.platform_links(self.podcast_id)
        platforms = [link["platform"] for link in links]
        self.assertEqual(len(platforms), len(set(platforms)))
        spotify = next(link for link in links if link["platform"] == "spotify")
        self.assertEqual(spotify["source"], "rss",
                         "a real link must win over a generated search link")


class CrawlFailureTest(unittest.TestCase):
    def test_unreachable_feed_backs_off_and_is_recorded(self):
        conn = fresh_db()
        transport = FakeTransport()
        transport.fail(FEED, HttpError("network error", status=None))
        crawl(conn, transport, [FEED])

        feed = conn.execute("SELECT * FROM feeds").fetchone()
        self.assertEqual(feed["consecutive_fails"], 1)
        self.assertIsNotNone(feed["last_error"])
        self.assertIsNotNone(feed["next_crawl_at"])

    def test_repeated_failure_marks_the_podcast(self):
        conn = fresh_db()
        transport = FakeTransport({FEED: (feed_xml(), "application/rss+xml")})
        summary = crawl(conn, transport, [FEED])
        podcast_id = summary.results[0].podcast_id
        feed_id = int(conn.execute("SELECT id FROM feeds").fetchone()["id"])

        transport.fail(FEED, HttpError("HTTP 500", status=500))
        crawler = Crawler(conn, transport=transport)
        for _ in range(3):
            crawler.crawl_feeds([feed_id], workers=1)

        self.assertEqual(
            conn.execute("SELECT status FROM podcasts WHERE id = ?",
                         (podcast_id,)).fetchone()["status"],
            "feed_unavailable",
        )
        self.assertEqual(FeedRepo(conn).get(feed_id)["status"], "unavailable")

    def test_admin_force_crawl_clears_the_failure_backoff(self):
        # "Crawl now" is a deliberate second chance, so it resets the counter.
        conn = fresh_db()
        transport = FakeTransport()
        transport.fail(FEED, HttpError("HTTP 500", status=500))
        crawl(conn, transport, [FEED])
        feed_id = int(conn.execute("SELECT id FROM feeds").fetchone()["id"])
        self.assertEqual(FeedRepo(conn).get(feed_id)["consecutive_fails"], 1)

        FeedRepo(conn).schedule_now(feed_id)
        self.assertEqual(FeedRepo(conn).get(feed_id)["consecutive_fails"], 0)

    def test_one_bad_feed_does_not_stop_the_batch(self):
        conn = fresh_db()
        good = "https://good.example.com/feed.xml"
        transport = FakeTransport({good: (feed_xml(title="Good Show"), "application/rss+xml")})
        transport.fail(FEED, HttpError("HTTP 404", status=404))
        summary = crawl(conn, transport, [FEED, good])

        outcomes = summary.counts()
        self.assertEqual(outcomes.get("error"), 1)
        self.assertEqual(outcomes.get("ingested"), 1)

    def test_permanent_and_transient_errors_are_distinguished(self):
        self.assertFalse(HttpError("gone", status=404).retryable)
        self.assertTrue(HttpError("busy", status=503).retryable)
        self.assertTrue(HttpError("timeout", status=None).retryable)

    def test_every_crawl_records_a_job(self):
        conn = fresh_db()
        crawl(conn, FakeTransport({FEED: (feed_xml(), "application/rss+xml")}), [FEED])
        jobs = conn.execute("SELECT stage, status FROM crawl_jobs").fetchall()
        self.assertTrue(jobs)
        self.assertTrue(all(job["status"] in ("ok", "error") for job in jobs))


class DiscoveryTest(unittest.TestCase):
    def test_queue_promotes_a_direct_feed(self):
        conn = fresh_db()
        transport = FakeTransport({FEED: (feed_xml(), "application/rss+xml")})
        DiscoveryRepo(conn).enqueue(FEED, "test")
        promoted = Crawler(conn, transport=transport).discover()
        self.assertEqual(promoted, 1)
        self.assertIsNotNone(FeedRepo(conn).get_by_url(FEED))

    def test_queue_extracts_a_feed_from_a_website(self):
        conn = fresh_db()
        page = "https://site.example.com/"
        html = (b'<html><head><link rel="alternate" type="application/rss+xml" '
                b'href="https://site.example.com/rss"></head></html>')
        transport = FakeTransport({page: (html, "text/html")})
        DiscoveryRepo(conn).enqueue(page, "test")
        Crawler(conn, transport=transport).discover()
        self.assertIsNotNone(FeedRepo(conn).get_by_url("https://site.example.com/rss"))

    def test_page_without_a_feed_is_rejected(self):
        conn = fresh_db()
        page = "https://nothing.example.com/"
        transport = FakeTransport({page: (b"<html><body>nope</body></html>", "text/html")})
        DiscoveryRepo(conn).enqueue(page, "test")
        Crawler(conn, transport=transport).discover()
        self.assertEqual(DiscoveryRepo(conn).summary().get("rejected"), 1)

    def test_known_feeds_are_not_requeued(self):
        conn = fresh_db()
        FeedRepo(conn).add(FEED)
        self.assertFalse(DiscoveryRepo(conn).enqueue(FEED, "test"))


if __name__ == "__main__":
    unittest.main()
