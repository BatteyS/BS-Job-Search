"""The commands the skills and the documents give, against the scripts they name:
a renamed script or option would otherwise show only when Claude or a user runs it."""

from __future__ import annotations

import ast
import os
import re
from glob import glob

import pytest

from helpers import ROOT

SKILLS = sorted(os.path.relpath(p, ROOT) for p in
                glob(os.path.join(ROOT, ".claude", "skills", "*", "SKILL.md")))
DOCUMENTS = [*SKILLS, "README.md", "ARCHITECTURE.md", os.path.join("examples", "README.md")]

FENCED = re.compile(r"^[ \t]*```[^\n]*\n(.*?)^[ \t]*```", re.S | re.M)
SCRIPT = re.compile(r"(?<![\w./-])((?:scripts|ui|tests)/)?([a-z_]+\.py)(?![\w.])([^\n]*)")
OPTION = re.compile(r"(?<!\S)--?[a-z][a-z-]*")


def commands(text: str) -> list[tuple[str, list[str]]]:
    """(script, its options) of each command in code, a block or `a span`. A line
    that ends in a backslash goes on in the next, as a span may too."""
    blocks = FENCED.findall(text)
    spans = re.findall(r"`([^`]+)`", FENCED.sub("", text))
    code = [re.sub(r"\\\n\s*", " ", b) for b in blocks] + [" ".join(s.split()) for s in spans]
    return [((folder or "") + name, OPTION.findall(re.sub(r'"[^"]*"', '""', rest)))
            for c in code for folder, name, rest in SCRIPT.findall(c)]


def script_path(script: str) -> str | None:
    """Where the script is. One named without its folder is in any of the three."""
    names = [script] if "/" in script else [f"{d}/{script}" for d in ("scripts", "ui", "tests")]
    return next((p for p in (os.path.join(ROOT, n) for n in names) if os.path.isfile(p)), None)


def options(path: str) -> set[str]:
    """The options a script takes, read from its source and not by running it. A
    script without argparse compares sys.argv with them itself."""
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    adds = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute) and n.func.attr == "add_argument"]
    named = [a for n in adds for a in n.args] if adds else ast.walk(tree)
    return {"-h", "--help"} | {a.value for a in named if isinstance(a, ast.Constant)
                               and isinstance(a.value, str) and a.value.startswith("-")}


def problems(text: str) -> list[str]:
    out = []
    for script, given in commands(text):
        path = script_path(script)
        if not path:
            out.append(f"{script} does not exist")
            continue
        out += [f"{script} has no {o}" for o in given if o not in options(path)]
    return out


def read(document: str) -> str:
    with open(os.path.join(ROOT, document), encoding="utf-8") as fh:
        return fh.read()


@pytest.mark.parametrize("document", DOCUMENTS)
def test_every_command_names_a_script_and_options_that_exist(document):
    text = read(document)
    assert commands(text), "no command was found, so this checked nothing"
    assert problems(text) == []


def test_a_wrong_script_or_option_is_found():
    text = ("Run `python scripts/no_such.py`, or `doctor.py --quick`.\n\n"
            "```bash\npython scripts/build_resume.py --manifest plan.json \\\n"
            "    --firm \"A --b C\" --title \"T\"\n```\n")
    assert problems(text) == ["scripts/build_resume.py has no --firm",
                              "scripts/no_such.py does not exist", "doctor.py has no --quick"]


@pytest.mark.parametrize("document", SKILLS)
def test_no_skill_builds_the_path_of_a_posting_itself(document):
    """The builders clean the company and the title. A path made of the raw names
    ("Acme Health, Inc.") is another folder, where no builder looks."""
    assert not re.search(r'--out\s+"?(?:Applications/|<the role)', read(document))
