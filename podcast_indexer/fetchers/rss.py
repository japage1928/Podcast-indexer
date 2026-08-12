"""RSS feed fetching and parsing.

Parses RSS 2.0 plus the iTunes and Podcasting 2.0 namespaces. The bit that
matters for this project is `<podcast:transcript>`, the Podcasting 2.0 tag that
points at a transcript file:

    <podcast:transcript url="https://.../ep1.vtt" type="text/vtt" language="en"/>

Namespace URLs are matched by local tag name rather than by exact URI, because
feeds in the wild declare several spellings of the Podcasting 2.0 namespace.
"""

from __future__ import annotations

import copy
import html.entities
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import List, Optional, Tuple

from ..models import FeedMeta, RawEpisode, TranscriptRef

ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
PODCAST_NS = "https://podcastindex.org/namespace/1.0"
CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"

ET.register_namespace("itunes", ITUNES_NS)
ET.register_namespace("podcast", PODCAST_NS)
ET.register_namespace("content", CONTENT_NS)
ET.register_namespace("atom", "http://www.w3.org/2005/Atom")

_ENTITY_RE = re.compile(rb"&([a-zA-Z][a-zA-Z0-9]*);")
_CONTROL_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_XML_ENTITIES = frozenset(("amp", "lt", "gt", "quot", "apos"))


class FeedParseError(ValueError):
    pass


@dataclass
class FeedFetchResult:
    url: str
    status: int
    not_modified: bool = False
    body: bytes = b""
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    meta: Optional[FeedMeta] = None
    episodes: List[RawEpisode] = field(default_factory=list)


class FeedFetcher:
    """Fetches a feed and parses it. Pass any object with a `.get()`."""

    name = "rss"

    def __init__(self, transport):
        self.transport = transport

    def fetch(
        self,
        feed_url: str,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
    ) -> FeedFetchResult:
        response = self.transport.get(
            feed_url,
            etag=etag,
            last_modified=last_modified,
            accept="application/rss+xml, application/xml;q=0.9, */*;q=0.8",
        )
        if response.not_modified:
            return FeedFetchResult(url=feed_url, status=304, not_modified=True)

        meta, episodes = parse_feed(response.body)
        return FeedFetchResult(
            url=feed_url,
            status=response.status,
            body=response.body,
            etag=response.etag,
            last_modified=response.last_modified,
            meta=meta,
            episodes=episodes,
        )


def parse_feed(data: bytes) -> Tuple[FeedMeta, List[RawEpisode]]:
    if isinstance(data, str):
        data = data.encode("utf-8")
    try:
        root = ET.fromstring(_sanitize(data))
    except ET.ParseError as exc:
        raise FeedParseError("could not parse feed XML: %s" % exc) from exc

    channel = root if _local(root.tag) == "channel" else root.find("channel")
    if channel is None:
        if _local(root.tag) == "feed":
            raise FeedParseError(
                "this looks like an Atom feed; only RSS 2.0 is supported"
            )
        raise FeedParseError("no <channel> element found")

    meta = _parse_channel(channel)
    episodes = [_parse_item(item) for item in channel.findall("item")]
    return meta, episodes


def _parse_channel(channel: ET.Element) -> FeedMeta:
    image_url = None
    image = channel.find("image")
    if image is not None:
        image_url = _text(image.find("url"))
    if not image_url:
        itunes_image = _find_local(channel, "image")
        if itunes_image is not None:
            image_url = itunes_image.get("href")

    header = copy.deepcopy(channel)
    for item in header.findall("item"):
        header.remove(item)

    return FeedMeta(
        title=_text(channel.find("title")),
        description=_text(channel.find("description")) or _text(_find_local(channel, "summary")),
        link=_text(channel.find("link")),
        image_url=image_url,
        language=_text(channel.find("language")),
        raw_channel_xml=ET.tostring(header, encoding="unicode"),
    )


def _parse_item(item: ET.Element) -> RawEpisode:
    enclosure = item.find("enclosure")
    audio_url = audio_type = None
    audio_bytes = None
    if enclosure is not None:
        audio_url = enclosure.get("url")
        audio_type = enclosure.get("type")
        audio_bytes = _int(enclosure.get("length"))

    title = _text(item.find("title"))
    link = _text(item.find("link"))
    published_at = _parse_date(_text(item.find("pubDate")))

    description = (
        _text(_find_local(item, "encoded"))
        or _text(item.find("description"))
        or _text(_find_local(item, "summary"))
    )

    guid = _text(item.find("guid")) or audio_url or link
    if not guid:
        seed = "%s|%s" % (title or "", published_at.isoformat() if published_at else "")
        guid = "sha1:" + _sha1(seed)

    return RawEpisode(
        guid=guid,
        title=title,
        description=description,
        published_at=published_at,
        audio_url=audio_url,
        audio_type=audio_type,
        audio_bytes=audio_bytes,
        link=link,
        duration_s=_parse_duration(_text(_find_local(item, "duration"))),
        episode_number=_int(_text(_find_local(item, "episode"))),
        season=_int(_text(_find_local(item, "season"))),
        raw_item_xml=ET.tostring(item, encoding="unicode"),
        transcripts=_parse_transcript_refs(item),
    )


def _parse_transcript_refs(item: ET.Element) -> List[TranscriptRef]:
    refs: List[TranscriptRef] = []
    seen = set()
    for child in item.iter():
        if _local(child.tag) != "transcript":
            continue
        url = child.get("url")
        if not url:
            continue
        mime_type = child.get("type")
        key = (url, mime_type)
        if key in seen:
            continue
        seen.add(key)
        refs.append(
            TranscriptRef(
                url=url,
                mime_type=mime_type,
                language=child.get("language"),
                rel=child.get("rel"),
            )
        )
    return refs


# ------------------------------------------------------------------ helpers --


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_local(parent: ET.Element, name: str) -> Optional[ET.Element]:
    """First *direct child* whose local name matches, ignoring namespace URI.

    Direct children only: searching descendants of a <channel> would happily
    return a value from inside some <item>.
    """
    for child in parent:
        if _local(child.tag) == name:
            return child
    return None


def _text(element: Optional[ET.Element]) -> Optional[str]:
    if element is None:
        return None
    text = "".join(element.itertext()).strip()
    return text or None


def _int(value) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_date(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed is not None:
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass
    try:
        cleaned = value.strip().replace("Z", "+00:00")
        parsed = datetime.fromisoformat(cleaned)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_duration(value: Optional[str]) -> Optional[int]:
    """itunes:duration is `3723`, `62:03` or `01:02:03`."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return int(value)
    parts = value.split(":")
    try:
        numbers = [int(p) for p in parts]
    except ValueError:
        return None
    seconds = 0
    for number in numbers:
        seconds = seconds * 60 + number
    return seconds


def _sha1(text: str) -> str:
    import hashlib

    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _sanitize(data: bytes) -> bytes:
    """Make real-world feeds parseable by a strict XML parser.

    Two common problems: HTML entities that XML does not define (`&nbsp;`) and
    stray control characters. Both are fixed rather than fatal.
    """
    data = data.lstrip(b"\xef\xbb\xbf").lstrip()

    def replace(match: "re.Match") -> bytes:
        name = match.group(1).decode("ascii", errors="replace")
        if name in _XML_ENTITIES:
            return match.group(0)
        codepoint = html.entities.name2codepoint.get(name)
        if codepoint is None:
            return match.group(0)
        return ("&#%d;" % codepoint).encode("ascii")

    data = _ENTITY_RE.sub(replace, data)
    return _CONTROL_RE.sub(b"", data)
