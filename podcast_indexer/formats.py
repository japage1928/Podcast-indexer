"""Transcript format parsers: everything ends up as a list of `Cue`.

Supported: WebVTT, SubRip (SRT), Podcast Index JSON, Whisper JSON, HTML and
plain text. The first four carry real timings; the last two are parsed
paragraph-by-paragraph and we sniff inline timestamps like `[00:12:34]` when
they are present.

Adding a format means adding one `_parse_*` function and a line in
`parse_transcript` -- nothing downstream changes.
"""

from __future__ import annotations

import json
import re
from html import unescape
from html.parser import HTMLParser
from typing import List, Optional

from .models import Cue

# 00:01:02.345 / 00:01:02,345 / 01:02.345 / 01:02
_TS_RE = re.compile(
    r"(?:(?P<h>\d{1,3}):)?(?P<m>\d{1,2}):(?P<s>\d{1,2})(?:[.,](?P<f>\d{1,3}))?"
)
_CUE_LINE_RE = re.compile(
    r"^\s*(?P<start>[\d:.,]+)\s*-->\s*(?P<end>[\d:.,]+)(?P<settings>\s+.*)?$"
)
# <v Alice>, <v.loud Alice Smith>
_VOICE_RE = re.compile(r"<v(?:\.[^\s>]+)*\s+([^>]+?)\s*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]*>")
# Leading [00:12:34] / (12:34) / 00:12:34 on a line of prose.
_INLINE_TS_RE = re.compile(
    r"^\s*[\[\(]?\s*(?P<ts>\d{1,3}:\d{2}(?::\d{2})?)\s*[\]\)]?\s*[-–]?\s*"
)
_SPEAKER_RE = re.compile(r"^\s*(?P<name>[A-Z][\w.'\- ]{0,40}?)\s*:\s+")


def parse_timestamp(value: str) -> Optional[int]:
    """`00:01:02.345` -> milliseconds. None if it isn't a timestamp."""
    match = _TS_RE.fullmatch(value.strip())
    if not match:
        return None
    hours = int(match.group("h") or 0)
    minutes = int(match.group("m"))
    seconds = int(match.group("s"))
    frac = match.group("f") or ""
    millis = int(frac.ljust(3, "0")) if frac else 0
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def detect_format(
    mime_type: Optional[str], url: Optional[str], body: str
) -> str:
    """Return one of: json, vtt, srt, html, text."""
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if mime in ("application/json", "text/json", "application/json+podcast"):
        return "json"
    if mime == "text/vtt":
        return "vtt"
    if mime in ("application/x-subrip", "application/srt", "text/srt"):
        return "srt"
    if mime in ("text/html", "application/xhtml+xml"):
        return "html"

    path = (url or "").split("?", 1)[0].lower()
    for suffix, fmt in (
        (".json", "json"),
        (".vtt", "vtt"),
        (".srt", "srt"),
        (".html", "html"),
        (".htm", "html"),
        (".txt", "text"),
    ):
        if path.endswith(suffix):
            return fmt

    # Sniff the body as a last resort.
    head = body.lstrip()[:2000]
    if head.startswith("{") or head.startswith("["):
        return "json"
    if head.upper().startswith("WEBVTT"):
        return "vtt"
    if "-->" in head:
        return "srt"
    if re.search(r"<(html|body|p|div|br)\b", head, re.IGNORECASE):
        return "html"
    return "text"


def parse_transcript(
    body: str, mime_type: Optional[str] = None, url: Optional[str] = None
) -> List[Cue]:
    """Parse any supported transcript into cues. Never raises on bad input."""
    if not body or not body.strip():
        return []
    fmt = detect_format(mime_type, url, body)
    try:
        if fmt == "json":
            cues = _parse_json(body)
        elif fmt in ("vtt", "srt"):
            cues = _parse_cue_list(body)
        elif fmt == "html":
            cues = _parse_prose(_html_to_text(body))
        else:
            cues = _parse_prose(body)
    except Exception:
        # A malformed transcript should degrade to "still searchable", not
        # blow up a sync of 200 episodes.
        cues = _parse_prose(body if fmt != "html" else _html_to_text(body))

    if not cues and fmt in ("vtt", "srt", "json"):
        cues = _parse_prose(body)
    return [c for c in cues if c.text]


# --------------------------------------------------------------------- json --


def _parse_json(body: str) -> List[Cue]:
    data = json.loads(body)
    if isinstance(data, dict):
        segments = data.get("segments")
        if segments is None:
            for key in ("cues", "results", "transcript", "items"):
                if isinstance(data.get(key), list):
                    segments = data[key]
                    break
    elif isinstance(data, list):
        segments = data
    else:
        segments = None

    if not isinstance(segments, list):
        return []

    cues: List[Cue] = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        # Podcast Index uses startTime/endTime/body; Whisper uses start/end/text.
        text = _first(seg, "body", "text", "transcript", "content")
        if not isinstance(text, str) or not text.strip():
            continue
        start = _seconds_to_ms(_first(seg, "startTime", "start", "start_time"))
        end = _seconds_to_ms(_first(seg, "endTime", "end", "end_time"))
        speaker = _first(seg, "speaker", "speaker_name", "voice")
        cues.append(
            Cue(
                text=_clean(text),
                start_ms=start,
                end_ms=end,
                speaker=str(speaker).strip() if isinstance(speaker, (str, int)) else None,
            )
        )
    return cues


def _first(mapping: dict, *keys):
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _seconds_to_ms(value) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, str):
        parsed = parse_timestamp(value)
        if parsed is not None:
            return parsed
        try:
            value = float(value)
        except ValueError:
            return None
    try:
        return int(round(float(value) * 1000))
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------- vtt and srt --


def _parse_cue_list(body: str) -> List[Cue]:
    """Parse WebVTT or SRT. They differ only in header and decimal separator."""
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("﻿"):
        text = text[1:]

    cues: List[Cue] = []
    for block in re.split(r"\n\s*\n", text):
        block = block.strip("\n")
        if not block.strip():
            continue
        lines = block.split("\n")
        # Skip WebVTT header and metadata blocks.
        first = lines[0].strip()
        if first.upper().startswith("WEBVTT"):
            continue
        if first.upper().startswith(("NOTE", "STYLE", "REGION")):
            continue

        timing_idx = None
        for idx, line in enumerate(lines[:3]):
            if "-->" in line:
                timing_idx = idx
                break
        if timing_idx is None:
            continue

        match = _CUE_LINE_RE.match(lines[timing_idx])
        if not match:
            continue
        start_ms = parse_timestamp(match.group("start"))
        end_ms = parse_timestamp(match.group("end"))

        payload = "\n".join(lines[timing_idx + 1 :]).strip()
        if not payload:
            continue

        speaker = None
        voice = _VOICE_RE.search(payload)
        if voice:
            speaker = voice.group(1).strip() or None
        payload = _TAG_RE.sub("", payload)
        payload = _clean(unescape(payload))
        if not payload:
            continue
        cues.append(Cue(text=payload, start_ms=start_ms, end_ms=end_ms, speaker=speaker))
    return cues


# --------------------------------------------------------- html and prose --


class _TextExtractor(HTMLParser):
    """Minimal HTML-to-text: keeps block structure, drops script/style."""

    _SKIP = {"script", "style", "head", "meta", "link", "noscript"}
    _BLOCK = {
        "p", "div", "br", "li", "tr", "section", "article", "h1", "h2", "h3",
        "h4", "h5", "h6", "blockquote", "pre", "td", "cite",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


def _html_to_text(body: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(body)
        parser.close()
    except Exception:
        return _TAG_RE.sub(" ", body)
    return parser.text()


def _parse_prose(body: str) -> List[Cue]:
    """Split prose into paragraph cues, picking up inline timestamps."""
    text = unescape(body).replace("\r\n", "\n").replace("\r", "\n")
    blocks = [b.strip() for b in re.split(r"\n\s*\n|\n(?=\s*[\[\(]?\d{1,3}:\d{2})", text)]

    cues: List[Cue] = []
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        start_ms = None
        ts_match = _INLINE_TS_RE.match(block)
        if ts_match:
            start_ms = parse_timestamp(ts_match.group("ts"))
            block = block[ts_match.end() :]

        speaker = None
        speaker_match = _SPEAKER_RE.match(block)
        if speaker_match:
            candidate = speaker_match.group("name").strip()
            # "Alice:" is a speaker; "Note:" or a whole sentence is not.
            if 1 <= len(candidate.split()) <= 4:
                speaker = candidate

        cleaned = _clean(block)
        if cleaned:
            cues.append(Cue(text=cleaned, start_ms=start_ms, speaker=speaker))
    return cues


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()
