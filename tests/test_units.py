"""Unit tests for the parsing, chunking and query-building pieces."""

from __future__ import annotations

import unittest

from tests.fixtures import build_feed, build_json_transcript, build_vtt

from podcast_indexer.chunking import chunk_cues
from podcast_indexer.config import ChunkParams
from podcast_indexer.fetchers.rss import FeedParseError, parse_feed
from podcast_indexer.fetchers.transcripts import RssTranscriptFetcher
from podcast_indexer.formats import detect_format, parse_timestamp, parse_transcript
from podcast_indexer.models import Cue, TranscriptRef
from podcast_indexer.search import build_match_query, format_timestamp, rrf_fuse


class TimestampTest(unittest.TestCase):
    def test_parses_all_the_shapes(self):
        self.assertEqual(parse_timestamp("00:00:01.500"), 1500)
        self.assertEqual(parse_timestamp("00:00:01,500"), 1500)  # SRT comma
        self.assertEqual(parse_timestamp("01:02:03.004"), 3_723_004)
        self.assertEqual(parse_timestamp("02:03"), 123_000)  # MM:SS
        self.assertEqual(parse_timestamp("1:02:03"), 3_723_000)
        self.assertIsNone(parse_timestamp("not a time"))

    def test_formats_for_humans(self):
        self.assertEqual(format_timestamp(0), "00:00")
        self.assertEqual(format_timestamp(92_000), "01:32")
        self.assertEqual(format_timestamp(3_723_000), "1:02:03")
        self.assertEqual(format_timestamp(None), "--:--")


class FormatDetectionTest(unittest.TestCase):
    def test_prefers_mime_type(self):
        self.assertEqual(detect_format("text/vtt", None, ""), "vtt")
        self.assertEqual(detect_format("application/json; charset=utf-8", None, ""), "json")
        self.assertEqual(detect_format("application/x-subrip", None, ""), "srt")

    def test_falls_back_to_extension_then_sniffing(self):
        self.assertEqual(detect_format(None, "https://x/a.vtt?v=2", ""), "vtt")
        self.assertEqual(detect_format(None, None, "WEBVTT\n\n"), "vtt")
        self.assertEqual(detect_format(None, None, '{"segments": []}'), "json")
        self.assertEqual(detect_format(None, None, "1\n00:00:01,000 --> 00:00:02,000\nhi"), "srt")
        self.assertEqual(detect_format(None, None, "<p>hello</p>"), "html")
        self.assertEqual(detect_format(None, None, "just words"), "text")


class TranscriptParsingTest(unittest.TestCase):
    def test_vtt_cues_speakers_and_notes(self):
        cues = parse_transcript(build_vtt(), "text/vtt")
        self.assertGreater(len(cues), 10)
        self.assertEqual(cues[0].start_ms, 0)
        self.assertEqual(cues[0].speaker, "Dana")
        self.assertNotIn("<v", cues[0].text)
        self.assertFalse(
            any("should be skipped" in cue.text for cue in cues),
            "NOTE blocks must not become cues",
        )

    def test_srt(self):
        srt = (
            "1\n00:00:01,000 --> 00:00:04,000\nFirst line.\n\n"
            "2\n00:00:04,000 --> 00:00:07,250\nSecond line.\n"
        )
        cues = parse_transcript(srt, "application/x-subrip")
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].start_ms, 1000)
        self.assertEqual(cues[1].end_ms, 7250)
        self.assertEqual(cues[1].text, "Second line.")

    def test_podcast_index_json(self):
        cues = parse_transcript(build_json_transcript(), "application/json")
        self.assertGreater(len(cues), 5)
        self.assertEqual(cues[0].start_ms, 0)
        self.assertEqual(cues[0].speaker, "Host")

    def test_whisper_style_json(self):
        body = '{"segments": [{"start": 1.25, "end": 3.0, "text": "hello there"}]}'
        cues = parse_transcript(body, "application/json")
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].start_ms, 1250)
        self.assertEqual(cues[0].text, "hello there")

    def test_html_strips_markup_and_scripts(self):
        body = "<div><p>Kept &amp; escaped.</p><script>secret()</script></div>"
        cues = parse_transcript(body, "text/html")
        text = " ".join(cue.text for cue in cues)
        self.assertIn("Kept & escaped.", text)
        self.assertNotIn("secret", text)

    def test_plain_text_with_inline_timestamps(self):
        body = "[00:01:00] Alice: We start here.\n\n[00:02:30] Bob: And continue."
        cues = parse_transcript(body, "text/plain")
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].start_ms, 60_000)
        self.assertEqual(cues[0].speaker, "Alice")
        self.assertEqual(cues[1].start_ms, 150_000)

    def test_malformed_input_degrades_instead_of_raising(self):
        self.assertEqual(parse_transcript("", "text/vtt"), [])
        cues = parse_transcript("{ this is not json at all", "application/json")
        self.assertTrue(cues, "should fall back to treating it as prose")


class ChunkingTest(unittest.TestCase):
    def make_cues(self, count, text="word " * 20, step=5000):
        return [
            Cue(text=text.strip(), start_ms=i * step, end_ms=(i + 1) * step)
            for i in range(count)
        ]

    def test_respects_target_and_max(self):
        params = ChunkParams(target_chars=200, max_chars=300, overlap_chars=0)
        chunks = chunk_cues(self.make_cues(20), params)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk.text), params.max_chars)

    def test_carries_timestamps_from_first_and_last_cue(self):
        chunks = chunk_cues(self.make_cues(20), ChunkParams(target_chars=200, max_chars=300))
        self.assertEqual(chunks[0].start_ms, 0)
        self.assertIsNotNone(chunks[0].end_ms)
        self.assertGreater(chunks[0].end_ms, chunks[0].start_ms)

    def test_chunks_overlap_so_boundary_phrases_survive(self):
        cues = [Cue(text="sentence number %d here" % i, start_ms=i * 1000) for i in range(40)]
        params = ChunkParams(target_chars=120, max_chars=200, overlap_chars=60)
        chunks = chunk_cues(cues, params)
        self.assertGreater(len(chunks), 2)
        tail = chunks[0].text.split()[-3:]
        self.assertIn(" ".join(tail), chunks[1].text)

    def test_always_makes_progress(self):
        # An overlap larger than a chunk must not stall or repeat a chunk.
        cues = [Cue(text="%05d %s" % (i, "x" * 84), start_ms=i * 1000) for i in range(12)]
        chunks = chunk_cues(cues, ChunkParams(target_chars=100, max_chars=120, overlap_chars=500))
        self.assertGreater(len(chunks), 1)
        self.assertLessEqual(len(chunks), len(cues))
        self.assertEqual(len(chunks), len(set(chunk.text for chunk in chunks)))

    def test_long_pause_starts_a_new_chunk(self):
        cues = [
            Cue(text="before the break", start_ms=0, end_ms=2000),
            Cue(text="after the break", start_ms=60_000, end_ms=62_000),
        ]
        chunks = chunk_cues(cues, ChunkParams(target_chars=500, max_gap_ms=4000))
        self.assertEqual(len(chunks), 2)

    def test_oversized_single_cue_is_split(self):
        cue = Cue(text=" ".join(["word"] * 800), start_ms=0, end_ms=100_000)
        chunks = chunk_cues([cue], ChunkParams(target_chars=300, max_chars=400))
        self.assertGreater(len(chunks), 2)
        for chunk in chunks:
            self.assertLessEqual(len(chunk.text), 400)
        self.assertEqual(chunks[0].start_ms, 0)

    def test_untimed_cues_produce_untimed_chunks(self):
        chunks = chunk_cues([Cue(text="no timing here")], ChunkParams())
        self.assertEqual(len(chunks), 1)
        self.assertIsNone(chunks[0].start_ms)

    def test_version_changes_with_params(self):
        self.assertNotEqual(
            ChunkParams(target_chars=700).version(), ChunkParams(target_chars=300).version()
        )
        self.assertEqual(ChunkParams().version(), ChunkParams().version())


class MatchQueryTest(unittest.TestCase):
    def test_plain_terms_are_anded(self):
        self.assertEqual(build_match_query("vector search"), '"vector" AND "search"')

    def test_quoted_phrase_is_preserved(self):
        self.assertEqual(build_match_query('"prompt caching"'), '"prompt caching"')

    def test_operators_survive(self):
        self.assertEqual(build_match_query("rust OR zig"), '"rust" OR "zig"')
        self.assertEqual(build_match_query("search NOT vector"), '"search" NOT "vector"')

    def test_dangling_operators_are_dropped(self):
        self.assertEqual(build_match_query("OR rust OR"), '"rust"')
        self.assertEqual(build_match_query("rust OR OR zig"), '"rust" OR "zig"')

    def test_fts_syntax_in_user_input_is_neutralised(self):
        # These all raise "fts5: syntax error" if passed through unescaped.
        for hostile in ('C++ (2024)', 'foo: bar', '"unbalanced', "a^b", "NEAR(x y)"):
            query = build_match_query(hostile)
            self.assertTrue(query is None or '"' in query, hostile)

    def test_prefix_mode(self):
        self.assertEqual(build_match_query("hallucin", prefix=True), '"hallucin"*')
        self.assertEqual(build_match_query("hallucin*"), '"hallucin"*')

    def test_empty_input(self):
        self.assertIsNone(build_match_query(""))
        self.assertIsNone(build_match_query("   "))
        self.assertIsNone(build_match_query("!!! ???"))


class FeedParsingTest(unittest.TestCase):
    def test_parses_metadata_and_transcript_refs(self):
        meta, episodes = parse_feed(build_feed())
        self.assertEqual(meta.title, "Test Signals")
        self.assertEqual(meta.image_url, "https://example.com/art.jpg")
        self.assertIn("fixture", meta.description)
        self.assertEqual(len(episodes), 3)

        first = episodes[0]
        self.assertEqual(first.guid, "ep-0001")
        self.assertEqual(first.episode_number, 1)
        self.assertEqual(first.duration_s, 2530)
        self.assertEqual(len(first.transcripts), 2)
        self.assertEqual(first.transcripts[0].mime_type, "text/vtt")

    def test_channel_header_excludes_items(self):
        meta, _ = parse_feed(build_feed())
        self.assertNotIn("<item>", meta.raw_channel_xml)
        self.assertIn("Test Signals", meta.raw_channel_xml)

    def test_undefined_html_entities_do_not_break_parsing(self):
        self.assertIn("&nbsp;", build_feed().decode("utf-8"))
        meta, episodes = parse_feed(build_feed())
        self.assertTrue(episodes)

    def test_atom_gets_a_useful_error(self):
        atom = b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        with self.assertRaises(FeedParseError) as caught:
            parse_feed(atom)
        self.assertIn("Atom", str(caught.exception))

    def test_guid_falls_back_to_enclosure_url(self):
        feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>X</title>
        <item><title>No guid</title>
        <enclosure url="https://example.com/a.mp3" type="audio/mpeg"/></item>
        </channel></rss>"""
        _, episodes = parse_feed(feed)
        self.assertEqual(episodes[0].guid, "https://example.com/a.mp3")


class TranscriptRankingTest(unittest.TestCase):
    def test_prefers_json_then_vtt_then_srt(self):
        refs = [
            TranscriptRef(url="c.srt", mime_type="application/x-subrip"),
            TranscriptRef(url="a.html", mime_type="text/html"),
            TranscriptRef(url="b.json", mime_type="application/json"),
            TranscriptRef(url="d.vtt", mime_type="text/vtt"),
        ]
        ranked = RssTranscriptFetcher(transport=None).rank(refs)
        self.assertEqual([r.url for r in ranked], ["b.json", "d.vtt", "c.srt", "a.html"])

    def test_drops_formats_we_cannot_read(self):
        refs = [
            TranscriptRef(url="a.pdf", mime_type="application/pdf"),
            TranscriptRef(url="b.vtt", mime_type="text/vtt"),
        ]
        ranked = RssTranscriptFetcher(transport=None).rank(refs)
        self.assertEqual([r.url for r in ranked], ["b.vtt"])


class RrfTest(unittest.TestCase):
    def test_single_ranking_is_preserved(self):
        self.assertEqual(rrf_fuse([3, 1, 2]), [3, 1, 2])

    def test_agreement_between_rankings_wins(self):
        # 2 places well in both lists; 1 only tops the keyword list.
        fts = [1, 2, 3]
        vector = [2, 5, 6]
        fused = rrf_fuse(fts, vector)
        self.assertEqual(fused[0], 2)
        self.assertEqual(set(fused), {1, 2, 3, 5, 6})


if __name__ == "__main__":
    unittest.main()
