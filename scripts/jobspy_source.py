"""The big job boards -- Indeed, LinkedIn, Glassdoor, ZipRecruiter -- via JobSpy.

At your own risk
----------------
All four boards' terms prohibit scraping, and this module scrapes them. So each
one is off until the user turns it on in profile/filters.yaml `sources`, and
fetch_jobs prints a warning every time one runs. That was decided 2026-10-29,
replacing an outright LinkedIn exclusion. Two things limit the risk, and
neither is a setting:

  * Nothing here logs in. JobSpy reads each board's public, logged-out job
    search, so no account is involved -- the account risk was the original
    reason LinkedIn was excluded.
  * Each board is queried at a fixed, polite pace (SITES below). A board that
    starts refusing requests gets one cool-off and is then dropped for the rest
    of the run, never retried harder. One whose queries keep failing for any
    other reason is dropped too. Indeed's queries run side by side, so it stops at
    the first refusal, without a cool-off. There is no proxy support, on purpose.

The settings are the same for every user, so a scan behaves the same for
everyone out of the box.

Why these boards
----------------
`sources/companies.yaml` reaches employers whose ATS we can read. Measured on
the 2026-08-17 scan, that was 21 distinct employers out of 183 curated tokens.
Roughly half of established employers sit on Oracle HCM, Taleo, Avature,
Eightfold, UKG, Phenom or iCIMS, none of which is readable from Python.

Adzuna covers part of that gap with ~539-character snippets. Indeed returns the
whole posting. Measured on the probe of 2026-08-19, over three metros and four
search terms:

    1,177 raw rows in 19s (serial, 12 queries)   ->  89 candidates
    67 distinct employers
    median description 6,436 chars; 1 of 1,020 under 1,200 chars
    years-of-experience extracted on 83 of 124 (67%)

That last number is the point: stated years-of-experience decided ten of
sixteen skips on the first digest (profile/feedback.md), and the gate can only
run on text we actually hold. Indeed also reached the contractor-operated
national labs USAJOBS cannot -- two of them surfaced.
Because queries are issued per metro, the metro allowlist only cuts ~14% of
title matches here versus 47% on the boards.

LinkedIn, Glassdoor and ZipRecruiter reach the same unreadable-ATS half with
different coverage. For its full description all three fetch each posting's
page, at one extra request per row.

Google
------
JobSpy's Google-for-Jobs scraper returned zero rows on all 15 probe queries on
2026-08-19, and JobSpy's own README now says Google Jobs is currently
unavailable. Not wired up; it belongs in SITES if that changes.

Install
-------
JobSpy needs Python 3.10 or newer; see README.md for the install.

    python scripts/jobspy_source.py --clusters <id> --sites indeed --limit 5

--limit is only how many postings are printed: every search of the clusters is
still run, in every metro unless --metros names some, and nationwide too where
filters.yaml sets remote.search_nationwide.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import scan_config  # noqa: E402
from adzuna_source import REMOTE_STATED, REMOTE_TITLE, add_posting, says_remote  # noqa: E402
from ats_adapters import LEAST_YEARLY, Job  # noqa: E402

# Per-board settings, the same for every user. Keys are the names used in
# filters.yaml `sources`; `jobspy` is the name JobSpy uses, which is also the
# `ats` each posting carries.
#
#   results      rows asked for per query
#   serial       one query at a time, `pause` seconds apart; False runs them
#                concurrently, for a board that does not rate-limit
#   max_queries  a cap per run. Each cluster's first search term goes first,
#                then its second, and so on. Within one of these every metro
#                gets a share, each starting at another cluster (_ranked).
SITES = {
    # Indeed has no rate limit (JobSpy README). It stops returning new rows well
    # before 400; the broadest probe query ("project engineer energy", Bay Area)
    # topped out at 311.
    "indeed": {"jobspy": "indeed", "label": "Indeed", "results": 400,
               "serial": False},
    # LinkedIn answers bursts with a 429 that clears within about a minute, and
    # every row costs one more request for its description. 25 rows keeps a
    # query to ~26 requests; 40 queries is less than one term per cluster
    # for six clusters in seven metros, so every metro gets a share.
    "linkedin": {"jobspy": "linkedin", "label": "LinkedIn", "results": 25,
                 "serial": True, "pause": 5.0, "max_queries": 40,
                 "fetch_description": True},
    # Glassdoor rate-limits above about 2 requests a second. Without
    # fetch_description, JobSpy 1.4 returns its postings with no text at all,
    # and with it every row costs a request, so rows are kept to LinkedIn's 25.
    "glassdoor": {"jobspy": "glassdoor", "label": "Glassdoor", "results": 25,
                  "serial": True, "pause": 2.0, "max_queries": 60,
                  "fetch_description": True},
    # US and Canada only, and it reads only the location. Rows as Glassdoor.
    "ziprecruiter": {"jobspy": "zip_recruiter", "label": "ZipRecruiter",
                     "results": 25, "serial": True, "pause": 2.0,
                     "max_queries": 60, "fetch_description": True},
}

# The `ats` values postings from these boards carry.
SCRAPED_ATS = frozenset(s["jobspy"] for s in SITES.values())

# A board that refuses a query gets one wait this long -- LinkedIn's blocks
# clear within about a minute -- and the query is retried once. A second
# refusal drops the board for the rest of the run: the next scan is the retry.
COOL_OFF_SECONDS = 65

# An error that is not a refusal -- a rejected query, a location the board
# cannot parse -- does not clear with a wait. On 2026-11-02 Glassdoor answered
# all six Bay Area queries with HTTP 400, "location not parsed", and the run
# asked six times. Two failed queries in a row now drop a board for the run.
ERRORS_BEFORE_STOP = 2

# Miles. adzuna_source asks for the same radius in kilometres.
RADIUS_MILES = 40

HOURLY_HOURS_PER_YEAR = 2080

# Where an employer gives no pay these boards put their own estimate, and
# JobSpy hands both on alike. LinkedIn and ZipRecruiter show only the employer's
# pay, but where LinkedIn shows none JobSpy guesses it from the text: see to_job.
MAY_ESTIMATE_PAY = {"indeed", "glassdoor"}

_DOLLARS = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s?(k\b)?", re.I)
_RANGE_END = re.compile(r"(?:[-–—]|\bto\b)\s*\$?\s?(\d[\d,]*(?:\.\d+)?)\s?(k\b)?", re.I)


class _Errors(logging.Handler):
    """Counts the errors JobSpy logs for one board, and the refused requests
    among them and among its warnings.

    JobSpy does not raise when a board blocks it or rejects a query; it logs an
    error and returns what it has, so a failure shows only in its log. A refused
    job page is only a warning there: the posting comes back without its text. Best
    effort: JobSpy names its loggers after the scraper's module, "jobspy.<board>".
    If that changes this sees nothing, and only raised errors count.
    """

    REFUSAL = re.compile(r"\b(429|403|blocked|rate.?limit\w*|too many requests)\b", re.I)

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.count = 0          # every error
        self.refusals = 0       # the errors and warnings that say the board refused
        self.last = ""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:                               # noqa: BLE001
            return
        if record.levelno >= logging.ERROR:
            self.count += 1
            self.last = msg
        elif msg.startswith("skipping job"):
            return      # an unreadable posting, quoted: its words are not the board's
        if self.REFUSAL.search(msg):
            self.refusals += 1


def _s(v) -> str:
    """pandas hands back NaN for missing cells; treat those as empty."""
    if v is None:
        return ""
    if isinstance(v, float) and math.isnan(v):
        return ""
    return str(v).strip()


def _annual(amount, interval: str) -> int | None:
    try:
        v = float(amount)
    except (TypeError, ValueError):
        return None
    if v <= 0 or math.isnan(v):
        return None
    if not interval and v < LEAST_YEARLY:
        return None     # LinkedIn's "/wk" comes without its period
    if interval == "hourly":
        v *= HOURLY_HOURS_PER_YEAR
    elif interval == "monthly":
        v *= 12
    elif interval == "weekly":
        v *= 52
    elif interval == "daily":
        v *= 260
    return int(v)


def _states_pay(text: str, amounts) -> bool:
    """Whether a posting's own text gives these amounts, so that they are the
    employer's: at least one after a dollar sign, the rest there or ending a range."""
    def found(pattern) -> set[float]:
        return {float(n.replace(",", "")) * (1000 if k else 1)
                for n, k in pattern.findall(text)}
    try:
        wanted = {float(a) for a in amounts if _s(a)}
    except ValueError:
        return False
    dollars = found(_DOLLARS)
    return bool(wanted & dollars) and wanted <= dollars | found(_RANGE_END)


def to_job(row, site: str, metro_hint: str) -> Job | None:
    jid = _s(row.get("id")) or _s(row.get("job_url"))
    title = _s(row.get("title"))
    company = _s(row.get("company"))
    if not (jid and title and company):
        return None

    loc = _s(row.get("location"))
    is_remote = bool(row.get("is_remote"))
    # JobSpy goes by the word alone on LinkedIn: "Remote Sensing Engineer".
    if (site == "linkedin" and "remote" in title.lower() and "remote" not in loc.lower()
            and not REMOTE_TITLE.search(title)
            and not REMOTE_STATED.search(_s(row.get("description")))):
        is_remote = False
    if is_remote and "remote" not in loc.lower():
        loc = f"{loc}, Remote" if loc else "Remote"

    j = Job(
        uid=hashlib.sha1(f"{site}:{jid}".encode()).hexdigest()[:16],
        ats=site,
        company=company,
        token=site,
        job_id=jid,
        title=title,
        location_raw=loc or metro_hint,
        url=_s(row.get("job_url")),
        posted_at=_s(row.get("date_posted")) or None,
    )
    j.description = _s(row.get("description"))
    j.is_remote = is_remote

    amounts = row.get("min_amount"), row.get("max_amount")
    # "description" marks JobSpy's guess: the first "$x - $y" in the text, which may
    # be a sign-on bonus. Without it fetch_jobs reads the pay from the text itself.
    if _s(row.get("salary_source")) != "description" and (
            site not in MAY_ESTIMATE_PAY or _states_pay(j.description, amounts)):
        interval = _s(row.get("interval")).lower()
        j.comp_min, j.comp_max = (_annual(a, interval) for a in amounts)
    return j


def _ranked(tasks, clusters, terms: dict[str, list[str]]):
    """Each cluster's first term, then its second, and so on. The metros take turns,
    each starting at another term, so a cap leaves out no metro and no cluster."""
    rank: dict[str, int] = {}
    for c in clusters:
        for i, t in enumerate(terms.get(c, [])):
            rank[t] = min(rank.get(t, i), i)
    metros = sorted({t[1] for t in tasks})
    groups: dict[tuple[int, str], list] = {}
    for t in sorted(tasks, key=lambda t: t[0]):
        groups.setdefault((rank.get(t[0], 0), t[1]), []).append(t)
    placed = []
    for (r, metro), group in groups.items():
        start = metros.index(metro) * len(group) // len(metros)
        placed += [((r, i, metro), t) for i, t in enumerate(group[start:] + group[:start])]
    return [t for _, t in sorted(placed, key=lambda p: p[0])]


def _board(key: str, scrape_jobs, tasks, hours_old: int, results: int,
           workers: int, verbose: bool) -> tuple[list[Job], str]:
    """Run one board's queries. Returns its postings and a status line."""
    cfg = SITES[key]
    site, label = cfg["jobspy"], cfg["label"]
    extra = {"fetch_description": True} if cfg.get("fetch_description") else {}
    planned = len(tasks)
    cap = cfg.get("max_queries")
    if cap and planned > cap:
        tasks = tasks[:cap]

    errors = _Errors()
    # JobSpy logs under its scraper's module, "jobspy.linkedin".
    logger = logging.getLogger(f"jobspy.{site.replace('_', '')}")
    level = logger.level

    def listen(record: logging.LogRecord) -> bool:
        """Count the record, and let only errors through to the terminal."""
        errors.handle(record)
        return record.levelno >= logging.ERROR

    # verbose=0 has JobSpy drop its warnings, unless the board's own logger asks for them.
    logger.setLevel(logging.WARNING)
    logger.addFilter(listen)

    def attempt(task) -> tuple[list[Job], bool, bool]:
        """(postings, whether the board refused, whether it logged any error)."""
        term, mkey, place = task
        if mkey == scan_config.NATIONWIDE:
            # Remote work has no place to search around; ask for remote
            # postings nationwide instead.
            where, hint = {"is_remote": True}, ""
            if key == "linkedin":
                # JobSpy cannot pass is_remote on to LinkedIn, so ask in words.
                term, where = f"{term} remote", {"location": "United States"}
        else:
            where, hint = {"location": place, "distance": RADIUS_MILES}, place
        before, refused_before = errors.count, errors.refusals
        try:
            df = scrape_jobs(site_name=[site], search_term=term,
                             results_wanted=results, hours_old=hours_old,
                             country_indeed="USA", description_format="markdown",
                             verbose=0, **where, **extra)
        except Exception as e:                          # noqa: BLE001
            if verbose:
                print(f"  ! {label}/{mkey}/{term}: {type(e).__name__}: {e}",
                      file=sys.stderr)
            errors.last = " ".join(f"{type(e).__name__}: {e}".split())
            if errors.REFUSAL.search(str(e)):
                errors.refusals += 1
            return [], errors.refusals > refused_before, True
        rows = [] if df is None or df.empty else [
            j for j in (to_job(r, site, hint) for _, r in df.iterrows()) if j]
        if key == "linkedin" and mkey == scan_config.NATIONWIDE:
            # A card names a city even for a remote role, and LinkedIn also
            # finds the word in on-site ones: go by what the posting states.
            for j in rows:
                if ("remote" not in j.location_raw.lower() and says_remote(j)
                        and not re.search(r"\bhybrid\b", j.description, re.I)):
                    j.location_raw = f"{j.location_raw}, Remote" if j.location_raw else "Remote"
                    j.is_remote = True
        if verbose:
            print(f"  {label:12} {mkey:12} {term:34} {len(rows):4}", file=sys.stderr)
        return rows, errors.refusals > refused_before, errors.count > before

    out: list[Job] = []
    done, failed, stopped = 0, 0, ""
    started = time.time()
    try:
        if not cfg["serial"]:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for result in pool.map(
                        lambda t: None if errors.refusals else attempt(t), tasks):
                    if result is None:      # not asked: the board had refused
                        stopped = "refused"
                        continue
                    rows, _, errored = result
                    out += rows
                    done += 1
                    failed += errored and not rows
        else:
            cooled, in_a_row = False, 0
            for i, task in enumerate(tasks):
                if i:
                    time.sleep(cfg["pause"])
                rows, refused, errored = attempt(task)
                found = rows
                if refused and not cooled:
                    cooled = True
                    time.sleep(COOL_OFF_SECONDS)
                    rows, refused, errored = attempt(task)
                    # search() keeps a posting's first copy: put those with text first.
                    found = sorted(found + rows, key=lambda j: not j.description)
                out += found
                if refused:
                    stopped = "refused"
                    break
                done += 1
                failed += errored and not rows
                in_a_row = in_a_row + 1 if errored and not rows else 0
                if in_a_row >= ERRORS_BEFORE_STOP:
                    stopped = "errors"
                    break
    finally:
        logger.removeFilter(listen)
        logger.setLevel(level)

    # Timed, because the slowest board sets the scan's pace and nothing else
    # would show which one that is.
    status = f"{label}: {done} of {planned} queries in {time.time() - started:.0f}s"
    if cap and planned > cap:
        status += f" (capped at {cap} per run)"
    if stopped == "refused":
        status += f"; stopped because {label} refused requests -- the next scan retries"
    elif stopped == "errors":
        status += (f"; stopped after {ERRORS_BEFORE_STOP} failed queries in a row "
                   f"({errors.last}) -- the next scan retries")
    elif failed:
        status += f"; {failed} failed ({errors.last})"
    return out, status


def search(clusters: set[str], locations: dict[str, list[str]] | None = None,
           max_days: int = 14, results_wanted: int | None = None,
           workers: int = 4, sites=("indeed",), verbose: bool = False,
           clusters_cfg: dict | None = None,
           status: dict | None = None) -> list[Job]:
    """Fetch across (search term x place) on each board in `sites`.

    Contract matches adzuna_source.search so fetch_jobs can absorb the result
    through the identical filter chain. Nothing here applies a filter of its
    own -- a source that pre-filtered would quietly widen or narrow the search
    outside the one place those rules are allowed to live.

    `results_wanted` overrides Indeed's rows per query (--jobspy-results). Each
    board's status line lands in `status`, keyed by board.
    """
    unknown = [s for s in sites if s not in SITES]
    if unknown:
        raise SystemExit(f"jobspy_source: unknown board(s) {', '.join(unknown)}; "
                         f"supported: {', '.join(SITES)}")
    try:
        from jobspy import scrape_jobs
    except ImportError as e:
        raise SystemExit(
            f"jobspy_source: python-jobspy is not installed ({e}). "
            "It needs Python 3.10+; see README.md for the install."
        ) from e

    if locations is None:
        locations = scan_config.search_locations(
            scan_config.load_yaml(scan_config.FILTERS_YAML))
    if clusters_cfg is None:
        clusters_cfg = scan_config.load_yaml(scan_config.CLUSTERS_YAML)
    terms = scan_config.cluster_terms(clusters_cfg)
    tasks = scan_config.plan_queries(clusters, terms, locations)
    hours_old = max(1, int(max_days) * 24)
    if not tasks:
        return []

    def run(key: str) -> tuple[str, list[Job], str]:
        cfg = SITES[key]
        board_tasks = _ranked(tasks, clusters, terms) if cfg.get("max_queries") else tasks
        results = results_wanted if (key == "indeed" and results_wanted) else cfg["results"]
        jobs, line = _board(key, scrape_jobs, board_tasks, hours_old, results,
                            workers, verbose)
        return key, jobs, line

    # Boards are independent hosts with their own limits, so each runs in its
    # own thread and the slow, paced ones overlap rather than queue.
    seen: dict[str, Job] = {}
    with ThreadPoolExecutor(max_workers=len(sites)) as pool:
        for key, jobs, line in pool.map(run, list(sites)):
            if status is not None:
                status[key] = line
            for j in jobs:
                # Same requisition across queries and metros -- keep the first,
                # which is the one whose metro query actually matched it.
                add_posting(seen, j)
    return list(seen.values())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clusters", required=True,
                    help="comma-separated cluster ids")
    ap.add_argument("--sites", default="indeed",
                    help=f"comma-separated boards: {', '.join(SITES)}")
    ap.add_argument("--metros", default="",
                    help="comma-separated metro keys (default: all in filters.yaml)")
    ap.add_argument("--remote", choices=scan_config.REMOTE_MODES,
                    help="override remote.mode from filters.yaml")
    ap.add_argument("--max-days", type=int, default=14)
    ap.add_argument("--limit", type=int, default=10,
                    help="how many to print")
    args = ap.parse_args()

    cl = {c.strip() for c in args.clusters.split(",") if c.strip()}
    me = {m.strip() for m in args.metros.split(",") if m.strip()} or None
    sites = [s.strip() for s in args.sites.split(",") if s.strip()]
    locations = scan_config.search_locations(
        scan_config.load_yaml(scan_config.FILTERS_YAML), only=me, mode=args.remote)
    status: dict = {}
    jobs = search(cl, locations=locations, max_days=args.max_days, sites=sites,
                  verbose=True, status=status)
    for line in status.values():
        print(line, file=sys.stderr)
    print(f"\n{len(jobs)} unique postings", file=sys.stderr)
    for j in jobs[:args.limit]:
        comp = f" ${j.comp_max:,}" if j.comp_max else ""
        print(f"  [{j.ats}] {j.company} - {j.title} ({j.location_raw}){comp} "
              f"[{len(j.description)} chars]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
