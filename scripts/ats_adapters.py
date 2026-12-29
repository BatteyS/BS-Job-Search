"""ATS adapters: one board -> a list of normalized Job records.

Five platforms, split into two reliability tiers. Know which you're relying on:

  JSON APIs (stable, documented shapes)
    greenhouse, lever, ashby   -- free, unauthenticated, no per-company setup
    workday                    -- free JSON, but tenant/host/site must be
                                  discovered per company (scripts/detect_ats.py)

  HTML scraping (brittle by nature -- a site redesign breaks the parser)
    successfactors             -- career-site HTML, parses reliably today

NOT SUPPORTED -- iCIMS. Attempted and deliberately abandoned 2026-08-06. Two
independent problems: only some tenants render results server-side (one
returned 109 KB with 20 rows, two others a ~150-byte chrome stub), and the platform sits behind a WAF that returns HTTP 405 to Python HTTP
clients while serving curl the same URL normally -- reproduced with both urllib
and requests. Shipping a scraper whose viability depends on evading a WAF would
fail silently and unpredictably, so iCIMS employers are
simply out of scope. detect_ats.py still names iCIMS when it sees it,
so the answer reads as "not scannable" rather than "detection failed".

Adding a platform means adding one `_list_*` function and one dispatch entry.
Nothing in fetch_jobs.py needs to change.
"""

from __future__ import annotations

import gzip
import hashlib
import html as htmllib
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from scan_config import STATE_NAMES

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# Per-host concurrency. All boards of one vendor share a host, so this -- not
# the global worker count -- is what actually prevents rate limiting.
HOST_LIMITS = {
    "greenhouse": 8, "lever": 6, "ashby": 8,
    "workday": 4, "successfactors": 3,
}
_sems: dict[str, threading.Semaphore] = {
    k: threading.Semaphore(v) for k, v in HOST_LIMITS.items()
}


@dataclass
class Job:
    uid: str
    ats: str
    company: str
    token: str
    job_id: str
    title: str
    location_raw: str
    url: str
    posted_at: str | None = None
    metro: str | None = None
    is_remote: bool = False
    loc_penalty: int = 0
    clusters: list[str] = field(default_factory=list)
    comp_min: int | None = None
    comp_max: int | None = None
    description: str = ""
    detail_path: str = ""      # adapter-specific handle for the detail fetch
    duplicate_count: int = 1   # identical reqs collapsed into this one
    yoe_min: int | None = None  # lowest stated years-of-experience minimum
    yoe_max: int | None = None
    recruiter: bool = False    # a recruiter's posting for an employer it does not name


# ----------------------------------------------------------------- utilities


def mk_uid(ats: str, token: str, job_id: str) -> str:
    return hashlib.sha1(f"{ats}:{token}:{job_id}".encode()).hexdigest()[:16]


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def parse_when(val: object) -> str | None:
    if val is None:
        return None
    try:
        if isinstance(val, (int, float)):
            secs = val / 1000 if val > 1e11 else val
            return iso(datetime.fromtimestamp(secs, tz=timezone.utc))
        s = str(val).strip().replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return iso(d)
    except Exception:
        return None


def parse_relative_posted(s: str) -> str | None:
    """Workday ships 'Posted Today' / 'Posted 5 Days Ago' instead of a date.

    Only used for the Stage 1 age cut; the detail fetch returns a real ISO
    startDate for anything that survives.
    """
    if not s:
        return None
    t = s.lower()
    now = datetime.now(timezone.utc)
    if "today" in t:
        return iso(now)
    if "yesterday" in t:
        return iso(now - timedelta(days=1))
    m = re.search(r"(\d+)\+?\s*day", t)
    if m:
        return iso(now - timedelta(days=int(m.group(1))))
    m = re.search(r"(\d+)\+?\s*month", t)
    if m:
        return iso(now - timedelta(days=30 * int(m.group(1))))
    return None


# A date on a SuccessFactors posting page: microdata, or JSON-LD in a script.
_PAGE_DATE = re.compile(
    r'itemprop="datePosted"[^>]*?content="([^"]+)"|content="([^"]+)"[^>]*?itemprop="datePosted"|'
    r'itemprop="datePosted"[^>]*>\s*([^<]+)|"datePosted"\s*:\s*"([^"]+)"', re.I)


def parse_page_date(page: str) -> str | None:
    """The posting date a page states, or None. Only forms that read one way
    count: 03/04/2026 could be March or April, and a wrong date drops a job."""
    m = _PAGE_DATE.search(page)
    if not m:
        return None
    s = next(g for g in m.groups() if g).strip()
    # Java's own form: "Tue Dec 01 02:00:00 UTC 2026".
    s = re.sub(r"^\w{3} (\w{3} \d{1,2}) [\d:]+ \S+ (\d{4})$", r"\1, \2", s)
    for form in ("%b %d, %Y", "%B %d, %Y"):
        try:
            return iso(datetime.strptime(s, form).replace(tzinfo=timezone.utc))
        except ValueError:
            pass
    return parse_when(s)


PER_YEAR = {"hour": 2080, "day": 260, "week": 52, "month": 12, "year": 1}

# Pay with no interval beside it is read as a year's only from here up, the
# bound fetch_jobs.parse_comp uses. $60 taken as a year's pay drops a good job.
LEAST_YEARLY = 20_000


def yearly(amount: object, interval: object = None) -> int | None:
    """An amount by the year. `interval` is the vendor's own word for it:
    "per-hour-wage" and "bi-week-salary" on Lever, "1 HOUR" and "2 WEEK" on
    Ashby. None when it is no amount, or its interval is not one we know."""
    try:
        v = float(amount)
    except (TypeError, ValueError):
        return None
    if not 0 < v < float("inf"):
        return None
    if not interval:
        return int(v) if v >= LEAST_YEARLY else None
    m = re.search(r"(?:(\d+(?:\.\d+)?)\s*|(semi|bi)-)?\b(hour|day|week|month|year)",
                  str(interval).lower())
    # "bi-month" is every two months to some and twice a month to others.
    if not m or (m.group(2), m.group(3)) == ("bi", "month"):
        return None
    every = float(m.group(1) or {"semi": 0.5, "bi": 2}.get(m.group(2), 1))
    return int(v * PER_YEAR[m.group(3)] / every) if every else None


def add_pay(job: Job, low: object, high: object, interval: object = None,
            currency: object = None) -> None:
    """Take a stated range over when its top is the highest yet. Pay in another
    currency is for another country, and the floor is in dollars."""
    if currency and str(currency).upper() != "USD":
        return
    top = yearly(high, interval)
    if top and top > (job.comp_max or 0):
        job.comp_max, job.comp_min = top, yearly(low, interval)


def dicts(v: object) -> list[dict]:
    """The dicts in a vendor's list. Anything shaped differently counts as absent."""
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def join_places(*places: object) -> str:
    """Each place once, between the separators the location filter splits on."""
    return " | ".join(dict.fromkeys(p.strip() for p in places if isinstance(p, str) and p.strip()))


_US = {"us", "usa", "u.s.", "united states", "united states of america"}


def mark_remote(location: str, workplace: object, countries: list) -> str:
    """Add "Remote" to the places of a posting whose own field says remote and
    whose places do not. Not when it names only other countries: the location
    filter would read a bare "Remote" as remote in the US."""
    named = {c.strip().lower() for c in countries if isinstance(c, str) and c.strip()}
    if (str(workplace).lower() != "remote" or "remote" in location.lower()
            or (named and not named & _US)):
        return location
    return join_places(location, "Remote")


def say(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# A "<" before anything else, such as a digit, is a less-than sign.
_TAG = re.compile(r"<[a-zA-Z/!?][^>]*>")
_ESCAPED_MARKUP = re.compile(r"</[a-zA-Z]|<br\b", re.I)


def _drop_tags(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>|</p>|</li>|</div>|</tr>", "\n", s, flags=re.I)
    return _TAG.sub(" ", s)


def strip_html(s: str) -> str:
    """HTML -> plain text.

    Escaped tags MUST be unescaped before they are stripped. Greenhouse returns its
    `content` field HTML-escaped (`&lt;div&gt;`), so stripping first matched
    nothing and the later unescape handed back raw markup -- descriptions were
    reaching the scorer full of `<div class=...>` and inline CSS ("font",
    "style", "arial", "helvetica" ranked as top keywords for one role).
    Three rounds: some boards double-encode, and the text has escapes of its own.
    Once tags are gone, an escaped "<" is text ("&lt;five years"), unless what
    comes out has closing tags or line breaks too.
    """
    s, markup = s or "", _TAG
    for _ in range(3):
        if markup.search(s):
            s, markup = _drop_tags(s), _ESCAPED_MARKUP
        s = htmllib.unescape(s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def _open(req: urllib.request.Request, ats: str, timeout: int) -> bytes | None:
    sem = _sems.get(ats)
    if sem is None:
        sem = _sems.setdefault(ats, threading.Semaphore(4))
    with sem:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return raw


def http(url: str, ats: str, *, data: dict | None = None, timeout: int = 25,
         retries: int = 3) -> bytes | None:
    """GET, or POST when `data` is given. None on permanent failure."""
    delay = 1.0
    body = json.dumps(data).encode() if data is not None else None
    for attempt in range(retries):
        try:
            headers = {"User-Agent": UA, "Accept-Encoding": "gzip"}
            if data is not None:
                headers["Content-Type"] = "application/json"
                headers["Accept"] = "application/json"
            req = urllib.request.Request(url, data=body, headers=headers)
            return _open(req, ats, timeout)
        except urllib.error.HTTPError as e:
            if e.code in (404, 410, 403):
                return None          # retrying will not help
            if e.code == 429:
                time.sleep(delay * 3)
        except Exception:
            pass
        if attempt < retries - 1:
            time.sleep(delay)
            delay *= 2
    return None


def http_json(url: str, ats: str, **kw) -> object | None:
    raw = http(url, ats, **kw)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def http_text(url: str, ats: str, **kw) -> str | None:
    raw = http(url, ats, **kw)
    return None if raw is None else raw.decode("utf-8", "ignore")


def api_json(url: str, headers: dict, source: str, retries: int = 3) -> dict | None:
    """GET a job API's JSON, retrying a failure with backoff (longer after a 429).
    A 401 or 403 stops the scan: the key or its registered email is wrong, retrying
    cannot fix that, and an API like USAJOBS rate-limits repeated auth failures."""
    delay = 1.0
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=25) as r:
                return json.loads(r.read()) if r.status == 200 else None
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                body = e.read().decode("utf-8", "ignore")[:200]
                raise SystemExit(f"{source} auth failed ({e.code}): {body}")
            wait = delay * (3 if e.code == 429 else 1)
        except Exception:
            wait = delay
        if attempt == retries - 1:
            return None
        time.sleep(wait)
        delay *= 2
    return None


# ------------------------------------------------------------ JSON API tiers


def _read(answer):
    """A board's first answer. None raises, so list_board can tell a board it
    could not read from an empty one."""
    if answer is None:
        raise OSError("board could not be read")
    return answer


def _list_greenhouse(c: dict) -> list[Job]:
    tok = c["token"]
    d = _read(http_json(f"https://boards-api.greenhouse.io/v1/boards/{tok}/jobs", "greenhouse"))
    out = []
    for j in (d or {}).get("jobs", []):
        jid = str(j.get("id"))
        out.append(Job(
            uid=mk_uid("greenhouse", tok, jid), ats="greenhouse", company=c["name"],
            token=tok, job_id=jid, title=j.get("title") or "",
            location_raw=(j.get("location") or {}).get("name") or "",
            url=j.get("absolute_url") or "",
            posted_at=parse_when(j.get("first_published") or j.get("updated_at")),
            detail_path=jid,
        ))
    return out


def _list_lever(c: dict) -> list[Job]:
    tok = c["token"]
    d = _read(http_json(f"https://api.lever.co/v0/postings/{tok}?mode=json", "lever"))
    out = []
    for j in d or []:
        jid = str(j.get("id"))
        cats = j.get("categories") or {}
        cities = cats.get("allLocations")
        cities = cities if isinstance(cities, list) else []
        job = Job(
            uid=mk_uid("lever", tok, jid), ats="lever", company=c["name"], token=tok,
            job_id=jid, title=j.get("text") or "",
            location_raw=mark_remote(join_places(cats.get("location"), *cities),
                                     j.get("workplaceType"), [j.get("country")]),
            url=j.get("hostedUrl") or j.get("applyUrl") or "",
            posted_at=parse_when(j.get("createdAt")),
        )
        # `description` is only the opening and body: the requirements are in
        # `lists`, and the closing text in `additional`.
        parts = [j.get("descriptionPlain") or j.get("description")]
        for section in dicts(j.get("lists")):
            parts.append(f"{section.get('text') or ''}<br>{section.get('content') or ''}")
        parts += [j.get("salaryDescriptionPlain") or j.get("salaryDescription"),
                  j.get("additionalPlain") or j.get("additional")]
        job.description = "\n\n".join(
            t for t in (strip_html(p) for p in parts if isinstance(p, str)) if t)
        sal = j.get("salaryRange")
        if isinstance(sal, dict):
            add_pay(job, sal.get("min"), sal.get("max"), sal.get("interval"), sal.get("currency"))
        out.append(job)
    return out


def _list_ashby(c: dict) -> list[Job]:
    tok = c["token"]
    # Ashby leaves `compensation` out unless it is asked for.
    d = _read(http_json(f"https://api.ashbyhq.com/posting-api/job-board/{tok}"
                        "?includeCompensation=true", "ashby"))
    out = []
    for j in (d or {}).get("jobs", []):
        jid = str(j.get("id"))
        others = dicts(j.get("secondaryLocations"))
        countries = []
        for place in [j, *others]:
            address = place.get("address")
            if isinstance(address, dict):
                postal = address.get("postalAddress")
                address = postal if isinstance(postal, dict) else address
                countries.append(address.get("addressCountry"))
        job = Job(
            uid=mk_uid("ashby", tok, jid), ats="ashby", company=c["name"], token=tok,
            job_id=jid, title=j.get("title") or "",
            # workplaceType, not isRemote, which may be set on a hybrid role too.
            location_raw=mark_remote(
                join_places(j.get("location"), *(s.get("location") for s in others)),
                j.get("workplaceType"), countries),
            url=j.get("jobUrl") or "", posted_at=parse_when(j.get("publishedAt")),
        )
        job.description = strip_html(j.get("descriptionPlain") or j.get("descriptionHtml") or "")
        comp = j.get("compensation")
        for tier in dicts(comp.get("compensationTiers") if isinstance(comp, dict) else None):
            for part in dicts(tier.get("components")):
                # The others are equity, bonus and commission.
                if str(part.get("compensationType")).lower() == "salary":
                    add_pay(job, part.get("minValue"), part.get("maxValue"),
                            part.get("interval") or "none", part.get("currencyCode"))
        out.append(job)
    return out


_STATE_AT_END = re.compile(
    r"\s(" + "|".join(sorted([*STATE_NAMES, *STATE_NAMES.values()], key=len, reverse=True))
    + r")(?=$|\s+(?:US|USA|United States(?: of America)?)$)")
_COUNTRY_AT_END = re.compile(r"(?<!,)\s(USA?|United States(?: of America)?)$")
_PLACE_COUNT = re.compile(r"\b\d+ locations\b", re.I)


def workday_place(path: str) -> str:
    """The first place of a Workday posting, from its address:
    /job/Boston-MA/Engineer_R1 -> "Boston, MA". Empty when it has none."""
    parts = path.strip("/").split("/")
    if len(parts) < 3 or parts[0] != "job":
        return ""
    place = re.sub(r"[-\s]+", " ", urllib.parse.unquote(parts[1])).strip()
    # The filter reads a state as the city's own only after a comma.
    return _COUNTRY_AT_END.sub(r", \1", _STATE_AT_END.sub(r", \1", place))


def places_hidden(job: Job) -> bool:
    """Whether a listing gives only a count of its places ("2 Locations"), so
    that fetch_detail is needed to know them all."""
    return job.ats == "workday" and bool(_PLACE_COUNT.search(job.location_raw))


def _list_workday(c: dict) -> list[Job]:
    """POST /wday/cxs/{tenant}/{site}/jobs, paginated 20 at a time.

    Requires tenant, host (wd1/wd5/...), and site -- none of which are
    guessable. Use scripts/detect_ats.py to discover them from a careers URL.
    """
    tenant, host, site = c.get("tenant"), c.get("host", "wd1"), c.get("site")
    if not (tenant and site):
        return []
    base = f"https://{tenant}.{host}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{tenant}/{site}/jobs"
    out: list[Job] = []
    offset, total, page, failed = 0, None, 0, False
    while page < 25:                      # hard stop: 500 postings per board
        d = http_json(api, "workday",
                      data={"appliedFacets": {}, "limit": 20,
                            "offset": offset, "searchText": ""})
        if page == 0:
            _read(d)
        if not isinstance(d, dict):
            failed = True
            break
        posts = d.get("jobPostings") or []
        if not posts:
            break
        # Workday reports the real total only on the first page; later pages
        # come back with total: 0. Taking that at face value stopped paging
        # after 40 postings on every tenant. Keep the first non-zero value.
        if total is None and d.get("total"):
            total = d["total"]
        for j in posts:
            path = j.get("externalPath") or ""
            jid = (j.get("bulletFields") or [path])[0]
            where = j.get("locationsText") or ""
            if not where or _PLACE_COUNT.search(where):
                where = join_places(where, workday_place(path))
            out.append(Job(
                uid=mk_uid("workday", tenant, str(jid)), ats="workday",
                company=c["name"], token=tenant, job_id=str(jid),
                title=j.get("title") or "", location_raw=where,
                url=f"{base}/{site}{path}",
                posted_at=parse_relative_posted(j.get("postedOn") or ""),
                detail_path=f"{base}/wday/cxs/{tenant}/{site}{path}",
            ))
        offset += 20
        page += 1
        if total is not None and offset >= total:
            break
    if failed or len(out) < (total or 0):
        say(f"workday: {c['name']}: read {len(out)} of {total or 'an unknown number of'} postings"
            + (", then a page could not be read" if failed else ""))
    return out


# ------------------------------------------------------- HTML scraping tier

_SF_ROW = re.compile(
    r'<a[^>]*href="(?P<href>/job/[^"]+?)"[^>]*class="jobTitle-link"[^>]*>(?P<title>[^<]+)',
    re.I)
_SF_LOC = re.compile(r'<span[^>]*class="jobLocation"[^>]*>(?P<loc>[^<]*)', re.I)


def _list_successfactors(c: dict) -> list[Job]:
    """SAP SuccessFactors career-site HTML. Paginated via ?startrow=."""
    base = (c.get("base") or "").rstrip("/")
    if not base:
        return []
    out: list[Job] = []
    seen: set[str] = set()
    for start in range(0, 500, 25):
        page = http_text(f"{base}/search/?q=&startrow={start}", "successfactors")
        if start == 0:
            _read(page)
        if page is None:
            say(f"successfactors: {c['name']}: read {len(out)} postings, "
                "then a page could not be read")
        if not page:
            break
        rows = list(_SF_ROW.finditer(page))
        if not rows:
            break
        # Pair each title with the NEXT location span in document order. Index
        # alignment does not work here: these sites emit two jobLocation spans
        # per row (mobile and desktop layouts), which silently gave every
        # posting of an employer the same city, wrong ones included.
        # The search ends at the next job, so one without a location does not
        # get that job's. Not at the next link: a job's own may appear twice.
        locs = [(m.start(), m.group("loc").strip()) for m in _SF_LOC.finditer(page)]
        ids = []
        for m in rows:
            jid_m = re.search(r"/(\d{5,})/?$", m.group("href"))
            ids.append(jid_m.group(1) if jid_m else m.group("href"))
        new = 0
        for i, (m, jid) in enumerate(zip(rows, ids)):
            href = m.group("href")
            if jid in seen:
                continue
            seen.add(jid)
            new += 1
            end = next((r.start() for r, other in zip(rows[i + 1:], ids[i + 1:])
                        if other != jid), len(page))
            loc = next((t for pos, t in locs if m.end() < pos < end and t), "")
            if not loc:
                loc = htmllib.unescape(href.split("/")[2]).replace("-", " ")
            out.append(Job(
                uid=mk_uid("successfactors", base, jid), ats="successfactors",
                company=c["name"], token=base, job_id=jid,
                title=htmllib.unescape(m.group("title")).strip(),
                location_raw=htmllib.unescape(loc),
                url=urllib.parse.urljoin(base + "/", href.lstrip("/")),
                detail_path=urllib.parse.urljoin(base + "/", href.lstrip("/")),
            ))
        if new == 0:
            break
    else:
        say(f"successfactors: {c['name']}: read the first {len(out)} postings, "
            "there may be more")
    return out


# --------------------------------------------------------------- dispatch

LISTERS = {
    "greenhouse": _list_greenhouse,
    "lever": _list_lever,
    "ashby": _list_ashby,
    "workday": _list_workday,
    "successfactors": _list_successfactors,
}
SUPPORTED = sorted(LISTERS)


def list_board(c: dict) -> tuple[list[Job], bool]:
    """-> (jobs, ok). ok=False means the board could not be read."""
    ats = c.get("ats")
    fn = LISTERS.get(ats)
    if fn is None:
        return ([], False)
    try:
        # Read, and perhaps empty: a board that could not be read raises.
        return (fn(c) or [], True)
    except Exception:
        return ([], False)


def fetch_detail(job: Job) -> None:
    """Populate description (and comp, where exposed) for one job."""
    if job.description or not job.detail_path:
        return
    try:
        if job.ats == "greenhouse":
            d = http_json(
                f"https://boards-api.greenhouse.io/v1/boards/{job.token}"
                f"/jobs/{job.detail_path}?pay_transparency=true", "greenhouse")
            if isinstance(d, dict):
                job.description = strip_html(d.get("content") or "")
                for r in dicts(d.get("pay_input_ranges")):
                    try:
                        low, high = (float(r.get(k) or 0) / 100 for k in ("min_cents", "max_cents"))
                    except (TypeError, ValueError):
                        continue
                    # There is no field for the interval, only the range's own words.
                    words = f"{r.get('title')} {r.get('blurb')}".lower()
                    hourly = high < 1000 and "hour" in words
                    add_pay(job, low, high, "hour" if hourly else None, r.get("currency_type"))

        elif job.ats == "workday":
            d = http_json(job.detail_path, "workday")
            info = (d or {}).get("jobPostingInfo") or {}
            job.description = strip_html(info.get("jobDescription") or "")
            # Real ISO date, unlike the relative string in the listing.
            if info.get("startDate"):
                job.posted_at = parse_when(info["startDate"]) or job.posted_at
            more = info.get("additionalLocations")
            job.location_raw = join_places(info.get("location"), *(
                more if isinstance(more, list) else [])) or job.location_raw

        elif job.ats == "successfactors":
            page = http_text(job.detail_path, job.ats)
            if page:
                # The listing has no dates.
                job.posted_at = parse_page_date(page) or job.posted_at
                # The posting body sits in a `jobdescription` container. Slicing
                # from <main>/<body> instead returned nothing but the cookie
                # banner and nav menu, leaving every posting on these boards
                # unscorable.
                m = re.search(r'class="[^"]*jobdescription[^"]*"[^>]*>', page, re.I)
                if m:
                    body = page[m.end():]
                    end = re.search(r'<(footer|/main|div[^>]*class="[^"]*(footer|apply)[^"]*")',
                                    body, re.I)
                    job.description = strip_html(body[:end.start()] if end else body)[:20000]
                else:
                    job.description = strip_html(page)[:20000]
    except Exception:
        pass       # a missing description degrades scoring; it must not abort
