"""D-066 Q4: the engage run re-reads posted comments by id at 24 h and 72 h,
and ``engage-report`` summarises them, read only.

Google is the fake from ``test_youtube_engage`` (its fixture holds the network
guard, a frozen clock, and the check that every call was charged to both
ledgers first). All data is synthetic.
"""

import json
import os
import sys
from datetime import timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import post_store  # noqa: E402
from linkedin_automation import youtube_api  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_engage as ye  # noqa: E402
import test_youtube_engage as base  # noqa: E402
from test_youtube_engage import (  # noqa: E402
    NOW, PROFILE, FakeApi, ledger_with, quota_entries, usage_lines)

env = base.env
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class RecheckApi(FakeApi):
    """FakeApi plus scripted by-id reads. ``by_id``: comment id -> what
    comments.list returns for it (absent = not returned)."""

    def __init__(self, env, **kw):
        super().__init__(env, **kw)
        self.by_id = {}
        self.threads_by_id = {}
        self.id_batches = []
        self.listing_pages = {}   # video id -> [[thread, ...], ...]
        self.by_id_error = None

    def comments_by_id(self, service, ids):
        self._check("comments.list recheck")
        self.calls.append("comments.list recheck")
        assert 1 <= len(ids) <= 50
        self.id_batches.append(list(ids))
        if self.by_id_error:
            raise self.by_id_error
        return {i: dict(self.by_id[i]) for i in ids if i in self.by_id}

    def comment_threads_by_id(self, service, ids):
        self._check("commentThreads.list recheck")
        self.calls.append("commentThreads.list recheck")
        assert 1 <= len(ids) <= 50
        return {i: dict(self.threads_by_id[i]) for i in ids if i in self.threads_by_id}

    def comment_threads_page(self, service, video_id=None, related_channel_id=None,
                             page_token=None, order="time", max_results=100):
        if video_id in self.listing_pages:
            self._check("commentThreads.list recheck-listing")
            self.calls.append("listing %s" % video_id)
            pages = self.listing_pages[video_id]
            i = int(page_token or 0)
            return pages[i], (str(i + 1) if i + 1 < len(pages) else None)
        return super().comment_threads_page(service, video_id, related_channel_id,
                                            page_token, order, max_results)


def posted(n, hours_ago, kind=ye.KIND_PINNED, outcome=ye.POSTED_HELD, video_id=None,
           now=NOW, **extra):
    e = {"at": yt.utc_z(now - timedelta(hours=hours_ago)), "key": "k%d" % n,
         "kind": kind, "video_id": video_id or "vid%d" % n, "creator": None,
         "outcome": outcome, "comment_id": "c%d" % n, "live": True}
    e.update(extra)
    return e


def published(likes=0):
    return {"like_count": likes, "moderation_status": "published"}


def run(env, api, now=NOW, dry_run=False):
    code, summary = ye.engage(PROFILE, dry_run=dry_run, now=now, api=api, out=env["out"])
    return code, summary


def entries():
    return ye.load_ledger(PROFILE)["comments"]


def recheck_calls(api):
    return [c for c in api.calls if c == "comments.list recheck"]


# ── the schedule ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("hours,checks,due", [
    (23.9, None, None),                    # not before 24 h
    (24, None, "24h"),
    (30, {"24h": {}}, None),               # already checked at 24 h
    (71, {"24h": {}}, None),
    (72, {"24h": {}}, "72h"),
    (80, None, "72h"),                     # past 72 h: the 72 h check only
    (200, {"72h": {}}, None),              # each label once
])
def test_recheck_due_schedule(hours, checks, due):
    e = posted(1, hours)
    if checks is not None:
        e["checks"] = checks
    assert ye.recheck_due(e, NOW) == due


def test_only_posted_comments_with_an_id_are_due():
    assert ye.recheck_due(posted(1, 30, outcome=ye.FAILED), NOW) is None
    assert ye.recheck_due(posted(1, 30, outcome=ye.ALREADY), NOW) is None
    assert ye.recheck_due(posted(1, 30, comment_id=None), NOW) is None
    assert ye.recheck_due(posted(1, 30, outcome=ye.POSTED_VISIBLE), NOW) == "24h"


def test_each_comment_is_read_once_at_24h_and_once_at_72h(env):
    ledger_with(posted(1, 25))
    api = RecheckApi(env)
    api.by_id["c1"] = published(likes=2)
    api.threads_by_id["c1"] = {"total_reply_count": 1, "like_count": 2}
    code, summary = run(env, api)
    assert code == ye.EXIT_OK and len(recheck_calls(api)) == 1
    check = entries()[0]["checks"]["24h"]
    assert check["visible"] is True and check["like_count"] == 2
    assert check["reply_count"] == 1 and check["at"] == yt.utc_z(NOW)
    assert check["age_h"] == 25.0 and "72h" not in entries()[0]["checks"]
    assert summary["recheck"]["checked"] == 1

    api2 = RecheckApi(env)                       # same hour: not read again
    run(env, api2, now=NOW + timedelta(hours=1))
    assert recheck_calls(api2) == [] and api2.calls == []

    api3 = RecheckApi(env)                       # 72 h
    api3.by_id["c1"] = published(likes=5)
    run(env, api3, now=NOW + timedelta(hours=48))
    assert len(recheck_calls(api3)) == 1
    checks = entries()[0]["checks"]
    assert checks["72h"]["like_count"] == 5 and checks["24h"]["like_count"] == 2

    api4 = RecheckApi(env)                       # never again
    run(env, api4, now=NOW + timedelta(days=10))
    assert api4.calls == []


def test_nothing_due_makes_no_call(env):
    ledger_with(posted(1, 5), posted(2, 30, outcome=ye.FAILED))
    api = RecheckApi(env)
    code, summary = run(env, api)
    assert code == ye.EXIT_OK and api.calls == [] and quota_entries() == []
    assert summary["recheck"]["due"] == 0


def test_old_entries_without_check_fields_read_as_missing(env):
    old = posted(1, 24 * 30)
    assert "checks" not in old
    ledger_with(old)
    api = RecheckApi(env)
    api.by_id["c1"] = published()
    run(env, api)
    assert set(entries()[0]["checks"]) == {"72h"}


# ── batching, the cap, the quota ────────────────────────────────────────────

def test_51_ids_are_two_calls(env):
    ledger_with(*[posted(i, 30) for i in range(51)])
    api = RecheckApi(env)
    run(env, api)
    assert [len(b) for b in api.id_batches] == [50, 1]
    assert all("24h" in e["checks"] for e in entries())


def test_at_most_100_ids_a_run(env):
    ledger_with(*[posted(i, 30) for i in range(130)])
    api = RecheckApi(env)
    _c, summary = run(env, api)
    assert [len(b) for b in api.id_batches] == [50, 50]
    assert sum(1 for e in entries() if "checks" in e) == 100
    api2 = RecheckApi(env)
    run(env, api2)
    assert [len(b) for b in api2.id_batches] == [30]


def test_every_call_is_charged_one_unit_to_the_quota_ledger(env):
    ledger_with(*[posted(i, 30) for i in range(51)])
    api = RecheckApi(env)
    for i in range(51):
        api.by_id["c%d" % i] = published()
    _c, summary = run(env, api)
    q = [x for x in quota_entries() if "recheck" in x["op"]]
    # two comments.list (50 + 1) and two commentThreads.list for reply counts
    assert [x["op"] for x in q] == ["comments.list recheck", "commentThreads.list recheck"] * 2
    assert all(x["units"] == ye.LIST_UNITS == 1 for x in q)
    assert summary["recheck"]["units"] == 4
    paid = [u for u in usage_lines(env) if "recheck" in u["endpoint"]]
    assert len(paid) == 4          # FakeApi also asserts each was written first


def test_listing_reads_are_capped_per_run(env):
    ledger_with(*[posted(i, 30, kind=ye.KIND_VIDEO) for i in range(25)])
    due = ye.due_rechecks(ye.load_ledger(PROFILE), NOW)
    assert len(due) == ye.RECHECK_MAX_LISTINGS == 20


# ── visibility, both directions ─────────────────────────────────────────────

@pytest.mark.parametrize("returned,visible,why", [
    ({"like_count": 3, "moderation_status": "published"}, True, "published"),
    ({"like_count": 0, "moderation_status": "heldForReview"}, False, "heldForReview"),
    ({"like_count": 0, "moderation_status": "likelySpam"}, False, "likelySpam"),
    (None, False, "not_returned"),
])
def test_visibility_from_the_moderation_status(env, returned, visible, why):
    ledger_with(posted(1, 30))
    api = RecheckApi(env)
    if returned:
        api.by_id["c1"] = returned
    run(env, api)
    check = entries()[0]["checks"]["24h"]
    assert check["visible"] is visible and check["why"] == why
    if returned is None:
        assert check["like_count"] is None and check["reply_count"] is None


def _thread(cid, hours_ago, replies=0):
    return {"comment_id": cid, "thread_id": cid, "total_reply_count": replies,
            "published_at": yt.utc_z(NOW - timedelta(hours=hours_ago))}


def test_no_moderation_status_found_in_the_public_listing_is_visible(env):
    ledger_with(posted(1, 30, kind=ye.KIND_VIDEO, video_id="theirs"))
    api = RecheckApi(env)
    api.by_id["c1"] = {"like_count": 4, "moderation_status": None}
    api.listing_pages["theirs"] = [[_thread("x1", 1), _thread("x2", 20)],
                                   [_thread("c1", 30, replies=2), _thread("x3", 40)]]
    run(env, api)
    check = entries()[0]["checks"]["24h"]
    assert check["visible"] is True and check["why"] == "in_public_listing"
    assert check["like_count"] == 4 and check["reply_count"] == 2
    assert api.calls.count("listing theirs") == 2


def test_no_moderation_status_and_listing_passed_it_is_not_visible(env):
    ledger_with(posted(1, 30, kind=ye.KIND_VIDEO, video_id="theirs"))
    api = RecheckApi(env)
    api.by_id["c1"] = {"like_count": 0, "moderation_status": None}
    # page 1 already reaches threads older than ours: stop, not there
    api.listing_pages["theirs"] = [[_thread("x1", 2), _thread("x2", 50)],
                                   [_thread("x3", 60)]]
    run(env, api)
    check = entries()[0]["checks"]["24h"]
    assert check["visible"] is False and check["why"] == "not_in_public_listing"
    assert api.calls.count("listing theirs") == 1


def test_a_listing_that_cannot_tell_is_unknown_not_false(env):
    ledger_with(posted(1, 30, kind=ye.KIND_VIDEO, video_id="busy"))
    api = RecheckApi(env)
    api.by_id["c1"] = {"like_count": 0, "moderation_status": None}
    api.listing_pages["busy"] = [[_thread("x%d" % i, 1)] for i in range(5)]
    run(env, api)
    check = entries()[0]["checks"]["24h"]
    assert check["visible"] is None and check["why"] == "listing_inconclusive"
    assert api.calls.count("listing busy") == ye.RECHECK_LIST_PAGES


def test_a_reply_without_status_uses_its_parents_replies(env):
    ledger_with(posted(1, 30, kind=ye.KIND_REPLY, comment_id="par.rep1"),
                posted(2, 30, kind=ye.KIND_REPLY, comment_id="par2.rep2"))
    api = RecheckApi(env)
    api.by_id["par.rep1"] = {"like_count": 1, "moderation_status": None}
    api.by_id["par2.rep2"] = {"like_count": 0, "moderation_status": None}
    api.replies["par"] = [{"id": "par.rep1"}]
    api.replies["par2"] = [{"id": "other"}]
    run(env, api)
    a, b = entries()
    assert a["checks"]["24h"]["visible"] is True
    assert b["checks"]["24h"]["visible"] is False
    assert a["checks"]["24h"]["reply_count"] is None    # replies have no replies
    assert "commentThreads.list recheck" not in api.calls


# ── dry run, errors ─────────────────────────────────────────────────────────

def test_dry_run_makes_no_call_and_writes_nothing(env):
    ledger_with(posted(1, 30), posted(2, 80))
    before = open(ye.ledger_path(PROFILE), encoding="utf-8").read()
    api = RecheckApi(env)
    code, summary = run(env, api, dry_run=True)
    assert code == ye.EXIT_OK and api.calls == [] and quota_entries() == []
    assert open(ye.ledger_path(PROFILE), encoding="utf-8").read() == before
    assert any("WOULD RECHECK: 2" in x and "1 at 24h, 1 at 72h" in x for x in env["lines"])


def test_a_recheck_error_is_reported_and_does_not_undo_the_post(env):
    key = base.seed("vidNEW1")
    ledger_with(posted(1, 30))
    api = RecheckApi(env)
    api.by_id_error = youtube_api.YouTubeApiError("comments.list failed: 500")
    code, summary = run(env, api)
    assert summary["posted"] == key                       # the post stands
    assert base.store().get(key)["status"] == post_store.COMMENTED
    assert code == ye.EXIT_ERROR
    assert "500" in summary["recheck"]["error"]
    led = entries()
    assert "checks" not in led[0]                          # nothing recorded
    assert any(e.get("key") == key for e in led)          # the new post's entry kept
    assert any("RECHECK FAILED" in x for x in env["lines"])


def test_a_quota_refusal_on_the_recheck_is_reported(env):
    ledger_with(posted(1, 30))
    yt.charge(PROFILE, yt.load_quota(PROFILE), NOW, 10000, "synthetic filler", None,
              limit=10000)                          # today's quota is spent
    api = RecheckApi(env)
    code, summary = run(env, api)
    assert code == ye.EXIT_ERROR and "quota" in summary["recheck"]["error"]
    assert recheck_calls(api) == [] and "checks" not in entries()[0]


# ── engage-report ───────────────────────────────────────────────────────────

def _chk(visible, likes, replies):
    return {"at": "x", "visible": visible, "like_count": likes, "reply_count": replies}


#: Thursday 2026-11-26, so "30 h ago" is in the same ISO week.
RNOW = NOW + timedelta(days=3)


def report_fixture():
    """Synthetic: the week of RNOW (2026-W48) and the week before."""
    def rp(n, hours, **kw):
        return posted(n, hours, now=RNOW, **kw)
    comments = [
        rp(1, 30, kind=ye.KIND_VIDEO, video_id="vA",
           checks={"24h": _chk(True, 3, 1), "72h": _chk(True, 5, 2)}),
        rp(2, 30, kind=ye.KIND_VIDEO, video_id="vB", checks={"24h": _chk(False, 0, 0)}),
        rp(3, 2, kind=ye.KIND_VIDEO, video_id="vC"),           # not checked yet
        rp(4, 30, kind=ye.KIND_PINNED, video_id="vP", outcome=ye.POSTED_VISIBLE,
           checks={"24h": _chk(None, 1, None)}),
        rp(5, 24 * 8, kind=ye.KIND_REPLY, video_id="vP", checks={"72h": _chk(True, 7, None)}),
        rp(6, 30, kind=ye.KIND_VIDEO, outcome=ye.FAILED),     # never counted
        rp(7, 24 * 40, kind=ye.KIND_VIDEO),                    # outside 14 days
    ]
    posts = {
        "k1": {"comment": "synthetic comment one", "youtube": {"video_id": "vA",
                                                                "title": "Synthetic A"}},
        "k2": {"comment": "synthetic comment two", "youtube": {"video_id": "vB",
                                                                "title": "Synthetic B"}},
        "k4": {"comment": "synthetic pinned", "youtube": {"video_id": "vP",
                                                          "title": "Our synthetic video"}},
        "k5": {"comment": "synthetic reply", "youtube": {"video_id": "vP"}},
        "g1": {"trash_reason": ye.REASON_YOUTUBE_GATE, "skip_reason": "off_topic",
               "youtube": {"gate": {"at": yt.utc_z(RNOW - timedelta(hours=3))}}},
        "g2": {"trash_reason": ye.REASON_YOUTUBE_GATE, "skip_reason": "off_topic",
               "youtube": {"gate": {"at": yt.utc_z(RNOW - timedelta(hours=4))}}},
        "g3": {"trash_reason": ye.REASON_YOUTUBE_GATE, "skip_reason": "not_english",
               "youtube": {"gate": {"at": yt.utc_z(RNOW - timedelta(hours=5))}}},
        "g4": {"trash_reason": ye.REASON_YOUTUBE_GATE, "skip_reason": "off_topic",
               "youtube": {"gate": {"at": yt.utc_z(RNOW - timedelta(days=30))}}},
    }
    return comments, posts


def test_report_totals_from_a_fixture_ledger():
    comments, posts = report_fixture()
    data = ye.report_data({"comments": comments}, posts, RNOW, days=14)
    this_week, last_week = ye._iso_week(RNOW), ye._iso_week(RNOW - timedelta(days=8))
    assert set(data["weeks"]) == {this_week, last_week}
    w = data["weeks"][this_week]
    v = w["kinds"][ye.KIND_VIDEO]
    assert v["posted"] == 3 and v["held_at_post"] == 3
    assert v["visible"]["24h"] == {"yes": 1, "no": 1, "unknown": 1}
    assert v["visible"]["72h"] == {"yes": 1, "no": 0, "unknown": 2}
    assert v["likes"] == 5 and v["likes_unknown"] == 1      # latest check: 72h for k1
    assert v["replies"] == 2 and v["replies_unknown"] == 1
    assert [t["text"] for t in v["top"]] == ["synthetic comment one", "synthetic comment two"]
    assert v["top"][0]["title"] == "Synthetic A"
    p = w["kinds"][ye.KIND_PINNED]
    assert p["visible"]["24h"] == {"yes": 0, "no": 0, "unknown": 1}   # None is unknown
    assert p["replies"] == 0 and p["replies_unknown"] == 1
    assert w["gate_skips"] == {"off_topic": 2, "not_english": 1}
    r = data["weeks"][last_week]["kinds"][ye.KIND_REPLY]
    assert r["posted"] == 1 and r["likes"] == 7
    assert r["top"][0]["title"] == "Our synthetic video"    # title found by video id


def test_report_is_read_only(env):
    comments, posts = report_fixture()
    ledger_with(*comments)
    spath = os.path.join(yt.channel_dir(PROFILE), "posts_db.json")
    with open(spath, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "posts": posts}, f)
    folder = yt.channel_dir(PROFILE)

    def snapshot():
        return {n: open(os.path.join(folder, n), "rb").read()
                for n in sorted(os.listdir(folder))}

    before, usage_before = snapshot(), usage_lines(env)
    lines = []
    code, data = ye.engage_report(PROFILE, days=14, now=RNOW, out=lines.append)
    assert code == ye.EXIT_OK
    assert snapshot() == before and usage_lines(env) == usage_before
    text = "\n".join(lines)
    assert "visible at 24h: 1 yes, 1 no, 1 unknown" in text
    assert "gate skips: off_topic 2, not_english 1" in text
    assert "synthetic comment one" in text and "Synthetic A" in text


def test_report_without_a_ledger_says_so(env):
    lines = []
    code, data = ye.engage_report(PROFILE, now=NOW, out=lines.append)
    assert code == ye.EXIT_OK and data == {"weeks": {}}
    assert "no engage ledger" in lines[0]
    assert not os.path.exists(ye.ledger_path(PROFILE))


def test_the_cli_runs_engage_report(env, monkeypatch, capsys):
    sys.path.insert(0, os.path.join(REPO, "tools"))
    import run_scheduled_posts as rsp
    ledger_with(*report_fixture()[0])
    monkeypatch.setattr(sys, "argv", ["rsp", "engage-report", "--profile", PROFILE,
                                      "--days", "60"])
    assert rsp.main() == 0
    assert "engage-report %s: last 60 days" % PROFILE in capsys.readouterr().out
