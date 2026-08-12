"""Placeholder for the v1.5 Whisper fetcher -- the seam, made concrete.

Not implemented in v1 by design: v1 proves ingest -> index -> search on feeds
that already publish transcripts. What this file establishes is that switching
to local transcription is a swap, not a rewrite.

To implement, fill in `fetch()`:

    1. download `episode.audio_url` to a temp file
    2. run whisper.cpp / faster-whisper over it
    3. hand the segments to `cues_to_podcast_json()`
    4. return a TranscriptDoc with source="whisper"

Then in sync.py use it as the fetcher, or chain it after the RSS one:

    fetcher = FirstAvailable([
        RssTranscriptFetcher(transport),
        WhisperTranscriptFetcher(model_path="models/ggml-base.en.bin"),
    ])

`raw_transcripts.source` records which fetcher produced each body, so an RSS
transcript and a Whisper transcript can coexist for the same episode and you
can re-index off either one without re-fetching.
"""

from __future__ import annotations

import json
from typing import List, Optional, Sequence

from ..models import Cue, EpisodeRef, TranscriptDoc


def cues_to_podcast_json(cues: Sequence[Cue], language: Optional[str] = None) -> str:
    """Serialize cues into the Podcast Index JSON transcript format.

    Chosen as the interchange format because `formats.parse_transcript` already
    reads it, it keeps millisecond timings, and it carries speaker labels.
    """
    segments = []
    for cue in cues:
        segment = {"body": cue.text}
        if cue.start_ms is not None:
            segment["startTime"] = round(cue.start_ms / 1000.0, 3)
        if cue.end_ms is not None:
            segment["endTime"] = round(cue.end_ms / 1000.0, 3)
        if cue.speaker:
            segment["speaker"] = cue.speaker
        segments.append(segment)

    document = {"version": "1.0.0", "segments": segments}
    if language:
        document["language"] = language
    return json.dumps(document, ensure_ascii=False)


class WhisperTranscriptFetcher:
    """Transcribes episode audio locally. Not implemented in v1."""

    name = "whisper"

    def __init__(self, model_path: Optional[str] = None, language: Optional[str] = None):
        self.model_path = model_path
        self.language = language

    def fetch(self, episode: EpisodeRef) -> Optional[TranscriptDoc]:
        raise NotImplementedError(
            "Whisper transcription is v1.5. See the module docstring in "
            "podcast_indexer/fetchers/whisper.py for the four steps."
        )

    def _to_doc(self, cues: List[Cue]) -> TranscriptDoc:
        """Helper a real implementation can call once it has cues."""
        return TranscriptDoc(
            body=cues_to_podcast_json(cues, self.language),
            source=self.name,
            mime_type="application/json",
            language=self.language,
        )


class FirstAvailable:
    """Runs fetchers in order and returns the first transcript found."""

    name = "chain"

    def __init__(self, fetchers: Sequence):
        self.fetchers = list(fetchers)

    def fetch(self, episode: EpisodeRef) -> Optional[TranscriptDoc]:
        last_error: Optional[Exception] = None
        for fetcher in self.fetchers:
            try:
                doc = fetcher.fetch(episode)
            except NotImplementedError:
                raise
            except Exception as exc:  # try the next source
                last_error = exc
                continue
            if doc is not None:
                return doc
        if last_error is not None:
            raise last_error
        return None
