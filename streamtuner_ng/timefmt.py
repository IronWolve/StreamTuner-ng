"""Times shown to the user: always the computer's own time zone, e.g. ``2026-11-06 1:45 PM``.

Stored values stay UTC (or epoch seconds); only what is drawn is converted. A one-digit hour is
padded with a digit-wide space so the minutes of a column line up.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone

PAD = " "                       # a space as wide as a digit
_ISO = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?)?\s*(Z|[+-]\d{2}:?\d{2})?$",
    re.I,
)
_HAS_TIME = re.compile(r"\d{2}:\d{2}")


def clock(moment: datetime) -> str:
    """'1:45 PM' (hour padded to two characters)."""
    hour = moment.hour % 12 or 12
    return f"{PAD if hour < 10 else ''}{hour}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def stamp(moment: datetime) -> str:
    """'2026-11-06 1:45 PM'."""
    return f"{moment:%Y-%m-%d} {clock(moment)}"


def from_epoch(seconds: float) -> datetime:
    if not math.isfinite(seconds):
        raise ValueError("timestamp must be finite")
    try:
        return datetime.fromtimestamp(seconds)               # naive local time
    except (OSError, OverflowError, ValueError):
        # Windows rejects epoch values whose local time falls before 1970-01-01.
        utc_dt = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
        offset = datetime.now().astimezone().utcoffset() or timedelta(0)
        return (utc_dt + offset).replace(tzinfo=None)


def parse_utc(text: object) -> datetime | None:
    """A UTC date/time text (ISO style, with or without 'T', 'Z' or an offset) or epoch seconds, as local time.
    A bare date with no time or zone (YYYY-MM-DD) is returned as naive local midnight on that day."""
    if isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        try:
            return from_epoch(float(text))
        except (OverflowError, OSError, ValueError):
            return None
    match = _ISO.match(str(text or "").strip())
    if not match:
        return None
    year, month, day, hour, minute, second, zone = match.groups()
    try:
        if hour is None and not zone:
            return datetime(int(year), int(month), int(day))
        moment = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0),
                          tzinfo=timezone.utc)
        if zone and zone.upper() != "Z":
            sign = 1 if zone[0] == "+" else -1
            digits = zone[1:].replace(":", "")
            tz_h, tz_m = int(digits[:2]), int(digits[2:4])
            if not (0 <= tz_h <= 23 and 0 <= tz_m <= 59):
                return None
            moment -= sign * timedelta(hours=tz_h, minutes=tz_m)
        return moment.astimezone().replace(tzinfo=None)
    except (ValueError, OverflowError, OSError):
        return None


def local_stamp(text: object) -> str:
    """A stored UTC date as local '2026-11-06 1:45 PM'; text that is not a date is returned unchanged."""
    moment = parse_utc(text)
    if moment is None:
        return str(text or "")
    if not isinstance(text, (int, float)) and not _HAS_TIME.search(str(text)):
        return str(text).strip()                     # a date with no time of day is the same day everywhere
    return stamp(moment)


def day_heading(moment: datetime, today: date | None = None) -> str:
    today = today or date.today()
    if moment.date() == today:
        return "Today"
    if moment.date() == today - timedelta(days=1):
        return "Yesterday"
    return f"{moment:%A} {moment.day} {moment:%B %Y}"
