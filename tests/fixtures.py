"""A fake feed, fake transcripts and a fake transport.

The whole pipeline runs against these with no network, which is what makes the
tests fast and what lets you verify a change to chunking or ranking without
hammering somebody's CDN.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from podcast_indexer.fetchers.http import HttpError, HttpResponse  # noqa: E402

FEED_URL = "https://example.com/feed.xml"
VTT_URL = "https://example.com/transcripts/1.vtt"
JSON_URL = "https://example.com/transcripts/2.json"
HTML_URL = "https://example.com/transcripts/3.html"

# The phrase each test searches for, and where it lives.
VTT_NEEDLE = "inverted index"
VTT_NEEDLE_MS = 92_000  # 01:32
JSON_NEEDLE = "sourdough starter"
HTML_NEEDLE = "harbour porpoise"


def _vtt_cues() -> List[Tuple[int, int, str, Optional[str]]]:
    """(start_ms, end_ms, text, speaker) -- enough volume for several chunks."""
    filler = [
        "So the thing nobody tells you about search is that the hard part is not the query.",
        "It is deciding what a document even is before you start.",
        "We spent a month on that question and got it wrong twice.",
        "The first version treated a whole episode as one document.",
        "That returns a two hour audio file when you wanted a thirty second answer.",
        "Right, the granularity is the product.",
        "Exactly, and that is why we moved to segments.",
        "Each segment carries its own start time.",
        "Which means a hit is a place you can actually jump to.",
        "That changed how people used it almost immediately.",
    ]
    cues: List[Tuple[int, int, str, Optional[str]]] = []
    clock = 0
    for i, line in enumerate(filler):
        speaker = "Dana" if i % 2 == 0 else "Ravi"
        cues.append((clock, clock + 8_000, line, speaker))
        clock += 8_000

    # The needle, at a known timestamp.
    cues.append(
        (
            VTT_NEEDLE_MS,
            VTT_NEEDLE_MS + 9_000,
            "Underneath all of it you are still building an inverted index, "
            "the same structure search engines have used for forty years.",
            "Dana",
        )
    )
    clock = VTT_NEEDLE_MS + 9_000

    tail = [
        "The novelty is in the chunking, not the data structure.",
        "And in how you rank once you have candidates.",
        "We tried three ranking functions before settling.",
        "BM25 won because it needed no tuning to be reasonable.",
        "It is a good default and a bad religion.",
        "Fair. We should talk about what broke in production.",
    ]
    for i, line in enumerate(tail):
        speaker = "Ravi" if i % 2 == 0 else "Dana"
        cues.append((clock, clock + 8_000, line, speaker))
        clock += 8_000
    return cues


def build_vtt() -> str:
    lines = ["WEBVTT", "", "NOTE This block should be skipped by the parser.", ""]
    for index, (start, end, text, speaker) in enumerate(_vtt_cues(), 1):
        lines.append(str(index))
        lines.append("%s --> %s" % (_vtt_time(start), _vtt_time(end)))
        lines.append("<v %s>%s</v>" % (speaker, text) if speaker else text)
        lines.append("")
    return "\n".join(lines)


def _vtt_time(ms: int) -> str:
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    return "%02d:%02d:%02d.%03d" % (hours, minutes, seconds, millis)


def build_json_transcript() -> str:
    import json

    segments = []
    clock = 0.0
    lines = [
        "Welcome back to the show, today we are doing something different.",
        "We are going to talk about bread.",
        "Specifically about keeping a sourdough starter alive through a house move.",
        "Which sounds trivial and absolutely is not.",
        "You are transporting a colony of organisms in a jar.",
        "In a car. In August.",
        "It survived, for the record.",
        "It survived because we fed it twice a day and kept it in the footwell.",
    ]
    for index, line in enumerate(lines):
        segments.append(
            {
                "startTime": round(clock, 3),
                "endTime": round(clock + 7.5, 3),
                "body": line,
                "speaker": "Host" if index % 2 == 0 else "Guest",
            }
        )
        clock += 7.5
    return json.dumps({"version": "1.0.0", "segments": segments})


def build_html_transcript() -> str:
    return (
        "<html><head><style>p { color: red }</style></head><body>"
        "<p>This one has no timestamps at all, which is common for "
        "human-written show notes transcripts.</p>"
        "<p>We watched a harbour porpoise surface maybe twenty metres out "
        "and nobody said anything for a full minute.</p>"
        "<script>console.log('should not be indexed')</script>"
        "<p>Then somebody dropped a thermos and it was over.</p>"
        "</body></html>"
    )


def build_feed(include_third: bool = True) -> bytes:
    """RSS 2.0 with the Podcasting 2.0 transcript tag.

    Contains a `&nbsp;` on purpose: it is not a legal XML entity and a strict
    parser rejects it, so this exercises the feed sanitizer.
    """
    third_item = """
    <item>
      <title>3: Field Recording</title>
      <guid isPermaLink="false">ep-0003</guid>
      <pubDate>Tue, 19 Mar 2024 09:00:00 +0000</pubDate>
      <description>Out on the water.</description>
      <link>https://example.com/podcast/3</link>
      <enclosure url="https://example.com/audio/3.mp3" type="audio/mpeg" length="9000"/>
      <podcast:transcript url="%s" type="text/html" language="en"/>
    </item>
    """ % HTML_URL

    return ("""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:podcast="https://podcastindex.org/namespace/1.0"
     xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>Test Signals</title>
    <description>A fixture&nbsp;feed for the test suite.</description>
    <link>https://example.com/podcast</link>
    <language>en-us</language>
    <itunes:image href="https://example.com/art.jpg"/>
    <item>
      <title>1: Search Infrastructure</title>
      <guid isPermaLink="false">ep-0001</guid>
      <pubDate>Tue, 05 Mar 2024 09:00:00 +0000</pubDate>
      <description>How search actually works.</description>
      <link>https://example.com/podcast/1</link>
      <enclosure url="https://example.com/audio/1.mp3" type="audio/mpeg" length="12345"/>
      <itunes:duration>00:42:10</itunes:duration>
      <itunes:episode>1</itunes:episode>
      <podcast:transcript url="%(vtt)s" type="text/vtt" language="en" rel="captions"/>
      <podcast:transcript url="https://example.com/transcripts/1.pdf" type="application/pdf"/>
    </item>
    <item>
      <title>2: Bread</title>
      <guid isPermaLink="false">ep-0002</guid>
      <pubDate>Tue, 12 Mar 2024 09:00:00 +0000</pubDate>
      <description>A jar of flour and water.</description>
      <link>https://example.com/podcast/2?utm_source=rss</link>
      <enclosure url="https://example.com/audio/2.mp3" type="audio/mpeg" length="23456"/>
      <itunes:duration>1832</itunes:duration>
      <podcast:transcript url="%(json)s" type="application/json" language="en"/>
    </item>
    %(third)s
  </channel>
</rss>
""" % {"vtt": VTT_URL, "json": JSON_URL, "third": third_item if include_third else ""}).encode("utf-8")


class FakeTransport:
    """Serves fixture bytes and records every URL requested.

    Implements conditional GET the same way a real server does, so tests can
    assert that a resync transfers nothing.
    """

    def __init__(self, routes: Optional[Dict[str, Tuple[bytes, str]]] = None):
        self.routes: Dict[str, Tuple[bytes, str]] = routes or default_routes()
        self.calls: List[str] = []

    def get(self, url, etag=None, last_modified=None, accept=None) -> HttpResponse:
        self.calls.append(url)
        if url not in self.routes:
            raise HttpError("HTTP 404 for %s" % url, status=404)
        body, content_type = self.routes[url]
        current = '"%s"' % hashlib.sha1(body).hexdigest()[:16]
        if etag and etag == current:
            return HttpResponse(url=url, status=304, headers={"etag": current})
        return HttpResponse(
            url=url,
            status=200,
            body=body,
            headers={"content-type": content_type, "etag": current},
        )

    def reset(self) -> None:
        self.calls = []


def default_routes() -> Dict[str, Tuple[bytes, str]]:
    return {
        FEED_URL: (build_feed(), "application/rss+xml"),
        VTT_URL: (build_vtt().encode("utf-8"), "text/vtt"),
        JSON_URL: (build_json_transcript().encode("utf-8"), "application/json"),
        HTML_URL: (build_html_transcript().encode("utf-8"), "text/html; charset=utf-8"),
    }
