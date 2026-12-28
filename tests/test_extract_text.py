"""Pulling text out of a resume file for /setup."""

from __future__ import annotations

import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

import extract_text
from extract_text import extract

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def para(text: str, bullet: bool = False) -> str:
    num = ('<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
           if bullet else "")
    runs = "<w:tab/>".join(f"<w:t>{t}</w:t>" for t in text.split("\t"))
    return f"<w:p>{num}<w:r>{runs}</w:r></w:p>"


def make_docx(path, body: list[str], header: str | None = None) -> None:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml",
                   f'<w:document xmlns:w="{W}"><w:body>{"".join(body)}</w:body></w:document>')
        if header:
            z.writestr("word/header1.xml", f'<w:hdr xmlns:w="{W}">{para(header)}</w:hdr>')


def test_docx_keeps_the_header_bullets_and_tabs(tmp_path):
    path = tmp_path / "resume.docx"
    make_docx(path, [para("Acme\tJan 2022 – Present"), para("Led the rollout.", bullet=True)],
              header="Jordan Rivera")
    assert extract(str(path)).splitlines() == [
        "Jordan Rivera", "Acme\tJan 2022 – Present", "- Led the rollout."]


def test_text_passes_through(tmp_path):
    path = tmp_path / "resume.txt"
    path.write_text("Jordan Rivera\nNurse\n", encoding="utf-8")
    assert extract(str(path)) == "Jordan Rivera\nNurse\n"


@pytest.mark.parametrize("suffix, message", [(".doc", "save it as .docx"),
                                             (".pages", "Don't know how to read")])
def test_unreadable_formats_say_what_to_do(tmp_path, suffix, message):
    path = tmp_path / f"resume{suffix}"
    path.write_bytes(b"x")
    with pytest.raises(SystemExit, match=message):
        extract(str(path))


def test_piped_output_survives_a_non_cp1252_character(tmp_path):
    path = tmp_path / "resume.txt"
    path.write_text("Jordan Rivera\n\u25cf Led the rollout.\n", encoding="utf-8")
    script = Path(__file__).resolve().parent.parent / "scripts" / "extract_text.py"
    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    env.pop("PYTHONUTF8", None)
    done = subprocess.run([sys.executable, str(script), str(path)], capture_output=True,
                          env=env)
    assert done.returncode == 0, done.stderr.decode(errors="replace")
    assert "\u25cf Led the rollout.".encode("utf-8") in done.stdout


def test_a_text_box_is_read_once_not_with_its_fallback_copy(tmp_path):
    mc = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    box = f"<w:txbxContent>{para('Jordan Rivera')}{para('Led the rollout.', bullet=True)}</w:txbxContent>"
    anchored = (f'<w:p xmlns:mc="{mc}"><w:r><w:t>Summary</w:t>'
                f"<mc:AlternateContent><mc:Choice><w:drawing>{box}</w:drawing></mc:Choice>"
                f"<mc:Fallback><w:pict>{box}</w:pict></mc:Fallback></mc:AlternateContent>"
                "</w:r></w:p>")
    path = tmp_path / "resume.docx"
    make_docx(path, [anchored, para("After the box.")])
    assert extract(str(path)).splitlines() == [
        "Summary", "Jordan Rivera", "- Led the rollout.", "After the box."]


def test_a_non_breaking_hyphen_is_kept(tmp_path):
    path = tmp_path / "resume.docx"
    make_docx(path, [para("2019\t2021").replace("<w:tab/>", "<w:noBreakHyphen/>")])
    assert extract(str(path)) == "2019-2021"


def test_out_makes_its_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(extract_text, "out_allowed", lambda path: True)
    (tmp_path / "r.txt").write_text("Jordan Rivera", encoding="utf-8")
    out = tmp_path / "data" / "resume.txt"
    monkeypatch.setattr(sys, "argv", ["x", str(tmp_path / "r.txt"), "--out", str(out)])
    assert extract_text.main() == 0 and out.read_text(encoding="utf-8") == "Jordan Rivera\n"
