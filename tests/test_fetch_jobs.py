"""The scan from start to finish on made-up boards, and the tools that fill
sources/companies.yaml. No test here reaches the network."""

from __future__ import annotations

import json
import sys
import urllib.error

import pytest
import yaml

import helpers  # noqa: F401  -- puts scripts/ on the path
import adzuna_source
import ats_adapters
import detect_ats
import fetch_jobs
import resolve_ats
import usajobs_source

CLUSTERS = {"clusters": [{"id": "eng", "include": [r"\bengineer\b"], "search_terms": ["engineer"],
                          "usajobs_terms": ["engineer"]}]}
FILTERS = {"comp": {"floor_usd": 80000}, "experience": {"hard_max_years": 6},
           "metros": {"boston": {"penalty": 0, "search_as": "Boston, MA", "states": ["MA"],
                                 "cities": ["boston"]}}}
ACME = {"name": "Acme", "ats": "greenhouse", "token": "acme"}


def job(n: int, title: str, text: str) -> ats_adapters.Job:
    return ats_adapters.Job(uid=f"u{n}", ats="greenhouse", company="Acme", token="acme",
                            job_id=str(n), title=title, location_raw="Boston, MA", url="",
                            description=text)


@pytest.fixture
def scan(tmp_path, monkeypatch):
    """Runs the scan over `companies` in a temporary folder; returns what it wrote."""
    monkeypatch.setattr(fetch_jobs, "out_allowed", lambda *a, **kw: True)

    def run(companies, *extra):
        args = ["--all-clusters", "--out-dir", str(tmp_path), "--db", str(tmp_path / "seen.sqlite")]
        for option, data in (("--companies", {"companies": companies}),
                             ("--clusters-file", CLUSTERS), ("--filters", FILTERS)):
            path = tmp_path / f"{option[2:]}.yaml"
            path.write_text(yaml.safe_dump(data), encoding="utf-8")
            args += [option, str(path)]
        monkeypatch.setattr(sys, "argv", ["fetch_jobs.py", *args, *extra])
        assert fetch_jobs.main() == 0
        return json.loads(next(tmp_path.glob("candidates-*.json")).read_text(encoding="utf-8"))
    return run


@pytest.fixture
def offline(monkeypatch):
    def refuse(*a, **kw):
        raise urllib.error.HTTPError("http://x", 429, "quota", None, None)
    monkeypatch.setattr(ats_adapters.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(ats_adapters.time, "sleep", lambda seconds: None)


def test_the_filters_decide_what_reaches_a_digest(scan, monkeypatch):
    jobs = [job(1, "Test Engineer", "Short."),
            job(2, "Test Engineer", "The longer text of the same posting."),
            job(3, "Low Pay Engineer", "Salary range: $50,000 - $60,000"),
            job(4, "Veteran Engineer", "Requires 9+ years of experience."),
            job(5, "Fair Pay Engineer", "Salary range: $70,000 - $95,000")]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (jobs, True, "h"))
    first = scan([ACME], "--no-enrich")
    assert {c["uid"]: c["duplicate_count"] for c in first["candidates"]} == {"u2": 2, "u5": 1}
    assert (first["stats"]["cut_comp"], first["stats"]["cut_experience"]) == (1, 1)
    assert scan([ACME], "--no-enrich")["candidates"] == []


def test_a_board_warning_ends_when_the_board_is_replaced(scan, monkeypatch):
    old = [ACME, {"name": "Beta", "ats": "lever", "token": 8451}]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: ([], c["name"] == "Acme", ""))
    for _ in range(3):
        found = scan(old)
    assert [len(found[k]) for k in ("empty_boards", "stale_boards")] == [1, 1]
    found = scan([ACME | {"token": "acme2"}])
    assert found["empty_boards"] == found["stale_boards"] == []


@pytest.mark.parametrize("source", [adzuna_source, usajobs_source])
def test_a_broken_source_does_not_end_the_scan(scan, monkeypatch, capsys, source):
    def broken(*a, **kw):
        raise ValueError("bad key file")
    monkeypatch.setattr(source, "search", broken)
    name = source.__name__.removesuffix("_source")
    assert scan([], "--sources", name)["candidates"] == []
    assert f"{name} skipped: ValueError: bad key file" in capsys.readouterr().err


@pytest.mark.parametrize("source", [adzuna_source, usajobs_source])
def test_failed_queries_are_reported(offline, monkeypatch, capsys, source):
    monkeypatch.setattr(source, "load_creds", lambda: ("a", "b"))
    kw = {"agencies": []} if source is usajobs_source else {}
    assert source.search({"eng"}, {"boston": ["Boston, MA"]}, clusters_cfg=CLUSTERS, **kw) == []
    assert "1 of 1 queries failed" in capsys.readouterr().err


BOARDS = [(ACME, b'{"jobs": []}'), (ACME | {"ats": "lever"}, b"[]"),
          (ACME | {"ats": "ashby"}, b'{"jobs": []}'),
          ({"name": "A", "ats": "workday", "tenant": "a", "site": "s"}, b'{"jobPostings": []}'),
          ({"name": "A", "ats": "successfactors", "base": "https://a.example"}, b"<html>")]


@pytest.mark.parametrize("board, empty", BOARDS, ids=[b["ats"] for b, _ in BOARDS])
def test_an_unreachable_board_is_not_an_empty_one(offline, monkeypatch, board, empty):
    assert ats_adapters.list_board(board) == ([], False, "")
    monkeypatch.setattr(ats_adapters, "_open", lambda *a: empty)
    assert ats_adapters.list_board(board) == ([], True, "")


@pytest.mark.parametrize("link, token", [
    ("boards.greenhouse.io/embed/job_board/js?for=acmegrid", "acmegrid"),
    ("boards.greenhouse.io/embed/job_app?token=1&amp;for=acme", "acme"),
    ("job-boards.greenhouse.io/acme/jobs/1", "acme"),
    ("boards.greenhouse.io/embed/job_board/js", None),
    ("boards.greenhouse.io/embed?x=1", None),
])
def test_an_embedded_greenhouse_board_gives_its_own_token(monkeypatch, link, token):
    monkeypatch.setattr(detect_ats, "get", lambda url: (url, f'<script src="https://{link}">'))
    assert detect_ats.detect("acme.example").get("config", {}).get("token") == token


def test_an_entry_to_paste_is_valid_yaml():
    entry = yaml.safe_load(detect_ats.emit({"name": "Lowe's", "ats": "lever", "token": "l"}, 3))
    assert entry[0]["name"] == "Lowe's"


def test_regenerating_the_boards_keeps_the_manual_ones(tmp_path, monkeypatch):
    out, seed = tmp_path / "companies.yaml", tmp_path / "seed.txt"
    out.write_text("# `manual:` below\ncompanies: []\nmanual:\n  - {name: Beta, ats: workday}\n",
                   encoding="utf-8")
    seed.write_text("Acme\n", encoding="utf-8")
    monkeypatch.setattr(resolve_ats, "out_allowed", lambda *a: True)
    monkeypatch.setattr(resolve_ats, "probe", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["resolve_ats.py", str(seed), "-o", str(out)])
    assert resolve_ats.main() == 0
    made = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert made["manual"] == [{"name": "Beta", "ats": "workday"}] and made["unresolved"] == ["Acme"]
