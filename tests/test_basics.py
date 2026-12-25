"""Dates, locations, rules and config validation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from jobfinder.config.loader import ConfigError, _parse
from jobfinder.config.schema import Coverage, LocationSpec, Source
from jobfinder.dates import parse_date
from jobfinder.matching.location import LocationMatcher, resolve_country
from jobfinder.matching.rules import excluded, extract_experience, family_by_keywords, find_keyword
from jobfinder.models import Job

from .conftest import NOW, make_config


# ------------------------------------------------------------------ dates
@pytest.mark.parametrize(
    "text,days,precision",
    [
        ("Posted Today", 0, "relative"),
        ("Posted Yesterday", 1, "relative"),
        ("Posted 3 Days Ago", 3, "relative"),
        ("Posted 30+ Days Ago", 30, "relative"),
        ("hace 2 días", 2, "relative"),
        ("il y a 5 jours", 5, "relative"),
    ],
)
def test_relative_dates(text, days, precision):
    dt, prec = parse_date(text, NOW)
    assert prec == precision
    assert abs((NOW - dt) - timedelta(days=days)) < timedelta(minutes=1)


def test_absolute_dates():
    assert parse_date("2026-09-25", NOW) == (datetime(2026, 9, 25, tzinfo=UTC), "date")
    dt, prec = parse_date("2026-09-25T10:15:00Z", NOW)
    assert prec == "datetime" and dt.hour == 10
    dt, prec = parse_date(1790380800, NOW)
    assert prec == "datetime" and dt.year == 2026
    dt, prec = parse_date(1790380800000, NOW)  # milliseconds
    assert dt.year == 2026
    assert parse_date("25/09/2026", NOW)[0] == datetime(2026, 9, 25, tzinfo=UTC)  # day first
    assert parse_date("09/25/2026", NOW)[0] == datetime(2026, 9, 25, tzinfo=UTC)  # impossible DMY -> MDY
    assert parse_date(None, NOW) == (None, "unknown")
    assert parse_date("not a date at all zzz", NOW)[1] == "unknown"


# --------------------------------------------------------------- location
@pytest.fixture(scope="module")
def matcher():
    return LocationMatcher(
        [
            LocationSpec(country="DE"),
            LocationSpec(city="Lisbon", country="PT"),
            LocationSpec(city="Toronto", country="CA", aliases=["GTA"]),
        ],
        Coverage(text_any=["DACH", "German market"]),
    )


@pytest.mark.parametrize(
    "loc,expected",
    [
        ("Berlin, Berlin, Germany", True),
        ("10115, BERLIN, Berlin", True),  # major city without country
        ("DEU - Hamburg", True),  # ISO3 code token
        ("Remote - Deutschland", True),
        ("Lisboa, PT", True),
        ("Lisbon Office New", True),
        ("Lisbonne", True),
        ("Vienna, Austria", False),
        ("Toronto, Ontario", True),
        ("GTA", True),
        ("Vancouver, Canada", False),
        ("Toronto, Ohio, United States", False),
        ("Hamburg, New York, United States", False),
        ("London, United Kingdom", False),
        ("", False),
    ],
)
def test_location_matching(matcher, loc, expected):
    assert matcher.match_location(loc) is expected


def test_coverage(matcher):
    ok, via = matcher.matches(["London, United Kingdom"], "Account Manager covering DACH clients")
    assert ok and via
    assert matcher.matches(["London, United Kingdom"], "Account Manager Nordics") == (False, False)
    assert matcher.matches(["Berlin, Germany"], "") == (True, False)


def test_resolve_country():
    assert resolve_country("Germany") == "DE"
    assert resolve_country("deutschland") == "DE"
    assert resolve_country("PT") == "PT"
    assert resolve_country("CAN") == "CA"
    assert resolve_country("Narnia") is None


# ------------------------------------------------------------------ rules
def _job(title: str, desc: str = "") -> Job:
    return Job("s", "1", title, "https://x.test/1", "Acme", description=desc)


def test_keywords_and_exclusions():
    cfg = make_config()
    source = Source(name="Acme", group="company_sites", url="https://x.test")
    assert find_keyword("Senior Product Manager - DACH", ["product manager"]) == "product manager"
    assert find_keyword("Internship program", ["intern*"]) == "intern*"
    assert find_keyword("International sales", ["intern"]) is None  # whole words only
    assert excluded(_job("Product Compliance Officer"), cfg, source) == "title:compliance"
    assert excluded(_job("Summer Internship"), cfg, source) == "title:intern*"
    assert excluded(_job("Product Manager"), cfg, source) is None
    assert family_by_keywords(_job("Data Analyst (m/f/d)"), cfg, source) == "product"
    assert family_by_keywords(_job("Software Engineer"), cfg, source) is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("We require 3-5 years of experience", "3-5"),
        ("minimum 5+ years in product management", "5+"),
        ("Experiencia de 4 a 6 años en producto", "4-6"),
        ("au moins 7 ans d'expérience", "7+"),
        ("no experience mentioned", None),
    ],
)
def test_experience(text, expected):
    assert extract_experience(text)[2] == expected


# ----------------------------------------------------------------- config
def test_config_errors_are_public_safe():
    bad = """
groups: {g: {times: ["25:00"]}}
sources:
  - {name: "Secret Corp Name", group: missing, url: "https://secret.example"}
"""
    with pytest.raises(ConfigError) as err:
        _parse(bad, "test")
    assert "Secret Corp Name" not in err.value.public
    assert "secret.example" not in err.value.public
    assert "Secret Corp Name" in err.value.detail or "25:00" in err.value.detail


def test_config_numbers_become_strings():
    cfg = _parse("filters: {exclude_title_any: [2027, intern]}\ngroups: {g: {times: ['09:00']}}", "t")
    assert cfg.filters.exclude_title_any == ["2027", "intern"]


def test_config_cross_checks():
    with pytest.raises(ConfigError):
        _parse("groups: {g: {times: ['09:00']}}\nsources: [{name: a, group: g, url: 'https://x', favorite: true}]", "t")
    with pytest.raises(ConfigError):
        _parse("groups: {g: {times: ['09:00']}}\nsources: [{name: a, group: g}]", "t")


ROUTING = "locations: [{country: DE}, {city: Lisbon, country: PT}]\nnotify: {routing: %s}"


def test_routing_config_normalises_names_and_lists_each_chat_once():
    cfg = _parse(ROUTING % "{summary: ' Resumen ', other: '', places: {Germany: DACH, Lisbon: DACH}}", "t")
    routing = cfg.notify.routing
    assert routing.active and routing.summary == "Resumen" and routing.other is None
    assert routing.routes() == ["Resumen", "DACH"]
    assert not make_config().notify.routing.active  # nothing set: nothing changes


@pytest.mark.parametrize(
    "routing",
    [
        "{places: {Spain: Madrid}}",                      # not one of the configured locations
        "{summary: 'A b', other: 'a-b'}",                 # the same Discord channel name
        "{summary: '???'}",                               # no channel name left
        "{places: {Germany: ''}}",
    ],
)
def test_routing_config_errors_name_nothing(routing):
    with pytest.raises(ConfigError) as err:
        _parse(ROUTING % routing, "t")
    for private in ("Spain", "Madrid", "Germany", "A b"):
        assert private not in err.value.public


def test_routing_ids_need_a_chat_that_routing_defines():
    ok = _parse("locations: [{country: DE}]\nnotify:\n  routing: {summary: S}\n  discord: {channels: {S: 123}}\n"
                "  telegram: {topics: {S: 0}}", "t")
    assert ok.notify.discord.channels == {"S": "123"} and ok.notify.telegram.topics == {"S": 0}
    for notify in ("discord: {channels: {Other: 123}}", "telegram: {topics: {Other: 4}}",
                   "discord: {channels: {S: abc}}", "telegram: {topics: {S: -1}}"):
        with pytest.raises(ConfigError):
            _parse(f"locations: [{{country: DE}}]\nnotify: {{routing: {{summary: S}}, {notify}}}", "t")


def test_example_config_is_valid():
    from pathlib import Path

    from jobfinder.config.loader import load_config
    from jobfinder.sources.detect import resolve

    cfg = load_config(Path(__file__).parent.parent / "config.example.yaml")
    for s in cfg.sources:
        resolve(s)  # every example source resolves to an adapter


@pytest.mark.parametrize(
    "loc,expected",
    [
        ("Lisboa, LI, PT", True),         # region code in the middle is not a country
        ("Berlin, BE, DE", True),
        ("HAMBURG, HH, DE, 20095", True),  # trailing postcode ignored
        ("DE-Munich", True),
        ("Porto, GE", False),              # Georgia as the final code
    ],
)
def test_iso_codes_in_locations(matcher, loc, expected):
    assert matcher.match_location(loc) is expected


def test_city_without_country_matches_locations_that_name_a_country():
    m = LocationMatcher([LocationSpec(city="Geneva")])
    assert m.matches(["Geneva"])[0]
    assert m.matches(["Geneva, Switzerland"])[0]
    assert m.matches(["Geneva, CH"])[0]
    assert not m.matches(["Zurich, Switzerland"])[0]


@pytest.mark.parametrize(
    "loc,expected",
    [
        ("Jalisco, Guadalajara, 44670", None),
        ("Nuevo León, Monterrey, 64000", None),
        ("Monterrey, Nuevo León", None),
        ("Guanajuato, León, 37130", None),
        ("Veracruz, Córdoba, 94500", None),
        ("Yucatán, Mérida, 97000", None),
        ("Tabasco, Centro, 86000", None),
        ("Monterrey, Guadalajara", None),            # the other city gives the country away
        ("GUADALAJARA, Jalisco, MX y 2 más…", None),
        ("725 Ponce de Leon Ave NE, Atlanta", None),
        ("Geneva, Illinois", None),
        ("Ciudad de Mexico, Cuauhtémoc, 06600", "CDMX"),
        ("León", "España"),                          # nothing says otherwise
        ("Guadalajara", "España"),
        ("28050, MADRID, Madrid", "España"),
        ("Madrid, Calle Hidalgo 3", "España"),
        ("Madrid, Bogotá", "España"),
        ("Barcelona, Lisbon", "España"),
        ("Mérida, Badajoz", "España"),
        ("New York, London, Geneva", "Geneva"),
        ("Zürich / Bleicherweg 21", "Zurich"),
        ("Zurich, CH", "Zurich"),
        ("Switzerland - Zürich", "Zurich"),
        ("Dubai, AE", "UAE"),
        ("Dubai (DIFC)", "UAE"),
        ("Pune - Business Bay", None),
        ("Abu Dhabi", "UAE"),
        ("Dubái, Emiratos Árabes Unidos", "UAE"),
    ],
)
def test_namesake_cities_and_places(loc, expected):
    m = LocationMatcher([LocationSpec(country="ES", label="España"), LocationSpec(city="Geneva", country="CH"),
                         LocationSpec(city="Zurich", country="CH"), LocationSpec(country="AE", label="UAE"),
                         LocationSpec(city="Mexico City", country="MX", label="CDMX", aliases=["Ciudad de México"])])
    assert m.target_label([loc]) == expected


@pytest.mark.parametrize("reply", ["null", "42", '"ok"', "true"])
def test_ai_reply_that_is_not_an_object_is_a_bad_reply_not_a_crash(reply):
    from jobfinder.matching.llm import parse_results

    with pytest.raises(ValueError):
        parse_results(reply)


def test_polling_group_does_not_send_empty_notices_unless_asked():
    cfg = make_config(groups={"favorites": {"interval_minutes": 10}, "boards": {"times": ["11:00"]},
                              "fast": {"interval_minutes": 10, "notify_empty": True}})
    assert cfg.groups["favorites"].notify_empty is False
    assert cfg.groups["boards"].notify_empty is True
    assert cfg.groups["fast"].notify_empty is True
