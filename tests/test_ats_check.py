"""The keyword check: what counts as in the resume, and a resume it cannot read."""

from __future__ import annotations

import json
import sys

import pytest

import helpers  # noqa: F401  (puts scripts/ on the path)
import ats_check


def test_a_phrase_with_a_filler_word_is_found(tmp_path, monkeypatch, capsys):
    files = {"jd": "Own design and construction. Know design and construction.",
             "resume": "Led design and construction of sites.", "master": "Nothing."}
    args = ["ats_check.py", "--json"]
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
        args += [f"--{name}", str(tmp_path / name)]
    monkeypatch.setattr(sys, "argv", args)
    assert ats_check.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert "design construction" in out["matched"] and out["gaps"] == []


def test_an_ordinary_word_in_the_employers_name_hides_only_the_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ats_check, "COMPANY_TOKENS", set())
    files = {"jd": "Acme Energy builds energy storage. Acme Energy sells energy storage. "
                   "Know energy markets. Trade in energy markets.",
             "resume": "Built energy storage.", "master": "Followed energy markets."}
    args = ["ats_check.py", "--json", "--company", "Acme Energy"]
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
        args += [f"--{name}", str(tmp_path / name)]
    monkeypatch.setattr(sys, "argv", args)
    assert ats_check.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert "energy storage" in out["matched"] and "energy markets" in out["selectable"]
    terms = out["matched"] + out["selectable"] + out["gaps"]
    assert not {"acme", "energy", "acme energy"} & set(terms), terms


@pytest.mark.parametrize("company, short", [
    ("Northwind Energy, Inc.", "Northwind"), ("Northwind Energy, Inc.", "Northwind Energy"),
    ("Northwind & Sons LLC", "Northwind and Sons"), ("Northwind & Sons LLC", "NORTHWIND")])
def test_a_shorter_form_of_the_employers_name_is_no_keyword(company, short):
    jd = (f"{short} engineers build. {short} engineers test. Every {short} team member "
          f"learns. Every {short} team member reads www.northwind.com.")
    terms = ats_check.keyword_candidates(jd, company)
    assert terms["engineers"] == 2
    assert not [t for t in terms if " " in t and {"northwind", "sons"} & set(t.split())], terms


def test_a_name_that_is_also_an_ordinary_word_still_makes_terms():
    jd = "Peak Acme cuts peak load. Peak load is the job. Energy storage and energy storage."
    terms = ats_check.keyword_candidates(jd, "Peak Acme")
    assert terms["peak load"] == 2 and terms["energy storage"] >= 2


def test_a_pdf_it_cannot_read_stops_the_check(monkeypatch):
    monkeypatch.setenv("PATH", "")
    with pytest.raises(SystemExit, match="Pass the .tex"):
        ats_check.resume_text("x.pdf")
