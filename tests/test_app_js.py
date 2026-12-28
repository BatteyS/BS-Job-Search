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


def test_the_stylesheet_leaves_light_and_dark_to_the_tokens():
    with open(os.path.join(UI, "style.css"), encoding="utf-8") as fh:
        assert " color-scheme:" not in fh.read()
