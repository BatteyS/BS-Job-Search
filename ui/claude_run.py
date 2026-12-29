"""Running a skill through the user's own Claude Code, for the page.

The page starts `/job-scan`, `/tailor-digest` and the rest the way a person would
type them, through the Agent SDK driving a Claude Code binary in this folder. The
skills, CLAUDE.md and .claude/settings.json load as they do in a terminal, so what
runs is the real skill, and its rules hold.

Everything Claude Code would stop and ask a person -- a tool call no rule allows,
a write to one of the ground-truth files (an `ask` rule in settings.json), and
every AskUserQuestion -- arrives at one callback here, becomes a card in the page,
and waits for the answer. A write to master.md, story.md or profile.md therefore
always shows its exact text first, whatever the prompt said. A turn that ends
with a question in plain text leaves the run idle, and the page's reply box sends
the answer into the same session.

A run reads postings, which anyone can write, so it also gets `ask` rules of its
own for the project's code, instructions and settings (CODE_FOLDERS, CODE_FILES).
They are passed to the session here rather than written in .claude/settings.json,
where they would also prompt every session that is developing this project.

Each run gets the model and effort router.py picks for it, and passes the plan
usage every request reports on to usage.py, with the run's own tokens and cost.

Only find_claude() and the pure helpers run without the SDK installed; ClaudeRun
imports it when a run starts, so the page and the tests work without it.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import glob
import json
import os
import platform
import posixpath
import re
import shutil
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402
import router  # noqa: E402
import usage  # noqa: E402

ROOT = core.ROOT
INDEX = os.path.join(ROOT, "data", "ui-runs.json")
DIAGNOSTIC = ("[ede_diagnostic]", "[session_crash]")   # Claude Code's lines for itself

# The files CLAUDE.md calls ground truth. settings.json has an `ask` rule for
# each, which is what routes their edits to the card; this list only decides how
# the card looks (the exact text, and no "always allow").
GROUND_TRUTH = ("profile/profile.md", "content/master.md", "content/story.md")
FACT_FOLDERS = {p.split("/")[0] for p in GROUND_TRUTH}
# Commands that go to a folder, or write into one.
MOVERS = re.compile(r"(?<![\w./-])(?:cd|pushd|cp|mv|rm|tee|install|rsync|ln)\s")
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")

# What a run must not change without asking: the code the pre-approved commands
# run, what Claude Code and the page load, the tests, the installers, the two
# LaTeX templates, what git ignores, git's own folder (its hooks and config run
# when the page updates or backs up), what `uv run` installs from, and the page's
# own records (ui-remote.json says which account may open it from a phone). An
# instruction hidden in a posting must not get past a card here. No skill writes
# any of these.
CODE_FOLDERS = ("scripts", "ui", "tests", ".claude", ".venv", ".git", ".github",
                ".vscode")
CODE_FILES = ("CLAUDE.md", "CLAUDE.local.md", "install.sh", "install.ps1", "start.command",
              "start.cmd", "pyproject.toml", "uv.lock", "uv.toml", ".python-version",
              ".gitignore", ".mcp.json", "conftest.py", "Resume/LaTeX/template.tex",
              "Resume/LaTeX/letter.tex", "data/ui-remote.json", "data/ui-runs.json",
              "data/ui-usage.json")

# The tools that run a command line. A card for one is judged by what it says.
SHELL_TOOLS = ("Bash", "PowerShell", "Monitor")
# The start of a command that runs one of the project's scripts.
RUNS_SCRIPT = re.compile(r"(?:uv run (?:--extra \w+ )?|\.venv/bin/)?(?:python3?|py) "
                         r"(scripts/\w+\.py)(?=[\s;&|]|$)")


def guard_settings() -> str:
    """The settings a run adds to the project's own, as the JSON Claude Code
    takes. Its rules merge with every other settings file, and an `ask` rule
    prompts even where another file or the permission mode would allow. An Edit
    rule covers Write too."""
    paths = [f"{folder}/**" for folder in CODE_FOLDERS] + list(CODE_FILES)
    return json.dumps({"permissions": {"ask": [f"Edit({p})" for p in paths]}})

# What to do when the SDK is missing. Only a Python without uv can lack it.
SDK_MISSING = ("the Agent SDK is not installed: start the page with uv run ui/server.py, "
               "or pip install claude-agent-sdk")

# Where a Claude Code binary may be, after BS_CLAUDE_BIN and PATH.
USUAL_PATHS = ("~/.claude/local/claude", "~/.local/bin/claude", "~/.local/bin/claude.exe",
               "~/.npm-global/bin/claude",
               "/usr/local/bin/claude", "/opt/homebrew/bin/claude",
               "~/node_modules/.bin/claude", "~/.yarn/bin/claude")
# The Claude desktop app keeps its own copy, one folder per version.
DESKTOP_GLOB = "~/Library/Application Support/Claude/claude-code/*/*/claude.app/Contents/MacOS/claude"
# How find_claude() names the copy inside the Agent SDK, the last resort.
BUNDLED = "the Agent SDK's own copy"

# Claude Code's own installer, by system (code.claude.com/docs/en/setup), for
# the page to show when it finds no Claude Code of the user's own.
INSTALL = {"Windows": "irm https://claude.ai/install.ps1 | iex"}
INSTALL_UNIX = "curl -fsSL https://claude.ai/install.sh | bash"
# Where to run the commands the page shows, by system: they are PowerShell's on
# Windows, and fail in cmd.exe.
WHERE = {"Windows": "PowerShell (Start menu, type PowerShell)",
         "Darwin": "Terminal on the Mac (in Applications, Utilities)"}

# What a page started from inside a Claude Code session inherits from it.
# server.main() takes these out of its own environment, since the SDK hands all
# of that to a run. By name: other CLAUDE_CODE_* may be how the user signs in.
PARENT_SESSION = ("CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
                  "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
                  "CLAUDE_CODE_BRIDGE_SESSION_ID")

# name -> label, what it does, the slash command, what it needs from the page:
# None, "date" (the open digest, optional), "text" (a URL or pasted posting), or
# "application" (a company and job title with a posting filed under Applications/).
SKILLS: dict[str, tuple[str, str, str, str | None]] = {
    "job-scan": ("Job scan", "Fetch, filter, score against your profile, and write a digest",
                 "/job-scan", None),
    "tailor-digest": ("Tailor the digest",
                      "A resume for every apply on a digest, and a letter for every cover letter",
                      "/tailor-digest", "date"),
    "tailor-resume": ("Tailor a resume", "One resume for one posting", "/tailor-resume", "text"),
    "cover-letter": ("Cover letter",
                     "A letter for one posting; asks you for what your files lack",
                     "/cover-letter", "text"),
    "interview-prep": ("Interview prep",
                       "Likely questions with sourced answers, gaps, and questions to ask, "
                       "for one application",
                       "/interview-prep", "application"),
    "setup": ("Set up", "The first-time interview, or one left unfinished", "/setup", None),
}


# ---------------------------------------------------------------- the binary

def _version_key(path: str) -> tuple:
    m = re.search(r"/claude-code/(\d+)\.(\d+)\.(\d+)/", path)
    return tuple(int(x) for x in m.groups()) if m else (0,)


def find_claude(env: dict | None = None, which=shutil.which,
                exists=os.path.isfile) -> tuple[str | None, str]:
    """(path, where it came from). The user's own install first, the SDK's
    bundled copy last: the page is a front end to the Claude Code they already
    use, with their own login."""
    env = os.environ if env is None else env
    chosen = env.get("BS_CLAUDE_BIN")
    if chosen:
        if exists(chosen):
            return chosen, "BS_CLAUDE_BIN"
        return None, f"BS_CLAUDE_BIN is set to {chosen}, which is not a file"
    shim = None      # npm's claude.cmd on Windows, which the SDK refuses to run
    for name in ("claude", "claude.exe"):
        found = which(name)
        if found and not found.lower().endswith((".cmd", ".bat")):
            return found, "on PATH"
        shim = shim or found
    for p in USUAL_PATHS:
        p = os.path.expanduser(p)
        if exists(p):
            return p, "a usual install location"
    hits = sorted(glob.glob(os.path.expanduser(DESKTOP_GLOB)), key=_version_key)
    if hits:
        return hits[-1], "the Claude desktop app"
    try:
        import claude_agent_sdk
        for name in ("claude", "claude.exe"):
            bundled = os.path.join(os.path.dirname(claude_agent_sdk.__file__), "_bundled", name)
            if exists(bundled):
                return bundled, BUNDLED
    except ImportError:
        pass
    if shim:
        return None, (f"the page cannot run {shim}, which npm installed: install Claude Code "
                      f"with {INSTALL['Windows']}")
    return None, ("no Claude Code binary found: install Claude Code, or set BS_CLAUDE_BIN "
                  "to the binary")


def install_command(system: str | None = None) -> str:
    return INSTALL.get(system or platform.system(), INSTALL_UNIX)


def command_place() -> str:
    return WHERE.get(platform.system(), "a terminal")


def claude_status() -> dict:
    """What the page shows beside the skill buttons and on its Setup tab. When
    Claude Code is not ready, `install` or `login` holds the one command to run,
    and `where` says where.
    Only the SDK's own copy, not logged in, asks for an install rather than a
    login: the page is a front end to the user's own Claude Code."""
    try:
        import claude_agent_sdk  # noqa: F401
    except ImportError:
        return {"available": False, "cli": None, "version": None,
                "reason": SDK_MISSING}
    cli, how = find_claude()
    if not cli:
        return {"available": False, "cli": None, "version": None, "reason": how,
                "install": install_command(), "where": command_place()}
    import subprocess
    version, logged_in, plan = "", None, None
    try:
        out = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=5)
        version = (out.stdout or out.stderr).strip().split("\n")[0]
        out = subprocess.run([cli, "auth", "status", "--json"], capture_output=True,
                             text=True, timeout=5)
        logged_in, plan = auth_state(json.loads(out.stdout))
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        pass
    out = {"available": logged_in is not False, "cli": cli, "how": how,
           "version": version, "logged_in": logged_in, "plan": plan, "reason": "",
           "where": command_place()}
    if logged_in is False and how == BUNDLED:
        out["install"] = install_command()
        out["reason"] = (f"Claude Code is not installed. Install it in {out['where']} with "
                         f"{out['install']}  then log in with: claude auth login")
    elif logged_in is False:
        out["login"] = login_command(cli)
        out["reason"] = _explain("Not logged in", cli)
    elif plan == "free":
        # Signed in, to a plan that cannot run Claude Code: say so before a run fails.
        out.update(available=False, login=login_command(cli), reason=FREE_PLAN)
    if out.get("login"):
        out["login_console"] = out["login"] + " --console"
    return out


def child_env(env: dict | None = None) -> dict:
    """What a run's environment sets. The SDK lays it over the page's own, so the
    rest of that reaches the run too (see PARENT_SESSION). Python runs with UTF-8
    I/O (as the page's own scripts do, ui/core.py), so a script the session runs
    from a skill prints in UTF-8 whatever the platform's default is; a value
    already set in the environment stays."""
    env = os.environ if env is None else env
    return {"CLAUDE_CODE_ENABLE_ASK_USER_QUESTION_TOOL": "true",
            "PYTHONUTF8": env.get("PYTHONUTF8", "1"),
            "PYTHONIOENCODING": env.get("PYTHONIOENCODING", "utf-8")}


# ------------------------------------------------------------------ prompts

def skills(limits: dict | None = None) -> list[dict]:
    """The skill buttons, each with the route a run started now would get, at
    `limits` (the latest plan usage when not given)."""
    limits = usage.windows() if limits is None else limits
    return [{"name": k, "label": v[0], "about": v[1], "needs": v[3],
             "route": router.route(k, {}, limits)} for k, v in SKILLS.items()]


def build_prompt(name: str, params: dict | None = None) -> str:
    """The prompt a person would type for this skill, from the page's parameters."""
    if name not in SKILLS:
        raise ValueError(f"no skill named {name!r}")
    params = params or {}
    _, _, command, needs = SKILLS[name]
    text = str(params.get("text") or "").strip()
    if needs == "text":
        if not text:
            raise ValueError("this skill needs a posting: a URL, or the posting's text")
        return f"{command} {text}"
    if needs == "date" and params.get("date"):
        core.digest_path(str(params["date"]))   # raises on a bad date
        return f"{command} for digests/{params['date']}.md"
    if needs == "application":
        company = str(params.get("company") or "").strip()
        title = str(params.get("title") or "").strip()
        core.posting_path(company, title)   # raises unless that posting is filed
        return f"{command} for Applications/{company}/{title} - posting.txt"
    return command


# ------------------------------------------------------------------- events

def _excerpt(content, limit: int = 600) -> str:
    if content is None:
        return ""
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                if c.get("type") == "text":
                    parts.append(str(c.get("text", "")))
                elif c.get("type") == "image":
                    parts.append("[image]")
            else:
                parts.append(str(c))
        content = "\n".join(parts)
    content = str(content)
    return content if len(content) <= limit else content[:limit] + " …"


def rel_to_root(path, resolve: bool = False) -> str:
    """A file's path from the project root, always with "/" so it reads the same
    on every OS and matches the page. A path on another drive (Windows), or an
    empty one, has no relative form; it comes back as it was given."""
    path = str(path or "")
    root = ROOT
    if resolve:
        path, root = os.path.realpath(path), os.path.realpath(ROOT)
    try:
        path = os.path.relpath(path, root)
    except ValueError:
        pass
    return path.replace(os.sep, "/")


def tool_summary(name: str, input_data: dict) -> str:
    """One line that says what a tool call is, for the collapsed row."""
    if name in ("Bash", "PowerShell", "Monitor"):
        return str(input_data.get("command", ""))[:200]
    if name in EDIT_TOOLS + ("Read",):
        return rel_to_root(input_data.get("file_path") or input_data.get("notebook_path"))
    if name == "Skill":
        return str(input_data.get("skill", ""))
    if name in ("Glob", "Grep"):
        return str(input_data.get("pattern", ""))
    if name == "AskUserQuestion":
        return "a question for you"
    return json.dumps(input_data)[:200]


def _said(errors) -> tuple[str, str]:
    """(the reason a turn failed, what was only logged) from the errors of a
    result. A line of Claude Code's own diagnostics is never shown, and what
    follows one is errors it had logged by itself: not the reason."""
    said, logged = [], []
    into = said
    for e in map(str, errors or []):
        if e.lstrip().startswith(DIAGNOSTIC):
            into = logged
        else:
            into.append(e)
    return "; ".join(said), "; ".join(logged)


def _why(said: str, logged: str, cli: str | None = None) -> str:
    """The message for a failed turn: only the reason itself decides on a hint."""
    return _explain(said, cli) + (f" (Claude Code logged: {logged})" if logged else "")


def events_from(msg) -> list[dict]:
    """The page's events for one SDK message. Matches on the type's name and
    attributes, so the tests feed plain stand-ins."""
    kind = type(msg).__name__
    out: list[dict] = []
    if kind == "SystemMessage":
        if getattr(msg, "subtype", "") == "init":
            data = getattr(msg, "data", {}) or {}
            out.append({"kind": "init", "session_id": data.get("session_id"),
                        "model": data.get("model")})
    elif kind == "AssistantMessage":
        for block in getattr(msg, "content", []) or []:
            b = type(block).__name__
            if b == "TextBlock" and block.text.strip():
                out.append({"kind": "text", "text": block.text})
            elif b == "ToolUseBlock":
                out.append({"kind": "tool_use", "id": block.id, "name": block.name,
                            "summary": tool_summary(block.name, block.input or {})})
    elif kind == "UserMessage":
        content = getattr(msg, "content", None)
        if isinstance(content, list):
            for block in content:
                if type(block).__name__ == "ToolResultBlock":
                    out.append({"kind": "tool_result", "id": block.tool_use_id,
                                "ok": not bool(block.is_error),
                                "excerpt": _excerpt(block.content)})
    elif kind == "ResultMessage":
        # usage is this turn's; total_cost_usd is the session's so far. An error of
        # Claude Code's own has its text in errors, with no result.
        u = getattr(msg, "usage", None) or {}
        said = logged = ""
        if getattr(msg, "is_error", False):
            result = getattr(msg, "result", "")
            said, logged = _said([result] if result else getattr(msg, "errors", None))
        out.append({"kind": "turn_end", "subtype": getattr(msg, "subtype", ""),
                    "is_error": bool(getattr(msg, "is_error", False)),
                    "num_turns": getattr(msg, "num_turns", None),
                    "cost": getattr(msg, "total_cost_usd", None),
                    "tokens": sum(int(u.get(k) or 0) for k in (
                        "input_tokens", "output_tokens", "cache_read_input_tokens",
                        "cache_creation_input_tokens")),
                    "result": said, **({"logged": logged} if logged else {})})
    elif kind == "RateLimitEvent":
        info = getattr(msg, "rate_limit_info", None)
        if info is not None:
            out.append({"kind": "limits", "windows": usage.from_event(info)})
    return out


# -------------------------------------------------------------------- cards

def _edited(tool_name: str, input_data: dict) -> str:
    """The file an edit would change, from the project root, links resolved; ""
    for any other tool."""
    if tool_name not in EDIT_TOOLS:
        return ""
    path = str(input_data.get("file_path") or input_data.get("notebook_path") or "")
    return rel_to_root(path, resolve=True) if path else ""


def is_ground_truth(tool_name: str, input_data: dict) -> bool:
    """True for an edit to one of the GROUND_TRUTH files, or a command that names
    one, in any case, as _guarded() reads them. Their folder alone counts where a
    command goes there or writes there (MOVERS): after `cd content` it can write
    the file by its bare name."""
    if tool_name not in SHELL_TOOLS:
        return _edited(tool_name, input_data).lower() in GROUND_TRUTH
    command = str(input_data.get("command") or "")
    return (any(_names_facts(p.lower()) for p in _named(command))
            or any(p.lower() in FACT_FOLDERS for part in re.split(r"[;&|\n]+", command)
                   if MOVERS.search(part) for p in _named(part)))


def _names_facts(rel: str) -> bool:
    """True if `rel`, a lowercase path from the project root, is a GROUND_TRUTH
    file or a pattern in its folder that covers it (content/*.md)."""
    return rel.split("/")[0] in FACT_FOLDERS and any(
        fnmatch.fnmatchcase(p, rel) for p in GROUND_TRUTH)


def _guarded(rel: str, folder_alone: bool = False) -> bool:
    """True if `rel`, a path from the project root, is in CODE_FOLDERS or
    CODE_FILES, or is such a folder itself when `folder_alone`. A bare file name
    there counts at any depth, as its ask rule does. Case is ignored, since a
    Mac's and a Windows disk ignore it too."""
    rel = rel.lower()
    top = rel.split("/")[0]
    return (top in CODE_FOLDERS and (folder_alone or "/" in rel)
            or rel in {f.lower() for f in CODE_FILES}
            or rel.rsplit("/", 1)[-1] in {f.lower() for f in CODE_FILES if "/" not in f})


def _named(command: str):
    """Each word of `command` as a path from the project root, with quotes and
    backslashes taken out, and backslashes read as Windows reads them too. It
    does not follow what a command does, only what it says."""
    plain = command.replace('"', "").replace("'", "")
    root = ROOT.replace(os.sep, "/").lower() + "/"
    for text in (plain.replace("\\", ""), plain.replace("\\", "/")):
        for word in re.split(r"[\s;&|<>`$(){}=,:]+", text):
            if word.startswith("-") and not word.startswith("--"):
                word = word[2:]                      # an option's value, as in -tscripts
            if not word:
                continue
            word = posixpath.normpath(os.path.expanduser(word).replace(os.sep, "/"))
            if word.startswith("../"):
                word = posixpath.normpath(root + word)
            if word.lower().startswith(root):
                word = word[len(root):]
            yield word


def names_code(command: str) -> bool:
    """True if a word of `command` names a guarded file or folder."""
    return any(_guarded(word, folder_alone=True) for word in _named(command))


def is_code(tool_name: str, input_data: dict) -> bool:
    """True for an edit to one of the files guard_settings() asks about, or a
    command that names one. Running an existing script does not count; the
    rest of the line does."""
    if tool_name not in SHELL_TOOLS:
        return _guarded(_edited(tool_name, input_data))
    command = str(input_data.get("command") or "").strip()
    run = RUNS_SCRIPT.match(command)
    if run and os.path.isfile(os.path.join(ROOT, run.group(1))):
        command = command[run.end():]
    return names_code(command)


def make_card(tool_name: str, input_data: dict, suggestions: list | None = None) -> dict:
    """What the page needs to draw one prompt and answer it."""
    card = {"card_id": uuid.uuid4().hex[:10], "tool": tool_name}
    if tool_name == "AskUserQuestion":
        card["card_kind"] = "question"
        card["questions"] = input_data.get("questions") or []
        return card
    card["card_kind"] = "permission"
    card["input"] = input_data
    card["summary"] = tool_summary(tool_name, input_data)
    card["code"] = is_code(tool_name, input_data)
    card["guard"] = card["code"] or is_ground_truth(tool_name, input_data)
    if tool_name in EDIT_TOOLS:
        card["file"] = card["summary"]
    # Only a rule the page may write back (to .claude/settings.local.json)
    # is offered as "always". A guarded file never is, and neither is a command:
    # even the exact same one can do something else later, once a file it runs or
    # reads has changed. The skills' own commands are in .claude/settings.json.
    card["can_always"] = not card["guard"] and tool_name not in SHELL_TOOLS and any(
        getattr(s, "destination", None) == "localSettings" for s in (suggestions or []))
    return card


def permission_result(card: dict, decision: str, message: str = "",
                      answers: dict | None = None, suggestions: list | None = None) -> dict:
    """The answer to hand the SDK, as a plain dict: {"behavior": "allow",
    "updated_input": ..., "updated_permissions": [...]} or {"behavior": "deny",
    "message": ...}. _can_use_tool wraps it in the SDK's types."""
    if card["card_kind"] == "question":
        if decision == "deny":
            return {"behavior": "deny", "message": message or "The user dismissed the question."}
        return {"behavior": "allow",
                "updated_input": {"questions": card["questions"], "answers": answers or {}}}
    if decision == "deny":
        return {"behavior": "deny",
                "message": message or "The user declined this. Do not retry it the same way."}
    if decision not in ("allow", "always"):
        raise ValueError(f"decision must be allow, always or deny, not {decision!r}")
    result = {"behavior": "allow", "updated_input": card["input"]}
    if decision == "always" and card.get("can_always"):
        result["updated_permissions"] = [s for s in (suggestions or [])
                                         if getattr(s, "destination", None) == "localSettings"]
    return result


# -------------------------------------------------------------- the index

_index_lock = threading.RLock()     # the server's threads and the run's own use it


def load_index() -> list[dict]:
    try:
        with _index_lock, open(INDEX, encoding="utf-8") as fh:
            return list(json.load(fh))
    except (OSError, ValueError):
        return []


def save_index(entries: list[dict]) -> None:
    """Keep the last 50 runs, and every run of the last seven days, which
    usage.totals() adds up."""
    os.makedirs(os.path.dirname(INDEX), exist_ok=True)
    week = time.time() - 7 * 86400
    kept = [e for e in entries[:-50] if (e.get("started") or 0) >= week] + entries[-50:]
    with _index_lock:
        with open(INDEX + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(kept, fh, indent=1)
        os.replace(INDEX + ".tmp", INDEX)


def index_upsert(entry: dict) -> None:
    with _index_lock:
        entries = [e for e in load_index() if e.get("id") != entry["id"]]
        entries.append(entry)
        save_index(entries)


# ---------------------------------------------------------------- the run

ACTIVE = ("starting", "running", "waiting", "idle")

# How long a stopped turn gets to end on its own before the session is closed
# under it. The first live stop, on 2026-11-03, interrupted a turn that never
# ended, and its Claude Code process outlived the run.
STOP_GRACE = 5.0


class ClaudeRun:
    """One conversation with Claude Code: a skill from its first prompt to the
    end. Shaped like core.Run (id, name, status, follow, summary) so the registry
    and the stream route treat both alike, but it keeps events, not lines.

    Runs on a daemon thread with its own asyncio loop. The server thread talks to
    it through answer(), say() and stop(), each of which hands work to that loop.
    """

    def __init__(self, skill: str, prompt: str, cli_path: str, resume: str | None = None,
                 route: dict | None = None):
        self.id = uuid.uuid4().hex[:12]
        self.name = skill
        self.prompt = prompt
        self.cli_path = cli_path
        self.resume = resume
        self.route = route or {}
        self.tokens = 0          # this run's, summed over its turns
        self.cost = 0.0          # at API prices: the session's figure, as of its last turn
        self.events: list[dict] = []
        self.status = "starting"
        self.pending: dict | None = None
        self.session_id: str | None = resume
        self.started = time.time()
        self.updated = self.started   # its last change of status
        self.changed = threading.Condition()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._inbox: asyncio.Queue | None = None
        self._client = None
        self._task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None
        self._answers: dict[str, list] = {}
        self._one_card = asyncio.Lock()

    # -- what the server thread sees

    def start(self) -> ClaudeRun:
        self._thread = threading.Thread(target=lambda: asyncio.run(self._main()),
                                        name=f"claude-{self.id}", daemon=True)
        self._thread.start()
        return self

    def summary(self) -> dict:
        return {"id": self.id, "name": self.name, "kind": "claude", "status": self.status,
                "started": self.started, "updated": self.updated, "session_id": self.session_id,
                "pending": self.pending, "lines": len(self.events), "route": self.route,
                "tokens": self.tokens, "cost": self.cost}

    def follow(self, start: int = 0, beat: float = 0):
        """Yield (index, event) from `start`, then None once the run has ended.
        With `beat`, core.BEAT too, after each `beat` seconds with nothing new:
        a run that waits for a reply is active, and may wait for good."""
        return core.follow(self.changed, self.events, lambda: self.status in ACTIVE, start, beat)

    def answer(self, card_id: str, decision: str, message: str = "",
               answers: dict | None = None) -> None:
        slot = self._answers.get(card_id)
        if slot is None:
            raise ValueError("that card is not waiting for an answer")
        if decision not in ("allow", "always", "deny"):
            raise ValueError(f"decision must be allow, always or deny, not {decision!r}")
        slot[1] = (decision, message, answers)
        self._call_soon(slot[0].set)

    def say(self, text: str) -> None:
        if self.status != "idle":
            raise ValueError("the run is not waiting for a reply")
        if not text.strip():
            raise ValueError("nothing to say")
        self._set_status("running")
        self._call_soon(self._inbox.put_nowait, text.strip())

    def stop(self) -> None:
        """End the run: deny an open card, interrupt a turn, and close the
        session. A turn still going STOP_GRACE seconds later is cut off, so a
        stopped run never leaves its Claude Code process behind."""
        if self.status not in ACTIVE:
            return
        was_idle = self.status == "idle"
        with self.changed:     # so a card is either denied here or never shown
            self._stopping = True
            card = self.pending
        if card:
            with contextlib.suppress(ValueError):
                self.answer(card["card_id"], "deny", "The user stopped the run.")
        self._set_status("done" if was_idle else "stopped")
        if self._loop is None or self._inbox is None:
            return   # not started yet: _main sees _stopping and never opens a session
        try:
            self._call_soon(self._inbox.put_nowait, None)
            if not was_idle and self._client is not None:
                asyncio.run_coroutine_threadsafe(self._interrupt(), self._loop)
            self._call_soon(self._loop.call_later, STOP_GRACE, self._cut_off)
        except (ValueError, RuntimeError):
            pass     # the loop has closed: the run already ended

    # -- internals

    _stopping = False

    def _call_soon(self, fn, *args) -> None:
        if self._loop is None:
            raise ValueError("the run has not started")
        try:
            self._loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:   # the loop has closed
            raise ValueError("the run has ended")

    def _cut_off(self) -> None:
        """Close the session under a turn that did not end when interrupted.
        Through the SDK's disconnect(), on a task of its own, rather than by
        cancelling the run's task: the SDK's close() escalates to terminating
        and killing its process only when it is not itself being cancelled."""
        if self._task is not None and not self._task.done() and self._client is not None:
            asyncio.ensure_future(self._close_session(self._client))

    async def _close_session(self, client) -> None:
        with contextlib.suppress(Exception):
            await client.disconnect()   # ends the process and the stream the run waits on
        await asyncio.sleep(1)
        if self._task is not None and not self._task.done():
            self._task.cancel()         # last resort; the process is already gone

    def _emit(self, kind: str, **data) -> None:
        with self.changed:
            self.events.append({"i": len(self.events), "kind": kind, "t": time.time(), **data})
            self.changed.notify_all()

    def _set_status(self, status: str) -> None:
        with self.changed:
            self.status = status
            self.updated = time.time()
        self._emit("status", status=status)
        self._save()

    def _save(self) -> None:
        with _index_lock:     # the status as it is now: another thread may have changed it
            index_upsert({"id": self.id, "skill": self.name, "session_id": self.session_id,
                          "started": self.started, "status": self.status,
                          "prompt": self.prompt[:200], "route": self.route.get("label", ""),
                          "tokens": self.tokens, "cost": self.cost})

    async def _interrupt(self) -> None:
        with contextlib.suppress(Exception):   # the turn may already be over
            await self._client.interrupt()

    async def _main(self) -> None:
        try:
            from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
        except ImportError:
            self._emit("error", message=SDK_MISSING)
            self._set_status("failed")
            return
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        self._inbox = asyncio.Queue()
        if self._stopping:   # stopped before it started
            return
        model = self.route.get("model")
        options = ClaudeAgentOptions(cwd=ROOT, cli_path=self.cli_path, permission_mode="default",
                                     can_use_tool=self._can_use_tool, env=child_env(),
                                     settings=guard_settings(),
                                     resume=self.resume, model=model,
                                     effort=self.route.get("effort"),
                                     # Overload only: rate limits never switch models.
                                     fallback_model="sonnet" if model == "opus" else None)
        try:
            async with ClaudeSDKClient(options=options) as client:
                self._client = client
                if self._stopping:
                    return
                self._set_status("running")
                if self.route:
                    self._emit("route", **self.route)
                self._emit("user", text=self.prompt)
                await client.query(self.prompt)
                if not await self._drain(client):
                    return
                while not self._stopping:
                    text = await self._inbox.get()
                    if text is None:
                        break
                    self._emit("user", text=text)
                    await client.query(text)
                    if not await self._drain(client):
                        return
        except asyncio.CancelledError:   # _close_session's last resort
            pass
        except Exception as exc:   # the CLI died, or the SDK refused something
            if not self._stopping:   # closing a stopped session under a turn may raise
                self._emit("error", message=f"{type(exc).__name__}: {exc}")
                self._set_status("failed")
        finally:
            self._client = None
            if self.status in ACTIVE:
                self._set_status("done")

    async def _drain(self, client) -> bool:
        """Read one turn. Returns False when the run is over."""
        ended = False
        async for msg in client.receive_response():
            for ev in events_from(msg):
                if ev["kind"] == "init" and ev.get("session_id") not in (None, "", self.session_id):
                    self.session_id = ev["session_id"]
                    self._save()     # now: a page that ends in this turn can pick it up again
                if ev["kind"] == "limits":
                    usage.record(ev["windows"], "run")
                if ev["kind"] == "turn_end":
                    self.tokens += ev.get("tokens") or 0
                    if isinstance(ev.get("cost"), (int, float)):
                        self.cost = float(ev["cost"])
                    if ev["is_error"]:
                        # A stopped turn ends in an error result: that is the
                        # stop working, not the run failing.
                        if not self._stopping:
                            self._emit("error", message=_why(
                                ev["result"], ev.get("logged", ""), self.cli_path))
                        self._emit(**ev)
                        if not self._stopping:
                            self._set_status("failed")
                        return False
                    self._emit(**ev)
                    if not self._stopping:
                        self._set_status("idle")
                    ended = True
                    continue
                self._emit(**ev)
        if not ended and not self._stopping:   # Claude Code quit, with no error of its own
            self._emit("error", message="Claude Code ended in the middle of the turn. Pick this "
                                        "run up again from Past runs in the Runs tab.")
            self._set_status("failed")
            return False
        return not self._stopping

    async def _can_use_tool(self, tool_name: str, input_data: dict, context):
        suggestions = list(getattr(context, "suggestions", None) or [])
        card = make_card(tool_name, input_data, suggestions)
        event = asyncio.Event()
        slot = [event, ("deny", "The user stopped the run.", None)]
        async with self._one_card:     # Claude Code may ask for several at once
            with self.changed:
                if self._stopping:
                    return self._to_sdk(permission_result(card, *slot[1]))
                self._answers[card["card_id"]] = slot
                self.pending = card
                self._emit("card", **card)
                self._set_status("waiting")
            try:
                await event.wait()
            finally:     # cancelled too, when Claude Code takes its request back
                decision, message, answers = slot[1]
                with self.changed:
                    del self._answers[card["card_id"]]
                    self.pending = None
                    self._emit("card_answered", card_id=card["card_id"], decision=decision)
                    if self.status == "waiting":
                        self._set_status("running")
        return self._to_sdk(permission_result(card, decision, message, answers, suggestions))

    @staticmethod
    def _to_sdk(spec: dict):
        from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny
        if spec["behavior"] == "deny":
            return PermissionResultDeny(message=spec["message"])
        return PermissionResultAllow(updated_input=spec["updated_input"],
                                     updated_permissions=spec.get("updated_permissions"))


def login_command(cli: str | None) -> str:
    """The command that logs this binary in, as the user would type it. A copy
    inside the Claude desktop app is not on PATH, so `claude` alone would fail.
    PowerShell runs a quoted path only after an `&`."""
    on_path = shutil.which("claude")
    if not cli or (on_path and os.path.realpath(on_path) == os.path.realpath(cli)):
        return "claude auth login"
    return ("& " if platform.system() == "Windows" else "") + f'"{cli}" auth login'


# The plan's usage windows, as a failed turn names the one that is used up.
LIMIT_NAMES = {"five_hour": "5-hour session", "seven_day": "weekly",
               "seven_day_opus": "weekly Opus", "seven_day_sonnet": "weekly Sonnet"}


def _when(ts: float, now: float | None = None) -> str:
    """A reset time as a person reads it: at 3:40 PM, or on Nov 7 at 10:59 PM."""
    at = time.localtime(ts)
    clock = time.strftime("%I:%M %p", at).lstrip("0")
    if time.strftime("%Y-%m-%d", at) == time.strftime("%Y-%m-%d", time.localtime(now)):
        return f"at {clock}"
    return f"on {time.strftime('%b', at)} {at.tm_mday} at {clock}"


def limit_reached(windows: dict | None = None, now: float | None = None) -> str:
    """Which of the plan's windows is used up and when it resets, from the
    rate-limit events Claude Code reports, or "" when none is."""
    windows = usage.windows(now) if windows is None else windows
    for name, w in windows.items():
        if not isinstance(w, dict) or w.get("reset"):
            continue
        if w.get("status") == "rejected" or (w.get("used") or 0) >= 1:
            what = LIMIT_NAMES.get(name, name.replace("_", " "))
            resets = w.get("resets_at")
            return (f"Your Claude plan's {what} limit is used up"
                    + (f"; it resets {_when(resets, now)}." if isinstance(resets, (int, float))
                       else "."))
    return ""


# A claude.ai account on the Free plan signs in, but cannot run Claude Code.
FREE_PLAN = ("This Claude account is on the Free plan, which does not include Claude Code. "
             "Upgrade at claude.com/pricing (any paid plan works, including one from your "
             "employer), or sign in with an Anthropic Console account instead; then press "
             "Check again.")


def auth_state(info: dict) -> tuple[bool, str | None]:
    """(signed in, plan) from `claude auth status --json`. The plan is named only
    for a claude.ai account, and only when Claude Code reports it: a Console
    account, or an older Claude Code, gives None, which blocks nothing."""
    plan = info.get("subscriptionType") if info.get("authMethod") == "claude.ai" else None
    return bool(info.get("loggedIn")), (str(plan).lower() if plan else None)


def _explain(result_text: str, cli: str | None = None) -> str:
    text = result_text or ""
    low = text.lower()
    said = f" (Claude Code said: {text.strip()})" if text.strip() else ""
    if "not logged in" in low or "please run /login" in low:
        return ("Claude Code is not logged in, or its login has expired. Run this once in "
                f"{command_place()}; it opens your browser to sign in: {login_command(cli)}  "
                f"(with an Anthropic Console account: {login_command(cli)} --console). "
                "The Claude desktop app's own login does not carry over to it." + said)
    # A window can be full while a run on another model fails for a reason of its
    # own, so only an error that speaks of the plan's limit is put down to one: not
    # a cap on spending, fast mode's own limit, or an account out of usage credits.
    worded = ("limit" in low and any(w in low for w in ("usage", "reached", "rate", "hit your"))
              and not any(k in low for k in ("not your usage limit", "context limit",
                                             "spend limit", "fast limit")))
    out = "out of extra usage" in low or ("out of usage" in low and "out of usage credits" not in low)
    limit = limit_reached() if worded or out else ""
    if limit or worded:
        return ((limit or "Your Claude plan's usage limit is reached.")
                + " Once it resets, pick this run up again from Past runs in the Runs tab; "
                "the header shows how much of the plan is used." + said)
    # After the usage limit, whose messages can also say to upgrade.
    if any(k in low for k in ("does not have access to claude code", "not included in your plan",
                              "upgrade your plan", "free plan", "subscription required",
                              "requires a subscription", "requires a paid")):
        return FREE_PLAN + said
    if "credit balance" in low:
        return ("This Anthropic Console account has run out of credit. Add some at "
                "console.anthropic.com, then pick this run up again from Past runs." + said)
    return text or "the turn ended with an error"


def start_skill(name: str, params: dict | None = None, resume: str | None = None,
                prompt: str | None = None) -> ClaudeRun:
    """A run for one skill, or a resumed session with the user's next message,
    on the model and effort the router picks: params may carry the Runs tab's
    pick as `model` and `effort`."""
    cli, how = find_claude()
    if not cli:
        raise FileNotFoundError(how)
    params = params or {}
    chosen = router.route(name, params, usage.windows(),
                          {"model": params.get("model"), "effort": params.get("effort")})
    if prompt is None:
        prompt = build_prompt(name, params)
    return ClaudeRun(name, prompt, cli, resume=resume, route=chosen).start()


def check_usage() -> dict:
    """Ask Claude Code's /usage for the plan's windows, and keep them. It
    answers without calling a model, so this uses none of the plan, and it runs
    with no settings, hooks or saved session."""
    cli, how = find_claude()
    if not cli:
        raise FileNotFoundError(how)
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKError, query
    options = ClaudeAgentOptions(cwd=ROOT, cli_path=cli, env=child_env(), setting_sources=[],
                                 allowed_tools=[], max_turns=1,
                                 extra_args={"no-session-persistence": None})

    async def ask() -> str:
        text = ""
        async for msg in query(prompt="/usage", options=options):
            if type(msg).__name__ == "ResultMessage":
                text = getattr(msg, "result", "") or ""
        return text

    try:
        text = asyncio.run(ask())
    except ClaudeSDKError as exc:     # as when it is not logged in
        raise ValueError(_why(*_said(getattr(exc, "errors", None) or [exc]), cli)) from exc
    found = usage.from_usage_text(text)
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if not found:
        signed_out = re.search("not logged in|please run /login", text, re.I)
        raise ValueError(_explain(text, cli) if signed_out else
                         f"/usage gave no usage windows: {first or 'no answer'}")
    return usage.record(found, "check", note=first)
