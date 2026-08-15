"""Operator CLI.

    python3 -m podhunter.cli init                 create the database
    python3 -m podhunter.cli seed feeds.txt       queue candidate feeds
    python3 -m podhunter.cli crawl                one full pipeline pass
    python3 -m podhunter.cli notify               fan out new-episode alerts
    python3 -m podhunter.cli serve                run the web app
    python3 -m podhunter.cli admin <email>        grant admin
    python3 -m podhunter.cli demo                 load sample data to click around
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

from .config import CONFIG, DEFAULT_DB_PATH
from .db import Fts5Unavailable, connect, table_counts
from .ingest.pipeline import Crawler
from .notifications import fan_out_new_episodes
from .repo.admin import DiscoveryRepo, FeedRepo
from .repo.events import EventRepo
from .repo.users import UserRepo
from .search.sql import backend_for


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="podhunter", description="Pod Hunter operations")
    # NOT type=Path: Path() collapses "postgresql://" to "postgresql:/",
    # which makes connect() treat a DSN as a SQLite filename.
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH),
                        help="SQLite file path or postgres:// DSN")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("init", help="create or migrate the database")

    seed = sub.add_parser("seed", help="queue feed or website URLs for discovery")
    seed.add_argument("source", help="file of URLs, or a single URL")
    seed.add_argument("--direct", action="store_true",
                      help="add straight to feeds, skipping discovery")

    crawl = sub.add_parser("crawl", help="run the pipeline over due feeds")
    crawl.add_argument("--limit", type=int, default=100)
    crawl.add_argument("--workers", type=int, default=CONFIG.crawl_workers)
    crawl.add_argument("--feed", type=int, action="append", dest="feed_ids")
    crawl.add_argument("--no-discovery", action="store_true")

    sub.add_parser("discover", help="process the discovery queue only")
    sub.add_parser("analytics", help="recompute popularity and trending")
    sub.add_parser("reindex", help="rebuild the search index")
    sub.add_parser("notify", help="queue notifications for followed shows")
    sub.add_parser("stats", help="row counts")
    sub.add_parser("demo", help="load sample podcasts so the UI has something to show")

    serve = sub.add_parser("serve", help="run the web application")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=5000)
    serve.add_argument("--debug", action="store_true")

    admin = sub.add_parser("admin", help="grant admin to an account")
    admin.add_argument("email")

    user = sub.add_parser("createuser", help="create an account")
    user.add_argument("email")
    user.add_argument("password")
    user.add_argument("--admin", action="store_true")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.command:
        build_parser().print_help()
        return 1

    if args.command == "serve":
        from .web import create_app

        app = create_app(db_path=str(args.db))
        app.run(host=args.host, port=args.port, debug=args.debug)
        return 0

    try:
        conn = connect(args.db)
    except Fts5Unavailable as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    try:
        return _dispatch(args, conn)
    finally:
        conn.close()


def _dispatch(args, conn) -> int:
    if args.command == "init":
        print("Database ready at %s" % args.db)
        for name, count in table_counts(conn):
            print("  %-22s %d" % (name, count))
        return 0

    if args.command == "seed":
        urls = _read_urls(args.source)
        if not urls:
            print("No URLs found in %s" % args.source, file=sys.stderr)
            return 1
        if args.direct:
            repo = FeedRepo(conn)
            for url in urls:
                repo.add(url, source="cli")
            print("Added %d feed(s) directly." % len(urls))
        else:
            added = DiscoveryRepo(conn).enqueue_many(urls, source="cli")
            print("Queued %d new URL(s) for discovery (%d already known)."
                  % (added, len(urls) - added))
        return 0

    if args.command == "crawl":
        crawler = Crawler(conn, config=CONFIG, progress=print)
        if not args.no_discovery:
            promoted = crawler.discover(50)
            if promoted:
                print("Discovery promoted %d feed(s)." % promoted)
        if args.feed_ids:
            summary = crawler.crawl_feeds(args.feed_ids, workers=args.workers)
        else:
            summary = crawler.crawl_due(limit=args.limit, workers=args.workers)
        print(summary.summary())
        for result in summary.results:
            if result.outcome in ("error", "rejected"):
                print("  %-10s %s — %s" % (result.outcome, result.url, result.detail))
            elif result.episodes:
                print("  %-10s %s — %s" % (result.outcome, result.url,
                                           _fmt_episodes(result.episodes)))
        crawler.recompute_analytics()
        return 0

    if args.command == "discover":
        print("Promoted %d feed(s)." % Crawler(conn, config=CONFIG).discover(200))
        return 0

    if args.command == "analytics":
        print("Recomputed metrics for %d podcast(s)."
              % EventRepo(conn, CONFIG).recompute_metrics())
        return 0

    if args.command == "reindex":
        print("Reindexed %d document(s)." % backend_for(conn, CONFIG).rebuild())
        return 0

    if args.command == "notify":
        created = fan_out_new_episodes(conn)
        print("Queued %d notification(s)." % created)
        return 0

    if args.command == "stats":
        for name, count in table_counts(conn):
            print("%-24s %d" % (name, count))
        return 0

    if args.command == "demo":
        from .demo import load_demo_data

        summary = load_demo_data(conn)
        print("Loaded demo data: %s" % summary)
        print("Sign in as demo@podhunter.local / demodemo (admin).")
        return 0

    if args.command == "admin":
        users = UserRepo(conn)
        user = users.get_by_email(args.email)
        if not user:
            print("No account for %s" % args.email, file=sys.stderr)
            return 1
        users.update_settings(int(user["id"]), role="admin")
        print("%s is now an admin." % args.email)
        return 0

    if args.command == "createuser":
        users = UserRepo(conn)
        if users.get_by_email(args.email):
            print("That email already exists.", file=sys.stderr)
            return 1
        user_id = users.create(args.email, args.password,
                               role="admin" if args.admin else "user")
        print("Created user #%d%s." % (user_id, " (admin)" if args.admin else ""))
        return 0

    return 1


def _read_urls(source: str):
    path = Path(source)
    if path.exists():
        return [
            line.split("#", 1)[0].strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.split("#", 1)[0].strip()
        ]
    return [source] if source.startswith("http") else []


def _fmt_episodes(stats: dict) -> str:
    return ", ".join("%s %d" % (key, value) for key, value in stats.items() if value)


if __name__ == "__main__":
    raise SystemExit(main())
