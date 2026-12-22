"""R19 (D-053, DEC-109): every YouTube channel posts one video a day.

With ``extra_videos`` off (the default, and every profile today) anything that
used to make a 17:00 extra makes a bump instead. The DEC-092/099/101 extra
tests run with the key on, in their own files. Google is mocked; any socket
connect fails the test.
"""
# ruff: noqa: F811
import os
import socket
import sys
from datetime import datetime, timezone

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
from test_youtube_posting import (  # noqa: E402,F401
    NEW, TREND, add, add_trend, rec, run, trec)
from test_youtube_series import (  # noqa: E402,F401
    NOW, PROFILE, NoGoogle, cfg, dates, env, noon, seed, set_overlay, state)
from test_youtube_topical import (  # noqa: E402,F401
    TopicalApi, at, media, moved, queue, scheduled_on_server_for, topical)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def uploaded_at(api):
    return [b["status"]["publishAt"] for _m, b in api.uploads]


def assert_nothing_at_extra_time():
    """Every dated item sits on a noon slot, none at ``extra_time``."""
    local = [yt.parse_instant(r["publish_at"]).astimezone(cfg().tz)
             for r in state()["items"].values() if r.get("publish_at")]
    assert local and all((t.hour, t.minute) == (12, 0) for t in local), local


# ── config ──────────────────────────────────────────────────────────────────

def test_extra_videos_defaults_to_off(env):
    assert cfg().extra_videos is False


def test_extra_videos_true_is_read(env):
    set_overlay(env, extra_videos=True)
    assert cfg().extra_videos is True


@pytest.mark.parametrize("bad", ["yes", "true", 1, 0, None, []])
def test_extra_videos_must_be_a_bool(env, bad):
    set_overlay(env, extra_videos=bad)
    with pytest.raises(yt.YouTubeRefused, match="extra_videos must be true or false"):
        cfg()


# ── a trend video bumps ─────────────────────────────────────────────────────

def test_a_trend_posts_line_bumps_onto_that_days_noon(env, moved):
    add_trend(env, "**Posts Sunday, December 13, 2026.**")
    assert trec()["posting_line"]["trend"] is True        # the stored line is not rewritten
    assert trec()["posting_line"]["mode"] == "extra"
    assert any("normal (trend) on 2026-12-13" in x for x in env["lines"])
    assert not any("extra (trend)" in x for x in env["lines"])
    api, _s = run(env)
    assert dates()[TREND] == noon(12, 13)
    assert dates()["TH-001-v1"] == noon(12, 14)           # the day's video moved on
    assert dates()["TH-003-v3"] == noon(12, 16)
    assert any("POSTING LINE normal (trend) 2026-12-13" in x for x in env["lines"])
    assert_nothing_at_extra_time()
    assert at(12, 13, 17) not in uploaded_at(api)


def test_a_trend_post_by_takes_the_earliest_day_even_with_a_free_day_later(env, moved):
    add_trend(env, "**Post by Thursday, December 17, 2026.**",
              records=queue(3, first_day=12))             # Dec 12-14 taken; 15-17 free
    run(env)
    assert dates()[TREND] == noon(12, 12)
    assert dates()["TH-001-v1"] == noon(12, 13)
    assert dates()["TH-003-v3"] == noon(12, 15)
    assert_nothing_at_extra_time()


def test_a_trend_post_by_skips_a_held_day(env, moved):
    add_trend(env, "**Post by Thursday, December 17, 2026.**",
              records=queue(3, first_day=12), holds={"2026-12-12": "Another video"})
    run(env)
    assert dates()[TREND] == noon(12, 13)
    assert_nothing_at_extra_time()


def test_a_trend_post_by_with_no_feasible_day_is_held(env, moved):
    add_trend(env, "**Post by Saturday, December 12, 2026.**",
              holds={"2026-12-12": "Another video"})
    _code, summary = ys.apply_priorities(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert [i for i, _m in summary["held"]] == [TREND] and dates()[TREND] is None


def test_a_trend_fallback_is_tried_as_a_bump(env, moved):
    # 13:00 PT on Dec 12: that day's noon has passed, so the fallback is used.
    late = datetime(2026, 12, 12, 21, 0, tzinfo=timezone.utc)
    add_trend(env, "**Posts Saturday, December 12, 2026.** If it misses, post it "
                   "Monday, December 14.")
    run(env, now=late)
    assert dates()[TREND] == noon(12, 14)
    assert dates()["TH-002-v2"] == noon(12, 15)
    assert_nothing_at_extra_time()


# ── other lines that made an extra ──────────────────────────────────────────

def test_the_second_video_that_day_phrase_bumps(env, moved):
    add(env, "**Posts Sunday, December 13, 2026, as the second video that day.**")
    assert rec()["posting_line"]["mode"] == "extra"
    api, _s = run(env)
    assert dates()[NEW] == noon(12, 13) and dates()["TH-001-v1"] == noon(12, 14)
    assert uploaded_at(api) == [noon(12, 13)]
    assert_nothing_at_extra_time()


def test_a_non_trend_post_by_with_no_free_day_bumps_onto_the_latest_feasible_day(env, moved):
    add(env, "**Post by Monday, December 14, 2026.**",
        holds={"2026-12-12": "Another video"})             # 13, 14 taken; 12 held
    run(env)
    assert dates()[NEW] == noon(12, 14)
    assert dates()["TH-001-v1"] == noon(12, 13)            # before the deadline: untouched
    assert dates()["TH-002-v2"] == noon(12, 15)
    assert_nothing_at_extra_time()


def test_a_non_trend_post_by_still_prefers_a_free_day(env, moved):
    add(env, "**Post by Thursday, December 17, 2026.**")
    run(env)
    assert dates()[NEW] == noon(12, 17)


def test_priority_extra_bumps(env, moved, media):
    seed(queue(3, first_day=12) + [topical(media_path=media, priority="extra")])
    api = TopicalApi(env)
    scheduled_on_server_for(api, [r for r in state()["items"].values() if r.get("video_id")])
    code, summary = ys.apply_priorities(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0 and summary["applied"] == ["TH-099-topical"], env["lines"]
    assert dates()["TH-099-topical"] == noon(12, 12)
    assert dates()["TH-001-v1"] == noon(12, 13)
    assert_nothing_at_extra_time()


def test_a_line_stored_as_extra_before_this_change_is_placed_as_a_bump(env, moved):
    add(env, "**Posts Sunday, December 13, 2026.**")
    st = state()
    st["items"][NEW]["posting_line"].update(mode="extra")  # as an older run stored it
    yt.save_state(PROFILE, st)
    run(env)
    assert dates()[NEW] == noon(12, 13) and dates()["TH-001-v1"] == noon(12, 14)
    assert_nothing_at_extra_time()


# ── the explicit extra is refused ───────────────────────────────────────────

def test_youtube_move_extra_is_refused_and_nothing_is_called_or_written(env, moved):
    seed(queue(3))
    path = yt.state_path(PROFILE)
    before = open(path, "rb").read()
    code, _s = ys.move_item(PROFILE, "TH-001-v1", ys.MODE_EXTRA, date="next", now=NOW,
                            api=NoGoogle(), out=env["out"])
    assert code != 0
    assert any("teratomahouse posts one video a day (extra_videos is off, DEC-109); "
               "use --bump" in x for x in env["lines"]), env["lines"]
    assert open(path, "rb").read() == before
    assert not os.path.exists(yt.quota_path(PROFILE))


def test_a_bump_move_still_works(env, moved):
    seed(queue(3, first_day=12))
    code, _s = ys.move_item(PROFILE, "TH-003-v3", ys.MODE_BUMP, date="2026-12-12", now=NOW,
                            api=TopicalApi(env),
                            out=env["out"], dry_run=True)
    assert code == 0, env["lines"]


def test_the_extra_path_is_still_there_with_the_key_on(env, moved):
    set_overlay(env, extra_videos=True)
    seed(queue(3, first_day=12))
    code, _s = ys.move_item(PROFILE, "TH-003-v3", ys.MODE_EXTRA, date="2026-12-12", now=NOW,
                            api=NoGoogle(), out=env["out"], dry_run=True)
    assert code == 0, env["lines"]


def test_the_publishing_view_reports_the_key(env, moved):
    seed(queue(3))
    assert yt.publishing_view(PROFILE, now=NOW)["extra_videos"] is False
    set_overlay(env, extra_videos=True)
    assert yt.publishing_view(PROFILE, now=NOW)["extra_videos"] is True
