"""S1 (D-056, DEC-112): TikTok posts through Buffer, video only.

Buffer and R2 are fakes at the transport, reused from the Instagram tests;
conftest's guards fail any real network access. Every refusal is shown in
both directions: the row or overlay that is refused, and the one beside it
that is not.
"""

import dataclasses
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from linkedin_automation import channels  # noqa: E402
from linkedin_automation import content_calendar  # noqa: E402
from linkedin_automation import csv_pipeline as cp  # noqa: E402
from linkedin_automation import profile_manager as pm  # noqa: E402
from linkedin_automation import tiktok_channel as tt  # noqa: E402
from tests.test_instagram_buffer import (  # noqa: E402
    ASSET_ID, HOSTED_IMAGE, HOSTED_VIDEO, IMAGE, NOW, ORG, AssetRecorder, Buffer,
    Recorder, make_row, write_mp4)

HANDLE = "tt_dev_account"
GOOD_OVERLAY = {"buffer_channel_id": "chan", "identity_slug": HANDLE,
                "buffer_api_key_env": "BUFFER_API_KEY_TT", "drain": False,
                "cadence": {"per_day": 1, "windows": {"1": ["afternoon"]}}}


@pytest.fixture
def vertical(tmp_path):
    return write_mp4(tmp_path / "tt-vertical.mp4")


@pytest.fixture
def profile_cfg(monkeypatch):
    cfg = {"scheduled_posting": {"platforms": {"tiktok": dict(GOOD_OVERLAY)}}}
    monkeypatch.setattr(pm, "get_profile_config", lambda name=None: cfg)
    return cfg


def _fetch_channel(channel_id, key=None, session=None):
    return {"id": channel_id, "name": HANDLE, "service": "tiktok",
            "organizationId": ORG}


def _schedule(rows, state):
    buffer = Buffer()
    images, videos = Recorder(HOSTED_IMAGE), Recorder(HOSTED_VIDEO)
    assets = AssetRecorder(ASSET_ID)
    results = cp.schedule_pass(
        rows, "chan", state, key="tt-key", session=buffer, upload=images,
        upload_video=videos, upload_asset=assets, now=NOW, platform="tiktok",
        identity_slug=HANDLE, fetch_channel=_fetch_channel, profile_name="ttp",
        generate=lambda *a, **k: pytest.fail("nothing generates captions"))
    return results, buffer, images, videos, assets


def _state(tmp_path):
    return cp.PipelineState(path=str(tmp_path / "tiktok.json"), platform="tiktok")


def problems(row):
    return cp.validate_row(row, now=NOW, platform="tiktok")


# ─── the declaration ───────────────────────────────────────────────────────

def test_tiktok_is_a_buffer_overlay_channel_after_instagram():
    assert list(channels.REGISTRY) == ["linkedin", "x", "pinterest", "instagram",
                                       "tiktok"]
    c = channels.get("tiktok")
    assert (c.publisher, c.config_layout, c.key_env, c.identity_check,
            c.state_path, c.link_placement) == (
        channels.BUFFER, channels.OVERLAY, None, channels.BUFFER_HANDLE,
        channels.PLATFORM_DIR, channels.REFUSED)
    assert (c.text_limit.maximum, c.text_limit.unit, c.max_hashtags,
            c.video_max_bytes) == (2200, channels.UTF16, None, 10 ** 9)
    assert c.media_required and c.images_refused and c.metadata_builder is None


# ─── queue-time refusals, both directions ──────────────────────────────────

def test_a_video_row_passes(vertical):
    assert problems(make_row(video_path=vertical)) == []


def test_an_image_row_is_refused(vertical):
    assert problems(make_row(image_path=IMAGE)) == [
        "TikTok posts video only; remove image_path and give video_path."]


def test_a_row_with_no_video_is_refused():
    assert problems(make_row()) == ["TikTok needs a video (video_path)."]


def test_a_link_is_refused_not_dropped(vertical):
    assert problems(make_row(video_path=vertical)) == []
    found = problems(make_row(video_path=vertical, first_comment_link="https://a.b"))
    assert len(found) == 1 and "TikTok cannot carry a link" in found[0]


def test_a_horizontal_video_is_refused(tmp_path):
    found = problems(make_row(video_path=write_mp4(tmp_path / "h.mp4",
                                                   width=1920, height=1080)))
    assert len(found) == 1 and "a Reel needs a vertical video" in found[0]


def test_a_video_over_the_channel_cap_is_refused(vertical, monkeypatch):
    size = os.path.getsize(vertical)
    small = dataclasses.replace(channels.TIKTOK, video_max_bytes=size)
    monkeypatch.setitem(channels.REGISTRY, "tiktok", small)
    assert problems(make_row(video_path=vertical)) == []
    small = dataclasses.replace(channels.TIKTOK, video_max_bytes=size - 1)
    monkeypatch.setitem(channels.REGISTRY, "tiktok", small)
    found = problems(make_row(video_path=vertical))
    assert len(found) == 1 and "over the %d-byte limit" % (size - 1) in found[0]


def test_2200_utf16_units_pass_and_2201_are_refused(vertical):
    # An emoji outside the BMP is two UTF-16 units: 1099 of them plus two
    # letters is 2200 units but only 1101 code points.
    ok = "\U0001F600" * 1099 + "ab"
    assert len(ok.encode("utf-16-le")) // 2 == 2200
    assert problems(make_row(video_path=vertical, post_text=ok, tags="")) == []
    over = ok + "c"
    found = problems(make_row(video_path=vertical, post_text=over, tags=""))
    assert found == [
        "too long for TikTok: 2201 UTF-16 units against a 2200 limit. Shorten "
        "post_text, tags or the link - this is never truncated automatically."]


def test_hashtags_are_not_capped(vertical):
    tags = " ".join("#t%d" % i for i in range(40))
    assert problems(make_row(video_path=vertical, tags=tags)) == []


# ─── the createPost input, at the transport ────────────────────────────────

def test_a_tiktok_post_sends_one_video_id_and_no_metadata(tmp_path, vertical,
                                                          profile_cfg):
    state = _state(tmp_path)
    results, buffer, images, videos, assets = _schedule(
        [make_row(video_path=vertical)], state)
    assert [r["status"] for r in results] == [cp.SCHEDULED]
    (sent,) = buffer.inputs
    assert sent["assets"] == [{"video": {"id": ASSET_ID}}]
    assert "metadata" not in sent
    assert sent["text"] == "A caption.\n\n#one #two"
    assert sent["channelId"] == "chan"
    assert videos.calls == [(vertical, 10 ** 9)] and images.calls == []
    assert assets.calls == [(HOSTED_VIDEO, ORG, "tt-key")]
    assert list(state.rows.values())[0]["video_asset_id"] == ASSET_ID


def test_an_image_row_never_reaches_buffer(tmp_path, profile_cfg):
    results, buffer, images, videos, assets = _schedule(
        [make_row(image_path=IMAGE)], _state(tmp_path))
    assert [(r["status"], r["stage"]) for r in results] == [(cp.FAILED, "validate")]
    assert (buffer.inputs, images.calls, videos.calls, assets.calls) == (
        [], [], [], [])


# ─── the preflight ─────────────────────────────────────────────────────────

def test_a_good_overlay_passes(profile_cfg):
    assert tt.preflight_refusal("p") is None


def test_no_overlay_and_no_profile_are_refused(profile_cfg):
    assert "no profile was named" in tt.preflight_refusal("")
    del profile_cfg["scheduled_posting"]["platforms"]["tiktok"]
    assert tt.preflight_refusal("p") == (
        "the profile has no scheduled_posting.platforms.tiktok section")


def test_missing_cadence_is_refused_and_nothing_is_sent(tmp_path, vertical,
                                                        profile_cfg):
    del profile_cfg["scheduled_posting"]["platforms"]["tiktok"]["cadence"]
    assert "TikTok needs one" in tt.preflight_refusal("p")
    with pytest.raises(cp.PreflightRefused) as exc:
        _schedule([make_row(video_path=vertical)], _state(tmp_path))
    assert "Nothing was created" in str(exc.value)


def test_a_malformed_cadence_is_refused(profile_cfg):
    profile_cfg["scheduled_posting"]["platforms"]["tiktok"]["cadence"] = {"per_day": 0}
    assert tt.preflight_refusal("p") is not None


@pytest.mark.parametrize("drain", [True, None, "false", 0])
def test_drain_must_be_exactly_false(profile_cfg, drain):
    overlay = profile_cfg["scheduled_posting"]["platforms"]["tiktok"]
    overlay["drain"] = drain
    assert "drain must be false: nothing drains TikTok yet" in tt.preflight_refusal("p")
    overlay["drain"] = False
    assert tt.preflight_refusal("p") is None


def test_the_instagram_overlay_does_not_satisfy_tiktok(profile_cfg):
    profile_cfg["scheduled_posting"]["platforms"] = {"instagram": dict(GOOD_OVERLAY)}
    assert "platforms.tiktok section" in tt.preflight_refusal("p")


def test_vp_instagram_items_do_not_refuse_tiktok(tmp_path, profile_cfg):
    """video-publisher has no TikTok path; its Instagram queue is not TikTok's."""
    item = tmp_path / "vp" / "content" / "brand" / "queue" / "a-ig"
    item.mkdir(parents=True)
    (item / "manifest.yaml").write_text("platform: instagram\n", encoding="utf-8")
    profile_cfg["scheduled_posting"]["platforms"]["youtube"] = {
        "vp_brand": "brand", "vp_root": str(tmp_path / "vp")}
    assert tt.preflight_refusal("p") is None


# ─── the calendar ──────────────────────────────────────────────────────────

def test_tiktok_rows_appear_in_the_calendar(tmp_path, monkeypatch, vertical):
    monkeypatch.setattr(pm, "DATA_ROOT", str(tmp_path))
    path = content_calendar.state_path("p", "tiktok")
    assert path == os.path.join(str(tmp_path), "p", "tiktok", cp.STATE_NAME)
    os.makedirs(os.path.dirname(path))
    state = cp.PipelineState(path=path, platform="tiktok")
    cp.queue_rows([make_row(video_path=vertical)], state, now=NOW)
    items = list(content_calendar.state_file_items("p"))
    assert [i["platform"] for i in items] == ["tiktok"]
    assert json.dumps(items)  # serialisable for the dashboard
