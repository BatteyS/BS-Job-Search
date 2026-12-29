"""What Adzuna is asked for."""

from __future__ import annotations

import urllib.parse

import adzuna_source
from fetch_jobs import LocationResolver


def test_a_city_is_searched_40_miles_around(monkeypatch):
    asked = []
    monkeypatch.setattr(adzuna_source, "load_creds", lambda: ("a", "b"))
    monkeypatch.setattr(adzuna_source, "api_json", lambda url, *args: asked.append(url) or {})
    adzuna_source.search({"eng"}, {"boston": ["Boston, MA"]},
                         clusters_cfg={"clusters": [{"id": "eng", "search_terms": ["engineer"]}]})
    [url] = asked
    params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    # In kilometres, by Adzuna's API description: 64 km is 40 miles.
    assert (params["where"], params["distance"]) == (["Boston, MA"], ["64"])


def test_only_a_remote_job_is_marked_remote_whichever_search_found_it_first(monkeypatch):
    def posting(n, title, town, state):
        return {"id": n, "title": title, "company": {"display_name": "Acme"},
                "location": {"display_name": town, "area": ["US", state]}}
    found = [posting(1, "Engineer (Remote)", "Oak Park, Cook County", "Illinois"),
             posting(2, "Remote Sensing Engineer", "Houston, Harris County", "Texas"),
             posting(3, "Remote Site Reliability Engineer", "Houston, Harris County", "Texas"),
             posting(4, "Remote Monitoring Nurse (WFH)", "Houston, Harris County", "Texas")]
    monkeypatch.setattr(adzuna_source, "load_creds", lambda: ("a", "b"))
    monkeypatch.setattr(adzuna_source, "api_json", lambda *args: {"results": found})
    chicago = {"states": ["IL"], "cities": ["chicago"]}
    jobs = adzuna_source.search(
        {"eng"}, {"chicago": ["Chicago, IL"], "nationwide": ["nationwide"]},
        clusters_cfg={"clusters": [{"id": "eng", "search_terms": ["engineer"]}]})
    places = LocationResolver({"metros": {"chicago": chicago}}, places={})
    assert [bool(places.resolve(j.location_raw)) for j in jobs] == [True, False, True, True]
