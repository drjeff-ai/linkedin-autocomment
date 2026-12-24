"""R15 (D-048, DEC-099): the content team's posting line in youtube.md.

Google is :class:`TopicalApi` or :class:`NoGoogle`; any socket connect fails
the test. The files in ``fixtures/youtube_posting`` are the real headers.
"""
# ruff: noqa: F811
import os
import socket
import sys
from datetime import date, datetime, timezone

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_plan as yplan  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
from linkedin_automation.youtube_posting import is_trend_item, parse_posting_line  # noqa: E402
from test_youtube_series import (  # noqa: E402,F401
    NOW, PROFILE, NoGoogle, cfg, dates, env, noon, seed, state)
from test_youtube_topical import (  # noqa: E402,F401
    TopicalApi, at, media, moved, queue, scheduled_on_server_for, topical)

FIXTURES = os.path.join(REPO_ROOT, "tests", "fixtures", "youtube_posting")
TODAY = date(2026, 12, 12)          # NOW is Sat Dec 12, 10:00 PT
NEW = "TH-099-topical"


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


def parse(text, today=date(2026, 12, 17)):
    return parse_posting_line("# Heading\n\n%s\n\n## Title\nx\n" % text, today)


@pytest.mark.parametrize("name, mode, days, deadline", [
    ("C-046", "normal", ["2026-12-13"], False),
    ("C-049", "normal", ["2026-12-27"], False),
    ("C-050", "normal", ["2027-01-02"], False),
    ("C-051", "extra", ["2026-12-16", "2026-12-17", "2026-12-18"], False),
    ("C-052", "extra", ["2026-12-19", "2026-12-20", "2026-12-21"], False),
    ("C-053", "extra", ["2026-12-17", "2026-12-18"], False),
    ("C-054", "normal", ["2027-01-04"], False),
])
def test_the_real_headers(name, mode, days, deadline):
    with open(os.path.join(FIXTURES, name + ".md"), encoding="utf-8") as f:
        got = parse_posting_line(f.read(), date(2026, 12, 17))
    assert (got["mode"], got["dates"], got["deadline"]) == (mode, days, deadline)
    assert got["source"].startswith("Posts ")


def test_the_at_the_latest_form_without_post_it():
    got = parse("**Posts Thursday, December 17, 2026.** If it misses Thursday, Friday, "
                "December 18 at the latest.")
    assert got["dates"] == ["2026-12-17", "2026-12-18"]


def test_post_by_is_a_deadline_with_one_date():
    got = parse("**Post by Wednesday, December 16, 2026.** The new version starts turning on.")
    assert got == {"mode": "normal", "dates": ["2026-12-16"], "deadline": True,
                   "source": "Post by Wednesday, December 16, 2026."}


def test_a_missing_year_crosses_the_new_year():
    got = parse("**Posts Thursday, December 31, as the second video that day.** If it "
                "misses Thursday, post it Friday, January 1.")
    assert got["dates"] == ["2026-12-31", "2027-01-01"]
    assert parse("**Posts Monday, January 4**")["dates"] == ["2027-01-04"]


@pytest.mark.parametrize("line", [
    "**Posts Friday, December 17, 2026.**",                       # weekday mismatch
    "**Posts soon.**",
    "**Posts December 17, 2026.**",                               # no weekday
    "**Posts Thursday, December 17 or Friday, December 18.**",    # two dates
    "**Posts Thursday, December 17, not December 18.**",
    "**Posts Thursday, December 17.** If it misses, post it Monday, December 18.",
    "**Posts Thursday, December 17.** If it misses, post it Friday, December 18 or "
    "December 19.",
    "**Posts Thursday, December 17.** If it misses, never after Friday, December 18.",
    "**Posts Thursday, December 17, 2026.** If it misses Thursday, do not post it on "
    "Friday, December 18.",
    "**Posts Thursday, December 17, 2026.** If it misses Thursday, post it Friday, "
    "December 18; after Saturday, December 19, check with the content team first.",
    "**Posts Thursday, December 17, 2026.** If it misses Thursday, check with the team "
    "before you post it after Saturday, December 19.",
])
def test_unreadable_lines_quote_the_sentence(line):
    got = parse(line)
    assert set(got) == {"unreadable"} and got["unreadable"].startswith("Posts ")


@pytest.mark.parametrize("text", [
    "", "Post: a-vertical-post.mp4", "**Replaces the old tip.**",
    "## Description\n**Posts Thursday, December 17, 2026.**",
])
def test_no_posting_line(text):
    assert parse_posting_line(text, TODAY) is None


# ── intake and apply ────────────────────────────────────────────────────────

def folder(env, name, line, title="A Topical Title"):
    path = os.path.join(env["content_root"], name)
    os.makedirs(path, exist_ok=True)
    open(os.path.join(path, name + "-vertical-post.mp4"), "wb").write(b"x")
    with open(os.path.join(path, "youtube.md"), "w", encoding="utf-8") as f:
        f.write("# Heading\n\n%s\n\n## Title\n%s\n\n## Description\nA description.\n\n"
                "## Tags\nhorror\n" % (line, title))


def add(env, line, records=None, holds=None, **kw):
    """Seed the queue (``queue(3)``: Dec 13-15 at noon), drop a folder, intake."""
    seed(queue(3) if records is None else records)
    if holds:
        st = state()
        st[yt.HELD_FIELD] = holds
        yt.save_state(PROFILE, st)
    folder(env, NEW, line, **kw)
    code, _s = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == 0, env["lines"]


def run(env, now=NOW):
    api = TopicalApi(env)
    scheduled_on_server_for(api, [r for r in state()["items"].values() if r.get("video_id")])
    code, summary = ys.apply_priorities(PROFILE, now=now, api=api, out=env["out"])
    assert code == 0, env["lines"]
    return api, summary


def rec():
    return state()["items"][NEW]


def assert_uploaded_at(api, when):
    """Uploaded once, straight to its place: no move of the new video."""
    assert [b["status"]["publishAt"] for _m, b in api.uploads] == [when]
    assert rec()["publish_at"] == when and rec()["posting_applied_at"]
    assert not yt.posting_pending(rec())


def test_normal_takes_its_day_and_pushes_the_queue(env, moved):
    add(env, "**Posts Sunday, December 13, 2026.**")
    assert yt.posting_pending(rec())
    assert yt.assign_dates(state(), cfg(), NOW) == []
    api, summary = run(env)
    assert summary["posting_applied"] == [NEW]
    assert_uploaded_at(api, noon(12, 13))
    assert dates()["TH-001-v1"] == noon(12, 14) and dates()["TH-003-v3"] == noon(12, 16)


def test_normal_takes_its_held_day_and_moves_nothing(env, moved):
    add(env, "**Posts Friday, December 18, 2026** (posting plan).",
        holds={"2026-12-18": "A Topical Title"})
    before = dates()
    api, _s = run(env)
    assert_uploaded_at(api, noon(12, 18))
    assert state()[yt.HELD_FIELD] == {}
    assert {k: v for k, v in dates().items() if k != NEW} == {
        k: v for k, v in before.items() if k != NEW}


@pytest.mark.parametrize("line, expected", [
    ("**Posts Saturday, December 12, 2026.** If it misses, post it Sunday, December 13.",
     noon(12, 12)),                                         # noon today is 2 h out: allowed
    ("**Posts Friday, December 11, 2026.** If it misses, post it Saturday, December 19.",
     noon(12, 19)),
    ("**Posts Saturday, December 12, 2026, as the second video that day.**", at(12, 12, 17)),
    ("**Posts Friday, December 11, 2026, as the second video that day.** If it misses, "
     "post it Sunday, December 13.", at(12, 13, 17)),
])
def test_normal_and_extra_with_fallbacks(env, moved, line, expected):
    add(env, line)
    api, _s = run(env)
    assert_uploaded_at(api, expected)


def test_extra_slot_taken_falls_back(env, moved):
    records = queue(3) + [topical("TH-050-other", at(12, 13, 17), topical={"mode": "extra"})]
    add(env, "**Posts Sunday, December 13, 2026, as the second video that day.** If it "
             "misses, post it Monday, December 14.", records=records)
    state_ = state()
    state_["items"]["TH-050-other"].update(status=yt.UPLOADED, video_id="v050")
    yt.save_state(PROFILE, state_)
    api, _s = run(env)
    assert_uploaded_at(api, at(12, 14, 17))


@pytest.mark.parametrize("holds, expected", [
    ({"2026-12-17": "A Topical Title"}, noon(12, 17)),      # latest free or own held day
    ({"2026-12-17": "Another video"}, noon(12, 16)),        # someone else's hold is skipped
    ({}, noon(12, 17)),
])
def test_deadline_takes_the_latest_free_day(env, moved, holds, expected):
    add(env, "**Post by Thursday, December 17, 2026.**", holds=holds)
    api, _s = run(env)
    assert_uploaded_at(api, expected)
    assert dates()["TH-001-v1"] == noon(12, 13)


def test_deadline_with_no_free_day_is_an_extra_on_the_earliest(env, moved):
    add(env, "**Post by Monday, December 14, 2026.**",
        holds={"2026-12-12": "Another video"})
    api, _s = run(env)
    assert_uploaded_at(api, at(12, 12, 17))
    assert dates()["TH-001-v1"] == noon(12, 13)


@pytest.mark.parametrize("line, message", [
    ("**Posts Thursday, December 10, 2026.** If it misses, post it Friday, December 11.",
     'Posting date passed: "Posts Thursday, December 10, 2026.". Check with the content '
     "team, then use Move\u2026"),
    ("**Post by Friday, December 11, 2026.**",
     'Posting date passed: "Post by Friday, December 11, 2026.". Check with the content '
     "team, then use Move\u2026"),
    ("**Posts Sunday, December 14, 2026.**",
     'Could not read the posting line: "Posts Sunday, December 14, 2026."'),
])
def test_nothing_feasible_or_unreadable_places_nothing_and_holds(env, moved, line, message):
    add(env, line)
    before = dates()
    code, summary = ys.apply_priorities(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and summary["held"] == [(NEW, message)], env["lines"]
    assert dates() == before and yt.posting_pending(rec())
    assert "HELD: %s  %s" % (NEW, message) in yt.attention_lines(state(), cfg(), NOW)
    api = TopicalApi(env)
    yt.schedule(PROFILE, now=NOW, api=api, out=env["out"])
    assert api.uploads == [] and dates()[NEW] is None


def test_a_corrected_line_is_read_again(env, moved):
    add(env, "**Posts Sunday, December 14, 2026.**")
    folder(env, NEW, "**Posts Monday, December 14, 2026.**")
    yt.intake(PROFILE, now=NOW, out=env["out"])
    assert "posting_held" not in rec()
    api, _s = run(env)
    assert_uploaded_at(api, noon(12, 14))


def test_a_date_line_wins(env, moved):
    add(env, "Date: 2026-12-19\n\n**Posts Sunday, December 13, 2026.**")
    assert "posting_line" not in rec() or rec().get("posting_applied_at")
    assert any("Date: line wins" in x for x in env["lines"])
    api, _s = run(env)
    assert [b["status"]["publishAt"] for _m, b in api.uploads] == [noon(12, 19)]
    assert not yt.posting_pending(rec())


def test_applied_once_never_again(env, moved):
    add(env, "**Posts Sunday, December 13, 2026.**")
    run(env)
    st = state()                        # Jeff moves it by hand afterwards
    st["items"][NEW]["publish_at"] = noon(12, 30)
    yt.save_state(PROFILE, st)
    folder(env, NEW, "**Posts Monday, December 14, 2026.**")
    _code, summary = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert summary["posting_lines"] == []
    _api, summary = run(env)
    assert summary["posting_applied"] == [] and dates()[NEW] == noon(12, 30)


def test_a_hand_move_ends_the_posting_line(env, moved):
    add(env, "**Posts Sunday, December 14, 2026.**")        # unreadable: held
    api = TopicalApi(env)
    scheduled_on_server_for(api, [r for r in state()["items"].values() if r.get("video_id")])
    code, _s = ys.move_item(PROFILE, NEW, ys.MODE_EXTRA, date="2026-12-20", now=NOW,
                            api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert not yt.posting_pending(rec()) and "posting_held" not in rec()


def test_a_plan_placement_ends_the_posting_line(env, moved):
    add(env, "**Posts Sunday, December 13, 2026.**")
    plan = env["tmp"] / "plan.json"
    plan.write_text('[{"date": "2026-12-20", "item": "%s"}]' % NEW, encoding="utf-8")
    code, _s = yplan.apply_plan(PROFILE, str(plan), now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0, env["lines"]
    assert not yt.posting_pending(rec()) and dates()[NEW] == noon(12, 20)


@pytest.mark.parametrize("extra", [{}, {"status": "queued", "topical": {"mode": "bump"}}])
def test_already_placed_items_are_marked_and_left_alone(env, moved, extra):
    records = queue(3)
    records[1].update(extra)
    records[1].pop("video_id") if extra else None
    name = records[1]["id"]
    seed(records)
    folder(env, name, "**Posts Saturday, December 19, 2026.**")
    yt.intake(PROFILE, now=NOW, out=env["out"])
    item = state()["items"][name]
    assert item["posting_applied_at"] and not yt.posting_pending(item)
    _code, summary = ys.apply_priorities(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert summary["posting_applied"] == [] and dates()[name] == noon(12, 14)


def test_dry_run_prints_the_placement_and_writes_nothing(env, moved):
    add(env, "**Posts Sunday, December 13, 2026, as the second video that day.**")
    before = state()
    code, _s = ys.apply_priorities(PROFILE, dry_run=True, now=NOW, api=NoGoogle(),
                                   out=env["out"])
    assert code == 0 and state() == before
    assert any("WOULD UPLOAD: %s  publishAt %s" % (NEW, at(12, 13, 17)) in x
               for x in env["lines"]), env["lines"]


# ── trend videos are the day's extra (R16, DEC-101) ─────────────────────────

TREND = "TH-099-trend-05-gemini"


def add_trend(env, line, records=None, holds=None, name=TREND):
    seed(queue(3) if records is None else records)
    if holds:
        st = state()
        st[yt.HELD_FIELD] = holds
        yt.save_state(PROFILE, st)
    folder(env, name, line)
    code, _s = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == 0, env["lines"]


def trec():
    return state()["items"][TREND]


@pytest.mark.parametrize("item_id, expected", [
    ("C-057-trend-05-gemini-agent", True), ("C-1-Trend-x", True),
    ("C-060-trending-tools", False), ("C-061-backtrend", False),
])
def test_is_trend_item(item_id, expected):
    assert is_trend_item(item_id) is expected


def test_a_trend_item_is_the_extra_and_noon_does_not_move(env, moved):
    add_trend(env, "**Posts Sunday, December 13, 2026.**")
    assert trec()["posting_line"]["mode"] == "extra"
    assert trec()["posting_line"]["trend"] is True
    assert any("extra (trend) on 2026-12-13" in x for x in env["lines"])
    before = dates()
    api, _s = run(env)
    assert [b["status"]["publishAt"] for _m, b in api.uploads] == [at(12, 13, 17)]
    assert dates()[TREND] == at(12, 13, 17) and dates()["TH-001-v1"] == noon(12, 13)
    assert {k: v for k, v in dates().items() if k != TREND} == {
        k: v for k, v in before.items() if k != TREND}
    assert any("POSTING LINE extra (trend) 2026-12-13" in x for x in env["lines"])
    env["lines"].clear()
    _code, summary = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert summary["posting_lines"] == []


@pytest.mark.parametrize("day, now", [
    (13, NOW),                                  # 17:00 taken by another video
    (12, datetime(2026, 12, 12, 23, 30, tzinfo=timezone.utc)),  # 15:30 PT: locked
])
def test_a_trend_fallback_is_tried_as_an_extra(env, moved, day, now):
    records = queue(3) + [topical("TH-050-other", at(12, 13, 17), topical={"mode": "extra"})]
    add_trend(env, "**Posts %s, December %d, 2026.** If it misses, post it Monday, "
                   "December 14." % ("Sunday" if day == 13 else "Saturday", day),
              records=records)
    st = state()
    st["items"]["TH-050-other"].update(status=yt.UPLOADED, video_id="v050")
    yt.save_state(PROFILE, st)
    api, _s = run(env, now=now)
    assert [b["status"]["publishAt"] for _m, b in api.uploads] == [at(12, 14, 17)]
    assert dates()["TH-002-v2"] == noon(12, 14)


def test_a_trend_deadline_never_takes_a_free_normal_day(env, moved):
    add_trend(env, "**Post by Thursday, December 17, 2026.**")   # Dec 16, 17 are free
    assert trec()["posting_line"]["deadline"] and trec()["posting_line"]["trend"]
    api, _s = run(env)
    assert [b["status"]["publishAt"] for _m, b in api.uploads] == [at(12, 12, 17)]


def test_a_trend_deadline_with_no_extra_left_is_held(env, moved):
    records = queue(3) + [topical("TH-050-other", at(12, 12, 17), topical={"mode": "extra"})]
    add_trend(env, "**Post by Saturday, December 12, 2026.**", records=records)
    _code, summary = ys.apply_priorities(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert [i for i, _m in summary["held"]] == [TREND] and dates()[TREND] is None


def test_the_same_plain_line_still_bumps_a_video_that_is_no_trend(env, moved):
    add(env, "**Posts Sunday, December 13, 2026.**")
    assert rec()["posting_line"]["mode"] == "normal"
    assert "trend" not in rec()["posting_line"]
    run(env)
    assert dates()[NEW] == noon(12, 13) and dates()["TH-001-v1"] == noon(12, 14)


def test_an_already_placed_trend_item_does_not_move(env, moved):
    records = queue(3) + [topical(TREND, at(12, 20, 17), topical={"mode": "extra"})]
    add_trend(env, "**Posts Sunday, December 13, 2026.**", records=records)
    assert not yt.posting_pending(trec())
    code, summary = ys.apply_priorities(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and summary["posting_applied"] == [], env["lines"]
    assert dates()[TREND] == at(12, 20, 17)


@pytest.mark.parametrize("name, line, day", [
    ("TH-057-trend-05-gemini-agent", "**Posts Sunday, December 20, 2026.**", 20),
    ("TH-058-trend-06-next", "**Posts Monday, December 21, 2026.**", 21),
])
def test_the_c057_and_c058_headers(env, moved, name, line, day):
    add_trend(env, line, name=name)
    api, _s = run(env)
    assert [b["status"]["publishAt"] for _m, b in api.uploads] == [at(12, day, 17)]
    assert dates()["TH-001-v1"] == noon(12, 13)


# ── R20b (D-054, DEC-111): "Post <date>", abbreviations, parentheses ────────

C060 = ("**Post Thu Dec 24, 2026 (as early as possible; the higher limits end "
        "Jan 3).**")


def test_the_c060_line_verbatim():
    got = parse(C060, today=date(2026, 12, 24))
    assert got == {"mode": "normal", "dates": ["2026-12-24"], "deadline": False,
                   "source": C060.strip("*")}


@pytest.mark.parametrize("line", [
    "**Post Thursday, December 24, 2026.**",
    "**Post Thu, Dec. 24, 2026.**",
    "**Post Thu Dec 24, 2026.**",
    "**Post Thursday December 24.**",
    "**Post Thu Dec. 24 (not Fri Dec 25).**",
])
def test_post_dates_in_every_written_form(line):
    got = parse(line, today=date(2026, 12, 24))
    assert got["dates"] == ["2026-12-24"] and got["mode"] == "normal"
    assert got["deadline"] is False


def test_abbreviated_fallbacks():
    got = parse("**Post Thu Dec 24, 2026.** If it misses, post it Fri, Dec. 25.",
                today=date(2026, 12, 24))
    assert got["dates"] == ["2026-12-24", "2026-12-25"]
    assert parse("**Posts Thursday, December 24, 2026.** If it misses, post it "
                 "Sat Dec 26 at the latest.", today=date(2026, 12, 24))["dates"][-1] \
        == "2026-12-26"


def test_a_wrong_weekday_or_an_undated_post_is_unreadable():
    assert set(parse("**Post Fri Dec 24, 2026.**", today=date(2026, 12, 24))) == {"unreadable"}
    assert set(parse("**Post Dec 24, 2026.**", today=date(2026, 12, 24))) == {"unreadable"}
    assert set(parse("**Post Thu Dec 24 or Fri Dec 25.**",
                     today=date(2026, 12, 24))) == {"unreadable"}


@pytest.mark.parametrize("line", [
    "**Posted Dec 24**", "**Postpone Thu Dec 24**", "**Post it soon**",
    "**Post-production notes**", "**Posting Thu Dec 24**",
])
def test_other_words_are_not_a_posting_line(line):
    assert parse(line, today=date(2026, 12, 24)) is None


def test_post_by_stays_a_deadline():
    got = parse("**Post by Thu Dec 24, 2026.**", today=date(2026, 12, 24))
    assert got["deadline"] is True and got["dates"] == ["2026-12-24"]


def test_the_c060_trend_bumps_when_extra_videos_is_off(env, moved):
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["extra_videos"] = False
    seed(queue(3))
    folder(env, "TH-098-trend-c060", C060)
    yt.intake(PROFILE, now=NOW, out=env["out"])
    line = state()["items"]["TH-098-trend-c060"]["posting_line"]
    assert line["dates"] == ["2026-12-24"] and line["trend"] is True
    api, summary = run(env)
    assert summary["posting_applied"] == ["TH-098-trend-c060"]
    assert dates()["TH-098-trend-c060"] == noon(12, 24)
    assert [b["status"]["publishAt"] for _m, b in api.uploads] == [noon(12, 24)]
