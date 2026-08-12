"""Plain data carried between the fetch, store, index and search stages.

These types are the contract at each seam. A Whisper-based fetcher only has to
produce `TranscriptDoc`/`Cue`; everything downstream is unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional


@dataclass
class TranscriptRef:
    """A `<podcast:transcript>` declaration found in a feed item."""

    url: str
    mime_type: Optional[str] = None
    language: Optional[str] = None
    rel: Optional[str] = None


@dataclass
class FeedMeta:
    title: Optional[str] = None
    description: Optional[str] = None
    link: Optional[str] = None
    image_url: Optional[str] = None
    language: Optional[str] = None
    raw_channel_xml: Optional[str] = None


@dataclass
class RawEpisode:
    """One `<item>`, parsed but not processed."""

    guid: str
    title: Optional[str] = None
    description: Optional[str] = None
    published_at: Optional[datetime] = None
    audio_url: Optional[str] = None
    audio_type: Optional[str] = None
    audio_bytes: Optional[int] = None
    link: Optional[str] = None
    duration_s: Optional[int] = None
    episode_number: Optional[int] = None
    season: Optional[int] = None
    raw_item_xml: str = ""
    transcripts: List[TranscriptRef] = field(default_factory=list)


@dataclass
class TranscriptDoc:
    """A transcript payload exactly as retrieved, plus how we got it."""

    body: str
    source: str = "rss"
    url: Optional[str] = None
    mime_type: Optional[str] = None
    language: Optional[str] = None
    rel: Optional[str] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None


@dataclass
class Cue:
    """One timed line of transcript. `start_ms`/`end_ms` are None if untimed."""

    text: str
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    speaker: Optional[str] = None


@dataclass
class Chunk:
    """A searchable moment: several cues glued together."""

    seq: int
    text: str
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    speaker: Optional[str] = None
    word_count: int = 0


@dataclass
class EpisodeRef:
    """What a transcript fetcher is given to work with."""

    id: int
    guid: str
    title: Optional[str]
    audio_url: Optional[str]
    transcripts: List[TranscriptRef] = field(default_factory=list)


@dataclass
class Moment:
    """A search hit."""

    chunk_id: int
    episode_id: int
    podcast: Optional[str]
    episode_title: Optional[str]
    published_at: Optional[str]
    start_ms: Optional[int]
    end_ms: Optional[int]
    timestamp: str
    snippet: str
    text: str
    score: float
    speaker: Optional[str] = None
    audio_url: Optional[str] = None
    episode_link: Optional[str] = None
    deep_link: Optional[str] = None

    def __str__(self) -> str:  # pragma: no cover - convenience only
        return f"[{self.timestamp}] {self.podcast} - {self.episode_title}: {self.snippet}"
