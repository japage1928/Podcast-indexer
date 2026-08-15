"""Listening-platform link classification and construction (spec §15).

Pod Hunter routes people to where they listen; it never hosts audio. Links
come from two places:

  discovered  a URL found in the feed that we recognise as a platform page.
              These are exact and safe to present as-is.
  search      a deterministic search URL on the platform, built from the show
              title. Honest fallback: it lands the user on the platform's
              results for that show rather than pretending we know the id.

`source` on `platform_links` records which of the two a row came from, so the
UI can prefer real links and an admin can tell the difference.
"""

from __future__ import annotations

from typing import Dict, List, Optional
from urllib.parse import quote_plus, urlparse

# host fragment -> platform key
PLATFORM_HOSTS = {
    "podcasts.apple.com": "apple",
    "itunes.apple.com": "apple",
    "open.spotify.com": "spotify",
    "spotify.com": "spotify",
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "music.youtube.com": "youtube_music",
    "podcasts.google.com": "google",
    "overcast.fm": "overcast",
    "pca.st": "pocketcasts",
    "pocketcasts.com": "pocketcasts",
    "castbox.fm": "castbox",
    "player.fm": "playerfm",
    "podbean.com": "podbean",
    "iheart.com": "iheart",
    "amazon.com": "amazon",
    "music.amazon.com": "amazon",
    "audible.com": "audible",
    "stitcher.com": "stitcher",
    "deezer.com": "deezer",
    "tunein.com": "tunein",
    "podchaser.com": "podchaser",
    "goodpods.com": "goodpods",
}

PLATFORM_LABELS = {
    "apple": "Apple Podcasts",
    "spotify": "Spotify",
    "youtube": "YouTube",
    "youtube_music": "YouTube Music",
    "google": "Google Podcasts",
    "overcast": "Overcast",
    "pocketcasts": "Pocket Casts",
    "castbox": "Castbox",
    "playerfm": "Player FM",
    "podbean": "Podbean",
    "iheart": "iHeart",
    "amazon": "Amazon Music",
    "audible": "Audible",
    "stitcher": "Stitcher",
    "deezer": "Deezer",
    "tunein": "TuneIn",
    "podchaser": "Podchaser",
    "goodpods": "Goodpods",
    "website": "Website",
    "rss": "RSS feed",
}

# Order shown in the UI: the platforms most people actually use, first.
PLATFORM_ORDER = [
    "spotify", "apple", "youtube", "pocketcasts", "overcast", "amazon",
    "iheart", "castbox", "playerfm", "tunein", "deezer", "podchaser",
    "youtube_music", "google", "stitcher", "podbean", "audible", "goodpods",
]

SEARCH_TEMPLATES = {
    "spotify": "https://open.spotify.com/search/%s/podcasts",
    "apple": "https://podcasts.apple.com/us/search?term=%s",
    "youtube": "https://www.youtube.com/results?search_query=%s+podcast",
}


def classify_platform(url: Optional[str]) -> Optional[str]:
    """Return the platform key for a URL, or None if it is not a platform."""
    if not url:
        return None
    host = (urlparse(url).netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host in PLATFORM_HOSTS:
        return PLATFORM_HOSTS[host]
    for fragment, platform in PLATFORM_HOSTS.items():
        if host.endswith("." + fragment) or host == fragment:
            return platform
    return None


def platform_label(platform: str) -> str:
    return PLATFORM_LABELS.get(platform, platform.replace("_", " ").title())


def search_links(title: str) -> List[Dict[str, str]]:
    """Deterministic search URLs for the big three.

    Marked `source='search'` by the caller so the UI can label them as
    "search on ..." rather than implying a direct match.
    """
    if not title or not title.strip():
        return []
    encoded = quote_plus(title.strip())
    return [
        {"platform": platform, "url": template % encoded, "source": "search"}
        for platform, template in SEARCH_TEMPLATES.items()
    ]


def sort_platforms(links: List[dict], collapse: bool = True) -> List[dict]:
    """Order links for display, one per platform.

    Collapsing matters after a merge: a show with two feeds accumulates two
    "RSS feed" rows and two generated search links per platform. All of them
    are worth keeping in the database; showing a listener six buttons for three
    destinations is not. A discovered link always wins over a generated one.
    """
    def key(link):
        platform = link.get("platform", "")
        try:
            rank = PLATFORM_ORDER.index(platform)
        except ValueError:
            rank = len(PLATFORM_ORDER)
        return (0 if link.get("source") != "search" else 1, rank, link.get("url") or "")

    ordered = sorted(links, key=key)
    if not collapse:
        return ordered

    seen = set()
    collapsed = []
    for link in ordered:
        platform = link.get("platform", "")
        if platform in seen:
            continue
        seen.add(platform)
        collapsed.append(link)
    # Re-sort so the display order is by platform preference, not by source.
    return sorted(collapsed, key=lambda link: key(link)[1])
