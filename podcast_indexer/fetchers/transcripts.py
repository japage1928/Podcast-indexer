"""The v1 transcript fetcher: download what the feed already published."""

from __future__ import annotations

from typing import List, Optional, Sequence

from ..config import PREFERRED_TRANSCRIPT_TYPES
from ..models import EpisodeRef, TranscriptDoc, TranscriptRef
from .http import HttpError

UNSUPPORTED_TYPES = ("application/pdf", "application/zip", "audio/", "video/", "image/")


class RssTranscriptFetcher:
    """Fetches a `<podcast:transcript>` URL declared in the feed.

    Tries the declared formats best-first and returns the first one that
    downloads. Returns None when the episode declares no usable transcript --
    that is a normal outcome, not an error.
    """

    name = "rss"

    def __init__(
        self,
        transport,
        preferred_types: Sequence[str] = PREFERRED_TRANSCRIPT_TYPES,
    ):
        self.transport = transport
        self.preferred_types = tuple(preferred_types)

    def fetch(self, episode: EpisodeRef) -> Optional[TranscriptDoc]:
        candidates = self.rank(episode.transcripts)
        if not candidates:
            return None

        last_error: Optional[Exception] = None
        for ref in candidates:
            try:
                response = self.transport.get(ref.url, accept=ref.mime_type or "*/*")
            except HttpError as exc:
                last_error = exc
                continue
            if response.not_modified or not response.body:
                continue
            return TranscriptDoc(
                body=response.text(),
                source=self.name,
                url=ref.url,
                mime_type=ref.mime_type or response.content_type,
                language=ref.language,
                rel=ref.rel,
                etag=response.etag,
                last_modified=response.last_modified,
            )

        if last_error is not None:
            raise last_error
        return None

    def rank(self, refs: Sequence[TranscriptRef]) -> List[TranscriptRef]:
        usable = [ref for ref in refs if ref.url and not self._unsupported(ref)]

        def sort_key(ref: TranscriptRef):
            mime = (ref.mime_type or "").split(";", 1)[0].strip().lower()
            try:
                rank = self.preferred_types.index(mime)
            except ValueError:
                rank = len(self.preferred_types)
            return (rank, ref.url or "")

        return sorted(usable, key=sort_key)

    @staticmethod
    def _unsupported(ref: TranscriptRef) -> bool:
        mime = (ref.mime_type or "").lower()
        return any(mime.startswith(bad) for bad in UNSUPPORTED_TYPES)
