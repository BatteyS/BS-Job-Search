"""Scraped boards: a board that refuses or keeps failing is dropped for the run, each
keeps its pace, and nothing goes through a proxy.

PACE below is today's pace. A wanted change of pace changes it here too."""

from __future__ import annotations

import ast
import logging
import re
import sys
import types
from pathlib import Path

import pytest

import jobspy_source
from usajobs_source import annual_pay

TASKS = [(term, "bay_area", "San Francisco, CA") for term in ("a", "b", "c", "d")]

# Per board: rows asked for per query, whether queries run one at a time, the seconds
# between them, the queries per run, and whether each row costs a request of its own.
PACE = {
    "indeed": {"results": 400, "serial": False},
    "linkedin": {"results": 25, "serial": True, "pause": 5.0, "max_queries": 40,
                 "fetch_description": True},
    "glassdoor": {"results": 25, "serial": True, "pause": 2.0, "max_queries": 60,
                  "fetch_description": True},
    "ziprecruiter": {"results": 25, "serial": True, "pause": 2.0, "max_queries": 60,
                     "fetch_description": True},
}

SCRIPTS = Path(jobspy_source.__file__).resolve().parent
# Not a scraper: it reads one page, and honours the proxy the user's own network sets.
NOT_SCRAPERS = {"fetch_posting.py"}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(jobspy_source.time, "sleep", lambda seconds: None)


def board_logging(message: str, board: str = "glassdoor"):
    """A stand-in for JobSpy that logs `message` as an error and finds nothing."""
    calls = []

    def scrape_jobs(**kw):
        calls.append(kw["search_term"])
        logging.getLogger(f"jobspy.{board}").error(message)
        return None
    return scrape_jobs, calls


def test_a_board_that_keeps_failing_is_stopped():
    scrape_jobs, calls = board_logging("Glassdoor: location not parsed")
    rows, status = jobspy_source._board("glassdoor", scrape_jobs, TASKS, 336, 30, 1, False)
    assert rows == []
    assert len(calls) == jobspy_source.ERRORS_BEFORE_STOP
    assert "stopped after" in status and "location not parsed" in status


def test_a_refusing_board_gets_one_cool_off_then_stops(monkeypatch):
    waits = []
    monkeypatch.setattr(jobspy_source.time, "sleep", waits.append)
    scrape_jobs, calls = board_logging("Glassdoor response status code 403")
    _, status = jobspy_source._board("glassdoor", scrape_jobs, TASKS, 336, 30, 1, False)
    assert calls == ["a", "a"]
    assert waits == [65]
    assert "refused requests" in status


def test_indeed_asks_nothing_more_once_it_refuses():
    scrape_jobs, calls = board_logging("Indeed response status code 403", "indeed")
    _, status = jobspy_source._board("indeed", scrape_jobs, TASKS * 15, 336, 400, 4, False)
    assert len(calls) <= 4 and "refused requests" in status

    def raising(**kw):
        calls.append(kw["search_term"])
        raise RuntimeError("429 Too Many Requests")
    calls.clear()
    _, status = jobspy_source._board("indeed", raising, TASKS * 15, 336, 400, 4, False)
    assert len(calls) <= 4 and "refused requests" in status


def test_pay_is_counted_by_the_year():
    assert jobspy_source._annual(45, "hourly") == 93600
    assert jobspy_source._annual(5000, "monthly") == 60000
    assert jobspy_source._annual(float("nan"), "yearly") is None
    assert annual_pay([{"MinimumRange": "45.5", "MaximumRange": "60",
                        "RateIntervalCode": "PH"}]) == (94640, 124800)


def test_every_board_keeps_todays_pace():
    pace = {key: {name: value for name, value in cfg.items() if name not in ("jobspy", "label")}
            for key, cfg in jobspy_source.SITES.items()}
    assert pace == PACE
    assert jobspy_source.COOL_OFF_SECONDS == 65
    assert jobspy_source.ERRORS_BEFORE_STOP == 2


@pytest.mark.parametrize("board", [key for key, pace in PACE.items() if pace["serial"]])
def test_a_serial_board_asks_one_query_at_a_time_up_to_its_cap(monkeypatch, board):
    happened = []
    monkeypatch.setattr(jobspy_source.time, "sleep", happened.append)

    def scrape_jobs(**kw):
        happened.append("query")

    cap, pause = PACE[board]["max_queries"], PACE[board]["pause"]
    tasks = [(f"term {n}", "bay_area", "San Francisco, CA") for n in range(cap + 5)]
    jobspy_source._board(board, scrape_jobs, tasks, 336, PACE[board]["results"], 4, False)
    assert happened == ["query"] + [pause, "query"] * (cap - 1)


def test_more_results_are_asked_of_indeed_only(monkeypatch):
    asked = {}

    def scrape_jobs(**kw):
        asked[kw["site_name"][0]] = kw["results_wanted"]

    monkeypatch.setitem(sys.modules, "jobspy", types.SimpleNamespace(scrape_jobs=scrape_jobs))
    monkeypatch.setattr(jobspy_source.scan_config, "plan_queries", lambda *args: TASKS[:1])
    monkeypatch.setattr(jobspy_source, "_ranked", lambda tasks, *args: tasks)
    monkeypatch.setattr(jobspy_source.scan_config, "cluster_terms", lambda cfg: {})
    jobspy_source.search({"x"}, {}, results_wanted=900, sites=tuple(PACE), clusters_cfg={"x": {}})
    assert asked == {jobspy_source.SITES[key]["jobspy"]: 900 if key == "indeed" else PACE[key]["results"] for key in PACE}


def code_words(path: Path):
    """The names and strings in a script's code: comments and docstrings are left out."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    prose = {id(node.value) for node in ast.walk(tree)
             if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    for node in ast.walk(tree):
        if id(node) in prose:
            continue
        for field in ("id", "attr", "arg", "name", "asname", "module", "value"):
            word = getattr(node, field, None)
            if isinstance(word, str):
                yield word


def test_no_scraper_code_uses_a_proxy():
    scripts = [p for p in SCRIPTS.glob("*.py") if p.name not in NOT_SCRAPERS]
    assert SCRIPTS / "jobspy_source.py" in scripts
    found = [f"{p.name}: {word}" for p in scripts for word in code_words(p)
             if re.search(r"prox(y|ies)", word, re.I)]
    assert found == []
