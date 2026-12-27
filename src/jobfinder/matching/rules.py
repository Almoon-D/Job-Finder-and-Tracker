"""Cheap, deterministic filters applied before (or instead of) the AI matcher."""

from __future__ import annotations

import re
from functools import lru_cache

from ..config.schema import Config, RoleFamily, Source
from ..models import Job, normalize_text


@lru_cache(maxsize=4096)
def _pattern(keyword: str) -> re.Pattern[str]:
    kw = keyword.strip()
    prefix = kw.endswith("*")
    norm = normalize_text(kw.rstrip("*"))
    body = re.escape(norm).replace(r"\ ", r"\s+")
    return re.compile(rf"(?<!\w){body}" + ("" if prefix else r"(?!\w)"))


def find_keyword(text: str, keywords: list[str], normalized: bool = False) -> str | None:
    """First keyword found in text as a whole word/phrase ('advis*' = prefix match)."""
    norm = text if normalized else normalize_text(text)
    for kw in keywords:
        if kw.strip() and _pattern(kw).search(norm):
            return kw
    return None


def allowed_families(config: Config, source: Source) -> list[RoleFamily]:
    if source.role_families is None:
        return list(config.role_families)
    return [f for f in config.role_families if f.name in source.role_families]


def excluded(job: Job, config: Config, source: Source) -> str | None:
    """Return the reason if a hard exclusion applies."""
    title = normalize_text(job.title)
    kw = find_keyword(title, config.filters.exclude_title_any + source.exclude_title_any, normalized=True)
    if kw:
        return f"title:{kw}"
    if config.filters.exclude_text_any:
        kw = find_keyword(f"{job.title} {job.description}", config.filters.exclude_text_any)
        if kw:
            return f"text:{kw}"
    return None


def family_by_keywords(job: Job, config: Config, source: Source) -> str | None:
    title = normalize_text(job.title)
    if source.include_title_any and find_keyword(title, source.include_title_any, normalized=True):
        return source.role_families[0] if source.role_families else "match"
    for fam in allowed_families(config, source):
        if find_keyword(title, fam.include_any, normalized=True):
            return fam.name
    return None


def is_program(job: Job, config: Config) -> bool:
    """Whether the title is a graduate / analyst / talent programme (``programs.title_any``)."""
    return bool(config.programs.title_any) and find_keyword(job.title, config.programs.title_any) is not None


_ELIGIBILITY = re.compile(
    r"graduat(?:ed|ing|ion|e (?:in|from|between|by|before|after))|final[- ]year|penultimate|currently (?:enrolled|studying)"
    r"|years?.{0,25}experience|experience.{0,25}(?:years?|months?)|months?.{0,30}experience"
    r"|complet\w+ (?:your|their) (?:stud|degree)|recien (?:graduad|titulad)|reci[eé]n (?:graduad|titulad)"
    r"|[uú]ltimo (?:curso|a[nñ]o)|titulad[oa]s? (?:en|entre|desde)|graduad[oa]s? (?:en|entre|desde)"
    r"|(?:a[nñ]os?|meses) de experiencia|dipl[oô]m[eé]s? (?:en|entre|depuis)|derni[eè]re ann[eé]e"
    r"|ans? d['’]exp[eé]rience|mois d['’]exp[eé]rience",
    re.I,
)


def eligibility_text(description: str, limit: int = 900) -> str:
    """The parts of a posting that say who may apply (graduation dates, experience caps).

    Descriptions arrive with their lists flattened, so one "sentence" can hold every requirement: long ones
    are cut to the words around each match, not only around the first.
    """
    out: list[str] = []
    size = 0
    for sentence in re.split(r"(?<=[.;!?])\s+|\s*[\n•·]\s*", description or ""):
        sentence = " ".join(sentence.split())
        spans: list[list[int]] = []
        for m in _ELIGIBILITY.finditer(sentence):
            start, end = max(0, m.start() - 90), min(len(sentence), m.end() + 90)
            if spans and start <= spans[-1][1]:
                spans[-1][1] = end
            else:
                spans.append([start, end])
        if spans and len(sentence) <= 260:
            spans = [[0, len(sentence)]]
        for start, end in spans:
            part = sentence[start:end].strip()[: limit - size]
            if part and part not in out:
                out.append(part)
                size += len(part)
        if size >= limit:
            break
    return " | ".join(out)


_RANGE = re.compile(
    r"(\d{1,2})\s*(?:-|–|to|a|à|y|and)\s*(\d{1,2})\s*\+?\s*(?:years|year|yrs|años|anos|ans|jahre)", re.I
)
_MIN = re.compile(
    r"(?:at least|minimum(?: of)?|min\.?|más de|mas de|al menos|mínimo|minimo|au moins|plus de)?\s*"
    r"(\d{1,2})\s*\+?\s*(?:years|year|yrs|años|anos|ans|jahre)",
    re.I,
)


def extract_experience(text: str) -> tuple[float | None, float | None, str | None]:
    """('3-5 years' -> (3, 5, '3-5')), ('5+ years' -> (5, None, '5+'))."""
    if not text:
        return None, None, None
    m = _RANGE.search(text)
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        if 0 < lo <= hi <= 30:
            return lo, hi, f"{lo}-{hi}"
    m = _MIN.search(text)
    if m:
        lo = int(m.group(1))
        if 0 < lo <= 30:
            return lo, None, f"{lo}+"
    return None, None, None


def experience_out_of_range(job: Job, config: Config) -> bool:
    exp = config.experience
    lo, hi, _ = extract_experience(job.description)
    if lo is None:
        return False
    if exp.max_years is not None and lo > exp.max_years + 1:
        return True
    return exp.min_years is not None and hi is not None and hi < exp.min_years - 1
