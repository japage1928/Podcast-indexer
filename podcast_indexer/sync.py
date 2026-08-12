"""The orchestrator: fetch feeds -> store raw -> fetch transcripts -> index.

Everything here is resumable and safe to re-run. A second run of an unchanged
feed transfers nothing (conditional GET), inserts nothing (GUID dedup) and
re-indexes nothing (transcript body hash).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

from .config import ChunkParams, Config, load_feeds
from .fetchers.http import HttpClient, HttpError
from .fetchers.rss import FeedFetcher, FeedParseError
from .fetchers.transcripts import RssTranscriptFetcher
from .indexer import IndexStats, index_pending
from .models import EpisodeRef, TranscriptDoc
from .storage import Storage


@dataclass
class FeedResult:
    url: str
    ok: bool = True
    status: Optional[int] = None
    not_modified: bool = False
    error: Optional[str] = None
    episodes_seen: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    transcript_refs: int = 0
    transcripts_fetched: int = 0
    transcripts_unchanged: int = 0
    transcripts_missing: int = 0
    transcripts_failed: int = 0


@dataclass
class SyncStats:
    feeds: List[FeedResult] = field(default_factory=list)
    index: Optional[IndexStats] = None

    def summary(self) -> str:
        inserted = sum(f.inserted for f in self.feeds)
        updated = sum(f.updated for f in self.feeds)
        fetched = sum(f.transcripts_fetched for f in self.feeds)
        failed = [f for f in self.feeds if not f.ok]
        lines = [
            "%d feed(s): %d new episode(s), %d updated, %d transcript(s) downloaded"
            % (len(self.feeds), inserted, updated, fetched)
        ]
        if self.index:
            lines.append(self.index.summary())
        if failed:
            lines.append("%d feed(s) failed: %s" % (len(failed), ", ".join(f.url for f in failed)))
        return "\n".join(lines)


def sync(
    config: Config,
    storage: Storage,
    feeds: Optional[Sequence[str]] = None,
    transport=None,
    fetch_transcripts: bool = True,
    run_index: bool = True,
    force_transcripts: bool = False,
    progress: Optional[Callable[[str], None]] = None,
) -> SyncStats:
    say = progress or (lambda message: None)
    transport = transport or HttpClient(user_agent=config.user_agent, timeout=config.timeout)
    feed_fetcher = FeedFetcher(transport)
    transcript_fetcher = RssTranscriptFetcher(transport)

    urls = list(feeds) if feeds else load_feeds(config.feeds_path)
    if not urls:
        say("No feeds configured. Add some to %s" % config.feeds_path)
        return SyncStats()

    stats = SyncStats()
    for url in urls:
        stats.feeds.append(
            _sync_feed(
                url,
                config,
                storage,
                feed_fetcher,
                transcript_fetcher,
                fetch_transcripts=fetch_transcripts,
                force_transcripts=force_transcripts,
                say=say,
            )
        )

    if run_index:
        say("Indexing...")
        stats.index = index_pending(storage, config.chunk, progress=say)

    return stats


def _sync_feed(
    url: str,
    config: Config,
    storage: Storage,
    feed_fetcher: FeedFetcher,
    transcript_fetcher,
    fetch_transcripts: bool,
    force_transcripts: bool,
    say: Callable[[str], None],
) -> FeedResult:
    result = FeedResult(url=url)
    say("Feed %s" % url)

    etag, last_modified = storage.get_feed_cache(url)
    try:
        fetched = feed_fetcher.fetch(url, etag=etag, last_modified=last_modified)
    except (HttpError, FeedParseError) as exc:
        result.ok = False
        result.error = str(exc)
        storage.upsert_feed(url, status=getattr(exc, "status", None), error=str(exc)[:500])
        say("  ! %s" % exc)
        return result

    result.status = fetched.status
    if fetched.not_modified:
        result.not_modified = True
        storage.upsert_feed(url, status=304)
        say("  unchanged (304)")
        # Still try transcripts: an earlier run may have been interrupted.
        if fetch_transcripts:
            feed_id = storage.feed_ids().get(url)
            if feed_id is not None:
                _fetch_transcripts_for_feed(
                    feed_id, config, storage, transcript_fetcher, result, force_transcripts, say
                )
        return result

    feed_id = storage.upsert_feed(
        url,
        meta=fetched.meta,
        etag=fetched.etag,
        last_modified=fetched.last_modified,
        status=fetched.status,
        error=None,
    )
    if storage.save_snapshot(feed_id, fetched.body, fetched.status, fetched.etag, fetched.last_modified):
        say("  stored new feed snapshot (%d bytes)" % len(fetched.body))

    result.episodes_seen = len(fetched.episodes)
    for episode in fetched.episodes:
        episode_id, action = storage.upsert_episode(feed_id, episode)
        setattr(result, action, getattr(result, action) + 1)
        if episode.transcripts:
            result.transcript_refs += len(episode.transcripts)
            storage.save_transcript_refs(episode_id, episode.transcripts)
        else:
            storage.set_transcript_status(episode_id, "none_declared")

    say(
        "  %s: %d item(s) -> %d new, %d updated, %d unchanged; %d transcript link(s)"
        % (
            fetched.meta.title if fetched.meta and fetched.meta.title else "(untitled)",
            result.episodes_seen,
            result.inserted,
            result.updated,
            result.unchanged,
            result.transcript_refs,
        )
    )

    if fetch_transcripts:
        _fetch_transcripts_for_feed(
            feed_id, config, storage, transcript_fetcher, result, force_transcripts, say
        )
    return result


def _fetch_transcripts_for_feed(
    feed_id: int,
    config: Config,
    storage: Storage,
    fetcher,
    result: FeedResult,
    force: bool,
    say: Callable[[str], None],
) -> None:
    pending = storage.episodes_needing_transcript(
        source=getattr(fetcher, "name", "rss"),
        feed_id=feed_id,
        limit=config.max_episodes_per_feed or None,
        force=force,
    )
    if not pending:
        return
    say("  downloading %d transcript(s)" % len(pending))

    for episode, doc, error in _fetch_all(fetcher, pending, config.workers):
        if error is not None:
            result.transcripts_failed += 1
            storage.set_transcript_status(episode.id, "error", str(error)[:500])
            say("    ! %s: %s" % (episode.title or episode.guid, error))
            continue
        if doc is None:
            result.transcripts_missing += 1
            storage.set_transcript_status(episode.id, "none_usable")
            continue
        _, is_new = storage.save_transcript(episode.id, doc)
        storage.set_transcript_status(episode.id, "fetched", doc.mime_type)
        if is_new:
            result.transcripts_fetched += 1
        else:
            result.transcripts_unchanged += 1


def _fetch_all(
    fetcher, episodes: Sequence[EpisodeRef], workers: int
) -> List[Tuple[EpisodeRef, Optional[TranscriptDoc], Optional[Exception]]]:
    """Download in parallel, hand results back for serial writing.

    Only the network calls fan out; every database write stays on this thread,
    which keeps SQLite happy without any locking ceremony.
    """
    if workers and workers > 1 and len(episodes) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda ep: _safe_fetch(fetcher, ep), episodes))
    else:
        results = [_safe_fetch(fetcher, episode) for episode in episodes]
    return results


def _safe_fetch(
    fetcher, episode: EpisodeRef
) -> Tuple[EpisodeRef, Optional[TranscriptDoc], Optional[Exception]]:
    try:
        return episode, fetcher.fetch(episode), None
    except Exception as exc:
        return episode, None, exc


def default_chunk_params() -> ChunkParams:
    return ChunkParams()
