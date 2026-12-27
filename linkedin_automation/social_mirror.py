"""social-mirror: each public YouTube Short to the profile's wired Instagram
and TikTok channels, one a day per platform (S1b, D-056, DEC-112(4)).

    uv run python tools/run_scheduled_posts.py social-mirror --profile P \\
        [--platform instagram|tiktok] [--dry-run]

``youtube-schedule`` runs it at its end (not on a dry run) when any platform
has a ``mirror`` section; its failure never changes that command's exit code.

**Config**, in the platform overlay (``scheduled_posting.platforms.instagram``
or ``.tiktok``), optional; with no ``mirror`` the platform is not mirrored::

    "mirror": {"from": "2027-01-05", "time_window": "17:00-19:00"}

``from`` is the first local publish date mirrored; ``time_window`` is a
literal window in the posting timezone (``buffer_client.window_spec``). A bad
value is a :class:`MirrorConfigError` naming the key.

**Per platform**, under the channel's publisher lock:

1. Resolve the channel the way every Buffer path does
   (``profile_manager.resolve_scheduled``); a platform that does not resolve
   queues nothing.
2. Candidates: YouTube items of the profile that are public now
   (``display_state`` is ``live``), published on or after ``from`` (local
   date), with a vertical mp4 in the item's current folder that is in no row
   of this platform's state. Oldest publish time first.
3. Queue at most one row per local day: if the platform already has a row
   dated today or later, nothing is queued (DEC-115). Otherwise the oldest
   candidate whose video and caption pass is queued for today in
   ``time_window``, or tomorrow once today's window has begun (DEC-115).
   Captions follow ``instagram-from-youtube``'s rules
   (``instagram_channel.caption_for``); one over the platform's limits is
   skipped with the reason, never trimmed.
4. Send: the platform's PENDING or HELD rows dated today or later go through
   ``csv_pipeline.schedule_pass``, which runs the channel's preflight, the
   production gate and the identity check, all as for any Buffer post.

A dry run reads only: it says what it would queue and sends nothing.
"""

import logging
import os
from datetime import datetime, timedelta, timezone

from . import buffer_client as bc
from . import channels
from . import csv_pipeline as cp
from . import image_host
from . import instagram_channel as ig
from . import platforms
from . import profile_manager as pm
from . import publisher_lock
from . import topup
from . import youtube_channel as yt

logger = logging.getLogger(__name__)

#: The platforms a YouTube Short can be mirrored to, in run order.
MIRROR_PLATFORMS = (platforms.INSTAGRAM, platforms.TIKTOK)
MIRROR_KEYS = frozenset({"from", "time_window"})

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REFUSED = 2


class MirrorConfigError(ValueError):
    """A ``mirror`` section that cannot be used, naming the key."""


# ── config ──────────────────────────────────────────────────────────────────

def mirror_config(profile_cfg, platform):
    """``{"from": date, "time_window": str}`` for the platform, or None when
    its overlay has no ``mirror``. Raises :class:`MirrorConfigError`."""
    overlay = ig._overlays(profile_cfg).get(platform)
    if not isinstance(overlay, dict) or "mirror" not in overlay:
        return None
    where = "scheduled_posting.platforms.%s.mirror" % platform
    raw = overlay["mirror"]
    if not isinstance(raw, dict):
        raise MirrorConfigError("%s must be an object with from and "
                                "time_window, got %r" % (where, raw))
    unknown = sorted(set(raw) - MIRROR_KEYS)
    if unknown:
        raise MirrorConfigError("%s has unknown key(s) %s; it takes only from "
                                "and time_window" % (where, ", ".join(unknown)))
    first = raw.get("from")
    try:
        if not isinstance(first, str):
            raise ValueError
        first_day = datetime.strptime(first.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise MirrorConfigError("%s.from must be a date YYYY-MM-DD, got %r"
                                % (where, first)) from None
    window = raw.get("time_window")
    literal = isinstance(window, str) and window.strip() not in bc.TIME_WINDOWS
    if not literal or bc.window_spec(window) is None:
        raise MirrorConfigError(
            "%s.time_window must be HH:MM-HH:MM with the end after the start "
            "(24-hour, posting timezone), got %r" % (where, window))
    return {"from": first_day, "time_window": window.strip()}


def mirrored_platforms(profile_cfg, only=None):
    """``[(platform, conf)]`` for each mirror platform with a ``mirror``
    section, in :data:`MIRROR_PLATFORMS` order. Raises
    :class:`MirrorConfigError` on a bad section."""
    out = []
    for platform in MIRROR_PLATFORMS:
        if only and platform != only:
            continue
        conf = mirror_config(profile_cfg, platform)
        if conf is not None:
            out.append((platform, conf))
    return out


def any_mirrored(profile_cfg):
    """Does any platform overlay carry a ``mirror`` key (valid or not)? A bad
    one still counts, so ``youtube-schedule`` runs the mirror and its refusal
    is printed rather than silently skipped."""
    overlays = ig._overlays(profile_cfg)
    return any(isinstance(overlays.get(p), dict) and "mirror" in overlays[p]
               for p in MIRROR_PLATFORMS)


# ── candidates and the one-a-day rule ───────────────────────────────────────

def _norm(path):
    return os.path.normcase(os.path.normpath(path)) if path else ""


def platform_videos(state, column):
    """Normalised video paths of every row in a platform's state."""
    return {_norm(str((rec.get("row") or {}).get(column) or "").strip())
            for rec in state.rows.values()} - {""}


def candidates(yt_state, ycfg, conf, have, now, tz):
    """``[(publish_at, item_id, mp4)]``, oldest first: items public now,
    published on or after ``conf["from"]`` (local date), with a vertical mp4
    whose path is not in ``have``. Items with no usable mp4 are left out
    (they are not public Shorts this mirror can post)."""
    found = []
    for item_id, rec in yt_state["items"].items():
        if yt.display_state(rec, now) != "live":
            continue
        when = yt.parse_instant(rec.get("publish_at"))
        if when is None or when.astimezone(tz).date() < conf["from"]:
            continue
        folder = yt.current_item_folder(rec, ycfg)
        if not folder or not os.path.isdir(folder):
            continue
        mp4, _reason = yt.find_vertical_mp4(folder, ycfg.video_suffix)
        if not mp4 or _norm(mp4) in have:
            continue
        found.append((when, item_id, mp4))
    found.sort(key=lambda c: (c[0], c[1]))
    return found


def row_on_or_after(state, day):
    """The date of a row in ``state`` dated ``day`` or later, or None."""
    for rec in state.rows.values():
        raw = str((rec.get("row") or {}).get("date") or "").strip()
        try:
            if datetime.strptime(raw, "%Y-%m-%d").date() >= day:
                return raw
        except ValueError:
            continue
    return None


def queue_day(conf, now, tz):
    """Today, or tomorrow once today's window has begun (a random minute is
    drawn across the whole window and a past one is refused, DEC-115)."""
    local = now.astimezone(tz)
    sh, sm, _eh, _em = bc.window_spec(conf["time_window"])
    if local.hour * 60 + local.minute >= sh * 60 + sm:
        return local.date() + timedelta(days=1)
    return local.date()


def _mirror_row(day, conf, post_text, tags, column, mp4, item_id):
    return {"date": day.isoformat(), "time_window": conf["time_window"],
            "post_text": post_text, "tags": tags, "topic": "",
            "image_path": "", "first_comment_link": "", column: mp4,
            "source_item": item_id}


def pick(candidates_, channel, builder, platform, day, conf):
    """``(row or None, item_id or None, skips)``: the first candidate whose
    video and caption pass, and ``(item_id, reason)`` for each one before it
    that did not."""
    skips = []
    for _when, item_id, mp4 in candidates_:
        try:
            image_host.read_video(mp4, channel.video_max_bytes)
        except image_host.ImageHostError as exc:
            skips.append((item_id, str(exc)))
            continue
        post_text, tags, reason = ig.caption_for(os.path.dirname(mp4), builder,
                                                 platform)
        if reason:
            skips.append((item_id, reason))
            continue
        return (_mirror_row(day, conf, post_text, tags, channel.video_column,
                            mp4, item_id), item_id, skips)
    return None, None, skips


def sendable(state, today):
    """PENDING or HELD rows dated ``today`` or later, earliest first."""
    out = []
    for rkey, rec in state.rows.items():
        if rec.get("status") not in (cp.PENDING, cp.HELD) or not rec.get("row"):
            continue
        raw = str(rec["row"].get("date") or "").strip()
        try:
            if datetime.strptime(raw, "%Y-%m-%d").date() < today:
                continue
        except ValueError:
            continue
        out.append((rkey, rec))
    out.sort(key=cp._waiting_sort_key)
    return [dict(rec["row"]) for _k, rec in out]


# ── the command ─────────────────────────────────────────────────────────────

def run(profile, platform=None, dry_run=False, now=None, out=print,
        schedule_kw=None):
    """The ``social-mirror`` command. Returns ``(exit_code, summary)``.

    ``schedule_kw`` is passed to ``schedule_pass`` (tests give it fakes for
    the transport)."""
    now = now or datetime.now(timezone.utc)
    tag = "social-mirror %s%s" % (profile, " [dry-run]" if dry_run else "")
    summary = {"profile": profile, "dry_run": dry_run, "platforms": {}}

    def refuse(msg):
        line = "%s: REFUSED: %s" % (tag, msg)
        logger.warning(line)
        out(line)
        summary["refused"] = msg
        return EXIT_REFUSED, summary

    if platform and platform not in MIRROR_PLATFORMS:
        return refuse("--platform must be one of %s, got %r"
                      % (", ".join(MIRROR_PLATFORMS), platform))
    profile_cfg = pm.get_profile_config(profile)
    try:
        wired = mirrored_platforms(profile_cfg, only=platform)
    except MirrorConfigError as exc:
        return refuse(str(exc))
    if not wired:
        line = ("%s: no platform is wired for mirroring (no "
                "scheduled_posting.platforms.<%s>.mirror); nothing to do"
                % (tag, "|".join(MIRROR_PLATFORMS)))
        out(line)
        return EXIT_OK, summary
    try:
        ycfg = yt.youtube_config(profile, profile_cfg)
        builder = ig.caption_builder(ycfg)
        yt_state = yt.load_state(profile)
    except (yt.YouTubeRefused, ig.InstagramRefused) as exc:
        return refuse(str(exc))

    tz = bc.posting_timezone()
    code = EXIT_OK
    for name, conf in wired:
        pcode, psum = _one_platform(profile, name, conf, ycfg, builder, yt_state,
                                    now, tz, dry_run, out, schedule_kw)
        summary["platforms"][name] = psum
        code = max(code, pcode)
        out("%s: %s queued %d, sent %d, skipped %d%s"
            % (tag, name, psum["queued"], psum["sent"], len(psum["skipped"]),
               " (refused: %s)" % psum["refused"] if psum.get("refused") else ""))
    return code, summary


def _one_platform(profile, platform, conf, ycfg, builder, yt_state, now, tz,
                  dry_run, out, schedule_kw):
    psum = {"queued": 0, "sent": 0, "skipped": [], "refused": None,
            "mirrored": None, "failed": []}

    def refused(code, msg):
        psum["refused"] = msg
        logger.warning("social-mirror %s/%s refused: %s", profile, platform, msg)
        return code, psum

    try:
        resolved = pm.resolve_scheduled(profile, platform)
    except pm.ScheduledConfigError as exc:
        return refused(EXIT_REFUSED, str(exc))
    channel_id = resolved.get("channel_id")
    if not channel_id:
        return refused(EXIT_REFUSED, "no buffer_channel_id for %s/%s"
                       % (profile, platform))
    if topup.drain_is_on(pm.get_profile_config(profile), resolved):
        return refused(EXIT_REFUSED, "the post drain is on for profile %r; two "
                       "publishers must never feed one channel" % profile)

    channel = channels.get(platform)
    state = cp.PipelineState(profile_name=profile, platform=platform)
    holder = "social-mirror %s/%s%s" % (profile, platform,
                                        " dry-run" if dry_run else "")
    try:
        with publisher_lock.channel_lock(state.path, holder):
            state.reload()
            return _locked(profile, platform, conf, ycfg, builder, yt_state,
                           now, tz, dry_run, out, schedule_kw, psum, resolved,
                           channel, state)
    except publisher_lock.PublisherBusy as exc:
        return refused(EXIT_REFUSED, str(exc))


def _locked(profile, platform, conf, ycfg, builder, yt_state, now, tz, dry_run,
            out, schedule_kw, psum, resolved, channel, state):
    today = now.astimezone(tz).date()
    existing = row_on_or_after(state, today)
    if existing:
        logger.info("social-mirror %s/%s: a row is already dated %s; nothing "
                    "queued", profile, platform, existing)
    else:
        day = queue_day(conf, now, tz)
        found = candidates(yt_state, ycfg, conf,
                           platform_videos(state, channel.video_column), now, tz)
        row, item_id, skips = pick(found, channel, builder, platform, day, conf)
        for sid, reason in skips:
            out("  SKIP %s %s: %s" % (platform, sid, reason))
        psum["skipped"] = skips
        if row is not None:
            if not dry_run:
                accepted, rejected, dupes, _warn = cp.queue_rows(
                    [row], state, now=now, tz=tz)
                if rejected or not accepted:
                    reason = "; ".join(
                        [str(e) for r in rejected for e in r.get("errors") or []]
                        + [str(d.get("reason")) for d in dupes])
                    psum["skipped"].append((item_id, reason or "not queued"))
                    out("  SKIP %s %s: %s" % (platform, item_id, reason))
                    row = None
            if row is not None:
                psum["queued"] = 1
                psum["mirrored"] = item_id
                out("  MIRROR %s %s: %s%s" % (platform, row["date"], item_id,
                                              " (dry run)" if dry_run else ""))
    if dry_run:
        return EXIT_OK, psum

    rows = sendable(state, today)
    if not rows:
        return EXIT_OK, psum
    try:
        results = cp.schedule_pass(
            rows, resolved["channel_id"], state, key=resolved.get("api_key"),
            profile_name=profile, platform=platform,
            identity_slug=resolved.get("identity_slug"), allow_production=False,
            now=now, **(schedule_kw or {}))
    except pm.ProductionAccessRefused as exc:
        psum["refused"] = str(exc)
        return EXIT_REFUSED, psum
    except cp.IdentityRefused as exc:   # PreflightRefused is one too
        psum["refused"] = str(exc)
        return EXIT_REFUSED, psum
    psum["sent"] = sum(1 for r in results if r.get("status") == cp.SCHEDULED
                       and not r.get("note"))
    psum["failed"] = [(r.get("key"), r.get("stage"), r.get("errors"))
                      for r in results if r.get("status") == cp.FAILED]
    for key, stage, errors in psum["failed"]:
        out("  FAILED %s %s at %s: %s" % (platform, key, stage,
                                          "; ".join(errors or [])))
    return (EXIT_ERROR if psum["failed"] else EXIT_OK), psum

