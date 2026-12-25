"""Developer tools: test a single source, check whether a browser is needed."""

from __future__ import annotations

import argparse
import os
import re
import tempfile
from pathlib import Path

from . import log, sources  # noqa: F401  (registers adapters)
from .config.loader import load_config
from .config.schema import Config, Source
from .matching.llm import LLMMatcher
from .matching.location import LocationMatcher
from .sources.base import FetchContext, SkipSource, build_adapter
from .sources.http import Http, HttpError
from .state import State, now_utc


def _find_source(config: Config | None, ref: str, type_: str | None) -> tuple[Config, Source]:
    if config is not None:
        number = ref.lstrip("#")
        if number.isdigit() and 1 <= int(number) <= len(config.sources):  # "#7": the number shown in CI logs
            return config, config.sources[int(number) - 1]
        for s in config.sources:
            if ref in (s.name, s.key):
                return config, s
    if not ref.startswith("http"):
        raise SystemExit(f"source {ref!r} not found in the config")
    base = config or Config(groups={"test": {"times": ["09:00"]}})
    group = next(iter(base.groups))
    src = Source(name="test", group=group, url=ref, type=type_)
    return base, src


_NUMBERS = re.compile(r"#?\d+(-#?\d+)?(\s*,\s*#?\d+(-#?\d+)?)*")


def source_numbers(ref: str) -> list[int]:
    """'7,12-15' -> [7, 12, 13, 14, 15]; [] when ``ref`` is a name, an id or a URL."""
    if not _NUMBERS.fullmatch(ref.strip()):
        return []
    out: list[int] = []
    for part in ref.replace("#", "").split(","):
        first, _, last = part.strip().partition("-")
        out += range(int(first), int(last or first) + 1)
    return list(dict.fromkeys(out))


async def test_sources(args: argparse.Namespace, data_dir: Path) -> int:
    """Test one source or, by number, several ('7,12-15'). One that fails does not stop the rest."""
    numbers = source_numbers(args.source)
    if len(numbers) < 2:
        return await test_source(args, data_dir)
    failed = 0
    for n in numbers:
        print(f"source #{n}")
        try:
            await test_source(argparse.Namespace(**{**vars(args), "source": str(n)}), data_dir)
        except (Exception, SystemExit) as exc:
            failed += 1
            # The message of an error may quote the URL, and CI logs are public.
            print(f"failed: {type(exc).__name__}" + ("" if log.in_ci() else f": {exc}")
                  + (f" (HTTP {exc.status})" if isinstance(exc, HttpError) and exc.status else ""))
    print(f"{len(numbers) - failed} of {len(numbers)} sources answered")
    return 1 if failed else 0


async def test_source(args: argparse.Namespace, data_dir: Path) -> int:
    try:
        config = load_config(args.config, data_dir)
    except Exception:
        config = None
    config, source = _find_source(config, args.source, args.type)
    ci = log.in_ci()
    if ci:
        log.warn("running in CI: only counts are printed (logs are public)")
    matcher = LocationMatcher([] if args.no_location_filter else config.locations, config.coverage)
    state = State(Path(tempfile.gettempdir()) / "jobfinder-test-source")  # never saved
    async with Http(config.http) as http:
        max_age = config.groups[source.group].max_age_days if source.group in config.groups else 3.0
        ctx = FetchContext(http, config, source, state, now_utc(), matcher, max_age, LLMMatcher(config, http))
        adapter = build_adapter(ctx)
        try:
            jobs = await adapter.fetch()
        except SkipSource as exc:
            print(f"adapter: {adapter.type_name} | skipped: {exc}")
            return 0
        kept = [j for j in jobs if matcher.empty or not j.locations or matcher.matches(j.locations, j.title)[0]]
        print(f"adapter: {adapter.type_name} | fetched: {len(jobs)} | in configured locations: {len(kept)}")
        if ci:
            return 0
        if args.details:
            for j in kept[: min(5, args.limit)]:
                await adapter.enrich(j)
        tz = config.tz
        for j in sorted(kept, key=lambda j: j.posted_at or now_utc(), reverse=True)[: args.limit]:
            posted = j.posted_at.astimezone(tz).strftime("%Y-%m-%d %H:%M") if j.posted_at else "?"
            print(f"- {j.title} | {j.company} | {j.location_text} | {posted} ({j.posted_precision})")
            print(f"  {j.url}")
            if args.details and j.description:
                print(f"  {j.description[:300]}…")
    return 0


def needs_browser(config_path: str | None, data_dir: Path, groups: list[str] | None = None) -> int:
    config = load_config(config_path, data_dir)
    selected = [s for g in groups for s in config.sources_for_group(g)] if groups else config.sources
    needed = any(s.enabled and s.params().get("fetch") == "browser" for s in selected)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"browser={'true' if needed else 'false'}\n")
    print("true" if needed else "false")
    return 0


async def linkedin_company_id(ref: str) -> int:
    """Print the numeric LinkedIn company id (for `company_ids`) of a company page or slug."""
    import re
    from urllib.parse import quote

    slug = ref.rstrip("/").split("/company/")[-1].split("/")[0] if "/company/" in ref else ref.strip("/")
    async with Http() as http:
        page = await http.get_text(f"https://www.linkedin.com/company/{quote(slug)}/")
    m = re.search(r"urn:li:organization:(\d+)", page)
    if not m:
        print("id not found (check the company page URL)")
        return 1
    title = re.search(r"<title>([^<|]*)", page)
    name = "" if log.in_ci() or not title else f"  # {title.group(1).strip()}"
    print(f"{m.group(1)}{name}")
    return 0
