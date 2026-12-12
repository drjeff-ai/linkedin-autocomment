"""Topical posts on a Buffer channel: an extra, or a bump (D-046 R13, DEC-095).

Jeff writes a post that cannot wait for its turn in the queue. Two verbs, the
same two the YouTube side has (DEC-092):

* **Extra**: the post is queued at a chosen ``(date, window)`` and sent to
  Buffer now; Buffer holds it until then. Nothing else moves, and two posts on
  one day is fine.
* **Bump**: the post takes a chosen slot. The first PENDING row at or after
  that slot, and every PENDING row after it, takes the next row's slot, in
  order; the last takes the slot after the queue's end (the overlay cadence's
  next slot, else the next day in its window). Sent to Buffer now only when
  the post is first in line.

Rows already in Buffer (SCHEDULED or later) never move: ``buffer_client`` can
only create posts. So a bump on or before the last SCHEDULED ``due_at`` is
refused with "use Extra", and so is a bump into a queue whose first PENDING
row is already overdue. HELD rows are never moved either: they passed the
confirmation dialog for their date.

The planner functions are pure: they read a :class:`PipelineState` and return
a plan dict, or raise :class:`TopicalRefused`. :func:`topical_post` applies a
plan under the channel's publisher lock (never waiting), in one atomic state
write, and then, if the plan says so, runs one ``schedule_pass`` for the new
row alone. Moved rows change only ``date`` and ``time_window`` and carry their
queued key in ``PINNED_KEY``, exactly as ``redate_pending`` does, so keys
never move (DEC-033). The new row's entry carries ``topical: {mode, at}``,
and ``redate_pending`` (so the top-up too) leaves its slot alone.

Post text is Jeff's, sent as given: nothing here generates or edits it
(DEC-005), so a row with no ``post_text`` is refused.
"""

import copy
import logging
from datetime import datetime, timedelta, timezone

from . import buffer_client as bc
from . import channels
from . import csv_pipeline as cp
from . import profile_manager as pm
from . import publisher_lock
from . import topup

logger = logging.getLogger(__name__)

MODE_EXTRA = "extra"
MODE_BUMP = "bump"
MODES = (MODE_EXTRA, MODE_BUMP)
NEXT = "next"

EXIT_OK = 0
EXIT_BUFFER_ERROR = 1
EXIT_REFUSED = 2
EXIT_PRODUCTION_REFUSED = pm.EXIT_PRODUCTION_REFUSED

#: How far ahead "next" looks for a free slot before giving up.
SEARCH_DAYS = 400

USE_EXTRA = "use Extra: posts already in Buffer cannot move"
NO_FREE_SLOT = ("queued; no free Buffer slot, it goes out with the next "
                "schedule or top-up")


class TopicalRefused(RuntimeError):
    """The plan cannot be made or applied. Nothing was written or sent."""


# ─── slots ───────────────────────────────────────────────────────────────────

def _norm_window(window):
    return str(window or "").strip().lower()


def _slot_order(slot):
    """Sort key for a ``(YYYY-MM-DD, window)`` slot: date, then clock order."""
    return (slot[0], cp.window_rank(slot[1]))


def _slot_start(slot, tz):
    sh, sm, _eh, _em = bc.TIME_WINDOWS[slot[1]]
    d = datetime.strptime(slot[0], "%Y-%m-%d")
    return d.replace(hour=sh, minute=sm, tzinfo=tz)


def _begun(slot, now, tz):
    return _slot_start(slot, tz) <= now.astimezone(tz)


def _row_slot(entry):
    row = entry.get("row") or {}
    return (str(row.get("date") or "").strip(),
            _norm_window(row.get("time_window")))


def _latest_scheduled_due(state):
    """The latest ``due_at`` of a SCHEDULED row, as an aware datetime, or None."""
    dues = [v.get("due_at") for v in state.rows.values()
            if v.get("status") == cp.SCHEDULED and v.get("due_at")]
    return max((topup._parse_iso(d) for d in dues), default=None)


def _pending_entries(state):
    """PENDING, non-topical entries in the Schedule button's order:
    ``[(key, entry)]``. This is the bump's slot list. HELD rows and topical
    rows keep their slots and are not in it."""
    waiting = [(k, v) for k, v in state.rows.items()
               if v.get("status") == cp.PENDING and v.get("row")
               and not cp.is_topical(v)]
    waiting.sort(key=cp._waiting_sort_key)
    return waiting


def _check_window(window):
    name = _norm_window(window)
    if name not in bc.TIME_WINDOWS:
        raise TopicalRefused("unknown window %r; expected one of %s" % (
            window, ", ".join(sorted(bc.TIME_WINDOWS, key=cp.window_rank))))
    return name


def _check_date(value):
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise TopicalRefused("bad date %r; expected YYYY-MM-DD or next"
                             % value) from None


def _refuse_begun(slot):
    raise TopicalRefused("%s %s has already begun; pick a later slot"
                         % slot)


def _next_after_end(slot, cadence=None):
    """The slot after ``slot`` at the end of the queue.

    With a cadence, its next slot: a later window of the same day if that
    day's count uses one, else the first window of the next day with posts.
    Without one, the next day in the same window."""
    day = datetime.strptime(slot[0], "%Y-%m-%d").date()
    if cadence is None:
        return ((day + timedelta(days=1)).isoformat(), slot[1])
    later = [w for w in cadence.windows_for(cadence.per_day(day))
             if cp.window_rank(w) > cp.window_rank(slot[1])]
    if later:
        return (day.isoformat(), later[0])
    for _ in range(SEARCH_DAYS):
        day = day + timedelta(days=1)
        names = cadence.windows_for(cadence.per_day(day))
        if names:
            return (day.isoformat(), sorted(names, key=cp.window_rank)[0])
    raise TopicalRefused("the cadence places no post in the %d days after %s"
                         % (SEARCH_DAYS, slot[0]))


def _plan(mode, slot, moves, send_now):
    return {"mode": mode, "date": slot[0], "time_window": slot[1],
            "moves": moves, "send_now": send_now}


# ─── the planners ────────────────────────────────────────────────────────────

def plan_topical_extra(state, date=NEXT, window=None, now=None):
    """Plan an extra post. Returns ``{"mode", "date", "time_window", "moves":
    [], "send_now": True}`` or raises :class:`TopicalRefused`.

    ``date`` is ``YYYY-MM-DD`` or ``"next"``: the first window not yet begun,
    after the latest SCHEDULED ``due_at``, that holds no PENDING row (only
    ``window`` when one is given, else the default windows). With a date and
    no window, the first window of that day not yet begun that holds no
    PENDING row, else the first one not yet begun at all. Any slot whose
    window has begun is refused. An extra may share a slot with a queued row.
    """
    tz = bc.posting_timezone()
    now = now or datetime.now(timezone.utc)
    name = _check_window(window) if window else None
    occupied = {_row_slot(v) for v in state.rows.values()
                if v.get("status") == cp.PENDING and v.get("row")}
    occupied |= cp.topical_slots(state)

    if str(date or NEXT).strip().lower() == NEXT:
        latest = _latest_scheduled_due(state)
        names = [name] if name else sorted(bc.DEFAULT_WINDOWS,
                                           key=cp.window_rank)
        day = now.astimezone(tz).date()
        for _ in range(SEARCH_DAYS):
            for w in names:
                slot = (day.isoformat(), w)
                start = _slot_start(slot, tz)
                if start <= now.astimezone(tz) or slot in occupied:
                    continue
                if latest is not None and start <= latest:
                    continue
                return _plan(MODE_EXTRA, slot, [], True)
            day = day + timedelta(days=1)
        raise TopicalRefused("no free slot in the next %d days" % SEARCH_DAYS)

    day = _check_date(date).isoformat()
    if name:
        slot = (day, name)
    else:
        open_ = [(day, w) for w in sorted(bc.DEFAULT_WINDOWS,
                                          key=cp.window_rank)
                 if not _begun((day, w), now, tz)]
        if not open_:
            raise TopicalRefused("every window of %s has already begun; pick "
                                 "a later day" % day)
        free = [s for s in open_ if s not in occupied]
        slot = (free or open_)[0]
    if _begun(slot, now, tz):
        _refuse_begun(slot)
    return _plan(MODE_EXTRA, slot, [], True)


def plan_topical_bump(state, date=NEXT, window=None, cadence=None, now=None):
    """Plan a bump. Returns ``{"mode", "date", "time_window", "moves",
    "send_now"}`` or raises :class:`TopicalRefused`.

    ``moves`` is ``[{"key", "preview", "old_date", "old_window", "new_date",
    "new_window"}]`` in queue order. ``cadence`` is a ``topup.Cadence`` or
    None (see :func:`_next_after_end`). ``"next"`` is the first PENDING row's
    slot. With a date and no window: the first PENDING row's slot on that day,
    else that day's first default window not yet begun.
    """
    tz = bc.posting_timezone()
    now = now or datetime.now(timezone.utc)
    pending = _pending_entries(state)
    slots = [_row_slot(v) for _k, v in pending]

    if slots and _begun(slots[0], now, tz):
        raise TopicalRefused(
            "the queue is overdue (first queued post was due %s); use Extra, "
            "or re-date the queue first" % slots[0][0])

    if str(date or NEXT).strip().lower() == NEXT:
        if window:
            raise TopicalRefused("a bump to next takes the first queued "
                                 "post's slot; give a date to choose a window")
        if not slots:
            raise TopicalRefused("nothing is queued to bump; use Extra")
        slot = slots[0]
    else:
        day = _check_date(date).isoformat()
        if window:
            slot = (day, _check_window(window))
        else:
            on_day = [s for s in slots if s[0] == day]
            if on_day:
                slot = on_day[0]
            else:
                open_ = [(day, w) for w in sorted(bc.DEFAULT_WINDOWS,
                                                  key=cp.window_rank)
                         if not _begun((day, w), now, tz)]
                if not open_:
                    raise TopicalRefused("every window of %s has already "
                                         "begun; pick a later day" % day)
                slot = open_[0]

    if _begun(slot, now, tz):
        _refuse_begun(slot)
    latest = _latest_scheduled_due(state)
    if latest is not None and _slot_start(slot, tz) <= latest:
        raise TopicalRefused(USE_EXTRA)

    first = next((i for i, s in enumerate(slots)
                  if _slot_order(s) >= _slot_order(slot)), None)
    moves = []
    if first is not None:
        for i in range(first, len(slots)):
            new = (slots[i + 1] if i + 1 < len(slots)
                   else _next_after_end(slots[-1], cadence))
            key, entry = pending[i]
            moves.append({"key": key,
                          "preview": cp.row_preview(entry.get("row") or {}, 80),
                          "old_date": slots[i][0], "old_window": slots[i][1],
                          "new_date": new[0], "new_window": new[1]})
    moved = {m["key"]: (m["new_date"], m["new_window"]) for m in moves}
    remaining = [moved.get(k, s) for (k, _v), s in zip(pending, slots)]
    send_now = all(_slot_order(slot) < _slot_order(s) for s in remaining)
    return _plan(MODE_BUMP, slot, moves, send_now)


def plan(state, mode, date=NEXT, window=None, cadence=None, now=None):
    """Dispatch to the planner for ``mode``."""
    if mode == MODE_EXTRA:
        return plan_topical_extra(state, date, window, now=now)
    if mode == MODE_BUMP:
        return plan_topical_bump(state, date, window, cadence=cadence, now=now)
    raise TopicalRefused("mode must be extra or bump, got %r" % (mode,))


# ─── config ──────────────────────────────────────────────────────────────────

def channel_cadence(profile, platform, profile_cfg=None):
    """The overlay's ``cadence`` as a ``topup.Cadence``, or None if it has
    none. A malformed one refuses."""
    cfg = profile_cfg if profile_cfg is not None else pm.get_profile_config(profile)
    section = (cfg or {}).get("scheduled_posting")
    overlays = section.get("platforms") if isinstance(section, dict) else None
    overlay = overlays.get(platform) if isinstance(overlays, dict) else None
    if not isinstance(overlay, dict) or "cadence" not in overlay:
        return None
    where = "scheduled_posting.platforms.%s.cadence" % platform
    try:
        return topup.parse_cadence(overlay["cadence"], where)
    except topup.TopupRefused as exc:
        raise TopicalRefused(str(exc)) from None


# ─── apply ───────────────────────────────────────────────────────────────────

def _apply(state, plan_, row, platform, now):
    """Write the moves and the new row into ``state`` in one save. Returns the
    new row's key."""
    stamp = now.astimezone(timezone.utc).isoformat()
    for m in plan_["moves"]:
        entry = state.rows[m["key"]]
        moved = entry["row"]
        moved["date"] = m["new_date"]
        moved["time_window"] = m["new_window"]
        moved[cp.PINNED_KEY] = m["key"]
        entry["redated_at"] = stamp
    rkey = cp.row_key(row, platform)
    state.rows[rkey] = {
        "status": cp.PENDING, "row": dict(row), "text": cp.row_preview(row),
        "first_comment_link": cp.row_link(row), "errors": [],
        cp.TOPICAL: {"mode": plan_["mode"], "at": stamp},
        "updated_at": stamp,
    }
    state.save()
    return rkey


def _production_gate(platform, resolved, allow_production):
    """The gate ``dashboard._production_gate`` applies, before any write or
    Buffer call. Raises ``pm.ProductionAccessRefused``."""
    if channels.resolve(platform).identity_check == channels.BUFFER_HANDLE:
        pm.check_declared_production(
            resolved.get("identity_slug"),
            "schedule a Buffer post on %s" % platform,
            allow_production=allow_production)


def topical_post(profile, platform, row, mode, date=NEXT, window=None,
                 dry_run=False, now=None, out=print, allow_production=False,
                 scheduling_busy=None):
    """Queue ``row`` as a topical post and, if first in line, send it.

    Returns ``(exit_code, summary)``. ``row`` holds the post's columns
    (``post_text`` and optionally ``image_path``, ``first_comment_link`` /
    ``link``, ``tags``); ``date`` and ``time_window`` come from the plan.
    ``allow_production`` is True only for the dashboard, as in
    ``_gated_schedule_pass``. ``scheduling_busy``, if given, is a callable
    returning True while a scheduling pass runs in this process (the
    dashboard passes ``not can_start_scheduling_task(profile)``).

    A dry run reads the state without the lock, writes nothing, makes no
    Buffer call, and prints each move and whether it would send now.
    """
    platform = (platform or "").strip().lower()
    now = now or datetime.now(timezone.utc)
    tag = "topical-post %s/%s %s%s" % (profile, platform, mode,
                                       " [dry-run]" if dry_run else "")
    summary = {"profile": profile, "platform": platform, "mode": mode,
               "dry_run": dry_run, "date": None, "time_window": None,
               "key": None, "moves": [], "send_now": None, "sent": None,
               "note": None, "refused": None, "lines": []}

    def say(line):
        summary["lines"].append(line)
        out(line)

    def refuse(code, msg):
        line = "%s: REFUSED: %s" % (tag, msg)
        logger.warning(line)
        say(line)
        summary["refused"] = msg
        summary["exit"] = code
        return code, summary

    if mode not in MODES:
        return refuse(EXIT_REFUSED, "mode must be extra or bump, got %r"
                      % (mode,))
    if not isinstance(row, dict):
        return refuse(EXIT_REFUSED, "the post must be an object of columns")
    if not (row.get("post_text") or "").strip():
        return refuse(EXIT_REFUSED, "a topical post needs its text; nothing "
                      "here writes post text")
    if platform not in channels.REGISTRY:
        return refuse(EXIT_REFUSED, "unknown channel %r" % platform)
    if not pm.profile_automations_enabled(profile):
        return refuse(EXIT_REFUSED, pm.automations_disabled_message(profile))
    if scheduling_busy is not None and scheduling_busy():
        return refuse(EXIT_REFUSED, "a scheduling pass is already running for "
                      "this profile; wait for it to finish")

    try:
        resolved = pm.resolve_scheduled(profile, platform)
    except pm.ScheduledConfigError as exc:
        return refuse(EXIT_REFUSED, str(exc))
    channel_id = resolved.get("channel_id")
    if not channel_id and not dry_run:
        return refuse(EXIT_REFUSED, "no Buffer channel is configured for "
                      "%s/%s" % (profile, platform))
    try:
        cadence = channel_cadence(profile, platform)
    except TopicalRefused as exc:
        return refuse(EXIT_REFUSED, str(exc))
    try:
        _production_gate(platform, resolved, allow_production)
    except pm.ProductionAccessRefused as exc:
        return refuse(EXIT_PRODUCTION_REFUSED, str(exc))

    channel = channels.resolve(platform)
    clean = {k: v for k, v in row.items()
             if k not in ("date", "time_window", cp.PINNED_KEY)}
    state = cp.PipelineState(profile_name=profile, platform=platform)

    if dry_run:
        work = copy.deepcopy(state)
        work.save = lambda: None
        if not channel_id:
            say("%s: note: no Buffer channel is configured; a real run would "
                "refuse" % tag)
        return _run(tag, summary, work, clean, mode, date, window, cadence,
                    channel, None, resolved, now, say, refuse, dry_run=True,
                    allow_production=allow_production)

    boards = None
    if channel.board_lookup:
        try:
            boards = bc.channel_boards(channel_id, key=resolved.get("api_key"))
        except Exception as exc:
            return refuse(EXIT_BUFFER_ERROR, "could not read the channel's "
                          "boards: %s" % exc)
    try:
        with publisher_lock.channel_lock(state.path, "topical-post %s/%s"
                                         % (profile, platform)):
            state.reload()
            return _run(tag, summary, state, clean, mode, date, window,
                        cadence, channel, boards, resolved, now, say, refuse,
                        dry_run=False, allow_production=allow_production)
    except publisher_lock.PublisherBusy as exc:
        return refuse(EXIT_REFUSED, str(exc))


def _run(tag, summary, state, clean, mode, date, window, cadence, channel,
         boards, resolved, now, say, refuse, dry_run, allow_production):
    platform = summary["platform"]
    tz = bc.posting_timezone()
    try:
        plan_ = plan(state, mode, date, window, cadence=cadence, now=now)
    except TopicalRefused as exc:
        return refuse(EXIT_REFUSED, str(exc))

    row = dict(clean, date=plan_["date"], time_window=plan_["time_window"])
    problems = cp.queue_problems(row, platform,
                                 boards if channel.board_lookup else None,
                                 now=now, tz=tz)
    if dry_run and channel.board_lookup:
        # The board list is a Buffer read; a dry run makes none.
        problems = [p for p in problems if "board" not in p.lower()]
        say("%s: note: the board is not checked in a dry run" % tag)
    if problems:
        return refuse(EXIT_REFUSED, "the post does not pass the channel's "
                      "checks: %s" % "; ".join(problems))
    rkey = cp.row_key(row, platform)
    if rkey in state.rows:
        return refuse(EXIT_REFUSED, "this post is already in the queue "
                      "(%s, %s)" % (rkey, state.rows[rkey].get("status")))

    summary.update(date=plan_["date"], time_window=plan_["time_window"],
                   key=rkey, moves=plan_["moves"], send_now=plan_["send_now"])
    say("%s: new post at %s %s (key %s): %s" % (
        tag, plan_["date"], plan_["time_window"], rkey,
        cp.row_preview(row, 80)))
    for m in plan_["moves"]:
        say("%s: %s %s %s %s -> %s %s | %s" % (
            tag, "would move" if dry_run else "moving", m["key"],
            m["old_date"], m["old_window"], m["new_date"], m["new_window"],
            m["preview"]))
    if not plan_["moves"]:
        say("%s: no queued post moves" % tag)
    say("%s: %s to Buffer now: %s" % (
        tag, "would send" if dry_run else "send",
        "yes" if plan_["send_now"] else
        "no (it goes out with the next schedule or top-up)"))
    if dry_run:
        summary["note"] = "dry run: nothing written, nothing sent"
        summary["exit"] = EXIT_OK
        say("%s: dry run; nothing written, nothing sent" % tag)
        return EXIT_OK, summary

    _apply(state, plan_, row, platform, now)
    say("%s: queued %s at %s %s; %d post(s) moved" % (
        tag, rkey, plan_["date"], plan_["time_window"], len(plan_["moves"])))
    if not plan_["send_now"]:
        summary["note"] = "queued; it goes out with the next schedule or top-up"
        summary["exit"] = EXIT_OK
        return EXIT_OK, summary
    return _send_one(tag, summary, state, rkey, resolved, allow_production,
                     say)


def _send_one(tag, summary, state, rkey, resolved, allow_production, say):
    """One ``schedule_pass`` for the new row only, ``max_new=1``."""
    platform = summary["platform"]
    channel_id = resolved["channel_id"]
    key = resolved.get("api_key")

    def done(code, note):
        summary["note"] = note
        summary["exit"] = code
        say("%s: %s" % (tag, note))
        return code, summary

    try:
        slots = bc.scheduled_slots(channel_id, key=key, max_age=0)
    except Exception as exc:
        return done(EXIT_BUFFER_ERROR, "queued; could not read Buffer's free "
                    "slots (%s), so it was not sent; it goes out with the "
                    "next schedule or top-up" % exc)
    if slots.get("free", 0) < 1:
        return done(EXIT_OK, NO_FREE_SLOT)

    row = dict(state.rows[rkey]["row"])
    try:
        results = cp.schedule_pass(
            [row], channel_id, state, key=key, profile_name=summary["profile"],
            platform=platform, identity_slug=resolved.get("identity_slug"),
            max_new=1, slot_limit=slots.get("limit"),
            allow_production=allow_production)
    except pm.ProductionAccessRefused as exc:
        return done(EXIT_PRODUCTION_REFUSED, "queued, not sent: %s" % exc)
    except cp.IdentityRefused as exc:
        return done(EXIT_REFUSED, "queued, not sent: %s" % exc)
    res = results[0] if results else {}
    if res.get("status") == cp.SCHEDULED and res.get("key") == rkey:
        summary["sent"] = {"key": rkey, "post_id": res.get("post_id"),
                           "due_at": res.get("due_at")}
        return done(EXIT_OK, "sent to Buffer: post %s due %s"
                    % (res.get("post_id"), res.get("due_at")))
    return done(EXIT_BUFFER_ERROR, "queued; the send came back %s (%s %s)" % (
        res.get("status"), res.get("stage") or "",
        "; ".join(res.get("errors") or [res.get("note") or ""])))

