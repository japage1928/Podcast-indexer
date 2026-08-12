"""End-to-end: feed -> raw tables -> chunks -> FTS -> search results."""

from __future__ import annotations

import inspect
import tempfile
import unittest
from pathlib import Path

from tests.fixtures import (
    FEED_URL,
    HTML_NEEDLE,
    JSON_NEEDLE,
    VTT_NEEDLE,
    VTT_NEEDLE_MS,
    VTT_URL,
    FakeTransport,
)

from podcast_indexer.config import ChunkParams, Config
from podcast_indexer.db import connect
from podcast_indexer.indexer import index_pending
from podcast_indexer.search import search
from podcast_indexer.storage import Storage
from podcast_indexer.sync import sync


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "test.db"
        self.conn = connect(self.db_path)
        self.storage = Storage(self.conn)
        self.transport = FakeTransport()
        self.config = Config(db_path=self.db_path, workers=1, max_episodes_per_feed=0)

    def tearDown(self):
        self.conn.close()
        self.tempdir.cleanup()

    def run_sync(self, **kwargs):
        return sync(
            self.config, self.storage, feeds=[FEED_URL], transport=self.transport, **kwargs
        )

    # ---------------------------------------------------------------- phase 1 --

    def test_sync_ingests_episodes_and_transcripts(self):
        stats = self.run_sync()
        feed = stats.feeds[0]

        self.assertTrue(feed.ok, feed.error)
        self.assertEqual(feed.episodes_seen, 3)
        self.assertEqual(feed.inserted, 3)
        self.assertEqual(feed.transcripts_fetched, 3)

        row = self.conn.execute(
            "SELECT title, audio_url, duration_s, published_at FROM raw_episodes "
            "WHERE guid = 'ep-0001'"
        ).fetchone()
        self.assertEqual(row["title"], "1: Search Infrastructure")
        self.assertEqual(row["audio_url"], "https://example.com/audio/1.mp3")
        self.assertEqual(row["duration_s"], 2530)
        self.assertEqual(row["published_at"], "2024-03-05T09:00:00Z")

    def test_raw_item_xml_is_kept_verbatim(self):
        self.run_sync()
        row = self.conn.execute(
            "SELECT raw_item_xml FROM raw_episodes WHERE guid = 'ep-0001'"
        ).fetchone()
        self.assertIn("<enclosure", row["raw_item_xml"])
        self.assertIn("transcript", row["raw_item_xml"])

    def test_feed_body_is_snapshotted_once_per_change(self):
        self.run_sync()
        self.run_sync()
        count = self.conn.execute("SELECT COUNT(*) FROM feed_snapshots").fetchone()[0]
        self.assertEqual(count, 1, "unchanged feed should not create a second snapshot")

    def test_resync_is_idempotent_and_transfers_nothing(self):
        self.run_sync()
        self.transport.reset()

        stats = self.run_sync()
        feed = stats.feeds[0]

        self.assertEqual(feed.inserted, 0, "GUID dedup should prevent duplicate episodes")
        self.assertTrue(feed.not_modified, "second fetch should be a 304")
        self.assertEqual(
            self.transport.calls,
            [FEED_URL],
            "only the conditional feed request should go out on a resync",
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM raw_episodes").fetchone()[0], 3
        )

    def test_unsupported_transcript_formats_are_skipped(self):
        self.run_sync()
        # Episode 1 declares both VTT and PDF; only the VTT should be fetched.
        self.assertIn(VTT_URL, self.transport.calls)
        self.assertNotIn("https://example.com/transcripts/1.pdf", self.transport.calls)

    # ---------------------------------------------------------------- phase 2 --

    def test_chunks_have_timestamps(self):
        self.run_sync()
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN start_ms IS NOT NULL THEN 1 ELSE 0 END) AS timed
            FROM chunks c JOIN raw_episodes e ON e.id = c.episode_id
            WHERE e.guid = 'ep-0001'
            """
        ).fetchone()
        self.assertGreater(row["total"], 1, "one episode should yield several moments")
        self.assertEqual(row["total"], row["timed"])

    def test_search_returns_episode_title_and_timestamp(self):
        self.run_sync()
        moments = search(VTT_NEEDLE, conn=self.conn, limit=5)

        self.assertTrue(moments, "expected a hit for %r" % VTT_NEEDLE)
        top = moments[0]
        self.assertEqual(top.episode_title, "1: Search Infrastructure")
        self.assertEqual(top.podcast, "Test Signals")
        self.assertIn(VTT_NEEDLE, top.text)
        # The moment should start at or just before the phrase, not minutes off.
        self.assertIsNotNone(top.start_ms)
        self.assertLessEqual(top.start_ms, VTT_NEEDLE_MS)
        self.assertGreater(top.start_ms, VTT_NEEDLE_MS - 60_000)
        self.assertRegex(top.timestamp, r"^\d{2}:\d{2}$")

    def test_search_across_transcript_formats(self):
        self.run_sync()
        self.assertTrue(search(JSON_NEEDLE, conn=self.conn), "JSON transcript not searchable")
        self.assertTrue(search(HTML_NEEDLE, conn=self.conn), "HTML transcript not searchable")

    def test_untimed_transcript_still_indexes(self):
        self.run_sync()
        moments = search(HTML_NEEDLE, conn=self.conn)
        self.assertTrue(moments)
        self.assertIsNone(moments[0].start_ms)
        self.assertEqual(moments[0].timestamp, "--:--")

    def test_script_and_style_are_not_indexed(self):
        self.run_sync()
        self.assertEqual(search("console.log", conn=self.conn), [])

    def test_stemming_finds_related_forms(self):
        self.run_sync()
        # "indexing" should reach a transcript that says "index".
        self.assertTrue(search("indexing", conn=self.conn))

    def test_deep_link_carries_the_timestamp(self):
        self.run_sync()
        top = search(VTT_NEEDLE, conn=self.conn)[0]
        self.assertTrue(top.deep_link.startswith("https://example.com/podcast/1?t="))

    def test_deep_link_respects_existing_query_string(self):
        self.run_sync()
        top = search(JSON_NEEDLE, conn=self.conn)[0]
        self.assertIn("utm_source=rss&t=", top.deep_link)

    def test_per_episode_limit(self):
        self.run_sync()
        moments = search("the", conn=self.conn, limit=50, per_episode_limit=1, prefix=False)
        episode_ids = [m.episode_id for m in moments]
        self.assertEqual(len(episode_ids), len(set(episode_ids)))

    def test_podcast_and_since_filters(self):
        self.run_sync()
        self.assertTrue(search(VTT_NEEDLE, conn=self.conn, podcast="Test Signals"))
        self.assertEqual(search(VTT_NEEDLE, conn=self.conn, podcast="Nonexistent Show"), [])
        self.assertTrue(search(VTT_NEEDLE, conn=self.conn, since="2024-01-01"))
        self.assertEqual(search(VTT_NEEDLE, conn=self.conn, since="2025-01-01"), [])

    # ------------------------------------------------- the raw/derived seam --

    def test_rebuild_reindexes_without_any_network_access(self):
        self.run_sync()
        before = self.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        self.assertGreater(before, 0)

        # Different chunk size, rebuilt purely from raw_transcripts.
        stats = index_pending(
            self.storage, ChunkParams(target_chars=300, max_chars=450), rebuild=True
        )
        after = self.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]

        self.assertEqual(stats.indexed, 3)
        self.assertGreater(after, before, "smaller chunks should produce more of them")
        self.assertTrue(search(VTT_NEEDLE, conn=self.conn), "still searchable after rebuild")

    def test_indexing_has_no_way_to_reach_the_network(self):
        # Structural, not incidental: the indexer takes no transport argument,
        # so re-chunking cannot re-download even by mistake.
        self.assertNotIn("transport", inspect.signature(index_pending).parameters)

        self.run_sync()
        self.conn.close()

        # A fresh process would see exactly this: a database file and nothing else.
        conn = connect(self.db_path)
        try:
            stats = index_pending(Storage(conn), ChunkParams(target_chars=400), rebuild=True)
            self.assertEqual(stats.indexed, 3)
            self.assertTrue(search(VTT_NEEDLE, conn=conn))
        finally:
            conn.close()
        self.conn = connect(self.db_path)

    def test_changing_chunk_params_marks_transcripts_stale(self):
        self.run_sync()
        stats = index_pending(self.storage, ChunkParams(target_chars=250))
        self.assertEqual(stats.indexed, 3, "new chunker version should re-chunk everything")

        again = index_pending(self.storage, ChunkParams(target_chars=250))
        self.assertEqual(again.indexed, 0, "same version should be a no-op")

    def test_reindex_replaces_rather_than_duplicates(self):
        self.run_sync()
        first = search(VTT_NEEDLE, conn=self.conn, limit=50)
        index_pending(self.storage, ChunkParams(), rebuild=True)
        second = search(VTT_NEEDLE, conn=self.conn, limit=50)
        self.assertEqual(len(first), len(second))

    def test_fts_index_follows_chunk_deletion(self):
        self.run_sync()
        self.assertTrue(search(VTT_NEEDLE, conn=self.conn))
        with self.conn:
            self.conn.execute("DELETE FROM chunks")
        self.assertEqual(search(VTT_NEEDLE, conn=self.conn), [])

    def test_deleting_a_feed_cascades(self):
        self.run_sync()
        with self.conn:
            self.conn.execute("DELETE FROM feeds")
        for table in ("raw_episodes", "raw_transcripts", "chunks", "transcript_refs"):
            count = self.conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
            self.assertEqual(count, 0, "%s should have been cascaded away" % table)
        self.assertEqual(search(VTT_NEEDLE, conn=self.conn), [])

    # ---------------------------------------------------------------- errors --

    def test_unreachable_feed_is_recorded_not_raised(self):
        stats = sync(
            self.config,
            self.storage,
            feeds=["https://example.com/missing.xml"],
            transport=self.transport,
        )
        feed = stats.feeds[0]
        self.assertFalse(feed.ok)
        self.assertIn("404", feed.error)
        row = self.conn.execute(
            "SELECT last_error FROM feeds WHERE feed_url = ?",
            ("https://example.com/missing.xml",),
        ).fetchone()
        self.assertIsNotNone(row["last_error"])

    def test_missing_transcript_file_does_not_abort_the_sync(self):
        routes = dict(self.transport.routes)
        del routes[VTT_URL]
        transport = FakeTransport(routes)

        stats = sync(self.config, self.storage, feeds=[FEED_URL], transport=transport)
        feed = stats.feeds[0]

        self.assertTrue(feed.ok)
        self.assertEqual(feed.transcripts_failed, 1)
        self.assertEqual(feed.transcripts_fetched, 2, "the other two should still land")
        self.assertTrue(search(JSON_NEEDLE, conn=self.conn))


if __name__ == "__main__":
    unittest.main()
