"""D-065 P3: the Threads client and the auth tool, against recorded-shape
responses (graph.threads.net's documented JSON). Values are synthetic; a fake
session replays them, so nothing leaves the machine.
"""

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tools"))

from linkedin_automation import csv_pipeline as cp  # noqa: E402
from linkedin_automation import direct_publish as dp  # noqa: E402
from linkedin_automation import profile_manager as pm  # noqa: E402
from linkedin_automation import threads_client as tc  # noqa: E402
import threads_auth  # noqa: E402

PROFILE = "brand"
USER_ID = "17841400000000000"
USERNAME = "brandname"
TOKEN = "THAAsyntheticLONGLIVEDtoken000"
SECRET = "synthetic-app-secret-0000"
CODE = "AQsyntheticAUTHcode000#_"
NOW = datetime(2036, 11, 3, 15, 0, tzinfo=timezone.utc)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class Resp(object):
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class FakeSession(object):
    """Replays ``(status, body)`` by ``(method, path)``, in order."""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []

    def request(self, method, url, params=None, data=None, timeout=None):
        path = url.split("graph.threads.net", 1)[-1]
        self.calls.append({"method": method, "path": path, "params": params or {},
                           "data": data or {}, "timeout": timeout})
        queue = self.script.get((method, path))
        if not queue:
            raise AssertionError("unexpected call %s %s" % (method, path))
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return Resp(*item)

    def paths(self):
        return [(c["method"], c["path"]) for c in self.calls]


def token(issued=NOW - timedelta(days=1), days=60, **extra):
    t = {"access_token": TOKEN, "user_id": USER_ID, "username": USERNAME,
         "scopes": list(tc.SCOPES), "issued_at": tc._utc_z(issued),
         "expires_at": tc._utc_z(issued + timedelta(days=days))}
    t.update(extra)
    return t


def publish_script(image=False, statuses=("FINISHED",)):
    s = {("POST", "/v1.0/%s/threads" % USER_ID): [(200, {"id": "c1"})],
         ("POST", "/v1.0/%s/threads_publish" % USER_ID): [(200, {"id": "m1"})],
         ("GET", "/v1.0/m1"): [(200, {"permalink": "https://www.threads.net/@brandname/post/ABC",
                                      "id": "m1"})]}
    if image:
        s[("GET", "/v1.0/c1")] = [(200, {"status": st, "id": "c1",
                                         **({"error_message": "bad image"} if st == "ERROR" else {})})
                                  for st in statuses]
    return s


class Clock(object):
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def client(fake, clock=None):
    clock = clock or Clock()
    return tc.ThreadsClient(token(), session=fake, sleep=clock.sleep, clock=clock)


def row(**extra):
    r = {"date": "2036-11-04", "time_window": "morning", "post_text": "Hi.",
         "tags": "", "image_path": "", "first_comment_link": ""}
    r.update(extra)
    return r


# ── posting ─────────────────────────────────────────────────────────────────

def test_a_text_post_is_a_container_then_publish_then_permalink():
    fake = FakeSession(publish_script())
    result = tc.ThreadsPublisher(client(fake)).publish(
        "Hello https://example.test/x", row())
    assert fake.paths() == [("POST", "/v1.0/%s/threads" % USER_ID),
                            ("POST", "/v1.0/%s/threads_publish" % USER_ID),
                            ("GET", "/v1.0/m1")]
    create, publish, link = fake.calls
    assert create["data"] == {"media_type": "TEXT", "text": "Hello https://example.test/x",
                              "access_token": TOKEN}
    assert publish["data"] == {"creation_id": "c1", "access_token": TOKEN}
    assert link["params"]["fields"] == "permalink"
    assert result == {"post_id": "m1",
                      "url": "https://www.threads.net/@brandname/post/ABC"}
    assert all(c["timeout"] == tc.TIMEOUT for c in fake.calls)


def test_an_image_post_hosts_the_image_and_polls_until_finished(tmp_path):
    img = tmp_path / "p.png"
    img.write_bytes(PNG)
    fake = FakeSession(publish_script(image=True,
                                      statuses=("IN_PROGRESS", "IN_PROGRESS", "FINISHED")))
    clock = Clock()
    hosted = []
    pub = tc.ThreadsPublisher(client(fake, clock),
                              upload_image=lambda p: hosted.append(p) or "https://r2.test/p.png")
    pub.publish("Look", row(image_path=str(img)))
    assert hosted == [str(img)]
    assert fake.calls[0]["data"] == {"media_type": "IMAGE", "text": "Look",
                                     "image_url": "https://r2.test/p.png",
                                     "access_token": TOKEN}
    assert [p for p in fake.paths() if p == ("GET", "/v1.0/c1")] == [("GET", "/v1.0/c1")] * 3
    assert clock.sleeps == [5, 5]
    assert ("POST", "/v1.0/%s/threads_publish" % USER_ID) in fake.paths()


def test_an_image_container_in_error_is_never_published(tmp_path):
    img = tmp_path / "p.png"
    img.write_bytes(PNG)
    fake = FakeSession(publish_script(image=True, statuses=("IN_PROGRESS", "ERROR")))
    pub = tc.ThreadsPublisher(client(fake), upload_image=lambda p: "https://r2.test/p.png")
    with pytest.raises(tc.ThreadsError, match="ERROR: bad image; nothing was posted"):
        pub.publish("Look", row(image_path=str(img)))
    assert ("POST", "/v1.0/%s/threads_publish" % USER_ID) not in fake.paths()


def test_image_polling_stops_after_two_minutes(tmp_path):
    img = tmp_path / "p.png"
    img.write_bytes(PNG)
    fake = FakeSession(publish_script(image=True, statuses=("IN_PROGRESS",) * 40))
    clock = Clock()
    pub = tc.ThreadsPublisher(client(fake, clock), upload_image=lambda p: "https://r2.test/p.png")
    with pytest.raises(tc.ThreadsError, match="not ready after 120 seconds"):
        pub.publish("Look", row(image_path=str(img)))
    assert sum(clock.sleeps) <= 120 and all(s == 5 for s in clock.sleeps)
    assert len(clock.sleeps) == 24
    assert ("POST", "/v1.0/%s/threads_publish" % USER_ID) not in fake.paths()


def test_a_missing_permalink_keeps_the_post_recorded():
    script = publish_script()
    script[("GET", "/v1.0/m1")] = [(500, {"error": {"message": "oops"}})]
    fake = FakeSession(script)
    result = tc.ThreadsPublisher(client(fake)).publish("Hi", row())
    assert result["post_id"] == "m1" and result["url"] is None
    assert "permalink" in result["permalink_error"]


def test_an_api_error_is_a_threads_error_with_the_message():
    fake = FakeSession({("POST", "/v1.0/%s/threads" % USER_ID): [
        (400, {"error": {"message": "Param text must be at most 500 characters",
                         "type": "OAuthException", "code": 100}})]})
    with pytest.raises(tc.ThreadsError, match="HTTP 400 Param text must be"):
        tc.ThreadsPublisher(client(fake)).publish("Hi", row())


# ── the token ───────────────────────────────────────────────────────────────

OVERLAY = {"publisher": "threads_api", "identity_slug": "@BrandName"}


def refresh_script():
    return {("GET", "/refresh_access_token"): [
        (200, {"access_token": "THAArefreshedTOKEN", "token_type": "bearer",
               "expires_in": 5184000})]}


def test_a_token_is_refreshed_at_31_days_and_stored():
    tc.write_token(PROFILE, token(issued=NOW - timedelta(days=31)))
    fake = FakeSession(refresh_script())
    pub = tc.publisher_for(None, PROFILE, OVERLAY, {}, NOW, session=fake)
    (call,) = fake.calls
    assert call["params"] == {"grant_type": "th_refresh_token", "access_token": TOKEN}
    stored = tc.read_token(PROFILE)
    assert stored["access_token"] == "THAArefreshedTOKEN"
    assert stored["issued_at"] == "2036-11-03T15:00:00Z"
    assert stored["expires_at"] == "2037-01-02T15:00:00Z"
    assert pub.client._token == "THAArefreshedTOKEN"


def test_a_token_is_not_refreshed_at_29_days():
    tc.write_token(PROFILE, token(issued=NOW - timedelta(days=29)))
    fake = FakeSession({})
    tc.publisher_for(None, PROFILE, OVERLAY, {}, NOW, session=fake)
    assert fake.calls == []
    assert tc.read_token(PROFILE)["access_token"] == TOKEN


def test_an_expired_token_is_refused_with_the_fix():
    tc.write_token(PROFILE, token(issued=NOW - timedelta(days=61)))
    fake = FakeSession(refresh_script())
    with pytest.raises(dp.DirectConfigError, match="expired .* run tools/threads_auth.py"):
        tc.publisher_for(None, PROFILE, OVERLAY, {}, NOW, session=fake)
    assert fake.calls == []
    assert "run tools/threads_auth.py" in tc.config_problem(PROFILE, OVERLAY, now=NOW)


def test_no_token_and_a_token_for_another_account_are_refused():
    assert "run tools/threads_auth.py" in tc.config_problem(PROFILE, OVERLAY, now=NOW)
    tc.write_token(PROFILE, token(username="someoneelse"))
    assert "for @someoneelse, not the configured identity @brandname" in \
        tc.config_problem(PROFILE, OVERLAY, now=NOW)
    assert "no identity_slug" in tc.config_problem(
        PROFILE, {"publisher": "threads_api"}, now=NOW)


def test_the_token_is_stored_where_youtube_keeps_its_own():
    assert tc.token_path(PROFILE) == os.path.join(
        pm.get_data_dir(PROFILE, "threads"), "oauth_token.json")


# ── secrets ─────────────────────────────────────────────────────────────────

def test_the_token_and_secret_never_reach_logs_or_messages(caplog):
    caplog.set_level(logging.DEBUG)
    # A transport error whose text carries the URL with the token in it.
    boom = requests.ConnectionError(
        "HTTPSConnectionPool: /v1.0/c1?access_token=%s failed" % TOKEN)
    fake = FakeSession({("POST", "/v1.0/%s/threads" % USER_ID): [boom]})
    with pytest.raises(tc.ThreadsError) as info:
        tc.ThreadsPublisher(client(fake)).publish("Hi", row())
    logging.getLogger("x").error("post failed: %s", info.value)
    # The auth exchange echoing its secret and code in an error.
    auth = FakeSession({("POST", "/oauth/access_token"): [
        (400, {"error": {"message": "bad code %s for secret %s" % (CODE, SECRET)}})]})
    with pytest.raises(tc.ThreadsError) as info2:
        tc.mint_token("appid", SECRET, "https://localhost/cb", CODE, NOW, session=auth)
    logging.getLogger("x").error("auth failed: %s", info2.value)
    text = caplog.text + str(info.value) + str(info2.value)
    assert "[redacted]" in str(info.value) and "[redacted]" in str(info2.value)
    for secret in (TOKEN, SECRET, CODE):
        assert secret not in text


def test_the_scrub_can_fail():
    http = tc._Http(None, [TOKEN])
    assert TOKEN in "x" + TOKEN and TOKEN not in http.scrub("x" + TOKEN)


# ── the auth tool ───────────────────────────────────────────────────────────

def mint_script():
    return {("POST", "/oauth/access_token"): [(200, {"access_token": "SHORT", "user_id": USER_ID})],
            ("GET", "/access_token"): [(200, {"access_token": TOKEN, "token_type": "bearer",
                                              "expires_in": 5183944})],
            ("GET", "/v1.0/me"): [(200, {"id": USER_ID, "username": USERNAME})]}


def test_mint_token_exchanges_for_a_long_lived_token():
    fake = FakeSession(mint_script())
    t = tc.mint_token("appid", SECRET, "https://localhost/cb", "CODE", NOW, session=fake)
    short, long_, me = fake.calls
    assert short["data"] == {"client_id": "appid", "client_secret": SECRET,
                             "grant_type": "authorization_code",
                             "redirect_uri": "https://localhost/cb", "code": "CODE"}
    assert long_["params"] == {"grant_type": "th_exchange_token",
                               "client_secret": SECRET, "access_token": "SHORT"}
    assert me["params"]["access_token"] == TOKEN
    assert t["access_token"] == TOKEN and t["user_id"] == USER_ID
    assert t["username"] == USERNAME and t["scopes"] == ["threads_basic",
                                                          "threads_content_publish"]
    assert t["issued_at"] == "2036-11-03T15:00:00Z"


@pytest.fixture
def overlay_cfg(monkeypatch):
    cfg = {"threads": dict(OVERLAY)}
    monkeypatch.setattr(pm, "get_profile_config", lambda name=None: {
        "scheduled_posting": {"platforms": cfg}})
    return cfg


ENV = {"THREADS_APP_ID": "appid", "THREADS_APP_SECRET": SECRET}


def run_auth(answer, env=ENV, session=None, lines=None):
    lines = [] if lines is None else lines
    shown = {}

    def ask(prompt):
        url = [ln for ln in lines if "threads.net/oauth/authorize" in ln][0]
        shown["state"] = url.split("state=")[1].split("&")[0].strip()
        return answer(shown["state"])
    code = threads_auth.run(PROFILE, env=env, ask=ask, out=lines.append, now=NOW,
                            session=session or FakeSession(mint_script()))
    return code, lines


def test_auth_stores_the_token_for_the_configured_account(overlay_cfg):
    code, lines = run_auth(lambda st: "https://localhost/threads-callback?code=CODE&state=%s#_" % st)
    assert code == 0
    assert any(threads_auth.DEFAULT_REDIRECT_URI in ln for ln in lines)
    assert any("scope=threads_basic%2Cthreads_content_publish" in ln for ln in lines)
    stored = tc.read_token(PROFILE)
    assert stored["access_token"] == TOKEN and stored["username"] == USERNAME
    assert SECRET not in "\n".join(lines) and TOKEN not in "\n".join(lines)


def test_auth_refuses_another_account_and_stores_nothing(overlay_cfg):
    script = mint_script()
    script[("GET", "/v1.0/me")] = [(200, {"id": "1", "username": "someoneelse"})]
    code, lines = run_auth(lambda st: "https://localhost/cb?code=C&state=%s" % st,
                           session=FakeSession(script))
    assert code == 2 and "not @brandname" in lines[-1]
    assert not os.path.exists(tc.token_path(PROFILE))


def test_auth_refuses_a_state_mismatch(overlay_cfg):
    code, lines = run_auth(lambda st: "https://localhost/cb?code=C&state=forged")
    assert code == 2 and "state" in lines[-1]
    assert not os.path.exists(tc.token_path(PROFILE))


def test_auth_refuses_without_app_credentials_or_overlay(overlay_cfg):
    code, lines = run_auth(lambda st: "", env={"THREADS_APP_ID": "appid"})
    assert code == 2 and "THREADS_APP_SECRET" in lines[-1]
    overlay_cfg["threads"]["buffer_channel_id"] = "chan"
    code, lines = run_auth(lambda st: "")
    assert code == 2 and "two publishers" in lines[-1]


# ── through the sender ──────────────────────────────────────────────────────

def test_post_due_sends_through_the_threads_publisher(monkeypatch, overlay_cfg):
    monkeypatch.setenv("POST_TIMEZONE", "America/Los_Angeles")
    monkeypatch.setenv(pm.PRODUCTION_IDENTITY_SLUGS_ENV, "someone.else")
    monkeypatch.delenv("LINKEDIN_ALLOW_PRODUCTION", raising=False)
    tc.write_token(PROFILE, token())
    r = row(date="2036-11-03", time_window="06:00-06:01", post_text="Hello")
    st = cp.PipelineState(profile_name=PROFILE, platform="threads")
    k = cp.row_key(r, "threads")
    st.update(k, status=dp.SCHEDULED, row=r, due_at="2036-11-03T14:30:00Z")
    fake = FakeSession(publish_script())

    def factory(channel, profile, ov, env, now):
        return tc.publisher_for(channel, profile, ov, env, now, session=fake)
    code, summary = dp.post_due(PROFILE, "threads", now=NOW, out=lambda s: None,
                                publisher_factory=factory)
    assert code == 0 and summary["sent"] == [k]
    entry = cp.PipelineState(profile_name=PROFILE, platform="threads").rows[k]
    assert entry["url"] == "https://www.threads.net/@brandname/post/ABC"
    assert TOKEN not in json.dumps(entry)
