"""D-065 P2: the Bluesky client against recorded-shape responses.

Every response below has the shape the AT Protocol lexicons define
(``com.atproto.server.createSession``, ``repo.createRecord``,
``repo.uploadBlob``, the XRPC error body). The values are synthetic. A fake
session replays them, so nothing leaves the machine.
"""

import json
import logging
import os
import sys
from datetime import datetime, timezone

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from linkedin_automation import bluesky_client as bs  # noqa: E402
from linkedin_automation import channels  # noqa: E402
from linkedin_automation import direct_publish as dp  # noqa: E402

HANDLE = "brand.bsky.social"
DID = "did:plc:synthetic0000000000000000"
PASSWORD = "abcd-efgh-ijkl-mnop"
ACCESS = "eyJ.access.SYNTHETIC"
REFRESH = "eyJ.refresh.SYNTHETIC"
NOW = datetime(2036, 11, 3, 15, 0, tzinfo=timezone.utc)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

SESSION = {"did": DID, "handle": HANDLE, "accessJwt": ACCESS,
           "refreshJwt": REFRESH, "active": True}
BLOB = {"blob": {"$type": "blob", "ref": {"$link": "bafkreisynthetic"},
                 "mimeType": "image/png", "size": len(PNG)}}


def record_reply(n):
    return {"uri": "at://%s/app.bsky.feed.post/3kpost%d" % (DID, n),
            "cid": "bafyreicid%d" % n, "commit": {"cid": "c", "rev": "r"},
            "validationStatus": "valid"}


class Resp(object):
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession(object):
    """Replays responses by XRPC method, in order, and records each call."""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []

    def request(self, method, url, json=None, data=None, headers=None, timeout=None):
        nsid = url.rsplit("/xrpc/", 1)[-1]
        self.calls.append({"nsid": nsid, "json": json, "data": data,
                           "headers": headers or {}, "timeout": timeout})
        queue = self.script.get(nsid)
        if not queue:
            raise AssertionError("unexpected call %s" % nsid)
        status, body = queue.pop(0)
        return Resp(status, body)

    def of(self, nsid):
        return [c for c in self.calls if c["nsid"] == nsid]


def session(**extra):
    script = {"com.atproto.server.createSession": [(200, SESSION)],
              "com.atproto.repo.createRecord": [(200, record_reply(1)),
                                                (200, record_reply(2))],
              "com.atproto.repo.uploadBlob": [(200, BLOB)]}
    script.update(extra)
    return FakeSession(script)


def publisher(fake, fetch=None):
    client = bs.BlueskyClient(bs.DEFAULT_PDS, HANDLE, PASSWORD, session=fake).login()
    return bs.BlueskyPublisher(client, channels.BLUESKY, fetch=fetch,
                               clock=lambda: NOW)


def no_fetch(url):
    raise AssertionError("fetched %s" % url)


def row(**extra):
    r = {"date": "2036-11-04", "time_window": "morning", "post_text": "Hi.",
         "tags": "", "image_path": "", "first_comment_link": ""}
    r.update(extra)
    return r


# ── facets ──────────────────────────────────────────────────────────────────

def test_link_facets_on_ascii_text():
    text = "Read this https://example.test/a/b?c=1. Then rest."
    (facet,) = bs.link_facets(text)
    assert facet["index"] == {"byteStart": 10, "byteEnd": 10 + len("https://example.test/a/b?c=1")}
    assert facet["features"] == [{"$type": "app.bsky.richtext.facet#link",
                                  "uri": "https://example.test/a/b?c=1"}]
    raw = text.encode("utf-8")
    assert raw[facet["index"]["byteStart"]:facet["index"]["byteEnd"]] == b"https://example.test/a/b?c=1"


def test_link_facets_count_utf8_bytes_after_an_emoji():
    text = "\U0001F389 caf\u00e9 https://example.test/x"
    (facet,) = bs.link_facets(text)
    # The emoji is 4 bytes and the e-acute 2, so the link starts at byte 11,
    # though it is character 7.
    assert text.index("https") == 7
    assert facet["index"]["byteStart"] == 11
    raw = text.encode("utf-8")
    assert raw[11:facet["index"]["byteEnd"]] == b"https://example.test/x"


def test_no_link_no_facets():
    assert bs.link_facets("plain words") == []


# ── posting ─────────────────────────────────────────────────────────────────

def test_a_text_post_is_one_create_record_with_facets():
    fake = session()
    result = publisher(fake).publish("Hi https://example.test/z", row())
    (login,) = fake.of("com.atproto.server.createSession")
    assert login["json"] == {"identifier": HANDLE, "password": PASSWORD}
    (create,) = fake.of("com.atproto.repo.createRecord")
    assert create["headers"]["Authorization"] == "Bearer " + ACCESS
    body = create["json"]
    assert body["repo"] == DID and body["collection"] == "app.bsky.feed.post"
    rec = body["record"]
    assert rec["text"] == "Hi https://example.test/z"
    assert rec["createdAt"] == "2036-11-03T15:00:00.000Z"
    assert rec["langs"] == ["en"]
    assert rec["facets"][0]["index"] == {"byteStart": 3, "byteEnd": 25}
    assert "embed" not in rec and "reply" not in rec
    assert result == {"post_id": "at://%s/app.bsky.feed.post/3kpost1" % DID,
                      "url": "https://bsky.app/profile/%s/post/3kpost1" % HANDLE}
    assert all(c["timeout"] == bs.TIMEOUT for c in fake.calls)


def test_an_image_row_uploads_the_blob_and_embeds_it_with_alt(tmp_path):
    img = tmp_path / "p.png"
    img.write_bytes(PNG)
    fake = session()
    publisher(fake, fetch=no_fetch).publish(
        "Look", row(image_path=str(img), alt_text="A red square.",
                    first_comment_link="https://example.test/ignored-for-card"))
    (up,) = fake.of("com.atproto.repo.uploadBlob")
    assert up["data"] == PNG and up["headers"]["Content-Type"] == "image/png"
    rec = fake.of("com.atproto.repo.createRecord")[0]["json"]["record"]
    assert rec["embed"] == {"$type": "app.bsky.embed.images",
                            "images": [{"alt": "A red square.", "image": BLOB["blob"]}]}


def test_a_too_large_image_is_refused_before_any_upload(tmp_path):
    img = tmp_path / "big.png"
    img.write_bytes(PNG + b"\x00" * (1000001 - len(PNG)))
    fake = session()
    with pytest.raises(bs.BlueskyError, match="over Bluesky's 1000000-byte limit"):
        publisher(fake).publish("Look", row(image_path=str(img)))
    assert fake.of("com.atproto.repo.uploadBlob") == []
    assert fake.of("com.atproto.repo.createRecord") == []


PAGE = b"""<html><head><title>Fallback</title>
<meta property="og:title" content="The Title">
<meta property="og:description" content="What it is about.">
<meta property="og:image" content="/img/card.png">
</head><body>x</body></html>"""


def test_a_link_row_gets_an_external_card_with_its_image():
    fetched = []

    def fetch(url):
        fetched.append(url)
        return ("image/png", PNG) if url.endswith(".png") else ("text/html", PAGE)
    fake = session()
    publisher(fake, fetch=fetch).publish(
        "New post https://example.test/post", row(first_comment_link="https://example.test/post"))
    assert fetched == ["https://example.test/post", "https://example.test/img/card.png"]
    rec = fake.of("com.atproto.repo.createRecord")[0]["json"]["record"]
    assert rec["embed"] == {"$type": "app.bsky.embed.external", "external": {
        "uri": "https://example.test/post", "title": "The Title",
        "description": "What it is about.", "thumb": BLOB["blob"]}}


def test_a_card_whose_image_upload_fails_has_no_image():
    def fetch(url):
        return ("image/png", PNG) if url.endswith(".png") else ("text/html", PAGE)
    fake = session(**{"com.atproto.repo.uploadBlob": [
        (400, {"error": "InvalidRequest", "message": "bad blob"})]})
    publisher(fake, fetch=fetch).publish(
        "x https://example.test/post", row(link="https://example.test/post"))
    ext = fake.of("com.atproto.repo.createRecord")[0]["json"]["record"]["embed"]["external"]
    assert "thumb" not in ext and ext["title"] == "The Title"


def test_a_card_whose_page_cannot_be_read_still_posts():
    def fetch(url):
        raise OSError("down")
    fake = session()
    publisher(fake, fetch=fetch).publish(
        "x https://example.test/post", row(link="https://example.test/post"))
    ext = fake.of("com.atproto.repo.createRecord")[0]["json"]["record"]["embed"]["external"]
    assert ext == {"uri": "https://example.test/post", "title": "https://example.test/post",
                   "description": ""}


def test_a_thread_column_posts_a_reply_to_the_first_post():
    fake = session()
    result = publisher(fake).publish("First", row(thread="Second https://example.test/t"))
    first, reply = fake.of("com.atproto.repo.createRecord")
    ref = {"uri": record_reply(1)["uri"], "cid": record_reply(1)["cid"]}
    rec = reply["json"]["record"]
    assert rec["text"] == "Second https://example.test/t"
    assert rec["reply"] == {"root": ref, "parent": ref}
    assert rec["facets"][0]["index"]["byteStart"] == 7
    assert "reply" not in first["json"]["record"]
    assert result["thread_post_id"] == record_reply(2)["uri"]
    assert result["thread_url"].endswith("/post/3kpost2")


def test_a_failed_thread_reply_reports_the_first_post_as_live():
    fake = session(**{"com.atproto.repo.createRecord": [
        (200, record_reply(1)), (400, {"error": "InvalidRequest", "message": "nope"})]})
    with pytest.raises(bs.BlueskyError) as info:
        publisher(fake).publish("First", row(thread="Second"))
    assert info.value.posted is True
    assert info.value.result["post_id"] == record_reply(1)["uri"]


def test_an_expired_token_is_refreshed_once_then_the_call_retried():
    fake = session(**{
        "com.atproto.repo.createRecord": [
            (400, {"error": "ExpiredToken", "message": "Token has expired"}),
            (200, record_reply(1))],
        "com.atproto.server.refreshSession": [
            (200, {"accessJwt": "eyJ.access.NEW", "refreshJwt": "eyJ.refresh.NEW",
                   "did": DID, "handle": HANDLE})]})
    publisher(fake).publish("Hi", row())
    (ref,) = fake.of("com.atproto.server.refreshSession")
    assert ref["headers"]["Authorization"] == "Bearer " + REFRESH
    second = fake.of("com.atproto.repo.createRecord")[1]
    assert second["headers"]["Authorization"] == "Bearer eyJ.access.NEW"


def test_a_second_expired_token_is_an_error_not_a_loop():
    expired = (400, {"error": "ExpiredToken", "message": "Token has expired"})
    fake = session(**{
        "com.atproto.repo.createRecord": [expired, expired],
        "com.atproto.server.refreshSession": [
            (200, {"accessJwt": "eyJ.access.NEW", "refreshJwt": "eyJ.refresh.NEW"})]})
    with pytest.raises(bs.BlueskyError, match="ExpiredToken"):
        publisher(fake).publish("Hi", row())
    assert len(fake.of("com.atproto.server.refreshSession")) == 1


def test_a_session_for_another_handle_is_refused():
    fake = session(**{"com.atproto.server.createSession": [
        (200, dict(SESSION, handle="someone.bsky.social"))]})
    with pytest.raises(bs.BlueskyError, match="signed in as someone.bsky.social"):
        bs.BlueskyClient(bs.DEFAULT_PDS, HANDLE, PASSWORD, session=fake).login()


# ── credentials ─────────────────────────────────────────────────────────────

class Env(dict):
    """An environment that records every name read."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.read = []

    def get(self, name, default=None):
        self.read.append(name)
        return super().get(name, default)


OVERLAY = {"publisher": "bluesky_api", "bluesky_handle": "@Brand.bsky.social",
           "bluesky_app_password_env": "BLUESKY_APP_PASSWORD_BRAND"}


@pytest.mark.parametrize("name", ["BUFFER_API_KEY", "OPENAI_API_KEY",
                                  "BLUESKY_APP_PASSWORDX", "bluesky_app_password",
                                  "BLUESKY_APP_PASSWORD_", "X_BLUESKY_APP_PASSWORD"])
def test_a_password_env_name_that_does_not_match_is_refused_and_never_read(name):
    env = Env({name: "secret-value"})
    problem = bs.config_problem("p", dict(OVERLAY, bluesky_app_password_env=name), env=env)
    # The fixed message, never the configured name (it could be a pasted key).
    assert problem == (
        "scheduled_posting.platforms.bluesky.bluesky_app_password_env is not "
        "an allowed name, so the variable it names was not read. Only "
        "BLUESKY_APP_PASSWORD or BLUESKY_APP_PASSWORD_<SUFFIX> is accepted.")
    assert env.read == []


@pytest.mark.parametrize("name", ["BLUESKY_APP_PASSWORD", "BLUESKY_APP_PASSWORD_BRAND",
                                  "BLUESKY_APP_PASSWORD_BENCH_2"])
def test_allowed_password_env_names(name):
    env = Env({name: PASSWORD})
    assert bs.config_problem("p", dict(OVERLAY, bluesky_app_password_env=name), env=env) is None
    assert env.read == [name]


def test_missing_handle_or_password_or_plain_http_pds_is_refused():
    env = {"BLUESKY_APP_PASSWORD_BRAND": PASSWORD}
    assert "no bluesky_handle" in bs.config_problem("p", dict(OVERLAY, bluesky_handle=""), env=env)
    assert "is not set" in bs.config_problem("p", OVERLAY, env={})
    assert "https://" in bs.config_problem("p", dict(OVERLAY, pds="http://pds.test"), env=env)
    assert bs.default_identity(OVERLAY) == "brand.bsky.social"


def test_the_password_and_tokens_never_reach_the_logs(caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    img = tmp_path / "p.png"
    img.write_bytes(PNG)
    fake = session(**{
        "com.atproto.repo.createRecord": [
            (400, {"error": "ExpiredToken", "message": "expired " + ACCESS}),
            (200, record_reply(1)), (200, record_reply(2))],
        "com.atproto.server.refreshSession": [
            (200, {"accessJwt": "eyJ.access.NEW", "refreshJwt": "eyJ.refresh.NEW"})]})
    publisher(fake).publish("Hi", row(image_path=str(img), thread="t"))
    # A PDS that echoes the password in its error is scrubbed too.
    bad = FakeSession({"com.atproto.server.createSession": [
        (401, {"error": "AuthenticationRequired",
               "message": "Invalid identifier or password " + PASSWORD})]})
    with pytest.raises(bs.BlueskyError) as info:
        bs.BlueskyClient(bs.DEFAULT_PDS, HANDLE, PASSWORD, session=bad).login()
    logging.getLogger("x").error("login failed: %s", info.value)
    text = caplog.text + str(info.value)
    assert "AuthenticationRequired" in text and "[redacted]" in str(info.value)
    for secret in (PASSWORD, ACCESS, REFRESH, "eyJ.access.NEW", "eyJ.refresh.NEW"):
        assert secret not in text


def test_the_scrub_can_fail():
    """The redaction assertion above is failable: without the scrub the
    password would be in the message."""
    client = bs.BlueskyClient(bs.DEFAULT_PDS, HANDLE, PASSWORD, session=None)
    assert PASSWORD in "x " + PASSWORD
    assert PASSWORD not in client._scrub("x " + PASSWORD)


# ── through the sender ──────────────────────────────────────────────────────

def test_post_due_sends_through_the_bluesky_publisher(monkeypatch):
    from linkedin_automation import csv_pipeline as cp
    from linkedin_automation import profile_manager as pm
    overlay = dict(OVERLAY)
    monkeypatch.setenv("POST_TIMEZONE", "America/Los_Angeles")
    monkeypatch.setenv("BLUESKY_APP_PASSWORD_BRAND", PASSWORD)
    monkeypatch.setenv(pm.PRODUCTION_IDENTITY_SLUGS_ENV, "someone.else")
    monkeypatch.setattr(pm, "get_profile_config", lambda name=None: {
        "scheduled_posting": {"platforms": {"bluesky": overlay}}})
    r = row(date="2036-11-03", time_window="06:00-06:01",
            post_text="Hello https://example.test/h")
    st = cp.PipelineState(profile_name="brand", platform="bluesky")
    k = cp.row_key(r, "bluesky")
    st.update(k, status=dp.SCHEDULED, row=r, due_at="2036-11-03T14:30:00Z")
    fake = session()

    def factory(channel, profile, ov, env, now):
        p = bs.publisher_for(channel, profile, ov, env, now, session=fake)
        p.fetch = lambda url: ("text/html", b"<title>T</title>")
        return p
    code, summary = dp.post_due("brand", "bluesky", now=NOW, out=lambda s: None,
                                publisher_factory=factory)
    assert code == 0 and summary["sent"] == [k]
    entry = cp.PipelineState(profile_name="brand", platform="bluesky").rows[k]
    assert entry["url"] == "https://bsky.app/profile/brand.bsky.social/post/3kpost1"
    assert json.dumps(entry).find(PASSWORD) == -1
