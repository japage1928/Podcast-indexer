"""Podcast moment-search tool (v1).

Pipeline: RSS feeds with transcripts -> raw SQLite tables -> timestamped chunks
-> FTS5 index -> `search()`.

The public surface is deliberately tiny:

    from podcast_indexer import search
    for moment in search("prompt caching"):
        print(moment.timestamp, moment.episode_title, moment.snippet)
"""

from .search import search, search_one_line  # noqa: F401

__version__ = "1.0.0"
__all__ = ["search", "search_one_line", "__version__"]
