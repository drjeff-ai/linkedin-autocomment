"""D-064 L1: long videos (a series' full story) in their own one-a-day lane.

Playbook v3.3 s3: one video a day per format. A long video posts on top of the
day's Short, at the same ``publish_time``, and never blocks, fills or bumps a
Short's day. Any socket connect fails the test.
"""
# ruff: noqa: F811
import json
import os
import socket
import sys
from datetime import datetime

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_plan as yplan  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
from test_youtube_series import (  # noqa: E402,F401
    NOW, PROFILE, PT, NoGoogle, SeriesApi, cfg, dates, env, item, noon, seed,
    set_overlay, state)
from test_youtube_topical import at, d, mem, topical  # noqa: E402


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def part(n, day, month=12, key="tos", **kw):
    return item("TH-%03d-%s-%d-p" % (10 + n, key, n), noon(month, day),
                series_key=key, series_name="Terms", part=n, part_total=3, **kw)


def full(publish_at, key="tos", num=20, **kw):
    return item("TH-%03d-%s-full-story" % (num, key), publish_at, series_key=key,
                series_name="Terms", part="full", **kw)


def local_day(iso):
    return yt.parse_instant(iso).astimezone(PT).date()


# ── which items are long ────────────────────────────────────────────────────

def test_the_format_rule_is_the_full_story_marker():
    assert yt.item_format({"part": "full"}) == yt.FORMAT_LONG
    for rec in ({"part": 1}, {"part": None}, {}, {"part": "1"}):
        assert yt.item_format(rec) == yt.FORMAT_SHORT
    assert yt.is_long({"part": yt.PART_FULL}) and not yt.is_long({"part": 5})


def test_a_full_story_folder_is_long_after_backfill_and_a_lone_one_is_not():
    """The marker comes from the folder name (``-full-story``) when its series
    has parts; no new state field is written (D-064 L1.1)."""
    text = "Series: Terms, part 1 of 3\n\n## Title\nT\n"
    st = mem([item("TH-011-tos-1-p", None, status=yt.QUEUED,
                   **yt.series_fields("TH-011-tos-1-p", text, "TH")),
              item("TH-020-tos-full-story", None, status=yt.QUEUED,
                   **yt.series_fields("TH-020-tos-full-story", "## Title\nT\n", "TH")),
              item("TH-030-lone-full-story", None, status=yt.QUEUED,
                   **yt.series_fields("TH-030-lone-full-story", "## Title\nT\n", "TH"))])
    yt.resolve_series_names(st)
    assert yt.is_long(st["items"]["TH-020-tos-full-story"])
    assert not yt.is_long(st["items"]["TH-011-tos-1-p"])
    # A full story no part points at is not a series' full story: a Short.
    assert not yt.is_long(st["items"]["TH-030-lone-full-story"])
    assert "format" not in st["items"]["TH-020-tos-full-story"]


# ── placement ───────────────────────────────────────────────────────────────

def test_placement_puts_a_long_video_on_its_part_1_day_beside_the_short(env):
    st = mem([part(1, 12), part(2, 13), part(3, 14),
              full(None, status=yt.QUEUED), topical("TH-099-next")])
    assigned = dict(yt.assign_dates(st, cfg(), NOW))
    # The full story does not take a Short's day: the next Short is Dec 15.
    assert assigned["TH-099-next"] == noon(12, 15)
    assert assigned["TH-020-tos-full-story"] == noon(12, 12)


def test_placement_a_long_video_never_blocks_a_shorts_day(env):
    st = mem([full(noon(12, 12)), topical("TH-099-a"), topical("TH-098-b")])
    assigned = dict(yt.assign_dates(st, cfg(), NOW))
    assert assigned == {"TH-098-b": noon(12, 12), "TH-099-a": noon(12, 13)}


def test_placement_two_long_videos_never_share_a_day(env):
    st = mem([part(1, 14), part(1, 14, key="ns"),
              full(None, status=yt.QUEUED),
              full(None, key="ns", num=21, status=yt.QUEUED)])
    assigned = dict(yt.assign_dates(st, cfg(), NOW))
    assert assigned == {"TH-020-tos-full-story": noon(12, 14),
                        "TH-021-ns-full-story": noon(12, 15)}


def test_placement_a_held_day_keeps_shorts_off_but_not_a_long_video(env):
    st = mem([part(1, 14), full(None, status=yt.QUEUED), topical("TH-099-a")])
    st[yt.HELD_FIELD] = {"2026-12-12": "coming", "2026-12-13": "coming too"}
    assigned = dict(yt.assign_dates(st, cfg(), NOW))
    assert assigned["TH-099-a"] == noon(12, 15)       # Dec 12, 13 held, 14 taken
    assert assigned["TH-020-tos-full-story"] == noon(12, 14)


# ── bump and move ───────────────────────────────────────────────────────────

def test_a_bump_steps_over_a_long_video_without_moving_it(env):
    st = mem([item("TH-001-a", noon(12, 13)), item("TH-002-b", noon(12, 14)),
              full(noon(12, 14)), item("TH-003-c", noon(12, 15)), topical()])
    moves, target = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 13), NOW)
    assert target == noon(12, 13)
    assert [m[0] for m in moves] == ["TH-001-a", "TH-002-b", "TH-003-c"]
    assert [m[2] for m in moves] == [noon(12, 14), noon(12, 15), noon(12, 16)]


def test_a_long_video_moves_onto_a_day_that_has_a_short_and_nothing_else_moves(env):
    st = mem([item("TH-001-a", noon(12, 13)), full(noon(12, 20))])
    moves, target = ys.plan_bump(st, cfg(), "TH-020-tos-full-story", d(12, 13), NOW)
    assert moves == [] and target == noon(12, 13)


def test_two_long_videos_on_one_day_are_refused(env):
    st = mem([full(noon(12, 13)), full(noon(12, 20), key="ns", num=21)])
    with pytest.raises(yt.YouTubeRefused, match="one long video a day"):
        ys.plan_bump(st, cfg(), "TH-021-ns-full-story", d(12, 13), NOW)
    # "next" skips the day that has one.
    _m, target = ys.plan_bump(st, cfg(), "TH-021-ns-full-story", "next", NOW)
    assert target == noon(12, 12)
    st["items"]["TH-020-tos-full-story"]["publish_at"] = noon(12, 12)
    _m, target = ys.plan_bump(st, cfg(), "TH-021-ns-full-story", "next", NOW)
    assert target == noon(12, 13)


def test_move_dates_lets_a_short_and_a_long_video_share_an_instant(env):
    seed([item("TH-001-a", noon(12, 13)), full(noon(12, 20))])
    api = SeriesApi(env)
    for r in state()["items"].values():
        api.videos[r["video_id"]] = {"status": {"privacyStatus": "private",
                                                "publishAt": r["publish_at"]},
                                     "snippet": {}}
    code, s = ys.move_dates(PROFILE, [("TH-020-tos-full-story", noon(12, 13))], now=NOW,
                            api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert dates() == {"TH-001-a": noon(12, 13), "TH-020-tos-full-story": noon(12, 13)}


def test_move_dates_still_refuses_two_shorts_on_one_slot(env):
    seed([item("TH-001-a", noon(12, 13)), item("TH-002-b", noon(12, 14))])
    code, s = ys.move_dates(PROFILE, [("TH-002-b", noon(12, 13))], now=NOW,
                            api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "share the slot" in s["refused"]


def test_move_dates_refuses_two_long_videos_on_one_day_at_other_times(env):
    seed([full(at(12, 13, 17, 0)), full(noon(12, 20), key="ns", num=21)])
    code, s = ys.move_dates(PROFILE, [("TH-021-ns-full-story", noon(12, 13))], now=NOW,
                            api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "two long videos on 2026-12-13" in s["refused"]


def test_a_long_video_on_a_held_day_keeps_the_hold(env):
    seed([item("TH-001-a", noon(12, 13)), full(noon(12, 20))])
    st = state()
    st[yt.HELD_FIELD] = {"2026-12-14": "coming Short"}
    yt.save_state(PROFILE, st)
    api = SeriesApi(env)
    for r in state()["items"].values():
        api.videos[r["video_id"]] = {"status": {"privacyStatus": "private",
                                                "publishAt": r["publish_at"]},
                                     "snippet": {}}
    code, _s = ys.move_dates(PROFILE, [("TH-020-tos-full-story", noon(12, 14))], now=NOW,
                             api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert state()[yt.HELD_FIELD] == {"2026-12-14": "coming Short"}


# ── replan and retime ───────────────────────────────────────────────────────

def test_replan_keeps_long_videos_in_their_lane(env):
    # Part 2 sits after the full story's day; replan sorts the Shorts only.
    seed([part(1, 13), part(3, 14), full(noon(12, 15)), part(2, 16)])
    plan = ys.plan_replan(state(), cfg(), NOW)
    assert "TH-020-tos-full-story" not in [m[0] for m in plan]
    final = dates()
    for i, _o, n in plan:
        final[i] = n
    assert final == {"TH-011-tos-1-p": noon(12, 13), "TH-012-tos-2-p": noon(12, 14),
                     "TH-013-tos-3-p": noon(12, 16),
                     "TH-020-tos-full-story": noon(12, 15)}


def test_retime_puts_a_long_video_at_the_days_first_slot_beside_the_short(env):
    seed([item("TH-001-a", noon(12, 13)), full(noon(12, 13))])
    set_overlay(env, publish_time="17:30")
    moves, held, _later = ys.plan_retime(state(), cfg(), NOW)
    want = yt.utc_z(datetime(2026, 12, 13, 17, 30, tzinfo=PT))
    assert held == []
    assert sorted((i, n) for i, _o, n in moves) == [("TH-001-a", want),
                                                     ("TH-020-tos-full-story", want)]


# ── plan files ──────────────────────────────────────────────────────────────

def write_plan(tmp_path, entries):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return str(path)


def test_a_plan_may_put_a_long_video_on_a_shorts_day_or_a_held_day(env, tmp_path):
    seed([item("TH-001-a", noon(12, 13)), item("TH-002-b", noon(12, 14)),
          full(noon(12, 20), status=yt.QUEUED)])
    path = write_plan(tmp_path, [{"date": "2026-12-13", "item": "TH-001-a"},
                                 {"date": "2026-12-13", "item": "TH-020-tos-full-story"},
                                 {"date": "2026-12-15", "hold_label": "coming"},
                                 {"date": "2026-12-14", "item": "TH-002-b"}])
    acts = yplan.plan_actions(state(), cfg(), yplan.load_plan(path), NOW)
    assert [(i, n) for i, _o, n in acts["moves"]] == [("TH-020-tos-full-story",
                                                        noon(12, 13))]
    # A hold is for a Short: a long video on that day does not stop it.
    path = write_plan(tmp_path, [{"date": "2026-12-15", "hold_label": "coming"},
                                 {"date": "2026-12-15", "item": "TH-020-tos-full-story"}])
    acts = yplan.plan_actions(state(), cfg(), yplan.load_plan(path), NOW)
    assert acts["holds"] and acts["moves"]


@pytest.mark.parametrize("entries,match", [
    ([{"date": "2026-12-13", "item": "TH-001-a"},
      {"date": "2026-12-13", "item": "TH-002-b"}], "appears more than once"),
    ([{"date": "2026-12-13", "item": "TH-020-tos-full-story"},
      {"date": "2026-12-13", "item": "TH-021-ns-full-story"}],
     "appears more than once for a long video"),
    ([{"date": "2026-12-13", "item": "TH-021-ns-full-story"}],
     "two long videos on 2026-12-13"),
])
def test_a_plan_refuses_two_of_one_format_on_a_day(env, tmp_path, entries, match):
    seed([item("TH-001-a", noon(12, 13)), item("TH-002-b", noon(12, 14)),
          full(at(12, 13, 17, 0)), full(noon(12, 20), key="ns", num=21)])
    path = write_plan(tmp_path, entries)
    with pytest.raises(yt.YouTubeRefused, match=match):
        yplan.plan_actions(state(), cfg(), yplan.load_plan(path), NOW)


# ── L2: links only to a target public by the time the linker is ─────────────

def linker(publish_at, text="Watch all: [LINK FULL VIDEO]", **kw):
    return item("TH-011-tos-1-p", publish_at, series_key="tos", series_name="Terms",
                part=1, part_total=3, description=text, **kw)


def fill(st, rec):
    return yt.fill_placeholders(rec["description"], rec, yt.link_targets(st), NOW)


def test_a_target_that_goes_public_later_is_not_linked():
    rec = linker(noon(12, 13))
    st = mem([rec, full(noon(12, 14))])
    text, left = fill(st, rec)
    assert text == rec["description"] and left == ["[LINK FULL VIDEO]"]


def test_a_target_at_the_same_instant_is_linked():
    rec = linker(noon(12, 13))
    st = mem([rec, full(noon(12, 13))])
    assert fill(st, rec) == ("Watch all: https://youtu.be/v020", [])


def test_a_target_already_public_is_linked_even_for_an_undated_linker():
    rec = linker(None, status=yt.QUEUED)
    st = mem([rec, full(noon(12, 11))])                 # public since yesterday
    assert fill(st, rec) == ("Watch all: https://youtu.be/v020", [])
    st["items"]["TH-020-tos-full-story"]["publish_at"] = noon(12, 20)
    assert fill(st, rec)[1] == ["[LINK FULL VIDEO]"]    # undated: public only


def test_a_target_earlier_than_the_linker_is_linked():
    rec = linker(noon(12, 15))
    st = mem([rec, full(noon(12, 14))])
    assert fill(st, rec)[0] == "Watch all: https://youtu.be/v020"


def test_fill_links_leaves_a_later_target_and_the_guard_still_drops_the_line(env):
    seed([linker(noon(12, 13)), full(noon(12, 14))])
    code, s = ys.fill_links(PROFILE, dry_run=True, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and s["filled"] == [] and s["left"] == [("TH-011-tos-1-p",
                                                             ["[LINK FULL VIDEO]"])]
    # Inside 3 hours of the linker going public the guard removes the line.
    late = yt.parse_instant(noon(12, 13)) - ys.GUARD_AHEAD
    code, s = ys.fill_links(PROFILE, dry_run=True, now=late, api=NoGoogle(),
                            out=env["out"])
    assert s["removed"] == ["TH-011-tos-1-p"] and s["filled"] == []


def test_fill_links_fills_once_the_target_is_moved_to_the_same_day(env):
    seed([linker(noon(12, 13)), full(noon(12, 13))])
    code, s = ys.fill_links(PROFILE, dry_run=True, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and s["filled"] == ["TH-011-tos-1-p"] and s["left"] == []
