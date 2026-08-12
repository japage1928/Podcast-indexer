"""Fetchers: everything that talks to the outside world.

`base.TranscriptFetcher` is the seam. Today `transcripts.RssTranscriptFetcher`
implements it by downloading a `<podcast:transcript>` URL; tomorrow
`whisper.WhisperTranscriptFetcher` will implement it by transcribing the audio.
Storage, chunking, indexing and search do not know or care which one ran.
"""

from .base import TranscriptFetcher  # noqa: F401
from .http import HttpClient, HttpError, HttpResponse  # noqa: F401
from .rss import FeedFetcher, parse_feed  # noqa: F401
from .transcripts import RssTranscriptFetcher  # noqa: F401

__all__ = [
    "TranscriptFetcher",
    "HttpClient",
    "HttpError",
    "HttpResponse",
    "FeedFetcher",
    "parse_feed",
    "RssTranscriptFetcher",
]
