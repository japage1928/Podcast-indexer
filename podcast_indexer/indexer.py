"""Raw transcripts -> chunks -> FTS5. Reads the raw layer, writes the derived one.

This stage never touches the network. `index --rebuild` throws away every chunk
and rebuilds from `raw_transcripts`, which is the whole point of storing raw
bodies in the first place: chunking is a guess, and you will want to change it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from .chunking import chunk_cues
from .config import ChunkParams
from .db import drop_derived
from .formats import parse_transcript
from .storage import Storage


@dataclass
class IndexStats:
    considered: int = 0
    indexed: int = 0
    empty: int = 0
    failed: int = 0
    chunks: int = 0
    untimed: int = 0

    def summary(self) -> str:
        return (
            "indexed %d transcript(s) into %d chunk(s); "
            "%d empty, %d failed, %d without timings"
            % (self.indexed, self.chunks, self.empty, self.failed, self.untimed)
        )


def index_pending(
    storage: Storage,
    params: Optional[ChunkParams] = None,
    rebuild: bool = False,
    progress: Optional[Callable[[str], None]] = None,
) -> IndexStats:
    params = params or ChunkParams()
    version = params.version()
    stats = IndexStats()

    if rebuild:
        drop_derived(storage.conn)

    rows = storage.transcripts_needing_index(version, rebuild=rebuild)
    stats.considered = len(rows)

    for row in rows:
        transcript_id = int(row["id"])
        episode_id = int(row["episode_id"])
        try:
            cues = parse_transcript(row["body"], row["mime_type"], row["url"])
        except Exception as exc:  # a bad transcript must not stop the batch
            storage.replace_chunks(episode_id, transcript_id, [])
            storage.set_index_state(
                transcript_id, version, 0, 0, False, "error", str(exc)[:500]
            )
            stats.failed += 1
            if progress:
                progress("  ! transcript %d failed to parse: %s" % (transcript_id, exc))
            continue

        if not cues:
            storage.replace_chunks(episode_id, transcript_id, [])
            storage.set_index_state(transcript_id, version, 0, 0, False, "empty")
            stats.empty += 1
            continue

        chunks = chunk_cues(cues, params)
        storage.replace_chunks(episode_id, transcript_id, chunks)
        has_timing = any(chunk.start_ms is not None for chunk in chunks)
        storage.set_index_state(
            transcript_id, version, len(chunks), len(cues), has_timing, "ok"
        )
        stats.indexed += 1
        stats.chunks += len(chunks)
        if not has_timing:
            stats.untimed += 1

    return stats
