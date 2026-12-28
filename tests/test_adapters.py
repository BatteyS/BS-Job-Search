"""What each source hands on for one posting: its places, pay, text and date. The
answers are made up in the shape each vendor documents. No test here reaches the network."""

from __future__ import annotations

import json

import pytest

import helpers  # noqa: F401  -- puts scripts/ on the path
import adzuna_source
import ats_adapters
import detect_ats
import usajobs_source

PLACES = {"metros": {"boston": {"penalty": 0, "states": ["MA"], "cities": ["boston"]}}}


def resolver(mode: str = "include"):
    from fetch_jobs import LocationResolver
    return LocationResolver(PLACES, mode=mode)


@pytest.fixture
def web(monkeypatch):
    """Answers every request from `pages`, a function of (url, posted data), and
    keeps the addresses asked for."""
    asked = []

    def serve(pages):
        def http(url, ats, *, data=None, **kw):
            asked.append(url)
            page = pages(url, data)
            return page if page is None or isinstance(page, bytes) else json.dumps(page).encode()
        monkeypatch.setattr(ats_adapters, "http", http)
        return asked
    return serve


def listed(web, ats: str, answer) -> ats_adapters.Job:
    web(lambda url, data: answer)
    jobs, ok, _ = ats_adapters.list_board({"name": "Acme", "ats": ats, "token": "acme"})
    assert ok and len(jobs) == 1
    return jobs[0]


# ------------------------------------------------------------------- lever


def lever(web, **fields) -> ats_adapters.Job:
    return listed(web, "lever", [{"id": "1", "text": "Engineer", "descriptionPlain": "Opening.",
                                  "categories": {"location": "Denver, CO"}, **fields}])


@pytest.mark.parametrize("pay, wanted", [
    ({"min": 45, "max": 60, "interval": "per-hour-wage"}, (93600, 124800)),
    ({"min": 90000, "max": 120000, "interval": "per-year-salary"}, (90000, 120000)),
    ({"min": 6000, "max": 8000, "interval": "per-month-salary"}, (72000, 96000)),
    ({"min": 3000, "max": 4000, "interval": "bi-week-salary"}, (78000, 104000)),
    ({"min": 3000, "max": 4000, "interval": "semi-month-salary"}, (72000, 96000)),
    ({"min": 90000, "max": 120000}, (90000, 120000)),
    # Nothing says what these are for, so they are not a year's pay.
    ({"min": 45, "max": 60}, (None, None)),
    ({"min": 5000, "max": 9000, "interval": "one-time"}, (None, None)),
    ({"min": 45, "max": "a lot", "interval": "per-hour-wage"}, (None, None)),
    ({"min": 90000, "max": 120000, "currency": "CAD"}, (None, None)),
    ("$45 an hour", (None, None)),
])
def test_lever_pay_is_counted_by_the_year(web, pay, wanted):
    j = lever(web, salaryRange=pay)
    assert (j.comp_min, j.comp_max) == wanted


def test_lever_keeps_its_requirements_and_closing_text(web):
    j = lever(web, lists=[{"text": "Requirements", "content": "<li>8+ years of experience</li>"}],
              salaryDescriptionPlain="Salary is by level.", additionalPlain="Base pay: $90,000")
    assert [part in j.description for part in
            ("Opening.", "Requirements", "8+ years of experience", "Salary is by level.",
             "Base pay: $90,000")] == [True] * 5
    assert "<li>" not in j.description
    assert lever(web, lists="none", additional=None).description == "Opening."


def test_lever_lists_every_city(web):
    j = lever(web, categories={"location": "Denver, CO",
                               "allLocations": ["Denver, CO", "Boston, MA"]})
    assert j.location_raw == "Denver, CO | Boston, MA"
    assert resolver().resolve(j.location_raw)[0] == "boston"
    assert lever(web, categories={"location": "Denver, CO",
                                  "allLocations": None}).location_raw == "Denver, CO"


# ---------------------------------------------------------- remote, both boards


def ashby(web, **fields) -> ats_adapters.Job:
    return listed(web, "ashby", {"jobs": [{"id": "1", "title": "Engineer",
                                           "location": "United States", **fields}]})


def test_a_remote_posting_says_so(web):
    for j in (ashby(web, workplaceType="Remote"),
              lever(web, workplaceType="remote", country="US",
                    categories={"location": "United States"})):
        assert j.location_raw == "United States | Remote"
        assert resolver("only").resolve(j.location_raw) == (None, True, -6)
        assert resolver("exclude").resolve(j.location_raw) is None


def test_only_remote_work_in_the_us_is_marked_remote(web):
    # isRemote alone does not say it: Ashby may set it on a hybrid role too.
    assert ashby(web, workplaceType="Hybrid", isRemote=True).location_raw == "United States"
    assert ashby(web, isRemote=True).location_raw == "United States"
    assert ashby(web, workplaceType="Remote", location="Remote - US").location_raw == "Remote - US"
    abroad = {"postalAddress": {"addressCountry": "Poland"}}
    assert ashby(web, workplaceType="Remote", location="Lodz", address=abroad).location_raw == "Lodz"
    both = ashby(web, workplaceType="Remote", location="Lodz", address=abroad, secondaryLocations=[
        {"location": "Ohio", "address": {"addressCountry": "United States"}}])
    assert both.location_raw == "Lodz | Ohio | Remote"
    assert lever(web, workplaceType="remote", country="PL",
                 categories={"location": "Lodz"}).location_raw == "Lodz"


# --------------------------------------------------------- pay that must be asked for


def test_ashby_is_asked_for_pay_and_only_salary_counts(web):
    def component(kind, low, high, interval="1 YEAR", currency="USD"):
        return {"compensationType": kind, "interval": interval, "currencyCode": currency,
                "minValue": low, "maxValue": high}

    def pay(*components):
        j = ashby(web, compensation={"compensationTiers": [{"components": list(components)}]})
        return j.comp_min, j.comp_max

    assert pay(component("Salary", 100000, 130000),
               component("EquityCashValue", 0, 900000),
               component("Bonus", 0, 200000)) == (100000, 130000)
    assert pay(component("Salary", 45, 60, "1 HOUR")) == (93600, 124800)
    assert pay(component("Salary", 3000, 4000, "2 WEEK")) == (78000, 104000)
    assert pay(component("Salary", 100000, 130000),
               component("Salary", 150000, 190000, currency="CAD")) == (100000, 130000)
    assert pay(component("EquityPercentage", 1, 2, "NONE"), None, "x") == (None, None)
    assert ashby(web, compensation={"compensationTiers": "see text"}).comp_max is None
    asked = web(lambda url, data: {"jobs": []})
    ats_adapters.list_board({"name": "Acme", "ats": "ashby", "token": "acme"})
    assert asked[-1].endswith("/job-board/acme?includeCompensation=true")


@pytest.mark.parametrize("ranges, wanted", [
    ([{"min_cents": 9000000, "max_cents": 12000000, "currency_type": "USD"}], (90000, 120000)),
    ([{"min_cents": 4500, "max_cents": 6000, "title": "Hourly range"}], (93600, 124800)),
    # Greenhouse has no field for the interval.
    ([{"min_cents": 4500, "max_cents": 6000, "title": "Pay"}], (None, None)),
    ([{"min_cents": 9000000, "max_cents": 12000000, "currency_type": "CAD"}], (None, None)),
    ([{"min_cents": None, "max_cents": None}, "x"], (None, None)),
    (None, (None, None)),
])
def test_greenhouse_is_asked_for_pay(web, ranges, wanted):
    asked = web(lambda url, data: {"content": "Text.", "pay_input_ranges": ranges})
    j = ats_adapters.Job(uid="u", ats="greenhouse", company="Acme", token="acme", job_id="7",
                         title="Engineer", location_raw="Boston, MA", url="", detail_path="7")
    ats_adapters.fetch_detail(j)
    assert (j.comp_min, j.comp_max) == wanted
    assert j.description == "Text."
    assert asked == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/7?pay_transparency=true"]


# ----------------------------------------------------------------- workday

WORKDAY = {"name": "Acme", "ats": "workday", "tenant": "acme", "site": "Jobs"}


def workday_pages(total: int, fails_at: int | None = None, **fields):
    def pages(url, data):
        start = data["offset"]
        if fails_at is not None and start >= fails_at:
            return None
        return {"total": total if start == 0 else 0, "jobPostings": [
            {"title": "Engineer", "bulletFields": [f"R{n}"], "externalPath": f"/job/x/E_R{n}",
             "locationsText": "Boston, MA", **fields} for n in range(start, min(total, start + 20))]}
    return pages


@pytest.mark.parametrize("path, place", [
    ("/job/Boston-MA/Engineer_R1", "Boston, MA"),
    ("/job/Boston-Massachusetts-USA/Engineer_R1", "Boston, Massachusetts, USA"),
    ("/job/New-York-New-York/Engineer_R1", "New York, New York"),
    ("/job/US-MA-Boston/Engineer_R1", "US MA Boston"),
    ("/job/Engineer_R1", None),
    (None, None),
])
def test_workday_jobs_in_several_cities_keep_the_one_in_their_address(web, path, place):
    web(workday_pages(1, locationsText="2 Locations", externalPath=path))
    (j,), _, _ = ats_adapters.list_board(WORKDAY)
    assert j.location_raw == ("2 Locations | " + place if place else "2 Locations")
    assert ats_adapters.places_hidden(j)
    found = resolver().resolve(j.location_raw)
    assert (found[0] if found else None) == ("boston" if place and "Boston" in place else None)


def test_the_workday_posting_names_every_city(web):
    web(workday_pages(1, locationsText="2 Locations"))
    (j,), _, _ = ats_adapters.list_board(WORKDAY)
    web(lambda url, data: {"jobPostingInfo": {"jobDescription": "Text.", "location": "Denver, CO",
                                              "additionalLocations": ["Boston, MA", None]}})
    ats_adapters.fetch_detail(j)
    assert j.location_raw == "Denver, CO | Boston, MA"
    assert not ats_adapters.places_hidden(j)


@pytest.mark.parametrize("total, fails_at, read, said", [
    (700, None, 500, "read 500 of 700"),
    (700, 40, 40, "read 40 of 700"),
    (45, None, 45, ""),
    (500, None, 500, ""),
])
def test_a_workday_board_cut_short_is_reported(web, capsys, total, fails_at, read, said):
    web(workday_pages(total, fails_at))
    jobs, ok, _ = ats_adapters.list_board(WORKDAY)
    assert (len(jobs), ok) == (read, True)
    err = capsys.readouterr().err
    assert said in err and bool(err) == bool(said)


# ---------------------------------------------------------- successfactors

SF = {"name": "Acme", "ats": "successfactors", "base": "https://jobs.acme.example"}


def sf_page(first: int, count: int) -> bytes:
    return "".join(f'<a href="/job/Boston-Engineer/{n}/" class="jobTitle-link">Engineer</a>'
                   f'<span class="jobLocation">Boston, MA</span>'
                   for n in range(first, first + count)).encode()


@pytest.mark.parametrize("total, fails_at, read, said", [
    (700, None, 500, "there may be more"),
    (700, 50, 50, "could not be read"),
    (30, None, 30, ""),
])
def test_a_successfactors_board_cut_short_is_reported(web, capsys, total, fails_at, read, said):
    def pages(url, data):
        start = int(url.rsplit("=", 1)[1])
        if fails_at is not None and start >= fails_at:
            return None
        return sf_page(10000 + start, max(0, min(25, total - start))) or b"<html>"
    web(pages)
    jobs, ok, _ = ats_adapters.list_board(SF)
    assert (len(jobs), ok) == (read, True)
    err = capsys.readouterr().err
    assert said in err and bool(err) == bool(said)


@pytest.mark.parametrize("markup, wanted", [
    ('<meta itemprop="datePosted" content="Tue Dec 01 02:00:00 UTC 2026">', "2026-12-01"),
    ('<meta content="2026-12-01" itemprop="datePosted">', "2026-12-01"),
    ('<span itemprop="datePosted">Dec 1, 2026</span>', "2026-12-01"),
    ('<script>{"@type": "JobPosting", "datePosted": "2026-12-01T00:00:00Z"}</script>',
     "2026-12-01"),
    # Day or month first? Not known, so not read.
    ('<meta itemprop="datePosted" content="03/04/2026">', None),
    ("", None),
])
def test_successfactors_dates_come_from_the_posting(web, markup, wanted):
    web(lambda url, data: (markup + '<div class="jobdescription">Text.</div>').encode())
    j = ats_adapters.Job(uid="u", ats="successfactors", company="Acme", token="t", job_id="1",
                         title="Engineer", location_raw="Boston, MA", url="", detail_path="https://x")
    ats_adapters.fetch_detail(j)
    assert (j.posted_at or "")[:10] == (wanted or "")
    assert "Text." in j.description


# ---------------------------------------------------------------- the free APIs


def test_usajobs_keeps_every_city():
    def item(places):
        return {"MatchedObjectId": "1", "MatchedObjectDescriptor": {
            "PositionTitle": "Engineer", "DepartmentName": "Dept", "PositionLocation": places}}
    j = usajobs_source.to_job(item([{"LocationName": "Denver, Colorado"},
                                    {"LocationName": "Boston, Massachusetts"},
                                    {"LocationName": "Denver, Colorado"}, {}]), [])
    assert j.location_raw == "Denver, Colorado | Boston, Massachusetts"
    assert resolver().resolve(j.location_raw)[0] == "boston"
    assert usajobs_source.to_job(item(None), []).location_raw == ""


@pytest.mark.parametrize("mark, pay", [
    ("1", (None, None)), (1, (None, None)), (True, (None, None)),
    ("0", (61000, 65000)), (0, (61000, 65000)), (None, (61000, 65000)),
])
def test_adzuna_estimates_are_not_pay(mark, pay):
    j = adzuna_source.to_job({"id": "1", "title": "Engineer", "company": {"display_name": "Acme"},
                              "salary_min": 61000, "salary_max": 65000,
                              "salary_is_predicted": mark}, "Boston, MA")
    assert (j.comp_min, j.comp_max) == pay


# -------------------------------------------------------------- detect_ats


@pytest.mark.parametrize("address", ["acme-grid.com", "www.acme-grid.com", "https://acme-grid.com",
                                     "https://www.acme-grid.com/", "HTTP://WWW.acme-grid.com"])
def test_a_pasted_address_names_the_company(monkeypatch, address):
    asked = []
    monkeypatch.setattr(detect_ats, "get", lambda url: (asked.append(url), ("", ""))[1])
    assert detect_ats.detect(address)["name"] == "Acme Grid"
    assert asked[0] == "https://careers.acme-grid.com"
