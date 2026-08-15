"""Automated quality and confidence assessment (spec §11).

Three outcomes, and the reasoning behind each is recorded in
`feed_validations.signals` so an admin looking at a rejected feed can see
exactly which checks failed rather than a bare number.

  publish  high confidence this is a real podcast -> goes live automatically
  review   uncertain -> admin queue
  reject   invalid, spam, or not a podcast -> quarantined, never deleted

The scorer is intentionally boring: transparent additive signals, no model.
Every threshold lives in `config.QualityWeights`.
"""

from __future__ import annotations

import re
from typing import Optional

from ..config import CONFIG, MARKET_LANGUAGES, QualityWeights
from ..models import ParsedFeed, QualityResult

# Words that show up overwhelmingly in scraped/spam feeds.
SPAM_PATTERNS = (
    r"\bfree download\b", r"\bwatch online\b", r"\bfull movie\b", r"\bcrack\b",
    r"\btorrent\b", r"\bviagra\b", r"\bcasino\b", r"\bporn\b",
    r"\bbuy now\b.*\bcheap\b", r"\b(?:123|hd)movies\b", r"\bstreaming free\b",
)
_SPAM_RE = re.compile("|".join(SPAM_PATTERNS), re.IGNORECASE)

# Cheap English detection: no dependency, no model. Function words are a
# strong enough signal for "is this English" on a paragraph of description.
ENGLISH_MARKERS = frozenset("""
the of and to in is that it for on with as was but they this have from are
you we our your his her their what when who how all about more can will
""".split())


def assess(feed: Optional[ParsedFeed], weights: Optional[QualityWeights] = None,
           parse_error: Optional[str] = None) -> QualityResult:
    weights = weights or CONFIG.quality
    signals = {}

    if feed is None:
        return QualityResult(
            score=0.0,
            verdict="reject",
            signals={"parses_as_feed": False, "error": parse_error},
            reason=parse_error or "feed did not parse",
        )

    channel = feed.channel
    episodes = feed.episodes
    score = 0.0

    signals["parses_as_feed"] = True
    score += weights.parses_as_feed

    # Podcast-specific metadata: without any of this it is a blog, not a show.
    has_podcast_metadata = bool(
        channel.author or channel.owner_name or channel.owner_email
        or channel.categories or channel.artwork_url
    )
    signals["has_podcast_metadata"] = has_podcast_metadata
    if has_podcast_metadata:
        score += weights.has_podcast_metadata

    playable = [e for e in episodes if e.audio_url]
    signals["episode_count"] = len(episodes)
    signals["playable_count"] = len(playable)
    if playable:
        score += weights.has_playable_episodes

    completeness = _completeness(channel)
    signals["metadata_completeness"] = round(completeness, 3)
    score += weights.metadata_completeness * completeness

    signals["has_artwork"] = bool(channel.artwork_url)
    if channel.artwork_url:
        score += weights.has_artwork

    language, confidence = detect_language(channel)
    signals["language"] = language
    signals["language_confidence"] = round(confidence, 3)
    in_market = language in MARKET_LANGUAGES
    signals["language_in_market"] = in_market
    if in_market:
        score += weights.language_in_market

    recent = _has_recent_activity(feed)
    signals["recent_activity"] = recent
    if recent:
        score += weights.recent_activity

    spam_hit = _spam_signal(channel, episodes)
    signals["spam"] = spam_hit
    if spam_hit:
        score -= weights.spam_penalty

    if 0 < len(playable) < 2:
        signals["tiny_catalog"] = True
        score -= weights.tiny_catalog_penalty

    score = max(0.0, min(1.0, score))

    # Hard disqualifiers, regardless of score.
    if not playable:
        return QualityResult(score, "reject", signals,
                             "no episodes with playable audio")
    if spam_hit:
        return QualityResult(score, "reject", signals, "matched spam heuristics: %s" % spam_hit)
    if not channel.title:
        return QualityResult(score, "reject", signals, "feed has no title")

    if score >= weights.auto_publish_at:
        verdict, reason = "publish", None
    elif score < weights.reject_below:
        verdict, reason = "reject", "quality score %.2f below floor" % score
    else:
        verdict = "review"
        reason = _review_reason(signals)
    return QualityResult(round(score, 4), verdict, signals, reason)


def _completeness(channel) -> float:
    fields = (
        channel.title, channel.description, channel.author,
        channel.website_url, channel.language, channel.artwork_url,
        channel.categories, channel.owner_name,
    )
    present = sum(1 for value in fields if value)
    return present / len(fields)


def _has_recent_activity(feed: ParsedFeed) -> bool:
    """Published within roughly the last 18 months.

    Not a quality judgement about the show -- an inactive podcast is still a
    real podcast and stays searchable (spec §13). It only affects whether we
    auto-publish or take a closer look.
    """
    from datetime import datetime, timedelta, timezone

    dates = [e.published_at for e in feed.episodes if e.published_at]
    if not dates:
        return False
    newest = max(dates)
    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=timezone.utc)
    return newest >= datetime.now(timezone.utc) - timedelta(days=548)


def _spam_signal(channel, episodes) -> Optional[str]:
    haystack = " ".join(
        filter(None, [channel.title, channel.description, channel.author])
    )
    match = _SPAM_RE.search(haystack)
    if match:
        return match.group(0)

    titles = [e.title for e in episodes[:40] if e.title]
    for title in titles:
        match = _SPAM_RE.search(title)
        if match:
            return match.group(0)

    # A feed whose episodes all share one title is almost always generated.
    if len(titles) >= 8 and len(set(titles)) == 1:
        return "all episode titles identical"
    return None


def detect_language(channel) -> tuple:
    """Return (language_code, confidence).

    Trusts an explicit `<language>` tag; otherwise scores English function
    words in the description. Returns 'und' when there is nothing to go on.
    """
    if channel.language:
        code = channel.language.split("-")[0].lower()
        if code:
            return code, 1.0

    text = " ".join(filter(None, [channel.description, channel.title])) or ""
    words = re.findall(r"[a-z']+", text.lower())
    if len(words) < 12:
        return "und", 0.0
    hits = sum(1 for word in words if word in ENGLISH_MARKERS)
    ratio = hits / len(words)
    # Ordinary English prose runs ~20-40% function words.
    if ratio >= 0.10:
        return "en", min(1.0, ratio / 0.25)
    return "und", ratio


def _review_reason(signals: dict) -> str:
    problems = []
    if not signals.get("has_podcast_metadata"):
        problems.append("thin podcast metadata")
    if not signals.get("has_artwork"):
        problems.append("no artwork")
    if not signals.get("language_in_market"):
        problems.append("language %s outside V1 market" % signals.get("language"))
    if not signals.get("recent_activity"):
        problems.append("no recent episodes")
    if signals.get("tiny_catalog"):
        problems.append("only one playable episode")
    return ", ".join(problems) or "score in the uncertain band"
