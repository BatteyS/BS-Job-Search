"""Fetching a posting: LinkedIn's page chrome must not pass for a description."""

from __future__ import annotations

from http.client import HTTPMessage
from types import SimpleNamespace

import pytest
import requests
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from requests.utils import get_encoding_from_headers

import fetch_posting

CHROME = "<nav>Sign in Join now</nav>" + "<p>Similar jobs: Project Engineer, Hayward</p>" * 200


def linkedin_page(description: str) -> str:
    return (f"<html><body>{CHROME}<section class=\"show-more-less-html\">"
            f"<div class=\"show-more-less-html__markup relative\">{description}</div>"
            f"</section>{CHROME}</body></html>")


class Page:
    def __init__(self, html: str, url: str):
        self.html, self.url = html, url


def network(monkeypatch, handler):
    """Stand in for the wire under a real requests.Session, so cookies, redirects
    and headers behave as they do for real. handler(request) returns
    (status, headers, body bytes); the urls and cookies asked are recorded."""
    asked = []

    def send(self, request, **kw):
        asked.append(SimpleNamespace(url=request.url, cookie=request.headers.get("Cookie"),
                                     headers=dict(request.headers)))
        status, headers, body = handler(request)
        r = requests.Response()
        r.status_code, r.url, r.request = status, request.url, request
        r.headers, r._content = CaseInsensitiveDict(headers), body
        r.encoding = get_encoding_from_headers(r.headers)
        msg = HTTPMessage()
        for cookie in r.headers.get("set-cookie", "").split("\n"):
            if cookie:
                msg["Set-Cookie"] = cookie
        r.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=msg))
        return r
    monkeypatch.setattr(HTTPAdapter, "send", send)
    monkeypatch.setattr(requests, "get", lambda *a, **kw: pytest.fail("one session per fetch"))
    return asked


@pytest.fixture
def serve(monkeypatch):
    def serve(html: str, url: str = "https://www.linkedin.com/jobs/view/1"):
        network(monkeypatch, lambda req: (200, {"content-type": "text/html; charset=utf-8"},
                                          html.encode("utf-8")))
    return serve


def test_a_blurb_only_linkedin_listing_is_too_short(serve):
    serve(linkedin_page("<p>At Acme Solar, our vision is a brighter grid.</p>"))
    text, meta, status = fetch_posting.fetch_description("https://www.linkedin.com/jobs/view/1")
    assert status == "short"
    assert meta["source"] == "linkedin" and "Similar jobs" not in text


def test_a_full_linkedin_listing_keeps_only_the_posting(serve):
    body = "<p>Own BESS projects from scoping to commissioning.</p>" * 40
    serve(linkedin_page(f"<div>{body}</div>"))
    text, _, status = fetch_posting.fetch_description("https://www.linkedin.com/jobs/view/1")
    assert status == "ok"
    assert "Own BESS projects" in text and "Similar jobs" not in text


def test_other_boards_still_fall_back_to_the_page(serve):
    serve("<html><body>" + "<p>Responsibilities and requirements.</p>" * 60 + "</body></html>",
          url="https://jobs.example.com/123")
    _, meta, status = fetch_posting.fetch_description("https://jobs.example.com/123")
    assert status == "ok" and meta["source"] == "page-text"


def test_describe_reads_a_page_already_fetched_without_the_network(monkeypatch):
    """Python in a browser has no requests: the page fetches, describe() reads."""
    monkeypatch.setattr(fetch_posting, "requests", None)
    desc = "<p>Own BESS projects from scoping to commissioning.</p>" * 40
    page = ('<html><script type="application/ld+json">'
            '{"@type": "JobPosting", "title": "Project Engineer", '
            '"hiringOrganization": {"name": "Acme Solar"}, '
            f'"description": "{desc}"}}</script></html>')
    text, meta, status = fetch_posting.describe(page, "https://jobs.example.com/9")
    assert status == "ok" and meta["source"] == "json-ld"
    assert meta["company"] == "Acme Solar" and meta["final_url"] == "https://jobs.example.com/9"
    assert "Own BESS projects" in text


def test_classify_judges_text_read_from_a_board_api():
    long = "Own BESS projects from scoping to commissioning. " * 40
    assert fetch_posting.classify(long, {}) == "ok"
    assert fetch_posting.classify("Own BESS projects.", {}) == "short"
    assert fetch_posting.classify("This position has been filled. " + long, {}) == "dead"
    assert fetch_posting.classify(long, {"valid_through": "2020-01-31T00:00:00"}) == "dead"


def test_an_escaped_json_ld_description_loses_its_tags():
    body = "&lt;p&gt;Own BESS projects.&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Commissioning&lt;/li&gt;&lt;/ul&gt;"
    page = ('<html><script type="application/ld+json">'
            '{"@type": "JobPosting", "title": "Engineer", '
            f'"description": "{body}"}}</script></html>')
    text, _ = fetch_posting.from_json_ld(page)
    assert "<" not in text and ">" not in text
    assert [l for l in text.splitlines() if l] == ["Own BESS projects.", "- Commissioning"]


def test_a_page_with_no_charset_is_read_as_utf_8(monkeypatch):
    body = ("<html><body><p>Own BESS projects \u2013 r\u00e9sum\u00e9 review, "
            "caf\u00e9 on site.</p></body></html>").encode("utf-8")

    # requests picks ISO-8859-1 for text/* with no charset
    network(monkeypatch, lambda req: (200, {"content-type": "text/html"}, body))
    text, _, _ = fetch_posting.fetch_description("https://jobs.example.com/1")
    assert "r\u00e9sum\u00e9 review" in text and "\u00c3" not in text


def redirecting(monkeypatch, hops: dict, resolves: dict, cookies: dict | None = None):
    """The wire answers from `hops` (url -> Location, or a Page), and a DNS
    answers from `resolves` (host -> address); returns the requests made.
    `cookies` maps a url to the Set-Cookie its answer carries."""
    def handler(req):
        headers = {"content-type": "text/html; charset=utf-8"}
        if cookies and req.url in cookies:
            headers["set-cookie"] = cookies[req.url]
        nxt = hops[req.url]
        if isinstance(nxt, Page):
            return 200, headers, nxt.html.encode("utf-8")
        return 302, {**headers, "location": nxt}, b""

    def getaddrinfo(host, port, **kw):
        return [(2, 1, 6, "", (resolves.get(host, host), port))]
    asked = network(monkeypatch, handler)
    monkeypatch.setattr(fetch_posting.socket, "getaddrinfo", getaddrinfo)
    return asked


@pytest.mark.parametrize("target, resolves", [
    ("http://127.0.0.1:8000/admin", {}),
    ("http://[::1]/", {}),
    ("http://169.254.169.254/latest/meta-data", {}),
    ("http://nas.example.org/", {"nas.example.org": "192.168.1.20"}),
    ("http://rebind.example.org/", {"rebind.example.org": "10.0.0.5"}),
    ("file:///etc/passwd", {}),
    ("ftp://files.example.org/x", {"files.example.org": "93.184.216.34"}),
])
def test_a_redirect_to_a_local_or_private_address_is_refused(monkeypatch, target, resolves):
    asked = redirecting(monkeypatch, {"https://jobs.example.com/1": target}, resolves)
    text, meta, status = fetch_posting.fetch_description("https://jobs.example.com/1")
    assert (text, status) == ("", "error") and [a.url for a in asked] == ["https://jobs.example.com/1"]


def test_an_ordinary_cross_host_redirect_is_followed(monkeypatch):
    page = Page("<html><body>" + "<p>Own BESS projects.</p>" * 80 + "</body></html>",
                "https://boards.example.net/p/9")
    asked = redirecting(monkeypatch, {
        "http://jobs.example.com/1": "https://jobs.example.com/1",
        "https://jobs.example.com/1": "/careers/1",
        "https://jobs.example.com/careers/1": "https://boards.example.net/p/9",
        "https://boards.example.net/p/9": page},
        {"jobs.example.com": "93.184.216.34", "boards.example.net": "2606:2800:220:1::1"})
    text, meta, status = fetch_posting.fetch_description("http://jobs.example.com/1")
    assert status == "ok" and "Own BESS projects." in text
    assert asked[-1].url == "https://boards.example.net/p/9"


def test_a_redirect_loop_ends_as_an_error(monkeypatch):
    redirecting(monkeypatch, {"https://a.example.com/": "https://a.example.com/"},
                {"a.example.com": "93.184.216.34"})
    assert fetch_posting.fetch_description("https://a.example.com/")[2] == "error"


def test_a_cookie_set_on_one_hop_is_sent_on_the_next(monkeypatch):
    page = Page("<html><body>" + "<p>Own BESS projects.</p>" * 80 + "</body></html>",
                "https://jobs.example.com/1")
    asked = redirecting(monkeypatch, {
        "https://jobs.example.com/1": "https://jobs.example.com/1?ok=1",
        "https://jobs.example.com/1?ok=1": page},
        {"jobs.example.com": "93.184.216.34"},
        cookies={"https://jobs.example.com/1": "session=abc123; Path=/"})
    text, _, status = fetch_posting.fetch_description("https://jobs.example.com/1")
    assert status == "ok" and "Own BESS projects." in text
    assert asked[0].cookie is None and "session=abc123" in asked[1].cookie


def test_a_cookie_and_credentials_do_not_travel_to_another_host(monkeypatch):
    page = Page("<html><body>" + "<p>Own BESS projects.</p>" * 80 + "</body></html>",
                "https://boards.example.net/p/9")
    asked = redirecting(monkeypatch, {
        "https://jobs.example.com/1": "https://boards.example.net/p/9",
        "https://boards.example.net/p/9": page},
        {"jobs.example.com": "93.184.216.34", "boards.example.net": "93.184.216.35"},
        cookies={"https://jobs.example.com/1": "session=abc123; Path=/"})
    assert fetch_posting.fetch_description("https://jobs.example.com/1")[2] == "ok"
    assert [a.cookie for a in asked] == [None, None]
    assert all("Authorization" not in a.headers for a in asked)


def test_out_only_writes_under_applications_or_data(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_posting, "ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    page = ("ok", {"final_url": "https://jobs.example.com/1"}, "ok")
    monkeypatch.setattr(fetch_posting, "fetch_description", lambda *a, **kw: page)

    def run(out):
        monkeypatch.setattr("sys.argv", ["fetch_posting.py", "--url",
                                         "https://jobs.example.com/1", "--out", out])
        return fetch_posting.main()

    for bad in ("content/master.md", "Applications/../content/master.md", "Applications",
                "elsewhere.txt", str(tmp_path.parent / "Applications" / "x.txt")):
        with pytest.raises(SystemExit, match="--out must be"):
            run(bad)
    assert not (tmp_path / "content").exists()
    run("Applications/Acme/Role - posting.txt")
    run(str(tmp_path / "data" / "posting.txt"))
    assert (tmp_path / "Applications" / "Acme" / "Role - posting.txt").is_file()
    assert (tmp_path / "data" / "posting.txt").is_file()
