"""Copy the shareable part of this workflow into a new folder, and check that
nothing personal goes with it.

    python scripts/export_template.py ../job-search-template
    python scripts/export_template.py --check

What is shared is the engine: scripts, skills, presets, templates, examples,
tests, and docs -- ENGINE below. A profile never is: profile/, content/master.md
and story.md, contact details, API keys, digests, applications, and the company
lists in sources/. Only files git tracks are exported, and only once they are
committed, so the export is a commit and not whatever happens to be on disk.

Before anything is written, every file that would be shared is checked for
personal data:

  * email addresses, apart from example.com ones;
  * phone numbers, apart from the 555 numbers in the examples;
  * the name, email, phone, and links in content/contact.local.md, and the
    employers and schools in content/master.md, when those files exist;
  * this Mac's tailnet address (<mac>.<tailnet>.ts.net), each of its two
    names, and the Tailscale login, from data/ui-remote.json, which
    ui/phone.py writes when phone access is set up.

A hit stops the export and names the file and line. `--check` runs the check on
this copy without writing anything, untracked engine files included; CI runs it
on every push. In the repository the template comes from, that is the whole
check. In a copy made from the template it looks only for email addresses and
phone numbers: the files there are the template's own, so an employer called
Target, or a user called Mark, would be found in them with nothing wrong.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_resume import contact_header, parse_master  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# What a copy of the workflow is made of. Everything else stays private.
ENGINE = [
    ".claude/settings.json", ".claude/skills/*", ".github/*",
    ".gitattributes", ".gitignore", ".python-version",
    "ARCHITECTURE.md", "CLAUDE.md", "LICENSE", "README.md",
    "pyproject.toml", "uv.lock", "start.command", "start.cmd", "install.sh", "install.ps1",
    "content/contact.example.md", "content/story.example.md",
    "examples/*", "presets/*", "scripts/*", "tests/*", "ui/*",
    "sources/adzuna.example.yaml", "sources/usajobs.example.yaml",
    "Resume/LaTeX/template.tex", "Resume/LaTeX/letter.tex",
]

# Tests of this repository's own tooling, which the template does not get.
PRIVATE = ["tests/test_export_due.py"]

# Where ui/phone.py records phone access (core.REMOTE), per machine and never
# tracked: this Mac's tailnet address and the Tailscale login the page answers.
REMOTE = "data/ui-remote.json"

# A line that may name a person: the copyright holder.
ALLOWED_LINES = {"LICENSE": re.compile(r"^Copyright \(c\) ")}
# Machine-written files that hold only hashes and versions.
NOT_SCANNED = {"uv.lock"}

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Not addresses: the examples' own, GitHub's for git, and the @2x.png that names
# a Retina image (ui/icon.py's iconset).
SAFE_EMAIL = re.compile(r"@example\.(com|org|net)$|^git@github\.com$|@\dx\.png$", re.I)
# Between two words of a name: a space, or a line end and what the next line opens
# with in a comment, a quote or a heading.
GAP = r"(?:[^\S\n]+|[^\S\n]*\n(?:[#>*]|//|[^\S\n])*)"
PHONE = re.compile(r"(?<![\d.])\(?(\d{3})(?:\)[ .-]?|[ .-])(\d{3})[ .-]\d{4}(?!\d|\.\d)")


def is_engine(path: str) -> bool:
    return path not in PRIVATE and any(fnmatch.fnmatch(path, pattern) for pattern in ENGINE)


def is_source() -> bool:
    """True in the repository the template is exported from, the only one with
    the files the export leaves out."""
    return any(os.path.exists(os.path.join(ROOT, p)) for p in PRIVATE)


def git_files(*args: str) -> list[str]:
    # -z: without it git puts a name with an accent in quotes, as number codes.
    out = subprocess.run(["git", "ls-files", "-z", *args], cwd=ROOT, capture_output=True,
                         check=True).stdout
    return [p for p in os.fsdecode(out).split("\0") if p and is_engine(p)
            and os.path.isfile(os.path.join(ROOT, p))]


def personal_terms(phone_only: bool = False) -> list[tuple[str, re.Pattern]]:
    """(what it is, pattern) for everything that would identify this copy's
    user, read from their own files. With `phone_only`, just their phone number,
    which no ordinary word can match; scan() finds any email by itself. Stops if a file that holds such details is
    there but cannot be read: with nothing to look for, everything would pass."""
    found: list[tuple[str, str]] = []
    contact = os.path.join(ROOT, "content/contact.local.md")
    if os.path.exists(contact):
        front, problem = contact_header(contact)
        if problem:
            raise SystemExit(
                f"content/contact.local.md {problem}. Your name, email, phone and links "
                "are read from there, so the check for personal data cannot look for "
                "them, and nothing was checked or copied. Fix the header (see "
                "content/contact.example.md) and run this again.")
        front = {k: v.strip("\"'") for k, v in front.items()}
        for key in ("name", "email", "phone", "linkedin", "github", "website", "portfolio"):
            value = str(front.get(key) or "").strip()
            if key in ("linkedin", "github", "website", "portfolio"):
                # A shared file may write the same link shorter.
                value = re.sub(r"^(?:https?://)?(?:www\.)?", "", value, flags=re.I).rstrip("/")
            if value:
                found.append((f"your {key}", value))
        for part in str(front.get("name") or "").split():
            part = part.strip('.,;:()"')                # "Maria Santos, RN"
            if len(part) >= 3:
                found.append(("a part of your name", part))
    master = os.path.join(ROOT, "content/master.md")
    if os.path.exists(master):
        _, entries = parse_master(master)
        for e in entries:
            # Bare-bullet sections (Skills) have no heading to name anyone.
            if e.meta.get("list"):
                continue
            if e.employer and len(e.employer) >= 3:
                kind = e.section.lower()
                found.append((f"{'an' if kind[:1] in 'aeiou' else 'a'} {kind} entry in "
                              "master.md", e.employer))
    remote = os.path.join(ROOT, REMOTE)
    if os.path.exists(remote):
        try:
            with open(remote, encoding="utf-8") as fh:
                access = json.load(fh)
        except ValueError:
            access = None
        if not isinstance(access, dict):
            raise SystemExit(f"{REMOTE} cannot be read, so the check cannot look for this "
                             "Mac's tailnet address. Set phone access up again with "
                             "`sh install.sh --phone`, or turn it off with "
                             "`uv run python ui/phone.py disable`.")
        # Only this Mac's address and its names. A pattern for every *.ts.net
        # name would also stop the made-up one the phone tests use.
        host = str(access.get("host") or "").strip()
        if host:
            found.append(("your Mac's address on your tailnet", host))
            mac, _, rest = host.partition(".")
            for label, part in (("your Mac's name on your tailnet", mac),
                                ("your tailnet's name", rest.partition(".")[0])):
                if len(part) >= 3:
                    found.append((label, part))
        login = str(access.get("login") or "").strip()
        if login:
            found.append(("your Tailscale login", login))
    if phone_only:
        # Not the example's 555 number, in a contact file not filled in yet. Only the
        # exchange, the middle three digits, tells: a real number can end in 5553.
        found = [(label, term) for label, term in found
                 if label == "your phone" and re.sub(r"\D", "", term)[-7:-4] != "555"]
    terms = [(label, re.compile(rf"(?<!\w){GAP.join(map(re.escape, term.split()))}(?!\w)", re.I))
             for label, term in found]
    # The phone by its digits too, however they are separated.
    digits = re.sub(r"\D", "", dict(found).get("your phone", "")).lstrip("1")
    if len(digits) >= 7:
        terms.append(("your phone", re.compile(r"(?<!\d)1?\W{0,3}" + r"\W{0,3}".join(digits)
                                               + r"(?!\d)")))
    return terms


def scan(base: str, files: list[str],
         terms: list[tuple[str, re.Pattern]]) -> list[str]:
    """Every line in `files` that carries personal data, as 'path:line: what'. A
    term may run over a line end; it is named by the line it starts on."""
    hits = []
    for rel in files:
        for label, rx in terms:
            if rx.search(rel):
                hits.append(f"{rel}: the path holds {label}")
        if rel in NOT_SCANNED:
            continue
        with open(os.path.join(base, rel), "rb") as fh:
            data = fh.read()
        try:
            lines = data.decode("utf-8").splitlines()
        except UnicodeDecodeError:
            if b"\0" in data:
                continue                            # binary: nothing to read
            lines = data.decode("utf-8", errors="replace").splitlines()
        allowed = ALLOWED_LINES.get(rel)
        if allowed:
            lines = ["" if allowed.search(line) else line for line in lines]
        found: list[tuple[int, str]] = []
        for n, line in enumerate(lines, 1):
            for m in EMAIL.finditer(line):
                if not SAFE_EMAIL.search(m.group()):
                    found.append((n, f"an email address, {m.group()}"))
            for m in PHONE.finditer(line):
                if "555" not in m.groups():
                    found.append((n, f"a phone number, {m.group()}"))
        text = "\n".join(lines)
        for label, rx in terms:
            # The phone's pattern can start on the line end before the number.
            found += [(n, label) for n in sorted({
                text.count("\n", 0, m.start() + re.match(r"\W*", m.group()).end()) + 1
                for m in rx.finditer(text)})]
        hits += [f"{rel}:{n}: {what}" for n, what in sorted(found, key=lambda f: f[0])]
    return hits


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dest", nargs="?", help="a new, empty folder to export into")
    ap.add_argument("--check", action="store_true",
                    help="check this copy's engine files and write nothing")
    args = ap.parse_args()
    if not args.check and not args.dest:
        ap.error("give a folder to export into, or --check")

    if args.check:
        files = git_files("--cached", "--others", "--exclude-standard")
    else:
        files = git_files()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", *files], cwd=ROOT,
                               capture_output=True, text=True).stdout.strip()
        if dirty:
            raise SystemExit("These engine files have uncommitted changes; commit them "
                             "first, so the export matches a commit:\n" + dirty)

    hits = scan(ROOT, files, personal_terms(phone_only=args.check and not is_source()))
    if hits:
        print("Personal data in files that would be shared:", file=sys.stderr)
        for h in hits:
            print(f"  {h}", file=sys.stderr)
        return 1
    if args.check:
        print(f"{len(files)} engine files checked; nothing personal found.")
        return 0

    dest = os.path.abspath(args.dest)
    if os.path.exists(dest) and os.listdir(dest):
        raise SystemExit(f"{dest} is not empty; give a new folder.")
    for rel in files:
        target = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(os.path.join(ROOT, rel), target)
    print(f"Copied {len(files)} engine files to {dest}, checked for personal data.")
    print("To publish it as a new repository, with fresh history:")
    print(f"  cd {dest}")
    print("  git init -b main && git add -A && git commit -m 'Initial commit'")
    print("  gh repo create <name> --public --source . --push")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
