"""RSS/Atom parsing into `ParsedFeed`.

Handles RSS 2.0 with the iTunes and Podcasting 2.0 namespaces, plus Atom.
Real feeds are frequently invalid, so the parser is forgiving in specific,
bounded ways: undefined HTML entities are repaired, control characters are
stripped, and namespace URIs are matched by local tag name because feeds in
the wild declare several spellings of the Podcasting 2.0 namespace.
"""

from __future__ import annotations

import copy
import hashlib
import html.entities
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import List, Optional
from urllib.parse import urlparse

from ..models import ParsedChannel, ParsedEpisode, ParsedFeed

ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
PODCAST_NS = "https://podcastindex.org/namespace/1.0"
CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"
ATOM_NS = "http://www.w3.org/2005/Atom"

for prefix, uri in (
    ("itunes", ITUNES_NS), ("podcast", PODCAST_NS),
    ("content", CONTENT_NS), ("atom", ATOM_NS),
):
    ET.register_namespace(prefix, uri)

_ENTITY_RE = re.compile(rb"&([a-zA-Z][a-zA-Z0-9]*);")
_CONTROL_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_XML_ENTITIES = frozenset(("amp", "lt", "gt", "quot", "apos"))
# A bare `&` that does not begin a valid entity or character reference. This is
# the single most common malformation in real podcast feeds -- "Health & Fitness"
# in an itunes:category is enough to make a strict parser reject the whole file.
_BARE_AMP_RE = re.compile(rb"&(?!(?:#[0-9]+|#[xX][0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);)")
_TAG_RE = re.compile(r"<[^>]+>")

# Social hosts we recognise on a channel's <link>-ish fields.
SOCIAL_HOSTS = {
    "twitter.com": "twitter", "x.com": "twitter", "facebook.com": "facebook",
    "instagram.com": "instagram", "youtube.com": "youtube", "tiktok.com": "tiktok",
    "mastodon.social": "mastodon", "bsky.app": "bluesky", "threads.net": "threads",
    "linkedin.com": "linkedin", "reddit.com": "reddit", "discord.gg": "discord",
}


class FeedParseError(ValueError):
    pass


def parse_feed(data: bytes) -> ParsedFeed:
    if isinstance(data, str):
        data = data.encode("utf-8")
    if not data.strip():
        raise FeedParseError("empty response body")
    try:
        root = ET.fromstring(_sanitize(data))
    except ET.ParseError as exc:
        raise FeedParseError("invalid XML: %s" % exc) from exc

    if _local(root.tag) == "feed":
        return _parse_atom(root)

    channel = root if _local(root.tag) == "channel" else root.find("channel")
    if channel is None:
        raise FeedParseError("no <channel> element; not an RSS feed")

    return ParsedFeed(
        channel=_parse_channel(channel),
        episodes=[_parse_item(item) for item in channel.findall("item")],
    )


# ------------------------------------------------------------------ channel --


def _parse_channel(channel: ET.Element) -> ParsedChannel:
    artwork = None
    image = _find_local(channel, "image")
    if image is not None:
        artwork = image.get("href") or _text(_find_local(image, "url"))
    if not artwork:
        for child in channel:
            if _local(child.tag) == "image" and child.get("href"):
                artwork = child.get("href")
                break

    owner = _find_local(channel, "owner")
    owner_name = owner_email = None
    if owner is not None:
        owner_name = _text(_find_local(owner, "name"))
        owner_email = _text(_find_local(owner, "email"))

    categories: List[str] = []
    for child in channel:
        if _local(child.tag) != "category":
            continue
        label = child.get("text") or _text(child)
        if label:
            categories.append(label.strip())
        for nested in child:
            nested_label = nested.get("text") or _text(nested)
            if nested_label:
                categories.append(nested_label.strip())

    keywords_raw = _text(_find_local(channel, "keywords")) or ""
    keywords = [k.strip() for k in re.split(r"[,;]", keywords_raw) if k.strip()]

    website = _text(channel.find("link"))
    if not website:
        for child in channel:
            if _local(child.tag) == "link" and child.get("rel") in (None, "alternate"):
                website = child.get("href")
                if website:
                    break

    header = copy.deepcopy(channel)
    for item in header.findall("item"):
        header.remove(item)

    social, platforms = _extract_links(channel, website)

    return ParsedChannel(
        title=_text(channel.find("title")),
        description=_clean_html(
            _text(_find_local(channel, "summary")) or _text(channel.find("description"))
        ),
        artwork_url=artwork,
        author=_text(_find_local(channel, "author")) or _text(channel.find("managingEditor")),
        owner_name=owner_name,
        owner_email=owner_email,
        website_url=website,
        language=_normalize_language(_text(channel.find("language"))),
        explicit=_parse_bool(_text(_find_local(channel, "explicit"))),
        copyright=_text(channel.find("copyright")),
        categories=_dedupe(categories),
        keywords=_dedupe(keywords),
        network=_text(_find_local(channel, "publisher")) or None,
        new_feed_url=_text(_find_local(channel, "new-feed-url")),
        generator=_text(channel.find("generator")),
        social_links=social,
        platform_links=platforms,
        raw_header_xml=ET.tostring(header, encoding="unicode"),
    )


def _extract_links(channel: ET.Element, website: Optional[str]):
    """Pull social and listening-platform URLs out of the channel.

    Feeds rarely state their Spotify/Apple pages outright, so this reads what
    is actually there -- podcast:funding, atom links, and any absolute URL in
    channel-level elements -- and classifies by host.
    """
    from .platforms import classify_platform

    social: List[dict] = []
    platforms: List[dict] = []
    seen = set()

    candidates: List[str] = []
    if website:
        candidates.append(website)
    for child in channel:
        if _local(child.tag) == "item":
            continue
        for value in list(child.attrib.values()) + [child.text or ""]:
            value = (value or "").strip()
            if value.startswith("http://") or value.startswith("https://"):
                candidates.append(value)

    for url in candidates:
        if url in seen:
            continue
        seen.add(url)
        host = (urlparse(url).netloc or "").lower().replace("www.", "")
        platform = classify_platform(url)
        if platform:
            platforms.append({"platform": platform, "url": url})
        elif host in SOCIAL_HOSTS:
            social.append({"network": SOCIAL_HOSTS[host], "url": url})
    return social, platforms


# --------------------------------------------------------------------- item --


def _parse_item(item: ET.Element) -> ParsedEpisode:
    enclosure = item.find("enclosure")
    audio_url = audio_type = None
    audio_bytes = None
    if enclosure is not None:
        audio_url = enclosure.get("url")
        audio_type = enclosure.get("type")
        audio_bytes = _int(enclosure.get("length"))
    if not audio_url:
        # Some feeds use <media:content> instead of <enclosure>.
        media = _find_local(item, "content")
        if media is not None and media.get("url"):
            audio_url = media.get("url")
            audio_type = media.get("type")

    title = _text(item.find("title"))
    page_url = _text(item.find("link"))
    published = _parse_date(_text(item.find("pubDate")))

    guid = _text(item.find("guid")) or audio_url or page_url
    if not guid:
        seed = "%s|%s" % (title or "", published.isoformat() if published else "")
        guid = "ph:" + hashlib.sha1(seed.encode("utf-8")).hexdigest()

    image = _find_local(item, "image")
    image_url = image.get("href") if image is not None else None

    return ParsedEpisode(
        guid=guid,
        title=title,
        description=_clean_html(
            _text(_find_local(item, "encoded"))
            or _text(item.find("description"))
            or _text(_find_local(item, "summary"))
        ),
        published_at=published,
        duration_s=_parse_duration(_text(_find_local(item, "duration"))),
        episode_number=_int(_text(_find_local(item, "episode"))),
        season=_int(_text(_find_local(item, "season"))),
        episode_type=_text(_find_local(item, "episodeType")),
        explicit=_parse_bool(_text(_find_local(item, "explicit"))),
        audio_url=audio_url,
        audio_type=audio_type,
        audio_bytes=audio_bytes,
        page_url=page_url,
        image_url=image_url,
        raw_item_xml=ET.tostring(item, encoding="unicode"),
    )


# --------------------------------------------------------------------- atom --


def _parse_atom(root: ET.Element) -> ParsedFeed:
    channel = ParsedChannel(
        title=_text(_find_local(root, "title")),
        description=_clean_html(
            _text(_find_local(root, "subtitle")) or _text(_find_local(root, "summary"))
        ),
        language=_normalize_language(root.get("{http://www.w3.org/XML/1998/namespace}lang")),
    )
    for child in root:
        if _local(child.tag) == "link" and child.get("rel") in (None, "alternate"):
            channel.website_url = child.get("href")
            break

    episodes: List[ParsedEpisode] = []
    for entry in root:
        if _local(entry.tag) != "entry":
            continue
        audio_url = audio_type = None
        page_url = None
        for link in entry:
            if _local(link.tag) != "link":
                continue
            rel, href = link.get("rel"), link.get("href")
            if rel == "enclosure" and href:
                audio_url, audio_type = href, link.get("type")
            elif rel in (None, "alternate") and href and not page_url:
                page_url = href

        guid = _text(_find_local(entry, "id")) or audio_url or page_url or ""
        if not guid:
            continue
        episodes.append(
            ParsedEpisode(
                guid=guid,
                title=_text(_find_local(entry, "title")),
                description=_clean_html(
                    _text(_find_local(entry, "content")) or _text(_find_local(entry, "summary"))
                ),
                published_at=_parse_date(
                    _text(_find_local(entry, "published")) or _text(_find_local(entry, "updated"))
                ),
                audio_url=audio_url,
                audio_type=audio_type,
                page_url=page_url,
                raw_item_xml=ET.tostring(entry, encoding="unicode"),
            )
        )
    return ParsedFeed(channel=channel, episodes=episodes)


# ------------------------------------------------------------------ helpers --


def _local(tag) -> str:
    tag = str(tag)
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_local(parent: ET.Element, name: str) -> Optional[ET.Element]:
    """First *direct child* with this local name.

    Direct children only: a descendant search on <channel> happily returns a
    value from inside some <item>.
    """
    for child in parent:
        if _local(child.tag) == name:
            return child
    return None


def _text(element) -> Optional[str]:
    if element is None:
        return None
    if isinstance(element, str):
        return element.strip() or None
    text = "".join(element.itertext()).strip()
    return text or None


def _clean_html(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    from html import unescape

    text = _TAG_RE.sub(" ", unescape(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _int(value) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _dedupe(values: List[str]) -> List[str]:
    seen, out = set(), []
    for value in values:
        key = value.lower()
        if key not in seen:
            seen.add(key)
            out.append(value)
    return out


def _parse_bool(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in ("yes", "true", "1", "explicit")


def _normalize_language(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return value.strip().lower().replace("_", "-") or None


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
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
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
    try:
        numbers = [int(part) for part in value.split(":")]
    except ValueError:
        return None
    seconds = 0
    for number in numbers:
        seconds = seconds * 60 + number
    return seconds


def _sanitize(data: bytes) -> bytes:
    """Repair the malformations that are endemic in real podcast feeds.

    Three passes: HTML entities XML does not define (`&nbsp;`) become numeric
    references, bare ampersands are escaped, and control characters are dropped.
    Nothing else is touched -- this is repair, not reformatting.
    """
    data = data.lstrip(b"\xef\xbb\xbf").lstrip()

    def replace(match):
        name = match.group(1).decode("ascii", errors="replace")
        if name in _XML_ENTITIES:
            return match.group(0)
        codepoint = html.entities.name2codepoint.get(name)
        if codepoint:
            return ("&#%d;" % codepoint).encode("ascii")
        # An entity XML has never heard of. Escaping the ampersand turns it
        # into literal text instead of a fatal parse error.
        return b"&amp;" + match.group(1) + b";"

    data = _ENTITY_RE.sub(replace, data)
    data = _BARE_AMP_RE.sub(b"&amp;", data)
    return _CONTROL_RE.sub(b"", data)
