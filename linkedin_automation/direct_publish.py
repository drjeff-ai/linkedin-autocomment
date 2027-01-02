"""Direct publishing: the app's own queue and due-post sender (D-065, DEC-132).

Buffer holds a post and publishes it when it is due. A direct API (Bluesky,
Threads) publishes the moment it is called, so for a channel in
``channels.DIRECT`` the app keeps the queue itself, in the same per-channel
state file every overlay channel uses (``data/<profile>/<id>/``), and
``post_due`` sends what is due. A Windows task runs it; registering that task
is the strategist's call.

Row states (the ``status`` field):

* ``pending``: queued by ``queue_csv``; not yet given a time.
* ``scheduled``: accepted, with ``due_at`` (UTC ISO) from the row's date and
  time window, the same rule Buffer rows get (``buffer_client.due_at``).
* ``sending``: written just before the publisher is called. A row still here
  on the next run means a run stopped mid-send, and whether it posted is
  unknown, so it goes to ``error`` and is never sent again on its own. A
  duplicate post cannot be taken back; a missed one can be re-queued.
* ``sent``: with the platform's ``post_id`` and ``url``.
* ``error``: with the message in ``errors``. Terminal until a person re-queues.

Rules: a row more than :data:`MISSED_AFTER` late is not posted ("missed its
window"). No retry within a run. A failure on one row does not stop the next.
Everything runs under the channel's publisher lock (``publisher_lock``), the
same one every Buffer publisher takes, so two senders cannot both send a row.

One publisher per channel: the overlay must name its ``publisher``
explicitly, and an overlay that also names a Buffer channel or key is
refused, because the channel would have two publishers.
"""

import logging
from datetime import datetime, timedelta, timezone

from . import buffer_client as bc
from . import channels
from . import csv_pipeline as cp
from . import profile_manager as pm
from . import publisher_lock

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REFUSED = 2
EXIT_PRODUCTION_REFUSED = pm.EXIT_PRODUCTION_REFUSED

PENDING = cp.PENDING
SCHEDULED = cp.SCHEDULED
SENDING = "sending"
SENT = "sent"
ERROR = "error"

#: A row this late is not posted. A post hours after its slot reads as a
#: mistake, and the task's next run is minutes away, not hours.
MISSED_AFTER = timedelta(hours=6)

#: Overlay keys that belong to Buffer. Either one on a direct channel's
#: overlay means a second publisher for the channel.
BUFFER_KEYS = ("buffer_channel_id", "buffer_api_key_env")

#: Overlay keys every direct channel reads. Each client adds its own.
COMMON_KEYS = ("publisher", "identity_slug")

MISSED_MESSAGE = "missed its window"
INTERRUPTED_MESSAGE = (
    "a previous run stopped while sending this row, so whether it posted is "
    "unknown. Check the platform before re-queueing it; it is never resent "
    "on its own.")


class DirectConfigError(ValueError):
    """A direct channel's settings cannot be used. Nothing was sent."""


class DirectPublishError(RuntimeError):
    """The platform refused or failed one post. ``posted`` is True when part
    of it is live (a thread's first post), so the row must not be re-sent."""

    def __init__(self, message, posted=False, result=None):
        super().__init__(message)
        self.posted = posted
        #: ``{"post_id", "url"}`` of the part that is live, when ``posted``.
        self.result = result


def _clients():
    # Imported here: each client imports this module for its error types.
    from . import bluesky_client
    from . import threads_client
    return {channels.BLUESKY_API: bluesky_client,
            channels.THREADS_API: threads_client}


def client_for(channel):
    """The client module that publishes ``channel``."""
    return _clients()[channel.publisher]


def direct_overlay(profile, platform):
    """The profile's overlay for ``platform``, checked for one publisher.

    Returns ``(channel, overlay)``. Raises :class:`DirectConfigError`.
    """
    channel = channels.DIRECT.get(platform)
    if channel is None:
        raise DirectConfigError(
            "%r is not a direct channel; direct channels: %s"
            % (platform, ", ".join(sorted(channels.DIRECT))))
    section = (pm.get_profile_config(profile) or {}).get("scheduled_posting")
    overlays = section.get("platforms") if isinstance(section, dict) else None
    overlay = overlays.get(platform) if isinstance(overlays, dict) else None
    if not isinstance(overlay, dict):
        raise DirectConfigError(
            "profile %r has no scheduled_posting.platforms.%s section"
            % (profile, platform))
    named = str(overlay.get("publisher") or "").strip()
    if named != channel.publisher:
        raise DirectConfigError(
            "scheduled_posting.platforms.%s must say publisher: %s explicitly "
            "(it says %r). A direct channel is never assumed."
            % (platform, channel.publisher, named or None))
    buffer_keys = [k for k in BUFFER_KEYS
                   if pm.scheduled_config_str(overlay.get(k))]
    if buffer_keys:
        raise DirectConfigError(
            "scheduled_posting.platforms.%s names %s as well as publisher %s, "
            "so the channel would have two publishers and could post twice. "
            "Remove the Buffer settings once its Buffer queue is empty."
            % (platform, " and ".join(buffer_keys), channel.publisher))
    known = set(COMMON_KEYS) | set(client_for(channel).OVERLAY_KEYS)
    unknown = sorted(k for k in overlay if k not in known)
    if unknown:
        raise DirectConfigError(
            "scheduled_posting.platforms.%s has keys a direct channel does not "
            "read: %s. Known: %s" % (platform, ", ".join(unknown),
                                     ", ".join(sorted(known))))
    return channel, overlay


def identity_of(channel, overlay):
    """The identity the production gate checks: ``identity_slug``, or the
    client's own account name when the overlay sets none."""
    slug = pm.scheduled_config_str(overlay.get("identity_slug"))
    return slug or client_for(channel).default_identity(overlay)


def parse_utc(value):
    """A stored UTC ISO timestamp (``...Z`` or ``+00:00``) as an aware
    datetime, or None when it does not parse."""
    try:
        when = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    return when.astimezone(timezone.utc)


def _utc_z(when):
    return when.astimezone(timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


#: Passed as ``now`` to ``buffer_client.due_at`` so it never refuses a past
#: time: here a late row is the sender's call (the 6-hour window), not the
#: queue's.
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def accept_pending(state, tz=None, write=True):
    """Give every PENDING row its ``due_at`` and make it SCHEDULED.

    Returns ``[(key, due_at or None, error or None)]``. A row whose date or
    window no longer parses goes to ERROR. With ``write=False`` nothing is
    stored.
    """
    tz = tz or bc.posting_timezone()
    out = []
    for key in sorted(state.rows):
        entry = state.rows[key]
        if entry.get("status") != PENDING:
            continue
        row = entry.get("row") or {}
        try:
            due = bc.due_at(row.get("date"), row.get("time_window"), tz=tz,
                            now=_EPOCH)
        except bc.BufferError as exc:
            out.append((key, None, str(exc)))
            if write:
                state.update(key, status=ERROR, errors=[str(exc)])
            continue
        out.append((key, due, None))
        if write:
            state.update(key, status=SCHEDULED, due_at=due, errors=[])
    return out


def queue_csv(profile, platform, rows, dry_run=False, now=None, out=print):
    """Queue a calendar's rows on a direct channel and accept them.

    Validation is the shared one (``csv_pipeline.queue_rows``), so a row is
    checked against the channel's limits while a person is looking. Returns
    ``(exit_code, summary)``.
    """
    tag = "direct-queue %s/%s%s" % (profile, platform,
                                    " [dry-run]" if dry_run else "")
    summary = {"accepted": 0, "rejected": 0, "skipped": 0}
    try:
        channel, _overlay = direct_overlay(profile, platform)
    except DirectConfigError as exc:
        out("%s: REFUSED: %s" % (tag, exc))
        return EXIT_REFUSED, summary
    tz = bc.posting_timezone()
    state = cp.PipelineState(profile_name=profile, platform=channel.id)
    if dry_run:
        for index, row in enumerate(rows, start=1):
            problems = cp.queue_problems(row, channel.id, now=now, tz=tz)
            key = cp.row_key(row, channel.id)
            if problems:
                summary["rejected"] += 1
                out("  REJECT row %d (%s): %s" % (index, key, "; ".join(problems)))
            elif key in state.rows:
                summary["skipped"] += 1
                out("  SKIP row %d (%s): already %s"
                    % (index, key, state.rows[key].get("status")))
            else:
                summary["accepted"] += 1
                out("  would queue row %d (%s): %s"
                    % (index, key, cp.row_preview(row, 80)))
        out("%s: would queue %d, rejected %d, skipped %d (nothing written)"
            % (tag, summary["accepted"], summary["rejected"], summary["skipped"]))
        return (EXIT_ERROR if summary["rejected"] else EXIT_OK), summary
    try:
        with publisher_lock.channel_lock(state.path, tag):
            state.reload()
            accepted, rejected, skipped, warnings = cp.queue_rows(
                rows, state, now=now, tz=tz)
            accepted_times = dict((k, d) for k, d, _e in accept_pending(state, tz))
    except publisher_lock.PublisherBusy as exc:
        out("%s: REFUSED: %s" % (tag, exc))
        return EXIT_REFUSED, summary
    for w in warnings:
        out("  WARNING: %s" % w)
    for r in rejected:
        out("  REJECT row %d (%s): %s" % (r["index"], r["key"], "; ".join(r["errors"])))
    for s in skipped:
        out("  SKIP row %d (%s): %s" % (s["index"], s["key"], s["reason"]))
    for a in accepted:
        out("  QUEUED row %d (%s) due %s" % (a["index"], a["key"],
                                             accepted_times.get(a["key"])))
    summary.update(accepted=len(accepted), rejected=len(rejected),
                   skipped=len(skipped))
    out("%s: queued %d, rejected %d, skipped %d"
        % (tag, len(accepted), len(rejected), len(skipped)))
    return (EXIT_ERROR if rejected else EXIT_OK), summary


def due_rows(state, now):
    """``(due, late, waiting)``: SCHEDULED rows due within the window, those
    past it, and the count not yet due. ``due`` and ``late`` are
    ``[(due_at, key)]`` in ``due_at`` order; a row whose ``due_at`` does not
    parse is in ``late`` with None, so it is named, never silently kept."""
    due, late, waiting = [], [], 0
    for key, entry in state.rows.items():
        if entry.get("status") != SCHEDULED:
            continue
        when = parse_utc(entry.get("due_at"))
        if when is None:
            late.append((None, key))
        elif when > now:
            waiting += 1
        elif now - when > MISSED_AFTER:
            late.append((when, key))
        else:
            due.append((when, key))
    def order(pair):
        return (pair[0] is None, pair[0] or now, pair[1])
    return sorted(due, key=order), sorted(late, key=order), waiting


def compose(channel, row):
    """The body the platform receives: text, tags, and the link in the body."""
    return cp.compose_for_platform(row.get("post_text"), row.get("tags"),
                                   cp.row_link(row), channel.id)


def send_problem(channel, row, body):
    """Why this row cannot be sent as it stands, checked again at send time
    with the same rules as queue time. None when it can."""
    problem = cp.text_limit_problem(body, channel.id)
    if problem:
        return problem
    thread = (str(row.get(channel.thread_column) or "").strip()
              if channel.thread_column else "")
    if thread:
        problem = cp.text_limit_problem(thread, channel.id)
        if problem:
            return "%s (the %s reply)" % (problem, channel.thread_column)
    image = cp.row_image_path(row)
    if image:
        return cp.image_size_problem(image, channel)
    return None


def post_due(profile, platform, dry_run=False, now=None, out=print,
             env=None, publisher_factory=None):
    """Send every SCHEDULED row that is due, in ``due_at`` order.

    ``publisher_factory(channel, profile, overlay, env, now)`` builds the
    object whose ``publish(body, row)`` posts one row and returns
    ``{"post_id", "url"}`` (tests inject one); by default it is the channel's
    client's ``publisher_for``. It is built only when a row is to be sent and
    never in a dry run. Returns ``(exit_code, summary)``.
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tag = "post-due %s/%s%s" % (profile, platform,
                                " [dry-run]" if dry_run else "")
    summary = {"sent": [], "missed": [], "errors": [], "accepted": 0,
               "waiting": 0, "would_send": []}

    def refuse(code, msg):
        out("%s: REFUSED: %s" % (tag, msg))
        summary["refused"] = msg
        return code, summary

    try:
        channel, overlay = direct_overlay(profile, platform)
    except DirectConfigError as exc:
        return refuse(EXIT_REFUSED, str(exc))
    client = client_for(channel)
    problem = client.config_problem(profile, overlay, env=env, now=now)
    if problem:
        return refuse(EXIT_REFUSED, problem)
    try:
        pm.check_declared_production(
            identity_of(channel, overlay),
            "post directly on %s" % platform, allow_production=False)
    except pm.ProductionAccessRefused as exc:
        return refuse(EXIT_PRODUCTION_REFUSED, str(exc))

    state = cp.PipelineState(profile_name=profile, platform=channel.id)
    try:
        with publisher_lock.channel_lock(state.path, tag):
            state.reload()
            return _locked(tag, summary, state, channel, overlay, profile,
                           dry_run, now, out, env,
                           publisher_factory or client.publisher_for)
    except publisher_lock.PublisherBusy as exc:
        return refuse(EXIT_REFUSED, str(exc))


def _locked(tag, summary, state, channel, overlay, profile, dry_run, now, out,
            env, factory):
    write = not dry_run
    for key, entry in sorted(state.rows.items()):
        if entry.get("status") == SENDING:
            summary["errors"].append(key)
            out("  ERROR %s: %s" % (key, INTERRUPTED_MESSAGE))
            if write:
                state.update(key, status=ERROR, errors=[INTERRUPTED_MESSAGE])

    accepted = accept_pending(state, write=write)
    for key, due, err in accepted:
        if err:
            summary["errors"].append(key)
            out("  ERROR %s: %s" % (key, err))
        else:
            summary["accepted"] += 1
            out("  %s %s into the queue, due %s"
                % ("would accept" if dry_run else "accepted", key, due))
    if dry_run:
        # Nothing was written, so the accepted rows are judged as if it had.
        view = _DryView(state, accepted)
    else:
        view = state
    due, late, waiting = due_rows(view, now)
    summary["waiting"] = waiting

    for when, key in late:
        summary["missed"].append(key)
        late_by = ("%.1f h late" % ((now - when).total_seconds() / 3600)
                   if when else "due_at unreadable")
        out("  MISSED %s due %s (%s): %s; not posted"
            % (key, _utc_z(when) if when else view.rows[key].get("due_at"),
               late_by, MISSED_MESSAGE))
        if write:
            state.update(key, status=ERROR, errors=[MISSED_MESSAGE])

    publisher = None
    for when, key in due:
        row = view.rows[key].get("row") or {}
        body = compose(channel, row)
        problem = send_problem(channel, row, body)
        if problem:
            summary["errors"].append(key)
            out("  ERROR %s: %s" % (key, problem))
            if write:
                state.update(key, status=ERROR, errors=[problem])
            continue
        if dry_run:
            summary["would_send"].append(key)
            out("  would send %s due %s: %s"
                % (key, _utc_z(when), cp.row_preview({"post_text": body}, 80)))
            continue
        if publisher is None:
            try:
                publisher = factory(channel, profile, overlay, env, now)
            except (DirectConfigError, DirectPublishError) as exc:
                # Nothing was sent, and the rows stay SCHEDULED for the next
                # run: a credentials problem is not the rows' fault.
                out("  REFUSED: could not start the %s publisher: %s"
                    % (channel.label, exc))
                summary["refused"] = str(exc)
                return _done(tag, summary, out, EXIT_REFUSED)
        state.update(key, status=SENDING, sending_at=_utc_z(now))
        try:
            result = publisher.publish(body, row)
        except DirectPublishError as exc:
            summary["errors"].append(key)
            out("  ERROR %s: %s" % (key, exc))
            # A thread whose first post went out is live: recorded as sent,
            # with the error beside it, so it is never posted again.
            if exc.posted and exc.result:
                state.update(key, status=SENT, errors=[str(exc)],
                             sent_at=_utc_z(now), **exc.result)
            else:
                state.update(key, status=ERROR, errors=[str(exc)])
            continue
        except Exception as exc:  # a bug or an unexpected transport error
            logger.exception("post-due %s: unexpected error", key)
            summary["errors"].append(key)
            msg = "unexpected %s; whether it posted is unknown" % type(exc).__name__
            out("  ERROR %s: %s" % (key, msg))
            state.update(key, status=ERROR, errors=[msg])
            continue
        summary["sent"].append(key)
        state.update(key, status=SENT, errors=[], sent_at=_utc_z(now),
                     **result)
        out("  SENT %s: %s" % (key, result.get("url") or result.get("post_id")))

    code = EXIT_ERROR if (summary["errors"] or summary["missed"]) else EXIT_OK
    return _done(tag, summary, out, code)


def _done(tag, summary, out, code):
    if "would_send" in summary and summary["would_send"]:
        verb = "would send %d" % len(summary["would_send"])
    else:
        verb = "sent %d" % len(summary["sent"])
    out("%s: %s, missed %d, errors %d, not due yet %d"
        % (tag, verb, len(summary["missed"]), len(summary["errors"]),
           summary["waiting"]))
    return code, summary


class _DryView(object):
    """The state as a dry run would leave it, without writing: PENDING rows
    read as SCHEDULED with the ``due_at`` they would get."""

    def __init__(self, state, accepted):
        self.rows = {}
        times = dict((k, d) for k, d, e in accepted if not e)
        for key, entry in state.rows.items():
            entry = dict(entry)
            if key in times:
                entry.update(status=SCHEDULED, due_at=times[key])
            self.rows[key] = entry
