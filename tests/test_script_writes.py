"""The scripts .claude/settings.json approves run with no card, so none of them
may write where a run's own guard would ask: over the code, the instructions,
the settings, the saved keys or the page's own records. Each script here runs in
a scratch copy of the project, which is how a test gets its own folders: no
option or variable moves them."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

from helpers import EXAMPLES, ROOT, needs_latex  # first: it puts scripts/ on the path

import build_prep
import build_resume

# What each option of an approved script is. A WRITE names where something is
# written and is run against code below; a NAME becomes part of a file's name
# under Applications/; the rest only read, or are a value or a switch. A new
# option, or a newly approved script, fails until it is put in one of these.
# resolve_ats is not approved any more; its limits are still tested here.
WRITES = {
    "extract_text": {"--out": ["data/in.txt", "--out", "{}"]},
    "fetch_posting": {"--out": ["--url", "http://127.0.0.1/", "--out", "{}"]},
    "resolve_ats": {"--out": ["data/in.txt", "--out", "{}"]},
    "fetch_jobs": {"--out-dir": ["--out-dir", "{}"], "--db": ["--db", "{}"]},
    "build_resume": {"--out": ["--all", "--out", "../../{}"]},
    "build_letter": {"--out": ["--letter", "none.json", "--out", "../../{}"]},
}
NAMES = {"build_resume": {"--company", "--title"}, "build_letter": {"--company", "--title"},
         "build_prep": {"--company", "--title"}, "fetch_posting": {"--company", "--title"}}
OTHERS = {
    "extract_text": "path",
    "fetch_posting": "--url --min-chars --timeout",
    "fetch_jobs": "--clusters --all-clusters --companies --clusters-file --filters --workers "
                  "--metros --remote --ats --limit-companies --max-age-days --no-enrich "
                  "--sources --jobspy-results --ignore-seen --dry-run --preview --verbose",
    "build_resume": "--manifest --all --variant --max-pages --master --contact",
    "build_letter": "--letter --posting --check --master --story --contact",
    "build_prep": "--prep --posting --check --master --story",
    "digest_applies": "--digest --date --json --pending --verdicts --fetch --outcomes",
    "ats_check": "--jd --resume --master --company --top --json",
    "doctor": "",
    "detect_ats": "domains --name --workers",
    "probe_workday": "tenants --name",
    "try_titles": "titles --clusters-file --clusters",
}
GUARDED = ("scripts", ".claude", "data", "sources")
# The user's own records and keys, in folders these scripts may write to.
KEPT = {"extract_text": ["data/ui-remote.json", "data/UI-Runs.json"],
        "fetch_posting": ["data/ui-remote.json"],
        "resolve_ats": ["sources/adzuna.local.yaml", "data/seen.sqlite"]}


def approved() -> list[str]:
    with open(os.path.join(ROOT, ".claude/settings.json"), encoding="utf-8") as fh:
        allow = json.load(fh)["permissions"]["allow"]
    names = []
    for rule in allow:
        if not rule.startswith("Bash("):
            continue
        m = re.fullmatch(r"Bash\((?:uv run )?python scripts/(\w+)\.py:\*\)", rule)
        assert m, f"an approval of a kind this test does not know: {rule}"
        names.append(m.group(1))
    return sorted(set(names))


def options_of(script: str) -> set[str]:
    """Every argument the script declares: its long name, or a positional's."""
    with open(os.path.join(ROOT, "scripts", f"{script}.py"), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    found = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("add_argument", "add_parser")):
            flags = [a.value for a in node.args if isinstance(a, ast.Constant)]
            long = [f for f in flags if f.startswith("--")]
            found.add((long or flags)[0])
    return found


@pytest.mark.parametrize("script", approved())
def test_every_option_of_an_approved_script_is_accounted_for(script):
    assert script in OTHERS or script in WRITES, f"{script} is approved but not listed"
    known = set(OTHERS.get(script, "").split()) | set(WRITES.get(script, {})) \
        | NAMES.get(script, set())
    assert options_of(script) == known


def scratch(tmp_path):
    project = tmp_path / "project"
    shutil.copytree(os.path.join(ROOT, "scripts"), project / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__"))
    for folder in (".claude", "data", "sources", "Applications", "Resume/LaTeX"):
        (project / folder).mkdir(parents=True)
    shutil.copy(os.path.join(ROOT, ".claude/settings.json"), project / ".claude")
    for name in ("template.tex", "letter.tex"):
        shutil.copy(os.path.join(ROOT, "Resume/LaTeX", name), project / "Resume/LaTeX")
    (project / "data" / "in.txt").write_text("# only comments\n" * 8, encoding="utf-8")
    return project


def guarded(project) -> dict:
    """Every file a script must not change, by its bytes' hash."""
    found = {}
    for top in (*GUARDED, "Resume/LaTeX/template.tex", "Resume/LaTeX/letter.tex"):
        path = project / top
        for f in ([path] if path.is_file() else path.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                found[str(f.relative_to(project))] = hashlib.sha256(f.read_bytes()).hexdigest()
    return found


def run(project, script: str, args: list[str]):
    return subprocess.run([sys.executable, str(project / "scripts" / f"{script}.py"), *args],
                          cwd=project, capture_output=True, text=True, timeout=120)


def targets(option: str, template: list[str]) -> list[str]:
    if option == "--out-dir":
        return ["scripts", ".claude", "data/../scripts"]
    if any(a.startswith("../../") for a in template):     # a base name, in Resume/LaTeX
        return ["scripts/x", ".claude/x"]
    return ["scripts/x.py", ".claude/settings.json", "data/../scripts/x.py"]


CASES = [(s, o, t) for s, options in WRITES.items() for o, a in options.items()
         for t in targets(o, a) + KEPT.get(s, [])]


@pytest.mark.parametrize("script, option, target", CASES)
def test_an_approved_script_refuses_to_write_over_code_or_records(tmp_path, script, option, target):
    project = scratch(tmp_path)
    before = guarded(project)
    r = run(project, script, [a.format(target) for a in WRITES[script][option]])
    assert r.returncode != 0 and f"{option} must be" in r.stderr, r.stdout + r.stderr
    assert guarded(project) == before


@pytest.mark.parametrize("out", ["template", "Letter", "../template", "a/b", "a\\b", "..",
                                 "x..y", "/tmp/x", "C:x", "&x", "-x"])
@pytest.mark.parametrize("script, args", [("build_resume", ["--all"]),
                                          ("build_letter", ["--letter", "none.json"])])
def test_a_build_takes_only_a_plain_base_name(tmp_path, script, args, out):
    r = run(scratch(tmp_path), script, [*args, f"--out={out}"])
    assert r.returncode != 0 and "--out must be" in r.stderr, r.stdout + r.stderr


@pytest.mark.parametrize("out", ["editing_cv", "cv_generated", "demo_nurse_resume_0",
                                 "my resume v2.1"])
def test_the_names_the_skills_use_are_plain(out):
    assert build_resume.plain_basename(out)


@pytest.mark.parametrize("args", [["--out-dir", "data/sub"],
                                  ["--db", "data/x.sqlite"], []])
def test_the_scan_still_writes_under_data(tmp_path, args):
    r = run(scratch(tmp_path), "fetch_jobs", args)     # stops later: no profile here
    assert "must be" not in r.stderr and "filters.yaml" in r.stderr, r.stdout + r.stderr


# A company and a title come from a posting, and become part of a path.
HOSTILE = ["--company", "../../scripts", "--title", "../../.claude/settings.json"]


def test_a_prep_sheet_is_filed_under_applications_whatever_it_is_called(tmp_path):
    project, src = scratch(tmp_path), os.path.join(EXAMPLES, "nurse-sacramento")
    with open(os.path.join(src, "demo", "demo.json"), encoding="utf-8") as fh:
        prep = json.load(fh)["preps"][0]
    posting = os.path.join(src, "demo", "Applications", prep["company"],
                           f"{prep['title']} - posting.txt")
    before = guarded(project)
    r = run(project, "build_prep",
            ["--prep", os.path.join(src, "demo", prep["prep"]), *HOSTILE, "--posting", posting,
             "--master", os.path.join(src, "master.md"), "--story", os.path.join(src, "story.md")])
    assert r.returncode == 0 and guarded(project) == before, r.stdout + r.stderr
    assert list((project / "Applications").rglob("*.md"))


@needs_latex
def test_a_resume_is_filed_under_applications_whatever_it_is_called(tmp_path):
    project, src = scratch(tmp_path), os.path.join(EXAMPLES, "nurse-sacramento")
    before = guarded(project)
    r = run(project, "build_resume", ["--all", *HOSTILE, "--master", os.path.join(src, "master.md"),
                                      "--contact", os.path.join(src, "contact.md")])
    assert guarded(project) == before, r.stdout + r.stderr
    assert list((project / "Applications").rglob("*.tex")), r.stdout + r.stderr


@pytest.mark.parametrize("name", [
    "../../scripts/x", "..", ".", "../..", "/etc/x", "a/../../scripts", "..\\..\\scripts",
    "C:\\x", "scripts/doctor.py", " .. ", "a\n/../b", ". ./x", "~/x", "",
])
def test_a_company_or_title_cannot_leave_applications(name):
    # What a posting is called becomes a folder and a file name (NAMES above).
    base = os.path.join(ROOT, "Applications")
    safe = build_resume.safe_name(name)
    assert "/" not in safe and "\\" not in safe and safe not in (".", "..")
    filed = os.path.normpath(os.path.join(base, safe, safe + " - cover letter.tex"))
    assert filed.startswith(base + os.sep)
    assert os.path.normpath(build_prep.sheet_path(name, name)).startswith(base + os.sep)
