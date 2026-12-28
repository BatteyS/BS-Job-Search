"""The resume builder: reading master.md, its dates, and fitting the page."""

from __future__ import annotations

import json
import os
import shutil
import sys

import pytest

import build_resume
from helpers import ROOT, example, needs_latex, run
from build_resume import (check_dates, creates_gap, find_entry, master_format,
                          normalize_sections, parse_master, parse_span)

EXAMPLES = {"nurse-sacramento": (2, 1), "product-marketer-chicago": (4, 2)}


def entries_of(path: str):
    front, entries = parse_master(path)
    normalize_sections(entries)
    return front, entries


@pytest.mark.parametrize("name", EXAMPLES)
def test_examples_parse_as_text_with_readable_dates(name):
    path = example(name, "master.md")
    front, entries = entries_of(path)
    roles = [e for e in entries if e.section == "Experience"]
    assert len(roles) == EXAMPLES[name][0]
    assert master_format(path, front)[0] == "text"
    check_dates(entries)


def test_an_exact_title_picks_the_role_a_promotion_contains():
    """"Product Marketing Manager" is inside "Senior Product Marketing Manager",
    so a substring match alone could never pick the earlier role."""
    _, entries = entries_of(example("product-marketer-chicago", "master.md"))
    junior = find_entry(entries, "Experience", "Brightline", "Product Marketing Manager")
    assert junior.role == "Product Marketing Manager" and "2019" in junior.dates
    senior = find_entry(entries, "Experience", "Brightline", "Senior Product")
    assert senior.role == "Senior Product Marketing Manager"
    with pytest.raises(SystemExit, match="matched 2 roles"):
        find_entry(entries, "Experience", "Brightline", "Marketing")


def test_date_spans():
    assert parse_span("May 2022 - May 2024") == (2022 * 12 + 5, 2024 * 12 + 5)
    assert parse_span("Jan 2023 – Present")[0] == 2023 * 12 + 1
    start, end = parse_span("Sept. 2019 - Dec 2022")
    assert end - start == 39
    assert parse_span("sometime in 2020") is None
    assert parse_span("") is None


def test_unreadable_dates_stop_the_build(tmp_path):
    p = tmp_path / "master.md"
    p.write_text("# Experience\n\n## Acme | Analyst | for a while\n\n- [P1] Did things.\n",
                 encoding="utf-8")
    _, entries = entries_of(str(p))
    with pytest.raises(SystemExit, match="cannot read"):
        check_dates(entries)


def test_dropping_a_middle_role_opens_a_gap(tmp_path):
    p = tmp_path / "master.md"
    p.write_text("# Experience\n\n"
                 "## A | Analyst | Jan 2024 – Present\n\n- [P1] One.\n\n"
                 "## B | Analyst | Jan 2022 – Dec 2023\n\n- [P1] Two.\n\n"
                 "## C | Analyst | Jan 2020 – Dec 2021\n\n- [P1] Three.\n", encoding="utf-8")
    _, entries = entries_of(str(p))
    roles = [e for e in entries if e.section == "Experience"]
    assert not creates_gap(roles)
    assert creates_gap([roles[0], roles[2]])


@needs_latex
@pytest.mark.parametrize("name", EXAMPLES)
def test_examples_build_to_their_page_limit(name, tmp_path):
    # Built in a copy of the engine, so the .tex, log and PDF stay out of this repo's Resume/.
    shutil.copytree(os.path.join(ROOT, "scripts"), tmp_path / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "Resume/LaTeX").mkdir(parents=True)
    shutil.copy(os.path.join(ROOT, "Resume/LaTeX/template.tex"), tmp_path / "Resume/LaTeX")
    code, out = run("build_resume", "--all", "--master", example(name, "master.md"),
                    "--contact", example(name, "contact.md"), cwd=str(tmp_path))
    assert code == 0, out
    pages = EXAMPLES[name][1]
    assert f"pages     : {pages} (limit {pages})" in out


def test_a_compiler_hook_replaces_pdflatex(tmp_path, monkeypatch):
    """A host without pdflatex runs TeX itself: compile_pdf calls its COMPILER and reads
    the page count from the log it writes, as it does after pdflatex."""
    calls = []

    def compiler(texpath, build):
        calls.append((texpath, build))
        (tmp_path / "cv.pdf").write_bytes(b"%PDF-1.5 not a real one")
        (tmp_path / "cv.log").write_text("Output written on cv.pdf (2 pages, 1234 bytes).\n")
        return "This is pdfTeX\n"

    monkeypatch.setattr(build_resume, "BUILD", str(tmp_path))
    monkeypatch.setattr(build_resume, "COMPILER", compiler)
    assert build_resume.compile_pdf(str(tmp_path / "cv.tex")) == (True, 2, "")
    assert calls == [(str(tmp_path / "cv.tex"), str(tmp_path))]


def test_a_compiler_hook_that_writes_no_pdf_reports_the_tex_errors(tmp_path, monkeypatch):
    (tmp_path / "cv.pdf").write_bytes(b"the last build's")   # must not pass for this one
    monkeypatch.setattr(build_resume, "BUILD", str(tmp_path))
    monkeypatch.setattr(build_resume, "page_count", lambda pdf: (1, ""))
    monkeypatch.setattr(build_resume, "COMPILER",
                        lambda texpath, build: "cv.tex:12: Undefined control sequence\nother\n")
    ok, pages, err = build_resume.compile_pdf(str(tmp_path / "cv.tex"))
    assert (ok, pages) == (False, 0) and err == "cv.tex:12: Undefined control sequence"


def test_compiler_output_is_read_with_bad_bytes_replaced(tmp_path, monkeypatch):
    seen = []

    def fake_run(cmd, **kw):
        seen.append(kw)
        return type("R", (), {"stdout": "ok", "stderr": "", "returncode": 0})()

    monkeypatch.setattr(build_resume.subprocess, "run", fake_run)
    monkeypatch.setattr(build_resume.latex, "pdflatex", lambda: "pdflatex")
    build_resume.run_pdflatex(str(tmp_path / "a.tex"), str(tmp_path))
    build_resume.page_count(str(tmp_path / "a.pdf"))
    assert seen and all(kw.get("errors") == "replace" for kw in seen)


@needs_latex
def test_a_long_path_does_not_cut_the_tex_error_short(tmp_path, monkeypatch):
    folder = tmp_path / ("long" * 15)
    folder.mkdir()
    monkeypatch.setattr(build_resume, "BUILD", str(folder))
    (folder / "cv.tex").write_text("\\documentclass{article}\\begin{document}\u4e8c\\end{document}",
                                   encoding="utf-8")
    assert "U+4E8C" in build_resume.compile_pdf(str(folder / "cv.tex"))[2]


def test_an_entry_without_bullets_has_no_empty_list(tmp_path):
    p = tmp_path / "master.md"
    p.write_text("# Experience\n\n## Acme | Analyst | 2024 – Present\n\n- [S] Kept.\n\n"
                 "# Licenses\n\n## PE License | Texas | 2024\n", encoding="utf-8")
    _, entries = entries_of(str(p))
    plan = build_resume.plan_everything(entries)
    assert [b.text for b in plan.experience[0].bullets] == ["Kept."]
    assert "itemize" not in build_resume.render_entry(plan.extra["Licenses"][0],
                                                      build_resume.Fmt("text"))


def test_a_relevant_role_without_bullets_is_as_thin_as_one_with_one():
    roles = [build_resume.Entry("Experience", ["Acme", "Analyst"]),
             build_resume.Entry("Experience", ["Beta", "Clerk"], meta={"additional": True})]
    plan = build_resume.Plan(variant="split", experience=roles)
    assert build_resume.thin_relevant_roles(plan) == roles[:1]


def test_the_report_says_what_was_cut_and_what_did_not_build(tmp_path, monkeypatch, capsys):
    def compiler(texpath, build):
        tex = open(texpath, encoding="utf-8").read()
        if "Broken" in tex:
            return "cv.tex:9: Bad character\n"
        (tmp_path / "cv.pdf").write_bytes(b"%PDF-1.5 not a real one")
        (tmp_path / "cv.log").write_text(
            f"Output written on cv.pdf ({2 if 'Later' in tex else 1} pages, 1234 bytes).\n")
        return ""

    for name in ("BUILD", "LATEX", "PDFDIR"):
        monkeypatch.setattr(build_resume, name, str(tmp_path))
    monkeypatch.setattr(build_resume, "COMPILER", compiler)
    monkeypatch.setattr(build_resume.shutil, "copy", lambda *a: None)
    master, plan = tmp_path / "master.md", tmp_path / "plan.json"
    master.write_text("# Experience\n\n## Acme | Analyst | 2024 – Present\n\n"
                      "- [P1] One.\n- [P1] Two.\n- [P1] Three.\n", encoding="utf-8")
    plan.write_text(json.dumps({
        "experience": [{"employer": "Acme", "bullets": [
            {"match": "One", "text": "Cut CO₂ at ≥3 sites"}, {"match": "Two", "text": "Later"}]}],
        "fill": [{"employer": "Acme", "bullets": [{"match": "Three", "text": "Broken"}]}]}),
        encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "build_resume.py", "--manifest", str(plan), "--out", "cv", "--master", str(master),
        "--contact", example("nurse-sacramento", "contact.md")])
    assert build_resume.main() == 0
    out = capsys.readouterr().out
    assert out.count("[CUT") == 1 and "[CUT - did not reach the page]\n    was: Two." in out
    assert "[did not build: cv.tex:9: Bad character]" in out and "[no room]" not in out
