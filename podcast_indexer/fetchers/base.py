"""The transcript-fetcher seam.

Implement `fetch()` and the rest of the pipeline works unchanged. The contract
is narrow on purpose:

    input   an EpisodeRef (guid, title, audio_url, declared transcript refs)
    output  a TranscriptDoc, or None if this fetcher has nothing for it
    raises  only for genuine errors worth recording; "no transcript" is None

`TranscriptDoc.body` is stored verbatim in `raw_transcripts` and parsed later
by `formats.parse_transcript`, so a fetcher may emit any supported format --
WebVTT, SRT, JSON, HTML or plain text -- as long as `mime_type` says which.
"""

from __future__ import annotations

from typing import Optional

try:  # Protocol is 3.8+; typing_extensions is not a dependency.
    from typing import Protocol, runtime_checkable
except ImportError:  # pragma: no cover
    Protocol = object  # type: ignore

    def runtime_checkable(cls):  # type: ignore
        return cls


from ..models import EpisodeRef, TranscriptDoc


@runtime_checkable
class TranscriptFetcher(Protocol):
    """Anything that can produce a transcript for an episode."""

    name: str

    def fetch(self, episode: EpisodeRef) -> Optional[TranscriptDoc]:
        ...
