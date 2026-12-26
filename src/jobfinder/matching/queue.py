"""Jobs waiting for an AI score.

When the AI fails, a scheduled group does not send its new jobs blind: it keeps them and tries again at the
next run (hourly). After ``SEND_UNSCORED_AFTER`` those whose title matches a role family are sent marked as
unscored; the others keep waiting and are dropped after ``KEEP``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..models import Job
from ..state import State, iso, parse_iso
from .rules import eligibility_text

SEND_UNSCORED_AFTER = timedelta(hours=24)
KEEP = timedelta(days=7)
RETRY_AFTER = timedelta(minutes=50)  # just under the hourly tick
MAX_PER_GROUP = 300
DESCRIPTION_CHARS = 4000


def _shorten(description: str) -> str:
    """Cut a long posting, keeping the entry rules a programme states after the cut."""
    if len(description) <= DESCRIPTION_CHARS:
        return description
    rules = eligibility_text(description[DESCRIPTION_CHARS:])
    return description[:DESCRIPTION_CHARS] + (f"\n{rules}" if rules else "")


def entry(job: Job, since: str | None, now: datetime) -> dict[str, Any]:
    return {
        "since": since or iso(now),
        "tried": iso(now),
        "job": {
            "source_key": job.source_key, "native_id": job.native_id, "title": job.title, "url": job.url,
            "company": job.company, "locations": job.locations, "posted_at": iso(job.posted_at),
            "posted_precision": job.posted_precision, "description": _shorten(job.description or ""),
            "source_type": job.source_type, "kind": job.kind,
        },
    }


def load(data: dict[str, Any]) -> Job:
    return Job(**{**data, "posted_at": parse_iso(data.get("posted_at"))})


def expired(item: dict[str, Any], now: datetime) -> bool:
    return now - (parse_iso(item.get("since")) or now) > KEEP


def overdue(item: dict[str, Any], now: datetime) -> bool:
    return now - (parse_iso(item.get("since")) or now) >= SEND_UNSCORED_AFTER


def retry_due(state: State, group: str, now: datetime) -> bool:
    return any(now - (parse_iso(e.get("tried")) or now) >= RETRY_AFTER for e in state.pending.get(group, {}).values())
