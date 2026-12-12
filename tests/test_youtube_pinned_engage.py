"""R11 (D-044, DEC-091(5)): an approved pinned comment posts as our channel on
our own video, outside the daily cap, the gap and the window; the no-promotion
rule is skipped for it; an unapproved one never posts. The engage run also
carries the 3-hour link guard.

Google is the fake from ``test_youtube_engage``; its fixture holds the
network guard and a frozen clock.
"""

import random
import sys
import os
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import post_store  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_engage as ye  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
import test_youtube_engage as base  # noqa: E402
from test_youtube_engage import (  # noqa: E402
    NOW, OURS, PROFILE, FakeApi, inserted, ledger_with, live, pt, store)

env = base.env

TEXT = "Part 2: https://youtu.be/abc\nThe full story in one video: https://youtu.be/def"


def seed_pinned(video_id="ourVID1", approve=True, text=TEXT):
    rec = {"id": "C-030-x", "video_id": video_id, "title": "Our short",
           "publish_at": yt.utc_z(NOW - timedelta(hours=3))}
    s = store()
    cfg = yt.youtube_config(PROFILE)
    r = ys.pinned_record(rec, text, cfg, NOW)
    s.posts[r["key"]] = r
    if approve:
        assert s.approve(r["key"])
    s.save()
    return r["key"]


def run(env, api, now):
    return ye.engage(PROFILE, now=now, api=api, rng=random.Random(3), out=env["out"])


def test_an_approved_pinned_comment_posts_outside_the_window_cap_and_gap(env):
    key = seed_pinned()
    night = pt(23, 23)                       # outside 08:00-21:00
    ledger_with(*[live(night - timedelta(minutes=i), key="k%d" % i, video_id="v%d" % i)
                  for i in range(10)],       # the daily cap is used up
                next_allowed_at=yt.utc_z(night + timedelta(minutes=30)))   # in the gap
    api = FakeApi(env)
    code, summary = run(env, api, night)
    assert code == 0, env["lines"]
    assert inserted(api) == ["commentThreads.insert"]
    assert api.inserts[0] == ("ourVID1", TEXT)
    rec = store().get(key)
    assert rec["status"] == post_store.COMMENTED and rec["youtube"]["comment_id"]
    led = ye.load_ledger(PROFILE)
    # Posting it did not move the gap, and it does not count toward the cap.
    assert led["next_allowed_at"] == yt.utc_z(night + timedelta(minutes=30))
    assert ye.used_today(led, ye.KIND_VIDEO, night) == 10


def test_an_unapproved_pinned_comment_never_posts(env):
    seed_pinned(approve=False)
    api = FakeApi(env)
    code, summary = run(env, api, NOW)
    assert inserted(api) == [] and summary["not_approved"] == 1


def test_the_no_promotion_rule_is_skipped_only_for_pinned(env):
    key = seed_pinned(approve=False, text="Subscribe! https://youtu.be/abc #horror")
    rec = store().get(key)
    assert ye.approve_refusal(PROFILE, rec, rec["comment"]) is None
    other = dict(rec, youtube=dict(rec["youtube"], kind=ye.KIND_VIDEO))
    assert ye.approve_refusal(PROFILE, other, rec["comment"]) is not None


def test_a_pinned_comment_already_on_the_video_is_not_posted_again(env):
    key = seed_pinned()
    api = FakeApi(env)
    api.video_threads["ourVID1"] = [[{"comment_id": "jeffs", "thread_id": "jeffs",
                                      "author_channel_id": OURS}]]
    run(env, api, NOW)
    assert inserted(api) == []
    assert store().get(key)["youtube"]["outcome"] == ye.ALREADY


def test_engage_runs_the_link_guard(env, monkeypatch):
    seen = []
    monkeypatch.setattr(ys, "guard_links",
                        lambda p, **k: (seen.append((p, k["now"])), [])[1])
    run(env, FakeApi(env), NOW)
    assert seen == [(PROFILE, NOW)]
