"""YouTube posting plans: held days, retired videos, titles, plan files (R14, D-047, DEC-097).

* :func:`hold` and :func:`unhold` keep a day free for a video that is not here
  yet (``held_dates`` in the YouTube state). ``assign_dates``, the bump cascade
  and replan never put a video on a held day by themselves; an explicit date
  does, and clears the hold (``youtube_series.apply_moves``).
* :func:`retire` sets a video private with no ``publishAt`` (``videos.update
  part=status``), takes it out of its series playlist, and marks it
  ``retired``. It never deletes, and no code publishes a retired video again.
* :func:`set_title` changes one video's title on YouTube (``videos.update
  part=snippet``) after reading the current snippet, so every other snippet
  field goes back as it was. The text is used verbatim (DEC-005) and stored as
  ``title_override``, which wins over youtube.md from then on.
* :func:`set_description` does the same for a description read from a file
  (D-064 L3), stored as ``description_override``.
* :func:`apply_plan` reads a plan file (a JSON list of ``{date, item}``,
  ``{date, hold_label}``, ``{retire: [...]}`` and ``{titles: {item: title}}``),
  works out every action, checks the units against today's quota (the comment
  reserve may be used: a plan is Jeff-initiated, DEC-092(5)), and refuses
  before any call when anything is wrong. Then: retire, moves (latest first,
  through ``apply_moves``), holds, titles.

Every Google call is charged to the quota ledger and logged to the paid-call
ledger before it is made (``youtube_series._Session``), and none is retried.
"""

import copy
import json
import logging
import math
import re
from datetime import date, datetime, timezone

from . import youtube_api
from . import youtube_channel as yt
from . import youtube_series as ys

logger = logging.getLogger(__name__)

#: ``videos.update part=snippet`` replaces the whole part, so these go back
#: exactly as read; only ``title`` changes.
SNIPPET_WRITABLE = ("title", "description", "tags", "categoryId",
                    "defaultLanguage", "defaultAudioLanguage")
TITLE_UNITS = ys.LIST_UNITS + ys.UPDATE_UNITS
DESCRIPTION_UNITS = ys.LIST_UNITS + ys.UPDATE_UNITS
PLAN_KEYS = ({"date", "item"}, {"date", "hold_label"}, {"retire"}, {"titles"})


# ── shared checks ───────────────────────────────────────────────────────────

def parse_day(value):
    """A local date from ``YYYY-MM-DD`` (a ``date`` passes through)."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise yt.YouTubeRefused("date must be YYYY-MM-DD, got %r" % (value,))
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise yt.YouTubeRefused("date must be a real YYYY-MM-DD day, got %r" % (value,))


def _check_slot(day, cfg, now, what):
    """Refuse a day whose normal slot is under 2 hours away (or past)."""
    slot = yt.slot_time(day, cfg, 0)
    if slot - now < ys.LOCK_AHEAD:
        raise yt.YouTubeRefused("%s %s: its slot %s is past or under 2 hours away"
                                % (what, day.isoformat(), ys._label(yt.utc_z(slot), cfg)))
    return slot


def _videos_on(state, cfg, day, final=None):
    """Short ids with a normal slot on local ``day`` (``final`` overrides
    dates). A long video (D-064) does not take a Short's day."""
    final = final or {}
    out = []
    for item_id, rec in state["items"].items():
        if yt.is_long(rec):
            continue
        iso = final.get(item_id, rec.get("publish_at"))
        if iso and ys.held_day_of({yt.HELD_FIELD: {day.isoformat(): ""}}, cfg, iso) == day:
            out.append(item_id)
    return sorted(out)


def _record(state, item_id):
    rec = state["items"].get(item_id)
    if rec is None:
        raise yt.YouTubeRefused("no item %s in the state" % item_id)
    return rec


# ── held days ───────────────────────────────────────────────────────────────

def _check_hold(state, cfg, day, label, now):
    if not isinstance(label, str) or not label.strip():
        raise yt.YouTubeRefused("a held day needs a label")
    _check_slot(day, cfg, now, "hold")
    taken = _videos_on(state, cfg, day)
    if taken:
        raise yt.YouTubeRefused("%s already publishes on %s; move it first"
                                % (", ".join(taken), day.isoformat()))


def hold(profile, day, label, now=None, out=print):
    """``youtube-hold``: keep ``day`` free for ``label``. Local only."""
    now = now or datetime.now(timezone.utc)

    def body(cfg, summary, tag, refuse):
        d = parse_day(day)
        state = yt.load_state(profile)
        _check_hold(state, cfg, d, label, now)
        holds = yt.held_dates(state)
        before = holds.get(d.isoformat())
        holds[d.isoformat()] = label
        state[yt.HELD_FIELD] = holds
        yt.save_state(profile, state)
        out("  HELD: %s  %r%s" % (d.isoformat(), label,
                                  " (was %r)" % before if before not in (None, label) else ""))
        summary.update(date=d.isoformat(), label=label)
        out("%s: %s held" % (tag, d.isoformat()))
        return yt.EXIT_OK, summary

    return yt._run(profile, "hold", False, out, body)


def unhold(profile, day, now=None, out=print):
    """``youtube-unhold``: free a held day. Local only."""

    def body(cfg, summary, tag, refuse):
        d = parse_day(day)
        state = yt.load_state(profile)
        label = yt.clear_hold(state, d)
        if label is None:
            raise yt.YouTubeRefused("%s is not held" % d.isoformat())
        yt.save_state(profile, state)
        out("  UNHELD: %s  %r" % (d.isoformat(), label))
        summary.update(date=d.isoformat(), label=label)
        out("%s: %s is free" % (tag, d.isoformat()))
        return yt.EXIT_OK, summary

    return yt._run(profile, "unhold", False, out, body)


# ── retire ──────────────────────────────────────────────────────────────────

def retire_problem(rec, now):
    """Why ``rec`` cannot be retired, or None. An already-retired record is
    not a problem; callers skip it."""
    if rec.get("status") == yt.ATTEMPTING:
        return "%s: its upload is not resolved" % rec["id"]
    if yt.display_state(rec, now) == "live":
        return "%s is already public; retire never takes a public video down" % rec["id"]
    return None


def _playlist_of(state, rec):
    entry = (state.get("playlists") or {}).get(rec.get("series_key") or "")
    return entry.get("playlist_id") if entry else None


def retire_units(state, rec):
    """Units to retire ``rec`` (not counting the identity check): the status
    read and update, plus one playlist page read and one delete when its
    series has a stored playlist. Zero when it is not on YouTube."""
    if not rec.get("video_id") or rec.get("status") == yt.RETIRED:
        return 0
    units = ys.LIST_UNITS + ys.UPDATE_UNITS
    if _playlist_of(state, rec):
        units += ys.LIST_UNITS + ys.INSERT_UNITS
    return units


def _retired_status(current):
    """The full writable status as read, private, with no ``publishAt``."""
    body = {k: current[k] for k in ys.WRITABLE_STATUS if k in current and k != "publishAt"}
    body["privacyStatus"] = "private"
    if "selfDeclaredMadeForKids" not in body:
        kids = current.get("madeForKids")
        body["selfDeclaredMadeForKids"] = kids if isinstance(kids, bool) else False
    return body


def _retire_one(profile, cfg, state, session, item_id, now, out, dry_run):
    """Retire one item inside a held lock. Returns ``(done, error)``; raises
    ``YouTubeRefused`` before any call for a refusal."""
    rec = _record(state, item_id)
    if rec.get("status") == yt.RETIRED:
        out("  ALREADY RETIRED: %s" % item_id)
        return False, None
    problem = retire_problem(rec, now)
    if problem:
        raise yt.YouTubeRefused(problem)
    vid = rec.get("video_id")
    pid = _playlist_of(state, rec)
    if dry_run:
        out("  WOULD RETIRE: %s  %s  (was %s)%s, %d units" % (
            item_id, vid or "not uploaded: state only", ys._label(rec.get("publish_at"), cfg),
            ", out of playlist %s" % pid if vid and pid else "", retire_units(state, rec)))
        return True, None
    if vid:
        try:
            st = session.call(ys.LIST_UNITS, "videos.list status", item_id,
                              session.api.video_statuses, [vid]).get(vid)
        except (youtube_api.YouTubeApiError, ys.OverBudget) as exc:
            return False, "%s: %s" % (item_id, exc)
        if st is None:
            raise yt.YouTubeRefused("%s: YouTube does not return video %s; nothing was "
                                    "changed" % (item_id, vid))
        if st.get("privacyStatus") == "public":
            raise yt.YouTubeRefused("%s is public on YouTube; retire never takes a public "
                                    "video down" % item_id)
        try:
            session.call(ys.UPDATE_UNITS, "videos.update status", item_id,
                         session.api.update_video_status, vid, _retired_status(st))
        except (youtube_api.YouTubeApiError, ys.OverBudget) as exc:
            return False, "%s: %s" % (item_id, exc)
    rec["retired"] = {"at": yt.utc_z(now), "publish_at_was": rec.get("publish_at"),
                      "playlist_removed": None}
    rec.update(status=yt.RETIRED, publish_at=None, updated_at=yt.utc_z(now))
    yt.save_state(profile, state)
    line = "  RETIRED: %s  %s, private with no publish time%s" % (
        item_id, vid or "not uploaded", "" if vid else " (state only)")
    out(line)
    logger.info(line.strip())
    if not (vid and pid):
        return True, None
    try:
        removed = _remove_from_playlist(session, pid, vid, item_id)
    except (youtube_api.YouTubeApiError, ys.OverBudget) as exc:
        out("  PLAYLIST: %s  still in playlist %s (%s); remove it in Studio"
            % (item_id, pid, exc))
        return True, "%s: playlist %s: %s" % (item_id, pid, exc)
    rec["retired"]["playlist_removed"] = removed
    yt.save_state(profile, state)
    out("  PLAYLIST: %s  %s playlist %s" % (item_id, "removed from" if removed
                                            else "was not in", pid))
    return True, None


def _remove_from_playlist(session, pid, vid, item_id):
    """Delete every entry of ``vid`` in playlist ``pid``. True when one was."""
    found, token = [], None
    while True:
        page, token = session.call(ys.LIST_UNITS, "playlistItems.list", item_id,
                                   session.api.playlist_item_ids, pid, token)
        found.extend(i for i, v in page if v == vid)
        if not token:
            break
    for entry in found:
        session.call(ys.INSERT_UNITS, "playlistItems.delete", item_id,
                     session.api.delete_playlist_item, entry)
    return bool(found)


def retire(profile, item_id, dry_run=False, now=None, api=None, out=print):
    """``youtube-retire``: never publish ``item_id``. Refuses a public item."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        state = yt.load_state(profile)
        rec = _record(state, item_id)
        session = ys._Session(profile, cfg, api, now)
        units = retire_units(state, rec)
        if units and not session.can(units):
            raise ys.OverBudget("quota: retiring %s needs %d units and %d are left "
                                "today; nothing was changed"
                                % (item_id, session.cost(units), max(session.room(), 0)))
        done, error = _retire_one(profile, cfg, state, session, item_id, now, out, dry_run)
        summary.update(item=item_id, retired=done, error=error)
        out("%s: %s%s" % (tag, ("would retire %s" if dry_run else "retired %s") % item_id
                          if done else "nothing to do", ", error: %s" % error if error else ""))
        return (yt.EXIT_ERROR if error else yt.EXIT_OK), summary

    return yt._run(profile, "retire", dry_run, out, body)


# ── titles ──────────────────────────────────────────────────────────────────

def check_title(title):
    """Refuse a title YouTube would refuse. The text is never changed."""
    if not isinstance(title, str) or not title.strip():
        raise yt.YouTubeRefused("the title is empty")
    if len(title) > yt.TITLE_MAX:
        raise yt.YouTubeRefused("the title is %d characters; YouTube allows %d, and it "
                                "is never cut" % (len(title), yt.TITLE_MAX))
    if "<" in title or ">" in title:
        raise yt.YouTubeRefused("YouTube refuses < and > in a title")


def _title_one(profile, cfg, state, session, item_id, title, now, out, dry_run):
    """Set one title inside a held lock. Returns ``(changed, error)``."""
    rec = _record(state, item_id)
    check_title(title)
    if rec.get("status") == yt.RETIRED:
        raise yt.YouTubeRefused("%s is retired; its title is left alone" % item_id)
    if rec.get("status") == yt.ATTEMPTING:
        raise yt.YouTubeRefused("%s: its upload is not resolved" % item_id)
    old = yt.display_title(rec)
    if old == title and rec.get(yt.TITLE_OVERRIDE) == title:
        out("  TITLE SAME: %s  %r" % (item_id, title))
        return False, None
    vid = rec.get("video_id")
    if dry_run:
        out("  WOULD TITLE: %s  %r -> %r%s" % (item_id, old, title,
                                               ", %d units" % TITLE_UNITS if vid
                                               else " (not uploaded: state only)"))
        return True, None
    if vid:
        try:
            parts = session.call(ys.LIST_UNITS, "videos.list snippet,status", item_id,
                                 session.api.video_parts, [vid]).get(vid)
        except (youtube_api.YouTubeApiError, ys.OverBudget) as exc:
            return False, "%s: %s" % (item_id, exc)
        if parts is None:
            raise yt.YouTubeRefused("%s: YouTube does not return video %s; nothing was "
                                    "changed" % (item_id, vid))
        current = parts["snippet"]
        if not current.get("categoryId"):
            raise yt.YouTubeRefused("%s: YouTube returned no categoryId; nothing was "
                                    "changed" % item_id)
        snippet = {k: current[k] for k in SNIPPET_WRITABLE if k in current}
        snippet["title"] = title
        try:
            session.call(ys.UPDATE_UNITS, "videos.update snippet", item_id,
                         session.api.update_video_snippet, vid, snippet)
        except (youtube_api.YouTubeApiError, ys.OverBudget) as exc:
            return False, "%s: %s" % (item_id, exc)
    rec.setdefault("title_changes", []).append({"at": yt.utc_z(now), "from": old,
                                                "to": title})
    rec["title"] = title
    rec[yt.TITLE_OVERRIDE] = title
    rec["updated_at"] = yt.utc_z(now)
    yt.save_state(profile, state)
    out("  TITLED: %s  %r -> %r%s" % (item_id, old, title, "" if vid else " (state only)"))
    return True, None


def set_title(profile, item_id, title, dry_run=False, now=None, api=None, out=print):
    """``youtube-title``: set ``item_id``'s title to ``title``, verbatim."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        state = yt.load_state(profile)
        rec = _record(state, item_id)
        session = ys._Session(profile, cfg, api, now)
        if rec.get("video_id") and not dry_run and not session.can(TITLE_UNITS):
            raise ys.OverBudget("quota: the title change needs %d units and %d are left "
                                "today; nothing was changed"
                                % (session.cost(TITLE_UNITS), max(session.room(), 0)))
        changed, error = _title_one(profile, cfg, state, session, item_id, title, now, out,
                                    dry_run)
        summary.update(item=item_id, changed=changed, error=error)
        out("%s: %s%s" % (tag, ("would change" if dry_run else "changed") if changed
                          else "unchanged", ", error: %s" % error if error else ""))
        return (yt.EXIT_ERROR if error else yt.EXIT_OK), summary

    return yt._run(profile, "title", dry_run, out, body)


# ── descriptions (D-064 L3) ───────────────────────────────────────────────

def read_description_file(path):
    """The file's text for ``youtube-description``. Verbatim (DEC-005) apart
    from the file's own wrapping: a UTF-8 BOM, CRLF line ends and the line
    breaks after the last line are not part of the text."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise yt.YouTubeRefused("description file %s is unreadable (%s)" % (path, exc))
    return text.replace("\r\n", "\n").rstrip("\n")


def check_description(text):
    """Refuse a description YouTube would refuse. The text is never changed."""
    if not isinstance(text, str) or not text.strip():
        raise yt.YouTubeRefused("the description is empty")
    if len(text) > yt.DESCRIPTION_LIMIT:
        raise yt.YouTubeRefused("the description is %d characters; YouTube allows %d, "
                                "and it is never cut" % (len(text), yt.DESCRIPTION_LIMIT))
    if "<" in text or ">" in text:
        raise yt.YouTubeRefused("YouTube refuses < and > in a description")


def _description_one(profile, cfg, state, session, item_id, text, now, out, dry_run):
    """Set one description inside a held lock. Returns ``(changed, error)``."""
    rec = _record(state, item_id)
    check_description(text)
    if rec.get("status") == yt.RETIRED:
        raise yt.YouTubeRefused("%s is retired; its description is left alone" % item_id)
    if rec.get("status") == yt.ATTEMPTING:
        raise yt.YouTubeRefused("%s: its upload is not resolved" % item_id)
    old = rec.get("description")
    if old == text and rec.get(yt.DESCRIPTION_OVERRIDE) == text:
        out("  DESCRIPTION SAME: %s" % item_id)
        return False, None
    vid = rec.get("video_id")
    if dry_run:
        out("  WOULD SET DESCRIPTION: %s  %d -> %d characters%s" % (
            item_id, len(old or ""), len(text),
            ", %d units" % DESCRIPTION_UNITS if vid else " (not uploaded: state only)"))
        return True, None
    if vid:
        try:
            parts = session.call(ys.LIST_UNITS, "videos.list snippet,status", item_id,
                                 session.api.video_parts, [vid]).get(vid)
        except (youtube_api.YouTubeApiError, ys.OverBudget) as exc:
            return False, "%s: %s" % (item_id, exc)
        if parts is None:
            raise yt.YouTubeRefused("%s: YouTube does not return video %s; nothing was "
                                    "changed" % (item_id, vid))
        current = parts["snippet"]
        if not current.get("categoryId"):
            raise yt.YouTubeRefused("%s: YouTube returned no categoryId; nothing was "
                                    "changed" % item_id)
        snippet = {k: current[k] for k in SNIPPET_WRITABLE if k in current}
        snippet["description"] = text
        try:
            session.call(ys.UPDATE_UNITS, "videos.update snippet", item_id,
                         session.api.update_video_snippet, vid, snippet)
        except (youtube_api.YouTubeApiError, ys.OverBudget) as exc:
            return False, "%s: %s" % (item_id, exc)
    rec.setdefault("description_changes", []).append({"at": yt.utc_z(now), "from": old,
                                                      "to": text})
    rec["description"] = text
    rec[yt.DESCRIPTION_OVERRIDE] = text
    rec["unresolved_links"] = (re.findall(r"\[LINK[^\]\n]*\]?", text) or None) if vid \
        else None
    rec["updated_at"] = yt.utc_z(now)
    yt.save_state(profile, state)
    out("  DESCRIPTION SET: %s  %d characters%s" % (item_id, len(text),
                                                   "" if vid else " (state only)"))
    return True, None


def set_description(profile, item_id, path, dry_run=False, now=None, api=None, out=print):
    """``youtube-description``: replace ``item_id``'s description with the
    file's text, verbatim."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        text = read_description_file(path)
        state = yt.load_state(profile)
        rec = _record(state, item_id)
        session = ys._Session(profile, cfg, api, now)
        if rec.get("video_id") and not dry_run and not session.can(DESCRIPTION_UNITS):
            raise ys.OverBudget("quota: the description change needs %d units and %d are "
                                "left today; nothing was changed"
                                % (session.cost(DESCRIPTION_UNITS), max(session.room(), 0)))
        changed, error = _description_one(profile, cfg, state, session, item_id, text, now,
                                          out, dry_run)
        summary.update(item=item_id, changed=changed, error=error)
        out("%s: %s%s" % (tag, ("would change" if dry_run else "changed") if changed
                          else "unchanged", ", error: %s" % error if error else ""))
        return (yt.EXIT_ERROR if error else yt.EXIT_OK), summary

    return yt._run(profile, "description", dry_run, out, body)


# ── the description footer backfill (R21, DEC-114) ──────────────────────────

def footer_candidates(state):
    """Records with a video on YouTube that are neither retired nor failed,
    oldest publish time first (no time last), then by id."""
    recs = [r for r in state["items"].values()
            if r.get("video_id") and r.get("status") not in (yt.RETIRED, yt.FAILED)]
    return sorted(recs, key=lambda r: (r.get("publish_at") or "~", r["id"]))


def _footer_one(profile, cfg, state, session, rec, parts, now, out, dry_run, result):
    """Handle one record whose snippet was read. Raises OverBudget or a
    YouTubeApiError for the caller to stop on."""
    item_id = rec["id"]
    current = (parts or {}).get("snippet")
    if not current:
        result["skipped"].append(item_id)
        out("  SKIPPED: %s  YouTube does not return video %s" % (item_id, rec["video_id"]))
        return
    footer = yt.footer_for(item_id, cfg)
    live = current.get("description") or ""
    if footer in live:
        if not dry_run and footer not in (rec.get("description") or ""):
            # Added by hand on YouTube: the 3-hour guard rewrites the stored
            # text, so it must carry the footer too.
            rec["description"] = live
            yt.save_state(profile, state)
        result["had"].append(item_id)
        out("  HAS FOOTER: %s" % item_id)
        return
    grown = yt.with_footer(live, footer)
    if not yt.footer_fits(grown):
        result["skipped"].append(item_id)
        out("  FOOTER SKIPPED: %s (description would pass %d)"
            % (item_id, yt.DESCRIPTION_LIMIT))
        return
    if not current.get("categoryId"):
        result["skipped"].append(item_id)
        out("  SKIPPED: %s  YouTube returned no categoryId; nothing was changed" % item_id)
        return
    if dry_run:
        result["updated"].append(item_id)
        result["units"] += ys.UPDATE_UNITS
        out("  WOULD FOOTER: %s" % item_id)
        return
    # Every other snippet field goes back exactly as read.
    snippet = {k: current[k] for k in SNIPPET_WRITABLE if k in current}
    snippet["description"] = grown
    session.call(ys.UPDATE_UNITS, "videos.update snippet", item_id,
                 session.api.update_video_snippet, rec["video_id"], snippet)
    # The 3-hour guard rewrites the stored description, so it must carry the footer.
    rec["description"] = grown
    rec["updated_at"] = yt.utc_z(now)
    yt.save_state(profile, state)
    result["updated"].append(item_id)
    result["units"] += ys.UPDATE_UNITS
    out("  FOOTER: %s" % item_id)


def backfill_footer(profile, dry_run=False, now=None, api=None, out=print):
    """``youtube-footer``: add the profile's ``description_footer`` to every
    video on YouTube that lacks it, oldest first. Reads 50 snippets per
    ``videos.list`` and writes one ``videos.update`` per video that needs it.
    The comment reserve stays unspent: it stops cleanly on the limit and the
    next run continues. A dry run makes only the list calls."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        if cfg.description_footer is None:
            return refuse(yt.EXIT_REFUSED, "profile %r has no description_footer" % profile)
        state = yt.load_state(profile)
        session = ys._Session(profile, cfg, api, now)
        recs = footer_candidates(state)
        result = {"updated": [], "had": [], "skipped": [], "units": 0, "stopped": None}
        for i in range(0, len(recs), ys.READ_BATCH):
            chunk = recs[i:i + ys.READ_BATCH]
            try:
                read = session.call(ys.LIST_UNITS, "videos.list snippet", None,
                                    session.api.video_parts, [r["video_id"] for r in chunk])
                for rec in chunk:
                    _footer_one(profile, cfg, state, session, rec,
                                read.get(rec["video_id"]), now, out, dry_run, result)
            except (youtube_api.YouTubeApiError, ys.OverBudget) as exc:
                result["stopped"] = {"error": str(exc),
                                     "quota": isinstance(exc, ys.OverBudget)}
                out("  STOP: %s; the rest wait for the next run" % exc)
                break
        summary.update(result)
        out("%s: %s %d, had it %d, skipped %d; quota %d of %d used%s on %s%s%s" % (
            tag, "would update" if dry_run else "updated", len(result["updated"]),
            len(result["had"]), len(result["skipped"]),
            yt.quota_used(session.quota, yt.quota_day(now)), cfg.daily_limit,
            yt.group_note(session.quota), yt.quota_day(now),
            ", %d units %s" % (result["units"], "needed for the updates" if dry_run
                               else "spent on updates"),
            ", stopped (quota or error)" if result["stopped"] else ""))
        stopped = result["stopped"]
        return (yt.EXIT_ERROR if stopped and not stopped["quota"] else yt.EXIT_OK), summary

    return yt._run(profile, "footer", dry_run, out, body)


# ── plan files ──────────────────────────────────────────────────────────────

def load_plan(path):
    """``{"calendar": [(day, item)], "holds": [(day, label)], "retire": [ids],
    "titles": {item: title}}`` from a plan file. Any other shape refuses."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as exc:
        raise yt.YouTubeRefused("plan %s is unreadable (%s)" % (path, exc))
    if not isinstance(raw, list):
        raise yt.YouTubeRefused("plan %s must be a JSON list" % path)
    plan = {"calendar": [], "holds": [], "retire": [], "titles": {}}
    for n, entry in enumerate(raw, 1):
        if not isinstance(entry, dict) or set(entry) not in PLAN_KEYS:
            raise yt.YouTubeRefused("plan entry %d must be {date, item}, {date, "
                                    "hold_label}, {retire: [...]} or {titles: {...}}; "
                                    "got %r" % (n, entry))
        if "retire" in entry:
            ids = entry["retire"]
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise yt.YouTubeRefused("plan entry %d: retire must be a list of ids" % n)
            plan["retire"].extend(ids)
        elif "titles" in entry:
            titles = entry["titles"]
            if not isinstance(titles, dict) or not all(
                    isinstance(k, str) and isinstance(v, str) for k, v in titles.items()):
                raise yt.YouTubeRefused("plan entry %d: titles must map ids to text" % n)
            for k, v in titles.items():
                if k in plan["titles"]:
                    raise yt.YouTubeRefused("plan: %s has two titles" % k)
                plan["titles"][k] = v
        elif "item" in entry:
            if not isinstance(entry["item"], str):
                raise yt.YouTubeRefused("plan entry %d: item must be an id" % n)
            plan["calendar"].append((parse_day(entry["date"]), entry["item"]))
        else:
            plan["holds"].append((parse_day(entry["date"]), entry["hold_label"]))
    return plan


def _without_dates(state, item_ids):
    """A copy of ``state`` where ``item_ids`` hold no date (as once retired)."""
    sim = copy.deepcopy(state)
    for item_id in item_ids:
        sim["items"][item_id]["publish_at"] = None
    return sim


def plan_actions(state, cfg, plan, now):
    """Every action the plan needs, checked against the state: ``{"retire":
    [ids], "moves": [(id, old_iso, new_iso)], "keep": [ids], "holds": [(day,
    label)], "titles": [(id, title)], "units": n}``. Raises
    ``YouTubeRefused`` naming the first problem. Nothing is written."""
    if state.get("move_batch"):
        raise yt.YouTubeRefused("an earlier move batch stopped part way; run "
                                "youtube-replan to finish it first")
    named = [i for _d, i in plan["calendar"]]
    for i in set(named):
        if named.count(i) > 1:
            raise yt.YouTubeRefused("plan: %s is placed twice" % i)
    if len(set(plan["retire"])) != len(plan["retire"]):
        raise yt.YouTubeRefused("plan: an item is retired twice")
    for item_id in named + plan["retire"] + list(plan["titles"]):
        _record(state, item_id)
    # D-064: a day takes one Short (or hold) and one long video.
    for lane in (yt.FORMAT_SHORT, yt.FORMAT_LONG):
        days = [d for d, i in plan["calendar"]
                if yt.item_format(state["items"][i]) == lane]
        if lane == yt.FORMAT_SHORT:
            days += [d for d, _l in plan["holds"]]
        for d in set(days):
            if days.count(d) > 1:
                raise yt.YouTubeRefused("plan: %s appears more than once%s" % (
                    d.isoformat(), " for a long video" if lane == yt.FORMAT_LONG else ""))
    both = sorted(set(named) & set(plan["retire"]))
    if both:
        raise yt.YouTubeRefused("plan: %s is both placed and retired" % ", ".join(both))
    retire_ids = []
    for item_id in plan["retire"]:
        rec = state["items"][item_id]
        if rec.get("status") == yt.RETIRED:
            continue
        problem = retire_problem(rec, now)
        if problem:
            raise yt.YouTubeRefused(problem)
        retire_ids.append(item_id)
    moves, keep = [], []
    for day, item_id in sorted(plan["calendar"]):
        rec = state["items"][item_id]
        target = yt.utc_z(yt.slot_time(day, cfg, 0))
        if yt.parse_instant(rec.get("publish_at")) == yt.parse_instant(target):
            keep.append(item_id)
            continue
        _check_slot(day, cfg, now, "%s on" % item_id)
        moves.append((item_id, target))
    # The moves are checked on the state as it will be after the retirements.
    sim = _without_dates(state, retire_ids)
    checked = ys.check_moves(sim, moves, now, cfg=cfg)
    final = {i: n for i, _o, n in checked}
    holds = []
    for day, label in sorted(plan["holds"]):
        if not isinstance(label, str) or not label.strip():
            raise yt.YouTubeRefused("plan: the hold on %s has no label" % day.isoformat())
        if yt.held_dates(state).get(day.isoformat()) == label:
            continue
        _check_slot(day, cfg, now, "hold")
        taken = _videos_on(sim, cfg, day, final)
        if taken:
            raise yt.YouTubeRefused("plan: %s would still publish on held day %s"
                                    % (", ".join(taken), day.isoformat()))
        holds.append((day, label))
    titles = []
    for item_id, title in sorted(plan["titles"].items()):
        check_title(title)
        rec = state["items"][item_id]
        if rec.get("status") == yt.RETIRED or item_id in retire_ids:
            raise yt.YouTubeRefused("plan: %s is retired; it gets no title" % item_id)
        if yt.display_title(rec) == title and rec.get(yt.TITLE_OVERRIDE) == title:
            continue
        titles.append((item_id, title))
    n_moved_up = sum(1 for i, _o, _n in checked if state["items"][i].get("video_id"))
    units = (sum(retire_units(state, state["items"][i]) for i in retire_ids)
             + math.ceil(n_moved_up / ys.READ_BATCH) * ys.LIST_UNITS
             + n_moved_up * ys.UPDATE_UNITS
             + sum(TITLE_UNITS for i, _t in titles if state["items"][i].get("video_id")))
    if units:
        units += yt.CHANNEL_CHECK_UNITS
    return {"retire": retire_ids, "moves": checked, "keep": keep, "holds": holds,
            "titles": titles, "units": units}


def apply_plan(profile, plan_path, dry_run=False, now=None, api=None, out=print):
    """``youtube-apply-plan``: apply a plan file, refusing before any call if
    anything in it is wrong or its units do not fit today (the comment reserve
    may be used). Order: retire, moves (latest first), holds, titles. A rerun
    after a stop does only what is left."""
    now = now or datetime.now(timezone.utc)
    api = api or youtube_api

    def body(cfg, summary, tag, refuse):
        plan = load_plan(plan_path)
        state = yt.load_state(profile)
        acts = plan_actions(state, cfg, plan, now)
        session = ys._Session(profile, cfg, api, now, use_reserve=True)
        summary.update(retire=acts["retire"], moves=[list(m) for m in acts["moves"]],
                       holds=[(d.isoformat(), lbl) for d, lbl in acts["holds"]],
                       titles=acts["titles"], keep=acts["keep"], units=acts["units"],
                       retired=[], moved=[], held=[], titled=[], stopped=None)
        out("  PLAN %s: retire %d, move %d (%d already in place), hold %d, title %d; "
            "%d quota units; %d used of %d today, so %d left with the comment reserve"
            % (plan_path, len(acts["retire"]), len(acts["moves"]), len(acts["keep"]),
               len(acts["holds"]), len(acts["titles"]), acts["units"], session.used(),
               cfg.daily_limit, session.room()))
        if acts["units"] > session.room():
            raise ys.OverBudget("quota: the plan needs %d units and %d are left today; "
                                "nothing was changed" % (acts["units"],
                                                         max(session.room(), 0)))

        def stop(error):
            summary["stopped"] = error
            out("  STOP: %s; what is done stands, and a rerun does the rest" % error)
            out("%s: stopped" % tag)
            return yt.EXIT_ERROR, summary

        out("  1. retire")
        for item_id in acts["retire"]:
            done, error = _retire_one(profile, cfg, state, session, item_id, now, out,
                                      dry_run)
            if done:
                summary["retired"].append(item_id)
            if error:
                return stop(error)
        out("  2. moves, latest first")
        # A dry run retired nothing, so its moves are listed against a copy
        # where the retired items have already let go of their days.
        mstate = state if not dry_run else _without_dates(state, acts["retire"])
        result = ys.apply_moves(profile, cfg, mstate, [(i, n) for i, _o, n in acts["moves"]],
                                session, now, out, dry_run=dry_run,
                                reason="plan %s" % plan_path)
        summary["moved"] = result["moves"] if dry_run else result["moved"]
        if result["stopped"]:
            return stop(result["stopped"]["error"])
        if not dry_run:
            # R15: a plan is Jeff's own placement; a posting line never undoes it.
            for _day, item_id in plan["calendar"]:
                ys._posting_done(state["items"][item_id], now)
            yt.save_state(profile, state)
        out("  3. holds")
        holds = yt.held_dates(state)
        for day, label in acts["holds"]:
            out("  %s: %s  %r" % ("WOULD HOLD" if dry_run else "HELD", day.isoformat(), label))
            holds[day.isoformat()] = label
            summary["held"].append(day.isoformat())
        if acts["holds"] and not dry_run:
            state[yt.HELD_FIELD] = holds
            yt.save_state(profile, state)
        out("  4. titles")
        for item_id, title in acts["titles"]:
            changed, error = _title_one(profile, cfg, state, session, item_id, title, now,
                                        out, dry_run)
            if changed:
                summary["titled"].append(item_id)
            if error:
                return stop(error)
        out("%s: %s %d, moved %d, held %d, titled %d; %d quota units%s" % (
            tag, "would retire" if dry_run else "retired", len(summary["retired"]),
            len(summary["moved"]), len(summary["held"]), len(summary["titled"]),
            acts["units"], " (dry run, nothing changed)" if dry_run else
            "; %d used today" % session.used()))
        return yt.EXIT_OK, summary

    return yt._run(profile, "apply-plan", dry_run, out, body)
