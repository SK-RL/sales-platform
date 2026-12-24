"""What kind of source a platform is, plus small ingest helpers (F410).

One question decides several ingest rules: does this platform hold the
employer's OWN posting, or a copy of it? A copy must never overwrite the
original's link, and an original must never be swallowed by a copy.
"""
from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

# The employer's own applicant tracking system: the posting is the original,
# and its absence from a healthy board means the role has closed.
DIRECT_ATS: frozenset[str] = frozenset({
    "greenhouse", "lever", "ashby", "workable", "bamboohr", "smartrecruiters",
    "jobvite", "recruitee", "breezy", "personio", "rippling", "jazzhr",
    "teamtailor", "pinpoint", "hireology", "dover", "gem", "zoho", "workday",
})


def is_direct(platform: str | None) -> bool:
    return (platform or "") in DIRECT_ATS


def clip(value, limit: int) -> str:
    """Fit a string into its column. One 600-character location used to fail
    the insert, so that job was lost on every scan."""
    s = "" if value is None else str(value)
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def parse_posted_at(value) -> datetime | None:
    """A posting date in any shape our sources use, as aware UTC, else None.

    ISO 8601, ``2026-12-01 10:00:00 UTC`` (Recruitee), RFC 822 (RSS feeds),
    and unix seconds or milliseconds. Dates in the future or before 2000 are
    parse accidents, not posting dates.
    """
    if value is None or value == "" or isinstance(value, bool):
        return None
    dt: datetime | None = None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit() and len(value.strip()) >= 10):
        n = float(value)
        try:
            dt = datetime.fromtimestamp(n / 1000 if n > 1e11 else n, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        s = value.strip()
        try:
            dt = datetime.fromisoformat(s[:-4] + "+00:00" if s.endswith(" UTC") else s)
        except ValueError:
            try:
                dt = parsedate_to_datetime(s)
            except (TypeError, ValueError, IndexError):
                return None
    if dt is None:
        return None
    dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    if dt.year < 2000 or (dt - now).total_seconds() > 86400:
        return None
    return dt
