"""Jinja filters and globals. Presentation only -- no business logic."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from ..ingest.platforms import platform_label
from ..repo.episodes import cadence_label


def register(app) -> None:
    app.jinja_env.filters["duration"] = duration
    app.jinja_env.filters["ago"] = ago
    app.jinja_env.filters["datefmt"] = datefmt
    app.jinja_env.filters["truncate_words"] = truncate_words
    app.jinja_env.filters["compact_number"] = compact_number
    app.jinja_env.filters["platform_label"] = platform_label
    app.jinja_env.filters["cadence"] = cadence_label
    app.jinja_env.filters["stars"] = stars
    # A callable, not a value: a long-running process shouldn't freeze the year
    # at whatever it was when the app booted.
    app.jinja_env.globals["now_year"] = lambda: datetime.now(timezone.utc).year


def duration(seconds: Optional[int]) -> str:
    if not seconds or seconds <= 0:
        return ""
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    if hours:
        return "%dh %dm" % (hours, minutes) if minutes else "%dh" % hours
    if minutes:
        return "%d min" % minutes
    return "%ds" % seconds


def _parse(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except (ValueError, TypeError):
        return None


def ago(value) -> str:
    moment = _parse(value)
    if moment is None:
        return ""
    delta = datetime.now(timezone.utc) - moment
    seconds = delta.total_seconds()
    if seconds < 0:
        return "just now"
    if seconds < 3600:
        return "%dm ago" % max(1, int(seconds // 60))
    if seconds < 86400:
        return "%dh ago" % int(seconds // 3600)
    days = int(seconds // 86400)
    if days < 7:
        return "%dd ago" % days
    if days < 30:
        return "%dw ago" % (days // 7)
    if days < 365:
        return "%dmo ago" % (days // 30)
    years = days // 365
    return "%dy ago" % years


def datefmt(value, fmt: str = "%b %-d, %Y") -> str:
    moment = _parse(value)
    if moment is None:
        return ""
    try:
        return moment.strftime(fmt)
    except ValueError:  # platforms without %-d
        return moment.strftime(fmt.replace("%-d", "%d"))


def truncate_words(text: Optional[str], count: int = 28) -> str:
    if not text:
        return ""
    words = str(text).split()
    if len(words) <= count:
        return " ".join(words)
    return " ".join(words[:count]) + "..."


def compact_number(value) -> str:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return "0"
    if number < 1000:
        return str(number)
    if number < 1_000_000:
        return "%.1fk" % (number / 1000.0) if number < 10_000 else "%dk" % (number // 1000)
    return "%.1fM" % (number / 1_000_000.0)


def stars(rating: Optional[float]) -> str:
    if not rating:
        return ""
    filled = int(round(float(rating)))
    return "★" * max(0, min(5, filled)) + "☆" * max(0, 5 - filled)
