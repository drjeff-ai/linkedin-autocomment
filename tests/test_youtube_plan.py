"""R14 (D-047, DEC-097): held days, retired videos, title overrides, the
``Date:`` line, and plan files.

Google is :class:`PlanApi` (records every call and asserts both ledgers were
written first) or :class:`NoGoogle` (fails on any use). Any socket connect
fails the test.
"""
# ruff: noqa: F811
import json
import os
import socket
import sys
from datetime import timedelta

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import dashboard  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_plan as yplan  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
from test_youtube_series import (  # noqa: E402,F401
    NOW, PROFILE, NoGoogle, cfg, dates, env, item, noon, quota_entries, seed,
    spend_today, state, usage_lines)
from test_youtube_topical import (  # noqa: E402,F401
    TopicalApi, at, d, folder, media, mem, moved, queue, scheduled_on_server_for, topical)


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


class PlanApi(TopicalApi):
    """TopicalApi plus the R14 reads and the playlist delete."""

    def video_parts(self, service, ids):
        self._check("videos.list")
        self.calls.append(("videos.list parts", tuple(ids)))
        return {i: {"snippet": dict(self.videos[i]["snippet"]),
                    "status": dict(self.videos[i]["status"])}
                for i in ids if i in self.videos}

    def playlist_item_ids(self, service, playlist_id, page_token=None):
        self._check("playlistItems.list")
        self.calls.append(("playlistItems.list", playlist_id))
        return [("PLI-" + v, v) for v in self.playlists[playlist_id]["items"]], None

    def delete_playlist_item(self, service, entry):
        self._check("playlistItems.delete")
        self.calls.append(("playlistItems.delete", entry))
        for p in self.playlists.values():
            if entry[len("PLI-"):] in p["items"]:
                p["items"].remove(entry[len("PLI-"):])


def server(api, records=None):
    scheduled_on_server_for(api, records if records is not None
                            else state()["items"].values())
    return api


def hold_days(**days):
    st = state()
    st[yt.HELD_FIELD] = {k: v for k, v in days.items()}
    yt.save_state(PROFILE, st)


def held():
    return state().get(yt.HELD_FIELD) or {}


def writes(api):
    return [c for c in api.calls if isinstance(c, tuple)
            and c[0] in ("videos.update", "playlistItems.delete", "playlists.insert",
                         "playlistItems.insert")]


# ── 1. held days ────────────────────────────────────────────────────────────

def test_assign_dates_never_uses_a_held_day(env):
    st = mem([item("TH-001-a", noon(12, 13)), topical("TH-002-b"), topical("TH-003-c")])
    st[yt.HELD_FIELD] = {"2026-12-14": "coming"}
    assigned = yt.assign_dates(st, cfg(), NOW)
    assert assigned == [("TH-002-b", noon(12, 12)), ("TH-003-c", noon(12, 15))]


def test_assign_dates_control_without_the_hold_uses_the_day(env):
    st = mem([item("TH-001-a", noon(12, 13)), topical("TH-002-b"), topical("TH-003-c")])
    assert [a for _i, a in yt.assign_dates(st, cfg(), NOW)] == [noon(12, 12), noon(12, 14)]


def test_a_bump_cascade_steps_over_a_held_day_and_never_ends_on_it(env):
    st = mem(queue(3) + [topical()])           # v1..v3 on Dec 13, 14, 15
    st[yt.HELD_FIELD] = {"2026-12-16": "coming"}
    moves, target = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 13), NOW)
    assert target == noon(12, 13)
    assert moves == [("TH-001-v1", noon(12, 13), noon(12, 14)),
                     ("TH-002-v2", noon(12, 14), noon(12, 15)),
                     ("TH-003-v3", noon(12, 15), noon(12, 17))]


def test_a_cascade_into_a_held_day_jumps_it_even_mid_chain(env):
    st = mem([item("TH-001-v1", noon(12, 13)), item("TH-002-v2", noon(12, 15)), topical()])
    st[yt.HELD_FIELD] = {"2026-12-14": "coming"}
    moves, _t = ys.plan_bump(st, cfg(), "TH-099-topical", d(12, 13), NOW)
    # v1 jumps the held 14th onto the 15th, so v2 moves on too
    assert moves == [("TH-001-v1", noon(12, 13), noon(12, 15)),
                     ("TH-002-v2", noon(12, 15), noon(12, 16))]


def test_bump_next_skips_a_held_day(env):
    st = mem(queue(2, first_day=13) + [topical()])
    st[yt.HELD_FIELD] = {"2026-12-12": "today is held"}
    _m, target = ys.plan_bump(st, cfg(), "TH-099-topical", ys.NEXT, NOW)
    assert target == noon(12, 13)
    del st[yt.HELD_FIELD]
    _m, target = ys.plan_bump(st, cfg(), "TH-099-topical", ys.NEXT, NOW)
    assert target == noon(12, 12)


def test_an_explicit_move_onto_a_held_day_is_allowed_and_clears_the_hold(env, moved):
    seed(queue(3) + [item("TH-050-up", noon(12, 20))])
    hold_days(**{"2026-12-14": "coming", "2026-12-18": "other"})
    api = server(PlanApi(env))
    code, summary = ys.move_item(PROFILE, "TH-050-up", ys.MODE_BUMP, date="2026-12-18",
                                 now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert summary["moves"] == [["TH-050-up", noon(12, 20), noon(12, 18)]]   # nothing else
    assert dates()["TH-050-up"] == noon(12, 18)
    assert held() == {"2026-12-14": "coming"}
    assert any("HOLD CLEARED: 2026-12-18" in x for x in env["lines"])


def test_an_extra_on_a_held_day_keeps_the_hold(env, moved):
    seed(queue(3) + [item("TH-050-up", noon(12, 20))])
    hold_days(**{"2026-12-18": "coming"})
    api = server(PlanApi(env))
    code, _s = ys.move_item(PROFILE, "TH-050-up", ys.MODE_EXTRA, date="2026-12-18",
                            now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert dates()["TH-050-up"] == at(12, 18, 17) and held() == {"2026-12-18": "coming"}


def test_replan_never_deals_out_a_held_day(env):
    # An item that somehow sits on a held day stays put; the others reorder
    # over their own slots.
    st = mem([item("TH-003-c", noon(12, 13)), item("TH-001-a", noon(12, 14)),
              item("TH-002-b", noon(12, 15))])
    st[yt.HELD_FIELD] = {"2026-12-13": "coming"}
    moves = ys.plan_replan(st, cfg(), NOW)
    assert moves == []          # a and b are already in order over the 14th and 15th
    del st[yt.HELD_FIELD]
    assert [m[0] for m in ys.plan_replan(st, cfg(), NOW)] == ["TH-001-a", "TH-002-b",
                                                              "TH-003-c"]


def test_hold_and_unhold(env):
    seed(queue(2))
    code, _s = yplan.hold(PROFILE, "2026-12-20", "A Coming Video", now=NOW, out=env["out"])
    assert code == 0 and held() == {"2026-12-20": "A Coming Video"}
    code, s = yplan.hold(PROFILE, "2026-12-13", "x", now=NOW, out=env["out"])
    assert code == yt.EXIT_REFUSED and "TH-001-v1 already publishes" in s["refused"]
    code, s = yplan.hold(PROFILE, "2026-12-12", "x", now=NOW + timedelta(hours=1),
                         out=env["out"])
    assert code == yt.EXIT_REFUSED and "under 2 hours" in s["refused"]
    code, s = yplan.hold(PROFILE, "2026-12-21", "  ", now=NOW, out=env["out"])
    assert code == yt.EXIT_REFUSED and "label" in s["refused"]
    code, _s = yplan.unhold(PROFILE, "2026-12-20", now=NOW, out=env["out"])
    assert code == 0 and held() == {}
    code, s = yplan.unhold(PROFILE, "2026-12-20", now=NOW, out=env["out"])
    assert code == yt.EXIT_REFUSED and "not held" in s["refused"]


def test_needs_attention_shows_a_held_day_from_two_days_before(env):
    st = mem(queue(1))
    st[yt.HELD_FIELD] = {"2026-12-14": "What Is an AI Agent?", "2026-12-15": "Later"}
    lines = yt.attention_lines(st, cfg(), NOW)       # Dec 12
    assert lines == ['Held for "What Is an AI Agent?": no video yet '
                     '(Mon 2026-12-14 12:00 PST)']
    lines = yt.attention_lines(st, cfg(), NOW + timedelta(days=1))
    assert len(lines) == 2 and 'Held for "Later": no video yet' in lines[1]


def test_held_days_reach_the_view_the_calendar_and_status(env):
    seed(queue(1))
    hold_days(**{"2026-12-14": "Coming"})
    view = yt.publishing_view(PROFILE, now=NOW)
    assert view["held"][0]["date"] == "2026-12-14"
    assert view["attention"] == ['Held for "Coming": no video yet (Mon 2026-12-14 12:00 PST)']
    cal = [c for c in yt.calendar_items(PROFILE, now=NOW) if c["state"] == "held"]
    assert cal == [dict(cal[0], day="2026-12-14", group="held", title='Held for "Coming"')]
    lines = []
    yt.status(PROFILE, now=NOW, out=lines.append)
    assert any("held" in x and "Coming" in x and "2026-12-14" in x for x in lines)
    # the summary still names today's quota day, not the last held day
    spend_today(123)
    lines = []
    yt.status(PROFILE, now=NOW, out=lines.append)
    assert "quota 123 of 10000 on 2026-12-12 (Pacific)" in lines[-1], lines[-1]
    template = open(os.path.join(REPO_ROOT, "linkedin_automation", "templates",
                                 "dashboard.html"), encoding="utf-8").read()
    assert "(d.attention || []).forEach" in template


# ── 2. retire ───────────────────────────────────────────────────────────────

def retire_setup(env):
    recs = [item("TH-001-tos-1", noon(12, 13), series_key="tos", part=1),
            item("TH-002-tos-2", noon(12, 14), series_key="tos", part=2),
            item("TH-003-tos-3", noon(12, 15), series_key="tos", part=3)]
    st = seed(recs)
    st["playlists"] = {"tos": {"playlist_id": "PL1", "title": "TOS"}}
    yt.save_state(PROFILE, st)
    api = server(PlanApi(env))
    api.playlists["PL1"] = {"title": "TOS", "items": ["v001", "v002", "v003"]}
    return api


def test_retire_sets_private_with_no_publish_time_and_leaves_the_playlist(env):
    api = retire_setup(env)
    code, summary = yplan.retire(PROFILE, "TH-002-tos-2", now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    (part, vid, body), = api.updates
    assert (part, vid) == ("status", "v002")
    assert body["privacyStatus"] == "private" and "publishAt" not in body
    # every other writable field as read; no read-only one sent
    assert body["license"] == "youtube" and body["embeddable"] is True
    assert "madeForKids" not in body and "uploadStatus" not in body
    assert api.playlists["PL1"]["items"] == ["v001", "v003"]
    rec = state()["items"]["TH-002-tos-2"]
    assert rec["status"] == yt.RETIRED and rec["video_id"] == "v002"
    assert rec["publish_at"] is None and rec["retired"]["publish_at_was"] == noon(12, 14)
    assert rec["retired"]["playlist_removed"] is True
    assert sum(e["units"] for e in quota_entries()) == 1 + 1 + 50 + 1 + 50
    assert [c for c in api.calls if c == "delete"] == []     # never videos.delete
    assert not any("delete" in str(c) and "playlistItems" not in str(c) for c in api.calls)


def test_retire_refuses_a_public_item_in_state_and_on_youtube(env):
    api = retire_setup(env)
    st = state()
    st["items"]["TH-001-tos-1"]["publish_at"] = noon(12, 11)     # went live yesterday
    yt.save_state(PROFILE, st)
    code, s = yplan.retire(PROFILE, "TH-001-tos-1", now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "already public" in s["refused"]
    api.videos["v003"]["status"]["privacyStatus"] = "public"      # Studio made it public
    code, s = yplan.retire(PROFILE, "TH-003-tos-3", now=NOW, api=api, out=env["out"])
    assert code == yt.EXIT_REFUSED and "public on YouTube" in s["refused"]
    assert api.updates == [] and state()["items"]["TH-003-tos-3"]["status"] == yt.UPLOADED


def test_retire_dry_run_calls_nothing(env):
    retire_setup(env)
    before = open(yt.state_path(PROFILE), "rb").read()
    code, _s = yplan.retire(PROFILE, "TH-002-tos-2", dry_run=True, now=NOW, api=NoGoogle(),
                            out=env["out"])
    assert code == 0 and open(yt.state_path(PROFILE), "rb").read() == before
    assert any("WOULD RETIRE: TH-002-tos-2" in x for x in env["lines"])


def retired_state(env, media_path=None):
    recs = queue(3) + [item("TH-010-old", None, status=yt.RETIRED, video_id="v010",
                            series_key="tos", part=2,
                            description="See [LINK PART 1].",
                            pinned_comment="Part one: [LINK PART 1]",
                            retired={"at": yt.utc_z(NOW), "publish_at_was": noon(12, 20)}),
                       item("TH-011-tos-1", noon(12, 21), series_key="tos", part=1)]
    recs[-2]["video_id"] = "v010"
    return seed(recs)


def test_a_retired_item_is_skipped_everywhere(env, moved):
    retired_state(env)
    api = server(PlanApi(env))
    # schedule never dates or uploads it
    assert all(i != "TH-010-old" for i, _a in yt.assign_dates(state(), cfg(), NOW))
    code, _s = yt.schedule(PROFILE, now=NOW, api=api, out=env["out"])
    assert api.uploads == [] and state()["items"]["TH-010-old"]["publish_at"] is None
    # moves refuse it
    code, s = ys.move_item(PROFILE, "TH-010-old", ys.MODE_BUMP, date="2026-12-25",
                           now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "retired" in s["refused"]
    with pytest.raises(yt.YouTubeRefused, match="retired"):
        ys.check_moves(state(), [("TH-010-old", noon(12, 25))], NOW)
    # replan, links, playlists, pinned drafts and the Studio checklist leave it out
    assert all(m[0] != "TH-010-old" for m in ys.plan_replan(state(), cfg(), NOW))
    code, s = ys.fill_links(PROFILE, now=NOW, api=api, out=env["out"])
    assert "TH-010-old" not in s["filled"] + s["state_only"]
    assert state()["items"]["TH-010-old"]["description"] == "See [LINK PART 1]."
    assert all("TH-010-old" not in [r["id"] for r in m] for _k, _t, m in
               ys.series_plan(state(), cfg()))
    assert "tos" not in yt.link_targets(state()) or 2 not in yt.link_targets(state())["tos"]
    assert ys.pinned_candidates(state(), {}, NOW + timedelta(days=30)) == [] or all(
        r["id"] != "TH-010-old" for r in ys.pinned_candidates(
            state(), ys.load_youtube_store(PROFILE), NOW + timedelta(days=30)))
    assert all(r["item_id"] != "TH-010-old"
               for r in ys.studio_checklist(PROFILE)["related"])
    assert all(c["key"] != "TH-010-old" for c in yt.calendar_items(PROFILE, now=NOW))
    assert yt.thumbnail_candidates(state(), cfg()) == [] or all(
        i != "TH-010-old" for i, _p in yt.thumbnail_candidates(state(), cfg()))


def test_pinned_candidates_control_a_live_item_with_pinned_text_is_a_candidate(env):
    st = mem([item("TH-010-old", noon(12, 1), pinned_comment="hi")])
    store = ys.load_youtube_store(PROFILE)
    assert [r["id"] for r in ys.pinned_candidates(st, store, NOW)] == ["TH-010-old"]
    st["items"]["TH-010-old"]["status"] = yt.RETIRED
    assert ys.pinned_candidates(st, store, NOW) == []


def test_an_import_never_revives_a_retired_item(env):
    existing = item("TH-010-old", None, status=yt.RETIRED, video_id="v010")
    existing["video_id"] = "v010"
    for status in (yt.UPLOADED, yt.QUEUED, yt.ATTEMPTING):
        incoming = item("TH-010-old", noon(12, 30), status=status, video_id="v010")
        action, rec, _n = yt.merge_item(existing, incoming, NOW)
        assert action == "unchanged" and rec is existing
        assert rec["status"] == yt.RETIRED and rec["publish_at"] is None
    # control: the same record not retired is updated
    live = dict(existing, status=yt.QUEUED)
    action, rec, _n = yt.merge_item(live, item("TH-010-old", noon(12, 30), video_id="v010"),
                                    NOW)
    assert action == "updated" and rec["status"] == yt.UPLOADED


def test_intake_treats_a_retired_folder_as_known(env):
    seed([item("TH-070-good", None, status=yt.RETIRED, video_id="v070")])
    st = state()
    st["items"]["TH-070-good"]["video_id"] = "v070"
    yt.save_state(PROFILE, st)
    folder(env, "TH-070-good", "Date: 2026-12-20")
    code, s = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == 0 and s["new"] == [] and s["known"] == ["TH-070-good"]
    rec = state()["items"]["TH-070-good"]
    assert rec["status"] == yt.RETIRED and "date" not in rec


# ── 3. titles ───────────────────────────────────────────────────────────────

def titled_server(env):
    seed([item("TH-001-a", noon(12, 20))])
    api = server(PlanApi(env))
    api.videos["v001"]["snippet"].update(defaultLanguage="en", tags=["one", "two"],
                                         description="Filled https://youtu.be/x")
    return api


def test_title_reads_first_and_changes_only_the_title(env):
    api = titled_server(env)
    before = dict(api.videos["v001"]["snippet"])
    title = "  Exactly  This,  Verbatim? #shorts"
    code, s = yplan.set_title(PROFILE, "TH-001-a", title, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert api.calls.index(("videos.list parts", ("v001",))) < api.calls.index(
        ("videos.update", "snippet", "v001"))
    (_p, _v, sent), = api.updates
    assert sent["title"] == title                       # no trim, no rewrite
    assert {k: v for k, v in sent.items() if k != "title"} == \
        {k: v for k, v in before.items() if k != "title"}
    rec = state()["items"]["TH-001-a"]
    assert rec["title"] == title and rec[yt.TITLE_OVERRIDE] == title
    assert rec["description"] == "Description of TH-001-a."   # state text untouched
    assert sum(e["units"] for e in quota_entries()) == 1 + 1 + 50


def test_title_refuses_over_100_characters_and_empty(env):
    titled_server(env)
    code, s = yplan.set_title(PROFILE, "TH-001-a", "x" * 101, now=NOW, api=NoGoogle(),
                              out=env["out"])
    assert code == yt.EXIT_REFUSED and "101 characters" in s["refused"]
    code, _s = yplan.set_title(PROFILE, "TH-001-a", "x" * 100, dry_run=True, now=NOW,
                               api=NoGoogle(), out=env["out"])
    assert code == 0
    code, s = yplan.set_title(PROFILE, "TH-001-a", "", now=NOW, api=NoGoogle(),
                              out=env["out"])
    assert code == yt.EXIT_REFUSED


def test_the_title_override_survives_intake_import_and_every_view(env):
    titled_server(env)
    yplan.set_title(PROFILE, "TH-001-a", "New Title #shorts", now=NOW,
                    api=server(PlanApi(env)), out=env["out"])
    folder(env, "TH-001-a", "")                       # its youtube.md says "A Topical Title"
    yt.intake(PROFILE, now=NOW, out=env["out"])
    assert state()["items"]["TH-001-a"]["title"] == "New Title #shorts"
    existing = state()["items"]["TH-001-a"]
    incoming = dict(existing, title="Old VP title", video_id="v001")
    _a, merged, _n = yt.merge_item(existing, incoming, NOW)
    assert merged["title"] == "New Title #shorts"
    assert yt.build_upload_body(dict(existing, title="stale"), cfg())["snippet"]["title"] \
        == "New Title #shorts"
    assert yt.publishing_view(PROFILE, now=NOW)["items"][0]["title"] == "New Title #shorts"
    assert yt.calendar_items(PROFILE, now=NOW)[0]["title"] == "New Title #shorts"


# ── 4. the Date: line ───────────────────────────────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ("Date: 2026-12-20\n## Title\nx", ("2026-12-20", None)),
    ("  date:   2026-12-20  \n## Title", ("2026-12-20", None)),
    ("## Title\nDate: 2026-12-20", (None, None)),          # below the first ## does not count
    ("nothing", (None, None)),
])
def test_date_line_parses(text, expected):
    assert yt.parse_date_line(text) == expected


@pytest.mark.parametrize("value", ["2026-13-01", "Dec 20", "2026-2-1", "2026-02-30"])
def test_a_bad_date_line_is_an_error(value):
    day, reason = yt.parse_date_line("Date: %s\n## Title" % value)
    assert day is None and reason.startswith("bad Date line")
    assert "Date line" in yt.plain_skip_reason(reason)


def test_date_wins_over_priority_and_says_so(env):
    folder(env, "TH-070-both", "Priority: next\nDate: 2026-12-20")
    code, _s = yt.intake(PROFILE, now=NOW, out=env["out"])
    rec = state()["items"]["TH-070-both"]
    assert rec["date"] == "2026-12-20" and "priority" not in rec
    assert not yt.priority_pending(rec) and yt.date_pending(rec)
    assert any("NOTE: TH-070-both  Date: 2026-12-20 wins over Priority: next" in x
               for x in env["lines"])


def test_a_known_queued_item_picks_up_a_date_line_once(env):
    seed([topical("TH-070-late", source_folder="x")])
    folder(env, "TH-070-late", "Date: 2026-12-20")
    yt.intake(PROFILE, now=NOW, out=env["out"])
    assert state()["items"]["TH-070-late"]["date"] == "2026-12-20"


def date_item(env, media_path, day):
    return topical("TH-099-topical", media_path=media_path, date=day)


def test_date_is_a_bump_onto_that_day_applied_once(env, moved, media):
    seed(queue(3) + [date_item(env, media, "2026-12-14")])
    api = server(PlanApi(env))
    code, s = ys.apply_priorities(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0 and s["dates_applied"] == ["TH-099-topical"], env["lines"]
    assert dates() == {"TH-001-v1": noon(12, 13), "TH-099-topical": noon(12, 14),
                       "TH-002-v2": noon(12, 15), "TH-003-v3": noon(12, 16)}
    rec = state()["items"]["TH-099-topical"]
    assert rec["status"] == yt.UPLOADED and rec["date_applied_at"] == yt.utc_z(NOW)
    code, s = ys.apply_priorities(PROFILE, now=NOW + timedelta(days=1), api=NoGoogle(),
                                  out=env["out"])
    assert code == 0 and s["dates_applied"] == [] and s["held"] == []


def test_date_onto_a_held_day_moves_nothing_else_and_clears_it(env, moved, media):
    seed(queue(3) + [date_item(env, media, "2026-12-17")])
    hold_days(**{"2026-12-17": "for this one"})
    api = server(PlanApi(env))
    code, s = ys.apply_priorities(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert writes(api) == []                           # no other video moved
    assert dates()["TH-099-topical"] == noon(12, 17) and held() == {}


def test_a_past_date_is_held_shown_and_never_uploaded(env, moved, media):
    seed(queue(2) + [date_item(env, media, "2026-12-11")])   # yesterday
    code, s = ys.apply_priorities(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and [h[0] for h in s["held"]] == ["TH-099-topical"]
    assert any(x.startswith("  HELD: TH-099-topical  Date: 2026-12-11") for x in env["lines"])
    rec = state()["items"]["TH-099-topical"]
    assert yt.date_pending(rec) and "past or under 2 hours" in rec["date_held"]
    assert any(x.startswith("HELD: TH-099-topical") for x in
               yt.attention_lines(state(), cfg(), NOW))
    assert yt.assign_dates(state(), cfg(), NOW) == []
    api = PlanApi(env)
    yt.schedule(PROFILE, now=NOW, api=api, out=env["out"])
    assert api.uploads == []


# ── 5. plan files ───────────────────────────────────────────────────────────

def plan_setup(env, tmp_path):
    """Six videos Dec 13-18; TH-003 is retired and its day held; the rest
    move a day later; Dec 13 is held; two titles change."""
    recs = [item("TH-%03d-tos-%d" % (n, n), noon(12, 12 + n), series_key="tos", part=n)
            for n in range(1, 7)]
    st = seed(recs)
    st["playlists"] = {"tos": {"playlist_id": "PL1", "title": "TOS"}}
    yt.save_state(PROFILE, st)
    api = server(PlanApi(env))
    api.playlists["PL1"] = {"title": "TOS", "items": ["v%03d" % n for n in range(1, 7)]}
    plan = [{"date": "2026-12-13", "hold_label": "Coming A"},
            {"date": "2026-12-14", "item": "TH-001-tos-1"},
            {"date": "2026-12-15", "item": "TH-002-tos-2"},
            {"date": "2026-12-16", "hold_label": "New part 3"},
            {"date": "2026-12-17", "item": "TH-004-tos-4"},
            {"date": "2026-12-18", "item": "TH-005-tos-5"},
            {"date": "2026-12-19", "item": "TH-006-tos-6"},
            {"retire": ["TH-003-tos-3"]},
            {"titles": {"TH-001-tos-1": "First New #shorts",
                        "TH-005-tos-5": "Fifth New #shorts"}}]
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    return api, str(path)


def test_apply_plan_order_retire_moves_holds_titles(env, tmp_path):
    api, path = plan_setup(env, tmp_path)
    code, s = yplan.apply_plan(PROFILE, path, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    w = writes(api)
    retire_at = w.index(("videos.update", "status", "v003"))
    moves = [c for c in w if c[1] == "status" and c[2] != "v003"]
    titles = [c for c in w if c[1] == "snippet"]
    assert retire_at == 0 and w[1] == ("playlistItems.delete", "PLI-v003")
    assert [c[2] for c in moves] == ["v006", "v005", "v004", "v002", "v001"]  # latest first
    assert w.index(moves[-1]) < w.index(titles[0])
    assert [c[2] for c in titles] == ["v001", "v005"]
    assert dates() == {"TH-001-tos-1": noon(12, 14), "TH-002-tos-2": noon(12, 15),
                       "TH-003-tos-3": None, "TH-004-tos-4": noon(12, 17),
                       "TH-005-tos-5": noon(12, 18), "TH-006-tos-6": noon(12, 19)}
    assert held() == {"2026-12-13": "Coming A", "2026-12-16": "New part 3"}
    assert state()["items"]["TH-005-tos-5"][yt.TITLE_OVERRIDE] == "Fifth New #shorts"
    assert api.videos["v001"]["snippet"]["title"] == "First New #shorts"
    out = "\n".join(env["lines"])
    assert out.index("1. retire") < out.index("2. moves") < out.index("3. holds") \
        < out.index("4. titles")
    spent = sum(e["units"] for e in quota_entries())
    assert spent == s["units"] == 1 + (1 + 50 + 1 + 50) + (1 + 5 * 50) + 2 * (1 + 50)
    # a rerun has nothing left to do and calls nothing
    code, s = yplan.apply_plan(PROFILE, path, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and s["units"] == 0 and s["moves"] == [] and s["titles"] == []


def test_apply_plan_over_budget_refuses_before_any_call(env, tmp_path):
    api, path = plan_setup(env, tmp_path)
    spend_today(9700)                   # 300 left with the reserve; the plan needs 456
    before = open(yt.state_path(PROFILE), "rb").read()
    code, s = yplan.apply_plan(PROFILE, path, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "nothing was changed" in s["refused"]
    assert open(yt.state_path(PROFILE), "rb").read() == before
    assert usage_lines(env) == []


def test_apply_plan_may_use_the_comment_reserve(env, tmp_path):
    api, path = plan_setup(env, tmp_path)
    spend_today(9000)                   # 1,000 left, all of it inside the reserve
    code, _s = yplan.apply_plan(PROFILE, path, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]


def test_apply_plan_dry_run_lists_everything_and_changes_nothing(env, tmp_path):
    _api, path = plan_setup(env, tmp_path)
    before = open(yt.state_path(PROFILE), "rb").read()
    code, s = yplan.apply_plan(PROFILE, path, dry_run=True, now=NOW, api=NoGoogle(),
                               out=env["out"])
    assert code == 0, env["lines"]
    assert open(yt.state_path(PROFILE), "rb").read() == before
    assert quota_entries() == [] and usage_lines(env) == []
    out = "\n".join(env["lines"])
    assert "WOULD RETIRE: TH-003-tos-3" in out
    assert out.count("WOULD MOVE:") == 5 and out.count("WOULD HOLD:") == 2
    assert out.count("WOULD TITLE:") == 2
    assert "retire 1, move 5 (0 already in place), hold 2, title 2; 456 quota units" in out


@pytest.mark.parametrize("entry,match", [
    ({"date": "2026-12-14", "item": "TH-404-nope"}, "no item TH-404-nope"),
    ({"date": "2026-12-11", "item": "TH-001-tos-1"}, "past or under 2 hours"),
    ({"date": "2026-12-14", "item": "TH-001-tos-1", "x": 1}, "plan entry"),
])
def test_apply_plan_refuses_a_bad_entry_before_any_call(env, tmp_path, entry, match):
    _api, path = plan_setup(env, tmp_path)
    plan = json.load(open(path, encoding="utf-8"))
    plan = [e for e in plan if e.get("item") != "TH-001-tos-1"] + [entry]
    open(path, "w", encoding="utf-8").write(json.dumps(plan))
    code, s = yplan.apply_plan(PROFILE, path, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and match in s["refused"], s


def test_apply_plan_refuses_a_hold_on_a_day_a_video_keeps(env, tmp_path):
    _api, path = plan_setup(env, tmp_path)
    plan = json.load(open(path, encoding="utf-8"))
    plan = [e for e in plan if e.get("item") != "TH-006-tos-6"]
    plan.append({"date": "2026-12-20", "hold_label": "x"})
    st = state()
    st["items"]["TH-006-tos-6"]["publish_at"] = noon(12, 20)
    yt.save_state(PROFILE, st)
    open(path, "w", encoding="utf-8").write(json.dumps(plan))
    code, s = yplan.apply_plan(PROFILE, path, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "would still publish on held day" in s["refused"]


# ── 6. the CLI ──────────────────────────────────────────────────────────────

def test_cli_has_the_r14_commands(env, monkeypatch, tmp_path):
    import run_scheduled_posts as rsp
    seen = []
    monkeypatch.setattr(yplan, "hold", lambda *a, **k: (seen.append(("hold", a)) or (0, {})))
    monkeypatch.setattr(yplan, "apply_plan",
                        lambda *a, **k: (seen.append(("plan", a, k["dry_run"])) or (0, {})))
    monkeypatch.setattr(sys, "argv", ["x", "youtube-hold", "--profile", PROFILE,
                                      "--date", "2026-12-20", "--label", "Coming"])
    assert rsp.main() == 0
    monkeypatch.setattr(sys, "argv", ["x", "youtube-apply-plan", "--profile", PROFILE,
                                      "--plan", "p.json", "--dry-run"])
    assert rsp.main() == 0
    assert seen == [("hold", (PROFILE, "2026-12-20", "Coming")),
                    ("plan", (PROFILE, "p.json"), True)]
    monkeypatch.setattr(sys, "argv", ["x", "youtube-hold", "--profile", PROFILE,
                                      "--label", "Coming"])
    with pytest.raises(SystemExit):
        rsp.main()


def test_dashboard_publishing_view_carries_held_and_attention(env):
    seed(queue(1))
    hold_days(**{"2026-12-14": "Soon"})
    dashboard.app.config["TESTING"] = True
    client = dashboard.app.test_client()
    real = yt.publishing_view
    try:
        yt.publishing_view = lambda p, now=None: real(p, now=NOW)
        r = client.get("/api/youtube/%s/publishing" % PROFILE)
    finally:
        yt.publishing_view = real
    body = r.get_json()
    assert body["held"][0]["label"] == "Soon"
    assert body["attention"][0].startswith('Held for "Soon"')
