"""The page's code (ui/app.js) and the phone's copy (ui/sw.js), run in Node
against stand-ins: tests/app_harness.js and tests/sw_harness.js."""

import json
import os
import shutil
import subprocess

import pytest

from helpers import ROOT

UI = os.path.join(ROOT, "ui")
needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs Node to run the page's code")


def node(harness, target):
    r = subprocess.run(["node", os.path.join(ROOT, "tests", harness), target],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.fixture(scope="module")
def seen():
    return node("app_harness.js", UI)


@needs_node
def test_a_skill_started_from_another_tab_fills_the_runs_list(seen):
    # A past run that never got a session cannot be resumed, so it is not listed.
    assert seen["runsList"] == seen["scriptList"] == ["Set up", "Fetch", "scan1 · failed"]
    # A script already running is followed, not read once.
    assert "/api/runs/s1/stream?start=0" in seen["streams"]


@needs_node
def test_lists_redrawn_twice_at_once_stay_single_and_marked(seen):
    assert seen["digests"] == [["2026-02-02", True], ["2026-01-01", False]]
    assert seen["files"] == [["a.md", False], ["b.md", True]]
    assert seen["runsTwice"] == seen["runsList"]


@needs_node
def test_a_late_answer_does_not_replace_what_was_opened_since(seen):
    assert "digest 2026-02-02" in seen["shown"] and "file b" in seen["file"]
    assert seen["stillShown"]                     # nor does a late failure


@needs_node
def test_a_card_follows_its_marks(seen):
    assert seen["reasonSent"] == 2
    both = ["apply and skip both ticked"]
    assert seen["chips"] == [both, [], both]


@needs_node
def test_a_link_is_never_matched_again_inside_its_own_tag(seen):
    a = '<a href="%s" target="_blank" rel="noopener">%s</a>'
    assert seen["link"] == ("<p>" + a % ("https://a/(https://b/onclick=alert", "t")
                            + " and (" + a % ("https://c", "https://c") + ")</p>")


@needs_node
def test_a_phones_card_and_copy_follow_the_mac(seen):
    assert seen["refused"] == [True, True] and seen["kept"] == [False, False]
    # Two ticks ask once for a fresh copy, which holds them without a redraw.
    assert seen["posted"] == [{"type": "refresh", "quiet": True}]
    # What waited on the phone and was sent asks too, once macBack's request is past.
    assert seen["sent"] == [True, {"type": "refresh", "quiet": True}]
    sw = node("sw_harness.js", os.path.join(UI, "sw.js"))
    assert sw["afterWrite"] == {"digests": [1], "told": []}


@needs_node
def test_a_reason_typed_before_the_click_on_skip_keeps_the_skip(seen):
    # Ticked with one save; a second click still unticks, and so does the keyboard.
    assert seen["skipClicks"] == [[True, 1], [False, 2], [False, 4]]


@needs_node
def test_a_slow_update_is_not_cut_off_on_a_phone(seen):
    assert seen["slow"][:2] == ["done", "done"]
    assert "cannot be saved" in seen["slow"][2]      # a tick still gives up on a Mac asleep


@needs_node
def test_a_slow_update_gives_up_once_the_mac_is_seen_to_be_away(seen):
    assert "cannot be saved" in seen["asleep"]


@needs_node
def test_a_command_naming_a_ground_truth_file_says_why_it_is_marked(seen):
    marked, plain = seen["commandCards"]
    assert "names your profile, resume facts or stories, and could change them" in marked
    assert plain.startswith("Allow Bash?") and "could change them" not in plain
    assert "null" not in plain                                 # it has no description


@needs_node
def test_the_sb_mark_never_carries_the_pages_address(seen):
    assert seen["mark"] == "https://seanbattey.com"


@needs_node
def test_a_run_that_ends_leaves_what_is_being_typed(seen):
    # The field stays while it is typed in, and is redrawn once it is left.
    assert seen["typedNote"] == [True, False]
    assert seen["typedReason"] == [True, False]


@needs_node
def test_the_document_opened_last_stays_open(seen):
    assert seen["document"] == ["FAST", "FAST"]       # after a late answer, and a redraw


@needs_node
def test_two_tabs_keep_each_others_waiting_changes(seen):
    # Both ticks are stored and shown; one sent by a tab does not come back.
    assert seen["twoTabs"] == [["1", "2"], 2, ["2", "3"]]


@needs_node
def test_a_tick_added_in_another_tab_during_the_send_is_sent_next(seen):
    bodies, left = seen["addedMeanwhile"]
    boxes = {"apply": False, "skip": False, "letter": False, "skip_reason": ""}
    # The second is checked against what the first one left on the Mac.
    assert bodies == [{"apply": True, "expect": boxes},
                      {"apply": True, "letter": True, "expect": {**boxes, "apply": True}}]
    assert left == []


@needs_node
def test_a_list_keeps_its_numbers_and_its_levels(seen):
    assert seen["lists"] == [
        "<p>Pick one:</p>\n<ol><li>Keep it</li><li>Drop it</li></ol>",
        '<ol start="3"><li>c</li><li>d</li></ol>',
        "<ul><li>a<ul><li>b more<ol><li>c</li></ol></li></ul></li><li>\u2611 d</li></ul>",
        "<ol><li>a</li></ol><ul><li>b</li></ul>",
    ]


@needs_node
def test_a_link_leaves_out_what_ends_the_sentence(seen):
    assert seen["hrefs"] == [
        ["https://a.com/job"], ["https://a.com/c", "https://a.com/d"], ["https://a.com/?x=1&amp;y=2"],
        ["https://a.com/?x&amp;"], ["https://a.com/foo_(bar)"], ["https://a.com/foo_(bar)"], ["https://a.com/v1.2/x"],
    ]


@needs_node
def test_a_table_row_ending_in_a_space_has_no_extra_column(seen):
    assert seen["table"] == "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table>"


@needs_node
def test_the_copy_answers_when_only_the_proxy_does():
    sw = node("sw_harness.js", os.path.join(UI, "sw.js"))
    assert [(r["status"], r["text"]) for r in sw["proxy"]] == [(200, "[1]")] * 4
    assert sw["proxyNoCopy"]["status"] == 504 and "no copy" in sw["proxyNoCopy"]["text"]
    # What the page itself refuses is passed on as it came.
    assert sw["ownError"]["status"] == 503 and "not set up" in sw["ownError"]["text"]


def test_numbered_lists_are_indented_like_the_others():
    with open(os.path.join(UI, "style.css"), encoding="utf-8") as fh:
        assert ".md ul, .md ol { padding-left: 22px; }" in fh.read()


def test_the_stylesheet_leaves_light_and_dark_to_the_tokens():
    with open(os.path.join(UI, "style.css"), encoding="utf-8") as fh:
        assert " color-scheme:" not in fh.read()
