"""Configuration schema.

Everything user-specific (companies, roles, locations, schedules) lives in a YAML
file that is kept OUT of the public repository (see docs/PRIVACY.md). Credentials
are never stored in the config: it only names the environment variables that hold
them.
"""

from __future__ import annotations

import re
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-") or "source"


def route_slug(name: str) -> str:
    """The Discord channel name of a chat name: lowercase, letters/digits/_ and dashes only."""
    return re.sub(r"[^\w-]+", "-", name.strip().lower()).strip("-")[:100]


class _Model(BaseModel):
    # coerce_numbers_to_str: YAML turns `2027` into an int; keyword lists expect strings.
    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)


class RoleFamily(_Model):
    """A family of roles you are interested in (e.g. "product management")."""

    name: str
    label: str | None = Field(None, description="Name shown in grouped digests (default: the name).")
    description: str = Field("", description="Free text used by the AI matcher to understand the family.")
    include_any: list[str] = Field(
        default_factory=list, description="Title keywords (any language). Used as rule filter when AI is off."
    )


class Filters(_Model):
    exclude_title_any: list[str] = Field(default_factory=list, description="Hard exclusions on the job title.")
    exclude_text_any: list[str] = Field(
        default_factory=list, description="Hard exclusions on title+description (use sparingly)."
    )
    require_keyword_match: bool | None = Field(
        None,
        description="Require an include_any keyword in the title. Default: only when the AI matcher is disabled.",
    )


class Programs(_Model):
    """Graduate / analyst / talent programmes: listed for months and with entry rules of their own."""

    title_any: list[str] = Field(
        default_factory=list, description="Title keywords that mark a programme ('graduate*' = prefix). Empty = off."
    )
    max_age_days: float = Field(
        45.0, gt=0,
        description="Programmes use this window instead of the group's max_age_days (if longer), and are notified "
                    "even if they were already listed when the source was added.",
    )


class Experience(_Model):
    min_years: float | None = None
    max_years: float | None = None
    hard: bool = Field(False, description="If true, drop jobs whose stated experience is clearly out of range.")


class LocationSpec(_Model):
    country: str | None = Field(None, description="ISO-3166 alpha-2 code or country name (e.g. DE, Germany).")
    city: str | None = None
    aliases: list[str] = Field(default_factory=list, description="Extra spellings for the city/country.")
    include_remote: bool = Field(True, description="Also match 'Remote' jobs in this country.")
    label: str | None = Field(None, description="Name shown in grouped digests (default: city or country name).")
    group: str | None = Field(
        None,
        description="Digest heading shared by several places (Geneva and Zurich under 'Switzerland'). Default: the "
        "label. Only the heading: the same title in two cities is still two offers.",
    )

    @model_validator(mode="after")
    def _need_something(self) -> LocationSpec:
        if not self.country and not self.city:
            raise ValueError("a location needs at least a country or a city")
        return self


class Coverage(_Model):
    """Jobs located elsewhere that mention your market (e.g. 'DACH coverage, based in London')."""

    enabled: bool = True
    text_any: list[str] = Field(
        default_factory=list, description="If the title/description mentions any of these, the location matches."
    )
    search_terms: list[str] = Field(
        default_factory=list,
        description="Extra keyword searches run WITHOUT location filter on sources that support search.",
    )
    only_cities: list[str] = Field(
        default_factory=list, description="Optional: restrict coverage matches to these cities (empty = anywhere)."
    )


class Group(_Model):
    """A notification group: which sources, when, and how the digest looks."""

    label: str | None = None
    kind: Literal["jobs", "summary"] = "jobs"
    times: list[str] = Field(default_factory=list, description="Local times HH:MM (config timezone).")
    weekdays: list[str] | None = Field(None, description="Restrict to weekdays: mon..sun.")
    every_days: int = Field(1, ge=1)
    interval_minutes: int | None = Field(None, ge=5, description="Polling group (e.g. favourites every 10 min).")
    quiet_hours: str | None = Field(None, description="HH:MM-HH:MM local window with no polling.")
    grace_hours: float = Field(
        12.0, gt=0,
        description="How late a missed scheduled slot may still run. GitHub's cron can skip half a day, "
                    "and a late run is harmless (seen jobs are never repeated), so keep it generous.",
    )
    max_age_days: float = Field(3.0, gt=0, description="Only jobs posted (or first seen) within this window.")
    notify_empty: bool = True
    format: Literal["per_job", "digest", "grouped"] = Field(
        "digest", description="per_job, digest, or grouped (compact digest by role family and location)."
    )
    priority: Literal["normal", "high"] = "normal"
    max_items: int = Field(50, ge=1, description="Max jobs listed in one notification (rest go to the feed).")

    @field_validator("times")
    @classmethod
    def _times(cls, v: list[str]) -> list[str]:
        for t in v:
            if not _HHMM.match(t):
                raise ValueError(f"invalid time {t!r}, expected HH:MM")
        return v

    @field_validator("weekdays")
    @classmethod
    def _weekdays(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        out = []
        for d in v:
            k = d.strip().lower()[:3]
            if k not in _WEEKDAYS:
                raise ValueError(f"invalid weekday {d!r}")
            out.append(k)
        return out

    @field_validator("quiet_hours")
    @classmethod
    def _quiet(cls, v: str | None) -> str | None:
        if v is None:
            return v
        parts = v.split("-")
        if len(parts) != 2 or not all(_HHMM.match(p.strip()) for p in parts):
            raise ValueError("quiet_hours must look like 23:00-07:00")
        return v

    @model_validator(mode="after")
    def _schedule(self) -> Group:
        if self.kind == "jobs" and not self.times and not self.interval_minutes:
            raise ValueError("a group needs 'times' or 'interval_minutes'")
        if self.kind == "summary" and not self.times:
            raise ValueError("a summary group needs 'times' (e.g. times: ['18:00'] and weekdays: [sun])")
        if self.interval_minutes and "notify_empty" not in self.model_fields_set:
            self.notify_empty = False  # a polling group must not send "no news" every few minutes
        return self

    def weekday_numbers(self) -> set[int] | None:
        return None if self.weekdays is None else {_WEEKDAYS[d] for d in self.weekdays}


class Source(BaseModel):
    """One place to look for jobs.

    Either give a ``url`` (the adapter is auto-detected for well-known ATS) or an
    explicit ``type`` plus its parameters. Unknown keys are passed to the adapter,
    so declarative recipes (json_api, html_list...) keep their parameters here.
    """

    model_config = ConfigDict(extra="allow", coerce_numbers_to_str=True)

    name: str
    id: str | None = Field(None, description="Stable id for state; defaults to a slug of the name.")
    group: str = "company_sites"
    type: str | None = None
    url: str | None = None
    enabled: bool = True
    favorite: bool = False
    company: str | None = Field(None, description="Company shown in notifications (defaults to name).")
    queries: list[str] = Field(default_factory=list, description="Search keywords (sources that support search).")
    role_families: list[str] | None = Field(None, description="Restrict to these role family names.")
    include_title_any: list[str] = Field(default_factory=list)
    exclude_title_any: list[str] = Field(default_factory=list)
    skip_location_filter: bool = False
    location_country: str | None = Field(
        None,
        description="Country of the source's jobs whose location names none (a Mexican site that just says "
        "'Guadalajara'), as a name or ISO code.",
    )
    use_coverage_search: bool = True
    max_pages: int = Field(10, ge=1)
    fetch_details: bool = True
    require_keyword_match: bool | None = Field(
        None,
        description="Require a role-family keyword in the title before the AI (saves quota on noisy sources). "
        "Default: the global filters.require_keyword_match.",
    )
    only_queries: bool = Field(False, description="ATS sources: skip the full listing, run only 'queries'.")
    use_ai: bool = Field(
        True,
        description="Send this source's jobs to the AI matcher. False: keyword matching only (e.g. sites whose "
        "robots.txt opts out of AI input).",
    )

    @property
    def key(self) -> str:
        return self.id or slugify(self.name)

    @property
    def display_company(self) -> str:
        return self.company or self.name

    def params(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class LLMProvider(_Model):
    name: str
    base_url: str = Field(..., description="OpenAI-compatible base URL, e.g. https://api.groq.com/openai/v1")
    model: str
    api_key_env: str
    json_mode: bool = True
    extra_headers: dict[str, str] = Field(default_factory=dict)
    extra_body: dict[str, Any] = Field(
        default_factory=dict, description="Extra request fields, e.g. {reasoning_effort: low}."
    )


class LLMConfig(_Model):
    enabled: bool = True
    providers: list[LLMProvider] = Field(default_factory=list)
    min_score: int = Field(60, ge=0, le=100)
    batch_size: int = Field(10, ge=1, le=40)
    max_calls_per_run: int = Field(30, ge=1)
    description_chars: int = Field(1800, ge=200)
    timeout_seconds: float = 90
    retries: int = Field(
        2, ge=0, description="Extra rounds over the providers when they all fail with a passing error (503, timeout)."
    )
    retry_wait_seconds: float = Field(10, ge=0, description="Wait before the first extra round; it triples each time.")
    max_provider_failures: int = Field(
        2, ge=1, description="A provider that fails this many requests in a row is skipped for the rest of the run."
    )
    max_seconds_per_run: float = Field(
        600, gt=0, description="AI time budget of one run, checked between requests; after it the remaining jobs use keyword rules."
    )
    temperature: float = 0.1
    extra_instructions: str = ""


def _name_map(value: Any, what: str, convert: Any) -> dict[str, Any]:
    """A mapping name -> id. Errors never name the key: config errors are printed in public CI logs."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{what} must be a mapping")
    out: dict[str, Any] = {}
    for key, item in value.items():
        name = str(key).strip()
        try:
            out[name] = convert(item)
        except (TypeError, ValueError):
            raise ValueError(f"{what} has an invalid entry") from None
        if not name:
            raise ValueError(f"{what} has an empty name")
    return out


def _chat_id(value: Any) -> str:
    text = str(value).strip()
    if not text.isdigit():
        raise ValueError("not an id")
    return text


def _topic_id(value: Any) -> int:
    number = int(str(value).strip())
    if number < 0:
        raise ValueError("not an id")
    return number


class TelegramConfig(_Model):
    enabled: bool = False
    bot_token_env: str = "TELEGRAM_BOT_TOKEN"
    chat_id_env: str = "TELEGRAM_CHAT_ID"
    disable_preview: bool = True
    topics: dict[str, Any] = Field(
        default_factory=dict,
        description="With notify.routing: route name -> topic id (message_thread_id) of the forum group; 0 is the "
                    "General topic. A route without an id gets a topic created by the bot (it must be an admin "
                    "with the Manage topics right).",
    )

    @field_validator("topics", mode="before")
    @classmethod
    def _topics(cls, v: Any) -> dict[str, int]:
        return _name_map(v, "notify.telegram.topics", _topic_id)


class DiscordConfig(_Model):
    enabled: bool = False
    webhook_env: str = "DISCORD_WEBHOOK_URL"
    bot: bool = Field(
        False,
        description="Post one message per job through a Discord bot with ✅ ❌ reactions that feed the tracker "
                    "(webhooks cannot carry buttons or read reactions). Falls back to the webhook digest if the "
                    "bot credentials are missing.",
    )
    bot_token_env: str = "DISCORD_BOT_TOKEN"
    channel_id_env: str = "DISCORD_CHANNEL_ID"
    guild_id: str | None = Field(
        None, description="With notify.routing: the server (default: the one DISCORD_CHANNEL_ID belongs to)."
    )
    category: str | None = Field(
        None, description="With notify.routing: category name for the channels the bot creates "
                          "(default: the category of DISCORD_CHANNEL_ID)."
    )
    channels: dict[str, Any] = Field(
        default_factory=dict,
        description="With notify.routing: route name -> channel id. A route without an id gets a channel adopted "
                    "(same name) or created by the bot (it needs Manage Channels).",
    )

    @field_validator("channels", mode="before")
    @classmethod
    def _channels(cls, v: Any) -> dict[str, str]:
        return _name_map(v, "notify.discord.channels", _chat_id)


class RoutingConfig(_Model):
    """Several chats instead of one (Discord channels through the bot, Telegram forum topics).

    Each field is the NAME of a chat; a name that is not set means "the default chat" (DISCORD_CHANNEL_ID /
    the group's General topic). Nothing changes until at least one name is set.
    """

    summary: str | None = Field(None, description="Compact index of every new offer, health warnings, weekly report.")
    highlights: str | None = Field(
        None, description="Offers from favourite sources, or with an AI fit of highlight_score or more (also posted "
                          "in their place chat)."
    )
    highlight_score: int = Field(85, ge=0, le=100)
    other: str | None = Field(None, description="Offers without a place of their own, and the fallback chat.")
    places: dict[str, Any] = Field(
        default_factory=dict,
        description="Place (as shown in digests: the location's label, else its city, else its country name) -> "
                    "chat name. Several places may share one chat.",
    )

    @field_validator("summary", "highlights", "other", mode="before")
    @classmethod
    def _names(cls, v: Any) -> str | None:
        text = str(v).strip() if v is not None else ""
        return text or None

    @field_validator("places", mode="before")
    @classmethod
    def _places(cls, v: Any) -> dict[str, str]:
        return _name_map(v, "notify.routing.places", lambda item: _non_empty(item))

    @property
    def active(self) -> bool:
        return bool(self.summary or self.highlights or self.other or self.places)

    def routes(self) -> list[str]:
        """Every chat name, once, in a stable order: summary, highlights, places, other."""
        names = [self.summary, self.highlights, *self.places.values(), self.other]
        return list(dict.fromkeys(n for n in names if n))


def _non_empty(value: Any) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError("empty")
    return text


class EmailConfig(_Model):
    enabled: bool = False
    to: list[str] = Field(default_factory=list, description="Recipients (or set EMAIL_TO env var).")
    to_env: str = "EMAIL_TO"
    from_addr: str | None = None
    host_env: str = "SMTP_HOST"
    port_env: str = "SMTP_PORT"
    user_env: str = "SMTP_USER"
    password_env: str = "SMTP_PASSWORD"
    starttls: bool = True


class NtfyConfig(_Model):
    enabled: bool = False
    server: str = "https://ntfy.sh"
    topic_env: str = "NTFY_TOPIC"
    token_env: str = "NTFY_TOKEN"


class AppriseConfig(_Model):
    enabled: bool = False
    urls_env: str = "APPRISE_URLS"


class NotifyConfig(_Model):
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    discord: DiscordConfig = Field(default_factory=DiscordConfig)
    email: EmailConfig = Field(default_factory=EmailConfig)
    ntfy: NtfyConfig = Field(default_factory=NtfyConfig)
    apprise: AppriseConfig = Field(default_factory=AppriseConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    health_alert_after_failures: int = Field(2, ge=1)


class TrackerConfig(_Model):
    """Application tracker: Telegram buttons and Discord reactions, kept in tracker/applications.csv."""

    enabled: bool = Field(
        True, description="Buttons/reactions and sync (needs notify.telegram enabled or notify.discord.bot on)."
    )
    follow_up_days: int = Field(
        14, ge=1, description="/pendientes also lists applications without changes for this many days."
    )


class FeedsConfig(_Model):
    enabled: bool = True
    max_items: int = 300
    title: str = "Job finder"


class HttpConfig(_Model):
    user_agent: str = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36"
    )
    accept_language: str = "en-US,en;q=0.9,es;q=0.8,fr;q=0.7"
    timeout_seconds: float = 30
    max_per_host: int = 3
    retries: int = 2
    source_timeout_seconds: float = 240


class Config(_Model):
    version: int = 1
    timezone: str = "UTC"
    language: Literal["es", "en"] = "en"
    profile: str = Field("", description="Anonymous description of the candidate, used by the AI matcher.")
    role_families: list[RoleFamily] = Field(default_factory=list)
    filters: Filters = Field(default_factory=Filters)
    experience: Experience = Field(default_factory=Experience)
    programs: Programs = Field(default_factory=Programs)
    locations: list[LocationSpec] = Field(default_factory=list)
    coverage: Coverage = Field(default_factory=Coverage)
    groups: dict[str, Group] = Field(default_factory=dict)
    sources: list[Source] = Field(default_factory=list)
    llm: LLMConfig = Field(default_factory=lambda: LLMConfig(enabled=False))
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    tracker: TrackerConfig = Field(default_factory=TrackerConfig)
    feeds: FeedsConfig = Field(default_factory=FeedsConfig)
    http: HttpConfig = Field(default_factory=HttpConfig)

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {v!r}") from exc
        return v

    @model_validator(mode="after")
    def _cross_checks(self) -> Config:
        keys: set[str] = set()
        families = {f.name for f in self.role_families}
        for s in self.sources:
            if s.key in keys:
                raise ValueError(f"duplicate source id {s.key!r}; set a unique 'id'")
            keys.add(s.key)
            if s.group not in self.groups:
                raise ValueError(f"source {s.name!r} uses unknown group {s.group!r}")
            if s.favorite and "favorites" not in self.groups:
                raise ValueError(f"source {s.name!r} is a favorite but there is no 'favorites' group")
            if not s.url and not s.type:
                raise ValueError(f"source {s.name!r} needs a 'url' or a 'type'")
            for f in s.role_families or []:
                if f not in families:
                    raise ValueError(f"source {s.name!r} references unknown role family {f!r}")
        self._check_routing()
        return self

    def _check_routing(self) -> None:
        """Routing names are private (public CI logs print config errors): the messages name none of them."""
        routing = self.notify.routing
        if not routing.active:
            return
        from ..matching.location import display_name  # imported here: location.py imports this module
        from ..models import normalize_text

        known = {normalize_text(display_name(spec)) for spec in self.locations}
        if any(normalize_text(place) not in known for place in routing.places):
            raise ValueError("notify.routing.places has a place that is not one of your `locations` "
                             "(use its label, else its city, else its country name)")
        slugs = {route_slug(name) for name in routing.routes()}
        if len(slugs) != len(routing.routes()) or "" in slugs:
            raise ValueError("notify.routing has two chats whose names become the same Discord channel name")
        names = set(routing.routes())
        if any(name not in names for name in (*self.notify.discord.channels, *self.notify.telegram.topics)):
            raise ValueError("notify.discord.channels / notify.telegram.topics name a chat that notify.routing "
                             "does not define")

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def sources_for_group(self, group: str) -> list[Source]:
        out = []
        for s in self.sources:
            if not s.enabled:
                continue
            if s.group == group or (group == "favorites" and s.favorite):
                out.append(s)
        return out
