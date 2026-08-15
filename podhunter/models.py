"""Data carried between layers.

These are transport objects, not ORM rows. The repository layer converts
between them and `sqlite3.Row`, which keeps SQL in one place and means a
Postgres implementation only has to produce the same shapes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional


@dataclass
class ParsedChannel:
    title: Optional[str] = None
    description: Optional[str] = None
    artwork_url: Optional[str] = None
    author: Optional[str] = None
    owner_name: Optional[str] = None
    owner_email: Optional[str] = None
    website_url: Optional[str] = None
    language: Optional[str] = None
    explicit: bool = False
    copyright: Optional[str] = None
    categories: List[str] = field(default_factory=list)
    keywords: List[str] = field(default_factory=list)
    network: Optional[str] = None
    new_feed_url: Optional[str] = None
    generator: Optional[str] = None
    social_links: List[Dict[str, str]] = field(default_factory=list)
    platform_links: List[Dict[str, str]] = field(default_factory=list)
    raw_header_xml: Optional[str] = None


@dataclass
class ParsedEpisode:
    guid: str
    title: Optional[str] = None
    description: Optional[str] = None
    published_at: Optional[datetime] = None
    duration_s: Optional[int] = None
    episode_number: Optional[int] = None
    season: Optional[int] = None
    episode_type: Optional[str] = None
    explicit: bool = False
    audio_url: Optional[str] = None
    audio_type: Optional[str] = None
    audio_bytes: Optional[int] = None
    page_url: Optional[str] = None
    image_url: Optional[str] = None
    raw_item_xml: str = ""


@dataclass
class ParsedFeed:
    channel: ParsedChannel
    episodes: List[ParsedEpisode] = field(default_factory=list)


@dataclass
class QualityResult:
    """Outcome of automated assessment (spec §11)."""

    score: float
    verdict: str  # publish | review | reject
    signals: Dict[str, Any] = field(default_factory=dict)
    reason: Optional[str] = None


@dataclass
class SearchFilters:
    """Every filter in spec §6. All optional; None means "no constraint"."""

    kind: str = "all"  # all | podcast | episode
    category: Optional[str] = None
    language: Optional[str] = None
    explicit: Optional[bool] = None
    status: Optional[str] = None  # active | inactive
    published_after: Optional[str] = None
    published_before: Optional[str] = None
    min_duration_s: Optional[int] = None
    max_duration_s: Optional[int] = None
    cadence: Optional[str] = None  # daily | weekly | biweekly | monthly | rare
    platform: Optional[str] = None
    creator: Optional[str] = None
    network: Optional[str] = None
    trending_only: bool = False
    popular_only: bool = False

    def active(self) -> Dict[str, Any]:
        """Filters the user actually set, for rendering removable chips."""
        defaults = SearchFilters()
        return {
            name: value
            for name, value in self.__dict__.items()
            if value != getattr(defaults, name)
        }


@dataclass
class PodcastHit:
    podcast_id: int
    public_id: str
    slug: str
    title: str
    author: Optional[str] = None
    description: Optional[str] = None
    artwork_url: Optional[str] = None
    network: Optional[str] = None
    categories: List[str] = field(default_factory=list)
    status: str = "active"
    episode_count: int = 0
    last_published: Optional[str] = None
    rating_avg: Optional[float] = None
    review_count: int = 0
    popularity: float = 0.0
    trending: float = 0.0
    score: float = 0.0
    relevance: float = 0.0
    snippet: Optional[str] = None
    sponsored: bool = False
    campaign_id: Optional[int] = None


@dataclass
class EpisodeHit:
    episode_id: int
    public_id: str
    podcast_id: int
    podcast_slug: str
    podcast_title: str
    title: str
    description: Optional[str] = None
    published_at: Optional[str] = None
    duration_s: Optional[int] = None
    artwork_url: Optional[str] = None
    availability: str = "available"
    score: float = 0.0
    relevance: float = 0.0
    snippet: Optional[str] = None


@dataclass
class SearchResults:
    podcasts: List[PodcastHit] = field(default_factory=list)
    episodes: List[EpisodeHit] = field(default_factory=list)
    podcast_total: int = 0
    episode_total: int = 0
    query: str = ""
    took_ms: int = 0
