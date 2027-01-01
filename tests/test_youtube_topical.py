"""R12 (D-045, DEC-092): topical YouTube videos.

The planners (``plan_extra`` and ``plan_bump``) are pure and are tested on
queues built in memory. ``move_item`` is tested against :class:`TopicalApi`,
which records every Google call and asserts the two ledgers were written first,
or :class:`NoGoogle`, which fails on any use. Any socket connect fails the test.
"""
# ruff: noqa: F811
import dataclasses
import os
import socket
import sys
from datetime import date, datetime, timedelta

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import dashboard  # noqa: E402
from linkedin_automation import publisher_lock  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
from test_youtube_series import (  # noqa: E402,F401
    NOW, PROFILE, PT, UTC, NoGoogle, SeriesApi, cfg, dates, env, item, noon,
    quota_entries, seed, set_overlay, spend_today, state, usage_lines)

TEMPLATE = os.path.join(REPO_ROOT, "linkedin_automation", "templates", "dashboard.html")


@pytest.fixture(autouse=True)
def _extra_videos_on(env):
    """These tests cover the DEC-092/099/101 extra path, which exists only
    while a profile has extra_videos true (DEC-109). The one-a-day default is
    tested in test_youtube_one_a_day.py."""
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["extra_videos"] = True


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class TopicalApi(SeriesApi):
    """SeriesApi plus ``videos.insert`` and ``thumbnails.set``."""

    def __init__(self, env, **kw):
        super().__init__(env, **kw)
        self.uploads = []

    def upload(self, service, media, body):
        self._check("videos.insert")
        self.calls.append("upload")
        self.uploads.append((media, body))
        vid = "vnew%d" % len(self.uploads)
        self.videos[vid] = {"status": {"privacyStatus": "private",
                                       "publishAt": body["status"]["publishAt"],
                                       "selfDeclaredMadeForKids": False},
                            "snippet": dict(body["snippet"])}
        return vid

    def set_thumbnail(self, service, video_id, path, mimetype):
        self._check("thumbnails.set")
        self.calls.append(("thumbnails.set", video_id))


def d(month, day, year=2026):
    return date(year, month, day)


def at(month, day, hour=12, minute=0, year=2026):
    """A local Pacific time as stored."""
    return yt.utc_z(datetime(year, month, day, hour, minute, tzinfo=PT))


def queue(n=5, first_day=13, start=1, **kw):
    """``n`` uploaded videos, one per day from Dec ``first_day`` at noon."""
    return [item("TH-%03d-v%d" % (start + i, start + i), noon(12, first_day + i), **kw)
            for i in range(n)]


def mem(records):
    return {"version": 1, "items": {r["id"]: r for r in records}}


def topical(item_id="TH-099-topical", publish_at=None, **kw):
    """A queued item (undated unless told) with a video file on disk (made by the test)."""
    return item(item_id, publish_at, status=yt.QUEUED, **kw)


@pytest.fixture
def moved(env):
    yt.write_marker(yt.marker_path(cfg()), {"teratomahouse"})
    return env


@pytest.fixture
def media(env):
    path = env["tmp"] / "topical.mp4"
    path.write_bytes(b"not really a video")
    return str(path)


def ids_by_day(state_):
    return {i: r["publish_at"] for i, r in state_["items"].items()}


def new_days(moves, target_id, target_iso, state_):
    """The final ``{id: publish_at}`` if ``moves`` and the target were applied."""
    out = ids_by_day(state_)
    for i, _old, new in moves:
        out[i] = new
    out[target_id] = target_iso
    return out


# ── config ──────────────────────────────────────────────────────────────────

def test_extra_time_defaults_to_5pm_and_reads_the_overlay(env):
    c = cfg()
    assert (c.extra_hour, c.extra_minute) == (17, 0)
    set_overlay(env, extra_time="9:05")
    c = cfg()
    assert (c.extra_hour, c.extra_minute) == (9, 5)


@pytest.mark.parametrize("bad", ["25:00", "5pm", "17", "", 17, "12:60"])
def test_extra_time_refuses_a_bad_value(env, bad):
    set_overlay(env, extra_time=bad)
    with pytest.raises(yt.YouTubeRefused, match="extra_time must be HH:MM"):
        cfg()


# ── plan_extra ──────────────────────────────────────────────────────────────

def test_extra_on_a_free_time_moves_nothing_and_dates_the_item(env):
    st = mem(queue(3) + [topical()])
    moves, target = ys.plan_extra(st, cfg(), "TH-099-topical", d(12, 14), NOW)
    assert moves == []
    assert target == at(12, 14, 17, 0)
    assert yt.parse_instant(target) == datetime(2026, 12, 14, 17, 0, tzinfo=PT)


def test_extra_on_a_held_time_refuses_and_a_free_one_does_not(env):
    held = item("TH-050-x", at(12, 14, 17, 0))
    st = mem(queue(3) + [held, topical()])
    with pytest.raises(yt.YouTubeRefused, match="TH-050-x already holds"):
        ys.plan_extra(st, cfg(), "TH-099-topical", d(12, 14), NOW)
    assert ys.plan_extra(st, cfg(), "TH-099-topical", d(12, 15), NOW)[1] == at(12, 15, 17)


def test_extra_under_two_hours_refuses_and_exactly_two_hours_is_allowed(env):
    st = mem(queue(2) + [topical()])
    soon = dataclasses.replace(cfg(), extra_hour=11, extra_minute=59)     # 1h59 away
    with pytest.raises(yt.YouTubeRefused, match="under 2 hours"):
        ys.plan_extra(st, soon, "TH-099-topical", d(12, 12), NOW)
    edge = dataclasses.replace(cfg(), extra_hour=12, extra_minute=0)       # exactly 2h
    assert ys.plan_extra(st, edge, "TH-099-topical", d(12, 12), NOW)[1] == at(12, 12, 12)


def test_extra_next_is_today_when_the_extra_time_is_far_enough(env):
    st = mem(queue(2) + [topical()])
    assert ys.plan_extra(st, cfg(), "TH-099-topical", "next", NOW)[1] == at(12, 12, 17)
    late = datetime(2026, 12, 12, 15, 30, tzinfo=PT).astimezone(UTC)      # 1.5h before 17:00
    assert ys.plan_extra(st, cfg(), "TH-099-topical", "next", late)[1] == at(12, 13, 17)


def test_extra_in_the_past_refuses(env):
    st = mem(queue(2) + [topical()])
    with pytest.raises(yt.YouTubeRefused, match="under 2 hours"):
        ys.plan_extra(st, cfg(), "TH-099-topical", d(12, 11), NOW)


# ── plan_bump ───────────────────────────────────────────────────────────────

def test_bump_at_the_head_moves_every_video_one_day(env):
    q = queue(5)                                        # Dec 13-17
    st = mem(q + [topical()])
    moves, target = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 13), NOW)
    assert target == noon(12, 13)
    assert moves == [("TH-001-v1", noon(12, 13), noon(12, 14)),
                     ("TH-002-v2", noon(12, 14), noon(12, 15)),
                     ("TH-003-v3", noon(12, 15), noon(12, 16)),
                     ("TH-004-v4", noon(12, 16), noon(12, 17)),
                     ("TH-005-v5", noon(12, 17), noon(12, 18))]


def test_bump_in_the_middle_leaves_the_earlier_ones_alone(env):
    st = mem(queue(5) + [topical()])
    moves, target = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 15), NOW)
    assert target == noon(12, 15)
    assert [m[0] for m in moves] == ["TH-003-v3", "TH-004-v4", "TH-005-v5"]
    final = new_days(moves, "TH-099-topical", target, st)
    assert final["TH-001-v1"] == noon(12, 13) and final["TH-002-v2"] == noon(12, 14)
    assert sorted(final.values()) == [noon(12, n) for n in range(13, 19)]


def test_bump_at_the_end_takes_the_next_free_day(env):
    st = mem(queue(5) + [topical()])
    moves, target = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 17), NOW)
    assert moves == [("TH-005-v5", noon(12, 17), noon(12, 18))]
    assert target == noon(12, 17)
    # on a free day nothing moves at all
    moves, target = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 18), NOW)
    assert moves == [] and target == noon(12, 18)


def test_a_cascade_stops_at_the_first_free_day(env):
    q = [item("TH-001-a", noon(12, 13)), item("TH-002-b", noon(12, 14)),
         item("TH-003-c", noon(12, 16))]                 # Dec 15 is free
    st = mem(q + [topical()])
    moves, _target = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 13), NOW)
    assert moves == [("TH-001-a", noon(12, 13), noon(12, 14)),
                     ("TH-002-b", noon(12, 14), noon(12, 15))]      # c stays on Dec 16


def test_a_bump_through_a_series_block_keeps_its_parts_consecutive(env):
    parts = [item("TH-%03d-tos-%d-p" % (10 + n, n), noon(12, 13 + n), series_key="tos",
                  series_name="Terms", part=n, part_total=3) for n in (1, 2, 3)]
    full = item("TH-020-tos-full-story", noon(12, 17), series_key="tos", part="full")
    before = item("TH-001-before", noon(12, 13))  # parts: Dec 14-16, full Dec 17
    st = mem([before] + parts + [full, topical()])
    moves, target = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 14), NOW)
    assert target == noon(12, 14)
    final = new_days(moves, "TH-099-topical", target, st)
    series_days = [yt.parse_instant(final[i]).astimezone(PT).date() for i in
                   ("TH-011-tos-1-p", "TH-012-tos-2-p", "TH-013-tos-3-p",
                    "TH-020-tos-full-story")]
    # D-064: the full story is a long video, outside the Shorts' cascade. It
    # keeps Dec 17, and part 3 lands on that day beside it.
    assert series_days == [d(12, 15), d(12, 16), d(12, 17), d(12, 17)]
    assert "TH-020-tos-full-story" not in [m[0] for m in moves]
    assert final["TH-001-before"] == noon(12, 13)


def test_extra_time_videos_are_not_moved_by_a_bump(env):
    extra = item("TH-050-extra", at(12, 14, 17, 0))
    st = mem(queue(3) + [extra, topical()])
    moves, _t = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 14), NOW)
    assert "TH-050-extra" not in [m[0] for m in moves]


def test_bump_two_hour_lock(env):
    st = mem(queue(3) + [topical()])
    late = datetime(2026, 12, 12, 10, 1, tzinfo=PT).astimezone(UTC)
    # Today's noon slot is now under 2 hours away: nothing can be bumped onto it.
    with pytest.raises(yt.YouTubeRefused, match="under 2 hours"):
        ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 12), late)
    # Exactly 2 hours is allowed.
    assert ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 12), NOW)[1] == noon(12, 12)
    # "next" skips a locked day.
    assert ys.plan_bump(st, cfg(), "TH-099-topical", "next", late)[1] == noon(12, 13)
    assert ys.next_date(cfg(), NOW, ys.MODE_BUMP) == d(12, 12)
    assert ys.next_date(cfg(), late, ys.MODE_BUMP) == d(12, 13)


def test_a_locked_or_public_video_is_never_moved_by_a_bump(env):
    public = item("TH-000-gone", noon(12, 11))
    locked = item("TH-001-soon", at(12, 12, 11, 0))        # 1h away, before Dec 13
    st = mem([public, locked] + queue(2, start=2) + [topical()])
    moves, _t = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 13), NOW)
    assert {m[0] for m in moves} == {"TH-002-v2", "TH-003-v3"}


def test_bumping_an_already_scheduled_item_forward_closes_its_gap_only_after_the_date(env):
    q = queue(5)                                           # A..E on Dec 13-17
    st = mem(q)
    moves, target = ys.plan_bump(st, cfg(), "TH-004-v4", d(12, 14), NOW)   # D to Dec 14
    final = new_days(moves, "TH-004-v4", target, st)
    assert [final["TH-00%d-v%d" % (n, n)] for n in (1, 4, 2, 3, 5)] == \
        [noon(12, n) for n in (13, 14, 15, 16, 17)]
    # E stayed, so there is no new day at the end
    assert sorted(final.values()) == [noon(12, n) for n in range(13, 18)]


def test_bumping_an_already_scheduled_item_later_leaves_its_old_slot_free(env):
    st = mem(queue(5))
    moves, target = ys.plan_bump(st, cfg(), "TH-001-v1", d(12, 16), NOW)   # A to Dec 16
    final = new_days(moves, "TH-001-v1", target, st)
    assert final["TH-001-v1"] == noon(12, 16)
    assert final["TH-004-v4"] == noon(12, 17) and final["TH-005-v5"] == noon(12, 18)
    assert noon(12, 13) not in final.values()               # the gap before the date stays


def test_bumping_onto_the_slot_it_already_holds_refuses(env):
    st = mem(queue(3))
    with pytest.raises(yt.YouTubeRefused, match="already holds"):
        ys.plan_bump(st, cfg(), "TH-001-v1", d(12, 13), NOW)


@pytest.mark.parametrize("rec,match", [
    (item("TH-090-pub", noon(12, 11)), "is public"),
    (item("TH-091-soon", at(12, 12, 11, 30)), "within 2 hours"),   # 1.5h away
    (item("TH-092-try", None, status=yt.ATTEMPTING), "not resolved"),
    (item("TH-093-fail", None, status=yt.FAILED), "only a queued or scheduled"),
])
def test_an_item_that_cannot_move_is_refused(env, rec, match):
    st = mem(queue(2) + [rec])
    for plan in (ys.plan_bump, ys.plan_extra):
        with pytest.raises(yt.YouTubeRefused, match=match):
            plan(st, cfg(), rec["id"], d(12, 15), NOW)


def test_an_unknown_item_is_refused(env):
    with pytest.raises(yt.YouTubeRefused, match="no item"):
        ys.plan_bump(mem(queue(2)), cfg(), "TH-404-none", d(12, 15), NOW)


def test_a_bump_across_the_spring_clock_change_keeps_noon_local(env):
    a = item("TH-001-a", noon(3, 13, 2027))
    st = mem([a, topical()])
    now = datetime(2027, 3, 1, 10, 0, tzinfo=PT).astimezone(UTC)
    moves, _t = ys.plan_bump(st, cfg(), "TH-099-topical", d(3, 13, 2027), now)
    assert yt.parse_instant(moves[0][2]) == datetime(2027, 3, 14, 12, 0, tzinfo=PT)
    assert yt.parse_instant(moves[0][2]) - yt.parse_instant(moves[0][1]) == timedelta(hours=23)


def test_two_per_day_cascades_through_the_hourly_slots(env):
    set_overlay(env, per_day=2)
    a = item("TH-001-a", noon(12, 13))
    b = item("TH-002-b", at(12, 13, 13, 0))
    st = mem([a, b, topical()])
    moves, _t = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 13), NOW)
    assert moves == [("TH-001-a", noon(12, 13), at(12, 13, 13)),
                     ("TH-002-b", at(12, 13, 13), noon(12, 14))]


# ── move_item: apply ────────────────────────────────────────────────────────

def seed_queue(media_path, n=5):
    return seed(queue(n) + [topical(media_path=media_path)])


def test_bump_of_a_video_not_yet_uploaded_moves_the_others_first_then_uploads(env, moved, media):
    seed_queue(media)
    api = TopicalApi(env)
    scheduled_on_server_for(api, state()["items"].values())
    code, summary = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_BUMP, date="2026-12-13",
                                 now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    updates = [c for c in api.calls if isinstance(c, tuple) and c[0] == "videos.update"]
    assert [u[2] for u in updates] == ["v005", "v004", "v003", "v002", "v001"]   # latest first
    assert api.calls.index("upload") > api.calls.index(updates[-1])                # then the item
    (_media, body), = api.uploads
    assert body["status"]["publishAt"] == noon(12, 13)
    assert body["status"]["privacyStatus"] == "private"
    assert dates() == {"TH-001-v1": noon(12, 14), "TH-002-v2": noon(12, 15),
                       "TH-003-v3": noon(12, 16), "TH-004-v4": noon(12, 17),
                       "TH-005-v5": noon(12, 18), "TH-099-topical": noon(12, 13)}
    rec = state()["items"]["TH-099-topical"]
    assert rec["status"] == yt.UPLOADED and rec["video_id"] == "vnew1"
    assert rec["topical"]["mode"] == "bump"
    assert state().get("move_batch") is None
    assert summary["uploaded"] == [("TH-099-topical", "vnew1", noon(12, 13))]
    # every call was charged, and the total matches the plan less the unused thumbnail
    spent = sum(e["units"] for e in quota_entries())
    c = cfg()
    assert spent == summary["total_units"] - c.thumbnail_units
    assert spent == 1 + 1 + 5 * 50 + 1600


def scheduled_on_server_for(api, records):
    from test_youtube_series import scheduled_on_server
    scheduled_on_server(api, [r for r in records if r.get("video_id")])


def test_extra_of_an_uploaded_video_moves_only_that_video(env, moved):
    seed(queue(3) + [item("TH-050-up", noon(12, 20))])
    api = TopicalApi(env)
    scheduled_on_server_for(api, state()["items"].values())
    code, summary = ys.move_item(PROFILE, "TH-050-up", ys.MODE_EXTRA, date="2026-12-14",
                                 now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert api.writes() == [("videos.update", "status", "v050")]
    assert api.videos["v050"]["status"]["publishAt"] == at(12, 14, 17)
    assert dates()["TH-050-up"] == at(12, 14, 17)
    assert dates()["TH-001-v1"] == noon(12, 13)
    assert state()["items"]["TH-050-up"]["topical"]["mode"] == "extra"
    assert summary["total_units"] == 1 + 1 + 50 and api.uploads == []


def test_extra_of_a_video_not_yet_uploaded_uploads_it_at_the_extra_time(env, moved, media):
    seed_queue(media)
    api = TopicalApi(env)
    code, summary = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_EXTRA, date="next",
                                 now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert api.writes() == []                               # nothing else moved
    assert api.uploads[0][1]["status"]["publishAt"] == at(12, 12, 17)
    assert dates()["TH-001-v1"] == noon(12, 13)


def test_an_unfinished_priority_free_item_with_a_stale_past_date_can_still_move(env, moved, media):
    seed(queue(2) + [topical(media_path=media, publish_at=noon(12, 1))])
    api = TopicalApi(env)
    code, _s = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_EXTRA, date="next",
                            now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert state()["items"]["TH-099-topical"]["status"] == yt.UPLOADED


def test_dry_run_prints_every_move_and_the_units_and_calls_nothing(env, moved, media):
    seed_queue(media)
    before = open(yt.state_path(PROFILE), "rb").read()
    code, summary = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_BUMP, date="2026-12-14",
                                 dry_run=True, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0, env["lines"]
    assert open(yt.state_path(PROFILE), "rb").read() == before
    assert not os.path.exists(yt.quota_path(PROFILE)) or quota_entries() == []
    text = "\n".join(env["lines"])
    for i in ("TH-002-v2", "TH-003-v3", "TH-004-v4", "TH-005-v5", "TH-099-topical"):
        assert "WOULD MOVE: %s" % i in text
    assert "WOULD UPLOAD: TH-099-topical" in text
    c = cfg()
    expect = 1 + 1 + 4 * 50 + c.upload_units + c.thumbnail_units
    assert summary["total_units"] == expect
    assert "%d quota unit(s) in all" % expect in text
    assert summary["moves"][-1] == ["TH-099-topical", None, noon(12, 14)]


def test_over_budget_refuses_before_any_call_and_changes_nothing(env, moved, media):
    seed_queue(media)
    spend_today(8500)                    # 1,500 left; the plan needs 1,903
    before = open(yt.state_path(PROFILE), "rb").read()
    ledger_before = open(yt.quota_path(PROFILE), "rb").read()
    code, summary = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_BUMP, date="2026-12-13",
                                 now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED
    assert "quota" in summary["refused"] and "nothing was changed" in summary["refused"]
    assert open(yt.state_path(PROFILE), "rb").read() == before
    assert open(yt.quota_path(PROFILE), "rb").read() == ledger_before
    assert usage_lines(env) == []


def test_a_topical_upload_may_use_the_comment_reserve(env, moved, media):
    seed_queue(media, n=2)
    spend_today(7000)                    # room 3,000, but only 1,500 outside the reserve
    api = TopicalApi(env)
    code, _s = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_EXTRA, date="next",
                            now=NOW, api=api, out=env["out"])
    assert code == 0 and api.uploads, env["lines"]
    # ...and the ordinary schedule would have refused at the same level
    assert yt.reserve_refusal(yt.load_quota(PROFILE), yt.quota_day(NOW), cfg()) is not None


def test_a_missing_video_file_refuses_before_any_change(env, moved):
    seed(queue(2) + [topical(media_path=str(env["tmp"] / "gone.mp4"))])
    before = open(yt.state_path(PROFILE), "rb").read()
    code, summary = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_EXTRA, now=NOW,
                                 api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "media file missing" in summary["refused"]
    assert open(yt.state_path(PROFILE), "rb").read() == before


def test_an_unmoved_brand_refuses_an_upload(env, media):
    seed_queue(media, n=2)
    code, summary = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_EXTRA, now=NOW,
                                 api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "youtube-cutover" in summary["refused"]


def test_move_refuses_while_another_run_holds_the_lock(env, moved, media):
    seed_queue(media)
    with publisher_lock.channel_lock(yt.state_path(PROFILE), "youtube-schedule teratomahouse"):
        code, summary = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_BUMP, now=NOW,
                                     api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED
    assert "youtube-schedule teratomahouse" in summary["refused"]


def test_an_unfinished_batch_refuses_a_new_move(env, moved, media):
    seed_queue(media)
    st = state()
    st["move_batch"] = {"started_at": yt.utc_z(NOW), "reason": "replan",
                        "moves": [{"id": "TH-001-v1", "from": noon(12, 13),
                                   "to": noon(12, 14), "done": False}]}
    yt.save_state(PROFILE, st)
    code, summary = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_BUMP, date="2026-12-13",
                                 now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "youtube-replan" in summary["refused"]


def test_a_stopped_bump_does_not_upload_and_leaves_the_batch_to_replan(env, moved, media):
    seed_queue(media)
    api = TopicalApi(env)
    scheduled_on_server_for(api, state()["items"].values())
    api.fail_update_at = 2
    code, summary = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_BUMP, date="2026-12-13",
                                 now=NOW, api=api, out=env["out"])
    assert code == yt.EXIT_ERROR and summary["stopped"]["item"] == "TH-004-v4"
    assert api.uploads == []
    assert state()["items"]["TH-099-topical"]["status"] == yt.QUEUED
    assert "topical" not in state()["items"]["TH-099-topical"]
    assert state()["move_batch"] is not None


def test_a_topical_video_keeps_its_date_through_a_replan(env, moved):
    """The last-numbered video bumped to the front is not put back by replan;
    without the marker it would be (the control)."""
    seed(queue(4) + [item("TH-099-topical", noon(12, 17))])
    api = TopicalApi(env)
    scheduled_on_server_for(api, state()["items"].values())
    code, _s = ys.move_item(PROFILE, "TH-099-topical", ys.MODE_BUMP, date="2026-12-13",
                            now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    st = state()
    assert ys.plan_replan(st, cfg(), NOW) == []
    del st["items"]["TH-099-topical"]["topical"]
    assert ys.plan_replan(st, cfg(), NOW) != []


def test_fill_links_runs_for_the_new_video(env, moved, media):
    # The full story goes public the day the part is bumped onto (D-064 L2).
    full = item("TH-020-tos-full-story", noon(12, 13), series_key="tos", part="full",
                description="Full story.")
    part = topical("TH-021-tos-1-p", media_path=media, series_key="tos", part=1, part_total=1,
                   series_name="Terms", description="Watch it all: [LINK FULL VIDEO]")
    seed(queue(2) + [full, part])
    api = TopicalApi(env)
    scheduled_on_server_for(api, state()["items"].values())
    code, _s = ys.move_item(PROFILE, "TH-021-tos-1-p", ys.MODE_BUMP, date="2026-12-13",
                            now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    # the placeholder was filled in the same run (at upload, the target is known)
    assert "[LINK" not in state()["items"]["TH-021-tos-1-p"]["description"]
    assert "youtu.be/v020" in api.uploads[0][1]["snippet"]["description"]


# ── the Priority line ───────────────────────────────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ("Priority: next\n## Title\nx", ("next", None)),
    ("priority:   EXTRA  \n\n## Title\nx", ("extra", None)),
    ("# T\nPriority: Next\n## Title", ("next", None)),
    ("## Title\nPriority: next\n", (None, None)),                 # below the first ##
    ("## Title\nx\n", (None, None)),
    ("", (None, None)),
])
def test_priority_line_parses(text, expected):
    assert yt.parse_priority(text) == expected


@pytest.mark.parametrize("value", ["urgent", "", "next week", "now"])
def test_a_bad_priority_value_is_an_error(value):
    got, reason = yt.parse_priority("Priority: %s\n## Title\n" % value)
    assert got is None and "bad Priority line" in reason


def folder(env, name, priority_line, tmp_prefix="TH"):
    """A content folder with a youtube.md in the title-sections layout and a video."""
    path = os.path.join(env["content_root"], name)
    os.makedirs(path)
    open(os.path.join(path, name + "-vertical-post.mp4"), "wb").write(b"x")
    with open(os.path.join(path, "youtube.md"), "w", encoding="utf-8") as f:
        f.write("%s\n## Title\nA Topical Title\n\n## Description\nA description.\n\n"
                "## Tags\nhorror, topical\n" % priority_line)
    return path


def test_intake_stores_the_priority_and_refuses_a_bad_one_with_a_plain_reason(env):
    folder(env, "TH-070-good", "Priority: next")
    folder(env, "TH-071-bad", "Priority: soon")
    folder(env, "TH-072-none", "")
    code, summary = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == 0, env["lines"]
    recs = state()["items"]
    assert recs["TH-070-good"]["priority"] == "next"
    assert "priority" not in recs["TH-072-none"]
    assert "TH-071-bad" not in recs
    (name, reason), = summary["skipped"]
    assert name == "TH-071-bad"
    plain = yt.plain_skip_reason(reason)
    assert "Priority" in plain and "next" in plain and "extra" in plain
    assert "soon" in plain


def test_intake_picks_up_a_priority_added_later_to_a_queued_item(env):
    path = folder(env, "TH-070-late", "")
    yt.intake(PROFILE, now=NOW, out=env["out"])
    assert "priority" not in state()["items"]["TH-070-late"]
    md = os.path.join(path, "youtube.md")
    text = open(md, encoding="utf-8").read()
    open(md, "w", encoding="utf-8").write("Priority: extra\n" + text)
    code, summary = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == 0 and summary["prioritized"] == ["TH-070-late"]
    assert state()["items"]["TH-070-late"]["priority"] == "extra"
    # a dry run only says so
    open(md, "w", encoding="utf-8").write("Priority: next\n" + text)
    st = state()
    st["items"]["TH-070-late"].pop("priority")
    yt.save_state(PROFILE, st)
    yt.intake(PROFILE, dry_run=True, now=NOW, out=env["out"])
    assert "priority" not in state()["items"]["TH-070-late"]


def test_priority_next_is_a_bump_applied_once(env, moved, media):
    seed(queue(3) + [topical(media_path=media, priority="next")])
    api = TopicalApi(env)
    scheduled_on_server_for(api, state()["items"].values())
    code, summary = ys.apply_priorities(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert summary["applied"] == ["TH-099-topical"] and summary["held"] == []
    rec = state()["items"]["TH-099-topical"]
    assert rec["status"] == yt.UPLOADED and rec["topical"]["mode"] == "bump"
    assert rec["priority_applied_at"] == yt.utc_z(NOW)
    assert dates()["TH-099-topical"] == noon(12, 12)                 # next: today's noon, 2h out
    assert dates()["TH-001-v1"] == noon(12, 13) and dates()["TH-003-v3"] == noon(12, 15)
    # again: nothing to do, no Google call
    code, summary = ys.apply_priorities(PROFILE, now=NOW + timedelta(days=1),
                                        api=NoGoogle(), out=env["out"])
    assert code == 0 and summary["applied"] == [] and summary["held"] == []


def test_priority_extra_is_an_extra_and_never_reapplied_even_if_dated_again(env, moved, media):
    seed(queue(3) + [topical(media_path=media, priority="extra")])
    api = TopicalApi(env)
    code, summary = ys.apply_priorities(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0 and summary["applied"] == ["TH-099-topical"], env["lines"]
    assert dates()["TH-099-topical"] == at(12, 12, 17)
    assert dates()["TH-001-v1"] == noon(12, 13)
    assert not yt.priority_pending(state()["items"]["TH-099-topical"])


def test_a_refused_priority_is_held_and_the_normal_run_leaves_it_alone(env, moved, media):
    seed(queue(3) + [topical(media_path=media, priority="next")])
    spend_today(9000)
    code, summary = ys.apply_priorities(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and summary["applied"] == []
    assert [h[0] for h in summary["held"]] == ["TH-099-topical"]
    rec = state()["items"]["TH-099-topical"]
    assert rec["status"] == yt.QUEUED and not rec.get("priority_applied_at")
    assert yt.priority_pending(rec)
    assert any("HELD: TH-099-topical" in line for line in env["lines"])
    # the ordinary schedule neither dates nor uploads it
    assigned = yt.assign_dates(state(), cfg(), NOW)
    assert assigned == []
    api = TopicalApi(env)
    spend_today(0)
    code, s = yt.schedule(PROFILE, now=NOW, api=api, out=env["out"])
    assert api.uploads == [] and dates()["TH-099-topical"] is None


def test_without_a_priority_the_normal_run_still_dates_it(env, moved, media):
    """The control for the test above: the skip is the priority, nothing else."""
    seed(queue(3) + [topical(media_path=media)])
    assert [i for i, _a in yt.assign_dates(state(), cfg(), NOW)] == ["TH-099-topical"]


# ── the dashboard route ─────────────────────────────────────────────────────

@pytest.fixture
def client(env, monkeypatch):
    dashboard.app.config["TESTING"] = True
    real = ys.move_item

    def pinned(profile, *a, **k):
        k.setdefault("now", NOW)
        return real(profile, *a, **k)
    monkeypatch.setattr(ys, "move_item", pinned)
    return dashboard.app.test_client()


def url():
    return "/api/youtube/%s/publishing/move" % PROFILE


def test_move_route_needs_dry_run_or_confirm(env, moved, media, client):
    seed_queue(media)
    r = client.post(url(), json={"item": "TH-099-topical", "mode": "bump", "date": "next"})
    assert r.status_code == 400
    r = client.post(url(), json={"item": "TH-099-topical", "mode": "bump", "confirm": "yes"})
    assert r.status_code == 400
    assert dates()["TH-001-v1"] == noon(12, 13) and not os.path.exists(yt.quota_path(PROFILE))


@pytest.mark.parametrize("body", [
    {"mode": "bump"},
    {"item": "", "mode": "bump"},
    {"item": "TH-099-topical", "mode": "swap"},
    {"item": "TH-099-topical", "mode": "bump", "date": "tomorrow"},
    {"item": "TH-099-topical", "mode": "bump", "date": 20261213},
])
def test_move_route_validates_its_input(env, moved, media, client, body):
    seed_queue(media)
    r = client.post(url(), json=dict(body, dry_run=True))
    assert r.status_code == 400 and "error" in r.get_json()


def test_move_route_dry_run_returns_the_moves_and_units_and_calls_nothing(
        env, moved, media, client, monkeypatch):
    seed_queue(media)
    monkeypatch.setattr(ys, "youtube_api", NoGoogle())
    before = open(yt.state_path(PROFILE), "rb").read()
    r = client.post(url(), json={"item": "TH-099-topical", "mode": "bump",
                                 "date": "2026-12-15", "dry_run": True})
    j = r.get_json()
    assert r.status_code == 200 and j["ok"] is True and j["dry_run"] is True
    assert {m[0] for m in j["moves_pt"]} == {"TH-003-v3", "TH-004-v4", "TH-005-v5",
                                             "TH-099-topical"}
    new = {m[0]: m[2] for m in j["moves_pt"]}
    assert new["TH-099-topical"].endswith("12:00 PST") and "2026-12-15" in new["TH-099-topical"]
    c = cfg()
    assert j["units"] == 1 + 1 + 3 * 50 + c.upload_units + c.thumbnail_units and j["upload"]
    assert open(yt.state_path(PROFILE), "rb").read() == before


def test_move_route_confirm_applies(env, moved, media, client, monkeypatch):
    seed_queue(media)
    api = TopicalApi(env)
    scheduled_on_server_for(api, state()["items"].values())
    monkeypatch.setattr(ys, "youtube_api", api)
    r = client.post(url(), json={"item": "TH-099-topical", "mode": "bump",
                                 "date": "2026-12-16", "confirm": True})
    j = r.get_json()
    assert r.status_code == 200 and j["ok"] is True, j
    assert j["uploaded"] == [["TH-099-topical", "vnew1", noon(12, 16)]]
    assert dates()["TH-099-topical"] == noon(12, 16)
    assert dates()["TH-005-v5"] == noon(12, 18) and dates()["TH-003-v3"] == noon(12, 15)


def test_move_route_refuses_while_locked_and_for_an_unknown_profile(env, moved, media, client):
    seed_queue(media)
    with publisher_lock.channel_lock(yt.state_path(PROFILE), "youtube-schedule teratomahouse"):
        r = client.post(url(), json={"item": "TH-099-topical", "mode": "bump",
                                     "dry_run": True})
    assert r.status_code == 409 and "youtube-schedule teratomahouse" in r.get_json()["refused"]
    r = client.post("/api/youtube/nobody/publishing/move",
                    json={"item": "x", "mode": "bump", "dry_run": True})
    assert r.status_code == 409 and r.get_json()["ok"] is False


def test_the_panel_has_move_controls_that_redraw_on_a_profile_switch():
    html = open(TEMPLATE, encoding="utf-8").read()
    for needle in ("ytpMoveOpen", "ytpMovePreview", "ytpMoveConfirm", "ytpMovePanel",
                   "Move…", "dry_run: true", "confirm: true", "Extra:", "Bump:"):
        assert needle in html, needle
    load = html[html.index("async function ytpLoad()"):html.index("function ytpPaint(d)")]
    assert "ytpMovePanel" in load and "ytpMoveLast = null" in load      # cleared per profile
    confirm = html[html.index("async function ytpMoveConfirm()"):
                   html.index("function ytpSay(html)")]
    assert "last.profile !== currentProfile" in confirm and "confirm: true" in confirm
    # only queued or scheduled rows get the control
    assert "i.state === 'queued' || i.state === 'scheduled'" in html


# ── the command line ────────────────────────────────────────────────────────

def run_cli(monkeypatch, *argv):
    import run_scheduled_posts as rsp
    monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", *argv])
    return rsp, rsp.main


def test_cli_youtube_move_passes_its_arguments(monkeypatch):
    rsp, main = run_cli(monkeypatch, "youtube-move", "--profile", "topfive", "--item",
                        "C-030-x", "--bump", "--date", "2026-12-20", "--dry-run")
    seen = []
    monkeypatch.setattr(rsp.ys, "move_item",
                        lambda p, i, m, **k: (seen.append((p, i, m, k["date"], k["dry_run"])),
                                              (0, {}))[1])
    assert main() == 0
    assert seen == [("topfive", "C-030-x", "bump", "2026-12-20", True)]
    rsp, main = run_cli(monkeypatch, "youtube-move", "--profile", "topfive", "--item", "C-030-x",
                        "--extra")
    assert main() == 0 and seen[-1] == ("topfive", "C-030-x", "extra", "next", False)


@pytest.mark.parametrize("argv", [
    ["youtube-move", "--profile", "p", "--item", "x"],
    ["youtube-move", "--profile", "p", "--item", "x", "--extra", "--bump"],
    ["youtube-move", "--profile", "p", "--extra"],
])
def test_cli_youtube_move_needs_one_mode_and_an_item(monkeypatch, argv):
    rsp, main = run_cli(monkeypatch, *argv)
    monkeypatch.setattr(rsp.ys, "move_item", lambda *a, **k: pytest.fail("ran"))
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2


def test_the_daily_command_applies_priorities_before_it_schedules(monkeypatch):
    order = []
    rsp, main = run_cli(monkeypatch, "youtube-schedule", "--profile", "topfive")
    monkeypatch.setattr(rsp.ys, "apply_priorities",
                        lambda p, **k: (order.append("priority"), (0, {}))[1])
    monkeypatch.setattr(rsp.yt, "schedule", lambda p, **k: (order.append("schedule"), (0, {}))[1])
    monkeypatch.setattr(rsp.ys, "fill_links", lambda p, **k: (order.append("links"), (0, {}))[1])
    assert main() == 0
    assert order == ["priority", "schedule", "links"]
