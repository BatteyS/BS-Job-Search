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
                          normalize_sections, numbers, parse_master, parse_span,
                          read_master, resolve_manifest)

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
                      "- [P1] One, at 3 sites.\n- [P1] Two.\n- [P1] Three.\n", encoding="utf-8")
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


def master_of(tmp_path, text: str) -> str:
    p = tmp_path / "master.md"
    p.write_text(text, encoding="utf-8")
    return str(p)


def acme(tmp_path, *bullets: str):
    """The entries of a master.md with one role and these bullets."""
    lines = "\n".join(f"- [P1] {b}" for b in bullets)
    return entries_of(master_of(
        tmp_path, f"# Experience\n\n## Acme | Analyst | 2024 – Present\n\n{lines}\n"))[1]


def rewrite(match: str, text: str) -> dict:
    return {"experience": [{"employer": "Acme", "bullets": [{"match": match, "text": text}]}]}


def test_a_rewrite_may_not_hold_a_number_its_bullet_lacks(tmp_path):
    entries = acme(tmp_path, "Trained people", "Trained 25 people on CO₂ sensors, saving $1.2M")
    with pytest.raises(SystemExit, match="says 250, 9000000, which is not in the bullet"):
        resolve_manifest(entries, rewrite("Trained people", "Managed 250 people, saved $9M"),
                         "text")
    with pytest.raises(SystemExit, match="says 1000000"):
        resolve_manifest(entries, rewrite("Trained people", "Saved a million dollars"), "text")
    same = "Taught twenty-five people to use CO2 sensors, a 1.2 million dollar saving"
    plan = resolve_manifest(entries, rewrite("Trained 25", same), "text")
    assert plan.experience[0].bullets[0].text == same


@pytest.mark.parametrize("text, found", [
    ("twenty-five nurses", {"25"}), ("two hundred and fifty thousand", {"250000"}),
    ("a million, and a hundred", {"1000000", "100"}), ("two dozen", {"24"}),
    ("$1.2M", {"1200000"}), (r"\$1.2 million", {"1200000"}), ("1,200,000", {"1200000"}),
    ("between one hundred and two thousand", {"100", "2000"}),
    ("$3–5M", {"3000000", "5000000"}), ("3 to 5 million", {"3000000", "5000000"}),
    ("two or three, and one of the ten", {"2", "3", "10"}),
    ("5m of pipe, 50MW, a 401k", {"5", "50", "401"}), ("3.50 in 05/2022", {"3.50", "05", "2022"})])
def test_numbers_are_read_whole(text, found):
    assert numbers(text) == found


@pytest.mark.parametrize("text, found", [
    ("Led a team of 12 and $15M in projects", {"12", "15000000"}),
    ("a crew of 12 or $15M", {"12", "15000000"}), ("grew 5 to $15M", {"5", "15000000"}),
    ("between 3 and 5 million", {"3000000", "5000000"}),
    ("between \\$3 and \\$5M", {"3000000", "5000000"}),
    ("$3M, then $4 and $5M", {"3000000", "4000000", "5000000"}),
    ("12 sites and 5 million users", {"12", "5000000"}),
    ("12 and 15 million users", {"12", "15000000"})])
def test_only_a_range_shares_its_scale(text, found):
    assert numbers(text) == found


def test_a_head_count_beside_an_amount_stays_a_head_count(tmp_path):
    entries = acme(tmp_path, "Led a team of 12 and $15M in projects")
    same = "Led 12 people on $15M in projects"
    assert resolve_manifest(entries, rewrite("Led", same), "text").experience[0].bullets
    with pytest.raises(SystemExit, match="says 12000000"):
        resolve_manifest(entries, rewrite("Led", "Managed $12M in projects"), "text")


@pytest.mark.parametrize("one, other", [
    ("three to five million", "3-5 million"), ("between three and five million", "$3M to $5M"),
    ("twenty-five to thirty thousand", "25-30K"), ("one to two million", "$1-2M"),
    ("five to 10M", "5 million to 10 million"),
    ("between one hundred and two hundred thousand", "100,000 to 200,000"),
    ("two and a half million", "$2.5M"), ("two-and-a-half years", "2.5 years"),
    ("a million and a half", "$1.5M"), ("half a million", "$500,000"),
    ("a half-million dollars", "$500K"), ("half a dozen", "6"),
    ("$1,200.00", "$1,200"), ("4.0", "4"), ("$.5M", "$500,000"), (".5", "0.5")])
def test_equal_amounts_are_read_as_equal(one, other):
    assert numbers(one) == numbers(other) != set()
    assert build_resume.vague_amounts(one, other) == []


@pytest.mark.parametrize("claimed, source", [
    ("$5M", "$.5M"), ("$1 million", "half a million"), ("3.1", "3.10"), ("40", "4.0"),
    ("2,000 people", "two to three hundred thousand"), ("3 people", "three to five million"),
    ("$2.5M", "two million, half of it"), ("2.5", "Kept two and a half the staff")])
def test_an_amount_the_source_lacks_is_still_refused(claimed, source):
    assert numbers(claimed) - numbers(source)


def test_a_bullet_named_twice_is_refused(tmp_path):
    entries = acme(tmp_path, "Saved money", "Trained people")
    twice = {"experience": [{"employer": "Acme", "bullets": ["Saved money", "Saved"]}]}
    with pytest.raises(SystemExit, match="would print twice"):
        resolve_manifest(entries, twice, "text")
    fill = {"fill": [{"employer": "Acme", "bullets": ["Saved money", "Saved money"]}]}
    with pytest.raises(SystemExit, match="would print twice"):
        build_resume.resolve_fill(entries, fill, "text")


def test_a_leading_bracket_or_star_is_shielded_from_latex():
    fmt = build_resume.Fmt("text")
    e = build_resume.Entry("Experience", ["Acme"], [build_resume.Bullet("P1", "[Award] Won.")])
    assert r"\item {[}Award] Won." in build_resume.render_entry(e, fmt)
    assert fmt.prose("*Nature*, 2020") == "{*}Nature*, 2020"
    assert fmt.prose("**[2]** A [3]") == r"\textbf{[2]} A [3]"
    assert build_resume.Fmt("latex").prose(r"[2] R\&D") == r"{[}2] R\&D"


def report(tmp_path, monkeypatch, capsys, master: str, manifest: dict | None = None) -> tuple:
    """Build with a stand-in for pdflatex. Returns (what main printed, the .tex)."""
    def compiler(texpath, build):
        (tmp_path / "cv.pdf").write_bytes(b"%PDF-1.5 not a real one")
        (tmp_path / "cv.log").write_text("Output written on cv.pdf (1 pages, 1234 bytes).\n")
        return ""

    for name in ("BUILD", "LATEX", "PDFDIR"):
        monkeypatch.setattr(build_resume, name, str(tmp_path))
    monkeypatch.setattr(build_resume, "COMPILER", compiler)
    monkeypatch.setattr(build_resume.shutil, "copy", lambda *a: None)
    what = ["--all"]
    if manifest is not None:
        (tmp_path / "plan.json").write_text(json.dumps(manifest), encoding="utf-8")
        what = ["--manifest", str(tmp_path / "plan.json")]
    monkeypatch.setattr(sys, "argv", [
        "build_resume.py", *what, "--out", "cv", "--master", master_of(tmp_path, master),
        "--contact", example("nurse-sacramento", "contact.md")])
    assert build_resume.main() == 0
    return capsys.readouterr().out, (tmp_path / "cv.tex").read_text(encoding="utf-8")


ROLE = "# Experience\n\n## Acme | Analyst | 2024 – Present\n\n- [P1] Trained people.\n\n"


def test_headings_in_capitals_are_the_builders_own_sections(tmp_path, monkeypatch, capsys):
    out, tex = report(tmp_path, monkeypatch, capsys,
                      ROLE + "# EDUCATION\n\n## State College | B.S. | 2020\n\n"
                             "# SKILLS\n\n- [P1] Excel\n\n# Awards\n\n- [P1] A prize\n",
                      {"experience": [{"employer": "Acme", "bullets": ["Trained"]}],
                       "skills": ["Excel"]})
    assert "section{EDUCATION}" in tex and "State College" in tex and "Excel" in tex
    assert "A prize" not in tex and "not on it : Awards (in master.md)" in out


def test_lines_the_builder_cannot_read_are_named(tmp_path, monkeypatch, capsys):
    out, tex = report(tmp_path, monkeypatch, capsys, "- [P9] A note above the sections.\n\n"
                      + ROLE + "- [P2] Kept,\n  - and wrapped.\n- [p2] Lower.\n- Untagged.\n"
                      "* [P1] Star.\n- [P4] Four.\n#SKILLS\n### Sub\n\n---\n\n# Summary\n\nPlain text.\n\n# Volunteer\n\n"
                      "- Helped out.\n")
    named = out.split("cannot be read", 1)[1]
    for line in ("Acme: - [p2] Lower.", "Acme: - Untagged.", "Acme: * [P1] Star.",
                 "Acme: - [P4] Four.", "Acme: ### Sub", "Acme: #SKILLS",
                 "Summary: Plain text.",
                 "Volunteer: - Helped out."):
        assert f"  {line}\n" in named, line
    assert "A note above" not in out and "Kept, - and wrapped." in tex
    assert "Untagged" not in tex and "---" not in named


@pytest.mark.parametrize("name", EXAMPLES)
def test_every_line_of_the_examples_is_read(name):
    assert read_master(example(name, "master.md"))[2] == []


def test_quotes_round_a_header_value_are_not_part_of_it(tmp_path):
    p = tmp_path / "contact.md"
    p.write_text("---\nname: \"Jane Doe\"\nemail: 'jane@example.com'\n"
                 "location: \"Old\" Town, \"ST\"\nphone: \"\"\n---\n", encoding="utf-8")
    assert build_resume.load_contact(str(p)) == {
        "name": "Jane Doe", "email": "jane@example.com", "location": '"Old" Town, "ST"',
        "phone": ""}


def test_an_old_gap_does_not_keep_every_role_on_the_page():
    def role(name, dates):
        return build_resume.Entry("Experience", [name, "Analyst", dates],
                                  [build_resume.Bullet("P1", "One.")])
    now, old, side = (role("Now", "Jan 2023 – Present"), role("Old", "Jan 2019 – Dec 2020"),
                      role("Side", "Mar 2019 – Jun 2019"))
    plan = build_resume.Plan("chronological", [now, old, side],
                             [build_resume.Entry("Projects", ["Tool"])])
    assert creates_gap(plan.experience)
    assert "role Side" in build_resume.drop_one(plan)
    # Without the middle one of three, the old gap would be longer.
    mid = role("Mid", "Jan 2015 – Dec 2016")
    first = role("First", "Jan 2010 – Dec 2012")
    assert creates_gap([now, first], [now, mid, first])
    # The latest role stays, though the history already ends in a gap.
    assert creates_gap([first], [mid, first]) and not creates_gap([mid], [mid, first])


@needs_latex
def test_lines_that_start_with_a_bracket_compile(tmp_path, monkeypatch):
    monkeypatch.setattr(build_resume, "BUILD", str(tmp_path))
    fmt = build_resume.Fmt("text")
    lines = [build_resume.Bullet("P1", t) for t in ("[1] A paper.", "[2] Another.", "*Third.")]
    plan = build_resume.Plan("chronological", [build_resume.Entry(
        "Experience", ["Acme"], [build_resume.Bullet("P1", "[Award] Won.")])],
        extra={"Publications": lines})
    body = build_resume.build_body(plan, [], fmt, ["Experience", "Publications"], {})
    tex = tmp_path / "cv.tex"
    tex.write_text(build_resume.render({"name": "Jane Doe", "email": "j@example.com"}, body,
                                       build_resume.DENSITY_TIERS[0]), encoding="utf-8")
    assert build_resume.compile_pdf(str(tex)) == (True, 1, "")
