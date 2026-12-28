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
    def __init__(self, title, description=""):
        self.title, self.description, self.ats = title, description, "greenhouse"


BOARDS = [{"name": "Redwood Materials", "ats": "greenhouse", "token": "redwoodmaterials"}]


def board_listing(*titles):
    return lambda board: ([Posting(t) for t in titles], True, "")


def fill(job):
    job.description = "Own BESS projects end to end."


def test_a_failed_link_is_found_on_the_employers_board():
    listing = board_listing("Solar PV Project Engineer, Senior or Staff",
                            "BESS Project Engineer, Senior or Staff")
    job, why = digest_applies.find_on_board(
        "Redwood Materials", "BESS Project Engineer, Senior or Staff", BOARDS, listing, fill)
    assert job.title == "BESS Project Engineer, Senior or Staff" and job.description


def test_an_ambiguous_title_is_reported_not_guessed():
    listing = board_listing("Project Engineer, Solar", "Project Engineer, Storage")
    job, why = digest_applies.find_on_board("Redwood Materials", "Project Engineer", BOARDS,
                                            listing, fill)
    assert job is None and "several postings" in why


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
