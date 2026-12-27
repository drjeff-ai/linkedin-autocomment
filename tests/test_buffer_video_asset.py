"""S1a (D-056, DEC-113): Buffer video by uploaded asset id.

``upload_video_from_url`` makes a Buffer asset from the R2 copy's public URL
(``POST https://uploads.buffer.com/uploads/url``), polls the ``assets`` query
while Buffer is still processing, and the createPost input attaches
``{"video": {"id"}}``. Every reply is a fake at the transport (a recording
session); conftest's guards fail any real network access. The clock and the
sleep are fakes, so the 15-minute bound is tested without waiting.
"""

import json
import os
import sys
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from linkedin_automation import buffer_client as bc  # noqa: E402
from linkedin_automation import csv_pipeline as cp  # noqa: E402

PUBLIC = "https://pub.r2.test/posts/abc123.mp4"
ORG = "org-1"
ASSET = "68a1f2c3d4e5f60718293a4b"


class Resp(object):
    def __init__(self, status, body=None, text=""):
        self.status_code, self._body, self.text = status, body, text

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


class Session(object):
    """Answers the upload POST with ``upload`` and each ``assets`` read with
    the next of ``polls`` (a status, or None for "not found"). createPost
    succeeds. Records every request."""

    def __init__(self, upload, polls=()):
        self.upload, self.polls = upload, list(polls)
        self.requests = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.requests.append({"url": url, "headers": headers, "json": json,
                              "timeout": timeout})
        if url == bc.UPLOAD_URL_ENDPOINT:
            return self.upload
        query = (json or {}).get("query") or ""
        if "assets(" in query:
            status = self.polls.pop(0) if self.polls else "processing"
            edges = ([] if status is None else
                     [{"node": {"id": ASSET, "status": status, "type": "video"}}])
            return Resp(200, {"data": {"assets": {"edges": edges}}})
        if "createPost" in query:
            payload = json["variables"]["input"]
            return Resp(200, {"data": {"createPost": {
                "__typename": "PostActionSuccess",
                "post": {"id": "post-1", "status": "scheduled",
                         "dueAt": payload["dueAt"]}}}})
        if "GetChannel" in query:
            return Resp(200, {"data": {"channel": {
                "id": "chan", "name": "acct", "service": "tiktok",
                "organizationId": ORG}}})
        raise AssertionError("unexpected request %s %s" % (url, query[:60]))

    def kinds(self):
        out = []
        for r in self.requests:
            if r["url"] == bc.UPLOAD_URL_ENDPOINT:
                out.append("upload")
            elif "assets(" in r["json"]["query"]:
                out.append("assets")
            else:
                out.append("other")
        return out


class Clock(object):
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


@pytest.fixture(autouse=True)
def _ledger(tmp_path, monkeypatch):
    path = tmp_path / "api_usage.jsonl"
    monkeypatch.setattr(bc, "USAGE_LOG", str(path))
    return path


def upload(session, clock=None):
    clock = clock or Clock()
    return bc.upload_video_from_url(PUBLIC, ORG, key="k", session=session,
                                    sleep_fn=clock.sleep, now_fn=clock.now)


# ─── the upload call ───────────────────────────────────────────────────────

def test_a_ready_reply_returns_the_asset_id_with_no_poll(_ledger):
    s = Session(Resp(200, {"id": ASSET, "type": "video", "status": "ready"}))
    assert upload(s) == ASSET
    assert s.kinds() == ["upload"]
    (req,) = s.requests
    assert req["json"] == {"url": PUBLIC, "metadata": {
        "filename": "abc123.mp4", "organizationId": ORG}}
    assert req["headers"]["Authorization"] == "Bearer k"
    assert req["headers"]["Prefer"] == "wait=30"
    assert req["timeout"] == 60
    (row,) = [json.loads(line) for line in _ledger.read_text("utf-8").splitlines()]
    assert row["endpoint"] == "upload-url" and row["estimated_cost"] == 0.0


def test_processing_then_ready_polls_every_ten_seconds():
    s = Session(Resp(202, {"id": ASSET, "status": "processing"}),
                polls=["processing", None, "ready"])
    clock = Clock()
    assert upload(s, clock) == ASSET
    assert s.kinds() == ["upload", "assets", "assets", "assets"]
    assert clock.sleeps == [10, 10, 10]
    poll = s.requests[1]["json"]
    assert poll["variables"] == {"org": ORG, "ids": [ASSET]}


def test_a_200_that_is_still_processing_is_polled_too():
    s = Session(Resp(200, {"id": ASSET, "status": "processing"}), polls=["ready"])
    assert upload(s) == ASSET
    assert s.kinds() == ["upload", "assets"]


def test_processing_past_fifteen_minutes_raises_naming_the_asset():
    s = Session(Resp(202, {"id": ASSET, "status": "processing"}))
    clock = Clock()
    with pytest.raises(bc.BufferError) as exc:
        upload(s, clock)
    assert ASSET in str(exc.value) and "15 minutes" in str(exc.value)
    assert clock.t == 15 * 60
    assert s.kinds().count("assets") == 90


def test_a_failed_asset_raises_at_once():
    s = Session(Resp(202, {"id": ASSET, "status": "processing"}), polls=["failed"])
    with pytest.raises(bc.BufferError) as exc:
        upload(s)
    assert "failed" in str(exc.value) and ASSET in str(exc.value)
    assert s.kinds() == ["upload", "assets"]


@pytest.mark.parametrize("resp, words", [
    (Resp(422, {"error": "This site doesn't allow downloading this file "
                         "(it answered 403)."}), "doesn't allow downloading"),
    (Resp(415, None, text="unsupported media type"), "unsupported media type"),
    (Resp(502, {"message": "download stalled"}), "download stalled"),
])
def test_an_error_body_raises_with_buffers_message(resp, words):
    with pytest.raises(bc.BufferError) as exc:
        upload(Session(resp))
    assert words in str(exc.value) and "HTTP %s" % resp.status_code in str(exc.value)


def test_a_403_says_the_key_lacks_assets_write():
    body = {"error": "insufficient_scope", "requiredScopes": ["assets:write"],
            "grantedScopes": ["posts:write"]}
    with pytest.raises(bc.BufferError) as exc:
        upload(Session(Resp(403, body)))
    assert str(exc.value).startswith("the Buffer key lacks assets:write")
    assert "insufficient_scope" in str(exc.value)


def test_a_401_and_a_429_are_their_own_errors():
    with pytest.raises(bc.BufferError, match="401"):
        upload(Session(Resp(401, {"error": "invalid token"})))
    with pytest.raises(bc.BufferRateLimited):
        upload(Session(Resp(429, None, text="slow down")))


def test_a_reply_with_no_asset_id_raises():
    with pytest.raises(bc.BufferError, match="no asset id"):
        upload(Session(Resp(200, {"status": "ready"})))


# ─── the attach ────────────────────────────────────────────────────────────

def test_create_post_input_carries_video_id_and_no_url():
    sent = bc.build_post_input("c", "t", None, "2036-01-01T00:00:00Z",
                               video_asset_id=ASSET)
    assert sent["assets"] == [{"video": {"id": ASSET}}]
    assert "url" not in json.dumps(sent["assets"])


def test_the_video_url_attach_is_gone():
    with pytest.raises(TypeError):
        bc.build_post_input("c", "t", None, "2036-01-01T00:00:00Z",
                            video_url=PUBLIC)


def test_images_are_still_attached_by_url():
    sent = bc.build_post_input("c", "t", "https://img/x.png",
                               "2036-01-01T00:00:00Z", alt_text="alt")
    assert sent["assets"] == [{"image": {"url": "https://img/x.png",
                                         "metadata": {"altText": "alt"}}}]


# ─── through the schedule pass, at the transport ──────────────────────────

def test_a_reel_schedule_pass_uploads_then_attaches_the_id(tmp_path, monkeypatch):
    """From the row to the bytes on the wire: the real upload function, the
    real organization lookup and the real createPost, with one fake session."""
    from tests.test_instagram_buffer import (GOOD_OVERLAY, HANDLE, NOW, make_row,
                                             write_mp4)
    from linkedin_automation import profile_manager as pm

    cfg = {"scheduled_posting": {"platforms": {"instagram": dict(GOOD_OVERLAY)}}}
    monkeypatch.setattr(pm, "get_profile_config", lambda name=None: cfg)
    monkeypatch.setattr(cp, "verify_identity", lambda *a, **k: (True, HANDLE))
    bc.clear_caches()
    video = write_mp4(tmp_path / "r.mp4")
    session = Session(Resp(202, {"id": ASSET, "status": "processing"}),
                      polls=["ready"])
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)
    state = cp.PipelineState(path=str(tmp_path / "s.json"), platform="instagram")
    results = cp.schedule_pass(
        [make_row(video_path=video)], "chan", state, key="k", session=session,
        upload_video=lambda path, cap: PUBLIC, now=NOW, platform="instagram",
        identity_slug=HANDLE, profile_name="p")
    bc.clear_caches()
    assert [r["status"] for r in results] == [cp.SCHEDULED], results
    create = [r for r in session.requests
              if "createPost" in ((r["json"] or {}).get("query") or "")]
    (req,) = create
    assert req["json"]["variables"]["input"]["assets"] == [{"video": {"id": ASSET}}]
    upload_req = session.requests[[r["url"] for r in session.requests].index(
        bc.UPLOAD_URL_ENDPOINT)]
    assert upload_req["json"]["metadata"]["organizationId"] == ORG
    assert list(state.rows.values())[0]["video_asset_id"] == ASSET


def test_an_upload_refusal_fails_the_row_at_prepare_and_creates_nothing(
        tmp_path, monkeypatch):
    from tests.test_instagram_buffer import (GOOD_OVERLAY, HANDLE, NOW, make_row,
                                             write_mp4)
    from linkedin_automation import profile_manager as pm

    cfg = {"scheduled_posting": {"platforms": {"instagram": dict(GOOD_OVERLAY)}}}
    monkeypatch.setattr(pm, "get_profile_config", lambda name=None: cfg)
    monkeypatch.setattr(cp, "verify_identity", lambda *a, **k: (True, HANDLE))
    bc.clear_caches()
    session = Session(Resp(403, {"error": "insufficient_scope"}))
    state = cp.PipelineState(path=str(tmp_path / "s.json"), platform="instagram")
    results = cp.schedule_pass(
        [make_row(video_path=write_mp4(tmp_path / "r.mp4"))], "chan", state,
        key="k", session=session, upload_video=lambda path, cap: PUBLIC,
        now=NOW, platform="instagram", identity_slug=HANDLE, profile_name="p")
    bc.clear_caches()
    (r,) = results
    assert (r["status"], r["stage"]) == (cp.FAILED, cp.STAGE_PREPARE)
    assert "lacks assets:write" in r["errors"][0]
    assert not any("createPost" in ((q["json"] or {}).get("query") or "")
                   for q in session.requests)


def test_the_assets_poll_is_logged_as_a_buffer_call(_ledger):
    s = Session(Resp(202, {"id": ASSET, "status": "processing"}), polls=["ready"])
    upload(s)
    endpoints = [json.loads(line)["endpoint"]
                 for line in _ledger.read_text("utf-8").splitlines()]
    assert endpoints == ["upload-url", "assets"]

