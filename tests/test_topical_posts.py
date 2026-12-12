"""D-046 R13: topical posts on a Buffer channel, extra or bump
(linkedin_automation/topical_posts.py, DEC-095).

Buffer is mocked at its boundary (``scheduled_slots``, ``create_post``,
``get_channel``); conftest makes any real network access fail. Times are fixed
in America/Los_Angeles: 2036-11-03 is a Monday in PST (UTC-8), and NOW is
06:00 local, before any window of the day.
"""

import copy
import json
import os
import sys
from datetime import datetime, timezone

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tools"))

from linkedin_automation import buffer_client as bc  # noqa: E402
from linkedin_automation import csv_pipeline as cp  # noqa: E402
from linkedin_automation import dashboard  # noqa: E402
from linkedin_automation import profile_manager as pm  # noqa: E402
from linkedin_automation import publisher_lock  # noqa: E402
from linkedin_automation import topical_posts as tp  # noqa: E402
from linkedin_automation import topup  # noqa: E402

PROFILE = "brand"
PLATFORM = "linkedin"
CHAN = "chan_li"
NOW = datetime(2036, 11, 3, 14, 0, tzinfo=timezone.utc)      # 06:00 PST
LATER = datetime(2036, 11, 3, 17, 0, tzinfo=timezone.utc)    # 09:00 PST


def post(i, date="2036-11-03", window="morning"):
    return {"date": date, "time_window": window,
            "post_text": "Queued post %d." % i, "topic": "", "tags": "",
            "image_path": "", "first_comment_link": ""}


TOPICAL = {"post_text": "Something happened today.", "topic": "", "tags": "",
           "image_path": "", "first_comment_link": ""}


def cadence(raw=None):
    return topup.parse_cadence(raw or {"per_day": 2,
                                       "windows": {"2": ["morning",
                                                         "evening"]}})


class World(object):
    def __init__(self, monkeypatch):
        self.mp = monkeypatch
        self.calls = []
        self.free = 5
        self.limit = 10
        self.overlay = {}
        self.automations = True
        self.resolved = {"channel_id": CHAN, "identity_slug": "synthetic_li",
                         "api_key": "li-key"}
        mp = monkeypatch
        mp.setenv("POST_TIMEZONE", "America/Los_Angeles")
        mp.setattr(pm, "resolve_scheduled",
                   lambda name=None, platform=None: dict(self.resolved))
        mp.setattr(pm, "get_profile_config", lambda name=None: {
            "scheduled_posting": {"platforms": {PLATFORM: self.overlay}}})
        mp.setattr(pm, "profile_automations_enabled",
                   lambda name: self.automations)

        def slots(channel_id, key=None, session=None, max_age=None):
            self.calls.append(("slots", channel_id, max_age))
            return {"limit": self.limit, "used": self.limit - self.free,
                    "free": self.free}

        def create_post(channel_id, text, image_url, when, key=None,
                        session=None, **extras):
            self.calls.append(("create_post", channel_id, text))
            return {"id": "post-%d" % len(self.calls), "dueAt": when}

        def get_channel(*a, **k):
            self.calls.append(("get_channel",))
            return {"id": CHAN, "name": "synthetic_li", "service": "linkedin"}

        mp.setattr(bc, "scheduled_slots", slots)
        mp.setattr(bc, "create_post", create_post)
        mp.setattr(bc, "get_channel", get_channel)
        dashboard.jobs.clear()
        dashboard.jobs["j"] = {"log": [], "progress": "", "status": "running"}

    def state(self):
        return cp.PipelineState(profile_name=PROFILE, platform=PLATFORM)

    def queue(self, rows, status=cp.PENDING, **extra):
        state = self.state()
        keys = []
        for row in rows:
            k = cp.row_key(row, PLATFORM)
            state.update(k, status=status, row=dict(row),
                         text=cp.row_preview(row), errors=[], **extra)
            keys.append(k)
        return keys

    def run(self, mode, row=None, **kw):
        kw.setdefault("now", NOW)
        lines = []
        return tp.topical_post(PROFILE, PLATFORM, dict(row or TOPICAL), mode,
                               out=lines.append, **kw)

    def created(self):
        return [c for c in self.calls if c[0] == "create_post"]


@pytest.fixture
def world(monkeypatch):
    w = World(monkeypatch)
    yield w
    dashboard.jobs.clear()


def three_days(w):
    """Rows on Mon, Tue, Wed mornings: the bump's slot list."""
    return w.queue([post(0, "2036-11-03"), post(1, "2036-11-04"),
                    post(2, "2036-11-05")])


def _slot(entry):
    r = entry["row"]
    return (r["date"], r["time_window"])


# ─── planner: extra ──────────────────────────────────────────────────────────

def test_extra_next_takes_the_first_free_slot_and_moves_nothing(world):
    world.queue([post(0, "2036-11-03", "morning"),
                 post(1, "2036-11-03", "afternoon")])
    p = tp.plan_topical_extra(world.state(), "next", None, now=NOW)
    assert (p["date"], p["time_window"]) == ("2036-11-03", "evening")
    assert p["moves"] == [] and p["send_now"] is True


def test_extra_next_skips_slots_up_to_the_latest_scheduled_due(world):
    world.queue([post(9, "2036-11-03", "evening")], status=cp.SCHEDULED,
                due_at="2036-11-04T02:30:00.000Z")    # 18:30 PST Mon
    p = tp.plan_topical_extra(world.state(), "next", None, now=NOW)
    assert (p["date"], p["time_window"]) == ("2036-11-04", "morning")


def test_extra_may_share_a_slot_a_queued_row_holds(world):
    keys = three_days(world)
    p = tp.plan_topical_extra(world.state(), "2036-11-04", "morning", now=NOW)
    assert (p["date"], p["time_window"]) == ("2036-11-04", "morning")
    assert p["moves"] == [] and p["send_now"] is True
    assert keys    # the held slot really is held


def test_extra_with_a_date_and_no_window_prefers_a_free_window(world):
    three_days(world)
    p = tp.plan_topical_extra(world.state(), "2036-11-04", None, now=NOW)
    assert (p["date"], p["time_window"]) == ("2036-11-04", "afternoon")


def test_extra_refuses_a_window_that_has_begun(world):
    with pytest.raises(tp.TopicalRefused, match="already begun"):
        tp.plan_topical_extra(world.state(), "2036-11-03", "morning",
                              now=LATER)
    p = tp.plan_topical_extra(world.state(), "2036-11-03", "afternoon",
                              now=LATER)
    assert p["time_window"] == "afternoon"


def test_extra_refuses_an_unknown_window_and_a_bad_date(world):
    with pytest.raises(tp.TopicalRefused, match="unknown window"):
        tp.plan_topical_extra(world.state(), "2036-11-04", "brunch", now=NOW)
    with pytest.raises(tp.TopicalRefused, match="bad date"):
        tp.plan_topical_extra(world.state(), "11/04/2036", None, now=NOW)


# ─── planner: bump ───────────────────────────────────────────────────────────

def test_bump_at_the_head_shifts_every_row_one_slot(world):
    a, b, c = three_days(world)
    p = tp.plan_topical_bump(world.state(), "next", None, now=NOW)
    assert (p["date"], p["time_window"]) == ("2036-11-03", "morning")
    assert [(m["key"], m["old_date"], m["new_date"]) for m in p["moves"]] == [
        (a, "2036-11-03", "2036-11-04"), (b, "2036-11-04", "2036-11-05"),
        (c, "2036-11-05", "2036-11-06")]
    assert all(m["new_window"] == "morning" for m in p["moves"])
    assert p["send_now"] is True


def test_bump_in_the_middle_moves_only_that_row_and_later(world):
    a, b, c = three_days(world)
    p = tp.plan_topical_bump(world.state(), "2036-11-04", "morning", now=NOW)
    assert [m["key"] for m in p["moves"]] == [b, c]
    assert p["moves"][0]["new_date"] == "2036-11-05"
    assert p["moves"][1]["new_date"] == "2036-11-06"
    assert p["send_now"] is False       # a's post is still first


def test_bump_into_a_free_slot_between_rows_shifts_from_the_next_row(world):
    a, b, c = three_days(world)
    p = tp.plan_topical_bump(world.state(), "2036-11-03", "evening", now=NOW)
    assert [m["key"] for m in p["moves"]] == [b, c]
    assert p["send_now"] is False


def test_bump_past_the_end_moves_nothing(world):
    three_days(world)
    p = tp.plan_topical_bump(world.state(), "2036-11-10", "morning", now=NOW)
    assert p["moves"] == []
    assert p["send_now"] is False


def test_bump_with_a_cadence_ends_at_the_cadences_next_slot(world):
    a, b, c = three_days(world)
    p = tp.plan_topical_bump(world.state(), "next", None, cadence=cadence(),
                             now=NOW)
    assert (p["moves"][-1]["new_date"], p["moves"][-1]["new_window"]) == \
        ("2036-11-05", "evening")
    # From an evening, the cadence's next slot is the next morning.
    assert tp._next_after_end(("2036-11-05", "evening"), cadence()) == \
        ("2036-11-06", "morning")
    # A day with no posts is skipped.
    quiet = cadence({"per_day": 2, "windows": {"2": ["morning", "evening"]},
                     "quiet_days": [{"dates": ["11-06"], "per_day": 0}]})
    assert tp._next_after_end(("2036-11-05", "evening"), quiet) == \
        ("2036-11-07", "morning")


def test_bump_without_a_cadence_ends_on_the_next_day_in_the_last_window(world):
    world.queue([post(0, "2036-11-03", "evening")])
    p = tp.plan_topical_bump(world.state(), "next", None, now=NOW)
    assert (p["moves"][0]["new_date"], p["moves"][0]["new_window"]) == \
        ("2036-11-04", "evening")


def test_bump_on_or_before_the_latest_scheduled_post_is_refused(world):
    three_days(world)
    world.queue([post(9, "2036-11-04", "morning")], status=cp.SCHEDULED,
                due_at="2036-11-04T18:00:00.000Z")    # 10:00 PST Tue
    for date in ("2036-11-03", "2036-11-04"):
        with pytest.raises(tp.TopicalRefused) as exc:
            tp.plan_topical_bump(world.state(), date, "morning", now=NOW)
        assert str(exc.value) == tp.USE_EXTRA
    p = tp.plan_topical_bump(world.state(), "2036-11-04", "afternoon", now=NOW)
    assert p["time_window"] == "afternoon"


def test_bump_into_an_overdue_queue_is_refused(world):
    three_days(world)
    with pytest.raises(tp.TopicalRefused) as exc:
        tp.plan_topical_bump(world.state(), "next", None, now=LATER)
    assert str(exc.value) == (
        "the queue is overdue (first queued post was due 2036-11-03); use "
        "Extra, or re-date the queue first")
    # Extra still works on the same queue.
    tp.plan_topical_extra(world.state(), "next", None, now=LATER)


def test_bump_refuses_a_window_that_has_begun(world):
    world.queue([post(0, "2036-11-04")])
    with pytest.raises(tp.TopicalRefused, match="already begun"):
        tp.plan_topical_bump(world.state(), "2036-11-03", "morning", now=LATER)


def test_bump_never_moves_held_or_topical_rows(world):
    a, b, c = three_days(world)
    held = world.queue([post(5, "2036-11-04", "afternoon")], status=cp.HELD)
    top = world.queue([post(6, "2036-11-04", "evening")],
                      topical={"mode": "extra", "at": "x"})
    p = tp.plan_topical_bump(world.state(), "next", None, now=NOW)
    moved = [m["key"] for m in p["moves"]]
    assert moved == [a, b, c]
    assert held[0] not in moved and top[0] not in moved


def test_bump_next_on_an_empty_queue_is_refused(world):
    with pytest.raises(tp.TopicalRefused, match="nothing is queued"):
        tp.plan_topical_bump(world.state(), "next", None, now=NOW)


# ─── apply ───────────────────────────────────────────────────────────────────

def test_bump_keeps_every_moved_rows_key_and_pins_it(world):
    a, b, c = three_days(world)
    world.free = 0
    code, s = world.run(tp.MODE_BUMP)
    assert code == 0, s
    st = world.state()
    for k in (a, b, c):
        row = st.rows[k]["row"]
        assert row[cp.PINNED_KEY] == k
        assert cp.effective_row_key(row, st, PLATFORM) == k
        assert cp.row_key(row, PLATFORM) != k     # the hash did move
    assert [_slot(st.rows[k]) for k in (a, b, c)] == [
        ("2036-11-04", "morning"), ("2036-11-05", "morning"),
        ("2036-11-06", "morning")]
    new = st.rows[s["key"]]
    assert new["status"] == cp.PENDING
    assert new[cp.TOPICAL]["mode"] == "bump"
    assert _slot(new) == ("2036-11-03", "morning")
    assert len(st.rows) == 4


def test_a_later_schedule_pass_uses_the_pinned_keys(world):
    a, b, c = three_days(world)
    world.free = 0
    world.run(tp.MODE_BUMP)
    world.free = 10
    st = world.state()
    results = cp.schedule_pass(cp.pending_rows(st), CHAN, st, now=NOW,
                               platform=PLATFORM, max_new=10)
    assert sorted(r["key"] for r in results) == sorted(st.rows)
    assert len(world.state().rows) == 4
    assert len(world.created()) == 4


def test_the_state_is_written_once(world, monkeypatch):
    three_days(world)
    world.free = 0
    saves = []
    real = cp.PipelineState.save
    monkeypatch.setattr(cp.PipelineState, "save",
                        lambda self: (saves.append(1), real(self))[1])
    code, _s = world.run(tp.MODE_BUMP)
    assert code == 0 and len(saves) == 1


def test_lock_held_by_another_publisher_refuses_with_its_name(world):
    keys = three_days(world)
    before = copy.deepcopy(world.state().rows)
    with publisher_lock.channel_lock(world.state().path, "topup brand/test"):
        code, s = world.run(tp.MODE_EXTRA)
    assert code == tp.EXIT_REFUSED
    assert "topup brand/test" in s["refused"]
    assert world.state().rows == before
    assert world.calls == [] and keys


def test_extra_sends_only_the_new_row(world):
    keys = three_days(world)
    code, s = world.run(tp.MODE_EXTRA)
    assert code == 0, s
    created = world.created()
    assert len(created) == 1
    assert created[0][2].startswith("Something happened today.")
    st = world.state()
    assert st.rows[s["key"]]["status"] == cp.SCHEDULED
    assert s["sent"]["key"] == s["key"]
    assert all(st.rows[k]["status"] == cp.PENDING for k in keys)
    # The free count was read fresh.
    assert ("slots", CHAN, 0) in world.calls


def test_bump_at_the_head_sends_only_the_new_row(world):
    keys = three_days(world)
    code, s = world.run(tp.MODE_BUMP)
    assert code == 0 and len(world.created()) == 1
    st = world.state()
    assert st.rows[s["key"]]["status"] == cp.SCHEDULED
    assert all(st.rows[k]["status"] == cp.PENDING for k in keys)


def test_bump_not_at_the_head_sends_nothing(world):
    three_days(world)
    code, s = world.run(tp.MODE_BUMP, date="2036-11-04", window="morning")
    assert code == 0 and s["send_now"] is False
    assert world.calls == []
    assert world.state().rows[s["key"]]["status"] == cp.PENDING


def test_no_free_slot_leaves_the_row_pending(world):
    three_days(world)
    world.free = 0
    code, s = world.run(tp.MODE_EXTRA)
    assert code == 0
    assert s["note"] == tp.NO_FREE_SLOT == (
        "queued; no free Buffer slot, it goes out with the next schedule or "
        "top-up")
    assert world.created() == []
    assert world.state().rows[s["key"]]["status"] == cp.PENDING


def test_dry_run_writes_nothing_and_calls_no_buffer(world):
    three_days(world)
    path = world.state().path
    with open(path, "rb") as f:
        before = f.read()
    lines = []
    code, s = tp.topical_post(PROFILE, PLATFORM, dict(TOPICAL), tp.MODE_BUMP,
                              dry_run=True, now=NOW, out=lines.append)
    assert code == 0
    with open(path, "rb") as f:
        assert f.read() == before
    assert world.calls == []
    assert not os.path.exists(publisher_lock.lock_path(path))
    assert sum("would move" in ln for ln in lines) == 3
    assert any(ln.endswith("would send to Buffer now: yes") for ln in lines)


def test_dry_run_without_a_channel_says_a_real_run_would_refuse(world):
    world.resolved["channel_id"] = ""
    lines = []
    code, _s = tp.topical_post(PROFILE, PLATFORM, dict(TOPICAL),
                               tp.MODE_EXTRA, dry_run=True, now=NOW,
                               out=lines.append)
    assert code == 0
    assert any("a real run would refuse" in ln for ln in lines)
    code, s = world.run(tp.MODE_EXTRA)
    assert code == tp.EXIT_REFUSED and "no Buffer channel" in s["refused"]


def test_refusals_write_nothing(world):
    three_days(world)
    before = copy.deepcopy(world.state().rows)
    world.automations = False
    assert world.run(tp.MODE_EXTRA)[0] == tp.EXIT_REFUSED
    world.automations = True
    assert world.run(tp.MODE_EXTRA, scheduling_busy=lambda: True)[0] == \
        tp.EXIT_REFUSED
    assert world.run("later")[0] == tp.EXIT_REFUSED
    assert world.run(tp.MODE_EXTRA, row=dict(TOPICAL, post_text=" ",
                                             topic="write me"))[0] == \
        tp.EXIT_REFUSED
    code, s = world.run(tp.MODE_EXTRA, row=dict(TOPICAL,
                                                image_path="no/such.png"))
    assert code == tp.EXIT_REFUSED and "image_path does not exist" in \
        s["refused"]
    assert world.state().rows == before and world.calls == []


def test_the_same_post_twice_is_refused(world):
    world.free = 0
    assert world.run(tp.MODE_EXTRA, date="2036-11-04",
                     window="morning")[0] == 0
    code, s = world.run(tp.MODE_EXTRA, date="2036-11-04", window="morning")
    assert code == tp.EXIT_REFUSED and "already in the queue" in s["refused"]


def test_production_gate_runs_before_any_write(world, monkeypatch):
    seen = []

    def gate(slug, context, allow_production=False):
        seen.append(allow_production)
        if not allow_production:
            raise pm.ProductionAccessRefused("declared production")
    monkeypatch.setattr(pm, "check_declared_production", gate)
    before = copy.deepcopy(world.state().rows)
    code, _s = tp.topical_post(PROFILE, "x", dict(TOPICAL), tp.MODE_EXTRA,
                               now=NOW, out=lambda _l: None)
    assert code == tp.EXIT_PRODUCTION_REFUSED and seen == [False]
    assert world.state().rows == before and world.calls == []


# ─── re-dating and top-up leave a topical row alone ──────────────────────────

def test_redate_skips_topical_rows_and_their_slots(world):
    rows = world.queue([post(i, "2036-10-%02d" % (20 + i)) for i in range(3)])
    top = world.queue([dict(TOPICAL, date="2036-11-04", time_window="morning")],
                      topical={"mode": "extra", "at": "x"})[0]
    changes = cp.redate_pending(PROFILE, PLATFORM, 1,
                                start=("2036-11-03", "morning"), now=NOW)
    assert [c["key"] for c in changes] == rows
    st = world.state()
    assert _slot(st.rows[top]) == ("2036-11-04", "morning")
    assert cp.PINNED_KEY not in st.rows[top]["row"]
    assert [_slot(st.rows[k]) for k in rows] == [
        ("2036-11-03", "morning"), ("2036-11-05", "morning"),
        ("2036-11-06", "morning")]


def test_redate_treats_a_failed_topical_rows_slot_as_free(world):
    rows = world.queue([post(0, "2036-10-20")])
    world.queue([dict(TOPICAL, date="2036-11-03", time_window="morning")],
                status=cp.FAILED, topical={"mode": "extra", "at": "x"})
    cp.redate_pending(PROFILE, PLATFORM, 1, start=("2036-11-03", "morning"),
                      now=NOW)
    assert _slot(world.state().rows[rows[0]]) == ("2036-11-03", "morning")


def test_topup_redate_leaves_a_topical_rows_slot_alone(world, monkeypatch):
    world.overlay.update({"approved_boards": ["unused"],
                          "cadence": {"per_day": 1,
                                      "windows": {"1": ["morning"]}},
                          "topup_reserve": 0, "drain": False})
    monkeypatch.setattr(topup.post_drain, "drain_config",
                        lambda cfg: {"enabled": False})
    rows = world.queue([dict(post(i, "2036-11-0%d" % (1 + i)),
                             link="https://site.test/%d" % i)
                        for i in range(3)])    # Nov 1-3; Nov 1 is overdue
    top = world.queue([dict(TOPICAL, date="2036-11-04", time_window="morning",
                            link="https://site.test/t")],
                      topical={"mode": "bump", "at": "x"})[0]
    world.free = 3
    lines = []
    code, s = topup.run(PROFILE, PLATFORM, dry_run=True, now=LATER,
                        fetch=lambda url: (200, "A page"), out=lines.append)
    assert code == 0, lines
    assert s["redated"] == 3
    # 09:00 Mon: Monday's only window (morning) has begun, Tuesday morning
    # is the topical row's, so the re-dated rows take Wed, Thu and Fri.
    assert [(p["key"], p["date"]) for p in s["planned"]] == [
        (top, "2036-11-04"), (rows[0], "2036-11-05"), (rows[1], "2036-11-06")]


# ─── the dashboard ───────────────────────────────────────────────────────────

def test_dashboard_pass_after_a_bump_never_posts_a_row_twice(world):
    a, b, c = three_days(world)
    st = world.state()
    stale = cp.pending_rows(st)        # the job read these before the bump
    world.free = 1
    code, s = world.run(tp.MODE_BUMP)  # sends the new row
    assert code == 0 and len(world.created()) == 1
    st = world.state()
    results, refusal = dashboard._gated_schedule_pass(
        "j", stale, CHAN, st, PROFILE, PLATFORM, world.resolved,
        max_new=10, slot_limit=10)
    assert refusal is None
    assert results == []                # every stale copy was dropped
    assert len(world.created()) == 1
    # A fresh pass sends the rest, once each, under their own keys.
    st = world.state()
    results, refusal = dashboard._gated_schedule_pass(
        "j", cp.pending_rows(st), CHAN, st, PROFILE, PLATFORM, world.resolved,
        max_new=10, slot_limit=10)
    assert sorted(r["key"] for r in results) == sorted([a, b, c])
    assert len(world.created()) == 4
    assert len(world.state().rows) == 4


@pytest.fixture
def client(world):
    dashboard.app.config["TESTING"] = True
    return dashboard.app.test_client()


def _body(**kw):
    body = {"platform": PLATFORM, "mode": "extra", "date": "2036-11-04",
            "window": "morning", "row": dict(TOPICAL)}
    body.update(kw)
    return body


def test_route_preview_then_confirm(client, world, monkeypatch):
    monkeypatch.setattr(tp, "datetime", _FrozenDatetime)
    three_days(world)
    res = client.post("/api/scheduled/%s/topical" % PROFILE,
                      json=_body(dry_run=True))
    assert res.status_code == 200, res.get_json()
    d = res.get_json()
    assert (d["date"], d["time_window"], d["send_now"]) == \
        ("2036-11-04", "morning", True)
    assert world.calls == [] and len(world.state().rows) == 3

    res = client.post("/api/scheduled/%s/topical" % PROFILE, json=_body())
    assert res.status_code == 400
    assert "confirm" in res.get_json()["error"]
    assert len(world.state().rows) == 3

    res = client.post("/api/scheduled/%s/topical" % PROFILE,
                      json=_body(confirm=True))
    assert res.status_code == 200, res.get_json()
    st = world.state()
    assert st.rows[res.get_json()["key"]]["status"] == cp.SCHEDULED
    assert len(world.created()) == 1


def test_route_confirm_must_be_literally_true(client, world, monkeypatch):
    monkeypatch.setattr(tp, "datetime", _FrozenDatetime)
    for confirm in ("true", 1, "yes"):
        res = client.post("/api/scheduled/%s/topical" % PROFILE,
                          json=_body(confirm=confirm))
        assert res.status_code == 400
    assert world.state().rows == {}


def test_route_refusals(client, world, monkeypatch):
    monkeypatch.setattr(tp, "datetime", _FrozenDatetime)
    monkeypatch.setattr(dashboard.pm, "automations_disabled_message",
                        lambda name: "automations off")
    world.automations = False
    res = client.post("/api/scheduled/%s/topical" % PROFILE,
                      json=_body(dry_run=True))
    assert res.status_code == 409
    world.automations = True
    res = client.post("/api/scheduled/%s/topical" % PROFILE,
                      json=_body(mode="sideways", dry_run=True))
    assert res.status_code == 400
    three_days(world)
    res = client.post("/api/scheduled/%s/topical" % PROFILE,
                      json=_body(mode="bump", date="2036-11-03",
                                 window="morning", dry_run=True))
    assert res.status_code == 200
    world.queue([post(9, "2036-11-05", "evening")], status=cp.SCHEDULED,
                due_at="2036-11-06T03:00:00.000Z")
    res = client.post("/api/scheduled/%s/topical" % PROFILE,
                      json=_body(mode="bump", date="2036-11-04",
                                 window="morning", dry_run=True))
    assert res.status_code == 409
    assert res.get_json()["error"] == tp.USE_EXTRA


def test_route_refuses_while_a_scheduling_pass_runs(client, world,
                                                    monkeypatch):
    monkeypatch.setattr(tp, "datetime", _FrozenDatetime)
    dashboard.jobs["busy"] = {"status": "running", "profile": PROFILE,
                              "task_type": "api",
                              "category": "buffer_schedule", "log": []}
    res = client.post("/api/scheduled/%s/topical" % PROFILE,
                      json=_body(confirm=True))
    assert res.status_code == 409
    assert "scheduling pass" in res.get_json()["error"]
    assert world.state().rows == {}


def test_queue_view_carries_the_topical_tag(world):
    world.queue([post(0, "2036-11-04")])
    top = world.queue([dict(TOPICAL, date="2036-11-04", time_window="evening")],
                      topical={"mode": "extra", "at": "x"})[0]
    st = world.state()
    views = {k: dashboard._scheduled_row_view(k, v) for k, v in st.rows.items()}
    assert views[top]["topical"] == {"mode": "extra", "at": "x"}
    assert [v["topical"] for k, v in views.items() if k != top] == [None]


def test_normal_add_post_is_unchanged(client, world):
    """Golden: the add-post form's request stores exactly what it did before
    R13, with no topical marker, and answers the same shape."""
    form = {"platform": PLATFORM, "date": "2036-11-04",
            "time_window": "morning", "post_text": "Plain post.",
            "topic": "", "tags": "#a", "image_path": "",
            "first_comment_link": ""}
    res = client.post("/api/scheduled/%s/rows" % PROFILE, json=form)
    assert res.status_code == 200
    d = res.get_json()
    row = {c: form[c] for c in cp.COLUMNS}
    key = cp.row_key(row, PLATFORM)
    assert d["counts"] == {"accepted": 1, "rejected": 0, "skipped": 0,
                           "read": 1}
    assert d["accepted"] == [{"index": 1, "key": key,
                              "preview": cp.row_preview(row)}]
    entry = world.state().rows[key]
    assert sorted(entry) == ["errors", "first_comment_link", "row", "status",
                             "text", "updated_at"]
    assert entry["row"] == row and entry["status"] == cp.PENDING
    assert world.calls == []


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


# ─── CLI ─────────────────────────────────────────────────────────────────────

def test_cli_dry_run_and_flag_rules(world, monkeypatch, capsys):
    import run_scheduled_posts as rsp
    monkeypatch.setattr(tp, "datetime", _FrozenDatetime)
    three_days(world)
    monkeypatch.setattr(sys, "argv", [
        "run_scheduled_posts.py", "topical-post", "--profile", PROFILE,
        "--platform", PLATFORM, "--bump", "--date", "next",
        "--text", "dry run", "--dry-run"])
    assert rsp.main() == 0
    out = capsys.readouterr().out
    assert out.count("would move") == 3
    assert world.calls == []
    for bad in (["--extra", "--bump", "--text", "t"], ["--extra"],
                ["--extra", "--text", "t", "--text-file", "f"]):
        monkeypatch.setattr(sys, "argv", [
            "run_scheduled_posts.py", "topical-post", "--profile", PROFILE]
            + bad)
        with pytest.raises(SystemExit) as exc:
            rsp.main()
        assert exc.value.code == 2


def test_cli_reads_text_from_a_file(world, monkeypatch, tmp_path, capsys):
    import run_scheduled_posts as rsp
    monkeypatch.setattr(tp, "datetime", _FrozenDatetime)
    f = tmp_path / "post.txt"
    f.write_text("From a file.\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "run_scheduled_posts.py", "topical-post", "--profile", PROFILE,
        "--platform", PLATFORM, "--extra", "--text-file", str(f),
        "--dry-run"])
    assert rsp.main() == 0
    assert "From a file." in capsys.readouterr().out


def test_json_shape_is_serialisable(world):
    three_days(world)
    _code, s = tp.topical_post(PROFILE, PLATFORM, dict(TOPICAL), tp.MODE_BUMP,
                               dry_run=True, now=NOW, out=lambda _l: None)
    json.dumps(s)
