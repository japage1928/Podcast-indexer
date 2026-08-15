"""Organic ranking (spec §6).

Four inputs, blended in the priority the spec sets out:

    1. query relevance      bm25 from the search backend
    2. engagement           Pod Hunter's own popularity, from observed activity
    3. freshness            is this show still publishing
    4. personalization      this user's interests and behaviour

Each component is normalized to roughly 0..1 before weighting, so tuning a
weight in `config.RankingWeights` has a predictable effect rather than being
swamped by whichever signal happens to have the largest raw range.

Sponsored placement is absent from this module on purpose. Sponsored slots are
fetched separately and merged as labelled results, so no amount of spend can
move an organic position.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

from ..config import CONFIG, RankingWeights
from ..db import as_datetime
from ..models import EpisodeHit, PodcastHit

SORT_MODES = (
    ("relevance", "Relevance"),
    ("popular", "Popularity"),
    ("trending", "Trending"),
    ("newest", "Newest"),
    ("reviewed", "Most reviewed"),
    ("alphabetical", "A-Z"),
    ("personalized", "For you"),
)


def normalize_relevance(raw_bm25: float) -> float:
    """bm25 is negative and unbounded; map it to 0..1, higher is better."""
    strength = max(0.0, -float(raw_bm25))
    return strength / (strength + 5.0)


def normalize_engagement(popularity: Optional[float]) -> float:
    value = max(0.0, float(popularity or 0.0))
    return value / (value + 25.0)


def freshness(last_published: Optional[str], now: Optional[datetime] = None) -> float:
    """1.0 for a show that published this week, decaying over two years.

    Never returns 0: an inactive podcast is still a real podcast and stays
    findable (spec §13). It just should not outrank a live one on a tie.
    """
    if not last_published:
        return 0.15
    now = now or datetime.now(timezone.utc)
    published = as_datetime(last_published)
    if published is None:
        return 0.15
    days = max(0.0, (now - published).total_seconds() / 86400.0)
    if days <= 7:
        return 1.0
    # Half-life of ~180 days, floored so old shows keep a foothold.
    return max(0.15, math.exp(-(days - 7) / 260.0))


def blend(hit: PodcastHit, personalization: float = 0.0,
          weights: Optional[RankingWeights] = None) -> float:
    weights = weights or CONFIG.ranking
    return round(
        weights.relevance * hit.relevance
        + weights.engagement * normalize_engagement(hit.popularity)
        + weights.freshness * freshness(hit.last_published)
        + weights.personalization * max(-1.0, min(1.0, personalization)),
        6,
    )


def blend_episode(hit: EpisodeHit, personalization: float = 0.0,
                  weights: Optional[RankingWeights] = None) -> float:
    weights = weights or CONFIG.ranking
    return round(
        weights.relevance * hit.relevance
        + weights.freshness * freshness(hit.published_at)
        + weights.personalization * max(-1.0, min(1.0, personalization)),
        6,
    )


def apply(hits: List[PodcastHit], affinity: Optional[Dict[int, float]] = None,
          sort: str = "relevance",
          weights: Optional[RankingWeights] = None) -> List[PodcastHit]:
    """Score and order podcast hits.

    `affinity` maps podcast_id -> personalization score in -1..1, produced by
    the recommender. Absent or empty means anonymous, which simply zeroes that
    term rather than taking a different code path.
    """
    affinity = affinity or {}
    for hit in hits:
        hit.score = blend(hit, affinity.get(hit.podcast_id, 0.0), weights)

    if sort == "popular":
        key = lambda h: (-h.popularity, -h.score)
    elif sort == "trending":
        key = lambda h: (-h.trending, -h.score)
    elif sort == "newest":
        key = lambda h: (_date_key(h.last_published), -h.score)
    elif sort == "reviewed":
        key = lambda h: (-h.review_count, -(h.rating_avg or 0), -h.score)
    elif sort == "alphabetical":
        key = lambda h: ((h.title or "").lower(), -h.score)
    elif sort == "personalized":
        key = lambda h: (-(affinity.get(h.podcast_id, 0.0)), -h.score)
    else:
        key = lambda h: -h.score
    return sorted(hits, key=key)


def apply_episodes(hits: List[EpisodeHit], affinity: Optional[Dict[int, float]] = None,
                   sort: str = "relevance",
                   weights: Optional[RankingWeights] = None) -> List[EpisodeHit]:
    affinity = affinity or {}
    for hit in hits:
        hit.score = blend_episode(hit, affinity.get(hit.podcast_id, 0.0), weights)
    if sort == "newest":
        return sorted(hits, key=lambda h: (_date_key(h.published_at), -h.score))
    if sort == "alphabetical":
        return sorted(hits, key=lambda h: ((h.title or "").lower(), -h.score))
    return sorted(hits, key=lambda h: -h.score)


def _date_key(value) -> str:
    """Sort key that puts newest first and undated last.

    Normalizes through `as_datetime` first: the column arrives as ISO text from
    SQLite and as a datetime from Postgres, and slicing a datetime raises.
    """
    moment = as_datetime(value)
    if moment is None:
        return ""
    text = moment.strftime("%Y-%m-%dT%H:%M:%S")
    return "".join(chr(255 - ord(c)) if ord(c) < 255 else c for c in text)


def diversify(hits: Iterable[PodcastHit], max_per_network: int = 3) -> List[PodcastHit]:
    """Stop one network filling the page.

    Applied to discovery shelves, not to explicit search results -- if someone
    searches for a network by name they should get that network.
    """
    seen: Dict[str, int] = {}
    output: List[PodcastHit] = []
    for hit in hits:
        key = (hit.network or "").strip().lower()
        if key:
            count = seen.get(key, 0)
            if count >= max_per_network:
                continue
            seen[key] = count + 1
        output.append(hit)
    return output
