"""doctor.py on a fresh copy, and the advice it gives."""

from __future__ import annotations

import importlib.util
import io
import os
import re
import shutil
import sys

import pytest

import doctor
from helpers import ROOT, run

# What a fresh copy of the workflow holds before /setup: the engine, no profile.
ENGINE = ["scripts", "presets", "Resume/LaTeX", "content/contact.example.md",
          "content/story.example.md", "sources/adzuna.example.yaml",
          "sources/usajobs.example.yaml", "pyproject.toml"]


def fresh_copy(path, monkeypatch) -> None:
    for item in ENGINE:
        src, dst = os.path.join(ROOT, item), path / item
        if os.path.isdir(src):
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, dst)
    monkeypatch.setattr(doctor, "ROOT", str(path))


def test_a_fresh_copy_points_to_setup(tmp_path, monkeypatch):
    fresh_copy(tmp_path, monkeypatch)
    code, out = run("doctor", cwd=str(tmp_path))
    assert code == 1, out
    assert "Traceback" not in out
    for missing in ("content/master.md", "profile/profile.md", "profile/clusters.yaml",
                    "profile/filters.yaml"):
        line = next(ln for ln in out.splitlines() if missing in ln)
        assert line.split()[0] == "MISSING", line
    assert "run /setup in Claude Code" in out


def test_a_setup_draft_reads_as_a_draft(tmp_path, monkeypatch):
    fresh_copy(tmp_path, monkeypatch)
    (tmp_path / "content/story.md").write_text(
        f"{doctor.DRAFT}\n\n# Why this field\n\nA sentence.\n", encoding="utf-8")
    row = next(r for r in doctor.run_checks(page=False) if r["what"] == "content/story.md")
    assert row["status"] == "DRAFT", row


def test_a_uv_fix_keeps_the_extra_already_installed(monkeypatch):
    real = importlib.util.find_spec
    installed = {"jobspy": True}
    monkeypatch.setattr(doctor.importlib.util, "find_spec",
                        lambda name, *a: (object() if installed[name] else None)
                        if name in installed else real(name, *a))
    assert doctor.uv_sync() == "uv sync --extra scraped"
    installed["jobspy"] = False
    assert doctor.uv_sync() == "uv sync"
    assert doctor.uv_sync("scraped") == "uv sync --extra scraped"


def test_the_checks_say_which_check_made_each_row(tmp_path, monkeypatch):
    fresh_copy(tmp_path, monkeypatch)
    rows = doctor.run_checks(page=False)
    groups = [r["group"] for r in rows]
    assert groups == sorted(groups, key=["python", "latex", "profile", "sources"].index)
    assert {"python", "latex", "profile"} <= set(groups)
    master = next(r for r in rows if r["what"] == "content/master.md")
    assert master["group"] == "profile" and master["status"] == "MISSING"
    assert doctor.run_checks(page=False) == rows   # a second run starts clean


def test_the_tracker_is_optional_until_it_breaks(tmp_path, monkeypatch):
    fresh_copy(tmp_path, monkeypatch)

    def row() -> dict:
        return next(r for r in doctor.run_checks(page=False)
                    if r["what"] == "profile/applications.yaml")

    assert row()["status"] == "optional"
    path = tmp_path / "profile" / "applications.yaml"
    path.parent.mkdir()
    path.write_text("applications:\n- company: Acme\n  history: [2026-10-02 applied]\n",
                    encoding="utf-8")
    assert (row()["status"], row()["detail"]) == ("ok", "1 application")
    path.write_text("applications: [\n", encoding="utf-8")
    assert row()["status"] == "MISSING" and "does not load" in row()["detail"]


def test_a_source_file_that_does_not_load_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "ROOT", str(tmp_path))
    for var in doctor.KEYS["adzuna"][3]:
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources/companies.yaml").write_text("- name: Foo: Bar\n", encoding="utf-8")
    for text in ("app_key: %abc\n", "app_id:abc\n"):
        (tmp_path / "sources/adzuna.local.yaml").write_text(text, encoding="utf-8")
        doctor.results.clear()
        doctor.check_sources({"sources": {"boards": True, "adzuna": True}})
        assert [(r[0], "does not load" in r[2]) for r in doctor.results] == [("MISSING", True)] * 2
        assert "abc" not in str(doctor.results)


@pytest.mark.parametrize("text, names", [
    ("- a: 1\n", "metros"), ("metros: [chicago]\n", "`metros`"),
    ("metros:\n  chicago: Chicago, IL\n", "`chicago`"), ("remote: exclude\n", "`remote`"),
    ("sources: [adzuna]\n", "`sources`"), ("sources: {adzunna: true}\n", "adzunna"),
    ("remote: {mode: sometimes}\n", "'sometimes'")])
def test_filters_the_scan_cannot_use_are_reported(tmp_path, monkeypatch, text, names):
    """It loads, so only what it holds is wrong; the other checks still run."""
    fresh_copy(tmp_path, monkeypatch)
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile/filters.yaml").write_text(text, encoding="utf-8")
    rows = doctor.run_checks(page=False)
    row = next(r for r in rows if r["what"] == "profile/filters.yaml")
    assert row["status"] == "MISSING" and names in row["detail"], row
    assert rows[-1]["group"] == "sources"


def test_an_empty_list_of_clusters_is_not_ok(tmp_path, monkeypatch):
    fresh_copy(tmp_path, monkeypatch)
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile/clusters.yaml").write_text("clusters: []\n", encoding="utf-8")
    row = next(r for r in doctor.run_checks(page=False) if r["what"] == "profile/clusters.yaml")
    assert (row["status"], row["detail"]) == ("MISSING", "it lists no clusters"), row


def test_the_readme_and_the_docstring_name_every_status():
    with open(doctor.__file__, encoding="utf-8") as fh:
        used = set(re.findall(r'report\("(\w+)"', fh.read()))
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
        check = re.search(r"\*\*Check\.\*\*.*?\n\n", fh.read(), re.S).group()
    assert "NOTE" in used
    for status in used:
        assert f"`{status}`" in check and f"`{status}`" in doctor.__doc__, status


def test_the_draft_marker_matches_the_setup_skill():
    skill = open(os.path.join(ROOT, ".claude/skills/setup/SKILL.md"), encoding="utf-8").read()
    assert doctor.DRAFT in skill


def test_a_contact_header_that_cannot_be_read_is_not_ok(tmp_path, monkeypatch):
    fresh_copy(tmp_path, monkeypatch)
    contact = tmp_path / "content" / "contact.local.md"
    for data in (b"name: Pat Lee\n", "---\nname: Ren\u00e9e\n---\n".encode("cp1252")):
        contact.write_bytes(data)
        row = next(r for r in doctor.run_checks(page=False)
                   if r["what"] == "content/contact.local.md")
        assert row["status"] == "MISSING", row
        assert "name" in row["detail"] + row["fix"] or "UTF-8" in row["detail"] + row["fix"], row


def test_a_master_that_is_not_utf8_is_named_and_the_other_checks_run(tmp_path, monkeypatch):
    fresh_copy(tmp_path, monkeypatch)
    (tmp_path / "content/master.md").write_bytes("# Experience\n\n## Caf\u00e9\n".encode("cp1252"))
    rows = doctor.run_checks(page=False)
    row = next(r for r in rows if r["what"] == "content/master.md")
    assert row["status"] == "MISSING" and "UTF-8" in row["detail"], row
    assert "profile/filters.yaml" in [r["what"] for r in rows]


def test_a_key_left_empty_is_not_a_saved_key(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "ROOT", str(tmp_path))
    for var in doctor.KEYS["adzuna"][3]:
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "sources").mkdir()
    local = tmp_path / "sources/adzuna.local.yaml"
    local.write_text("app_id:\napp_key: made-up\n", encoding="utf-8")
    problem = doctor.key_problem("adzuna")
    assert problem and "app_id" in problem and "app_key" not in problem
    local.write_text("app_id: 12\napp_key: made-up\n", encoding="utf-8")
    assert doctor.key_problem("adzuna") is None


def test_a_sign_the_windows_terminal_has_not_does_not_stop_it(monkeypatch):
    monkeypatch.setattr(doctor, "run_checks", lambda: [
        {"group": "profile", "status": "ok", "what": "master", "detail": "a \u2192 b", "fix": ""}])
    raw = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    assert doctor.main() == 0
    sys.stdout.flush()
    assert "a \u2192 b" in raw.getvalue().decode("utf-8")


def test_the_lines_of_master_it_cannot_read_are_named(tmp_path, monkeypatch):
    fresh_copy(tmp_path, monkeypatch)
    master = tmp_path / "content" / "master.md"
    role = "# Experience\n\n## Acme | Analyst | 2024 \u2013 Present\n\n- [P1] Trained people.\n"

    def row(text: str) -> dict:
        master.write_text(text, encoding="utf-8")
        return next(r for r in doctor.run_checks(page=False)
                    if r["what"] == "content/master.md")

    assert row(role)["status"] == "ok"
    bad = role + "- [p2] Saved $2M\n* [P1] Star.\n"
    r = row(bad)
    assert r["status"] == "NOTE" and "- [P1]" in r["fix"], r
    assert "1 bullets" in r["detail"] and "2 lines" in r["detail"], r
    assert "Acme: - [p2] Saved $2M" in r["detail"] and "Acme: * [P1] Star." in r["detail"], r
    r = row(doctor.DRAFT + "\n" + bad)
    assert r["status"] == "DRAFT" and "Acme: - [p2] Saved $2M" in r["detail"], r


def test_a_shipped_file_says_what_each_cluster_key_does():
    """/setup writes clusters.yaml, and the example must not send the reader to a
    profile file no copy ships."""
    with open(os.path.join(ROOT, ".claude/skills/setup/SKILL.md"), encoding="utf-8") as fh:
        step = fh.read().split("## Step 6", 1)[1].split("\n## ", 1)[0]
    assert "`aggregator_gate`" in step
    with open(os.path.join(ROOT, "examples/nurse-sacramento/clusters.yaml"),
              encoding="utf-8") as fh:
        assert "See profile/clusters.yaml" not in fh.read()
