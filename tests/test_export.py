"""The template export: what is shared, and the personal-data check."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import pytest

from helpers import ROOT, run
import export_template as x

sys.path.insert(0, os.path.join(ROOT, "ui"))
import core  # noqa: E402

PRIVATE = ["profile/profile.md", "profile/filters.yaml", "profile/applications.yaml",
           "content/master.md",
           "content/story.md", "content/contact.local.md", "CLAUDE.local.md",
           "digests/2026-08-12.md", "data/seen.sqlite", "sources/companies.yaml",
           "sources/seed_companies.txt", "sources/adzuna.local.yaml",
           "Applications/Acme/Analyst.pdf", "Resume/.vscode/settings.json",
           ".claude/hooks/export_due.py", "tests/test_export_due.py"]
SHARED = ["scripts/fetch_jobs.py", ".claude/skills/setup/SKILL.md", "presets/metros.yaml",
          "examples/nurse-sacramento/master.md", "content/story.example.md", "LICENSE",
          "Resume/LaTeX/template.tex", "tests/test_export.py",
          "examples/nurse-sacramento/demo/applications.yaml"]


@pytest.mark.parametrize("path", PRIVATE)
def test_a_profile_is_never_shared(path):
    assert not x.is_engine(path)


@pytest.mark.parametrize("path", SHARED)
def test_the_engine_is_shared(path):
    assert x.is_engine(path)


def check(tmp_path, name: str, text: str, terms=()) -> list[str]:
    (tmp_path / name).write_text(text, encoding="utf-8")
    rxs = [(label, re.compile(rf"(?<!\w){re.escape(t)}(?!\w)", re.I)) for label, t in terms]
    return x.scan(str(tmp_path), [name], rxs)


def test_it_finds_an_email_a_phone_and_a_name(tmp_path):
    # Assembled here, so this file does not itself trip the check it tests.
    email, phone = "pat.lee" + "@" + "gmail.com", "(415) 867" + "-5309"
    hits = check(tmp_path, "notes.md",
                 f"Write to {email}\nor call {phone}\nThanks, Pat Lee\n",
                 terms=[("your name", "Pat Lee")])
    assert [h.split(":")[1] for h in hits] == ["1", "2", "3"], hits


def test_it_finds_a_phone_however_it_is_written(tmp_path, monkeypatch):
    assert len(check(tmp_path, "a.md", "Call 415-867" + "-5309.\n(415)867" + "-5309\n(+1 415) 867" + "-5309\n")) == 3
    copy_with_contact(tmp_path, monkeypatch,
                      f"---\n{HEADER}phone: (415) 867".encode() + b"-5309\n---\n")
    (tmp_path / "README.md").write_text("Call:\n4158675309\n+1 415/867/5309\n94158675309\n",
                                        encoding="utf-8")
    hits = x.scan(str(tmp_path), ["README.md"], x.personal_terms())
    assert hits == ["README.md:2: your phone", "README.md:3: your phone"]


def test_it_lets_the_placeholders_through(tmp_path):
    assert check(tmp_path, "contact.example.md",
                 "email: you@example.com\nphone: (555) 555-5555\n"
                 "git clone git@github.com:owner/repo.git\n") == []


def test_an_accented_name_and_text_in_an_old_encoding_are_checked(tmp_path, monkeypatch):
    (tmp_path / "examples").mkdir()
    email = "pat.lee" + "@" + "gmail.com"
    names = ["examples/latin.md", "examples/r\u00e9sum\u00e9.md"]
    for name, encoding in zip(names, ("cp1252", "utf-8")):
        (tmp_path / name).write_text(f"Caf\u00e9\n{email}\n", encoding=encoding)
    (tmp_path / "examples/pic.png").write_bytes(b"\x89\0" + email.encode())    # binary
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    monkeypatch.setattr(x, "ROOT", str(tmp_path))
    files = sorted(x.git_files("--others"))
    assert files == sorted([*names, "examples/pic.png"])
    assert [h.split(": ")[0] for h in x.scan(str(tmp_path), files, [])] == [f"{n}:2" for n in names]


def test_only_the_license_may_name_its_holder(tmp_path):
    terms = [("your name", "Pat Lee")]
    assert check(tmp_path, "LICENSE", "Copyright (c) 2026 Pat Lee\n", terms) == []
    assert check(tmp_path, "README.md", "Copyright (c) 2026 Pat Lee\n", terms) != []


def record_phone_access(tmp_path, monkeypatch, text: str) -> None:
    """Phone access recorded as `text`, in a copy that is otherwise empty."""
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / x.REMOTE).write_text(text, encoding="utf-8")
    monkeypatch.setattr(x, "ROOT", str(tmp_path))


def test_it_finds_this_macs_tailnet_address_and_login(tmp_path, monkeypatch):
    """A GitHub login is no email address, so only the recorded login finds it.
    Each name in the address is looked for alone, and only this Mac's: the
    phone tests' made-up address goes through."""
    # The file the check reads is the one ui/phone.py writes.
    assert os.path.normpath(os.path.join(ROOT, x.REMOTE)) == os.path.normpath(core.REMOTE)
    record_phone_access(tmp_path, monkeypatch, json.dumps(
        {"host": "jordans-mbp.tail7e3a91.ts.net", "login": "jordan@github", "port": 8765}))
    (tmp_path / "notes.md").write_text(
        "Open https://jordans-mbp.tail7e3a91.ts.net/ on the phone\n"
        "Tailscale is signed in as jordan@github\n"
        "This Mac is Jordans-MBP\n"
        "on the tailnet tail7e3a91\n"
        "The phone tests use averys-mac.tail1234.ts.net\n", encoding="utf-8")
    hits = x.scan(str(tmp_path), ["notes.md"], x.personal_terms())
    assert sorted({h.split(":")[1] for h in hits}) == ["1", "2", "3", "4"], hits


def test_phone_access_it_cannot_read_stops_the_check(tmp_path, monkeypatch):
    record_phone_access(tmp_path, monkeypatch, '{"host": "jordans-mbp.tail7e')
    with pytest.raises(SystemExit, match="ui-remote.json cannot be read"):
        x.personal_terms()
    os.remove(tmp_path / x.REMOTE)                  # never set up: nothing to look for
    assert x.personal_terms() == []


def test_an_employer_in_a_shared_file_stops_the_export(tmp_path, monkeypatch, capsys):
    (tmp_path / "content").mkdir()
    (tmp_path / "content/master.md").write_text(
        "# Experience\n\n## Zorblatt Labs | Analyst | Jan 2022 - Dec 2023\n- Did work\n",
        encoding="utf-8")
    (tmp_path / "README.md").write_text("As at Zorblatt Labs\n", encoding="utf-8")
    monkeypatch.setattr(x, "ROOT", str(tmp_path))
    monkeypatch.setattr(x, "git_files", lambda *a: ["README.md"])
    make_source(tmp_path)
    dest = tmp_path / "out"
    for arg in ("--check", str(dest)):
        monkeypatch.setattr("sys.argv", ["export_template.py", arg])
        assert x.main() == 1
        assert "README.md:1" in capsys.readouterr().err
    assert not dest.exists()


@pytest.mark.parametrize("kept", ["linkedin.com/in/patleezb", "linkedin.com/in/patleezb/",
                                  "www.linkedin.com/in/patleezb",
                                  "https://www.linkedin.com/in/patleezb/",
                                  "http://linkedin.com/in/patleezb"])
@pytest.mark.parametrize("key", ["linkedin", "github", "website", "portfolio"])
def test_a_link_is_found_however_the_contact_file_writes_it(tmp_path, monkeypatch, key, kept):
    copy_with_contact(tmp_path, monkeypatch, f"---\n{HEADER}{key}: {kept}\n---\n".encode())
    (tmp_path / "README.md").write_text("See linkedin.com/in/patleezb\n"
                                        "or https://www.linkedin.com/in/patleezb/.\n",
                                        encoding="utf-8")
    hits = x.scan(str(tmp_path), ["README.md"], x.personal_terms())
    assert hits == [f"README.md:1: your {key}", f"README.md:2: your {key}"]


def test_a_surname_before_a_comma_is_found_alone(tmp_path, monkeypatch):
    copy_with_contact(tmp_path, monkeypatch,
                      f"---\nname: Maria (Mia) Santosrn, RN\n{EMAIL_LINE}---\n".encode())
    (tmp_path / "README.md").write_text("Written by Santosrn\nand Mia\n", encoding="utf-8")
    hits = x.scan(str(tmp_path), ["README.md"], x.personal_terms())
    assert hits == ["README.md:1: a part of your name", "README.md:2: a part of your name"]


@pytest.mark.parametrize("wrapped", ["I was at Zorblatt\nLabs.", "> at Zorblatt\n> Labs.",
                                     "# at Zorblatt \n    # Labs", "  // Zorblatt\n  // Labs",
                                     "/* Zorblatt\n * Labs */", "at Zorblatt\r\nLabs"])
def test_an_employer_that_wraps_over_a_line_end_is_found(tmp_path, monkeypatch, wrapped):
    copy_with_contact(tmp_path, monkeypatch, f"---\n{HEADER}---\n".encode())
    (tmp_path / "content/master.md").write_text(
        "# Experience\n\n## Zorblatt Labs | Analyst | Jan 2022 - Dec 2023\n- Did work\n",
        encoding="utf-8")
    (tmp_path / "README.md").write_bytes(f"First line.\n{wrapped}\n".encode())
    hits = x.scan(str(tmp_path), ["README.md"], x.personal_terms())
    assert hits == ["README.md:2: an experience entry in master.md"]
    # Two paragraphs are not one name, and a long rule of signs is no trouble.
    (tmp_path / "README.md").write_text("Zorblatt\n\nLabs\nZorblatt\n" + "#" * 5000 + "\n",
                                        encoding="utf-8")
    assert x.scan(str(tmp_path), ["README.md"], x.personal_terms()) == []


def make_source(tmp_path) -> None:
    """Make the copy the repository the template comes from, by a file only it has."""
    (tmp_path / "tests").mkdir()
    (tmp_path / x.PRIVATE[0]).write_text("", encoding="utf-8")


def test_a_users_own_copy_is_not_faulted_for_ordinary_words(tmp_path, monkeypatch, capsys):
    """Its CI runs --check on every backup. The template's files say "target" and
    "mark" anyway; an email address or the user's phone number is still found."""
    # Assembled here, so this file does not itself trip the check it tests.
    copy_with_contact(tmp_path, monkeypatch,
                      f"---\nname: Mark May\n{EMAIL_LINE}phone: (415) 867".encode()
                      + b"-5309\n---\n")
    (tmp_path / "content/master.md").write_text(
        "# Experience\n\n## Target | Analyst | Jan 2022 - Dec 2023\n- Did work\n",
        encoding="utf-8")
    readme, dest = tmp_path / "README.md", tmp_path / "out"

    def main(arg: str) -> tuple[int, str]:
        monkeypatch.setattr("sys.argv", ["export_template.py", arg])
        return x.main(), capsys.readouterr().err

    readme.write_text("The target role may change: mark it\n", encoding="utf-8")
    assert main("--check") == (0, "")
    # Exporting that copy, to share it, is still held to everything.
    code, err = main(str(dest))
    assert code == 1 and "entry in master.md" in err and "part of your name" in err
    assert not dest.exists()
    readme.write_text("4158675309\nmark.may" + "@" + "gmail.com\n", encoding="utf-8")
    code, err = main("--check")
    assert code == 1 and "README.md:1: your phone" in err and "README.md:2: an email" in err
    # And the repository the template comes from is as strict as its export.
    readme.write_text("The target role may change: mark it\n", encoding="utf-8")
    make_source(tmp_path)
    code, err = main("--check")
    assert code == 1 and "entry in master.md" in err and "part of your name" in err


def test_the_examples_own_phone_is_not_the_users(tmp_path, monkeypatch):
    copy_with_contact(tmp_path, monkeypatch,
                      f"---\n{HEADER}phone: (555) 555-5555\n---\n".encode())
    assert x.personal_terms(phone_only=True) == []


@pytest.mark.parametrize("last", ["5553", "1555"])
def test_a_real_phone_that_holds_555_is_still_looked_for(tmp_path, monkeypatch, last):
    # Assembled here, so this file does not itself trip the check it tests.
    copy_with_contact(tmp_path, monkeypatch,
                      f"---\n{HEADER}phone: 415-867-{last}\n---\n".encode())
    (tmp_path / "tool.py").write_text("tel 415867" + last + "\n", encoding="utf-8")
    hits = x.scan(str(tmp_path), ["tool.py"], x.personal_terms(phone_only=True))
    assert hits == ["tool.py:1: your phone"]


@pytest.mark.parametrize("path", ["data/resume.txt", "demo-site/index.html"])
def test_what_is_saved_or_built_here_is_not_tracked(path):
    subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT, check=True)


def test_this_copy_passes():
    code, out = run("export_template", "--check")
    assert code == 0, out


def test_the_readme_checks_out_what_the_template_ships():
    """README's update for a copy with no shared history lists the paths to take
    from the template: every ENGINE pattern, and nothing else."""
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
        readme = fh.read()
    command = re.search(r"git checkout template/main -- (.*?)\n```", readme, re.S)
    assert command, "README has no checkout command"
    listed = command.group(1).replace("\\\n", " ").split()
    bases = [p.removesuffix("/*") for p in x.ENGINE]
    for base in bases:
        assert any(base == p or base.startswith(p + "/") for p in listed), base
    for p in listed:
        assert any(base == p or base.startswith(p + "/") for base in bases), p


# ------------------------------------- a contact file whose header cannot be read

# Made up, and assembled so this file does not trip the check it tests.
EMAIL_LINE = "email: pat.lee" + "@" + "example.org\n"
HEADER = "name: Pat Lee\n" + EMAIL_LINE
UNREADABLE = {
    "no closing line": f"---\n{HEADER}",
    "no dashes": HEADER,
    "a blank line first": f"\n---\n{HEADER}---\n",
    "empty": "",
    "no name": f"---\n{EMAIL_LINE}---\n",
    "no email": "---\nname: Pat Lee\nemail:\n---\n",
}


def copy_with_contact(tmp_path, monkeypatch, data: bytes) -> None:
    (tmp_path / "content").mkdir()
    (tmp_path / "content" / "contact.local.md").write_bytes(data)
    (tmp_path / "README.md").write_text("Thanks, Pat Lee\n", encoding="utf-8")
    monkeypatch.setattr(x, "ROOT", str(tmp_path))
    monkeypatch.setattr(x, "git_files", lambda *a: ["README.md"])


def test_a_contact_header_behind_a_byte_order_mark_is_read(tmp_path, monkeypatch, capsys):
    """Notepad writes one. The values behind it are looked for like any others."""
    copy_with_contact(tmp_path, monkeypatch, f"\ufeff---\n{HEADER}---\n".encode("utf-8"))
    dest = tmp_path / "out"
    monkeypatch.setattr("sys.argv", ["export_template.py", str(dest)])
    assert x.main() == 1
    assert "your name" in capsys.readouterr().err and not dest.exists()


@pytest.mark.parametrize("data", [*(t.encode("utf-8") for t in UNREADABLE.values()),
                                  "---\nname: Ren\u00e9e\n---\n".encode("cp1252")],
                         ids=[*UNREADABLE, "not UTF-8"])
def test_an_unreadable_contact_header_shares_nothing(tmp_path, monkeypatch, capsys, data):
    """Its values are what the check looks for. With none read, a file naming
    the user would pass, so nothing is checked off or copied."""
    copy_with_contact(tmp_path, monkeypatch, data)
    dest = tmp_path / "out"
    for args in (["--check"], [str(dest)]):
        monkeypatch.setattr("sys.argv", ["export_template.py", *args])
        with pytest.raises(SystemExit) as stopped:
            x.main()
        said = str(stopped.value)
        assert "content/contact.local.md" in said and "nothing was" in said.lower()
        assert "Pat Lee" not in said and "pat.lee" not in said
    assert not dest.exists() and "nothing personal" not in capsys.readouterr().out


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_a_contact_header_is_read_with_either_line_ending_and_with_quotes(
        tmp_path, monkeypatch, newline):
    text = f'---\nname: "Pat Lee"\n{EMAIL_LINE}---\n'.replace("\n", newline)
    copy_with_contact(tmp_path, monkeypatch, text.encode("utf-8"))
    hits = x.scan(str(tmp_path), ["README.md"], x.personal_terms())
    assert any("your name" in h for h in hits), hits
