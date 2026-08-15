"""Web QA (spec §41): access control, anonymous browsing, security, rendering."""

from __future__ import annotations

import os
import unittest

from tests.helpers import FakeTransport, crawl, feed_xml

from podhunter.config import Config
from podhunter.db import connect
from podhunter.recommend.engine import Recommender
from podhunter.repo.events import EventRepo
from podhunter.repo.users import UserRepo
from podhunter.web import create_app


def build_app(tmpdir):
    """A populated app. Runs on Postgres too when PODHUNTER_TEST_DSN is set."""
    dsn = os.environ.get("PODHUNTER_TEST_DSN")
    if dsn:
        # Each test class builds its own fixture, so start from empty -- the
        # Postgres database is shared across the whole run.
        from tests.helpers import _fresh_postgres

        db_path = dsn
        conn = _fresh_postgres(dsn)
    else:
        db_path = str(tmpdir / "web.db")
        conn = connect(db_path)
    routes = {}
    for index, (title, author, category) in enumerate([
        ("Field Notes History", "Eleanor Vance", "History"),
        ("Signal and Noise", "Dana Whitfield", "Technology"),
        ("Casefile Archive", "Jonah Pike", "True Crime"),
    ]):
        url = "https://show%d.example.com/feed.xml" % index
        routes[url] = (feed_xml(
            title=title, author=author, categories=(category,),
            link="https://show%d.example.com" % index,
            owner_email="host%d@example.com" % index,
            episodes=[{"guid": "s%d-e%d" % (index, n), "title": "Episode %d about things" % n,
                       "days_ago": 2 + n * 7} for n in range(3)],
        ), "application/rss+xml")
    crawl(conn, FakeTransport(routes), list(routes))
    EventRepo(conn).recompute_metrics()

    users = UserRepo(conn)
    users.create("user@example.com", "password123", "Reader")
    users.create("admin@example.com", "password123", "Boss", role="admin")
    if not dsn:
        conn.close()

    config = Config()
    config.db_path = db_path
    app = create_app(config=config, db_path=db_path)
    app.config["TESTING"] = True
    return app, db_path


class WebTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile
        from pathlib import Path

        cls._tmp = tempfile.TemporaryDirectory()
        cls.app, cls.db_path = build_app(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def client(self, email=None, password="password123"):
        client = self.app.test_client()
        if email:
            response = client.post("/login", data={"email": email, "password": password})
            self.assertEqual(response.status_code, 302, "login should redirect")
        return client


class AnonymousAccessTest(WebTestCase):
    """Spec §16: no account required to search or browse."""

    def test_public_pages_render(self):
        client = self.client()
        for path in ("/", "/search", "/search?q=history", "/charts/popular",
                     "/charts/trending", "/login", "/register"):
            self.assertEqual(client.get(path).status_code, 200, path)

    def test_search_finds_content_without_signing_in(self):
        body = self.client().get("/search?q=Signal").get_data(as_text=True)
        self.assertIn("Signal and Noise", body)

    def test_podcast_and_episode_pages_are_public(self):
        client = self.client()
        slug = _one(self.db_path, "SELECT slug FROM podcasts LIMIT 1")
        public_id = _one(self.db_path, "SELECT public_id FROM episodes LIMIT 1")
        self.assertEqual(client.get("/podcast/%s" % slug).status_code, 200)
        self.assertEqual(client.get("/episode/%s" % public_id).status_code, 200)

    def test_missing_pages_return_404(self):
        client = self.client()
        self.assertEqual(client.get("/podcast/nope").status_code, 404)
        self.assertEqual(client.get("/episode/nope").status_code, 404)
        self.assertEqual(client.get("/charts/invented").status_code, 404)

    def test_anonymous_visitor_gets_a_home_page_with_shelves(self):
        body = self.client().get("/").get_data(as_text=True)
        self.assertIn("Find the podcast", body)
        self.assertNotIn("Nothing indexed yet", body)

    def test_anonymous_actions_are_refused_not_crashed(self):
        client = self.client()
        for endpoint in ("/api/save", "/api/follow", "/api/feedback"):
            response = client.post(endpoint, json={"podcast_id": 1})
            self.assertEqual(response.status_code, 401, endpoint)
            self.assertFalse(response.get_json()["ok"])


class AuthTest(WebTestCase):
    def test_login_and_logout(self):
        client = self.client("user@example.com")
        self.assertEqual(client.get("/library").status_code, 200)
        client.post("/logout")
        self.assertEqual(client.get("/library").status_code, 302)

    def test_bad_password_is_rejected(self):
        client = self.app.test_client()
        response = client.post("/login", data={"email": "user@example.com",
                                               "password": "wrong"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("incorrect", response.get_data(as_text=True))

    def test_registration_validates_input(self):
        client = self.app.test_client()
        short = client.post("/register", data={"email": "new@example.com",
                                               "password": "short"})
        self.assertIn("at least 8", short.get_data(as_text=True))

        duplicate = client.post("/register", data={"email": "user@example.com",
                                                   "password": "password123"})
        self.assertIn("already registered", duplicate.get_data(as_text=True))

    def test_protected_pages_redirect_when_signed_out(self):
        client = self.app.test_client()
        for path in ("/library", "/settings", "/notifications", "/onboarding"):
            self.assertEqual(client.get(path).status_code, 302, path)

    def test_login_redirect_target_must_be_local(self):
        """An open redirect on sign-in is a phishing vector."""
        client = self.app.test_client()
        response = client.post("/login?next=https://evil.example.com/",
                               data={"email": "user@example.com", "password": "password123"})
        self.assertNotIn("evil.example.com", response.headers.get("Location", ""))

    def test_session_cookie_is_httponly(self):
        client = self.app.test_client()
        response = client.post("/login", data={"email": "user@example.com",
                                               "password": "password123"})
        cookies = response.headers.getlist("Set-Cookie")
        session_cookie = [c for c in cookies if c.startswith("ph_session=")]
        self.assertTrue(session_cookie)
        self.assertIn("HttpOnly", session_cookie[0])


class AuthorizationTest(WebTestCase):
    """Spec §41: unauthorized creator/admin access."""

    def test_admin_pages_require_a_role(self):
        signed_out = self.app.test_client()
        self.assertEqual(signed_out.get("/admin/").status_code, 302)

        ordinary = self.client("user@example.com")
        self.assertEqual(ordinary.get("/admin/").status_code, 403)

        admin = self.client("admin@example.com")
        self.assertEqual(admin.get("/admin/").status_code, 200)

    def test_every_admin_page_is_gated(self):
        ordinary = self.client("user@example.com")
        for path in ("/admin/podcasts", "/admin/feeds", "/admin/moderation",
                     "/admin/claims", "/admin/users", "/admin/sponsored",
                     "/admin/categories", "/admin/analytics", "/admin/audit"):
            self.assertEqual(ordinary.get(path).status_code, 403, path)

    def test_admin_mutations_are_gated_too(self):
        ordinary = self.client("user@example.com")
        self.assertEqual(ordinary.post("/admin/crawler", data={"mode": "due"}).status_code,
                         403)

    def test_admin_pages_render_for_an_admin(self):
        admin = self.client("admin@example.com")
        for path in ("/admin/", "/admin/podcasts", "/admin/feeds", "/admin/moderation",
                     "/admin/claims", "/admin/users", "/admin/sponsored",
                     "/admin/categories", "/admin/analytics", "/admin/audit"):
            self.assertEqual(admin.get(path).status_code, 200, path)

    def test_admin_actions_are_audited(self):
        admin = self.client("admin@example.com")
        admin.post("/admin/crawler", data={"mode": "analytics"})
        rows = _all(self.db_path, "SELECT action FROM audit_log WHERE action = 'crawler.run'")
        self.assertTrue(rows, "administrative actions must be auditable")


class ClickoutTest(WebTestCase):
    def test_redirect_is_recorded_and_followed(self):
        client = self.client()
        podcast_id = _one(self.db_path, "SELECT id FROM podcasts LIMIT 1")
        response = client.get(
            "/go?url=https%%3A%%2F%%2Fopen.spotify.com%%2Fshow%%2Fx"
            "&platform=spotify&podcast_id=%d" % podcast_id
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "https://open.spotify.com/show/x")
        self.assertTrue(_all(self.db_path,
                             "SELECT 1 FROM events WHERE kind = 'clickout'"))

    def test_non_http_schemes_are_refused(self):
        """A redirector that forwards javascript: is an XSS hole."""
        client = self.client()
        for bad in ("javascript:alert(1)", "data:text/html,<script>", "file:///etc/passwd", ""):
            response = client.get("/go?url=%s&platform=x" % bad)
            self.assertEqual(response.status_code, 400, bad)


class SignedInFlowTest(WebTestCase):
    def test_follow_save_and_dismiss(self):
        client = self.client("user@example.com")
        podcast_id = _one(self.db_path, "SELECT id FROM podcasts LIMIT 1")

        self.assertTrue(client.post("/api/follow",
                                    json={"podcast_id": podcast_id}).get_json()["following"])
        self.assertFalse(client.post("/api/follow",
                                     json={"podcast_id": podcast_id,
                                           "remove": True}).get_json()["following"])
        self.assertTrue(client.post("/api/save",
                                    json={"podcast_id": podcast_id}).get_json()["saved"])
        self.assertTrue(client.post("/api/feedback",
                                    json={"podcast_id": podcast_id,
                                          "action": "not_interested"}).get_json()["ok"])

    def test_unknown_feedback_action_is_rejected(self):
        client = self.client("user@example.com")
        response = client.post("/api/feedback", json={"podcast_id": 1, "action": "nonsense"})
        self.assertEqual(response.status_code, 400)

    def test_follow_without_a_podcast_id_is_rejected(self):
        client = self.client("user@example.com")
        self.assertEqual(client.post("/api/follow", json={}).status_code, 400)

    def test_review_round_trip_renders_on_the_page(self):
        client = self.client("user@example.com")
        slug = _one(self.db_path, "SELECT slug FROM podcasts LIMIT 1")
        podcast_id = _one(self.db_path, "SELECT id FROM podcasts WHERE slug = '%s'" % slug)

        client.post("/review", data={"podcast_id": podcast_id, "rating": 5,
                                     "title": "Excellent", "body": "Really enjoyed it",
                                     "next": "/podcast/%s" % slug})
        body = client.get("/podcast/%s" % slug).get_data(as_text=True)
        self.assertIn("Excellent", body)

    def test_reporting_creates_a_moderation_item(self):
        client = self.client("user@example.com")
        podcast_id = _one(self.db_path, "SELECT id FROM podcasts LIMIT 1")
        client.post("/report", data={"podcast_id": podcast_id, "reason": "spam",
                                     "detail": "test", "next": "/"})
        self.assertTrue(_all(self.db_path,
                             "SELECT 1 FROM reports WHERE reason = 'spam'"))

    def test_creator_claim_flow(self):
        client = self.client("user@example.com")
        slug = _one(self.db_path, "SELECT slug FROM podcasts LIMIT 1")
        self.assertEqual(client.get("/claim/%s" % slug).status_code, 200)
        client.post("/claim/%s" % slug, data={"method": "rss_owner_email",
                                              "evidence": "I own the domain"})
        self.assertTrue(_all(self.db_path,
                             "SELECT 1 FROM creator_claims WHERE status = 'pending'"))

    def test_personalization_opt_out_through_settings(self):
        client = self.client("user@example.com")
        client.post("/settings", data={"action": "preferences", "display_name": "Reader"})
        row = _all(self.db_path,
                   "SELECT personalization_enabled FROM users WHERE email = 'user@example.com'")
        self.assertEqual(row[0][0], 0, "unchecked box must turn personalization off")


class EscapingTest(WebTestCase):
    def test_user_content_is_escaped_in_html(self):
        """Jinja autoescaping guards against stored XSS in reviews."""
        client = self.client("user@example.com")
        slug = _one(self.db_path, "SELECT slug FROM podcasts LIMIT 1")
        podcast_id = _one(self.db_path, "SELECT id FROM podcasts WHERE slug = '%s'" % slug)
        payload = "<script>alert('xss')</script>"

        client.post("/review", data={"podcast_id": podcast_id, "rating": 4,
                                     "title": payload, "body": payload,
                                     "next": "/podcast/%s" % slug})
        body = client.get("/podcast/%s" % slug).get_data(as_text=True)
        self.assertNotIn("<script>alert('xss')</script>", body)
        self.assertIn("&lt;script&gt;", body)


class ColdStartTest(unittest.TestCase):
    """A fresh install with real podcasts and zero traffic must not look broken."""

    def test_home_shelves_appear_before_any_activity_exists(self):
        conn = connect(":memory:")
        routes = {"https://a.example.com/feed.xml":
                  (feed_xml(title="Brand New Show"), "application/rss+xml")}
        crawl(conn, FakeTransport(routes), list(routes))
        # Deliberately no events and no recompute_metrics().

        shelves = Recommender(conn).home_shelves(None, "anon_first_visit")
        self.assertTrue(shelves, "an empty home page on a stocked index is a bug")
        self.assertTrue(any(shelf.items for shelf in shelves))

    def test_trending_stays_empty_until_something_actually_trends(self):
        conn = connect(":memory:")
        routes = {"https://a.example.com/feed.xml":
                  (feed_xml(title="Brand New Show"), "application/rss+xml")}
        crawl(conn, FakeTransport(routes), list(routes))
        self.assertEqual(EventRepo(conn).top_podcasts("trending", 10), [],
                         "trending must not be fabricated from nothing")


def _one(db_path, sql):
    conn = connect(db_path)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def _all(db_path, sql):
    conn = connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


if __name__ == "__main__":
    unittest.main()
