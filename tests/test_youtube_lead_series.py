"""R20 (D-054, DEC-111): ``lead_series`` puts a new serial episode right after
the series' latest dated episode, by bump. Google is :class:`TopicalApi`; any
socket connect fails the test."""
# ruff: noqa: F811
import os
import socket
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
from test_youtube_posting import folder  # noqa: E402
from test_youtube_series import (  # noqa: E402,F401
    NOW, PROFILE, NoGoogle, cfg, dates, env, item, noon, seed, state)
from test_youtube_topical import (  # noqa: E402,F401
    TopicalApi, moved, queue, scheduled_on_server_for)

NEW = "TH-020-curfew-day-03-c"


@pytest.fixture(autouse=True)
def _lead_on(env):
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["lead_series"] = ["curfew-day"]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def episodes(*days):
    return [item("TH-01%d-curfew-day-0%d-x" % (n, n), noon(12, d))
            for n, d in enumerate(days, 1)]


def add(env, records, new=NEW, line="A note.", holds=None):
    seed(records)
    if holds:
        st = state()
        st[yt.HELD_FIELD] = holds
        yt.save_state(PROFILE, st)
    folder(env, new, line)
    code, _s = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == 0, env["lines"]


def run(env, dry_run=False):
    api = TopicalApi(env)
    scheduled_on_server_for(api, [r for r in state()["items"].values() if r.get("video_id")])
    code, summary = ys.apply_priorities(PROFILE, dry_run=dry_run, now=NOW, api=api,
                                        out=env["out"])
    assert code == 0, env["lines"]
    return api, summary


def test_a_new_episode_lands_after_the_latest_and_shifts_the_item_there(env, moved):
    add(env, episodes(13, 14) + queue(3, first_day=15, start=1))
    assert dates()[NEW] is None                         # taken in, not yet placed
    api, summary = run(env)
    assert summary["lead_applied"] == [NEW]
    assert dates()[NEW] == noon(12, 15)
    assert dates()["TH-001-v1"] == noon(12, 16) and dates()["TH-003-v3"] == noon(12, 18)
    assert [b["status"]["publishAt"] for _m, b in api.uploads] == [noon(12, 15)]
    assert state()["items"][NEW]["lead_applied_at"]
    assert "  LEAD SERIES curfew-day 2026-12-15: %s" % NEW in env["lines"]


def test_a_past_latest_takes_the_earliest_feasible_day(env, moved):
    records = [item("TH-010-curfew-day-01-x", noon(12, 8))] + queue(3, first_day=12, start=1)
    add(env, records)
    run(env)
    assert dates()[NEW] == noon(12, 12)                 # noon today is 2 hours out
    assert dates()["TH-001-v1"] == noon(12, 13)


def test_a_held_day_is_skipped(env, moved):
    add(env, episodes(13, 14) + queue(2, first_day=17, start=1),
        holds={"2026-12-15": "A Topical Title"})
    run(env)
    assert dates()[NEW] == noon(12, 16)
    assert state()[yt.HELD_FIELD] == {"2026-12-15": "A Topical Title"}


def test_a_pocket_id_is_not_matched(env, moved):
    pocket = "TH-020-curfew-p02-x"
    add(env, episodes(13, 14), new=pocket)
    before = dates()
    _api, summary = run(env)
    assert summary["lead_applied"] == [] and dates() == before
    assert not yt.lead_pending(state()["items"][pocket], cfg())


def test_a_date_line_wins(env, moved):
    add(env, episodes(13, 14) + queue(2, first_day=15, start=1), line="Date: 2026-12-20")
    api, summary = run(env)
    assert summary["lead_applied"] == []
    assert [b["status"]["publishAt"] for _m, b in api.uploads] == [noon(12, 20)]
    assert "  DATE 2026-12-20: %s" % NEW in env["lines"]
    assert not any("LEAD SERIES" in x for x in env["lines"])


def test_a_held_date_line_still_wins_and_is_noted(env, moved):
    add(env, episodes(13, 14) + queue(2, first_day=15, start=1), line="Date: 2026-12-10")
    before = dates()
    run(env)
    assert dates() == before
    assert any("the Date line wins over the lead series" in x for x in env["lines"])
    assert state()["items"][NEW]["lead_applied_at"] and "date_held" in state()["items"][NEW]


def test_placed_once_a_second_run_moves_nothing(env, moved):
    add(env, episodes(13, 14) + queue(2, first_day=15, start=1))
    run(env)
    after = dates()
    api, summary = run(env)
    assert summary["lead_applied"] == [] and dates() == after and api.uploads == []


def test_a_quota_stop_holds_it_and_the_next_run_tries_again(env, moved):
    add(env, episodes(13, 14) + queue(2, first_day=15, start=1))
    youtube = env["cfg"]["scheduled_posting"]["platforms"]["youtube"]
    youtube["quota"] = {"daily_limit": 100}
    before = dates()
    _api, summary = run(env)
    assert summary["lead_applied"] == [] and dates() == before
    held = state()["items"][NEW]["lead_held"]
    assert "quota" in held and (NEW, held) in summary["held"]
    assert "HELD: %s  %s" % (NEW, held) in yt.attention_lines(state(), cfg(), NOW)
    assert not state()["items"][NEW].get("lead_applied_at")
    youtube["quota"] = {}
    run(env)
    assert dates()[NEW] == noon(12, 15) and "lead_held" not in state()["items"][NEW]


def test_a_retired_episode_is_ignored_for_the_latest(env, moved):
    records = episodes(13, 14) + [item("TH-015-curfew-day-09-x", noon(12, 20),
                                       status=yt.RETIRED)]
    add(env, records + queue(2, first_day=15, start=1))
    run(env)
    assert dates()[NEW] == noon(12, 15)


def test_a_dry_run_plans_two_episodes_on_two_days(env, moved):
    seed(episodes(13, 14) + queue(2, first_day=15, start=1))
    folder(env, NEW, "A note.")
    folder(env, "TH-021-curfew-day-04-d", "A note.")
    yt.intake(PROFILE, now=NOW, out=env["out"])
    before = dates()
    run(env, dry_run=True)
    assert dates() == before
    assert "  LEAD SERIES curfew-day 2026-12-15: %s" % NEW in env["lines"]
    assert "  LEAD SERIES curfew-day 2026-12-16: TH-021-curfew-day-04-d" in env["lines"]


def test_the_normal_run_leaves_a_pending_episode_alone(env, moved):
    add(env, episodes(13, 14))
    api = TopicalApi(env)
    yt.schedule(PROFILE, now=NOW, api=api, out=env["out"])
    assert api.uploads == []


@pytest.mark.parametrize("value", ["curfew-day", [""], [" "], [1], ["a", None], {"a": 1}])
def test_config_validation(env, value):
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["lead_series"] = value
    with pytest.raises(yt.YouTubeRefused, match="lead_series"):
        cfg()


def test_config_default_and_fragment_case(env):
    youtube = env["cfg"]["scheduled_posting"]["platforms"]["youtube"]
    youtube.pop("lead_series")
    assert cfg().lead_series == () and yt.lead_fragment("TH-1-curfew-day-1", cfg()) is None
    youtube["lead_series"] = ["Curfew-Day"]
    assert yt.lead_fragment("TH-1-CURFEW-day-1", cfg()) == "Curfew-Day"
    assert yt.lead_fragment("TH-1-curfew-p02", cfg()) is None
