"""R10 (D-043, DEC-089): watch lists that grow, tiers, rotation, one draft per
creator, the morning target, stale drafts.

Google is mocked through :class:`GrowApi` (the Y1 suite's ``FakeApi`` plus the
growth reads); ``_no_real_network`` stays on. Every fake Google call asserts
its quota charge and paid-call line were written BEFORE it ran.
"""

import os
import sys
from datetime import timedelta

import pytest

from linkedin_automation import post_store
from linkedin_automation import youtube_api
from linkedin_automation import youtube_channel as yt
from linkedin_automation import youtube_engage as ye
import test_youtube_engage as base
from test_youtube_engage import (
    CREATOR_A, CREATOR_B, NOW, OURS, PROFILE, FakeApi, FakeGenerator, engage,
    ledger_with, quota_entries, seed, store, usage_lines, video, write_config)
from test_youtube_schedule import NoGoogle, nothing_spent

env = base.env


def cid(n):
    """A valid, distinct channel id."""
    return "UC%022d" % n


def eng(env):
    return env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["engagement"]


def set_eng(env, **kw):
    eng(env).update(kw)
    write_config(env["cfg"])


def entry(n, subs=2000, **extra):
    d = {"channel_id": cid(n), "title": "Chan %d" % n, "subscribers": subs,
         "added_at": "2026-11-01T00:00:00Z"}
    d.update(extra)
    return d


class GrowApi(FakeApi):
    """FakeApi plus growth's reads. ``results[(query, mode)]`` is what a search
    returns, a list of channel ids; ``chan[id]`` the channels.list entry;
    ``uploads[id]`` the days since the channel's newest upload (None: no
    uploads)."""

    def __init__(self, env):
        super().__init__(env)
        self.results = {}
        self.chan = {CREATOR_A: dict(self.info[CREATOR_A], made_for_kids=False)}
        self.uploads = {}
        self.searches = []
        self.info_batches = []
        self.playlist_calls = []
        self.languages = []

    def add(self, n, subs=2000, days=3, kids=False, title=None, playlist=True):
        c = cid(n)
        self.chan[c] = {"title": title or "Chan %d" % n, "subscribers": subs,
                        "uploads_playlist": ("UU%022d" % n) if playlist else None,
                        "made_for_kids": kids}
        self.uploads[c] = days
        return c

    def search_channels(self, service, query, max_results=10, relevance_language=None):
        self._check("search.list")
        self.calls.append("search.list")
        self.languages.append(relevance_language)
        self.searches.append((query, ye.GROW_MODE_CHANNELS, max_results))
        return [{"channel_id": c, "title": "t", "description": ""}
                for c in self.results.get((query, ye.GROW_MODE_CHANNELS), [])]

    def search_recent_video_channels(self, service, query, published_after, max_results=50,
                                     relevance_language=None):
        self._check("search.list")
        self.calls.append("search.list")
        self.languages.append(relevance_language)
        self.searches.append((query, ye.GROW_MODE_VIDEOS, max_results))
        self.published_after = published_after
        return [{"channel_id": c, "title": "t"}
                for c in self.results.get((query, ye.GROW_MODE_VIDEOS), [])]

    def channels_info(self, service, ids):
        self._check("channels.list")
        self.calls.append("channels.list")
        self.info_batches.append(list(ids))
        assert len(ids) <= 50
        return {i: self.chan[i] for i in ids if i in self.chan}

    def playlist_page(self, service, playlist_id, page_token=None):
        self._check("playlistItems.list")
        self.calls.append("playlistItems.list")
        self.playlist_calls.append(playlist_id)
        for c, pl in ((c, i["uploads_playlist"]) for c, i in self.chan.items()):
            if pl == playlist_id and self.uploads.get(c) is not None:
                v = video("v" + c[-6:], self.uploads[c], channel=c)
                return [v], None
        return self.playlist.get(playlist_id, [[]])[0], None


def grow(env, api, **kw):
    return ye.grow_watch_list(PROFILE, now=NOW, api=api, out=env["out"], **kw)


def watch_ids():
    return [e["channel_id"] for e in ye.engage_config(PROFILE).watch_list]


def added_ids(env):
    return [e["channel_id"] for e in ye.engage_config(PROFILE).watch_list
            if (e.get("source") or "").startswith(ye.SOURCE_GROWTH)]


# ── tier ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("subs,tier", [
    (0, "reach"), (4999, "reach"), (5000, "collab"), (10000, "collab"),
    (15000, "collab"), (15001, "reach"), (None, "reach"), (True, "reach")])
def test_tier_boundaries(subs, tier):
    assert ye.tier_for(subs) == tier


def test_an_old_entry_has_its_tier_computed_and_a_stored_tier_wins():
    assert ye.entry_tier({"channel_id": CREATOR_A, "subscribers": 7000}) == "collab"
    assert ye.entry_tier({"channel_id": CREATOR_A, "subscribers": None}) == "reach"
    assert ye.entry_tier({"channel_id": CREATOR_A, "subscribers": 7000,
                          "tier": "reach"}) == "reach"


# ── config ──────────────────────────────────────────────────────────────────

def test_old_watch_list_entries_without_the_new_keys_still_load(env):
    cfg = ye.engage_config(PROFILE)
    assert cfg.watch_list[0]["channel_id"] == CREATOR_A
    assert "tier" not in cfg.watch_list[0]
    assert cfg.watch_target == 150 and cfg.discover_queries == ()
    assert cfg.removed_channels == ()


def test_new_keys_load_and_unknown_keys_are_still_refused(env):
    set_eng(env, discover_queries=["a b", "c"], watch_target=120,
            removed_channels=[cid(9)],
            watch_list=[entry(1, tier="collab", source="manual",
                              last_upload_at="2026-11-20T00:00:00Z")])
    cfg = ye.engage_config(PROFILE)
    assert cfg.discover_queries == ("a b", "c") and cfg.watch_target == 120
    assert cfg.removed_channels == (cid(9),)
    set_eng(env, watch_list=[dict(entry(1), surprise=1)])
    with pytest.raises(yt.YouTubeRefused, match="unknown keys: surprise"):
        ye.engage_config(PROFILE)


@pytest.mark.parametrize("key,value,match", [
    ("watch_target", 201, "watch_target"), ("watch_target", 0, "watch_target"),
    ("watch_target", True, "watch_target"), ("watch_target", "150", "watch_target"),
    ("discover_queries", "one phrase", "discover_queries"),
    ("discover_queries", [""], "discover_queries"),
    ("removed_channels", ["nope"], "removed_channels")])
def test_bad_new_config_values_are_refused(env, key, value, match):
    set_eng(env, **{key: value})
    with pytest.raises(yt.YouTubeRefused, match=match):
        ye.engage_config(PROFILE)


def test_a_bad_tier_is_refused_and_the_list_cannot_pass_the_maximum(env):
    set_eng(env, watch_list=[entry(1, tier="gold")])
    with pytest.raises(yt.YouTubeRefused, match="tier must be"):
        ye.engage_config(PROFILE)
    set_eng(env, watch_list=[entry(n) for n in range(1, ye.WATCH_MAX + 2)])
    with pytest.raises(yt.YouTubeRefused, match="the limit is 200"):
        ye.engage_config(PROFILE)


def test_a_manual_add_at_the_maximum_is_refused(env):
    set_eng(env, watch_list=[entry(n) for n in range(1, ye.WATCH_MAX + 1)])
    with pytest.raises(yt.YouTubeRefused, match="limit of 200"):
        ye.add_to_watch_list(PROFILE, cid(900))
    assert len(watch_ids()) == ye.WATCH_MAX


# ── growth: nothing to do means no call ─────────────────────────────────────

def test_no_queries_makes_no_call(env):
    code, summary = grow(env, NoGoogle())
    assert code == ye.EXIT_OK and summary["added"] == []
    assert "no discover_queries" in env["lines"][-1] and nothing_spent(env)


def test_a_full_list_makes_no_call(env):
    set_eng(env, discover_queries=["q"], watch_target=3,
            watch_list=[entry(1), entry(2), entry(3)])
    code, _s = grow(env, NoGoogle())
    assert code == ye.EXIT_OK and "3 of 3" in env["lines"][-1] and nothing_spent(env)


def test_a_list_at_the_maximum_makes_no_call_even_with_a_high_target(env):
    set_eng(env, discover_queries=["q"], watch_target=200,
            watch_list=[entry(n) for n in range(1, 201)])
    code, _s = grow(env, NoGoogle())
    assert code == ye.EXIT_OK and nothing_spent(env)


def test_dry_run_makes_no_google_call_and_says_the_spend(env):
    set_eng(env, discover_queries=["alpha", "beta"])
    code, _s = grow(env, NoGoogle(), dry_run=True)
    assert code == ye.EXIT_OK and nothing_spent(env)
    line = env["lines"][-1]
    assert "would run up to 3 search(es)" in line and "'alpha' (channels)" in line
    assert "'beta' (channels)" in line and "at most 320 units" in line


# ── growth: every filter, each alone ────────────────────────────────────────

def one_candidate(env, **chan):
    """A profile with one query whose search returns one channel, built as
    ``chan`` says."""
    set_eng(env, discover_queries=["q"])
    api = GrowApi(env)
    c = api.add(1, **chan)
    api.results[("q", ye.GROW_MODE_CHANNELS)] = [c]
    return api, c


def test_a_good_candidate_is_added_with_its_keys(env):
    api, c = one_candidate(env, subs=1000, days=14, title="Small Good")
    code, summary = grow(env, api)
    assert code == ye.EXIT_OK and summary["added"] == [c]
    e = [x for x in ye.engage_config(PROFILE).watch_list if x["channel_id"] == c][0]
    assert e["title"] == "Small Good" and e["subscribers"] == 1000
    assert e["tier"] == "reach" and e["source"] == "growth:q"
    assert e["added_at"] == yt.utc_z(NOW)
    assert e["last_upload_at"] == yt.utc_z(NOW - timedelta(days=14))
    ledger = ye.load_ledger(PROFILE)
    assert ledger["uploads_playlists"][c] == "UU%022d" % 1
    assert "ADDED: Small Good  1000 subscribers  reach  via 'q'" in "\n".join(env["lines"])
    assert env["lines"][-1] == ("youtube-grow topfive: added 1 (collab 0, reach 1); "
                                "list now 2 of 150; collab 0 of 40; spent 302 units")
    # one query, three searches a run: the 2nd and 3rd found it already listed


@pytest.mark.parametrize("why,chan", [
    ("under 1000", {"subs": 999}),
    ("hidden count", {"subs": None}),
    ("no upload in 14 days", {"days": 15}),
    ("no uploads at all", {"days": None}),
    ("made for kids", {"kids": True}),
    ("no uploads playlist", {"playlist": False})])
def test_each_filter_alone_keeps_a_channel_out(env, why, chan):
    api, c = one_candidate(env, **chan)
    code, summary = grow(env, api)
    assert code == ye.EXIT_OK and summary["added"] == [], why
    assert c not in watch_ids()


def test_ours_listed_and_removed_channels_are_never_added(env):
    set_eng(env, discover_queries=["q"], removed_channels=[cid(3)])
    api = GrowApi(env)
    for n in (2, 3):
        api.add(n)
    api.chan[OURS] = {"title": "us", "subscribers": 5000, "uploads_playlist": "UUus",
                      "made_for_kids": False}
    api.uploads[OURS] = 1
    api.chan[CREATOR_A] = {"title": "A", "subscribers": 2000,
                           "uploads_playlist": "UU" + "a" * 22, "made_for_kids": False}
    api.results[("q", ye.GROW_MODE_CHANNELS)] = [OURS, CREATOR_A, cid(3), cid(2)]
    _c, summary = grow(env, api)
    assert summary["added"] == [cid(2)]
    assert OURS not in watch_ids() and watch_ids().count(CREATOR_A) == 1
    assert cid(3) not in watch_ids()
    # the three that could not be added were not even looked up
    assert api.info_batches == [[cid(2)]]


def test_a_removed_channel_is_never_re_added(env):
    set_eng(env, discover_queries=["q"], watch_list=[entry(1)])
    assert ye.remove_from_watch_list(PROFILE, cid(1)) is True
    assert ye.engage_config(PROFILE).removed_channels == (cid(1),)
    api = GrowApi(env)
    api.add(1)
    api.results[("q", ye.GROW_MODE_CHANNELS)] = [cid(1)]
    _c, summary = grow(env, api)
    assert summary["added"] == [] and cid(1) not in watch_ids()
    # a person's explicit add lifts the removal
    ye.add_to_watch_list(PROFILE, cid(1), title="back", subscribers=2000, now=NOW)
    assert cid(1) in watch_ids() and ye.engage_config(PROFILE).removed_channels == ()


def test_the_search_asks_for_50_and_the_video_mode_looks_back_14_days(env):
    set_eng(env, discover_queries=["q"])
    api = GrowApi(env)
    grow(env, api, max_units=100)     # use 1: channels (one search fits)
    grow(env, api, max_units=100)     # use 2: videos
    assert api.searches == [("q", "channels", 50), ("q", "videos", 50)]
    assert api.published_after == yt.utc_z(NOW - timedelta(days=14))
    # D-066 Q3.1: both growth searches ask for English-relevant results.
    assert api.languages == ["en", "en"]


# ── growth: order, ceilings, stops ──────────────────────────────────────────

def test_collab_candidates_come_first_while_collab_is_under_40(env):
    set_eng(env, discover_queries=["q"])
    api = GrowApi(env)
    ids = [api.add(1, subs=2000), api.add(2, subs=3000), api.add(3, subs=7000),
           api.add(4, subs=15000)]
    api.results[("q", "channels")] = ids
    _c, summary = grow(env, api)
    assert summary["added"] == [cid(3), cid(4), cid(1), cid(2)]
    tiers = [e["tier"] for e in ye.engage_config(PROFILE).watch_list[1:]]
    assert tiers == ["collab", "collab", "reach", "reach"]


def test_search_order_is_kept_once_the_list_holds_40_collab(env):
    set_eng(env, discover_queries=["q"],
            watch_list=[entry(100 + n, subs=6000, tier="collab") for n in range(40)])
    api = GrowApi(env)
    ids = [api.add(1, subs=2000), api.add(2, subs=7000)]
    api.results[("q", "channels")] = ids
    _c, summary = grow(env, api)
    assert summary["added"] == [cid(1), cid(2)]


def test_reach_stops_at_target_minus_40_but_collab_still_goes_in(env):
    set_eng(env, discover_queries=["q"], watch_target=100,
            watch_list=[entry(100 + n, subs=2000, tier="reach") for n in range(60)])
    api = GrowApi(env)
    api.results[("q", "channels")] = [api.add(1, subs=2000), api.add(2, subs=9000)]
    _c, summary = grow(env, api, max_units=102)      # one search, no repeat
    assert summary["added"] == [cid(2)]
    assert summary["rejected"] == {"reach ceiling": 1}
    # the rejected reach channel cost no playlist call
    assert api.playlist_calls == ["UU%022d" % 2]


def test_a_run_never_goes_past_the_target(env):
    set_eng(env, discover_queries=["q"], watch_target=4,
            watch_list=[entry(100), entry(101), entry(102)])
    api = GrowApi(env)
    api.results[("q", "channels")] = [api.add(n, subs=9000) for n in (1, 2, 3)]
    _c, summary = grow(env, api)
    assert summary["added"] == [cid(1)] and len(watch_ids()) == 4


def test_the_unit_budget_stops_mid_run_with_nothing_charged_past_it(env):
    set_eng(env, discover_queries=["q"])
    api = GrowApi(env)
    api.results[("q", "channels")] = [api.add(n, subs=9000) for n in range(1, 11)]
    code, summary = grow(env, api, max_units=104)
    assert code == ye.EXIT_OK
    spent = sum(x["units"] for x in quota_entries())
    # search 100 + channels.list 1 + 3 playlist reads = 104; the 4th would pass it
    assert spent == 104 == summary["spent"]
    assert len(summary["added"]) == 3 and len(api.playlist_calls) == 3
    assert any("stopped cleanly: the 104-unit budget" in x for x in env["lines"])
    assert len(watch_ids()) == 4          # what was found before the stop is kept
    assert len(usage_lines(env)) == len(quota_entries()) + 1    # + the token refresh


def test_max_units_only_lowers_the_default_budget(env):
    set_eng(env, discover_queries=["q"])
    api = GrowApi(env)
    api.results[("q", "channels")] = [api.add(n, subs=9000) for n in range(1, 4)]
    grow(env, api, max_units=5000)
    assert sum(x["units"] for x in quota_entries()) <= ye.GROW_MAX_UNITS
    api2 = GrowApi(env)
    _c, summary = grow(env, api2, max_units=50)    # not even one search fits
    assert api2.calls == [] and summary["spent"] == 0


def test_the_default_run_never_spends_more_than_320_units(env):
    set_eng(env, discover_queries=["a", "b", "c"])
    api = GrowApi(env)
    n = 0
    for q in ("a", "b", "c"):
        ids = []
        for _ in range(50):
            n += 1
            ids.append(api.add(n, subs=9000))
        api.results[(q, "channels")] = ids
    _c, summary = grow(env, api)
    assert sum(x["units"] for x in quota_entries()) == summary["spent"] <= 320


def test_the_days_quota_stops_growth_before_any_call(env):
    set_eng(env, discover_queries=["q"])
    q = yt.load_quota(PROFILE)
    yt.charge(PROFILE, q, NOW, 9950, "earlier")
    api = GrowApi(env)
    before = len(quota_entries())
    code, summary = grow(env, api)
    assert code == ye.EXIT_OK and api.calls == [] and len(quota_entries()) == before
    assert any("stopped cleanly: the day's quota" in x for x in env["lines"])


def test_the_query_cursor_wraps_and_the_mode_alternates(env):
    set_eng(env, discover_queries=["q1", "q2"])
    api = GrowApi(env)
    grow(env, api)
    assert [(q, m) for q, m, _n in api.searches] == [
        ("q1", "channels"), ("q2", "channels"), ("q1", "videos")]
    g = ye.load_ledger(PROFILE)["growth"]
    assert g["next_query"] == 1 and g["uses"] == {"q1": 2, "q2": 1}
    api.searches.clear()
    grow(env, api)
    assert [(q, m) for q, m, _n in api.searches] == [
        ("q2", "videos"), ("q1", "channels"), ("q2", "channels")]
    assert ye.load_ledger(PROFILE)["growth"]["next_query"] == 0


def test_a_search_that_failed_does_not_move_the_cursor(env):
    set_eng(env, discover_queries=["q1", "q2"])
    api = GrowApi(env)

    def boom(service, query, max_results=10, relevance_language=None):
        raise youtube_api.YouTubeApiError("search.list failed", status=500)
    api.search_channels = boom
    code, summary = grow(env, api)
    assert code == ye.EXIT_ERROR and "search.list failed" in summary["error"]
    assert ye.load_ledger(PROFILE)["growth"]["next_query"] == 0


# ── morning: growth first, and it never stops find and draft ────────────────

def test_morning_grows_before_it_finds_and_drafts(env):
    set_eng(env, discover_queries=["q"])
    api = GrowApi(env)
    api.results[("q", "channels")] = [api.add(1, subs=9000)]
    code, summary = ye.morning(PROFILE, now=NOW, api=api, out=env["out"],
                               make_generator=lambda p, v: FakeGenerator(p, v))
    assert code == ye.EXIT_OK and summary["grow"]["added"] == [cid(1)]
    first_find = api.calls.index("playlistItems.list")
    assert api.calls.index("search.list") < first_find
    assert summary["find"]["videos"] and summary["draft"]["drafted"]


def test_morning_continues_after_a_growth_refusal_or_error(env):
    set_eng(env, discover_queries=["q"])
    api = GrowApi(env)

    def boom(service, query, max_results=10, relevance_language=None):
        raise youtube_api.YouTubeApiError("search.list quota", quota=True, status=403)
    api.search_channels = boom
    code, summary = ye.morning(PROFILE, now=NOW, api=api, out=env["out"],
                               make_generator=lambda p, v: FakeGenerator(p, v))
    assert code == ye.EXIT_OK
    assert "growth ended with exit 1; find and draft continue" in "\n".join(env["lines"])
    assert summary["draft"]["drafted"] and summary["find"]["videos"]


def test_morning_continues_when_growth_raises(env, monkeypatch):
    def explode(*a, **k):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(ye, "grow_watch_list", explode)
    code, summary = ye.morning(PROFILE, now=NOW, api=FakeApi(env), out=env["out"],
                               make_generator=lambda p, v: FakeGenerator(p, v))
    assert code == ye.EXIT_OK and "synthetic" in summary["grow"]["error"]
    assert summary["draft"]["drafted"]


# ── rotation in find ────────────────────────────────────────────────────────

def watch_of(n):
    return [entry(i) for i in range(1, n + 1)]


def cached_playlists(ids):
    return {c: "UU" + c[2:] for c in ids}


def test_find_reads_only_the_40_read_longest_ago_and_stamps_them(env):
    ids = [cid(i) for i in range(1, 46)]
    set_eng(env, watch_list=watch_of(45))
    # 1-5 never read; 6..45 read at increasing times: the 5 most recent are 41-45
    read = {cid(i): yt.utc_z(NOW - timedelta(days=100 - i)) for i in range(6, 46)}
    ledger_with(uploads_playlists=cached_playlists(ids), last_read_at=read)
    api = FakeApi(env)
    code, _s = ye.find(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == ye.EXIT_OK
    assert api.calls.count("playlistItems.list") == 40
    assert "channels.list" not in api.calls          # every playlist was cached
    led = ye.load_ledger(PROFILE)["last_read_at"]
    stamped = {c for c, t in led.items() if t == yt.utc_z(NOW)}
    assert stamped == {cid(i) for i in range(1, 41)}
    assert led[cid(41)] == read[cid(41)]              # not read, not stamped
    # the next run takes the 5 that were skipped, then the oldest of the rest
    api2 = FakeApi(env)
    ye.find(PROFILE, now=NOW + timedelta(hours=24), api=api2, out=env["out"])
    led2 = ye.load_ledger(PROFILE)["last_read_at"]
    again = {c for c, t in led2.items() if t == yt.utc_z(NOW + timedelta(hours=24))}
    assert {cid(i) for i in range(41, 46)} <= again and len(again) == 40


def test_find_dry_run_says_it_reads_40_of_the_list(env):
    set_eng(env, watch_list=watch_of(60))
    ye.find(PROFILE, dry_run=True, now=NOW, api=NoGoogle(), out=env["out"])
    assert "would read 40 of 60 watch-list channel(s)" in env["lines"][0]
    assert "2 batched" not in env["lines"][0] and "1 batched" in env["lines"][0]


def test_find_stamps_a_channel_with_no_uploads_playlist_so_it_rotates(env):
    set_eng(env, watch_list=[entry(1)])
    api = FakeApi(env)          # channels.list answers nothing for cid(1)
    ye.find(PROFILE, now=NOW, api=api, out=env["out"])
    assert ye.load_ledger(PROFILE)["last_read_at"][cid(1)] == yt.utc_z(NOW)


# ── draft selection ─────────────────────────────────────────────────────────

def vrec(key, creator, days_ago=1, scraped="2026-11-23T00:00:00Z"):
    rec = ye._video_record(video(key, days_ago, channel=creator), NOW)
    rec["scraped_at"] = scraped
    return rec


def creators(n):
    return [cid(500 + i) for i in range(n)]


def test_one_draft_per_creator_and_the_newest_video(env):
    recs = [vrec("old", CREATOR_A, days_ago=5), vrec("new", CREATOR_A, days_ago=1),
            vrec("mid", CREATOR_A, days_ago=3), vrec("b1", CREATOR_B)]
    picked = [r["key"] for r in ye._pick_new(recs, 0, {ye.KIND_VIDEO: 9})]
    assert sorted(picked) == ["b1", "new"]


def test_a_creator_with_a_waiting_draft_is_skipped_approved_or_not(env):
    seed(key="waitA", creator=CREATOR_A)                    # approved, waiting to post
    seed(key="waitB", creator=CREATOR_B, approve=False)     # waiting for approval
    third = cid(777)
    set_eng(env, watch_list=[entry(777)] + eng(env)["watch_list"])
    s = store()
    for k, c in (("newA", CREATOR_A), ("newB", CREATOR_B), ("newC", third)):
        s.posts[k] = vrec(k, c)
    s.save()
    cfg = ye.engage_config(PROFILE)
    info = ye.pick_info(store(), ye.load_ledger(PROFILE), cfg)
    assert info["waiting"] == {CREATOR_A, CREATOR_B}
    picked = ye._pick_new(store().by_status(post_store.NEW), 0, {ye.KIND_VIDEO: 9}, info)
    assert [r["key"] for r in picked] == ["newC"]


def test_creators_commented_on_longest_ago_go_first_never_commented_before_any(env):
    a, b, c, d = creators(4)
    recs = [vrec("va", a), vrec("vb", b), vrec("vc", c), vrec("vd", d)]
    info = {"last_comment": {a: "2026-11-20T00:00:00Z", b: "2026-11-10T00:00:00Z",
                             c: "2026-11-15T00:00:00Z"}}
    picked = [r["key"] for r in ye._pick_new(recs, 0, {ye.KIND_VIDEO: 4}, info)]
    assert picked == ["vd", "vb", "vc", "va"]
    two = [r["key"] for r in ye._pick_new(recs, 0, {ye.KIND_VIDEO: 2}, info)]
    assert two == ["vd", "vb"]


def test_pick_info_reads_the_last_comment_from_the_ledger_and_the_collab_tier(env):
    set_eng(env, watch_list=[entry(1, subs=7000), entry(2, subs=900)])
    ledger_with(base.live(NOW - timedelta(days=13), creator=cid(1)),
                base.live(NOW - timedelta(days=11), creator=cid(1), key="k2",
                          video_id="v2"))
    info = ye.pick_info(store(), ye.load_ledger(PROFILE), ye.engage_config(PROFILE))
    assert info["last_comment"] == {cid(1): yt.utc_z(NOW - timedelta(days=11))}
    assert info["collab"] == {cid(1)}


@pytest.mark.parametrize("collab_count,want_collab", [(0, 0), (2, 2), (6, 4)])
def test_at_least_four_of_a_run_come_from_collab_creators_when_they_have_videos(
        collab_count, want_collab):
    cs = creators(12)
    collab = set(cs[8:8 + collab_count])       # the collab creators come LAST in order
    recs = [vrec("v%d" % i, c) for i, c in enumerate(cs)]
    last = {c: "2026-11-%02dT00:00:00Z" % (10 + i) for i, c in enumerate(cs)}
    info = {"last_comment": last, "collab": collab}
    picked = ye._pick_new(recs, 0, {ye.KIND_VIDEO: 6}, info)
    got = [(r["youtube"]["channel_id"]) for r in picked]
    assert len(got) == 6 and len(set(got)) == 6
    assert sum(1 for c in got if c in collab) == want_collab
    # the rest are filled in the plain creator order
    rest = [c for c in got if c not in collab]
    assert rest == [c for c in cs if c not in collab][:len(rest)]


def test_replies_stay_oldest_first_and_kinds_keep_their_own_limits(env):
    recs = [vrec("v1", CREATOR_A)]
    for i in range(3):
        r = ye._reply_record(base.thread("c%d" % i, "UCviewer", 1), NOW)
        r["scraped_at"] = "2026-11-2%dT00:00:00Z" % i
        recs.append(r)
    picked = [r["key"] for r in ye._pick_new(recs, 0, {ye.KIND_VIDEO: 5, ye.KIND_REPLY: 2})]
    assert picked == ["v1", "c0", "c1"]


def test_the_morning_draft_run_makes_one_draft_per_creator(env):
    s = store()
    for k, c in (("a1", CREATOR_A), ("a2", CREATOR_A), ("a3", CREATOR_A), ("b1", CREATOR_B)):
        s.posts[k] = vrec(k, c, days_ago=int(k[1]))
    s.save()
    code, summary = ye.draft(PROFILE, now=NOW, api=FakeApi(env), out=env["out"],
                             limits={ye.KIND_VIDEO: 12, ye.KIND_REPLY: 0},
                             make_generator=lambda p, v: FakeGenerator(p, v))
    assert code == ye.EXIT_OK and sorted(summary["drafted"]) == ["a1", "b1"]


def test_approved_drafts_do_not_reduce_the_morning_target(env):
    for i in range(3):
        seed(key="appr%d" % i, creator=cid(600 + i))
    _lim, counts = ye.morning_limits(ye.load_ledger(PROFILE), store(), NOW)
    assert counts["waiting_videos"] == 0 and counts["approved_videos"] == 3
    assert _lim[ye.KIND_VIDEO] == ye.MORNING_VIDEO_DRAFTS
    seed(key="unappr", creator=cid(650), approve=False)
    lim, counts = ye.morning_limits(ye.load_ledger(PROFILE), store(), NOW)
    assert counts["waiting_videos"] == 1 and lim[ye.KIND_VIDEO] == ye.MORNING_VIDEO_DRAFTS - 1


# ── stale approved drafts ───────────────────────────────────────────────────

def age(key, days):
    s = store()
    s.posts[key]["youtube"]["published_at"] = yt.utc_z(NOW - timedelta(days=days, minutes=1))
    s.save()


def test_a_stale_approved_draft_is_trashed_and_not_posted(env):
    seed(key="vidOLDAPP", creator=CREATOR_A)
    age("vidOLDAPP", 7)
    code, summary, api = engage(env)
    rec = store().get("vidOLDAPP")
    assert (rec["status"], rec["trash_reason"]) == (post_store.TRASH, ye.REASON_STALE)
    assert api.inserts == [] and summary["stale"] == ["vidOLDAPP"]
    assert any("STALE: vidOLDAPP" in x and "Synthetic video vidOLDAPP" in x
               for x in env["lines"])
    assert ye.REASON_STALE not in post_store.AUTO_REASONS      # sticky


def test_a_six_day_old_approved_draft_still_posts(env):
    seed(key="vidFRESH", creator=CREATOR_A)
    age("vidFRESH", 6)
    code, summary, api = engage(env)
    assert summary["posted"] == "vidFRESH" and len(api.inserts) == 1
    assert store().get("vidFRESH")["status"] == post_store.COMMENTED


def test_the_stale_one_is_trashed_and_the_fresh_one_behind_it_posts(env):
    seed(key="vidOLDAPP", creator=CREATOR_A)
    seed(key="vidFRESH", creator=CREATOR_B)
    age("vidOLDAPP", 9)
    age("vidFRESH", 2)
    _c, summary, api = engage(env)
    assert summary["posted"] == "vidFRESH"
    assert store().get("vidOLDAPP")["trash_reason"] == ye.REASON_STALE


def test_an_unapproved_stale_draft_is_left_for_jeff(env):
    seed(key="vidOLDUN", creator=CREATOR_A, approve=False)
    age("vidOLDUN", 20)
    engage(env)
    assert store().get("vidOLDUN")["status"] == post_store.GENERATED


def test_a_stale_draft_is_trashed_outside_the_window_too(env):
    seed(key="vidOLDAPP", creator=CREATOR_A)
    age("vidOLDAPP", 8)
    night = NOW.replace(hour=5)       # 21:00 Pacific: window closed
    _c, summary, api = engage(env, now=night)
    assert store().get("vidOLDAPP")["trash_reason"] == ye.REASON_STALE


def test_a_stale_draft_in_a_dry_run_is_reported_and_not_moved(env):
    seed(key="vidOLDAPP", creator=CREATOR_A)
    age("vidOLDAPP", 8)
    engage(env, dry_run=True)
    assert store().get("vidOLDAPP")["status"] == post_store.GENERATED
    assert any("would move" in x and "STALE" in x for x in env["lines"])


@pytest.mark.parametrize("published,stale", [
    (None, False), ("garbage", False), ("2026-11-10T00:00:00Z", True)])
def test_stale_video_needs_a_real_old_date(published, stale):
    rec = {"youtube": {"kind": ye.KIND_VIDEO, "published_at": published}}
    assert ye.stale_video(rec, NOW) is stale
    assert ye.stale_video({"youtube": {"kind": ye.KIND_REPLY,
                                       "published_at": "2020-01-01T00:00:00Z"}}, NOW) is False


# ── the dashboard and the CLI ───────────────────────────────────────────────

def test_status_view_reports_the_tiers_the_target_and_the_rotation(env):
    set_eng(env, watch_list=[entry(1, subs=6000), entry(2, subs=900, tier="reach",
                                                        source="growth:q"),
                             {"channel_id": cid(3), "title": "old", "subscribers": 15000,
                              "added_at": "2026-11-01T00:00:00Z"}])
    v = ye.status_view(PROFILE, now=NOW)
    assert (v["watch_target"], v["watch_collab"], v["watch_reach"]) == (150, 2, 1)
    assert v["read_per_run"] == 40 and v["collab_goal"] == 40
    assert [e["tier"] for e in v["watch_list"]] == ["collab", "reach", "collab"]


def test_the_dashboard_remove_route_records_the_removal(env):
    from linkedin_automation import dashboard
    dashboard.app.config["TESTING"] = True
    c = dashboard.app.test_client()
    res = c.post("/api/youtube/%s/watch/remove" % PROFILE, json={"channel_id": CREATOR_A})
    assert res.status_code == 200 and res.get_json()["removed"] is True
    assert ye.engage_config(PROFILE).removed_channels == (CREATOR_A,)


def test_the_page_carries_the_watch_line_the_tier_and_the_removal_warning():
    from linkedin_automation import dashboard
    html = open(os.path.join(os.path.dirname(dashboard.__file__), "templates",
                             "dashboard.html"), encoding="utf-8").read()
    assert "Watch list: ${(data.watch_list || []).length} of ${data.watch_target} channels" in html
    assert "(collab ${data.watch_collab}, reach ${data.watch_reach}); read ${data.read_per_run} a morning" in html
    assert "toggleYoutubeWatchSort" in html and "last upload" in html
    assert "automatic growth never re-adds a removed channel" in html


def test_the_cli_runs_youtube_grow_and_passes_max_units(env, monkeypatch):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "tools"))
    import run_scheduled_posts as cli
    seen = []
    monkeypatch.setattr(cli.ye, "grow_watch_list",
                        lambda p, **kw: seen.append((p, kw)) or (0, {}))
    for argv in (["youtube-grow", "--dry-run"], ["youtube-grow", "--max-units", "120"]):
        monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py"] + argv
                            + ["--profile", PROFILE])
        assert cli.main() == 0
    for _p, kw in seen:
        assert kw.pop("out") is print
    assert seen == [(PROFILE, {"dry_run": True, "max_units": None}),
                    (PROFILE, {"dry_run": False, "max_units": 120})]


def test_the_watch_command_prints_each_channels_tier(env, monkeypatch, capsys):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "tools"))
    import run_scheduled_posts as cli
    set_eng(env, watch_list=[entry(1, subs=6000)])
    monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", "youtube-watch",
                                      "--profile", PROFILE])
    assert cli.main() == 0
    assert "collab" in capsys.readouterr().out
