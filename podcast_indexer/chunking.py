"""Cues -> searchable moments.

Transcript cues are far too small to search against: a WebVTT cue is often
five words, which is neither a meaningful match nor a useful timestamp. We glue
consecutive cues into chunks of roughly `target_chars`, and start a new chunk
early at a long pause -- pauses are usually topic boundaries.

Chunks overlap by `overlap_chars` so a phrase that straddles a boundary is
still findable, and so the eventual embedding of each chunk has context on both
sides.
"""

from __future__ import annotations

from collections import Counter
from typing import List, Optional, Sequence

from .config import ChunkParams
from .models import Chunk, Cue


def chunk_cues(cues: Sequence[Cue], params: Optional[ChunkParams] = None) -> List[Chunk]:
    params = params or ChunkParams()
    cues = _split_oversized(cues, params.max_chars)
    if not cues:
        return []

    chunks: List[Chunk] = []
    index = 0
    total = len(cues)
    seq = 0

    while index < total:
        end = index
        length = 0
        while end < total:
            cue = cues[end]
            addition = len(cue.text) + (1 if end > index else 0)
            if end > index:
                if length + addition > params.max_chars:
                    break
                if length >= params.target_chars:
                    break
                if _gap_ms(cues[end - 1], cue) > params.max_gap_ms:
                    break
                if _span_ms(cues[index], cue) > params.max_duration_ms:
                    break
            length += addition
            end += 1

        chunks.append(_build_chunk(seq, cues[index:end]))
        seq += 1

        if end >= total:
            break

        # Step back over the tail for overlap, but never far enough to stall:
        # the next chunk always contains at least one cue we have not chunked.
        start_next = end
        carried = 0
        while start_next > index + 1:
            candidate = cues[start_next - 1]
            if carried + len(candidate.text) > params.overlap_chars:
                break
            start_next -= 1
            carried += len(candidate.text) + 1
        index = start_next

    return chunks


def _build_chunk(seq: int, cues: Sequence[Cue]) -> Chunk:
    text = " ".join(cue.text for cue in cues if cue.text).strip()
    starts = [c.start_ms for c in cues if c.start_ms is not None]
    ends = [c.end_ms for c in cues if c.end_ms is not None]
    if not ends:
        ends = starts

    speakers = Counter(c.speaker for c in cues if c.speaker)
    speaker = speakers.most_common(1)[0][0] if speakers else None

    return Chunk(
        seq=seq,
        text=text,
        start_ms=min(starts) if starts else None,
        end_ms=max(ends) if ends else None,
        speaker=speaker,
        word_count=len(text.split()),
    )


def _gap_ms(previous: Cue, current: Cue) -> int:
    prev_end = previous.end_ms if previous.end_ms is not None else previous.start_ms
    if prev_end is None or current.start_ms is None:
        return 0
    return max(0, current.start_ms - prev_end)


def _span_ms(first: Cue, current: Cue) -> int:
    end = current.end_ms if current.end_ms is not None else current.start_ms
    if first.start_ms is None or end is None:
        return 0
    return max(0, end - first.start_ms)


def _split_oversized(cues: Sequence[Cue], max_chars: int) -> List[Cue]:
    """Break any single cue longer than a whole chunk into word-safe pieces.

    Happens with HTML transcripts that ship as one enormous paragraph.
    Timings, when present, are interpolated across the pieces.
    """
    out: List[Cue] = []
    for cue in cues:
        if len(cue.text) <= max_chars:
            out.append(cue)
            continue

        pieces: List[str] = []
        current: List[str] = []
        size = 0
        for word in cue.text.split():
            if current and size + len(word) + 1 > max_chars:
                pieces.append(" ".join(current))
                current, size = [], 0
            current.append(word)
            size += len(word) + 1
        if current:
            pieces.append(" ".join(current))

        span = None
        if cue.start_ms is not None and cue.end_ms is not None:
            span = max(0, cue.end_ms - cue.start_ms)

        for i, piece in enumerate(pieces):
            start_ms = end_ms = None
            if cue.start_ms is not None:
                if span:
                    start_ms = cue.start_ms + span * i // len(pieces)
                    end_ms = cue.start_ms + span * (i + 1) // len(pieces)
                else:
                    start_ms = cue.start_ms
                    end_ms = cue.end_ms
            out.append(Cue(text=piece, start_ms=start_ms, end_ms=end_ms, speaker=cue.speaker))
    return out
