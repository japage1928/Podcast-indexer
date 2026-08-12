"""Command line interface.

    python3 main.py sync                 fetch feeds + transcripts, then index
    python3 main.py search "topic"       query the index
    python3 main.py index --rebuild      re-chunk from raw, no network
    python3 main.py check-feeds          which feeds actually ship transcripts
    python3 main.py stats                what is in the database
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import List, Optional, Sequence

from .config import ChunkParams, Config, DEFAULT_DB_PATH, DEFAULT_FEEDS_PATH, load_feeds
from .db import Fts5Unavailable, connect, table_counts
from .fetchers.http import HttpClient, HttpError
from .fetchers.rss import FeedFetcher, FeedParseError
from .indexer import index_pending
from .search import search
from .storage import Storage
from .sync import sync


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="podcast-indexer",
        description="Ingest podcast transcripts and search them by moment.",
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite file")
    subparsers = parser.add_subparsers(dest="command")

    sync_parser = subparsers.add_parser("sync", help="fetch feeds and transcripts, then index")
    sync_parser.add_argument("--feed", action="append", dest="feeds", metavar="URL",
                             help="feed URL (repeatable); overrides the feeds file")
    sync_parser.add_argument("--feeds-file", type=Path, default=DEFAULT_FEEDS_PATH)
    sync_parser.add_argument("--max-episodes", type=int, default=25,
                             help="transcripts to download per feed per run, 0 = no cap")
    sync_parser.add_argument("--workers", type=int, default=4, help="parallel downloads")
    sync_parser.add_argument("--timeout", type=float, default=30.0)
    sync_parser.add_argument("--no-transcripts", action="store_true",
                             help="ingest feed metadata only")
    sync_parser.add_argument("--no-index", action="store_true", help="skip the indexing step")
    sync_parser.add_argument("--force-transcripts", action="store_true",
                             help="re-download transcripts already on file")

    index_parser = subparsers.add_parser("index", help="re-chunk and re-index from raw storage")
    index_parser.add_argument("--rebuild", action="store_true",
                              help="drop every chunk and rebuild (no network)")
    index_parser.add_argument("--target-chars", type=int, default=ChunkParams.target_chars)
    index_parser.add_argument("--max-chars", type=int, default=ChunkParams.max_chars)
    index_parser.add_argument("--overlap-chars", type=int, default=ChunkParams.overlap_chars)

    search_parser = subparsers.add_parser("search", help="search indexed moments")
    search_parser.add_argument("query", nargs="+")
    search_parser.add_argument("-n", "--limit", type=int, default=10)
    search_parser.add_argument("--podcast", help="filter by podcast title or feed URL substring")
    search_parser.add_argument("--since", help="only episodes published on/after YYYY-MM-DD")
    search_parser.add_argument("--per-episode", type=int, default=None,
                               help="cap moments returned per episode")
    search_parser.add_argument("--prefix", action="store_true", help="prefix-match every term")
    search_parser.add_argument("--raw", action="store_true", help="pass query to FTS5 verbatim")
    search_parser.add_argument("--full", action="store_true", help="print the whole chunk")
    search_parser.add_argument("--json", action="store_true", help="emit JSON lines")

    check_parser = subparsers.add_parser(
        "check-feeds", help="report which feeds publish transcripts (writes nothing)"
    )
    check_parser.add_argument("--feed", action="append", dest="feeds", metavar="URL")
    check_parser.add_argument("--feeds-file", type=Path, default=DEFAULT_FEEDS_PATH)
    check_parser.add_argument("--timeout", type=float, default=30.0)

    subparsers.add_parser("stats", help="row counts and coverage")
    subparsers.add_parser("feeds", help="list configured feeds and their last sync")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 1

    if args.command == "check-feeds":
        return _cmd_check_feeds(args)

    try:
        conn = connect(args.db)
    except Fts5Unavailable as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    try:
        storage = Storage(conn)
        if args.command == "sync":
            return _cmd_sync(args, storage)
        if args.command == "index":
            return _cmd_index(args, storage)
        if args.command == "search":
            return _cmd_search(args, conn)
        if args.command == "stats":
            return _cmd_stats(args, storage, conn)
        if args.command == "feeds":
            return _cmd_feeds(conn)
    finally:
        conn.close()

    parser.print_help()
    return 1


def _cmd_sync(args, storage: Storage) -> int:
    config = Config(
        db_path=args.db,
        feeds_path=args.feeds_file,
        timeout=args.timeout,
        max_episodes_per_feed=max(0, args.max_episodes),
        workers=max(1, args.workers),
    )
    feeds = args.feeds or load_feeds(config.feeds_path)
    if not feeds:
        print(
            "No feeds to sync. Put feed URLs in %s (one per line) or pass --feed URL."
            % config.feeds_path,
            file=sys.stderr,
        )
        return 1

    stats = sync(
        config,
        storage,
        feeds=feeds,
        fetch_transcripts=not args.no_transcripts,
        run_index=not args.no_index,
        force_transcripts=args.force_transcripts,
        progress=print,
    )
    print("\n" + stats.summary())
    return 0 if all(feed.ok for feed in stats.feeds) else 1


def _cmd_index(args, storage: Storage) -> int:
    params = ChunkParams(
        target_chars=args.target_chars,
        max_chars=args.max_chars,
        overlap_chars=args.overlap_chars,
    )
    stats = index_pending(storage, params, rebuild=args.rebuild, progress=print)
    print(stats.summary())
    return 0


def _cmd_search(args, conn) -> int:
    query = " ".join(args.query)
    moments = search(
        query,
        conn=conn,
        limit=args.limit,
        podcast=args.podcast,
        since=args.since,
        per_episode_limit=args.per_episode,
        prefix=args.prefix,
        raw_query=args.raw,
    )
    if not moments:
        print("No moments matched %r." % query)
        return 1

    if args.json:
        for moment in moments:
            print(json.dumps(moment.__dict__, ensure_ascii=False))
        return 0

    for position, moment in enumerate(moments, 1):
        print("%2d. [%s] %s" % (position, moment.timestamp, moment.episode_title or "(untitled)"))
        print("    %s%s" % (moment.podcast or "?",
                            "  %s" % moment.published_at[:10] if moment.published_at else ""))
        print("    %s" % (moment.text if args.full else moment.snippet))
        if moment.deep_link:
            print("    %s" % moment.deep_link)
        print()
    return 0


def _cmd_stats(args, storage: Storage, conn) -> int:
    print("database: %s" % args.db)
    for table, count in table_counts(conn):
        print("  %-22s %d" % (table, count))
    print()
    stats = storage.stats()
    episodes = stats["episodes"] or 1
    print("  episodes with transcript links   %d (%.0f%%)"
          % (stats["episodes_with_transcript_refs"],
             100.0 * stats["episodes_with_transcript_refs"] / episodes))
    print("  episodes indexed                 %d" % stats["indexed_episodes"])
    print("  searchable moments               %d" % stats["chunks"])
    if stats["chunks"]:
        print("  moments with a timestamp         %d (%.0f%%)"
              % (stats["timed_chunks"], 100.0 * stats["timed_chunks"] / stats["chunks"]))
    return 0


def _cmd_feeds(conn) -> int:
    rows = conn.execute(
        """
        SELECT f.feed_url, f.title, f.last_fetched_at, f.last_status, f.last_error,
               (SELECT COUNT(*) FROM raw_episodes e WHERE e.feed_id = f.id) AS episodes
        FROM feeds f ORDER BY f.title
        """
    ).fetchall()
    if not rows:
        print("No feeds synced yet.")
        return 0
    for row in rows:
        print("%s" % (row["title"] or "(untitled)"))
        print("  %s" % row["feed_url"])
        print("  %d episode(s); last fetch %s (status %s)"
              % (row["episodes"], row["last_fetched_at"] or "never", row["last_status"]))
        if row["last_error"]:
            print("  error: %s" % row["last_error"])
    return 0


def _cmd_check_feeds(args) -> int:
    feeds: List[str] = args.feeds or load_feeds(args.feeds_file)
    if not feeds:
        print("No feeds to check.", file=sys.stderr)
        return 1

    fetcher = FeedFetcher(HttpClient(timeout=args.timeout))
    failures = 0
    for url in feeds:
        print("\n%s" % url)
        try:
            result = fetcher.fetch(url)
        except (HttpError, FeedParseError) as exc:
            failures += 1
            print("  UNREACHABLE: %s" % exc)
            continue

        episodes = result.episodes
        with_transcripts = [e for e in episodes if e.transcripts]
        types = Counter(
            (ref.mime_type or "unknown")
            for episode in episodes
            for ref in episode.transcripts
        )
        title = result.meta.title if result.meta else "(untitled)"
        print("  %s" % title)
        print("  %d episode(s), %d with a <podcast:transcript> link (%.0f%%)"
              % (len(episodes), len(with_transcripts),
                 100.0 * len(with_transcripts) / max(1, len(episodes))))
        if types:
            print("  formats: %s" % ", ".join("%s x%d" % (t, n) for t, n in types.most_common()))
            sample = with_transcripts[0]
            print("  sample:  %s" % sample.transcripts[0].url)
        else:
            failures += 1
            print("  no transcripts declared -- not usable for this tool")
    print()
    return 0 if failures == 0 else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
