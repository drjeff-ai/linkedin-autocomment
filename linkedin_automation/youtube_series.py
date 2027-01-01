"""YouTube series: order, links, playlists, pinned comments (R11, D-044, DEC-091).

The series fields themselves (``series_key``, ``series_name``, ``part``,
``part_total``, ``pinned_comment``) are parsed at intake and backfilled by
:func:`youtube_channel.backfill_series`. This module acts on them:

* :func:`move_dates` is the date-move primitive (D-045 reuses it). It changes
  ``publish_at`` on YouTube (``videos.update part=status``) for uploaded items
  and in the state for the rest, latest new date first. Every refusal happens
  before any call. A batch is written to the state before the first update and
  cleared when the last one lands, so a run that stops part way can be
  finished by :func:`replan`, which plans from the batch's original dates.
* :func:`replan` puts the future, not-yet-public items in plan order
  (DEC-091(2)) over the same slots they already hold, and moves only the
  items whose date changes.
* :func:`fill_links` fills ``[LINK FULL VIDEO]``, ``[LINK PART N]`` and
  ``[LINK NEXT PART]`` once the target has a video id, then runs
  :func:`guard_links`: a placeholder still in an uploaded video's description
  3 hours before it publishes has its line removed (``link_unresolved_removed``).
* :func:`sync_playlists` keeps one public playlist per series or group.
* :func:`create_pinned_drafts` turns a public video's ``## Pinned comment``
  into an unapproved draft in the YouTube store, kind ``pinned``. Jeff
  approves it in Review; ``youtube_engage`` posts it.
* :func:`studio_checklist` lists what only YouTube Studio can do: pin the
  posted comments, and set each part's related video to its full story.

Every Google call is charged to the quota ledger and logged to the paid-call
ledger before it is made, and none is retried.
"""

import logging
import math
import os
from datetime import datetime, timedelta, timezone

from . import platforms
from . import post_store
from . import youtube_api
from . import youtube_channel as yt
from . import youtube_posting

logger = logging.getLogger(__name__)

#: No item publishing sooner than this moves, and no item moves to a time
#: sooner than this (DEC-091(2)).
LOCK_AHEAD = timedelta(hours=2)
#: A placeholder still unresolved this close to publishing loses its line.
GUARD_AHEAD = timedelta(hours=3)
#: A pinned draft waits this long after publish for its links, then drops them.
PINNED_WAIT = timedelta(days=3)

UPDATE_UNITS = 50       # videos.update
INSERT_UNITS = 50       # playlists.insert, playlistItems.insert
LIST_UNITS = 1          # videos.list, playlists.list, playlistItems.list
READ_BATCH = 50         # ids per videos.list
#: The move reason youtube-retime writes (T1, D-063); its batch is finished by
#: youtube-retime, never youtube-replan.
RETIME_REASON = "retime"

#: Every status field ``videos.update`` writes. The rest are read-only.
WRITABLE_STATUS = ("privacyStatus", "publishAt", "license", "embeddable",
                   "publicStatsViewable", "selfDeclaredMadeForKids",
                   "containsSyntheticMedia")

KIND_PINNED = "pinned"
PINNED_PREFIX = "pinned:"
REASON_LINK_REMOVED = "link_unresolved_removed"
CHECKLIST_NAME = "studio_checklist.json"
STUDIO_URL = "https://studio.youtube.com/video/%s/%s"


class OverBudget(yt.YouTubeRefused):
    """The next call would cross the day's limit (or the comment reserve)."""


# ── the Google session ──────────────────────────────────────────────────────

class _Session:
    """One run's Google session for the channel: built on the first call,
    identity-checked (``channels.list mine``, 1 unit) before anything else,
    and every call charged to both ledgers first.

    ``use_reserve`` False keeps DEC-088's comment reserve unspent."""

    def __init__(self, profile, cfg, api, now, use_reserve=False):
        self.profile = profile
        self.cfg = cfg
        self.api = api
        self.now = now
        self.use_reserve = use_reserve
        self.quota = yt.load_quota(profile)
        self._service = None

    @property
    def connected(self):
        return self._service is not None

    def used(self):
        return yt.quota_used(self.quota, yt.quota_day(self.now))

    def room(self, use_reserve=None):
        """Units this session may still spend today."""
        keep = 0 if (self.use_reserve if use_reserve is None else use_reserve) \
            else self.cfg.engage_reserve
        return self.cfg.daily_limit - keep - self.used()

    @property
    def service(self):
        """The connected, identity-checked Google service (connects once)."""
        self._connect()
        return self._service

    def cost(self, units):
        """``units`` plus the identity check if it has not run yet."""
        return units + (0 if self.connected else yt.CHANNEL_CHECK_UNITS)

    def can(self, units, use_reserve=None):
        return self.cost(units) <= self.room(use_reserve)

    def _connect(self):
        if self._service is not None:
            return
        problem = yt.token_problem(self.profile)
        if problem:
            raise yt.YouTubeRefused(problem)
        service, found = yt._connect(self.profile, self.cfg, self.quota, self.now, self.api)
        if found != self.cfg.channel_id:
            raise yt.YouTubeRefused("the token answers for channel %s, not the "
                                    "configured %s; nothing was changed"
                                    % (found, self.cfg.channel_id))
        self._service = service

    def call(self, units, op, item, fn, *args, use_reserve=None):
        if not self.can(units, use_reserve):
            raise OverBudget("quota: %d of %d used on %s; %s needs %d more and would "
                             "pass %s" % (self.used(), self.cfg.daily_limit,
                                          yt.quota_day(self.now), op, self.cost(units),
                                          "the daily limit"
                                          if (use_reserve or self.use_reserve)
                                          else "the %d kept for comments"
                                          % self.cfg.engage_reserve))
        self._connect()
        try:
            yt.charge(self.profile, self.quota, self.now, units, op, item,
                      limit=self.cfg.daily_limit)
        except yt.YouTubeRefused as exc:
            raise OverBudget("%s; %s was not called" % (exc, op))
        yt.log_paid_call("%s%s, %d quota units" % (op, " " + item if item else "", units),
                         now=self.now)
        return fn(self._service, *args)


def _read_statuses(session, ids, use_reserve=None):
    """``{video_id: status}`` for ``ids``, 50 to a ``videos.list`` (1 unit each)."""
    found = {}
    for i in range(0, len(ids), READ_BATCH):
        chunk = ids[i:i + READ_BATCH]
        found.update(session.call(LIST_UNITS, "videos.list status", None,
                                  session.api.video_statuses, chunk,
                                  use_reserve=use_reserve))
    return found


def _label(iso, cfg):
    return yt._local_label(iso, cfg.tz)


# ── move_dates (the primitive D-045 reuses) ─────────────────────────────────

def move_units(n_uploaded, connected=False):
    """Units for moving ``n_uploaded`` uploaded items: the identity check, one
    ``videos.list`` per 50, and one ``videos.update`` each. Zero for none."""
    if not n_uploaded:
        return 0
    return ((0 if connected else yt.CHANNEL_CHECK_UNITS)
            + math.ceil(n_uploaded / READ_BATCH) * LIST_UNITS
            + n_uploaded * UPDATE_UNITS)


def check_moves(state, moves, now, session=None, cfg=None):
    """``[(item_id, old_iso, new_iso)]`` for ``moves`` (``[(item_id,
    publish_at)]``), or raises :class:`youtube_channel.YouTubeRefused` naming
    the first problem. Local checks only; nothing is called."""
    if not moves:
        return []
    seen, out = set(), []
    for item_id, new in moves:
        if item_id in seen:
            raise yt.YouTubeRefused("%s is moved twice in one batch" % item_id)
        seen.add(item_id)
        rec = state["items"].get(item_id)
        if rec is None:
            raise yt.YouTubeRefused("no item %s" % item_id)
        try:
            when = yt.parse_instant(new)
            old = yt.parse_instant(rec.get("publish_at"))
        except ValueError as exc:
            raise yt.YouTubeRefused("%s: bad publish_at: %s" % (item_id, exc))
        if when is None:
            raise yt.YouTubeRefused("%s: no new publish_at" % item_id)
        if when - now < LOCK_AHEAD:
            raise yt.YouTubeRefused("%s: the new time %s is under 2 hours away"
                                    % (item_id, yt.utc_z(when)))
        if rec.get("status") == yt.ATTEMPTING:
            raise yt.YouTubeRefused("%s: its upload is not resolved" % item_id)
        if rec.get("status") == yt.RETIRED:
            raise yt.YouTubeRefused("%s is retired; it never moves" % item_id)
        if yt.display_state(rec, now) == "live":
            raise yt.YouTubeRefused("%s is public" % item_id)
        if old is not None and old - now < LOCK_AHEAD:
            raise yt.YouTubeRefused("%s publishes within 2 hours (%s)"
                                    % (item_id, yt.utc_z(old)))
        out.append((item_id, rec.get("publish_at"), yt.utc_z(when)))
    # A Short and a long video may share an instant (D-064: one a day per
    # format); two of one format may not, and two long videos never share a
    # local day.
    cfg = cfg or (session.cfg if session is not None else None)
    final, long_days = {}, {}
    moved = {i: new for i, _old, new in out}
    for item_id, rec in state["items"].items():
        iso = moved.get(item_id, rec.get("publish_at"))
        when = yt.parse_instant(iso) if iso else None
        if when is None:
            continue
        lane = yt.item_format(rec)
        other = final.get((lane, when))
        if other is not None:
            raise yt.YouTubeRefused("%s and %s would share the slot %s"
                                    % (other, item_id, yt.utc_z(when)))
        final[(lane, when)] = item_id
        if lane == yt.FORMAT_LONG and cfg is not None and rec.get("status") != yt.RETIRED:
            long_days.setdefault(when.astimezone(cfg.tz).date(), []).append(item_id)
    for day, ids in sorted(long_days.items()):
        # Only a day this batch puts a long video on is refused.
        if len(ids) > 1 and any(i in moved for i in ids):
            raise yt.YouTubeRefused("%s would put two long videos on %s; one a day"
                                    % (" and ".join(sorted(ids)), day.isoformat()))
    if session is not None:
        n_up = sum(1 for i, _o, _n in out if state["items"][i].get("video_id"))
        units = move_units(n_up, session.connected)
        if units > session.room():
            raise OverBudget("quota: the batch needs %d units and %d are left today "
                             "(%d of %d used%s); nothing was moved"
                             % (units, max(session.room(), 0), session.used(),
                                session.cfg.daily_limit,
                                "" if session.use_reserve else
                                ", %d kept for comments" % session.cfg.engage_reserve))
    return out


def _status_body(current, new_iso):
    """The full writable status, as read, with ``private`` and the new time."""
    body = {k: current[k] for k in WRITABLE_STATUS if k in current}
    body["privacyStatus"] = "private"
    body["publishAt"] = new_iso
    if "selfDeclaredMadeForKids" not in body:
        kids = current.get("madeForKids")
        body["selfDeclaredMadeForKids"] = kids if isinstance(kids, bool) else False
    return body


def apply_moves(profile, cfg, state, moves, session, now, out, dry_run=False,
                reason="move", replace_batch=False):
    """Move ``moves`` (``[(item_id, publish_at)]``) inside a held channel lock.
    Returns a summary dict; raises ``YouTubeRefused`` for a refusal, which
    always comes before any call or write."""
    pending = state.get("move_batch")
    if pending and not replace_batch:
        left = sum(1 for m in pending.get("moves", []) if not m.get("done"))
        raise yt.YouTubeRefused("an earlier move batch stopped part way (%d move(s) not "
                                "made); run youtube-replan to finish it" % left)
    checked = check_moves(state, moves, now, session=session, cfg=cfg)
    up = [i for i, _o, _n in checked if state["items"][i].get("video_id")]
    units = move_units(len(up), session.connected)
    summary = {"moves": [list(x) for x in checked], "units": units, "moved": [],
               "stopped": None}
    order = sorted(checked, key=lambda x: x[2], reverse=True)
    for item_id, old, new in order:
        out("  %s: %s  %s -> %s%s" % (
            "WOULD MOVE" if dry_run else "MOVE", item_id, _label(old, cfg),
            _label(new, cfg), "" if state["items"][item_id].get("video_id")
            else " (not uploaded: state only)"))
        day = held_day_of(state, cfg, new, state["items"][item_id])
        if day is not None:
            out("  %s: %s  (%r), %s takes it" % (
                "WOULD CLEAR HOLD" if dry_run else "CLEAR HOLD", day.isoformat(),
                yt.held_dates(state)[day.isoformat()], item_id))
    if dry_run or not checked:
        out("  %d move(s), %d quota unit(s)%s" % (len(checked), units,
                                                  " (dry run)" if dry_run else ""))
        if not checked and pending and not dry_run:
            state["move_batch"] = None
            yt.save_state(profile, state)
        return summary
    statuses = {}
    if up:
        try:
            statuses = _read_statuses(session, [state["items"][i]["video_id"] for i in up])
        except youtube_api.YouTubeApiError as exc:
            summary["stopped"] = {"item": None, "error": str(exc)}
            out("  STOP before any move: %s" % exc)
            return summary
        for item_id in up:
            vid = state["items"][item_id]["video_id"]
            st = statuses.get(vid)
            if st is None:
                raise yt.YouTubeRefused("%s: YouTube does not return video %s; nothing "
                                        "was moved" % (item_id, vid))
            if st.get("privacyStatus") != "private":
                raise yt.YouTubeRefused("%s is %s on YouTube; nothing was moved"
                                        % (item_id, st.get("privacyStatus")))
            if not st.get("publishAt"):
                raise yt.YouTubeRefused("%s is private with no publish time on YouTube; "
                                        "nothing was moved" % item_id)
    state["move_batch"] = {"started_at": yt.utc_z(now), "reason": reason,
                           "moves": [{"id": i, "from": o, "to": n, "done": False}
                                     for i, o, n in order]}
    yt.save_state(profile, state)
    for entry in state["move_batch"]["moves"]:
        item_id, old, new = entry["id"], entry["from"], entry["to"]
        rec = state["items"][item_id]
        if rec.get("video_id"):
            body = _status_body(statuses[rec["video_id"]], new)
            try:
                session.call(UPDATE_UNITS, "videos.update status", item_id,
                             session.api.update_video_status, rec["video_id"], body)
            except (youtube_api.YouTubeApiError, OverBudget) as exc:
                summary["stopped"] = {"item": item_id, "error": str(exc)}
                out("  STOP: %s  (%s); the moves already made stand, and "
                    "youtube-replan finishes the batch" % (item_id, exc))
                logger.warning("move stopped at %s: %s", item_id, exc)
                return summary
        rec["publish_at"] = new
        rec.setdefault("moves", []).append({"at": yt.utc_z(now), "from": old, "to": new,
                                            "reason": reason})
        day = held_day_of(state, cfg, new, state["items"][item_id])
        if day is not None:
            label = yt.clear_hold(state, day)
            out("  HOLD CLEARED: %s  (%r), %s takes it" % (day.isoformat(), label, item_id))
        rec["updated_at"] = yt.utc_z(now)
        entry["done"] = True
        yt.save_state(profile, state)
        summary["moved"].append(item_id)
        line = "  MOVED: %s  %s -> %s" % (item_id, _label(old, cfg), _label(new, cfg))
        out(line)
        logger.info(line.strip())
    state["move_batch"] = None
    yt.save_state(profile, state)
    return summary


def held_day_of(state, cfg, iso, rec=None):
    """The held local date whose normal slot ``iso`` is, or None (R14). Only a
    normal slot fills a held day; an extra at ``extra_time`` does not, and
    neither does a long video (``rec``, D-064): a hold keeps a Short's day."""
    when = yt.parse_instant(iso)
    if when is None or (rec is not None and yt.is_long(rec)):
        return None
    day = when.astimezone(cfg.tz).date()
    if not yt.is_held(state, day):
        return None
    for index in range(cfg.per_day):
        if _utc(yt.slot_time(day, cfg, index)) == _utc(when):
            return day
    return None


def move_dates(profile, moves, dry_run=False, now=None, api=None, out=print,
               use_reserve=False, reason="move"):
    """Move each ``(item_id, publish_at)`` in ``moves``. Uploaded items move on
    YouTube (``videos.update part=status``, private with the new publishAt,
    every other writable field as read); the rest move in the state only.

    Refuses the whole batch, before any call, when a new time is under 2 hours
    away, an item is public or publishes within 2 hours, two items would share
    a slot, or the units do not fit today (``use_reserve`` lets the batch use
    DEC-088's comment reserve; DEC-092(5) is the caller that may)."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        state = yt.load_state(profile)
        session = _Session(profile, cfg, api, now, use_reserve=use_reserve)
        result = apply_moves(profile, cfg, state, moves, session, now, out,
                             dry_run=dry_run, reason=reason)
        summary.update(result)
        out("%s: %s %d of %d, %d quota units%s" % (
            tag, "would move" if dry_run else "moved",
            len(result["moves"]) if dry_run else len(result["moved"]),
            len(result["moves"]), result["units"], ", stopped" if result["stopped"] else ""))
        return (yt.EXIT_ERROR if result["stopped"] else yt.EXIT_OK), summary

    return yt._run(profile, "move", dry_run, out, body)


# ── replan ──────────────────────────────────────────────────────────────────

def plan_replan(state, cfg, now):
    """``[(item_id, old_iso, new_iso)]``: the moves that put every
    not-yet-public item publishing more than 2 hours from now into plan order
    over the same slots. An unfinished move batch's items count at the date
    they had before it, so a rerun completes it."""
    batch = state.get("move_batch") or {}
    original = {m["id"]: m["from"] for m in batch.get("moves", []) if m.get("from")}
    cands = []
    for item_id, rec in state["items"].items():
        if rec.get("status") in (yt.ATTEMPTING, yt.RETIRED) \
                or yt.display_state(rec, now) == "live":
            continue
        if rec.get("topical"):
            # R12: a topical video keeps the date Jeff gave it (DEC-092); the
            # others fill the slots around it.
            continue
        if yt.is_long(rec):
            # D-064: a long video stays in its own lane on its own date; the
            # Shorts are dealt over Short slots only.
            continue
        cur = yt.parse_instant(rec.get("publish_at"))
        slot = yt.parse_instant(original.get(item_id, rec.get("publish_at")))
        if cur is None or slot is None:
            continue
        if cur - now <= LOCK_AHEAD or slot - now <= LOCK_AHEAD:
            continue
        if yt.is_held(state, slot.astimezone(cfg.tz).date()):
            # R14: a held day is taken; replan never deals it out.
            continue
        cands.append((rec, slot))
    cache = {}
    order = sorted((r for r, _s in cands),
                   key=lambda r: yt.plan_sort_key(r, state, cfg.item_prefix, cache))
    slots = sorted(s for _r, s in cands)
    moves = []
    for rec, slot in zip(order, slots):
        new = yt.utc_z(slot)
        if yt.parse_instant(rec["publish_at"]) != slot:
            moves.append((rec["id"], rec["publish_at"], new))
    return moves


def replan(profile, dry_run=False, now=None, api=None, out=print):
    """``youtube-replan``: put the future items in series order (DEC-091(2))
    through :func:`move_dates`'s checks. Only changed items are moved."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        state = yt.load_state(profile)
        if (state.get("move_batch") or {}).get("reason") == RETIME_REASON:
            # plan_replan plans from a batch's old dates, which would undo
            # the re-times already made (D-063).
            return refuse(yt.EXIT_REFUSED, "an earlier youtube-retime batch stopped "
                          "part way; run youtube-retime to finish it")
        plan = plan_replan(state, cfg, now)
        session = _Session(profile, cfg, api, now)
        if state.get("move_batch"):
            out("  an earlier move batch stopped part way; this plan finishes it")
        result = apply_moves(profile, cfg, state, [(i, n) for i, _o, n in plan],
                             session, now, out, dry_run=dry_run, reason="replan",
                             replace_batch=True)
        summary.update(result)
        if not plan:
            out("%s: already in order; nothing to move" % tag)
            return yt.EXIT_OK, summary
        out("%s: %s %d of %d, %d quota units%s" % (
            tag, "would move" if dry_run else "moved",
            len(plan) if dry_run else len(result["moved"]), len(plan), result["units"],
            ", stopped" if result["stopped"] else ""))
        return (yt.EXIT_ERROR if result["stopped"] else yt.EXIT_OK), summary

    return yt._run(profile, "replan", dry_run, out, body)


# ── retime (T1, D-063, DEC-125) ─────────────────────────────────────────────
#
# A new ``publish_time`` changes where :func:`youtube_channel.slot_time` puts a
# day's slots, but nothing already dated follows it: :func:`plan_replan` deals
# the existing instants out again (it reorders, never re-times). ``retime``
# moves each future item to its day's slot at the configured time, same local
# date, same order, through :func:`apply_moves`.

def _pt_utc(iso, cfg):
    """``Thu 2027-01-01 05:30 PST (13:30Z)``: the profile's zone, then UTC."""
    when = yt.parse_instant(iso)
    return "%s (%sZ)" % (_label(iso, cfg), when.strftime("%H:%M"))


def _retime_hold(rec, old, new, now):
    """Why ``rec`` (from ``old`` to ``new``) cannot be re-timed now, or None.
    The same refusals :func:`check_moves` makes, so a held item never refuses
    the batch."""
    if rec.get("status") == yt.ATTEMPTING:
        return "its upload is not resolved"
    if rec.get("status") == yt.RETIRED:
        return "retired; it never moves"
    if yt.display_state(rec, now) == "live":
        return "public"
    if new <= now:
        return "the new time %s is past" % yt.utc_z(new)
    if new - now < LOCK_AHEAD:
        return "the new time %s is under 2 hours away" % yt.utc_z(new)
    if old - now < LOCK_AHEAD:
        return "it publishes within 2 hours"
    return None


def plan_retime(state, cfg, now, through=None):
    """``(moves, held, later)`` for putting every item with a future
    ``publish_at`` at ``slot_time(its local date, cfg, its slot index)``.

    An item's slot index is its place among that day's dated items of its
    format, by time (D-064: a long video has its own one-a-day lane, so it
    re-times to the day's first slot time beside the Short).
    ``moves`` is ``[(item_id, old_iso, new_iso)]``; ``held`` is ``[(item_id,
    old_iso, reason)]`` for an item that keeps its time; ``later`` counts the
    items dated after ``through`` (a local date), left alone."""
    by_day = {}
    for item_id, rec in state["items"].items():
        when = yt.parse_instant(rec.get("publish_at"))
        if when is not None:
            key = (when.astimezone(cfg.tz).date(), yt.item_format(rec))
            by_day.setdefault(key, []).append((when, item_id))
    moves, held, later = [], [], 0
    for key in sorted(by_day):
        day, lane = key
        per_day = 1 if lane == yt.FORMAT_LONG else cfg.per_day
        if not any(w > now for w, _i in by_day[key]):
            continue
        if through is not None and day > through:
            later += sum(1 for w, _i in by_day[key] if w > now)
            continue
        ranked = sorted(by_day[key])
        day_moves, day_held = [], []
        for index, (old, item_id) in enumerate(ranked):
            if old <= now:
                continue
            rec = state["items"][item_id]
            if index >= per_day:
                day_held.append((item_id, rec["publish_at"],
                                 "%svideo %d of its day; per_day is %d"
                                 % ("long " if lane == yt.FORMAT_LONG else "",
                                    index + 1, per_day)))
                continue
            new = _utc(yt.slot_time(day, cfg, index))
            if new == old:
                continue
            reason = _retime_hold(rec, old, new, now)
            if reason:
                day_held.append((item_id, rec["publish_at"], reason))
            else:
                day_moves.append((item_id, rec["publish_at"], yt.utc_z(new)))
        # Never change the day's order: with a sibling held at its old time,
        # a moved item could pass it. Then the whole day keeps its times.
        final = {i: yt.parse_instant(n) for i, _o, n in day_moves}
        after = [i for _w, i in sorted((final.get(i, w), i) for w, i in ranked)]
        if after != [i for _w, i in ranked]:
            day_held += [(i, o, "another video that day keeps its time; order kept")
                         for i, o, _n in day_moves]
            day_moves = []
        moves += day_moves
        held += day_held
    return moves, held, later


def parse_through(value):
    """``--through``: None, a date, or ``YYYY-MM-DD`` as a date. Raises
    ``ValueError`` for anything else."""
    if value is None or (hasattr(value, "year") and not isinstance(value, datetime)):
        return value
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("--through must be YYYY-MM-DD, got %r" % (value,))


def retime(profile, dry_run=False, through=None, now=None, api=None, out=print):
    """``youtube-retime``: move each future item to its day's slot at the
    profile's ``publish_time`` (DEC-125), same date and order, through
    :func:`apply_moves` (lock, move batch, quota charged before each call,
    ledger, one ``videos.update`` per uploaded item, state only otherwise).
    ``through`` (a date or ``YYYY-MM-DD``) limits it to items dated on or
    before that local day. The comment reserve stays unspent."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api
    through = parse_through(through)

    def body(cfg, summary, tag, refuse):
        state = yt.load_state(profile)
        moves, held, later = plan_retime(state, cfg, now, through)
        n_up = sum(1 for i, _o, _n in moves if state["items"][i].get("video_id"))
        units = move_units(n_up)
        summary.update(moves=[list(m) for m in moves], held=[list(h) for h in held],
                       later=later, units=units, moved=[], stopped=None)
        for item_id, old, new in moves:
            out("  %s: %s  %s -> %s%s" % (
                "WOULD RETIME" if dry_run else "RETIME", item_id, _pt_utc(old, cfg),
                _pt_utc(new, cfg), "" if state["items"][item_id].get("video_id")
                else " (not uploaded: state only)"))
        for item_id, old, reason in held:
            out("  HELD: %s keeps %s (%s)" % (item_id, _pt_utc(old, cfg), reason))
        if later:
            out("  %d item(s) dated after %s left for a later run (--through)"
                % (later, through.isoformat()))
        if not moves:
            out("%s: nothing to re-time; %d held, 0 quota units" % (tag, len(held)))
            return yt.EXIT_OK, summary
        session = _Session(profile, cfg, api, now)
        # A stopped retime batch is finished by planning again from the
        # current state (its moved items are already at their new time); any
        # other unfinished batch refuses in apply_moves.
        pending = state.get("move_batch") or {}
        try:
            result = apply_moves(profile, cfg, state, [(i, n) for i, _o, n in moves],
                                 session, now, out, dry_run=dry_run, reason=RETIME_REASON,
                                 replace_batch=pending.get("reason") == RETIME_REASON)
        except OverBudget as exc:
            raise OverBudget("%s; --through YYYY-MM-DD re-times fewer days" % exc)
        summary.update(units=result["units"], moved=result["moved"],
                       stopped=result["stopped"])
        if not dry_run:
            for item_id, old, new in moves:
                if item_id in result["moved"]:
                    out("  moved: %s  %s -> %s" % (item_id, _pt_utc(old, cfg),
                                                   _pt_utc(new, cfg)))
        out("%s: %s %d of %d, %d held, %d quota units%s" % (
            tag, "would move" if dry_run else "moved",
            len(moves) if dry_run else len(result["moved"]), len(moves), len(held),
            result["units"], ", stopped" if result["stopped"] else ""))
        return (yt.EXIT_ERROR if result["stopped"] else yt.EXIT_OK), summary

    return yt._run(profile, "retime", dry_run, out, body)


# ── links ───────────────────────────────────────────────────────────────────

def _snippet(rec, cfg, description):
    """The snippet ``videos.update`` needs, as the upload built it, with
    ``description`` in place of the stored one. Tags are always sent."""
    return {"title": rec["title"], "description": description,
            "tags": list(rec.get("tags") or []), "categoryId": cfg.category_id}


def _soonest(state):
    return sorted(state["items"].values(),
                  key=lambda r: (r.get("publish_at") or "~", r["id"]))


def guard_candidates(state, now):
    """Uploaded items publishing within 3 hours (or already public) whose
    description still holds a placeholder."""
    out = []
    for rec in _soonest(state):
        if rec.get("status") != yt.UPLOADED or not rec.get("video_id"):
            continue
        if yt.LINK_MARK not in (rec.get("description") or ""):
            continue
        when = yt.parse_instant(rec.get("publish_at"))
        if when is not None and when - now <= GUARD_AHEAD:
            out.append(rec)
    return out


def _guard(profile, cfg, state, session, now, out, dry_run):
    """Remove every placeholder line from :func:`guard_candidates`' videos.
    It may use the comment reserve: text going public matters more."""
    removed = []
    for rec in guard_candidates(state, now):
        new, dropped = yt.drop_link_lines(rec["description"])
        if dry_run:
            out("  WOULD REMOVE (%s): %s  %r" % (REASON_LINK_REMOVED, rec["id"], dropped))
            removed.append(rec["id"])
            continue
        try:
            session.call(UPDATE_UNITS, "videos.update snippet", rec["id"],
                         session.api.update_video_snippet, rec["video_id"],
                         _snippet(rec, cfg, new), use_reserve=True)
        except (youtube_api.YouTubeApiError, OverBudget) as exc:
            out("  GUARD FAILED: %s  (%s); its placeholder line is still on YouTube"
                % (rec["id"], exc))
            logger.error("%s: link guard failed for %s: %s", profile, rec["id"], exc)
            continue
        rec["description"] = new
        rec["unresolved_links"] = None
        rec.setdefault("link_unresolved_removed", []).append(
            {"at": yt.utc_z(now), "lines": dropped})
        rec["updated_at"] = yt.utc_z(now)
        yt.save_state(profile, state)
        removed.append(rec["id"])
        line = "  %s: %s  removed %r" % (REASON_LINK_REMOVED, rec["id"], dropped)
        out(line)
        logger.warning(line.strip())
    return removed


def guard_links(profile, dry_run=False, now=None, api=None, out=print):
    """The 3-hour guard alone, for a command that runs often (``youtube-engage``).
    Reads the state first and makes no Google call when nothing is due.
    Returns the ids whose line was (or would be) removed."""
    now = now or datetime.now(timezone.utc)
    if not os.path.exists(yt.state_path(profile)):
        return []
    state = yt.load_state(profile)
    if not guard_candidates(state, now):
        return []
    cfg = yt.youtube_config(profile)
    session = _Session(profile, cfg, api or youtube_api, now)
    return _guard(profile, cfg, state, session, now, out, dry_run)


def _fill(profile, cfg, state, session, now, out, dry_run):
    targets = yt.link_targets(state)
    result = {"filled": [], "state_only": [], "left": [], "units": 0, "stopped": None}
    for rec in _soonest(state):
        if rec.get("status") == yt.RETIRED:
            continue   # R14: a retired video's text is never touched again
        desc, pin = rec.get("description"), rec.get("pinned_comment")
        if yt.LINK_MARK not in (desc or "") and yt.LINK_MARK not in (pin or ""):
            continue
        new_desc, desc_left = yt.fill_placeholders(desc, rec, targets, now)
        new_pin, pin_left = yt.fill_placeholders(pin, rec, targets, now)
        changed = False
        if new_pin != pin:
            out("  %s PINNED: %s" % ("WOULD FILL" if dry_run else "FILLED", rec["id"]))
            if not dry_run:
                rec["pinned_comment"] = new_pin
                changed = True
        if new_desc != desc and rec.get("status") == yt.UPLOADED and rec.get("video_id"):
            if dry_run:
                out("  WOULD FILL: %s  description on YouTube, %d units"
                    % (rec["id"], UPDATE_UNITS))
                result["units"] += UPDATE_UNITS
                result["filled"].append(rec["id"])
            elif result["stopped"] is not None:
                desc_left = yt.fill_placeholders(desc, rec, {}, now)[1]
            else:
                try:
                    session.call(UPDATE_UNITS, "videos.update snippet", rec["id"],
                                 session.api.update_video_snippet, rec["video_id"],
                                 _snippet(rec, cfg, new_desc))
                except (youtube_api.YouTubeApiError, OverBudget) as exc:
                    result["stopped"] = {"item": rec["id"], "error": str(exc),
                                         "quota": isinstance(exc, OverBudget)}
                    out("  STOP: %s  (%s); the rest wait for the next run" % (rec["id"], exc))
                    desc_left = yt.fill_placeholders(desc, rec, {}, now)[1]
                else:
                    rec["description"] = new_desc
                    result["units"] += UPDATE_UNITS
                    result["filled"].append(rec["id"])
                    changed = True
                    out("  FILLED: %s  description on YouTube" % rec["id"])
        elif new_desc != desc:
            out("  %s: %s  description (not uploaded: state only)"
                % ("WOULD FILL" if dry_run else "FILLED", rec["id"]))
            result["state_only"].append(rec["id"])
            if not dry_run:
                rec["description"] = new_desc
                changed = True
        if desc_left or pin_left:
            result["left"].append((rec["id"], desc_left + pin_left))
        if not dry_run:
            if rec.get("unresolved_links") != (desc_left or None):
                rec["unresolved_links"] = desc_left or None
                changed = True
            if changed:
                rec["updated_at"] = yt.utc_z(now)
                yt.save_state(profile, state)
    return result


def fill_links(profile, dry_run=False, now=None, api=None, out=print):
    """``youtube-links``: fill placeholders wherever the target has a video id
    (one ``videos.update part=snippet`` per uploaded item, title, description,
    tags and categoryId as the upload sent them; state only for the rest and
    for pinned text), then the 3-hour guard. Keeps DEC-088's reserve: it stops
    before eating into it, and tomorrow's run finishes."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        state = yt.load_state(profile)
        session = _Session(profile, cfg, api, now)
        result = _fill(profile, cfg, state, session, now, out, dry_run)
        result["removed"] = _guard(profile, cfg, state, session, now, out, dry_run)
        summary.update(result)
        for item_id, left in result["left"]:
            out("  UNRESOLVED: %s  %s" % (item_id, ", ".join(left)))
        out("%s: %s %d on YouTube, %d in state only, %d with placeholders left, "
            "%d line(s) removed by the guard; %d quota units%s" % (
                tag, "would fill" if dry_run else "filled", len(result["filled"]),
                len(result["state_only"]), len(result["left"]), len(result["removed"]),
                result["units"], ", stopped (quota or error)" if result["stopped"] else ""))
        # Reaching the reserve is the planned stop (tomorrow finishes); an
        # API error is not.
        stopped = result["stopped"]
        return (yt.EXIT_ERROR if stopped and not stopped["quota"] else yt.EXIT_OK), summary

    return yt._run(profile, "links", dry_run, out, body)


# ── playlists ───────────────────────────────────────────────────────────────

def series_plan(state, cfg):
    """``[(series_key, title, [uploaded member records in plan order])]`` for
    every series or group, in block order. The title is the series name."""
    cache = {}
    out = []
    for key, members in yt.series_members(state).items():
        ordered = sorted(members, key=lambda r: yt.plan_sort_key(r, state, cfg.item_prefix,
                                                                 cache))
        name = next((r.get("series_name") for r in ordered if r.get("series_name")), key)
        uploaded = [r for r in ordered if r.get("status") == yt.UPLOADED and r.get("video_id")]
        first = yt.plan_sort_key(ordered[0], state, cfg.item_prefix, cache)
        out.append((first, key, name, uploaded))
    out.sort(key=lambda x: x[0])
    return [(k, n, u) for _f, k, n, u in out]


def insert_position(desired, current, video_id):
    """Where ``video_id`` goes in ``current`` (the playlist's video ids in
    order): just after the last of its predecessors in ``desired`` that is
    there, else first."""
    preds = desired[:desired.index(video_id)]
    at = [current.index(p) for p in preds if p in current]
    return (max(at) + 1) if at else 0


def sync_playlists(profile, dry_run=False, now=None, api=None, out=print):
    """``youtube-playlists``: one public playlist per series or group with an
    uploaded member, titled with the series name; a stored id is used as it
    is and never retitled. Missing members are inserted in plan order (full
    story last) at their ``position``; existing ones are not reordered. The
    playlist is read first, so a rerun inserts nothing twice. A dry run makes
    no Google call."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        state = yt.load_state(profile)
        stored = state.setdefault("playlists", {})
        session = _Session(profile, cfg, api, now)
        plan = [x for x in series_plan(state, cfg) if x[2]]
        summary.update(playlists={}, inserted=[], created=[], stopped=None)
        mine = None
        for key, title, members in plan:
            desired = [r["video_id"] for r in members]
            entry = stored.get(key)
            out("  SERIES %s %r: %s" % (key, title, ", ".join(r["id"] for r in members)))
            if dry_run:
                out("    %s; any of the %d not in it would be inserted in this order"
                    % ("playlist %s (stored)" % entry["playlist_id"] if entry
                       else "would find or create a public playlist %r" % title,
                       len(members)))
                continue
            try:
                if entry is None:
                    if mine is None:
                        mine, token = [], None
                        while True:
                            page, token = session.call(LIST_UNITS, "playlists.list mine",
                                                       None, api.my_playlists_page, token)
                            mine.extend(page)
                            if not token:
                                break
                    match = [p for p in mine if p["title"] == title]
                    if match:
                        entry = {"playlist_id": match[0]["playlist_id"], "title": title,
                                 "found_at": yt.utc_z(now)}
                        out("    FOUND: playlist %s %r" % (entry["playlist_id"], title))
                    else:
                        pid = session.call(INSERT_UNITS, "playlists.insert", key,
                                           api.insert_playlist, title, "public")
                        entry = {"playlist_id": pid, "title": title,
                                 "created_at": yt.utc_z(now)}
                        summary["created"].append(key)
                        out("    CREATED: public playlist %s %r" % (pid, title))
                    stored[key] = entry
                    yt.save_state(profile, state)
                pid = entry["playlist_id"]
                current, token = [], None
                # A playlist made in this run is empty, and Google answers
                # playlistItems.list on it with 404 playlistNotFound for a
                # while (seen live 2026-12-12), so it is not read.
                while key not in summary["created"]:
                    items, token = session.call(LIST_UNITS, "playlistItems.list", key,
                                                api.playlist_page, pid, token)
                    current.extend(i["video_id"] for i in items)
                    if not token:
                        break
                for rec in members:
                    vid = rec["video_id"]
                    if vid in current:
                        continue
                    pos = insert_position(desired, current, vid)
                    session.call(INSERT_UNITS, "playlistItems.insert", rec["id"],
                                 api.insert_playlist_item, pid, vid, pos)
                    current.insert(pos, vid)
                    summary["inserted"].append(rec["id"])
                    out("    INSERTED: %s at position %d" % (rec["id"], pos))
            except (youtube_api.YouTubeApiError, OverBudget) as exc:
                summary["stopped"] = {"series": key, "error": str(exc),
                                      "quota": isinstance(exc, OverBudget)}
                out("  STOP: %s  (%s); a rerun carries on" % (key, exc))
                break
            summary["playlists"][key] = {"playlist_id": pid, "title": entry.get("title"),
                                         "order": [i for i in current]}
            out("    ORDER: %s" % ", ".join(
                next((r["id"] for r in members if r["video_id"] == v), v) for v in current))
        out("%s: %d series; created %d playlist(s), inserted %d item(s)%s" % (
            tag, len(plan), len(summary["created"]), len(summary["inserted"]),
            ", stopped" if summary["stopped"] else ""))
        stopped = summary["stopped"]
        return (yt.EXIT_ERROR if stopped and not stopped["quota"] else yt.EXIT_OK), summary

    return yt._run(profile, "playlists", dry_run, out, body)


# ── pinned-comment drafts ───────────────────────────────────────────────────

def pinned_key(video_id):
    return PINNED_PREFIX + video_id


def load_youtube_store(profile):
    return post_store.load_synced_store(profile, platform=platforms.YOUTUBE)


def pinned_candidates(state, store, now):
    """Items with a pinned comment whose publish time has passed and whose
    ``pinned:<video_id>`` key is not in the store in any state."""
    out = []
    for rec in _soonest(state):
        if not rec.get("pinned_comment") or not rec.get("video_id"):
            continue
        if rec.get("pinned_skipped") or rec.get("status") == yt.RETIRED:
            continue
        when = yt.parse_instant(rec.get("publish_at") or rec.get("uploaded_at"))
        if when is None or when > now:
            continue
        if store.get(pinned_key(rec["video_id"])) is not None:
            continue
        out.append(rec)
    return out


def pinned_record(rec, text, cfg, now):
    vid = rec["video_id"]
    return {
        "key": pinned_key(vid), "url": "https://www.youtube.com/watch?v=%s" % vid,
        "author": "", "text": rec.get("title") or "", "category": KIND_PINNED,
        "relevance_score": 0, "status": post_store.GENERATED, "trash_reason": None,
        "comment": text, "comment_meta": {"source": "youtube.md pinned comment",
                                          "item_id": rec["id"]},
        "scraped_at": yt.utc_z(now), "generated_at": yt.utc_z(now),
        "commented_at": None, "reviewed_at": None, "approved_hash": None,
        "updated_at": yt.utc_z(now),
        "youtube": {"kind": KIND_PINNED, "video_id": vid, "channel_id": cfg.channel_id,
                    "channel_title": "", "title": rec.get("title") or "",
                    "item_id": rec["id"], "published_at": rec.get("publish_at")},
    }


def create_pinned_drafts(profile, dry_run=False, now=None, api=None, out=print):
    """For each item with a pinned comment that is now public (its time has
    passed and ``videos.list`` says ``public``), one unapproved GENERATED draft
    keyed ``pinned:<video_id>``, text verbatim with its links filled. A draft
    with an unresolved link waits; 3 days after publish its placeholder lines
    are dropped. A key already in the store is never added again. Code never
    approves."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        state = yt.load_state(profile)
        store = load_youtube_store(profile)
        cands = pinned_candidates(state, store, now)
        summary.update(created=[], waiting=[], skipped=[])
        if not cands:
            out("%s: no pinned comment is due" % tag)
            return yt.EXIT_OK, summary
        session = _Session(profile, cfg, api, now, use_reserve=True)
        try:
            statuses = _read_statuses(session, [r["video_id"] for r in cands])
        except (youtube_api.YouTubeApiError, OverBudget) as exc:
            out("%s: STOP before any draft: %s" % (tag, exc))
            summary["stopped"] = str(exc)
            return yt.EXIT_ERROR, summary
        targets = yt.link_targets(state)
        state_changed = False
        for rec in cands:
            st = statuses.get(rec["video_id"]) or {}
            if st.get("privacyStatus") != "public":
                out("  WAIT: %s  is %s on YouTube, not public yet"
                    % (rec["id"], st.get("privacyStatus") or "not returned"))
                summary["waiting"].append(rec["id"])
                continue
            text, left = yt.fill_placeholders(rec["pinned_comment"], rec, targets, now)
            if left:
                when = yt.parse_instant(rec.get("publish_at") or rec.get("uploaded_at"))
                if now - when < PINNED_WAIT:
                    out("  WAIT: %s  links not resolved yet (%s)" % (rec["id"], ", ".join(left)))
                    summary["waiting"].append(rec["id"])
                    continue
                text, dropped = yt.drop_link_lines(text)
                out("  DROPPED: %s  %d unresolved line(s) after 3 days: %r"
                    % (rec["id"], len(dropped), dropped))
                if not text:
                    if not dry_run:
                        rec["pinned_skipped"] = "every line held an unresolved link"
                        state_changed = True
                    summary["skipped"].append(rec["id"])
                    continue
            out("  %s: %s  %r" % ("WOULD DRAFT" if dry_run else "DRAFTED",
                                  pinned_key(rec["video_id"]), text))
            summary["created"].append(rec["id"])
            if not dry_run:
                store.posts[pinned_key(rec["video_id"])] = pinned_record(rec, text, cfg, now)
        if summary["created"] and not dry_run:
            store.save()
        if state_changed:
            yt.save_state(profile, state)
        out("%s: %s %d pinned draft(s), %d waiting, %d skipped" % (
            tag, "would draft" if dry_run else "drafted", len(summary["created"]),
            len(summary["waiting"]), len(summary["skipped"])))
        return yt.EXIT_OK, summary

    return yt._run(profile, "pinned", dry_run, out, body)


# ── the Studio checklist (local only) ───────────────────────────────────────

def checklist_path(profile):
    return os.path.join(yt.channel_dir(profile), CHECKLIST_NAME)


def load_checklist(profile):
    data = yt.read_json(checklist_path(profile), {"done": {}})
    if not isinstance(data.get("done"), dict):
        raise yt.YouTubeRefused("%s has no done object" % checklist_path(profile))
    return data


def set_checklist(profile, key, done, now=None):
    """Tick (or untick) one checklist line. Local only."""
    if not isinstance(key, str) or not key.startswith(("pin:", "related:")):
        raise yt.YouTubeRefused("unknown checklist key %r" % (key,))
    now = now or datetime.now(timezone.utc)
    data = load_checklist(profile)
    if done:
        data["done"][key] = yt.utc_z(now)
    else:
        data["done"].pop(key, None)
    yt.write_json_atomic(checklist_path(profile), data)
    return data


def studio_checklist(profile, state=None, store=None):
    """What only YouTube Studio can do, from local files, no Google call:
    ``pins`` (posted pinned comments to pin) and ``related`` (each series
    part, with the full story to set as its related video). Each line has a
    Studio link and its ``done`` tick."""
    state = state if state is not None else yt.load_state(profile)
    store = store if store is not None else load_youtube_store(profile)
    done = load_checklist(profile)["done"]
    pins = []
    for rec in store.by_status(post_store.COMMENTED):
        yd = rec.get("youtube") or {}
        if yd.get("kind") != KIND_PINNED or not yd.get("comment_id"):
            continue
        key = "pin:%s" % yd["video_id"]
        pins.append({"key": key, "video_id": yd["video_id"], "title": yd.get("title") or "",
                     "item_id": yd.get("item_id"), "text": rec.get("comment") or "",
                     "url": STUDIO_URL % (yd["video_id"], "comments"),
                     "done": key in done})
    related = []
    for key, members in sorted(yt.series_members(state).items()):
        full = next((r for r in members if r.get("part") == yt.PART_FULL), None)
        if not full:
            continue
        for rec in sorted((r for r in members if isinstance(r.get("part"), int)),
                          key=lambda r: r["part"]):
            if not rec.get("video_id"):
                continue
            ck = "related:%s" % rec["video_id"]
            related.append({"key": ck, "item_id": rec["id"], "series": key,
                            "title": rec.get("title") or "", "video_id": rec["video_id"],
                            "url": STUDIO_URL % (rec["video_id"], "edit"),
                            "full_story_title": full.get("title") or "",
                            "full_story_uploaded": bool(full.get("video_id")),
                            "done": ck in done})
    return {"pins": pins, "related": related}


def panel_view(profile, now=None):
    """The publishing panel's series part: the moves a replan would make, the
    stored playlists and the Studio checklist. Local files only."""
    now = now or datetime.now(timezone.utc)
    cfg = yt.youtube_config(profile)
    state = yt.load_state(profile)
    plan = plan_replan(state, cfg, now)
    return {
        "out_of_order": [{"id": i, "from": o, "to": n,
                          "from_pt": yt._local_label(o, yt.PACIFIC),
                          "to_pt": yt._local_label(n, yt.PACIFIC)} for i, o, n in plan],
        "move_units": move_units(sum(1 for i, _o, _n in plan
                                     if state["items"][i].get("video_id"))),
        "batch_pending": bool(state.get("move_batch")),
        "playlists": state.get("playlists") or {},
        "series": [{"key": k, "title": t, "uploaded": [r["id"] for r in m]}
                   for k, t, m in series_plan(state, cfg)],
        "checklist": studio_checklist(profile, state=state),
    }


# ── topical videos (R12, D-045, DEC-092) ────────────────────────────────────
#
# Jeff drops a topical video and wants it out before the queue: either as an
# extra on a day (``extra_time``, alongside that day's normal video), or by
# taking a day's normal slot, which pushes the video there and every later one
# a day later (a bump). The planners are pure; :func:`move_item` applies them
# through :func:`apply_moves`, so every move keeps D-044's guarantees (latest
# first, refusals before any call, a batch record for a stopped run).

MODE_EXTRA = "extra"
MODE_BUMP = "bump"
MODES = (MODE_EXTRA, MODE_BUMP)
NEXT = "next"
#: ``Priority: <value>`` in youtube.md -> the mode applied (DEC-092(4)).
PRIORITY_MODE = {"next": MODE_BUMP, "extra": MODE_EXTRA}
#: The ``topical`` marker replan honors: such an item keeps the date it was given.
TOPICAL_FIELD = "topical"


def _utc(when):
    return when.astimezone(timezone.utc)


def extra_time(day, cfg):
    """``day`` (a local date) at the profile's ``extra_time``."""
    return datetime(day.year, day.month, day.day, cfg.extra_hour, cfg.extra_minute,
                    tzinfo=cfg.tz)


def next_normal_slot(slot, cfg):
    """The normal slot after ``slot``: the next index of its day, else the
    first slot of the next local day."""
    local = slot.astimezone(cfg.tz)
    day = local.date()
    for index in range(cfg.per_day):
        if _utc(yt.slot_time(day, cfg, index)) == _utc(slot):
            if index + 1 < cfg.per_day:
                return yt.slot_time(day, cfg, index + 1)
            return yt.slot_time(day + timedelta(days=1), cfg, 0)
    raise ValueError("%s is not a normal slot" % yt.utc_z(slot))


def next_date(cfg, now, mode, holds=()):
    """"Next" (DEC-092(3)): the earliest local date whose slot for ``mode``
    (the normal slot for a bump, the extra time for an extra) is at least 2
    hours away. A bump's "next" skips held days (``holds``, R14): only an
    explicit date may land on one."""
    day = now.astimezone(cfg.tz).date()
    for _ in range(366):
        when = extra_time(day, cfg) if mode == MODE_EXTRA else yt.slot_time(day, cfg, 0)
        if when - now >= LOCK_AHEAD and not (mode == MODE_BUMP
                                             and day.isoformat() in holds):
            return day
        day += timedelta(days=1)
    raise yt.YouTubeRefused("no date within a year has a slot 2 hours away")


def resolve_date(date, cfg, now, mode, holds=()):
    """A local date from ``"next"``, ``"YYYY-MM-DD"`` or a date."""
    if date is None or date == NEXT:
        return next_date(cfg, now, mode, holds)
    if isinstance(date, datetime):
        raise yt.YouTubeRefused("date must be a day, not a time: %r" % (date,))
    if hasattr(date, "year") and hasattr(date, "day"):
        return date
    try:
        return datetime.strptime(str(date), "%Y-%m-%d").date()
    except ValueError:
        raise yt.YouTubeRefused("date must be YYYY-MM-DD or 'next', got %r" % (date,))


def _check_target(rec, now):
    """Refuse an item that cannot be put on a new date: public, not resolved,
    failed, or (when uploaded) publishing within 2 hours."""
    item_id = rec["id"]
    if rec.get("status") == yt.ATTEMPTING:
        raise yt.YouTubeRefused("%s: its upload is not resolved" % item_id)
    if rec.get("status") == yt.RETIRED:
        raise yt.YouTubeRefused("%s is retired; it never moves" % item_id)
    if rec.get("status") not in (yt.QUEUED, yt.UPLOADED):
        raise yt.YouTubeRefused("%s is %s; only a queued or scheduled video can be moved"
                                % (item_id, rec.get("status")))
    if yt.display_state(rec, now) == "live":
        raise yt.YouTubeRefused("%s is public" % item_id)
    old = yt.parse_instant(rec.get("publish_at"))
    if rec.get("video_id") and old is not None and old - now < LOCK_AHEAD:
        raise yt.YouTubeRefused("%s publishes within 2 hours (%s)" % (item_id, yt.utc_z(old)))


def _holders(state, skip, lane=yt.FORMAT_SHORT):
    """``{utc instant: item_id}`` for every dated item of format ``lane``
    except ``skip`` (D-064: each format has its own slots)."""
    held = {}
    for item_id, rec in state["items"].items():
        when = yt.parse_instant(rec.get("publish_at"))
        if when is not None and item_id != skip and yt.item_format(rec) == lane:
            held[_utc(when)] = item_id
    return held


def plan_long(state, cfg, item_id, date, now):
    """``([], target_iso)`` for a long video (D-064): it takes ``date`` at the
    first slot time, on top of whatever Short that day has, and nothing else
    moves. "Next" is the earliest day at least 2 hours away with no long
    video; holds are for Shorts and do not apply. Refuses a day that already
    has another long video."""
    rec = _target(state, item_id, now)
    others = {"items": {i: r for i, r in state["items"].items()
                        if i != item_id and r.get("status") != yt.RETIRED}}
    longs = yt.held_days(others, cfg.tz, yt.FORMAT_LONG)
    if date is None or date == NEXT:
        day = next_date(cfg, now, MODE_BUMP)
        while longs[day]:
            day += timedelta(days=1)
    else:
        day = resolve_date(date, cfg, now, MODE_BUMP)
    slot = yt.slot_time(day, cfg, 0)
    if slot - now < LOCK_AHEAD:
        raise yt.YouTubeRefused("%s is under 2 hours away" % yt.utc_z(slot))
    if longs[day]:
        other = sorted(i for i, r in others["items"].items() if yt.is_long(r)
                       and yt.parse_instant(r.get("publish_at")) is not None
                       and yt.parse_instant(r["publish_at"]).astimezone(cfg.tz).date() == day)
        raise yt.YouTubeRefused("%s is already the long video on %s; one long video a day"
                                % (", ".join(other), day.isoformat()))
    if yt.parse_instant(rec.get("publish_at")) == _utc(slot):
        raise yt.YouTubeRefused("%s already publishes then" % item_id)
    return [], yt.utc_z(slot)


def plan_extra(state, cfg, item_id, date, now):
    """``([], target_iso)``: the item takes ``date`` at ``extra_time`` and
    nothing else moves. Refuses a time under 2 hours away, or one another
    item already holds (DEC-092(1))."""
    rec = _target(state, item_id, now)
    when = extra_time(resolve_date(date, cfg, now, MODE_EXTRA), cfg)
    if when - now < LOCK_AHEAD:
        raise yt.YouTubeRefused("%s is under 2 hours away" % yt.utc_z(when))
    other = _holders(state, item_id, yt.item_format(state["items"][item_id])).get(_utc(when))
    if other:
        raise yt.YouTubeRefused("%s already holds %s" % (other, yt.utc_z(when)))
    if yt.parse_instant(rec.get("publish_at")) == _utc(when):
        raise yt.YouTubeRefused("%s already publishes then" % item_id)
    return [], yt.utc_z(when)


def plan_bump(state, cfg, item_id, date, now):
    """``(moves, target_iso)``: the item takes ``date``'s normal slot. The item
    holding that slot moves to the next normal slot, whose holder moves on in
    turn, until a move lands on a free slot (the last video takes the next
    free day). The order of the others never changes, so a series block
    shifts as a whole. The item's own old slot counts as free, so moving an
    already-scheduled item forward closes its gap from ``date`` onward only.
    Extra-time items are not moved. ``moves`` is ``[(id, old_iso, new_iso)]``,
    others only (DEC-092(2)).

    R14: a held day is taken. The cascade steps over it (so it never ends
    there), and "next" skips it. An explicit ``date`` on a held day is
    allowed; the move clears the hold (:func:`apply_moves`).

    D-064: only Shorts are in the cascade. A long video in the way is not
    moved, and a long ``item_id`` goes through :func:`plan_long` instead."""
    rec = _target(state, item_id, now)
    if yt.is_long(rec):
        return plan_long(state, cfg, item_id, date, now)
    holds = yt.held_dates(state)
    slot = yt.slot_time(resolve_date(date, cfg, now, MODE_BUMP, holds), cfg, 0)
    if slot - now < LOCK_AHEAD:
        raise yt.YouTubeRefused("%s is under 2 hours away; nothing before that "
                                "can be bumped onto" % yt.utc_z(slot))
    if yt.parse_instant(rec.get("publish_at")) == _utc(slot):
        raise yt.YouTubeRefused("%s already holds that slot" % item_id)
    held = _holders(state, item_id)
    moves, cur = [], slot
    while _utc(cur) in held:
        nxt = next_normal_slot(cur, cfg)
        while nxt.astimezone(cfg.tz).date().isoformat() in holds:
            nxt = yt.slot_time(nxt.astimezone(cfg.tz).date() + timedelta(days=1), cfg, 0)
        holder = held[_utc(cur)]
        moves.append((holder, yt.utc_z(cur), yt.utc_z(nxt)))
        cur = nxt
    return moves, yt.utc_z(slot)


def _target(state, item_id, now):
    rec = state["items"].get(item_id)
    if rec is None:
        raise yt.YouTubeRefused("no item %s" % item_id)
    _check_target(rec, now)
    return rec


def _upload_problem(rec, cfg):
    """Why this queued item cannot be uploaded now, or None."""
    media = yt.current_media_path(rec, cfg)
    if not media or not os.path.isfile(media):
        return "%s: media file missing: %s" % (rec["id"], media)
    if not rec.get("title") or not rec.get("description"):
        return "%s: no title or description" % rec["id"]
    return None


def _move_locked(profile, cfg, state, session, api, now, out, item_id, mode,
                 date, dry_run, summary):
    """The body of :func:`move_item`, inside a held channel lock, with a
    session that may use the comment reserve (DEC-092(5)). Returns an exit
    code; raises ``YouTubeRefused`` before any call or write for a refusal."""
    if mode not in MODES:
        raise yt.YouTubeRefused("mode must be 'extra' or 'bump', got %r" % (mode,))
    if mode == MODE_EXTRA and not cfg.extra_videos:
        raise yt.YouTubeRefused("%s posts one video a day (extra_videos is off, "
                                "DEC-109); use --bump" % profile)
    rec = state["items"].get(item_id)
    if rec is None:
        raise yt.YouTubeRefused("no item %s" % item_id)
    plan = plan_extra if mode == MODE_EXTRA else plan_bump
    others, target = plan(state, cfg, item_id, date, now)
    uploaded = bool(rec.get("video_id"))
    if not uploaded:
        problem = _upload_problem(rec, cfg)
        if problem:
            raise yt.YouTubeRefused(problem)
        if cfg.vp_brand not in yt.read_marker(yt.marker_path(cfg)):
            raise yt.YouTubeRefused("video-publisher still publishes brand %r. Run "
                                    "youtube-cutover first." % cfg.vp_brand)
        if not dry_run:
            problem = yt.token_problem(profile)
            if problem:
                raise yt.YouTubeRefused(problem)
    old_at = rec.get("publish_at")
    if not uploaded:
        # Nothing is scheduled on YouTube for it, so its old date is only a
        # stale local one; the move starts from none. Put back unless saved.
        rec["publish_at"] = None
    batch = [(i, new) for i, _old, new in others] + [(item_id, target)]
    n_up = sum(1 for i, _n in batch if state["items"][i].get("video_id"))
    upload_units = 0 if uploaded else (cfg.upload_units + cfg.thumbnail_units
                                       + (0 if n_up else yt.CHANNEL_CHECK_UNITS))
    total = move_units(n_up, False) + upload_units
    summary.update(mode=mode, target=target, total_units=total, units=total,
                   upload=not uploaded, uploaded=[], stopped=None)
    try:
        if total > session.room():
            raise OverBudget("quota: %d of %d used on %s; this needs %d units (%d "
                             "move(s)%s) and nothing was changed" % (
                                 session.used(), cfg.daily_limit, yt.quota_day(now),
                                 total, len(batch), "" if uploaded else " and an upload"))
        result = apply_moves(profile, cfg, state, batch, session, now, out,
                             dry_run=dry_run, reason="topical %s" % mode)
    except yt.YouTubeRefused:
        rec["publish_at"] = old_at
        raise
    if dry_run:
        rec["publish_at"] = old_at
    summary.update(moves=result["moves"], moved=result["moved"])
    if result["stopped"]:
        summary["stopped"] = result["stopped"]
        return yt.EXIT_ERROR
    if dry_run:
        if not uploaded:
            out("  WOULD UPLOAD: %s  publishAt %s (%s), %d units"
                % (item_id, target, _label(target, cfg), upload_units))
        out("youtube-move %s [dry-run]: %d move(s), %d quota unit(s) in all (%d left "
            "today)" % (profile, len(batch), total, session.room()))
        return yt.EXIT_OK
    rec = state["items"][item_id]
    rec[TOPICAL_FIELD] = {"mode": mode, "at": yt.utc_z(now)}
    _posting_done(rec, now)
    rec["updated_at"] = yt.utc_z(now)
    yt.save_state(profile, state)
    if uploaded:
        return yt.EXIT_OK
    return _upload_topical(profile, cfg, state, session, api, now, out, item_id, summary)


def _upload_topical(profile, cfg, state, session, api, now, out, item_id, summary):
    """Upload the item at its new date, then its thumbnail, then fill links
    (the comment reserve stays unspent for the links)."""
    rec = state["items"][item_id]
    reason = yt.quota_refusal(session.quota, yt.quota_day(now), cfg.upload_units,
                              cfg.daily_limit)
    try:
        if reason:
            raise yt.YouTubeRefused(reason)
        service = session.service
    except (yt.YouTubeRefused, youtube_api.YouTubeApiError) as exc:
        summary["stopped"] = {"item": item_id, "error": str(exc)}
        out("  STOP: %s  (%s; the moves stand, it is left queued at %s)"
            % (item_id, exc, rec["publish_at"]))
        return yt.EXIT_ERROR
    result = yt.upload_item(profile, cfg, state, session.quota, item_id, service, api,
                            now, out)
    if result["error"]:
        summary["stopped"] = {"item": item_id, "error": result["error"],
                              "quota": result["quota"]}
        out("  STOP: %s  (%s; %s)" % (item_id, result["error"], result["where"]))
        return yt.EXIT_ERROR
    summary["uploaded"].append((item_id, rec["video_id"], rec["publish_at"]))
    summary["thumbnail"] = result["thumbnail"]
    session.use_reserve = False
    filled = _fill(profile, cfg, state, session, now, out, False)
    summary["filled"] = filled["filled"] + filled["state_only"]
    if filled["stopped"] and not filled["stopped"]["quota"]:
        return yt.EXIT_ERROR
    return yt.EXIT_OK


def move_item(profile, item_id, mode, date=NEXT, dry_run=False, now=None, api=None,
              out=print):
    """``youtube-move``: put ``item_id`` out as an extra (``mode`` "extra") or
    in a day's normal slot, pushing the queue back (``"bump"``), on ``date``
    ("next" or ``YYYY-MM-DD``). The units are the item's upload and thumbnail
    when it is not yet up, 50 per move on YouTube, and the reads; all must fit
    today's quota (the comment reserve may be used, DEC-092(5)) or nothing is
    done. A dry run lists every move and the units and calls nothing."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        state = yt.load_state(profile)
        session = _Session(profile, cfg, api, now, use_reserve=True)
        code = _move_locked(profile, cfg, state, session, api, now, out, item_id,
                            mode, date, dry_run, summary)
        if not dry_run:
            out("%s: %s %s, moved %d, uploaded %d%s" % (
                tag, item_id, mode, len(summary.get("moved", [])),
                len(summary.get("uploaded", [])),
                ", stopped" if summary.get("stopped") else ""))
        return code, summary

    return yt._run(profile, "move", dry_run, out, body)


def _posting_done(rec, now):
    """The item has its place: its posting line (R15) is never applied again."""
    if rec.get("posting_line") and not rec.get("posting_applied_at"):
        rec["posting_applied_at"] = yt.utc_z(now)
    rec.pop("posting_held", None)


def _deadline_target(state, cfg, item_id, last, now, extra_only=False):
    """``(mode, day)`` for a "Post by" line: the latest normal day up to ``last``
    that is free or held for this video, else an extra on the earliest day.
    ``extra_only`` (a trend video, DEC-101) never takes a normal day.

    While the profile's ``extra_videos`` is off (DEC-109) nothing is an extra:
    a trend video bumps onto the earliest day up to ``last`` that is not held and
    whose noon slot is 2 hours away, taken or not; any other video keeps the
    free-day search and, with none free, bumps onto the latest such day."""
    today = now.astimezone(cfg.tz).date()
    days = [today + timedelta(days=n) for n in range((last - today).days + 1)]
    others = {"items": {i: r for i, r in state["items"].items() if i != item_id}}
    taken = yt.held_days(others, cfg.tz, yt.item_format(state["items"][item_id]))
    holds = yt.held_dates(state)
    title = (yt.display_title(state["items"][item_id]) or "").strip().casefold()
    one_a_day = not cfg.extra_videos

    def bumpable(day):
        return (yt.slot_time(day, cfg, 0) - now >= LOCK_AHEAD
                and day.isoformat() not in holds)

    if one_a_day and extra_only:
        return next(((MODE_BUMP, day) for day in days if bumpable(day)), None)
    for day in [] if extra_only else reversed(days):
        label = holds.get(day.isoformat())
        if not taken[day] and yt.slot_time(day, cfg, 0) - now >= LOCK_AHEAD \
                and (label is None or label.strip().casefold() == title):
            return MODE_BUMP, day
    if one_a_day:
        return next(((MODE_BUMP, day) for day in reversed(days) if bumpable(day)), None)
    holders = _holders(state, item_id, yt.item_format(state["items"][item_id]))
    for day in days:
        when = extra_time(day, cfg)
        if when - now >= LOCK_AHEAD and _utc(when) not in holders:
            return MODE_EXTRA, day
    return None


def _posting_target(state, cfg, item_id, line, now):
    """``(mode, day)`` where the posting line puts the item now, or None when
    none of its days is still possible. The stored line is never rewritten: a
    line with mode ``extra`` is placed as a bump while ``extra_videos`` is off
    (DEC-109), so lines picked up earlier follow the key."""
    dates = [resolve_date(d, cfg, now, MODE_BUMP) for d in line["dates"]]
    if line["deadline"]:
        return _deadline_target(state, cfg, item_id, dates[0], now,
                                extra_only=bool(line.get("trend")))
    extra = line["mode"] == youtube_posting.MODE_EXTRA and cfg.extra_videos
    holders = _holders(state, item_id, yt.item_format(state["items"][item_id]))
    for day in dates:
        when = extra_time(day, cfg) if extra else yt.slot_time(day, cfg, 0)
        if when - now >= LOCK_AHEAD and not (extra and _utc(when) in holders):
            return MODE_EXTRA if extra else MODE_BUMP, day
    return None


def _apply_posting_lines(profile, cfg, state, api, now, out, dry_run, summary):
    """R15 (DEC-099): each queued item with a posting line not yet applied is
    placed once, on its day. One with no possible day, or a line that cannot
    be read, is held and shown in Needs attention. Returns True when a move
    started and stopped part way."""
    failed = False
    todo = sorted((i for i, r in state["items"].items() if yt.posting_pending(r)),
                  key=lambda i: yt._order_key(i, prefix=cfg.item_prefix))

    def hold(item_id, message):
        rec = state["items"][item_id]
        out("  HELD: %s  %s" % (item_id, message))
        summary["held"].append((item_id, message))
        if not dry_run and rec.get("posting_held") != message:
            rec["posting_held"] = message
            yt.save_state(profile, state)

    for item_id in todo:
        rec = state["items"][item_id]
        line = rec["posting_line"]
        explicit = "Date" if rec.get("date") else "Priority" if rec.get("priority") else None
        if explicit:
            out("  NOTE: %s  the %s: line wins over the posting line" % (item_id, explicit))
            if not dry_run:
                _posting_done(rec, now)
                yt.save_state(profile, state)
            continue
        if "unreadable" in line:
            hold(item_id, yt.posting_unreadable_message(line["unreadable"]))
            continue
        target = _posting_target(state, cfg, item_id, line, now)
        if target is None:
            hold(item_id, 'Posting date passed: "%s". Check with the content team, '
                          'then use Move\u2026' % line["source"])
            continue
        mode, day = target
        label = "extra" if mode == MODE_EXTRA else "normal"
        if line.get("trend"):
            label += " (trend)"
        out("  POSTING LINE %s %s: %s" % (label, day.isoformat(), item_id))
        slot = extra_time(day, cfg) if mode == MODE_EXTRA else yt.slot_time(day, cfg, 0)
        if yt.parse_instant(rec.get("publish_at")) != _utc(slot):
            one = {}
            session = _Session(profile, cfg, api, now, use_reserve=True)
            try:
                code = _move_locked(profile, cfg, state, session, api, now, out,
                                    item_id, mode, day, dry_run, one)
            except yt.YouTubeRefused as exc:
                hold(item_id, "The posting line was not applied (%s)" % exc)
                continue
            if code != yt.EXIT_OK:
                failed = True
                summary["held"].append((item_id,
                                        str((one.get("stopped") or {}).get("error"))))
                continue
        if not dry_run:
            _posting_done(state["items"][item_id], now)
            yt.save_state(profile, state)
        summary["posting_applied"].append(item_id)
    return failed


def _apply_date_lines(profile, cfg, state, api, now, out, dry_run, summary):
    """R14: each queued item with a ``Date: YYYY-MM-DD`` line not yet applied
    is bumped onto that date's normal slot, once (``date_applied_at``). A held
    or free day moves nothing else. A date that is past or inside the 2-hour
    lock, or a move that is refused, is held: printed ``HELD: ...``, stored as
    ``date_held`` for Needs attention, and tried again on the next run.
    Returns True when a move started and stopped part way."""
    failed = False
    todo = sorted((i for i, r in state["items"].items() if yt.date_pending(r)),
                  key=lambda i: yt._order_key(i, prefix=cfg.item_prefix))
    for item_id in todo:
        rec = state["items"][item_id]
        out("  DATE %s: %s" % (rec["date"], item_id))
        try:
            day = resolve_date(rec["date"], cfg, now, MODE_BUMP)
            if yt.slot_time(day, cfg, 0) - now < LOCK_AHEAD:
                raise yt.YouTubeRefused("%s is past or under 2 hours away; change the "
                                        "Date line or use Move…" % rec["date"])
            one = {}
            session = _Session(profile, cfg, api, now, use_reserve=True)
            code = _move_locked(profile, cfg, state, session, api, now, out, item_id,
                                MODE_BUMP, day, dry_run, one)
        except yt.YouTubeRefused as exc:
            out("  HELD: %s  Date: %s was not applied (%s); the normal run leaves it "
                "alone until it is" % (item_id, rec["date"], exc))
            summary["held"].append((item_id, str(exc)))
            if not dry_run and rec.get("date_held") != str(exc):
                rec["date_held"] = str(exc)
                yt.save_state(profile, state)
            continue
        if code != yt.EXIT_OK:
            failed = True
            summary["held"].append((item_id, str((one.get("stopped") or {}).get("error"))))
            continue
        if not dry_run:
            rec["date_applied_at"] = yt.utc_z(now)
            rec.pop("date_held", None)
            yt.save_state(profile, state)
        summary["dates_applied"].append(item_id)
    return failed


def _lead_day(state, cfg, item_id, fragment, now, planned):
    """The local day a lead-series episode takes (R20, DEC-111): the day after
    the latest dated item (any status but retired or failed, itself excluded)
    whose id contains ``fragment``, else, or when that day is past, held or
    inside the 2-hour lock, the earliest day that is none of those.
    ``planned`` is ``{id: day}`` for episodes a dry run only planned."""
    low = fragment.lower()
    days = [yt.parse_instant(r.get("publish_at")).astimezone(cfg.tz).date()
            for i, r in state["items"].items()
            if i != item_id and low in i.lower()
            and r.get("status") not in (yt.RETIRED, yt.FAILED)
            and yt.parse_instant(r.get("publish_at")) is not None
            and i not in planned]
    days += [d for i, d in planned.items() if i != item_id and low in i.lower()]
    holds = yt.held_dates(state)
    day = now.astimezone(cfg.tz).date()
    if days:
        day = max(day, max(days) + timedelta(days=1))
    for _ in range(731):
        if (yt.slot_time(day, cfg, 0) - now >= LOCK_AHEAD
                and day.isoformat() not in holds):
            return day
        day += timedelta(days=1)
    raise yt.YouTubeRefused("no day within two years is free for %s" % item_id)


def _apply_lead_series(profile, cfg, state, api, now, out, dry_run, summary):
    """R20 (DEC-111): each queued item of a ``lead_series`` not yet placed is
    bumped onto the day after the series' latest dated episode, once
    (``lead_applied_at``), in id order. An item with a ``Date:``, ``Priority:``
    or posting line follows that line. A refusal is held (``lead_held``, shown
    in Needs attention) and tried again on the next run. Returns True when a
    move started and stopped part way."""
    failed = False
    planned = {}
    todo = sorted((i for i, r in state["items"].items() if yt.lead_pending(r, cfg)),
                  key=lambda i: yt._order_key(i, prefix=cfg.item_prefix))
    for item_id in todo:
        rec = state["items"][item_id]
        explicit = ("Date" if rec.get("date") else "Priority" if rec.get("priority")
                    else "posting" if rec.get("posting_line") else None)
        if explicit:
            out("  NOTE: %s  the %s line wins over the lead series" % (item_id, explicit))
            if not dry_run:
                rec["lead_applied_at"] = yt.utc_z(now)
                rec.pop("lead_held", None)
                yt.save_state(profile, state)
            continue
        fragment = yt.lead_fragment(item_id, cfg)
        try:
            day = _lead_day(state, cfg, item_id, fragment, now, planned)
            out("  LEAD SERIES %s %s: %s" % (fragment, day.isoformat(), item_id))
            one = {}
            if yt.parse_instant(rec.get("publish_at")) == _utc(yt.slot_time(day, cfg, 0)):
                code = yt.EXIT_OK       # already on its day: nothing to move
            else:
                session = _Session(profile, cfg, api, now, use_reserve=True)
                code = _move_locked(profile, cfg, state, session, api, now, out,
                                    item_id, MODE_BUMP, day, dry_run, one)
        except yt.YouTubeRefused as exc:
            message = "The lead series placement was not applied (%s)" % exc
            out("  HELD: %s  %s" % (item_id, message))
            summary["held"].append((item_id, message))
            if not dry_run and rec.get("lead_held") != message:
                rec["lead_held"] = message
                yt.save_state(profile, state)
            continue
        if code != yt.EXIT_OK:
            failed = True
            summary["held"].append((item_id, str((one.get("stopped") or {}).get("error"))))
            continue
        planned[item_id] = day
        if not dry_run:
            rec = state["items"][item_id]
            rec["lead_applied_at"] = yt.utc_z(now)
            rec.pop("lead_held", None)
            yt.save_state(profile, state)
        summary["lead_applied"].append(item_id)
    return failed


def apply_priorities(profile, dry_run=False, now=None, api=None, out=print):
    """The daily run's first step (DEC-092(4)): each queued item with a
    ``Priority:`` line not yet applied gets :func:`move_item` ("next" is a
    bump, "extra" an extra) for date "next", once. ``priority_applied_at``
    records it, so it is never applied again. An item that cannot be moved
    now (quota, a stopped batch) is *held*: the normal run leaves it alone and
    tomorrow tries again."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        state = yt.load_state(profile)
        summary.update(applied=[], held=[], dates_applied=[], posting_applied=[],
                       lead_applied=[])
        failed = _apply_date_lines(profile, cfg, state, api, now, out, dry_run, summary)
        failed = _apply_lead_series(profile, cfg, state, api, now, out, dry_run,
                                    summary) or failed
        todo = sorted((i for i, r in state["items"].items() if yt.priority_pending(r)),
                      key=lambda i: yt._order_key(i, prefix=cfg.item_prefix))
        for item_id in todo:
            rec = state["items"][item_id]
            mode = PRIORITY_MODE[rec["priority"]]
            if mode == MODE_EXTRA and not cfg.extra_videos:
                mode = MODE_BUMP  # DEC-109: one video a day; "extra" bumps
            session = _Session(profile, cfg, api, now, use_reserve=True)
            one = {}
            out("  PRIORITY %s: %s" % (rec["priority"], item_id))
            try:
                code = _move_locked(profile, cfg, state, session, api, now, out,
                                    item_id, mode, NEXT, dry_run, one)
            except yt.YouTubeRefused as exc:
                out("  HELD: %s  Priority: %s was not applied (%s); the normal run "
                    "leaves it alone until it is" % (item_id, rec["priority"], exc))
                summary["held"].append((item_id, str(exc)))
                continue
            if code != yt.EXIT_OK:
                failed = True
                summary["held"].append((item_id, str((one.get("stopped") or {}).get("error"))))
                continue
            if not dry_run:
                rec["priority_applied_at"] = yt.utc_z(now)
                yt.save_state(profile, state)
            summary["applied"].append(item_id)
        # R15: posting lines after the explicit Date: and Priority: lines.
        failed = _apply_posting_lines(profile, cfg, state, api, now, out, dry_run,
                                      summary) or failed
        out("%s: %s %d, held %d" % (tag, "would apply" if dry_run else "applied",
                                    len(summary["applied"]) + len(summary["dates_applied"])
                                    + len(summary["lead_applied"])
                                    + len(summary["posting_applied"]),
                                    len(summary["held"])))
        return (yt.EXIT_ERROR if failed else yt.EXIT_OK), summary

    return yt._run(profile, "priority", dry_run, out, body)
