"""Duplicate detection (spec §12).

The same show routinely exists under several feeds: a network migration that
left the old feed live, an aggregator republishing, a feed that moved and
declared `<itunes:new-feed-url>`.

Signals are combined into a confidence score. High confidence links the feeds
to one canonical podcast automatically; the middle band opens a
`duplicate_candidates` row for an admin. Automation makes the first call --
humans are never asked to approve every podcast.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

AUTO_MERGE_AT = 0.90
REVIEW_AT = 0.60

# How much each agreeing signal contributes. Calibrated so that the most
# common real duplicate signature -- near-identical title plus the same author
# -- clears REVIEW_AT on its own, while any single signal cannot.
SIGNAL_WEIGHTS = {
    "title": 0.45,
    "author": 0.22,
    "website": 0.15,
    "artwork": 0.10,
    "owner_email": 0.22,
    "episode_guids": 0.55,
    "declared_move": 1.00,
}

# Episode GUIDs are assigned by the publisher and are supposed to be globally
# unique. Two feeds sharing almost all of them are carrying the same content,
# whatever they call themselves.
GUID_OVERLAP_CONCLUSIVE = 0.9

_NOISE_RE = re.compile(
    r"\b(the|a|an|podcast|show|official|with|and|presents|network|radio)\b", re.IGNORECASE
)
_PUNCT_RE = re.compile(r"[^\w\s]+")


def normalize_title(title: Optional[str]) -> str:
    """Strip the words that make two names for one show look different."""
    if not title:
        return ""
    text = _PUNCT_RE.sub(" ", title.lower())
    text = _NOISE_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_url(url: Optional[str]) -> str:
    if not url:
        return ""
    parsed = urlparse(url.strip().lower())
    host = parsed.netloc.replace("www.", "")
    path = parsed.path.rstrip("/")
    return host + path


def title_similarity(left: Optional[str], right: Optional[str]) -> float:
    a, b = normalize_title(left), normalize_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def compare(left: Dict, right: Dict) -> Tuple[float, Dict]:
    """Score how likely two podcast records are the same show.

    `left` and `right` are dicts with title/author/website_url/artwork_url/
    owner_email/episode_guids/new_feed_url/feed_url keys. Returns
    (confidence 0..1, per-signal detail).
    """
    signals: Dict[str, object] = {}
    score = 0.0

    # An explicit <itunes:new-feed-url> pointing at the other feed is a
    # statement of fact from the publisher, not a guess.
    for source, target in ((left, right), (right, left)):
        declared = normalize_url(source.get("new_feed_url"))
        if declared and declared == normalize_url(target.get("feed_url")):
            signals["declared_move"] = True
            return 1.0, signals

    title_score = title_similarity(left.get("title"), right.get("title"))
    signals["title_similarity"] = round(title_score, 3)
    if title_score >= 0.85:
        score += SIGNAL_WEIGHTS["title"] * title_score

    if _both(left, right, "author") and title_similarity(
        left.get("author"), right.get("author")
    ) >= 0.85:
        signals["author_match"] = True
        score += SIGNAL_WEIGHTS["author"]

    if _both(left, right, "website_url") and normalize_url(
        left["website_url"]
    ) == normalize_url(right["website_url"]):
        signals["website_match"] = True
        score += SIGNAL_WEIGHTS["website"]

    if _both(left, right, "artwork_url") and normalize_url(
        left["artwork_url"]
    ) == normalize_url(right["artwork_url"]):
        signals["artwork_match"] = True
        score += SIGNAL_WEIGHTS["artwork"]

    if _both(left, right, "owner_email") and (
        left["owner_email"].strip().lower() == right["owner_email"].strip().lower()
    ):
        signals["owner_email_match"] = True
        score += SIGNAL_WEIGHTS["owner_email"]

    overlap = guid_overlap(left.get("episode_guids") or [], right.get("episode_guids") or [])
    signals["episode_guid_overlap"] = round(overlap, 3)
    if overlap >= 0.5:
        score += SIGNAL_WEIGHTS["episode_guids"] * overlap

    # Titles that are genuinely different veto everything else: two shows from
    # one studio share an author, a website and artwork without being the same.
    # Shared episode GUIDs override the veto -- a rename is exactly the case
    # where the title differs but the content is identical.
    if title_score < 0.55 and overlap < GUID_OVERLAP_CONCLUSIVE:
        signals["title_veto"] = True
        score = min(score, 0.45)

    if overlap >= GUID_OVERLAP_CONCLUSIVE:
        signals["guid_overlap_conclusive"] = True
        score = max(score, AUTO_MERGE_AT + 0.02)

    return round(min(1.0, score), 4), signals


def guid_overlap(left: List[str], right: List[str]) -> float:
    """Jaccard-ish overlap of recent episode GUIDs."""
    left_set, right_set = set(filter(None, left)), set(filter(None, right))
    if not left_set or not right_set:
        return 0.0
    intersection = len(left_set & right_set)
    return intersection / min(len(left_set), len(right_set))


def verdict(confidence: float) -> str:
    if confidence >= AUTO_MERGE_AT:
        return "merge"
    if confidence >= REVIEW_AT:
        return "review"
    return "distinct"


def blocking_keys(record: Dict) -> List[str]:
    """Cheap keys for finding comparison candidates without an O(n^2) scan.

    Only records sharing a key are ever compared, which is what keeps
    deduplication viable at millions of podcasts.
    """
    keys = []
    title = normalize_title(record.get("title"))
    if title:
        keys.append("t:" + title[:24])
        first_words = " ".join(title.split()[:2])
        if first_words:
            keys.append("tw:" + first_words)
    email = (record.get("owner_email") or "").strip().lower()
    if email:
        keys.append("e:" + email)
    website = normalize_url(record.get("website_url"))
    if website:
        keys.append("w:" + website)
    return keys


def _both(left: Dict, right: Dict, key: str) -> bool:
    return bool(left.get(key)) and bool(right.get(key))
