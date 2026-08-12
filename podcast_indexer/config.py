"""Defaults and tunables, in one place.

Anything you would reasonably want to change without reading the rest of the
code lives here.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import List

PACKAGE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_ROOT.parent

DEFAULT_DB_PATH = Path(os.environ.get("PODCAST_INDEXER_DB", PROJECT_ROOT / "podcasts.db"))
DEFAULT_FEEDS_PATH = Path(os.environ.get("PODCAST_INDEXER_FEEDS", PROJECT_ROOT / "feeds.txt"))

USER_AGENT = os.environ.get(
    "PODCAST_INDEXER_UA",
    "podcast-indexer/1.0 (+https://github.com/japage1928/Podcast-indexer)",
)

# Transcript formats we know how to parse, best first. JSON and VTT carry
# speaker labels and reliable cue timings; SRT carries timings only; HTML and
# plain text are last-resort (often untimed).
PREFERRED_TRANSCRIPT_TYPES = (
    "application/json",
    "text/vtt",
    "application/x-subrip",
    "application/srt",
    "text/srt",
    "text/html",
    "text/plain",
)


@dataclass(frozen=True)
class ChunkParams:
    """Controls how a transcript is cut into searchable "moments".

    Defaults aim at roughly 45-60 seconds of speech per chunk: long enough to
    carry a complete thought (so a topic match is meaningful), short enough
    that the returned timestamp drops you at the right place.
    """

    target_chars: int = 700
    max_chars: int = 1100
    overlap_chars: int = 150
    # A pause longer than this usually means a segment/topic boundary.
    max_gap_ms: int = 4000
    max_duration_ms: int = 120_000

    def version(self) -> str:
        """Identity of this chunking configuration.

        Stored per transcript in `index_state`; when it changes, `index` knows
        those transcripts need re-chunking -- without re-fetching anything.
        """
        payload = "|".join(
            str(x)
            for x in (
                "v1",
                self.target_chars,
                self.max_chars,
                self.overlap_chars,
                self.max_gap_ms,
                self.max_duration_ms,
            )
        )
        return "v1-" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:8]


@dataclass
class Config:
    db_path: Path = DEFAULT_DB_PATH
    feeds_path: Path = DEFAULT_FEEDS_PATH
    user_agent: str = USER_AGENT
    timeout: float = 30.0
    # Newest N episodes per feed, 0 = every episode in the feed.
    max_episodes_per_feed: int = 25
    # Parallel transcript downloads. Writes always happen on one thread.
    workers: int = 4
    chunk: ChunkParams = ChunkParams()


def load_feeds(path: Path) -> List[str]:
    """Read feed URLs from a text file, one per line. `#` starts a comment."""
    if not Path(path).exists():
        return []
    feeds: List[str] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            feeds.append(line)
    return feeds
