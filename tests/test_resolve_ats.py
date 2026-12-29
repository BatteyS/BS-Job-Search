"""resolve_ats.py writes the company list anew, so a failed request must not cost
a company its entry. The answers are made up: no test here reaches the network."""

from __future__ import annotations

import io
import json
import sys
import urllib.error

import pytest
import yaml

import helpers  # noqa: F401  -- puts scripts/ on the path
import resolve_ats

BEFORE = """companies:
  - name: "Acme"
    ats: lever
    token: acme
    jobs_at_scan: 4
    confidence: high
    sample: "Engineer @ Boston, MA"
  - name: "Birch Grid"
    ats: ashby
    token: birchgrid
    jobs_at_scan: 9
    confidence: high
unresolved: []
manual:
  - {name: Beta, ats: workday}
"""


@pytest.fixture
def rebuild(tmp_path, monkeypatch):
    """Rebuilds a list from two companies. `answer` gives, for (ats, token), a
    number of jobs, an HTTP status or an error. Returns the exit code and the file."""
    out, seed, deny = (tmp_path / n for n in ("companies.yaml", "seed.txt", "bad.txt"))
    out.write_text(BEFORE, encoding="utf-8")
    seed.write_text("Acme\nBirch Grid\n", encoding="utf-8")
    monkeypatch.setattr(resolve_ats, "out_allowed", lambda *a: True)
    monkeypatch.setattr(resolve_ats, "DENY", set())
    monkeypatch.setattr(resolve_ats.time, "sleep", lambda s: None)

    def run(answer, denied=""):
        deny.write_text(denied, encoding="utf-8")

        class Page(io.BytesIO):
            status = 200

        def urlopen(req, timeout):
            ats, token = next((a, t) for a, url in resolve_ats.ENDPOINTS.items()
                              for t in ("acme", "birchgrid", "birch-grid", "birch")
                              if url.format(t=t) == req.full_url)
            got = answer(ats, token)
            if isinstance(got, Exception):
                raise got
            if got >= 400:
                raise urllib.error.HTTPError(req.full_url, got, "", {}, None)
            jobs = [{"title": "Engineer", "location": "Denver, CO"}] * got
            return Page(json.dumps(jobs if ats == "lever" else {"jobs": jobs}).encode())

        monkeypatch.setattr(resolve_ats.urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(sys, "argv", ["resolve_ats.py", str(seed), "-o", str(out),
                                          "--denylist", str(deny)])
        return resolve_ats.main(), out.read_text(encoding="utf-8")
    return run


def boards(text: str) -> dict:
    return {c["name"]: (c["ats"], c["token"], c["jobs_at_scan"])
            for c in yaml.safe_load(text)["companies"] or []}


DOWN = urllib.error.URLError("no network")


def test_nothing_is_written_while_the_network_is_down(rebuild, capsys):
    code, text = rebuild(lambda ats, token: DOWN)
    assert (code, text) == (1, BEFORE)
    assert "No company could be checked" in capsys.readouterr().err


@pytest.mark.parametrize("failure", [DOWN, 503, 429, TimeoutError()])
def test_a_company_whose_request_failed_keeps_its_entry(rebuild, capsys, failure):
    def answer(ats, token):
        if token != "acme":
            return 12 if (ats, token) == ("ashby", "birchgrid") else 404
        return failure if ats == "lever" else 404
    code, text = rebuild(answer)
    assert code == 0
    assert boards(text) == {"Acme": ("lever", "acme", 4), "Birch Grid": ("ashby", "birchgrid", 12)}
    made = yaml.safe_load(text)
    assert made["companies"][0]["sample"] == "Engineer @ Boston, MA"
    assert made["manual"] == [{"name": "Beta", "ats": "workday"}] and not made["unresolved"]
    assert text.count("Could not be checked") == 1
    assert "kept as they were: Acme\n" in capsys.readouterr().err


def test_another_companys_board_does_not_replace_one_that_did_not_answer(rebuild):
    # "birch-grid" is tried after "birchgrid", the board known from before.
    _, text = rebuild(lambda ats, token: {"birchgrid": DOWN, "birch-grid": 3}.get(token, 404))
    assert boards(text) == {"Birch Grid": ("ashby", "birchgrid", 9)}


def test_a_board_that_moved_is_found_though_another_request_failed(rebuild):
    def answer(ats, token):
        return {("greenhouse", "acme"): DOWN, ("ashby", "acme"): 6}.get((ats, token), 404)
    assert boards(rebuild(answer)[1]) == {"Acme": ("ashby", "acme", 6)}


def test_a_board_that_is_gone_is_not_kept(rebuild, capsys):
    code, text = rebuild(lambda ats, token: 404)
    assert code == 0 and boards(text) == {}
    assert yaml.safe_load(text)["unresolved"] == ["Acme", "Birch Grid"]
    assert "could not be checked" not in capsys.readouterr().err


def test_a_rejected_board_does_not_come_back_through_a_failed_request(rebuild, capsys):
    _, text = rebuild(lambda ats, token: DOWN if token == "acme" else 5, denied="lever acme\n")
    assert "Acme" not in boards(text)
    assert "left unresolved: Acme\n" in capsys.readouterr().err


@pytest.mark.parametrize("acme", [DOWN, 5])
def test_a_list_that_cannot_be_read_is_not_written_over(rebuild, tmp_path, acme):
    (tmp_path / "companies.yaml").write_text("companies: [", encoding="utf-8")
    code, text = rebuild(lambda ats, token: acme if token == "acme" else 5)
    assert (code, text) == (1, "companies: [")


def test_an_employer_under_manual_is_not_listed_again(rebuild, tmp_path):
    manual = ("manual:\n  - {name: Acme Inc, ats: ashby, token: acme}\n"
              "  - {name: Birch Grid, ats: workday}\n")
    (tmp_path / "companies.yaml").write_text(manual, encoding="utf-8")
    code, text = rebuild(lambda ats, token: 6 if (ats, token) == ("ashby", "acme") else 404)
    made = yaml.safe_load(text)
    assert code == 0 and not made["companies"] and not made["unresolved"] and manual in text
    # Another board of the same employer is one more to read.
    assert boards(rebuild(lambda ats, token: 6 if ats == "lever" else 404)[1]) == {
        "Acme": ("lever", "acme", 6), "Birch Grid": ("lever", "birchgrid", 6)}


@pytest.mark.parametrize("alive, denied, found", [
    ({("ashby", "birch"), ("lever", "birchenergy")}, "# ours\n\nashby birch # another's\n",
     ("lever", "birchenergy", "high")),
    ({("ashby", "birch")}, "ashby birch\n", (None, None, "high")),
    ({("ashby", "birch")}, "", ("ashby", "birch", "low")),
    ({("ashby", "energy")}, "", (None, None, "high")),
])
@pytest.mark.parametrize("entry", ["Birch Energy", "Birch Energy | https://www.birch.com/jobs"])
def test_another_companys_board_is_kept_out(tmp_path, monkeypatch, entry, alive, denied, found):
    (tmp_path / "bad.txt").write_text(denied, encoding="utf-8")
    monkeypatch.setattr(resolve_ats, "DENY", resolve_ats.load_denylist(str(tmp_path / "bad.txt")))
    monkeypatch.setattr(resolve_ats, "probe", lambda *board: 3 if board in alive else None)
    r = resolve_ats.resolve(entry)
    assert (r.name, r.ats, r.token, r.confidence) == ("Birch Energy", *found)


@pytest.mark.parametrize("seed, out, said", [
    ("data/in.txt", "sources/adzuna.local.yaml", "--out must be"),
    ("data/in.txt", "data/seen.sqlite", "--out must be"),
    ("data/in.txt", "data/link.yaml", "--out must be"),
    ("../key", "data/x.yaml", "seedfile must be"),
    ("data/key.txt", "data/x.yaml", "seedfile must be"),
    ("content/master.md", "data/x.yaml", "seedfile must be"),
    ("sources/in.txt", "sources/companies.yaml", None),
    ("data/in.txt", "data/x.yaml", None),
])
def test_only_its_own_files_are_read_and_written(tmp_path, monkeypatch, seed, out, said):
    root = tmp_path / "project"
    for folder in ("sources", "data", "content"):
        (root / folder).mkdir(parents=True)
    for name in ("data/in.txt", "sources/in.txt", "content/master.md", "../key"):
        (root / name).write_text("Acme\n", encoding="utf-8")
    (root / "data/key.txt").symlink_to(tmp_path / "key")
    (root / "data/link.yaml").symlink_to(root / "sources/adzuna.local.yaml")
    monkeypatch.chdir(root)
    monkeypatch.setattr(resolve_ats, "ROOT", str(root), raising=False)
    monkeypatch.setitem(resolve_ats.out_allowed.__globals__, "ROOT", str(root))
    monkeypatch.setattr(resolve_ats, "probe", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["resolve_ats.py", seed, "--out", out])
    if said:
        with pytest.raises(SystemExit, match=said):
            resolve_ats.main()
        assert [f.name for f in root.glob("*/*.yaml")] == ["link.yaml"]
    else:
        assert resolve_ats.main() == 0 and (root / out).is_file()
