"""YouTube commenting through the Data API (Y1, D-027, DEC-061).

Comments post as our channel on other creators' videos from a watch list Jeff
picks, and as replies under viewers' comments on our own Shorts. Every Google
call is in :mod:`youtube_api`; the quota ledger, token and production gate are
V1's (:mod:`youtube_channel`).

**The path, in four steps, each a function; :class:`YouTubeAdapter` wraps
them as the E1 engagement adapter (an API adapter: no selectors, no like):**

* :func:`find` lands candidates as NEW in the shared per-platform store
  (``data/<p>/youtube/posts_db.json``), keyed by videoId, or for a reply by the
  viewer's comment id. Watch-list channels' uploads playlists (1 unit a page),
  videos from the last 7 days; and our channel's comment threads
  (``allThreadsRelatedToChannelId``, 1 unit) with no reply from us.
* :func:`draft` writes each NEW one with the shared generator and the YouTube
  policy (the reply variant for replies). The input is the title, description,
  chapters and up to 20 top comments: nothing outside the API is fetched, no
  transcript. The result is GENERATED and waits in Review. Video candidates
  first pass the selection gate (D-066 Q3, ``youtube-selection.md``):
  ``videos.list`` details, a language check, then the evaluator.
* :func:`engage` posts at most one approved comment per call. ``classify`` and
  ``already_commented`` run first; ``post_and_verify`` gives one of three
  outcomes. Nothing is retried.
* :func:`discover` suggests channels (``search.list``, 100 units) and adds
  nothing; :func:`add_to_watch_list` is the separate, explicit add.

**DEC-061 pins** are the constants below and the ``*_refusal`` functions. Each
refusal says what it was and, when it is pacing, when the next comment is
allowed. **Approval** is ``post_store.is_approved``, checked on a fresh read of
the store as the last step before the insert.

**Files**, beside V1's under ``data/<p>/youtube/``: ``posts_db.json`` (the
store) and ``engage_ledger.json`` (the comments we made, the ramp start, the
next allowed time, an unresolved attempt, cached uploads playlist ids). V1's
``youtube_state.json`` is read only, for our own videos' titles; the shared
``quota_ledger.json`` is charged before every call.
"""

import logging
import os
import random
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

from . import channels
from . import engagement_adapter
from . import platform_policy
from . import platforms
from . import post_store
from . import profile_manager as pm
from . import publisher_lock
from . import youtube_api
from . import youtube_channel as yt
from . import youtube_selection
from . import youtube_series as ys

logger = logging.getLogger(__name__)

PLATFORM = platforms.YOUTUBE
PACIFIC = yt.PACIFIC

EXIT_OK = yt.EXIT_OK
EXIT_ERROR = yt.EXIT_ERROR
EXIT_REFUSED = yt.EXIT_REFUSED
EXIT_PRODUCTION_REFUSED = yt.EXIT_PRODUCTION_REFUSED

KIND_VIDEO = "video"    # a top-level comment on someone else's video
KIND_REPLY = "reply"    # a reply under a viewer's comment on our own video
#: Our own ``## Pinned comment`` text on our own video (R11, DEC-091(5)). Jeff
#: approves it like any draft; it is outside the daily cap, the gap and the
#: window, and the no-promotion rule does not apply (it is our video).
KIND_PINNED = ys.KIND_PINNED

# ── DEC-061 pins ────────────────────────────────────────────────────────────

#: Others' content, a day, flat from day 1 (DEC-086 retired the DEC-061 ramp;
#: the ledger still records ``ramp_started_at``, unused for pacing).
VIDEO_DAILY_CAP = 10
#: Replies on our own videos, a day, separately.
REPLY_DAILY_CAP = 20
#: Comments only in [08:00, 21:00) Pacific.
WINDOW_START = time(8, 0)
WINDOW_END = time(21, 0)
#: A random gap between two comments, of either kind, in minutes.
GAP_MINUTES = (15, 45)
#: At most one comment per creator (the video's channel) in this time.
CREATOR_COOLDOWN = timedelta(days=1)

#: Find: videos and threads younger than this.
LOOKBACK = timedelta(days=7)
#: Find: pages of one uploads playlist (50 a page). One, since R10 reads a
#: rotating 40 channels a run rather than every channel twice.
PLAYLIST_MAX_PAGES = 1
#: Find (R10, DEC-089): watch-list channels read a run, oldest ``last_read_at``
#: first (never-read first).
FIND_CHANNELS_PER_RUN = 40
#: Dedupe: pages of the video's threads (or the thread's replies) to search.
DEDUPE_MAX_PAGES = 3
#: Morning: replies on our own videos drafted ahead, minus those waiting (Y2-S).
MORNING_REPLY_DRAFTS = 5
#: Morning: video drafts waiting for approval (approved ones do not count,
#: DEC-089), the cap plus 2 spare (some get trashed).
MORNING_VIDEO_DRAFTS = VIDEO_DAILY_CAP + 2
#: Draft (R10): of one run's video drafts, at least this many from the collab
#: tier when that many collab creators have new videos.
COLLAB_MIN_DRAFTS = 4
#: Poster (R10): an approved video draft whose video is older than this is not
#: posted; it goes to TRASH as ``youtube_stale``.
STALE_AFTER = timedelta(days=7)

# ── watch-list growth (R10, DEC-089) ────────────────────────────────────────

#: A profile's watch list grows to ``engagement.watch_target`` (default 150),
#: and never past ``WATCH_MAX``.
WATCH_TARGET_DEFAULT = 150
WATCH_MAX = 200
#: Tiers: ``collab`` is COLLAB_MIN_SUBS..COLLAB_MAX_SUBS subscribers inclusive.
TIER_COLLAB = "collab"
TIER_REACH = "reach"
TIERS = (TIER_COLLAB, TIER_REACH)
COLLAB_MIN_SUBS = 5000
COLLAB_MAX_SUBS = 15000
#: Growth fills collab channels first until the list holds this many; reach
#: channels may then fill only ``watch_target - COLLAB_GOAL`` places.
COLLAB_GOAL = 40
#: A channel must have at least this many subscribers, and an upload this
#: recent, to be added.
GROW_MIN_SUBS = 1000
GROW_MAX_UPLOAD_AGE = timedelta(days=14)
#: Videos searched by date look back this far.
GROW_VIDEO_LOOKBACK = timedelta(days=14)
GROW_SEARCHES_PER_RUN = 3
GROW_RESULTS = 50
#: Units one run may spend, searches and lookups together.
GROW_MAX_UNITS = 320
GROW_MODE_CHANNELS = "channels"   # search.list type=channel, by relevance
GROW_MODE_VIDEOS = "videos"       # search.list type=video, by date, last 14 days
#: D-066 Q3.1: growth's searches ask Google for English-relevant results.
GROW_RELEVANCE_LANGUAGE = "en"
SOURCE_MANUAL = "manual"
SOURCE_GROWTH = "growth:"

#: Draft: top comments given to the generator as context.
TOP_COMMENTS = 20
TOP_COMMENT_CHARS = 300

SEARCH_UNITS = 100
LIST_UNITS = 1

# ── outcomes ────────────────────────────────────────────────────────────────

POSTED_VISIBLE = "posted_visible"   # created, and in the public listing
POSTED_HELD = "posted_held"         # created (we have its id), not publicly listed
FAILED = "failed"                   # not created, or nobody can tell
ALREADY = "already_commented"       # dedupe found our comment; nothing inserted
OUTCOMES = (POSTED_VISIBLE, POSTED_HELD, FAILED)

#: TRASH reasons this module sets. Neither is an auto reason, so a re-find
#: never brings the record back; a person can restore it.
REASON_POST_FAILED = "youtube_post_failed"
REASON_AMBIGUOUS = "youtube_ambiguous"
REASON_COMMENTS_DISABLED = "youtube_comments_disabled"
#: A video with nothing to react to once sponsor text is stripped (DEC-080).
REASON_NO_CONTENT = "youtube_no_content"
#: An approved video draft whose video is over ``STALE_AFTER`` old (R10).
REASON_STALE = "youtube_stale"
#: A video the selection gate skipped (D-066 Q3): non-English before any
#: OpenAI call, or the evaluator's skip, low scores, empty hook or error. The
#: record keeps ``skip_reason``. Computed, but like ``REASON_NO_CONTENT`` it is
#: not an auto reason: find never re-adds a known key, and a person can restore.
REASON_YOUTUBE_GATE = "youtube_gate"

# Refusals.
REFUSE_WINDOW = "outside_window"
REFUSE_GAP = "gap"
REFUSE_CAP = "daily_cap"
REFUSE_REPLY_CAP = "reply_daily_cap"
REFUSE_CREATOR = "creator_1_day"
REFUSE_ITEM = "already_commented_on_item"
REFUSE_PROMOTION = "promotion"
REFUSE_ATTEMPT = "unresolved_attempt"

ENGAGEMENT_KEY = "engagement"
ENGAGEMENT_KEYS = {"channel_name", "channel_handle", "watch_list", "auto_run",
                   "register", "discover_queries", "watch_target", "removed_channels"}
WATCH_KEYS = {"channel_id", "title", "subscribers", "added_at",
              "tier", "source", "last_upload_at"}
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")

LEDGER_NAME = "engage_ledger.json"


class EngageRefused(yt.YouTubeRefused):
    """A check failed before anything was sent."""


def tier_for(subscribers):
    """``collab`` for 5,000 to 15,000 subscribers inclusive, else ``reach``. A
    hidden count (None) is ``reach``."""
    if isinstance(subscribers, bool) or not isinstance(subscribers, int):
        return TIER_REACH
    return TIER_COLLAB if COLLAB_MIN_SUBS <= subscribers <= COLLAB_MAX_SUBS \
        else TIER_REACH


def entry_tier(entry):
    """A watch-list entry's tier: the stored one, or computed from its
    subscribers when the entry predates tiers."""
    stored = (entry or {}).get("tier")
    return stored if stored in TIERS else tier_for((entry or {}).get("subscribers"))


# ── config ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class EngageConfig:
    profile: str
    channel_id: str          # ours, from the V1 overlay
    channel_name: str        # for the no-promotion validator
    channel_handle: str
    watch_list: tuple        # ({channel_id, title, subscribers, added_at}, ...)
    daily_limit: int
    comment_units: int
    auto_run: bool = False   # scheduled runs allowed (DEC-076); approval is still per item
    register: str = platform_policy.DEFAULT_REGISTER   # the YouTube voice (DEC-077)
    discover_queries: tuple = ()      # growth's search phrases (strategist-owned)
    watch_target: int = WATCH_TARGET_DEFAULT
    removed_channels: tuple = ()      # growth never re-adds these


def _raw_engagement(cfg, profile):
    section = (cfg or {}).get("scheduled_posting")
    overlays = section.get("platforms") if isinstance(section, dict) else None
    overlay = overlays.get(PLATFORM) if isinstance(overlays, dict) else None
    raw = overlay.get(ENGAGEMENT_KEY) if isinstance(overlay, dict) else None
    return raw


def parse_engagement(raw, where="scheduled_posting.platforms.youtube.engagement"):
    """Validate an ``engagement`` block. Unknown keys refuse, as V1's do."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise EngageRefused("%s must be an object" % where)
    unknown = sorted(set(raw) - ENGAGEMENT_KEYS)
    if unknown:
        raise EngageRefused("%s has unknown keys: %s" % (where, ", ".join(unknown)))
    for key in ("channel_name", "channel_handle"):
        if key in raw and not isinstance(raw[key], str):
            raise EngageRefused("%s.%s must be text" % (where, key))
    if "auto_run" in raw and not isinstance(raw["auto_run"], bool):
        raise EngageRefused("%s.auto_run must be true or false, not %r"
                            % (where, raw["auto_run"]))
    if "register" in raw:
        known = platform_policy.register_names(PLATFORM)
        if not isinstance(raw["register"], str) or raw["register"] not in known:
            raise EngageRefused("%s.register is %r; known registers: %s"
                                % (where, raw["register"], ", ".join(known)))
    queries = raw.get("discover_queries", [])
    if not isinstance(queries, list) or not all(
            isinstance(q, str) and q.strip() for q in queries):
        raise EngageRefused("%s.discover_queries must be a list of search phrases"
                            % where)
    if "watch_target" in raw:
        wt = raw["watch_target"]
        if isinstance(wt, bool) or not isinstance(wt, int) or not 1 <= wt <= WATCH_MAX:
            raise EngageRefused("%s.watch_target must be a whole number from 1 to %d, "
                                "not %r" % (where, WATCH_MAX, wt))
    removed = raw.get("removed_channels", [])
    if not isinstance(removed, list) or not all(
            isinstance(c, str) and CHANNEL_ID_RE.match(c) for c in removed):
        raise EngageRefused("%s.removed_channels must be a list of channel ids" % where)
    watch = raw.get("watch_list", [])
    if not isinstance(watch, list):
        raise EngageRefused("%s.watch_list must be a list" % where)
    if len(watch) > WATCH_MAX:
        raise EngageRefused("%s.watch_list has %d channels; the limit is %d"
                            % (where, len(watch), WATCH_MAX))
    seen = set()
    for i, entry in enumerate(watch):
        if not isinstance(entry, dict):
            raise EngageRefused("%s.watch_list[%d] must be an object" % (where, i))
        bad = sorted(set(entry) - WATCH_KEYS)
        if bad:
            raise EngageRefused("%s.watch_list[%d] has unknown keys: %s"
                                % (where, i, ", ".join(bad)))
        cid = entry.get("channel_id")
        if not isinstance(cid, str) or not CHANNEL_ID_RE.match(cid):
            raise EngageRefused("%s.watch_list[%d].channel_id is not a channel id: %r"
                                % (where, i, cid))
        if cid in seen:
            raise EngageRefused("%s.watch_list lists %s twice" % (where, cid))
        seen.add(cid)
        if "tier" in entry and entry["tier"] not in TIERS:
            raise EngageRefused("%s.watch_list[%d].tier must be %s, not %r"
                                % (where, i, " or ".join(TIERS), entry["tier"]))
        for key in ("source", "last_upload_at"):
            if key in entry and entry[key] is not None and not isinstance(entry[key], str):
                raise EngageRefused("%s.watch_list[%d].%s must be text"
                                    % (where, i, key))
    return raw


def engage_config(profile, profile_cfg=None) -> EngageConfig:
    """V1's ``youtube_config`` (which refuses a missing or unknown key) plus
    its ``engagement`` block."""
    cfg = profile_cfg if profile_cfg is not None else pm.get_profile_config(profile)
    base = yt.youtube_config(profile, cfg)
    raw = parse_engagement(_raw_engagement(cfg, profile))
    return EngageConfig(
        profile=profile, channel_id=base.channel_id,
        channel_name=(raw.get("channel_name") or "").strip(),
        channel_handle=(raw.get("channel_handle") or "").strip(),
        watch_list=tuple(dict(e) for e in raw.get("watch_list", [])),
        daily_limit=base.daily_limit, comment_units=base.comment_units,
        auto_run=raw.get("auto_run", False),
        register=raw.get("register", platform_policy.DEFAULT_REGISTER),
        discover_queries=tuple(q.strip() for q in raw.get("discover_queries", [])),
        watch_target=min(raw.get("watch_target", WATCH_TARGET_DEFAULT), WATCH_MAX),
        removed_channels=tuple(raw.get("removed_channels", [])))


def _edit_engagement(profile, mutate):
    """Apply ``mutate(engagement_dict)`` to the profile's stored config and
    write it. The V1 overlay must already be in the stored file."""
    if profile not in pm.load_profiles()["profiles"]:
        raise EngageRefused("no profile %r is registered" % profile)
    stored = pm.read_stored_config(profile)
    overlay = (((stored.get("scheduled_posting") or {}).get("platforms") or {})
               .get(PLATFORM))
    if not isinstance(overlay, dict):
        raise EngageRefused("profile %r has no scheduled_posting.platforms.%s in "
                            "its config file" % (profile, PLATFORM))
    eng = overlay.get(ENGAGEMENT_KEY)
    if eng is None:
        eng = overlay[ENGAGEMENT_KEY] = {}
    parse_engagement(eng)
    result = mutate(eng)
    parse_engagement(eng)
    pm.save_profile_config(profile, stored)
    return result


def add_to_watch_list(profile, channel_id, title="", subscribers=None, now=None,
                      source=SOURCE_MANUAL, last_upload_at=None):
    """Add one channel by hand (``source`` ``manual``). Discover never calls
    this. An explicit add also lifts a removal: the channel leaves
    ``removed_channels``. Returns True when it was added, False when it was
    already listed or the list is at ``WATCH_MAX``."""
    now = now or datetime.now(timezone.utc)
    if not isinstance(channel_id, str) or not CHANNEL_ID_RE.match(channel_id):
        raise EngageRefused("not a channel id: %r" % (channel_id,))
    if subscribers is not None and (isinstance(subscribers, bool)
                                    or not isinstance(subscribers, int)):
        raise EngageRefused("subscribers must be a whole number or empty")

    def mutate(eng):
        watch = eng.setdefault("watch_list", [])
        if any(e.get("channel_id") == channel_id for e in watch):
            return False
        if len(watch) >= WATCH_MAX:
            raise EngageRefused("the watch list is at its limit of %d channels"
                                % WATCH_MAX)
        eng["removed_channels"] = [c for c in eng.get("removed_channels", [])
                                   if c != channel_id]
        entry = {"channel_id": channel_id, "title": str(title or "")[:200],
                 "subscribers": subscribers, "added_at": yt.utc_z(now),
                 "tier": tier_for(subscribers), "source": source}
        if last_upload_at:
            entry["last_upload_at"] = last_upload_at
        watch.append(entry)
        return True
    return _edit_engagement(profile, mutate)


def remove_from_watch_list(profile, channel_id):
    """Remove one channel, and record it in ``removed_channels`` so growth
    never brings it back. Returns True when it was listed."""
    def mutate(eng):
        watch = eng.get("watch_list") or []
        kept = [e for e in watch if e.get("channel_id") != channel_id]
        eng["watch_list"] = kept
        removed = eng.setdefault("removed_channels", [])
        if (isinstance(channel_id, str) and CHANNEL_ID_RE.match(channel_id)
                and channel_id not in removed):
            removed.append(channel_id)
        return len(kept) != len(watch)
    return _edit_engagement(profile, mutate)


# ── files ───────────────────────────────────────────────────────────────────

def ledger_path(profile):
    return os.path.join(yt.channel_dir(profile), LEDGER_NAME)


def empty_ledger():
    return {"version": 1, "ramp_started_at": None, "next_allowed_at": None,
            "attempting": None, "uploads_playlists": {}, "comments": [],
            "last_read_at": {}, "growth": {"next_query": 0, "uses": {}}}


def load_ledger(profile):
    led = yt.read_json(ledger_path(profile), empty_ledger())
    for key, default in empty_ledger().items():
        led.setdefault(key, default)
    if not isinstance(led["comments"], list):
        raise EngageRefused("%s has no comments list" % ledger_path(profile))
    return led


def save_ledger(profile, ledger):
    yt.write_json_atomic(ledger_path(profile), ledger)


def load_store(profile):
    """The shared per-platform store, ``data/<p>/youtube/posts_db.json``. No
    LinkedIn reconcile runs on it (``load_synced_store`` injects none)."""
    return post_store.load_synced_store(profile, platform=PLATFORM)


def _parse(iso):
    return yt.parse_instant(iso) if iso else None


def _pt(dt):
    return dt.astimezone(PACIFIC)


def _pt_label(dt):
    return _pt(dt).strftime("%Y-%m-%d %H:%M PT") if dt else "-"


def _pt_at(day, t):
    return datetime.combine(day, t, tzinfo=PACIFIC).astimezone(timezone.utc)


# ── pacing (DEC-061) ────────────────────────────────────────────────────────

def daily_cap(ledger, kind, now):
    if kind == KIND_REPLY:
        return REPLY_DAILY_CAP
    return VIDEO_DAILY_CAP


def _live(ledger):
    """Ledger entries that may be a comment on YouTube: created, or unknown."""
    return [c for c in ledger["comments"] if c.get("live")]


def used_today(ledger, kind, now):
    today = _pt(now).date()
    return sum(1 for c in _live(ledger)
               if c.get("kind") == kind and _pt(_parse(c["at"])).date() == today)


def next_window_open(now):
    local = _pt(now)
    if local.time() < WINDOW_START:
        return _pt_at(local.date(), WINDOW_START)
    return _pt_at(local.date() + timedelta(days=1), WINDOW_START)


def window_refusal(now):
    """``(reason, next_allowed)`` outside 08:00-21:00 Pacific, else None."""
    t = _pt(now).time()
    if WINDOW_START <= t < WINDOW_END:
        return None
    nxt = next_window_open(now)
    return ("%s: comments only 08:00-21:00 Pacific; it is %s"
            % (REFUSE_WINDOW, _pt_label(now)), nxt)


def gap_refusal(ledger, now):
    nxt = _parse(ledger.get("next_allowed_at"))
    if nxt and now < nxt:
        return ("%s: the random gap after the last comment runs to %s"
                % (REFUSE_GAP, _pt_label(nxt)), nxt)
    return None


def cap_refusal(ledger, kind, now):
    cap = daily_cap(ledger, kind, now)
    used = used_today(ledger, kind, now)
    if used < cap:
        return None
    nxt = _pt_at(_pt(now).date() + timedelta(days=1), WINDOW_START)
    if kind == KIND_REPLY:
        return ("%s: %d of %d replies on our own videos today"
                % (REFUSE_REPLY_CAP, used, cap), nxt)
    return ("%s: %d of %d comments on others' videos today"
            % (REFUSE_CAP, used, cap), nxt)


def creator_refusal(ledger, creator, now):
    """One comment per creator per day, on others' content."""
    if not creator:
        return None
    last = None
    for c in _live(ledger):
        if c.get("kind") == KIND_VIDEO and c.get("creator") == creator:
            at = _parse(c["at"])
            last = at if last is None or at > last else last
    if last is not None and now < last + CREATOR_COOLDOWN:
        nxt = last + CREATOR_COOLDOWN
        return ("%s: we commented on channel %s at %s; next allowed %s"
                % (REFUSE_CREATOR, creator, _pt_label(last), _pt_label(nxt)), nxt)
    return None


def item_refusal(ledger, rec):
    """One comment per item: per video, or per viewer comment for a reply."""
    yd = rec.get("youtube") or {}
    for c in ledger["comments"]:
        if not (c.get("live") or c.get("outcome") == ALREADY):
            continue
        if c.get("key") == rec.get("key") or (
                yd.get("kind") == KIND_VIDEO and c.get("kind") == KIND_VIDEO
                and yd.get("video_id") and c.get("video_id") == yd.get("video_id")):
            return ("%s: %s already has our comment (%s)"
                    % (REFUSE_ITEM, rec.get("key"), c.get("outcome")), None)
    if rec.get("status") == post_store.COMMENTED:
        return ("%s: %s is COMMENTED" % (REFUSE_ITEM, rec.get("key")), None)
    return None


def record_refusals(ledger, rec, now):
    """Every per-record pacing refusal, ``[(reason, next_allowed or None)]``."""
    yd = rec.get("youtube") or {}
    kind = yd.get("kind")
    if kind == KIND_PINNED:
        r = item_refusal(ledger, rec)
        return [r] if r else []
    out = []
    for r in (cap_refusal(ledger, kind, now),
              creator_refusal(ledger, yd.get("channel_id"), now) if kind == KIND_VIDEO
              else None,
              item_refusal(ledger, rec)):
        if r:
            out.append(r)
    return out


def draw_gap(rng):
    return timedelta(minutes=rng.uniform(*GAP_MINUTES))


# ── review flags (D-036): shown on the Review card, never block anything ────

FLAG_UNFILLED_SLOT = "unfilled slot"
FLAG_SAME_OPENING = "same opening as %s"


def opening_key(text):
    """The first two words, lowercased with punctuation stripped, or None when
    the text has fewer than two words."""
    words = [w for w in (re.sub(r"[^\w]", "", t) for t in str(text or "").lower().split()) if w]
    return " ".join(words[:2]) if len(words) >= 2 else None


def review_flags(text, key, store):
    """Reasons a human should look at this draft twice, as a list of strings.

    ``unfilled slot``: the text still holds ``[`` or ``]`` (a register slot the
    model left as written). ``same opening as <key>``: its first two words
    match another GENERATED draft in this store. Flags are advisory: they
    never change the text and never block approval or posting."""
    flags = []
    if "[" in str(text or "") or "]" in str(text or ""):
        flags.append(FLAG_UNFILLED_SLOT)
    mine = opening_key(text)
    if mine:
        for other in store.by_status(post_store.GENERATED):
            if other.get("key") != key and opening_key(other.get("comment")) == mine:
                flags.append(FLAG_SAME_OPENING % other["key"])
    return flags


# ── the no-promotion validator (DEC-061(3)) ─────────────────────────────────

LINK_RE = re.compile(
    r"(https?://|www\.|youtu\.be|\b[a-z0-9-]+\.(com|net|org|io|ai|co|dev|ly|gg|tv|"
    r"me|app|xyz|link|to)\b)", re.IGNORECASE)
MENTION_RE = re.compile(r"(?<![\w])@[\w.-]+")
HASHTAG_RE = re.compile(r"(?<![\w&])#[^\s#]+")
#: A call to subscribe in any tense. "subscription" (an API plan) is not one.
SUBSCRIBE_RE = re.compile(r"\bsubscrib(e|ed|es|ing|ers?)\b", re.IGNORECASE)


def promotion_refusals(text, cfg, register):
    """Every reason ``text`` promotes something, or ``[]``.

    Links, @-mentions, hashtags, "subscribe", our channel's name or handle,
    and the register's banned openers. No channel name and handle in config is
    itself a refusal: the check cannot be done.
    """
    text = text or ""
    low = text.lower()
    out = []
    if LINK_RE.search(text):
        out.append("link")
    if MENTION_RE.search(text):
        out.append("@-mention")
    if HASHTAG_RE.search(text):
        out.append("hashtag")
    if SUBSCRIBE_RE.search(text):
        out.append("subscribe")
    name = (cfg.channel_name or "").strip().lower()
    handle = (cfg.channel_handle or "").strip().lstrip("@").lower()
    if not name or not handle:
        out.append("config: engagement.channel_name and channel_handle must be set")
    else:
        if name in low:
            out.append("our channel name")
        if handle in low:
            out.append("our channel handle")
    opening = low.lstrip().lstrip("\"'").lstrip()
    for opener in register.banned_openers:
        if opening.startswith(opener.lower()):
            out.append("banned opener %r" % opener)
            break
    return out


def register_for(rec, cfg):
    """The register a draft is written and checked in: the profile's named
    register (``cfg.register``), the reply variant for a reply."""
    variant = platform_policy.REPLY if (rec.get("youtube") or {}).get("kind") == KIND_REPLY else None
    return platform_policy.policy_for(PLATFORM, variant, cfg.register).register


def promotion_refusal(rec, cfg):
    """``"promotion: ..."`` for a draft that may not go out, else None. A
    pinned comment is on our own video, so the rule does not apply."""
    if (rec.get("youtube") or {}).get("kind") == KIND_PINNED:
        return None
    reasons = promotion_refusals(rec.get("comment"), cfg, register_for(rec, cfg))
    return "%s: %s" % (REFUSE_PROMOTION, ", ".join(reasons)) if reasons else None


def approve_refusal(profile, rec, text):
    """What the Review panel's approve must refuse for a YouTube draft: the
    validator, on the exact text being approved. None when it may be approved."""
    try:
        cfg = engage_config(profile)
    except yt.YouTubeRefused as exc:
        return "config: %s" % exc
    probe = dict(rec or {})
    if text is not None and text.strip():
        probe["comment"] = text
    return promotion_refusal(probe, cfg)


# ── command runner ──────────────────────────────────────────────────────────

def scheduled_refusal(profile, cfg):
    """The ``--scheduled`` gate (DEC-076): a run from a Windows task goes
    ahead only when the profile's engagement config says ``auto_run: true``.
    Absent or false denies. None when it may run."""
    if cfg.auto_run is True:
        return None
    return "scheduled runs are off for %s (engagement.auto_run is not true)" % profile


def _run(profile, name, dry_run, out, body, scheduled=False):
    """Config, the production gate, the ``--scheduled`` gate, then
    ``body(ctx)`` under the channel's publisher lock (shared with V1's
    uploads, which write the same quota ledger). Returns
    ``(exit_code, summary)``."""
    tag = "youtube-%s %s%s" % (name, profile, " [dry-run]" if dry_run else "")
    summary = {"profile": profile, "command": name, "dry_run": dry_run, "lines": []}

    def emit(line):
        summary["lines"].append(line)
        out(line)

    def refuse(code, msg):
        line = "%s: REFUSED: %s" % (tag, msg)
        logger.warning(line)
        emit(line)
        summary["refused"] = msg
        return code, summary

    if yt.CHANNEL.publisher != channels.YOUTUBE_API:
        return refuse(EXIT_REFUSED, "the youtube channel is not declared as "
                      "published through the YouTube API")
    try:
        cfg = engage_config(profile)
        pm.check_declared_production(
            cfg.channel_id, "comment as YouTube channel %s" % cfg.channel_id,
            allow_production=False)
    except yt.YouTubeRefused as exc:
        return refuse(EXIT_REFUSED, str(exc))
    except pm.ProductionAccessRefused as exc:
        return refuse(EXIT_PRODUCTION_REFUSED, str(exc))
    if scheduled:
        # Before the lock and before any file or network: nothing is spent.
        why = scheduled_refusal(profile, cfg)
        if why:
            return refuse(EXIT_REFUSED, why)
    ctx = _Ctx(profile=profile, cfg=cfg, dry_run=dry_run, tag=tag, emit=emit,
               refuse=refuse, summary=summary)
    try:
        with publisher_lock.channel_lock(yt.state_path(profile), tag):
            return body(ctx)
    except publisher_lock.PublisherBusy as exc:
        return refuse(EXIT_REFUSED, str(exc))
    except yt.YouTubeRefused as exc:
        return refuse(EXIT_REFUSED, str(exc))


@dataclass
class _Ctx:
    profile: str
    cfg: EngageConfig
    dry_run: bool
    tag: str
    emit: object
    refuse: object
    summary: dict


#: The operations that hit a comment endpoint, which needs youtube.force-ssl.
COMMENT_OPS = ("commentThreads.", "comments.")


class _Google:
    """One run's Google session: the service, built once, and every call
    charged to the quota ledger and the paid-call ledger BEFORE it is made."""

    def __init__(self, ctx, api, now):
        self.ctx = ctx
        self.api = api
        self.now = now
        self.quota = yt.load_quota(ctx.profile)
        #: Units this run charged. Not a ledger delta: another profile of the
        #: same quota group may spend between two reads.
        self.charged = 0
        self._service = None

    def units_left(self):
        return self.ctx.cfg.daily_limit - yt.quota_used(self.quota, yt.quota_day(self.now))

    def spend(self, units, op, item=None):
        reason = yt.quota_refusal(self.quota, yt.quota_day(self.now), units,
                                  self.ctx.cfg.daily_limit)
        if reason:
            raise EngageRefused(reason + "; %s was not called" % op)
        try:
            yt.charge(self.ctx.profile, self.quota, self.now, units, op, item,
                      limit=self.ctx.cfg.daily_limit)
        except yt.YouTubeRefused as exc:
            raise EngageRefused("%s; %s was not called" % (exc, op))
        self.charged += units
        yt.log_paid_call("%s%s, %d quota units" % (op, " " + item if item else "", units),
                         now=self.now)

    def service(self):
        if self._service is None:
            problem = yt.token_problem(self.ctx.profile)
            if problem:
                raise EngageRefused(problem)
            creds = self.api.credentials_from_token(
                yt.read_json(yt.token_path(self.ctx.profile), {}))
            yt.log_paid_call("oauth2 token refresh (%s)" % self.ctx.profile, now=self.now)
            self.api.refresh(creds)
            self._service = self.api.build_service(creds)
        return self._service

    def check_identity(self):
        """The token must answer for the configured channel before we write."""
        service = self.service()
        self.spend(yt.CHANNEL_CHECK_UNITS, "channels.list mine")
        found = self.api.my_channel_id(service)
        if found != self.ctx.cfg.channel_id:
            raise EngageRefused("the token answers for channel %s, not the "
                                "configured %s; nothing was posted"
                                % (found, self.ctx.cfg.channel_id))

    def call(self, units, op, item, fn, *args, **kwargs):
        if op.startswith(COMMENT_OPS):
            # Backstop: each comment path checks first; nothing reaches a
            # comment endpoint, or spends a unit on one, without force-ssl.
            problem = yt.comment_scope_problem(self.ctx.profile)
            if problem:
                raise EngageRefused(problem)
        service = self.service()
        self.spend(units, op, item)
        return fn(service, *args, **kwargs)


# ── youtube-discover ────────────────────────────────────────────────────────

def discover(profile, query, dry_run=False, now=None, api=None, out=print):
    """Suggest channels for ``query``. **Adds nothing**: the watch list is
    only changed by :func:`add_to_watch_list`. ``search.list`` (100 units) and
    one ``channels.list`` (1 unit) for titles and subscriber counts."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api
    query = (query or "").strip()

    def body(ctx):
        if not query:
            return ctx.refuse(EXIT_REFUSED, "--query is required")
        listed = {e["channel_id"] for e in ctx.cfg.watch_list}
        g = _Google(ctx, api, now)
        need = SEARCH_UNITS + LIST_UNITS
        if dry_run:
            ctx.emit("%s: would call search.list (q=%r, %d units) and channels.list "
                     "(%d unit); %d units left today; adds nothing"
                     % (ctx.tag, query, SEARCH_UNITS, LIST_UNITS, g.units_left()))
            ctx.summary["suggestions"] = []
            return EXIT_OK, ctx.summary
        if g.units_left() < need:
            return ctx.refuse(EXIT_REFUSED, "quota: %d units left today, discover "
                              "needs %d" % (g.units_left(), need))
        try:
            found = g.call(SEARCH_UNITS, "search.list", "q=%s" % query,
                           api.search_channels, query)
            ids = [f["channel_id"] for f in found]
            info = g.call(LIST_UNITS, "channels.list", None, api.channels_info,
                          ids) if ids else {}
        except youtube_api.YouTubeApiError as exc:
            ctx.emit("%s: STOP: %s" % (ctx.tag, exc))
            ctx.summary["error"] = str(exc)
            return EXIT_ERROR, ctx.summary
        suggestions = []
        for f in found:
            i = info.get(f["channel_id"]) or {}
            if f["channel_id"] == ctx.cfg.channel_id:
                continue
            suggestions.append({"channel_id": f["channel_id"],
                                "title": i.get("title") or f["title"],
                                "subscribers": i.get("subscribers"),
                                "description": (f.get("description") or "")[:200],
                                "on_watch_list": f["channel_id"] in listed})
        for s in suggestions:
            ctx.emit("  %s  %-40s %s subscribers%s" % (
                s["channel_id"], s["title"][:40],
                "hidden" if s["subscribers"] is None else s["subscribers"],
                "  (on the watch list)" if s["on_watch_list"] else ""))
        ctx.emit("%s: %d suggestion(s); nothing was added. Add one with "
                 "youtube-watch --profile %s --add CHANNEL_ID, or in the dashboard"
                 % (ctx.tag, len(suggestions), profile))
        ctx.summary["suggestions"] = suggestions
        return EXIT_OK, ctx.summary

    return _run(profile, "discover", dry_run, out, body)


# ── youtube-grow (R10, DEC-089) ─────────────────────────────────────────────

class _GrowStop(Exception):
    """Growth stops cleanly: the unit budget or the day's quota would be passed."""


def _chunks(items, size=50):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def growth_mode(growth, query):
    """The search mode for ``query``'s next use: relevance channels, then
    videos by date, alternating each time the query is used."""
    uses = (growth or {}).get("uses") or {}
    return GROW_MODE_CHANNELS if int(uses.get(query, 0)) % 2 == 0 else GROW_MODE_VIDEOS


def _tier_counts(watch):
    collab = sum(1 for e in watch if entry_tier(e) == TIER_COLLAB)
    return collab, len(watch) - collab


def grow_watch_list(profile, dry_run=False, max_units=None, now=None, api=None,
                    out=print):
    """Add channels to the watch list until it holds ``watch_target`` (default
    150, never over ``WATCH_MAX``). No call is made when the list is full or the
    profile has no ``discover_queries``.

    Each run takes the next queries in order (at most ``GROW_SEARCHES_PER_RUN``;
    the place is ``growth.next_query`` in the engage ledger), alternating a
    relevance search for channels with a by-date search for videos from the last
    14 days (which is what surfaces small channels). A channel is added only if
    it is not ours, not listed, not in ``removed_channels``, has at least 1,000
    subscribers, was uploaded to in the last 14 days and is not made for kids.
    Collab-tier candidates come first while the list holds under 40 of them; a
    reach candidate is added only while reach channels number under
    ``watch_target - 40``.

    A run spends at most ``max_units`` (default and ceiling ``GROW_MAX_UNITS``).
    Before every call it checks that budget and the day's quota, and stops
    cleanly when either would be passed; every call is charged first, as in
    :func:`discover`."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api
    budget = GROW_MAX_UNITS if max_units is None else max(0, min(int(max_units),
                                                                   GROW_MAX_UNITS))

    def body(ctx):
        cfg = ctx.cfg
        queries = list(cfg.discover_queries)
        target = min(cfg.watch_target, WATCH_MAX)
        watch = list(cfg.watch_list)
        ctx.summary.update(added=[], spent=0, searches=0, stopped=None)
        if not queries:
            ctx.emit("%s: no discover_queries in this profile's engagement config; "
                     "nothing to do, no call made" % ctx.tag)
            return EXIT_OK, ctx.summary
        if len(watch) >= target:
            ctx.emit("%s: the watch list holds %d of %d channels; nothing to do, no "
                     "call made" % (ctx.tag, len(watch), target))
            return EXIT_OK, ctx.summary
        ledger = load_ledger(profile)
        growth = ledger.setdefault("growth", {})
        growth.setdefault("next_query", 0)
        uses = growth.setdefault("uses", {})
        g = _Google(ctx, api, now)
        if dry_run:
            idx = int(growth["next_query"]) % len(queries)
            plan = []
            for k in range(min(GROW_SEARCHES_PER_RUN, len(queries))):
                q = queries[(idx + k) % len(queries)]
                plan.append("%r (%s)" % (q, growth_mode(growth, q)))
            ctx.emit("%s: would run up to %d search(es), %s; each is %d units, then "
                     "channels.list (%d unit a batch of 50) and playlistItems (%d unit "
                     "a candidate); at most %d units this run; %d units left today; "
                     "list %d of %d; no Google call was made"
                     % (ctx.tag, GROW_SEARCHES_PER_RUN, ", ".join(plan), SEARCH_UNITS,
                        LIST_UNITS, LIST_UNITS, budget, g.units_left(), len(watch),
                        target))
            return EXIT_OK, ctx.summary

        spent = 0
        collab_n, reach_n = _tier_counts(watch)
        listed = {e["channel_id"] for e in watch}
        removed = set(cfg.removed_channels)
        cached = ledger.setdefault("uploads_playlists", {})
        pending, added = [], []
        rejected = {}
        searches = 0
        stopped = None
        error = None

        def reject(why):
            rejected[why] = rejected.get(why, 0) + 1

        def call(units, op, item, fn, *args, **kwargs):
            nonlocal spent
            if spent + units > budget:
                raise _GrowStop("the %d-unit budget for this run" % budget)
            if g.units_left() < units:
                raise _GrowStop("the day's quota (%d units left, %s needs %d)"
                                % (g.units_left(), op, units))
            before = g.charged
            try:
                return g.call(units, op, item, fn, *args, **kwargs)
            finally:
                spent += g.charged - before

        def flush():
            if not pending:
                return
            entries = list(pending)
            pending.clear()

            def mutate(eng):
                have = {e.get("channel_id") for e in eng.setdefault("watch_list", [])}
                for entry in entries:
                    if entry["channel_id"] not in have and len(eng["watch_list"]) < WATCH_MAX:
                        eng["watch_list"].append(entry)
            _edit_engagement(profile, mutate)

        try:
            for _ in range(GROW_SEARCHES_PER_RUN):
                if len(watch) + len(added) >= target:
                    break
                idx = int(growth["next_query"]) % len(queries)
                query = queries[idx]
                mode = growth_mode(growth, query)
                if mode == GROW_MODE_CHANNELS:
                    found = call(SEARCH_UNITS, "search.list", "q=%s" % query,
                                 api.search_channels, query, max_results=GROW_RESULTS,
                                 relevance_language=GROW_RELEVANCE_LANGUAGE)
                else:
                    found = call(SEARCH_UNITS, "search.list", "q=%s videos" % query,
                                 api.search_recent_video_channels, query,
                                 yt.utc_z(now - GROW_VIDEO_LOOKBACK),
                                 max_results=GROW_RESULTS,
                                 relevance_language=GROW_RELEVANCE_LANGUAGE)
                # The search was made (and charged): the cursor moves on.
                growth["next_query"] = (idx + 1) % len(queries)
                uses[query] = int(uses.get(query, 0)) + 1
                save_ledger(profile, ledger)
                searches += 1
                cands, seen = [], set()
                for f in found:
                    cid = f.get("channel_id")
                    if not cid or cid in seen:
                        continue
                    seen.add(cid)
                    if cid == cfg.channel_id:
                        reject("our own channel")
                    elif cid in listed:
                        reject("already listed")
                    elif cid in removed:
                        reject("removed by Jeff")
                    else:
                        cands.append(f)
                info = {}
                for batch in _chunks([f["channel_id"] for f in cands]):
                    info.update(call(LIST_UNITS, "channels.list growth", None,
                                     api.channels_info, batch) or {})
                passed = []
                for f in cands:
                    i = info.get(f["channel_id"]) or {}
                    subs = i.get("subscribers")
                    if subs is None or subs < GROW_MIN_SUBS:
                        reject("under %d subscribers or hidden" % GROW_MIN_SUBS)
                    elif i.get("made_for_kids") is True:
                        reject("made for kids")
                    elif not i.get("uploads_playlist"):
                        reject("no uploads playlist")
                    else:
                        passed.append({"channel_id": f["channel_id"],
                                       "title": i.get("title") or f.get("title") or "",
                                       "subscribers": subs, "tier": tier_for(subs),
                                       "playlist": i["uploads_playlist"]})
                if collab_n < COLLAB_GOAL:
                    passed.sort(key=lambda c: c["tier"] != TIER_COLLAB)   # stable
                for c in passed:
                    if len(watch) + len(added) >= target:
                        break
                    if c["tier"] == TIER_REACH and reach_n >= target - COLLAB_GOAL:
                        reject("reach ceiling")
                        continue
                    items, _t = call(LIST_UNITS, "playlistItems.list", c["channel_id"],
                                     api.playlist_page, c["playlist"], None)
                    newest = None
                    for v in items:
                        try:
                            when = _parse(v.get("published_at"))
                        except ValueError:
                            when = None
                        if when is not None and (newest is None or when > newest):
                            newest = when
                    if newest is None or now - newest > GROW_MAX_UPLOAD_AGE:
                        reject("no upload in the last %d days"
                               % GROW_MAX_UPLOAD_AGE.days)
                        continue
                    entry = {"channel_id": c["channel_id"], "title": c["title"][:200],
                             "subscribers": c["subscribers"], "added_at": yt.utc_z(now),
                             "tier": c["tier"], "source": SOURCE_GROWTH + query,
                             "last_upload_at": yt.utc_z(newest)}
                    pending.append(entry)
                    added.append(entry)
                    listed.add(c["channel_id"])
                    cached[c["channel_id"]] = c["playlist"]
                    if c["tier"] == TIER_COLLAB:
                        collab_n += 1
                    else:
                        reach_n += 1
                    ctx.emit("  ADDED: %s  %s subscribers  %s  via %r"
                             % (c["title"][:60], c["subscribers"], c["tier"], query))
                flush()
        except _GrowStop as stop:
            stopped = str(stop)
        except youtube_api.YouTubeApiError as exc:
            error = str(exc)
        except EngageRefused as exc:
            error = str(exc)
            ctx.summary["refused"] = error
        finally:
            flush()
            save_ledger(profile, ledger)
        ctx.summary.update(added=[e["channel_id"] for e in added], spent=spent,
                           searches=searches, stopped=stopped, rejected=rejected)
        if rejected:
            ctx.emit("%s: not added: %s" % (ctx.tag, ", ".join(
                "%d %s" % (n, w) for w, n in sorted(rejected.items()))))
        if stopped:
            ctx.emit("%s: stopped cleanly: %s" % (ctx.tag, stopped))
        new_collab = sum(1 for e in added if e["tier"] == TIER_COLLAB)
        ctx.emit("%s: added %d (collab %d, reach %d); list now %d of %d; collab %d of "
                 "%d; spent %d units"
                 % (ctx.tag, len(added), new_collab, len(added) - new_collab,
                    len(watch) + len(added), target, collab_n, COLLAB_GOAL, spent))
        if error:
            ctx.emit("%s: STOP: %s" % (ctx.tag, error))
            ctx.summary["error"] = error
            return (EXIT_REFUSED if ctx.summary.get("refused") else EXIT_ERROR), ctx.summary
        return EXIT_OK, ctx.summary

    return _run(profile, "grow", dry_run, out, body)


# ── find ────────────────────────────────────────────────────────────────────

def _video_record(v, now):
    vid = v["video_id"]
    return {
        "key": vid, "url": "https://www.youtube.com/watch?v=%s" % vid,
        "author": v.get("channel_title") or "", "text": _video_text(v),
        "category": KIND_VIDEO, "relevance_score": 0,
        "status": post_store.NEW, "trash_reason": None, "comment": None,
        "comment_meta": None, "scraped_at": yt.utc_z(now), "generated_at": None,
        "commented_at": None, "reviewed_at": None, "approved_hash": None,
        "updated_at": yt.utc_z(now),
        "youtube": {"kind": KIND_VIDEO, "video_id": vid,
                    "channel_id": v.get("channel_id"),
                    "channel_title": v.get("channel_title") or "",
                    "title": v.get("title") or "",
                    "description": v.get("description") or "",
                    "published_at": v.get("published_at")},
    }


def _video_text(v):
    title = v.get("title") or ""
    desc = v.get("description") or ""
    return title + ("\n\n" + desc if desc else "")


def _reply_record(t, now):
    cid = t["comment_id"]
    return {
        "key": cid,
        "url": "https://www.youtube.com/watch?v=%s&lc=%s" % (t.get("video_id"), cid),
        "author": t.get("author") or "", "text": t.get("text") or "",
        "category": KIND_REPLY, "relevance_score": 0,
        "status": post_store.NEW, "trash_reason": None, "comment": None,
        "comment_meta": None, "scraped_at": yt.utc_z(now), "generated_at": None,
        "commented_at": None, "reviewed_at": None, "approved_hash": None,
        "updated_at": yt.utc_z(now),
        "youtube": {"kind": KIND_REPLY, "video_id": t.get("video_id"),
                    "parent_id": cid, "commenter": t.get("author") or "",
                    "commenter_channel_id": t.get("author_channel_id"),
                    "published_at": t.get("published_at")},
    }


def _recent(iso, now):
    try:
        when = _parse(iso)
    except ValueError:
        return False
    return when is not None and now - when <= LOOKBACK


def rotation(entries, ledger, per_run=None):
    """The watch-list entries to read this run: the ``FIND_CHANNELS_PER_RUN``
    with the oldest ``last_read_at`` in the ledger, never-read first. Ties keep
    list order."""
    per_run = FIND_CHANNELS_PER_RUN if per_run is None else per_run
    read_at = ledger.get("last_read_at") or {}
    ranked = sorted(enumerate(entries),
                    key=lambda ie: (read_at.get(ie[1]["channel_id"]) or "", ie[0]))
    return [e for _i, e in ranked[:per_run]]


def find(profile, dry_run=False, now=None, api=None, out=print):
    """Land new candidates as NEW: recent videos from watch-list channels we
    have not commented on, and viewers' threads on our videos with no reply
    from us. A key already in the store, in any state, is never re-added.

    Each run reads only the ``FIND_CHANNELS_PER_RUN`` channels read longest
    ago (R10, DEC-089), one playlist page each; the reply scan on our own
    videos is every run."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(ctx):
        cfg = ctx.cfg
        store = load_store(profile)
        ledger = load_ledger(profile)
        known = set(store.posts) | {c.get("key") for c in ledger["comments"]}
        known_videos = {c.get("video_id") for c in ledger["comments"]
                        if c.get("kind") == KIND_VIDEO}
        cached = ledger.setdefault("uploads_playlists", {})
        listed = [e for e in cfg.watch_list if e["channel_id"] != cfg.channel_id]
        watch = rotation(listed, ledger)
        uncached = [e["channel_id"] for e in watch if not cached.get(e["channel_id"])]
        read_at = ledger.setdefault("last_read_at", {})
        if dry_run:
            ctx.emit("%s: would read %d of %d watch-list channel(s), the longest "
                     "unread (%s channels.list for "
                     "uploads playlists, then up to %d playlistItems page(s) each, "
                     "1 unit a page) and 1 commentThreads.list for replies on %s; "
                     "store has %d record(s)"
                     % (ctx.tag, len(watch), len(listed),
                        "%d batched" % -(-len(uncached) // 50) if uncached else "no",
                        PLAYLIST_MAX_PAGES, cfg.channel_id, len(store.posts)))
            problem = yt.comment_scope_problem(profile)
            if problem:
                ctx.emit("%s: a real run would REFUSE the reply scan: %s"
                         % (ctx.tag, problem))
            return EXIT_OK, ctx.summary
        g = _Google(ctx, api, now)
        added_videos, added_replies, skipped = [], [], {}
        no_comments = yt.comment_scope_problem(profile)

        def skip(why):
            skipped[why] = skipped.get(why, 0) + 1
        try:
            for start in range(0, len(uncached), 50):
                batch = uncached[start:start + 50]
                info = g.call(LIST_UNITS, "channels.list contentDetails", None,
                              api.channels_info, batch)
                for cid in batch:
                    pl = (info.get(cid) or {}).get("uploads_playlist")
                    if pl:
                        cached[cid] = pl
                save_ledger(profile, ledger)
            for e in watch:
                pl = cached.get(e["channel_id"])
                if not pl:
                    skip("no uploads playlist")
                    read_at[e["channel_id"]] = yt.utc_z(now)   # keep rotating
                    continue
                token = None
                for _page in range(PLAYLIST_MAX_PAGES):
                    items, token = g.call(LIST_UNITS, "playlistItems.list",
                                          e["channel_id"], api.playlist_page, pl, token)
                    old = False
                    for v in items:
                        if not _recent(v.get("published_at"), now):
                            old = True
                            continue
                        if v["video_id"] in known or v["video_id"] in known_videos:
                            skip("already known")
                            continue
                        # The creator is the watch-list channel whose
                        # uploads these are (one comment per creator per day).
                        v["channel_id"] = e["channel_id"]
                        rec = _video_record(v, now)
                        store.posts[rec["key"]] = rec
                        known.add(rec["key"])
                        added_videos.append(rec["key"])
                    if old or not token:
                        break
                # Read, so the next run takes the channels read longest ago.
                read_at[e["channel_id"]] = yt.utc_z(now)
            save_ledger(profile, ledger)
            if no_comments:
                threads = []
            else:
                threads, _next = g.call(LIST_UNITS, "commentThreads.list "
                                        "allThreadsRelatedToChannelId", cfg.channel_id,
                                        api.comment_threads_page,
                                        related_channel_id=cfg.channel_id)
            for t in threads:
                if t.get("author_channel_id") == cfg.channel_id:
                    skip("our own comment")
                    continue
                if any(r.get("author_channel_id") == cfg.channel_id
                       for r in t.get("replies") or []):
                    skip("already replied")
                    continue
                if not _recent(t.get("published_at"), now):
                    skip("older than 7 days")
                    continue
                if t["comment_id"] in known:
                    skip("already known")
                    continue
                rec = _reply_record(t, now)
                store.posts[rec["key"]] = rec
                known.add(rec["key"])
                added_replies.append(rec["key"])
        except youtube_api.YouTubeApiError as exc:
            store.save()
            save_ledger(profile, ledger)
            ctx.emit("%s: STOP: %s (%d video(s), %d repl(ies) found before it)"
                     % (ctx.tag, exc, len(added_videos), len(added_replies)))
            ctx.summary.update(videos=added_videos, replies=added_replies,
                               error=str(exc))
            return EXIT_ERROR, ctx.summary
        store.save()
        ctx.summary.update(videos=added_videos, replies=added_replies, skipped=skipped)
        ctx.emit("%s: %d new video(s), %d new repl(ies) to draft, as NEW; skipped %s"
                 % (ctx.tag, len(added_videos), len(added_replies),
                    ", ".join("%d %s" % (n, w) for w, n in sorted(skipped.items()))
                    or "none"))
        if no_comments:
            # The watch-list videos landed; only the reply scan was refused.
            ctx.summary["refused"] = no_comments
            ctx.emit("%s: REFUSED the reply scan: %s" % (ctx.tag, no_comments))
            return EXIT_REFUSED, ctx.summary
        return EXIT_OK, ctx.summary

    return _run(profile, "find", dry_run, out, body)


# ── draft ───────────────────────────────────────────────────────────────────

CHAPTER_RE = re.compile(r"^\s*((?:\d{1,2}:)?\d{1,2}:\d{2})\s+\S.*$")


def parse_chapters(description):
    """The description's chapter lines (``0:00 Intro``), as written."""
    return [line.strip() for line in (description or "").splitlines()
            if CHAPTER_RE.match(line)]


#: Description lines naming one of these are sponsor or link-block text and are
#: dropped from the draft input (DEC-080). Input filtering, not prompt text.
#: Each is a regex, matched case-insensitively. A word start anchors the ones a
#: story could contain inside another word ("ideal" is not a "deal").
SPONSOR_PATTERNS = (
    r"use code", r"promo code", r"coupon", r"% off", r"\bsponsor", r"\bdeals?\b",
    r"discount", r"affiliate", r"patreon", r"merch", r"newsletter", r"my links",
    r"follow me", r"\bsubscribe", r"business inquiries",
)
SPONSOR_RE = re.compile("|".join(SPONSOR_PATTERNS), re.IGNORECASE)
URL_RE = re.compile(r"https?:|www\.|\b[\w-]+\.[a-z]{2,}/", re.IGNORECASE)


def clean_description(text):
    """``text`` without sponsor and link lines (DEC-080). Chapter lines always
    stay. A line with a URL or a ``SPONSOR_PATTERNS`` hit goes, and so does a
    line with no letters; runs of blank lines collapse. Pure: the stored
    record and the Review card keep the raw text."""
    kept = []
    for line in (text or "").splitlines():
        line = line.rstrip()
        if CHAPTER_RE.match(line):
            kept.append(line)
        elif not line.strip():
            if kept and kept[-1]:
                kept.append("")
        elif URL_RE.search(line) or SPONSOR_RE.search(line) \
                or not any(ch.isalpha() for ch in line):
            continue
        else:
            kept.append(line)
    return "\n".join(kept).strip()


def has_no_content(rec):
    """True when a video has nothing to react to: its cleaned description has
    no line of 3 or more words, no chapters, and its title is under 6 words.
    Top comments do not count (DEC-080)."""
    yd = rec.get("youtube") or {}
    cleaned = clean_description(yd.get("description"))
    if parse_chapters(cleaned):
        return False
    if any(len(ln.split()) >= 3 for ln in cleaned.splitlines()):
        return False
    return len((yd.get("title") or "").split()) < 6


def video_input(rec, top_comments):
    """The generator's input for a video: title, cleaned description (sponsor
    and link lines dropped), chapters, up to 20 top comments. Labels only; no
    instruction is added here."""
    yd = rec.get("youtube") or {}
    parts = ["Title: %s" % (yd.get("title") or "")]
    cleaned = clean_description(yd.get("description"))
    if cleaned:
        parts.append("Description:\n%s" % cleaned)
    chapters = parse_chapters(yd.get("description"))
    if chapters:
        parts.append("Chapters:\n" + "\n".join(chapters))
    if top_comments:
        parts.append("Top comments:\n" + "\n".join(
            "- " + c[:TOP_COMMENT_CHARS].replace("\n", " ")
            for c in top_comments[:TOP_COMMENTS]))
    return "\n\n".join(parts)


def reply_input(rec, video_title):
    yd = rec.get("youtube") or {}
    return "Video: %s\n\nComment by %s:\n%s" % (
        video_title or "", yd.get("commenter") or "a viewer", rec.get("text") or "")


def _local_titles(profile):
    """Our videos' titles from V1's state file. Read only; none is fine."""
    try:
        state = yt.read_json(yt.state_path(profile), {"items": {}})
    except yt.YouTubeRefused:
        return {}
    return {r.get("video_id"): r.get("title") or ""
            for r in (state.get("items") or {}).values() if r.get("video_id")}


def default_generator(profile, variant, register_name=None):
    """The shared generator in the profile's register (``engagement.register``,
    read from config when not given)."""
    from .comment_generator import AuthenticCommentGenerator
    if register_name is None:
        register_name = engage_config(profile).register
    return AuthenticCommentGenerator("youtube-engage", profile_name=profile,
                                     platform=PLATFORM, variant=variant,
                                     register_name=register_name)


def pick_info(store, ledger, cfg):
    """What :func:`_pick_new` needs beyond the NEW records: the creators with a
    GENERATED video draft waiting (approved or not), when we last commented on
    each creator, and the collab-tier creators (from the watch list)."""
    waiting = {(r.get("youtube") or {}).get("channel_id")
               for r in store.by_status(post_store.GENERATED)
               if (r.get("youtube") or {}).get("kind") == KIND_VIDEO}
    last = {}
    for c in _live(ledger):
        if c.get("kind") == KIND_VIDEO and c.get("creator"):
            at = c.get("at") or ""
            if at > last.get(c["creator"], ""):
                last[c["creator"]] = at
    collab = {e["channel_id"] for e in cfg.watch_list if entry_tier(e) == TIER_COLLAB}
    return {"waiting": waiting - {None}, "last_comment": last, "collab": collab}


def _video_when(rec):
    yd = rec.get("youtube") or {}
    return yd.get("published_at") or rec.get("scraped_at") or ""


def _creator(rec):
    return (rec.get("youtube") or {}).get("channel_id") or ("?" + rec.get("key", ""))


def _pick_videos(videos, n, info, rank=None):
    """At most ``n`` NEW video records, one per creator. A creator with a video
    draft already waiting is skipped; within a creator the newest video wins;
    creators go in order of our last comment on them, never-commented first,
    then oldest; of the ``n``, at least ``COLLAB_MIN_DRAFTS`` come from collab
    creators when that many have new videos, the rest filled in the same
    order. A record with no creator id stands for a creator of its own.

    With ``rank`` (a sort key, smallest first: the gate's 48-hour-then-score
    order, D-066 Q3.4) that order replaces both: the best-ranked video of a
    creator wins and creators go in the order of their best video. One per
    creator and the collab minimum stay (DEC-089)."""
    info = info or {}
    waiting = info.get("waiting") or set()
    last = info.get("last_comment") or {}
    collab = info.get("collab") or set()
    best = {}
    for r in videos:
        cid = _creator(r)
        if cid in waiting:
            continue
        cur = best.get(cid)
        if cur is None:
            best[cid] = r
        elif rank is not None:
            if (rank(r), r.get("key", "")) < (rank(cur), cur.get("key", "")):
                best[cid] = r
        elif (_video_when(r), r.get("key", "")) > (_video_when(cur), cur.get("key", "")):
            best[cid] = r
    if rank is not None:
        order = sorted(best, key=lambda cid: (rank(best[cid]), cid))
    else:
        order = sorted(best, key=lambda cid: (last.get(cid) is not None, last.get(cid) or "",
                                              best[cid].get("scraped_at") or "", cid))
    n = max(0, int(n))
    chosen = [cid for cid in order if cid in collab][:min(COLLAB_MIN_DRAFTS, n)]
    for cid in order:
        if len(chosen) >= n:
            break
        if cid not in chosen:
            chosen.append(cid)
    chosen.sort(key=order.index)
    return [best[cid] for cid in chosen]


def _pick_new(new, limit, limits, info=None, rank=None):
    """The NEW records to draft: at most ``limit`` in all, or with ``limits``
    (``{kind: n}``) at most n of each kind and none of a kind it does not name.

    Video records follow :func:`_pick_videos` (one per creator, newest video,
    creators we commented on longest ago first, a collab minimum; or the
    gate's ``rank``). Replies go oldest first. With only ``limit``, the picked
    videos and the replies are merged oldest first and cut to ``limit``; with
    a ``rank``, the ranked videos come first."""
    new = sorted(new, key=lambda r: r.get("scraped_at") or "")
    videos = [r for r in new if (r.get("youtube") or {}).get("kind") == KIND_VIDEO]
    others = [r for r in new if (r.get("youtube") or {}).get("kind") != KIND_VIDEO]
    if limits is None:
        n = max(0, int(limit))
        merged = _pick_videos(videos, n, info, rank) + others
        if rank is not None:
            return merged[:n]
        return sorted(merged, key=lambda r: r.get("scraped_at") or "")[:n]
    left = {k: max(0, int(n)) for k, n in limits.items()}
    todo = _pick_videos(videos, left.get(KIND_VIDEO, 0), info, rank)
    for r in others:
        kind = (r.get("youtube") or {}).get("kind")
        if left.get(kind, 0) > 0:
            left[kind] -= 1
            todo.append(r)
    return todo


# ── the selection gate (D-066 Q3, youtube-selection.md) ─────────────────────

#: The gate stops after this many evaluator errors in a row; the rest stay NEW
#: for the next run. An outage costs a few candidates, not the morning's 40.
GATE_MAX_CONSECUTIVE_ERRORS = 3


def video_slots(limit, limits):
    """How many video drafts this run may make."""
    if limits is None:
        return max(0, int(limit))
    return max(0, int(limits.get(KIND_VIDEO, 0)))


def gate_candidates(new, info):
    """The NEW video records the gate may look at, newest first. A creator with
    a video draft already waiting is left out: it would not be picked."""
    waiting = (info or {}).get("waiting") or set()
    videos = [r for r in new if (r.get("youtube") or {}).get("kind") == KIND_VIDEO
              and _creator(r) not in waiting]
    return sorted(videos, key=lambda r: (_video_when(r), r.get("key", "")), reverse=True)


def stored_gate_pass(rec):
    """The evaluation a record passed the gate with on an earlier run, or None.
    A video that passed and was not picked is not evaluated (or billed) again."""
    gate = (rec.get("youtube") or {}).get("gate") or {}
    return gate.get("evaluation") if gate.get("passed") else None


def _has_details(rec):
    return "duration" in (rec.get("youtube") or {})


def store_details(rec, det):
    """``videos.list`` details onto the record: duration and views always (None
    when Google gives none), the languages only when Google states them."""
    yd = rec.setdefault("youtube", {})
    yd["duration"] = det.get("duration")
    yd["views"] = det.get("views")
    for k in ("default_language", "default_audio_language"):
        if det.get(k):
            yd[k] = det[k]


def video_language(rec):
    """``(language, is_english)`` for one record (D-066 Q3.2)."""
    yd = rec.get("youtube") or {}
    return youtube_selection.language_for(
        yd.get("default_language"), yd.get("default_audio_language"),
        yd.get("title"), yd.get("description"))


def gate_fields(rec, top_comments, language, now):
    """The evaluator's slots for one video, from the record and the top comments."""
    yd = rec.get("youtube") or {}
    return {
        "title": yd.get("title") or "",
        "channel_title": yd.get("channel_title") or rec.get("author") or "",
        "age": youtube_selection.age_phrase(yd.get("published_at"), now),
        "duration": youtube_selection.duration_phrase(yd.get("duration")),
        "views": youtube_selection.views_phrase(yd.get("views")),
        "language": language,
        "description": clean_description(yd.get("description")),
        "top_comments": "\n".join(
            "- " + c[:TOP_COMMENT_CHARS].replace("\n", " ")
            for c in (top_comments or [])[:TOP_COMMENTS]),
    }


def _gate_trash(rec, skip_reason, now, evaluation=None):
    yd = rec.setdefault("youtube", {})
    yd["gate"] = {"passed": False, "at": yt.utc_z(now), "evaluation": evaluation}
    rec.update(status=post_store.TRASH, trash_reason=REASON_YOUTUBE_GATE,
               skip_reason=skip_reason, updated_at=yt.utc_z(now))


def _top_comments(g, api, rec):
    yd = rec.get("youtube") or {}
    threads, _n = g.call(LIST_UNITS, "commentThreads.list relevance", rec["key"],
                         api.comment_threads_page, video_id=yd.get("video_id"),
                         order="relevance", max_results=TOP_COMMENTS)
    return [t.get("text") or "" for t in threads]


def run_gate(ctx, g, api, store, cands, video_generator, now, top_comments, failed,
             skipped_no_content):
    """The selection gate over ``cands`` (newest first). Returns ``(passed,
    evaluations, stats)``.

    Per candidate, in order: a stored pass is kept as it is; no content goes
    to TRASH (``youtube_no_content``) before any call; ``videos.list`` details
    are fetched in batches of 50 (1 unit each) and stored; a non-English video
    goes to TRASH (``youtube_gate``, ``skip_reason`` language) before any
    OpenAI call; then the top comments (1 unit, kept for drafting) and the
    evaluator. At most ``MAX_EVALUATIONS`` evaluator calls; the rest stay NEW.
    A skip, a failed gate or an evaluator error goes to TRASH (``youtube_gate``)
    with its ``skip_reason``. A ``YouTubeApiError`` other than a gone video
    propagates to the caller, which stops the run."""
    brand = youtube_selection.brand_for(ctx.cfg.register)
    passed, evaluations = [], {}
    stats = {"evaluated": 0, "passed": [], "skipped": [], "language": [],
             "not_returned": [], "not_evaluated": 0, "reused": []}
    queue = []
    for rec in cands:
        ev = stored_gate_pass(rec)
        if ev is not None:
            passed.append(rec)
            evaluations[rec["key"]] = ev
            stats["reused"].append(rec["key"])
            continue
        if has_no_content(rec):
            yd = rec.get("youtube") or {}
            rec.update(status=post_store.TRASH, trash_reason=REASON_NO_CONTENT,
                       updated_at=yt.utc_z(now))
            skipped_no_content.append(rec["key"])
            ctx.emit("  SKIPPED no content: %s  %r  -> TRASH (%s)" % (
                rec["key"], yd.get("title"), REASON_NO_CONTENT))
            continue
        queue.append(rec)
    asked = set()
    errors_in_a_row = 0
    for i, rec in enumerate(queue):
        key = rec["key"]
        if stats["evaluated"] >= youtube_selection.MAX_EVALUATIONS \
                or errors_in_a_row >= GATE_MAX_CONSECUTIVE_ERRORS:
            stats["not_evaluated"] = len(queue) - i
            ctx.emit("  GATE: %d candidate(s) left NEW for the next run (%s)" % (
                len(queue) - i, "%d evaluator errors in a row" % errors_in_a_row
                if errors_in_a_row >= GATE_MAX_CONSECUTIVE_ERRORS
                else "at most %d evaluations a run" % youtube_selection.MAX_EVALUATIONS))
            break
        if not _has_details(rec) and key not in asked:
            batch = [r for r in queue[i:] if not _has_details(r)
                     and r["key"] not in asked][:50]
            asked.update(r["key"] for r in batch)
            ids = [(r.get("youtube") or {}).get("video_id") or r["key"] for r in batch]
            details = g.call(LIST_UNITS, "videos.list details", "%d id(s)" % len(ids),
                             api.video_details, ids)
            for r, vid in zip(batch, ids):
                if vid in details:
                    store_details(r, details[vid])
        if not _has_details(rec):
            stats["not_returned"].append(key)
            ctx.emit("  GATE: %s not returned by videos.list (private or deleted?); "
                     "left NEW" % key)
            continue
        language, english = video_language(rec)
        if not english:
            _gate_trash(rec, youtube_selection.SKIP_LANGUAGE, now, {"language": language})
            stats["language"].append(key)
            ctx.emit("  GATE SKIP: %s  language %s  -> TRASH (%s)" % (
                key, language, REASON_YOUTUBE_GATE))
            continue
        try:
            top_comments[key] = _top_comments(g, api, rec)
        except youtube_api.YouTubeApiError as exc:
            if _classify_error(exc) in ("gone", "comments_disabled"):
                _close_gone(store, rec, exc)
                failed.append((key, str(exc)))
                continue
            raise
        evaluation = video_generator().evaluate_youtube_video(
            gate_fields(rec, top_comments[key], language, now), brand)
        stats["evaluated"] += 1
        errors_in_a_row = errors_in_a_row + 1 if (
            isinstance(evaluation, dict) and evaluation.get("error")) else 0
        ok, why_not = youtube_selection.gate(evaluation)
        if ok:
            rec["youtube"]["gate"] = {"passed": True, "at": yt.utc_z(now),
                                      "evaluation": evaluation}
            passed.append(rec)
            evaluations[key] = evaluation
            stats["passed"].append(key)
            ctx.emit("  GATE PASS: %s  fit %s substance %s  hook %r" % (
                key, evaluation.get("fit"), evaluation.get("substance"),
                evaluation.get("hook")))
            continue
        reason = youtube_selection.skip_reason(evaluation, why_not)
        _gate_trash(rec, reason, now, evaluation if isinstance(evaluation, dict) else None)
        stats["skipped"].append((key, reason))
        ctx.emit("  GATE SKIP: %s  %s (%s)  -> TRASH (%s)" % (
            key, reason, why_not, REASON_YOUTUBE_GATE))
    return passed, evaluations, stats


def redraft_refusal(rec, key):
    """Why ``key`` may not be redrafted, or None. Only an unapproved GENERATED
    draft is rewritten: an approved one is what the operator signed off."""
    if rec is None:
        return "%s: no such record" % key
    if rec.get("status") != post_store.GENERATED:
        return "%s: status is %s, not GENERATED" % (key, rec.get("status"))
    if post_store.is_approved(rec):
        return "%s: approved (leave it alone)" % key
    return None


def draft(profile, limit=5, dry_run=False, now=None, api=None, make_generator=None,
          out=print, limits=None, redraft=None):
    """Draft NEW records into GENERATED, at most ``limit`` (or per kind, with
    ``limits``, as the morning run does). A draft that fails the no-promotion
    validator is still stored, with the reason, and cannot be approved until
    it is edited.

    ``redraft`` (a list of keys) instead rewrites those GENERATED, unapproved
    drafts in the profile's current register, through the same input, checks
    and ``mark_generated`` (which empties the approval fields, DEC-062). The
    store keeps no history, so the old text is emitted to the run log. Any key
    that is unknown, not GENERATED or approved refuses the whole run before a
    call is made."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api
    make_generator = make_generator or default_generator

    def body(ctx):
        store = load_store(profile)
        old_text = {}
        if redraft is not None:
            keys = list(dict.fromkeys(redraft))
            bad = [w for w in (redraft_refusal(store.get(k), k) for k in keys) if w]
            if bad or not keys:
                return ctx.refuse(EXIT_REFUSED, "; ".join(bad) or "no keys to redraft")
            todo = [store.get(k) for k in keys]
            old_text = {r["key"]: r.get("comment") for r in todo}
            new, info, cands = [], None, []
        else:
            new = store.by_status(post_store.NEW)
            info = pick_info(store, load_ledger(profile), ctx.cfg)
            todo = _pick_new(new, limit, limits, info)
            # D-066 Q3: video candidates pass the selection gate first. A
            # redraft does not: the operator named those drafts.
            cands = gate_candidates(new, info) if video_slots(limit, limits) else []
        if dry_run and redraft is not None:
            for r in todo:
                ctx.emit("  WOULD REDRAFT: %s  %s" % (r["key"], (r.get("youtube") or {}).get("kind")))
            ctx.emit("%s: would redraft %d" % (ctx.tag, len(todo)))
            problem = yt.comment_scope_problem(profile) if todo else None
            if problem:
                ctx.emit("%s: a real run would be REFUSED: %s" % (ctx.tag, problem))
            return EXIT_OK, ctx.summary
        if dry_run:
            for r in todo:
                ctx.emit("  WOULD DRAFT: %s  %s" % (r["key"], (r.get("youtube") or {}).get("kind")))
            ctx.emit("%s: would draft %d of %d NEW" % (
                ctx.tag, len(todo), len(store.by_status(post_store.NEW))))
            if cands:
                ctx.emit("%s: a real run first puts up to %d of %d video candidate(s) "
                         "through the selection gate (videos.list, language, %s "
                         "evaluator); the list above is before the gate"
                         % (ctx.tag, min(len(cands), youtube_selection.MAX_EVALUATIONS),
                            len(cands), youtube_selection.EVALUATOR_MODEL))
            problem = yt.comment_scope_problem(profile) if todo else None
            if problem:
                ctx.emit("%s: a real run would be REFUSED: %s" % (ctx.tag, problem))
            return EXIT_OK, ctx.summary
        if todo or cands:
            problem = yt.comment_scope_problem(profile)
            if problem:
                # Before any Google or OpenAI call: a draft cannot be posted
                # without the scope, and a video draft reads comments first.
                return ctx.refuse(EXIT_REFUSED, problem)
        g = _Google(ctx, api, now)
        titles = _local_titles(profile)
        gens = {}
        drafted, failed, flagged, review_flagged = [], [], [], []
        skipped_no_content = []
        top_comments, evaluations = {}, {}
        if cands:
            def video_generator():
                if None not in gens:
                    gens[None] = make_generator(profile, None)
                return gens[None]
            try:
                passed, evaluations, gate_stats = run_gate(
                    ctx, g, api, store, cands, video_generator, now, top_comments,
                    failed, skipped_no_content)
            except youtube_api.YouTubeApiError as exc:
                store.save()
                ctx.emit("%s: STOP in the selection gate: %s" % (ctx.tag, exc))
                ctx.summary.update(drafted=drafted, failed=failed, error=str(exc))
                return EXIT_ERROR, ctx.summary
            except yt.YouTubeRefused:
                store.save()   # keep the gate's trash and passes; then refuse
                raise
            ctx.summary["gate"] = gate_stats
            ctx.emit("%s: gate: %d evaluated, %d passed (%d from an earlier run), %d "
                     "skipped by the evaluator, %d skipped as non-English, %d left NEW"
                     % (ctx.tag, gate_stats["evaluated"], len(passed),
                        len(gate_stats["reused"]), len(gate_stats["skipped"]),
                        len(gate_stats["language"]),
                        gate_stats["not_evaluated"] + len(gate_stats["not_returned"])))
            others = [r for r in new if (r.get("youtube") or {}).get("kind") != KIND_VIDEO]
            todo = _pick_new(passed + others, limit, limits, info, rank=lambda r: (
                youtube_selection.rank_key(evaluations.get(r["key"]),
                                           (r.get("youtube") or {}).get("published_at"),
                                           now)))
        for rec in todo:
            yd = rec.get("youtube") or {}
            kind = yd.get("kind")
            if kind == KIND_VIDEO and has_no_content(rec):
                # Before any Google or OpenAI call (DEC-080).
                rec.update(status=post_store.TRASH, trash_reason=REASON_NO_CONTENT,
                           updated_at=yt.utc_z(now))
                skipped_no_content.append(rec["key"])
                ctx.emit("  SKIPPED no content: %s  %r  -> TRASH (%s)%s" % (
                    rec["key"], yd.get("title"), REASON_NO_CONTENT,
                    "; its old draft was not replaced" if redraft is not None else ""))
                continue
            try:
                if kind == KIND_VIDEO:
                    tops = top_comments.get(rec["key"])
                    try:
                        if tops is None:
                            tops = _top_comments(g, api, rec)
                    except youtube_api.YouTubeApiError as exc:
                        if _classify_error(exc) in ("gone", "comments_disabled"):
                            _close_gone(store, rec, exc)
                            failed.append((rec["key"], str(exc)))
                            continue
                        raise
                    post = {"author_name": yd.get("channel_title") or rec.get("author"),
                            "text": video_input(rec, tops)}
                    variant = None
                else:
                    title = titles.get(yd.get("video_id"))
                    if title is None and yd.get("video_id"):
                        title = g.call(LIST_UNITS, "videos.list", yd["video_id"],
                                       api.video_titles, [yd["video_id"]]).get(yd["video_id"])
                    post = {"author_name": yd.get("commenter") or rec.get("author"),
                            "text": reply_input(rec, title)}
                    variant = platform_policy.REPLY
            except youtube_api.YouTubeApiError as exc:
                store.save()
                ctx.emit("%s: STOP at %s: %s" % (ctx.tag, rec["key"], exc))
                ctx.summary.update(drafted=drafted, failed=failed, error=str(exc))
                return EXIT_ERROR, ctx.summary
            if variant not in gens:
                gens[variant] = make_generator(profile, variant)
            # The gate's evaluation carries the hook into the prompt (D-066
            # Q3.5). Replies and redrafts have none.
            result = gens[variant].generate_comment(
                post, evaluations.get(rec["key"], {}) if kind == KIND_VIDEO else {})
            text = (result or {}).get("comment")
            last_attempt = getattr(gens[variant], "last_failed_attempt", None)
            if not text and last_attempt is not None:
                # D-066 Q2.3: no attempt passed the validators in 3 tries. The
                # video is skipped, never drafted from a failing attempt.
                failed.append((rec["key"], post_store.REASON_GENERATION_FAILED))
                if store.mark_generation_failed(rec["key"], last_attempt):
                    ctx.emit("  GENERATION FAILED: %s (TRASH, generation_failed)" % rec["key"])
                else:
                    ctx.emit("  GENERATION FAILED: %s (left as it was)" % rec["key"])
                continue
            if not text:
                failed.append((rec["key"], "the generator returned no draft"))
                ctx.emit("  NO DRAFT: %s (left NEW)" % rec["key"])
                continue
            reasons = promotion_refusals(text, ctx.cfg, register_for(rec, ctx.cfg))
            meta = {"style": result.get("style"), "approach": result.get("approach"),
                    "word_count": result.get("word_count"),
                    "chars": len(text), "issues": result.get("issues") or [],
                    "promotion": reasons, "kind": kind,
                    "flags": review_flags(text, rec["key"], store)}
            store.mark_generated(rec["key"], text, meta)
            if redraft is not None:
                ctx.emit("  REDRAFT replaced: %s  old text: %r" % (rec["key"], old_text.get(rec["key"])))
            drafted.append(rec["key"])
            if reasons:
                flagged.append(rec["key"])
            if meta["flags"]:
                review_flagged.append(rec["key"])
            ctx.emit("  DRAFTED: %s  (%s)%s%s" % (
                rec["key"], kind, "  promotion: %s; edit before approving"
                % ", ".join(reasons) if reasons else "",
                "  review flags: %s" % ", ".join(meta["flags"]) if meta["flags"] else ""))
        store.save()
        ctx.summary.update(drafted=drafted, failed=failed, flagged=flagged,
                           review_flagged=review_flagged,
                           skipped_no_content=skipped_no_content)
        ctx.emit("%s: drafted %d (GENERATED, waiting for approval in Review, YouTube "
                 "tab), %d flagged by the no-promotion check, %d with review flags "
                 "(slot or repeated opening), %d not drafted, skipped_no_content=%d"
                 % (ctx.tag, len(drafted), len(flagged), len(review_flagged), len(failed),
                    len(skipped_no_content)))
        return EXIT_OK, ctx.summary

    return _run(profile, "redraft" if redraft is not None else "draft", dry_run, out, body)


# ── classify / already_commented / post_and_verify ──────────────────────────

def _classify_error(exc):
    """``gone`` (404: the video or comment is not there), ``comments_disabled``,
    or ``unclear``. Only the first two are terminal (PRINCIPLES §5)."""
    msg = str(exc)
    if getattr(exc, "status", None) == 404 or "videoNotFound" in msg \
            or "commentNotFound" in msg or "parentCommentNotFound" in msg:
        return "gone"
    if "commentsDisabled" in msg:
        return "comments_disabled"
    return "unclear"


def _close_gone(store, rec, exc):
    if _classify_error(exc) == "gone":
        store.mark_unavailable(rec["key"], reason="youtube: %s" % exc)
    else:
        rec.update(status=post_store.TRASH, trash_reason=REASON_COMMENTS_DISABLED,
                   updated_at=yt.utc_z(datetime.now(timezone.utc)))
        (rec.setdefault("youtube", {}))["error"] = str(exc)


def already_commented(g, rec):
    """Our comment on this item, by YouTube's own listing, or None.

    A video: its threads matched on our channel id; a reply: the thread's
    replies. At most ``DEDUPE_MAX_PAGES`` pages, 1 unit each."""
    yd = rec.get("youtube") or {}
    ours = g.ctx.cfg.channel_id
    token = None
    for _page in range(DEDUPE_MAX_PAGES):
        if yd.get("kind") == KIND_REPLY:
            items, token = g.call(LIST_UNITS, "comments.list dedupe", rec["key"],
                                  g.api.replies_page, yd.get("parent_id"), token)
            for c in items:
                if c.get("author_channel_id") == ours:
                    return c.get("id")
        else:
            items, token = g.call(LIST_UNITS, "commentThreads.list dedupe", rec["key"],
                                  g.api.comment_threads_page,
                                  video_id=yd.get("video_id"), page_token=token)
            for t in items:
                if t.get("author_channel_id") == ours:
                    return t.get("comment_id")
        if not token:
            break
    return None


def verify(g, rec, comment_id):
    """``posted_visible`` when the new comment is in the public listing,
    ``posted_held`` when it was created but is not listed (or the check could
    not be made). One page, 1 unit."""
    yd = rec.get("youtube") or {}
    try:
        if yd.get("kind") == KIND_REPLY:
            items, _t = g.call(LIST_UNITS, "comments.list verify", rec["key"],
                               g.api.replies_page, yd.get("parent_id"))
            ids = {c.get("id") for c in items}
        else:
            items, _t = g.call(LIST_UNITS, "commentThreads.list verify", rec["key"],
                               g.api.comment_threads_page,
                               video_id=yd.get("video_id"), order="time",
                               max_results=50)
            ids = {t.get("comment_id") for t in items} | {t.get("thread_id") for t in items}
    except (youtube_api.YouTubeApiError, EngageRefused) as exc:
        return POSTED_HELD, "verify not made: %s" % exc
    if comment_id in ids:
        return POSTED_VISIBLE, None
    return POSTED_HELD, "created as %s, not in the public listing" % comment_id


def post_and_verify(g, rec):
    """One insert, never retried. ``(outcome, comment_id, error, ambiguous,
    quota)``: ``posted_visible`` / ``posted_held`` with the new id, or
    ``failed``."""
    yd = rec.get("youtube") or {}
    text = rec.get("comment")
    try:
        if yd.get("kind") == KIND_REPLY:
            cid = g.call(g.ctx.cfg.comment_units, "comments.insert", rec["key"],
                         g.api.insert_reply, yd.get("parent_id"), text)
        else:
            cid = g.call(g.ctx.cfg.comment_units, "commentThreads.insert", rec["key"],
                         g.api.insert_thread, g.ctx.cfg.channel_id, yd.get("video_id"), text)
    except youtube_api.YouTubeApiError as exc:
        return FAILED, None, str(exc), bool(exc.ambiguous), bool(exc.quota)
    outcome, note = verify(g, rec, cid)
    return outcome, cid, note, False, False


# ── the E1 adapter ──────────────────────────────────────────────────────────

class YouTubeAdapter(engagement_adapter.EngagementAdapter):
    """YouTube as an engagement adapter (D-027 E1): an API adapter over the
    functions above, with no behaviour of its own.

    * ``classify`` and ``already_commented`` are ONE read, the dedupe listing
      (:func:`already_commented`): its answer is the thread, and a 404 on it
      is the gone signal. It is made once per record and remembered, so asking
      both costs what the old path cost.
    * ``post_and_verify`` is :func:`post_and_verify`. ``posted`` is True only
      for ``posted_visible``; ``posted_held`` was created (its id is the proof)
      but is not success, as DEC-063 says.
    * ``like`` is not applicable and says so. Nothing is attempted.
    * No selectors: there is no page. ``SELECTORS_EXEMPT_REASON`` says why.

    ``g`` is one run's :class:`_Google` session; it is what spends quota.
    """

    platform = PLATFORM
    kind = engagement_adapter.API
    SELECTORS_EXEMPT_REASON = (
        "an API adapter: every read and write is a YouTube Data API call "
        "(youtube_api), so there is no page and nothing for selector_health "
        "to watch")

    def __init__(self, profile, g=None, api=None, now=None):
        self.profile = profile
        self.g = g
        self.api = api
        self.now = now
        self._thread = {}

    def find(self, dry_run=False, out=print):
        return find(self.profile, dry_run=dry_run, now=self.now, api=self.api, out=out)

    def _ask_thread(self, rec):
        """``(our comment id or None, the API error or None)``, read once."""
        key = rec.get("key")
        if key not in self._thread:
            try:
                self._thread[key] = (already_commented(self.g, rec), None)
            except youtube_api.YouTubeApiError as exc:
                self._thread[key] = (None, exc)
        return self._thread[key]

    def classify(self, rec):
        _found, exc = self._ask_thread(rec)
        if exc is None:
            return engagement_adapter.Classification(
                engagement_adapter.OK, "the thread listing answered")
        kind = _classify_error(exc)
        if kind in ("gone", "comments_disabled"):
            # Both terminal: a 404, or a video that takes no comments.
            return engagement_adapter.Classification(
                engagement_adapter.GONE, str(exc), detail=kind, error=exc)
        return engagement_adapter.Classification(
            engagement_adapter.UNCLEAR, str(exc), detail=kind, error=exc)

    def already_commented(self, rec):
        found, exc = self._ask_thread(rec)
        if exc is not None:
            raise exc
        if found:
            return engagement_adapter.ThreadCheck(
                True, "our comment %s is on YouTube" % found, evidence=found)
        return engagement_adapter.ThreadCheck(
            False, "no comment of ours in the first %d pages" % DEDUPE_MAX_PAGES)

    def post_and_verify(self, rec):
        outcome, cid, note, ambiguous, quota = post_and_verify(self.g, rec)
        return engagement_adapter.PostResult(
            outcome == POSTED_VISIBLE, outcome, proof=cid, reason=note,
            ambiguous=ambiguous, quota=quota)

    def like(self, rec):
        return engagement_adapter.LikeResult(
            engagement_adapter.LIKE_NOT_APPLICABLE, False,
            "not applicable: Y1 comments only; no like is attempted on YouTube")

    def selectors(self):
        return None


# ── youtube-engage ──────────────────────────────────────────────────────────

def pacing_status(ledger, now):
    """A plain line: what today allows."""
    return ("%d of %d on others' videos, %d of %d replies today; "
            "next allowed %s" % (
                used_today(ledger, KIND_VIDEO, now),
                daily_cap(ledger, KIND_VIDEO, now), used_today(ledger, KIND_REPLY, now),
                REPLY_DAILY_CAP, _pt_label(next_allowed(ledger, now))))


def next_allowed(ledger, now):
    """The earliest time the window and the gap both allow a comment."""
    candidates = [now]
    gap = _parse(ledger.get("next_allowed_at"))
    if gap and gap > now:
        candidates.append(gap)
    when = max(candidates)
    if window_refusal(when):
        when = next_window_open(when)
    return when


def _resolve_attempt(profile, store, ledger, now, ctx):
    """A run that died between the ledger write and the answer left an
    ``attempting`` mark. Nobody knows whether that comment exists, so it is
    ambiguous: closed, counted against pacing, never retried."""
    att = ledger.get("attempting")
    if not att:
        return
    rec = store.get(att.get("key"))
    if rec is not None and rec.get("status") == post_store.GENERATED:
        rec.update(status=post_store.TRASH, trash_reason=REASON_AMBIGUOUS,
                   updated_at=yt.utc_z(now))
        rec.setdefault("youtube", {}).update(
            outcome=FAILED, error="a run ended during the insert; not retried")
        store.save()
    ledger["comments"].append(dict(att, outcome=FAILED, live=True, ambiguous=True,
                                   error="a run ended during the insert"))
    ledger["attempting"] = None
    save_ledger(profile, ledger)
    ctx.emit("  RESOLVED: %s was mid-insert in an earlier run; marked ambiguous, not "
             "retried. Check the video on YouTube." % att.get("key"))


def engage(profile, dry_run=False, now=None, api=None, rng=None, out=print,
           scheduled=False):
    """Post at most ONE approved comment, if pacing allows; otherwise say
    when the next one is allowed. No retry, no second comment in one call.

    A run that posts nothing makes no Google call for posting and spends no
    unit on it (Y2-S): no approved draft returns before ``_Google`` exists;
    the window and the gap are checked next, from the clock and the ledger;
    the per-record caps after that. Only a chosen record reaches
    ``_post_one``.

    After the posting part, under the same lock, :func:`recheck_posted` reads
    back comments posted 24 h / 72 h ago (D-066 Q4); it makes read calls only
    when a comment is due. Its failure never undoes the posting part; it is
    printed, put in the summary as ``recheck.error``, and turns an OK exit
    into ``EXIT_ERROR``. A posting part that raises (a refusal) skips it."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api
    rng = rng or random.Random()

    def body(ctx):
        code, summary = post_body(ctx)
        error, info = recheck_posted(profile, ctx, api, now)
        summary["recheck"] = info
        if error and code == EXIT_OK:
            code = EXIT_ERROR
        return code, summary

    def post_body(ctx):
        cfg = ctx.cfg
        # R11: the 3-hour link guard rides here because this runs every 15
        # minutes; the daily upload runs too early in the day to catch a
        # noon video 3 hours out. No Google call unless a video needs it.
        try:
            removed = ys.guard_links(profile, dry_run=dry_run, now=now, api=api,
                                     out=ctx.emit)
            if removed:
                ctx.summary["link_guard"] = removed
        except yt.YouTubeRefused as exc:
            ctx.emit("  LINK GUARD REFUSED: %s" % exc)
        store = load_store(profile)
        ledger = load_ledger(profile)
        if ledger.get("attempting"):
            if dry_run:
                ctx.emit("  WOULD RESOLVE: %s was mid-insert in an earlier run; it "
                         "would be marked ambiguous, never retried"
                         % ledger["attempting"].get("key"))
            else:
                _resolve_attempt(profile, store, ledger, now, ctx)
        ctx.summary.update(posted=None, outcome=None, refusals=[], not_approved=0,
                           next_allowed=None)
        drafts = store.by_status(post_store.GENERATED)
        approved, refused = post_store.split_approved(drafts)
        approved = _sweep_stale(ctx, store, approved, now, dry_run)
        ctx.summary["not_approved"] = len(refused)
        for rec, reason in refused:
            logger.info("%s: refused %s (%s)", ctx.tag, rec.get("key"), reason)
        if not approved:
            ctx.emit("%s: %s%s" % (ctx.tag, post_store.not_approved_message(len(refused)),
                                   "" if refused else " (no drafts)"))
            return EXIT_OK, ctx.summary
        # An approved pinned comment goes first: no window, gap or cap.
        for rec in sorted((r for r in approved if kind_of(r) == KIND_PINNED),
                          key=lambda r: r.get("reviewed_at") or ""):
            why = record_refusals(ledger, rec, now)
            if why:
                for reason, _nxt in why:
                    ctx.summary["refusals"].append("%s: %s" % (rec["key"], reason))
                    ctx.emit("  REFUSED: %s  %s" % (rec["key"], reason))
                continue
            if dry_run:
                ctx.emit("  WOULD POST: %s  (pinned) %r" % (rec["key"], rec.get("comment")))
                ctx.emit("%s: would post 1 pinned comment on our own video" % ctx.tag)
                ctx.summary["would_post"] = rec["key"]
                return EXIT_OK, ctx.summary
            return _post_one(profile, ctx, store, ledger, rec["key"], now, api, rng)
        approved = [r for r in approved if kind_of(r) != KIND_PINNED]
        if not approved:
            ctx.emit("%s: 0 posted: no approved comment is allowed now" % ctx.tag)
            return EXIT_OK, ctx.summary
        blocked = window_refusal(now) or gap_refusal(ledger, now)
        if blocked:
            reason, nxt = blocked
            ctx.summary["refusals"].append(reason)
            ctx.summary["next_allowed"] = yt.utc_z(nxt)
            ctx.emit("%s: 0 posted: %s. Next allowed %s. (%s)"
                     % (ctx.tag, reason, _pt_label(nxt), pacing_status(ledger, now)))
            return EXIT_OK, ctx.summary
        chosen = None
        nexts = []
        for rec in sorted(approved, key=lambda r: r.get("reviewed_at") or ""):
            why = record_refusals(ledger, rec, now)
            if why:
                for reason, nxt in why:
                    ctx.summary["refusals"].append("%s: %s" % (rec["key"], reason))
                    ctx.emit("  REFUSED: %s  %s" % (rec["key"], reason))
                    if nxt:
                        nexts.append(nxt)
                continue
            promo = promotion_refusal(rec, cfg)
            if promo:
                ctx.summary["refusals"].append("%s: %s" % (rec["key"], promo))
                if not dry_run:
                    # Back to review: the approval is withdrawn, the text kept.
                    rec["reviewed_at"] = None
                    rec["approved_hash"] = None
                    meta = rec.get("comment_meta") or {}
                    meta["promotion"] = promo
                    rec["comment_meta"] = meta
                    rec["updated_at"] = yt.utc_z(now)
                    store.save()
                ctx.emit("  REFUSED: %s  %s; %s to review" % (
                    rec["key"], promo, "would go back" if dry_run else "back"))
                continue
            chosen = rec
            break
        if chosen is None:
            nxt = min(nexts) if nexts else None
            ctx.summary["next_allowed"] = yt.utc_z(nxt) if nxt else None
            ctx.emit("%s: 0 posted: no approved comment is allowed now%s. (%s)"
                     % (ctx.tag, "; next allowed %s" % _pt_label(nxt) if nxt else "",
                        pacing_status(ledger, now)))
            return EXIT_OK, ctx.summary
        key = chosen["key"]
        kind = (chosen.get("youtube") or {}).get("kind")
        if dry_run:
            ctx.emit("  WOULD POST: %s  (%s) %r" % (key, kind, chosen.get("comment")))
            ctx.emit("%s: would post 1 (dedupe up to %d pages, insert %d units, verify "
                     "1); %s" % (ctx.tag, DEDUPE_MAX_PAGES, cfg.comment_units,
                                 pacing_status(ledger, now)))
            problem = yt.comment_scope_problem(profile)
            if problem:
                ctx.emit("%s: a real run would be REFUSED: %s" % (ctx.tag, problem))
            ctx.summary["would_post"] = key
            return EXIT_OK, ctx.summary
        return _post_one(profile, ctx, store, ledger, key, now, api, rng)

    return _run(profile, "engage", dry_run, out, body, scheduled=scheduled)


def stale_video(rec, now):
    """True for a video record published more than ``STALE_AFTER`` before
    ``now``. No date, or one that does not parse, is not stale."""
    yd = rec.get("youtube") or {}
    if yd.get("kind") != KIND_VIDEO:
        return False
    try:
        when = _parse(yd.get("published_at"))
    except ValueError:
        return False
    return when is not None and now - when > STALE_AFTER


def _sweep_stale(ctx, store, approved, now, dry_run):
    """Move approved video drafts whose video is over 7 days old to TRASH
    (``youtube_stale``, sticky) instead of posting them; logged by title.
    Unapproved stale drafts are left for Jeff. Returns the approved drafts
    that remain."""
    keep = []
    for rec in approved:
        if not stale_video(rec, now):
            keep.append(rec)
            continue
        yd = rec.get("youtube") or {}
        ctx.emit("  STALE: %s  %r published %s; %s to TRASH (%s)" % (
            rec["key"], yd.get("title"), yd.get("published_at"),
            "would move" if dry_run else "moved", REASON_STALE))
        ctx.summary.setdefault("stale", []).append(rec["key"])
        if not dry_run:
            rec.update(status=post_store.TRASH, trash_reason=REASON_STALE,
                       updated_at=yt.utc_z(now))
    if len(keep) != len(approved) and not dry_run:
        store.save()
    return keep


def _post_one(profile, ctx, store, ledger, key, now, api, rng):
    cfg = ctx.cfg
    problem = yt.comment_scope_problem(profile)
    if problem:
        # Before the identity check: the dedupe and the insert both need it.
        return ctx.refuse(EXIT_REFUSED, problem + "; nothing was posted")
    g = _Google(ctx, api, now)
    need = yt.CHANNEL_CHECK_UNITS + DEDUPE_MAX_PAGES * LIST_UNITS + cfg.comment_units + LIST_UNITS
    if g.units_left() < need:
        return ctx.refuse(EXIT_REFUSED, "quota: %d units left today, one comment can "
                          "need %d; nothing was posted" % (g.units_left(), need))
    adapter = YouTubeAdapter(profile, g=g, api=api, now=now)
    try:
        g.check_identity()
        rec = store.get(key)
        # classify and already_commented are one listing (the dedupe read):
        # a 404 on it is the gone signal, and its items are the thread.
        cls = adapter.classify(rec)
        if cls.gone:
            exc = cls.error
            _close_gone(store, rec, exc)
            store.save()
            ctx.emit("%s: 0 posted: %s is %s (%s)" % (ctx.tag, key, cls.detail, exc))
            ctx.summary.update(outcome=FAILED, error=str(exc))
            return EXIT_OK, ctx.summary
        if not cls.ok:
            raise cls.error
        found = adapter.already_commented(rec).evidence
    except youtube_api.YouTubeApiError as exc:
        ctx.emit("%s: STOP before any insert: %s" % (ctx.tag, exc))
        ctx.summary["error"] = str(exc)
        return EXIT_ERROR, ctx.summary
    if found:
        rec.update(status=post_store.COMMENTED, commented_at=yt.utc_z(now),
                   updated_at=yt.utc_z(now))
        rec.setdefault("youtube", {}).update(outcome=ALREADY, comment_id=found)
        store.save()
        ledger["comments"].append(_entry(rec, now, ALREADY, found, live=False))
        save_ledger(profile, ledger)
        ctx.emit("%s: 0 posted: %s already has our comment %s on YouTube; marked "
                 "COMMENTED, nothing inserted" % (ctx.tag, key, found))
        ctx.summary.update(outcome=ALREADY, comment_id=found)
        return EXIT_OK, ctx.summary

    # The last step before the insert: a fresh read of the store, and the one
    # shared approval check on it. An approval withdrawn or an edit made since
    # this run started is honoured. Exact text, not stripped.
    fresh = load_store(profile).get(key)
    reason = engagement_adapter.approval_refusal_for(fresh, rec.get("comment"),
                                                     strip=False)
    if reason is not None:
        ctx.emit("%s: %s; %s refused (%s)" % (
            ctx.tag, post_store.not_approved_message(1), key, reason))
        ctx.summary.update(not_approved=ctx.summary.get("not_approved", 0) + 1,
                           refusals=ctx.summary.get("refusals", []) + ["%s: %s" % (key, reason)])
        return EXIT_OK, ctx.summary
    store = load_store(profile)
    rec = store.get(key)

    ledger["attempting"] = _entry(rec, now, None, None, live=True)
    save_ledger(profile, ledger)
    try:
        res = adapter.post_and_verify(rec)
        outcome, cid, note, ambiguous, quota = (res.outcome, res.proof, res.reason,
                                                res.ambiguous, res.quota)
    except EngageRefused:
        ledger["attempting"] = None
        save_ledger(profile, ledger)
        raise
    ledger["attempting"] = None
    yd = rec.setdefault("youtube", {})
    if outcome == FAILED and quota:
        # Google refused before creating anything: still approved, still GENERATED.
        yd["error"] = note
        store.save()
        save_ledger(profile, ledger)
        ctx.emit("%s: 0 posted: %s failed on quota, nothing was created: %s"
                 % (ctx.tag, key, note))
        ctx.summary.update(outcome=FAILED, error=note)
        return EXIT_ERROR, ctx.summary
    live = outcome != FAILED or ambiguous
    entry = _entry(rec, now, outcome, cid, live=live)
    if ambiguous:
        entry["ambiguous"] = True
    if note:
        entry["error" if outcome == FAILED else "note"] = note
    ledger["comments"].append(entry)
    if live and kind_of(rec) != KIND_PINNED:
        if kind_of(rec) == KIND_VIDEO and not ledger.get("ramp_started_at"):
            ledger["ramp_started_at"] = yt.utc_z(now)
        ledger["next_allowed_at"] = yt.utc_z(now + draw_gap(rng))
    save_ledger(profile, ledger)
    yd.update(outcome=outcome, comment_id=cid, attempt_at=yt.utc_z(now))
    if outcome == FAILED:
        yd["error"] = note
        rec.update(status=post_store.TRASH,
                   trash_reason=REASON_AMBIGUOUS if ambiguous else REASON_POST_FAILED,
                   updated_at=yt.utc_z(now))
    else:
        if note:
            yd["note"] = note
        rec.update(status=post_store.COMMENTED, commented_at=yt.utc_z(now),
                   updated_at=yt.utc_z(now))
    store.save()
    ctx.summary.update(outcome=outcome, comment_id=cid, key=key,
                       posted=key if outcome == POSTED_VISIBLE else None,
                       next_allowed=ledger.get("next_allowed_at") if live else None)
    if outcome == POSTED_VISIBLE:
        ctx.emit("%s: posted 1: %s (%s) comment %s, visible. Next allowed %s"
                 % (ctx.tag, key, kind_of(rec), cid,
                    _pt_label(next_allowed(ledger, now))))
        return EXIT_OK, ctx.summary
    if outcome == POSTED_HELD:
        ctx.emit("%s: 0 posted visibly: %s comment %s is posted_held (%s). Not counted "
                 "as posted and never re-posted. Next allowed %s"
                 % (ctx.tag, key, cid, note, _pt_label(next_allowed(ledger, now))))
        return EXIT_OK, ctx.summary
    ctx.emit("%s: 0 posted: %s failed%s: %s. Not retried."
             % (ctx.tag, key, " (ambiguous: it may exist; check the video)"
                if ambiguous else "", note))
    return EXIT_ERROR, ctx.summary


def kind_of(rec):
    return (rec.get("youtube") or {}).get("kind")


def _entry(rec, now, outcome, comment_id, live):
    yd = rec.get("youtube") or {}
    return {"at": yt.utc_z(now), "key": rec.get("key"), "kind": yd.get("kind"),
            "video_id": yd.get("video_id"),
            "creator": yd.get("channel_id") if yd.get("kind") == KIND_VIDEO else None,
            "outcome": outcome, "comment_id": comment_id, "live": live}


# ── re-checks (D-066 Q4) ────────────────────────────────────────────────────
#
# The check right after the insert reads the public listing milliseconds after
# the write, and ~95% of comments came back ``posted_held``, including our own
# comments on our own videos, which no creator moderation can hold. So the
# engage run reads each posted comment again by id, once at 24 h and once at
# 72 h, and records what it finds on the ledger entry under ``checks``.

RECHECK_AGES = (("24h", timedelta(hours=24)), ("72h", timedelta(hours=72)))
#: comments.list ids per run, and per call (Google's limit).
RECHECK_MAX_IDS = 100
RECHECK_BATCH = 50
#: Comments whose visibility needs a public-listing read (no moderation
#: status from Google: comments on other people's videos), per run. Each reads
#: at most RECHECK_LIST_PAGES pages of 1 unit.
RECHECK_MAX_LISTINGS = 20
RECHECK_LIST_PAGES = 3
#: The listing is newest first; a page whose oldest thread is older than our
#: comment by more than this has passed where it would be.
RECHECK_LIST_SLACK = timedelta(minutes=10)
RECHECK_OUTCOMES = (POSTED_VISIBLE, POSTED_HELD)
MOD_PUBLISHED = "published"


def recheck_due(entry, now):
    """The check this ledger entry is due for now (``"24h"``/``"72h"``) or
    None. Only posted comments with an id. An entry past 72 h gets the 72 h
    check only (its 24 h moment has passed; it stays unknown). Each label is
    made once: a label already under ``checks`` is never made again."""
    if entry.get("outcome") not in RECHECK_OUTCOMES or not entry.get("comment_id"):
        return None
    try:
        at = _parse(entry.get("at"))
    except ValueError:
        return None
    if at is None:
        return None
    age = now - at
    checks = entry.get("checks") or {}
    (l24, a24), (l72, a72) = RECHECK_AGES
    if age >= a72:
        return None if l72 in checks else l72
    if age >= a24:
        return None if l24 in checks else l24
    return None


def due_rechecks(ledger, now, max_ids=RECHECK_MAX_IDS, max_listings=RECHECK_MAX_LISTINGS):
    """``[(entry, label)]`` due now, oldest first: at most ``max_ids``, and at
    most ``max_listings`` on other people's videos (those need a listing read).
    The rest wait for a later run."""
    out, listings = [], 0
    for e in sorted(ledger.get("comments") or [], key=lambda e: e.get("at") or ""):
        if len(out) >= max_ids:
            break
        label = recheck_due(e, now)
        if not label:
            continue
        if e.get("kind") == KIND_VIDEO:
            if listings >= max_listings:
                continue
            listings += 1
        out.append((e, label))
    return out


def _in_listing(g, entry):
    """Is our comment in the public listing? True, False, or None when the
    bounded read cannot tell. Top-level (video, pinned): the video's threads,
    newest first, up to ``RECHECK_LIST_PAGES`` pages, stopping once a page
    reaches threads older than our comment. A reply: one page of its parent's
    replies. Returns ``(visible, why, thread)``."""
    cid = entry["comment_id"]
    if entry.get("kind") == KIND_REPLY:
        parent = cid.split(".", 1)[0]
        items, token = g.call(LIST_UNITS, "comments.list recheck-listing", cid,
                              g.api.replies_page, parent)
        if any(c.get("id") == cid for c in items):
            return True, "in_public_listing", None
        if not token:
            return False, "not_in_public_listing", None
        return None, "listing_inconclusive", None
    posted = _parse(entry.get("at"))
    token = None
    for _page in range(RECHECK_LIST_PAGES):
        threads, token = g.call(LIST_UNITS, "commentThreads.list recheck-listing", cid,
                                g.api.comment_threads_page,
                                video_id=entry.get("video_id"), page_token=token,
                                order="time", max_results=100)
        for t in threads:
            if cid in (t.get("comment_id"), t.get("thread_id")):
                return True, "in_public_listing", t
        if not token:
            return False, "not_in_public_listing", None
        oldest = None
        for t in threads:
            try:
                when = _parse(t.get("published_at"))
            except ValueError:
                when = None
            if when and (oldest is None or when < oldest):
                oldest = when
        if oldest and posted and oldest < posted - RECHECK_LIST_SLACK:
            return False, "not_in_public_listing", None
    return None, "listing_inconclusive", None


def _check_batch(g, batch, now, budget):
    """Read one batch (<= 50) by id and return ``[(entry, label, check)]``.
    Raises on any API error or refusal: the caller records nothing of it."""
    ids = [e["comment_id"] for e, _l in batch]
    found = g.call(LIST_UNITS, "comments.list recheck", "%d ids" % len(ids),
                   g.api.comments_by_id, ids)
    tops = [e["comment_id"] for e, _l in batch
            if e.get("kind") != KIND_REPLY and e["comment_id"] in found]
    threads = {}
    if tops:
        threads = g.call(LIST_UNITS, "commentThreads.list recheck", "%d ids" % len(tops),
                         g.api.comment_threads_by_id, tops)
    results = []
    for e, label in batch:
        cid = e["comment_id"]
        c = found.get(cid)
        check = {"at": yt.utc_z(now),
                 "age_h": round((now - _parse(e["at"])).total_seconds() / 3600, 1),
                 "visible": False, "why": "not_returned",
                 "like_count": None, "reply_count": None}
        if c is not None:
            check["like_count"] = c.get("like_count")
            if e.get("kind") != KIND_REPLY:
                check["reply_count"] = (threads.get(cid) or {}).get("total_reply_count")
            status = c.get("moderation_status")
            if status:
                check["visible"] = status == MOD_PUBLISHED
                check["why"] = status
            elif budget["listings"] > 0:
                budget["listings"] -= 1
                visible, why, t = _in_listing(g, e)
                check["visible"], check["why"] = visible, why
                if t is not None and check["reply_count"] is None:
                    check["reply_count"] = t.get("total_reply_count")
            else:
                check["visible"], check["why"] = None, "listing_budget_spent"
        results.append((e, label, check))
    return results


def recheck_posted(profile, ctx, api, now):
    """The engage run's re-check step, after the posting part, under the same
    lock. Reads every due comment by id (see :func:`due_rechecks`), batched
    50 to a ``comments.list`` call of 1 unit, charged through ``_Google``.
    Returns ``(error or None, summary dict)``. A dry run makes no call. An
    error stops the step; checks already read are saved, the failed batch is
    not recorded and is due again next run."""
    ledger = load_ledger(profile)
    due = due_rechecks(ledger, now)
    info = {"due": len(due), "checked": 0, "visible": 0, "not_visible": 0,
            "unknown": 0, "error": None}
    if not due:
        return None, info
    counts = {label: sum(1 for _e, lab in due if lab == label) for label, _a in RECHECK_AGES}
    what = ", ".join("%d at %s" % (n, label) for label, n in counts.items() if n)
    if ctx.dry_run:
        ctx.emit("  WOULD RECHECK: %d posted comment(s) (%s); no call on a dry run"
                 % (len(due), what))
        return None, info
    problem = yt.comment_scope_problem(profile)
    if problem:
        info["error"] = problem
        ctx.emit("  RECHECK FAILED: %s; %d due comment(s) not read" % (problem, len(due)))
        return problem, info
    g = _Google(ctx, api, now)
    budget = {"listings": RECHECK_MAX_LISTINGS}
    error = None
    for i in range(0, len(due), RECHECK_BATCH):
        batch = due[i:i + RECHECK_BATCH]
        try:
            results = _check_batch(g, batch, now, budget)
        except (youtube_api.YouTubeApiError, EngageRefused) as exc:
            error = str(exc)
            break
        for e, label, check in results:
            e.setdefault("checks", {})[label] = check
            info["checked"] += 1
            v = check["visible"]
            info["visible" if v is True else "not_visible" if v is False else "unknown"] += 1
    if info["checked"]:
        save_ledger(profile, ledger)
    info["units"] = g.charged
    ctx.emit("  RECHECK: %d of %d due comment(s) read (%s): %d visible, %d not visible, "
             "%d unknown; %d unit(s)" % (info["checked"], len(due), what, info["visible"],
                                         info["not_visible"], info["unknown"], g.charged))
    if error:
        info["error"] = error
        ctx.emit("  RECHECK FAILED: %s; %d due comment(s) not recorded, due again next run"
                 % (error, len(due) - info["checked"]))
    return error, info


# ── engage-report (D-066 Q4) ────────────────────────────────────────────────

REPORT_TOP = 5
REPORT_TEXT_CHARS = 90
REPORT_KINDS = (KIND_VIDEO, KIND_REPLY, KIND_PINNED)


def _iso_week(dt):
    y, w, _d = _pt(dt).isocalendar()
    return "%d-W%02d" % (y, w)


def _latest_check(entry):
    checks = entry.get("checks") or {}
    for label, _a in reversed(RECHECK_AGES):
        if label in checks:
            return checks[label]
    return None


def report_data(ledger, posts, now, days=14):
    """The engage report as data, from a ledger dict and the store's posts
    dict. Pure: reads its arguments, writes nothing. ``None`` in a count means
    unknown (not checked yet, or the check could not tell), never zero."""
    since = now - timedelta(days=days)
    titles = {}
    for r in posts.values():
        yd = r.get("youtube") or {}
        if yd.get("video_id") and yd.get("title"):
            titles.setdefault(yd["video_id"], yd["title"])
    weeks = {}

    def week(label):
        return weeks.setdefault(label, {"kinds": {}, "gate_skips": {}})

    for e in ledger.get("comments") or []:
        if e.get("outcome") not in RECHECK_OUTCOMES:
            continue
        try:
            at = _parse(e.get("at"))
        except ValueError:
            continue
        if at is None or at < since:
            continue
        kind = e.get("kind") or "?"
        g = week(_iso_week(at))["kinds"].setdefault(kind, {
            "posted": 0, "held_at_post": 0,
            "visible": {label: {"yes": 0, "no": 0, "unknown": 0} for label, _a in RECHECK_AGES},
            "likes": 0, "likes_unknown": 0, "replies": 0, "replies_unknown": 0,
            "items": []})
        g["posted"] += 1
        if e.get("outcome") == POSTED_HELD:
            g["held_at_post"] += 1
        checks = e.get("checks") or {}
        for label, _a in RECHECK_AGES:
            v = (checks.get(label) or {}).get("visible")
            g["visible"][label]["yes" if v is True else "no" if v is False else "unknown"] += 1
        last = _latest_check(e) or {}
        likes, replies = last.get("like_count"), last.get("reply_count")
        if likes is None:
            g["likes_unknown"] += 1
        else:
            g["likes"] += likes
        if replies is None:
            g["replies_unknown"] += 1
        else:
            g["replies"] += replies
        rec = posts.get(e.get("key")) or {}
        g["items"].append({"score": (likes or 0) + (replies or 0), "likes": likes,
                           "replies": replies, "known": last != {},
                           "text": rec.get("comment") or "",
                           "title": titles.get(e.get("video_id")) or e.get("video_id") or "",
                           "comment_id": e.get("comment_id")})
    for r in posts.values():
        if r.get("trash_reason") != REASON_YOUTUBE_GATE:
            continue
        gate = (r.get("youtube") or {}).get("gate") or {}
        try:
            at = _parse(gate.get("at") or r.get("updated_at"))
        except ValueError:
            continue
        if at is None or at < since:
            continue
        skips = week(_iso_week(at))["gate_skips"]
        reason = r.get("skip_reason") or "unstated"
        skips[reason] = skips.get(reason, 0) + 1
    for w in weeks.values():
        for g in w["kinds"].values():
            known = [i for i in g["items"] if i["known"]]
            known.sort(key=lambda i: -i["score"])
            g["top"] = known[:REPORT_TOP]
            del g["items"]
    return {"since": yt.utc_z(since), "days": days, "weeks": weeks}


def _report_paths(profile):
    # Plain joins: nothing here creates a folder or a file.
    return ledger_path(profile), os.path.join(yt.channel_dir(profile), "posts_db.json")


def engage_report(profile, days=14, now=None, out=print):
    """``engage-report``: per ISO week (Pacific) and kind, what was posted and
    how it did at the 24 h and 72 h re-checks. Read only: no API call, no
    lock, no write. Returns ``(exit_code, data)``."""
    now = now or datetime.now(timezone.utc)
    tag = "engage-report %s" % profile
    lpath, spath = _report_paths(profile)
    try:
        ledger = yt.read_json(lpath, None)
        raw = yt.read_json(spath, {})
    except yt.YouTubeRefused as exc:
        out("%s: REFUSED: %s" % (tag, exc))
        return EXIT_REFUSED, None
    if ledger is None:
        out("%s: no engage ledger at %s; nothing posted yet" % (tag, lpath))
        return EXIT_OK, {"weeks": {}}
    posts = raw.get("posts") if isinstance(raw, dict) else None
    data = report_data(ledger, posts if isinstance(posts, dict) else {}, now, days)
    out("%s: last %d days (since %s). 'unknown' = not re-checked yet or the "
        "check could not tell; it is not zero." % (tag, days, _pt_label(_parse(data["since"]))))
    if not data["weeks"]:
        out("  nothing posted in that time")
    for wk in sorted(data["weeks"]):
        w = data["weeks"][wk]
        out("%s" % wk)
        for kind in sorted(w["kinds"], key=lambda k: (REPORT_KINDS + (k,)).index(k)):
            g = w["kinds"][kind]
            out("  %-6s posted %d (held at post %d)" % (kind, g["posted"], g["held_at_post"]))
            for label, _a in RECHECK_AGES:
                v = g["visible"][label]
                out("         visible at %s: %d yes, %d no, %d unknown"
                    % (label, v["yes"], v["no"], v["unknown"]))
            out("         likes %d%s, replies %d%s" % (
                g["likes"], " (+%d unknown)" % g["likes_unknown"] if g["likes_unknown"] else "",
                g["replies"],
                " (+%d unknown)" % g["replies_unknown"] if g["replies_unknown"] else ""))
            for i, t in enumerate(g["top"], 1):
                text = " ".join(t["text"].split())
                if len(text) > REPORT_TEXT_CHARS:
                    text = text[:REPORT_TEXT_CHARS - 3] + "..."
                out("         %d. %s likes, %s replies  %r  on %r" % (
                    i, "?" if t["likes"] is None else t["likes"],
                    "?" if t["replies"] is None else t["replies"], text, t["title"]))
        if w["gate_skips"]:
            out("  gate skips: " + ", ".join(
                "%s %d" % (r, n) for r, n in sorted(w["gate_skips"].items(),
                                                    key=lambda x: (-x[1], x[0]))))
    return EXIT_OK, data


# ── youtube-morning (Y2-S, DEC-076) ─────────────────────────────────────────

def waiting_drafts(store, approved=False):
    """GENERATED records by kind: drafted and not posted. By default only those
    with no approval, which are what the morning target counts (DEC-089):
    approved drafts waiting to post do not block new ones. ``approved=True``
    counts the approved ones instead."""
    out = {KIND_VIDEO: 0, KIND_REPLY: 0}
    for r in store.by_status(post_store.GENERATED):
        kind = (r.get("youtube") or {}).get("kind")
        if kind in out and post_store.is_approved(r) == approved:
            out[kind] += 1
    return out


def morning_limits(ledger, store, now):
    """``({kind: n}, counts)``: draft up to ``MORNING_VIDEO_DRAFTS`` video comments
    and ``MORNING_REPLY_DRAFTS`` replies, minus the drafts waiting for approval
    (approved ones are not counted), floored at 0."""
    waiting = waiting_drafts(store)
    approved = waiting_drafts(store, approved=True)
    cap = daily_cap(ledger, KIND_VIDEO, now)
    limits = {KIND_VIDEO: max(0, MORNING_VIDEO_DRAFTS - waiting[KIND_VIDEO]),
              KIND_REPLY: max(0, MORNING_REPLY_DRAFTS - waiting[KIND_REPLY])}
    counts = {"cap": cap, "video_target": MORNING_VIDEO_DRAFTS,
              "waiting_videos": waiting[KIND_VIDEO], "waiting_replies": waiting[KIND_REPLY],
              "approved_videos": approved[KIND_VIDEO],
              "approved_replies": approved[KIND_REPLY],
              "reply_target": MORNING_REPLY_DRAFTS}
    return limits, counts


#: Which exit wins when find and draft disagree: the most serious.
_EXIT_RANK = (EXIT_ERROR, EXIT_PRODUCTION_REFUSED, EXIT_REFUSED, EXIT_OK)


def morning(profile, dry_run=False, now=None, api=None, make_generator=None,
            out=print, scheduled=False):
    """:func:`grow_watch_list`, then :func:`find`, then :func:`draft` with
    :func:`morning_limits`. It never approves anything: drafts wait in Review for Jeff. A refusal or error in
    find is printed and draft still runs, as each does alone; the exit is the
    most serious of the two."""
    now = now or datetime.now(timezone.utc)
    tag = "youtube-morning %s%s" % (profile, " [dry-run]" if dry_run else "")
    summary = {"profile": profile, "command": "morning", "dry_run": dry_run}

    def refuse(msg):
        line = "%s: REFUSED: %s" % (tag, msg)
        logger.warning(line)
        out(line)
        summary["refused"] = msg
        return EXIT_REFUSED, summary
    try:
        cfg = engage_config(profile)
    except yt.YouTubeRefused as exc:
        return refuse(str(exc))
    if scheduled:
        why = scheduled_refusal(profile, cfg)
        if why:
            return refuse(why)
    # Growth first (R10, DEC-089). Its error or refusal is logged and find and
    # draft still run; it never changes the exit code.
    try:
        grow_code, summary["grow"] = grow_watch_list(profile, dry_run=dry_run, now=now,
                                                     api=api, out=out)
        if grow_code != EXIT_OK:
            out("%s: growth ended with exit %d; find and draft continue" % (tag, grow_code))
    except Exception as exc:   # noqa: BLE001 - logged, and find must still run
        logger.exception("%s: growth failed", tag)
        summary["grow"] = {"error": "%s: %s" % (type(exc).__name__, exc)}
        out("%s: growth failed (%s: %s); find and draft continue"
            % (tag, type(exc).__name__, exc))
    find_code, summary["find"] = find(profile, dry_run=dry_run, now=now, api=api, out=out)
    # R11: pinned-comment drafts for our videos that went public. Like growth,
    # its trouble is printed and never changes morning's exit.
    try:
        pin_code, summary["pinned"] = ys.create_pinned_drafts(profile, dry_run=dry_run,
                                                              now=now, api=api, out=out)
        if pin_code != EXIT_OK:
            out("%s: pinned drafts ended with exit %d; draft continues" % (tag, pin_code))
    except Exception as exc:   # noqa: BLE001 - logged, and draft must still run
        logger.exception("%s: pinned drafts failed", tag)
        summary["pinned"] = {"error": "%s: %s" % (type(exc).__name__, exc)}
        out("%s: pinned drafts failed (%s: %s); draft continues"
            % (tag, type(exc).__name__, exc))
    try:
        limits, counts = morning_limits(load_ledger(profile), load_store(profile), now)
    except yt.YouTubeRefused as exc:
        code, _s = refuse(str(exc))
        return min((find_code, code), key=_EXIT_RANK.index), summary
    summary.update(limits=limits, counts=counts)
    out("%s: cap %d; %d video draft(s) waiting of %d -> draft up to %d; "
        "%d reply draft(s) waiting of %d -> draft up to %d "
        "(approved drafts waiting to post are not counted: %d video, %d reply)"
        % (tag, counts["cap"], counts["waiting_videos"], counts["video_target"],
           limits[KIND_VIDEO], counts["waiting_replies"], counts["reply_target"],
           limits[KIND_REPLY], counts["approved_videos"], counts["approved_replies"]))
    draft_code, summary["draft"] = draft(profile, dry_run=dry_run, now=now, api=api,
                                         make_generator=make_generator, out=out,
                                         limits=limits)
    return min((find_code, draft_code), key=_EXIT_RANK.index), summary


# ── read-only status for the dashboard ──────────────────────────────────────

def status_view(profile, now=None):
    """Watch list, pacing and outcome counts, from local files only."""
    now = now or datetime.now(timezone.utc)
    view = {"configured": False, "watch_list": [], "error": None}
    try:
        cfg = engage_config(profile)
    except yt.YouTubeRefused as exc:
        view["error"] = str(exc)
        return view
    view.update(configured=True, channel_id=cfg.channel_id,
                channel_name=cfg.channel_name, channel_handle=cfg.channel_handle,
                watch_list=[dict(e, tier=entry_tier(e)) for e in cfg.watch_list],
                watch_target=cfg.watch_target, watch_max=WATCH_MAX,
                watch_collab=_tier_counts(cfg.watch_list)[0],
                watch_reach=_tier_counts(cfg.watch_list)[1],
                collab_goal=COLLAB_GOAL, read_per_run=FIND_CHANNELS_PER_RUN,
                token=yt.token_problem(profile) is None,
                comment_scope=yt.comment_scope_problem(profile) is None
                and yt.token_problem(profile) is None)
    try:
        ledger = load_ledger(profile)
    except yt.YouTubeRefused as exc:
        view["error"] = str(exc)
        return view
    counts = {}
    for c in ledger["comments"]:
        key = c.get("outcome") or "unknown"
        if c.get("ambiguous"):
            key = "failed_ambiguous"
        counts[key] = counts.get(key, 0) + 1
    view.update(pacing=pacing_status(ledger, now),
                next_allowed=yt.utc_z(next_allowed(ledger, now)),
                outcomes=counts,
                cap_today=daily_cap(ledger, KIND_VIDEO, now),
                used_today=used_today(ledger, KIND_VIDEO, now),
                replies_today=used_today(ledger, KIND_REPLY, now),
                reply_cap=REPLY_DAILY_CAP)
    return view
