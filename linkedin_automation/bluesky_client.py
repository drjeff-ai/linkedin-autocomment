"""Bluesky, posted directly over the AT Protocol (D-065 P2, DEC-132).

Plain HTTPS against the account's PDS (default ``https://bsky.social``) with
``requests``; no SDK. One run signs in once with the handle and an app
password (``com.atproto.server.createSession``); the session lives in memory
for that run only, is never written anywhere, and is refreshed once if the
PDS answers ``ExpiredToken``.

A post is one ``com.atproto.repo.createRecord`` in ``app.bsky.feed.post``:

* links become ``app.bsky.richtext.facet#link`` facets, with byte offsets on
  the UTF-8 text, because Bluesky does not auto-link;
* an image row uploads the file (``uploadBlob``, at most 1,000,000 bytes,
  refused rather than resized) and embeds ``app.bsky.embed.images`` with the
  row's alt text;
* a link row with no image gets an ``app.bsky.embed.external`` card from the
  page's og tags, with a card image only when its upload succeeds;
* the row's ``thread`` column posts as a reply to the first post.

Credentials: the handle is ``bluesky_handle`` in the overlay (not secret). The
app password is read from the variable ``bluesky_app_password_env`` names,
which must match :data:`PASSWORD_ENV_RE`; any other name is refused and never
read. The password and the session tokens are never logged, printed or stored.
"""

import logging
import os
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin

import requests

from . import channels
from . import image_host
from .direct_publish import DirectConfigError, DirectPublishError

logger = logging.getLogger(__name__)

DEFAULT_PDS = "https://bsky.social"
#: The only variable names the app password may be read from.
PASSWORD_ENV_RE = re.compile(r"^BLUESKY_APP_PASSWORD(_[A-Z0-9_]+)?$")
PASSWORD_ENV_RULE = "BLUESKY_APP_PASSWORD or BLUESKY_APP_PASSWORD_<SUFFIX>"
OVERLAY_KEYS = ("bluesky_handle", "bluesky_app_password_env", "pds")

POST_COLLECTION = "app.bsky.feed.post"
LINK_FEATURE = "app.bsky.richtext.facet#link"
TIMEOUT = 30
#: A link page read for its card is cut off here; og tags live in <head>.
PAGE_MAX_BYTES = 1000000
CARD_USER_AGENT = "Mozilla/5.0 (compatible; link-card/1.0)"

#: A link in the text: an http(s) URL up to whitespace, trailing punctuation
#: left out (a sentence's full stop is not part of the link).
_LINK_RE = re.compile(r"https?://[^\s<>\"]+", re.IGNORECASE)
_TRAILING = ".,;:!?'\")]}"


class BlueskyError(DirectPublishError):
    """A Bluesky call failed. The message names the call and the PDS's error,
    never a credential."""


def normalize_handle(handle):
    return str(handle or "").strip().lstrip("@").lower()


def default_identity(overlay):
    """The account the production gate checks when no identity_slug is set."""
    return normalize_handle(overlay.get("bluesky_handle"))


def password_env(overlay):
    """The allowed variable name, or raise :class:`DirectConfigError` without
    reading or repeating the configured one."""
    name = str(overlay.get("bluesky_app_password_env") or "").strip()
    if not name:
        raise DirectConfigError(
            "scheduled_posting.platforms.bluesky has no "
            "bluesky_app_password_env; set it to %s" % PASSWORD_ENV_RULE)
    if not PASSWORD_ENV_RE.match(name):
        raise DirectConfigError(
            "scheduled_posting.platforms.bluesky.bluesky_app_password_env is "
            "not an allowed name, so the variable it names was not read. "
            "Only %s is accepted." % PASSWORD_ENV_RULE)
    return name


def _settings(overlay, env):
    """``(pds, handle, password)`` or raise :class:`DirectConfigError`."""
    env = os.environ if env is None else env
    handle = normalize_handle(overlay.get("bluesky_handle"))
    if not handle:
        raise DirectConfigError(
            "scheduled_posting.platforms.bluesky has no bluesky_handle")
    name = password_env(overlay)
    password = (env.get(name) or "").strip()
    if not password:
        raise DirectConfigError(
            "%s is not set (or is empty); add the Bluesky app password to "
            ".env (never committed)" % name)
    pds = str(overlay.get("pds") or DEFAULT_PDS).strip().rstrip("/")
    if not pds.lower().startswith("https://"):
        raise DirectConfigError(
            "scheduled_posting.platforms.bluesky.pds must be an https:// URL")
    return pds, handle, password


def config_problem(profile, overlay, env=None, now=None):
    """Why this overlay cannot post, or None. Reads no network."""
    try:
        _settings(overlay, env)
    except DirectConfigError as exc:
        return str(exc)
    return None


def link_facets(text):
    """``app.bsky.richtext.facet`` link facets for every URL in ``text``.

    Offsets are UTF-8 byte offsets, as the lexicon requires: an emoji before
    the link moves it by four bytes, not one character.
    """
    facets = []
    for m in _LINK_RE.finditer(text or ""):
        url = m.group(0).rstrip(_TRAILING)
        if len(url) <= len("https://"):
            continue
        start = len(text[:m.start()].encode("utf-8"))
        end = start + len(url.encode("utf-8"))
        facets.append({"index": {"byteStart": start, "byteEnd": end},
                       "features": [{"$type": LINK_FEATURE, "uri": url}]})
    return facets


class _OgParser(HTMLParser):
    """og:title / og:description / og:image, with <title> and the plain
    description meta as fallbacks."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self._in_title = False
        self.title = ""

    def handle_starttag(self, tag, attrs):
        a = dict((k.lower(), v or "") for k, v in attrs)
        if tag == "meta":
            name = (a.get("property") or a.get("name") or "").lower()
            if name and name not in self.meta and a.get("content"):
                self.meta[name] = a["content"].strip()
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def page_card(url, html):
    """``{"uri", "title", "description", "image"}`` from a page's HTML.
    ``image`` is an absolute URL or ""."""
    p = _OgParser()
    try:
        p.feed(html or "")
    except Exception:  # malformed HTML still yields what was read
        logger.warning("link card: could not fully parse %s", url)
    m = p.meta
    title = (m.get("og:title") or m.get("twitter:title") or p.title.strip()
             or url)
    description = (m.get("og:description") or m.get("twitter:description")
                   or m.get("description") or "")
    image = m.get("og:image") or m.get("twitter:image") or ""
    return {"uri": url, "title": title[:300], "description": description[:1000],
            "image": urljoin(url, image) if image else ""}


def _utc_ms(now):
    return now.astimezone(timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


class BlueskyClient(object):
    """One signed-in session for one run."""

    def __init__(self, pds, handle, password, session=None, timeout=TIMEOUT):
        self.pds = pds
        self.handle = handle
        self._password = password
        self.http = session or requests.Session()
        self.timeout = timeout
        self._access = None
        self._refresh = None
        self.did = None

    def _scrub(self, text):
        text = str(text)
        for secret in (self._password, self._access, self._refresh):
            if secret:
                text = text.replace(secret, "[redacted]")
        return text

    def _request(self, nsid, token=None, json=None, data=None,
                 content_type=None, method="POST"):
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        if content_type:
            headers["Content-Type"] = content_type
        url = "%s/xrpc/%s" % (self.pds, nsid)
        try:
            resp = self.http.request(method, url, json=json, data=data,
                                     headers=headers, timeout=self.timeout)
        except requests.RequestException as exc:
            raise BlueskyError("%s: %s" % (nsid, self._scrub(
                "%s: %s" % (type(exc).__name__, exc))))
        try:
            body = resp.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        return resp.status_code, body

    def _error(self, nsid, status, body):
        return "%s: HTTP %s %s: %s" % (
            nsid, status, self._scrub(body.get("error") or ""),
            self._scrub(body.get("message") or ""))

    def login(self):
        """createSession, then check the PDS answered for the configured
        handle. Raises :class:`BlueskyError`."""
        nsid = "com.atproto.server.createSession"
        status, body = self._request(
            nsid, json={"identifier": self.handle, "password": self._password})
        if status != 200 or not body.get("accessJwt"):
            raise BlueskyError(self._error(nsid, status, body))
        self._access = body["accessJwt"]
        self._refresh = body.get("refreshJwt")
        self.did = body.get("did")
        answered = normalize_handle(body.get("handle"))
        if answered != self.handle:
            raise BlueskyError(
                "signed in as %s, not the configured %s; nothing was posted"
                % (answered or "an account with no handle", self.handle))
        return self

    def _refresh_session(self):
        nsid = "com.atproto.server.refreshSession"
        status, body = self._request(nsid, token=self._refresh)
        if status != 200 or not body.get("accessJwt"):
            raise BlueskyError(self._error(nsid, status, body))
        self._access = body["accessJwt"]
        self._refresh = body.get("refreshJwt") or self._refresh

    def call(self, nsid, json=None, data=None, content_type=None):
        """An authenticated call. ``ExpiredToken`` refreshes the session and
        retries once; anything else raises."""
        for attempt in (1, 2):
            status, body = self._request(nsid, token=self._access, json=json,
                                         data=data, content_type=content_type)
            if status == 200:
                return body
            if attempt == 1 and body.get("error") == "ExpiredToken":
                logger.info("bluesky: session expired; refreshing once")
                self._refresh_session()
                continue
            raise BlueskyError(self._error(nsid, status, body))
        raise AssertionError("unreachable")

    def upload_blob(self, data, mime):
        body = self.call("com.atproto.repo.uploadBlob", data=data,
                         content_type=mime)
        blob = body.get("blob")
        if not isinstance(blob, dict):
            raise BlueskyError("com.atproto.repo.uploadBlob answered with no blob")
        return blob

    def create_post(self, record):
        """``(uri, cid)`` of the new post."""
        body = self.call("com.atproto.repo.createRecord",
                         json={"repo": self.did, "collection": POST_COLLECTION,
                               "record": record})
        uri, cid = body.get("uri"), body.get("cid")
        if not uri or not cid:
            raise BlueskyError("com.atproto.repo.createRecord answered with "
                               "no uri or cid")
        return uri, cid


def post_url(handle, uri):
    """``https://bsky.app/profile/<handle>/post/<rkey>`` for an at:// uri."""
    return "https://bsky.app/profile/%s/post/%s" % (handle, uri.rsplit("/", 1)[-1])


class BlueskyPublisher(object):
    """``publish(body, row)`` for ``direct_publish``."""

    def __init__(self, client, channel=channels.BLUESKY, fetch=None, clock=None):
        self.client = client
        self.channel = channel
        self.fetch = fetch or self._fetch
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _fetch(self, url):
        """``(content_type, bytes)`` of a public URL, at most
        :data:`PAGE_MAX_BYTES`."""
        resp = requests.get(url, timeout=15, stream=True,
                            headers={"User-Agent": CARD_USER_AGENT})
        try:
            resp.raise_for_status()
            data = resp.raw.read(PAGE_MAX_BYTES + 1, decode_content=True)
        finally:
            resp.close()
        return resp.headers.get("Content-Type", ""), data

    def _record(self, text, **extra):
        record = {"$type": POST_COLLECTION, "text": text,
                  "createdAt": _utc_ms(self.clock()), "langs": ["en"]}
        facets = link_facets(text)
        if facets:
            record["facets"] = facets
        record.update(extra)
        return record

    def image_embed(self, path, alt):
        data, mime, _ext = image_host.read_image(path)
        limit = self.channel.image_max_bytes
        if limit is not None and len(data) > limit:
            raise BlueskyError(
                "image is %d bytes, over Bluesky's %d-byte limit: %s. Shrink "
                "it; it is never resized automatically. Nothing was posted."
                % (len(data), limit, path))
        blob = self.client.upload_blob(data, mime)
        return {"$type": "app.bsky.embed.images",
                "images": [{"alt": alt or "", "image": blob}]}

    def link_card(self, url):
        """An ``app.bsky.embed.external`` card. A page that cannot be read
        still gets a card (its URL as the title); a card image that cannot be
        read or uploaded is left out."""
        card = {"uri": url, "title": url, "description": "", "image": ""}
        try:
            _ctype, data = self.fetch(url)
            card = page_card(url, data[:PAGE_MAX_BYTES].decode(
                "utf-8", errors="replace"))
        except Exception as exc:
            logger.warning("link card: could not read %s (%s); card has no "
                           "title or description", url, type(exc).__name__)
        external = {"uri": url, "title": card["title"],
                    "description": card["description"]}
        if card["image"]:
            try:
                _ctype, img = self.fetch(card["image"])
                sniffed = image_host.sniff_image_type(img)
                if sniffed is None:
                    raise ValueError("not an image")
                if len(img) > (self.channel.image_max_bytes or len(img)):
                    raise ValueError("card image over the size limit")
                external["thumb"] = self.client.upload_blob(img, sniffed[0])
            except Exception as exc:
                logger.warning("link card: no card image for %s (%s)", url,
                               exc if isinstance(exc, ValueError)
                               else type(exc).__name__)
        return {"$type": "app.bsky.embed.external", "external": external}

    def publish(self, body, row):
        from . import csv_pipeline as cp
        image = cp.row_image_path(row)
        link = cp.row_link(row)
        extra = {}
        if image:
            alt = str(row.get(self.channel.alt_text_column) or "").strip()
            extra["embed"] = self.image_embed(image, alt)
        elif link:
            extra["embed"] = self.link_card(link)
        uri, cid = self.client.create_post(self._record(body, **extra))
        result = {"post_id": uri, "url": post_url(self.client.handle, uri)}
        thread = str(row.get(self.channel.thread_column) or "").strip()
        if thread:
            ref = {"uri": uri, "cid": cid}
            try:
                reply_uri, _cid = self.client.create_post(
                    self._record(thread, reply={"root": ref, "parent": ref}))
            except DirectPublishError as exc:
                raise BlueskyError(
                    "the post is live (%s) but its thread reply failed: %s"
                    % (result["url"], exc), posted=True, result=result)
            result["thread_post_id"] = reply_uri
            result["thread_url"] = post_url(self.client.handle, reply_uri)
        return result


def publisher_for(channel, profile, overlay, env, now, session=None):
    """Sign in and return a :class:`BlueskyPublisher`. Raises
    :class:`DirectConfigError` or :class:`BlueskyError`."""
    pds, handle, password = _settings(overlay, env)
    client = BlueskyClient(pds, handle, password, session=session).login()
    return BlueskyPublisher(client, channel)
