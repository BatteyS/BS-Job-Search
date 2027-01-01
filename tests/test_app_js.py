"""The page's code (ui/app.js) and the phone's copy (ui/sw.js), run in Node
against stand-ins: tests/app_harness.js and tests/sw_harness.js."""

import json
import os
import shutil
import subprocess

import pytest

from helpers import ROOT

UI = os.path.join(ROOT, "ui")


def node(harness, target):
    if not shutil.which("node"):
        pytest.skip("needs Node to run the page's code")
    r = subprocess.run(["node", os.path.join(ROOT, "tests", harness), target],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.fixture(scope="module")
def seen():
    return node("app_harness.js", UI)


def test_a_skill_started_from_another_tab_fills_the_runs_list(seen):
    # A past run that never got a session cannot be resumed, so it is not listed.
    assert seen["runsList"] == seen["scriptList"] == ["Set up", "Fetch", "scan1 · failed"]
    # A script already running is followed, not read once.
    assert "/api/runs/s1/stream?start=0" in seen["streams"]


def test_lists_redrawn_twice_at_once_stay_single_and_marked(seen):
    assert seen["digests"] == [["2026-02-02", True], ["2026-01-01", False]]
    assert seen["files"] == [["a.md", False], ["b.md", True]]
    assert seen["runsTwice"] == seen["runsList"]


def test_a_late_answer_does_not_replace_what_was_opened_since(seen):
    assert "digest 2026-02-02" in seen["shown"] and "file b" in seen["file"]
    assert seen["stillShown"]                     # nor does a late failure


def test_a_card_follows_its_marks(seen):
    assert seen["reasonSent"] == 2
    both = ["apply and skip both ticked"]
    assert seen["chips"] == [both, [], both]


def test_a_link_is_never_matched_again_inside_its_own_tag(seen):
    a = '<a href="%s" target="_blank" rel="noopener">%s</a>'
    assert seen["link"] == ("<p>" + a % ("https://a/(https://b/onclick=alert", "t")
                            + " and (" + a % ("https://c", "https://c") + ")</p>")


def test_a_phones_card_and_copy_follow_the_mac(seen):
    assert seen["refused"] == [True, True] and seen["kept"] == [False, False]
    # Two ticks ask once for a fresh copy, which holds them without a redraw.
    assert seen["posted"] == [{"type": "refresh", "quiet": True}]
    # What waited on the phone and was sent asks too, once macBack's request is past.
    assert seen["sent"] == [True, {"type": "refresh", "quiet": True}]
    sw = node("sw_harness.js", os.path.join(UI, "sw.js"))
    assert sw["afterWrite"] == {"digests": [1], "told": []}


def test_a_reason_typed_before_the_click_on_skip_keeps_the_skip(seen):
    # Ticked with one save; a second click still unticks, and so does the keyboard.
    assert seen["skipClicks"] == [[True, 1], [False, 2], [False, 4]]


def test_a_slow_update_is_not_cut_off_on_a_phone(seen):
    assert seen["slow"][:2] == ["done", "done"]
    assert "cannot be saved" in seen["slow"][2]      # a tick still gives up on a Mac asleep


def test_a_slow_update_gives_up_once_the_mac_is_seen_to_be_away(seen):
    assert "cannot be saved" in seen["asleep"]


def test_a_command_naming_a_ground_truth_file_says_why_it_is_marked(seen):
    marked, plain = seen["commandCards"]
    assert "names your profile, resume facts or stories, and could change them" in marked
    assert plain.startswith("Allow Bash?") and "could change them" not in plain
    assert "null" not in plain                                 # it has no description


def test_the_sb_mark_never_carries_the_pages_address(seen):
    assert seen["mark"] == "https://seanbattey.com"


def test_a_run_that_ends_leaves_what_is_being_typed(seen):
    # The field stays while it is typed in, and is redrawn once it is left.
    assert seen["typedNote"] == [True, False]
    assert seen["typedReason"] == [True, False]


def test_the_document_opened_last_stays_open(seen):
    assert seen["document"] == ["FAST", "FAST"]       # after a late answer, and a redraw


def test_two_tabs_keep_each_others_waiting_changes(seen):
    # Both ticks are stored and shown; one sent by a tab does not come back.
    assert seen["twoTabs"] == [["1", "2"], 2, ["2", "3"]]


def test_a_tick_added_in_another_tab_during_the_send_is_sent_next(seen):
    bodies, left = seen["addedMeanwhile"]
    boxes = {"apply": False, "skip": False, "letter": False, "skip_reason": ""}
    # The second is checked against what the first one left on the Mac.
    assert bodies == [{"apply": True, "expect": boxes},
                      {"apply": True, "letter": True, "expect": {**boxes, "apply": True}}]
    assert left == []


def test_a_saved_page_older_than_the_script_still_fills(seen):
    assert seen["oldPage"] == [None, 2]


def test_a_list_keeps_its_numbers_and_its_levels(seen):
    assert seen["lists"] == [
        "<p>Pick one:</p>\n<ol><li>Keep it</li><li>Drop it</li></ol>",
        '<ol start="3"><li>c</li><li>d</li></ol>',
        "<ul><li>a<ul><li>b more<ol><li>c</li></ol></li></ul></li><li>\u2611 d</li></ul>",
        "<ol><li>a</li></ol><ul><li>b</li></ul>",
        "<ul><li>one</li></ul>\n<p>two</p>",
    ]


def test_a_link_leaves_out_what_ends_the_sentence(seen):
    assert seen["hrefs"] == [
        ["https://a.com/job"], ["https://a.com/c", "https://a.com/d"], ["https://a.com/?x=1&amp;y=2"],
        ["https://a.com/?x&amp;"], ["https://a.com/foo_(bar)"], ["https://a.com/foo_(bar)"], ["https://a.com/v1.2/x"],
    ]


def test_a_table_row_ending_in_a_space_has_no_extra_column(seen):
    assert seen["table"] == "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table>"


def test_stars_inside_code_stay_and_bold_goes_round_it(seen):
    assert seen["code"] == [
        "<p>Covers <code>profile/**</code> and <code>content/**</code>.</p>",
        "<p><b>Use <code>a</code> now</b>, not <code>*b*</code> &lt;0&gt;</p>",
    ]


def test_the_card_says_when_an_edit_changes_every_place(seen):
    assert seen["editCards"] == [["Replace everywhere it occurs", "With"], ["Replace", "With"]]


def test_the_profile_list_shows_what_set_up_wrote(seen):
    assert seen["written"] == [["a.mdnot written yet", True], ["a.mdfacts", False]]


def test_a_tick_only_the_proxy_answered_waits_on_the_phone(seen):
    ticks = [["/api/digests/2026-02-02/entries/1", False]]       # waiting, not to settle
    assert seen["proxied"] == [True, ticks, True, True, ticks]


def test_an_old_run_read_late_leaves_the_one_working(seen):
    assert seen["stillWorking"] == [["scan is running. One skill runs at a time.", True], [None, False]]


def test_a_list_that_failed_while_the_mac_was_away_is_redrawn(seen):
    assert seen["napped"][:3] == [True, False, True]
    assert seen["napped"][3:] == [False, "half a posting"]       # a form open in it stays


def test_a_note_that_could_not_be_saved_stays_when_the_page_answers_again(seen):
    assert seen["unsavedNote"] == [False, "call back Friday", 1, 2]     # redrawn once it is saved


def test_a_check_that_ends_leaves_the_copy_box_being_filled_in(seen):
    assert seen["copyBox"] == ["new stories", "", True]          # a button's answer is drawn


def test_setup_shows_one_gold_button_the_next_step(seen):
    assert [gold for gold, _ in seen["gold"]] == [["Restart now"], ["Set up"], ["Update"], ["Job scan"], ["Job scan"], []]
    assert min(count for _, count in seen["gold"]) > 2           # the others are there, plain


def test_what_the_page_refused_is_not_shown_as_saved(seen):
    assert seen["notSaved"] == [False, False, "too far"]         # a reason stays, to correct


def test_a_run_that_ends_redraws_the_open_digest(seen):
    assert seen["digestAgain"]


def test_a_value_on_the_way_to_the_one_typed_is_not_saved(seen):
    left = ["heard back"]
    assert seen["keyed"] == [[], left, True, "half typed", left + ["2026-01-15", "heard back"]]


def test_a_status_picked_by_pointer_does_not_hold_back_the_next_redraw(seen):
    assert seen["pointed"] == [1, 1]


def test_a_status_changed_by_key_is_saved_when_the_page_closes(seen):
    assert seen["closed"] == [[], ["heard back"]]


def test_a_change_by_key_is_saved_once_after_a_click_or_enter_in_its_field(seen):
    assert seen["clickedAgain"] == [["2026-01-08"], ["heard back"], ["2026-01-08"]]


def test_an_answer_leaves_the_date_being_typed(seen):
    # Nor is a date that was only passed through taken for a change.
    assert seen["typedOn"] == [True, "0002-02-01", ["2026-01-05 applied", "2026-02-01 heard back"], False,
                               "2026-02-02 heard back", "2026-02-02", "2026-01-08"]


def test_a_click_on_undo_after_a_status_by_key_removes_that_status(seen):
    # The button outlasts the answer; a quick undo is sent once the status is answered.
    left = ["2026-01-05 applied", "2026-01-10 heard back"]
    assert seen["undone"] == [[True, 2, left], [True, 1, left]]


def test_enter_held_on_undo_removes_one_line(seen):
    # Tab held to walk through the page goes on.
    assert seen["heldUndo"] == [3, False]


def test_a_date_typed_in_safari_is_saved_when_left_or_closed(seen):
    assert seen["safari"] == [["2026-01-08"], ["2026-01-08"]]


def test_a_note_waits_on_the_phone_behind_its_status(seen):
    assert seen["phoneOrder"] == [["heard back", "note call Friday"],
                                  ["applied", "heard back"], "call Friday", 0]


def test_a_note_with_only_a_space_more_does_not_hold_the_row(seen):
    assert seen["spaced"] == [["heard back"], False]


def test_the_date_opens_with_a_first_status_by_key(seen):
    assert seen["firstStatus"] == [True, False, ["2026-01-08 applied"]]


def test_a_page_that_closes_sends_what_still_waits(seen):
    assert seen["closing"] == [["heard back", "2026-02-01"], ["2026-01-05 applied", "2026-02-01 heard back"], 2,
                               ["2026-01-05 applied", "2026-02-01 heard back"]]


def test_a_date_for_a_refused_status_is_not_given_to_the_one_before(seen):
    assert seen["refusedFirst"] == [["heard back", "note call back"], ["2026-01-05 applied"], "applied", True]


def test_a_redraw_keeps_the_open_pdf_and_the_unfolded_list(seen):
    assert seen["redrawn"] == ["cv.pdf", True, True, 1, False]


def test_a_second_click_opens_no_second_form(seen):
    assert seen["forms"] == 2


def test_a_tab_comes_back_after_a_restart_that_took_too_long(seen):
    assert seen["lateRestart"] == 1


def test_a_command_says_where_to_run_it(seen):
    assert seen["where"] == ["PowerShell", "Terminal on the Mac"] * 3


def test_documents_leave_the_phone_when_switched_off_or_forgotten():
    sw = node("sw_harness.js", os.path.join(UI, "sw.js"))
    new = ["/api/applications/Acme/new.pdf"]
    assert sw["documents"] == [new, None, new, None]
    assert sw["forgotten"] == [{}, True]


def test_the_macs_newer_answer_replaces_the_copy_shown_first():
    sw = node("sw_harness.js", os.path.join(UI, "sw.js"))
    assert sw["newer"] == {"shown": "[1]", "kept": "[1,2]", "told": [{"type": "fresh", "path": "/api/digests"}]}


def test_profile_files_switched_off_during_a_download_leave_the_phone():
    sw = node("sw_harness.js", os.path.join(UI, "sw.js"))
    assert sw["switchedOff"] == {"settings": {"profile": False, "documents": True}, "profile": None, "applications": True}


def test_the_copy_answers_when_only_the_proxy_does():
    sw = node("sw_harness.js", os.path.join(UI, "sw.js"))
    assert [(r["status"], r["text"]) for r in sw["proxy"]] == [(200, "[1]")] * 4
    assert sw["proxyNoCopy"]["status"] == 504 and "no copy" in sw["proxyNoCopy"]["text"]
    # What the page itself refuses is passed on as it came.
    assert sw["ownError"]["status"] == 503 and "not set up" in sw["ownError"]["text"]


def test_numbered_lists_are_indented_like_the_others():
    with open(os.path.join(UI, "style.css"), encoding="utf-8") as fh:
        assert ".md ul, .md ol { padding-left: 22px; }" in fh.read()


def test_the_tabs_are_tall_enough_for_a_thumb():
    with open(os.path.join(UI, "style.css"), encoding="utf-8") as fh:
        touch = fh.read().split("@media (pointer: coarse)")[1]
    rule = next(r for r in touch.split("}") if "min-height: var(--size-touch)" in r)
    assert "nav button," in rule


def test_the_stylesheet_leaves_light_and_dark_to_the_tokens():
    with open(os.path.join(UI, "style.css"), encoding="utf-8") as fh:
        assert " color-scheme:" not in fh.read()


def test_an_update_by_itself_restarts_only_a_page_just_opened_and_idle(seen):
    # Just opened; somebody typing; a run working; a page that cannot restart itself; a
    # conversation waiting for a reply; and one opened after the update had come in.
    assert [restarted for restarted, _ in seen["byItself"]] == [True, False, False, False, False, True]
    assert all(note == "Restart the page" for _, note in seen["byItself"])


def test_a_restart_from_another_tab_keeps_what_is_typed_here(seen):
    assert seen["otherTab"] == [[0, True], [1, False]]


def test_the_switch_saves_then_checks_and_says_why_it_stopped(seen):
    assert seen["flip"] == [False, ["PUT /api/copy/auto", "POST /api/copy/check"], True, True, True]
