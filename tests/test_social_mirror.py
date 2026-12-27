"""S1b (D-056, DEC-112(4)): social-mirror queues each public YouTube Short to
the profile's mirrored Instagram and TikTok channels, one a day per platform.

YouTube is local state only (no Google call is made by the mirror); Buffer
and R2 are fakes at the transport, reused from the Instagram tests; conftest's
guards fail any real network access. All item names, captions and handles are
synthetic.
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from linkedin_automation import csv_pipeline as cp  # noqa: E402
from linkedin_automation import profile_manager as pm  # noqa: E402
from linkedin_automation import social_mirror as sm  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402
from tests.test_instagram_buffer import (  # noqa: E402
    ASSET_ID, HOSTED_VIDEO, AssetRecorder, Buffer, Recorder, write_mp4)

PROFILE = "mirrorp"
HANDLE = "tt_dev_account"
KEY_ENV = "BUFFER_API_KEY_TTMIRROR"
# 07:00 Pacific on 2027-01-10: before a 17:00-19:00 window.
NOW = datetime(2027, 1, 10, 15, 0, tzinfo=timezone.utc)
TODAY = "2027-01-10"
TOMORROW = "2027-01-11"


def youtube_md(caption, tags="#one #shorts"):
    return ("# Item\n\n## The item\n\n- **Caption (draft):** %s\n- **Tags:** %s\n"
            % (caption, tags))


class Env(object):
    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.data = tmp_path / "data"
        self.content = tmp_path / "content"
        self.vp = tmp_path / "vp"
        for d in (self.data, self.content, self.vp):
            d.mkdir()
        self.items = {}
        self.cfg = {"scheduled_posting": {"platforms": {
            "youtube": {"vp_brand": "brand", "vp_root": str(self.vp),
                        "channel_id": "UCtest", "content_root": str(self.content),
                        "publish_time": "12:00", "tz": "America/Los_Angeles"},
            "tiktok": {"buffer_channel_id": "chan", "identity_slug": HANDLE,
                       "buffer_api_key_env": KEY_ENV, "drain": False,
                       "cadence": {"per_day": 1, "windows": {"1": ["afternoon"]}},
                       "mirror": {"from": "2027-01-01",
                                  "time_window": "17:00-19:00"}}}}}
        monkeypatch.setattr(pm, "DATA_ROOT", str(self.data))
        monkeypatch.setattr(pm, "get_profile_config", lambda name=None: self.cfg)
        monkeypatch.setattr(pm, "load_profiles",
                            lambda: {"profiles": {PROFILE: {}}, "default": None})
        monkeypatch.setenv(KEY_ENV, "fake-test-key")
        monkeypatch.delenv("PRODUCTION_IDENTITY_SLUGS", raising=False)
        monkeypatch.delenv("LINKEDIN_ALLOW_PRODUCTION", raising=False)
        self.lines = []
        self.buffer = None

    @property
    def mirror(self):
        return self.cfg["scheduled_posting"]["platforms"]["tiktok"]["mirror"]

    def item(self, name, publish_at, status=yt.UPLOADED, caption="A caption.",
             tags="#one #shorts", width=1080, height=1920):
        folder = self.content / name
        folder.mkdir()
        mp4 = write_mp4(folder / (name + "-vertical.mp4"), width=width,
                        height=height)
        (folder / "youtube.md").write_text(youtube_md(caption, tags), encoding="utf-8")
        rec = yt.new_record(name, NOW, status=status, publish_at=publish_at,
                            source_folder=str(folder), media_path=mp4,
                            video_id="V-" + name)
        self.items[name] = rec
        yt.save_state(PROFILE, {"version": 1, "items": self.items})
        return mp4

    def run(self, now=NOW, dry_run=False, platform=None):
        self.buffer = Buffer()
        self.assets = AssetRecorder(ASSET_ID)
        self.lines = []
        kw = {"session": self.buffer, "upload_video": Recorder(HOSTED_VIDEO),
              "upload_asset": self.assets,
              "fetch_channel": lambda cid, key=None, session=None: {
                  "id": cid, "name": HANDLE, "service": "tiktok",
                  "organizationId": "org"}}
        return sm.run(PROFILE, platform=platform, dry_run=dry_run, now=now,
                      out=self.lines.append, schedule_kw=kw)

    def state(self, platform="tiktok"):
        return cp.PipelineState(profile_name=PROFILE, platform=platform)

    def mirrored(self, platform="tiktok"):
        return sorted((r["row"]["date"], r["row"]["source_item"], r["status"])
                      for r in self.state(platform).rows.values())


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def _ago(days, hour=20):
    return (NOW - timedelta(days=days)).replace(hour=hour).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


# ─── queue and send ────────────────────────────────────────────────────────

def test_a_public_short_is_queued_for_today_and_sent_by_id(env):
    mp4 = env.item("C-001-first", _ago(2))
    code, summary = env.run()
    assert code == sm.EXIT_OK, env.lines
    assert env.mirrored() == [(TODAY, "C-001-first", cp.SCHEDULED)]
    (sent,) = env.buffer.inputs
    assert sent["assets"] == [{"video": {"id": ASSET_ID}}]
    assert sent["text"] == "A caption.\n\n#one"     # #shorts dropped, verbatim else
    assert "metadata" not in sent
    (rec,) = env.state().rows.values()
    assert rec["row"]["video_path"] == mp4 and rec["row"]["time_window"] == "17:00-19:00"
    assert "  MIRROR tiktok %s: C-001-first" % TODAY in env.lines
    assert env.lines[-1] == "social-mirror %s: tiktok queued 1, sent 1, skipped 0" % PROFILE


def test_only_public_items_mirror(env):
    env.item("C-001-sched", _ago(-3), status=yt.UPLOADED)   # private until later
    env.item("C-002-queued", None, status=yt.QUEUED)
    env.item("C-003-retired", _ago(5), status=yt.RETIRED)
    env.item("C-004-failed", _ago(5), status=yt.FAILED)
    code, _s = env.run()
    assert code == sm.EXIT_OK and env.mirrored() == [] and env.buffer.inputs == []
    env.item("C-005-live", _ago(1))
    env.run()
    assert env.mirrored() == [(TODAY, "C-005-live", cp.SCHEDULED)]


def test_mirror_from_is_respected(env):
    env.item("C-001-before", "2026-12-31T20:00:00Z")   # 12:00 PT on Dec 31
    env.run()
    assert env.mirrored() == []
    env.item("C-002-on-the-day", "2027-01-01T20:00:00Z")
    env.run()
    assert env.mirrored() == [(TODAY, "C-002-on-the-day", cp.SCHEDULED)]


def test_mirror_from_is_a_local_date(env):
    # 2027-01-01T05:00Z is still Dec 31 in Los Angeles.
    env.item("C-001-utc-new-year", "2027-01-01T05:00:00Z")
    env.run()
    assert env.mirrored() == []


def test_one_a_day_and_the_oldest_first(env):
    env.item("C-002-newer", _ago(1))
    env.item("C-001-older", _ago(3))
    env.run()
    assert env.mirrored() == [(TODAY, "C-001-older", cp.SCHEDULED)]
    code, summary = env.run(now=NOW + timedelta(hours=1))
    assert env.mirrored() == [(TODAY, "C-001-older", cp.SCHEDULED)]
    assert summary["platforms"]["tiktok"]["queued"] == 0 and env.buffer.inputs == []


def test_an_already_mirrored_item_is_not_queued_again(env):
    env.item("C-001-older", _ago(3))
    env.item("C-002-newer", _ago(1))
    env.run()
    env.run(now=NOW + timedelta(days=1))
    assert env.mirrored() == [(TODAY, "C-001-older", cp.SCHEDULED),
                              (TOMORROW, "C-002-newer", cp.SCHEDULED)]
    env.run(now=NOW + timedelta(days=2))
    assert len(env.mirrored()) == 2


def test_a_caption_over_the_limit_is_skipped_with_the_reason(env):
    env.item("C-001-long", _ago(3), caption="x" * 2300)
    env.item("C-002-fine", _ago(2))
    env.run()
    assert env.mirrored() == [(TODAY, "C-002-fine", cp.SCHEDULED)]
    skip = [line for line in env.lines if line.startswith("  SKIP tiktok C-001-long")]
    assert skip and "too long for TikTok" in skip[0]
    assert env.lines[-1].endswith("queued 1, sent 1, skipped 1")


def test_an_item_with_no_caption_or_a_flat_video_is_skipped(env):
    env.item("C-001-flat", _ago(4), width=1920, height=1080)
    env.item("C-002-nocap", _ago(3), caption="")
    env.run()
    assert env.mirrored() == []
    text = "\n".join(env.lines)
    assert "SKIP tiktok C-002-nocap: youtube.md has no Caption (draft) field" in text
    # A horizontal file is not a vertical mp4 to find_vertical_mp4's caller:
    # read_video refuses it with its reason.
    assert "SKIP tiktok C-001-flat" in text and "vertical video" in text


def test_the_window_rolls_to_tomorrow_once_it_has_begun(env):
    env.item("C-001-a", _ago(3))
    late = datetime(2027, 1, 11, 2, 30, tzinfo=timezone.utc)   # 18:30 PT, Jan 10
    env.run(now=late)
    assert env.mirrored() == [(TOMORROW, "C-001-a", cp.SCHEDULED)]


def test_after_the_window_ends_it_is_tomorrow_too(env):
    env.item("C-001-a", _ago(3))
    after = datetime(2027, 1, 11, 4, 0, tzinfo=timezone.utc)   # 20:00 PT, Jan 10
    env.run(now=after)
    assert env.mirrored() == [(TOMORROW, "C-001-a", cp.SCHEDULED)]
    # The next morning, a row is already dated today: nothing more.
    env.item("C-002-b", _ago(2))
    env.run(now=NOW + timedelta(days=1))
    assert [m[1] for m in env.mirrored()] == ["C-001-a"]


# ─── dry run, no mirror, bad config ────────────────────────────────────────

def test_a_dry_run_writes_nothing_and_sends_nothing(env):
    env.item("C-001-a", _ago(3))
    path = env.state().path
    code, summary = env.run(dry_run=True)
    assert code == sm.EXIT_OK
    assert not os.path.exists(path) and env.buffer.inputs == []
    assert "  MIRROR tiktok %s: C-001-a (dry run)" % TODAY in env.lines
    assert summary["platforms"]["tiktok"]["queued"] == 1


def test_no_mirror_means_nothing_runs(env):
    del env.cfg["scheduled_posting"]["platforms"]["tiktok"]["mirror"]
    env.item("C-001-a", _ago(3))
    code, summary = env.run()
    assert code == sm.EXIT_OK and summary["platforms"] == {}
    assert "no platform is wired for mirroring" in env.lines[-1]
    assert not os.path.exists(env.state().path)


@pytest.mark.parametrize("mirror, words", [
    ("yes", "mirror must be an object"),
    ({"from": "2027-13-01", "time_window": "17:00-19:00"}, "mirror.from must be a date"),
    ({"time_window": "17:00-19:00"}, "mirror.from must be a date"),
    ({"from": "2027-01-01", "time_window": "afternoon"}, "mirror.time_window must be"),
    ({"from": "2027-01-01", "time_window": "19:00-17:00"}, "mirror.time_window must be"),
    ({"from": "2027-01-01", "time_window": "17:00-19:00", "per_day": 2},
     "unknown key(s) per_day"),
])
def test_a_bad_mirror_is_a_config_error_naming_the_key(env, mirror, words):
    env.cfg["scheduled_posting"]["platforms"]["tiktok"]["mirror"] = mirror
    code, summary = env.run()
    assert code == sm.EXIT_REFUSED
    assert "scheduled_posting.platforms.tiktok.mirror" in summary["refused"]
    assert words in summary["refused"]


def test_an_unwired_platform_queues_nothing(env):
    del env.cfg["scheduled_posting"]["platforms"]["tiktok"]["buffer_channel_id"]
    env.item("C-001-a", _ago(3))
    code, summary = env.run()
    assert code == sm.EXIT_REFUSED and env.mirrored() == []
    assert "refused" in env.lines[-1]


def test_the_preflight_still_guards_the_send(env):
    env.cfg["scheduled_posting"]["platforms"]["tiktok"]["drain"] = None
    env.item("C-001-a", _ago(3))
    code, summary = env.run()
    assert code == sm.EXIT_REFUSED and env.buffer.inputs == []
    assert "drain must be false" in summary["platforms"]["tiktok"]["refused"]


def test_platform_filter(env):
    env.item("C-001-a", _ago(3))
    code, summary = env.run(platform="instagram")
    assert code == sm.EXIT_OK and summary["platforms"] == {}
    code, summary = env.run(platform="pinterest")
    assert code == sm.EXIT_REFUSED


# ─── youtube-schedule runs it ──────────────────────────────────────────────

def _main(monkeypatch, argv, mirror_run):
    import tools.run_scheduled_posts as rsp
    calls = []
    monkeypatch.setattr(rsp.ys, "apply_priorities", lambda *a, **k: (0, {}))
    monkeypatch.setattr(rsp.yt, "schedule", lambda *a, **k: calls.append("yt") or (0, {}))
    monkeypatch.setattr(rsp.ys, "fill_links", lambda *a, **k: (0, {}))

    def fake_run(profile, **kw):
        calls.append(("mirror", profile, kw.get("dry_run", False)))
        return mirror_run()
    monkeypatch.setattr(rsp.social_mirror, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py"] + argv)
    return rsp.main(), calls


def test_youtube_schedule_runs_the_mirror_when_a_platform_has_one(env, monkeypatch):
    code, calls = _main(monkeypatch, ["youtube-schedule", "--profile", PROFILE],
                        lambda: (0, {}))
    assert code == 0 and calls == ["yt", ("mirror", PROFILE, False)]


def test_youtube_schedule_survives_the_mirror_failing(env, monkeypatch, capsys):
    def boom():
        raise RuntimeError("mirror broke")
    code, calls = _main(monkeypatch, ["youtube-schedule", "--profile", PROFILE], boom)
    assert code == 0 and calls[-1] == ("mirror", PROFILE, False)
    assert "social-mirror %s: FAILED (RuntimeError: mirror broke)" % PROFILE \
        in capsys.readouterr().out
    code, calls = _main(monkeypatch, ["youtube-schedule", "--profile", PROFILE],
                        lambda: (1, {}))
    assert code == 0
    assert "exited 1; youtube-schedule's exit code is unchanged" in capsys.readouterr().out


def test_youtube_schedule_dry_run_and_no_mirror_do_not_run_it(env, monkeypatch):
    code, calls = _main(monkeypatch, ["youtube-schedule", "--profile", PROFILE,
                                      "--dry-run"], lambda: (0, {}))
    assert calls == ["yt"]
    del env.cfg["scheduled_posting"]["platforms"]["tiktok"]["mirror"]
    code, calls = _main(monkeypatch, ["youtube-schedule", "--profile", PROFILE],
                        lambda: (0, {}))
    assert calls == ["yt"]


def test_the_social_mirror_command(env, monkeypatch):
    code, calls = _main(monkeypatch, ["social-mirror", "--profile", PROFILE,
                                      "--dry-run"], lambda: (0, {}))
    assert calls == [("mirror", PROFILE, True)]


def test_the_cli_passes_platform_only_when_given(env, monkeypatch):
    import tools.run_scheduled_posts as rsp
    seen = []
    monkeypatch.setattr(rsp.social_mirror, "run",
                        lambda profile, **kw: seen.append(kw["platform"]) or (0, {}))
    for argv in (["social-mirror", "--profile", PROFILE],
                 ["social-mirror", "--profile", PROFILE, "--platform", "tiktok"],
                 ["social-mirror", "--profile", PROFILE, "--platform", "linkedin"]):
        monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py"] + argv)
        assert rsp.main() == 0
    # An explicit linkedin is passed on, and social_mirror.run refuses it.
    assert seen == [None, "tiktok", "linkedin"]
