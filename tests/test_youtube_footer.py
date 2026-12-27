"""R21 (D-057, DEC-114): the ``description_footer`` key, the footer on upload,
the ``youtube-footer`` backfill, and its interplay with the link guard.

Google is mocked (``PlanApi`` records every call and asserts both ledgers were
written first) and any socket connect fails the test.
"""
# ruff: noqa: F811
import copy
import os
import socket
import sys
from datetime import timedelta

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_plan as yplan  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
from test_youtube_plan import PlanApi, server  # noqa: E402,F401
from test_youtube_series import (  # noqa: E402,F401
    NOW, PROFILE, NoGoogle, cfg, env, item, noon, quota_entries, seed, set_overlay,
    spend_today, state)
from test_youtube_topical import TopicalApi, topical  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


FOOTER_CFG = {
    "lines": ["Look it up: {page}",
              "Free report, 107 tests of crypto strategies: https://blockchainotter.com/report",
              "Research and education only, not financial advice."],
    "page_line": 0,
    "page_default": "https://blockchainotter.com/look-it-up",
    "pages": {"CO-004": "https://blockchainotter.com/does-buying-the-dip-work",
              "co-005": "https://blockchainotter.com/if-you-bought-bitcoin"},
}


def with_footer_cfg(env, **over):
    f = copy.deepcopy(FOOTER_CFG)
    f.update(over)
    set_overlay(env, description_footer=f)
    return f


def footer_of(item_id):
    return yt.footer_for(item_id, cfg())


# ── 1. the key ──────────────────────────────────────────────────────────────

def test_no_key_means_no_footer(env):
    assert cfg().description_footer is None
    assert yt.footer_for("TH-001-a", cfg()) is None


def test_footer_text_with_a_page_and_with_the_default(env):
    with_footer_cfg(env)
    assert footer_of("CO-004-does-it-work") == (
        "Look it up: https://blockchainotter.com/does-buying-the-dip-work\n"
        "Free report, 107 tests of crypto strategies: https://blockchainotter.com/report\n"
        "Research and education only, not financial advice.")
    # Keys are case-insensitive; the prefix is the XX-NNN part of the id.
    assert footer_of("CO-005").splitlines()[0].endswith("/if-you-bought-bitcoin")
    assert footer_of("CO-006-no-page").splitlines()[0] == \
        "Look it up: https://blockchainotter.com/look-it-up"
    # An imported id has no XX-NNN prefix: the default page.
    assert footer_of("bco-eg-004").splitlines()[0] == \
        "Look it up: https://blockchainotter.com/look-it-up"
    # CO-0041 is not CO-004.
    assert footer_of("CO-0041-x").splitlines()[0].endswith("/look-it-up")


def test_the_other_lines_are_never_touched_by_the_page_substitution(env):
    with_footer_cfg(env)
    assert footer_of("CO-004-x").splitlines()[1:] == FOOTER_CFG["lines"][1:]


@pytest.mark.parametrize("change, message", [
    ({"lines": []}, "non-empty list"),
    ({"lines": "one line"}, "non-empty list"),
    ({"lines": ["Look it up: {page}", ""]}, "non-empty string"),
    ({"lines": ["Look it up: {page}", "again {page}", "x"]}, "nowhere else"),
    ({"lines": ["no placeholder", "b", "c"]}, "must be in lines[0]"),
    ({"lines": ["{page} {page}", "b", "c"]}, "exactly once"),
    ({"page_line": 1}, "must be in lines[1]"),
    ({"page_line": 3}, "index into lines"),
    ({"page_line": True}, "index into lines"),
    ({"page_line": "0"}, "index into lines"),
    ({"page_default": ""}, "page_default"),
    ({"page_default": 5}, "page_default"),
    ({"pages": []}, "object"),
    ({"pages": {"CO-1x": "https://x.test/a"}}, "not an item prefix"),
    ({"pages": {"CO-004": ""}}, "pages[CO-004]"),
    ({"pages": {"CO-004": "https://x.test/a", "co-004": "https://x.test/b"}}, "twice"),
    ({"lines": ["Look <it> up: {page}", "b", "c"]}, "< and >"),
])
def test_config_validation_refuses(env, change, message):
    with_footer_cfg(env, **change)
    with pytest.raises(yt.YouTubeRefused, match=message.replace("[", r"\[")):
        cfg()


def test_config_refuses_an_unknown_or_missing_footer_key(env):
    f = with_footer_cfg(env)
    f["extra"] = 1
    set_overlay(env, description_footer=f)
    with pytest.raises(yt.YouTubeRefused, match="unknown: extra"):
        cfg()
    f = copy.deepcopy(FOOTER_CFG)
    del f["pages"]
    set_overlay(env, description_footer=f)
    with pytest.raises(yt.YouTubeRefused, match="missing: pages"):
        cfg()
    set_overlay(env, description_footer="text")
    with pytest.raises(yt.YouTubeRefused, match="must be an object"):
        cfg()


def test_the_real_blockchainotter_config_is_valid():
    """The shipped footer text is the sheet's, verbatim (DEC-114, DEC-005)."""
    import json
    path = os.path.join(REPO_ROOT, "data", "blockchainotter", "profile_config.json")
    if not os.path.exists(path):
        pytest.skip("data/ is not in this checkout")
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)["scheduled_posting"]["platforms"]["youtube"]["description_footer"]
    parsed = yt._description_footer(raw, "x")
    assert parsed.lines == tuple(FOOTER_CFG["lines"])
    assert dict(parsed.pages)["CO-012"] == "https://blockchainotter.com/is-xrp-a-good-investment"
    assert len(parsed.pages) == 7


# ── 2. appending ────────────────────────────────────────────────────────────

def test_with_footer_appends_after_a_blank_line_and_is_idempotent():
    once = yt.with_footer("Story.  \n\n", "F1\nF2")
    assert once == "Story.\n\nF1\nF2"
    assert yt.with_footer(once, "F1\nF2") == once          # already there: unchanged
    assert yt.with_footer(None, "F") == "\n\nF"
    assert yt.with_footer("Story.", None) == "Story."


def test_a_description_holding_the_footer_mid_text_is_left_alone():
    assert yt.with_footer("A\nF1\nF2\nmore", "F1\nF2") == "A\nF1\nF2\nmore"


def test_a_footer_with_a_different_page_is_not_the_same_footer():
    old = "A\n\nLook it up: https://b.test/look-it-up\nR"
    new = yt.with_footer(old, "Look it up: https://b.test/page\nR")
    assert new.count("Look it up:") == 2 and new.endswith("page\nR")


def test_footer_fits_counts_characters_and_bytes():
    assert yt.footer_fits("x" * 5000) and not yt.footer_fits("x" * 5001)
    assert not yt.footer_fits("é" * 2501)       # 5002 bytes, 2501 characters


# ── 3. upload ───────────────────────────────────────────────────────────────

def upload(env, rec, description=None, now=NOW):
    seed([rec])
    st = state()
    if description is not None:
        st["items"][rec["id"]]["description"] = description
    api = TopicalApi(env)
    ledger = yt.load_quota(PROFILE)
    result = yt.upload_item(PROFILE, cfg(), st, ledger, rec["id"], "service", api, now,
                            env["out"])
    return result, api, state()["items"][rec["id"]]


def queued(item_id="TH-050-a"):
    rec = topical(item_id)
    rec["publish_at"] = noon(12, 20)
    return rec


def test_an_upload_carries_the_footer_and_nothing_else_changes(env):
    with_footer_cfg(env)
    result, api, rec = upload(env, queued("TH-004-x"))
    assert result["error"] is None, env["lines"]
    (_media, body), = api.uploads
    snip = body["snippet"]
    assert snip["description"] == ("Description of TH-004-x.\n\n"
                                   + footer_of("TH-004-x"))
    assert snip["title"] == "Title of TH-050-a".replace("TH-050-a", "TH-004-x")
    assert snip["tags"] == ["horror", "tag TH-004-x"] and snip["categoryId"] == "27"
    assert rec["description"] == snip["description"]       # state matches YouTube


def test_an_upload_with_a_page_uses_it(env):
    with_footer_cfg(env, pages={"TH-004": "https://blockchainotter.com/p"})
    _r, api, _rec = upload(env, queued("TH-004-x"))
    assert api.uploads[0][1]["snippet"]["description"].splitlines()[-3] == \
        "Look it up: https://blockchainotter.com/p"


def test_an_upload_without_the_key_is_unchanged(env):
    _r, api, rec = upload(env, queued())
    assert api.uploads[0][1]["snippet"]["description"] == "Description of TH-050-a."
    assert rec["description"] == "Description of TH-050-a."


def test_an_upload_whose_description_has_the_footer_does_not_double_it(env):
    with_footer_cfg(env)
    already = "Story.\n\n" + footer_of("TH-050-a")
    _r, api, _rec = upload(env, queued(), description=already)
    assert api.uploads[0][1]["snippet"]["description"] == already


def test_the_footer_goes_after_a_filled_link_line(env):
    with_footer_cfg(env)
    rec = queued()
    result, api, stored = upload(env, rec, description="Story.\nNext: [LINK NEXT PART]")
    assert result["error"] is None
    sent = api.uploads[0][1]["snippet"]["description"]
    assert sent.startswith("Story.\nNext: [LINK NEXT PART]\n\nLook it up:")
    assert stored["unresolved_links"] == ["[LINK NEXT PART]"]   # still a placeholder


def test_the_5000_skip_uploads_without_the_footer_and_says_so(env):
    with_footer_cfg(env)
    footer = footer_of("TH-050-a")
    room = 5000 - len("\n\n" + footer)
    fits = "x" * room                  # exactly 5000 with the footer: goes
    _r, api, _rec = upload(env, queued(), description=fits)
    assert len(api.uploads[0][1]["snippet"]["description"]) == 5000
    assert not any("FOOTER SKIPPED" in x for x in env["lines"])


def test_the_5000_skip_one_character_over(env):
    with_footer_cfg(env)
    footer = footer_of("TH-050-a")
    over = "x" * (5000 - len("\n\n" + footer) + 1)
    result, api, rec = upload(env, queued(), description=over)
    assert result["error"] is None
    assert api.uploads[0][1]["snippet"]["description"] == over     # no footer, not cut
    assert rec["description"] == over
    assert "  FOOTER SKIPPED: TH-050-a (description would pass 5000)" in env["lines"]


# ── 4. backfill ─────────────────────────────────────────────────────────────

def live_server(env, records, **live):
    """The server holds each record's snippet, with the footer on those in ``live``."""
    api = server(PlanApi(env), records)
    for vid, text in live.items():
        api.videos[vid]["snippet"]["description"] = text
    for v in api.videos.values():
        v["snippet"].update(defaultLanguage="en")
    return api


def footer_world(env, n=3):
    with_footer_cfg(env)
    recs = [item("CO-%03d-x" % (i + 1), noon(12, 13 + i)) for i in range(n)]
    seed(recs)
    return recs


def run_footer(env, api, dry_run=False):
    return yplan.backfill_footer(PROFILE, dry_run=dry_run, now=NOW, api=api, out=env["out"])


def test_backfill_updates_only_the_videos_lacking_the_footer(env):
    recs = footer_world(env)
    api = live_server(env, recs)
    api.videos["v002"]["snippet"]["description"] = ("Live two.\n\n"
                                                    + footer_of("CO-002-x"))
    before = {v: dict(api.videos[v]["snippet"]) for v in api.videos}
    code, s = run_footer(env, api)
    assert code == 0, env["lines"]
    assert s["updated"] == ["CO-001-x", "CO-003-x"] and s["had"] == ["CO-002-x"]
    assert [u[1] for u in api.updates] == ["v001", "v003"]
    for vid, item_id in (("v001", "CO-001-x"), ("v003", "CO-003-x")):
        sent = api.videos[vid]["snippet"]
        assert sent["description"] == before[vid]["description"] + "\n\n" + footer_of(item_id)
        # title, tags, categoryId, defaultLanguage exactly as read
        assert {k: v for k, v in sent.items() if k != "description"} == \
            {k: v for k, v in before[vid].items() if k != "description"}
    assert api.videos["v002"]["snippet"] == before["v002"]
    assert "  FOOTER: CO-001-x" in env["lines"] and "  HAS FOOTER: CO-002-x" in env["lines"]
    last = env["lines"][-1]
    assert last.startswith("youtube-footer %s: updated 2, had it 1, skipped 0; quota" % PROFILE)
    # one list call (3 videos), two updates, plus the identity check
    assert sum(e["units"] for e in quota_entries()) == 1 + 1 + 2 * 50
    assert [len(c[1]) for c in api.calls
            if isinstance(c, tuple) and c[0] == "videos.list parts"] == [3]


def test_backfill_writes_the_footer_into_the_stored_description(env):
    recs = footer_world(env, 1)
    api = live_server(env, recs)
    run_footer(env, api)
    assert state()["items"]["CO-001-x"]["description"].endswith(footer_of("CO-001-x"))


def test_backfill_is_idempotent(env):
    recs = footer_world(env)
    api = live_server(env, recs)
    run_footer(env, api)
    n = len(api.updates)
    env["lines"].clear()
    code, s = run_footer(env, api)
    assert code == 0 and s["updated"] == [] and len(s["had"]) == 3
    assert len(api.updates) == n


def test_backfill_orders_oldest_first_and_skips_retired_failed_and_no_video(env):
    with_footer_cfg(env)
    recs = [item("CO-003-late", noon(12, 20)), item("CO-001-early", noon(12, 13)),
            item("bco-eg-001", noon(11, 1)),
            item("CO-004-retired", noon(12, 14), status=yt.RETIRED, video_id="vret"),
            item("CO-005-failed", noon(12, 15), status=yt.FAILED),
            item("CO-006-queued", noon(12, 16), status=yt.QUEUED)]
    recs[3]["video_id"] = "vret"
    seed(recs)
    api = live_server(env, [r for r in recs if r["id"] in ("CO-003-late", "CO-001-early",
                                                           "bco-eg-001")])
    code, s = run_footer(env, api)
    assert code == 0, env["lines"]
    assert s["updated"] == ["bco-eg-001", "CO-001-early", "CO-003-late"]
    imported = api.videos[state()["items"]["bco-eg-001"]["video_id"]]["snippet"]
    assert "look-it-up" in imported["description"]            # no XX-NNN: the default page


def test_backfill_a_video_youtube_does_not_return_is_skipped(env):
    recs = footer_world(env, 2)
    api = live_server(env, recs)
    del api.videos["v001"]
    code, s = run_footer(env, api)
    assert code == 0 and s["skipped"] == ["CO-001-x"] and s["updated"] == ["CO-002-x"]


def test_backfill_skips_a_live_description_that_would_pass_5000(env):
    recs = footer_world(env, 2)
    api = live_server(env, recs)
    api.videos["v001"]["snippet"]["description"] = "x" * 4990
    code, s = run_footer(env, api)
    assert s["skipped"] == ["CO-001-x"] and s["updated"] == ["CO-002-x"]
    assert "  FOOTER SKIPPED: CO-001-x (description would pass 5000)" in env["lines"]
    assert api.videos["v001"]["snippet"]["description"] == "x" * 4990


def test_backfill_refuses_a_video_with_no_category_rather_than_guess(env):
    recs = footer_world(env, 1)
    api = live_server(env, recs)
    del api.videos["v001"]["snippet"]["categoryId"]
    code, s = run_footer(env, api)
    assert s["skipped"] == ["CO-001-x"] and api.updates == []


def test_backfill_dry_run_reads_and_writes_nothing(env):
    recs = footer_world(env)
    api = live_server(env, recs)
    before = copy.deepcopy(state())
    code, s = run_footer(env, api, dry_run=True)
    assert code == 0 and s["updated"] == ["CO-001-x", "CO-002-x", "CO-003-x"]
    assert api.updates == [] and api.writes() == []
    assert state() == before                                # state untouched
    assert s["units"] == 150
    assert sum(e["units"] for e in quota_entries()) == 1 + 1   # identity + one list call
    assert "  WOULD FOOTER: CO-001-x" in env["lines"]
    assert env["lines"][-1].startswith(
        "youtube-footer %s [dry-run]: would update 3, had it 0, skipped 0; quota" % PROFILE)


def test_backfill_batches_reads_in_fifties(env):
    with_footer_cfg(env)
    recs = [item("CO-%03d-x" % i, noon(11, 1) if i == 0 else None, video_id="v%03d" % i)
            for i in range(1, 121)]
    for i, r in enumerate(recs):
        r["publish_at"] = yt.utc_z(NOW + timedelta(days=i + 1))
    seed(recs)
    api = live_server(env, recs)
    code, s = run_footer(env, api, dry_run=True)
    lists = [c for c in api.calls if isinstance(c, tuple) and c[0] == "videos.list parts"]
    assert [len(c[1]) for c in lists] == [50, 50, 20] and len(s["updated"]) == 120


def test_backfill_stops_cleanly_on_the_quota_limit_and_resumes(env):
    recs = footer_world(env, 4)
    api = live_server(env, recs)
    # Room for the identity check, one list and two updates, keeping the reserve.
    reserve = cfg().engage_reserve
    spend_today(10000 - reserve - (1 + 1 + 2 * 50))
    code, s = run_footer(env, api)
    assert code == 0                                        # the planned stop
    assert s["updated"] == ["CO-001-x", "CO-002-x"] and s["stopped"]["quota"] is True
    assert any(x.startswith("  STOP:") for x in env["lines"])
    assert "stopped" in env["lines"][-1]
    assert [u[1] for u in api.updates] == ["v001", "v002"]
    used = yt.quota_used(yt.load_quota(PROFILE), yt.quota_day(NOW))
    assert used <= 10000 - reserve                          # the reserve is untouched
    # Tomorrow: the rest.
    env["lines"].clear()
    tomorrow = NOW + timedelta(days=1)
    code, s = yplan.backfill_footer(PROFILE, now=tomorrow, api=api, out=env["out"])
    assert code == 0 and s["updated"] == ["CO-003-x", "CO-004-x"]
    assert s["had"] == ["CO-001-x", "CO-002-x"]


def test_backfill_stops_on_an_api_error_with_a_failing_exit(env):
    recs = footer_world(env, 3)
    api = live_server(env, recs)
    api.fail_update_at = 2
    code, s = run_footer(env, api)
    assert code == yt.EXIT_ERROR and s["updated"] == ["CO-001-x"]
    assert s["stopped"]["quota"] is False
    assert state()["items"]["CO-002-x"]["description"] == "Description of CO-002-x."


def test_backfill_refuses_a_profile_with_no_footer_and_calls_nothing(env):
    seed([item("TH-001-a", noon(12, 20))])
    code, s = run_footer(env, NoGoogle())
    assert code == yt.EXIT_REFUSED and "no description_footer" in s["refused"]


# ── 5. the link guard ───────────────────────────────────────────────────────

def test_the_footer_is_not_a_placeholder(env):
    with_footer_cfg(env)
    assert yt.LINK_MARK not in footer_of("CO-004-x")
    assert yt.LINK_MARK not in footer_of("bco-eg-001")
    soon = yt.utc_z(NOW + timedelta(hours=2))
    seed([item("CO-004-x", soon, description="Story.\n\n" + footer_of("CO-004-x"))])
    assert ys.guard_candidates(state(), NOW) == []


def test_guard_after_the_footer_keeps_it_once(env):
    with_footer_cfg(env)
    soon = yt.utc_z(NOW + timedelta(hours=2, minutes=50))
    rec = item("CO-004-x", soon, description="Story.\nWatch all: [LINK FULL VIDEO]\n\n#tag")
    seed([rec])
    api = live_server(env, [rec])
    code, s = run_footer(env, api)
    assert s["updated"] == ["CO-004-x"], env["lines"]
    live = api.videos["v004"]["snippet"]["description"]
    assert live.count("Look it up:") == 1 and "[LINK FULL VIDEO]" in live
    removed = ys.guard_links(PROFILE, now=NOW, api=api, out=env["out"])
    assert removed == ["CO-004-x"]
    after = api.videos["v004"]["snippet"]["description"]
    assert after == "Story.\n\n#tag\n\n" + footer_of("CO-004-x")
    assert after.count("Look it up:") == 1
    assert state()["items"]["CO-004-x"]["description"] == after


def test_the_footer_after_the_guard_keeps_the_guards_result(env):
    with_footer_cfg(env)
    soon = yt.utc_z(NOW + timedelta(hours=2, minutes=50))
    rec = item("CO-004-x", soon, description="Story.\nWatch all: [LINK FULL VIDEO]\n\n#tag")
    seed([rec])
    api = live_server(env, [rec])
    assert ys.guard_links(PROFILE, now=NOW, api=api, out=env["out"]) == ["CO-004-x"]
    assert api.videos["v004"]["snippet"]["description"] == "Story.\n\n#tag"
    code, s = run_footer(env, api)
    assert s["updated"] == ["CO-004-x"]
    assert api.videos["v004"]["snippet"]["description"] == \
        "Story.\n\n#tag\n\n" + footer_of("CO-004-x")
    assert yt.LINK_MARK not in api.videos["v004"]["snippet"]["description"]
    # and the guard has nothing left to do
    assert ys.guard_candidates(state(), NOW) == []


def test_youtube_links_fills_a_placeholder_and_keeps_the_footer(env):
    with_footer_cfg(env)
    part1 = item("CO-001-a", noon(12, 20), series_key="tos", part=1, series_name="S",
                 description="One.\nAll: [LINK FULL VIDEO]\n\n" + footer_of("CO-001-a"))
    full = item("CO-002-full", noon(12, 21), series_key="tos", part=yt.PART_FULL,
                series_name="S", description="Full.")
    seed([part1, full])
    api = live_server(env, [part1, full])
    code, s = ys.fill_links(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    live = api.videos["v001"]["snippet"]["description"]
    assert "https://youtu.be/v002" in live and yt.LINK_MARK not in live
    assert live.count("Look it up:") == 1 and live.endswith(footer_of("CO-001-a"))


def test_a_verifier_that_can_say_both(env):
    """The footer check is False for a description without it and True with it."""
    with_footer_cfg(env)
    footer = footer_of("CO-004-x")
    assert footer not in "Story."
    assert footer in yt.with_footer("Story.", footer)


def test_config_refuses_a_footer_line_the_link_guard_would_drop(env):
    with_footer_cfg(env, lines=["Look it up: {page}", "see [LINK FULL VIDEO]", "c"])
    with pytest.raises(yt.YouTubeRefused, match="link guard"):
        cfg()


def test_has_footer_syncs_a_hand_added_footer_into_the_stored_text(env):
    recs = footer_world(env, 1)
    api = live_server(env, recs)
    api.videos["v001"]["snippet"]["description"] = "Live.\n\n" + footer_of("CO-001-x")
    code, s = run_footer(env, api)
    assert s["had"] == ["CO-001-x"] and api.updates == []
    assert state()["items"]["CO-001-x"]["description"].endswith(footer_of("CO-001-x"))
