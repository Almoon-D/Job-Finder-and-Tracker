"""`test-source` with several source numbers."""

from __future__ import annotations

import argparse

import pytest
import yaml

from jobfinder import tools
from jobfinder.sources.http import HttpError


@pytest.mark.parametrize("ref, numbers", [
    ("7", [7]), ("#7", [7]), ("7,12-15", [7, 12, 13, 14, 15]), ("3, 3,1", [3, 1]),
    ("Example Bank", []), ("https://example.test/jobs/7", []), ("", []),
])
def test_source_numbers(ref, numbers):
    assert tools.source_numbers(ref) == numbers


async def test_failure_does_not_stop_the_rest_nor_leak_its_url(monkeypatch, tmp_path, capsys):
    seen = []

    async def fake(args, data_dir):
        seen.append(args.source)
        if args.source == "2":
            raise HttpError(403, "HTTP 403 for https://secret-company.example.test/jobs")
        return 0

    monkeypatch.setattr(tools, "test_source", fake)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    code = await tools.test_sources(argparse.Namespace(source="1-3"), tmp_path)
    out = capsys.readouterr().out
    assert code == 1 and seen == ["1", "2", "3"]
    assert "HttpError (HTTP 403)" in out and "2 of 3" in out and "secret-company" not in out


def test_data_ref_never_applies_to_modes_that_save():
    from tests.test_workflows import ROOT

    text = (ROOT / ".github" / "workflows" / "jobfinder.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["run"]["steps"]
    ref = next(s for s in steps if s.get("name") == "Checkout private data repository")["with"]["ref"]
    assert "inputs.data_ref" in ref and '"test-source"' in ref
    assert '"run"' not in ref and '"bootstrap"' not in ref and '"tracker-sync"' not in ref
