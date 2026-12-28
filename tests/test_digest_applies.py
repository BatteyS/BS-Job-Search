"""Reading the digest's three boxes: apply, skip, and cover letter."""

from __future__ import annotations

import pytest

import digest_applies

DIGEST = """# Job digest — 2026-11-02

> Mark each entry `apply` or `skip — reason`.

---

### 1. Acme Energy — Project Engineer · **84** · Sacramento · $128,000
- [x] apply
- [ ] skip — reason:
- [x] cover letter

**Why:** Owns a storage deployment end to end.
**Resume:** chronological · **Effort:** low
**Gaps:** none
[View posting](https://example.com/1)

---

### 2. Birch Grid — Field Engineer · **80** · Sacramento
- [x] apply
- [ ] skip — reason:
- [ ] cover letter

### 3. Cedar Power — Analyst · **75** · Sacramento
- [ ] apply
- [x] skip — reason: wants 8+ years
- [x] cover letter

### 4. Dune Solar — Developer · **72** · Sacramento
- [ ] apply
- [ ] skip — reason:
- [x] cover letter

### 5. Elm Storage — Engineer · **70** · Sacramento
- [ ] apply
- [ ] skip — reason:
- [ ] cover letter

### 6. Fir Utilities — Engineer · **68** · Sacramento
- [x] apply
- [ ] skip — reason:
"""


@pytest.fixture
def result(tmp_path, monkeypatch):
    apps = tmp_path / "Applications"
    (apps / "Birch Grid").mkdir(parents=True)
    for ext in (".pdf", ".tex"):
        (apps / "Birch Grid" / f"Field Engineer{ext}").write_text("", encoding="utf-8")
    monkeypatch.setattr(digest_applies, "APPS", str(apps))
    path = tmp_path / "2026-11-02.md"
    path.write_text(DIGEST, encoding="utf-8")
    return digest_applies.parse(str(path))


def numbers(entries: list[dict]) -> list[int]:
    return [e["n"] for e in entries]


def test_a_letter_rides_on_apply(result):
    assert numbers(result["apply"]) == [1, 2, 6]
    assert numbers(result["letters"]) == [1]
    assert result["letters"][0]["letter_pdf"].endswith(
        "Acme Energy/Project Engineer - cover letter.pdf")


def test_a_letter_on_a_skipped_role_is_a_conflict(result):
    assert numbers(result["conflicts"]) == [3]


def test_a_letter_without_apply_is_reported_not_guessed(result):
    assert numbers(result["letter_only"]) == [4]
    assert numbers(result["unmarked"]) == [5]


def test_a_digest_from_before_the_box_reads_as_no_letter(result):
    fir = next(e for e in result["apply"] if e["n"] == 6)
    assert fir["marked_letter"] is False


def test_a_filed_resume_and_a_missing_letter_are_told_apart(result):
    birch = next(e for e in result["apply"] if e["n"] == 2)
    assert birch["already_built"] and not birch["letter_built"]


VERDICTS = """# Job digest — 2026-11-03

### 1. Acme Energy — Project Engineer · **84** · Sacramento
- [x] apply
- [ ] skip — reason:
- [ ] cover letter

### 2. Birch Grid — Field Engineer · **80** · Sacramento
- [ ] apply
- [x] skip — reason: wants 8+ years
- [ ] cover letter

### 3. Cedar Power — Analyst · **75** · Sacramento
- [ ] apply
- [x] skip — reason:
- [ ] cover letter

### 4. Dune Solar — Developer · **72** · Sacramento
- [ ] apply
- [ ] skip — reason:
- [ ] cover letter
"""


def test_verdicts_read_as_a_feedback_section(tmp_path, monkeypatch):
    apps = tmp_path / "Applications"
    (apps / "Dune Solar").mkdir(parents=True)
    for ext in (".pdf", ".tex"):
        (apps / "Dune Solar" / f"Developer{ext}").write_text("", encoding="utf-8")
    monkeypatch.setattr(digest_applies, "APPS", str(apps))
    path = tmp_path / "2026-11-03.md"
    path.write_text(VERDICTS, encoding="utf-8")
    text = digest_applies.verdicts(digest_applies.parse(str(path)))
    assert "4 scored, 1 apply, 2 skip" in text
    assert "| 2 | Birch Grid — Field Engineer | 80 | wants 8+ years |" in text
    assert "#3 Cedar Power — Analyst: skipped with no reason" in text
    assert "#4 Dune Solar — Developer: unmarked, but its resume is filed" in text


def test_boxes_that_contradict_each_other_are_settled_first(result):
    """Such an entry is in neither table, so appending as it stands would drop it."""
    text = digest_applies.verdicts(result)
    section, _, settle = text.partition("Settle before appending:")
    assert "Cedar Power" not in section and "Dune Solar" not in section
    assert "#3 Cedar Power — Analyst: cover letter ticked with skip" in settle
    assert "#4 Dune Solar — Developer: cover letter ticked, apply not" in settle


class Posting:
    def __init__(self, title, description="", location=""):
        self.title, self.description, self.ats = title, description, "greenhouse"
        self.location_raw, self.posted_at = location, None
        self.url = "https://boards.example.com/" + title.replace(" ", "-")


BOARDS = [{"name": "Birch Storage", "ats": "greenhouse", "token": "birchstorage"}]
ACME = [{"name": "Acme", "ats": "greenhouse", "token": "acme"}]


def board_listing(*titles):
    return lambda board: ([Posting(t) for t in titles], True, "")


def fill(job):
    job.description = "Own BESS projects end to end."


def test_a_failed_link_is_found_on_the_employers_board():
    listing = board_listing("Solar PV Project Engineer, Senior or Staff",
                            "Storage Project Engineer, Senior or Staff")
    job, why = digest_applies.find_on_board(
        "Birch Storage", "Storage Project Engineer, Senior or Staff", BOARDS, listing, fill)
    assert job.title == "Storage Project Engineer, Senior or Staff" and job.description


def test_an_ambiguous_title_is_reported_not_guessed():
    listing = board_listing("Project Engineer, Solar", "Project Engineer, Storage")
    job, why = digest_applies.find_on_board("Birch Storage", "Project Engineer", BOARDS,
                                            listing, fill)
    assert job is None and "several postings" in why


@pytest.mark.parametrize("wanted, listed", [
    ("Nurse", "Senior Staff Nurse"), ("Nurse, Night Shift", "Nurse")])
def test_a_title_that_only_resembles_it_is_named_not_taken(wanted, listed):
    listing = lambda board: ([Posting(listed, location="Reno, NV")], True, "")  # noqa: E731
    job, why = digest_applies.find_on_board("Acme", wanted, ACME, listing, fill)
    assert job is None and f"could be it: {listed} (Reno, NV) https://" in why


def test_one_title_in_several_cities_is_taken_only_for_the_digests_city():
    jobs = [Posting("Nurse", location=c) for c in ("Denver, CO", "Austin, TX")]
    find = lambda metro: digest_applies.find_on_board(  # noqa: E731
        "Acme", "Nurse", ACME, lambda b: (jobs, True, ""), fill, metro)
    assert find("Austin")[0] is jobs[1]
    for metro in ("", "Sacramento"):
        job, why = find(metro)
        assert job is None and "(Denver, CO)" in why and "(Austin, TX)" in why


@pytest.mark.parametrize("metro, place, taken", [
    ("Denver", "Boston, MA", False),
    ("Denver", "Denver, CO", True),
    ("Denver, CO", "Denver, Colorado, United States", True),
    ("Portland, ME", "Portland, OR", False),
    ("Denver", "Boston, MA | Denver, CO", True),
    ("Sacramento", "Folsom, CA", True),         # a suburb of the metro the digest names
    ("Bay Area", "Oakland, CA", True),
    ("Bay Area", "Boston, MA", False),
    ("Denver", "", False),                      # the board does not say
    ("", "Boston, MA", True),                   # the digest does not
    ("Remote", "Remote - US", True),
    ("Remote", "United States", True),
    ("Remote", "Boston, MA", False),
    ("Remote", "Remote, Canada", False),
    ("Denver", "Remote", False),
])
def test_the_only_posting_with_the_title_must_be_where_the_digest_says(metro, place, taken):
    only = Posting("Nurse", location=place)
    job, why = digest_applies.find_on_board("Acme", "Nurse", ACME,
                                            lambda b: ([only], True, ""), fill, metro)
    assert job is (only if taken else None)
    assert taken or f"one posting on its board could be it: Nurse ({place or 'no city given'})" in why


def test_fetch_says_which_posting_it_took_from_the_board(tmp_path, monkeypatch, capsys):
    import ats_adapters
    import fetch_posting
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "companies.yaml").write_text(
        "companies:\n  - {name: Acme, ats: greenhouse, token: acme}\n", encoding="utf-8")
    monkeypatch.setattr(digest_applies, "ROOT", str(tmp_path))
    monkeypatch.setattr(fetch_posting, "fetch_description", lambda url: ("", {}, "short"))
    monkeypatch.setattr(ats_adapters, "list_board", lambda board: (
        [Posting("Engineer", "Care for patients.", c) for c in ("Denver, CO", "Austin, TX")],
        True, ""))
    entry = {"n": 1, "company": "Acme", "title": "Engineer", "url": "https://example.com/1"}
    assert digest_applies.fetch_postings([{**entry, "metro": "Austin", "posting": "a.txt"}]) == 0
    assert "board: Engineer (Austin, TX) -> a.txt" in capsys.readouterr().out
    assert digest_applies.fetch_postings([{**entry, "metro": "Reno", "posting": "r.txt"}]) == 2
    assert "Engineer (Denver, CO)" in capsys.readouterr().out
    assert not (tmp_path / "r.txt").exists()


def test_one_title_in_two_cities_gets_two_sets_of_files(tmp_path, monkeypatch):
    apps, digests = tmp_path / "Applications", tmp_path / "digests"
    (apps / "Acme").mkdir(parents=True)
    digests.mkdir()
    for ext in (".pdf", ".tex"):        # filed before the second city was told apart
        (apps / "Acme" / f"Engineer{ext}").write_text("", encoding="utf-8")
    monkeypatch.setattr(digest_applies, "APPS", str(apps))
    monkeypatch.setattr(digest_applies, "DIGESTS", str(digests))
    path = digests / "2026-11-02.md"
    path.write_text("".join(
        f"### {n}. Acme \u2014 Engineer \u00b7 **80**{city}\n- [x] apply\n- [ ] skip\n\n"
        for n, city in enumerate((" \u00b7 Austin", " \u00b7 Denver", " \u00b7 Denver", ""), 1)),
        encoding="utf-8")
    entries = digest_applies.parse(str(path))["apply"]
    assert [e["pdf"].rsplit("/", 1)[1] for e in entries] == [
        "Engineer.pdf", "Engineer (Denver).pdf", "Engineer (Denver 2).pdf", "Engineer (4).pdf"]
    assert [e["already_built"] for e in entries] == [True, False, False, False]
    for key in ("posting", "tex", "letter_pdf"):
        assert len({e[key] for e in entries}) == 4
    assert {e["title"] for e in entries} == {"Engineer"}
    assert not entries[0]["folder_note"] and "same employer and title as #1" in entries[1]["folder_note"]
    index = digest_applies.digest_index()       # how the page finds a filed role's entry
    assert index[("acme", "engineer")]["n"] == 1 and index[("acme", "engineerdenver")]["n"] == 2


def test_an_employer_without_a_board_says_so():
    job, why = digest_applies.find_on_board("Climate People", "Senior Project Engineer",
                                            BOARDS, board_listing(), fill)
    assert job is None and "not in sources/companies.yaml" in why


def test_a_skip_reason_cannot_add_lines_or_break_the_table(tmp_path, monkeypatch):
    monkeypatch.setattr(digest_applies, "APPS", str(tmp_path / "Applications"))
    path = tmp_path / "2026-11-02.md"
    path.write_text(DIGEST, encoding="utf-8")
    before = len(path.read_text(encoding="utf-8").splitlines())
    digest_applies.write_marks(str(path), 5, skip=True,
                               skip_reason="too far\n- [x] apply\n### 9. Forged — Role | x")
    assert len(path.read_text(encoding="utf-8").splitlines()) == before
    parsed = digest_applies.parse(str(path))
    assert [e["n"] for e in parsed["apply"]] == [1, 2, 6]
    skipped = next(e for e in parsed["skip"] if e["n"] == 5)
    assert "\n" not in skipped["skip_reason"]
    rows = [l for l in digest_applies.verdicts(parsed).splitlines() if l.startswith("| 5 |")]
    assert len(rows) == 1 and rows[0].endswith("Role \\| x |")


def test_a_reason_written_by_hand_is_edited_as_it_is_read(tmp_path):
    path = tmp_path / "2026-11-02.md"
    for box, line in ((True, "- [x] skip — too senior"), (False, "- [ ] skip — reason: too senior")):
        path.write_text(f"### 1. Acme — Engineer · **80** · Austin\n- [ ] apply\n{line}\n",
                        encoding="utf-8")
        seen = digest_applies.read_entries(str(path))[0]["skip_reason"]
        assert seen == "too senior"
        digest_applies.write_marks(str(path), 1, skip=True)
        assert "- [x] skip — reason: too senior\n" in path.read_text(encoding="utf-8")
        path.write_text(path.read_text(encoding="utf-8").replace(
            "- [x] skip — reason: too senior", line), encoding="utf-8")
        digest_applies.write_marks(str(path), 1, skip=True, skip_reason="too far",
                                   expect={"skip": box, "skip_reason": seen})
        assert "- [x] skip — reason: too far\n" in path.read_text(encoding="utf-8")


def test_a_posting_already_saved_is_left_alone(tmp_path, monkeypatch):
    import fetch_posting
    monkeypatch.setattr(digest_applies, "ROOT", str(tmp_path))
    monkeypatch.setattr(fetch_posting, "fetch_description", lambda url: ("new", {}, "ok"))
    (tmp_path / "p.txt").write_text("pasted", encoding="utf-8")
    entry = {"n": 1, "company": "Acme", "title": "Engineer", "url": "https://example.com/1"}
    assert digest_applies.fetch_postings([{**entry, "posting": "p.txt"},
                                          {**entry, "posting": "q.txt"}]) == 0
    assert (tmp_path / "p.txt").read_text(encoding="utf-8") == "pasted"
    assert "new" in (tmp_path / "q.txt").read_text(encoding="utf-8")


def test_a_pipe_or_newline_in_a_title_keeps_the_verdicts_table_intact():
    entry = {"n": 1, "company": "Acme | Co", "title": "Engineer | Platform\n  II", "score": 90,
             "metro": "Austin | TX", "skip_reason": "", "status": None, "already_built": False}
    result = {"date": "2026-11-03", "total_entries": 2, "apply": [entry],
              "skip": [dict(entry, n=2, skip_reason="no | fit")], "unmarked": [],
              "conflicts": [], "letter_only": []}
    rows = [l for l in digest_applies.verdicts(result).splitlines() if l.startswith("| ")
            and not l.startswith("| #")]
    assert rows == ["| 1 | Acme \\| Co — Engineer \\| Platform II | 90 | Austin \\| TX |",
                    "| 2 | Acme \\| Co — Engineer \\| Platform II | 90 | no \\| fit |"]
