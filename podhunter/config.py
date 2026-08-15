"""Configuration and tunable weights.

Ranking and scoring constants live here rather than being scattered through
query code, because they are the numbers you will actually want to tune once
real traffic exists.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Tuple, Union

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = Path(os.environ.get("PODHUNTER_DB", PROJECT_ROOT / "podhunter.db"))
USER_AGENT = os.environ.get(
    "PODHUNTER_UA", "PodHunter/1.0 (+https://podhunter.example/crawler)"
)

# V1 market (spec §2). Not hardcoded anywhere else -- widening this is a config
# change, not a code change.
MARKET_LANGUAGES: Tuple[str, ...] = ("en",)


@dataclass(frozen=True)
class QualityWeights:
    """Feed quality signals (spec §11). Sum of positives is 1.0."""

    parses_as_feed: float = 0.20
    has_podcast_metadata: float = 0.15
    has_playable_episodes: float = 0.20
    metadata_completeness: float = 0.15
    has_artwork: float = 0.10
    language_in_market: float = 0.10
    recent_activity: float = 0.10

    # Verdict thresholds.
    auto_publish_at: float = 0.70
    reject_below: float = 0.30

    # Penalties, applied after the positive score.
    spam_penalty: float = 0.50
    tiny_catalog_penalty: float = 0.10


@dataclass(frozen=True)
class RankingWeights:
    """Blend for organic search ranking (spec §6).

    Order matters and is asserted by the tests: relevance dominates, then
    Pod Hunter engagement, then freshness, then personalization. Sponsored
    placement is not in this list and never enters this calculation.
    """

    relevance: float = 1.00
    engagement: float = 0.35
    freshness: float = 0.20
    personalization: float = 0.25

    # bm25 column weights: title beats author beats body.
    podcast_columns: Tuple[float, ...] = (12.0, 6.0, 2.0, 4.0, 3.0, 3.0)
    episode_columns: Tuple[float, ...] = (10.0, 2.0, 4.0)


@dataclass(frozen=True)
class SignalWeights:
    """How much each observed behaviour counts (spec §19).

    Strong signals are actions with intent behind them; weak signals are
    ambient. A click-out is the strongest thing Pod Hunter can actually
    observe -- we never claim to know what happened after the user left.
    """

    strong: Dict[str, float] = field(default_factory=lambda: {
        "follow": 5.0,
        "save_podcast": 4.0,
        "save_episode": 3.0,
        "clickout": 4.0,
        "review": 3.5,
    })
    medium: Dict[str, float] = field(default_factory=lambda: {
        "podcast_view": 1.5,
        "episode_view": 1.0,
        "search_click": 1.5,
        "rating": 2.0,
    })
    weak: Dict[str, float] = field(default_factory=lambda: {
        "search": 0.4,
        "impression": 0.05,
        "browse": 0.2,
    })
    negative: Dict[str, float] = field(default_factory=lambda: {
        "not_interested": -4.0,
        "hide_podcast": -8.0,
        "hide_topic": -6.0,
    })

    def weight(self, kind: str) -> float:
        for table in (self.strong, self.medium, self.weak, self.negative):
            if kind in table:
                return table[kind]
        return 0.0

    def all_kinds(self) -> Dict[str, float]:
        merged: Dict[str, float] = {}
        for table in (self.strong, self.medium, self.weak, self.negative):
            merged.update(table)
        return merged


@dataclass(frozen=True)
class PersonalizationConfig:
    # Behaviour should eventually outweigh stated interests (spec §19), so the
    # interest signal is capped while behaviour is not.
    interest_weight: float = 1.0
    interest_cap: float = 6.0
    behaviour_weight: float = 1.0
    # Half-life in days: a signal is worth half as much after this long, so
    # last year's obsession stops dominating (spec §19).
    half_life_days: float = 45.0
    # Interactions older than this are ignored entirely.
    lookback_days: int = 365
    max_events: int = 2000


@dataclass(frozen=True)
class TrendingConfig:
    """Popular vs trending (spec §23).

    Popular is total observed activity. Trending is *acceleration*: this
    week measured against the weeks before it, which is what lets a small
    show with real momentum outrank a large flat one.
    """

    recent_days: int = 7
    baseline_days: int = 28
    # A show needs this much recent activity before it can trend, so three
    # clicks on a dead feed cannot look like a rocket.
    min_recent_activity: float = 5.0
    smoothing: float = 3.0


@dataclass
class Config:
    # A filesystem path (SQLite) or a postgres:// DSN.
    db_path: Union[str, Path] = DEFAULT_DB_PATH
    user_agent: str = USER_AGENT
    request_timeout: float = 20.0
    crawl_interval_s: int = 86_400
    max_feed_bytes: int = 32 * 1024 * 1024
    crawl_workers: int = 4
    session_days: int = 30
    results_per_page: int = 20
    quality: QualityWeights = QualityWeights()
    ranking: RankingWeights = RankingWeights()
    signals: SignalWeights = field(default_factory=SignalWeights)
    personalization: PersonalizationConfig = PersonalizationConfig()
    trending: TrendingConfig = TrendingConfig()


CONFIG = Config()
