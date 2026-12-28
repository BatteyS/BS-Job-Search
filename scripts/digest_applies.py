"""Read a digest and report the entries marked `apply`, and which want a letter.

Purely mechanical: it parses what the user already decided and computes where each
resume and letter would be filed. No scoring, no cluster inference, no judgment --
those belong to the tailor-digest skill, the same way fetch_jobs.py stays out of the
scoring that follows it.

    python scripts/digest_applies.py                 # newest digest, as a table
    python scripts/digest_applies.py --json          # same, for the skill
    python scripts/digest_applies.py --date 2026-08-12
    python scripts/digest_applies.py --pending       # only the not-yet-built
    python scripts/digest_applies.py --verdicts      # the marks, as a feedback.md section
    python scripts/digest_applies.py --fetch         # save every apply's posting
    python scripts/digest_applies.py --outcomes      # what came of each application

--verdicts prints the marks in profile/feedback.md's format, for the user to check
before it is appended -- the calibration loop stalled for months on that step. --fetch
saves each apply's posting beside where its resume will go; when the digest's link
fails or comes back thin, it looks the role up on the employer's own board in
sources/companies.yaml, which often has a posting that LinkedIn refuses to show.

--outcomes lists every application in profile/applications.yaml (scripts/tracker.py)
beside the digest entry it came from -- score, metro, why, gaps -- grouped by what came
of it, for job-scan to calibrate on. Each entry here also carries its application's
status, so the page shows it on the digest.

Entries are matched on the checkboxes the user ticks:

    - [x] apply
    - [ ] skip -- reason:
    - [x] cover letter

`cover letter` rides on `apply`: it asks for a letter beside that role's resume.
Digests written before the box existed have no such line, and read as no letter.
Apply and skip both ticked, a letter on a skipped role, a letter with neither, and
no box at all are each reported rather than guessed at.
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import re
import stat
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracker  # noqa: E402
from build_resume import safe_name  # noqa: E402  -- one definition, no drift

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIGESTS = os.path.join(ROOT, "digests")
APPS = os.path.join(ROOT, "Applications")

EM_DASH = chr(8212)   # separates company from title in a heading
MIDDOT = chr(183)     # separates the fields of a heading

RE_HEADING = re.compile(r"^###\s+(\d+)\.\s+(.*?)\s*$")
RE_CHECKBOX = re.compile(r"^-\s*\[([ xX])\]\s*(apply|skip|cover\s+letter)\b", re.I)
# "- [x] skip — reason: wants 8+ years" -> "wants 8+ years"
RE_SKIP_REASON = re.compile(r"^-\s*\[[ xX]\]\s*skip\b\s*[—–-]*\s*(?:reason\s*:)?\s*(.*?)\s*$",
                            re.I)
RE_SCORE = re.compile(r"^\*\*(\d+)\*\*$")
RE_RESUME = re.compile(r"^\*\*Resume:\*\*\s*([A-Za-z_-]+)")
RE_URL = re.compile(r"\[View posting\]\(([^)]+)\)")
RE_FIELD = re.compile(r"^\*\*([A-Za-z ]+):\*\*\s*(.*)$")
RE_DIGEST_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")


def digest_files() -> list[str]:
    """Every digest, oldest first: the names are ISO dates."""
    if not os.path.isdir(DIGESTS):
        return []
    return [os.path.join(DIGESTS, n) for n in sorted(os.listdir(DIGESTS))
            if RE_DIGEST_NAME.match(n)]


def newest_digest() -> str:
    """Newest by filename -- the names are ISO dates, so that is chronological."""
    files = sorted(glob.glob(os.path.join(DIGESTS, "*.md")))
    if not files:
        raise SystemExit(f"No digests in {os.path.relpath(DIGESTS, ROOT)}")
    return files[-1]


def norm_company(name: str) -> str:
    """Fold a company name so near-duplicate folders can be spotted.

    Applications/ may hold "Alder and Finch" while the digest writes
    "Alder & Finch". Left alone that becomes two folders for one employer --
    exactly the split the tailor-resume skill warns about.
    """
    return re.sub(r"[^a-z0-9]", "", name.lower().replace("&", " and "))


def split_heading(text: str) -> tuple[str, str, int | None, str, str]:
    """Company, title, score, metro, comp from one `###` heading."""
    fields = [f.strip() for f in text.split(MIDDOT)]
    company, _, title = fields[0].partition(EM_DASH)

    score, metro, comp = None, "", ""
    for f in fields[1:]:
        m = RE_SCORE.match(f)
        if m:
            score = int(m.group(1))
        elif f.startswith("$"):
            comp = f
        elif not metro:
            # "Remote (-6)" / "New York (-4)": the parenthetical is the location
            # penalty the scorer applied, not part of the place name.
            metro = re.sub(r"\s*\(.*?\)\s*$", "", f).strip()
    return company.strip(), title.strip(), score, metro, comp


def entry_blocks(lines: list[str]) -> list[tuple[int, str, list[str]]]:
    """Each `###` heading owns its lines up to the next `###` or `##`."""
    blocks: list[tuple[int, str, list[str]]] = []
    cur: list[str] | None = None
    for line in lines:
        m = RE_HEADING.match(line)
        if m:
            blocks.append((int(m.group(1)), m.group(2), []))
            cur = blocks[-1][2]
        elif line.startswith("## "):
            cur = None
        elif cur is not None:
            cur.append(line)
    return blocks


def read_prose(body: list[str]) -> dict[str, str]:
    """Pull the Why and Gaps paragraphs, which wrap across several lines."""
    out: dict[str, str] = {}
    key = None
    for line in body:
        f = RE_FIELD.match(line)
        if f:
            # Any other bold field ends the current paragraph -- notably
            # **Resume:**, which sits between Why and Gaps.
            key = f.group(1).lower() if f.group(1) in ("Why", "Gaps") else None
            if key:
                out[key] = f.group(2)
        elif not line.strip():
            key = None
        elif key and not line.startswith(("[", "- ")):
            out[key] += " " + line.strip()
    return out


def employer_folders() -> dict[str, str]:
    """The employer folders under Applications/, by folded name."""
    if not os.path.isdir(APPS):
        return {}
    # A leading underscore marks a folder that is not an employer.
    return {norm_company(d): d for d in os.listdir(APPS)
            if not d.startswith("_") and os.path.isdir(os.path.join(APPS, d))}


def tracked_roles() -> dict[tuple[str, str], tracker.Entry]:
    """The tracker's applications by folded employer and role, so a digest entry
    finds its own whichever spelling of the employer each uses."""
    return {(norm_company(e.company), norm_company(e.role)): e
            for e in tracker.load().entries if e.role and not e.problem}


def read_entries(path: str, existing: dict[str, str] | None = None,
                 tracked: dict | None = None) -> list[dict]:
    """Every entry in one digest, with its marks, where its files go, and its
    application's status in the tracker."""
    lines = open(path, encoding="utf-8").read().splitlines()
    existing = employer_folders() if existing is None else existing
    tracked = tracked_roles() if tracked is None else tracked

    entries = []
    named: dict[tuple[str, str], list[dict]] = {}   # entries by the file name they ask for
    for n, heading, body in entry_blocks(lines):
        company, title, score, metro, comp = split_heading(heading)

        marks = {}
        reason = ""
        for line in body:
            m = RE_CHECKBOX.match(line)
            if m:
                box = m.group(2).lower()
                marks["letter" if box.startswith("cover") else box] = m.group(1).lower() == "x"
            r = RE_SKIP_REASON.match(line)
            if r:
                reason = r.group(1)

        variant = ""
        url = ""
        for line in body:
            m = RE_RESUME.match(line)
            if m:
                variant = m.group(1).lower()
            u = RE_URL.search(line)
            if u:
                url = u.group(1)
        prose = read_prose(body)

        folder_name = safe_name(company)
        near = existing.get(norm_company(company))
        note = ""
        if near and near != folder_name:
            note = (f"Applications/{near} already exists and reads as the same "
                    f"employer -- confirm before creating '{folder_name}'")
            folder_name = near

        # The same title in two cities is two jobs. The first keeps the plain name,
        # which its files may already have; a later one's carries its city, and
        # a number too when the city does not tell them apart.
        file_title = title
        same = named.setdefault((folder_name.casefold(), safe_name(title).casefold()), [])
        if same:
            twins = sum(e["metro"].casefold() == metro.casefold() for e in same)
            place = (str(len(same) + 1) if not metro
                     else f"{metro} {twins + 1}" if twins else metro)
            file_title = f"{title} ({place})"
            clash = (f"same employer and title as #{same[0]['n']}, so its files are named "
                     f"'{safe_name(file_title)}'")
            note = f"{note}; {clash}" if note else clash

        stem = safe_name(file_title)
        folder = os.path.join(APPS, folder_name)
        pdf = os.path.join(folder, stem + ".pdf")
        tex = os.path.join(folder, stem + ".tex")
        # Where build_letter.py files it.
        letter_pdf = os.path.join(folder, stem + " - cover letter.pdf")
        posting = os.path.join(folder, stem + " - posting.txt")
        rel = lambda p: os.path.relpath(p, ROOT).replace(os.sep, "/")  # noqa: E731
        app = tracked.get((norm_company(company), norm_company(file_title)))

        entries.append({
            "n": n,
            "company": company,
            "title": title,
            "file_title": file_title,
            "score": score,
            "metro": metro,
            "comp": comp,
            "suggested_variant": variant,
            "snippet": any("`snippet`" in l for l in body),
            "url": url,
            "why": prose.get("why", ""),
            "gaps": prose.get("gaps", ""),
            "marked_apply": marks.get("apply", False),
            "marked_skip": marks.get("skip", False),
            "marked_letter": marks.get("letter", False),
            "skip_reason": reason,
            "folder": rel(folder),
            "posting": rel(posting),
            "pdf": rel(pdf),
            "tex": rel(tex),
            "letter_pdf": rel(letter_pdf),
            "already_built": os.path.exists(pdf) and os.path.exists(tex),
            "letter_built": os.path.exists(letter_pdf),
            "folder_note": note,
            "status": app.status if app else None,
            "status_since": app.since if app else None,
        })
        same.append(entries[-1])
    return entries


def parse(path: str) -> dict:
    entries = read_entries(path)
    apply = [e for e in entries if e["marked_apply"] and not e["marked_skip"]]
    return {
        "digest": os.path.relpath(path, ROOT).replace(os.sep, "/"),
        "date": os.path.splitext(os.path.basename(path))[0],
        "total_entries": len(entries),
        "apply": apply,
        "letters": [e for e in apply if e["marked_letter"]],
        "skip": [e for e in entries if e["marked_skip"]
                 and not (e["marked_apply"] or e["marked_letter"])],
        # A letter is for a role being applied to, so one on a skipped role
        # contradicts the skip as much as a ticked apply does.
        "conflicts": [e for e in entries
                      if e["marked_skip"] and (e["marked_apply"] or e["marked_letter"])],
        "letter_only": [e for e in entries if e["marked_letter"]
                        and not e["marked_apply"] and not e["marked_skip"]],
        "unmarked": [e for e in entries if not
                     (e["marked_apply"] or e["marked_skip"] or e["marked_letter"])],
    }


MARKS = ("apply", "skip", "letter", "skip_reason")
OPPOSED = {"apply": ("skip",), "letter": ("skip",), "skip": ("apply", "letter")}
_lock = threading.Lock()      # one read-modify-write of a digest at a time


def write_marks(path: str, n: int, *, apply: bool | None = None, skip: bool | None = None,
                letter: bool | None = None, skip_reason: str | None = None,
                expect: dict | None = None, entry: dict | None = None) -> bool:
    """Set entry `n`'s boxes in place, touching nothing else in the file. None
    leaves a box as it is. A ticked letter on an entry written before the box
    existed adds the line. Unticking skip clears its reason unless one is given,
    so a stale reason never counts against a role later.

    `entry` ({company, title}) is the role the caller means: when entry `n` now
    names another, as after a scan added a run, it raises tracker.Conflict.
    `expect` holds what the caller saw in the boxes. A box already at its new
    value is left; one still as expected is written; one at neither is a
    Conflict, with nothing written. Boxes are judged apart, so a letter ticked
    elsewhere does not stop an apply, except that a box ticked here cannot
    stand beside one it contradicts ticked elsewhere since (OPPOSED): skip
    against apply or a letter.

    The file is written whole through a temporary file beside it, under a lock.
    Returns whether anything changed."""
    target = {"apply": apply, "skip": skip, "letter": letter, "skip_reason": skip_reason}
    with _lock:
        text = open(path, encoding="utf-8").read()
        lines = text.split("\n")

        start, end = None, len(lines)
        for i, line in enumerate(lines):
            m = RE_HEADING.match(line)
            if start is None:
                if m and int(m.group(1)) == n:
                    start = i
            elif m or line.startswith("## "):
                end = i
                break
        if start is None:
            raise ValueError(f"no entry #{n} in {os.path.relpath(path, ROOT)}")

        now = {"apply": False, "skip": False, "letter": False, "skip_reason": ""}
        boxes = {}
        for i in range(start + 1, end):
            m = RE_CHECKBOX.match(lines[i])
            if not m:
                continue
            box = m.group(2).lower()
            key = "letter" if box.startswith("cover") else box
            boxes[key] = i
            now[key] = m.group(1).lower() == "x"
            if key == "skip":
                now["skip_reason"] = RE_SKIP_REASON.match(lines[i]).group(1)

        if entry is not None:
            company, title = split_heading(RE_HEADING.match(lines[start]).group(2))[:2]
            if (norm_company(company), title.strip().casefold()) != (
                    norm_company(str(entry.get("company", ""))),
                    str(entry.get("title", "")).strip().casefold()):
                raise tracker.Conflict(
                    f"entry #{n} is now {company.strip()} {EM_DASH} {title.strip()}, not the role "
                    "this was ticked for: the digest changed. Look again, then tick it.",
                    {"company": company.strip(), "title": title.strip(), **now})
        if expect:
            clashes = [k for k in MARKS if target[k] is not None and k in expect
                       and _norm_mark(now[k]) != _norm_mark(target[k])
                       and _norm_mark(now[k]) != _norm_mark(expect[k])]
            # A verdict ticked here cannot stand beside one ticked elsewhere
            # since: skip against apply or a letter.
            for k, against in OPPOSED.items():
                if target[k] is True and not now[k]:
                    clashes += [o for o in against if o in expect and now[o]
                                and not _norm_mark(expect[o]) and target[o] is not False]
            if clashes:
                said = ", ".join(f"{k.replace('_', ' ')} is {_said(now[k])}" for k in clashes)
                raise tracker.Conflict(f"entry #{n} changed since this was shown: {said} now. "
                                       "Look again, then tick it.", dict(now))

        seen = set(boxes)
        last_box = max(boxes.values(), default=start)
        for key, i in boxes.items():
            ticked = now[key]
            if key == "skip":
                if skip is None and skip_reason is None:
                    continue
                if skip is not None:
                    ticked = skip
                reason = skip_reason if skip_reason is not None else (
                    now["skip_reason"] if ticked else "")
                # One line: a newline here would add forged lines and checkboxes.
                reason = " ".join(reason.split())
                lines[i] = (f"- [{'x' if ticked else ' '}] skip {EM_DASH} reason:"
                            + (f" {reason}" if reason else ""))
            else:
                value = apply if key == "apply" else letter
                if value is not None:
                    lines[i] = re.sub(r"\[[ xX]\]", "[x]" if value else "[ ]", lines[i], count=1)
        if "letter" not in seen and letter:
            lines.insert(last_box + 1, "- [x] cover letter")

        out = "\n".join(lines)
        if out == text:
            return False
        folder = os.path.dirname(path)
        mode = stat.S_IMODE(os.stat(path).st_mode)
        fd, tmp = tempfile.mkstemp(prefix=".digest-", suffix=".md", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(out)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return True


def _norm_mark(value) -> object:
    """A box's value as compared: a reason by its words, a box as true or false."""
    return " ".join(value.split()) if isinstance(value, str) else bool(value)


def _said(value) -> str:
    if isinstance(value, str):
        return f"“{value}”" if value else "empty"
    return "ticked" if value else "not ticked"


def cell(text: str) -> str:
    """Text for one cell of a markdown table: on one line, with "|" escaped."""
    return " ".join(str(text).split()).replace("|", "\\|")


def verdicts(result: dict) -> str:
    """The digest's marks as a section of profile/feedback.md, followed by what
    to settle before appending it: skips with no reason, marks the tracker
    contradicts, boxes that contradict each other (which leave an entry out of
    both tables), and unmarked entries whose resume is already filed, which
    were probably applied to."""
    def role(e: dict) -> str:
        return f"{e['company']} {EM_DASH} {e['title']}"

    apply, skip = result["apply"], result["skip"]
    out = [f"### {result['date']} {EM_DASH} {result['total_entries']} scored, "
           f"{len(apply)} apply, {len(skip)} skip", ""]
    if apply:
        out += [f"**Applied ({len(apply)}).**", "", "| # | Role | Score | Metro |",
                "|---|---|---|---|"]
        out += [f"| {e['n']} | {cell(role(e))} | {e['score'] or ''} | {cell(e['metro'])} |" for e in apply]
        out.append("")
    if skip:
        out += [f"**Skipped ({len(skip)}).**", "", "| # | Role | Score | Reason |",
                "|---|---|---|---|"]
        out += [f"| {e['n']} | {cell(role(e))} | {e['score'] or ''} | {cell(e['skip_reason'])} |"
                for e in skip]
        out.append("")

    # A withdrawal can mean it was never sent, which agrees with a skip.
    sent = lambda e: e["status"] not in (None, "withdrawn")  # noqa: E731
    check = [f"  #{e['n']} {role(e)}: skipped with no reason, which teaches the "
             "scorer nothing" for e in skip if not e["skip_reason"]]
    for e in result["conflicts"]:
        ticked = " and ".join(name for name, on in (("apply", e["marked_apply"]),
                                                    ("cover letter", e["marked_letter"])) if on)
        check.append(f"  #{e['n']} {role(e)}: {ticked} ticked with skip -- untick skip, or {ticked}")
    check += [f"  #{e['n']} {role(e)}: cover letter ticked, apply not -- tick apply, "
              "or untick the letter" for e in result["letter_only"]]
    check += [f"  #{e['n']} {role(e)}: skipped, but {tracker.TRACKER} has it as "
              f"{e['status']}" for e in skip if sent(e)]
    for e in result["unmarked"]:
        if sent(e):
            check.append(f"  #{e['n']} {role(e)}: unmarked, but {tracker.TRACKER} has it "
                         f"as {e['status']} -- tick apply")
        elif e["already_built"]:
            check.append(f"  #{e['n']} {role(e)}: unmarked, but its resume is filed -- "
                         "probably applied")
    if check:
        out += ["Settle before appending:"] + check
    return "\n".join(out).rstrip() + "\n"


def digest_index() -> dict[tuple[str, str], dict]:
    """Every digest's entries by folded employer and title, to find the entry an
    application came from: the newest one marked apply, else the newest. A scan
    shows a role it has seen only once, so there is rarely a choice."""
    index: dict = {}
    existing = employer_folders()
    for path in digest_files():
        date = os.path.splitext(os.path.basename(path))[0]
        for e in read_entries(path, existing, tracked={}):
            applied = e["marked_apply"] and not e["marked_skip"]
            # By the name its files have, which is what the tracker calls the role.
            key = (norm_company(e["company"]), norm_company(e["file_title"]))
            old = index.get(key)
            if old is None or applied or not old["marked_apply"]:
                index[key] = {"date": date, "n": e["n"], "company": e["company"],
                              "title": e["title"], "score": e["score"], "metro": e["metro"],
                              "comp": e["comp"], "why": e["why"], "gaps": e["gaps"],
                              "marked_apply": applied}
    return index


def outcomes(today: dt.date | None = None) -> dict:
    """Every application in the tracker beside the digest entry it came from,
    and the roles filed on this machine that have no status yet."""
    today = today or dt.date.today()
    t = tracker.load()
    index = {} if t.problem else digest_index()
    rows = []
    for e in t.entries:
        found = index.get((norm_company(e.company), norm_company(e.role))) if e.role else None
        rows.append({**tracker.as_dict(e, today), "digest": found})
    known = {(norm_company(e.company), norm_company(e.role)) for e in t.entries}
    filed = []
    if os.path.isdir(APPS):
        for company in sorted(os.listdir(APPS), key=str.casefold):
            folder = os.path.join(APPS, company)
            if company.startswith(("_", ".")) or not os.path.isdir(folder):
                continue
            filed += [{"company": company, "role": role}
                      for role in tracker.roles_on_disk(folder)
                      if (norm_company(company), norm_company(role)) not in known]
    return {"tracker": tracker.TRACKER, "problem": t.problem, "today": today.isoformat(),
            "applications": rows, "filed_no_status": filed}


# outcome -> (heading, what it means), in the order --outcomes prints them.
OUTCOMES = {
    "forward": ("WENT FORWARD", "a person answered with interest, so the resume cleared "
                                "the screen"),
    "screened out": ("SCREENED OUT", "rejected before anyone answered, no response, or no "
                                     f"word in {tracker.STALE_DAYS}+ days"),
    "waiting": ("WAITING", f"applied under {tracker.STALE_DAYS} days ago: not evidence yet"),
    "withdrawn": ("WITHDRAWN", "the user's own call; the note says why"),
}


def print_outcomes(o: dict) -> int:
    print(f"tracker   : {o['tracker']}")
    if o["problem"]:
        print(f"  {o['problem']}")
        print("  Score this scan without outcomes.")
        return 1
    rows = o["applications"]
    n = {key: sum(r["outcome"] == key for r in rows) for key in OUTCOMES}
    print(f"outcomes  : {sum(n.values())} tracked, " + ", ".join(
        f"{n[key]} {'went forward' if key == 'forward' else key}" for key in OUTCOMES))
    for key, (heading, about) in OUTCOMES.items():
        group = [r for r in rows if r["outcome"] == key]
        if not group:
            continue
        print()
        print(f"{heading} ({len(group)}) -- {about}")
        for r in group:
            print(f"  {tracker.label(r['company'], r['role'])}")
            print(f"       {r['summary']}")
            d = r["digest"]
            if d:
                score = d["score"] if d["score"] is not None else "?"
                print(f"       digest {d['date']} #{d['n']}, scored {score}, "
                      f"{d['metro'] or 'no metro'}" + (f", {d['comp']}" if d["comp"] else ""))
                for field in ("why", "gaps"):
                    if d[field]:
                        print(f"       {field}: {d[field]}")
            else:
                print("       not from a digest")
            if r["note"]:
                print(f"       note: {r['note']}")
    broken = [r for r in rows if r["problem"]]
    if broken:
        print()
        print(f"CANNOT READ ({len(broken)}) -- fix these entries in {o['tracker']} by hand")
        for r in broken:
            print(f"  {r['company'] or '(no company)'}: {r['problem']}")
    unset = [r for r in rows if not r["problem"] and not r["status"]] + o["filed_no_status"]
    if unset:
        print()
        print(f"NO STATUS YET ({len(unset)}) -- not marked sent, so no outcome; the page's "
              "Applications tab sets one")
        for r in unset:
            print(f"  {tracker.label(r['company'], r['role'])}")
    if not rows and not unset:
        print("  nothing tracked yet")
    return 0


def on_board(job) -> str:
    """A board's posting as the user can recognise it: its title and city."""
    return f"{job.title} ({job.location_raw or 'no city given'})"


def in_place(location: str, metro: str) -> bool:
    """True if a board's `location` is where the digest says the job is. The digest
    names a metro, so its suburbs count when the name is that of an area in
    presets/metros.yaml. A remote job must be remote, or open to the whole US."""
    import fetch_jobs

    def words(s: str) -> str:
        return " " + re.sub(r"[^a-z0-9]+", " ", s.lower()).strip() + " "

    if fetch_jobs.REMOTE_RE.search(metro):
        found = fetch_jobs.LocationResolver({}).resolve(location)
        return bool(found) or words(location) in (" us ", " usa ", " united states ")
    ours, theirs = (fetch_jobs.stated_states(s) for s in (metro, location))
    if words(metro.split(",")[0]) in words(location):
        return not (ours and theirs) or bool(ours & theirs)
    area = {key: m for key, m in (fetch_jobs.load_places().get("metros") or {}).items()
            if words(metro) in [words(name) for name in [key, *(m.get("regions") or [])]]}
    found = fetch_jobs.LocationResolver({"metros": area}).resolve(location) if area else None
    return bool(found and found[0])


def find_on_board(company: str, title: str, boards: list[dict],
                  list_board, fetch_detail, metro: str = "") -> tuple[object | None, str]:
    """The posting titled `title` on `company`'s own board, if
    sources/companies.yaml lists one. Returns (job, why not). Only a sure match
    is taken: that title, in `metro` if the digest gives one (a board that gives no
    place is not sure then), and in one city only if it does not. Anything less is
    named in the reason, for the user to say."""
    def norm(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()

    board = next((b for b in boards if norm_company(b.get("name", "")) == norm_company(company)),
                 None)
    if board is None:
        return None, "the employer's board is not in sources/companies.yaml"
    jobs, ok, _ = list_board(board)
    if not ok:
        return None, f"its {board.get('ats')} board could not be read"
    want = norm(title)
    exact = [j for j in jobs if norm(j.title) == want]
    here = [j for j in exact if not norm(metro) or in_place(j.location_raw or "", metro)]
    exact = here or exact
    near = exact or [j for j in jobs if norm(j.title)
                     and (want in norm(j.title) or norm(j.title) in want)]
    if not near:
        return None, f"no posting titled like that on its {board.get('ats')} board"
    # One title in one place, posted twice, is one job; with no place given, who knows.
    if not here or len({norm(j.location_raw or "") or id(j) for j in here}) > 1:
        return None, (("one posting" if len(near) == 1 else "several postings")
                      + " on its board could be it: "
                      + "; ".join(f"{on_board(j)} {j.url}" for j in near[:4])
                      + (f"; and {len(near) - 4} more" if len(near) > 4 else ""))
    job = near[0]
    if not job.description:
        fetch_detail(job)
    return (job, "") if job.description else (None, "the board's posting has no text")


def fetch_postings(entries: list[dict]) -> int:
    """Save each entry's posting beside where its resume will go. Returns 2 if
    any still needs a browser or a paste, else 0."""
    import yaml

    import fetch_posting
    from ats_adapters import fetch_detail, list_board

    companies_yaml = os.path.join(ROOT, "sources/companies.yaml")
    boards: list[dict] = []
    if os.path.exists(companies_yaml):
        d = yaml.safe_load(open(companies_yaml, encoding="utf-8")) or {}
        boards = list(d.get("companies") or []) + list(d.get("manual") or [])

    stuck = 0
    for e in entries:
        path = os.path.join(ROOT, e["posting"])
        print(f"  #{e['n']:<3} {e['company']} - {e['title']}")
        if os.path.exists(path):
            print(f"       already saved -> {e['posting']}")
            continue
        status = "no link in the digest"
        if e["url"]:
            text, meta, status = fetch_posting.fetch_description(e["url"])
            if status == "dead":
                print("       DEAD -- closed, expired, or gone. Skip this role.")
                continue
            if status == "ok":
                fetch_posting.save_posting(path, meta.get("final_url", e["url"]), meta, text)
                print(f"       saved -> {e['posting']}")
                continue
        job, why = find_on_board(e["company"], e["title"], boards, list_board, fetch_detail,
                                 e.get("metro", ""))
        if job is not None:
            meta = {"title": job.title, "company": e["company"], "date_posted": job.posted_at}
            fetch_posting.save_posting(path, job.url, meta, job.description)
            print(f"       the link gave '{status}'; saved from the employer's "
                  f"{job.ats} board: {on_board(job)} -> {e['posting']}")
            continue
        stuck += 1
        print(f"       NEEDS A BROWSER OR A PASTE -- the link gave '{status}', and {why}")
    return 2 if stuck else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--digest", help="path to a digest (default: the newest)")
    ap.add_argument("--date", help="digest date, YYYY-MM-DD")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--pending", action="store_true",
                    help="only entries whose PDF and .tex are not both filed yet, "
                         "or whose letter is not")
    ap.add_argument("--verdicts", action="store_true",
                    help="print the marks as a section for profile/feedback.md")
    ap.add_argument("--fetch", action="store_true",
                    help="save each apply's posting, from the employer's board if the "
                         "link fails")
    ap.add_argument("--outcomes", action="store_true",
                    help="what came of each application in profile/applications.yaml, "
                         "beside what its digest said")
    args = ap.parse_args()

    if args.outcomes:
        o = outcomes()
        if args.json:
            print(json.dumps(o, indent=2, ensure_ascii=False))
            return 1 if o["problem"] else 0
        return print_outcomes(o)

    if args.digest:
        path = args.digest
    elif args.date:
        path = os.path.join(DIGESTS, args.date + ".md")
    else:
        path = newest_digest()
    if not os.path.exists(path):
        raise SystemExit(f"No such digest: {path}")

    result = parse(path)
    if args.pending:
        # A filed resume whose letter is still to write stays: the letter is pending.
        result["apply"] = [e for e in result["apply"] if not e["already_built"]
                           or (e["marked_letter"] and not e["letter_built"])]
        result["letters"] = [e for e in result["letters"] if not e["letter_built"]]

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    if args.verdicts:
        print(verdicts(result), end="")
        return 0
    if args.fetch:
        print(f"digest    : {result['digest']}")
        return fetch_postings(result["apply"])

    print(f"digest    : {result['digest']}")
    print(f"entries   : {result['total_entries']}")
    print(f"apply     : {len(result['apply'])}"
          + ("  (pending only)" if args.pending else ""))
    print(f"letters   : {len(result['letters'])}")
    if result["unmarked"]:
        nums = ", #".join(str(e["n"]) for e in result["unmarked"])
        print(f"unmarked  : {len(result['unmarked'])}  (#{nums})")
    print()

    for e in result["apply"]:
        state = "built" if e["already_built"] else "TO BUILD"
        print(f"  #{e['n']:<3} {e['company']} - {e['title']}")
        print(f"       {e['score']} - {e['metro']}"
              + (f" - {e['comp']}" if e["comp"] else "")
              + f" - suggests {e['suggested_variant'] or '?'}"
              + ("  [snippet]" if e["snippet"] else ""))
        print(f"       -> {e['pdf']}  [{state}]")
        if e["marked_letter"]:
            print(f"       -> {e['letter_pdf']}  "
                  f"[{'written' if e['letter_built'] else 'TO WRITE'}]")
        if e["folder_note"]:
            print(f"       !! {e['folder_note']}")
        print()

    for e in result["conflicts"]:
        ticked = " and ".join(name for name, on in (("apply", e["marked_apply"]),
                                                    ("cover letter", e["marked_letter"])) if on)
        print(f"  CONFLICT #{e['n']} {e['company']} - {ticked} ticked with skip")
    for e in result["letter_only"]:
        print(f"  LETTER ONLY #{e['n']} {e['company']} - cover letter ticked, apply not")
    if not result["apply"]:
        print("  nothing to build" if args.pending else "  nothing marked apply")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
