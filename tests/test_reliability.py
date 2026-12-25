"""AI retries and queue, Discord identification, alarms and blind spots."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
import respx

from jobfinder.app import run
from jobfinder.matching.llm import LLMMatcher
from jobfinder.models import Job
from jobfinder.sources.http import DISCORD_UA, Http
from jobfinder.state import State, iso
from jobfinder.weekly import _blind_spots

from .conftest import NOW, make_config
from .test_pipeline import JOBS, telegram_texts, write_config

LLM = """llm:
  enabled: true
  providers: [{name: fake, base_url: "https://ai.example.test/v1", model: m, api_key_env: FAKE_AI_KEY}]
"""
AI_URL = "https://ai.example.test/v1/chat/completions"


def answer(*scores):
    results = [{"id": str(i), "score": s, "family": "product"} for i, s in enumerate(scores)]
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"results": results})}}]})


@pytest.fixture(autouse=True)
def env(monkeypatch):
    async def no_sleep(*_a, **_k):
        return None

    monkeypatch.setattr("asyncio.sleep", no_sleep)
    monkeypatch.setenv("FAKE_AI_KEY", "k")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")


def telegram():
    respx.post(url__startswith="https://api.telegram.org/").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": []}))


@respx.mock
async def test_job_waits_for_the_ai_and_is_sent_with_its_score(tmp_path):
    telegram()
    respx.post(AI_URL).mock(return_value=httpx.Response(503))
    write_config(tmp_path, jobs=[JOBS[0]], llm=LLM)
    await run(None, tmp_path, groups=["company_sites"], now=NOW)
    assert "Product Manager DACH" not in "\n".join(telegram_texts())
    assert "1 esperando la nota de la IA" in "\n".join(telegram_texts())

    respx.post(AI_URL).mock(return_value=answer(90))
    await run(None, tmp_path, groups=["company_sites"], now=NOW + timedelta(hours=1))  # between slots
    assert "Encaje 90/100" in "\n".join(telegram_texts())
    assert State(tmp_path).pending["company_sites"] == {}


@respx.mock
async def test_job_is_sent_unscored_after_a_day(tmp_path):
    telegram()
    respx.post(AI_URL).mock(return_value=httpx.Response(503))
    jobs = [JOBS[0], {"id": "9", "title": "Account Manager", "locations": ["Berlin"],
                      "posted": "2026-09-27T06:00:00+00:00"}]
    write_config(tmp_path, jobs=jobs, llm=LLM)
    await run(None, tmp_path, groups=["company_sites"], now=NOW)
    await run(None, tmp_path, groups=["company_sites"], now=NOW + timedelta(hours=25))
    text = "\n".join(telegram_texts())
    assert "Product Manager DACH" in text and "sin valorar por la IA" in text
    assert "Account Manager" not in text  # no keyword: keeps waiting, is not sent blind
    assert set(State(tmp_path).pending["company_sites"]) == {"secret-corp:9"}


@respx.mock
async def test_ai_outage_raises_one_alarm(tmp_path):
    telegram()
    respx.post(AI_URL).mock(return_value=httpx.Response(503))
    write_config(tmp_path, jobs=[JOBS[0]], llm=LLM)
    for hour in range(6):
        await run(None, tmp_path, groups=["company_sites"], now=NOW + timedelta(hours=hour))
    alarms = [x for x in telegram_texts() if "Algo falla" in x]
    assert len(alarms) == 1 and "La IA no está puntuando" in alarms[0]


@respx.mock
async def test_dead_channel_is_reported_on_the_working_one(tmp_path, monkeypatch):
    telegram()
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/x")
    hook = respx.post("https://discord.com/api/webhooks/1/x").mock(return_value=httpx.Response(403))
    write_config(tmp_path, jobs=[JOBS[0]])
    config = tmp_path / "config.yaml"
    config.write_text(config.read_text().replace("notify:\n", "notify:\n  discord: {enabled: true}\n"))
    for day in range(2):
        await run(None, tmp_path, groups=["company_sites"], now=NOW + timedelta(days=day))
    assert any("No se puede enviar a discord" in x for x in telegram_texts())
    assert hook.calls[0].request.headers["User-Agent"] == DISCORD_UA


@respx.mock
async def test_retired_model_is_reported_and_others_keep_browser_agent(monkeypatch):
    gone = respx.post("https://a.example.test/v1/chat/completions").mock(return_value=httpx.Response(410))
    cfg = make_config(llm={"enabled": True, "providers": [
        {"name": "a", "base_url": "https://a.example.test/v1", "model": "m", "api_key_env": "FAKE_AI_KEY"}]})
    async with Http() as http:
        matcher = LLMMatcher(cfg, http)
        await matcher.score([Job("s", "1", "Product Manager", "https://j.test/1", "Acme")])
    assert gone.call_count == 1 and matcher.unusable == {"a": 410}
    assert gone.calls[0].request.headers["User-Agent"] != DISCORD_UA


def test_blind_spot_when_a_board_has_jobs_the_company_site_never_matched(tmp_path):
    cfg = make_config(groups={"company_sites": {"times": ["09:00"]}, "boards": {"times": ["11:00"]}},
                      sources=[{"name": "Acme Bank", "type": "fake"}, {"name": "Board", "type": "fake", "group": "boards"}])
    state = State(tmp_path)
    for i in range(2):
        state.seen[f"board:{i}"] = {"src": "board", "company": "Acme Bank", "fp": f"f{i}", "tgt": "Ginebra",
                                    "notified": {"boards": iso(NOW)}}
        state.seen[f"acme-bank:{i}"] = {"src": "acme-bank", "company": "Acme Bank", "fp": f"f{i}"}  # seen, but in no target place
    window = (NOW - timedelta(days=7), NOW + timedelta(days=1))
    assert _blind_spots(cfg, state, *window) == {"Acme Bank": 2}
    state.seen["acme-bank:0"]["tgt"] = "Ginebra"
    assert _blind_spots(cfg, state, *window) == {}
