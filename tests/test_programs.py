"""Graduate / talent programmes: longer window, no baseline, and their entry rules reach the AI."""

from __future__ import annotations

from datetime import timedelta

import pytest

from jobfinder.matching import queue
from jobfinder.matching.llm import _job_payload, _system_prompt, criteria_hash
from jobfinder.matching.pipeline import Runner
from jobfinder.matching.rules import eligibility_text, is_program
from jobfinder.models import Job, Verdict, normalize_text
from jobfinder.sources.http import Http
from jobfinder.state import State

from .conftest import NOW, make_config

PROGRAMS = {"title_any": ["graduate*", "trainee*"], "max_age_days": 45}


def _job(title: str, description: str = "") -> Job:
    return Job(source_key="s", native_id="1", title=title, url="https://x.test/1", company="X",
               description=description)


async def _titles(tmp_path, jobs, **overrides) -> tuple[list[str], dict[str, int]]:
    config = make_config(
        sources=[{"name": "Bank", "type": "fake", "jobs": jobs}],
        role_families=[{"name": "product", "include_any": ["product"]}], **overrides,
    )
    async with Http(config.http) as http:
        runner = Runner(config, State(tmp_path), http, NOW)
        out = await runner.run_group("company_sites", config.groups["company_sites"])
    return sorted(j.title for j in out.jobs), out.rejected


def _listing(title: str, days_ago: int | None, job_id: str, description: str = "") -> dict:
    posted = (NOW - timedelta(days=days_ago)).isoformat() if days_ago is not None else None
    return {"id": job_id, "title": title, "locations": ["Berlin, Germany"], "posted": posted,
            "description": description}


LISTING = [
    _listing("Product Graduate Programme 2027", 30, "1"),
    _listing("Product Trainee", None, "2"),  # undated and already listed on the first run
    _listing("Product Graduate Programme 2026", 60, "3"),
    _listing("Product Lead", 30, "4"),
    _listing("Product Owner", None, "5"),
]


async def test_programs_get_a_longer_window_and_no_baseline(tmp_path):
    titles, rejected = await _titles(tmp_path, LISTING, programs=PROGRAMS)
    assert titles == ["Product Graduate Programme 2027", "Product Trainee"]
    assert rejected == {"too_old": 2, "baseline": 1}


async def test_without_programs_nothing_changes(tmp_path):
    titles, rejected = await _titles(tmp_path, LISTING)
    assert titles == []
    assert rejected == {"too_old": 3, "baseline": 2}


async def test_hard_experience_does_not_drop_programs(tmp_path):
    text = "1-2 years of experience"
    titles, _ = await _titles(
        tmp_path, [_listing("Product Graduate", 1, "1", text), _listing("Product Lead", 1, "2", text)],
        programs=PROGRAMS, experience={"min_years": 4, "max_years": 8, "hard": True},
    )
    assert titles == ["Product Graduate"]


def test_title_exclusions_still_win_over_programs():
    config = make_config(programs=PROGRAMS)
    assert is_program(_job("Graduate Programme 2027_Private Bank"), config)
    assert not is_program(_job("Private Banker"), config)
    assert not is_program(_job("Graduate"), make_config())


@pytest.mark.parametrize("sentence", [
    "Possess no more than 12 months full-time, relevant work experience",
    "Perfect for students graduating between June 2026 and June 2027",
    "You are in your final year of university or graduated",
    "Recién titulados en ADE o Economía",
    "Máximo 2 años de experiencia",
    "Diplômé depuis moins de 12 mois",
])
def test_eligibility_sentences_are_found(sentence):
    text = f"We are a bank. {'Great culture and benefits. ' * 5}{sentence}. Apply now."
    assert sentence in eligibility_text(text)
    assert "Apply now" not in eligibility_text(text)


def test_every_rule_of_a_flattened_list_is_kept():
    text = ("To be eligible you will need to: Complete your studies between 1st January 2026 and 31st July 2027 and "
            "have no outstanding requirements for graduation Be able to start full time work in July 2027, subject to "
            "local working legislation and visa requirements in the country of the position Possess no more than 12 "
            "months full-time, relevant work experience (excluding internships) Fluency in English")
    rules = eligibility_text(text)
    assert "between 1st January 2026 and 31st July 2027" in rules
    assert "no more than 12 months full-time, relevant work experience" in rules


def test_eligibility_is_bounded():
    text = " ".join(f"Graduated in {n} from a university with a long name." for n in range(100))
    assert 0 < len(eligibility_text(text)) <= 1000
    assert eligibility_text("") == ""


def test_ai_gets_the_entry_rules_that_the_description_limit_cuts():
    config = make_config(programs=PROGRAMS, llm={"enabled": True, "description_chars": 200})
    rule = "Possess no more than 12 months of work experience."
    job = _job("Graduate Programme", "About us. " * 100 + rule)
    payload = _job_payload(0, job, config)
    assert rule not in payload["description"]
    assert payload["program"] is True and rule in payload["eligibility"]
    assert set(_job_payload(0, _job("Private Banker", rule), config)) == {
        "id", "company", "title", "location", "description"}
    assert '"program": true' in _system_prompt(config)
    assert '"program": true' not in _system_prompt(make_config())
    assert criteria_hash(config) != criteria_hash(make_config())


def test_underscore_separates_words():
    assert normalize_text("Programme 2027_Private Bank") == "programme 2027 private bank"


def test_entry_rules_survive_the_ai_retry_queue():
    config = make_config(programs=PROGRAMS)
    rule = "Possess no more than 12 months of work experience."
    job = _job("Graduate Programme", "About us. " * 600 + rule)
    restored = queue.load(queue.entry(job, None, NOW)["job"])
    assert len(restored.description) < len(job.description)
    assert rule in _job_payload(0, restored, config)["eligibility"]


async def test_program_titles_reach_the_ai_without_a_family_keyword(tmp_path):
    config = make_config(
        programs=PROGRAMS, llm={"enabled": True},
        sources=[
            {"name": "Board", "type": "fake", "require_keyword_match": True,
             "jobs": [_listing("Global Markets Graduate", 1, "1"), _listing("Global Markets Lead", 1, "2")]},
            {"name": "Hotel", "type": "fake", "require_keyword_match": True, "role_families": ["product"],
             "jobs": [_listing("Front Desk Trainee", 1, "3")]},
        ],
    )
    sent: list[str] = []

    class FakeAI:
        available = True

        async def score(self, jobs):
            sent.extend(j.title for j in jobs)
            return {j.key: Verdict(80, "product", True, None, "ok") for j in jobs}

    async with Http(config.http) as http:
        runner = Runner(config, State(tmp_path), http, NOW)
        runner.llm = FakeAI()
        out = await runner.run_group("company_sites", config.groups["company_sites"])
    assert sent == ["Global Markets Graduate"] == [j.title for j in out.jobs]
    assert out.rejected == {"no_keyword": 2}


async def test_programs_are_read_first_when_details_are_limited(tmp_path, monkeypatch):
    monkeypatch.setattr("jobfinder.matching.pipeline.MAX_ENRICH_PER_GROUP", 1)
    read: list[str] = []

    async def enrich(self, job):
        read.append(job.title)

    monkeypatch.setattr("tests.conftest.FakeAdapter.enrich", enrich)
    await _titles(tmp_path, [_listing("Product Lead", 1, "1"), _listing("Product Graduate", 1, "2")],
                  programs=PROGRAMS)
    assert read == ["Product Graduate"]


def test_ai_is_told_when_a_program_could_not_be_read():
    config = make_config(programs=PROGRAMS)
    assert _job_payload(0, _job("Graduate"), config)["eligibility"] == "not read"
    assert _job_payload(0, _job("Graduate", "A short teaser of the role"), config)["eligibility"] == "not read"
    assert "eligibility" not in _job_payload(0, _job("Graduate", "Full text. " * 100), config)
