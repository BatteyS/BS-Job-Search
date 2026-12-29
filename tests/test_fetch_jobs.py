"""The scan from start to finish on made-up boards, and the tools that fill
sources/companies.yaml. No test here reaches the network."""

from __future__ import annotations

import json
import sqlite3
import sys
import urllib.error

import pytest
import yaml

import helpers  # noqa: F401  -- puts scripts/ on the path
import adzuna_source
import ats_adapters
import detect_ats
import fetch_jobs
import fetch_posting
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

    def run(companies, *extra, clusters=None):
        args = ["--clusters", clusters] if clusters else ["--all-clusters"]
        args += ["--out-dir", str(tmp_path), "--db", str(tmp_path / "seen.sqlite")]
        for option, data in (("--companies", {"companies": companies}),
                             ("--clusters-file", CLUSTERS), ("--filters", FILTERS)):
            path = tmp_path / f"{option[2:]}.yaml"
            path.write_text(yaml.safe_dump(data), encoding="utf-8")
            args += [option, str(path)]
        monkeypatch.setattr(sys, "argv", ["fetch_jobs.py", *args, *extra])
        kind = "dry-run-*.json" if "--dry-run" in extra else "candidates-*.json"
        before = set(tmp_path.glob("candidates-*.json"))
        assert fetch_jobs.main() == 0
        new, = set(tmp_path.glob(kind)) - before       # every scan writes one list of its own
        return json.loads(new.read_text(encoding="utf-8"))
    return run


@pytest.fixture
def offline(monkeypatch):
    def refuse(*a, **kw):
        raise urllib.error.HTTPError("http://x", 429, "quota", None, None)
    monkeypatch.setattr(ats_adapters.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(ats_adapters.time, "sleep", lambda seconds: None)


def test_cpp_and_csharp_are_two_jobs(scan, monkeypatch):
    jobs = [job(1, "C++ Engineer", "Text."), job(2, "C# Engineer", "Text.")]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (jobs, True))
    found = scan([ACME], "--no-enrich")
    assert {c["uid"]: c["duplicate_count"] for c in found["candidates"]} == {"u1": 1, "u2": 1}


def test_the_filters_decide_what_reaches_a_digest(scan, monkeypatch):
    jobs = [job(1, "Test Engineer", "Short."),
            job(2, "Test Engineer", "The longer text of the same posting."),
            job(3, "Low Pay Engineer", "Salary range: $50,000 - $60,000"),
            job(4, "Veteran Engineer", "Requires 9+ years of experience."),
            job(5, "Fair Pay Engineer", "Salary range: $70,000 - $95,000")]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (jobs, True))
    first = scan([ACME], "--no-enrich")
    assert {c["uid"]: c["duplicate_count"] for c in first["candidates"]} == {"u2": 2, "u5": 1}
    assert (first["stats"]["cut_comp"], first["stats"]["cut_experience"]) == (1, 1)
    assert scan([ACME], "--no-enrich")["candidates"] == []


def workday_job(n: int, title: str = "Engineer", posted: str | None = None) -> ats_adapters.Job:
    return ats_adapters.Job(uid=f"w{n}", ats="workday", company="Acme", token="acme", job_id=str(n),
                            title=title, location_raw="2 Locations | Austin, TX", url="",
                            posted_at=posted, detail_path=f"http://x/{n}")


def test_the_cities_behind_a_count_are_looked_up_once(scan, monkeypatch):
    asked, answers = [], {1: ["Boston, MA"], 2: ["Denver, CO"], 5: None}

    def detail(url, ats):
        n = int(url.rsplit("/", 1)[1])
        asked.append(n)
        return answers[n] and {"jobPostingInfo": {
            "jobDescription": "Text.", "location": "Austin, TX", "additionalLocations": answers[n]}}
    monkeypatch.setattr(ats_adapters, "http_json", detail)
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: ([
        workday_job(1), workday_job(2), workday_job(3, "Nurse"),
        workday_job(4, posted="2020-01-01T00:00:00+00:00"), workday_job(5)], True))
    first = scan([ACME], "--no-enrich")
    assert [(c["uid"], c["metro"], c["location_raw"]) for c in first["candidates"]] == [
        ("w1", "boston", "Austin, TX | Boston, MA")]
    assert sorted(asked) == [1, 2, 5]           # not the wrong title, not the old one
    assert (first["stats"]["cut_location"], first["stats"]["cut_age"]) == (2, 1)

    asked.clear()
    answers[5] = ["Boston, MA"]
    assert uids(scan([ACME], "--no-enrich")) == ["w5"]
    assert asked == [5]                         # only the one that could not be read
    # What was looked up is judged again when the user's cities change.
    asked.clear()
    denver = {"denver": {"penalty": 0, "states": ["CO"], "cities": ["denver"]}}
    monkeypatch.setitem(FILTERS, "metros", denver)
    assert uids(scan([ACME], "--no-enrich")) == ["w2"]


def uids(found: dict) -> list[str]:
    return sorted(c["uid"] for c in found["candidates"])


def test_a_job_that_was_cut_is_judged_again(scan, monkeypatch):
    jobs = [job(1, "Test Engineer", "A longer text."), job(2, "Field Engineer", "Text."),
            job(3, "Low Pay Engineer", "Salary range: $50,000 - $60,000"),
            job(4, "Veteran Engineer", "Requires 9+ years of experience.")]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (jobs, True))
    monkeypatch.setitem(FILTERS, "max_candidates", 1)
    first = scan([ACME], "--no-enrich")
    assert (uids(first), first["stats"]["clipped"]) == (["u1"], 1)
    assert uids(scan([ACME], "--no-enrich")) == ["u2"]         # above the limit last time
    monkeypatch.setitem(FILTERS, "comp", {"floor_usd": 40000})
    assert uids(scan([ACME], "--no-enrich")) == ["u3"]
    monkeypatch.setitem(FILTERS, "experience", {"hard_max_years": 12})
    assert uids(scan([ACME], "--no-enrich")) == ["u4"]
    assert uids(scan([ACME], "--no-enrich")) == []             # each was offered once


def test_a_job_cut_by_one_clusters_gate_reaches_another(scan, monkeypatch):
    gated = {"id": "eng", "include": ["engineer"], "aggregator_gate": ["solar"]}
    monkeypatch.setitem(CLUSTERS, "clusters", [gated, {"id": "civ", "include": ["civil"]}])
    found = job(1, "Civil Engineer", "Roads and bridges.")
    found.ats = "adzuna"
    monkeypatch.setattr(adzuna_source, "search", lambda *a, **kw: [found])
    run = ("--sources", "adzuna", "--no-enrich")
    assert uids(scan([], *run, clusters="eng")) == []
    assert uids(scan([], *run, clusters="civ")) == ["u1"]


def test_thin_postings_are_read_from_their_own_page(scan, monkeypatch):
    pages = {"dead": ("", "dead"), "old": ("Requires 9+ years of experience. " + "x " * 700, "ok"),
             "good": ("Requires 2+ years of experience. " + "x " * 700, "ok"), "odd": ("", "error")}
    jobs = [job(n, f"{name} Engineer", "Short.") for n, name in enumerate(pages)]
    for j, name in zip(jobs, pages):
        j.url = name
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (jobs, True))
    monkeypatch.setattr(fetch_posting, "fetch_description",
                        lambda url, **kw: (pages[url][0], {}, pages[url][1]))
    found = scan([ACME])
    assert uids(found) == ["u2", "u3"]
    assert (found["stats"]["enriched"], found["stats"]["cut_experience"]) == (2, 1)


def test_the_limit_leaves_a_place_for_each_metro(scan, monkeypatch):
    denver = {"penalty": -8, "states": ["CO"], "cities": ["denver"]}
    monkeypatch.setitem(FILTERS, "metros", FILTERS["metros"] | {"denver": denver})
    monkeypatch.setitem(FILTERS, "max_candidates", 3)
    jobs = [job(n, f"Engineer {n}", "Text.") for n in range(8)]
    for j in jobs[5:]:
        j.location_raw = "Denver, CO"
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (jobs, True))
    found = scan([ACME], "--no-enrich")
    assert sorted(c["metro"] for c in found["candidates"]) == ["boston", "boston", "denver"]


def test_a_preview_lists_titles_and_writes_nothing(scan, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(fetch_jobs, "list_board",
                        lambda c: ([job(1, "Test Engineer", "Text.")], True))
    with pytest.raises(ValueError):             # the fixture finds no new list
        scan([ACME], "--preview")
    assert "+ Test Engineer  [Acme]" in capsys.readouterr().err
    assert not list(tmp_path.glob("*.json"))


def test_an_old_database_brings_back_only_what_was_never_offered(scan, monkeypatch, tmp_path):
    """Before `duplicate` existed, copies of an offered job were `filtered` too."""
    con = sqlite3.connect(tmp_path / "seen.sqlite")
    con.executescript(fetch_jobs.SCHEMA)
    con.executemany("INSERT INTO jobs (uid, company, title, metro, status) VALUES (?,?,?,?,?)", [
        ("u1", "Acme", "Test Engineer", "boston", "candidate"),
        ("u2", "ACME", "Test  Engineer", "boston", "filtered"),      # its copy
        ("u3", "Acme", "Field Engineer", "boston", "filtered")])     # above the limit
    con.commit()
    con.close()
    jobs = [job(1, "Test Engineer", "Text."), job(2, "Test Engineer", "Text."),
            job(3, "Field Engineer", "Text.")]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (jobs, True))
    assert uids(scan([ACME], "--no-enrich")) == ["u3"]
    assert uids(scan([ACME], "--no-enrich")) == []
    con = sqlite3.connect(tmp_path / "seen.sqlite")
    assert dict(con.execute("SELECT uid, status FROM jobs")) == {
        "u1": "candidate", "u2": "duplicate", "u3": "candidate"}
    con.close()


def test_an_offered_job_stays_seen_after_a_tuning_run(scan, monkeypatch):
    jobs = [job(1, "Test Engineer", "Salary range: $90,000 - $95,000")]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (jobs, True))
    assert uids(scan([ACME], "--no-enrich")) == ["u1"]
    monkeypatch.setitem(FILTERS, "comp", {"floor_usd": 120000})
    assert uids(scan([ACME], "--no-enrich", "--ignore-seen")) == []
    monkeypatch.setitem(FILTERS, "comp", {"floor_usd": 80000})
    assert uids(scan([ACME], "--no-enrich")) == []


def test_a_second_scan_keeps_the_first_list(scan, monkeypatch, tmp_path):
    jobs = [job(1, "Test Engineer", "Text.")]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (jobs, True))
    assert uids(scan([ACME], "--no-enrich", "--dry-run")) == ["u1"]
    assert not list(tmp_path.glob("candidates-*.json"))
    assert uids(scan([ACME], "--no-enrich")) == ["u1"]
    first, = tmp_path.glob("candidates-*.json")
    text = first.read_text(encoding="utf-8")
    assert uids(scan([ACME], "--no-enrich", "--dry-run")) == []
    assert uids(scan([ACME], "--no-enrich")) == []
    assert first.read_text(encoding="utf-8") == text
    assert (tmp_path / f"{first.stem}-2.json").exists()


def test_a_job_is_not_seen_until_its_list_is_written(scan, monkeypatch, tmp_path):
    jobs = [job(1, "Test Engineer", "Text.")]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (jobs, True))
    with monkeypatch.context() as m:
        def full(*a):
            raise OSError("disk full")
        m.setattr(fetch_jobs, "new_list", full)
        with pytest.raises(OSError):
            scan([ACME], "--no-enrich")
    assert uids(scan([ACME], "--no-enrich")) == ["u1"]


def test_one_opening_on_two_sources_is_not_two(scan, monkeypatch):
    copy = job(9, "Test Engineer", "A snippet that is longer than the board's.")
    copy.ats = "adzuna"
    monkeypatch.setattr(fetch_jobs, "list_board",
                        lambda c: ([job(1, "Test Engineer", "Text.")], True))
    monkeypatch.setattr(adzuna_source, "search", lambda *a, **kw: [copy])
    run = ("--sources", "boards,adzuna", "--no-enrich")
    found = scan([ACME], *run)
    assert [(c["uid"], c["duplicate_count"]) for c in found["candidates"]] == [("u1", 1)]
    assert found["stats"]["duplicates"] == 1
    assert uids(scan([ACME], *run)) == []                      # the copy counts as seen too


def test_a_job_offered_before_is_not_new_on_another_source(scan, monkeypatch, tmp_path):
    copy, other = job(9, "Test Engineer", "Snippet."), job(8, "Field Engineer", "Snippet.")
    copy.ats = other.ats = "adzuna"
    board = [job(1, "Test Engineer", "Text.")]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: (board, True))
    monkeypatch.setattr(adzuna_source, "search", lambda *a, **kw: [copy, other])
    both = ("--sources", "boards,adzuna", "--no-enrich")
    assert uids(scan([ACME], "--no-enrich")) == ["u1"]
    assert uids(scan([ACME], *both, "--dry-run", "--ignore-seen")) == ["u1", "u8"]
    found = scan([ACME], *both)
    assert (uids(found), found["stats"]["duplicates"]) == (["u8"], 1)
    con = sqlite3.connect(tmp_path / "seen.sqlite")
    assert dict(con.execute("SELECT uid, status FROM jobs"))["u9"] == "duplicate"
    # The same source with a new id is a new opening, and an old offer is forgotten.
    board.append(job(2, "Test Engineer", "Text."))
    assert uids(scan([ACME], *both)) == ["u2"]
    con.execute("UPDATE jobs SET last_seen = '2020-01-01T00:00:00+00:00'")
    con.commit()
    con.close()
    copy.uid = "u10"
    assert uids(scan([ACME], *both)) == ["u10"]


@pytest.mark.parametrize("text, pay", [
    ("Pay range: $65 - $85 per hour. $20,000 sign-on bonus", (135200, 176800)),
    ("$65/hour - 85/hour", (135200, 176800)),
    ("Hourly rate: $65.50", (136240, 136240)),
    ("Salary: $95,000 - 140,000", (95000, 140000)),
    ("Salary: $95-120k plus bonus", (95000, 120000)),
    ("Salary: $95,000.00/year to $140,000.00/year", (95000, 140000)),
    ("Annual bonus of up to $25,000. Base salary $120,000 - $150,000", (120000, 150000)),
    ("Salary $95,000 - 10 weeks off", (95000, 95000)),
    ("Compensation: $20,000 - sign-on bonus", (None, None)),
    ("Pay range: $65 - $85", (None, None)),                    # no unit: not stated
    ("Compensation: $22,000 per month", (None, None)),
    ("Shift differential of $18/hour", (None, None)),
    ("$18 per hour weekend differential", (None, None)),
    ("$5 per hour", (None, None)),
    # A bonus on the next line, or as a label, is not this figure's.
    ("Salary: $85,000-$95,000\nBonus: 10%", (85000, 95000)),
    ("Salary: $140,000 Equity: yes", (140000, 140000)),
    ("Salary: $140,000 Sign-On Bonus: $5,000", (140000, 140000)),
    ("Base salary: $140,000 - $170,000 Commission: uncapped", (140000, 170000)),
    ("Annual base pay $130,000/year bonus eligible", (130000, 130000)),
    ("Salary: $100,000 - $120,000 annual bonus target 10%", (100000, 120000)),
    ("Salary: $120,000 - $150,000 401k match", (120000, 150000)),
    ("Salary: competitive. $25,000 sign-on bonus: paid in May", (None, None)),
    ("Salary: competitive. $25,000 annual bonus", (None, None)),
    # An hourly figure is the pay only where the text is about pay.
    ("We reimburse childcare up to $25/hour. Pay is competitive.", (None, None)),
    ("Our minimum wage is $18 per hour. Salary competitive", (None, None)),
    ("Pay is competitive. We cover $25/hour for childcare", (None, None)),
    ("Classes that cost $25/hour are free. Pay is competitive.", (None, None)),
    ("Pay is $30/hour and mileage is reimbursed", (62400, 62400)),
    ("Mileage is reimbursed and the pay is $30/hour", (62400, 62400)),
    ("The minimum wage is $18 per hour and we pay $30 per hour", (62400, 62400)),
    ("Nurses earn $40 - $55 per hour", (83200, 114400)),
    ("Full-time\n$40 - $55 per hour\nBoston", (83200, 114400)),
    ("$30/hour starting pay", (62400, 62400)),
    # A benefit or a budget is not the pay; benefits beside a salary change nothing.
    ("Compensation includes up to $40,000 in student loan repayment", (None, None)),
    ("Total compensation: loan forgiveness of up to $50,000", (None, None)),
    ("Compensation and benefits: $25,000 adoption assistance", (None, None)),
    ("Annual fertility benefit. Up to $30,000 fertility coverage", (None, None)),
    ("Manage an annual budget of $75,000", (None, None)),
    ("Manage a $75,000 annual budget", (None, None)),
    ("Manage a budget of $75,000. Salary: $120,000", (120000, 120000)),
    ("Manage the marketing and events budget: $75,000 annual", (None, None)),
    ("Salary and benefits: $120,000", (120000, 120000)),
    # A job title with "Budget" in it, or a salary budget, hides no salary.
    ("The base salary for this Budget Analyst position is $80,000 - $95,000", (80000, 95000)),
    ("Salary for the Budget Analyst: $80,000 - $95,000", (80000, 95000)),
    ("The budget for this position is $120,000 - $140,000 annually", (120000, 140000)),
    ("Hiring budget: $120,000 - $140,000 annual", (120000, 140000)),
    ("Annual salary within our budget: $95,000 - $120,000", (95000, 120000)),
    ("Office of Management and Budget $120,000 annual salary", (120000, 120000)),
    ("Total compensation: $90,000 - $110,000 Employee Assistance Program", (90000, 110000)),
    ("The annual salary for a Budget Associate is $70,000 - $80,000", (70000, 80000)),
    ("The pay range for the Budget and Finance Manager role is $80,000 to $95,000 annually",
     (80000, 95000)),
    ("Budget Manager, $80,000 - $95,000 annual salary", (80000, 95000)),
    ("We pay $80,000 - $95,000 to a Budget Analyst. Annual review", (80000, 95000)),
    ("Our salary budget for this position is $120,000 - $140,000", (120000, 140000)),
    ("Budget/Finance Analyst: $80,000 annual salary", (80000, 80000)),
    ("Salary budget: $90,000 - $110,000", (90000, 110000)),
    ("The Budget Manager runs an annual budget of $75,000", (None, None)),
    ("Salary: $120,000 plus $40,000 in loan repayment", (120000, 120000)),
])
def test_pay_is_read_as_a_year(text, pay):
    assert fetch_jobs.parse_comp(text, 15) == pay


@pytest.mark.parametrize("text, years", [
    ("Must be at least 18 years of age", None),
    ("Must be 21 years or older. Requires 3+ years of experience", 3),
    ("Acme has 20 years of experience building grids", None),
    ("Backed by 125 years of experience", None),
    ("Over 100 years of engineering experience stand behind our work.", None),
    ("Level I: 0-2 years of experience. Level III: 7+ years of experience.", 0),
    ("With over 20 years of experience, Acme builds grids", None),
    ("20+ years in business", None),
    ("3-5+ years of experience", 3),
    ("3 to 5 years of experience", 3),
    ("1.5 years of experience", None),
    # Still requirements:
    ("The ideal candidate has 8+ years of experience", 8),
    ("With 8+ years of experience in grids", 8),
    ("- Have 8+ years of experience", 8),
    ("At least 8 years of experience", 8),
    ("10+ years of operations experience", 10),
    ("8+ years of operations management experience required", 8),
    ("10+ years of service delivery experience", 10),
    ("12+ years of growth marketing experience", 12),
    ("12+ years in business development", 12),
    ("at least 10 years in business analysis", 10),
    ("10+ years in business, finance or a related field", 10),
    ("Minimum of 10 years in business.", 10),
    ("Bachelor's degree and have 10+ years of experience", 10),
    ("Able to travel and have 10+ years of experience", 10),
    ("With 10+ years of experience in Java, Kubernetes", 10),
    ("Requires a combined 10 years of education and experience", 10),
    ("A combined 10 years of education and experience", 10),
    ("Eight (8) years of experience", 8),
    ("5+ yrs of experience", 5),
    ("8 or more yrs of experience", 8),
    ("Must be 18 yrs. Experience preferred.", None),
    ("Acme has been in business 20 yrs. Experience required.", None),
    ("2 yrs experience", 2),
    ("Five (5) yrs. experience", 5),
    ("3-5 yrs experience", 3),
    ("Pay is $90,000 per yr", None),
    ("Minimum of eight (8) years", 8),
    ("Three (3) to five (5) years of experience", 3),
    ("8 or more years of experience", 8),
    ("Ten (10) or more years in commissioning", 10),
    ("Must be eighteen (18) years of age", None),
    ("Leader with 10 years of experience required", 10),
    ("Seeking a leader with 10 years of experience", 10),
    ("Proven experience as a team leader with 5+ years in manufacturing", 5),
    ("Background as a finance leader with 10+ years of experience", 10),
    ("The Head of Sales is a proven leader with 8+ years of experience", 8),
    ("Our next CFO is a finance leader with 10+ years of experience", 10),
    ("Join a team with 3+ years of experience in sales", 3),
    ("NP or PA, a licensed provider with 2+ years of experience", 2),
    ("You are a leader with 10 years of experience", 10),
    ("The lead is a team leader with 10 years of experience required", 10),
    ("We're looking for an RN to join our team with 2+ years of experience in acute care.", 2),
    ("Seeking an accountant to join our team with 7+ years of experience", 7),
    ("Join our company with 8+ years of experience in sales", 8),
    ("Looking for a Controller, a finance leader with 10+ years of experience", 10),
    ("The Director is a strategic leader with 10+ years of experience in finance.", 10),
    ("This role is a technical leader with 8+ years of experience", 8),
    ("Join us as a team leader with 5+ years of experience", 5),
    ("As a team leader with 3 years of experience, you will lead. 10+ years preferred", 3),
    # Still the company's own:
    ("Join Acme, a leader with 20 years of experience in solar", None),
    ("Join a company with 20 years of experience", None),
    ("Seeking an RN to join Acme, a company with 20 years of experience", None),
    ("As a leader with 20 years of experience, Acme builds grids", None),
    ("Acme has twenty (20) years of experience", None),
    ("Acme has 20 or more years of experience building grids", None),
    ("Acme is a leader with 20 years of experience in solar.", None),
    ("We are a team with 15 years of experience", None),
    ("Acme is a family-owned firm with over 20 years of experience", None),
    ("Acme, a company with 20 years of experience, builds grids", None),
    ("Acme combines 25 years of experience", None),
    ("Join us after 20+ years of growth and innovation.", None),
    ("Celebrating 15+ years of innovation in clean energy", None),
    ("With 20+ years in business, Acme builds grids", None),
    ("We build grids and have 20 years of experience", None),
    ("With 20 years of experience in grids, Acme Power & Light provides energy", None),
    ("A combined 20 years of experience", None),
])
def test_years_required(text, years):
    assert fetch_jobs.parse_years_required(text)[0] == years


def test_a_board_warning_ends_when_the_board_is_replaced(scan, monkeypatch):
    old = [ACME, {"name": "Beta", "ats": "lever", "token": 8451}]
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: ([], c["name"] == "Acme"))
    for _ in range(3):
        found = scan(old)
    assert [len(found[k]) for k in ("empty_boards", "stale_boards")] == [1, 1]
    found = scan([ACME | {"token": "acme2"}])
    assert found["empty_boards"] == found["stale_boards"] == []


def test_the_boards_table_holds_only_what_is_read(scan, monkeypatch, tmp_path):
    """A database from before still has the two old columns, and works."""
    monkeypatch.setattr(fetch_jobs, "list_board", lambda c: ([], True))
    scan([ACME])
    con = sqlite3.connect(tmp_path / "seen.sqlite")
    columns = {r[1] for r in con.execute("PRAGMA table_info(boards)")}
    assert not columns & {"last_count", "list_hash"}
    con.execute("ALTER TABLE boards ADD COLUMN last_count INT")
    con.execute("ALTER TABLE boards ADD COLUMN list_hash TEXT")
    con.commit()
    scan([ACME])
    assert con.execute("SELECT consecutive_empty FROM boards").fetchall() == [(2,)]
    con.close()


def test_two_workday_sites_of_one_employer_fail_apart(scan, monkeypatch):
    sites = [{"name": "Acme", "ats": "workday", "tenant": "acme", "site": s}
             for s in ("broken", "fine")]
    monkeypatch.setattr(fetch_jobs, "list_board",
                        lambda c: ([], False) if c["site"] == "broken" else ([], True))
    for _ in range(3):
        found = scan(sites)
    assert [b["token"] for b in found["stale_boards"]] == ["acme/broken"]
    assert [b["token"] for b in found["empty_boards"]] == ["acme/fine"]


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
    assert ats_adapters.list_board(board) == ([], False)
    monkeypatch.setattr(ats_adapters, "_open", lambda *a: empty)
    assert ats_adapters.list_board(board) == ([], True)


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
