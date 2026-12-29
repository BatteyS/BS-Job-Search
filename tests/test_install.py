"""install.sh, the one-step Mac setup, run against stand-ins.

Each test gives the installer a home folder of its own and a folder of fake
programs ahead of the real ones on PATH: Apple's (sw_vers, xcode-select,
osacompile, plutil, codesign, lsregister), uv and Claude Code and their installers (curl
hands out a script that puts the fake in ~/.local/bin), and a git that works
only once the fake Command Line Tools are in. The template is a local git
repository. So the installer's own decisions run for real, on any system,
offline, and every outside call it makes is written to a log the tests read.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from helpers import ROOT

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="install.sh is for macOS")

APP = "Job Search.app"
APP_ID = "io.github.batteys.bs-job-search"

STUBS = {
    "uname": """case "$1" in -s) echo "${STUB_UNAME:-Darwin}" ;; -m) echo "${STUB_ARCH:-arm64}" ;; *) echo Darwin ;; esac""",
    "sw_vers": """echo "${STUB_MACOS:-14.5}\"""",
    "sysctl": "echo 0",
    "pgrep": "exit 1",
    "id": """if [ "$1" = -u ] && [ -n "${STUB_ROOT:-}" ]; then echo 0; else exec /usr/bin/id "$@"; fi""",
    "xcode-select": """case "$1" in
  -p) if [ -f "$STUB_STATE/clt" ]; then echo "$STUB_STATE/dev"; else exit 2; fi ;;
  --install) echo "xcode-select --install" >>"$STUB_STATE/calls"
    if [ -n "${STUB_CLT_SAYS:-}" ]; then echo "$STUB_CLT_SAYS" >&2; exit 1; fi
    touch "$STUB_STATE/clt" ;;
esac""",
    "git": """[ -f "$STUB_STATE/clt" ] || { echo "xcrun: error: no developer tools" >&2; exit 1; }
exec "$REAL_GIT" "$@\"""",
    "curl": """echo "curl $*" >>"$STUB_STATE/calls"
for a in "$@"; do url=$a; done
case $url in
  https://github.com) exit 0 ;;
  https://astral.sh/uv/install.sh) echo 'mkdir -p "$HOME/.local/bin" && cp "$STUB_STATE/uv" "$HOME/.local/bin/uv"' ;;
  https://claude.ai/install.sh) echo 'mkdir -p "$HOME/.local/bin" && cp "$STUB_STATE/claude" "$HOME/.local/bin/claude"' ;;
  *) exit 22 ;;
esac""",
    "osacompile": """mkdir -p "$2/Contents/Resources/Scripts" "$2/Contents/MacOS" &&
cp "$3" "$2/Contents/Resources/Scripts/main.applescript" && : >"$2/Contents/Info.plist\"""",
    "plutil": """case "$1" in
  -insert) grep -q "^$2=" "$5" && exit 1; echo "$2=$4" >>"$5" ;;
  -replace) echo "$2=$4" >>"$5" ;;
  -extract) sed -n "s/^$2=//p" "$6" 2>/dev/null ;;
esac""",
    "codesign": "exit 0",
    "lsregister": 'echo "lsregister $*" >>"$STUB_STATE/calls"',
    "iconutil": 'echo "iconutil $*" >>"$STUB_STATE/calls"; : >"$5"',   # -c icns SET -o OUT
    "open": 'echo "open $*" >>"$STUB_STATE/calls"',
}

# Installed by the fake installers above, into ~/.local/bin.
UV = """echo "uv $*" >>"$STUB_STATE/calls"
case "$1" in
  --version) echo "uv 0.13.6" ;;
  sync) mkdir -p .venv ;;
  run) shift; [ "$1" = --no-sync ] && shift; [ "$1" = python ] && shift; exec "$STUB_PYTHON" "$@" ;;
esac"""
CLAUDE = """echo "claude $*" >>"$STUB_STATE/calls"
case "$*" in
  --version) echo "2.1.317 (Claude Code)" ;;
  "auth status --json")
    if [ -f "$STUB_STATE/free" ]; then echo '{"loggedIn": true, "authMethod": "claude.ai", "subscriptionType": "free"}'
    elif [ -f "$STUB_STATE/signed-in" ]; then echo '{"loggedIn": true, "authMethod": "claude.ai", "subscriptionType": "pro"}'
    else echo '{"loggedIn": false}'; fi ;;
esac"""


def script(path, body):
    Path(path).write_text("#!/bin/sh\n" + body + "\n")
    os.chmod(path, 0o755)


def commit(repo, message):
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm",
                    message], cwd=repo, check=True)


@pytest.fixture
def mac(tmp_path):
    """A Mac with nothing installed, and a template to clone."""
    home, stubs, state, template = (tmp_path / d for d in ("home", "stubs", "state", "template"))
    for d in (home, stubs, state):
        d.mkdir()
    for name, body in STUBS.items():
        script(stubs / name, body)
    script(state / "uv", UV)
    script(state / "claude", CLAUDE)

    # The template: enough of a copy for the installer to know one.
    for rel in ("ui/server.py", "scripts/doctor.py", "scripts/install_latex.py"):
        (template / rel).parent.mkdir(parents=True, exist_ok=True)
        (template / rel).write_text("")
    subprocess.run(["git", "init", "-q", "-b", "main", str(template)], check=True)
    commit(template, "before the launcher")
    (template / "ui/launch.sh").write_text("#!/bin/sh\n")
    shutil.copy(os.path.join(ROOT, "install.sh"), template / "install.sh")
    commit(template, "the launcher")

    env = {"HOME": str(home), "PATH": f"{stubs}:/usr/bin:/bin:/usr/sbin:/sbin",
           "TMPDIR": str(tmp_path), "STUB_STATE": str(state), "STUB_PYTHON": sys.executable,
           "REAL_GIT": shutil.which("git"), "BS_TEMPLATE_URL": str(template), "LANG": "C",
           # Only the fakes: never this machine's own uv or Claude Code, and never
           # its LaunchServices.
           "BS_TOOL_DIRS": f"{home}/.local/bin", "BS_LSREGISTER": f"{stubs}/lsregister"}

    class Mac:
        pass
    m = Mac()
    m.home, m.state, m.template, m.env, m.tmp = home, state, template, env, tmp_path

    def run(*args, how="bash -c", extra=None):
        """The installer as the README's one line runs it (bash -c), piped (sh
        -s, stdin the script), or from inside a copy (sh install.sh)."""
        e = {**env, **(extra or {})}
        text = open(os.path.join(ROOT, "install.sh")).read()
        if how == "bash -c":
            argv, stdin = ["bash", "-c", text, *args], subprocess.DEVNULL
        elif how == "sh -s":
            argv, stdin = ["sh", "-s", "--", *args], None
        else:
            argv, stdin = ["sh", how, *args], subprocess.DEVNULL
        (state / "calls").write_text("")
        # A session of its own: no terminal to ask in, even when pytest runs in
        # one, so nothing waits for an answer that never comes.
        r = subprocess.run(argv, env=e, cwd=str(tmp_path), capture_output=True, text=True,
                           input=text if stdin is None else None,
                           stdin=stdin if stdin is not None else None, timeout=120,
                           start_new_session=True)
        r.calls = (state / "calls").read_text().splitlines()
        r.all = r.stdout + r.stderr
        return r
    m.run = run
    return m


def test_a_fresh_mac_gets_everything_and_the_desktop_app(mac):
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 0, r.all
    calls = "\n".join(r.calls)
    assert "xcode-select --install" in calls                 # git, through Apple's tools
    assert "astral.sh/uv/install.sh" in calls and "claude.ai/install.sh" in calls
    assert "uv python install 3.12" in calls                 # fetched while git downloads
    assert "uv sync --inexact" in calls                      # extras installed earlier stay
    assert "claude auth login" not in calls                  # no terminal to sign in from
    assert "Sign in later" in r.stdout

    copy = mac.home / "job-search"
    assert (copy / "ui" / "launch.sh").is_file() and (copy / ".venv").is_dir()
    app = mac.home / "Desktop" / APP
    opener = (app / "Contents/Resources/open.sh").read_text()
    assert f"FOLDER='{copy}'" in opener
    plist = (app / "Contents/Info.plist").read_text()
    assert f"CFBundleIdentifier={APP_ID}" in plist
    applescript = (app / "Contents/Resources/Scripts/main.applescript").read_text()
    assert "open.sh" in applescript and str(copy) not in applescript   # the path lives in open.sh
    # The Launch button on seanbattey.com opens it through bs-job-search://launch:
    # the bundle claims the scheme, the script answers the link, and LaunchServices
    # hears of it without anyone opening it first.
    assert f'"CFBundleURLName":"{APP_ID}","CFBundleURLSchemes":["bs-job-search"]' in plist
    assert "on open location" in applescript
    assert f"lsregister -f {app}" in r.calls
    assert not list(mac.tmp.glob("job-search-*"))            # its temporary files are gone


def test_the_first_option_after_the_readme_line_counts(mac):
    other = mac.tmp / "other"
    r = mac.run("--dir", str(other), "--no-latex")
    assert r.returncode == 0, r.all
    assert (other / ".venv").is_dir() and not (mac.home / "job-search").exists()
    for args in (["--no-open"], ["--", "--no-open"]):
        r = mac.run(*args)
        assert r.returncode == 0, r.all
        assert not any(c.startswith("open ") for c in r.calls)


@pytest.mark.parametrize("how", ["bash -c", "sh -s", "/bin/bash -s", "file"])
def test_help_says_something_however_it_is_run(mac, how):
    """From the web there is no file to read the help from: $0 is the option,
    or the shell."""
    if how == "/bin/bash -s":
        with open(os.path.join(ROOT, "install.sh"), encoding="utf-8") as fh:
            r = subprocess.run(["/bin/bash", "-s", "--", "--help"], stdin=fh, env=mac.env,
                               cwd=str(mac.tmp), capture_output=True, text=True, timeout=60)
    else:
        r = mac.run("--help", how=str(mac.template / "install.sh") if how == "file" else how)
    assert r.returncode == 0 and r.stderr == ""
    if how == "file":
        assert r.stdout.startswith("BS Job Search, set up on a Mac") and "--no-latex" in r.stdout
    else:
        assert "https://github.com/BatteyS/BS-Job-Search#get-started" in r.stdout
        assert len(r.stdout.splitlines()) == 1


# A uv that knows the certificates' new name, and one from before it, which
# refuses the name as an option or in uv.toml.
CERTS = {"system-certs": ("UV_SYSTEM_CERTS", ""),
         "native-tls": ("UV_NATIVE_TLS", "--system-certs) exit 2 ;;\n  ")}


@pytest.mark.parametrize("had", [None, '[[index]]\nurl = "https://mirror.example.com/simple"'])
@pytest.mark.parametrize("key", CERTS)
def test_a_network_that_inspects_https_gets_the_macs_certificates(mac, had, key):
    """The key goes above what uv.toml held: below, it would land in its last table."""
    env, older = CERTS[key]
    script(mac.state / "uv", UV.replace(
        "sync)", older + f'sync) [ -n "${env}" ] || {{ echo "invalid peer certificate" >&2; exit 2; }};'))
    toml = mac.home / ".config/uv/uv.toml"
    if had:
        toml.parent.mkdir(parents=True)
        toml.write_text(had)
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 0 and "inspects HTTPS" in r.stdout, r.all
    assert toml.read_text().strip() == f"{key} = true\n{had or ''}".strip()


@pytest.mark.parametrize("site, name", [("astral.sh/uv", "uv"), ("claude.ai", "Claude Code")])
def test_a_download_that_fails_stops_before_the_copy(mac, site, name):
    script(mac.tmp / "stubs/curl", STUBS["curl"].replace(f"https://{site}/install.sh)", "no)"))
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 1 and f"{name} did not install" in r.stderr, r.all
    assert not (mac.home / "job-search").exists()


def test_an_app_that_cannot_be_made_leaves_no_temporary_files(mac):
    script(mac.tmp / "stubs/osacompile", "exit 1")
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 1 and "Could not make Job Search" in r.stderr, r.all
    assert not list(mac.tmp.glob("job-search-*"))


def test_running_it_again_installs_nothing_and_remakes_the_app(mac):
    assert mac.run("--no-latex", "--no-open").returncode == 0
    (mac.state / "signed-in").touch()
    stale = mac.home / "Desktop" / APP / "Contents/Resources/stale"
    stale.write_text("")
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 0, r.all
    calls = "\n".join(r.calls)
    assert "xcode-select --install" not in calls and "install.sh" not in calls
    assert "signed in" in r.stdout
    assert not stale.exists()                                # made anew


def test_piped_and_from_inside_a_copy(mac):
    r = mac.run("--no-latex", "--no-open", how="sh -s")
    assert r.returncode == 0, r.all
    copy = mac.home / "job-search"
    # From inside a copy, that copy is the one, wherever it is.
    moved = mac.tmp / "elsewhere" / "my search"
    moved.parent.mkdir()
    shutil.move(str(copy), str(moved))
    r = mac.run("--no-latex", "--no-open", how=str(moved / "install.sh"))
    assert r.returncode == 0, r.all
    assert not copy.exists()
    opener = (mac.home / "Desktop" / APP / "Contents/Resources/open.sh").read_text()
    assert f"FOLDER='{moved}'" in opener


def test_a_copy_from_before_the_launcher_is_brought_up_to_date(mac):
    copy = mac.home / "job-search"
    (mac.state / "clt").touch()
    subprocess.run(["git", "clone", "-q", str(mac.template), str(copy)], check=True)
    subprocess.run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=copy, check=True)
    assert not (copy / "ui/launch.sh").exists()
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 0, r.all
    assert (copy / "ui/launch.sh").is_file()
    assert "brought in the template's last 1 update(s)" in r.stdout


def test_a_copy_with_work_in_it_is_never_updated_by_force(mac):
    copy = mac.home / "job-search"
    (mac.state / "clt").touch()
    subprocess.run(["git", "clone", "-q", str(mac.template), str(copy)], check=True)
    subprocess.run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=copy, check=True)
    (copy / "ui/server.py").write_text("# my change\n")
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 1
    assert "Update" in r.stderr and (copy / "ui/server.py").read_text() == "# my change\n"


# uv.lock as the template has it, and as uv rewrites it where a mirror is set.
LOCK = """version = 1

[[package]]
name = "demo"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://files.pythonhosted.org/packages/ab/demo-1.0-py3-none-any.whl", hash = "sha256:aa", size = 10, upload-time = "2026-01-02T03:04:05.678Z" },
]
"""
MIRRORED = """version = 1

[[package]]
name = "demo"
version = "1.0"
source = { registry = "https://mirror.example.com/simple" }
wheels = [
    { url = "https://mirror.example.com/files/demo-1.0-py3-none-any.whl", hash = "sha256:aa" },
]
"""


@pytest.mark.parametrize("lock, updated", [
    (MIRRORED, True),
    (MIRRORED.replace("sha256:aa", "sha256:bb"), False),
    (MIRRORED.replace('"1.0"', '"1.1"'), False),
])
def test_a_mirrors_addresses_in_uv_lock_do_not_hold_up_the_update(mac, lock, updated):
    """A uv set to a company's mirror writes its addresses into uv.lock, which is
    no work of the user's; a change of the packages themselves may be."""
    (mac.template / "uv.lock").write_text(LOCK)
    commit(mac.template, "a lockfile")
    copy = mac.home / "job-search"
    (mac.state / "clt").touch()
    subprocess.run(["git", "clone", "-q", str(mac.template), str(copy)], check=True)
    (mac.template / "uv.lock").write_text(LOCK.replace("demo", "newer"))
    commit(mac.template, "a newer lockfile")
    (copy / "uv.lock").write_text(lock)
    # The packages install only once the template's fix is in.
    script(mac.state / "uv", UV.replace("sync)", "sync) grep -q newer uv.lock || exit 1;"))
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == (0 if updated else 1), r.all
    assert ("brought in the template's last 1 update(s)" in r.stdout) == updated
    assert (copy / "uv.lock").read_text() == (LOCK.replace("demo", "newer") if updated else lock)


def test_a_uv_older_than_the_lockfile_updates_itself(mac):
    script(mac.state / "uv", UV.replace(
        "sync)", 'self) touch "$STUB_STATE/updated" ;;\n  sync) [ -f "$STUB_STATE/updated" ] || '
                 '{ echo "error: Failed to parse uv.lock: unsupported version" >&2; exit 2; };'))
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 0, r.all
    assert [c for c in r.calls if c.startswith(("uv self", "uv sync"))] == [
        "uv sync --inexact", "uv self update", "uv sync --inexact"]
    assert "so it updated itself" in r.stdout
    assert (mac.home / "job-search/.venv").is_dir()


def test_someone_elses_job_search_app_is_left_alone(mac):
    theirs = mac.home / "Desktop" / APP
    theirs.mkdir(parents=True)
    (theirs / "mine.txt").write_text("keep")
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 0, r.all
    assert (theirs / "mine.txt").read_text() == "keep"
    assert (mac.home / "Applications" / APP / "Contents/Resources/open.sh").is_file()
    assert "Applications folder" in r.stdout


@pytest.mark.parametrize("extra, says", [
    ({"STUB_MACOS": "12.7.4"}, "needs macOS 13"),
    ({"STUB_ROOT": "1"}, "without sudo"),
    ({"STUB_UNAME": "Linux"}, "for macOS"),
])
def test_it_stops_early_where_it_cannot_work(mac, extra, says):
    r = mac.run("--no-latex", "--no-open", extra=extra)
    assert r.returncode == 1 and says in r.stderr
    assert not (mac.home / "job-search").exists()


def test_a_folder_in_the_way_is_not_touched(mac):
    taken = mac.home / "job-search"
    taken.mkdir()
    (taken / "notes.txt").write_text("mine")
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 1 and "is not a copy of BS Job Search" in r.stderr
    assert os.listdir(taken) == ["notes.txt"]


def test_the_phone_is_asked_for_and_never_blocks_the_rest(mac):
    """--phone hands over to ui/phone.py, through the copy's own Python; a
    phone step that does not finish still leaves the Desktop app made. With no
    terminal to ask in, and no --phone, nothing is asked."""
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 0 and "Your phone" not in r.stdout
    r = mac.run("--no-latex", "--no-open", "--phone")
    assert r.returncode == 0, r.all
    assert "uv run --no-sync python ui/phone.py enable" in "\n".join(r.calls)
    assert "Not finished" in r.stdout                       # the stand-in copy has no phone.py
    assert (mac.home / "Desktop" / APP / "Contents/Resources/open.sh").is_file()
    # Every command it prints works from a new Terminal window: it starts with its cd.
    assert "cd ~/job-search && sh install.sh --phone" in r.stdout


def test_a_free_plan_is_not_taken_for_signed_in(mac):
    """A claude.ai account on the Free plan signs in, but cannot run Claude Code:
    the installer says so, and how to sign in with a Console account instead."""
    (mac.state / "free").touch()
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 0, r.all
    assert "Free plan" in r.stdout and "auth login --console" in r.stdout
    assert "ok    signed in" not in r.stdout
    # With no terminal to sign in from, both ways are printed for later.
    assert "Sign in later" in r.stdout and r.stdout.count("auth login --console") >= 2


def test_tools_apple_says_are_in_but_macos_cannot_find_stop_with_the_fix(mac):
    r = mac.run("--no-latex", "--no-open", extra={
        "STUB_CLT_SAYS": "xcode-select: error: command line tools are already installed, "
                         "use \"Software Update\" in System Settings to install updates"})
    assert r.returncode == 1
    assert "sudo xcode-select --reset" in r.stderr and "administrator" in r.stderr
    assert "A window from Apple has opened" not in r.stdout
    r = mac.run("--no-latex", "--no-open", extra={"STUB_CLT_SAYS": "something else went wrong"})
    assert r.returncode == 1 and "did not start" in r.stderr and "something else" in r.stderr


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can write anywhere")
def test_a_local_folder_root_owns_is_named_with_the_command_filled_in(mac):
    local = mac.home / ".local"
    local.mkdir()
    local.chmod(0o555)
    try:
        r = mac.run("--no-latex", "--no-open")
    finally:
        local.chmod(0o755)
    assert r.returncode == 1
    user = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    assert f"sudo chown -R {user} '{local}'" in r.stderr
    assert "administrator" in r.stderr


def test_latex_says_it_is_still_working_while_it_installs(mac):
    """A download can stall, and silence reads as stuck: the installer says once
    a minute (here, a second) that LaTeX is still installing."""
    (mac.template / "scripts/install_latex.py").write_text(
        "import sys, time\n"
        "if '--check' in sys.argv:\n    print('No LaTeX here.'); sys.exit(1)\n"
        "time.sleep(2.5)\nprint('LaTeX is ready.')\n")
    commit(mac.template, "a LaTeX installer that takes a while")
    r = mac.run("--no-open", extra={"BS_TICK": "1"})
    assert r.returncode == 0, r.all
    assert "still working (0 min)..." in r.stdout
    assert "TinyTeX, with the packages the templates use" in r.stdout


def test_done_says_where_the_app_is_and_opens_it_through_the_app(mac):
    """The page opens through Job Search itself, not from the installer's
    Terminal window, which could otherwise stop it on closing."""
    r = mac.run("--no-latex")
    assert r.returncode == 0, r.all
    app = mac.home / "Desktop" / APP
    assert f"open {app}" in r.calls
    assert "Job Search is on your Desktop" in r.stdout

    theirs = mac.home / "Desktop" / APP / "Contents"
    (theirs / "Info.plist").write_text("CFBundleIdentifier=someone.else\n")
    (theirs / "Resources/open.sh").write_text("#!/bin/sh\n")
    r = mac.run("--no-latex")
    assert r.returncode == 0, r.all
    assert f"open {mac.home / 'Applications' / APP}" in r.calls
    assert "Job Search is in the Applications folder in your home folder" in r.stdout


def test_phone_access_set_up_before_is_checked_again(mac):
    """Once phone access is set up, each run asks ui/phone.py whether it still
    works, and passes on why not, rather than saying it is set up."""
    assert mac.run("--no-latex", "--no-open").returncode == 0
    copy = mac.home / "job-search"
    (copy / "data").mkdir(exist_ok=True)
    (copy / "data/ui-remote.json").write_text("{}")
    move = "    mv '/Users/pat/Documents/A Folder/Job Search' ~/job-search && cd ~/job-search && sh install.sh --phone"
    (copy / "ui/phone.py").write_text(
        "import sys\n"
        "if sys.argv[1:] == ['check']:\n"
        "    print('Phone access: switched off. Turn it on in Login Items.' + ' More words.' * 9)\n"
        f"    print({move!r})\n"
        "    sys.exit(1)\n")
    r = mac.run("--no-latex", "--no-open")
    assert r.returncode == 0, r.all
    assert "uv run --no-sync python ui/phone.py check" in "\n".join(r.calls)
    assert "switched off" in r.stdout and "set up;" not in r.stdout
    assert move + "\n" in r.stdout                  # on one line, to paste
    assert max(len(ln) for ln in r.stdout.splitlines() if "More words" in ln) <= 90

    (copy / "ui/phone.py").write_text("raise SystemExit(1)\n")
    r = mac.run("--no-latex", "--no-open")
    assert "could not be checked" in r.stdout and "\n            cd ~/job-search && sh install.sh --phone\n" in r.stdout

    (copy / "ui/phone.py").write_text("print('set up: https://mac.example.ts.net/ opens the page on your phone')\n")
    r = mac.run("--no-latex", "--no-open")
    assert "ok    set up: https://mac.example.ts.net/" in r.stdout


# ------------------------------------------------------------ the launcher

LAUNCH_STUBS = {
    # The port's answer: a page started here, the agent's (as another copy), a
    # connection nothing answers in time (curl's 28), or nothing.
    "curl": """for a in "$@"; do url=$a; done
port=$(printf '%s' "$url" | sed -n 's|http://127.0.0.1:\\([0-9]*\\)/.*|\\1|p')
if [ -f "$STUB_STATE/started-$port" ]; then printf '{"app":"BS Job Search","root":"%s"}' "$STUB_ROOT"; exit 0; fi
if [ "$port" = "$BS_PORT" ]; then
  case $STUB_AGENT in
    another) printf '{"app":"BS Job Search","root":"/elsewhere"}'; exit 0 ;;
    stuck|slow|starting)
      if [ -f "$STUB_STATE/killed" ]; then printf '{"app":"BS Job Search","root":"%s"}' "$STUB_ROOT"; exit 0; fi
      exit 28 ;;
  esac
fi
exit 7""",
    # launchd's agent, its page pid 4242.
    "launchctl": """case $1 in
  print) [ "$STUB_AGENT" != none ] && printf '%s = {\\n\\tstate = running\\n\\tpid = 4242\\n}\\n' "$2" ;;
  kill) echo "launchctl $*" >>"$STUB_STATE/calls"; touch "$STUB_STATE/killed" ;;
  *) exit 1 ;;
esac""",
    # The agent's page: past its uv sync, and up a day, or five seconds when starting.
    "ps": """case "$*" in
  *command=*) echo "/copy/.venv/bin/python ui/server.py --launchd --idle-exit 10" ;;
  *etime=*) if [ "$STUB_AGENT" = starting ]; then echo "   00:05"; else echo "01-05:15:11"; fi ;;
esac""",
    # Its listening socket, which a stuck page has closed and a starting one has yet to take.
    "lsof": """case $STUB_AGENT in stuck|starting) exit 1 ;; esac
echo 4242""",
    "uv": """echo "uv $*" >>"$STUB_STATE/calls"
prev=; for a in "$@"; do [ "$prev" = --port ] && touch "$STUB_STATE/started-$a"; prev=$a; done
sleep 2""",
    "open": 'echo "open $*" >>"$STUB_STATE/calls"',
    "osascript": 'echo "osascript $*" >>"$STUB_STATE/calls"',
}


def launch(tmp_path, agent) -> tuple[str, str, str]:
    """Run ui/launch.sh among the fakes: what it called, its log, its stderr."""
    home, state = tmp_path / "home", tmp_path / "state"
    stubs = home / ".local" / "bin"       # first on the PATH the launcher builds
    stubs.mkdir(parents=True)
    state.mkdir()
    for name, body in LAUNCH_STUBS.items():
        script(stubs / name, body)
    env = {"HOME": str(home), "PATH": f"{stubs}:/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C",
           "STUB_STATE": str(state), "STUB_ROOT": os.path.realpath(ROOT), "STUB_AGENT": agent,
           "BS_PORT": "18765", "BS_AGENT": "test.agent"}
    r = subprocess.run(["sh", os.path.join(ROOT, "ui", "launch.sh")], env=env, capture_output=True,
                       text=True, timeout=60, start_new_session=True)
    assert r.returncode == 0, r.stdout + r.stderr
    return ((state / "calls").read_text(),
            (home / "Library/Logs/BS Job Search.log").read_text(), r.stderr)


@pytest.mark.parametrize("agent, port", [("none", 18765), ("another", 18766), ("free", 18765)])
def test_the_desktop_app_opens_the_page_whatever_the_agent_does(tmp_path, agent, port):
    """ui/launch.sh, as Job Search on the Desktop runs it. With phone access set
    up, launchd's agent holds the port; when it does not answer as this copy,
    the page starts on the next free port all the same, for this Mac alone, and
    says how to set phone access up again. A first start says nothing in
    Terminal about a log that is not there yet."""
    calls, log, said = launch(tmp_path, agent)
    assert said == ""
    assert f"open http://127.0.0.1:{port}/" in calls
    if agent == "none":
        assert "Phone access" not in calls and "did not answer" not in log
    else:
        assert "Phone access is not answering" in calls
        assert "did not answer as this copy" in log and "sh install.sh --phone" in log


@pytest.mark.parametrize("agent", ["stuck", "slow", "starting"])
def test_a_page_launchd_started_that_stopped_serving_is_ended_not_waited_on(tmp_path, agent):
    """A page that closed its port without exiting holds launchd's port for
    good, so the launcher ends it, and launchd starts the page afresh for the
    next request, rather than waiting two minutes and opening a page elsewhere.
    A page that holds its socket is never ended, however slow (it may be
    working), and neither is one still starting."""
    calls, log, _ = launch(tmp_path, agent)
    if agent == "stuck":
        assert f"launchctl kill SIGKILL gui/{os.getuid()}/test.agent" in calls
        assert "open http://127.0.0.1:18765/" in calls
        assert "pid 4242) had stopped serving" in log
        assert "osascript" not in calls and "did not answer" not in log
    else:
        assert "launchctl kill" not in calls
        assert "open http://127.0.0.1:18766/" in calls
        assert "Getting the page ready" in calls and "did not answer as this copy" in log
