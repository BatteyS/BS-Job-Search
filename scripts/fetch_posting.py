"""Fetch the full text of a job posting and save it next to the application.

The digest is not enough to tailor against. Six of the seven roles marked apply
on 2026-08-12 carried 539-character Adzuna snippets -- about eighty words. This
follows the posting URL (Adzuna links redirect to the employer), pulls the real
description, and writes it to a file.

    python scripts/fetch_posting.py --url <url> --company "X" --title "Y"

saves it as Applications/X/Y - posting.txt, the names cleaned the way the builders
clean them, so that they find it there. --out names a file instead.

Exit codes matter, because the caller has to know the difference between a
posting it can tailor against and one it cannot:

    0  got a usable description
    2  fetched, but too short to tailor from -- probably JS-rendered. Nothing is
       saved. Escalate to a browser fetch or ask for a paste.
    3  the posting looks closed or gone. Four of sixteen skips last digest were
       listings already dead, so this is worth catching before doing any work.
    4  network or HTTP failure, or not a web page (a PDF, say)

Extraction tries JSON-LD first. Most boards embed a schema.org JobPosting whose
`description` is the whole posting as clean HTML; scraping the rendered page is
the fallback, not the plan.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

try:
    import requests
except ImportError:
    # Python in a browser (Pyodide) has no requests. There the page fetches a
    # posting itself and calls describe() or classify() below, which need no
    # network.
    requests = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# --out may only write here: the command is pre-approved in .claude/settings.json,
# so a posting that talks the model into `--out content/master.md` would
# overwrite a file that has its own approval card.
OUT_FOLDERS = ("Applications", "data")


def out_allowed(path: str, folders: tuple[str, ...] = OUT_FOLDERS,
                folder_itself: bool = False) -> bool:
    """True if `path`, once ".." and links are resolved, is inside `folders`,
    or is one of them when `folder_itself`. Never the page's own records in data/,
    such as ui-remote.json, which says who may open it from a phone."""
    target = os.path.normcase(os.path.realpath(path))
    folder, name = os.path.split(target)
    if (name.lower().startswith("ui-")
            and folder == os.path.normcase(os.path.realpath(os.path.join(ROOT, "data")))):
        return False
    for folder in folders:
        base = os.path.normcase(os.path.realpath(os.path.join(ROOT, folder)))
        if target.startswith(base + os.sep) or (folder_itself and target == base):
            return True
    return False


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")

# What follows "no longer accepting applications" in a live posting that is talking
# about something else: "from agencies", "by email", "for our 2025 program".
SOMETHING_ELSE = (r"(from|by|via|through|for(?! this\b)[^.\n]{0,60}\b"
                  r"(20\d\d|programs?|cohort|internships?|apprenticeships?|sponsorship))\b")

# Phrases that mean the listing is gone. Kept narrow on purpose -- a posting
# that merely mentions "closed loop" must not trip this.
DEAD_PATTERNS = [
    r"no longer accepting applications(?! " + SOMETHING_ELSE + ")",
    r"this (job|position|posting) (is|has been|has) (closed(?![ -]loop)|filled|expired)",
    # Nor "visa sponsorship for this position not available".
    r"(?<!for this )(?<!for the )(job|position|posting) (no longer|not) available(?! (for|to) (?!(new )?appl))",
    # "is not available" is left out: "... is not available for sponsorship" is live.
    r"(?<!for this )(?<!for the )(job|position|posting)( you applied for)? (is|has been) no longer (available|active|open)(?! (for|to) (?!(new )?appl))",
    # What those two leave out, "for this job", is the job itself behind these words.
    r"\b(posting|listing|advert|advertisement|ad|page|link|description|application|application window|vacancy|opening|requisition|recruitment)"
    r" for (this|the) (job|position|role) (is |has been )?no longer (available|active|open)(?! (for|to) (?!(new )?appl))",
    r"we are no longer accepting(?! (paper|mailed|faxed|emailed|walk-ins?|unsolicited)\b)(?! (\w+ ){1,3}" + SOMETHING_ELSE + ")",
    r"this job posting has expired",
    r"the page you.{0,20}looking for.{0,20}(cannot be found|does not exist)",
]


def normalize_url(url: str) -> str:
    """Adzuna publishes two forms of the same ad and only one of them serves.

    Digest entries carry whichever the API returned. `land/ad/<id>` is a
    click-tracking redirect that answers HTTP 400 to a plain GET; `details/<id>`
    is the same ad and returns a page with a JSON-LD JobPosting in it.
    """
    return re.sub(r"(adzuna\.com)/land/ad/(\d+)", r"\1/details/\2", url)


# The posting's server chooses the page, so nothing here may take time that grows
# with the square of its length. A pattern like <li[^>]*> does where no ">" follows:
# it reads to the end of the page from every "<li". So such patterns are only run on
# the part up to the last ">".

def closed_elements(html: str, names: str, tag_has: str = ""):
    """Yield (start, end, inner) of each element called one of `names` (a|b) whose
    start tag matches `tag_has`, up to its first end tag. One never closed is left out."""
    opening, last = re.compile(rf"(?i)<({names})[^>]*>"), html.rfind(">") + 1
    pos, unclosed = 0, set()
    while m := opening.search(html, pos, last):
        pos, name = m.end(), m.group(1).lower()
        if name in unclosed or not re.search(tag_has, m.group(), re.I):
            continue
        close = re.compile(rf"(?i)</{name}>").search(html, pos)
        if close is None:
            unclosed.add(name)          # nor is any later one
            continue
        yield m.start(), close.end(), html[pos:close.start()]
        pos = close.end()


def replace_tags(pattern: str, new: str, s: str) -> str:
    last = s.rfind(">") + 1
    return re.sub(pattern, new, s[:last]) + s[last:]


def html_to_text(fragment: str) -> str:
    """Crude but dependency-free HTML to text. bs4 is not installed here."""
    seen, at = [], 0
    for start, end, _ in closed_elements(fragment, "script|style|noscript|svg|head"):
        seen.append(fragment[at:start])
        at = end
    s = " ".join([*seen, fragment[at:]])
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = replace_tags(r"(?i)<li[^>]*>", "\n- ", s)
    s = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|section|article|ul|ol)>", "\n", s)
    s = replace_tags(r"<[^>]+>", " ", s)
    s = unescape(s)
    s = s.replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n\s*\n+", "\n\n", s)
    return "\n".join(line.strip() for line in s.splitlines()).strip()


def walk_json(node):
    """Yield every dict in a JSON-LD blob, which may be a @graph or a list.
    With a list of what is left, not by calling itself: a page may nest without end."""
    left = [node]
    while left:
        node = left.pop()
        if isinstance(node, dict):
            yield node
            left.extend(reversed(node.values()))
        elif isinstance(node, list):
            left.extend(reversed(node))


def from_json_ld(html: str) -> tuple[str, dict]:
    """Pull the schema.org JobPosting description, plus whatever metadata it carries."""
    best, meta = "", {}
    for _, _, block in closed_elements(html, "script",
                                       r"""[^>]type=["']?application/ld\+json["']?"""):
        try:
            # strict=False: some boards leave real line breaks inside a string.
            data = json.loads(block.strip(), strict=False)
        except (ValueError, RecursionError):    # broken, or nested too deep to read
            continue
        for node in walk_json(data):
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if "JobPosting" not in types:
                continue
            # Many boards HTML-escape the field (`&lt;p&gt;`); unescape those first
            # so the tags are real tags by the time they are turned into text. In
            # one with real tags, an escaped "<" is text.
            desc = str(node.get("description", ""))
            desc = html_to_text(desc if re.search(r"<[a-zA-Z/]", desc) else unescape(desc))
            if len(desc) > len(best):
                best = desc
                org = node.get("hiringOrganization") or {}
                meta = {
                    "title": node.get("title", ""),
                    "company": org.get("name", "") if isinstance(org, dict) else "",
                    "date_posted": node.get("datePosted", ""),
                    "valid_through": node.get("validThrough", ""),
                    "employment_type": node.get("employmentType", ""),
                }
    return best, meta


def from_page(html: str) -> str:
    """Fallback: the whole rendered page as text, minus the obvious chrome."""
    body = re.compile(r"(?i)<body[^>]*>").search(html, 0, html.rfind(">") + 1)
    ends = [m.start() for m in re.finditer(r"(?i)</body>", html)]
    if body and ends and ends[-1] >= body.end():
        html = html[body.end():ends[-1]]
    return html_to_text(html)


# The heading over a list of other jobs.
OTHER_JOBS = re.compile(r"\b(similar|related|other|more|recommended|featured|latest) "
                        r"(\w+ )?(jobs|positions|roles|openings|opportunities|postings)\b"
                        r"|^more (at|from|with)\b|\bpeople also viewed\b|\bjobs you (may|might)\b", re.I)
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
             "source", "track", "wbr"}
INLINE_TAGS = {"a", "abbr", "b", "em", "font", "i", "small", "span", "strong", "u"}
UNSEEN_TAGS = {"head", "noscript", "script", "style", "svg", "template"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
# Classes that hide what they are on, whatever the stylesheet is called.
HIDING = {"hidden", "d-none", "hide", "is-hidden", "u-hidden", "ng-hide", "invisible",
          "visually-hidden", "sr-only"}
# How far up from a line to look for the card it is in: a page may nest without end.
MAX_UP = 40


class PageLines(HTMLParser):
    """The lines a page shows about its own job: hidden text is left out, and so
    are other jobs, each of which may carry a closed notice of its own. Those are
    what stands under a heading like "Similar jobs", and what a card says after its
    link, or between its heading and its link. A card is a list item or an <article>
    and, if `any_block`, any other element: one that does not hold the page's <h1>."""

    def __init__(self, any_block: bool):
        super().__init__()
        self.any_block = any_block
        # Text, and the cards it may belong to: one with a link before the text,
        # and one with a heading before it. Which of them hold the <h1>, or a link
        # further on, is known at the end.
        self.out: list[tuple[str, dict | None, dict | None]] = []
        self.open = [self.element("", False, False)]
        self.heading: list[str] | None = None
        self.named = False          # the page has an <h1>
        self.others = 0             # the level of the "Similar jobs" heading we are under
        self.others_depth = 0       # and how deep on the page it stands

    @staticmethod
    def element(tag: str, hidden: bool, item: bool) -> dict:
        return {"tag": tag, "hidden": hidden, "item": item, "linked": tag == "a",
                "headed": False, "own": tag in ("", "body", "main", "h1")}

    def leave(self, i: int) -> None:
        """Close the open elements from `i` on. What holds a link or the <h1>, so
        does the element around it."""
        while len(self.open) > i:
            gone = self.open.pop()
            self.open[-1]["linked"] |= gone["linked"]
            self.open[-1]["own"] |= gone["own"]

    def cards(self) -> tuple[dict | None, dict | None]:
        headed = None
        for e in self.open[:-MAX_UP - 1:-1]:
            if e["own"]:
                break
            if self.any_block or e["tag"] in ("li", "article", "a"):
                if e["linked"]:
                    return e, headed
                if e["headed"] and headed is None:
                    headed = e
        return None, headed

    def lines(self) -> list[str]:
        self.leave(1)
        text = "".join(
            data for data, linked, headed in self.out
            if not (linked and not linked["own"])
            and not (self.named and headed and headed["linked"] and not headed["own"]))
        lines = (" ".join(line.split()) for line in text.split("\n"))
        return [line for line in lines if line]

    def handle_starttag(self, tag, attrs):
        if tag not in INLINE_TAGS:
            self.out.append(("\n", None, None))
        if tag in VOID_TAGS:
            return
        if tag == "body":
            self.leave(1)           # </head> may be left out
        if tag == "li" and self.open[-1]["tag"] == "li":
            self.leave(len(self.open) - 1)      # and so may </li>
        above = self.open[-1]
        attrs = {k: v or "" for k, v in attrs}
        hidden = (above["hidden"] or tag in UNSEEN_TAGS or "hidden" in attrs
                  or attrs.get("aria-hidden", "").strip().lower() == "true"
                  or (tag == "dialog" and "open" not in attrs)
                  or bool(re.search(r"display\s*:\s*none|visibility\s*:\s*hidden",
                                    attrs.get("style", ""), re.I))
                  or bool(HIDING & set(attrs.get("class", "").lower().split())))
        self.open.append(self.element(tag, hidden, above["item"] or tag in ("li", "article")))
        self.named |= tag == "h1"
        if tag in HEADINGS:
            self.heading = []

    def handle_endtag(self, tag):
        if tag not in INLINE_TAGS:
            self.out.append(("\n", None, None))
        # Only so far back: a page of stray end tags must not take minutes.
        for i in range(len(self.open) - 1, max(0, len(self.open) - 200), -1):
            if self.open[i]["tag"] == tag:
                item = self.open[i]["item"]
                self.leave(i)
                break
        else:
            return
        if tag in HEADINGS and self.heading is not None:
            level, text = int(tag[1]), " ".join("".join(self.heading).split())
            self.heading = None
            self.open[-1]["headed"] = True
            if OTHER_JOBS.search(text):
                self.others, self.others_depth = level, len(self.open)
            elif (level <= self.others and not item
                  and (level == 1 or len(self.open) <= self.others_depth)):
                self.others = 0     # not the heading of a card in that list

    def handle_data(self, data):
        here = self.open[-1]
        if here["hidden"]:
            return
        if self.heading is not None:
            self.heading.append(data)
        if not self.others:
            self.out.append((data, *self.cards()))


def page_lines(html: str, described: bool) -> list[str]:
    """The lines of PageLines. With no description found (`described`) and no <h1>,
    nothing tells a card from the block around the whole page, so only list items
    and articles count as cards."""
    parser = PageLines(any_block=described or bool(re.search(r"(?i)<h1\b", html)))
    parser.feed(html)
    parser.close()
    return parser.lines()


def says_closed(text: str) -> bool:
    """True if one of DEAD_PATTERNS is in `text`, other than as something still to
    come: "we will write to you when this job is no longer available"."""
    text = text.lower()
    to_come = re.compile(r"\b(if|when|once|until)( \w+){0,2} $")
    return any(not to_come.search(text[max(0, m.start() - 40):m.start()])
               for p in DEAD_PATTERNS for m in re.finditer(p, text))


# A notice is a line of its own, not a paragraph that happens to hold the words.
MAX_NOTICE = 160


def closed_notice(lines: list[str], description: str) -> bool:
    """True if a page says its job is closed in a line outside `description`,
    which classify() judges by itself."""
    described = {" ".join(line.split()).lstrip("- ") for line in description.splitlines()}
    for line in lines:
        if len(line) <= MAX_NOTICE and line.lstrip("- ") not in described and says_closed(line):
            return True
    return False


def linkedin_markup(html: str) -> re.Match | None:
    """The start tag of LinkedIn's div around the description."""
    for tag in re.compile(r"(?i)<div[^>]*>").finditer(html, 0, html.rfind(">") + 1):
        if re.search(r'(?i)class="[^"]*show-more-less-html__markup', tag.group()):
            return tag
    return None


def from_linkedin(html: str) -> str:
    """The posting on a LinkedIn guest job page, or "" if the page has none.

    LinkedIn wraps the posting in a show-more-less-html div and surrounds it
    with sign-in prompts and similar-jobs lists, with no JSON-LD. Read as a
    whole page, that chrome counted as description: on 2026-11-02 a listing
    whose description was only the company's blurb came back as 12,661 usable
    characters.
    """
    m = linkedin_markup(html)
    if not m:
        return ""
    depth = 1
    for tag in re.finditer(r"(?is)<(/?)div\b", html[m.end():]):
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return html_to_text(html[m.end():m.end() + tag.start()])
    return html_to_text(html[m.end():])


MAX_REDIRECTS = 10
# The posting's server chooses how much it sends and how slowly. Both caps are
# far beyond any real posting page: bytes after gzip is undone, and seconds for
# the whole fetch, redirects included.
MAX_BYTES = 5 * 1024 * 1024
MAX_SECONDS = 60


class Refused(Exception):
    """A fetch given up on, with why in the words the user is shown."""


# IPv6 addresses that stand for an IPv4 one through a translator (RFC 6052).
NAT64 = ipaddress.ip_network("64:ff9b::/96")


def public_ip(text: str) -> bool:
    """True for an address out on the internet: not loopback, private,
    link-local, carrier-grade NAT (100.64/10), multicast, reserved or
    unspecified. An IPv6 address that carries an IPv4 one is judged by that."""
    ip = ipaddress.ip_address(text.split("%")[0])
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is None and ip in NAT64:
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        ip = inner or ip
    return ip.is_global and not (ip.is_multicast or ip.is_reserved
                                 or getattr(ip, "is_site_local", False))


def public_addresses(host: str, port: int) -> list:
    """What `host` resolves to, as getaddrinfo() gives it, or [] if it does not
    resolve or any one of its addresses is not public."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if all(public_ip(info[4][0]) for info in found):
            return found
    except (ValueError, OSError):
        pass
    return []


def public_web_address(url: str) -> bool:
    """True if `url` is http(s) and its host resolves only to public addresses.
    Anything else (the local page, a router, a cloud metadata service) would be
    saved as posting text."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:                  # a bad port or a bad address
        return False
    return bool(public_addresses(parts.hostname, port))


def connect_public(host: str, port: int, timeout=None, source_address=None,
                   options=()) -> socket.socket:
    """A socket connected to `host`, only if every address it resolves to now is
    public. It connects to an address it has just checked, never to the name,
    so a name cannot answer differently between the check and the connection."""
    found = public_addresses(host, port)
    if not found:
        raise OSError(f"{host} is not a public web address")
    for i, (family, kind, proto, _, address) in enumerate(found):
        sock = socket.socket(family, kind, proto)
        try:
            for option in options or ():
                sock.setsockopt(*option)
            if timeout is None or isinstance(timeout, (int, float)):
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(address)
            return sock
        except OSError:
            sock.close()
            if i == len(found) - 1:
                raise


def public_session():
    """A requests session whose direct connections go through connect_public().
    TLS still checks the certificate against the host's name. Through a proxy
    the user has set, the proxy resolves the name, so there only the check
    before each request holds."""
    from urllib3.connection import HTTPConnection, HTTPSConnection
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

    def _new_conn(self):
        host = getattr(self, "_dns_host", self.host).strip("[]")
        return connect_public(host, self.port, self.timeout, self.source_address,
                              self.socket_options)

    class Plain(HTTPConnectionPool):
        ConnectionCls = type("PublicHTTP", (HTTPConnection,), {"_new_conn": _new_conn})

    class Secure(HTTPSConnectionPool):
        ConnectionCls = type("PublicHTTPS", (HTTPSConnection,), {"_new_conn": _new_conn})

    class PublicAdapter(requests.adapters.HTTPAdapter):
        def init_poolmanager(self, *args, **kwargs):
            super().init_poolmanager(*args, **kwargs)
            self.poolmanager.pool_classes_by_scheme = {"http": Plain, "https": Secure}

    session = requests.Session()
    for scheme in ("http://", "https://"):
        session.mount(scheme, PublicAdapter())
    return session


def drop_redirect_body(r, **kwargs):
    """A response hook. requests reads a redirect's whole body before it says
    where to go next, whatever `stream` says; nothing here wants it."""
    if r.is_redirect:
        r._content, r._content_consumed = b"", True
        getattr(r.raw, "close", lambda: None)()


def read_body(r, deadline: float) -> None:
    """Read a streamed response into r.content, stopping at the caps."""
    body = bytearray()
    for chunk in r.iter_content(16 * 1024):     # decoded bytes
        body += chunk
        if len(body) > MAX_BYTES:
            r.close()
            raise Refused(f"the page is over {MAX_BYTES // (1024 * 1024)} MB")
        if time.monotonic() > deadline:
            r.close()
            raise Refused("the page took too long to arrive")
    r._content, r._content_consumed = bytes(body), True


def page_text(r) -> str:
    """The body of a response as text. With no charset in Content-Type, requests
    guesses ISO-8859-1 for text pages, which garbles a UTF-8 page; sniff it then."""
    if "charset" not in r.headers.get("content-type", "").lower() and r.apparent_encoding:
        r.encoding = r.apparent_encoding
    return r.text


def get_page(url: str, timeout: int, deadline: float):
    """The last response for `url`, redirects followed and its body read, or
    the (text, meta, status) that fetch_description() gives back for a failure."""
    from urllib3.exceptions import HTTPError

    # One session for the whole fetch, so a cookie set by one hop reaches the next
    # (as it did when requests followed redirects itself). It never follows a
    # redirect: each hop is checked below. Its headers are only these two, and its
    # auth adds nothing (with none set, requests sends a login from ~/.netrc), so
    # nothing like Authorization can travel to another host; a cookie is sent
    # only to the host that set it.
    session = public_session()
    session.auth = lambda request: request
    session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en"})
    session.hooks["response"].append(drop_redirect_body)
    try:
        hop = normalize_url(url)
        for _ in range(MAX_REDIRECTS + 1):
            # The address as requests will send it: it can read another host in a
            # strange one ("http://a\\@b/") than the check below would.
            try:
                hop = requests.Request("GET", hop).prepare().url
            except (requests.RequestException, ValueError):      # no address at all
                return "", {"final_url": hop, "refused": True,
                            "why": "not a public web address"}, "error"
            # The posting chose this address, and a listing may send us anywhere:
            # only a public web address is asked for, the first one included.
            if not public_web_address(hop):
                return "", {"final_url": hop, "refused": True,
                            "why": "not a public web address"}, "error"
            r = session.get(hop, timeout=timeout, allow_redirects=False, stream=True)
            if not r.is_redirect:
                break
            hop = urljoin(hop, session.get_redirect_target(r))
        else:
            return "", {"final_url": hop}, "error"      # too many redirects
        if r.status_code in (404, 410):
            r.close()                                   # gone: its page says nothing more
            return "", {"final_url": r.url}, "dead"
        read_body(r, deadline)
    except Refused as exc:
        return "", {"final_url": hop, "why": str(exc)}, "error"
    except (requests.RequestException, HTTPError, OSError, ValueError):
        return "", {}, "error"              # ValueError: an address that cannot be read
    return r


def fetch_description(url: str, timeout: int = 30,
                      min_chars: int = 1200) -> tuple[str, dict, str]:
    """Pull one posting's text. Returns (text, meta, status).

    status is one of:
        ok     usable description
        short  fetched but too thin to judge from -- JS-rendered, usually
        dead   closed, expired, or gone
        error  network or HTTP failure, or a fetch given up on: meta["why"] says
               why (not a public web address, which also sets meta["refused"],
               a page over MAX_BYTES or slower than MAX_SECONDS, or a PDF or
               another file that is not a web page)

    Shared by the CLI below and by fetch_jobs.py, so the scan and the tailor
    step agree on what a posting says and on when one is dead. Two copies would
    drift, and the scan would keep listings the tailor step already knew were
    404.
    """
    # On a thread of its own, so that no name lookup, proxy or trickle of
    # headers can hold the caller past the time limit.
    done: list = []

    def work() -> None:
        try:
            done.append(get_page(url, timeout, time.monotonic() + MAX_SECONDS))
        except BaseException as exc:            # raised again on the caller's thread
            done.append(exc)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(MAX_SECONDS)
    r = done[0] if done else ("", {"final_url": url, "why": "the page took too long to arrive"},
                              "error")
    if isinstance(r, BaseException):
        raise r
    if isinstance(r, tuple):
        return r

    if not r.ok:
        return "", {"final_url": r.url}, "error"
    kind = r.headers.get("content-type", "").split(";")[0].strip().lower()
    if ((kind and not kind.startswith("text/") and kind != "application/xhtml+xml")
            or r.content.lstrip()[:4] == b"%PDF"):
        return "", {"final_url": r.url, "why": "not a web page"}, "error"
    return describe(page_text(r), r.url, min_chars)


def describe(html: str, url: str, min_chars: int = 1200) -> tuple[str, dict, str]:
    """(text, meta, status) for a posting page already fetched from `url`: the
    extraction and the verdict of fetch_description(), without the network."""
    text, meta = from_json_ld(html)
    meta["source"] = "json-ld"
    # By the host: a sign-in page there is at /authwall or /login.
    linkedin = f".{urlsplit(url).hostname}".endswith(".linkedin.com")
    if len(text) < min_chars and linkedin:
        # Never the whole page here: its chrome would pass for a description.
        posting = from_linkedin(html)
        if len(posting) > len(text):
            text, meta["source"] = posting, "linkedin"
    elif len(text) < min_chars:
        page = from_page(html)
        if len(page) > len(text):
            text, meta["source"] = page, "page-text"
    meta["final_url"] = url

    # A closed notice usually stands outside the description. On LinkedIn it is
    # above it, and what follows is other people's jobs.
    markup = linkedin_markup(html) if linkedin else None
    whole_page = meta["source"] == "page-text"
    lines = page_lines(html[:markup.start()] if markup else html, not (markup or whole_page))
    if closed_notice(lines, "" if whole_page else text):
        return text, meta, "dead"
    return text, meta, classify(text, meta, min_chars,
                                "\n".join(lines) if whole_page else None)


def classify(text: str, meta: dict, min_chars: int = 1200, about: str | None = None) -> str:
    """ok, short, or dead, for a posting's text and its metadata, however they
    were read: from a page here, or from a job board's API by another host.
    `about` is the part of a whole page that is about this job, when `text` holds
    more than that."""
    about = text if about is None else about
    if says_closed(about[:4000]):
        return "dead"

    # validThrough is the employer's own expiry date, which beats guessing from
    # prose. Compared date-only so a same-day expiry is not called dead.
    expires = str(meta.get("valid_through", ""))[:10]
    if (re.fullmatch(r"\d{4}-\d{2}-\d{2}", expires)
            and expires < datetime.now().strftime("%Y-%m-%d")):
        return "dead"

    return "ok" if len(text) >= min_chars else "short"


META_KEYS = ("title", "company", "date_posted", "valid_through", "employment_type")


def save_posting(path: str, where: str, meta: dict, text: str, asked: str = "") -> None:
    """Write a posting beside its application: a short header, then the text.
    Shared with digest_applies.py --fetch, so every saved posting reads alike. `asked` is
    the link it was looked for under, kept when the posting was found elsewhere:
    digest_applies.py knows the entry a posting belongs to by it."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    header = [f"# source: {where}"] + ([f"# link: {asked}"] if asked and asked != where else [])
    header += [f"# {k}: {meta[k]}" for k in META_KEYS if meta.get(k)]
    Path(path).write_text("\n".join(header) + "\n\n" + text + "\n", encoding="utf-8", newline="\n")


def main() -> int:
    # Piped, stdout is block-buffered and stderr is not, so a verdict printed
    # to stderr would land above the report it ends.
    sys.stdout.reconfigure(line_buffering=True, encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--company", help="with --title: save the posting where the builders "
                                      "look for it, under Applications/")
    ap.add_argument("--title", help="the job title, with --company")
    ap.add_argument("--out", help="file to write the posting text to, instead")
    ap.add_argument("--min-chars", type=int, default=1200,
                    help="below this the description is treated as unusable")
    ap.add_argument("--timeout", type=int, default=30)
    args = ap.parse_args()
    if args.company is not None or args.title is not None:
        if args.out is not None:
            raise SystemExit("--out cannot be used with --company and --title")
        from build_resume import safe_name      # here, as other scripts import this one

        company, title = safe_name(args.company or ""), safe_name(args.title or "")
        if not (company and title):
            raise SystemExit("--company and --title must both be given, each with a name in it")
        args.out = os.path.join(ROOT, "Applications", company, f"{title} - posting.txt")
    if args.out and not out_allowed(args.out):
        raise SystemExit(f"--out must be a file under {' or '.join(OUT_FOLDERS)}/, "
                         f"not {args.out}")

    text, meta, status = fetch_description(args.url, args.timeout, args.min_chars)
    where = meta.get("final_url", args.url)

    if status == "dead":
        print(f"DEAD  closed, expired, or gone  {where}", file=sys.stderr)
        return 3
    if status == "error":
        why = f"  ({meta['why']})" if meta.get("why") else ""
        print(f"FETCH FAILED  {where}{why}", file=sys.stderr)
        return 4

    print(f"final url : {where}")
    print(f"source    : {meta.get('source', '')}")
    print(f"chars     : {len(text)}")
    for k in META_KEYS:
        if meta.get(k):
            print(f"{k:10}: {meta[k]}")

    # Not saved: digest_applies.py --fetch takes a file that is there for the
    # posting, and would never look on the employer's board.
    if status == "short":
        print(f"TOO SHORT  {len(text)} chars < {args.min_chars}, so not saved. Probably "
              "JS-rendered; fetch it in a browser or paste the posting.", file=sys.stderr)
        return 2

    if args.out:
        save_posting(args.out, where, meta, text, args.url)
        print(f"saved     : {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
