"""The cover-letter checks: every source resolves, and every number has one."""

from __future__ import annotations

import copy
import json
import sys

import pytest

import build_letter
import build_resume
from helpers import example
from build_letter import Sources, check, story_passages

POSTING = """Clinical Informatics Nurse — Valley Health Partners

Valley Health Partners is expanding remote cardiac monitoring across 12 hospitals in
Northern California. The Clinical Informatics Nurse will translate bedside workflows into
Epic build requirements, train unit staff, and track charting compliance.
"""

LETTER = {
    "greeting": "Dear Hiring Team,",
    "paragraphs": [
        {"text": "I'm applying for the Clinical Informatics Nurse role because I want the "
                 "monitoring and charting work I have led on one unit to reach every unit in "
                 "a hospital, and Valley Health Partners is expanding remote cardiac "
                 "monitoring across 12 hospitals.",
         "sources": [{"story": "so that the monitoring and charting work I have led on one "
                               "unit can reach every unit"},
                     {"posting": "expanding remote cardiac monitoring across 12 hospitals"}]},
        {"text": "I led a four-month pilot of continuous capnography across 20 beds, trained "
                 "45 nurses on both shifts, and charting compliance rose from 71% to 98%.",
         "sources": [{"master": "Led a 4-month pilot of continuous capnography"}]},
        {"text": "Thank you for considering my application.", "sources": []},
    ],
    "closing": "Sincerely,",
}


@pytest.fixture
def sources(tmp_path):
    posting = tmp_path / "posting.txt"
    posting.write_text(POSTING, encoding="utf-8")
    return Sources(example("nurse-sacramento", "master.md"),
                   example("nurse-sacramento", "story.md"), str(posting))


def edited(paragraph: int, **changes) -> dict:
    letter = copy.deepcopy(LETTER)
    letter["paragraphs"][paragraph].update(changes)
    return letter


def test_a_sourced_letter_passes(sources):
    _, errors, _ = check(LETTER, sources)
    assert errors == []


def test_a_number_no_source_holds_is_refused(sources):
    letter = edited(1, text=LETTER["paragraphs"][1]["text"].replace("45 nurses", "50 nurses"))
    _, errors, _ = check(letter, sources)
    assert any("50" in e and "none of its" in e for e in errors), errors


def test_a_source_must_match_something(sources):
    letter = edited(1, sources=[{"master": "Led a team of 200 surgeons"}])
    _, errors, _ = check(letter, sources)
    assert any("matches nothing in master" in e for e in errors), errors


def test_a_posting_quote_must_be_in_the_posting(sources):
    letter = edited(0, sources=[{"story": "so that the monitoring and charting work I have "
                                          "led on one unit can reach every unit"},
                                {"posting": "a fully remote role with travel"}])
    _, errors, _ = check(letter, sources)
    assert any("is not in the posting" in e for e in errors), errors


def test_keep_out_items_are_not_passages():
    cite, kept_out = story_passages(example("nurse-sacramento", "story.md"))
    assert "Why I left Delta Ridge Hospital." in kept_out
    assert not any("Delta Ridge" in p for p in cite)


def test_a_keep_out_item_cannot_be_cited(sources):
    letter = edited(2, sources=[{"story": "Why I left Delta Ridge Hospital"}])
    _, errors, _ = check(letter, sources)
    assert any("Keep out of letters" in e for e in errors), errors


def test_stock_phrasing_is_flagged(sources):
    letter = edited(2, text="I am writing to express my interest. Thank you for your time.")
    _, errors, warnings = check(letter, sources)
    assert errors == []
    assert any("stock phrasing" in w for w in warnings), warnings


def test_a_heading_under_keep_out_stays_kept_out(tmp_path):
    p = tmp_path / "story.md"
    p.write_text("## Keep out of letters\n- Salary.\n### Health\n- Surgery.\n## Why\n- Grids.\n",
                 encoding="utf-8")
    assert story_passages(str(p)) == (["Grids."], ["Salary.", "Surgery."])


def test_a_byte_order_mark_is_no_part_of_the_story(tmp_path):
    p = tmp_path / "story.md"
    p.write_text("---\nstatus: done\n---\n## Why\n- Grids.\n", encoding="utf-8-sig")
    assert story_passages(str(p)) == (["Grids."], [])


@pytest.mark.parametrize("quote, found", [
    ("5 years of", False), ("15 years", True), ("150", False), ("000 homes", False),
    ("150,000 homes.", True), ("home", False)])
def test_a_posting_quote_does_not_start_or_end_inside_a_number_or_word(sources, quote, found):
    sources.posting = "requires 15 years of work on 150,000 homes."
    assert bool(sources.resolve("posting", quote)[0]) == found


@pytest.mark.parametrize("posting, quote", [
    ("an on\u2011site role", "an on-site role"), ("an on\u00adsite role", "an onsite role"),
    ("grow\u200b with us", "grow with us"), ("solar\u2026 and more", "solar... and more"),
    ("a cafe\u0301 team", "a caf\u00e9 team")])
def test_a_quote_matches_signs_that_look_the_same(tmp_path, sources, posting, quote):
    p = tmp_path / "p.txt"
    p.write_text(posting, encoding="utf-8")
    found = Sources(example("nurse-sacramento", "master.md"), sources.story_path, str(p))
    assert found.resolve("posting", quote) == (quote, "")


def test_a_paragraph_that_is_no_object_is_refused(sources):
    _, errors, _ = check({"paragraphs": ["Thank you.", {"text": "Bye."}]}, sources)
    assert errors == ['paragraph 1 must be an object, as {"text": "..."}']


@pytest.mark.parametrize("fits_at", [0, 2, None])
def test_a_letter_is_filed_only_when_it_fits_one_page(tmp_path, monkeypatch, capsys, fits_at):
    margins = [t["MARGIN"] for t in build_letter.LETTER_TIERS]
    built = []

    def compiler(texpath, build):
        with open(tmp_path / ".lock") as fh, pytest.raises((BlockingIOError, PermissionError)):
            build_resume._try_lock(fh)
        tex = open(texpath, encoding="utf-8").read()
        built.append(next(m for m in margins if f"top={m}," in tex))
        pages = 1 if fits_at is not None and len(built) > fits_at else 2
        (tmp_path / "cv.pdf").write_bytes(b"%PDF-1.5 not a real one")
        (tmp_path / "cv.log").write_text(f"Output written on cv.pdf ({pages} pages, 9 bytes).")
        return ""

    for module in (build_resume, build_letter):
        monkeypatch.setattr(module, "BUILD", str(tmp_path))
    for name in ("LATEX", "PDFDIR", "APPS"):
        monkeypatch.setattr(build_letter, name, str(tmp_path / name))
    (tmp_path / "LATEX").mkdir()
    monkeypatch.setattr(build_resume, "COMPILER", compiler)
    (tmp_path / "l.json").write_text(json.dumps(
        {"recipient": "Acme R&D", "paragraphs": [{"text": "Thank you, all."}]}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "build_letter.py", "--letter", str(tmp_path / "l.json"), "--out", "cv", "--company", "Acme",
        "--title", "Clerk", *(a for n in ("master", "story", "contact")
                              for a in (f"--{n}", example("nurse-sacramento", f"{n}.md")))])
    assert build_letter.main() == (1 if fits_at is None else 0)
    assert built == margins[:3 if fits_at is None else fits_at + 1]
    filed = tmp_path / "APPS" / "Acme"
    if fits_at is None:
        assert not filed.exists() and "NOT FILED" in capsys.readouterr().err
        return
    stem = "Clerk - cover letter"
    assert sorted(p.name for p in filed.iterdir()) == [f"{stem}.{e}" for e in ("pdf", "tex", "txt")]
    tex = (filed / f"{stem}.tex").read_text(encoding="utf-8")
    assert "Acme R\\&D" in tex and "Thank you, all." in tex and "%%" not in tex
    text = (filed / f"{stem}.txt").read_text(encoding="utf-8")
    assert text.startswith("Dear Hiring Team,\n\nThank you, all.\n\nSincerely,\n")


def test_amounts_in_words_need_a_source_too(sources):
    text = "I saved a million dollars, cut costs by half and trained a hundred nurses."
    _, errors, warnings = check({"paragraphs": [{"text": text}]}, sources)
    assert any("100, 1000000 appear(s) in none" in e for e in errors), errors
    assert any("half appear(s) in none" in w for w in warnings), warnings
    said = [{"user": "I saved $1M, halved costs and trained 100 nurses"}]
    _, errors, warnings = check({"paragraphs": [{"text": text, "sources": said}]}, sources)
    assert errors == [] and not any("half" in w for w in warnings)


def test_a_number_in_words_matches_its_digits(sources):
    letter = {"paragraphs": [{"text": "I trained twenty-five nurses.",
                              "sources": [{"user": "25 nurses"}]}]}
    assert check(letter, sources)[1] == []
    letter["paragraphs"][0]["sources"] = [{"user": "20 nurses on 5 units"}]
    assert any("25" in e for e in check(letter, sources)[1])


def test_co2_may_stand_for_the_subscript_in_a_source(sources):
    letter = {"paragraphs": [{"text": "I cut CO2 at 3 sites.",
                              "sources": [{"user": "Cut CO₂ at 3 sites"}]}]}
    assert check(letter, sources)[1] == []
    letter["paragraphs"][0]["sources"] = [{"user": "Cut CO₂ at sites"}]
    assert any(e.startswith("paragraph 1: 3 appear") for e in check(letter, sources)[1])


@pytest.mark.parametrize("text, found", [
    ("I studied thermodynamics with a compassionate teacher.", False),
    ("I solve fluid dynamics problems.", False), ("I care passionately.", True),
    ("We were team players.", True),
    ("I am Passionate.", True), ("A dynamic, fast-paced unit.", True)])
def test_a_stock_phrase_is_not_found_inside_another_word(sources, text, found):
    warnings = check({"paragraphs": [{"text": text}]}, sources)[2]
    assert any("stock phrasing" in w for w in warnings) == found, warnings
