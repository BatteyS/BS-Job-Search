"""The keyword check: what counts as in the resume, and a resume it cannot read."""

from __future__ import annotations

import io
import json
import os
import sys

import pytest

from helpers import ROOT  # puts scripts/ on the path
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


@pytest.mark.parametrize("jd, resume, master, kind, terms", [
    ("Run Kubernetes. Know Kubernetes.", "Excel", "<!-- I never used\nKubernetes -->", "gaps", ["kubernetes"]),
    ("Know geometry. Use geometry.", None, "Excel", "gaps", ["geometry"]),
    ("CO2 capture. Track CO2 daily.", r"Cut CO\textsubscript{2}", "-", "matched", ["co2"]),
    ("CO2 capture. Track CO2 daily.", "Cut CO$_2$", "-", "matched", ["co2"]),
    ("CO2 capture. Track CO2 daily.", "-", "Cut CO₂", "selectable", ["co2"]),
    ("CO2 capture. Track CO2 daily.", "-", "Cut CO$_{2}$", "selectable", ["co2"]),
    ("Rate analysis. Do rate analysis.", "Corporate analysis", "-", "gaps", ["rate", "rate analysis"]),
    ("Patient outcomes. Track patient outcomes.", "A patient outcome", "-", "matched",
     ["patient", "outcomes", "patient outcomes"]),
    ("Data pipelines.", "Built a data pipeline/tool", "-", "matched", ["data pipeline"]),
    ("Decommissioning plants.", "Decommissioning", "-", "matched", []),
    ("Cross-functional work.", "Worked cross-functionally", "-", "matched", ["cross functional"]),
    ("Work cross-functionally.", "Cross-functional work", "-", "matched", ["cross functional"])])
def test_where_a_term_is_found(tmp_path, monkeypatch, capsys, jd, resume, master, kind, terms):
    if resume is None:
        resume = open(os.path.join(ROOT, "Resume/LaTeX/template.tex"), encoding="utf-8").read()
    (tmp_path / "cv.tex").write_text(resume, encoding="utf-8")
    (tmp_path / "m.md").write_text(master, encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(f"{jd} “x”".encode()), "cp1252"))
    monkeypatch.setattr(sys, "argv", ["ats_check.py", "--json", "--jd", "-", "--resume",
                                      str(tmp_path / "cv.tex"), "--master", str(tmp_path / "m.md")])
    ats_check.main()
    out = json.loads(capsys.readouterr().out)
    assert sorted(out[kind]) == sorted(terms), out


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


@pytest.mark.parametrize("one, other", [
    ("engineering", "engineer"), ("engineers", "engineering"), ("process", "processing"),
    ("nurse", "nurses"), ("nurse", "nursing"), ("device", "devices"), ("battery", "batteries"),
    ("facility", "facilities"), ("schedule", "scheduling"), ("manage", "managing"),
    ("apply", "applied"), ("supply", "supplier")])
def test_forms_of_one_word_fold_to_one_stem(one, other):
    assert ats_check.stem(one) == ats_check.stem(other)


@pytest.mark.parametrize("one, other", [
    ("party", "part"), ("story", "store"), ("officer", "office")])
def test_different_words_keep_their_own_stem(one, other):
    assert ats_check.stem(one) != ats_check.stem(other)


def test_an_escaped_ampersand_reads_as_and(tmp_path):
    tex = tmp_path / "cv.tex"
    tex.write_text(r"\item Led Measurement \& Verification at 3 sites", encoding="utf-8")
    text = ats_check.normalize(ats_check.resume_text(str(tex)))
    assert ats_check.present("measurement and verification", set(), text)


def test_the_addresses_of_a_saved_posting_are_no_keywords(tmp_path, monkeypatch, capsys):
    jd, tex, master = (tmp_path / n for n in ("p.txt", "cv.tex", "master.md"))
    jd.write_text("# source: https://careers.example.com/1\n# link: https://www.adzuna.com/2\n\n"
                  + "Commissioning of pumps. Commissioning of valves.\n" * 5, encoding="utf-8")
    tex.write_text("\\item Commissioning of pumps", encoding="utf-8")
    master.write_text("# Experience\n\n## Acme | Engineer | 2020\n\n- [P1] Pumps.\n",
                      encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["ats_check.py", "--jd", str(jd), "--resume", str(tex),
                                     "--master", str(master)])
    ats_check.main()
    out = capsys.readouterr().out.lower()
    assert "commissioning" in out and "https" not in out and "adzuna" not in out
