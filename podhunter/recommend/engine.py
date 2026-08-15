"""Behavioural recommendations (spec §19, §21, §36).

No model, no embeddings, no LLM. A transparent scoring pass over signals we
already collect, which is both cheaper and easier to debug than the
alternative -- and it produces the training data that a later semantic system
would need anyway.

The shape of it:

    interests   what the user picked at onboarding. Capped, so it provides a
                cold start and then gets out of the way.
    behaviour   what the user actually did, exponentially decayed by age so
                last year's obsession stops dominating.
    negative    "not interested" and "hide" are hard suppressions, not
                soft penalties.

`ProfileVector` is deliberately a plain dict of scores. Swapping in a vector
model means producing the same structure from a different source; `Recommender`
and every caller stay as they are.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set

from ..config import CONFIG
from ..db import utc_ts
from ..repo.events import EventRepo
from ..repo.podcasts import PodcastRepo
from ..repo.users import UserRepo


@dataclass
class ProfileVector:
    """What we believe this person likes, and why."""

    podcast_scores: Dict[int, float] = field(default_factory=dict)
    category_scores: Dict[int, float] = field(default_factory=dict)
    suppressed_podcasts: Set[int] = field(default_factory=set)
    suppressed_categories: Set[int] = field(default_factory=set)
    followed: Set[int] = field(default_factory=set)
    interest_ids: List[int] = field(default_factory=list)
    event_count: int = 0

    @property
    def is_empty(self) -> bool:
        return not self.podcast_scores and not self.category_scores

    def top_categories(self, limit: int = 3) -> List[int]:
        ranked = sorted(self.category_scores.items(), key=lambda kv: -kv[1])
        return [cid for cid, score in ranked[:limit] if score > 0]


@dataclass
class Shelf:
    """One row on the homepage."""

    key: str
    title: str
    kind: str  # podcasts | episodes
    items: List = field(default_factory=list)
    subtitle: Optional[str] = None
    more_url: Optional[str] = None


class Recommender:
    def __init__(self, conn: sqlite3.Connection, config=CONFIG):
        self.conn = conn
        self.config = config
        self.events = EventRepo(conn, config)
        self.users = UserRepo(conn)
        self.podcasts = PodcastRepo(conn)

    # ------------------------------------------------------------- profile --

    def build_profile(self, user_id: Optional[int] = None,
                      anon_id: Optional[str] = None) -> ProfileVector:
        profile = ProfileVector()
        personalization = self.config.personalization

        if user_id:
            user = self.users.get(user_id)
            # Opting out is honoured everywhere by returning an empty profile
            # (spec §41): no stored signal is consulted at all.
            if user and not user["personalization_enabled"]:
                return profile

            profile.interest_ids = self.users.interest_ids(user_id)
            for category_id in profile.interest_ids:
                profile.category_scores[category_id] = personalization.interest_weight

            suppressed = self.users.suppressed(user_id)
            profile.suppressed_podcasts = suppressed["podcasts"]
            profile.suppressed_categories = suppressed["categories"]
            profile.followed = set(self.users.followed_ids(user_id))
            for podcast_id in profile.followed:
                profile.podcast_scores[podcast_id] = (
                    profile.podcast_scores.get(podcast_id, 0.0)
                    + self.config.signals.weight("follow")
                )

        events = self.events.recent_for_actor(user_id, anon_id)
        profile.event_count = len(events)
        now = utc_ts()
        half_life_seconds = max(1.0, personalization.half_life_days * 86400.0)

        for event in events:
            weight = float(event["weight"] or 0.0)
            if weight == 0.0:
                continue
            age = max(0, now - int(event["created_ts"]))
            decayed = weight * math.pow(0.5, age / half_life_seconds)
            if event["podcast_id"]:
                key = int(event["podcast_id"])
                profile.podcast_scores[key] = profile.podcast_scores.get(key, 0.0) + decayed
            if event["category_id"]:
                key = int(event["category_id"])
                profile.category_scores[key] = profile.category_scores.get(key, 0.0) + decayed

        # Interests were seeded above at a fixed weight; behaviour accumulates
        # without a cap. Capping the interest side is what makes behaviour
        # eventually dominate (spec §19).
        for category_id in profile.interest_ids:
            profile.category_scores[category_id] = min(
                profile.category_scores.get(category_id, 0.0), personalization.interest_cap
            )

        # Propagate podcast affinity onto the categories those podcasts sit in,
        # so liking three history shows teaches us "history", not just those shows.
        self._propagate_categories(profile)
        return profile

    def _propagate_categories(self, profile: ProfileVector) -> None:
        if not profile.podcast_scores:
            return
        ids = list(profile.podcast_scores)
        rows = self.conn.execute(
            "SELECT podcast_id, category_id FROM podcast_categories WHERE podcast_id IN (%s)"
            % ",".join("?" * len(ids)),
            ids,
        ).fetchall()
        for row in rows:
            podcast_id, category_id = int(row["podcast_id"]), int(row["category_id"])
            # Damped: a category is a weaker statement than the show itself.
            contribution = profile.podcast_scores[podcast_id] * 0.35
            profile.category_scores[category_id] = (
                profile.category_scores.get(category_id, 0.0) + contribution
            )

    def affinity(self, profile: ProfileVector,
                 podcast_ids: Sequence[int]) -> Dict[int, float]:
        """Score candidates against a profile, normalized to -1..1.

        Used as the personalization term in search ranking, so it must be
        cheap: one query for the candidate set, no per-item work.
        """
        if not podcast_ids or profile.is_empty:
            return {}
        ids = [int(i) for i in podcast_ids]
        rows = self.conn.execute(
            "SELECT podcast_id, category_id FROM podcast_categories WHERE podcast_id IN (%s)"
            % ",".join("?" * len(ids)),
            ids,
        ).fetchall()
        categories: Dict[int, List[int]] = {}
        for row in rows:
            categories.setdefault(int(row["podcast_id"]), []).append(int(row["category_id"]))

        raw: Dict[int, float] = {}
        for podcast_id in ids:
            if podcast_id in profile.suppressed_podcasts:
                raw[podcast_id] = -1.0
                continue
            score = profile.podcast_scores.get(podcast_id, 0.0)
            podcast_categories = categories.get(podcast_id, [])
            if any(cid in profile.suppressed_categories for cid in podcast_categories):
                raw[podcast_id] = -1.0
                continue
            for category_id in podcast_categories:
                score += profile.category_scores.get(category_id, 0.0) * 0.5
            raw[podcast_id] = score

        positives = [value for value in raw.values() if value > 0]
        ceiling = max(positives) if positives else 1.0
        return {
            podcast_id: (-1.0 if value < 0 else round(min(1.0, value / ceiling), 4))
            for podcast_id, value in raw.items()
        }

    # -------------------------------------------------------------- shelves --

    def home_shelves(self, user_id: Optional[int] = None, anon_id: Optional[str] = None,
                     per_shelf: int = 12) -> List[Shelf]:
        """Build the homepage.

        Core shelves stay recognisable; extra ones appear based on what the
        person has actually done (spec §21). An anonymous first-time visitor
        gets popularity and freshness, which is the honest cold start.
        """
        profile = self.build_profile(user_id, anon_id)
        shelves: List[Shelf] = []
        used: Set[int] = set()

        if user_id and profile.followed:
            episode_ids = self.events.newest_episodes(
                limit=per_shelf, podcast_ids=list(profile.followed)
            )
            if episode_ids:
                shelves.append(Shelf(
                    key="following", title="New from shows you follow", kind="episodes",
                    items=episode_ids, more_url="/library?tab=following",
                ))

        for_you = self.for_you(profile, limit=per_shelf, exclude=used)
        if for_you:
            used.update(for_you)
            shelves.append(Shelf(
                key="for_you",
                title="Recommended for You",
                kind="podcasts",
                items=for_you,
                subtitle=None if user_id else "Based on this session",
            ))

        trending = self.events.top_podcasts("trending", per_shelf, exclude=used)
        if trending:
            used.update(trending)
            shelves.append(Shelf(
                key="trending", title="Trending", kind="podcasts", items=trending,
                subtitle="Fastest growing on Pod Hunter this week",
                more_url="/charts/trending",
            ))

        new_episodes = self.events.newest_episodes(limit=per_shelf)
        if new_episodes:
            shelves.append(Shelf(
                key="new_releases", title="New Releases", kind="episodes",
                items=new_episodes, more_url="/search?sort=newest&kind=episode",
            ))

        # Dynamic shelves, driven by what this person's profile actually says.
        for category_id in profile.top_categories(2):
            category = self.conn.execute(
                "SELECT id, name, slug FROM categories WHERE id = ?", (category_id,)
            ).fetchone()
            if not category:
                continue
            ids = self.events.top_podcasts(
                "popularity", per_shelf, category_id=category_id, exclude=used
            )
            if len(ids) >= 3:
                used.update(ids)
                shelves.append(Shelf(
                    key="category_%s" % category["slug"],
                    title="Popular in %s" % category["name"],
                    kind="podcasts", items=ids,
                    more_url="/search?category=%s&sort=popular" % category["slug"],
                ))

        popular = self.events.top_podcasts("popularity", per_shelf, exclude=used)
        if popular:
            shelves.append(Shelf(
                key="popular", title="Popular on Pod Hunter", kind="podcasts",
                items=popular, more_url="/charts/popular",
            ))

        return [shelf for shelf in shelves if shelf.items]

    def for_you(self, profile: ProfileVector, limit: int = 12,
                exclude: Optional[Set[int]] = None) -> List[int]:
        """Candidate generation, then scoring.

        Candidates come from the user's affinity categories plus a popularity
        floor, which keeps the pool small enough to score in one pass while
        still leaving room for discovery.
        """
        exclude = set(exclude or set())
        exclude |= profile.suppressed_podcasts
        # Already-followed shows are not a discovery.
        exclude |= profile.followed

        candidates: List[int] = []
        for category_id in profile.top_categories(4):
            if category_id in profile.suppressed_categories:
                continue
            candidates.extend(self.events.top_podcasts(
                "popularity", limit * 3, category_id=category_id, exclude=exclude
            ))
        candidates.extend(self.events.top_podcasts("trending", limit * 2, exclude=exclude))
        candidates.extend(self.events.top_podcasts("popularity", limit * 2, exclude=exclude))

        ordered: List[int] = []
        seen: Set[int] = set()
        for podcast_id in candidates:
            if podcast_id in seen or podcast_id in exclude:
                continue
            seen.add(podcast_id)
            ordered.append(podcast_id)
        if not ordered:
            return []

        scores = self.affinity(profile, ordered)
        # Fall back to the popularity order when we know nothing about someone.
        if not scores:
            return ordered[:limit]
        ranked = sorted(
            (pid for pid in ordered if scores.get(pid, 0.0) >= 0),
            key=lambda pid: -scores.get(pid, 0.0),
        )
        return ranked[:limit]

    def similar_podcasts(self, podcast_id: int, limit: int = 6) -> List[int]:
        """Shows related to this one.

        Two signals: shared categories, and co-engagement -- people who
        followed or saved this show also engaged with that one. Co-engagement
        is weighted higher because it reflects behaviour rather than taxonomy.
        """
        rows = self.conn.execute(
            """
            SELECT other.podcast_id AS id, COUNT(*) * 3 AS score
            FROM follows mine
            JOIN follows other ON other.user_id = mine.user_id
                              AND other.podcast_id != mine.podcast_id
            WHERE mine.podcast_id = ?
            GROUP BY other.podcast_id
            """,
            (podcast_id,),
        ).fetchall()
        scores: Dict[int, float] = {int(row["id"]): float(row["score"]) for row in rows}

        category_rows = self.conn.execute(
            """
            -- MAX() rather than a bare column: popularity is functionally dependent
            -- on the grouped id, but only SQLite lets you say so implicitly.
            SELECT pc2.podcast_id AS id, COUNT(*) AS shared,
                   MAX(m.popularity) AS popularity
            FROM podcast_categories pc1
            JOIN podcast_categories pc2 ON pc2.category_id = pc1.category_id
                                       AND pc2.podcast_id != pc1.podcast_id
            JOIN podcasts p ON p.id = pc2.podcast_id
            LEFT JOIN podcast_metrics m ON m.podcast_id = pc2.podcast_id
            WHERE pc1.podcast_id = ? AND p.status = 'active' AND p.merged_into IS NULL
            GROUP BY pc2.podcast_id
            ORDER BY shared DESC, popularity DESC
            LIMIT ?
            """,
            (podcast_id, limit * 5),
        ).fetchall()
        for row in category_rows:
            key = int(row["id"])
            scores[key] = scores.get(key, 0.0) + float(row["shared"]) + min(
                2.0, float(row["popularity"] or 0.0) / 25.0
            )

        scores.pop(podcast_id, None)
        return [pid for pid, _ in sorted(scores.items(), key=lambda kv: -kv[1])[:limit]]

    def recommended_episodes(self, profile: ProfileVector, limit: int = 8) -> List[int]:
        """Recent episodes from shows the profile likes but does not follow."""
        candidates = self.for_you(profile, limit=limit * 2)
        if not candidates:
            return []
        return self.events.newest_episodes(limit=limit, podcast_ids=candidates)
