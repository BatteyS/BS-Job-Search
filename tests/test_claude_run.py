"""Running a skill from the page, through ui/claude_run.py, without the Agent
SDK: finding the binary, building the prompt, turning SDK messages into the
page's events, and the card round trip that every approval and question goes
through."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import types
from dataclasses import dataclass, field

import pytest

from helpers import ROOT

sys.path.insert(0, os.path.join(ROOT, "ui"))
import claude_run  # noqa: E402
import core  # noqa: E402
import router  # noqa: E402
import usage  # noqa: E402


# --------------------------------------------------------------- the binary

def test_find_claude_prefers_the_users_own_install(monkeypatch):
    monkeypatch.setattr(claude_run.glob, "glob", lambda p: [])
    exists = lambda p: p in {"/x/claude", os.path.expanduser("~/.local/bin/claude")}  # noqa: E731

    assert claude_run.find_claude({"BS_CLAUDE_BIN": "/x/claude"}, which=lambda n: None,
                                  exists=exists) == ("/x/claude", "BS_CLAUDE_BIN")
    path, why = claude_run.find_claude({"BS_CLAUDE_BIN": "/nope"}, which=lambda n: None,
                                       exists=exists)
    assert path is None and "BS_CLAUDE_BIN" in why
    assert claude_run.find_claude({}, which=lambda n: "/opt/bin/claude", exists=exists)[1] == "on PATH"
    assert claude_run.find_claude({}, which=lambda n: None, exists=exists) == (
        os.path.expanduser("~/.local/bin/claude"), "a usual install location")


def test_find_claude_takes_the_newest_desktop_copy_then_gives_up(monkeypatch):
    hits = ["/A/claude-code/2.1.9/a/claude.app/Contents/MacOS/claude",
            "/A/claude-code/2.1.300/b/claude.app/Contents/MacOS/claude"]
    monkeypatch.setattr(claude_run.glob, "glob", lambda p: list(reversed(hits)))
    path, how = claude_run.find_claude({}, which=lambda n: None, exists=lambda p: False)
    assert path == hits[1] and how == "the Claude desktop app"

    monkeypatch.setattr(claude_run.glob, "glob", lambda p: [])
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)   # import fails
    path, how = claude_run.find_claude({}, which=lambda n: None, exists=lambda p: False)
    assert path is None and "install Claude Code" in how


def test_an_npm_shim_is_passed_over_and_the_sdks_exe_is_found(monkeypatch, tmp_path):
    """Windows: the SDK refuses to run npm's claude.cmd, and its own copy is claude.exe."""
    monkeypatch.setattr(claude_run.glob, "glob", lambda p: [])
    monkeypatch.setitem(sys.modules, "claude_agent_sdk",
                        types.SimpleNamespace(__file__=str(tmp_path / "__init__.py")))
    shim, exe = "C:\\npm\\claude.CMD", "C:\\bin\\claude.exe"
    only = {"claude": shim}.get
    path, why = claude_run.find_claude({}, which=only, exists=lambda p: False)
    assert path is None and shim in why and claude_run.INSTALL["Windows"] in why
    assert claude_run.find_claude({}, which={"claude": shim, "claude.exe": exe}.get,
                                  exists=lambda p: False) == (exe, "on PATH")
    bundled = str(tmp_path / "_bundled" / "claude.exe")
    assert claude_run.find_claude({}, which=only, exists=lambda p: p == bundled) == (
        bundled, claude_run.BUNDLED)


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
def test_a_run_gets_none_of_the_parent_session_but_keeps_the_sign_in(monkeypatch, tmp_path):
    """Through the real SDK, which adds the page's own environment to child_env()."""
    sdk = pytest.importorskip("claude_agent_sdk")
    pytest.importorskip("fastapi")
    import server
    parent = ["CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
              "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_BRIDGE_SESSION_ID"]
    for name in parent + ["CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK"]:
        monkeypatch.setenv(name, "made-up")
    monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")
    monkeypatch.setattr(sys, "argv", ["server.py", "--no-open"])
    monkeypatch.setattr(core, "probe_port", lambda port: ("this", ROOT))
    server.main()

    cli, out = tmp_path / "claude", tmp_path / "env"
    cli.write_text(f"#!/bin/sh\nenv > '{out}.part' && mv '{out}.part' '{out}'\n")
    cli.chmod(0o755)

    async def ask():
        client = sdk.ClaudeSDKClient(sdk.ClaudeAgentOptions(cli_path=str(cli),
                                                            env=claude_run.child_env()))
        opening = asyncio.ensure_future(client.connect())     # it never answers
        for _ in range(500):
            if out.exists():
                break
            await asyncio.sleep(0.02)
        opening.cancel()
        await asyncio.wait([opening], timeout=5)
    asyncio.run(ask())
    got = {line.split("=")[0] for line in out.read_text().splitlines()}
    assert not got & set(parent)
    assert {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK"} <= got


def test_child_env_runs_python_in_utf8_unless_the_user_chose_otherwise():
    assert claude_run.child_env({})["PYTHONUTF8"] == "1"
    env = claude_run.child_env({"PYTHONUTF8": "0", "PYTHONIOENCODING": "latin-1"})
    assert env["PYTHONUTF8"] == "0" and env["PYTHONIOENCODING"] == "latin-1"


# ------------------------------------------------------------------ prompts

def test_prompts_are_what_a_person_would_type(monkeypatch):
    assert claude_run.build_prompt("job-scan") == "/job-scan"
    assert claude_run.build_prompt("setup", {"text": "ignored"}) == "/setup"
    assert claude_run.build_prompt("tailor-resume", {"text": " https://x/y "}) == \
        "/tailor-resume https://x/y"
    with pytest.raises(ValueError, match="needs a posting"):
        claude_run.build_prompt("cover-letter", {})
    with pytest.raises(ValueError, match="no skill"):
        claude_run.build_prompt("rm")

    monkeypatch.setattr(core, "digest_path", lambda d: d)
    assert claude_run.build_prompt("tailor-digest", {"date": "2026-11-02"}) == \
        "/tailor-digest for digests/2026-11-02.md"
    assert claude_run.build_prompt("tailor-digest") == "/tailor-digest"

    filed = {("Acme Energy", "Project Engineer")}

    def posting_path(company, title):
        if (company, title) not in filed:
            raise FileNotFoundError("not filed")
        return "found"
    monkeypatch.setattr(core, "posting_path", posting_path)
    assert claude_run.build_prompt("interview-prep", {"company": " Acme Energy ",
                                                      "title": "Project Engineer"}) == \
        "/interview-prep for Applications/Acme Energy/Project Engineer - posting.txt"
    with pytest.raises(FileNotFoundError):
        claude_run.build_prompt("interview-prep", {"company": "Acme Energy", "title": "Analyst"})
    with pytest.raises(FileNotFoundError):
        claude_run.build_prompt("interview-prep", {"text": "Acme Energy"})

    assert [s["name"] for s in claude_run.skills()] == [
        "job-scan", "tailor-digest", "tailor-resume", "cover-letter", "interview-prep", "setup"]


# ------------------------------------------------------------------- events
# Stand-ins named like the SDK's types: events_from() matches on the name.

@dataclass
class TextBlock:
    text: str


@dataclass
class ToolUseBlock:
    id: str
    name: str
    input: dict


@dataclass
class ToolResultBlock:
    tool_use_id: str
    content: object = None
    is_error: bool | None = None


@dataclass
class SystemMessage:
    subtype: str
    data: dict = field(default_factory=dict)


@dataclass
class AssistantMessage:
    content: list


@dataclass
class UserMessage:
    content: object


@dataclass
class ResultMessage:
    subtype: str = "success"
    is_error: bool = False
    result: str | None = ""
    num_turns: int = 1
    errors: list | None = None
    total_cost_usd: float | None = None
    usage: dict | None = None


@dataclass
class RateLimitEvent:
    rate_limit_info: object


def test_sdk_messages_become_page_events():
    init = claude_run.events_from(SystemMessage("init", {"session_id": "s1", "model": "m"}))
    assert init == [{"kind": "init", "session_id": "s1", "model": "m"}]
    assert claude_run.events_from(SystemMessage("status", {})) == []

    assistant = AssistantMessage([
        TextBlock("Reading the posting."), TextBlock("  "),
        ToolUseBlock("t1", "Bash", {"command": "python scripts/doctor.py"}),
        ToolUseBlock("t2", "Edit", {"file_path": os.path.join(ROOT, "content/master.md")}),
    ])
    assert claude_run.events_from(assistant) == [
        {"kind": "text", "text": "Reading the posting."},
        {"kind": "tool_use", "id": "t1", "name": "Bash", "summary": "python scripts/doctor.py"},
        {"kind": "tool_use", "id": "t2", "name": "Edit", "summary": "content/master.md"},
    ]
    result = claude_run.events_from(UserMessage([ToolResultBlock(
        "t1", [{"type": "text", "text": "ok " * 400}, {"type": "image"}], False)]))
    assert result[0]["id"] == "t1" and result[0]["ok"] and result[0]["excerpt"].endswith(" …")
    assert claude_run.events_from(UserMessage("plain text")) == []

    done = claude_run.events_from(ResultMessage(num_turns=3, total_cost_usd=0.5))[0]
    assert done == {"kind": "turn_end", "subtype": "success", "is_error": False,
                    "num_turns": 3, "cost": 0.5, "tokens": 0, "result": ""}
    err = claude_run.events_from(ResultMessage(is_error=True, result="Not logged in"))[0]
    assert err["is_error"] and err["result"] == "Not logged in"
    assert "auth login" in claude_run._explain(err["result"], "/x/claude")
    own = ResultMessage("error_during_execution", True, None, errors=["No conversation found", "x"])
    assert claude_run.events_from(own)[0]["result"] == "No conversation found; x"


@pytest.mark.parametrize("mark", ["[ede_diagnostic] result_type=user stop_reason=null", "[session_crash] x"])
def test_claude_codes_own_diagnostics_are_not_the_reason_a_run_failed(mark, monkeypatch):
    monkeypatch.setattr(claude_run, "limit_reached", lambda: "")

    def shown(*errors):
        ev = claude_run.events_from(ResultMessage("error_during_execution", True, None, errors=list(errors)))[0]
        return claude_run._why(ev["result"], ev.get("logged", ""), "/x/claude")
    assert shown(mark) == "the turn ended with an error"
    for logged in ("rate limit reached for telemetry", "Not logged in", "upgrade your plan", "credit balance"):
        assert shown(mark, logged) == f"the turn ended with an error (Claude Code logged: {logged})"
    # The reason itself comes before it, and still gets its hint.
    assert "auth login" in shown("Not logged in", mark) and mark not in shown("Not logged in", mark)


def test_plan_usage_and_tokens_become_events():
    info = types.SimpleNamespace(status="allowed", rate_limit_type="five_hour", utilization=None,
                                 resets_at=100, raw={"unifiedWindows": {
                                     "five_hour": {"utilization": 0.4, "resetsAt": 100},
                                     "seven_day": {"utilization": 0.1, "resetsAt": 900}}})
    [ev] = claude_run.events_from(RateLimitEvent(info))
    assert ev["kind"] == "limits"
    assert ev["windows"]["five_hour"]["used"] == 0.4 and ev["windows"]["seven_day"]["used"] == 0.1

    turn = ResultMessage(total_cost_usd=0.2, usage={
        "input_tokens": 2, "output_tokens": 30, "cache_read_input_tokens": 900,
        "cache_creation_input_tokens": 100, "output_tokens_details": {"thinking_tokens": 5}})
    assert claude_run.events_from(turn)[0]["tokens"] == 1032


def test_the_login_hint_names_the_binary_the_page_found(monkeypatch):
    monkeypatch.setattr(claude_run.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(claude_run.shutil, "which", lambda n: None)
    assert claude_run.login_command("/A B/claude") == '"/A B/claude" auth login'
    for said in ("Not logged in", "Login expired · Please run /login",
                 "OAuth token revoked · Please run /login"):
        text = claude_run._explain(said, "/A B/claude")
        assert 'Terminal on the Mac' in text and ': "/A B/claude" auth login' in text and said in text
    monkeypatch.setattr(claude_run.platform, "system", lambda: "Windows")
    assert claude_run.login_command("C:/A B/claude.exe") == '& "C:/A B/claude.exe" auth login'
    assert "once in PowerShell" in claude_run._explain("Not logged in", "C:/A B/claude.exe")
    monkeypatch.setattr(claude_run.shutil, "which", lambda n: "/A B/claude")
    assert claude_run.login_command("/A B/claude") == "claude auth login"
    assert claude_run._explain("boom", "/A B/claude") == "boom"


def test_the_setup_tab_gets_the_one_command_to_run(monkeypatch):
    pytest.importorskip("claude_agent_sdk")

    def fake_run(argv, **kw):
        out = '{"loggedIn": %s}' % ("true" if logged_in else "false")
        return subprocess.CompletedProcess(argv, 0, out if "auth" in argv else "2.1.317", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(claude_run.shutil, "which", lambda n: "/u/bin/claude")
    monkeypatch.setattr(claude_run.platform, "system", lambda: "Windows")

    monkeypatch.setattr(claude_run, "find_claude", lambda: (None, "no Claude Code binary found"))
    s = claude_run.claude_status()
    assert s["where"].startswith("PowerShell")
    assert not s["available"] and s["install"] == claude_run.install_command() and "login" not in s

    logged_in = False
    monkeypatch.setattr(claude_run, "find_claude", lambda: ("/u/bin/claude", "on PATH"))
    s = claude_run.claude_status()
    assert not s["available"] and s["login"] == "claude auth login" and "install" not in s
    assert s["where"].startswith("PowerShell")

    # Only the SDK's own copy: the page asks for Claude Code itself, not a login to that copy.
    monkeypatch.setattr(claude_run, "find_claude", lambda: ("/sdk/_bundled/claude", claude_run.BUNDLED))
    s = claude_run.claude_status()
    assert not s["available"] and "install" in s and "login" not in s

    logged_in = True
    s = claude_run.claude_status()
    assert s["available"] and s["logged_in"] and "install" not in s and "login" not in s


def test_the_install_command_fits_the_system():
    assert claude_run.install_command("Windows").startswith("irm https://claude.ai/install.ps1")
    assert claude_run.install_command("Darwin") == claude_run.install_command("Linux")
    assert "https://claude.ai/install.sh" in claude_run.install_command("Darwin")


# -------------------------------------------------------------------- cards

@dataclass
class Suggestion:
    destination: str


def test_a_ground_truth_edit_is_a_guarded_card_with_no_always():
    master = os.path.join(ROOT, "content", "master.md")
    card = claude_run.make_card("Edit", {"file_path": master, "old_string": "a", "new_string": "b"},
                                [Suggestion("localSettings")])
    assert card["card_kind"] == "permission" and card["guard"] is True
    assert card["file"] == "content/master.md" and card["can_always"] is False

    digest = os.path.join(ROOT, "digests", "2026-11-02.md")
    card = claude_run.make_card("Write", {"file_path": digest, "content": "x"},
                                [Suggestion("session"), Suggestion("localSettings")])
    assert card["guard"] is False and card["can_always"] is True
    assert claude_run.make_card("Bash", {"command": "ls"}, [])["can_always"] is False

    # A Mac's disk takes this for the same file.
    shouted = os.path.join(ROOT, "Content", "Master.md")
    card = claude_run.make_card("Edit", {"file_path": shouted, "old_string": "a", "new_string": "b"},
                                [Suggestion("localSettings")])
    assert card["guard"] is True and card["can_always"] is False


def test_permission_results():
    card = claude_run.make_card("WebFetch", {"url": "https://example.com"},
                                [Suggestion("session"), Suggestion("localSettings")])
    assert claude_run.permission_result(card, "allow") == {
        "behavior": "allow", "updated_input": {"url": "https://example.com"}}
    always = claude_run.permission_result(card, "always", suggestions=[
        Suggestion("session"), Suggestion("localSettings")])
    assert [s.destination for s in always["updated_permissions"]] == ["localSettings"]
    deny = claude_run.permission_result(card, "deny", "use a different folder")
    assert deny == {"behavior": "deny", "message": "use a different folder"}
    with pytest.raises(ValueError):
        claude_run.permission_result(card, "maybe")

    guarded = claude_run.make_card("Edit", {"file_path": os.path.join(ROOT, "content/story.md")},
                                   [Suggestion("localSettings")])
    assert "updated_permissions" not in claude_run.permission_result(
        guarded, "always", suggestions=[Suggestion("localSettings")])

    questions = [{"question": "Which clusters?", "header": "Clusters",
                  "options": [{"label": "a", "description": ""}], "multiSelect": True}]
    q = claude_run.make_card("AskUserQuestion", {"questions": questions})
    assert q["card_kind"] == "question" and q["questions"] == questions
    assert claude_run.permission_result(q, "allow", answers={"Which clusters?": ["a"]}) == {
        "behavior": "allow",
        "updated_input": {"questions": questions, "answers": {"Which clusters?": ["a"]}}}
    assert claude_run.permission_result(q, "deny")["behavior"] == "deny"


def test_a_card_blocks_the_run_until_the_page_answers(monkeypatch, tmp_path):
    """The callback runs on the run's own loop and waits; answer() from another
    thread releases it with the page's decision."""
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    run = claude_run.ClaudeRun("job-scan", "/job-scan", "/bin/true")
    monkeypatch.setattr(run, "_to_sdk", lambda spec: spec)
    got = {}

    async def drive():
        run._loop = asyncio.get_running_loop()
        run._set_status("running")
        got["spec"] = await run._can_use_tool(
            "AskUserQuestion", {"questions": [{"question": "Colour?", "options": []}]}, None)

    t = threading.Thread(target=lambda: asyncio.run(drive()))
    t.start()
    for _ in range(200):
        if run.pending:
            break
        threading.Event().wait(0.01)
    assert run.status == "waiting" and run.pending["card_kind"] == "question"
    with pytest.raises(ValueError):
        run.answer("wrong-id", "allow")
    run.answer(run.pending["card_id"], "allow", answers={"Colour?": "red"})
    t.join(timeout=5)
    assert got["spec"]["updated_input"]["answers"] == {"Colour?": "red"}
    assert run.pending is None and run.status == "running"
    assert [e["kind"] for e in run.events if e["kind"] != "status"] == ["card", "card_answered"]
    assert [e["status"] for e in run.events if e["kind"] == "status"] == ["running", "waiting", "running"]

    entries = claude_run.load_index()
    assert entries[-1]["id"] == run.id and entries[-1]["status"] == "running"


async def _card(run):
    for _ in range(200):
        if run.pending:
            return run.pending
        await asyncio.sleep(0.005)
    pytest.fail("no card")


@pytest.mark.parametrize("end", ["answer", "stop", "cancel"])
def test_two_cards_at_once_are_shown_one_after_the_other(monkeypatch, tmp_path, end):
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    run = claude_run.ClaudeRun("job-scan", "/job-scan", "/bin/true")
    monkeypatch.setattr(run, "_to_sdk", lambda spec: spec)

    async def drive():
        run._loop, run._inbox = asyncio.get_running_loop(), asyncio.Queue()
        run._set_status("running")
        asked = [asyncio.ensure_future(run._can_use_tool(*call, None)) for call in (
            ("Read", {"file_path": "/a"}), ("AskUserQuestion", {"questions": []}))]
        first = await _card(run)
        await asyncio.sleep(0.02)
        assert run.pending is first and first["tool"] == "Read"
        if end == "stop":
            run.stop()
        elif end == "cancel":
            asked[0].cancel()
        else:
            run.answer(first["card_id"], "deny")
        await asyncio.wait(asked[:1], timeout=2)
        if end != "stop":
            second = await _card(run)
            assert second["tool"] == "AskUserQuestion" and run.status == "waiting"
            run.answer(second["card_id"], "allow")
        return await asyncio.wait_for(asyncio.gather(*asked, return_exceptions=True), 2)

    got = asyncio.run(drive())
    assert run.pending is None and not run._answers
    assert run.status == ("stopped" if end == "stop" else "running")
    assert got[1]["behavior"] == ("deny" if end == "stop" else "allow")
    kinds = [e["kind"] for e in run.events if e["kind"] != "status"]
    assert kinds == ["card", "card_answered"] * (1 if end == "stop" else 2)


def test_a_card_asked_for_after_stop_is_denied_unseen(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    run = claude_run.ClaudeRun("job-scan", "/job-scan", "/bin/true")
    monkeypatch.setattr(run, "_to_sdk", lambda spec: spec)
    run._set_status("running")
    run.stop()
    got = asyncio.run(asyncio.wait_for(run._can_use_tool("WebFetch", {"url": "x"}, None), 2))
    assert got["behavior"] == "deny" and run.status == "stopped" and run.pending is None


def test_two_threads_writing_the_index_lose_no_run(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    claude_run.save_index([{"id": str(i)} for i in range(30)])
    threads = [threading.Thread(target=lambda n=n: [
        claude_run.index_upsert({"id": n}) for _ in range(100)]) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(claude_run.load_index()) == 32


def test_the_index_keeps_every_run_of_the_week_and_the_last_50(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    now = time.time()
    claude_run.save_index([{"id": f"new{i}", "started": now - 86400} for i in range(60)])
    assert usage.totals(claude_run.load_index())["week"]["runs"] == 60
    old = [{"id": f"old{i}", "started": now - 30 * 86400} for i in range(60)]
    claude_run.save_index(old)
    assert claude_run.load_index() == old[-50:]


def test_the_index_keeps_the_status_a_run_ended_on(monkeypatch, tmp_path):
    """Stopped just as its own thread was about to list it as running."""
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    run = claude_run.ClaudeRun("job-scan", "/job-scan", "/bin/true")
    emit = run._emit

    def late(kind, **data):
        emit(kind, **data)
        if data["status"] == "running":
            run._set_status("stopped")
    monkeypatch.setattr(run, "_emit", late)
    run._set_status("running")
    assert claude_run.load_index()[-1]["status"] == "stopped"


def test_say_and_stop_follow_the_status(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    run = claude_run.ClaudeRun("setup", "/setup", "/bin/true")
    with pytest.raises(ValueError, match="not waiting"):
        run.say("hello")
    run.stop()                      # never started: nothing to interrupt
    assert run.status == "stopped"

    loop = asyncio.new_event_loop()
    run._loop, run._inbox = loop, asyncio.Queue()
    run._set_status("idle")
    run.say("my answer")
    loop.run_until_complete(asyncio.sleep(0))
    assert run.status == "running" and run._inbox.get_nowait() == "my answer"
    run._set_status("idle")
    run.stop()
    loop.run_until_complete(asyncio.sleep(0))
    assert run.status == "done" and run._inbox.get_nowait() is None
    assert list(run.follow(0))[-1] is None


def test_a_skill_starts_on_its_route_and_the_pick_is_checked(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_run, "find_claude", lambda: ("/bin/true", "test"))
    monkeypatch.setattr(claude_run.ClaudeRun, "start", lambda self: self)
    monkeypatch.setattr(usage, "USAGE", str(tmp_path / "ui-usage.json"))
    # No digests, so tailor-digest takes its own route rather than one sized to
    # whatever the newest digest in this copy has marked (router.digest_route).
    monkeypatch.setattr(core, "DIGESTS", str(tmp_path / "digests"))
    run = claude_run.start_skill("cover-letter", {"text": "https://example.com/job"})
    assert run.prompt == "/cover-letter https://example.com/job"
    assert (run.route["model"], run.route["effort"], run.route["auto"]) == ("opus", "high", True)

    run = claude_run.start_skill("cover-letter", {"text": "x", "model": "sonnet"})
    assert (run.route["model"], run.route["effort"]) == ("sonnet", "high")
    with pytest.raises(ValueError):
        claude_run.start_skill("setup", {"effort": "ultra"})

    usage.record({"five_hour": {"used": 0.9, "resets_at": 4_000_000_000}}, "run")
    assert claude_run.start_skill("tailor-resume", {"text": "x"}).route["model"] == "sonnet"
    assert [s["route"]["model"] for s in claude_run.skills(limits={})] == [
        router.ROUTES[name][0] for name in claude_run.SKILLS]


def test_one_skill_at_a_time(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    runs = core.Runs()
    started = []
    monkeypatch.setattr(claude_run, "start_skill",
                        lambda name, params=None, resume=None, prompt=None: started.append(
                            claude_run.ClaudeRun(name, prompt or "/" + name, "/bin/true")) or started[-1])
    first = runs.start_skill("job-scan")
    assert runs.active_claude() is first
    with pytest.raises(RuntimeError, match="still starting"):
        runs.start_skill("setup")
    first._set_status("done")
    assert runs.active_claude() is None
    runs.start_skill("setup")
    assert [r.summary()["kind"] for r in started] == ["claude", "claude"]


# ------------------------------------------------------------- stopping
# A stand-in for the SDK's client, so a whole run goes through _main().

def fake_sdk(opened: threading.Event, disconnected: threading.Event):
    class Client:
        def __init__(self, options):
            opened.set()
            self.closed = asyncio.Event()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            await self.disconnect()
            return False

        async def query(self, prompt):
            pass

        async def interrupt(self):
            pass                              # ends nothing, as on 2026-11-03

        async def disconnect(self):           # the real one ends the CLI process
            disconnected.set()
            self.closed.set()

        async def receive_response(self):
            await self.closed.wait()          # a turn that never ends on its own,
            raise RuntimeError("stream closed")   # and a stream that breaks when closed
            yield

    return types.SimpleNamespace(ClaudeAgentOptions=lambda **kw: kw, ClaudeSDKClient=Client)


def test_stop_closes_a_session_whose_turn_will_not_end(monkeypatch, tmp_path):
    """The first live stop interrupted a turn that never ended, and the run's
    Claude Code process outlived it. stop() now disconnects the session, which
    ends the process, and the run reads as stopped rather than failed."""
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    monkeypatch.setattr(claude_run, "STOP_GRACE", 0.1)
    opened, disconnected = threading.Event(), threading.Event()
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_sdk(opened, disconnected))

    run = claude_run.ClaudeRun("job-scan", "/job-scan", "/bin/true").start()
    for _ in range(300):
        if run.status == "running":
            break
        threading.Event().wait(0.01)
    assert run.status == "running"
    run.stop()
    run._thread.join(timeout=3)
    assert disconnected.is_set() and not run._thread.is_alive()
    assert run.status == "stopped"
    assert not [e for e in run.events if e["kind"] == "error"]


def test_a_stopped_turn_that_ends_in_an_error_reads_as_stopped(monkeypatch, tmp_path):
    """Interrupted, Claude Code ends the turn with an error result. That is the
    stop working: the run reads as stopped, with no error shown."""
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))

    class Client:
        def __init__(self, options):
            self.halt = asyncio.Event()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def query(self, prompt):
            pass

        async def interrupt(self):
            self.halt.set()

        async def disconnect(self):
            self.halt.set()

        async def receive_response(self):
            await self.halt.wait()
            yield ResultMessage(subtype="error_during_execution", is_error=True)

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", types.SimpleNamespace(
        ClaudeAgentOptions=lambda **kw: kw, ClaudeSDKClient=Client))
    run = claude_run.ClaudeRun("job-scan", "/job-scan", "/bin/true").start()
    for _ in range(300):
        if run.status == "running":
            break
        threading.Event().wait(0.01)
    run.stop()
    run._thread.join(timeout=3)
    assert run.status == "stopped" and not run._thread.is_alive()
    assert not [e for e in run.events if e["kind"] == "error"]


def test_a_run_that_fails_shows_no_diagnostics(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))

    class Client:
        def __init__(self, options):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def query(self, prompt):
            pass

        async def receive_response(self):
            yield ResultMessage("error_during_execution", True, None, errors=[
                "[ede_diagnostic] result_type=user", "rate limit reached for telemetry"])

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", types.SimpleNamespace(
        ClaudeAgentOptions=lambda **kw: kw, ClaudeSDKClient=Client))
    run = claude_run.ClaudeRun("job-scan", "/job-scan", "/bin/true").start()
    run._thread.join(timeout=3)
    assert run.status == "failed" and "ede_diagnostic" not in str(run.events)
    assert [e["message"] for e in run.events if e["kind"] == "error"] == [
        "the turn ended with an error (Claude Code logged: rate limit reached for telemetry)"]


def test_a_run_fails_when_claude_code_ends_in_the_middle_of_a_turn(monkeypatch, tmp_path):
    """Ending with code 0 it raises nothing: the stream just stops."""
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    seen = []

    class Client:
        def __init__(self, options):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def query(self, prompt):
            pass

        async def receive_response(self):
            yield SystemMessage("init", {"session_id": "s1"})
            seen.append(claude_run.load_index()[-1])      # as a page that ends here leaves it
            yield AssistantMessage([TextBlock("Looking")])

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", types.SimpleNamespace(
        ClaudeAgentOptions=lambda **kw: kw, ClaudeSDKClient=Client))
    run = claude_run.ClaudeRun("job-scan", "/job-scan", "/bin/true").start()
    run._thread.join(timeout=3)
    assert run.status == "failed" and not run._thread.is_alive()
    [error] = [e for e in run.events if e["kind"] == "error"]
    assert "middle of the turn" in error["message"]
    assert (seen[0]["session_id"], seen[0]["status"]) == ("s1", "running")


def test_a_run_goes_out_on_its_route_and_keeps_its_usage(monkeypatch, tmp_path):
    """The route reaches Claude Code as --model and --effort, Opus gets Sonnet
    as its overload fallback, the route is the run's first note, and each turn's
    tokens and the plan's windows are kept."""
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    monkeypatch.setattr(usage, "USAGE", str(tmp_path / "ui-usage.json"))
    seen = {}
    info = types.SimpleNamespace(status="allowed", rate_limit_type="five_hour", utilization=None,
                                 resets_at=None, raw={"unifiedWindows": {
                                     "five_hour": {"utilization": 0.33, "resetsAt": 4_000_000_000}}})

    class Client:
        def __init__(self, options):
            seen["options"] = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def query(self, prompt):
            seen["prompt"] = prompt

        async def interrupt(self):
            pass

        async def disconnect(self):
            pass

        async def receive_response(self):
            yield RateLimitEvent(info)
            yield ResultMessage(total_cost_usd=0.12, usage={"input_tokens": 10, "output_tokens": 90})

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", types.SimpleNamespace(
        ClaudeAgentOptions=lambda **kw: kw, ClaudeSDKClient=Client))
    run = claude_run.ClaudeRun("cover-letter", "/cover-letter x", "/bin/true",
                               route=router.route("cover-letter")).start()
    for _ in range(300):
        if run.status == "idle" and (claude_run.load_index() or [{}])[-1].get("status") == "idle":
            break  # the index is written just after the status is set
        threading.Event().wait(0.01)
    assert run.status == "idle"
    opts = seen["options"]
    assert (opts["model"], opts["effort"], opts["fallback_model"]) == ("opus", "high", "sonnet")
    kinds = [e["kind"] for e in run.events if e["kind"] != "status"]
    assert kinds[:2] == ["route", "user"] and "limits" in kinds
    assert (run.tokens, run.cost) == (100, 0.12)
    assert usage.windows()["five_hour"]["used"] == 0.33
    assert claude_run.load_index()[-1]["route"] == "Opus · high"
    run.stop()
    run._thread.join(timeout=3)
    assert run.status == "done"


def test_a_run_stopped_before_it_starts_never_opens_a_session(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    opened, disconnected = threading.Event(), threading.Event()
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_sdk(opened, disconnected))

    run = claude_run.ClaudeRun("job-scan", "/job-scan", "/bin/true")
    run.stop()
    run.start()
    run._thread.join(timeout=3)
    assert not opened.is_set() and run.status == "stopped"


def test_a_turn_that_hits_the_plans_limit_says_which_and_when_it_resets(monkeypatch):
    now = 1_800_000_000.0
    used_up = {"five_hour": {"used": 1.0, "resets_at": now + 3600, "status": "rejected"},
               "seven_day": {"used": 0.4, "resets_at": now + 86400 * 3, "status": "allowed"}}
    said = claude_run.limit_reached(used_up, now)
    assert said.startswith("Your Claude plan's 5-hour session limit is used up; it resets at ")
    assert claude_run.limit_reached({"five_hour": {"used": 0.5, "status": "allowed"}}, now) == ""
    # A window that has reset since is not the reason.
    assert claude_run.limit_reached({"five_hour": {"used": 0.0, "reset": True}}, now) == ""

    monkeypatch.setattr(claude_run, "limit_reached", lambda: "Your Claude plan's weekly limit is used up.")
    text = claude_run._explain("API Error: usage limit reached")
    assert text.startswith("Your Claude plan's weekly limit is used up.")
    assert "Past runs" in text and "usage limit reached" in text   # what Claude Code said stays

    monkeypatch.setattr(claude_run, "limit_reached", lambda: "")
    assert "out of credit" in claude_run._explain("Credit balance is too low")
    assert claude_run._explain("Something else broke") == "Something else broke"


def test_a_failure_of_another_kind_is_not_put_down_to_a_full_limit(monkeypatch):
    """The weekly Opus limit is full, so runs go to Sonnet, and one fails there."""
    full = "Your Claude plan's weekly Opus limit is used up."
    monkeypatch.setattr(claude_run, "limit_reached", lambda: full)
    network = "API Error: Unable to connect to API (ECONNREFUSED)"
    assert claude_run._explain(network) == network
    assert "out of credit" in claude_run._explain("Credit balance is too low")
    for other in ("API Error: Server is temporarily limiting requests (not your usage limit)",
                  "Context limit reached", "You've hit your monthly spend limit.",
                  "You've hit your fast limit",
                  "You're out of usage credits. /model to switch models.",
                  "Your organization is out of usage credits. Contact your admin to add more."):
        assert claude_run._explain(other) == other
    for limit in ("You've hit your limit", "Claude AI usage limit reached",
                  "You've hit your limit. /usage-credits to keep using Claude",
                  "You're out of extra usage", "API Error: 429 rate_limit_error"):
        assert claude_run._explain(limit).startswith(full), limit


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a script run by its first line")
def test_a_usage_check_when_signed_out_says_how_to_sign_in(monkeypatch, tmp_path):
    """Through the real SDK, which raises its own error once the program, having
    said so, exits with a failure."""
    pytest.importorskip("claude_agent_sdk")
    monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")
    cli = tmp_path / "claude"
    cli.write_text(f"#!{sys.executable}\n" + '''import json, sys
for line in sys.stdin:
    said = json.loads(line)
    if said["type"] == "control_request":
        out = {"type": "control_response", "response": {
            "subtype": "success", "request_id": said["request_id"], "response": {}}}
    else:
        out = {"type": "result", "subtype": "success", "is_error": True, "duration_ms": 1,
               "duration_api_ms": 0, "num_turns": 1, "session_id": "s",
               "result": "Not logged in"}
    print(json.dumps(out), flush=True)
    if said["type"] == "user":
        sys.exit(1)
''', encoding="utf-8")
    cli.chmod(0o755)
    monkeypatch.setattr(claude_run, "find_claude", lambda: (str(cli), "test"))
    with pytest.raises(ValueError, match="not logged in, or its login has expired. Run this once"):
        claude_run.check_usage()
    monkeypatch.setattr(claude_run.asyncio, "run",      # or it exits as if all were well
                        lambda job: job.close() or "Login expired · Please run /login")
    with pytest.raises(ValueError, match="its login has expired. Run this once"):
        claude_run.check_usage()


# ------------------------------------------------------------ the account

def test_the_plan_is_read_only_for_a_claude_account():
    """A claude.ai account names its plan; a Console account, or a Claude Code
    too old to say, names none, which blocks nothing."""
    pro = {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}
    assert claude_run.auth_state(pro) == (True, "pro")
    assert claude_run.auth_state({**pro, "subscriptionType": "Free"}) == (True, "free")
    assert claude_run.auth_state({**pro, "subscriptionType": None}) == (True, None)
    assert claude_run.auth_state({"loggedIn": True, "authMethod": "console",
                                  "subscriptionType": "free"}) == (True, None)
    assert claude_run.auth_state({"loggedIn": True}) == (True, None)
    assert claude_run.auth_state({"loggedIn": False}) == (False, None)


def test_a_free_plan_is_named_before_a_run_fails_on_it(monkeypatch):
    pytest.importorskip("claude_agent_sdk")
    said = {"auth": '{"loggedIn": true, "authMethod": "claude.ai", "subscriptionType": "free"}'}

    def fake_run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, said["auth"] if "auth" in argv else "2.1.317", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(claude_run.shutil, "which", lambda n: "/u/bin/claude")
    monkeypatch.setattr(claude_run, "find_claude", lambda: ("/u/bin/claude", "on PATH"))
    s = claude_run.claude_status()
    assert not s["available"] and s["plan"] == "free" and s["reason"] == claude_run.FREE_PLAN
    assert s["login"] == "claude auth login" and s["login_console"] == "claude auth login --console"

    said["auth"] = '{"loggedIn": true, "authMethod": "claude.ai", "subscriptionType": "max"}'
    s = claude_run.claude_status()
    assert s["available"] and s["plan"] == "max" and "login" not in s

    said["auth"] = '{"loggedIn": false}'
    s = claude_run.claude_status()   # signed out: both ways in, for the Setup tab
    assert s["login"] == "claude auth login" and s["login_console"] == "claude auth login --console"


def test_a_turn_refused_for_the_plan_says_what_to_do(monkeypatch):
    monkeypatch.setattr(claude_run, "limit_reached", lambda: "")
    text = claude_run._explain("Your account does not have access to Claude Code.")
    assert text.startswith(claude_run.FREE_PLAN) and "does not have access" in text
    # A usage limit that also says to upgrade is still the limit.
    assert "usage limit" in claude_run._explain("Usage limit reached. Upgrade your plan for more.")
    assert "--console" in claude_run._explain("Not logged in")


def test_a_path_with_no_relative_form_does_not_break_the_permission_card(monkeypatch):
    """On Windows a file on another drive makes os.path.relpath raise ValueError."""
    def other_drive(path, start=os.curdir):
        raise ValueError("path is on mount 'D:', start on mount 'C:'")
    monkeypatch.setattr(os.path, "relpath", other_drive)
    far = os.path.abspath(os.sep + os.path.join("elsewhere", "notes.md"))
    card = claude_run.make_card("Edit", {"file_path": far})
    assert card["file"] == far.replace(os.sep, "/") and card["guard"] is False
    assert claude_run.tool_summary("Read", {"file_path": far}) == far.replace(os.sep, "/")


def test_the_card_for_a_notebook_names_its_file():
    call = {"notebook_path": os.path.join(ROOT, "data", "pay.ipynb"), "new_source": "x"}
    card = claude_run.make_card("NotebookEdit", call)
    assert card["file"] == card["summary"] == "data/pay.ipynb"


# ------------------------------------------------- the guard on the project's own files

# What a session that read a posting must not change without asking: the code a
# pre-approved command runs, the instructions and rules Claude loads, the page,
# the installers, and what `uv run` installs from.
CODE_FILES = ["scripts/fetch_posting.py", "scripts/new_module.py", "ui/server.py",
              ".claude/skills/job-scan/SKILL.md", ".claude/settings.json",
              ".claude/settings.local.json", "CLAUDE.md", "CLAUDE.local.md", "install.sh",
              "install.ps1", "start.command", "start.cmd", "pyproject.toml", "uv.lock",
              "uv.toml", ".python-version", ".venv/lib/python3.12/site-packages/x.py",
              ".github/workflows/test.yml", ".git/hooks/post-merge", ".git/config", ".gitignore", ".mcp.json", ".vscode/tasks.json",
              "tests/test_ui.py", "conftest.py", "examples/conftest.py",
              "Resume/LaTeX/template.tex", "Resume/LaTeX/letter.tex",
              "data/ui-remote.json", "data/ui-runs.json", "data/ui-usage.json"]
WORK_FILES = ["digests/2026-08-12.md", "data/candidates.json", "Applications/Acme/Role.txt",
              "profile/feedback.md", "sources/companies.yaml"]


def options_for_a_run(monkeypatch, tmp_path) -> dict:
    monkeypatch.setattr(claude_run, "INDEX", str(tmp_path / "ui-runs.json"))
    seen: dict = {}

    class Client:
        def __init__(self, options):
            seen.update(options)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def query(self, prompt):
            pass

        async def receive_response(self):
            yield ResultMessage(subtype="success", is_error=False)

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", types.SimpleNamespace(
        ClaudeAgentOptions=lambda **kw: kw, ClaudeSDKClient=Client))
    run = claude_run.ClaudeRun("job-scan", "/job-scan", "/bin/true").start()
    for _ in range(300):
        if run.status == "idle":
            break
        threading.Event().wait(0.01)
    run.stop()
    run._thread.join(timeout=3)
    return seen


def test_a_run_from_the_page_asks_before_it_changes_the_projects_own_files(monkeypatch, tmp_path):
    options = options_for_a_run(monkeypatch, tmp_path)
    assert options["permission_mode"] == "default"
    permissions = json.loads(options["settings"])["permissions"]
    assert set(permissions) == {"ask"}       # an ask rule, so a card: never an allow
    rules = permissions["ask"]
    assert all(r.startswith("Edit(") and r.endswith(")") for r in rules)  # covers Write too
    for path in CODE_FILES:
        # An ask rule with a bare name matches it at any depth.
        assert any(fnmatch.fnmatch(path, r[5:-1].replace("**", "*"))
                   or "/" not in r[5:-1] and os.path.basename(path) == r[5:-1]
                   for r in rules), path
    for path in WORK_FILES:
        assert not any(fnmatch.fnmatch(path, r[5:-1].replace("**", "*")) for r in rules), path


@pytest.mark.parametrize("path", CODE_FILES)
def test_a_card_for_the_projects_own_file_shows_the_text_and_has_no_always(path):
    suggestion = types.SimpleNamespace(destination="localSettings")
    card = claude_run.make_card("Write", {"file_path": os.path.join(claude_run.ROOT, path),
                                          "content": "x"}, [suggestion])
    assert card["guard"] and card["code"] and not card["can_always"]


@pytest.mark.parametrize("path", WORK_FILES)
def test_a_card_for_a_work_file_is_an_ordinary_one(path):
    card = claude_run.make_card("Write", {"file_path": os.path.join(claude_run.ROOT, path),
                                          "content": "x"})
    assert not card["guard"] and not card["code"]


@pytest.mark.parametrize("script, out", [("extract_text", "data/resume.txt"),
                                         ("resolve_ats", "sources/companies.yaml")])
def test_a_preapproved_script_still_writes_its_own_files(tmp_path, script, out):
    project = tmp_path / "project"
    shutil.copytree(os.path.join(claude_run.ROOT, "scripts"), project / "scripts")
    (project / "data").mkdir()
    (project / "sources").mkdir()
    (project / "data" / "in.txt").write_text("# only comments\n" * 8, encoding="utf-8")
    r = subprocess.run([sys.executable, str(project / "scripts" / f"{script}.py"),
                        "data/in.txt", "--out", out], cwd=project, capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 0 and (project / out).is_file(), r.stdout + r.stderr


# ------------------------------------------------------------------- commands

def saved(command: str, tool: str = "Bash"):
    """A suggestion as the SDK gives it: what "Allow always" would save."""
    return types.SimpleNamespace(
        type="addRules", behavior="allow", destination="localSettings",
        rules=[types.SimpleNamespace(tool_name=tool, rule_content=command)])


def command_card(command: str, tool: str = "Bash", suggestions=None) -> dict:
    return claude_run.make_card(tool, {"command": command},
                                [saved(command, tool)] if suggestions is None else suggestions)


HERE = claude_run.ROOT.replace(os.sep, "/")


@pytest.mark.parametrize("command", [
    "python scripts/doctor.py > scripts/x.py", "cp data/a.py scripts/fetch_posting.py",
    "mv data/a ui/server.py", "sed -i s/a/b/ scripts/x.py", "tee .claude/settings.json",
    "cp data/a CLAUDE.md", "cp data/a ./scripts", "cp data/a data/../scripts/x.py",
    'cp data/a "scr"ipts/x.py', "cp data/a scr\\ipts/x.py", "copy data\\a scripts\\x.py",
    "cp --target-directory=scripts data/a.py", "cp -tscripts data/a.py",
    "cp data/a SCRIPTS/x.py", f"cp data/a {HERE}/scripts/x.py", "cd scripts && cp a b.py",
    "cp data/a .gitignore", "rm tests/test_ui.py", "cp data/a Resume/LaTeX/template.tex",
    ".venv/bin/python scripts/doctor.py; cp data/a ui/x.py", "cp data/a .venv/bin/python",
    "cp data/a ~/job-search/scripts/x.py", "cp data/a ../job-search/scripts/x.py",
    "cp data/a .git/hooks/post-merge", "python scripts/not_there.py", "python scripts/extract_text.py data/a --out scripts/x.py",
])
def test_a_command_that_names_the_projects_own_files_is_marked(monkeypatch, command):
    if "job-search" in command:
        monkeypatch.setattr(claude_run, "ROOT", os.path.expanduser(os.path.join("~", "job-search")))
    card = command_card(command)
    assert card["code"] and card["guard"] and not card["can_always"], command


@pytest.mark.parametrize("command", [
    "cp data/a content/master.md", "cp data/a Content/Story.md", "echo x >> 'profile/profile.md'",
    f"cp data/a {HERE}/content/master.md",
    "python scripts/extract_text.py data/a --out content/master.md",
    # By the folder, where the file goes by its bare name or a pattern.
    "cd content && echo x >> master.md", "cd ./Profile/; cp ../data/a profile.md",
    "cp data/master.md content", "sed -i s/a/b/ content/*.md", "tee content/{master,story}.md",
])
def test_a_command_that_names_a_ground_truth_file_is_marked(command):
    card = command_card(command)
    assert card["guard"] and not card["code"] and not card["can_always"], command


@pytest.mark.parametrize("command", [
    "git status --short", "git log -3", "cp data/a content/story.example.md",
    'git commit -m "Update content"', "grep -rn profile README.md", "ls content",
    "cat profile/filters.yaml", "ls data/content", "ls content/*.example.md",
    "python scripts/doctor.py", "uv run python scripts/doctor.py",
    "python3 scripts/tracker.py --help",
    ".venv/bin/python scripts/doctor.py", "py scripts/doctor.py",
    "uv run --extra scraped python scripts/doctor.py",
    "python3 scripts/fetch_posting.py --url 'https://jobs.example.com/a?b=1&c=2'",
    'python scripts/build_resume.py --company "A (B)" --title "Engineer (Remote)"',
    "python3 scripts/build_letter.py --letter data/l.json \\\n  --company Acme",
])
def test_only_running_a_script_is_not_marked(command):
    card = command_card(command)
    assert not card["code"] and not card["guard"], command


@pytest.mark.parametrize("tool", claude_run.SHELL_TOOLS)
@pytest.mark.parametrize("command", [
    "git status --short", "python data/x.py",
])
def test_a_command_is_never_saved(command, tool):
    # The exact command is not safe to save either: data/x.py can change later.
    suggestions = [saved(command, tool)]
    card = command_card(command, tool, suggestions)
    assert not card["can_always"]
    result = claude_run.permission_result(card, "always", suggestions=suggestions)
    assert "updated_permissions" not in result


def test_the_card_for_a_command_is_not_worded_as_a_file_edit():
    with open(os.path.join(ROOT, "ui/app.js"), encoding="utf-8") as fh:
        js = fh.read()
    body = js[js.index("function cardView"):js.index("// ------------------------------------------------------------ the route")]
    assert '["Bash", "PowerShell", "Monitor"].includes(card.tool)' in body
    assert "if (card.guard && !command)" in body and "else if (card.code)" in body
    assert "This command names files that are part of how the job search itself runs" in body
    assert 'card.guard && !command ? "Approve this text" : "Allow once"' in body
