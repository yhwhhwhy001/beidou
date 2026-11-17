"""Parse Retry-After without allowing malformed ancillary headers to decide execution outcomes."""

from __future__ import annotations

import math
import time
from datetime import UTC
from email.utils import parsedate_to_datetime

MAX_RETRY_BACKOFF_SECONDS = 20.0


def _http_date(value: str | None) -> float | None:
    try:
        parsed = parsedate_to_datetime(value or "")
        return parsed.replace(tzinfo=parsed.tzinfo or UTC).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def retry_after_seconds(value: str | None, *, date_header: str | None = None, now: float | None = None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        target = _http_date(value)
        if target is None:
            return None
        reference = _http_date(date_header)
        seconds = max(0.0, target - (reference if reference is not None else time.time() if now is None else now))
    return seconds if math.isfinite(seconds) and seconds >= 0 else None
