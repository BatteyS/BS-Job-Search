"""Stage 1 -- fetch, normalize, dedupe, and hard-filter job postings.

No LLM. Deterministic and cheap by design: this stage exists so Stage 2 (Claude
scoring) only ever sees postings that already cleared every mechanical filter.
See ARCHITECTURE.md.

ATS adapters live in scripts/ats_adapters.py -- adding a platform or a company
never requires touching this file.

Scale design (built for hundreds to low thousands of boards, not 40):
  * Two-phase fetch. Listings come back without descriptions, get filtered on
    title/location/age, and only survivors get a detail fetch. Pulling full
    content for every posting across 500 boards would move hundreds of MB a
    night to discard ~99% of it.
  * Per-host concurrency caps (in ats_adapters.HOST_LIMITS). All boards of one
    vendor share a host, so this -- not --workers -- prevents rate limiting.
  * Per-board isolation: one failing board never aborts a run. Three
    consecutive failures raise a stale_boards warning.
  * Batched SQLite writes in WAL mode.

Usage:
    python scripts/fetch_jobs.py --clusters <id>,<id>
    python scripts/fetch_jobs.py --all-clusters -v
    python scripts/fetch_jobs.py --all-clusters --ats workday --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jobspy_source  # noqa: E402  -- board settings only; JobSpy loads lazily
import scan_config  # noqa: E402
from fetch_posting import out_allowed  # noqa: E402
from ats_adapters import SUPPORTED, Job, fetch_detail, iso, list_board, places_hidden  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_print_lock = threading.Lock()


def log(msg: str, *, v: bool = True) -> None:
    if v:
        with _print_lock:
            print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ location

STATES = list(scan_config.STATE_NAMES)
STATE_RE = re.compile(r"\b(" + "|".join(STATES) + r")\b")
STATE_NAME_RE = re.compile(r"(?<![a-z])(" + "|".join(
    sorted(scan_config.STATE_CODES, key=len, reverse=True)) + r")(?![a-z])")
REMOTE_RE = re.compile(r"\b(remote|distributed|work from home|wfh|anywhere)\b", re.I)

# What every profile shares about place names: the metro library's city names,
# names that need a state to count, and words that put a place outside the US.
# A profile's filters.yaml adds to the last two.
PLACES = os.path.join(ROOT, "presets/metros.yaml")

# A posting open in several places lists them between these. Each place is
# judged on its own, so "London, UK; San Francisco, CA" is a San Francisco job.
PLACE_SEPARATOR = re.compile(r"\s*[|;\n]\s*")
# These separate places only where the whole reads as foreign and one part names its
# US state: "San Francisco, CA / London, UK", not "Worcester / Birmingham, UK".
LOOSE_SEPARATOR = re.compile(r"\s+(?:/|or)\s+")

# Words that put a place in the US: "Remote (US or Canada)", "New England".
US_RE = re.compile(r"(?<![a-z])(us|usa|u\.s\.(a\.)?|united states|new england)(?![a-z])",
                   re.I)

# State codes that postings also use for a country or province on the marker
# list: "Toronto, CA" is Canada, "Berlin, DE" Germany, "Pune, MH, IN" India,
# "Tel Aviv, IL" Israel, "Amsterdam, NH" Noord-Holland. Beside a marker they
# show nothing. Any other code does: "Vancouver, WA" and "Mexico, MO" are US
# towns.
SHARED_CODES = {"CA", "DE", "IN", "IL", "NH"}

# What can sit between a city and its state: "Concord, Middlesex County, MA".
COUNTY_RE = re.compile(r"\b(county|parish|borough)$", re.I)

# Counties named like a metro's city that lie elsewhere: Bellville, in Austin
# County, is near Houston. Most such counties do hold their city (Los Angeles,
# Dallas), so only these are left out.
COUNTY_AFTER = re.compile(r"\s+county\b", re.I)
COUNTIES_ELSEWHERE = {
    ("austin", "TX"), ("houston", "TX"), ("decatur", "GA"), ("fairfield", "OH"),
    ("franklin", "IN"), ("franklin", "TN"), ("hamilton", "IN"), ("mason", "KY"),
    ("shawnee", "KS"), ("frederick", "VA"),
}

PART_SEPARATOR = re.compile(r"\s*[,\-\u2013\u2014]\s*")
# "Portland ME", "Portland ME 04101 (hybrid)": a code with no comma counts only
# where the part ends, so "Boston OR Remote" names no state.
CODE_AFTER = re.compile(r"\s+(" + "|".join(STATES) + r")(?:\s+\d{5})?\s*(?:$|[(/)])")
# A part that names no town: "Hybrid - New York", "US, GA, Columbus".
NOT_A_TOWN = re.compile(
    REMOTE_RE.pattern + "|" + US_RE.pattern + r"|\d|\b(hybrid|on-?site|in-?person|site|office|"
    r"hq|headquarters|virtual|flexible|field|multiple|various|locations?|region|area|"
    r"corporate|store|full|part|time|"
    r"america|americas|amer|east coast|northeast)\b", re.I)
# New York is a city and a state. Beside one of these towns it is the state. Any
# other name before it ("Hudson Yards", "SF", "Contract") leaves it the city:
# a job kept by mistake costs a look, one dropped by mistake is never seen.
UPSTATE = {
    "albany", "amherst", "amsterdam", "auburn", "batavia", "binghamton", "buffalo", "canandaigua",
    "carmel", "cheektowaga", "cohoes", "corning", "cortland", "dunkirk", "elmira", "endicott",
    "fort drum", "geneva", "glens falls", "hornell", "ithaca", "jamestown", "johnson city",
    "kingston", "lackawanna", "latham", "lockport", "malta", "massena", "niagara falls",
    "ogdensburg", "olean", "oneida", "oneonta", "oswego", "painted post", "plattsburgh", "potsdam",
    "poughkeepsie", "rensselaer", "rochester", "saranac lake", "saratoga springs",
    "schenectady", "syracuse", "tonawanda", "troy", "utica", "watertown", "watervliet", "webster",
    "west point",
}


def load_places(path: str = PLACES) -> dict:
    try:
        return scan_config.load_yaml(path)
    except FileNotFoundError:
        return {}


def any_of(words) -> re.Pattern | None:
    """One pattern matching any of `words` whole, trying the longest first."""
    words = sorted(set(words), key=len, reverse=True)
    if not words:
        return None
    return re.compile(r"(?<![a-z])(" + "|".join(map(re.escape, words)) + r")(?![a-z])",
                      re.I)


def stated_states(place: str) -> set[str]:
    """The states a place names: codes as written ("Everett, WA" -- the word
    "or" is not Oregon) and names spelled out ("Aurora-Colorado-United States")."""
    return (set(STATE_RE.findall(place))
            | {scan_config.STATE_CODES[n] for n in STATE_NAME_RE.findall(place.lower())})


def names_us(place: str) -> bool:
    """Does a place say it is in the US?"""
    return bool(US_RE.search(place) or stated_states(place) - SHARED_CODES)


def own_state(place: str, end: int) -> str | None:
    """The state written right after the city that ends at `end`, past any
    county: "Carson City, NV", "Concord, Middlesex County, MA", "Portland ME",
    "Portland, Maine 04101", "Dublin-Ohio-United States of America". None when
    nothing says."""
    parts = PART_SEPARATOR.split(place[end:])
    if code := CODE_AFTER.match(parts[0]):
        return code.group(1)
    for part in parts[1:]:
        if COUNTY_RE.search(part):
            continue
        words = part.split()
        if words and words[0] in STATES:
            return words[0]
        name = STATE_NAME_RE.match(part.lower())
        if not name:
            return None
        # "Boston, New York (Hybrid)" may list two cities.
        end = r"\s*(?:$|\d)" if name[1] in ("new york", "washington") else r"\s*(?:$|[\d(/])"
        return scan_config.STATE_CODES[name[1]] if re.match(end, part[name.end():]) else None
    return None


def state_before(place: str, start: int, city: str) -> str | None:
    """The state written right before the `city` that starts at `start`: "US, GA,
    Columbus", "ME - Portland". Not one that ends another place ("Albany, NY,
    Chicago"). A name spelled out counts only behind the country, as "Texas,
    Chicago" is a list, and so does a code that also stands for a city ("NY,
    Boston"). The name of such a city never counts, except before a town of
    New York State."""
    *_, ahead, part, gap = ["", "", *PART_SEPARATOR.split(place[:start])]
    if gap or (ahead and not NOT_A_TOWN.search(ahead)):
        return None
    if part in STATES:
        listed = part in ("NY", "DC", "LA") and not US_RE.fullmatch(ahead)
        return None if listed and not (part == "NY" and city in UPSTATE) else part
    if not US_RE.search(ahead):
        return None
    if part.lower() in ("new york", "washington"):
        return "NY" if part.lower() == "new york" and city in UPSTATE else None
    return scan_config.STATE_CODES.get(part.lower())


class LocationResolver:
    """Free-text location -> metro key, or None to drop.

    Deliberately conservative. A posting whose metro cannot be established is
    dropped rather than guessed at: a wrong metro produces a digest entry the
    user would have to catch by reading, which defeats the point of the filter.

    Each place a posting lists is judged on its own. Non-US places go first,
    because "Cambridge" and "Boston" both exist in England. A city in what is
    left counts only if nothing contradicts it: a name that needs a state must
    have one its metro covers, a state written beside any city must be one its
    metro covers ("Lexington, KY" is not the one near Boston), a city inside a
    longer known name does not count ("Mesa" in "Costa Mesa"), and neither does
    a state's name beside its town ("Buffalo, New York").

    `only_metros` narrows the allowlist for one run (--metros). `mode` is
    remote.mode: `include` keeps remote postings beside metro ones, `exclude`
    drops any posting whose location reads as remote, `only` keeps nothing else.
    `places` replaces presets/metros.yaml, for tests.
    """

    def __init__(self, cfg: dict, only_metros=None, mode: str = "include",
                 places: dict | None = None):
        self.metros = cfg.get("metros") or {}
        self.remote_cfg = cfg.get("remote") or {}
        self.mode = mode
        lib = load_places() if places is None else places
        self.ambiguous = {s.lower() for s in (cfg.get("require_state_disambiguation") or [])
                          + (lib.get("ambiguous_cities") or [])}
        # Whole words only: "india" is not in "Indianapolis", nor "berlin" in
        # "Oberlin Road".
        self.non_us = any_of(s.lower() for s in (cfg.get("non_us_markers") or [])
                             + (lib.get("non_us_markers") or []))
        keep = set(only_metros) if only_metros else set(self.metros)
        self.where: dict[str, list[str]] = {}       # city -> metros that list it
        for key, m in self.metros.items():
            if key in keep:
                for c in (m.get("cities") or []) + (m.get("regions") or []):
                    self.where.setdefault(c.lower(), []).append(key)
        # Every name the library knows, too, so "Costa Mesa" reads as itself in
        # a profile whose metros list only "mesa".
        self.known: dict[str, set[str]] = {}        # every name -> its metros' states
        for m in [*self.metros.values(), *(lib.get("metros") or {}).values()]:
            for c in (m.get("cities") or []) + (m.get("regions") or []):
                self.known.setdefault(c.lower(), set()).update(m.get("states") or [])
        self.names = any_of(self.known) if self.where else None

    def foreign(self, place: str) -> bool:
        """Does this one place name a non-US marker, with nothing to say it is
        the US place of that name?"""
        if not self.non_us or not self.non_us.search(place):
            return False
        return not names_us(place)

    def split_loose(self, whole: str) -> list[str]:
        parts = LOOSE_SEPARATOR.split(whole)
        if self.foreign(whole) and any(stated_states(p) and not self.foreign(p) for p in parts):
            return parts
        return [whole]

    def is_the_state(self, place: str, start: int, end: int) -> bool:
        """Is the "New York" at start:end the state here? It is in "Buffalo, New
        York" and "US, New York, Buffalo", not in "Buffalo, New York, Boston" or
        "London, Amsterdam, New York", lists of cities."""
        if place[start:end].lower() != "new york":
            return False
        *_, town, gap = ["", *PART_SEPARATOR.split(place[:start])]
        rest, *after = PART_SEPARATOR.split(place[end:])
        if gap or (self.non_us and self.non_us.search(place[:start])):
            return False
        if US_RE.fullmatch(town):         # the state first
            return not rest and bool(after) and after[0].strip().lower() in UPSTATE
        if town.split("(")[-1].strip().lower() not in UPSTATE:
            return False
        if rest.strip(" )") and not re.match(r"\s*\(", rest) and not NOT_A_TOWN.search(rest):
            return False                  # "New York Metro"
        # A town behind it makes a list, unless that has a state of its own.
        return (not after or not after[0] or bool(NOT_A_TOWN.search(after[0]))
                or bool(after[1:] and stated_states(after[1])))

    def begins_a_list(self, place: str, own: str, start: int, end: int) -> bool:
        """Is `own`, the state behind the "New York" at start:end, a second place?
        It is in "New York, California (Hybrid)", not in "1100 New York Ave,
        Washington", "Buffalo, New York, Pennsylvania" or with a code ("New York, CA")."""
        ahead = PART_SEPARATOR.split(place[:start])
        return (own not in STATE_RE.findall(place)
                and not PART_SEPARATOR.split(place[end:])[0].strip()
                and not any((part or "").strip().lower() in UPSTATE for part in ahead))

    def resolve(self, raw: str) -> tuple[str | None, bool, int] | None:
        if not raw:
            return None
        places = [p for whole in PLACE_SEPARATOR.split(raw) if whole.strip()
                  for p in self.split_loose(whole)]
        us = [p for p in places if not self.foreign(p)]
        if not us:
            return None
        # Beside a non-US place, "Remote" counts only when the posting names
        # the US too: "Remote | London" is remote in London, where
        # "Remote | United States | Poland" is remote here.
        is_remote = (any(REMOTE_RE.search(p) for p in us)
                     and (len(us) == len(places) or any(names_us(p) for p in us)))
        if self.mode == "exclude" and is_remote:
            return None
        if self.mode == "only" and not is_remote:
            return None

        best: tuple[str, int] | None = None
        for place in us:
            stated = stated_states(place)
            for m in self.names.finditer(place) if self.names else ():
                city = m.group(1).lower()
                own = own_state(place, m.end())
                if own and city == "new york" and self.begins_a_list(place, own, *m.span(1)):
                    own = None
                if not own and self.is_the_state(place, *m.span(1)):
                    continue
                # "Georgia, New York" lists two states.
                if not own and city not in scan_config.STATE_CODES:
                    own = state_before(place, m.start(), city)
                county = COUNTY_AFTER.match(place, m.end())
                for metro in self.where.get(city, ()):
                    allowed = set(self.metros[metro].get("states") or [])
                    if city in self.ambiguous and not stated & allowed:
                        continue      # cannot disambiguate -> ignore this match
                    if own and own not in allowed:
                        continue      # its own state is outside this metro
                    if county and ({(city, s) for s in ([own] if own else allowed)}
                                   <= COUNTIES_ELSEWHERE):
                        continue
                    pen = int(self.metros[metro].get("penalty", 0))
                    if best is None or pen > best[1]:
                        best = (metro, pen)
        if best:
            return (best[0], is_remote, best[1])

        if is_remote:
            text = " | ".join(us).lower()
            if re.search(r"\b(emea|apac|europe|latam|global|international)\b", text):
                return None
            return (None, True, int(self.remote_cfg.get("penalty", -6)))
        return None


# ---------------------------------------------------------------------- comp

# One amount, or a range: "$95,000 - 140,000", "$95-120k", "$65/hr - $85/hr". The
# second number may leave out its $, and either may carry its unit.
_AMOUNT = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?:\s?(k)\b)?"
_UNIT = r"(?:\s*(?:USD\b|/\s*\w+|per\s+\w+|an?\s+(?:hour|year)\b))*"
MONEY_RE = re.compile(
    r"\$\s?" + _AMOUNT + r"(?:(" + _UNIT + r")\s*(?:-|\u2013|\u2014|\bto\b|\band\b)\s*"
    r"(?:USD\s*)?\$?\s?(?!401\s?\(?k)" + _AMOUNT + r")?", re.I)
HOURLY_AFTER = re.compile(
    r"[\s(]*(?:USD\s*)?(?:(?:/|per\b|an?\b)\s*(?:hour|hr|h)\b|hourly\b)", re.I)
HOURLY_BEFORE = re.compile(r"\bhourly\b[^.$\n]{0,40}$", re.I)
# Not the "Budget Analyst" whose pay it is, nor a "salary budget".
_BUDGET = (r"(?<!salary\s)(?<!pay\s)(?<!compensation\s)(?<!director\sof\s)(?<!hiring\s)"
           r"(?<!within\s)(?<!within\sour\s)(?<!management\sand\s)budgets?\b"
           r"(?!\s+for\s+(?:this|the)\s+(?:role|position|job|hire)\b)"
           r"(?![\s/]+(?:(?:[\w/]+,?|&)\s+){0,3}?(?:analyst|manager|officer|director|specialist|"
           r"coordinator|administrator|supervisor|accountant|examiner|technician|assistant|"
           r"lead|associate|consultant|clerk|planner)\b)")
# Money that is not the pay: a "$20,000 sign-on bonus" read as a salary dropped
# good jobs. Also a rate by the day, week or month, which nothing here converts.
_EXTRA = (r"(?:bonus(?:es)?|sign(?:ing)?[\s-]?on|signing|relocation|stipend|allowance|"
          r"reimbursement|differential|premium|overtime|on[\s-]call|additional|extra|"
          r"commissions?|incentives?|equity|rsus?|stock|retention|referral|tuition|"
          r"insurance|401\s?\(?k\)?|match(?:ing)?|loan\s+(?:repayment|forgiveness)|"
          r"adoption|fertility|assistance(?!\s+program)|" + _BUDGET + r")")
# On the same line only, and not "Bonus: 10%" or "bonus eligible" after a salary.
EXTRA_AFTER = re.compile(
    _UNIT + r"(?:[^\S\n]+(?!(?:plus|and|or|with|base|salary|annual(?:ly)?\s+salary|depending)\b)"
    r"[\w-]+){0,3}?[^\S\n]+(?:" + _EXTRA + r"|minimum\s+wage)\b(?!\s*:|[\s-]+eligible)", re.I)
# A figure right after its own label is the salary, whatever is named behind it.
SALARY_LABEL = re.compile(r"\b(?:salary|base\s+pay|pay\s+range)(?:\s+range)?[\s:]*$", re.I)
# The next label of a pay block set on one line: "$140,000 Sign-On Bonus: $5,000".
LABEL_AFTER = re.compile(r"(?i:" + _UNIT + r")\s+[A-Z][\w-]*(?:[^\S\n]+[\w-]+){0,3}\s*:")
EXTRA_BEFORE = re.compile(
    r"\b" + _EXTRA + r"(?:[\s:(\u2013-]+(?:of|up|to|is|worth|assistance|package|program|"
    r"amount|payment|pay|rate|an?|over))*[\s:(\u2013-]*$", re.I)
OTHER_RATE = re.compile(
    r"\s*(?:USD\s*)?(?:/|per\b|an?\b|each\b|every\b)\s*(?:day|shift|visit|week|wk|month|mo)\b",
    re.I)
HOURS_A_YEAR = 2080
SALARY_CTX = re.compile(
    r"(salary|compensation|base pay|base salary|pay range|pay band|annual|"
    r"total cash|target cash|hiring range)", re.I)
# What an hourly figure needs near it, more loosely than a yearly one.
PAY_WORD = re.compile(
    SALARY_CTX.pattern + r"|\b(?:pay|pays|paying|wages?|hourly|rate|earn(?:s|ings)?|"
    r"paid(?!\s+(?:time|holidays?|vacations?|leave|parental|sick|family|training)))\b", re.I)
# Money that is a cost paid back, a legal minimum, a price or a budget, in the figure's sentence.
NOT_PAY_BEFORE = re.compile(
    r"\b(?:" + _BUDGET + r"|minimum\s+wage(?:\s+rate)?|reimburs\w*|bill(?:ed|ing)(?:\s+rate)?|"
    r"charge[sd]?)\b", re.I)
NOT_PAY_AFTER = re.compile(
    _UNIT + r"\s+(?:(?:is|are|will\s+be)\s+reimbursed|(?:for|towards?)\s+(?:\w+\s+){0,2}?"
    r"(?:child\s?care|day\s?care|parking|mileage|travel|tutoring|lessons|classes|courses))\b",
    re.I)
SENTENCE_END = re.compile(r"[.!?;](?=\s)|\n")


def one_space(text: str) -> str:
    """Runs of blanks as one, keeping line ends: the patterns below take
    minutes on a posting padded with thousands of them."""
    return re.sub(r"\s{2,}", lambda m: "\n" if "\n" in m.group() else " ", text)


def _money(number: str, k: str | None) -> float:
    return float(number.replace(",", "")) * (1000 if k else 1)


def _other_money(before: str, after: str) -> bool:
    """Whether the figure between these two texts is money other than the pay."""
    if EXTRA_BEFORE.search(before) or OTHER_RATE.match(after) or NOT_PAY_AFTER.match(after):
        return True
    if (EXTRA_AFTER.match(after) and not LABEL_AFTER.match(after)
            and not SALARY_LABEL.search(before)):
        return True
    sentence = SENTENCE_END.split(before)[-1]
    other = [m.end() for m in NOT_PAY_BEFORE.finditer(sentence)]
    # "Mileage is reimbursed and the pay is $30/hour": the later word decides.
    return bool(other) and not PAY_WORD.search(sentence, other[-1])


def _hourly_pay(before: str, after: str) -> bool:
    """Whether an hourly figure reads as the pay: a word about pay leads up to it
    or ends its sentence, or it has a line to itself."""
    unit = HOURLY_AFTER.match(after)
    rest = SENTENCE_END.split(after[unit.end():] if unit else after)[0]
    alone = not re.search(r"\w", before.split("\n")[-1] + rest)
    return alone or bool(PAY_WORD.search(before) or PAY_WORD.search(rest))


def parse_comp(text: str, min_hourly: int) -> tuple[int | None, int | None]:
    """Best-effort disclosed range, a year. Conservative: unsure -> (None, None).

    A false 'below floor' reading silently drops a good job, so a figure counts
    only near a word about pay, and an hourly one only when it says so. A small
    figure with no unit ("Pay range: $65 - $85") counts as not stated.
    """
    if not text:
        return (None, None)
    text = one_space(text)
    near = [(m.start() - 120, m.end() + 220) for m in SALARY_CTX.finditer(text)]
    vals: list[float] = []
    pos = 0
    while m := MONEY_RE.search(text, pos):
        pay = [_money(m.group(1), m.group(2))]
        end = m.end(2) if m.group(2) else m.end(1)
        hourly = False
        if m.group(4):
            low, high = pay[0], _money(m.group(4), m.group(5))
            if low < 1000 and m.group(5) and not m.group(2) and not m.group(3):
                low *= 1000                         # "$95-120k"
            elif m.group(2) and not m.group(5) and low <= high * 1000 and high < 1000:
                high *= 1000                        # "$95k - 120"
            # Anything else that runs downhill or jumps scale is no range:
            # "$95,000 - 10 weeks off", "$150,000 and $20,000 sign-on".
            if low <= high and (low < 1000) == (high < 1000):
                pay, end = [low, high], m.end()
                hourly = bool(HOURLY_AFTER.match(m.group(3)))
        pos = end
        before, after = text[max(0, m.start() - 120): m.start()], text[end: end + 80]
        if _other_money(before, after):
            continue
        if pay[0] < 1000:
            if ((hourly or HOURLY_AFTER.match(after) or HOURLY_BEFORE.search(before))
                    and _hourly_pay(before, after)):
                vals += [v * HOURS_A_YEAR for v in pay if v >= min_hourly]
        elif any(a <= m.start() <= b for a, b in near):
            vals += [v for v in pay if 20_000 <= v <= 1_500_000]
    return (int(min(vals)), int(max(vals))) if vals else (None, None)


# A description shorter than this cannot be judged: no requirements section, no
# stated years, nothing to gate on. Adzuna's snippets run about 539 characters.
THIN_DESCRIPTION = 1200


def too_old(posted_at: str | None, cutoff) -> bool:
    """Is this posting older than the cutoff?

    Sources disagree about timezones: Adzuna sends a trailing Z, USAJOBS sends
    none at all, and Workday sends a relative string until its detail fetch
    corrects it. A naive value compared against an aware cutoff raises
    TypeError, so UTC is assumed when the source omits the offset. An
    unparseable date is kept rather than dropped -- losing a live posting to a
    date format is worse than scoring one that is slightly stale.
    """
    if not posted_at:
        return False
    try:
        posted = datetime.fromisoformat(str(posted_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=timezone.utc)
    return posted < cutoff


# --------------------------------------------------------------- experience

# The single biggest reason a surfaced role gets skipped. On the first digest
# this was tuned against, 10 of 16 skips were "the first qualification demands
# more years than I have". Stage 1 never read the requirements section, so each
# of those roles cost the user a read.
YOE_PATTERNS = [
    # "5+ years of experience", "3-5 years' relevant experience"
    re.compile(r"(?<![\d.,])(\d{1,2})(?!\d)\s*\+?\s*(?:to|-|\u2013)?\s*\d{0,2}\s*years?['\u2019]?\s+"
               r"(?:of\s+)?(?:\w+[\s,]+){0,3}?experience", re.I),
    # "8+ years of mechanical commissioning" -- the requirement is often stated
    # against a discipline, not the word "experience". This is the form that
    # made two roles unreadable on the first pass.
    re.compile(r"(?<![\d.,])(\d{1,2})\s*\+\s*years?\s+(?:of|in|with|as)\b", re.I),
    re.compile(r"minimum\s+of\s+(\d{1,2})\s*\+?\s*years?", re.I),
    re.compile(r"at\s+least\s+(\d{1,2})\s*\+?\s*years?", re.I),
    re.compile(r"(?<![\d.,])(\d{1,2})\s*\+?\s*years?\s+(?:of\s+)?(?:relevant|professional|"
               r"industry|related|progressive)\b", re.I),
]
# "5+ yrs.", "8 or more yrs". Not the full stop of "Must be 18 yrs. Experience ...".
YRS = re.compile(r"((?:\d\)?\s*\+?|\bor\s+more)\s*)yrs?\b(?:\.(?!\s+(?-i:[A-Z])))?", re.I)
# "Eight (8) years" and "8 or more years", which the patterns read as "8 years"
# and "8+ years".
NUMBER_TWICE = re.compile(
    r"\b(?:(?:twenty[\s-]?)?(?:one|two|three|four|five|six|seven|eight|nine)|ten|eleven|twelve|"
    r"(?:thir|four|fif|six|seven|eigh|nine)teen|twenty)\s*\(\s*(\d{1,2})\s*\)", re.I)
OR_MORE = re.compile(r"(?<![\d.,])(\d{1,2})\s+or\s+more\s+(?=years?\b)", re.I)
# "3-5+ years" asks for 3, so a range is read as its lower end.
YEARS_RANGE = re.compile(r"(?<![\d.,])(\d{1,2})\s*\+?\s*(?:-|\u2013|\u2014|\bto\b)\s*\d{1,2}"
                         r"(?=\s*\+?\s*years?\b)", re.I)
# "Must be at least 18 years of age" is a legal age, not experience.
AGE = re.compile(r"\bmust\s+be\s+(?:at\s+least\s+|over\s+|a\s+minimum\s+of\s+)?\d{1,2}\s*\+?\s*"
                 r"years?\b(?!\s+(?:of\s+)?experience)|"
                 r"\d{1,2}\)?\s*\+?\s*years?['\u2019]?\s+(?:of\s+age|in\s+age|old|"
                 r"(?:or|and)\s+(?:older|over))\b", re.I)
# A company's own history: "Acme has 20 years of experience", "backed by 20
# years of experience", "With 20 years of experience, we ...". Not "the ideal
# candidate has 8 years" or a bullet "Have 8 years", which are requirements.
_YEARS_LEAD = (r"\s+(?:(?:a|an|the|our|over|more\s+than|nearly|almost|some|about|combined|"
               r"collective|total|of)\s+)*$")
HISTORY_BEFORE = re.compile(
    r"(?:\w\s+(?:has|have|had|brings?|boasts?|offers?|combines)|\b(?:we\u2019ve|we've)|"
    r"\b(?:backed\s+by|built\s+on|drawing\s+on|founded\s+on|combined|collective))"
    + _YEARS_LEAD, re.I)
# "Acme is a leader with 20 years", "we are a team with". Not "Leader with 10
# years" or "seeking a leader with", nor where the sentence goes on "required",
# nor "join our team with 5 years", which is asked of the one who joins.
HISTORY_FIRM = re.compile(
    r"(?:(?:\b(?:is|are)|^\W*as|\bwe['\u2019]re|,)\s+(?:a|an|the|our)|"
    r"\bjoin\s+an?(?!.*\b(?:leader|team)\s+with))\s+"
    r"(?:[\w'\u2019-]+\s+){0,4}?(leader|firm|company|team|provider)\s+with" + _YEARS_LEAD, re.I)
# A leader, team or provider in such a sentence is the one to be hired.
HIRING = re.compile(
    r"\b(?:looking|seeking|seeks|searching|hiring|needs|role|position|director|vp|president|"
    r"controller|supervisor|coordinator|specialist|officer|accountant|technician|architect|"
    r"lead|head|chief|principal|c[efot]o|our\s+next|experience|background|track\s+record|"
    r"served|worked|employed|licensed|"
    r"(?:join|serve|work|act)\b[^,]*\bas)\b", re.I)
DEMAND_AFTER = re.compile(r"[^.;\n]*\b(?:required|preferred|needed|a\s+must)\b", re.I)
# "Bachelor's degree and have 10+ years": a list of demands, unless "we" is in it.
DEMAND_BEFORE = re.compile(r"\b(?:and|or|to)\s+(?:have|bring|offer)\s+(?:\w+\s+)*$", re.I)
APPLICANT = re.compile(r"\b(?:you|candidates?|applicants?|who|someone|person|individuals?|"
                       r"hire|must|should|ideal(?:ly)?|successful|require[sd]?|need|"
                       r"degree|bachelor|master|diploma|minimum|qualifications?|"
                       r"engineers?|managers?|nurses?|analysts?)\b", re.I)
HISTORY_WITH = re.compile(r"^\W*with\s+(?:over\s+|more\s+than\s+|nearly\s+|almost\s+)?$", re.I)
# A company's name is told from a skill ("in Java, Kubernetes") by its verb.
HISTORY_WITH_AFTER = re.compile(
    r"[^.;\n]{0,60}?experience[^.;,\n]{0,60},\s*(?:we\b|our\b(?!\s+(?:ideal|next|new)\b)|"
    r"(?!You\b|Candidates?\b|Applicants?\b)[A-Z]\S*(?:\s+(?:&|and|of|[A-Z]\S*)){0,4}\s+"
    r"(?:is|are|has|have|was|builds|provides|delivers|helps|designs|offers|serves|leads|makes|"
    r"develops|creates|supports|operates|brings|specializes|combines|works|partners|manages|"
    r"owns|powers|knows|understands|continues|remains)\b)")
# "20+ years in business" and the like, only where the phrase ends: "10+ years of
# operations experience" and "in business, finance or a related field" are demands.
HISTORY_AFTER = re.compile(
    r"\s*\+?\s*years?\s+(?:"
    r"(?:in\s+business|of\s+(?:history|innovation|excellence|service|growth|operations?))"
    r"(?:\s+and\s+(?:history|innovation|excellence|service|growth))?"
    r"(?=\s*(?:[.;:!?)\n]|$|,(?![^.;\n]{0,80}\b(?:or|experience|fields?|related)\b)))|"
    r"of\s+(?:history|innovation|excellence)\s+(?:in|for|across|behind)\b"
    r"(?![^.;\n]{0,80}\bexperience\b))", re.I)
DEMANDED = re.compile(r"\b(?:at\s+least|minimum(?:\s+of)?|must\s+have|requires?|you\s+have)\s*$",
                      re.I)


def _company_history(text: str, start: int, end: int) -> bool:
    """Whether the number at start:end counts the company's years, not the user's."""
    before = re.split(r"[.!?;:\n\u2022]", text[max(0, start - 200): start])[-1]
    after = text[end: end + 160]
    demand = (APPLICANT.search(before)
              or re.match(r"\s*\+?\s*years?\s+of\s+education\b", after, re.I)
              or (DEMAND_BEFORE.search(before) and not re.search(r"\bwe\b", before, re.I)))
    firm = HISTORY_FIRM.search(before)
    if firm and firm.group(1).lower() not in ("firm", "company") and (
            HIRING.search(before) or re.match(r"[^.;\n]*,\s*you\b", after, re.I)):
        firm = None
    return bool((HISTORY_AFTER.match(after) and not DEMANDED.search(before))
                or (HISTORY_BEFORE.search(before) and not demand)
                or (firm and not demand and not DEMAND_AFTER.match(after))
                or (HISTORY_WITH.search(before) and HISTORY_WITH_AFTER.match(after)))


def parse_years_required(text: str) -> tuple[int | None, int | None]:
    """Lowest and highest stated experience minimums, or (None, None).

    Deliberately lenient: postings often list a hard minimum and a softer
    "preferred" one, and the LOWEST is the number worth gating on. Reading the
    highest would drop roles whose real bar the user clears. Unknown is never a
    drop -- Adzuna returns ~540-char snippets that rarely contain the
    requirements at all. A legal age and a company's own history are no
    requirement.
    """
    if not text:
        return (None, None)
    text = YRS.sub(r"\1years", one_space(text))
    text = OR_MORE.sub(r"\1+ ", NUMBER_TWICE.sub(r"\1", text))
    text = AGE.sub(" ", YEARS_RANGE.sub(r"\1", text))
    vals: list[int] = []
    for pat in YOE_PATTERNS:
        for m in pat.finditer(text):
            try:
                n = int(m.group(1))
            except (TypeError, ValueError):
                continue
            # >25 is company boilerplate ("40 years in business").
            if n <= 25 and not _company_history(text, *m.span(1)):
                vals.append(n)
    return (min(vals), max(vals)) if vals else (None, None)


# A recruiter posting for an employer it does not name. blocklist_staffing
# matches company names, and a specialist recruiter is not on it: one like
# "Harborline Talent" reaches the digest as if it were the employer, with "We're
# partnering with a well-funded startup". Flagged, not dropped -- the role behind
# it can be real and worth it.
# Recruiters say so in their opening lines; an employer's own "we're working
# with a utility" usually comes later, so only the opening is read.
RECRUITER = re.compile(
    r"\b(?:on behalf of (?:our|a|an) client|"
    r"our client(?:'s|’s)? (?:is|has|seeks|needs|wants)\b|"
    r"we(?:'|’)?re (?:partnering|working) with (?:a|an|one)\b|"
    r"we are (?:partnering|working) with (?:a|an|one)\b|"
    r"confidential (?:client|company|employer))", re.I)
RECRUITER_OPENING_CHARS = 600


def posted_by_recruiter(text: str) -> bool:
    """Whether a posting reads as a recruiter's, for an employer it does not name."""
    return bool(text and RECRUITER.search(text[:RECRUITER_OPENING_CHARS]))


# ------------------------------------------------------------------ clusters


PRESETS = os.path.join(ROOT, "presets/title_excludes.yaml")


def preset_patterns(names, path: str = PRESETS) -> list[tuple[str, str]]:
    """(preset name, regex) for each title preset a profile names.

    Presets are shared, ready-made exclusions -- a career stage, or a job type
    like sales -- so a profile can say `presets: [mid_career, no_sales]` rather
    than carry the regexes itself. An unknown name stops the run: a typo would
    otherwise drop nothing and look like a working filter.
    """
    if not names:
        return []
    lib = yaml.safe_load(open(path, encoding="utf-8")) or {}
    known = sorted(k for k, v in lib.items() if isinstance(v, dict))
    unknown = [n for n in names if n not in known]
    if unknown:
        raise SystemExit(f"unknown title preset(s): {', '.join(unknown)}\n"
                         f"available: {', '.join(known)}")
    return [(n, p) for n in names for p in (lib[n].get("patterns") or [])]


class ClusterMatcher:
    def __init__(self, cfg: dict):
        g = cfg.get("global") or {}
        # Each exclude keeps the label of where it came from, so --preview can
        # say which preset or pattern dropped a title.
        labelled = ([(f"preset {n}", p) for n, p in preset_patterns(g.get("presets"))]
                    + [("global", p) for p in g.get("exclude") or []])
        self.global_ex = [(label, p, re.compile(p, re.I)) for label, p in labelled]
        self.clusters = [{
            "id": c["id"],
            "inc": [re.compile(p, re.I) for p in c.get("include") or []],
            "exc": [(p, re.compile(p, re.I)) for p in c.get("exclude") or []],
        } for c in cfg["clusters"]]

    def match(self, title: str, active: set[str]) -> list[str]:
        if any(r.search(title) for _, _, r in self.global_ex):
            return []
        return [c["id"] for c in self.clusters
                if c["id"] in active
                and not any(r.search(title) for _, r in c["exc"])
                and any(r.search(title) for r in c["inc"])]

    def explain(self, title: str, active: set[str]) -> dict[str, tuple[str, str] | None]:
        """Per active cluster whose include patterns match the title: None if
        the title gets through, or (where, pattern) for the exclude that drops
        it. Clusters whose includes do not match are left out."""
        dropped_by = next(((label, p) for label, p, r in self.global_ex
                           if r.search(title)), None)
        out: dict[str, tuple[str, str] | None] = {}
        for c in self.clusters:
            if c["id"] not in active or not any(r.search(title) for r in c["inc"]):
                continue
            if dropped_by:
                out[c["id"]] = dropped_by
                continue
            hit = next((p for p, r in c["exc"] if r.search(title)), None)
            out[c["id"]] = ("cluster", hit) if hit else None
        return out


class TitlePreview:
    """--preview: what each cluster's title patterns let through, and what
    they drop, among postings in the profile's metros. Nothing is written.

    Tuning a cluster used to mean writing a regex and reading a digest a
    minute later. This shows the effect directly, including the near misses
    -- titles an include pattern wanted that an exclude then dropped -- which
    is where a filter that is too tight shows up.
    """

    def __init__(self, matcher: ClusterMatcher, locres: LocationResolver,
                 active: set[str], show: int):
        self.matcher, self.locres, self.active, self.show = matcher, locres, active, show
        self.kept: dict[str, dict] = {c: {} for c in active}
        self.dropped: dict[str, dict] = {c: {} for c in active}
        self.in_area = self.out_of_area = 0

    def consider(self, j: Job) -> None:
        if self.locres.resolve(j.location_raw) is None:
            self.out_of_area += 1
            return
        self.in_area += 1
        for cid, why in self.matcher.explain(j.title, self.active).items():
            key = (j.title.strip(), j.company)
            if why is None:
                self.kept[cid][key] = j
            else:
                self.dropped[cid].setdefault(why, {})[key] = j

    def report(self) -> None:
        import random
        log("")
        log(f"PREVIEW -- {self.in_area} postings in the profile's metros "
            f"({self.out_of_area} elsewhere, not shown). Nothing was written.")
        for cid in sorted(self.active):
            kept = sorted(self.kept[cid])
            log("")
            log(f"{cid}: {len(kept)} distinct titles get through")
            sample = list(kept)
            random.Random(0).shuffle(sample)
            for title, company in sorted(sample[: self.show]):
                log(f"  + {title}  [{company}]")
            drops = sorted(self.dropped[cid].items(), key=lambda kv: -len(kv[1]))
            if drops:
                total = sum(len(v) for _, v in drops)
                log(f"  just missed: {total} titles matched an include pattern, "
                    "then an exclude dropped them")
                for (where, pattern), titles in drops[:8]:
                    eg = "; ".join(t for t, _ in sorted(titles)[:2])
                    log(f"    {len(titles):5}  {where:22} {pattern}")
                    log(f"           e.g. {eg}")
                if len(drops) > 8:
                    log(f"    ... and {len(drops) - 8} more patterns")


# Sources with no company curation behind them. A board in companies.yaml was
# put there because the employer is relevant; an aggregator hands back whoever
# happens to match the words.
UNCURATED_SOURCES = frozenset({"adzuna"}) | jobspy_source.SCRAPED_ATS


class DomainGate:
    """Extra precision check for clusters that lean on the curated board list.

    A cluster can cast a wide title net on purpose -- "Manufacturing Engineer"
    is a solar role when the board it came from belongs to a solar company. An
    aggregator voids that assumption entirely: the 2026-08-19 Indeed probe matched
    a chip maker's "Server Postsilicon Project Engineer" and a device maker's
    "User Interaction Test Engineer" through exactly those patterns, 34 of 104
    survivors in all.

    Gating on the title alone would overcorrect -- a mining company's "Manufacturing
    Engineer" and a car maker's "Mechanical Engineer, Infrastructure" can both be
    wanted and neither title carries a domain word. So the gate reads the
    description too, which only works because Indeed returns the whole posting
    and phase C has already enriched the thin ones by the time this runs.

    A single match is enough, deliberately. Requiring several was measured and
    is worse: legitimate roles named their domain exactly once as often
    as noise did, so a higher bar cost recall and bought no precision. The
    vocabulary in `aggregator_gate` carries the discrimination instead; the
    README, under the table of profile files, shows how to write one.

    A cluster with no `aggregator_gate` is unaffected, as are all curated
    sources.
    """

    def __init__(self, cfg: dict):
        self.gates = {
            c["id"]: [re.compile(p, re.I) for p in (c.get("aggregator_gate") or [])]
            for c in cfg["clusters"]
        }

    def keep(self, cluster_id: str, ats: str, title: str, description: str) -> bool:
        if ats not in UNCURATED_SOURCES:
            return True
        pats = self.gates.get(cluster_id)
        if not pats:
            return True
        blob = f"{title}\n{description[:8000]}"
        return any(p.search(blob) for p in pats)


# Which copy of a duplicate requisition to keep. Higher wins. The text is what
# is being ranked: scoring quality follows the description, and the experience
# gate cannot run at all on a snippet. Company boards and USAJOBS return whole
# postings; Indeed does too (median 6,436 chars on the probe); Adzuna returns
# ~539 characters and is always the copy to discard.
#
# This replaced a binary "prefer anything over Adzuna" rule, which was fine
# with one aggregator and ambiguous with two. The other scraped boards rank
# with Indeed; ties break on description length.
SOURCE_RANK = {"adzuna": 0, "indeed": 2, "linkedin": 2, "glassdoor": 2,
               "zip_recruiter": 2, "usajobs": 3}
DEFAULT_SOURCE_RANK = 4          # a company's own board


# Every source fetch_jobs can read, by the name filters.yaml `sources` uses.
# The scraped boards are jobspy_source.SITES.
SOURCES = ("boards", "adzuna", "usajobs", *jobspy_source.SITES)


def chosen_sources(filt: dict, args) -> tuple[set[str], str]:
    """Which sources run: --sources if given, else filters.yaml `sources`.

    A profile without a `sources` block reads the company boards only, which
    is what a run without flags always did.
    """
    if args.sources:
        chosen = {s.strip() for s in args.sources.split(",") if s.strip()}
        origin = "--sources"
    elif filt.get("sources") is not None:
        cfg = filt.get("sources") or {}
        unknown = sorted(set(cfg) - set(SOURCES))
        if unknown:
            raise SystemExit(f"filters.yaml sources: unknown {', '.join(unknown)}\n"
                             f"known: {', '.join(SOURCES)}")
        chosen = {k for k, on in cfg.items() if on}
        origin = "filters.yaml"
    else:
        chosen, origin = {"boards"}, "default"
    unknown = sorted(chosen - set(SOURCES))
    if unknown:
        raise SystemExit(f"unknown source(s) {', '.join(unknown)}; "
                         f"known: {', '.join(SOURCES)}")
    return chosen, origin


def source_rank(ats: str) -> int:
    return SOURCE_RANK.get(ats, DEFAULT_SOURCE_RANK)


def prescore(j: Job, years: int | None = None) -> float:
    """Cheap mechanical promise score. Used for ONE thing: deciding what to
    drop when the candidate cap binds.

    `years` is the user's own experience, `experience.years` in filters.yaml.
    Without it the experience signal is neutral for every candidate.

    This is emphatically **not** a fit score and must never be used as one.
    Fit is the scorer's judgment against the rubric in profile.md, which
    nothing here can approximate, and mechanical ranking is known to sort
    unreachable prestige roles to the top. Every candidate that survives the
    cap is still scored in full by Stage 2.

    Until Indeed was added the cap never bound at all: the 2026-08-17 run
    produced 284 candidates against a cap of 500 and clipped nothing, so
    trimming order was moot. With the cap live, the previous rule -- newest
    first within each metro -- would drop good roles in favour of recent ones,
    which is arbitrary with respect to anything the user cares about.

    So the signals are only the ones already extracted, and all of them are
    about how well the candidate can be *scored*, not how good it is:
    """
    s = 0.0
    # Text is the scoring input. A snippet scores worse than a full posting
    # regardless of the underlying role.
    s += min(len(j.description), 6000) / 6000 * 3.0
    # A stated minimum the user clears, versus one they do not. Unknown sits
    # between the two -- absence of evidence, not evidence of a bad fit.
    if j.yoe_min is None or years is None:
        s += 1.0
    elif j.yoe_min <= years:
        s += 3.0
    elif j.yoe_min == years + 1:
        s += 2.0
    elif j.yoe_min == years + 2:
        s += 1.0
    # Disclosed comp above the floor is one less unknown.
    if j.comp_max is not None:
        s += 1.0
    # Prefer the copy whose text we trust, same ordering as dedupe.
    s += source_rank(j.ats) * 0.5
    # Matching several clusters means several routes to relevance.
    s += min(len(j.clusters), 3) * 0.5
    return s


# ------------------------------------------------------------------ storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  uid TEXT PRIMARY KEY, ats TEXT, company TEXT, token TEXT, job_id TEXT,
  title TEXT, location_raw TEXT, metro TEXT, is_remote INT, loc_penalty INT,
  url TEXT, posted_at TEXT, first_seen TEXT, last_seen TEXT,
  clusters TEXT, comp_min INT, comp_max INT, status TEXT
);
CREATE TABLE IF NOT EXISTS boards (
  ats TEXT, token TEXT, company TEXT, last_run TEXT, last_ok TEXT,
  consecutive_failures INT DEFAULT 0, consecutive_empty INT DEFAULT 0,
  PRIMARY KEY (ats, token)
);
"""

# A board that reads fine but lists nothing, run after run, has usually moved:
# on 2026-11-02 eight employers with open roles read empty, and only unreadable boards were flagged.
EMPTY_RUNS_BEFORE_WARNING = 3


def title_key(company: str, title: str, metro: str | None) -> tuple:
    """What makes two postings the same job to a reader of the digest."""
    # "C++ Engineer" and "C# Engineer" are two jobs.
    title = title.lower().replace("+", " plus ").replace("#", " sharp ")
    return (company.lower(), re.sub(r"\W+", " ", title).strip(), metro)


def mark_old_copies(con: sqlite3.Connection) -> None:
    """Once per database: tell copies of an offered job from jobs that were cut.

    A job counts as seen by its status: `candidate` was offered, `duplicate` is
    a copy of one that was, `filtered` was cut and is judged again. Databases
    from before `duplicate` existed call copies `filtered` too, and those would
    all come back as if they were new.
    """
    if con.execute("PRAGMA user_version").fetchone()[0] >= 1:
        return
    offered = {title_key(*r) for r in con.execute(
        "SELECT company, title, metro FROM jobs WHERE status = 'candidate'")}
    copies = [(uid,) for uid, *job in con.execute(
        "SELECT uid, company, title, metro FROM jobs WHERE status = 'filtered'")
        if title_key(*job) in offered]
    con.executemany("UPDATE jobs SET status = 'duplicate' WHERE uid = ?", copies)
    con.execute("PRAGMA user_version = 1")
    con.commit()


def open_db(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(SCHEMA)
    # Databases made before consecutive_empty existed.
    if "consecutive_empty" not in {r[1] for r in con.execute("PRAGMA table_info(boards)")}:
        con.execute("ALTER TABLE boards ADD COLUMN consecutive_empty INT DEFAULT 0")
    mark_old_copies(con)
    return con


# ----------------------------------------------------------------- pipeline


@dataclass
class Stats:
    boards_ok: int = 0
    boards_failed: int = 0
    boards_empty: int = 0
    raw: int = 0
    seen_before: int = 0
    cut_title: int = 0
    cut_location: int = 0
    cut_age: int = 0
    cut_comp: int = 0
    detail_fetches: int = 0
    candidates: int = 0
    duplicates: int = 0
    adzuna_raw: int = 0
    usajobs_raw: int = 0
    jobspy_raw: int = 0
    cut_staffing: int = 0
    cut_blocked: int = 0
    cut_domain: int = 0
    cut_experience: int = 0
    enriched: int = 0
    cut_dead: int = 0
    clipped: int = 0


def load_companies(path: str) -> list[dict]:
    """Every board in the companies file. No file yet means no boards: a new
    profile may have no employers whose boards can be read, and the other
    sources still run."""
    if not os.path.exists(path):
        log(f"no {os.path.relpath(path, ROOT)} yet, so no company boards; "
            "add employers with scripts/detect_ats.py")
        return []
    d = yaml.safe_load(open(path, encoding="utf-8")) or {}
    out = list(d.get("companies") or []) + list(d.get("manual") or [])
    return [c for c in out if c.get("ats")]


def board_key(c: dict) -> str:
    if c["ats"] == "workday" and c.get("site"):      # one tenant can have several
        return f"{c.get('tenant')}/{c['site']}"
    return c.get("token") or c.get("tenant") or c.get("base") or c["name"]


def new_list(folder: str, dry_run: bool):
    """The path and open file for this run's candidates.

    Never an existing list: an earlier scan of the same day may hold jobs nobody
    has scored, and no later scan offers them again. The second list of a day is
    candidates-DATE-2.json. A dry run marks nothing as seen, so it has a file of
    its own, which the next dry run replaces.
    """
    day = datetime.now().strftime("%Y-%m-%d")
    if dry_run:
        path = os.path.join(folder, f"dry-run-{day}.json")
        return path, open(path, "w", encoding="utf-8")
    n = 1
    while True:
        path = os.path.join(folder, f"candidates-{day}{f'-{n}' if n > 1 else ''}.json")
        try:
            return path, open(path, "x", encoding="utf-8")
        except FileExistsError:
            n += 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clusters", help="comma-separated cluster ids")
    ap.add_argument("--all-clusters", action="store_true")
    ap.add_argument("--companies", default=os.path.join(ROOT, "sources/companies.yaml"))
    ap.add_argument("--clusters-file", default=os.path.join(ROOT, "profile/clusters.yaml"))
    ap.add_argument("--filters", default=os.path.join(ROOT, "profile/filters.yaml"))
    ap.add_argument("--db", default=os.path.join(ROOT, "data/seen.sqlite"))
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "data"))
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--metros", default="",
                    help="comma-separated metro keys: search and keep only these, "
                         "this run (default: every metro in filters.yaml)")
    ap.add_argument("--remote", choices=scan_config.REMOTE_MODES,
                    help="override remote.mode from filters.yaml for this run")
    ap.add_argument("--ats", help="only boards on this ATS (debugging)")
    ap.add_argument("--limit-companies", type=int, default=0)
    ap.add_argument("--max-age-days", type=int)
    ap.add_argument("--no-enrich", action="store_true",
                    help="skip fetching full text for thin descriptions")
    ap.add_argument("--sources",
                    help="comma-separated sources for this run, overriding filters.yaml "
                         f"`sources`: {', '.join(SOURCES)}")
    ap.add_argument("--jobspy-results", type=int, default=400,
                    help="Indeed rows per (search term, metro) query")
    ap.add_argument("--ignore-seen", action="store_true",
                    help="do not skip previously-seen jobs (for tuning filters)")
    ap.add_argument("--dry-run", action="store_true", help="do not write to the DB; the list goes to dry-run-DATE.json")
    ap.add_argument("--preview", nargs="?", type=int, const=15, metavar="N",
                    help="show up to N titles each cluster lets through (default 15) and "
                         "the ones its excludes drop, then stop; writes nothing")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    # The command runs without asking (.claude/settings.json), so what it writes
    # stays under data/.
    if not out_allowed(args.out_dir, ("data",), folder_itself=True):
        raise SystemExit(f"--out-dir must be data/ or a folder in it, not {args.out_dir}")
    if not out_allowed(args.db, ("data",)):
        raise SystemExit(f"--db must be a file under data/, not {args.db}")

    filt = yaml.safe_load(open(args.filters, encoding="utf-8"))
    cl_cfg = yaml.safe_load(open(args.clusters_file, encoding="utf-8"))
    matcher = ClusterMatcher(cl_cfg)
    only_metros = {m.strip() for m in args.metros.split(",") if m.strip()} or None
    remote = scan_config.remote_mode(filt, args.remote)
    in_play = scan_config.metro_keys(filt, only_metros)   # unknown names stop here
    locres = LocationResolver(filt, only_metros=only_metros, mode=remote)
    # One search plan for every aggregator, so --metros and --remote reach them
    # all the same way.
    locations = scan_config.search_locations(filt, only=only_metros, mode=remote)
    gate = DomainGate(cl_cfg)
    all_ids = [c["id"] for c in cl_cfg["clusters"]]

    if args.all_clusters:
        active = set(all_ids)
    elif args.clusters:
        active = {c.strip() for c in args.clusters.split(",") if c.strip()}
        if active - set(all_ids):
            print(f"unknown cluster(s): {', '.join(sorted(active - set(all_ids)))}",
                  file=sys.stderr)
            print(f"available: {', '.join(all_ids)}", file=sys.stderr)
            return 2
    else:
        print("specify --clusters <ids> or --all-clusters", file=sys.stderr)
        print(f"available: {', '.join(all_ids)}", file=sys.stderr)
        return 2

    preview = (TitlePreview(matcher, locres, active, args.preview)
               if args.preview is not None else None)

    max_age = args.max_age_days or int(filt.get("max_age_days", 14))
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age)
    comp_cfg = filt.get("comp") or {}
    floor = int(comp_cfg.get("floor_usd", 0))
    min_hourly = int(comp_cfg.get("min_plausible_hourly", 15))
    cap = int(filt.get("max_candidates", 100))
    # How much of each posting the scorer reads. The pay and experience
    # filters read the whole posting either way.
    desc_chars = int(filt.get("max_description_chars", 6000))
    exp_cfg = filt.get("experience") or {}
    yoe_hard = int(exp_cfg.get("hard_max_years", 6))
    yoe_have = int(exp_cfg["years"]) if exp_cfg.get("years") is not None else None
    blocked = [b.lower() for b in filt.get("blocklist_companies") or []]
    # Applied to every posting, not just the board list: aggregators surface
    # staffing agencies reposting other companies' roles.
    staffing = [b.lower() for b in filt.get("blocklist_staffing") or []]

    sources, sources_from = chosen_sources(filt, args)
    scraped = [s for s in jobspy_source.SITES if s in sources]

    companies = load_companies(args.companies) if "boards" in sources else []
    companies = [c for c in companies if c["ats"] in SUPPORTED]
    if args.ats:
        companies = [c for c in companies if c["ats"] == args.ats]
    companies = [c for c in companies
                 if not any(b in c["name"].lower() for b in blocked)]
    if args.limit_companies:
        companies = companies[: args.limit_companies]

    con = open_db(args.db)
    known: set[str] = set()
    offered: dict[tuple, set[str]] = {}      # title_key -> sources that offered it
    # A preview looks at everything currently posted, seen before or not.
    if not (args.ignore_seen or preview):
        # Only what was offered. A job cut by the cap, pay, years or a cluster's
        # gate is judged again: the next scan may have room, or other clusters.
        known = {r[0] for r in con.execute(
            "SELECT uid FROM jobs WHERE status IS NOT 'filtered'")}
        for ats, *key in con.execute(
                "SELECT ats, company, title, metro FROM jobs "
                "WHERE status = 'candidate' AND last_seen >= ?", (iso(cutoff),)):
            offered.setdefault(title_key(*key), set()).add(ats)
    # The cities of Workday postings already looked up: their listing says only
    # "2 Locations", and one request for each is enough.
    places = dict(con.execute("SELECT uid, location_raw FROM jobs WHERE ats = 'workday'"))

    st = Stats()
    t0 = time.time()
    by_ats: dict[str, int] = {}
    for c in companies:
        by_ats[c["ats"]] = by_ats.get(c["ats"], 0) + 1
    log(f"clusters: {', '.join(sorted(active))}")
    log(f"boards: {len(companies)} ({', '.join(f'{k} {v}' for k, v in sorted(by_ats.items()))})")
    log(f"max age {max_age}d | comp floor ${floor:,} | cap {cap}")
    if remote == "only":
        log("metros: not searched | remote: only (nationwide remote search)")
    else:
        log(f"metros: {', '.join(in_play) or 'none'} | remote: {remote}")
    log(f"sources ({sources_from}): {', '.join(s for s in SOURCES if s in sources)}")
    if sources - {"boards"}:
        # A metro the aggregators cannot search is a coverage hole, not a
        # filter. Say so rather than let a thin digest look like a thin market.
        blind = scan_config.unsearchable_metros(filt, only_metros, remote)
        if blind:
            log(f"WARNING: no search_as for {', '.join(blind)} in filters.yaml; "
                "the aggregators cannot search there")

    def unasked(source: str, key: str) -> None:
        missing = scan_config.missing_terms(active, scan_config.cluster_terms(cl_cfg, key))
        if missing:
            log(f"{source}: no {key} for {', '.join(missing)} in clusters.yaml; "
                "nothing is asked for those clusters")

    survivors: list[Job] = []
    unplaced: list[Job] = []       # wanted, but the listing hides some of its cities
    elsewhere: list[Job] = []      # looked up, and in none of the user's metros
    board_rows: list[tuple] = []
    now = iso(datetime.now(timezone.utc))

    # ---- the other sources start now, alongside the boards ------------------
    # Each is an independent host with its own pace, and none needs another's
    # results. On 2026-11-02 the boards took 72 s and only then did the scraped
    # boards start, which took minutes more. Their postings are still filtered
    # one source at a time, in a fixed order, once the boards are done.
    def timed(fetch, *a, **kw):
        started = time.time()
        return fetch(*a, **kw), time.time() - started

    def fetch_adzuna():
        import adzuna_source
        return adzuna_source.search(active, locations=locations, max_days=max_age,
                                    clusters_cfg=cl_cfg)

    def skipped(source: str, e: BaseException) -> None:
        kind = "" if isinstance(e, SystemExit) else f"{type(e).__name__}: "
        log(f"{source} skipped: {kind}{e}")

    background = ThreadPoolExecutor(max_workers=3)
    pending: dict[str, object] = {}
    board_status: dict = {}
    if "adzuna" in sources:
        unasked("adzuna", "search_terms")
        pending["adzuna"] = background.submit(timed, fetch_adzuna)
    if scraped:
        for key in scraped:
            label = jobspy_source.SITES[key]["label"]
            log(f"WARNING: scraping {label} because `sources` turns it on. Its terms "
                "prohibit scraping; this runs at your own risk, logged out.")
        unasked("scraped boards", "search_terms")
        pending["scraped boards"] = background.submit(
            timed, jobspy_source.search, active, locations=locations, max_days=max_age,
            results_wanted=args.jobspy_results, workers=args.workers, sites=scraped,
            verbose=args.verbose, clusters_cfg=cl_cfg, status=board_status)
    if "usajobs" in sources:
        unasked("usajobs", "usajobs_terms")
        try:
            import usajobs_source
            agencies, agencies_from = usajobs_source.agency_scope(filt)
            log(f"usajobs agencies ({agencies_from}): {', '.join(agencies) or 'all'}")
            pending["usajobs"] = background.submit(
                timed, usajobs_source.search, active, locations=locations,
                max_days=max_age, clusters_cfg=cl_cfg, agencies=agencies)
        except (SystemExit, Exception) as e:
            skipped("usajobs", e)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(list_board, c): c for c in companies}
        done = 0
        for fut in as_completed(futs):
            c = futs[fut]
            jobs, ok = fut.result()
            done += 1
            if done % 25 == 0:
                log(f"  ...{done}/{len(companies)} boards", v=args.verbose)
            key = board_key(c)
            if not ok:
                st.boards_failed += 1
                board_rows.append((c["ats"], key, c["name"], now, None, 1, 0))
                log(f"  ! unreadable: {c['name']} ({c['ats']})", v=args.verbose)
                continue
            st.boards_ok += 1
            if not jobs:
                st.boards_empty += 1
            st.raw += len(jobs)
            board_rows.append((c["ats"], key, c["name"], now, now, 0,
                               0 if jobs else 1))

            for j in jobs:
                if places_hidden(j):
                    j.location_raw = places.get(j.uid) or j.location_raw
                if preview:
                    preview.consider(j)
                    continue
                if not args.ignore_seen and j.uid in known:
                    st.seen_before += 1
                    continue
                hits = matcher.match(j.title, active)
                if not hits:
                    st.cut_title += 1
                    continue
                loc = locres.resolve(j.location_raw)
                hidden = loc is None and places_hidden(j)
                if loc is None and not hidden:
                    st.cut_location += 1
                    continue
                if too_old(j.posted_at, cutoff):
                    st.cut_age += 1
                    continue
                j.clusters = hits
                if hidden:
                    unplaced.append(j)
                    continue
                j.metro, j.is_remote, j.loc_penalty = loc
                survivors.append(j)

    if unplaced:
        started = time.time()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(fetch_detail, unplaced))
        st.detail_fetches += len(unplaced)
        for j in unplaced:
            loc = locres.resolve(j.location_raw)
            if loc is None:
                st.cut_location += 1
                if not places_hidden(j):     # one that could not be read is asked again
                    elsewhere.append(j)
                continue
            j.metro, j.is_remote, j.loc_penalty = loc
            survivors.append(j)
        log(f"  looked up the cities of {len(unplaced)} postings that list only a count "
            f"[{time.time() - started:.1f}s]")

    log(f"phase A: {st.boards_ok} ok / {st.boards_failed} unreadable "
        f"({st.boards_empty} empty) | "
        f"{st.raw} raw -> {len(survivors)} survivors [{time.time()-t0:.1f}s]")

    # ---- supplementary sources -------------------------------------------
    # Both run through the identical filter chain below. Nothing here bypasses
    # the metro allowlist, comp floor, title regex, or seniority rules -- a
    # source that skipped them would quietly widen the search, which is the one
    # thing profile.md forbids outright.
    def absorb(jobs: list[Job]) -> int:
        kept = 0
        for j in jobs:
            if not args.ignore_seen and j.uid in known:
                st.seen_before += 1
                continue
            if any(b in j.company.lower() for b in staffing):
                st.cut_staffing += 1
                continue
            # blocklist_companies was only ever applied to the board list, so
            # an aggregator could surface a blocked employer freely. Applied to
            # every source now.
            if any(b in j.company.lower() for b in blocked):
                st.cut_blocked += 1
                continue
            if preview:
                preview.consider(j)
                continue
            hits = matcher.match(j.title, active)
            if not hits:
                st.cut_title += 1
                continue
            loc = locres.resolve(j.location_raw)
            if loc is None:
                st.cut_location += 1
                continue
            if too_old(j.posted_at, cutoff):
                st.cut_age += 1
                continue
            j.clusters = hits
            j.metro, j.is_remote, j.loc_penalty = loc
            survivors.append(j)
            kept += 1
        return kept

    # Adzuna reaches employers whose ATS we cannot read (iCIMS, Oracle HCM,
    # Taleo, Phenom, Avature), which many large employers use.
    #
    # The scraped boards reach the same unreadable-ATS half, and return the
    # whole posting rather than a snippet, so the experience gate -- the filter
    # feedback.md says decided ten of sixteen skips -- runs at full strength
    # with no phase C fetch. They are scraped, against their terms, so each
    # runs only when the profile turns it on, and says so.
    #
    # USAJOBS covers the federal agencies named in `usajobs_agencies` in
    # filters.yaml. It returns the whole posting too. It does NOT reach the
    # national labs: those are contractor-operated, so their jobs are on the
    # lab's own board rather than USAJOBS.
    for name, fut in pending.items():
        try:
            jobs, took = fut.result()
        except (SystemExit, Exception) as e:    # one source never ends the scan
            skipped(name, e)
            continue
        if name == "scraped boards":
            for line in board_status.values():
                log(f"  {line}")
        raw = len(jobs)
        if name == "adzuna":
            st.adzuna_raw = raw
        elif name == "usajobs":
            st.usajobs_raw = raw
        else:
            st.jobspy_raw = raw
        log(f"{name}: {raw} raw -> {absorb(jobs)} survivors [{took:.1f}s]")
    background.shutdown()

    if preview:
        preview.report()
        return 0

    need = [j for j in survivors if not j.description]
    if need:
        started = time.time()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(fetch_detail, need))
        st.detail_fetches += len(need)
        log(f"phase B: {len(need)} detail fetches [{time.time() - started:.1f}s]")

    # ---- phase C: enrich thin descriptions --------------------------------
    # The aggregator returns ~539-character snippets, and 224 of its 226
    # candidates reached the last digest with no stated years-of-experience at
    # all -- the one factor feedback.md says decided ten of sixteen skips. So
    # the experience gate below was running blind on 80% of the list.
    #
    # Following the posting URL recovers the real text (75% yield on a sample of
    # twelve) and identifies listings that are already dead, which were a
    # quarter of the last skip list. Runs after the cheap filters so nothing is
    # fetched for a candidate that was going to be cut anyway.
    if not args.no_enrich:
        # Not the scraped boards: following their posting URLs would be more
        # scraping, outside the pacing jobspy_source holds them to.
        thin = [j for j in survivors
                if len(j.description) < THIN_DESCRIPTION and j.url
                and j.ats not in jobspy_source.SCRAPED_ATS]
        if thin:
            log(f"phase C: enriching {len(thin)} thin descriptions")
            started = time.time()
            try:
                import fetch_posting

                def _enrich(job):
                    text, _meta, status = fetch_posting.fetch_description(
                        job.url, timeout=20, min_chars=THIN_DESCRIPTION)
                    return job, text, status

                dead: set[str] = set()
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    for job, text, status in pool.map(_enrich, thin):
                        if status == "dead":
                            dead.add(job.uid)
                        elif text and len(text) > len(job.description):
                            job.description = text
                            st.enriched += 1
                if dead:
                    survivors = [j for j in survivors if j.uid not in dead]
                    st.cut_dead = len(dead)
                log(f"phase C: {st.enriched} enriched, {st.cut_dead} already dead "
                    f"[{time.time() - started:.1f}s]")
            except Exception as e:
                # Never let enrichment sink a scan -- the snippets still work,
                # they just score worse.
                log(f"phase C skipped: {type(e).__name__}: {e}")

    # Workday's detail fetch replaces a relative "Posted 5 Days Ago" with a real
    # ISO date, so the age cut is re-applied to anything it corrected.
    candidates: list[Job] = []
    for j in survivors:
        if too_old(j.posted_at, cutoff):
            st.cut_age += 1
            continue
        if j.comp_max is None:
            j.comp_min, j.comp_max = parse_comp(j.description, min_hourly)
        if j.comp_max is not None and j.comp_max < floor:
            st.cut_comp += 1
            continue

        # Runs here, after phase C, so every description is as complete as it
        # is going to get. Curated boards are exempt -- see DomainGate.
        kept_clusters = [c for c in j.clusters
                         if gate.keep(c, j.ats, j.title, j.description)]
        if not kept_clusters:
            st.cut_domain += 1
            continue
        j.clusters = kept_clusters

        j.yoe_min, j.yoe_max = parse_years_required(j.description)
        # Drop only clearly out-of-reach roles. Everything else passes through
        # with yoe_min attached so the scorer can weigh it -- and so it can
        # apply the prestige rule from feedback.md, which is a judgment call a
        # regex cannot make.
        if j.yoe_min is not None and j.yoe_min >= yoe_hard:
            st.cut_experience += 1
            continue
        j.recruiter = posted_by_recruiter(j.description)
        candidates.append(j)

    # Large employers post the same requisition several times under different
    # IDs -- one listed "Civil Project Engineer" and "Substation Project
    # Engineer" twice each in one run. They are genuinely separate reqs, but
    # they read as duplicates in a digest and cost scoring tokens twice, so
    # collapse them and record the count.
    #
    # A job an earlier scan offered from another source is a copy too. From the
    # same source, a new id is a new opening.
    groups: dict[tuple, list[Job]] = {}
    old_copies: set[str] = set()
    for j in candidates:
        key = title_key(j.company, j.title, j.metro)
        if key in offered and j.ats not in offered[key]:
            old_copies.add(j.uid)
        else:
            groups.setdefault(key, []).append(j)
    st.duplicates = len(candidates) - len(groups)
    candidates = []
    copies: dict[str, set[str]] = {}      # uid kept -> uids of its copies
    for group in groups.values():
        # Keep the copy with the best text -- see SOURCE_RANK. With two
        # aggregators in play this has to be an ordering, not the binary
        # "anything beats Adzuna" rule it replaced. Ties break on the
        # longer description, which is what scoring actually consumes.
        best = max(group, key=lambda j: (source_rank(j.ats), len(j.description)))
        # The same opening on a second source is not a second opening, so only
        # copies from the source kept are counted.
        best.duplicate_count = len({j.uid for j in group if j.ats == best.ats})
        copies[best.uid] = {j.uid for j in group}
        candidates.append(best)

    # Trimming to the cap is a sampling problem, not a sort. Sorting by any
    # single key lets one group monopolize: by `loc_penalty`, one way round
    # returned only the metros wanted least, the other way only the first one.
    # Both throw away whole metros.
    #
    # So allocate round-robin across metros in preference order, newest first
    # within each. The first metro still wins the most slots when it has the
    # most candidates, but the others are represented instead of being cut
    # wholesale.
    if len(candidates) > cap:
        buckets: dict[tuple[int, str], list[Job]] = {}
        for j in candidates:
            buckets.setdefault((j.loc_penalty, j.metro or "remote"), []).append(j)
        for b in buckets.values():
            # Most promising first within each metro, recency as the tiebreak.
            # See prescore() -- this decides only what is lost to the cap.
            b.sort(key=lambda j: (prescore(j, yoe_have), j.posted_at or ""),
                   reverse=True)
        order = sorted(buckets, key=lambda k: -k[0])      # penalty 0 first
        picked: list[Job] = []
        while len(picked) < cap and any(buckets[k] for k in order):
            for k in order:
                if buckets[k] and len(picked) < cap:
                    picked.append(buckets[k].pop(0))
        st.clipped = len(candidates) - len(picked)
        candidates = picked
    candidates.sort(key=lambda j: (j.loc_penalty, j.posted_at or ""), reverse=True)
    st.candidates = len(candidates)

    if not args.dry_run:
        cand_uids = {j.uid for j in candidates}
        copy_uids = old_copies.union(*(copies[j.uid] for j in candidates))
        rows = [(
            j.uid, j.ats, j.company, j.token, j.job_id, j.title, j.location_raw,
            j.metro, int(j.is_remote), j.loc_penalty, j.url, j.posted_at, now, now,
            ",".join(j.clusters), j.comp_min, j.comp_max,
            "candidate" if j.uid in cand_uids
            else "duplicate" if j.uid in copy_uids else "filtered",
        ) for j in survivors + elsewhere]
        con.executemany(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(uid) DO UPDATE SET last_seen=excluded.last_seen, "
            "location_raw=excluded.location_raw, "
            # Once offered, always seen, whatever a later --ignore-seen run cuts.
            "status=CASE WHEN excluded.status = 'filtered' OR jobs.status = 'candidate' "
            "  THEN jobs.status ELSE excluded.status END", rows)
        con.executemany(
            "INSERT INTO boards (ats, token, company, last_run, last_ok, "
            "consecutive_failures, consecutive_empty) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(ats,token) DO UPDATE SET last_run=excluded.last_run, "
            "last_ok=COALESCE(excluded.last_ok, boards.last_ok), "
            "consecutive_failures=CASE WHEN excluded.last_ok IS NULL "
            "  THEN boards.consecutive_failures+1 ELSE 0 END, "
            "consecutive_empty=CASE WHEN excluded.last_ok IS NULL "
            "  THEN boards.consecutive_empty "
            "  WHEN excluded.consecutive_empty = 1 THEN boards.consecutive_empty+1 ELSE 0 END",
            board_rows)
        # Committed below, once the list is on disk: a job counts as seen only
        # when it can be read.

    # Only boards read this run: one replaced in companies.yaml keeps its old row.
    read = {(r[0], str(r[1])) for r in board_rows}
    stale = [r for r in con.execute(
        "SELECT company, ats, token, consecutive_failures FROM boards "
        "WHERE consecutive_failures >= 3 ORDER BY consecutive_failures DESC") if r[1:3] in read]
    empty = [r for r in con.execute(
        "SELECT company, ats, token, consecutive_empty FROM boards "
        "WHERE consecutive_empty >= ? ORDER BY consecutive_empty DESC",
        (EMPTY_RUNS_BEFORE_WARNING,)) if r[1:3] in read]

    os.makedirs(args.out_dir, exist_ok=True)
    outpath, fh = new_list(args.out_dir, args.dry_run)
    with fh:
        json.dump({
            "generated_at": now,
            "clusters": sorted(active),
            "stats": asdict(st),
            "stale_boards": [{"company": r[0], "ats": r[1], "token": r[2],
                              "failures": r[3]} for r in stale],
            "empty_boards": [{"company": r[0], "ats": r[1], "token": r[2],
                              "empty_runs": r[3]} for r in empty],
            "candidates": [
                {k: v for k, v in asdict(j).items() if k not in ("description", "detail_path")}
                | {"description": j.description[:desc_chars]} for j in candidates],
        }, fh, indent=1, ensure_ascii=False)
    con.commit()
    # /job-scan offers the last run's targeting as the default for the next.
    if not args.dry_run:
        with open(os.path.join(args.out_dir, "last-run.json"), "w", encoding="utf-8") as fh:
            json.dump({
                "ran_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "clusters": sorted(active),
                "metros": [] if remote == "only" else list(in_play),
                "remote": remote,
                "sources": [s for s in SOURCES if s in sources],
            }, fh, indent=1)

    log("")
    log(f"raw {st.raw} | seen {st.seen_before} | cut: title {st.cut_title} "
        f"loc {st.cut_location} age {st.cut_age} comp {st.cut_comp} "
        f"staffing {st.cut_staffing} blocked {st.cut_blocked} domain {st.cut_domain} "
        f"yoe {st.cut_experience} dead {st.cut_dead} "
        f"dup {st.duplicates} | enriched {st.enriched}")
    log(f"CANDIDATES: {st.candidates}" + (f"  (clipped {st.clipped})" if st.clipped else ""))
    if stale:
        log(f"WARNING: {len(stale)} board(s) failing 3+ runs, may have moved -- "
            f"re-check with detect_ats.py: {', '.join(r[0] for r in stale[:6])}")
    if empty:
        log(f"WARNING: {len(empty)} board(s) empty {EMPTY_RUNS_BEFORE_WARNING}+ runs in a "
            f"row, probably moved -- re-check with detect_ats.py: "
            f"{', '.join(r[0] for r in empty[:8])}")
    log(f"-> {outpath}  [{time.time()-t0:.1f}s total]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
