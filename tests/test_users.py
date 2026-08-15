"""Account, personalization and moderation QA (spec §41)."""

from __future__ import annotations

import unittest

from tests.helpers import FakeTransport, crawl, feed_xml, fresh_db

from podhunter.db import utc_ts
from podhunter.notifications import fan_out_new_episodes
from podhunter.recommend.engine import Recommender
from podhunter.repo.admin import ClaimRepo, ModerationRepo
from podhunter.repo.events import EventRepo
from podhunter.repo.podcasts import PodcastRepo
from podhunter.repo.users import UserRepo


def seed_podcasts(conn, count=4, category="Technology"):
    routes = {}
    for index in range(count):
        url = "https://show%d.example.com/feed.xml" % index
        routes[url] = (feed_xml(
            title="Show Number %d" % index, author="Host %d" % index,
            categories=(category,), link="https://show%d.example.com" % index,
            owner_email="host%d@example.com" % index,
            episodes=[{"guid": "s%d-e%d" % (index, n), "title": "Episode %d" % n,
                       "days_ago": 3 + n * 7} for n in range(3)],
        ), "application/rss+xml")
    crawl(conn, FakeTransport(routes), list(routes))
    return [int(row["id"]) for row in
            conn.execute("SELECT id FROM podcasts ORDER BY id").fetchall()]


class AccountTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db()
        self.users = UserRepo(self.conn)
        self.user_id = self.users.create("a@example.com", "password123", "Ana")

    def test_password_is_hashed_not_stored(self):
        row = self.conn.execute("SELECT password_hash FROM users").fetchone()
        self.assertNotIn("password123", row["password_hash"])
        self.assertIsNotNone(self.users.verify("a@example.com", "password123"))
        self.assertIsNone(self.users.verify("a@example.com", "wrong"))

    def test_email_is_case_insensitive(self):
        self.assertIsNotNone(self.users.verify("A@EXAMPLE.COM", "password123"))

    def test_suspended_user_cannot_sign_in(self):
        self.users.update_settings(self.user_id, status="suspended")
        self.assertIsNone(self.users.verify("a@example.com", "password123"))

    def test_session_round_trip(self):
        token = self.users.create_session(self.user_id)
        self.assertEqual(int(self.users.user_for_session(token)["id"]), self.user_id)
        self.users.destroy_session(token)
        self.assertIsNone(self.users.user_for_session(token))

    def test_expired_sessions_are_rejected_and_purged(self):
        token = self.users.create_session(self.user_id, days=30)
        with self.conn:
            self.conn.execute(
                "UPDATE sessions SET expires_at = '2000-01-01T00:00:00Z' WHERE token = ?",
                (token,))
        self.assertIsNone(self.users.user_for_session(token))
        self.assertEqual(self.users.purge_expired_sessions(), 1)

    def test_unknown_session_is_rejected(self):
        self.assertIsNone(self.users.user_for_session("made-up-token"))
        self.assertIsNone(self.users.user_for_session(None))

    def test_account_deletion_removes_everything(self):
        podcast_ids = seed_podcasts(self.conn, 1)
        self.users.follow(self.user_id, podcast_ids[0])
        self.users.save(self.user_id, podcast_id=podcast_ids[0])
        self.users.upsert_review(self.user_id, 5, podcast_id=podcast_ids[0])
        EventRepo(self.conn).record("podcast_view", self.user_id, podcast_id=podcast_ids[0])
        self.users.create_session(self.user_id)

        self.users.delete(self.user_id)

        for table in ("follows", "saves", "reviews", "events", "sessions",
                      "user_interests", "notifications"):
            count = self.conn.execute(
                "SELECT COUNT(*) FROM %s WHERE user_id = ?" % table, (self.user_id,)
            ).fetchone()[0]
            self.assertEqual(count, 0, "%s should be cascaded away" % table)

    def test_history_can_be_cleared_without_deleting_the_account(self):
        podcast_ids = seed_podcasts(self.conn, 1)
        events = EventRepo(self.conn)
        for _ in range(5):
            events.record("podcast_view", self.user_id, podcast_id=podcast_ids[0])
        self.assertEqual(self.users.clear_history(self.user_id), 5)
        self.assertIsNotNone(self.users.get(self.user_id))


class SaveFollowTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db()
        self.users = UserRepo(self.conn)
        self.user_id = self.users.create("b@example.com", "password123")
        self.podcast_ids = seed_podcasts(self.conn, 2)

    def test_save_and_follow_are_independent(self):
        """Spec §17: a bookmark and a subscription are different things."""
        self.users.save(self.user_id, podcast_id=self.podcast_ids[0])
        self.assertTrue(self.users.is_saved(self.user_id, podcast_id=self.podcast_ids[0]))
        self.assertFalse(self.users.is_following(self.user_id, self.podcast_ids[0]))

        self.users.follow(self.user_id, self.podcast_ids[1])
        self.assertTrue(self.users.is_following(self.user_id, self.podcast_ids[1]))
        self.assertFalse(self.users.is_saved(self.user_id, podcast_id=self.podcast_ids[1]))

    def test_saving_twice_is_idempotent(self):
        self.assertTrue(self.users.save(self.user_id, podcast_id=self.podcast_ids[0]))
        self.assertFalse(self.users.save(self.user_id, podcast_id=self.podcast_ids[0]))
        self.assertEqual(len(self.users.saved_podcasts(self.user_id)), 1)

    def test_saving_an_episode_is_separate_from_the_podcast(self):
        episode_id = int(self.conn.execute("SELECT id FROM episodes LIMIT 1").fetchone()["id"])
        self.users.save(self.user_id, episode_id=episode_id)
        self.assertEqual(len(self.users.saved_episodes(self.user_id)), 1)
        self.assertEqual(len(self.users.saved_podcasts(self.user_id)), 0)

    def test_unfollow_removes_it(self):
        self.users.follow(self.user_id, self.podcast_ids[0])
        self.users.unfollow(self.user_id, self.podcast_ids[0])
        self.assertFalse(self.users.is_following(self.user_id, self.podcast_ids[0]))


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db()
        self.users = UserRepo(self.conn)
        self.user_id = self.users.create("c@example.com", "password123")
        self.podcast_ids = seed_podcasts(self.conn, 1)

    def test_one_review_per_user_per_podcast(self):
        """Spec §24: a second review replaces the first, it does not stack."""
        self.users.upsert_review(self.user_id, 5, podcast_id=self.podcast_ids[0], body="Great")
        self.users.upsert_review(self.user_id, 2, podcast_id=self.podcast_ids[0], body="Changed")
        reviews = self.users.reviews_for(podcast_id=self.podcast_ids[0])
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["rating"], 2)
        self.assertEqual(reviews[0]["body"], "Changed")

    def test_rating_bounds_are_enforced(self):
        for bad in (0, 6, -1, 99):
            with self.assertRaises(ValueError):
                self.users.upsert_review(self.user_id, bad, podcast_id=self.podcast_ids[0])

    def test_review_needs_a_target(self):
        with self.assertRaises(ValueError):
            self.users.upsert_review(self.user_id, 5)

    def test_aggregate_updates_on_write_and_delete(self):
        other_id = self.users.create("d@example.com", "password123")
        self.users.upsert_review(self.user_id, 5, podcast_id=self.podcast_ids[0])
        self.users.upsert_review(other_id, 3, podcast_id=self.podcast_ids[0])

        row = self.conn.execute(
            "SELECT rating_avg, review_count FROM podcast_metrics WHERE podcast_id = ?",
            (self.podcast_ids[0],)).fetchone()
        self.assertEqual(row["review_count"], 2)
        self.assertAlmostEqual(row["rating_avg"], 4.0)

        review_id = int(self.users.my_review(
            self.user_id, podcast_id=self.podcast_ids[0])["id"])
        self.users.delete_review(self.user_id, review_id)
        row = self.conn.execute(
            "SELECT rating_avg, review_count FROM podcast_metrics WHERE podcast_id = ?",
            (self.podcast_ids[0],)).fetchone()
        self.assertEqual(row["review_count"], 1)
        self.assertAlmostEqual(row["rating_avg"], 3.0)

    def test_users_cannot_delete_other_peoples_reviews(self):
        other_id = self.users.create("e@example.com", "password123")
        self.users.upsert_review(other_id, 5, podcast_id=self.podcast_ids[0])
        review_id = int(self.users.my_review(other_id, podcast_id=self.podcast_ids[0])["id"])
        self.assertFalse(self.users.delete_review(self.user_id, review_id))
        self.assertEqual(len(self.users.reviews_for(podcast_id=self.podcast_ids[0])), 1)

    def test_hidden_reviews_leave_the_public_list_and_the_average(self):
        self.users.upsert_review(self.user_id, 1, podcast_id=self.podcast_ids[0])
        review_id = int(self.users.my_review(
            self.user_id, podcast_id=self.podcast_ids[0])["id"])
        ModerationRepo(self.conn).set_review_status(review_id, "hidden")
        self.users.refresh_rating(podcast_id=self.podcast_ids[0])

        self.assertEqual(self.users.reviews_for(podcast_id=self.podcast_ids[0]), [])
        row = self.conn.execute(
            "SELECT review_count FROM podcast_metrics WHERE podcast_id = ?",
            (self.podcast_ids[0],)).fetchone()
        self.assertEqual(row["review_count"], 0)


class PersonalizationTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db()
        self.users = UserRepo(self.conn)
        self.events = EventRepo(self.conn)
        self.recommender = Recommender(self.conn)
        self.user_id = self.users.create("f@example.com", "password123")
        self.podcast_ids = seed_podcasts(self.conn, 4)

    def test_interests_provide_a_cold_start(self):
        category_id = int(self.conn.execute(
            "SELECT id FROM categories WHERE slug = 'technology'").fetchone()["id"])
        self.users.set_interests(self.user_id, [category_id])
        profile = self.recommender.build_profile(self.user_id)
        self.assertIn(category_id, profile.category_scores)
        self.assertTrue(self.recommender.for_you(profile, limit=4))

    def test_behaviour_eventually_outweighs_stated_interests(self):
        """Spec §19: what you do beats what you said."""
        category_id = int(self.conn.execute(
            "SELECT id FROM categories WHERE slug = 'comedy'").fetchone()["id"])
        self.users.set_interests(self.user_id, [category_id])

        target = self.podcast_ids[2]
        for _ in range(12):
            self.events.record("podcast_view", self.user_id, podcast_id=target)
        self.events.record("follow", self.user_id, podcast_id=target)

        profile = self.recommender.build_profile(self.user_id)
        scores = self.recommender.affinity(profile, self.podcast_ids)
        self.assertEqual(max(scores, key=scores.get), target)

    def test_signals_decay_with_age(self):
        recent, old = self.podcast_ids[0], self.podcast_ids[1]
        now = utc_ts()
        with self.conn:
            self.conn.execute(
                "INSERT INTO events (user_id, kind, podcast_id, weight, created_at, created_ts) "
                "VALUES (?, 'podcast_view', ?, 5.0, '2024-01-01T00:00:00Z', ?)",
                (self.user_id, recent, now - 86400))
            self.conn.execute(
                "INSERT INTO events (user_id, kind, podcast_id, weight, created_at, created_ts) "
                "VALUES (?, 'podcast_view', ?, 5.0, '2023-01-01T00:00:00Z', ?)",
                (self.user_id, old, now - 300 * 86400))

        profile = self.recommender.build_profile(self.user_id)
        self.assertGreater(profile.podcast_scores[recent], profile.podcast_scores[old] * 5)

    def test_not_interested_suppresses_a_podcast(self):
        """Spec §20: negative feedback is a hard suppression, not a nudge."""
        target = self.podcast_ids[0]
        for _ in range(5):
            self.events.record("podcast_view", self.user_id, podcast_id=target)
        self.users.add_feedback(self.user_id, "not_interested", podcast_id=target)

        profile = self.recommender.build_profile(self.user_id)
        self.assertEqual(self.recommender.affinity(profile, [target])[target], -1.0)
        self.assertNotIn(target, self.recommender.for_you(profile, limit=10))

    def test_hiding_a_topic_suppresses_everything_in_it(self):
        category_id = int(self.conn.execute(
            "SELECT id FROM categories WHERE slug = 'technology'").fetchone()["id"])
        self.users.add_feedback(self.user_id, "hide_topic", category_id=category_id)
        profile = self.recommender.build_profile(self.user_id)
        scores = self.recommender.affinity(profile, self.podcast_ids)
        self.assertTrue(all(value == -1.0 for value in scores.values()))

    def test_feedback_can_be_undone(self):
        target = self.podcast_ids[0]
        self.users.add_feedback(self.user_id, "not_interested", podcast_id=target)
        feedback_id = int(self.users.feedback(self.user_id)[0]["id"])
        self.users.remove_feedback(self.user_id, feedback_id)
        self.assertEqual(self.users.feedback(self.user_id), [])

    def test_opting_out_of_personalization_ignores_all_signals(self):
        """Spec §41: opt-out must actually opt out."""
        for _ in range(10):
            self.events.record("podcast_view", self.user_id, podcast_id=self.podcast_ids[0])
        self.assertFalse(self.recommender.build_profile(self.user_id).is_empty)

        self.users.update_settings(self.user_id, personalization_enabled=0)
        profile = self.recommender.build_profile(self.user_id)
        self.assertTrue(profile.is_empty)
        self.assertEqual(self.recommender.affinity(profile, self.podcast_ids), {})

    def test_anonymous_sessions_get_recommendations_without_an_account(self):
        for _ in range(6):
            self.events.record("podcast_view", anon_id="anon_1",
                               podcast_id=self.podcast_ids[1])
        profile = self.recommender.build_profile(None, "anon_1")
        self.assertFalse(profile.is_empty)
        self.assertGreater(profile.podcast_scores[self.podcast_ids[1]], 0)

    def test_followed_shows_are_excluded_from_discovery(self):
        for podcast_id in self.podcast_ids:
            self.users.follow(self.user_id, podcast_id)
        profile = self.recommender.build_profile(self.user_id)
        self.assertEqual(self.recommender.for_you(profile, limit=10), [])

    def test_similar_podcasts_uses_categories_and_co_engagement(self):
        similar = self.recommender.similar_podcasts(self.podcast_ids[0], limit=5)
        self.assertTrue(similar)
        self.assertNotIn(self.podcast_ids[0], similar)

    def test_home_shelves_work_for_an_anonymous_visitor(self):
        EventRepo(self.conn).recompute_metrics()
        shelves = self.recommender.home_shelves(None, "anon_new")
        self.assertTrue(shelves)
        self.assertTrue(all(shelf.items for shelf in shelves))


class PopularityTrendingTest(unittest.TestCase):
    """Spec §23: popular and trending must be different measurements."""

    def setUp(self):
        self.conn = fresh_db()
        self.events = EventRepo(self.conn)
        self.podcast_ids = seed_podcasts(self.conn, 3)

    def _insert(self, podcast_id, count, days_ago, kind="podcast_view"):
        now = utc_ts()
        with self.conn:
            self.conn.executemany(
                "INSERT INTO events (anon_id, kind, podcast_id, weight, created_at, created_ts) "
                "VALUES ('a', ?, ?, 1.5, '2024-01-01T00:00:00Z', ?)",
                [(kind, podcast_id, now - int(days_ago * 86400)) for _ in range(count)],
            )

    def test_big_but_flat_is_popular_not_trending(self):
        established, newcomer = self.podcast_ids[0], self.podcast_ids[1]
        # Established: a lot of activity spread evenly over four weeks.
        for day in range(1, 28):
            self._insert(established, 8, day)
        # Newcomer: far less overall, but all of it in the last few days.
        self._insert(newcomer, 24, 2)

        self.events.recompute_metrics()
        rows = {int(r["podcast_id"]): r for r in
                self.conn.execute("SELECT * FROM podcast_metrics")}

        self.assertGreater(rows[established]["popularity"], rows[newcomer]["popularity"])
        self.assertGreater(rows[newcomer]["trending"], rows[established]["trending"],
                           "a show accelerating should out-trend a bigger flat one")

    def test_trending_needs_a_floor_of_real_activity(self):
        quiet = self.podcast_ids[2]
        self._insert(quiet, 1, 1)
        self.events.recompute_metrics()
        row = self.conn.execute(
            "SELECT trending FROM podcast_metrics WHERE podcast_id = ?", (quiet,)).fetchone()
        self.assertEqual(row["trending"], 0.0, "two clicks is not a trend")

    def test_saves_and_follows_come_from_state_not_the_event_log(self):
        users = UserRepo(self.conn)
        user_id = users.create("g@example.com", "password123")
        target = self.podcast_ids[0]

        users.follow(user_id, target)
        self.events.record("follow", user_id, podcast_id=target)
        users.unfollow(user_id, target)

        self.events.recompute_metrics()
        row = self.conn.execute(
            "SELECT follows_total FROM podcast_metrics WHERE podcast_id = ?",
            (target,)).fetchone()
        self.assertEqual(row["follows_total"], 0,
                         "an undone follow must not keep counting")

    def test_metrics_are_a_rebuildable_cache(self):
        self._insert(self.podcast_ids[0], 20, 3)
        self.events.recompute_metrics()
        first = self.conn.execute(
            "SELECT popularity FROM podcast_metrics WHERE podcast_id = ?",
            (self.podcast_ids[0],)).fetchone()["popularity"]

        with self.conn:
            self.conn.execute("DELETE FROM podcast_metrics")
        self.events.recompute_metrics()
        second = self.conn.execute(
            "SELECT popularity FROM podcast_metrics WHERE podcast_id = ?",
            (self.podcast_ids[0],)).fetchone()["popularity"]
        self.assertAlmostEqual(first, second)

    def test_unknown_event_kinds_are_ignored(self):
        self.events.record("definitely_not_a_real_kind", None, "anon",
                           podcast_id=self.podcast_ids[0])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)


class ClaimTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db()
        self.users = UserRepo(self.conn)
        self.claims = ClaimRepo(self.conn)
        self.owner_id = self.users.create("owner@example.com", "password123")
        self.stranger_id = self.users.create("stranger@example.com", "password123")
        self.admin_id = self.users.create("admin@example.com", "password123", role="admin")
        self.podcast_ids = seed_podcasts(self.conn, 1)

    def test_claim_starts_pending_and_grants_nothing(self):
        self.claims.create(self.podcast_ids[0], self.owner_id, method="rss_owner_email")
        self.assertFalse(self.claims.owns(self.owner_id, self.podcast_ids[0]))
        self.assertEqual(len(self.claims.pending()), 1)

    def test_approval_grants_ownership(self):
        claim_id = self.claims.create(self.podcast_ids[0], self.owner_id)
        self.claims.decide(claim_id, True, self.admin_id, note="verified by email")
        self.assertTrue(self.claims.owns(self.owner_id, self.podcast_ids[0]))
        self.assertEqual(len(self.claims.owned_podcasts(self.owner_id)), 1)

    def test_rejection_grants_nothing(self):
        claim_id = self.claims.create(self.podcast_ids[0], self.owner_id)
        self.claims.decide(claim_id, False, self.admin_id)
        self.assertFalse(self.claims.owns(self.owner_id, self.podcast_ids[0]))

    def test_unrelated_user_never_owns_a_podcast(self):
        claim_id = self.claims.create(self.podcast_ids[0], self.owner_id)
        self.claims.decide(claim_id, True, self.admin_id)
        self.assertFalse(self.claims.owns(self.stranger_id, self.podcast_ids[0]))

    def test_duplicate_claims_collapse(self):
        first = self.claims.create(self.podcast_ids[0], self.owner_id)
        second = self.claims.create(self.podcast_ids[0], self.owner_id)
        self.assertEqual(first, second)

    def test_creator_edits_to_canonical_fields_queue_for_review(self):
        """Spec §28: RSS stays canonical; creator edits are proposals."""
        submission_id = self.claims.submit_metadata(
            self.podcast_ids[0], self.owner_id, "title", "A Better Title")
        self.assertEqual(len(self.claims.pending_submissions()), 1)

        before = PodcastRepo(self.conn).get(self.podcast_ids[0])["title"]
        self.claims.decide_submission(submission_id, True, self.admin_id)
        after = PodcastRepo(self.conn).get(self.podcast_ids[0])["title"]
        self.assertEqual(before, after, "approval records a decision, it does not "
                                        "silently overwrite canonical metadata")


class ModerationTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db()
        self.moderation = ModerationRepo(self.conn)
        self.users = UserRepo(self.conn)
        self.admin_id = self.users.create("admin@example.com", "password123", role="admin")
        self.podcast_ids = seed_podcasts(self.conn, 1)

    def test_anonymous_users_can_report(self):
        report_id = self.moderation.add_report("spam", "looks generated",
                                               podcast_id=self.podcast_ids[0])
        self.assertTrue(report_id)
        self.assertEqual(len(self.moderation.reports("open")), 1)

    def test_resolving_a_report_closes_it(self):
        report_id = self.moderation.add_report("broken_link", podcast_id=self.podcast_ids[0])
        self.moderation.resolve_report(report_id, self.admin_id, "fixed the link")
        self.assertEqual(self.moderation.reports("open"), [])

    def test_open_counts_drive_the_admin_badges(self):
        self.moderation.add_report("spam", podcast_id=self.podcast_ids[0])
        counts = self.moderation.open_counts()
        self.assertEqual(counts["reports"], 1)
        self.assertIn("claims", counts)
        self.assertIn("duplicates", counts)


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db()
        self.podcasts = PodcastRepo(self.conn)
        self.users = UserRepo(self.conn)
        self.user_id = self.users.create("h@example.com", "password123")
        self.podcast_ids = seed_podcasts(self.conn, 2)

    def test_merge_moves_relationships_and_keeps_the_old_row(self):
        source, target = self.podcast_ids
        self.users.follow(self.user_id, source)
        self.users.save(self.user_id, podcast_id=source)

        self.podcasts.merge(source, target)

        self.assertTrue(self.users.is_following(self.user_id, target))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM episodes WHERE podcast_id = ?",
                              (target,)).fetchone()[0], 6)
        row = self.conn.execute("SELECT merged_into, status FROM podcasts WHERE id = ?",
                                (source,)).fetchone()
        self.assertEqual(int(row["merged_into"]), target)
        self.assertEqual(row["status"], "merged")

    def test_old_links_still_resolve_after_a_merge(self):
        source, target = self.podcast_ids
        self.podcasts.merge(source, target)
        resolved = self.podcasts.get(source)
        self.assertEqual(int(resolved["id"]), target)

    def test_merge_is_reversible(self):
        source, target = self.podcast_ids
        self.podcasts.merge(source, target)
        self.podcasts.split(source)
        row = self.conn.execute("SELECT merged_into, status FROM podcasts WHERE id = ?",
                                (source,)).fetchone()
        self.assertIsNone(row["merged_into"])
        self.assertEqual(row["status"], "active")

    def test_cannot_merge_into_itself(self):
        with self.assertRaises(ValueError):
            self.podcasts.merge(self.podcast_ids[0], self.podcast_ids[0])

    def test_split_requires_a_merge(self):
        with self.assertRaises(ValueError):
            self.podcasts.split(self.podcast_ids[0])


class NotificationTest(unittest.TestCase):
    def setUp(self):
        self.conn = fresh_db()
        self.users = UserRepo(self.conn)
        self.user_id = self.users.create("i@example.com", "password123")
        self.podcast_ids = seed_podcasts(self.conn, 1)
        self.users.follow(self.user_id, self.podcast_ids[0])

    def test_first_pass_sets_a_watermark_without_shouting(self):
        """Following a show with a back catalogue must not fire 50 alerts."""
        self.assertEqual(fan_out_new_episodes(self.conn), 0)
        self.assertEqual(self.users.notifications(self.user_id), [])
        row = self.conn.execute(
            "SELECT last_notified_episode_id FROM follows WHERE user_id = ?",
            (self.user_id,)).fetchone()
        self.assertIsNotNone(row["last_notified_episode_id"])

    def test_new_episode_produces_one_notification(self):
        fan_out_new_episodes(self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO episodes (public_id, podcast_id, guid, title, published_ts, "
                "availability, first_seen_at, last_seen_at, item_hash) "
                "VALUES ('ep_new', ?, 'brand-new', 'Brand new episode', 9999999999, "
                "'available', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'h')",
                (self.podcast_ids[0],))

        self.assertEqual(fan_out_new_episodes(self.conn), 1)
        notifications = self.users.notifications(self.user_id)
        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0]["body"], "Brand new episode")

    def test_no_repeat_notifications(self):
        fan_out_new_episodes(self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO episodes (public_id, podcast_id, guid, title, published_ts, "
                "availability, first_seen_at, last_seen_at, item_hash) "
                "VALUES ('ep_new2', ?, 'new-2', 'New', 9999999999, 'available', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'h')",
                (self.podcast_ids[0],))
        fan_out_new_episodes(self.conn)
        self.assertEqual(fan_out_new_episodes(self.conn), 0)
        self.assertEqual(self.users.unread_count(self.user_id), 1)

    def test_opting_out_stops_notifications(self):
        self.users.update_settings(self.user_id, notify_new_episodes=0)
        self.assertEqual(fan_out_new_episodes(self.conn), 0)


if __name__ == "__main__":
    unittest.main()
