"""Search QA (spec §41): ranking, filters, query safety, sponsored separation."""

from __future__ import annotations

import unittest

from tests.helpers import FakeTransport, crawl, feed_xml, fresh_db

from podhunter.models import SearchFilters
from podhunter.repo.admin import SponsorRepo
from podhunter.repo.events import EventRepo
from podhunter.search.backend import build_match_query, rrf_fuse
from podhunter.search.ranking import (
    RankingWeights, apply, blend, diversify, freshness, normalize_engagement,
    normalize_relevance,
)
from podhunter.models import PodcastHit
from podhunter.search.sqlite_fts import SqliteSearchBackend


class MatchQueryTest(unittest.TestCase):
    def test_terms_are_anded(self):
        self.assertEqual(build_match_query("true crime"), '"true" AND "crime"')

    def test_quoted_phrase_survives(self):
        self.assertEqual(build_match_query('"true crime"'), '"true crime"')

    def test_operators_survive(self):
        self.assertEqual(build_match_query("rust OR zig"), '"rust" OR "zig"')
        self.assertEqual(build_match_query("crime NOT true"), '"crime" NOT "true"')

    def test_dangling_operators_are_dropped(self):
        self.assertEqual(build_match_query("OR crime OR"), '"crime"')
        self.assertEqual(build_match_query("a OR OR b"), '"a" OR "b"')

    def test_hostile_input_never_reaches_fts5_raw(self):
        # Each of these is a syntax error if passed through unescaped.
        for hostile in ('C++ (2024)', 'foo: bar', '"unbalanced', 'a^b',
                        'NEAR(x y)', '*', '){', 'AND'):
            query = build_match_query(hostile)
            self.assertTrue(query is None or '"' in query, hostile)

    def test_empty_input_returns_none(self):
        for value in ("", "   ", "!!! ???", None):
            self.assertIsNone(build_match_query(value))

    def test_prefix_mode(self):
        self.assertEqual(build_match_query("histo", prefix=True), '"histo"*')
        self.assertEqual(build_match_query("histo*"), '"histo"*')


class RankingMathTest(unittest.TestCase):
    def test_relevance_normalizes_bm25(self):
        self.assertEqual(normalize_relevance(0.0), 0.0)
        strong, weak = normalize_relevance(-20.0), normalize_relevance(-1.0)
        self.assertGreater(strong, weak)
        self.assertLessEqual(strong, 1.0)

    def test_engagement_saturates(self):
        self.assertEqual(normalize_engagement(0), 0.0)
        self.assertLess(normalize_engagement(10_000), 1.0)
        self.assertGreater(normalize_engagement(100), normalize_engagement(10))

    def test_freshness_decays_but_never_zeroes(self):
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        recent = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = (now - timedelta(days=1500)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(freshness(recent), 1.0)
        self.assertGreater(freshness(old), 0.0, "inactive shows must stay findable")
        self.assertLess(freshness(old), freshness(recent))
        self.assertGreater(freshness(None), 0.0)

    def test_relevance_outweighs_the_other_signals(self):
        """Spec §6 orders the inputs; this pins that order down."""
        weights = RankingWeights()
        self.assertGreater(weights.relevance, weights.engagement)
        self.assertGreater(weights.engagement, weights.personalization)
        self.assertGreater(weights.personalization, weights.freshness)

        strong_match = PodcastHit(1, "p1", "a", "A", relevance=1.0, popularity=0.0)
        popular_dud = PodcastHit(2, "p2", "b", "B", relevance=0.05, popularity=100_000)
        self.assertGreater(blend(strong_match), blend(popular_dud))

    def test_personalization_cannot_dominate_relevance(self):
        relevant = PodcastHit(1, "p1", "a", "A", relevance=1.0)
        personal = PodcastHit(2, "p2", "b", "B", relevance=0.1)
        self.assertGreater(blend(relevant, 0.0), blend(personal, 1.0))

    def test_sort_modes_reorder(self):
        hits = [
            PodcastHit(1, "p1", "a", "Alpha", relevance=0.9, popularity=1, trending=9),
            PodcastHit(2, "p2", "b", "Beta", relevance=0.5, popularity=99, trending=0),
        ]
        self.assertEqual(apply(list(hits), sort="relevance")[0].podcast_id, 1)
        self.assertEqual(apply(list(hits), sort="popular")[0].podcast_id, 2)
        self.assertEqual(apply(list(hits), sort="trending")[0].podcast_id, 1)
        self.assertEqual(apply(list(hits), sort="alphabetical")[0].title, "Alpha")

    def test_diversify_caps_one_network(self):
        hits = [PodcastHit(i, "p%d" % i, "s%d" % i, "T%d" % i, network="Big")
                for i in range(6)]
        self.assertEqual(len(diversify(hits, max_per_network=2)), 2)

    def test_rrf_is_the_vector_search_seam(self):
        self.assertEqual(rrf_fuse([3, 1, 2]), [3, 1, 2])
        # Agreement between two retrievers wins.
        self.assertEqual(rrf_fuse([1, 2, 3], [2, 5, 6])[0], 2)


class SearchIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db()
        routes = {}
        self.shows = [
            ("history", "Field Notes History", "Eleanor Vance", "History", "en-us"),
            ("tech", "Signal and Noise", "Dana Whitfield", "Technology", "en-us"),
            ("crime", "Casefile Archive", "Jonah Pike", "True Crime", "en-us"),
        ]
        for key, title, author, category, language in self.shows:
            url = "https://%s.example.com/feed.xml" % key
            routes[url] = (feed_xml(
                title=title, author=author, categories=(category,), language=language,
                link="https://%s.example.com" % key,
                owner_email="%s@example.com" % key,
                episodes=[
                    {"guid": "%s-1" % key, "title": "%s deep dive" % category,
                     "days_ago": 3, "duration": 3600},
                    {"guid": "%s-2" % key, "title": "A shorter %s episode" % key,
                     "days_ago": 10, "duration": 900},
                ],
            ), "application/rss+xml")
        crawl(self.conn, FakeTransport(routes), list(routes))
        self.backend = SqliteSearchBackend(self.conn)

    def search(self, query, **kwargs):
        return self.backend.search_podcasts(query, SearchFilters(**kwargs), 20, 0)

    def test_finds_by_title(self):
        hits, total = self.search("Signal")
        self.assertEqual(total, 1)
        self.assertEqual(hits[0].title, "Signal and Noise")

    def test_finds_by_author(self):
        hits, _ = self.search("Eleanor")
        self.assertEqual(hits[0].author, "Eleanor Vance")

    def test_finds_by_category(self):
        hits, _ = self.search("True Crime")
        self.assertTrue(any(hit.title == "Casefile Archive" for hit in hits))

    def test_finds_by_description_not_just_title(self):
        hits, total = self.search("every week")
        self.assertGreater(total, 0, "descriptions must be searchable (spec §5)")

    def test_stemming_matches_word_forms(self):
        # The porter tokenizer folds inflections: a search for "showing" or
        # "shows" reaches a description that says "show". (It does not strip
        # "-ly", so "weekly" would not reach "week" — stemming is not magic.)
        for form in ("show", "shows", "showing"):
            self.assertGreater(self.search(form)[1], 0, form)

    def test_empty_query_browses_by_popularity(self):
        hits, total = self.search("")
        self.assertEqual(total, 3)
        self.assertEqual(len(hits), 3)

    def test_hostile_query_returns_empty_not_error(self):
        hits, total = self.search('")(*&^')
        self.assertEqual((hits, total), ([], 0))

    def test_episode_search(self):
        hits, total = self.backend.search_episodes("deep dive", SearchFilters(), 20, 0)
        self.assertEqual(total, 3)
        self.assertTrue(all("deep dive" in hit.title.lower() for hit in hits))

    def test_category_filter(self):
        _, total = self.search("", category="history")
        self.assertEqual(total, 1)

    def test_creator_filter(self):
        _, total = self.search("", creator="Jonah")
        self.assertEqual(total, 1)

    def test_language_filter(self):
        self.assertEqual(self.search("", language="en")[1], 3)
        self.assertEqual(self.search("", language="fr")[1], 0)

    def test_duration_filter_on_episodes(self):
        _, long_total = self.backend.search_episodes(
            "", SearchFilters(min_duration_s=1800), 20, 0)
        _, short_total = self.backend.search_episodes(
            "", SearchFilters(max_duration_s=1800), 20, 0)
        self.assertEqual(long_total, 3)
        self.assertEqual(short_total, 3)

    def test_cadence_filter(self):
        # Two episodes seven days apart is not enough to establish cadence.
        _, total = self.search("", cadence="daily")
        self.assertEqual(total, 0)

    def test_platform_filter(self):
        _, total = self.search("", platform="rss")
        self.assertEqual(total, 3, "every ingested show has an rss platform link")
        self.assertEqual(self.search("", platform="pocketcasts")[1], 0)

    def test_explicit_filter(self):
        self.assertEqual(self.search("", explicit=False)[1], 3)
        self.assertEqual(self.search("", explicit=True)[1], 0)

    def test_published_after_filter(self):
        from datetime import datetime, timedelta, timezone

        future = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
        self.assertEqual(self.search("", published_after=future)[1], 0)

    def test_filters_compose(self):
        _, total = self.search("", category="history", creator="Eleanor", language="en")
        self.assertEqual(total, 1)

    def test_merged_podcasts_disappear_from_search(self):
        from podhunter.repo.podcasts import PodcastRepo

        rows = self.conn.execute("SELECT id FROM podcasts ORDER BY id").fetchall()
        PodcastRepo(self.conn).merge(int(rows[0]["id"]), int(rows[1]["id"]))
        self.assertEqual(self.search("")[1], 2)

    def test_reindex_rebuilds_from_canonical_tables(self):
        with self.conn:
            self.conn.execute("DELETE FROM podcast_search_doc")
        self.assertEqual(self.search("Signal")[1], 0)
        self.backend.rebuild()
        self.assertEqual(self.search("Signal")[1], 1)

    def test_search_index_follows_a_title_edit(self):
        from podhunter.repo.podcasts import PodcastRepo

        podcast_id = self.search("Signal")[0][0].podcast_id
        PodcastRepo(self.conn).upsert_current(podcast_id, {"title": "Renamed Entirely"},
                                              source="admin")
        self.backend.index_podcast(podcast_id)
        self.assertEqual(self.search("Renamed")[1], 1)
        self.assertEqual(self.search("Signal")[1], 0)


class SponsoredSeparationTest(unittest.TestCase):
    """Spec §29: paid placement must never touch organic ranking."""

    def setUp(self):
        self.conn = fresh_db()
        routes = {
            "https://a.example.com/feed.xml": (
                feed_xml(title="Relevant Show About Boats", owner_email="a@x.com",
                         link="https://a.example.com"), "application/rss+xml"),
            "https://b.example.com/feed.xml": (
                feed_xml(title="Unrelated Cooking Hour", owner_email="b@x.com",
                         link="https://b.example.com"), "application/rss+xml"),
        }
        crawl(self.conn, FakeTransport(routes), list(routes))
        self.backend = SqliteSearchBackend(self.conn)
        self.sponsors = SponsorRepo(self.conn)

    def test_campaign_does_not_change_organic_order(self):
        before = [hit.podcast_id for hit in
                  self.backend.search_podcasts("boats", SearchFilters(), 20, 0)[0]]

        cooking_id = int(self.conn.execute(
            "SELECT podcast_id FROM podcast_current WHERE title LIKE 'Unrelated%'"
        ).fetchone()["podcast_id"])
        campaign_id = self.sponsors.create(cooking_id, "Buy the top spot",
                                           placement="search", target_query="boats")
        self.sponsors.set_status(campaign_id, "active", approver_id=None)

        after = [hit.podcast_id for hit in
                 self.backend.search_podcasts("boats", SearchFilters(), 20, 0)[0]]
        self.assertEqual(before, after, "sponsorship must not move organic results")

    def test_sponsored_slot_is_fetched_separately(self):
        podcast_id = int(self.conn.execute(
            "SELECT podcast_id FROM podcast_current LIMIT 1").fetchone()["podcast_id"])
        campaign_id = self.sponsors.create(podcast_id, "Campaign", placement="search",
                                           target_query="boats")
        self.assertEqual(self.sponsors.active_for("search", query="boats"), [],
                         "a pending campaign must not serve")

        self.sponsors.set_status(campaign_id, "active")
        self.assertEqual(len(self.sponsors.active_for("search", query="boats")), 1)
        self.assertEqual(self.sponsors.active_for("search", query="knitting"), [],
                         "targeting must be respected")

    def test_impressions_and_clicks_are_tracked(self):
        podcast_id = int(self.conn.execute(
            "SELECT podcast_id FROM podcast_current LIMIT 1").fetchone()["podcast_id"])
        campaign_id = self.sponsors.create(podcast_id, "C", placement="home")
        self.sponsors.record_impression(campaign_id)
        self.sponsors.record_click(campaign_id)
        row = self.conn.execute(
            "SELECT impressions, clicks FROM sponsored_campaigns WHERE id = ?",
            (campaign_id,)).fetchone()
        self.assertEqual((row["impressions"], row["clicks"]), (1, 1))


class ScaleSmokeTest(unittest.TestCase):
    def test_search_stays_fast_with_many_rows(self):
        """Not a benchmark -- a guard against an accidental O(n) scan."""
        import time

        conn = fresh_db()
        from podhunter.repo.podcasts import PodcastRepo

        podcasts = PodcastRepo(conn)
        backend = SqliteSearchBackend(conn)
        for index in range(400):
            podcast_id = podcasts.create("Show Number %d" % index)
            podcasts.upsert_current(podcast_id, {
                "title": "Show Number %d" % index,
                "description": "A programme about subject %d and adjacent matters." % index,
                "author": "Host %d" % (index % 40),
            })
            podcasts.set_status(podcast_id, "active")
            backend.index_podcast(podcast_id)

        started = time.perf_counter()
        hits, total = backend.search_podcasts("subject", SearchFilters(), 20, 0)
        elapsed = time.perf_counter() - started

        self.assertEqual(total, 400)
        self.assertEqual(len(hits), 20)
        self.assertLess(elapsed, 1.0, "400-row search should be far under a second")


if __name__ == "__main__":
    unittest.main()
