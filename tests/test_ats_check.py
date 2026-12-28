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


def test_a_pdf_it_cannot_read_stops_the_check(monkeypatch):
    monkeypatch.setenv("PATH", "")
    with pytest.raises(SystemExit, match="Pass the .tex"):
        ats_check.resume_text("x.pdf")
