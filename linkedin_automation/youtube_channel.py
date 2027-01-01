"""YouTube Shorts as a channel of the platform (V1, DEC-058, DEC-059).

Ported from video-publisher (``tools/intake_videos.py``, ``tools/schedule_youtube.py``,
``src/manifest.py``, ``src/db.py``), not imported from it. The Google calls are
all in :mod:`youtube_api`.

**One publisher per channel (DEC-058(2)).** video-publisher's
``config/moved_to_platform.yaml`` lists the brands that have moved here. The
upload path here refuses unless the profile's ``vp_brand`` is in it, and
video-publisher refuses every brand that is. Jeff adds the brand himself, with
``youtube-cutover``. Every command here also holds this channel's
``publisher_lock``, so two runs of this app never upload at once.

**Files**, all under ``data/<profile>/youtube/`` and all written temp-then-rename:

* ``youtube_state.json``: one record per video, keyed by its source folder name
  (``C-012-ask-first-accept-later``; video-publisher's ``-yt`` suffix dropped).
* ``quota_ledger.json``: units spent per Pacific date (YouTube's quota day).
  A profile with a ``quota_group`` uses ``data/_quota/<group>/quota_ledger.json``
  instead, shared with every profile on the same Google Cloud project (DEC-107).
* ``oauth_token.json``: the refresh token ``tools/youtube_auth.py`` stores.
  Gitignored with the rest of ``data/``; never printed.

**States.** ``queued`` (known, not uploaded), ``attempting`` (written before the
upload call; if a run dies here nobody knows whether the video exists, so it
blocks every later upload run until a person checks Studio and edits the
record), ``uploaded`` (YouTube has it; *scheduled* while its ``publish_at`` is
ahead, *live* after), ``failed``.

Every upload is ``private`` with ``status.publishAt``: YouTube makes it public
at that time. An item with no date is dated first; an existing date never
changes.
"""

import functools
import json
import logging
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import channels
from . import platforms
from . import profile_manager as pm
from . import publisher_lock
from . import youtube_api
from . import youtube_posting

logger = logging.getLogger(__name__)

CHANNEL = channels.get(platforms.YOUTUBE)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REFUSED = 2
EXIT_PRODUCTION_REFUSED = pm.EXIT_PRODUCTION_REFUSED

QUEUED = "queued"
ATTEMPTING = "attempting"
UPLOADED = "uploaded"
FAILED = "failed"
#: R14 (DEC-097(2)): set private with no publishAt on YouTube, never deleted,
#: and never scheduled, moved, linked or published again by code.
RETIRED = "retired"
STATES = (QUEUED, ATTEMPTING, UPLOADED, FAILED, RETIRED)

#: YouTube's quota day runs on Pacific time, whatever the profile's zone.
PACIFIC = ZoneInfo("America/Los_Angeles")
#: YouTube refuses a publishAt that is not comfortably in the future.
PUBLISH_AT_MIN_LEAD = timedelta(minutes=15)

DEFAULT_DAILY_LIMIT = 10000
DEFAULT_UPLOAD_UNITS = 1600
DEFAULT_COMMENT_UNITS = 50
DEFAULT_THUMBNAIL_UNITS = 50     # thumbnails.set (V2, D-028)
#: ``channels.list mine`` (the identity check before uploads).
CHANNEL_CHECK_UNITS = 1
DEFAULT_CATEGORY_ID = "27"  # what every aws item used (video-publisher intake)

TITLE_MAX = 100             # YouTube's limit; over it the item is skipped, never cut
DESCRIPTION_MAX = 4900      # video-publisher's margin under YouTube's 5000
TAGS_MAX_TOTAL = 500        # YouTube's limit on the combined tag string

#: The three per-profile layout keys (V3, D-029, DEC-069). Each default is
#: the topfive layout, so a profile that sets none of them reads as before.
DEFAULT_ITEM_PREFIX = "C"
DEFAULT_VIDEO_SUFFIX = "-vertical.mp4"
METADATA_SHORTS_SECTION = "shorts_section"   # ``### YouTube Shorts`` bullets
METADATA_TITLE_SECTIONS = "title_sections"   # ``## Title``, ``## Description``, ``## Tags``
METADATA_FORMATS = (METADATA_SHORTS_SECTION, METADATA_TITLE_SECTIONS)
ITEM_PREFIX_RE = re.compile(r"[A-Za-z]+")

ITEM_DIR_RE = re.compile(r"^C-(\d+)-.+$")
#: Named skips. Every other folder whose name starts with ``_`` (``_posted``,
#: ``_superseded``) is skipped the same way.
SKIP_DIRS = {"_posted", "ready-to-publish"}
SHORTS_HEADING_RE = re.compile(r"^#{1,6}\s+YouTube Shorts\b", re.IGNORECASE)
HEADING_RE = re.compile(r"^#{1,6}\s")
FIELD_RE = re.compile(r"^-\s+\*\*([^*]+?):\*\*\s*(.*)$")
TITLE_SECTION_RE = re.compile(r"^##\s+(Title|Description|Tags)\s*$", re.IGNORECASE)

#: video-publisher's item folders carry this suffix; ids here do not.
VP_SUFFIX = "-yt"
MARKER_RELPATH = os.path.join("config", "moved_to_platform.yaml")
VP_DB_RELPATH = os.path.join("data", "publish_log.db")

STATE_NAME = "youtube_state.json"
QUOTA_NAME = "quota_ledger.json"
TOKEN_NAME = "oauth_token.json"
#: The paid-call ledger, by relative path, as every other caller writes it.
USAGE_LOG = "api_usage.jsonl"

CONFIG_KEYS = {"vp_brand", "vp_root", "channel_id", "content_root",
               "publish_time", "tz", "per_day", "quota", "category_id",
               # Y1's commenting settings (youtube_engage.parse_engagement
               # validates them). Publishing never reads this key.
               "engagement",
               # V3 layout keys (DEC-069), all optional.
               "item_prefix", "video_suffix", "metadata_format",
               # R11 (DEC-091): extra series with no part lines, e.g.
               # {"one-tip": {"name": "ONE TIP"}}.
               "series_groups",
               # R12 (DEC-092): the time of day an "extra" topical video goes out.
               "extra_time",
               # R19 (DEC-109): true lets a second video go out on a day.
               "extra_videos",
               # R20 (DEC-111): id fragments of serials whose new episodes go
               # straight after the latest dated one.
               "lead_series",
               # R18 (DEC-107): profiles on one Google Cloud project share a ledger.
               "quota_group",
               # R21 (DEC-114): a fixed footer for every description.
               "description_footer"}
REQUIRED_KEYS = ("vp_brand", "vp_root", "channel_id", "content_root",
                 "publish_time", "tz")
QUOTA_KEYS = {"daily_limit", "upload_units", "comment_units", "thumbnail_units",
              "engage_reserve"}
#: Units `schedule` leaves unspent each day so comment runs can still run (DEC-088).
DEFAULT_ENGAGE_RESERVE = 1500
#: Local time an "extra" topical video publishes (DEC-092(1)).
DEFAULT_EXTRA_TIME = "17:00"
#: ``data/_quota/<group>/`` holds a quota group's ledger (R18, DEC-107).
QUOTA_GROUP_DIR = "_quota"
QUOTA_GROUP_RE = re.compile(r"[a-z0-9-]+")
#: How long one read or charge waits for the group ledger's lock, in total.
#: It is held for one read and one write, so this passes only if a holder hangs.
GROUP_LOCK_SECONDS = 30


class YouTubeRefused(RuntimeError):
    """A check failed before anything was sent. Nothing was uploaded."""


# ── config ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class YouTubeConfig:
    profile: str
    vp_brand: str
    vp_root: str
    channel_id: str
    content_root: str
    hour: int
    minute: int
    tz: ZoneInfo
    per_day: int
    daily_limit: int
    upload_units: int
    comment_units: int
    category_id: str
    thumbnail_units: int = DEFAULT_THUMBNAIL_UNITS
    engage_reserve: int = DEFAULT_ENGAGE_RESERVE
    item_prefix: str = DEFAULT_ITEM_PREFIX
    #: One suffix, or a tuple tried in order (the first file that matches wins).
    video_suffix: object = DEFAULT_VIDEO_SUFFIX
    metadata_format: object = METADATA_SHORTS_SECTION
    #: ``((key, name), ...)`` from ``series_groups`` (R11, DEC-091(1)).
    series_groups: tuple = ()
    #: Local time of day of an "extra" topical video (R12, DEC-092(1)).
    extra_hour: int = 17
    extra_minute: int = 0
    #: Profiles with the same group share one quota ledger (R18, DEC-107).
    quota_group: object = None
    #: One video a day unless true (R19, DEC-109): nothing is placed at extra_time.
    extra_videos: bool = False
    #: Id fragments of serials placed after their latest episode (R20, DEC-111).
    lead_series: tuple = ()
    #: Item prefixes of the other profiles on this ``content_root`` (R18b).
    sibling_prefixes: tuple = ()
    #: R21 (DEC-114): a :class:`DescriptionFooter`, or None.
    description_footer: object = None


def _positive_int(value, where):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise YouTubeRefused("%s must be a whole number >= 1, got %r" % (where, value))
    return value


def _non_negative_int(value, where):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise YouTubeRefused("%s must be a whole number >= 0, got %r" % (where, value))
    return value


def youtube_config(profile, profile_cfg=None) -> YouTubeConfig:
    """``scheduled_posting.platforms.youtube`` of ``profile``, validated.

    Refuses a profile that is not registered (reading its config would create
    a folder for it), a missing section, a missing or unknown key.
    """
    if profile not in pm.load_profiles()["profiles"]:
        raise YouTubeRefused("no profile %r is registered" % profile)
    cfg = profile_cfg if profile_cfg is not None else pm.get_profile_config(profile)
    section = (cfg or {}).get("scheduled_posting")
    overlays = section.get("platforms") if isinstance(section, dict) else None
    raw = overlays.get(CHANNEL.id) if isinstance(overlays, dict) else None
    if not isinstance(raw, dict):
        raise YouTubeRefused("profile %r has no scheduled_posting.platforms.%s "
                             "section, so YouTube is not set up for it"
                             % (profile, CHANNEL.id))
    where = "scheduled_posting.platforms.%s" % CHANNEL.id
    unknown = sorted(set(raw) - CONFIG_KEYS)
    if unknown:
        raise YouTubeRefused("%s has unknown keys: %s" % (where, ", ".join(unknown)))
    for key in REQUIRED_KEYS:
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise YouTubeRefused("%s.%s is missing" % (where, key))
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw["publish_time"].strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise YouTubeRefused("%s.publish_time must be HH:MM, got %r"
                             % (where, raw["publish_time"]))
    try:
        tz = ZoneInfo(raw["tz"].strip())
    except (KeyError, ValueError) as exc:
        raise YouTubeRefused("%s.tz is not a time zone: %r (%s)"
                             % (where, raw["tz"], type(exc).__name__))
    quota = raw.get("quota", {})
    if not isinstance(quota, dict) or set(quota) - QUOTA_KEYS:
        raise YouTubeRefused("%s.quota takes only %s"
                             % (where, ", ".join(sorted(QUOTA_KEYS))))
    item_prefix, video_suffix, metadata_format = _layout(raw, where)
    extra = raw.get("extra_time", DEFAULT_EXTRA_TIME)
    em = re.fullmatch(r"(\d{1,2}):(\d{2})", extra.strip()) if isinstance(extra, str) else None
    if not em or int(em.group(1)) > 23 or int(em.group(2)) > 59:
        raise YouTubeRefused("%s.extra_time must be HH:MM, got %r" % (where, extra))
    extra_videos = raw.get("extra_videos", False)
    if not isinstance(extra_videos, bool):
        raise YouTubeRefused("%s.extra_videos must be true or false, got %r"
                             % (where, extra_videos))
    lead = raw.get("lead_series", [])
    if not isinstance(lead, list) or not all(isinstance(f, str) and f.strip()
                                             for f in lead):
        raise YouTubeRefused("%s.lead_series must be a list of non-empty strings, "
                             "got %r" % (where, lead))
    group = _quota_group(raw, where)
    footer = _description_footer(raw.get("description_footer"),
                                 where + ".description_footer")
    siblings = _sibling_prefixes(profile, raw["content_root"], item_prefix)
    return YouTubeConfig(
        profile=profile,
        vp_brand=raw["vp_brand"].strip(),
        vp_root=raw["vp_root"].strip(),
        channel_id=raw["channel_id"].strip(),
        content_root=raw["content_root"].strip(),
        hour=int(m.group(1)), minute=int(m.group(2)), tz=tz,
        per_day=_positive_int(raw.get("per_day", 1), where + ".per_day"),
        daily_limit=_positive_int(quota.get("daily_limit", DEFAULT_DAILY_LIMIT),
                                  where + ".quota.daily_limit"),
        upload_units=_positive_int(quota.get("upload_units", DEFAULT_UPLOAD_UNITS),
                                   where + ".quota.upload_units"),
        comment_units=_positive_int(quota.get("comment_units", DEFAULT_COMMENT_UNITS),
                                    where + ".quota.comment_units"),
        category_id=str(raw.get("category_id") or DEFAULT_CATEGORY_ID),
        thumbnail_units=_positive_int(
            quota.get("thumbnail_units", DEFAULT_THUMBNAIL_UNITS),
            where + ".quota.thumbnail_units"),
        engage_reserve=_non_negative_int(
            quota.get("engage_reserve", DEFAULT_ENGAGE_RESERVE),
            where + ".quota.engage_reserve"),
        item_prefix=item_prefix, video_suffix=video_suffix,
        metadata_format=metadata_format,
        series_groups=_series_groups(raw.get("series_groups", {}), where),
        extra_hour=int(em.group(1)), extra_minute=int(em.group(2)),
        quota_group=group, extra_videos=extra_videos, sibling_prefixes=siblings,
        lead_series=tuple(f.strip() for f in lead),
        description_footer=footer,
    )


# ── the description footer (R21, DEC-114) ───────────────────────────────────

PAGE_PLACEHOLDER = "{page}"
FOOTER_KEYS = {"lines", "page_line", "page_default", "pages"}
FOOTER_ITEM_RE = re.compile(r"^([A-Za-z]+-\d+)(?:-|$)")
#: YouTube's own limit on a description; the footer is skipped, never cut,
#: when adding it would pass this.
DESCRIPTION_LIMIT = 5000


@dataclass(frozen=True)
class DescriptionFooter:
    """``lines`` with ``{page}`` in ``lines[page_line]``; ``pages`` is
    ``((ITEM_PREFIX, url), ...)`` with upper-case prefixes."""
    lines: tuple
    page_line: int
    page_default: str
    pages: tuple


def _footer_text(value, where):
    if not isinstance(value, str) or not value.strip():
        raise YouTubeRefused("%s must be a non-empty string, got %r" % (where, value))
    if "<" in value or ">" in value:
        raise YouTubeRefused("%s: YouTube refuses < and > in a description" % where)
    if LINK_MARK in value:
        raise YouTubeRefused("%s must not hold %s (the link guard would drop it)"
                             % (where, LINK_MARK))
    if "\n" in value or "\r" in value:
        raise YouTubeRefused("%s must be one line, got %r" % (where, value))
    return value


def _description_footer(raw, where):
    """A validated :class:`DescriptionFooter`, or None when the key is absent."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise YouTubeRefused("%s must be an object" % where)
    unknown = sorted(set(raw) - FOOTER_KEYS)
    missing = sorted(FOOTER_KEYS - set(raw))
    if unknown or missing:
        raise YouTubeRefused("%s takes exactly %s (unknown: %s; missing: %s)"
                             % (where, ", ".join(sorted(FOOTER_KEYS)),
                                ", ".join(unknown) or "none", ", ".join(missing) or "none"))
    lines = raw["lines"]
    if not isinstance(lines, list) or not lines:
        raise YouTubeRefused("%s.lines must be a non-empty list of strings" % where)
    lines = tuple(_footer_text(x, "%s.lines[%d]" % (where, i)) for i, x in enumerate(lines))
    at = raw["page_line"]
    if isinstance(at, bool) or not isinstance(at, int) or not 0 <= at < len(lines):
        raise YouTubeRefused("%s.page_line must be an index into lines (0 to %d), got %r"
                             % (where, len(lines) - 1, at))
    for i, line in enumerate(lines):
        if (PAGE_PLACEHOLDER in line) != (i == at):
            raise YouTubeRefused("%s: %s must be in lines[%d] (page_line) and nowhere "
                                 "else; see lines[%d]" % (where, PAGE_PLACEHOLDER, at, i))
    if lines[at].count(PAGE_PLACEHOLDER) != 1:
        raise YouTubeRefused("%s: lines[%d] must hold %s exactly once"
                             % (where, at, PAGE_PLACEHOLDER))
    default = _footer_text(raw["page_default"], where + ".page_default")
    pages = raw["pages"]
    if not isinstance(pages, dict):
        raise YouTubeRefused("%s.pages must be an object of item prefix to url" % where)
    seen = {}
    for key, url in pages.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z]+-\d+", key):
            raise YouTubeRefused("%s.pages: %r is not an item prefix like CO-001"
                                 % (where, key))
        if key.upper() in seen:
            raise YouTubeRefused("%s.pages: %s is listed twice" % (where, key.upper()))
        seen[key.upper()] = _footer_text(url, "%s.pages[%s]" % (where, key))
    return DescriptionFooter(lines, at, default, tuple(sorted(seen.items())))


def footer_prefix(item_id):
    """The ``XX-NNN`` part of an item id, upper-cased, or None (``bco-eg-004``)."""
    m = FOOTER_ITEM_RE.match(item_id or "")
    return m.group(1).upper() if m else None


def footer_for(item_id, cfg):
    """The footer text for ``item_id`` (lines joined with newlines, ``{page}``
    filled), or None when the profile has no ``description_footer``. Pure."""
    footer = getattr(cfg, "description_footer", None)
    if footer is None:
        return None
    page = dict(footer.pages).get(footer_prefix(item_id), footer.page_default)
    return "\n".join(line.replace(PAGE_PLACEHOLDER, page) if i == footer.page_line
                     else line for i, line in enumerate(footer.lines))


def with_footer(description, footer):
    """``description`` with ``footer`` after a blank line; unchanged when it
    already holds the footer exactly. Pure."""
    if not footer or footer in (description or ""):
        return description
    return (description or "").rstrip() + "\n\n" + footer


def footer_fits(description):
    """False when ``description`` passes YouTube's limit, in characters or UTF-8 bytes."""
    return (len(description) <= DESCRIPTION_LIMIT
            and len(description.encode("utf-8")) <= DESCRIPTION_LIMIT)


def _overlay(cfg):
    """The raw ``scheduled_posting.platforms.youtube`` dict of a config, or {}."""
    section = (cfg or {}).get("scheduled_posting")
    overlays = section.get("platforms") if isinstance(section, dict) else None
    raw = overlays.get(CHANNEL.id) if isinstance(overlays, dict) else None
    return raw if isinstance(raw, dict) else {}


def _root_key(path):
    return os.path.normcase(os.path.normpath(path.strip()))


def _sibling_prefixes(profile, content_root, item_prefix):
    """The item prefixes of the other registered profiles that read the same
    content folder. Refuses one with the same prefix: both would take, and
    publish, every folder (DEC-107(2))."""
    found = []
    for other in pm.load_profiles()["profiles"]:
        if other == profile:
            continue
        raw = _overlay(pm.read_stored_config(other))
        root = raw.get("content_root")
        if not isinstance(root, str) or not root.strip() \
                or _root_key(root) != _root_key(content_root):
            continue
        prefix = raw.get("item_prefix", DEFAULT_ITEM_PREFIX)
        if prefix == item_prefix:
            raise YouTubeRefused(
                "profiles %s and %s both read %s with item_prefix %r; two profiles may "
                "share a content_root only with different prefixes"
                % (profile, other, content_root.strip(), item_prefix))
        if isinstance(prefix, str) and ITEM_PREFIX_RE.fullmatch(prefix):
            found.append(prefix)
    return tuple(found)


def _quota_group(raw, where):
    """The validated ``quota_group``, or None when the key is absent."""
    if "quota_group" not in raw:
        return None
    group = raw["quota_group"]
    if not isinstance(group, str) or not QUOTA_GROUP_RE.fullmatch(group):
        raise YouTubeRefused("%s.quota_group must be lower-case letters, digits and "
                             "\"-\", like \"project-a\", got %r" % (where, group))
    return group


def quota_group_of(profile):
    """``(group, member profiles)`` for ``profile``: every registered profile
    whose stored config names the same group, in registration order. ``(None,
    [profile])`` when it has none."""
    group = _quota_group(_overlay(pm.get_profile_config(profile)),
                         "scheduled_posting.platforms.%s" % CHANNEL.id)
    if group is None:
        return None, [profile]
    return group, [p for p in pm.load_profiles()["profiles"]
                   if p == profile
                   or _overlay(pm.read_stored_config(p)).get("quota_group") == group]


SERIES_GROUP_KEY_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _series_groups(raw, where):
    """``((key, name), ...)`` from ``series_groups``. A key is lower-case
    words joined by ``-`` (``one-tip``); each value is ``{"name": <text>}``."""
    bad = ('%s.series_groups must be {"<key>": {"name": "<title>"}}, with keys '
           'like "one-tip", got %r' % (where, raw))
    if not isinstance(raw, dict):
        raise YouTubeRefused(bad)
    out = []
    for key in sorted(raw):
        val = raw[key]
        if (not isinstance(key, str) or not SERIES_GROUP_KEY_RE.match(key)
                or not isinstance(val, dict) or set(val) != {"name"}
                or not isinstance(val["name"], str) or not val["name"].strip()):
            raise YouTubeRefused(bad)
        out.append((key, val["name"].strip()))
    return tuple(out)


def _layout(raw, where):
    """``(item_prefix, video_suffix, metadata_format)`` from the overlay, each
    defaulted to the topfive layout. A bad value refuses. The metadata format
    is only ever what the config says, never detected from a file."""
    prefix = raw.get("item_prefix", DEFAULT_ITEM_PREFIX)
    if not isinstance(prefix, str) or not ITEM_PREFIX_RE.fullmatch(prefix):
        raise YouTubeRefused("%s.item_prefix must be letters only, like \"C\" or "
                             "\"TH\", got %r" % (where, prefix))
    suffix = raw.get("video_suffix", DEFAULT_VIDEO_SUFFIX)
    bad = ("%s.video_suffix must end in .mp4, like \"-vertical.mp4\" (or be a list "
           "of such suffixes), got %r" % (where, suffix))

    def _one_ok(x):
        return (isinstance(x, str) and x == x.strip()
                and x.lower().endswith(".mp4") and len(x) > len(".mp4"))
    if isinstance(suffix, list):
        if not suffix or not all(_one_ok(x) for x in suffix):
            raise YouTubeRefused(bad)
        suffix = tuple(suffix)
    elif not _one_ok(suffix):
        raise YouTubeRefused(bad)
    fmt = raw.get("metadata_format", METADATA_SHORTS_SECTION)
    bad_fmt = ("%s.metadata_format must be one of %s (or a non-empty list of them), "
               "got %r" % (where, ", ".join(METADATA_FORMATS), fmt))
    if isinstance(fmt, list):
        if not fmt or not all(isinstance(x, str) and x in METADATA_FORMATS for x in fmt):
            raise YouTubeRefused(bad_fmt)
        fmt = tuple(fmt)
    elif not isinstance(fmt, str) or fmt not in METADATA_FORMATS:
        raise YouTubeRefused(bad_fmt)
    return prefix, suffix, fmt


# ── files ───────────────────────────────────────────────────────────────────

def channel_dir(profile):
    return os.path.join(pm.DATA_ROOT, profile, CHANNEL.id)


def state_path(profile):
    return os.path.join(channel_dir(profile), STATE_NAME)


def quota_path(profile):
    return os.path.join(channel_dir(profile), QUOTA_NAME)


def group_quota_path(group):
    return os.path.join(pm.DATA_ROOT, QUOTA_GROUP_DIR, group, QUOTA_NAME)


def token_path(profile):
    return os.path.join(channel_dir(profile), TOKEN_NAME)


def write_json_atomic(path, obj):
    """Write ``obj`` to ``path`` through ``<path>.tmp`` and a rename, so a
    reader sees the old file or the new one, never half of one."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path, default):
    """The JSON object at ``path``, or ``default`` when there is no file.

    An unreadable file refuses rather than reading as empty: an empty state
    would make every uploaded video look new.
    """
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise YouTubeRefused("%s is unreadable (%s); nothing was done"
                             % (path, type(exc).__name__))
    if not isinstance(data, dict):
        raise YouTubeRefused("%s is not a JSON object; nothing was done" % path)
    return data


def load_state(profile):
    state = read_json(state_path(profile), {"version": 1, "items": {}})
    if not isinstance(state.get("items"), dict):
        raise YouTubeRefused("%s has no items object" % state_path(profile))
    return state


def save_state(profile, state):
    write_json_atomic(state_path(profile), state)


# ── time ────────────────────────────────────────────────────────────────────

def utc_z(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_instant(value):
    """An ISO-8601 instant (``Z``, an offset, or a YAML datetime) as aware UTC.
    A value with no zone refuses: a time without one is a guess."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("%r has no UTC offset" % (value,))
    return dt.astimezone(timezone.utc)


def publish_at_refusal(publish_at, now):
    """Why an item may not be uploaded now, or None. No date is a refusal here:
    this channel only uploads scheduled videos."""
    try:
        when = parse_instant(publish_at)
    except ValueError as exc:
        return "invalid publish_at: %s" % exc
    if when is None:
        return "no publish_at"
    if when - now < PUBLISH_AT_MIN_LEAD:
        return ("publish_at %s is less than %d minutes ahead"
                % (utc_z(when), PUBLISH_AT_MIN_LEAD.total_seconds() // 60))
    return None


# ── intake (the topfive layout) ─────────────────────────────────────────────

def strip_angle_brackets(text):
    """YouTube rejects < and > in titles and descriptions."""
    return text.replace("<", "").replace(">", "")


def parse_youtube_shorts(text):
    """``{"title", "description", "tags"}`` from the ``### YouTube Shorts``
    section of ``youtube.md``, or None when there is no such section.

    Only that section is read. Description: continuation lines with their
    indentation removed, paragraphs joined by one blank line. Tags: comma
    separated. A field the section lacks is None.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start = next((i for i, line in enumerate(lines)
                  if SHORTS_HEADING_RE.match(line)), None)
    if start is None:
        return None
    fields = {}
    current = None
    for line in lines[start + 1:]:
        if HEADING_RE.match(line):
            break
        m = FIELD_RE.match(line)
        if m:
            current = m.group(1).strip().lower()
            fields[current] = [m.group(2)] if m.group(2).strip() else []
        elif current is not None:
            fields[current].append(line)

    return _shorts_text(fields)


def _paragraphs(raw):
    """Lines with their indentation removed, grouped at blank lines."""
    paras, cur = [], []
    for line in raw:
        if line.strip():
            cur.append(line.strip())
        elif cur:
            paras.append("\n".join(cur))
            cur = []
    if cur:
        paras.append("\n".join(cur))
    return paras


def _shorts_text(fields):
    """``{"title", "description", "tags"}`` from each field's raw lines. Title:
    one line from the first paragraph only (DEC-105), with ``title_extra``
    counting any later ones. Description: paragraphs joined by one blank line.
    Tags: comma separated. A field not in ``fields`` is None."""
    title = description = tags = None
    extra = 0
    if "title" in fields:
        paragraphs = _paragraphs(fields["title"])
        if paragraphs:
            title = " ".join(paragraphs[0].split()) or None
            extra = len(paragraphs) - 1
    if "description" in fields:
        description = "\n\n".join(_paragraphs(fields["description"])) or None
    if "tags" in fields:
        joined = " ".join(x.strip() for x in fields["tags"])
        tags = [t.strip() for t in joined.split(",") if t.strip()] or None
    parsed = {"title": title, "description": description, "tags": tags}
    if extra:
        parsed["title_extra"] = extra
    return parsed


def parse_title_sections(text):
    """``{"title", "description", "tags"}`` from the ``## Title``,
    ``## Description`` and ``## Tags`` sections of ``youtube.md`` (V3, the
    Teratoma House layout). Each body runs to the next heading of any level.
    Everything else in the file is ignored. The text rules are
    :func:`parse_youtube_shorts`'s. A section the file lacks is None. A section
    given twice raises ``ValueError``, because which one is meant is a guess."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    fields = {}
    current = None
    for line in lines:
        m = TITLE_SECTION_RE.match(line)
        if m:
            current = m.group(1).lower()
            if current in fields:
                raise ValueError("youtube.md has ## %s twice" % m.group(1))
            fields[current] = []
        elif HEADING_RE.match(line):
            current = None
        elif current is not None:
            fields[current].append(line)
    return _shorts_text(fields)


def metadata_fields(text, metadata_format=METADATA_SHORTS_SECTION):
    """``(fields, None)`` or ``(None, reason)`` for a ``youtube.md``, read in
    the configured format and held to :func:`shorts_fields`' limits.
    ``metadata_format`` may be a list or tuple: the first layout that yields
    fields wins, and when none does the reason names every layout tried."""
    if not isinstance(metadata_format, str):
        tried = []
        for one in tuple(metadata_format):
            fields, reason = metadata_fields(text, one)
            if fields:
                return fields, None
            tried.append("%s: %s" % (one, reason))
        return None, "no usable metadata layout (tried %s)" % "; ".join(tried)
    if metadata_format == METADATA_SHORTS_SECTION:
        return shorts_fields(parse_youtube_shorts(text))
    if metadata_format == METADATA_TITLE_SECTIONS:
        try:
            parsed = parse_title_sections(text)
        except ValueError as exc:
            return None, str(exc)
        return shorts_fields(parsed, missing="youtube.md has no ## %s section")
    raise YouTubeRefused("unknown metadata_format %r" % (metadata_format,))


def youtube_tags_length(tags):
    """What YouTube counts against its 500: a tag with a space counts with
    its quotes, plus one comma between tags."""
    return sum(len(t) + (2 if " " in t else 0) for t in tags) + max(len(tags) - 1, 0)


def shorts_fields(shorts, missing="YouTube Shorts section has no %s"):
    """``(fields, None)`` or ``(None, reason)``. Never cuts: over a limit skips.
    ``missing`` words the reason for an absent field (``%s`` is its name)."""
    if shorts is None:
        return None, "no YouTube Shorts section in youtube.md"
    for key in ("title", "description", "tags"):
        if not shorts.get(key):
            return None, missing % key.capitalize()
    title = strip_angle_brackets(shorts["title"]).strip()
    description = strip_angle_brackets(shorts["description"]).strip()
    tags = [t for t in (strip_angle_brackets(t).strip() for t in shorts["tags"]) if t]
    if len(title) > TITLE_MAX:
        return None, "title is %d characters, over %d" % (len(title), TITLE_MAX)
    if len(description) > DESCRIPTION_MAX or len(description.encode("utf-8")) > DESCRIPTION_MAX:
        return None, "description is over %d characters/bytes" % DESCRIPTION_MAX
    tag_len = youtube_tags_length(tags)
    if tag_len > TAGS_MAX_TOTAL:
        return None, "tags are %d YouTube-counted characters, over %d" % (tag_len, TAGS_MAX_TOTAL)
    fields = {"title": title, "description": description, "tags": tags}
    if shorts.get("title_extra"):
        fields["title_extra"] = shorts["title_extra"]
    return fields, None


def find_vertical_mp4(folder, suffix=DEFAULT_VIDEO_SUFFIX):
    """``(path, None)`` for the folder's one mp4 ending in ``suffix``, else
    ``(None, reason)``. A horizontal mp4 is never used. ``suffix`` may be a
    list or tuple: they are tried in order and the first that finds a file
    wins. A suffix that matches several files is an error, not a fall-through."""
    if not isinstance(suffix, str):
        suffixes = tuple(suffix)
        for one in suffixes:
            path, reason = find_vertical_mp4(folder, one)
            if path or not reason.startswith("no "):
                return path, reason
        return None, "no " + " or ".join(suffixes)
    exact = os.path.join(folder, os.path.basename(folder) + suffix)
    if os.path.isfile(exact):
        return exact, None
    found = sorted(n for n in os.listdir(folder)
                   if n.lower().endswith(suffix.lower())
                   and os.path.isfile(os.path.join(folder, n)))
    if len(found) == 1:
        return os.path.join(folder, found[0]), None
    if not found:
        return None, "no %s" % suffix
    return None, "%d %s files, expected one" % (len(found), suffix)


@functools.lru_cache(maxsize=None)
def item_dir_re(prefix=DEFAULT_ITEM_PREFIX):
    """``^<prefix>-(digits)-.+$``: an item folder name in a profile's layout."""
    if prefix == DEFAULT_ITEM_PREFIX:
        return ITEM_DIR_RE
    return re.compile(r"^%s-(\d+)-.+$" % re.escape(prefix))


def c_number(name, prefix=DEFAULT_ITEM_PREFIX):
    """The number of a ``<prefix>-NNN-<slug>`` name, or None. Called the
    C-number after the topfive prefix; the record field keeps that name."""
    m = item_dir_re(prefix).match(name or "")
    return int(m.group(1)) if m else None


def _order_key(item_id, rec=None, prefix=DEFAULT_ITEM_PREFIX):
    n = c_number(item_id, prefix)
    return (n if n is not None else float("inf"), item_id)


def _prefix_key(prefix):
    return lambda item_id: _order_key(item_id, prefix=prefix)


def find_item_folders(root, prefix=DEFAULT_ITEM_PREFIX, siblings=()):
    """``(<prefix>-NNN folder names in number order, skip messages)``.
    ``ready-to-publish/`` and every folder starting with ``_`` (``_posted/``,
    ``_superseded/``) are skipped as not video folders. Any other name that is
    not ``<prefix>-NNN-<slug>`` is skipped with its own message, except an item
    folder of a profile that shares the root (``siblings``, its prefixes), which
    is ignored without one."""
    if not os.path.isdir(root):
        raise YouTubeRefused("content_root %s is not a folder" % root)
    names, messages = [], []
    for name in sorted(os.listdir(root)):
        if not os.path.isdir(os.path.join(root, name)):
            continue
        if name in SKIP_DIRS or name.startswith("_"):
            messages.append("SKIP (not a video folder): %s/" % name)
        elif c_number(name, prefix) is None:
            if any(c_number(name, s) is not None for s in siblings):
                continue
            messages.append("SKIP (not a %s-NNN-<slug> folder): %s/" % (prefix, name))
        else:
            names.append(name)
    return sorted(names, key=_prefix_key(prefix)), messages


def read_item_folder(folder, video_suffix=DEFAULT_VIDEO_SUFFIX,
                     metadata_format=METADATA_SHORTS_SECTION,
                     prefix=DEFAULT_ITEM_PREFIX, series_groups=()):
    """``(fields with media_path, None)`` or ``(None, reason)`` for one folder.
    The series fields (R11) are included only where they apply."""
    md = os.path.join(folder, "youtube.md")
    if not os.path.isfile(md):
        return None, "no youtube.md"
    with open(md, encoding="utf-8-sig", errors="replace") as f:
        text = f.read()
    fields, reason = metadata_fields(text, metadata_format)
    if reason:
        return None, reason
    mp4, reason = find_vertical_mp4(folder, video_suffix)
    if reason:
        return None, reason
    fields["media_path"] = mp4
    requests, note, reason = item_text_fields(text)
    if reason:
        return None, reason
    fields.update(requests)
    if note:
        fields["date_note"] = note
    # Only the series fields that apply: a plain item's record is unchanged.
    fields.update({k: v for k, v in series_fields(
        os.path.basename(os.path.normpath(folder)), text, prefix, series_groups).items()
        if v is not None})
    return fields, None


def new_record(item_id, now, prefix=DEFAULT_ITEM_PREFIX, **fields):
    rec = {"id": item_id, "c_number": c_number(item_id, prefix), "status": QUEUED,
           "publish_at": None, "video_id": None, "title": None,
           "description": None, "tags": [], "media_path": None,
           "source_folder": None, "origin": "intake", "vp_folder": None,
           "uploaded_at": None, "attempt_started_at": None, "error": None,
           "created_at": utc_z(now), "updated_at": utc_z(now)}
    rec.update(fields)
    return rec


# ── series (R11, D-044, DEC-091) ────────────────────────────────────────────
#
# A series part has a ``Series: <Name>, part N of M.`` line above the first
# ``##`` of its youtube.md; its key is the folder slug's words before ``-N-``
# (``TH-030-tos-1-...`` is ``tos``). A full story's slug is ``<key>-full-story``.
# A config group (``series_groups``) collects folders whose slug starts with
# ``<key>-NN``. These fields live on the state record; intake and
# :func:`backfill_series` set them from the item's current folder.

SERIES_FIELDS = ("series_key", "series_name", "part", "part_total")
PART_FULL = "full"
SERIES_LINE_RE = re.compile(r"Series:\s*([^,\n]+?)\s*,\s*part\s+(\d+)\s+of\s+(\d+)",
                            re.IGNORECASE)
FIRST_H2_RE = re.compile(r"^##(?!#)", re.MULTILINE)
PINNED_HEADING_RE = re.compile(r"^##\s+Pinned comment\b.*$", re.IGNORECASE)
FULL_STORY_SUFFIX = "-full-story"
#: The placeholders a description or pinned comment may carry (DEC-091(3)).
LINK_RE = re.compile(r"\[LINK (FULL VIDEO|PART (\d+)|NEXT PART)\]")
#: Any placeholder at all, known or not: the guard's test.
LINK_MARK = "[LINK"


def item_slug(item_id, prefix=DEFAULT_ITEM_PREFIX):
    """``tos-1-the-driver-doesnt-leave`` for ``TH-030-tos-1-the-driver-doesnt-leave``,
    or None when the name is not ``<prefix>-NNN-<slug>``."""
    m = re.match(r"^%s-\d+-(.+)$" % re.escape(prefix), item_id or "")
    return m.group(1) if m else None


def parse_series_line(text):
    """``(name, part, total)`` from the first ``Series: <Name>, part N of M``
    above the first ``##`` heading, or None."""
    text = (text or "").replace("\r\n", "\n")
    m = FIRST_H2_RE.search(text)
    head = text[:m.start()] if m else text
    s = SERIES_LINE_RE.search(head)
    if not s:
        return None
    return s.group(1).strip(), int(s.group(2)), int(s.group(3))


def parse_pinned_comment(text):
    """The body of ``## Pinned comment`` (or ``## Pinned comment (Jeff posts
    it)``) up to the next heading, verbatim apart from the blank lines around
    it; None when there is no such section or it is empty."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    body, inside = [], False
    for line in lines:
        if PINNED_HEADING_RE.match(line):
            if inside:
                break
            inside = True
            continue
        if inside and HEADING_RE.match(line):
            break
        if inside:
            body.append(line.rstrip())
    out = "\n".join(body).strip("\n")
    return out or None


#: ``Priority: next`` / ``Priority: extra`` above the first ``##`` (R12, DEC-092(4)).
PRIORITIES = ("next", "extra")
PRIORITY_LINE_RE = re.compile(r"^[ \t]*Priority:[ \t]*(.*?)[ \t]*$",
                              re.IGNORECASE | re.MULTILINE)


def parse_priority(text):
    """``(value, None)``, ``(None, None)`` when there is no Priority line, or
    ``(None, reason)`` for any other value. The first Priority line above the
    first ``##`` heading counts; the value is case-insensitive."""
    text = (text or "").replace("\r\n", "\n")
    m = FIRST_H2_RE.search(text)
    head = text[:m.start()] if m else text
    line = PRIORITY_LINE_RE.search(head)
    if not line:
        return None, None
    value = line.group(1).strip().lower()
    if value in PRIORITIES:
        return value, None
    return None, ("bad Priority line %r: it must be 'Priority: next' or "
                  "'Priority: extra'" % line.group(1).strip())


#: ``Date: YYYY-MM-DD`` above the first ``##`` (R14, DEC-097(3)).
DATE_LINE_RE = re.compile(r"^[ \t]*Date:[ \t]*(.*?)[ \t]*$", re.IGNORECASE | re.MULTILINE)


def parse_date_line(text):
    """``(YYYY-MM-DD, None)``, ``(None, None)`` when there is no Date line, or
    ``(None, reason)`` for a value that is not a real ``YYYY-MM-DD`` date. The
    first Date line above the first ``##`` heading counts, as for Priority."""
    text = (text or "").replace("\r\n", "\n")
    m = FIRST_H2_RE.search(text)
    head = text[:m.start()] if m else text
    line = DATE_LINE_RE.search(head)
    if not line:
        return None, None
    value = line.group(1).strip()
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(value)
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None, "bad Date line %r: it must be 'Date: YYYY-MM-DD'" % value
    return value, None


def item_text_fields(text):
    """The Priority and Date requests in one youtube.md: ``({"priority"?,
    "date"?}, note, reason)``. When both appear, Date wins and ``note`` says so
    (R14). ``reason`` is set for a malformed line."""
    priority, reason = parse_priority(text)
    if reason:
        return {}, None, reason
    day, reason = parse_date_line(text)
    if reason:
        return {}, None, reason
    if day:
        note = ("Date: %s wins over Priority: %s" % (day, priority)) if priority else None
        return {"date": day}, note, None
    return ({"priority": priority} if priority else {}), None, None


def series_fields(item_id, text, prefix=DEFAULT_ITEM_PREFIX, series_groups=()):
    """The series fields for one item from its folder name and youtube.md:
    ``{series_key, series_name, part, part_total, pinned_comment}``, each None
    when it does not apply. A full story's name is filled later from its parts
    (:func:`resolve_series_names`)."""
    out = dict.fromkeys(SERIES_FIELDS)
    out["pinned_comment"] = parse_pinned_comment(text)
    slug = item_slug(item_id, prefix)
    if not slug:
        return out
    line = parse_series_line(text)
    if line:
        name, part, total = line
        m = re.match(r"^(.+?)-%d-" % part, slug)
        if m:
            out.update(series_key=m.group(1), series_name=name, part=part,
                       part_total=total)
            return out
    if slug.endswith(FULL_STORY_SUFFIX) and len(slug) > len(FULL_STORY_SUFFIX):
        out.update(series_key=slug[:-len(FULL_STORY_SUFFIX)], part=PART_FULL)
        return out
    for key, name in series_groups:
        m = re.match(r"^%s-(\d+)(?:-|$)" % re.escape(key), slug)
        if m:
            out.update(series_key=key, series_name=name, part=int(m.group(1)))
            return out
    return out


def resolve_series_names(state):
    """A full story takes its series name from its parts. A full story whose
    key no part carries is not a series (its key is cleared). Changes records
    in place; returns the ids changed."""
    names = {}
    for rec in state["items"].values():
        if rec.get("series_key") and rec.get("part") not in (None, PART_FULL) \
                and rec.get("series_name"):
            names.setdefault(rec["series_key"], rec["series_name"])
    changed = []
    for item_id, rec in state["items"].items():
        if rec.get("part") != PART_FULL:
            continue
        name = names.get(rec.get("series_key"))
        if name is None:
            if rec.get("series_key") is not None:
                rec.update(dict.fromkeys(SERIES_FIELDS))
                changed.append(item_id)
        elif rec.get("series_name") != name:
            rec["series_name"] = name
            changed.append(item_id)
    return changed


def read_item_text(folder):
    """The folder's youtube.md text, or None when it has none."""
    md = os.path.join(folder, "youtube.md")
    if not os.path.isfile(md):
        return None
    with open(md, encoding="utf-8-sig", errors="replace") as f:
        return f.read()


def backfill_series(state, cfg, now):
    """Set the series fields on every record from its current folder (DEC-085's
    lookup). Local only. ``pinned_comment`` is set only on a record that has
    never had one, so text links already filled are not put back to
    placeholders. Returns ``[(item_id, {field: value})]`` of what changed."""
    changes = []
    for item_id in sorted(state["items"], key=_prefix_key(cfg.item_prefix)):
        rec = state["items"][item_id]
        folder = current_item_folder(rec, cfg)
        text = read_item_text(folder) if folder and os.path.isdir(folder) else None
        if text is None:
            continue
        found = series_fields(item_id, text, cfg.item_prefix, cfg.series_groups)
        diff = {k: found[k] for k in SERIES_FIELDS if rec.get(k) != found[k]
                and not (k == "series_name" and found["part"] == PART_FULL)}
        if "pinned_comment" not in rec and found["pinned_comment"] is not None:
            diff["pinned_comment"] = found["pinned_comment"]
        if diff:
            rec.update(diff)
            rec["updated_at"] = utc_z(now)
            changes.append((item_id, diff))
    for item_id in resolve_series_names(state):
        changes.append((item_id, {"series_name": state["items"][item_id].get("series_name")}))
    return changes


def series_members(state):
    """``{series_key: [record, ...]}`` for every record with a series key. A
    retired item (R14) has left its series."""
    out = {}
    for rec in state["items"].values():
        if rec.get("series_key") and rec.get("status") != RETIRED:
            out.setdefault(rec["series_key"], []).append(rec)
    return out


def plan_sort_key(rec, state, prefix=DEFAULT_ITEM_PREFIX, _cache=None):
    """DEC-091(2): series blocks sort by their first part's number, parts
    ascending with the full story last; everything else by number."""
    n = c_number(rec["id"], prefix)
    n = n if n is not None else float("inf")
    key = rec.get("series_key")
    if not key:
        return (n, "", 0, 0, n, rec["id"])
    if _cache is not None and key in _cache:
        block = _cache[key]
    else:
        nums = [c_number(r["id"], prefix) for r in state["items"].values()
                if r.get("series_key") == key and r.get("part") != PART_FULL]
        nums = [x for x in nums if x is not None]
        block = min(nums) if nums else n
        if _cache is not None:
            _cache[key] = block
    part = rec.get("part")
    within = (1, 0) if part == PART_FULL else (0, part if isinstance(part, int) else 0)
    return (block, key) + within + (n, rec["id"])


def link_targets(state):
    """``{series_key: {part or "full": record}}`` for every series member
    YouTube has (a video id). A retired video is never a link target."""
    out = {}
    for rec in state["items"].values():
        if rec.get("status") == RETIRED:
            continue
        if rec.get("series_key") and rec.get("video_id") and rec.get("part") is not None:
            out.setdefault(rec["series_key"], {})[rec["part"]] = rec
    return out


def linkable_id(target, rec, now):
    """The target's video id when a link to it may go into ``rec``'s text,
    else None (D-064 L2). A link may go in once the target is public, or when
    it goes public at or before ``rec`` does, so the link works from the
    moment ``rec`` is seen. An undated ``rec`` links only to public videos."""
    if not target or not target.get("video_id"):
        return None
    if display_state(target, now) == "live":
        return target["video_id"]
    theirs = parse_instant(target.get("publish_at"))
    mine = parse_instant(rec.get("publish_at"))
    if theirs is not None and mine is not None and theirs <= mine:
        return target["video_id"]
    return None


def fill_placeholders(text, rec, targets, now):
    """``(text, unresolved)``: each known placeholder whose target may be
    linked (:func:`linkable_id`) replaced by ``https://youtu.be/<id>``.
    ``unresolved`` lists the placeholders left, known or not, in order."""
    if not text or LINK_MARK not in text:
        return text, []
    mine = targets.get(rec.get("series_key")) or {}

    def one(m):
        if m.group(1) == "FULL VIDEO":
            target = mine.get(PART_FULL)
        elif m.group(1) == "NEXT PART":
            part = rec.get("part")
            target = mine.get(part + 1) if isinstance(part, int) else None
        else:
            target = mine.get(int(m.group(2)))
        vid = linkable_id(target, rec, now)
        return "https://youtu.be/%s" % vid if vid else m.group(0)
    filled = LINK_RE.sub(one, text)
    left = re.findall(r"\[LINK[^\]\n]*\]?", filled)
    return filled, left


def drop_link_lines(text):
    """``(text, dropped lines)``: every line holding a placeholder removed."""
    keep, dropped = [], []
    for line in (text or "").split("\n"):
        (dropped if LINK_MARK in line else keep).append(line)
    out = "\n".join(keep)
    while "\n\n\n" in out:
        out = out.replace("\n\n\n", "\n\n")
    return out.strip(), dropped


# ── dates ───────────────────────────────────────────────────────────────────

def slot_time(day, cfg, index):
    """The ``index``-th slot of a day: publish_time, then an hour later each."""
    return (datetime(day.year, day.month, day.day, cfg.hour, cfg.minute, tzinfo=cfg.tz)
            + timedelta(hours=index))


#: Playbook v3.3 s3 (D-064, DEC-128): one video a day *per format*. A long
#: video (a series' full story) posts on top of the day's Short, in its own
#: one-a-day lane, at the same ``publish_time``; it never blocks, fills or
#: bumps a Short's day.
FORMAT_SHORT = "short"
FORMAT_LONG = "long"


def item_format(rec):
    """``"long"`` for a series' full story (``part == "full"``, the item the
    parts' related video and ``[LINK FULL VIDEO]`` point at), else ``"short"``."""
    return FORMAT_LONG if rec.get("part") == PART_FULL else FORMAT_SHORT


def is_long(rec):
    return item_format(rec) == FORMAT_LONG


def held_days(state, tz, lane=FORMAT_SHORT):
    """How many slots each local day already holds in ``lane``: every dated
    item of that format in any state, plus a video that went live with no
    date on its upload day."""
    held = Counter()
    for rec in state["items"].values():
        if item_format(rec) != lane:
            continue
        when = parse_instant(rec.get("publish_at"))
        if when is None and rec.get("status") == UPLOADED:
            when = parse_instant(rec.get("uploaded_at"))
        if when is not None:
            held[when.astimezone(tz).date()] += 1
    return held


#: R14 (DEC-097(3)): ``{YYYY-MM-DD: label}`` in the state, days kept free for
#: a video that is not here yet. Nothing places a video on one by itself; an
#: explicit date (Move…, ``youtube-move --date``, a ``Date:`` line) may, and
#: that clears the hold.
HELD_FIELD = "held_dates"


def held_dates(state):
    """The state's held days, ``{YYYY-MM-DD: label}`` (empty when none)."""
    raw = state.get(HELD_FIELD) or {}
    if not isinstance(raw, dict):
        raise YouTubeRefused("%s is not an object in the YouTube state" % HELD_FIELD)
    return raw


def is_held(state, day):
    """True when local date ``day`` is held."""
    return day.isoformat() in held_dates(state)


def clear_hold(state, day):
    """Remove the hold on local date ``day``; returns its label, or None."""
    holds = held_dates(state)
    label = holds.pop(day.isoformat(), None)
    if label is not None:
        state[HELD_FIELD] = holds
    return label


def date_pending(rec):
    """A queued item with a ``Date:`` line the daily run has not yet applied
    (R14). Like a Priority, the normal schedule leaves it alone until then."""
    return (rec.get("status") == QUEUED and bool(rec.get("date"))
            and not rec.get("date_applied_at"))


def posting_pending(rec):
    """A queued item with a posting line (R15) not yet applied. The normal
    schedule leaves it alone, also when it cannot be placed."""
    return (rec.get("status") == QUEUED and bool(rec.get("posting_line"))
            and not rec.get("posting_applied_at"))


def lead_fragment(item_id, cfg):
    """The ``lead_series`` fragment (R20) that ``item_id`` contains, case
    ignored, or None. The first fragment in the profile's order wins."""
    low = item_id.lower()
    return next((f for f in cfg.lead_series if f.lower() in low), None)


def lead_pending(rec, cfg):
    """A queued item of a lead series (R20) the daily run has not yet placed.
    The normal schedule leaves it alone until then."""
    return (rec.get("status") == QUEUED and not rec.get("lead_applied_at")
            and lead_fragment(rec["id"], cfg) is not None)


def assign_dates(state, cfg, now):
    """Date every queued item that has no ``publish_at``, in C-number order:
    each gets the next day with a free slot whose time is at least 15 minutes
    ahead. Days already held, by a video or by a hold (R14), are not used;
    existing dates never change.
    Returns ``[(item_id, publish_at)]`` and updates ``state`` in place.

    Shorts and long videos are dated in separate lanes (D-064): a Short only
    counts Shorts, and a long video takes the first day, on or after its
    series' Part 1 day, with no long video, at ``publish_time``. Holds are
    for Shorts; a long video ignores them."""
    todo = sorted((i for i, r in state["items"].items()
                   if r.get("status") == QUEUED and not r.get("publish_at")
                   and not priority_pending(r) and not date_pending(r)
                   and not posting_pending(r) and not lead_pending(r, cfg)),
                  key=_prefix_key(cfg.item_prefix))
    shorts = [i for i in todo if not is_long(state["items"][i])]
    assigned = _assign_shorts(state, cfg, now, shorts)
    assigned += _assign_long(state, cfg, now, [i for i in todo if i not in shorts])
    return assigned


def _assign_long(state, cfg, now, todo):
    """:func:`assign_dates` for long videos: one a day, first slot time."""
    assigned = []
    taken = held_days(state, cfg.tz, FORMAT_LONG)
    today = now.astimezone(cfg.tz).date()
    for item_id in todo:
        rec = state["items"][item_id]
        day = max([today] + [parse_instant(r["publish_at"]).astimezone(cfg.tz).date()
                             for r in state["items"].values()
                             if r.get("series_key") == rec.get("series_key")
                             and r.get("part") == 1 and r.get("status") != RETIRED
                             and r.get("publish_at")])
        while taken[day] or slot_time(day, cfg, 0) - now < PUBLISH_AT_MIN_LEAD:
            day += timedelta(days=1)
        taken[day] += 1
        rec["publish_at"] = utc_z(slot_time(day, cfg, 0))
        rec["updated_at"] = utc_z(now)
        assigned.append((item_id, rec["publish_at"]))
    return assigned


def _assign_shorts(state, cfg, now, todo):
    """:func:`assign_dates` for Shorts."""
    held = held_days(state, cfg.tz)
    holds = held_dates(state)
    taken = {parse_instant(r.get("publish_at")) for r in state["items"].values()
             if r.get("publish_at") and not is_long(r)}
    assigned = []
    day = now.astimezone(cfg.tz).date()

    def free_slot(d):
        """The first slot of day ``d`` that no item holds and is far enough
        ahead, or None when the day is full (``per_day`` held), held for a
        coming video, or past."""
        if held[d] >= cfg.per_day or d.isoformat() in holds:
            return None
        for index in range(cfg.per_day):
            when = slot_time(d, cfg, index)
            if when not in taken and when - now >= PUBLISH_AT_MIN_LEAD:
                return when
        return None

    for item_id in todo:
        when = free_slot(day)
        while when is None:
            day += timedelta(days=1)
            when = free_slot(day)
        held[day] += 1
        taken.add(when.astimezone(timezone.utc))
        rec = state["items"][item_id]
        rec["publish_at"] = utc_z(when)
        rec["updated_at"] = utc_z(now)
        assigned.append((item_id, rec["publish_at"]))
    return assigned


# ── quota ledger ────────────────────────────────────────────────────────────

def quota_day(now):
    return now.astimezone(PACIFIC).date().isoformat()


def _read_ledger(path):
    ledger = read_json(path, {"version": 1, "days": {}})
    if not isinstance(ledger.get("days"), dict):
        raise YouTubeRefused("%s has no days object" % path)
    return ledger


class GroupLedger(dict):
    """A quota group's ledger, as last read. Another process can spend from it
    at any moment, so :func:`quota_used` re-reads the file on every check and
    :func:`charge` re-reads it under the lock before adding."""

    def __init__(self, group, members):
        super().__init__()
        self.group = group
        self.members = list(members)
        self.refresh()

    @property
    def path(self):
        return group_quota_path(self.group)

    def refresh(self):
        with _group_lock(self.group):
            self._read()

    def _read(self):
        """Read the file, folding in each member not folded in before. Only
        :func:`charge` writes the result, so a dry run or a status never does."""
        data = _read_ledger(self.path)
        done = data.setdefault("migrated", [])
        for member in self.members:
            if member not in done:
                _fold_in(data, member)
                done.append(member)
        self.clear()
        self.update(data)


def _fold_in(group_ledger, member):
    """Add ``member``'s own ledger to the group's, date by date. The member's
    file is only read, and is unused from then on."""
    for day, own in _read_ledger(quota_path(member))["days"].items():
        entry = group_ledger["days"].setdefault(day, {"units": 0, "entries": []})
        entry["units"] = int(entry.get("units", 0)) + int(own.get("units", 0))
        entry["entries"] = sorted(
            entry.get("entries", []) + [dict(e, profile=member)
                                        for e in own.get("entries", [])],
            key=lambda e: e.get("at") or "")


@contextmanager
def _group_lock(group):
    """The group ledger's OS lock, across processes. Waits up to
    ``GROUP_LOCK_SECONDS`` in total, then refuses. Readers take it too: Windows
    will not replace a file another process has open."""
    path = group_quota_path(group)
    deadline = time.monotonic() + GROUP_LOCK_SECONDS
    while True:
        lock = publisher_lock.channel_lock(path, "quota group %s" % group)
        try:
            lock.__enter__()
            break
        except publisher_lock.PublisherBusy:
            if time.monotonic() >= deadline:
                raise YouTubeRefused("the quota ledger of group %s stayed locked for "
                                     "%d seconds (%s)" % (group, GROUP_LOCK_SECONDS, path))
            time.sleep(0.02)
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def load_quota(profile):
    """The ledger ``profile`` spends from: its own, or its group's."""
    group, members = quota_group_of(profile)
    if group is not None:
        return GroupLedger(group, members)
    return _read_ledger(quota_path(profile))


def group_note(ledger):
    """`` (group project-a: topfive, blockchainotter)``, or nothing."""
    if not isinstance(ledger, GroupLedger):
        return ""
    return " (group %s: %s)" % (ledger.group, ", ".join(ledger.members))


def quota_used(ledger, day):
    if isinstance(ledger, GroupLedger):
        ledger.refresh()
    return _units_on(ledger, day)


def _units_on(ledger, day):
    return int((ledger["days"].get(day) or {}).get("units", 0))


def quota_refusal(ledger, day, units, limit):
    used = quota_used(ledger, day)
    if used + units > limit:
        return _over_limit(ledger, used, day, units, limit)
    return None


def _over_limit(ledger, used, day, units, limit):
    return ("quota: %d of %d units used on %s (Pacific)%s; %d more would "
            "exceed it" % (used, limit, day, group_note(ledger), units))


def reserve_refusal(ledger, day, cfg, extra=0):
    """Why the next upload must not run, or None. Only ``schedule`` asks: an
    upload plus its thumbnail may not eat into the units kept for comments
    (DEC-088). ``extra`` is units already spoken for (e.g. the channel check)."""
    if cfg.engage_reserve <= 0:
        return None
    used = quota_used(ledger, day)
    if used + extra + cfg.upload_units + cfg.thumbnail_units > cfg.daily_limit - cfg.engage_reserve:
        return ("quota: %d of %d used%s; next upload would leave under the %d kept "
                "for comments; stopping" % (used, cfg.daily_limit, group_note(ledger),
                                            cfg.engage_reserve))
    return None


def charge(profile, ledger, now, units, op, item=None, limit=None):
    """Record ``units`` against today's Pacific quota day, before the call.

    A group ledger is re-read, checked against ``limit`` and written in one
    hold of its lock. Raises :class:`YouTubeRefused`, with nothing recorded,
    when another profile's spend since the caller's own check leaves no room."""
    day = quota_day(now)
    if isinstance(ledger, GroupLedger):
        with _group_lock(ledger.group):
            ledger._read()
            used = _units_on(ledger, day)
            if limit is not None and used + units > limit:
                raise YouTubeRefused(_over_limit(ledger, used, day, units, limit))
            _add_charge(ledger, day, now, units, op, item)
            ledger["days"][day]["entries"][-1]["profile"] = profile
            write_json_atomic(ledger.path, ledger)
        return
    _add_charge(ledger, day, now, units, op, item)
    write_json_atomic(quota_path(profile), ledger)


def _add_charge(ledger, day, now, units, op, item):
    entry = ledger["days"].setdefault(day, {"units": 0, "entries": []})
    entry["units"] = int(entry.get("units", 0)) + units
    entry.setdefault("entries", []).append(
        {"at": utc_z(now), "op": op, "units": units, "item": item})


def log_paid_call(endpoint, estimated_cost=0.0, now=None):
    """Append ``{timestamp, api, endpoint, estimated_cost}`` to the paid-call
    ledger. Called before the call; if it cannot be written the call is not made."""
    now = now or datetime.now(timezone.utc)
    with open(USAGE_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"timestamp": now.isoformat(), "api": "youtube",
                            "endpoint": endpoint,
                            "estimated_cost": estimated_cost}) + "\n")


# ── the one-publisher marker ────────────────────────────────────────────────

def marker_path(cfg):
    return os.path.join(cfg.vp_root, MARKER_RELPATH)


def read_marker(path):
    """The brands listed as moved. No file is no brands. A file that is not
    ``{brands: [names]}`` refuses: an unreadable marker cannot say who publishes."""
    import yaml
    if not os.path.exists(path):
        return set()
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as exc:
        raise YouTubeRefused("%s is unreadable (%s)" % (path, type(exc).__name__))
    brands = data.get("brands") if isinstance(data, dict) else None
    if not isinstance(brands, list) or not all(isinstance(b, str) and b.strip()
                                               for b in brands):
        raise YouTubeRefused("%s is not {brands: [names]}" % path)
    return {b.strip() for b in brands}


def write_marker(path, brands):
    import yaml
    parent = os.path.dirname(path)
    tmp = path + ".tmp"
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# Brands whose YouTube channel the linkedin.commentor platform "
                "publishes (DEC-058).\n# video-publisher refuses to upload for "
                "these. Written by youtube-cutover.\n")
        yaml.safe_dump({"brands": sorted(brands)}, f, default_flow_style=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ── token ───────────────────────────────────────────────────────────────────

def _auth_source_args(profile):
    """The ``youtube_auth.py`` source to name in a re-run message. A profile
    whose YouTube overlay loads names a ``vp_brand`` (it is required), so its
    client can come from video-publisher; the client secrets file stays the
    alternative. A profile whose overlay does not load names the file only."""
    try:
        youtube_config(profile)
    except (YouTubeRefused, OSError, ValueError):
        return None
    return "--from-video-publisher"


def token_problem(profile):
    """Why the stored token cannot be used, or None. Reads the file only."""
    path = token_path(profile)
    if not os.path.exists(path):
        source = _auth_source_args(profile)
        if source:
            return ("no OAuth token at %s. Run tools/youtube_auth.py --profile %s "
                    "%s (or --client-secrets <path>)" % (path, profile, source))
        return ("no OAuth token at %s. Run tools/youtube_auth.py --profile %s "
                "--client-secrets <path>" % (path, profile))
    try:
        token = read_json(path, {})
    except YouTubeRefused as exc:
        return str(exc)
    missing = [f for f in youtube_api.TOKEN_FIELDS + ("channel_id",) if not token.get(f)]
    if missing:
        return "the token at %s has no %s" % (path, ", ".join(missing))
    return None


def comment_scope_problem(profile):
    """The refusal for a comment call, or None. Reads the token file only.

    None also when the token is missing or unreadable: :func:`token_problem`
    names that, and every Google call already refuses on it. A token that
    records no scopes is refused here, since nothing shows it can comment."""
    if token_problem(profile):
        return None
    if youtube_api.has_comment_scope(read_json(token_path(profile), {})):
        return None
    source = _auth_source_args(profile)
    if source:
        return ("the %s YouTube token cannot use comments (missing youtube.force-ssl). "
                "Re-run: .venv\\Scripts\\python.exe tools\\youtube_auth.py --profile %s "
                "%s --consent (or --client-secrets <path>)" % (profile, profile, source))
    return ("the %s YouTube token cannot use comments (missing youtube.force-ssl). "
            "Re-run: .venv\\Scripts\\python.exe tools\\youtube_auth.py --profile %s "
            "--client-secrets <path>" % (profile, profile))


def save_token(profile, token):
    write_json_atomic(token_path(profile), token)


# ── video-publisher's stored YouTube credentials (read-only, R17) ──────────

VP_ACCOUNTS_RELPATH = os.path.join("config", "accounts.yaml")
#: The key names video-publisher's own code reads (``src/config.py``
#: ``REQUIRED_YOUTUBE_FIELDS``, ``src/platforms/youtube.py``
#: ``get_authenticated_service``). Their values are never printed.
VP_CREDENTIAL_FIELDS = ("client_id", "client_secret", "refresh_token")


def vp_youtube_account(cfg):
    """``(account id, {client_id, client_secret, refresh_token})`` for the one
    YouTube account in video-publisher's ``config/accounts.yaml`` whose
    ``brand`` is ``cfg.vp_brand`` (DEC-103(2)).

    Refuses when the file is missing or not ``{accounts: {id: {...}}}``, when
    no account or more than one matches, when its ``channel_id`` is not
    ``cfg.channel_id``, or when a credential field is empty. Messages name
    account ids, brands, channel ids and key names only, never a value of a
    credential field. The file is only read."""
    import yaml
    path = os.path.join(cfg.vp_root, VP_ACCOUNTS_RELPATH)
    if not os.path.isfile(path):
        raise YouTubeRefused("video-publisher has no %s" % path)
    try:
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as exc:
        # The parser's message can quote a line of the file, so only its type.
        raise YouTubeRefused("cannot read %s (%s)" % (path, type(exc).__name__))
    accounts = raw.get("accounts") if isinstance(raw, dict) else None
    if not isinstance(accounts, dict):
        raise YouTubeRefused("%s has no accounts mapping" % path)
    matches = sorted(str(aid) for aid, acct in accounts.items()
                     if isinstance(acct, dict) and acct.get("platform") == "youtube"
                     and acct.get("brand") == cfg.vp_brand)
    if not matches:
        raise YouTubeRefused("%s has no youtube account with brand %r"
                             % (path, cfg.vp_brand))
    if len(matches) > 1:
        raise YouTubeRefused("%s has %d youtube accounts with brand %r (%s); "
                             "expected one" % (path, len(matches), cfg.vp_brand,
                                               ", ".join(matches)))
    aid = matches[0]
    acct = next(a for k, a in accounts.items() if str(k) == aid)
    if str(acct.get("channel_id") or "").strip() != cfg.channel_id:
        raise YouTubeRefused("video-publisher account %s is channel %r, not this "
                             "profile's %s" % (aid, acct.get("channel_id"),
                                               cfg.channel_id))
    missing = [k for k in VP_CREDENTIAL_FIELDS
               if not isinstance(acct.get(k), str) or not acct[k].strip()]
    if missing:
        raise YouTubeRefused("video-publisher account %s has no %s"
                             % (aid, ", ".join(missing)))
    return aid, {k: acct[k].strip() for k in VP_CREDENTIAL_FIELDS}


# ── video-publisher's records (read-only) ───────────────────────────────────

def read_vp(cfg):
    """video-publisher's view of this brand's YouTube items, read-only.

    Returns ``{vp item name: {"sub", "manifest", "row"}}``: the manifest from
    ``content/<brand>/{queue,published}/`` and the latest ``publish_log`` row
    (by id) for that item. Instagram (``platform`` other than youtube) is
    excluded. The DB is opened ``mode=ro`` and closed before returning;
    video-publisher's own ``get_connection`` writes, so it is never used.
    """
    import yaml
    found = {}
    for sub in ("queue", "published"):
        root = os.path.join(cfg.vp_root, "content", cfg.vp_brand, sub)
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            mpath = os.path.join(root, name, "manifest.yaml")
            if not os.path.isfile(mpath):
                continue
            try:
                with open(mpath, encoding="utf-8") as f:
                    manifest = yaml.safe_load(f)
            except (OSError, yaml.YAMLError) as exc:
                raise YouTubeRefused("%s is unreadable (%s); try again later"
                                     % (mpath, type(exc).__name__))
            if not isinstance(manifest, dict) or manifest.get("platform") != CHANNEL.id:
                continue
            entry = found.setdefault(name, {"subs": [], "manifest": None, "row": None})
            entry["subs"].append(sub)
            # published/ wins: it is the copy the upload moved.
            if entry["manifest"] is None or sub == "published":
                entry["manifest"] = manifest
    db = os.path.join(cfg.vp_root, VP_DB_RELPATH)
    if os.path.isfile(db):
        uri = "file:%s?mode=ro" % db.replace("\\", "/")
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, content_folder, status, publish_at, updated_at, "
                "platform_response FROM publish_log WHERE brand = ? AND "
                "platform = ? ORDER BY id", (cfg.vp_brand, CHANNEL.id)).fetchall()
        finally:
            conn.close()
        for r in rows:
            name = r["content_folder"].rsplit("/", 1)[-1]
            entry = found.setdefault(name, {"subs": [], "manifest": None, "row": None})
            entry["row"] = dict(r)  # ORDER BY id: the last one wins
    return found


def _vp_video_id(row):
    try:
        return (json.loads(row.get("platform_response") or "null") or {}).get("video_id")
    except (ValueError, AttributeError):
        return None


def _utc_naive(value):
    """video-publisher's ``updated_at`` is UTC with no zone marker (V1-A 3.6)."""
    if not value:
        return None
    return utc_z(datetime.fromisoformat(str(value).strip()).replace(tzinfo=timezone.utc))


def imported_record(cfg, name, entry, now):
    """``(record, None)`` for one video-publisher item, or ``(None, reason)``."""
    item_id = name[:-len(VP_SUFFIX)] if name.endswith(VP_SUFFIX) else name
    manifest = entry.get("manifest") or {}
    row = entry.get("row")
    try:
        manifest_at = parse_instant(manifest.get("publish_at"))
        row_at = parse_instant(row.get("publish_at")) if row else None
    except ValueError as exc:
        return None, "bad publish_at: %s" % exc
    publish_at = row_at or manifest_at
    fields = {"title": manifest.get("title"), "description": manifest.get("description"),
              "tags": manifest.get("tags") or [], "origin": "video-publisher",
              "vp_folder": "%s/%s/%s" % (cfg.vp_brand, (entry.get("subs") or ["?"])[-1], name),
              "publish_at": utc_z(publish_at) if publish_at else None}
    source = None
    numbered = c_number(item_id, cfg.item_prefix) is not None
    if numbered:
        for cand in (os.path.join(cfg.content_root, item_id),
                     os.path.join(cfg.content_root, "_posted", item_id)):
            if os.path.isdir(cand):
                source = cand
                break
    else:
        source = os.path.join(cfg.vp_root, "content", cfg.vp_brand,
                              (entry.get("subs") or ["queue"])[-1], name)
    fields["source_folder"] = source
    if source and os.path.isdir(source) and numbered:
        mp4, _reason = find_vertical_mp4(source, cfg.video_suffix)
        fields["media_path"] = mp4
    status = row.get("status") if row else None
    if status == "published":
        video_id = _vp_video_id(row)
        if not video_id:
            return None, "publish_log row %s says published but has no video id" % row.get("id")
        fields.update(status=UPLOADED, video_id=video_id,
                      uploaded_at=_utc_naive(row.get("updated_at")))
    elif status == "attempting":
        fields.update(status=ATTEMPTING, attempt_started_at=_utc_naive(row.get("updated_at")),
                      error="video-publisher has this item attempting (publish_log row %s)"
                            % row.get("id"))
    elif "queue" in (entry.get("subs") or []):
        fields.update(status=QUEUED)
    elif status == "failed":
        fields.update(status=FAILED, error="video-publisher recorded it failed")
    else:
        return None, "no publish_log row and not in queue/"
    return new_record(item_id, now, prefix=cfg.item_prefix, **fields), None


_COMPARED = ("status", "publish_at", "video_id", "uploaded_at", "vp_folder",
             "source_folder", "media_path", "title", "description", "tags")


def merge_item(existing, new, now):
    """``(action, record, note)`` for importing ``new`` over ``existing``.

    Never duplicates (one key per item), never moves an existing date, never
    lets video-publisher's record overwrite an upload this app made, and never
    picks between two video ids for one item: that is a conflict, reported.
    """
    if existing is None:
        return "created", new, None
    if existing.get("status") == RETIRED:
        # R14: a retired video never comes back through an import.
        return "unchanged", existing, None
    rec = dict(existing)
    note = None
    if existing.get("status") == UPLOADED:
        if new["status"] == UPLOADED and new["video_id"] != existing.get("video_id"):
            return "conflict", existing, ("two video ids: here %s, video-publisher %s"
                                          % (existing.get("video_id"), new["video_id"]))
        if new["status"] != UPLOADED:
            return "unchanged", existing, None
        keep = ("uploaded_at",) if existing.get("origin") != "video-publisher" else ()
        for k in _COMPARED:
            if k not in keep and new.get(k) is not None:
                rec[k] = new[k]
    elif new["status"] == UPLOADED:
        if existing.get("status") == ATTEMPTING and existing.get("origin") != "video-publisher":
            return "conflict", existing, ("this app is attempting it and video-publisher "
                                          "says it uploaded %s" % new["video_id"])
        for k in _COMPARED:
            if new.get(k) is not None:
                rec[k] = new[k]
        rec.update(attempt_started_at=None, error=None)
    elif new["status"] == ATTEMPTING and existing.get("status") == QUEUED:
        rec.update(status=ATTEMPTING, attempt_started_at=new["attempt_started_at"],
                   error=new["error"])
    else:
        for k in ("vp_folder", "title", "description", "tags", "source_folder", "media_path"):
            if not rec.get(k) and new.get(k):
                rec[k] = new[k]
        if not rec.get("publish_at") and new.get("publish_at"):
            rec["publish_at"] = new["publish_at"]
        elif new.get("publish_at") and rec.get("publish_at") != new["publish_at"]:
            note = ("dates differ: kept %s, video-publisher has %s"
                    % (rec["publish_at"], new["publish_at"]))
    if existing.get(TITLE_OVERRIDE):
        # R14: a title set with youtube-title wins over every other source.
        rec["title"] = existing[TITLE_OVERRIDE]
    if existing.get(DESCRIPTION_OVERRIDE):
        # D-064 L3: so does a description set with youtube-description (the
        # stored text, with any links or footer added since).
        rec["description"] = existing.get("description")
    if all(rec.get(k) == existing.get(k) for k in _COMPARED + ("attempt_started_at", "error")):
        return "unchanged", existing, note
    rec["updated_at"] = utc_z(now)
    return "updated", rec, note


def plan_import(cfg, state, now):
    """Every merge the import would make, without writing. Returns a summary
    with ``plan`` = ``[(action, item_id, record, note)]`` and ``unmatched``."""
    vp = read_vp(cfg)
    plan, unmatched = [], []
    for name in sorted(vp, key=_prefix_key(cfg.item_prefix)):
        new, reason = imported_record(cfg, name, vp[name], now)
        if new is None:
            unmatched.append((name, reason))
            continue
        action, rec, note = merge_item(state["items"].get(new["id"]), new, now)
        plan.append((action, new["id"], rec, note))
    counts = Counter(a for a, *_ in plan)
    return {"plan": plan, "unmatched": unmatched, "counts": dict(counts)}


def vp_blockers(vp, prefix=DEFAULT_ITEM_PREFIX):
    """What in video-publisher must settle before cutover: an item whose latest
    publish_log row is ``attempting``, or a queued item with no ``publish_at``
    that it has not already published (so it still means to upload it)."""
    out = []
    for name in sorted(vp, key=_prefix_key(prefix)):
        entry = vp[name]
        row = entry.get("row") or {}
        if row.get("status") == "attempting":
            out.append("%s: video-publisher has it attempting (publish_log row %s)"
                       % (name, row.get("id")))
        elif ("queue" in entry.get("subs", []) and row.get("status") != "published"
              and not (entry.get("manifest") or {}).get("publish_at")):
            out.append("%s: queued in video-publisher with no publish_at, not yet "
                       "uploaded" % name)
    return out


# ── display ─────────────────────────────────────────────────────────────────

def display_state(rec, now):
    """queued, attempting, failed, scheduled (uploaded, private until its
    publish_at) or live."""
    status = rec.get("status")
    if status != UPLOADED:
        return status
    when = parse_instant(rec.get("publish_at"))
    return "scheduled" if when is not None and when > now else "live"


def _local_label(iso, tz=PACIFIC):
    when = parse_instant(iso)
    return when.astimezone(tz).strftime("%a %Y-%m-%d %H:%M %Z") if when else "-"


def _state_lines(state, now):
    counts = Counter(display_state(r, now) for r in state["items"].values())
    return ", ".join("%s %d" % (k, counts[k]) for k in
                     ("live", "scheduled", "queued", "attempting", "failed", RETIRED)
                     if counts.get(k)) or "no items"


# ── command runner ──────────────────────────────────────────────────────────

#: Commands that read the content folders. They refuse before any Google call
#: when the root is gone (Google Drive for desktop not running).
ROOT_COMMANDS = ("intake", "schedule")


def content_root_problem(cfg):
    """The refusal line when ``content_root`` is not a folder, else None."""
    if os.path.isdir(cfg.content_root):
        return None
    return ("content_root %s is not available. Is Google Drive for desktop "
            "running and signed in?" % cfg.content_root)


def _run(profile, name, dry_run, out, body):
    """Config, the production gate, then ``body(cfg, summary)`` under the
    channel's publisher lock. Returns ``(exit_code, summary)``."""
    tag = "youtube-%s %s%s" % (name, profile, " [dry-run]" if dry_run else "")
    summary = {"profile": profile, "command": name, "dry_run": dry_run}

    def refuse(code, msg):
        line = "%s: REFUSED: %s" % (tag, msg)
        logger.warning(line)
        out(line)
        summary["refused"] = msg
        return code, summary

    if CHANNEL.publisher != channels.YOUTUBE_API:
        return refuse(EXIT_REFUSED, "the youtube channel is not declared as "
                      "published through the YouTube API")
    try:
        cfg = youtube_config(profile)
        pm.check_declared_production(
            cfg.channel_id, "publish to YouTube channel %s" % cfg.channel_id,
            allow_production=False)
    except YouTubeRefused as exc:
        return refuse(EXIT_REFUSED, str(exc))
    except pm.ProductionAccessRefused as exc:
        return refuse(EXIT_PRODUCTION_REFUSED, str(exc))
    if name in ROOT_COMMANDS:
        problem = content_root_problem(cfg)
        if problem:
            return refuse(EXIT_REFUSED, problem)
    try:
        with publisher_lock.channel_lock(state_path(profile), tag):
            return body(cfg, summary, tag, refuse)
    except publisher_lock.PublisherBusy as exc:
        return refuse(EXIT_REFUSED, str(exc))
    except YouTubeRefused as exc:
        return refuse(EXIT_REFUSED, str(exc))


# ── youtube-intake ──────────────────────────────────────────────────────────

def intake(profile, dry_run=False, now=None, out=print):
    """Add every new ``<item_prefix>-NNN-<slug>/`` folder under ``content_root``
    to the state as queued, with its ``youtube.md`` text verbatim, read in the
    profile's ``metadata_format``. A folder
    already known (by name) is left alone. Content folders are only read."""
    now = now or datetime.now(timezone.utc)

    def body(cfg, summary, tag, refuse):
        state = load_state(profile)
        names, messages = find_item_folders(cfg.content_root, cfg.item_prefix,
                                            cfg.sibling_prefixes)
        for m in messages:
            out("  " + m)
        new, known, skipped, prioritized, posted = [], [], [], [], []
        for item_id in names:
            if item_id in state["items"]:
                known.append(item_id)
                out("  KNOWN (%s): %s" % (display_state(state["items"][item_id], now), item_id))
                changed = _pick_up_priority(state["items"][item_id], cfg, out, dry_run)
                if changed:
                    prioritized.append(item_id)
                if _pick_up_posting_line(state["items"][item_id], cfg, now, out, dry_run):
                    posted.append(item_id)
                continue
            folder = os.path.join(cfg.content_root, item_id)
            fields, reason = read_item_folder(folder, cfg.video_suffix, cfg.metadata_format,
                                              cfg.item_prefix, cfg.series_groups)
            if reason:
                skipped.append((item_id, reason))
                out("  SKIP (%s): %s" % (reason, item_id))
                continue
            note = fields.pop("date_note", None)
            title_extra = fields.pop("title_extra", 0)
            state["items"][item_id] = new_record(item_id, now, prefix=cfg.item_prefix,
                                                 source_folder=folder, **fields)
            _pick_up_posting_line(state["items"][item_id], cfg, now, out, False)
            new.append(item_id)
            out("  %s: %s  %r" % ("WOULD ADD" if dry_run else "ADDED", item_id, fields["title"]))
            if note:
                out("  NOTE: %s  %s" % (item_id, note))
                logger.info("%s: %s: %s", profile, item_id, note)
            if title_extra:
                extra_note = ("title section has %d other paragraph(s), not uploaded"
                              % title_extra)
                out("  NOTE: %s %s" % (item_id, extra_note))
                logger.info("%s: %s: %s", profile, item_id, extra_note)
            if fields.get("date"):
                out("  DATE: %s  Date: %s (the daily run moves it there once)"
                    % (item_id, fields["date"]))
        # R11: series fields for every record, from its current folder.
        series = backfill_series(state, cfg, now)
        for item_id, diff in series:
            if item_id not in new:
                out("  %s: %s  %s" % ("WOULD SET SERIES" if dry_run else "SERIES SET",
                                      item_id, _series_label(state["items"][item_id])))
        if (new or series or prioritized or posted) and not dry_run:
            save_state(profile, state)
        summary.update(new=new, known=known, skipped=skipped,
                       series=[i for i, _d in series], prioritized=prioritized,
                       posting_lines=posted)
        out("%s: %s %d, known %d, skipped %d" % (
            tag, "would add" if dry_run else "added", len(new), len(known), len(skipped)))
        return EXIT_OK, summary

    return _run(profile, "intake", dry_run, out, body)


def priority_pending(rec):
    """A queued item with a ``Priority:`` line the daily run has not yet
    applied (DEC-092(4)). The normal schedule leaves it alone until then."""
    return (rec.get("status") == QUEUED and rec.get("priority") in PRIORITIES
            and not rec.get("priority_applied_at"))


def _pick_up_priority(rec, cfg, out, dry_run):
    """A known, queued item whose youtube.md gained a valid ``Priority:`` or
    ``Date:`` line (R14) since intake takes it, once. Date wins over Priority.
    Returns True when one was set (or would be)."""
    if (rec.get("status") != QUEUED or rec.get("priority") or rec.get("date")
            or rec.get("priority_applied_at") or rec.get("date_applied_at")
            or not rec.get("source_folder")):
        return False
    folder = os.path.join(cfg.content_root, rec["id"])
    if not os.path.isdir(folder):
        folder = rec["source_folder"]
    md = os.path.join(folder, "youtube.md")
    if not os.path.isfile(md):
        return False
    with open(md, encoding="utf-8-sig", errors="replace") as f:
        requests, note, reason = item_text_fields(f.read())
    if reason:
        out("  SKIP PRIORITY (%s): %s" % (reason, rec["id"]))
        return False
    if not requests:
        return False
    if note:
        out("  NOTE: %s  %s" % (rec["id"], note))
        logger.info("%s: %s", rec["id"], note)
    if "date" in requests:
        out("  %s: %s  Date: %s" % ("WOULD SET DATE" if dry_run else "DATE SET",
                                    rec["id"], requests["date"]))
    else:
        out("  %s: %s  Priority: %s" % ("WOULD SET PRIORITY" if dry_run else "PRIORITY SET",
                                        rec["id"], requests["priority"]))
    if not dry_run:
        rec.update(requests)
    return True


def posting_unreadable_message(source):
    return 'Could not read the posting line: "%s"' % source


def _pick_up_posting_line(rec, cfg, now, out, dry_run):
    """Store the content team's posting line (R15, DEC-099) on one record, or
    refresh it while it is not yet applied. A video that already has its place
    (uploaded, or put there with Move...) is marked applied, so the line never
    moves it; so is one with an explicit ``Date:`` or ``Priority:`` line.
    Returns True when the record changed (or would)."""
    if rec.get("posting_applied_at") or rec.get("status") not in (QUEUED, UPLOADED):
        return False
    folder = current_item_folder(rec, cfg)
    text = read_item_text(folder) if folder and os.path.isdir(folder) else None
    if text is None:
        return False
    line = youtube_posting.parse_posting_line(text, now.astimezone(cfg.tz).date())
    if line is None:
        if not rec.get("posting_line"):
            return False
        if not dry_run:
            rec.pop("posting_line", None)
            rec.pop("posting_held", None)
        return True
    # DEC-101: a trend video is the day's extra, whatever its line says. The
    # ``trend`` marker records that the rule, not the line, decided that.
    if "unreadable" not in line and youtube_posting.is_trend_item(rec["id"]):
        if line["deadline"]:
            line["trend"] = True
        elif line["mode"] == youtube_posting.MODE_NORMAL:
            line.update(mode=youtube_posting.MODE_EXTRA, trend=True)
    placed = rec.get("status") == UPLOADED or bool(rec.get("topical"))
    explicit = "Date" if rec.get("date") else "Priority" if rec.get("priority") else None
    if not placed and not explicit and rec.get("posting_line") == line:
        return False
    if placed:
        note = "already placed; the posting line does not move it"
    elif explicit:
        note = "the %s: line wins over the posting line" % explicit
    elif "unreadable" in line:
        note = posting_unreadable_message(line["unreadable"])
    else:
        note = "%s on %s%s (the daily run places it once)" % (
            ("extra" if cfg.extra_videos else "normal") + " (trend)"
            if line.get("trend") else
            "extra" if line["mode"] == youtube_posting.MODE_EXTRA and cfg.extra_videos
            else "normal",
            ", else ".join(line["dates"]), " at the latest" if line["deadline"] else "")
    out("  %s: %s  %s" % ("WOULD SET POSTING LINE" if dry_run else "POSTING LINE",
                          rec["id"], note))
    logger.info("%s: posting line: %s", rec["id"], note)
    if not dry_run:
        rec["posting_line"] = line
        rec.pop("posting_held", None)
        if placed or explicit:
            rec["posting_applied_at"] = utc_z(now)
        elif "unreadable" in line:
            rec["posting_held"] = note
    return True


def _series_label(rec):
    """``tos part 1 of 5 (Terms of Service)``, ``tos full story``, or ``no series``."""
    if not rec.get("series_key"):
        return "no series"
    part = rec.get("part")
    if part == PART_FULL:
        where = "full story"
    else:
        where = "part %s%s" % (part, " of %s" % rec["part_total"]
                               if rec.get("part_total") else "")
    return "%s %s (%s)%s" % (rec["series_key"], where, rec.get("series_name") or "?",
                             ", pinned comment" if rec.get("pinned_comment") else "")


def backfill(profile, dry_run=False, now=None, out=print):
    """``youtube-series``: set the series fields on every record from its
    current folder (local only; intake does the same), then list each series
    found with its members in plan order."""
    now = now or datetime.now(timezone.utc)

    def body(cfg, summary, tag, refuse):
        state = load_state(profile)
        changes = backfill_series(state, cfg, now)
        for item_id, diff in changes:
            out("  %s: %s  %s" % ("WOULD SET" if dry_run else "SET", item_id,
                                  ", ".join("%s=%r" % (k, v if k != "pinned_comment"
                                                       else bool(v))
                                            for k, v in sorted(diff.items()))))
        if changes and not dry_run:
            save_state(profile, state)
        cache = {}
        found = {}
        for key, members in sorted(series_members(state).items()):
            ordered = sorted(members, key=lambda r: plan_sort_key(r, state, cfg.item_prefix,
                                                                  cache))
            found[key] = [r["id"] for r in ordered]
            out("  SERIES %s (%s): %s" % (key, ordered[0].get("series_name") or "?",
                                          ", ".join("%s[%s]" % (r["id"], r.get("part"))
                                                    for r in ordered)))
        pinned = sorted(i for i, r in state["items"].items() if r.get("pinned_comment"))
        summary.update(changed=[i for i, _d in changes], series=found, pinned=pinned)
        out("%s: %s %d record(s); %d series; %d item(s) with a pinned comment"
            % (tag, "would change" if dry_run else "changed", len(changes), len(found),
               len(pinned)))
        return EXIT_OK, summary

    return _run(profile, "series", dry_run, out, body)


# ── youtube-import (V1-M) ───────────────────────────────────────────────────

def _apply_import(profile, state, result, dry_run, out):
    for action, item_id, rec, note in result["plan"]:
        if action in ("created", "updated") and not dry_run:
            state["items"][item_id] = rec
        line = "  %s: %s  %s  %s  %s" % (
            action.upper(), item_id, rec.get("status"), rec.get("video_id") or "-",
            rec.get("publish_at") or "-")
        out(line + ("  (%s)" % note if note else ""))
    for name, reason in result["unmatched"]:
        out("  UNMATCHED: %s  (%s)" % (name, reason))
    if not dry_run and any(a in ("created", "updated") for a, *_ in result["plan"]):
        save_state(profile, state)


def import_history(profile, dry_run=False, now=None, out=print):
    """Import video-publisher's history for ``vp_brand`` (V1-M). Read-only on
    video-publisher; idempotent here (a re-run updates, never duplicates)."""
    now = now or datetime.now(timezone.utc)

    def body(cfg, summary, tag, refuse):
        state = load_state(profile)
        result = plan_import(cfg, state, now)
        _apply_import(profile, state, result, dry_run, out)
        summary.update(counts=result["counts"], unmatched=result["unmatched"])
        c = result["counts"]
        out("%s: created %d, updated %d, unchanged %d, conflict %d, unmatched %d"
            % (tag, c.get("created", 0), c.get("updated", 0), c.get("unchanged", 0),
               c.get("conflict", 0), len(result["unmatched"])))
        return (EXIT_ERROR if c.get("conflict") else EXIT_OK), summary

    return _run(profile, "import", dry_run, out, body)


# ── youtube-cutover ─────────────────────────────────────────────────────────

def cutover(profile, dry_run=False, now=None, out=print):
    """Move ``vp_brand``'s YouTube publishing here. In order: the token exists
    (no network); video-publisher has nothing attempting and no undated queued
    item still to upload; re-run the import; add the brand to the marker;
    print the state before and after. ``--dry-run`` writes nothing."""
    now = now or datetime.now(timezone.utc)

    def body(cfg, summary, tag, refuse):
        mpath = marker_path(cfg)
        state = load_state(profile)
        brands = read_marker(mpath)
        out("BEFORE: marker %s lists %s; here: %s"
            % (mpath, ", ".join(sorted(brands)) or "no brands", _state_lines(state, now)))
        blockers = []
        problem = token_problem(profile)
        if problem:
            blockers.append(problem)
        blockers.extend(vp_blockers(read_vp(cfg), cfg.item_prefix))
        for b in blockers:
            out("  BLOCKER: %s" % b)
        summary["blockers"] = blockers
        if blockers and not dry_run:
            return refuse(EXIT_REFUSED, "%d blocker(s) above; nothing was written"
                          % len(blockers))
        result = plan_import(cfg, state, now)
        summary["counts"] = result["counts"]
        if result["counts"].get("conflict"):
            _apply_import(profile, state, result, True, out)  # list it, write nothing
            return refuse(EXIT_REFUSED, "the import has conflicts; nothing was "
                          "written and the marker was not touched")
        _apply_import(profile, state, result, dry_run, out)
        if cfg.vp_brand in brands:
            out("  MARKER: %s already lists %s" % (mpath, cfg.vp_brand))
        elif dry_run:
            out("  MARKER: would add %s to %s" % (cfg.vp_brand, mpath))
        else:
            write_marker(mpath, brands | {cfg.vp_brand})
            out("  MARKER: added %s to %s" % (cfg.vp_brand, mpath))
        after = load_state(profile) if not dry_run else state
        out("AFTER%s: marker lists %s; here: %s" % (
            " (dry run, nothing written)" if dry_run else "",
            ", ".join(sorted(read_marker(mpath) if not dry_run else brands | {cfg.vp_brand})),
            _state_lines(after, now)))
        if blockers:
            return refuse(EXIT_REFUSED, "%d blocker(s) above; a real run would "
                          "write nothing" % len(blockers))
        return EXIT_OK, summary

    return _run(profile, "cutover", dry_run, out, body)


# ── youtube-schedule ────────────────────────────────────────────────────────

#: R14: the title set with ``youtube-title``. It wins over youtube.md and
#: video-publisher on every later intake, import, upload and view.
TITLE_OVERRIDE = "title_override"
#: D-064 L3: the description set with ``youtube-description``, verbatim. From
#: then on the stored ``description`` starts from it, not from youtube.md or
#: video-publisher; links, the footer and the 3-hour guard still work on it.
DESCRIPTION_OVERRIDE = "description_override"


def display_title(rec):
    """The item's title: its ``title_override`` when set, else ``title``."""
    return rec.get(TITLE_OVERRIDE) or rec.get("title")


def build_upload_body(rec, cfg):
    """The ``videos.insert`` body: private, with ``status.publishAt`` in UTC."""
    return {
        "snippet": {"title": display_title(rec), "description": rec["description"],
                    "tags": list(rec.get("tags") or []), "categoryId": cfg.category_id},
        "status": {"privacyStatus": "private", "publishAt": rec["publish_at"],
                   "selfDeclaredMadeForKids": False},
    }


def schedule(profile, max_uploads=None, dry_run=False, now=None, api=None, out=print):
    """Date undated queued items, then upload dated ones, earliest first, each
    private with its publishAt. Stops at the first upload error with no retry;
    the rest stay queued with their dates."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api
    if max_uploads is not None and (isinstance(max_uploads, bool)
                                    or not isinstance(max_uploads, int) or max_uploads < 0):
        raise ValueError("max_uploads must be >= 0")

    def body(cfg, summary, tag, refuse):
        brands = read_marker(marker_path(cfg))
        if cfg.vp_brand not in brands:
            return refuse(EXIT_REFUSED, "video-publisher still publishes brand %r "
                          "(not in %s). Run youtube-cutover first."
                          % (cfg.vp_brand, marker_path(cfg)))
        problem = token_problem(profile)
        if problem:
            return refuse(EXIT_REFUSED, problem)
        state = load_state(profile)
        stuck = sorted(i for i, r in state["items"].items() if r.get("status") == ATTEMPTING)
        if stuck:
            return refuse(EXIT_REFUSED, "upload attempt(s) not resolved: %s. Check "
                          "YouTube Studio, then set each record's status by hand "
                          "(uploaded with its video_id, or queued)" % ", ".join(stuck))
        assigned = assign_dates(state, cfg, now)
        for item_id, at in assigned:
            out("  %s: %s  %s" % ("WOULD DATE" if dry_run else "DATED", item_id,
                                  _local_label(at, cfg.tz)))
        if assigned and not dry_run:
            save_state(profile, state)
        dated = sorted((i for i, r in state["items"].items()
                        if r.get("status") == QUEUED and r.get("publish_at")
                        and not priority_pending(r) and not date_pending(r)
                        and not posting_pending(r) and not lead_pending(r, cfg)),
                       key=lambda i: (state["items"][i]["publish_at"],
                                      _order_key(i, prefix=cfg.item_prefix)))
        summary.update(dated=assigned, uploaded=[], skipped=[], stopped=None, remaining=[],
                       would_upload=[])
        ledger = load_quota(profile)
        day = quota_day(now)
        if dry_run:
            projected = quota_used(ledger, day) + CHANNEL_CHECK_UNITS
            n = 0
            for item_id in dated:
                rec = state["items"][item_id]
                reason = publish_at_refusal(rec["publish_at"], now)
                if reason:
                    out("  WOULD SKIP: %s  (%s)" % (item_id, reason))
                    continue
                if max_uploads is not None and n >= max_uploads:
                    out("  WOULD LEAVE QUEUED: %s  (--max-uploads %d)" % (item_id, max_uploads))
                    continue
                held = reserve_refusal(ledger, day, cfg,
                                       extra=projected - quota_used(ledger, day))
                if held:
                    out("  WOULD STOP: %s  (%s)" % (item_id, held))
                    break
                if projected + cfg.upload_units > cfg.daily_limit:
                    out("  WOULD LEAVE QUEUED: %s  (quota)" % item_id)
                    continue
                projected += cfg.upload_units
                n += 1
                summary["would_upload"].append((item_id, rec["publish_at"]))
                out("  WOULD UPLOAD: %s  publishAt %s (%s)"
                    % (item_id, rec["publish_at"], _local_label(rec["publish_at"], cfg.tz)))
            out("%s: would date %d, would upload %d; quota %d of %d%s on %s"
                % (tag, len(assigned), n, quota_used(ledger, day), cfg.daily_limit,
                   group_note(ledger), day))
            return EXIT_OK, summary
        return _upload_dated(profile, cfg, state, ledger, dated, max_uploads, now,
                             api, out, summary, tag, refuse)

    return _run(profile, "schedule", dry_run, out, body)


def _upload_dated(profile, cfg, state, ledger, dated, max_uploads, now, api, out,
                  summary, tag, refuse):
    todo = []
    for item_id in dated:
        reason = publish_at_refusal(state["items"][item_id]["publish_at"], now)
        if reason:
            out("  SKIP: %s  (%s; left queued, re-date it by hand)" % (item_id, reason))
            summary["skipped"].append((item_id, reason))
        else:
            todo.append(item_id)
    if max_uploads is not None:
        summary["remaining"].extend(todo[max_uploads:])
        todo = todo[:max_uploads]
    if not todo:
        out("%s: nothing to upload" % tag)
        return EXIT_OK, summary
    reason = (reserve_refusal(ledger, quota_day(now), cfg, extra=CHANNEL_CHECK_UNITS)
              or quota_refusal(ledger, quota_day(now), CHANNEL_CHECK_UNITS + cfg.upload_units,
                               cfg.daily_limit))
    if reason:
        summary["remaining"] = todo + summary["remaining"]
        return refuse(EXIT_REFUSED, reason + "; nothing was uploaded")
    try:
        service, found = _connect(profile, cfg, ledger, now, api)
    except youtube_api.YouTubeApiError as exc:
        summary["remaining"] = todo + summary["remaining"]
        summary["stopped"] = {"item": None, "error": str(exc)}
        out("%s: STOP before any upload: %s" % (tag, exc))
        return EXIT_ERROR, summary
    if found != cfg.channel_id:
        summary["remaining"] = todo + summary["remaining"]
        return refuse(EXIT_REFUSED, "the token answers for channel %s, not the "
                      "configured %s; nothing was uploaded" % (found, cfg.channel_id))
    for idx, item_id in enumerate(todo):
        rec = state["items"][item_id]
        media = current_media_path(rec, cfg)
        problem = None
        if not media or not os.path.isfile(media):
            problem = "media file missing: %s" % media
        elif not rec.get("title") or not rec.get("description"):
            problem = "no title or description"
        reason = (reserve_refusal(ledger, quota_day(now), cfg)
                  or quota_refusal(ledger, quota_day(now), cfg.upload_units, cfg.daily_limit))
        if problem or reason:
            summary["remaining"] = todo[idx:] + summary["remaining"]
            summary["stopped"] = {"item": item_id, "error": problem or reason,
                                  "quota": bool(reason and not problem)}
            out("  STOP: %s  (%s; left queued)" % (item_id, problem or reason))
            break
        result = upload_item(profile, cfg, state, ledger, item_id, service, api, now, out)
        if result["error"]:
            summary["remaining"] = todo[idx + 1:] + summary["remaining"]
            summary["stopped"] = {"item": item_id, "error": result["error"],
                                  "quota": result["quota"]}
            out("  STOP: %s  (%s; %s)" % (item_id, result["error"], result["where"]))
            break
        summary["uploaded"].append((item_id, rec["video_id"], rec["publish_at"]))
        summary.setdefault("thumbnails", []).append((item_id, result["thumbnail"]))
    out("%s: uploaded %d, skipped %d, left queued %d%s" % (
        tag, len(summary["uploaded"]), len(summary["skipped"]), len(summary["remaining"]),
        ", stopped" if summary["stopped"] else ""))
    return (EXIT_ERROR if summary["stopped"] else EXIT_OK), summary


def upload_item(profile, cfg, state, ledger, item_id, service, api, now, out):
    """Upload one dated, queued item private with its ``publishAt``, record it,
    then set its thumbnail. No retry. Returns ``{"error", "quota", "where",
    "thumbnail"}``: ``error`` is None when the video is up (the record is then
    ``uploaded``, and whatever the thumbnail does, the upload stands).
    The caller has checked the media, the text and the quota."""
    rec = state["items"][item_id]
    media = current_media_path(rec, cfg)
    # R11: placeholders whose target YouTube already has are filled; the
    # rest go up as they are (the video is private) and are recorded, for
    # fill_links or the 3-hour guard (DEC-091(3)).
    filled, left = fill_placeholders(rec.get("description"), rec, link_targets(state), now)
    # R21 (DEC-114): the profile's footer, unless it would pass YouTube's limit.
    footer = footer_for(item_id, cfg)
    if footer:
        grown = with_footer(filled, footer)
        if footer_fits(grown):
            filled = grown
        else:
            msg = "FOOTER SKIPPED: %s (description would pass %d)" % (item_id,
                                                                      DESCRIPTION_LIMIT)
            out("  " + msg)
            logger.warning(msg)
    rec["description"] = filled
    rec["unresolved_links"] = left or None
    rec.update(status=ATTEMPTING, attempt_started_at=utc_z(now), error=None,
               updated_at=utc_z(now))
    save_state(profile, state)
    try:
        charge(profile, ledger, now, cfg.upload_units, "videos.insert", item_id,
               limit=cfg.daily_limit)
    except YouTubeRefused as exc:
        # The group's quota went to another profile (or its ledger stayed
        # locked). Nothing was sent, so the item is not in doubt.
        rec.update(status=QUEUED, attempt_started_at=None, error=str(exc),
                   updated_at=utc_z(now))
        save_state(profile, state)
        return {"error": str(exc), "quota": True, "where": "left queued",
                "thumbnail": None}
    log_paid_call("videos.insert resumable %s, %d quota units, publishAt=%s"
                  % (item_id, cfg.upload_units, rec["publish_at"]), now=now)
    out("  UPLOADING: %s" % item_id)
    try:
        video_id = api.upload(service, media, build_upload_body(rec, cfg))
    except youtube_api.YouTubeApiError as exc:
        if exc.quota:
            # Google refused before creating anything.
            rec.update(status=QUEUED, attempt_started_at=None, error="quota: %s" % exc)
            where = "left queued"
        else:
            rec["error"] = str(exc)
            where = "left attempting: check Studio before the next run"
        rec["updated_at"] = utc_z(now)
        save_state(profile, state)
        return {"error": str(exc), "quota": exc.quota, "where": where, "thumbnail": None}
    rec.update(status=UPLOADED, video_id=video_id, uploaded_at=utc_z(now),
               attempt_started_at=None, error=None, updated_at=utc_z(now))
    save_state(profile, state)
    out("  UPLOADED: %s  video_id=%s  publishAt=%s (%s)"
        % (item_id, video_id, rec["publish_at"], _local_label(rec["publish_at"], cfg.tz)))
    # V2: the upload is already recorded; whatever happens here, it stands.
    outcome = set_item_thumbnail(profile, cfg, ledger, rec, service, api, now)
    save_state(profile, state)
    out("  THUMBNAIL: %s  %s" % (item_id, thumbnail_label(rec)))
    return {"error": None, "quota": False, "where": None, "thumbnail": outcome}


# ── thumbnails (V2, D-028, DEC-068) ─────────────────────────────────────────

POSTER_SUFFIX = "-poster-vertical.png"
THUMBNAIL_MAX_BYTES = 2 * 1024 * 1024       # YouTube's limit for thumbnails.set
THUMBNAIL_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png"}
THUMBNAIL_DIR = "thumbnails"
#: Outcomes stored on an item as ``thumbnail``; a failure's or deferral's
#: reason is in ``thumbnail_reason``.
THUMB_SET = "set"
THUMB_NONE = "none"
THUMB_FAILED = "failed"
THUMB_DEFERRED = "deferred_quota"
THUMB_OUTCOMES = (THUMB_SET, THUMB_NONE, THUMB_FAILED, THUMB_DEFERRED)


def current_item_folder(rec, cfg):
    """The item's folder under the *current* ``content_root`` (or its
    ``_posted/``) when one of the same name exists, else the stored
    ``source_folder``. Items queued from an old root upload from the new one."""
    stored = rec.get("source_folder")
    name = os.path.basename(os.path.normpath(stored)) if stored else rec.get("id")
    if name:
        for cand in (os.path.join(cfg.content_root, name),
                     os.path.join(cfg.content_root, "_posted", name)):
            if os.path.isdir(cand):
                return cand
    return stored


def current_media_path(rec, cfg):
    """The mp4 to upload: the current root's folder first, then the stored
    ``media_path``."""
    folder = current_item_folder(rec, cfg)
    stored = rec.get("source_folder")
    if folder and (not stored or os.path.normpath(folder) != os.path.normpath(stored)):
        mp4, _reason = find_vertical_mp4(folder, cfg.video_suffix)
        if mp4:
            return mp4
    return rec.get("media_path")


def poster_path(rec, cfg):
    """The item's poster, or None. Exactly ``<item folder>/<folder name>``
    plus :data:`POSTER_SUFFIX`, with no other name and no fallback. The item
    folder must sit under the configured content root."""
    folder = current_item_folder(rec, cfg)
    if not folder:
        return None
    folder = os.path.normpath(folder)
    root = os.path.normpath(cfg.content_root)
    try:
        inside = os.path.commonpath([os.path.normcase(folder),
                                     os.path.normcase(root)]) == os.path.normcase(root)
    except ValueError:      # different drives
        inside = False
    if not inside:
        return None
    path = os.path.join(folder, os.path.basename(folder) + POSTER_SUFFIX)
    return path if os.path.isfile(path) else None


def thumbnail_dir(profile):
    return os.path.join(channel_dir(profile), THUMBNAIL_DIR)


def _image_format(path):
    from PIL import Image
    with Image.open(path) as im:
        return im.format


def thumbnail_upload_file(profile, item_id, poster):
    """``(path, mimetype)`` to send for ``poster``.

    A JPEG or PNG at or under 2 MB is sent as it is. Anything else becomes a
    JPEG copy under 2 MB in ``data/<profile>/youtube/thumbnails/``; the content
    folder is only ever read. Raises ``OSError`` or ``ValueError`` when the file
    is not an image or cannot be brought under the limit."""
    fmt = _image_format(poster)
    if fmt in THUMBNAIL_FORMATS and os.path.getsize(poster) <= THUMBNAIL_MAX_BYTES:
        return poster, THUMBNAIL_FORMATS[fmt]
    from PIL import Image
    out_dir = thumbnail_dir(profile)
    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, item_id + ".jpg")
    tmp = target + ".tmp"
    with Image.open(poster) as im:
        rgb = im.convert("RGB")
    for quality in (90, 80, 70, 60, 50):
        rgb.save(tmp, format="JPEG", quality=quality, optimize=True)
        if os.path.getsize(tmp) <= THUMBNAIL_MAX_BYTES:
            os.replace(tmp, target)
            return target, "image/jpeg"
    os.remove(tmp)
    raise ValueError("%s stays over %d bytes as a JPEG at quality 50"
                     % (poster, THUMBNAIL_MAX_BYTES))


def _record_thumbnail(rec, outcome, reason, now):
    rec.update(thumbnail=outcome, thumbnail_reason=reason,
               thumbnail_at=utc_z(now), updated_at=utc_z(now))


def thumbnail_label(rec):
    """``set``, ``none``, ``failed: <reason>``, ``deferred_quota: <reason>``,
    or ``-`` when no outcome is recorded."""
    outcome = rec.get("thumbnail")
    if not outcome:
        return "-"
    reason = rec.get("thumbnail_reason")
    return "%s: %s" % (outcome, reason) if reason else outcome


def set_item_thumbnail(profile, cfg, ledger, rec, service, api, now):
    """Set one uploaded item's thumbnail and record the outcome on ``rec``
    (the caller saves the state). Returns the outcome. Never raises for a
    poster, quota or Google problem: a thumbnail never fails an upload, and
    there is no retry."""
    poster = poster_path(rec, cfg)
    if poster is None:
        _record_thumbnail(rec, THUMB_NONE, None, now)
        return THUMB_NONE
    try:
        path, mimetype = thumbnail_upload_file(profile, rec["id"], poster)
    except (OSError, ValueError) as exc:
        _record_thumbnail(rec, THUMB_FAILED, "poster unusable: %s: %s"
                          % (type(exc).__name__, exc), now)
        return THUMB_FAILED
    reason = quota_refusal(ledger, quota_day(now), cfg.thumbnail_units, cfg.daily_limit)
    if reason:
        _record_thumbnail(rec, THUMB_DEFERRED, reason, now)
        return THUMB_DEFERRED
    try:
        charge(profile, ledger, now, cfg.thumbnail_units, "thumbnails.set", rec["id"],
               limit=cfg.daily_limit)
    except YouTubeRefused as exc:
        _record_thumbnail(rec, THUMB_DEFERRED, str(exc), now)
        return THUMB_DEFERRED
    log_paid_call("thumbnails.set %s, %d quota units" % (rec["id"], cfg.thumbnail_units),
                  now=now)
    try:
        api.set_thumbnail(service, rec["video_id"], path, mimetype)
    except youtube_api.YouTubeApiError as exc:
        _record_thumbnail(rec, THUMB_FAILED, str(exc), now)
        return THUMB_FAILED
    _record_thumbnail(rec, THUMB_SET, None, now)
    return THUMB_SET


def _connect(profile, cfg, ledger, now, api):
    """Token refresh, service, and the identity check (1 unit). Returns
    ``(service, found_channel_id)``; raises ``YouTubeApiError``."""
    creds = api.credentials_from_token(read_json(token_path(profile), {}))
    log_paid_call("oauth2 token refresh (%s)" % profile, now=now)
    api.refresh(creds)
    service = api.build_service(creds)
    charge(profile, ledger, now, CHANNEL_CHECK_UNITS, "channels.list",
           limit=cfg.daily_limit)
    log_paid_call("channels.list mine (identity check, 1 unit)", now=now)
    return service, api.my_channel_id(service)


def thumbnail_candidates(state, cfg):
    """Items with a video id and a poster whose thumbnail is not ``set``, in
    C-number order: ``[(item_id, poster)]``."""
    out = []
    for item_id in sorted(state["items"], key=_prefix_key(cfg.item_prefix)):
        rec = state["items"][item_id]
        if not rec.get("video_id") or rec.get("thumbnail") == THUMB_SET \
                or rec.get("status") == RETIRED:
            continue
        poster = poster_path(rec, cfg)
        if poster:
            out.append((item_id, poster))
    return out


def thumbnails(profile, dry_run=False, max_items=None, now=None, api=None, out=print):
    """``youtube-thumbnails``: set the poster thumbnail on videos already
    uploaded. Refuses unless the brand is in the cutover marker (one publisher,
    DEC-058). Stops at the first item that does not come back ``set``."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api
    if max_items is not None and (isinstance(max_items, bool)
                                  or not isinstance(max_items, int) or max_items < 0):
        raise ValueError("max_items must be >= 0")

    def body(cfg, summary, tag, refuse):
        brands = read_marker(marker_path(cfg))
        if cfg.vp_brand not in brands:
            return refuse(EXIT_REFUSED, "video-publisher still publishes brand %r "
                          "(not in %s). Thumbnails wait for youtube-cutover."
                          % (cfg.vp_brand, marker_path(cfg)))
        state = load_state(profile)
        todo = thumbnail_candidates(state, cfg)
        if max_items is not None:
            todo = todo[:max_items]
        ledger = load_quota(profile)
        day = quota_day(now)
        units = CHANNEL_CHECK_UNITS + cfg.thumbnail_units * len(todo) if todo else 0
        summary.update(candidates=[i for i, _p in todo], units=units, results=[],
                       stopped=None)
        if dry_run:
            for item_id, poster in todo:
                out("  WOULD SET: %s  %s (%d bytes)  %d units"
                    % (item_id, os.path.basename(poster), os.path.getsize(poster),
                       cfg.thumbnail_units))
            out("%s: would set %d thumbnail(s), %d units; quota %d of %d%s on %s"
                % (tag, len(todo), units, quota_used(ledger, day), cfg.daily_limit,
                   group_note(ledger), day))
            return EXIT_OK, summary
        if not todo:
            out("%s: nothing to set" % tag)
            return EXIT_OK, summary
        problem = token_problem(profile)
        if problem:
            return refuse(EXIT_REFUSED, problem)
        reason = quota_refusal(ledger, day, CHANNEL_CHECK_UNITS + cfg.thumbnail_units,
                               cfg.daily_limit)
        if reason:
            return refuse(EXIT_REFUSED, reason + "; nothing was sent")
        try:
            service, found = _connect(profile, cfg, ledger, now, api)
        except youtube_api.YouTubeApiError as exc:
            summary["stopped"] = {"item": None, "error": str(exc)}
            out("%s: STOP before any thumbnail: %s" % (tag, exc))
            return EXIT_ERROR, summary
        if found != cfg.channel_id:
            return refuse(EXIT_REFUSED, "the token answers for channel %s, not the "
                          "configured %s; nothing was sent" % (found, cfg.channel_id))
        for item_id, _poster in todo:
            rec = state["items"][item_id]
            outcome = set_item_thumbnail(profile, cfg, ledger, rec, service, api, now)
            save_state(profile, state)
            summary["results"].append((item_id, outcome))
            out("  THUMBNAIL: %s  %s" % (item_id, thumbnail_label(rec)))
            if outcome != THUMB_SET:
                summary["stopped"] = {"item": item_id, "error": thumbnail_label(rec)}
                break
        done = sum(1 for _i, o in summary["results"] if o == THUMB_SET)
        out("%s: set %d of %d%s" % (tag, done, len(todo),
                                    ", stopped" if summary["stopped"] else ""))
        return (EXIT_ERROR if summary["stopped"] else EXIT_OK), summary

    return _run(profile, "thumbnails", dry_run, out, body)


# ── held days and Date requests in view (R14) ───────────────────────────────

#: A held day with no video is shown this many days ahead (DEC-097(6)).
HELD_WARN_DAYS = 2


def _held_label(day, cfg):
    """``Mon 2026-12-14 12:00 PST``: a held day at its first normal slot."""
    d = datetime.strptime(day, "%Y-%m-%d").date()
    return _local_label(utc_z(slot_time(d, cfg, 0)), cfg.tz)


def attention_lines(state, cfg, now):
    """Plain lines for Needs attention: each held day from 2 days before it
    with no video yet, and each ``Date:`` request that could not be applied."""
    today = now.astimezone(cfg.tz).date()
    dated = held_days(state, cfg.tz)
    lines = []
    for day, label in sorted(held_dates(state).items()):
        d = datetime.strptime(day, "%Y-%m-%d").date()
        if today <= d <= today + timedelta(days=HELD_WARN_DAYS) and not dated[d]:
            lines.append('Held for "%s": no video yet (%s)' % (label, _held_label(day, cfg)))
    for item_id in sorted(state["items"], key=_prefix_key(cfg.item_prefix)):
        rec = state["items"][item_id]
        if date_pending(rec) and rec.get("date_held"):
            lines.append("HELD: %s  Date: %s was not applied (%s)"
                         % (item_id, rec["date"], rec["date_held"]))
        if posting_pending(rec) and rec.get("posting_held"):
            lines.append("HELD: %s  %s" % (item_id, rec["posting_held"]))
        if lead_pending(rec, cfg) and rec.get("lead_held"):
            lines.append("HELD: %s  %s" % (item_id, rec["lead_held"]))
    return lines


# ── youtube-status ──────────────────────────────────────────────────────────

def status(profile, now=None, out=print):
    """Read-only: every item from local state, and today's quota."""
    now = now or datetime.now(timezone.utc)

    def body(cfg, summary, tag, refuse):
        state = load_state(profile)
        ledger = load_quota(profile)
        day = quota_day(now)
        items = sorted(state["items"].values(),
                       key=lambda r: (r.get("publish_at") or r.get("uploaded_at") or "~",
                                      _order_key(r["id"], prefix=cfg.item_prefix)))
        for r in items:
            out("  %-11s %-48s %-12s %s  thumbnail %s%s" % (
                display_state(r, now), r["id"], r.get("video_id") or "-",
                _local_label(r.get("publish_at"), cfg.tz) if r.get("publish_at")
                else "uploaded " + _local_label(r.get("uploaded_at"), cfg.tz)
                if r.get("uploaded_at") else "no date",
                thumbnail_label(r),
                "  (%s)" % r["error"] if r.get("error") else ""))
        # ``day`` is the quota day printed below; the held day has its own name.
        for held_on, label in sorted(held_dates(state).items()):
            out("  %-11s %-48s %-12s %s" % ("held", "Held for %r" % label, "-",
                                             _held_label(held_on, cfg)))
        for line in attention_lines(state, cfg, now):
            out("  ATTENTION: %s" % line)
        brands = read_marker(marker_path(cfg))
        out("%s: %s; quota %d of %d%s on %s (Pacific); token %s; video-publisher "
            "marker %s %s" % (
                tag, _state_lines(state, now), quota_used(ledger, day), cfg.daily_limit,
                group_note(ledger), day, "missing" if token_problem(profile) else "present",
                "lists" if cfg.vp_brand in brands else "does not list", cfg.vp_brand))
        summary.update(counts=dict(Counter(display_state(r, now) for r in items)),
                       quota_used=quota_used(ledger, day))
        return EXIT_OK, summary

    return _run(profile, "status", False, out, body)


# ── publishing view (R6) ────────────────────────────────────────────────────

UPLOAD_LOG_RELPATH = os.path.join("logs", "youtube-upload.log")
UPLOAD_LOG_TAIL = 10


def plain_skip_reason(reason):
    """A skipped folder's intake reason, in words a person can act on."""
    r = reason or ""
    if r == "no youtube.md":
        return "The folder has no youtube.md file."
    if r.startswith("no ") and ".mp4" in r:
        return "No video file ending in %s." % r[3:]
    if ".mp4 files, expected one" in r:
        return "More than one matching video file (%s)." % r
    if r.startswith("no YouTube Shorts section"):
        return "youtube.md has no YouTube Shorts section."
    if r.startswith("bad Priority line"):
        return ("youtube.md has a Priority line that is not 'Priority: next' or "
                "'Priority: extra' (%s)." % r[len("bad Priority line "):].split(":")[0])
    if r.startswith("bad Date line"):
        return ("youtube.md has a Date line that is not 'Date: YYYY-MM-DD' (%s)."
                % r[len("bad Date line "):].split(":")[0])
    return "youtube.md needs fixing: %s." % r if r else "Unknown reason."


def _tail(path, n):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-n:]
    except OSError:
        return []


def publishing_view(profile, now=None):
    """Everything the dashboard's YouTube publishing panel shows, from local
    files only: no Google call, and nothing is written (intake runs as a dry
    run, so the skip reasons are intake's own). Raises :class:`YouTubeRefused`
    when the profile has no YouTube channel."""
    now = now or datetime.now(timezone.utc)
    cfg = youtube_config(profile)
    state = load_state(profile)
    ledger = load_quota(profile)
    day = quota_day(now)
    used = quota_used(ledger, day)
    items = []
    for item_id, rec in state["items"].items():
        shown = display_state(rec, now)
        iso = rec.get("publish_at")
        when = parse_instant(iso)
        items.append({
            "id": item_id, "title": display_title(rec) or "", "state": shown,
            "publish_at": iso,
            "publish_pt": _local_label(iso, PACIFIC) if when else None,
            "video_id": rec.get("video_id"),
            "thumbnail": thumbnail_label(rec),
            "error": rec.get("error"),
            # R12: a Priority line waiting for the daily run, or how a topical
            # video was placed.
            "priority": rec.get("priority") if priority_pending(rec) else None,
            "topical": (rec.get("topical") or {}).get("mode"),
            # R14: a Date line waiting for the daily run.
            "date_request": rec.get("date") if date_pending(rec) else None,
        })
    items.sort(key=lambda r: (r["publish_at"] or "~",
                              _order_key(r["id"], prefix=cfg.item_prefix)))
    counts = Counter(i["state"] for i in items)
    scheduled = [parse_instant(i["publish_at"]) for i in items
                 if i["state"] == "scheduled" and i["publish_at"]]
    scheduled = [w for w in scheduled if w]
    last = max(scheduled).astimezone(PACIFIC).date() if scheduled else None
    today = now.astimezone(PACIFIC).date()
    runway = max(0, (last - today).days) if last else 0
    lines = []
    code, summary = intake(profile, dry_run=True, now=now, out=lines.append)
    if code == EXIT_OK:
        skipped = [{"folder": f, "reason": r, "plain": plain_skip_reason(r)}
                   for f, r in summary.get("skipped", [])]
        new_folders = list(summary.get("new", []))
        intake_note = None
    else:
        skipped, new_folders = None, None
        intake_note = summary.get("refused") or "intake could not check the folders"
    left = max(0, (cfg.daily_limit - cfg.engage_reserve - used - CHANNEL_CHECK_UNITS)
               // (cfg.upload_units + cfg.thumbnail_units))
    return {
        "configured": True, "profile": profile,
        "counts": {k: counts.get(k, 0) for k in
                   ("live", "scheduled", "queued", "attempting", "failed", RETIRED)},
        "items": items,
        "held": [{"date": day, "label": label, "pt": _held_label(day, cfg)}
                 for day, label in sorted(held_dates(state).items())],
        "attention": attention_lines(state, cfg, now),
        "extra_videos": cfg.extra_videos,
        "last_scheduled": last.isoformat() if last else None,
        "runway_days": runway,
        "skipped": skipped, "new_folders": new_folders, "intake_note": intake_note,
        "quota": {"day": day, "used": used, "limit": cfg.daily_limit,
                  "upload_units": cfg.upload_units, "uploads_left": left,
                  "engage_reserve": cfg.engage_reserve,
                  "group": ledger.group if isinstance(ledger, GroupLedger) else None,
                  "members": ledger.members if isinstance(ledger, GroupLedger)
                  else [profile]},
        "log_tail": _tail(os.path.join(pm.DATA_ROOT, UPLOAD_LOG_RELPATH),
                          UPLOAD_LOG_TAIL),
    }


# ── calendar source (U1) ────────────────────────────────────────────────────

#: Calendar group per displayed state.
CALENDAR_GROUPS = {QUEUED: "queued", ATTEMPTING: "failed", FAILED: "failed",
                   "scheduled": "scheduled_youtube", "live": "sent"}
CALENDAR_LABELS = {QUEUED: "Queued", ATTEMPTING: "Upload not resolved",
                   FAILED: "Failed", "scheduled": "Scheduled on YouTube",
                   "live": "Sent"}


def calendar_items(profile, now=None):
    """One calendar item per video in the profile's YouTube state, on its
    Pacific day. Reads the state file only; no file is no items, and nothing
    is created."""
    path = state_path(profile)
    if not os.path.exists(path):
        return []
    now = now or datetime.now(timezone.utc)
    state = read_json(path, {"items": {}})
    out = []
    for day, label in sorted((state.get(HELD_FIELD) or {}).items()):
        # R14: a held day, at its normal slot's time, in the held colour.
        out.append({
            "platform": CHANNEL.id, "platform_label": CHANNEL.label,
            "key": "held:%s" % day, "state": "held", "group": "held",
            "title": 'Held for "%s"' % label,
            "preview": "Held day: no video yet", "image_url": None,
            "day": day, "due_at": None, "time_window": None,
            "time_label": None, "sort_minute": None,
            "hold_reason": 'Held for "%s"' % label, "errors": [],
        })
    for item_id, rec in (state.get("items") or {}).items():
        shown = display_state(rec, now)
        if shown == RETIRED:
            continue   # R14: never publishes, so it has no place on the calendar
        iso = rec.get("publish_at") or (rec.get("uploaded_at") if shown == "live" else None)
        when = parse_instant(iso)
        local = when.astimezone(PACIFIC) if when else None
        out.append({
            "platform": CHANNEL.id,
            "platform_label": CHANNEL.label,
            "key": item_id,
            "state": shown,
            "group": CALENDAR_GROUPS.get(shown, shown),
            "title": display_title(rec) or None,
            "preview": "%s%s" % (CALENDAR_LABELS.get(shown, shown),
                                 " - https://youtu.be/%s" % rec["video_id"]
                                 if rec.get("video_id") else ""),
            "image_url": None,
            "day": local.date().isoformat() if local else None,
            "due_at": utc_z(when) if when else None,
            "time_window": None,
            "time_label": local.strftime("%H:%M PT") if local else None,
            "sort_minute": local.hour * 60 + local.minute if local else None,
            "hold_reason": rec.get("error") if shown in (ATTEMPTING, FAILED) else None,
            "errors": [rec["error"]] if rec.get("error") else [],
        })
    return out

