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

import fetch_jobs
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


def refusing_pages(refused_queries):
    """A stand-in for JobSpy 1.4.1 on a board whose search works and whose job pages are
    refused, two of three, in the first `refused_queries` queries."""
    calls = []

    def scrape_jobs(**kw):
        calls.append(kw["search_term"])
        # What JobSpy does with verbose=0.
        logging.getLogger("jobspy").setLevel(logging.ERROR)
        refused = len(calls) <= refused_queries
        if refused:
            for n in "23":
                logging.getLogger("jobspy.linkedin").warning(
                    f"job {n}: response status code 429 (blocked: use a proxy)")
        return Rows([row(id=n, description="" if refused and n != "1" else f"text {len(calls)}")
                     for n in "123"])
    return scrape_jobs, calls


@pytest.fixture
def jobspy_level():
    """Puts back the level a stand-in sets on JobSpy's logger."""
    logger = logging.getLogger("jobspy")
    level = logger.level
    yield
    logger.setLevel(level)


def test_a_board_that_refuses_job_pages_is_stopped(monkeypatch, caplog, jobspy_level):
    waits = []
    monkeypatch.setattr(jobspy_source.time, "sleep", waits.append)
    scrape_jobs, calls = refusing_pages(99)
    rows, status = jobspy_source._board("linkedin", scrape_jobs, TASKS, 336, 25, 1, False)
    assert calls == ["a", "a"]
    assert waits == [65]
    assert "refused requests" in status
    # The one page that was read counts, the warnings stay off the screen, and the
    # logger is left as it was.
    assert {j.job_id for j in rows} == {"1", "2", "3"}
    assert caplog.records == []
    logger = logging.getLogger("jobspy.linkedin")
    assert (logger.level, logger.filters) == (logging.NOTSET, [])


def test_after_the_cool_off_the_postings_with_text_come_first(jobspy_level):
    scrape_jobs, calls = refusing_pages(1)
    rows, status = jobspy_source._board("linkedin", scrape_jobs, TASKS[:2], 336, 25, 1, False)
    assert calls == ["a", "a", "b"] and "refused" not in status
    first = {}
    for j in rows:
        first.setdefault(j.job_id, j.description)
    assert first == {"1": "text 1", "2": "text 2", "3": "text 2"}


def test_other_warnings_do_not_stop_a_board(jobspy_level):
    calls = []

    def scrape_jobs(**kw):
        calls.append(kw["search_term"])
        log = logging.getLogger("jobspy.linkedin")
        log.warning("job 4: Read timed out")
        log.warning("skipping job: 1 validation error, input_value='403 Main St, road blocked'")
    _, status = jobspy_source._board("linkedin", scrape_jobs, TASKS, 336, 25, 1, False)
    assert calls == ["a", "b", "c", "d"]
    assert "stopped" not in status and "failed" not in status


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
    # Without a period, a small amount is not a year's pay.
    assert jobspy_source._annual(1900, "") is None
    assert jobspy_source._annual(95000, "") == 95000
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


@pytest.mark.parametrize("clusters, metros", [(6, 7), (10, 7), (15, 11)])
def test_a_cap_leaves_out_no_metro_and_no_cluster(clusters, metros):
    terms = {f"c{c:02}": [f"c{c:02} first", f"c{c:02} second"] for c in range(clusters)}
    # Two metros have two search places, like the Bay Area.
    places = {f"m{m:02}": [f"{m}", f"{m} too"][:1 + (m < 2)] for m in range(metros)}
    tasks = jobspy_source.scan_config.plan_queries(set(terms), terms, places)
    ranked = jobspy_source._ranked(tasks, set(terms), terms)
    assert sorted(ranked) == sorted(tasks)
    first = ranked[:PACE["linkedin"]["max_queries"]]
    assert {t[1] for t in first} == set(places)
    assert {t[0] for t in first} == {t[0] for t in terms.values()}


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


def test_errors_that_were_raised_are_named_in_the_status():
    def scrape_jobs(**kw):
        raise ValueError("no such\nfield")
    _, status = jobspy_source._board("indeed", scrape_jobs, TASKS, 336, 400, 1, False)
    assert status.endswith("; 4 failed (ValueError: no such field)")


@pytest.mark.parametrize("board", [key for key, pace in PACE.items() if pace["serial"]])
def test_a_raised_error_is_not_a_refusal(monkeypatch, board):
    waits = []
    monkeypatch.setattr(jobspy_source.time, "sleep", waits.append)

    def scrape_jobs(**kw):
        raise ValueError("no such\nfield")
    _, status = jobspy_source._board(board, scrape_jobs, TASKS, 336, 25, 1, False)
    assert waits == [PACE[board]["pause"]]
    assert "stopped after 2 failed queries in a row (ValueError: no such field)" in status

    def refusing(**kw):
        raise RuntimeError("429 Too Many Requests")
    waits.clear()
    _, status = jobspy_source._board(board, refusing, TASKS, 336, 25, 1, False)
    assert waits == [65] and "refused requests" in status


class Rows(list):
    """As much of a pandas table as the module reads."""
    empty = False

    def iterrows(self):
        return enumerate(self)


def row(**fields):
    return {"id": "1", "title": "Engineer", "company": "Acme", "location": "United States"} | fields


def test_linkedin_is_asked_for_remote_work_in_words():
    asked = []
    found = Rows([row(id="1", description="This is a fully remote position."),
                  row(id="2", description="We install remote monitoring."),
                  row(id="3", description="A remote role, hybrid after a year."),
                  row(id="4", title="Engineer (Remote)")])

    def scrape_jobs(**kw):
        asked.append(kw)
        return found
    task = [("engineer", jobspy_source.scan_config.NATIONWIDE, "nationwide")]
    rows, _ = jobspy_source._board("linkedin", scrape_jobs, task, 336, 25, 1, False)
    assert len(asked) == 1
    assert (asked[0]["search_term"], asked[0]["location"]) == ("engineer remote", "United States")
    assert "is_remote" not in asked[0]
    assert ["Remote" in j.location_raw for j in rows] == [True, False, False, True]

    rows, _ = jobspy_source._board("indeed", scrape_jobs, task, 336, 25, 1, False)
    assert (asked[1]["search_term"], asked[1]["is_remote"]) == ("engineer", True)
    assert "location" not in asked[1]
    assert [j.location_raw for j in rows] == ["United States"] * 4


@pytest.mark.parametrize("title, text, remote", [
    ("Remote Sensing Engineer", "", False),
    ("Remote Sensing Engineer", "This is a fully remote position.", True),
    ("Remote Sensing Engineer", "This position is remote.", True),
    ("Remote Sensing Engineer", "This position is remote sensing work.", False),
    ("Remote Monitoring Nurse - Work From Home", "", True),
    ("Remote Monitoring Nurse (WFH)", "", True),
    ("Remote Monitoring Nurse (No Work From Home)", "", False),
    ("Remote-Sensing Analyst", "", False),
    ("Remote Terminal Technician", "This job is remote terminal unit work.", False),
    ("Remote Site Reliability Engineer", "", True),
])
def test_a_field_called_remote_is_no_remote_job(title, text, remote):
    # JobSpy sets is_remote on LinkedIn for the word anywhere in the title.
    j = jobspy_source.to_job(row(title=title, location="Boston, MA", description=text,
                                 is_remote=True), "linkedin", "")
    assert (j.location_raw, j.is_remote) == ("Boston, MA" + ", Remote" * remote, remote)


def test_a_remote_mark_is_kept_when_a_metro_found_the_job_first(monkeypatch):
    found = Rows([row(title="Engineer", location="Oak Park, IL", description="A remote role.")])
    monkeypatch.setitem(sys.modules, "jobspy",
                        types.SimpleNamespace(scrape_jobs=lambda **kw: found))
    [j] = jobspy_source.search(
        {"eng"}, {"chicago": ["Chicago, IL"], "nationwide": ["nationwide"]}, sites=("linkedin",),
        clusters_cfg={"clusters": [{"id": "eng", "search_terms": ["engineer"]}]})
    assert j.location_raw == "Oak Park, IL, Remote" and j.is_remote


@pytest.mark.parametrize("board", ["indeed", "glassdoor"])
def test_pay_that_may_be_an_estimate_counts_only_when_the_posting_states_it(board):
    def pay(low, high, interval, text, site=board):
        j = jobspy_source.to_job(row(min_amount=low, max_amount=high, interval=interval,
                                     description=text), site, "")
        return j.comp_min, j.comp_max
    assert pay(61000, 65000, "yearly", "A good job.") == (None, None)
    assert pay(61000, 65000, "yearly", "Pay: $61,000.00 - $65,000.00") == (61000, 65000)
    assert pay(61000, 65000, "yearly", "Pay: $61K–$65K") == (61000, 65000)
    assert pay(45, 60, "hourly", "We pay $45 to 60 an hour") == (93600, 124800)
    assert pay(25, 30, "hourly", "Drive 25 miles in 30 minutes, 25-30 days a year") == (None, None)
    assert pay(float("nan"), 65000, "yearly", "Up to $65,000") == (None, 65000)
    # LinkedIn and ZipRecruiter show only what the employer gave.
    assert pay(61000, 65000, "yearly", "A good job.", "linkedin") == (61000, 65000)


def test_pay_that_jobspy_guessed_from_the_text_is_left_to_our_own_reader():
    text = "Sign-on bonus: $5,000 - $6,000. Salary: $120,000 - $150,000."
    pay = {"min_amount": 5000, "max_amount": 6000, "interval": "monthly", "description": text}
    j = jobspy_source.to_job(row(salary_source="description", **pay), "linkedin", "")
    assert (j.comp_min, j.comp_max) == (None, None)
    assert fetch_jobs.parse_comp(j.description, 0) == (120000, 150000)
    j = jobspy_source.to_job(row(salary_source="direct_data", **pay), "linkedin", "")
    assert (j.comp_min, j.comp_max) == (60000, 72000)
