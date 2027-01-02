"""Threads, posted directly through the Threads API (D-065 P3, DEC-132).

``graph.threads.net``, two steps a post: create a container
(``POST /{user-id}/threads``, ``media_type`` TEXT, or IMAGE with a public
``image_url``), then publish it (``POST /{user-id}/threads_publish``). An
IMAGE container is polled until FINISHED (every 5 s, at most 2 minutes)
before it is published. A link rides in the text; Threads builds the preview.
The permalink is read back from the published id.

Images go to R2 through ``image_host`` first, because Threads fetches the
image from a public URL.

The token is minted by ``tools/threads_auth.py`` (``threads_basic``,
``threads_content_publish``), exchanged for a long-lived one, and stored at
``data/<profile>/threads/oauth_token.json`` the way YouTube tokens are (a
JSON file written through a temp file and a rename, gitignored with
``data/``). A token older than 30 days is refreshed
(``refresh_access_token``) before posting; a token past its expiry is refused
with "run tools/threads_auth.py". The token, the app secret and the auth code
never appear in a log or a message: every error text is scrubbed.
"""

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests

from . import channels
from . import image_host
from . import profile_manager as pm
from .direct_publish import DirectConfigError, DirectPublishError

logger = logging.getLogger(__name__)

GRAPH = "https://graph.threads.net"
API = GRAPH + "/v1.0"
AUTHORIZE_URL = "https://threads.net/oauth/authorize"
SCOPES = ("threads_basic", "threads_content_publish")
APP_ID_ENV = "THREADS_APP_ID"
APP_SECRET_ENV = "THREADS_APP_SECRET"
TOKEN_NAME = "oauth_token.json"
#: The overlay reads nothing beyond the common keys; the account is the token.
OVERLAY_KEYS = ()

#: A long-lived token lasts 60 days; refreshed once it is older than this.
REFRESH_AFTER = timedelta(days=30)
POLL_EVERY = 5
POLL_FOR = 120
TIMEOUT = 30
RUN_AUTH = "run tools/threads_auth.py"


class ThreadsError(DirectPublishError):
    """A Threads call failed. The message never carries a credential."""


def token_path(profile):
    return os.path.join(pm.get_data_dir(profile, channels.THREADS.id), TOKEN_NAME)


def normalize_username(name):
    return str(name or "").strip().lstrip("@").lower()


def default_identity(overlay):
    """Threads has no account name in the overlay; identity_slug is required."""
    return ""


def read_token(profile):
    """The stored token dict, or raise :class:`DirectConfigError`."""
    path = token_path(profile)
    if not os.path.isfile(path):
        raise DirectConfigError("no Threads token for profile %r; %s --profile %s"
                                % (profile, RUN_AUTH, profile))
    try:
        with open(path, encoding="utf-8") as f:
            token = json.load(f)
    except (OSError, ValueError) as exc:
        raise DirectConfigError("the Threads token file is unreadable (%s); %s"
                                % (type(exc).__name__, RUN_AUTH)) from None
    missing = [k for k in ("access_token", "user_id", "username", "issued_at",
                           "expires_at") if not token.get(k)]
    if missing:
        raise DirectConfigError("the Threads token has no %s; %s"
                                % (", ".join(missing), RUN_AUTH))
    return token


def write_token(profile, token):
    """Temp file then rename, so a reader sees the old token or the new one."""
    path = token_path(profile)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(token, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _when(value):
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else None


def _utc_z(when):
    return when.astimezone(timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def token_problem(token, identity, now):
    """Why a stored token cannot be used at ``now``, or None. Reads no network."""
    expires = _when(token.get("expires_at"))
    issued = _when(token.get("issued_at"))
    if expires is None or issued is None:
        return "the Threads token's dates are unreadable; " + RUN_AUTH
    if now >= expires:
        return "the Threads token expired at %s; %s" % (_utc_z(expires), RUN_AUTH)
    if identity and normalize_username(token.get("username")) != normalize_username(identity):
        return ("the Threads token is for @%s, not the configured identity "
                "@%s; nothing was posted. %s for the right account"
                % (normalize_username(token.get("username")),
                   normalize_username(identity), RUN_AUTH))
    return None


def config_problem(profile, overlay, env=None, now=None):
    now = now or datetime.now(timezone.utc)
    identity = pm.scheduled_config_str(overlay.get("identity_slug"))
    if not identity:
        return ("scheduled_posting.platforms.threads has no identity_slug (the "
                "Threads username the token must answer for)")
    try:
        token = read_token(profile)
    except DirectConfigError as exc:
        return str(exc)
    return token_problem(token, identity, now)


def needs_refresh(token, now):
    issued = _when(token.get("issued_at"))
    return issued is not None and now - issued > REFRESH_AFTER


class _Http(object):
    """Requests with a fixed timeout, and error text scrubbed of secrets."""

    def __init__(self, session=None, secrets=()):
        self.http = session or requests.Session()
        self.secrets = [s for s in secrets if s]

    def scrub(self, text):
        text = str(text)
        for secret in self.secrets:
            text = text.replace(secret, "[redacted]")
        return text

    def call(self, method, url, what, params=None, data=None):
        try:
            resp = self.http.request(method, url, params=params, data=data,
                                     timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise ThreadsError("%s: %s" % (what, self.scrub(
                "%s: %s" % (type(exc).__name__, exc)))) from None
        try:
            body = resp.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        if resp.status_code != 200 or "error" in body:
            err = body.get("error") if isinstance(body.get("error"), dict) else {}
            raise ThreadsError("%s: HTTP %s %s" % (
                what, resp.status_code,
                self.scrub(err.get("message") or body.get("error_message") or "")))
        return body


def refresh_token(token, now, session=None):
    """A refreshed copy of ``token`` (``th_refresh_token``). Raises
    :class:`ThreadsError`."""
    http = _Http(session, [token.get("access_token")])
    body = http.call("GET", GRAPH + "/refresh_access_token", "refresh_access_token",
                     params={"grant_type": "th_refresh_token",
                             "access_token": token["access_token"]})
    if not body.get("access_token") or not body.get("expires_in"):
        raise ThreadsError("refresh_access_token answered with no token")
    fresh = dict(token)
    fresh.update(access_token=body["access_token"], issued_at=_utc_z(now),
                 expires_at=_utc_z(now + timedelta(seconds=int(body["expires_in"]))))
    return fresh


class ThreadsClient(object):
    def __init__(self, token, session=None, sleep=time.sleep, clock=time.monotonic):
        self.user_id = str(token["user_id"])
        self.username = normalize_username(token.get("username"))
        self._token = token["access_token"]
        self.http = _Http(session, [self._token])
        self.sleep = sleep
        self.clock = clock

    def create_container(self, text, image_url=None):
        data = {"media_type": "IMAGE" if image_url else "TEXT", "text": text,
                "access_token": self._token}
        if image_url:
            data["image_url"] = image_url
        body = self.http.call("POST", "%s/%s/threads" % (API, self.user_id),
                              "threads (create container)", data=data)
        if not body.get("id"):
            raise ThreadsError("threads (create container) answered with no id")
        return str(body["id"])

    def wait_finished(self, container_id):
        """Poll an IMAGE container until FINISHED, every :data:`POLL_EVERY`
        seconds for at most :data:`POLL_FOR`. Raises on ERROR, EXPIRED or
        time-out."""
        start = self.clock()
        while True:
            body = self.http.call(
                "GET", "%s/%s" % (API, container_id), "container status",
                params={"fields": "status,error_message",
                        "access_token": self._token})
            status = str(body.get("status") or "").upper()
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                raise ThreadsError("the image container is %s: %s; nothing "
                                   "was posted" % (status, self.http.scrub(
                                       body.get("error_message") or "no reason given")))
            if self.clock() - start + POLL_EVERY > POLL_FOR:
                raise ThreadsError("the image container was not ready after %d "
                                   "seconds (last status %s); nothing was posted"
                                   % (POLL_FOR, status or "none"))
            self.sleep(POLL_EVERY)

    def publish(self, container_id):
        body = self.http.call("POST", "%s/%s/threads_publish" % (API, self.user_id),
                              "threads_publish",
                              data={"creation_id": container_id,
                                    "access_token": self._token})
        if not body.get("id"):
            raise ThreadsError("threads_publish answered with no id")
        return str(body["id"])

    def permalink(self, media_id):
        body = self.http.call("GET", "%s/%s" % (API, media_id), "permalink",
                              params={"fields": "permalink",
                                      "access_token": self._token})
        return body.get("permalink")


class ThreadsPublisher(object):
    """``publish(body, row)`` for ``direct_publish``."""

    def __init__(self, client, upload_image=None):
        self.client = client
        self.upload_image = upload_image or image_host.upload_image

    def publish(self, body, row):
        from . import csv_pipeline as cp
        image = cp.row_image_path(row)
        image_url = None
        if image:
            try:
                image_url = self.upload_image(image)
            except image_host.ImageHostError as exc:
                raise ThreadsError("the image could not be hosted for Threads: "
                                   "%s; nothing was posted" % exc) from None
        container = self.client.create_container(body, image_url)
        if image_url:
            self.client.wait_finished(container)
        media_id = self.client.publish(container)
        result = {"post_id": media_id, "url": None}
        try:
            result["url"] = self.client.permalink(media_id)
        except ThreadsError as exc:
            # The post is live; only its link is missing.
            logger.warning("threads: posted %s but could not read its "
                           "permalink: %s", media_id, exc)
            result["permalink_error"] = str(exc)
        return result


def publisher_for(channel, profile, overlay, env, now, session=None,
                  sleep=time.sleep):
    """Check the token, refresh it when due, return a :class:`ThreadsPublisher`."""
    identity = pm.scheduled_config_str(overlay.get("identity_slug"))
    token = read_token(profile)
    problem = token_problem(token, identity, now)
    if problem:
        raise DirectConfigError(problem)
    if needs_refresh(token, now):
        logger.info("threads: token is over %d days old; refreshing",
                    REFRESH_AFTER.days)
        token = refresh_token(token, now, session=session)
        write_token(profile, token)
    return ThreadsPublisher(ThreadsClient(token, session=session, sleep=sleep))


# ── the auth tool's calls (tools/threads_auth.py) ──────────────────────────

def authorize_url(app_id, redirect_uri, state):
    return AUTHORIZE_URL + "?" + urlencode({
        "client_id": app_id, "redirect_uri": redirect_uri,
        "scope": ",".join(SCOPES), "response_type": "code", "state": state})


def mint_token(app_id, app_secret, redirect_uri, code, now, session=None):
    """Code to short-lived token to long-lived token, then ``/me``. Returns
    the token dict to store. Raises :class:`ThreadsError`."""
    http = _Http(session, [app_secret, code])
    short = http.call("POST", GRAPH + "/oauth/access_token", "oauth/access_token",
                      data={"client_id": app_id, "client_secret": app_secret,
                            "grant_type": "authorization_code",
                            "redirect_uri": redirect_uri, "code": code})
    if not short.get("access_token"):
        raise ThreadsError("oauth/access_token answered with no token")
    http.secrets.append(short["access_token"])
    long_ = http.call("GET", GRAPH + "/access_token", "th_exchange_token",
                      params={"grant_type": "th_exchange_token",
                              "client_secret": app_secret,
                              "access_token": short["access_token"]})
    if not long_.get("access_token") or not long_.get("expires_in"):
        raise ThreadsError("th_exchange_token answered with no long-lived token")
    http.secrets.append(long_["access_token"])
    me = http.call("GET", API + "/me", "me",
                   params={"fields": "id,username",
                           "access_token": long_["access_token"]})
    if not me.get("id") or not me.get("username"):
        raise ThreadsError("/me answered with no id or username")
    return {"access_token": long_["access_token"], "user_id": str(me["id"]),
            "username": me["username"], "scopes": list(SCOPES),
            "issued_at": _utc_z(now),
            "expires_at": _utc_z(now + timedelta(seconds=int(long_["expires_in"])))}
