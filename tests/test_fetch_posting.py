"""Fetching a posting: LinkedIn's page chrome must not pass for a description."""

from __future__ import annotations

import gzip
import ipaddress
import socket
import threading
import time
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests
import urllib3
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from requests.utils import get_encoding_from_headers

import fetch_posting

CHROME = "<nav>Sign in Join now</nav>" + "<p>Similar jobs: Project Engineer, Hayward</p>" * 200


def linkedin_page(description: str) -> str:
    return (f"<html><body>{CHROME}<section class=\"show-more-less-html\">"
            f"<div class=\"show-more-less-html__markup relative\">{description}</div>"
            f"</section>{CHROME}</body></html>")


PUBLIC = "93.184.216.34"


def dns(monkeypatch, resolves: dict):
    """A DNS that answers from `resolves` (host -> address, or a list of them).
    An address answers as itself; any other name gets a public address."""
    def getaddrinfo(host, port, *args, **kw):
        found = resolves.get(host)
        if found is None:
            try:
                ipaddress.ip_address(host)
                found = host
            except ValueError:
                found = PUBLIC
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 (a, port, 0, 0) if ":" in a else (a, port))
                for a in ([found] if isinstance(found, str) else found)]
    monkeypatch.setattr(fetch_posting.socket, "getaddrinfo", getaddrinfo)


def network(monkeypatch, handler):
    """Stand in for the wire under a real requests.Session, so cookies, redirects
    and headers behave as they do for real. handler(request) returns
    (status, headers, body bytes); the urls and cookies asked are recorded."""
    asked = []
    dns(monkeypatch, {})

    def send(self, request, **kw):
        asked.append(SimpleNamespace(url=request.url, cookie=request.headers.get("Cookie"),
                                     headers=dict(request.headers)))
        status, headers, body = handler(request)
        r = requests.Response()
        r.status_code, r.url, r.request = status, request.url, request
        r.headers, r._content = CaseInsensitiveDict(headers), body
        r.encoding = get_encoding_from_headers(r.headers)
        r._content_consumed = True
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
    def serve(html: str):
        network(monkeypatch, lambda req: (200, {"content-type": "text/html; charset=utf-8"},
                                          html.encode("utf-8")))
    return serve


def test_a_blurb_only_linkedin_listing_is_too_short(serve):
    serve(linkedin_page("<p>At Acme Solar, our vision is a brighter grid.</p>"))
    text, meta, status = fetch_posting.fetch_description("https://www.linkedin.com/jobs/view/1")
    assert status == "short"
    assert meta["source"] == "linkedin" and "Similar jobs" not in text
    for path in ("authwall?sessionRedirect=x", "login"):
        page = f"<body>{CHROME}</body>"
        assert fetch_posting.describe(page, f"https://www.linkedin.com/{path}")[2] == "short"
        assert fetch_posting.describe(page, f"https://notlinkedin.com/{path}")[2] == "ok"


def test_a_full_linkedin_listing_keeps_only_the_posting(serve):
    body = "<p>Own BESS projects from scoping to commissioning.</p>" * 40
    serve(linkedin_page(f"<div>{body}</div>"))
    text, _, status = fetch_posting.fetch_description("https://www.linkedin.com/jobs/view/1")
    assert status == "ok"
    assert "Own BESS projects" in text and "Similar jobs" not in text


def test_other_boards_still_fall_back_to_the_page(serve):
    serve("<html><body>" + "<p>Responsibilities and requirements.</p>" * 60 + "</body></html>")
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


@pytest.mark.parametrize("sentence,status", [
    ("This job is no longer available.", "dead"),
    ("The position you applied for is no longer available", "dead"),
    ("Sorry, this job is no longer open", "dead"),
    ("This posting is no longer active", "dead"),
    ("This job has expired", "dead"),
    ("This position is no longer available for applications.", "dead"),
    ("This position is not available for sponsorship.", "ok"),
    ("This position is no longer available for sponsorship.", "ok"),
    ("This job has closed loop control work.", "ok"),
    ("Visa sponsorship for this position not available.", "ok"),
    ("Relocation assistance for the position not available.", "ok"),
    ("Position not available for sponsorship.", "ok"),
    ("We are no longer accepting paper applications.", "ok"),
    ("We are no longer accepting paper resumes; please apply online.", "ok"),
    ("Visa sponsorship for this position is no longer available.", "ok"),
    ("Remote work for the job is no longer available.", "ok"),
    ("The posting for this job is no longer available.", "dead"),
    ("The application window for this position is no longer open.", "dead"),
    ("The vacancy for this position is no longer available", "dead"),
    ("The posting for this job is no longer open to agencies.", "ok"),
    ("Job not available", "dead"),
    ("This position no longer available for new applicants", "dead"),
])
def test_classify_knows_a_closed_listing(sentence, status):
    assert fetch_posting.classify(sentence + " Own BESS projects." * 100, {}) == status


LONG = "<p>Own BESS projects from scoping to commissioning.</p>" * 40
LINKEDIN = "https://www.linkedin.com/jobs/view/1"
BOARD = "https://jobs.example.com/9"
NOTICE = "No longer accepting applications"


def json_ld_page(around: str, description: str = LONG) -> str:
    return ('<html><head><script type="application/ld+json">{"@type": "JobPosting", '
            f'"description": "{description}"}}</script></head><body>{around}</body></html>')


@pytest.mark.parametrize("page, url", [
    (linkedin_page(LONG).replace("<section", f"<span>Acme</span><figcaption>{NOTICE}</figcaption>"
                                 "<section", 1), LINKEDIN),
    (json_ld_page(f"<h2>This job is closed. {NOTICE}</h2>{LONG}"), BOARD),
    (json_ld_page(f"<ul><li>{NOTICE}. <a href='/'>See our jobs</a></li></ul>{LONG}"), BOARD),
    (json_ld_page(f"<article><a href='/'>Acme</a><h1>Engineer</h1><p>{NOTICE}</p></article>"), BOARD),
    (json_ld_page(f"<h2>Similar jobs</h2><p>Analyst</p><h2>Apply</h2><p>{NOTICE}</p>"), BOARD),
    (json_ld_page(f"<div><header><a href='/'>Acme</a></header><div>{NOTICE}</div>"
                  f"<div><h1>Engineer</h1></div>{LONG}</div>"), BOARD),
    (json_ld_page(f"<div><a href='/'>Acme</a><h1>Engineer</h1></div><div><p>{NOTICE}</p>"
                  "<a href='/'>See our jobs</a></div>"), BOARD),
    (json_ld_page(f"<div><a href='/'>Acme</a><main><p>{NOTICE}</p></main></div>"), BOARD),
    (json_ld_page(f"<dialog open><p>{NOTICE}</p></dialog>"), BOARD),
    (f"<body><div><a href='/'>Acme</a><p>{NOTICE}</p>{LONG}</div></body>", BOARD),
    (f"<body><p>{NOTICE}</p>{LONG}</body>", BOARD),
    (f"<body>{LONG * 3}<p>{NOTICE}</p></body>", BOARD),
])
def test_a_closed_notice_outside_the_description_is_seen(page, url):
    assert fetch_posting.describe(page, url)[2] == "dead"


CARD = f"<li><a href='/2'>Analyst</a><span>{NOTICE}</span></li>"


@pytest.mark.parametrize("around", [
    f"<ul>{CARD * 3}</ul>",
    f"<ul>{CARD.replace('</li>', '') * 3}</ul>",
    f"<article><h3><a href='/2'>Analyst</a></h3><p>{NOTICE}</p></article>",
    f"<h2>Similar jobs</h2><div><h3>Analyst</h3><p>{NOTICE}</p></div>",
    f"<div style='display: none'><p>{NOTICE}</p></div>",
    f"<div class='alert d-none'>{NOTICE}</div><!-- <p>{NOTICE}</p> -->",
    f"<template><p>{NOTICE}</p></template><script>say('{NOTICE}')</script>",
    "<p>We will write to you when this job is no longer available.</p>",
    f"<p>{NOTICE} from agencies.</p>",
])
def test_other_jobs_and_unseen_text_do_not_close_an_open_job(around):
    assert fetch_posting.describe(json_ld_page(around + LONG), BOARD)[2] == "ok"
    assert fetch_posting.describe(f"<body>{LONG}{around}</body>", BOARD)[2] == "ok"
    assert fetch_posting.describe(linkedin_page(LONG).replace(
        "</section>", f"</section><p>{NOTICE}</p>"), LINKEDIN)[2] == "ok"


DIV_CARD = f"<div class='card'><a href='/2'>Nurse</a><div>{NOTICE}</div></div>"


@pytest.mark.parametrize("around", [
    f"<div class='is-hidden'>{NOTICE}</div>",
    f"<div class='Hide error'>{NOTICE}</div>",
    f"<div aria-hidden='true'><p>{NOTICE}</p></div>",
    f"<dialog><p>{NOTICE}</p></dialog>",
    f"<div style='visibility:hidden'>{NOTICE}</div>",
    f"<h2>More at Acme</h2><div><b>Nurse</b><div>{NOTICE}</div></div>",
    f"<h2>More from Acme</h2><div><h2>Nurse</h2><div>{NOTICE}</div></div>",
    DIV_CARD * 3,
    f"<div>{DIV_CARD * 3}</div>",
    f"<a href='/2'><div>Nurse</div><div>{NOTICE}</div></a>",
    f"<div><div><a href='/2'>Nurse</a></div><div><p>{NOTICE}</p></div></div>",
    f"<div><h3>Nurse</h3><p>{NOTICE}</p><a href='/2'>View</a></div>",
])
def test_a_notice_not_plainly_about_this_job_leaves_it_open(around):
    page = f"<div><a href='/'>Acme</a><h1>Engineer</h1>{LONG}{around}</div>"
    assert fetch_posting.describe(json_ld_page(page), BOARD)[2] == "ok"
    assert fetch_posting.describe(f"<body>{page}</body>", BOARD)[2] == "ok"


def test_a_card_is_told_apart_on_a_page_without_a_heading():
    assert fetch_posting.describe(json_ld_page(LONG + DIV_CARD), BOARD)[2] == "ok"


def test_a_page_nested_without_end_is_read_in_time():
    start = time.monotonic()
    fetch_posting.page_lines("<div><a>x" * 100_000, True)
    assert time.monotonic() - start < 20


@pytest.mark.parametrize("url", [BOARD, LINKEDIN])
@pytest.mark.parametrize("piece", ["<svg>", "<script ", "<script>", "<", "<body>", "<li ",
                                   '<script type="application/ld+json">', '<div class="'])
def test_a_page_of_unclosed_tags_is_read_in_time(piece, url):
    """Each of these took four times as long for twice the page."""
    start = time.monotonic()
    fetch_posting.describe(piece * (300_000 // len(piece)), url)
    assert time.monotonic() - start < 10


def test_hidden_parts_go_and_an_unclosed_one_keeps_its_text():
    assert fetch_posting.html_to_text(
        "<p>Own<SCRIPT a='x'>if (a < b) hide()</script> it</p><style>p {}</style>"
        "<svg><title>logo</title></svg><p>Lead</p><svg>Build") == "Own it\nLead\nBuild"


def test_a_line_break_inside_the_job_data_does_not_hide_its_end_date():
    page = json_ld_page("", LONG.replace("</p>", "</p>\n") + '", "validThrough": "2020-01-31')
    text, meta, status = fetch_posting.describe(page, BOARD)
    assert status == "dead" and meta["source"] == "json-ld" and "Own BESS projects" in text


def test_job_data_is_found_without_quotes_around_its_type():
    page = json_ld_page("").replace('"application/ld+json"', "application/ld+json")
    assert fetch_posting.describe(page, BOARD)[1:] == (
        fetch_posting.describe(json_ld_page(""), BOARD)[1:])


@pytest.mark.parametrize("levels", [2_000, 200_000])
def test_job_data_nested_without_end_does_not_stop_the_fetching(levels):
    deep = ('<script type="application/ld+json">' + "[" * levels + "]" * levels + "</script>")
    text, meta, status = fetch_posting.describe(deep + json_ld_page(""), BOARD)
    assert status == "ok" and meta["source"] == "json-ld"


@pytest.mark.parametrize("sentence, status", [
    ("We are no longer accepting applications for our 2025 summer program.", "ok"),
    ("We are no longer accepting applications from recruiting agencies.", "ok"),
    ("We are no longer accepting applications for this position.", "dead"),
    ("We are no longer accepting applications for Project Engineer.", "dead"),
    ("We are no longer accepting candidates.", "dead"),
])
def test_a_sentence_about_something_else_does_not_close_the_job(sentence, status):
    page = json_ld_page("", f"<p>{sentence}</p>{LONG}")
    assert fetch_posting.describe(page, BOARD)[2] == status


def test_a_posting_too_short_to_use_is_not_saved(tmp_path, monkeypatch, capsys):
    """--fetch takes a saved file for the posting and looks no further."""
    monkeypatch.setattr(fetch_posting, "ROOT", str(tmp_path))
    monkeypatch.setattr(fetch_posting, "fetch_description",
                        lambda *a, **kw: ("Sign in to see the job", {}, "short"))
    out = tmp_path / "data" / "posting.txt"
    monkeypatch.setattr("sys.argv", ["fetch_posting.py", "--url", BOARD, "--out", str(out)])
    assert fetch_posting.main() == 2 and not out.exists()
    said = capsys.readouterr()
    assert "TOO SHORT" in said.err and "saved     :" not in said.out


def test_an_escaped_less_than_in_real_html_is_text():
    page = ('<script type="application/ld+json">{"@type": "JobPosting", "description": '
            '"<p>Respond in &lt; 5 minutes.</p><p>BS degree</p>"}</script>')
    assert fetch_posting.from_json_ld(page)[0] == "Respond in < 5 minutes.\nBS degree"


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


@pytest.mark.parametrize("kind, body", [
    ("application/pdf", b"%PDF-1.4\n" + b"1 0 obj stream " * 200),
    ("text/html", b"\n%PDF-1.4\n" + b"1 0 obj stream " * 200),
    ("application/octet-stream", b"PK\x03\x04" + b"word/document " * 200),
])
def test_a_file_that_is_not_a_web_page_is_an_error(monkeypatch, kind, body):
    network(monkeypatch, lambda req: (200, {"content-type": kind}, body))
    text, meta, status = fetch_posting.fetch_description(BOARD)
    assert (text, status) == ("", "error") and meta["why"] == "not a web page"


@pytest.mark.parametrize("headers", [{}, {"content-type": "Application/XHTML+XML; charset=utf-8"},
                                     {"content-type": "text/plain"}])
def test_a_page_of_another_text_type_or_none_is_still_read(monkeypatch, headers):
    network(monkeypatch, lambda req: (200, headers, LONG.encode()))
    assert fetch_posting.fetch_description(BOARD)[2] == "ok"


def redirecting(monkeypatch, hops: dict, resolves: dict, cookies: dict | None = None):
    """The wire answers from `hops` (url -> Location, or the page's bytes), and a DNS
    answers from `resolves` (host -> address); returns the requests made.
    `cookies` maps a url to the Set-Cookie its answer carries."""
    def handler(req):
        headers = {"content-type": "text/html; charset=utf-8"}
        if cookies and req.url in cookies:
            headers["set-cookie"] = cookies[req.url]
        nxt = hops[req.url]
        if isinstance(nxt, bytes):
            return 200, headers, nxt
        return 302, {**headers, "location": nxt}, b""
    asked = network(monkeypatch, handler)
    dns(monkeypatch, resolves)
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
    asked = redirecting(monkeypatch, {
        "http://jobs.example.com/1": "https://jobs.example.com/1",
        "https://jobs.example.com/1": "/careers/1",
        "https://jobs.example.com/careers/1": "https://boards.example.net/p/9",
        "https://boards.example.net/p/9": JOB.encode()},
        {"jobs.example.com": "93.184.216.34", "boards.example.net": "2606:2800:220:1::1"})
    text, meta, status = fetch_posting.fetch_description("http://jobs.example.com/1")
    assert status == "ok" and "Own BESS projects." in text
    assert asked[-1].url == "https://boards.example.net/p/9"


def test_a_redirect_loop_ends_as_an_error(monkeypatch):
    redirecting(monkeypatch, {"https://a.example.com/": "https://a.example.com/"},
                {"a.example.com": "93.184.216.34"})
    assert fetch_posting.fetch_description("https://a.example.com/")[2] == "error"


def test_a_cookie_set_on_one_hop_is_sent_on_the_next(monkeypatch):
    asked = redirecting(monkeypatch, {
        "https://jobs.example.com/1": "https://jobs.example.com/1?ok=1",
        "https://jobs.example.com/1?ok=1": JOB.encode()},
        {"jobs.example.com": "93.184.216.34"},
        cookies={"https://jobs.example.com/1": "session=abc123; Path=/"})
    text, _, status = fetch_posting.fetch_description("https://jobs.example.com/1")
    assert status == "ok" and "Own BESS projects." in text
    assert asked[0].cookie is None and "session=abc123" in asked[1].cookie


def test_a_cookie_and_credentials_do_not_travel_to_another_host(monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("default login me password made-up\n", encoding="utf-8")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))     # what requests reads for ~/.netrc
    asked = redirecting(monkeypatch, {
        "https://jobs.example.com/1": "https://boards.example.net/p/9",
        "https://boards.example.net/p/9": JOB.encode()},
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
                "elsewhere.txt", "data/ui-remote.json", "data/x/../UI-runs.json", str(tmp_path.parent / "Applications" / "x.txt")):
        with pytest.raises(SystemExit, match="--out must be"):
            run(bad)
    assert not (tmp_path / "content").exists()
    run("Applications/Acme/Role - posting.txt")
    run(str(tmp_path / "data" / "posting.txt"))
    run("data/x/ui-notes.txt")
    assert (tmp_path / "Applications" / "Acme" / "Role - posting.txt").is_file()
    assert (tmp_path / "data" / "posting.txt").is_file()


def run_named(monkeypatch, root, *args):
    monkeypatch.setattr(fetch_posting, "ROOT", str(root))
    monkeypatch.setattr(fetch_posting, "fetch_description",
                        lambda *a, **kw: ("Own BESS projects.", {}, "ok"))
    monkeypatch.setattr("sys.argv", ["fetch_posting.py", "--url", BOARD, *args])
    return fetch_posting.main()


@pytest.mark.parametrize("company, title, saved", [
    ("Acme Health, Inc.", "RN / Educator", "Acme Health, Inc/RN - Educator - posting.txt"),
    ("../../content", "master.md", "-..-content/master.md - posting.txt"),
])
def test_a_named_posting_is_saved_where_the_builders_look(
        tmp_path, monkeypatch, capsys, company, title, saved):
    assert run_named(monkeypatch, tmp_path, "--company", company, "--title", title) == 0
    path = tmp_path / "Applications" / saved
    assert [f for f in tmp_path.rglob("*") if f.is_file()] == [path]
    assert str(path) in capsys.readouterr().out


@pytest.mark.parametrize("args", [
    ("--company", "Acme"), ("--title", "RN"), ("--company", "Acme", "--title", ""),
    ("--company", "..", "--title", "RN"),
    ("--company", "Acme", "--title", "RN", "--out", "data/x.txt"),
    ("--company", "Acme", "--out", "data/x.txt"),
])
def test_half_a_name_or_a_name_and_a_file_is_an_error(tmp_path, monkeypatch, args):
    with pytest.raises(SystemExit, match="--company and --title"):
        run_named(monkeypatch, tmp_path, *args)
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------- the first address

@pytest.mark.parametrize("address", [
    "127.0.0.1", "0.0.0.0", "10.0.0.5", "172.16.3.4", "192.168.1.20",
    "169.254.169.254", "100.64.0.1", "100.127.255.254", "224.0.0.1", "255.255.255.255",
    "::1", "::", "fe80::1", "fd00::1", "fec0::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:192.168.1.20", "::ffff:100.64.0.1",
    "64:ff9b::7f00:1", "64:ff9b::a00:5", "2002:7f00:1::", "2002:c0a8:114::",
])
def test_the_first_address_must_be_public(monkeypatch, address):
    asked = network(monkeypatch, lambda req: (200, {"content-type": "text/html"}, b"secret"))
    dns(monkeypatch, {"sneaky.example.org": address})
    text, meta, status = fetch_posting.fetch_description("http://sneaky.example.org/")
    assert (text, status) == ("", "error") and asked == []
    assert meta["refused"]


@pytest.mark.parametrize("address", [PUBLIC, "2606:2800:220:1::1", "::ffff:93.184.216.34",
                                     "64:ff9b::5db8:d822"])
def test_a_public_address_is_public(monkeypatch, address):
    dns(monkeypatch, {"jobs.example.com": address})
    assert fetch_posting.public_web_address("https://jobs.example.com/1")


@pytest.mark.parametrize("url", ["http://127.0.0.1:8765/api/profile", "http://[::1]/",
                                 "http://[::ffff:10.0.0.1]/", "file:///etc/passwd",
                                 "ftp://jobs.example.com/x", "http://jobs.example.com:99999/"])
def test_a_first_url_that_is_local_or_not_the_web_is_refused(monkeypatch, url):
    asked = network(monkeypatch, lambda req: (200, {}, b"secret"))
    assert fetch_posting.fetch_description(url)[2] == "error" and asked == []


def test_one_private_address_among_several_refuses_the_name(monkeypatch):
    asked = network(monkeypatch, lambda req: (200, {}, b"secret"))
    dns(monkeypatch, {"two.example.org": [PUBLIC, "192.168.1.20"]})
    assert fetch_posting.fetch_description("http://two.example.org/")[2] == "error"
    assert asked == []


# ------------------------------------------- between the check and the connection

@pytest.fixture
def local_web(monkeypatch):
    """One server on this machine that stands in for both ends. A connection
    to PUBLIC is carried to it, as if it were a site on the internet; only
    this test process can do that, since it patches the socket itself. `paths`
    holds what was asked for, `dialled` every address a connection was made to."""
    paths, dialled, pages, slow = [], [], {}, set()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            page = pages.get(self.path, (200, "", "<p>the router's page</p>"))
            status, location, body = page[:3]
            body = body if isinstance(body, bytes) else body.encode()
            headers = {"Content-Type": "text/html; charset=utf-8",
                       "Content-Length": str(len(body)), **(page[3] if len(page) > 3 else {})}
            if location:
                headers["Location"] = location
            try:
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                if self.path in slow:
                    for _ in range(400):        # 20 seconds
                        self.wfile.write(b"a")
                        time.sleep(0.05)
                else:
                    self.wfile.write(body)
            except OSError:             # the fetch hung up first
                pass

        def do_CONNECT(self):               # a proxy's side of an https fetch
            paths.append(f"CONNECT {self.path}")
            self.send_error(502)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    real_connect = socket.socket.connect

    def connect(sock, address):
        if address[1] != server.server_port:
            raise OSError("a test connects nowhere else")
        dialled.append(address[0])
        real_connect(sock, ("127.0.0.1", address[1]))

    monkeypatch.setattr(socket.socket, "connect", connect)
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    yield SimpleNamespace(port=server.server_port, paths=paths, dialled=dialled, pages=pages,
                          slow=slow)
    server.shutdown()
    server.server_close()


def rebinding(monkeypatch, host: str, then: str):
    """`host` resolves to PUBLIC the first time it is asked, and to `then` after."""
    answers = iter([PUBLIC])

    def getaddrinfo(name, port, *args, **kw):
        address = next(answers, then) if name == host else (PUBLIC if name[0].isalpha() else name)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def test_a_fetch_over_a_real_connection_reads_the_page(monkeypatch, local_web):
    dns(monkeypatch, {})
    local_web.pages["/job"] = (200, "", "<p>Own BESS projects.</p>" * 80)
    url = f"http://jobs.example.com:{local_web.port}/job"
    text, _, status = fetch_posting.fetch_description(url)
    assert status == "ok" and "Own BESS projects." in text
    assert local_web.dialled == [PUBLIC]        # the checked address, not the name


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("then", ["127.0.0.1", "192.168.1.20"])
def test_a_name_that_changes_its_answer_after_the_check_reaches_nothing(
        monkeypatch, local_web, then, scheme):
    rebinding(monkeypatch, "rebind.example.org", then)
    text, _, status = fetch_posting.fetch_description(
        f"{scheme}://rebind.example.org:{local_web.port}/secret")
    assert (text, status) == ("", "error")
    assert local_web.paths == [] and local_web.dialled == []


def test_a_redirect_to_a_name_that_changes_its_answer_reaches_nothing(monkeypatch, local_web):
    rebinding(monkeypatch, "rebind.example.org", "127.0.0.1")
    local_web.pages["/job"] = (302, f"http://rebind.example.org:{local_web.port}/secret", "")
    text, _, status = fetch_posting.fetch_description(
        f"http://jobs.example.com:{local_web.port}/job")
    assert (text, status) == ("", "error")
    assert local_web.paths == ["/job"] and local_web.dialled == [PUBLIC]


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "x.co/html"])
def test_the_command_says_why_it_refused(monkeypatch, capsys, url):
    network(monkeypatch, lambda req: (200, {}, b"secret"))
    monkeypatch.setattr("sys.argv", ["fetch_posting.py", "--url", url])
    assert fetch_posting.main() == 4
    assert "not a public web address" in capsys.readouterr().err


# ------------------------------------------------------------ size and time

JOB = "<p>Own BESS projects.</p>" * 80


@pytest.fixture
def decoded(monkeypatch):
    """Counts the bytes urllib3 hands on, after any gzip is undone."""
    total = [0]
    for name in ("read", "read1"):
        real = getattr(urllib3.response.HTTPResponse, name, None)
        if real is None:
            continue

        def counting(self, *args, real=real, **kw):
            data = real(self, *args, **kw)
            total[0] += len(data or b"")
            return data
        monkeypatch.setattr(urllib3.response.HTTPResponse, name, counting)
    return total


def fetch_local(monkeypatch, local_web, path="/job"):
    dns(monkeypatch, {})
    return fetch_posting.fetch_description(f"http://jobs.example.com:{local_web.port}{path}")


BOMB = gzip.compress(b"a" * 60_000_000)
ZIPPED = {"Content-Encoding": "gzip"}


def test_a_small_body_that_unpacks_to_too_much_is_stopped(monkeypatch, local_web, decoded):
    assert len(BOMB) < 100_000
    local_web.pages["/job"] = (200, "", BOMB, ZIPPED)
    text, meta, status = fetch_local(monkeypatch, local_web)
    assert (text, status) == ("", "error") and "5 MB" in meta["why"]
    assert decoded[0] < 6 * 1024 * 1024


@pytest.mark.parametrize("gone", [404, 410])
def test_a_missing_page_is_dead_however_large(monkeypatch, local_web, decoded, gone):
    local_web.pages["/job"] = (gone, "", BOMB, ZIPPED)
    assert fetch_local(monkeypatch, local_web)[2] == "dead"
    assert decoded[0] == 0


@pytest.mark.parametrize("location", ["http://[", "http://jobs.example.com:x/"])
def test_a_redirect_to_nonsense_is_an_error_not_a_crash(monkeypatch, local_web, location):
    local_web.pages["/job"] = (302, location, "")
    assert fetch_local(monkeypatch, local_web)[2] == "error"


def test_a_redirect_to_an_accented_address_is_followed(monkeypatch, local_web):
    # On the wire a header is bytes; http.server sends this one as UTF-8.
    local_web.pages["/job"] = (302, "/jobs/caf\u00e9".encode().decode("latin-1"), "")
    local_web.pages["/jobs/caf%C3%A9"] = (200, "", JOB)
    assert fetch_local(monkeypatch, local_web)[2] == "ok"
    assert local_web.paths == ["/job", "/jobs/caf%C3%A9"]


@pytest.mark.parametrize("url", ["http://[", "http://jobs.example.com:x/"])
def test_a_first_url_that_is_nonsense_is_an_error_not_a_crash(monkeypatch, url):
    dns(monkeypatch, {})
    assert fetch_posting.fetch_description(url)[2] == "error"


def test_a_plain_page_over_the_cap_is_stopped(monkeypatch, local_web):
    local_web.pages["/job"] = (200, "", b"a" * (5 * 1024 * 1024 + 1))
    _, meta, status = fetch_local(monkeypatch, local_web)
    assert status == "error" and "5 MB" in meta["why"]


def test_a_large_page_under_the_cap_is_read_whole(monkeypatch, local_web):
    local_web.pages["/job"] = (200, "", gzip.compress(JOB.encode() * 2000), ZIPPED)
    text, _, status = fetch_local(monkeypatch, local_web)
    assert status == "ok" and text.count("Own BESS projects.") == 160_000


@pytest.mark.parametrize("claimed", ["100", "90000000"])
@pytest.mark.parametrize("body, headers", [(BOMB, ZIPPED), (JOB.encode(), {})])
def test_a_wrong_content_length_does_not_crash_or_pass_the_cap(
        monkeypatch, local_web, decoded, body, headers, claimed):
    local_web.pages["/job"] = (200, "", body, {**headers, "Content-Length": claimed})
    _, _, status = fetch_local(monkeypatch, local_web)
    assert status in ("error", "short", "ok") and decoded[0] < 6 * 1024 * 1024


def test_the_body_of_a_redirect_is_not_read(monkeypatch, local_web, decoded):
    local_web.pages["/job"] = (302, "/next", BOMB, ZIPPED)
    local_web.pages["/next"] = (200, "", JOB)
    text, _, status = fetch_local(monkeypatch, local_web)
    assert status == "ok" and "Own BESS projects." in text
    assert decoded[0] < 100_000


def test_a_page_that_trickles_in_is_given_up_on(monkeypatch, local_web):
    monkeypatch.setattr(fetch_posting, "MAX_SECONDS", 0.5, raising=False)
    local_web.pages["/job"] = (200, "", JOB)
    local_web.slow.add("/job")
    started = time.monotonic()
    _, meta, status = fetch_local(monkeypatch, local_web)
    assert status == "error" and "too long" in meta.get("why", "")
    assert time.monotonic() - started < 10


# ------------------------------------------------------- through a user's proxy

@pytest.fixture
def proxy(monkeypatch, local_web):
    """The local server as the user's proxy, set the way a company network does."""
    monkeypatch.delenv("NO_PROXY")
    monkeypatch.delenv("no_proxy", raising=False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{local_web.port}")
    return local_web


def test_a_public_page_is_fetched_through_the_proxy(monkeypatch, proxy):
    dns(monkeypatch, {})
    proxy.pages["http://jobs.example.com/job"] = (200, "", JOB)
    assert fetch_posting.fetch_description("http://jobs.example.com/job")[2] == "ok"
    assert proxy.paths == ["http://jobs.example.com/job"]


@pytest.mark.parametrize("url", ["http://127.0.0.1:8765/api/profile",
                                 "https://192.168.1.20/", "http://nas.example.org/",
                                 "https://nas.example.org/",
                                 "http://192.168.1.20\\@jobs.example.com/"])
def test_a_private_address_is_refused_before_any_request_with_a_proxy(monkeypatch, proxy, url):
    dns(monkeypatch, {"nas.example.org": "192.168.1.20"})
    _, meta, status = fetch_posting.fetch_description(url)
    assert status == "error" and meta["refused"]
    assert proxy.paths == [] and proxy.dialled == []


@pytest.mark.parametrize("target", ["http://192.168.1.20/admin", "https://nas.example.org/",
                                    "http://192.168.1.20\\@jobs.example.com/"])
def test_a_redirect_to_a_private_address_is_refused_with_a_proxy(monkeypatch, proxy, target):
    dns(monkeypatch, {"nas.example.org": "10.0.0.5"})
    proxy.pages["http://jobs.example.com/job"] = (302, target, "")
    assert fetch_posting.fetch_description("http://jobs.example.com/job")[2] == "error"
    assert proxy.paths == ["http://jobs.example.com/job"]
