"""Alarms: tell the owner when the AI, a channel or a favourite source stops working.

A problem is reported once it happens ``notify.health_alert_after_failures`` times in a row, through every
channel that still works, and repeated every ``REPEAT`` while it lasts. Other sources are already listed at
the bottom of their group's messages; favourites are polled silently, so they are included here.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from . import log
from .config.schema import Config
from .i18n import t
from .matching.llm import LLMMatcher
from .notify.base import Notification, Report
from .notify.destinations import Destinations
from .notify.dispatch import send_all
from .sources.http import Http
from .state import State, parse_iso

REPEAT = timedelta(days=3)
SOURCE_FAILURES = 3
AI_FAILURES = 3  # the AI has bad moments that the hourly retry absorbs


def record_channels(state: State, results: dict[str, str]) -> None:
    for name, why in results.items():
        state.record_health(f"channel:{name}", not why, why)


def record_ai(state: State, llm: LLMMatcher) -> None:
    if llm.asked:
        state.record_health("ai", llm.scored > 0)
    for name in llm.answered:
        state.record_health(f"ai:{name}", True)
    for name, status in llm.unusable.items():
        state.record_health(f"ai:{name}", False, str(status))


def problems(config: Config, state: State, now: datetime) -> list[tuple[str, str]]:
    """[(key, message)] for what is broken and not reported recently."""
    lang, limit = config.language, config.notify.health_alert_after_failures
    n = config.notify
    enabled = {"ai": {p.name for p in config.llm.providers} if config.llm.enabled else set(),
               "channel": {name for name in ("telegram", "discord", "email", "ntfy", "apprise")
                           if getattr(n, name).enabled}}
    found: list[tuple[str, str]] = []
    for key, info in state.health.items():
        streak = info.get("streak", 0)
        kind, _, name = key.partition(":")
        if streak < (max(limit, AI_FAILURES) if key == "ai" else limit) or (name and name not in enabled.get(kind, set())):
            continue
        if not name and not (kind == "ai" and config.llm.enabled):
            continue
        message = "alarm_channel" if kind == "channel" else "alarm_ai_provider" if name else "alarm_ai"
        found.append((key, t(lang, message, name=name, n=streak, detail=info.get("detail", ""))))
    if "favorites" in config.groups:
        for source in config.sources_for_group("favorites"):
            info = state.runs["sources"].get(source.key, {})
            if info.get("fail_streak", 0) >= max(limit, SOURCE_FAILURES):
                found.append((f"source:{source.key}", t(lang, "alarm_source", name=source.name,
                                                        detail=(info.get("last_error") or "?")[:80])))
    out = []
    for key, message in found:
        last = parse_iso(state.health.get(key, {}).get("alerted_at"))
        if last is None or now - last >= REPEAT:
            out.append((key, message))
    return out


async def alert(config: Config, http: Http, state: State, now: datetime,
                destinations: Destinations | None = None) -> None:
    found = problems(config, state, now)
    if not found:
        return
    log.warn(f"health: {len(found)} problem(s); sending an alarm")
    title = t(config.language, "alarm_title")
    report = Report(title=title, sections=[(t(config.language, "alarm_heading"),
                                            [f"• {message}" for _, message in found])])
    n = Notification("health", title, [], config.language, config.tz, now, priority="high", report=report)
    _, succeeded = await send_all(config, http, n, destinations)
    if succeeded:
        for key, _ in found:
            state.mark_alerted(key, now)
