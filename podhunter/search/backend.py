"""The search seam (spec §37).

Everything in the application talks to `SearchBackend`. The V1 implementation
is SQLite FTS5; swapping in OpenSearch or Postgres means writing another class
with these five methods, not touching a single route or template.

Ranking is deliberately *not* part of the backend contract. Backends return
candidates with a relevance score; `ranking.blend` combines that with
engagement, freshness and personalization. That is what lets the ranking
algorithm evolve without rebuilding the index.
"""

from __future__ import annotations

import re
from typing import List, Optional, Protocol, Sequence, Tuple

from ..models import EpisodeHit, PodcastHit, SearchFilters

OPERATORS = ("AND", "OR", "NOT")
_TERM_STRIP_RE = re.compile(r"[^\w'*\-]+", re.UNICODE)


class SearchBackend(Protocol):
    def search_podcasts(self, query: str, filters: SearchFilters, limit: int,
                        offset: int) -> Tuple[List[PodcastHit], int]:
        ...

    def search_episodes(self, query: str, filters: SearchFilters, limit: int,
                        offset: int) -> Tuple[List[EpisodeHit], int]:
        ...

    def index_podcast(self, podcast_id: int) -> None:
        ...

    def index_episode(self, episode_id: int) -> None:
        ...

    def rebuild(self) -> int:
        ...


def build_match_query(query: str, prefix: bool = False) -> Optional[str]:
    """Turn free user text into a safe FTS5 MATCH expression.

    Users type things like `C++ (2024)` and `"true crime"`. Passing that
    straight to FTS5 raises a syntax error, so every bare term is quoted and
    only deliberate operators survive. Returns None when nothing searchable
    remains.
    """
    if not query or not query.strip():
        return None

    rendered: List[Tuple[str, str]] = []
    for kind, value in _tokenize(query):
        if kind == "word" and value in OPERATORS:
            rendered.append(("op", value))
            continue
        if kind == "phrase":
            text = value.strip()
            if text:
                rendered.append(("term", '"%s"' % text.replace('"', '""')))
            continue
        term = _TERM_STRIP_RE.sub(" ", value).strip()
        wants_prefix = prefix or term.endswith("*")
        term = term.replace("*", " ").strip()
        if not term:
            continue
        rendered.append(
            ("term", '"%s"%s' % (term.replace('"', '""'), "*" if wants_prefix else ""))
        )

    parts: List[str] = []
    for kind, value in rendered:
        if kind == "op":
            if not parts or parts[-1] in OPERATORS:
                continue  # drop dangling/doubled operators
            parts.append(value)
        else:
            if parts and parts[-1] not in OPERATORS:
                parts.append("AND")
            parts.append(value)
    while parts and parts[-1] in OPERATORS:
        parts.pop()
    return " ".join(parts) or None


def _tokenize(query: str) -> List[Tuple[str, str]]:
    tokens: List[Tuple[str, str]] = []
    buffer: List[str] = []
    in_quote = False
    for char in query:
        if char == '"':
            if in_quote:
                tokens.append(("phrase", "".join(buffer)))
            elif buffer:
                tokens.append(("word", "".join(buffer)))
            buffer = []
            in_quote = not in_quote
        elif char.isspace() and not in_quote:
            if buffer:
                tokens.append(("word", "".join(buffer)))
                buffer = []
        else:
            buffer.append(char)
    if buffer:
        tokens.append(("phrase" if in_quote else "word", "".join(buffer)))
    return tokens


def rrf_fuse(*rankings: Sequence[int], k: int = 60) -> List[int]:
    """Reciprocal Rank Fusion -- the hook for semantic search (spec §36).

    When vector search arrives, retrieval becomes:

        keyword_ids = [hit.podcast_id for hit in backend.search_podcasts(...)]
        vector_ids  = vector_index.nearest(embed(query))
        ordered     = rrf_fuse(keyword_ids, vector_ids)

    RRF reads only rank position, never raw scores, so the two systems need no
    score calibration and swapping the embedding model changes nothing here.
    """
    scores: dict = {}
    for ranking in rankings:
        for position, item_id in enumerate(ranking):
            scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (k + position + 1)
    return [item_id for item_id, _ in sorted(scores.items(), key=lambda kv: -kv[1])]
