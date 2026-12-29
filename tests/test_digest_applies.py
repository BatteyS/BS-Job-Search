"""Reading the digest's three boxes: apply, skip, and cover letter."""

from __future__ import annotations

import io
import sys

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
    return lambda board: ([Posting(t) for t in titles], True)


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
    listing = lambda board: ([Posting(listed, location="Reno, NV")], True)  # noqa: E731
    job, why = digest_applies.find_on_board("Acme", wanted, ACME, listing, fill)
    assert job is None and f"could be it: {listed} (Reno, NV) https://" in why


def test_cpp_and_csharp_are_two_titles():
    jobs = [Posting(f"{x} Developer", location="Austin, TX") for x in ("C#", "C++")]
    find = lambda listed: digest_applies.find_on_board(  # noqa: E731
        "Acme", "C++ Developer", ACME, lambda b: (listed, True), fill, "Austin")[0]
    assert find(jobs) is jobs[1] and find(jobs[:1]) is None


def test_one_title_in_several_cities_is_taken_only_for_the_digests_city():
    jobs = [Posting("Nurse", location=c) for c in ("Denver, CO", "Austin, TX")]
    find = lambda metro: digest_applies.find_on_board(  # noqa: E731
        "Acme", "Nurse", ACME, lambda b: (jobs, True), fill, metro)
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
                                            lambda b: ([only], True), fill, metro)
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
        True))
    entry = {"n": 1, "company": "Acme", "title": "Engineer", "url": "https://example.com/1"}
    assert digest_applies.fetch_postings([{**entry, "metro": "Austin", "posting": "a.txt"}]) == 0
    assert "board: Engineer (Austin, TX) -> a.txt" in capsys.readouterr().out
    assert digest_applies.posting_links(str(tmp_path / "a.txt")) == {
        "https://example.com/1", "https://boards.example.com/Engineer"}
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


def city_digests(tmp_path, monkeypatch, *cities, tick="x"):
    """One digest per city, a day apart from 2026-11-02, each listing Acme's
    Engineer there, ticked apply. Returns their paths."""
    apps, digests = tmp_path / "Applications", tmp_path / "digests"
    (apps / "Acme").mkdir(parents=True)
    digests.mkdir()
    monkeypatch.setattr(digest_applies, "APPS", str(apps))
    monkeypatch.setattr(digest_applies, "DIGESTS", str(digests))
    monkeypatch.setattr(digest_applies.tracker, "ROOT", str(tmp_path))
    paths = [digests / f"2026-11-0{day}.md" for day in range(2, 2 + len(cities))]
    for path, city in zip(paths, cities):
        path.write_text(f"### 1. Acme \u2014 Engineer \u00b7 **80** \u00b7 {city}\n"
                        f"- [{tick}] apply\n- [ ] skip\n", encoding="utf-8")
    return paths


def file_built(tmp_path, title):
    for ext in (".pdf", ".tex", " - posting.txt"):
        (tmp_path / "Applications" / "Acme" / f"{title}{ext}").write_text("", encoding="utf-8")


def test_one_title_in_a_second_city_in_a_later_digest_is_another_job(tmp_path, monkeypatch):
    paths = city_digests(tmp_path, monkeypatch, "Austin", "Denver", "Denver", "Austin")
    file_built(tmp_path, "Engineer")
    austin, denver, again, back = (digest_applies.read_entries(str(p))[0] for p in paths)
    assert austin["already_built"] and not austin["folder_note"]
    assert denver["pdf"].endswith("Acme/Engineer (Denver).pdf") and not denver["already_built"]
    assert "same employer and title as #1 of 2026-11-02 (Austin)" in denver["folder_note"]
    # Listed again, each city finds the files it has.
    assert again["pdf"] == denver["pdf"] and back["pdf"] == austin["pdf"]
    file_built(tmp_path, "Engineer (Denver)")
    assert digest_applies.read_entries(str(paths[1]))[0]["already_built"]
    index = digest_applies.digest_index()
    assert index[("acme", "engineer")]["metro"] == "Austin"
    assert index[("acme", "engineerdenver")]["metro"] == "Denver"


def test_a_roles_own_files_do_not_change_its_name(tmp_path, monkeypatch):
    """Nobody applied to the first city, so the plain name is the second's, also
    once its posting and resume are there."""
    paths = city_digests(tmp_path, monkeypatch, "Austin", "Denver", tick=" ")
    paths[1].write_text(paths[1].read_text(encoding="utf-8").replace("[ ] apply", "[x] apply"),
                        encoding="utf-8")
    assert digest_applies.read_entries(str(paths[1]))[0]["build_title"] == "Engineer"
    file_built(tmp_path, "Engineer")
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile/applications.yaml").write_text(
        "applications:\n- company: Acme\n  role: Engineer\n  history: [2026-11-03 applied]\n",
        encoding="utf-8")
    denver = digest_applies.read_entries(str(paths[1]))[0]
    assert denver["build_title"] == "Engineer" and denver["already_built"]
    assert denver["status"] == "applied"


def test_a_role_tracked_before_the_later_digest_is_the_first_citys(tmp_path, monkeypatch):
    paths = city_digests(tmp_path, monkeypatch, "Austin", "Denver", tick=" ")
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile/applications.yaml").write_text(
        "applications:\n- company: Acme\n  role: Engineer\n  history: [2026-11-02 applied]\n",
        encoding="utf-8")
    austin, denver = (digest_applies.read_entries(str(p))[0] for p in paths)
    assert (austin["status"], denver["status"]) == ("applied", None)
    assert denver["build_title"] == "Engineer (Denver)"


def tick(path, box, on):
    old, new = (" ", "x") if on else ("x", " ")
    text = path.read_text(encoding="utf-8")
    assert f"- [{old}] {box}" in text
    path.write_text(text.replace(f"- [{old}] {box}", f"- [{new}] {box}"), encoding="utf-8")


def track(tmp_path, **roles):
    (tmp_path / "profile").mkdir(exist_ok=True)
    (tmp_path / "profile/applications.yaml").write_text("applications:\n" + "".join(
        f"- company: Acme\n  role: {role}\n  history: [{date} applied]\n"
        for role, date in roles.items()), encoding="utf-8")


@pytest.mark.parametrize("proof", ["files", "tracker"])
@pytest.mark.parametrize("then_skipped", [True, False])
def test_unticking_the_first_city_leaves_the_seconds_name(tmp_path, monkeypatch, proof, then_skipped):
    paths = city_digests(tmp_path, monkeypatch, "Austin", "Denver")
    file_built(tmp_path, "Engineer")
    if proof == "files":
        file_built(tmp_path, "Engineer (Denver)")
    else:
        track(tmp_path, **{"Engineer (Denver)": "2026-11-03"})
    before = digest_applies.read_entries(str(paths[1]))[0]
    tick(paths[0], "apply", False)
    if then_skipped:
        tick(paths[0], "skip", True)
    austin, denver = (digest_applies.read_entries(str(p))[0] for p in paths)
    assert denver == before and denver["build_title"] == "Engineer (Denver)"
    assert "same employer and title as #1 of 2026-11-02 (Austin)" in denver["folder_note"]
    assert denver["already_built"] == (proof == "files")
    assert denver["status"] == (None if proof == "files" else "applied")
    assert austin["build_title"] == "Engineer" and austin["already_built"]
    assert digest_applies.digest_index()[("acme", "engineerdenver")]["metro"] == "Denver"


@pytest.mark.parametrize("header", ["# source: https://example.com/Denver",
                                    "# source: https://acme.example/9\n"
                                    "# link: https://example.com/Denver"])
def test_ticking_the_first_city_later_gives_it_the_new_name(tmp_path, monkeypatch, header):
    """Denver alone was built and sent, so the plain name stays its own."""
    paths = city_digests(tmp_path, monkeypatch, "Austin", "Denver", "Boston", tick=" ")
    for path, city in zip(paths, ("Austin", "Denver", "Boston")):
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"[View posting](https://example.com/{city})\n")
    tick(paths[1], "apply", True)
    file_built(tmp_path, "Engineer")
    (tmp_path / "Applications/Acme/Engineer - posting.txt").write_text(
        f"{header}\n# title: Engineer\n\nThe work.\n", encoding="utf-8")
    track(tmp_path, Engineer="2026-11-03")
    for ticked in (False, True):
        if ticked:
            tick(paths[0], "apply", True)
        austin, denver, boston = (digest_applies.read_entries(str(p))[0] for p in paths)
        assert denver["build_title"] == "Engineer" and not denver["folder_note"]
        assert denver["already_built"] and denver["status"] == "applied"
        assert austin["build_title"] == "Engineer (Austin)"
        assert not austin["already_built"] and austin["status"] is None
        assert "same employer and title as #1 of 2026-11-03 (Denver)" in austin["folder_note"]
        assert boston["build_title"] == "Engineer (Boston)"
    assert digest_applies.digest_index()[("acme", "engineer")]["metro"] == "Denver"


def test_a_role_titled_with_its_city_keeps_its_own_files(tmp_path, monkeypatch):
    paths = city_digests(tmp_path, monkeypatch, "Austin", "Denver", "Denver", tick=" ")
    paths[1].write_text(paths[1].read_text(encoding="utf-8").replace(
        "Engineer", "Engineer (Denver)"), encoding="utf-8")
    file_built(tmp_path, "Engineer (Denver)")
    named, plain = (digest_applies.read_entries(str(p))[0] for p in paths[1:])
    assert named["already_built"] and not plain["already_built"]


def test_a_folder_the_builders_would_clean_gets_no_new_files(tmp_path, monkeypatch):
    apps = tmp_path / "Applications"
    old = apps / "Acme Health, Inc."
    old.mkdir(parents=True)
    (old / "RN - posting.txt").write_text("", encoding="utf-8")
    monkeypatch.setattr(digest_applies, "ROOT", str(tmp_path))
    monkeypatch.setattr(digest_applies, "APPS", str(apps))
    monkeypatch.setattr(digest_applies.tracker, "ROOT", str(tmp_path))
    path = tmp_path / "2026-11-02.md"
    path.write_text("### 1. Acme Health, Inc. \u2014 RN \u00b7 **80** \u00b7 Austin\n- [x] apply\n",
                    encoding="utf-8")
    e = digest_applies.read_entries(str(path))[0]
    assert e["build_company"] == "Acme Health, Inc"
    assert e["pdf"] == "Applications/Acme Health, Inc/RN.pdf"
    assert "its posting is in Applications/Acme Health, Inc.," in e["folder_note"]
    new = apps / digest_applies.safe_name(e["build_company"])
    new.mkdir()
    for ext in (".pdf", ".tex"):
        (new / f"RN{ext}").write_text("", encoding="utf-8")
    e = digest_applies.read_entries(str(path))[0]
    assert e["already_built"] and "its posting is in" in e["folder_note"]
    (old / "RN - posting.txt").rename(new / "RN - posting.txt")
    e = digest_applies.read_entries(str(path))[0]
    assert e["already_built"] and not e["folder_note"]
    assert digest_applies.employer_folders() == {"acmehealthinc": "Acme Health, Inc"}


def test_a_resume_filed_by_hand_in_such_a_folder_is_still_built(tmp_path, monkeypatch):
    old = tmp_path / "Applications" / "Acme Health, Inc."
    old.mkdir(parents=True)
    for ext in (".pdf", ".tex", " - cover letter.pdf"):
        (old / f"RN{ext}").write_text("", encoding="utf-8")
    monkeypatch.setattr(digest_applies, "ROOT", str(tmp_path))
    monkeypatch.setattr(digest_applies, "APPS", str(tmp_path / "Applications"))
    monkeypatch.setattr(digest_applies.tracker, "ROOT", str(tmp_path))
    path = tmp_path / "2026-11-02.md"
    path.write_text("### 1. Acme Health, Inc. \u2014 RN \u00b7 **80** \u00b7 Austin\n- [x] apply\n",
                    encoding="utf-8")
    e = digest_applies.read_entries(str(path))[0]
    assert e["already_built"] and e["pdf"] == "Applications/Acme Health, Inc./RN.pdf"
    assert e["letter_pdf"] == "Applications/Acme Health, Inc./RN - cover letter.pdf"


def test_the_names_to_build_with_land_where_the_files_are_planned(tmp_path, monkeypatch, capsys):
    apps = tmp_path / "Applications"
    (apps / "Alder and Finch").mkdir(parents=True)
    monkeypatch.setattr(digest_applies, "ROOT", str(tmp_path))
    monkeypatch.setattr(digest_applies, "APPS", str(apps))
    monkeypatch.setattr(digest_applies.tracker, "ROOT", str(tmp_path))
    path = tmp_path / "2026-11-02.md"
    path.write_text("### 1. Alder & Finch \u2014 Engineer / $5M \u2192 Lead \u00b7 **80** \u00b7 Austin\n"
                    "- [x] apply\n", encoding="utf-8")
    e = digest_applies.read_entries(str(path))[0]
    assert (e["build_company"], e["build_title"]) == (
        "Alder and Finch", "Engineer - $5M \u2192 Lead")
    filed = "/".join(("Applications", digest_applies.safe_name(e["build_company"]),
                      digest_applies.safe_name(e["build_title"]) + ".pdf"))
    assert e["pdf"] == filed
    monkeypatch.setattr("sys.argv", ["digest_applies.py", "--digest", str(path)])
    assert digest_applies.main() == 0
    # Within double quotes a shell would read "$5" as a variable.
    assert ('build as: --company "Alder and Finch" --title "Engineer - \\$5M \u2192 Lead"'
            in capsys.readouterr().out)


def test_a_sign_the_windows_terminal_has_not_does_not_stop_it(tmp_path, monkeypatch):
    path = tmp_path / "2026-11-02.md"
    path.write_text("### 1. Acme \u2014 Analyst \u2192 Lead \u00b7 **80** \u00b7 Austin\n- [x] apply\n",
                    encoding="utf-8")
    monkeypatch.setattr(digest_applies, "APPS", str(tmp_path / "Applications"))
    monkeypatch.setattr(digest_applies.tracker, "ROOT", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["digest_applies.py", "--digest", str(path)])
    raw = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    assert digest_applies.main() == 0
    sys.stdout.flush()
    assert "Analyst \u2192 Lead" in raw.getvalue().decode("utf-8")


def test_only_a_dated_file_is_the_newest_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(digest_applies, "DIGESTS", str(tmp_path))
    for name in ("2026-11-02.md", "2026-11-03.md", "notes.md"):
        (tmp_path / name).write_text("", encoding="utf-8")
    assert digest_applies.newest_digest() == str(tmp_path / "2026-11-03.md")


def test_an_employer_without_a_board_says_so():
    job, why = digest_applies.find_on_board("Harborline Talent", "Senior Project Engineer",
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


@pytest.mark.parametrize("heading, title, metro", [
    ("Acme — RN · Nights · **80** · Austin · $90,000", "RN · Nights", "Austin"),
    ("Acme — RN · **80** · Austin (-4)", "RN", "Austin"),
    ("Acme — RN · Austin", "RN", "Austin")])
def test_a_middle_dot_before_the_score_is_the_titles_own(heading, title, metro):
    company, got, _, place, _ = digest_applies.split_heading(heading)
    assert (company, got, place) == ("Acme", title, metro)


@pytest.mark.parametrize("url", ["https://e.com/jobs/RN_(Nights)_12", "https://e.com/1",
                                 "https://e.com/?t=RN+(Nights&id=7", "https://e.com/a b"])
def test_a_link_with_brackets_is_read_whole(url):
    assert digest_applies.read_url([f"[View posting]({url}) (seen today)"]) == url


def test_of_two_folders_for_one_employer_the_digests_spelling_is_used(tmp_path, monkeypatch):
    apps = tmp_path / "Applications"
    monkeypatch.setattr(digest_applies, "ROOT", str(tmp_path))
    monkeypatch.setattr(digest_applies, "APPS", str(apps))
    monkeypatch.setattr(digest_applies.tracker, "ROOT", str(tmp_path))
    path = tmp_path / "2026-11-02.md"
    names = ("Alder & Finch", "Alder and Finch")
    for name in names:
        (apps / name).mkdir(parents=True)
    for name in names:
        for ext in (".pdf", ".tex"):
            (apps / name / f"RN{ext}").write_text("", encoding="utf-8")
        path.write_text(f"### 1. {name} — RN · **80** · Austin\n", encoding="utf-8")
        e = digest_applies.read_entries(str(path))[0]
        assert e["folder"] == f"Applications/{name}" and e["pdf"] == f"Applications/{name}/RN.pdf"
        assert e["already_built"] and not e["folder_note"]


def test_c_plus_plus_and_c_sharp_are_two_roles(tmp_path, monkeypatch):
    monkeypatch.setattr(digest_applies, "APPS", str(tmp_path / "Applications"))
    monkeypatch.setattr(digest_applies, "DIGESTS", str(tmp_path))
    monkeypatch.setattr(digest_applies.tracker, "ROOT", str(tmp_path))
    track(tmp_path, **{'"C++ Developer"': "2026-11-02"})
    path = tmp_path / "2026-11-02.md"
    path.write_text("### 1. Acme — C++ Developer · **80**\n\n"
                    "### 2. Acme — C# Developer · **79**\n", encoding="utf-8")
    assert [e["status"] for e in digest_applies.read_entries(str(path))] == ["applied", None]
    assert digest_applies.outcomes()["applications"][0]["digest"]["n"] == 1


@pytest.mark.parametrize("boxes, marks, after", [
    ("", {"apply": True}, "- [x] apply\n"),
    ("", {"apply": True, "letter": True}, "- [x] apply\n- [x] cover letter\n"),
    ("", {"skip": True, "skip_reason": "too far"}, "- [x] skip — reason: too far\n"),
    ("- [ ] skip\n", {"apply": True}, "- [x] apply\n- [ ] skip\n"),
    ("- [x] apply\n- [ ] cover letter\n", {"apply": False, "skip": True},
     "- [ ] apply\n- [x] skip — reason:\n- [ ] cover letter\n"),
    ("", {"apply": False}, "")])
def test_a_tick_on_an_entry_without_that_box_adds_it(tmp_path, boxes, marks, after):
    path = tmp_path / "2026-11-02.md"
    page = "### 1. Acme — RN · **80**\n{}\n**Why:** Near.\n\n### 2. Birch — RN · **79**\n"
    path.write_text(page.format(boxes), encoding="utf-8")
    assert digest_applies.write_marks(str(path), 1, **marks) == (after != boxes)
    assert path.read_text(encoding="utf-8") == page.format(after)


def test_a_number_used_twice_is_told_apart_by_its_role(tmp_path):
    path = tmp_path / "2026-11-02.md"
    page = ("### 1. Acme — RN · **80**\n- [{}] apply\n\n## Run 2\n\n"
            "### 1. Birch — RN · **79**\n- [{}] apply\n\n### 2. Cedar — RN\n- [ ] apply\n")
    path.write_text(page.format(" ", " "), encoding="utf-8")
    mark = lambda **kw: digest_applies.write_marks(str(path), 1, apply=True, **kw)  # noqa: E731
    assert mark(entry={"company": "Birch", "title": "RN"}, expect={"apply": False})
    assert path.read_text(encoding="utf-8") == page.format(" ", "x")
    with pytest.raises(digest_applies.tracker.Conflict, match="is now Acme"):
        mark(entry={"company": "Cedar", "title": "RN"})
    assert mark() and path.read_text(encoding="utf-8") == page.format("x", "x")
