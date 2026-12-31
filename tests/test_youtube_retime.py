"""T1 (D-063, DEC-125): ``youtube-retime`` moves each future video to its
day's slot at the profile's new ``publish_time``, same local date, same order,
through the move machinery (lock, batch, quota charged first, ledger).

Google is :class:`SeriesApi` (records every call, asserts both ledgers were
written first) or :class:`NoGoogle` (fails on any use). Any socket connect
fails the test.
"""
# ruff: noqa: F811
import os
import socket
import sys
from datetime import date, datetime

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
from test_youtube_series import (  # noqa: E402,F401
    NOW, PROFILE, PT, NoGoogle, SeriesApi, cfg, dates, env, item, noon, quota_entries,
    scheduled_on_server, seed, set_overlay, spend_today, state, usage_lines)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def at(month, day, hh, mm, year=2026):
    """``hh:mm`` Pacific on that day, as stored."""
    return yt.utc_z(datetime(year, month, day, hh, mm, tzinfo=PT))


def local_day(iso):
    return yt.parse_instant(iso).astimezone(PT).date()


def order(recs_dates):
    return [i for i, _d in sorted(recs_dates.items(), key=lambda x: x[1] or "")]


# ── what replan does today ──────────────────────────────────────────────────

def test_replan_does_not_retime_after_a_publish_time_change(env):
    """plan_replan deals the existing instants out again; a new publish_time
    alone gives it nothing to do. That is why youtube-retime exists."""
    seed([item("TH-020-plain", noon(12, 14)), item("TH-021-plain", noon(12, 15))])
    set_overlay(env, publish_time="17:30")
    assert ys.plan_replan(state(), cfg(), NOW) == []


# ── retime ──────────────────────────────────────────────────────────────────

def test_retime_moves_the_time_only_same_date_same_order(env):
    recs = [item("TH-020-plain", noon(12, 14)), item("TH-021-plain", noon(12, 15)),
            item("TH-022-plain", noon(12, 16)),
            item("TH-016-plain", noon(12, 11))]           # public yesterday
    seed(recs)
    set_overlay(env, publish_time="17:30")
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    before = dates()
    code, summary = ys.retime(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0
    after = dates()
    assert after["TH-020-plain"] == at(12, 14, 17, 30)
    assert after["TH-021-plain"] == at(12, 15, 17, 30)
    assert after["TH-022-plain"] == at(12, 16, 17, 30)
    assert after["TH-016-plain"] == before["TH-016-plain"]
    assert all(local_day(after[i]) == local_day(before[i]) for i in before)
    assert order(after) == order(before)
    # One videos.update per uploaded item, private with the new time.
    assert sorted((v, b["publishAt"]) for _p, v, b in api.updates) == [
        ("v020", at(12, 14, 17, 30)), ("v021", at(12, 15, 17, 30)),
        ("v022", at(12, 16, 17, 30))]
    assert all(b["privacyStatus"] == "private" for _p, _v, b in api.updates)
    # Identity check, one videos.list, three updates: all charged and logged.
    assert summary["units"] == 1 + 1 + 3 * 50
    assert sum(e["units"] for e in quota_entries()) == 152
    assert [u["endpoint"].split(" ")[0] for u in usage_lines(env)
            if not u["endpoint"].startswith("oauth2")] == [
        "channels.list", "videos.list", "videos.update", "videos.update", "videos.update"]
    rec = state()["items"]["TH-020-plain"]
    assert rec["moves"][-1]["reason"] == ys.RETIME_REASON
    assert state().get("move_batch") is None
    assert any(x.startswith("  moved: TH-020-plain  Mon 2026-12-14 12:00 PST (20:00Z) "
                            "-> Mon 2026-12-14 17:30 PST (01:30Z)") for x in env["lines"])


def test_retime_dry_run_prints_pacific_and_utc_and_units_and_calls_nothing(env):
    seed([item("TH-020-plain", noon(12, 14)), item("TH-021-plain", noon(12, 15))])
    set_overlay(env, publish_time="05:30")
    before = dates()
    code, summary = ys.retime(PROFILE, dry_run=True, now=NOW, api=NoGoogle(),
                              out=env["out"])
    assert code == 0 and dates() == before and quota_entries() == []
    assert summary["units"] == 1 + 1 + 2 * 50
    assert ("  WOULD RETIME: TH-020-plain  Mon 2026-12-14 12:00 PST (20:00Z) -> "
            "Mon 2026-12-14 05:30 PST (13:30Z)") in env["lines"]
    assert env["lines"][-1] == ("youtube-retime %s [dry-run]: would move 2 of 2, "
                                "0 held, 102 quota units" % PROFILE)


@pytest.mark.parametrize("new_time,reason", [
    ("05:30", "the new time 2026-12-12T13:30:00Z is past"),
    ("11:30", "the new time 2026-12-12T19:30:00Z is under 2 hours away"),
])
def test_retime_holds_a_slot_that_is_past_or_too_close(env, new_time, reason):
    # NOW is Sat Dec 12 10:00 PT; TH-017 publishes today at noon, 2 hours away.
    seed([item("TH-017-plain", noon(12, 12)), item("TH-018-plain", noon(12, 13))])
    set_overlay(env, publish_time=new_time)
    api = SeriesApi(env)
    scheduled_on_server(api, state()["items"].values())
    code, summary = ys.retime(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0
    assert dates()["TH-017-plain"] == noon(12, 12)
    hh, mm = map(int, new_time.split(":"))
    assert dates()["TH-018-plain"] == at(12, 13, hh, mm)
    assert ("  HELD: TH-017-plain keeps Sat 2026-12-12 12:00 PST (20:00Z) (%s)" % reason
            in env["lines"])
    assert [h[0] for h in summary["held"]] == ["TH-017-plain"]
    assert [v for _p, v, _b in api.updates] == ["v018"]


def test_retime_holds_an_item_that_publishes_within_two_hours(env):
    seed([item("TH-017-plain", at(12, 12, 11, 0))])
    set_overlay(env, publish_time="17:30")
    code, summary = ys.retime(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and dates()["TH-017-plain"] == at(12, 12, 11, 0)
    assert summary["held"][0][2] == "it publishes within 2 hours"


def test_through_limits_it_to_days_on_or_before(env):
    recs = [item("TH-020-plain", noon(12, 13)), item("TH-021-plain", noon(12, 14)),
            item("TH-022-plain", noon(12, 15))]
    seed(recs)
    set_overlay(env, publish_time="08:45")
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    code, summary = ys.retime(PROFILE, through="2026-12-13", now=NOW, api=api,
                              out=env["out"])
    assert code == 0 and summary["later"] == 2
    assert dates() == {"TH-020-plain": at(12, 13, 8, 45), "TH-021-plain": noon(12, 14),
                       "TH-022-plain": noon(12, 15)}
    assert "  2 item(s) dated after 2026-12-13 left for a later run (--through)" \
        in env["lines"]
    code, summary = ys.retime(PROFILE, through=date(2026, 12, 15), now=NOW, api=api,
                              out=env["out"])
    assert code == 0 and summary["moved"] == ["TH-022-plain", "TH-021-plain"]
    assert dates()["TH-022-plain"] == at(12, 15, 8, 45)


def test_a_not_uploaded_item_moves_in_the_state_only(env):
    seed([item("TH-040-plain", noon(12, 28), status=yt.QUEUED)])
    set_overlay(env, publish_time="14:15")
    code, summary = ys.retime(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and summary["units"] == 0
    assert dates()["TH-040-plain"] == at(12, 28, 14, 15)
    assert quota_entries() == [] and usage_lines(env) == []
    assert any("(not uploaded: state only)" in x for x in env["lines"])


def test_per_day_one_uses_slot_index_zero_and_holds_a_second_video(env):
    seed([item("TH-020-plain", noon(12, 14)), item("TH-021-plain", at(12, 14, 17, 0)),
          item("TH-022-plain", noon(12, 15))])
    set_overlay(env, publish_time="09:00", per_day=1)
    code, summary = ys.retime(PROFILE, now=NOW, api=NoGoogle(), out=env["out"],
                              dry_run=True)
    assert code == 0
    assert [m[0] for m in summary["moves"]] == ["TH-020-plain", "TH-022-plain"]
    assert summary["moves"][0][2] == at(12, 14, 9, 0)
    assert summary["held"] == [["TH-021-plain", at(12, 14, 17, 0),
                                "video 2 of its day; per_day is 1"]]


def test_a_day_whose_order_would_change_keeps_its_times(env):
    # per_day 1 and an old second video at 17:00: moving the first to 17:30
    # would put it after the second, so neither moves.
    seed([item("TH-020-plain", noon(12, 14)), item("TH-021-plain", at(12, 14, 17, 0))])
    set_overlay(env, publish_time="17:30", per_day=1)
    code, summary = ys.retime(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and summary["moves"] == []
    assert sorted(h[0] for h in summary["held"]) == ["TH-020-plain", "TH-021-plain"]
    assert dates() == {"TH-020-plain": noon(12, 14), "TH-021-plain": at(12, 14, 17, 0)}


def test_per_day_two_keeps_each_index(env):
    seed([item("TH-020-plain", noon(12, 14)), item("TH-021-plain", at(12, 14, 13, 0))])
    set_overlay(env, publish_time="17:30", per_day=2)
    code, summary = ys.retime(PROFILE, now=NOW, api=NoGoogle(), out=env["out"],
                              dry_run=True)
    assert code == 0
    assert sorted((m[0], m[2]) for m in summary["moves"]) == [
        ("TH-020-plain", at(12, 14, 17, 30)), ("TH-021-plain", at(12, 14, 18, 30))]


def test_a_second_run_has_nothing_to_move(env):
    recs = [item("TH-020-plain", noon(12, 14)), item("TH-021-plain", noon(12, 15))]
    seed(recs)
    set_overlay(env, publish_time="05:30")
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    assert ys.retime(PROFILE, now=NOW, api=api, out=env["out"])[0] == 0
    spent = quota_entries()
    after = dates()
    code, summary = ys.retime(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and summary["moves"] == [] and summary["units"] == 0
    assert dates() == after and quota_entries() == spent
    assert env["lines"][-1] == ("youtube-retime %s: nothing to re-time; 0 held, "
                                "0 quota units" % PROFILE)


def test_over_budget_refuses_before_any_call_and_names_through(env):
    seed([item("TH-020-plain", noon(12, 14)), item("TH-021-plain", noon(12, 15))])
    set_overlay(env, publish_time="05:30")
    spend_today(10000 - 1500 - 60)           # 60 left above the reserve; 102 needed
    before = dates()
    code, summary = ys.retime(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED
    assert "102" in summary["refused"] and "--through" in summary["refused"]
    assert dates() == before and quota_entries() == [] and usage_lines(env) == []


def test_a_stopped_retime_is_finished_by_retime_and_replan_refuses_it(env):
    recs = [item("TH-020-plain", noon(12, 14)), item("TH-021-plain", noon(12, 15)),
            item("TH-022-plain", noon(12, 16))]
    seed(recs)
    set_overlay(env, publish_time="05:30")
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    api.fail_update_at = 2
    code, summary = ys.retime(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == yt.EXIT_ERROR and summary["moved"] == ["TH-022-plain"]
    assert state()["move_batch"]["reason"] == ys.RETIME_REASON
    # replan would plan from the batch's old times and undo the move made.
    code, s2 = ys.replan(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "youtube-retime" in s2["refused"]
    api.fail_update_at = None
    code, summary = ys.retime(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0 and sorted(summary["moved"]) == ["TH-020-plain", "TH-021-plain"]
    assert dates() == {"TH-020-plain": at(12, 14, 5, 30), "TH-021-plain": at(12, 15, 5, 30),
                       "TH-022-plain": at(12, 16, 5, 30)}
    assert state()["move_batch"] is None


def test_another_unfinished_batch_refuses_retime(env):
    seed([item("TH-020-plain", noon(12, 14))])
    st = state()
    st["move_batch"] = {"started_at": yt.utc_z(NOW), "reason": "replan",
                        "moves": [{"id": "TH-020-plain", "from": noon(12, 13),
                                   "to": noon(12, 14), "done": False}]}
    yt.save_state(PROFILE, st)
    set_overlay(env, publish_time="05:30")
    code, summary = ys.retime(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "youtube-replan" in summary["refused"]
    assert dates()["TH-020-plain"] == noon(12, 14)


@pytest.mark.parametrize("value,ok", [
    (None, None), ("2027-01-01", date(2027, 1, 1)), (date(2027, 1, 2), date(2027, 1, 2)),
    ("01/01/2027", ValueError), ("2027-02-30", ValueError),
    (datetime(2027, 1, 1, 5, 30), ValueError),
])
def test_parse_through(value, ok):
    if ok is ValueError:
        with pytest.raises(ValueError):
            ys.parse_through(value)
    else:
        assert ys.parse_through(value) == ok


def test_the_cli_routes_retime_with_through(env, monkeypatch):
    import run_scheduled_posts as rsp
    got = {}

    def fake(profile, dry_run=False, through=None, now=None, api=None, out=print):
        got.update(profile=profile, dry_run=dry_run, through=through)
        return 0, {}
    monkeypatch.setattr(ys, "retime", fake)
    monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", "youtube-retime",
                                      "--profile", PROFILE, "--dry-run",
                                      "--through", "2027-01-01"])
    assert rsp.main() == 0
    assert got == {"profile": PROFILE, "dry_run": True, "through": date(2027, 1, 1)}
    monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", "youtube-retime",
                                      "--profile", PROFILE, "--through", "tomorrow"])
    with pytest.raises(SystemExit):
        rsp.main()
