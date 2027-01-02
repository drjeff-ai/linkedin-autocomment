"""Run the CSV -> scheduled post -> first comment pipeline.

TWO PASSES, because Buffer publishes at dueAt and a content calendar schedules
days apart:

    schedule   validate every row and create every Buffer post. Fast.
    comment    sweep for posts that have since published and comment them.
               Non-blocking, idempotent, safe to run on a timer.

    uv run python tools/run_scheduled_posts.py schedule --csv posts.csv \\
        --channel-id <id> --profile dev
    uv run python tools/run_scheduled_posts.py comment --profile dev \\
        --expect-identity your-profile-slug

    uv run python tools/run_scheduled_posts.py topup --profile tinderbox \
        --platform pinterest [--reserve 2] [--dry-run] [--log-file F]

`topup` sends the channel's earliest queued rows into Buffer up to its free
slots minus a reserve, from stored state (no CSV), after the board and link
checks in the profile overlay (linkedin_automation/topup.py). It is what the
Windows task from tools/setup_topup_task.ps1 runs.

Books and holds (F7, linkedin_automation/books.py), for a channel whose
overlay has a `books` section. None of these writes to Buffer:

    books          --profile P --platform C    every book: pins, in state, held, new
    add-book       --profile P --platform C --book FOLDER [--dry-run]
    recheck-holds  --profile P --platform C [--kind board|link] [--dry-run]
    release-hold   --profile P --platform C --key SOURCE_ID ... [--dry-run]
    hold           --profile P --platform C --key SOURCE_ID ... --kind K --reason R
    holds          --profile P --platform C    every hold with its reason

YouTube Shorts (V1, linkedin_automation/youtube_channel.py), for a profile with
a scheduled_posting.platforms.youtube overlay. Each takes the production gate
and the channel's publisher lock; none is run by any task or drain:

    youtube-intake    --profile P [--dry-run]   queue new C-NNN folders
    youtube-schedule  --profile P [--max-uploads N] [--dry-run]
                      date queued items, upload them private with publishAt
    youtube-status    --profile P               local state and today's quota
    youtube-import    --profile P [--dry-run]   video-publisher's history (V1-M)
    youtube-cutover   --profile P [--dry-run]   move the brand here (Jeff runs it)
    youtube-thumbnails --profile P [--max N] [--dry-run]
    youtube-series    --profile P [--dry-run]   series fields from each item's
                      folder (local; intake also does this)
    youtube-replan    --profile P [--dry-run]   put future videos in series
                      order over the dates they hold (R11, DEC-091)
    youtube-retime    --profile P [--through YYYY-MM-DD] [--dry-run]
                      after a publish_time change, move each future video to
                      the new time on the same day (T1, DEC-125); a video
                      whose new time is past or under 2 hours away is HELD
    youtube-move      --profile P --item ID (--extra | --bump)
                      [--date YYYY-MM-DD|next] [--dry-run]
                      put a topical video out: an extra at the day's extra_time,
                      or in the day's normal slot with the queue pushed back a
                      day (R12, DEC-092). youtube-schedule applies each queued
                      item's `Priority: next|extra` line first.
    topical-post      --profile P --platform C (--extra | --bump)
                      [--date YYYY-MM-DD|next] [--window NAME]
                      (--text TEXT | --text-file F) [--image-url PATH]
                      [--link U] [--dry-run]
                      a topical Buffer post (R13, DEC-095): an extra is queued
                      at its slot and sent now, nothing moves; a bump takes the
                      slot and later queued posts shift one slot
    youtube-hold      --profile P --date YYYY-MM-DD --label TEXT
    youtube-unhold    --profile P --date YYYY-MM-DD
                      keep a day free for a video not here yet (R14,
                      DEC-097); nothing fills a held day by itself
    youtube-retire    --profile P --item ID [--dry-run]
                      set a not-yet-public video private with no publish
                      time and take it out of its playlist; never deleted
    youtube-title     --profile P --item ID --title TEXT [--dry-run]
                      change one video's title, verbatim; it wins over
                      youtube.md from then on
    youtube-description --profile P --item ID --file F [--dry-run]
                      replace one video's description with the UTF-8 file's
                      text, verbatim (D-064); it wins over youtube.md from
                      then on, and links, footer and guard still apply
    youtube-footer    --profile P [--dry-run]
                      add the profile's description_footer to every video on
                      YouTube that lacks it, oldest first (R21, DEC-114); a
                      dry run makes only the list calls
    youtube-apply-plan --profile P --plan F.json [--dry-run]
                      a posting plan: retire, moves, holds, titles; refuses
                      before any call if it does not fit today's quota
    youtube-links     --profile P [--dry-run]   fill [LINK ...] placeholders,
                      then the 3-hour guard; youtube-schedule runs this after
                      uploading
    youtube-playlists --profile P [--dry-run]   one public playlist per series
                      poster thumbnails on uploaded videos (after cutover)

Instagram through Buffer (I1, linkedin_automation/instagram_channel.py):

    instagram-from-youtube --profile P [--dry-run]
                      propose one Reel row per YouTube item with a vertical mp4
                      and no Instagram row, into data/P/instagram/proposed_reels.csv.
                      Never queues; fill date and time_window, then queue it
                      with --platform instagram.

Mirroring YouTube Shorts (S1b, linkedin_automation/social_mirror.py, DEC-112):

    social-mirror --profile P [--platform instagram|tiktok] [--dry-run]
                      for each platform whose overlay has a `mirror` section,
                      queue the oldest public YouTube Short not yet on it (one
                      a day per platform), then send it through Buffer.
                      youtube-schedule runs this at its end (not on a dry run);
                      its failure does not change youtube-schedule's exit code.

YouTube commenting (Y1, linkedin_automation/youtube_engage.py, DEC-061). Same
gate and lock. engage posts at most one approved comment per run, and nothing
here ever approves a draft:

    youtube-discover  --profile P --query Q [--dry-run]   suggest channels; adds nothing
    youtube-watch     --profile P [--add ID [--title T] | --remove ID]
                      show or edit the watch list (a removal is permanent:
                      growth never re-adds the channel)
    youtube-grow      --profile P [--dry-run] [--max-units N]   grow the watch
                      list toward its target from the profile's discover_queries
                      (R10, DEC-089); youtube-morning runs this first
    youtube-find      --profile P [--dry-run]   recent watch-list videos and
                      viewers' comments on our videos, as NEW
    youtube-draft     --profile P [--limit N] [--dry-run]   NEW -> GENERATED
    youtube-draft     --profile P --redraft KEY [KEY...] [--dry-run]
                      rewrite waiting, unapproved drafts in the current register
    youtube-engage    --profile P [--dry-run] [--scheduled]   post one approved
                      comment if pacing allows, else say when the next is allowed
    youtube-morning   --profile P [--dry-run] [--scheduled]   grow, find, then
                      draft up to the target minus the unapproved drafts waiting
    engage-report     --profile P [--days 14]   per ISO week and kind: posted,
                      visible at the 24 h / 72 h re-checks, likes, replies, the
                      top 5, and the gate's skip reasons. Read only: no API
                      call, no write. (youtube-engage makes the re-checks.)

On a schedule (Y2-S, DEC-076): the two Windows tasks from
tools/setup_youtube_engage_tasks.ps1 run youtube-morning at 07:30 and
youtube-engage every 15 minutes from 08:00, both with --scheduled, which
refuses unless the profile's engagement config says auto_run: true. Approval
stays a person's, per draft, in Review.

Direct channels (D-065, linkedin_automation/direct_publish.py, DEC-132):
Bluesky and Threads post through their own APIs, never Buffer, so the app
keeps their queue and sends each row when it is due. The overlay must say
`publisher: bluesky_api` or `publisher: threads_api`, and may not also name a
Buffer channel or key. Both take the production gate and the channel's
publisher lock:

    direct-queue --profile P --platform bluesky|threads --csv F [--dry-run]
                      validate and queue the calendar's rows, each given its
                      due_at from date and time_window
    post-due     --profile P --platform bluesky|threads [--dry-run] [--now ISO]
                      send every queued row now due, oldest first; a row over
                      6 hours late is not posted ("missed its window"); no
                      retry within a run. --now pins the clock (dry runs).

`comment` is the one to put on a schedule - every 15 minutes is ample, since it
does nothing for rows whose posts have not published yet.

Nothing here can re-publish a post. A row that already has one is skipped by the
schedule pass, whatever else failed.
"""

import argparse
import logging
import os
import sys

_sys_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _sys_path not in sys.path:
    sys.path.insert(0, _sys_path)

from dotenv import load_dotenv  # noqa: E402

from linkedin_automation import channels  # noqa: E402
from linkedin_automation import csv_pipeline as cp  # noqa: E402
from linkedin_automation import direct_publish  # noqa: E402
from linkedin_automation import platforms  # noqa: E402
from linkedin_automation import profile_manager as pm  # noqa: E402
from linkedin_automation import topup  # noqa: E402
from linkedin_automation import topical_posts  # noqa: E402
from linkedin_automation import books  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_engage as ye  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
from linkedin_automation import youtube_plan as yplan  # noqa: E402
from linkedin_automation import instagram_channel as ig  # noqa: E402
from linkedin_automation import social_mirror  # noqa: E402

load_dotenv()


def _make_output_unicode_safe():
    """Stop a Windows console encoding from crashing a completed run.

    The run summary quotes post text, and real posts carry emoji and typographic
    dashes. On Windows stdout defaults to cp1252, which cannot encode them - so
    a schedule pass would CREATE every post and then die printing the report,
    leaving the operator with a traceback and no record of what was scheduled.
    The posts existed; the evidence did not.

    Reconfiguring at the entry point fixes it where the problem actually is -
    the terminal - rather than mangling the text everywhere it might be shown.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass


def _books_command(ap, args):
    """F7: books and holds. None of these writes to Buffer."""
    if not args.profile:
        ap.error("%s needs --profile" % args.pass_name)
    name = args.pass_name
    try:
        if name == "books":
            code, _s = books.list_books(args.profile, args.platform)
        elif name == "holds":
            code, _s = books.list_holds(args.profile, args.platform)
        elif name == "add-book":
            if not args.book:
                ap.error("add-book needs --book")
            code, _s = books.add_book(args.profile, args.platform, args.book,
                                      dry_run=args.dry_run)
        elif name == "recheck-holds":
            code, _s = books.recheck_holds(args.profile, args.platform,
                                           kinds=args.kind,
                                           dry_run=args.dry_run)
        elif name == "release-hold":
            if not args.key:
                ap.error("release-hold needs --key")
            code, _s = books.release_hold(args.profile, args.platform,
                                          args.key, dry_run=args.dry_run)
        else:
            if not args.key or not args.reason or not args.kind or len(args.kind) != 1:
                ap.error("hold needs --key, one --kind and --reason")
            code, _s = books.hold_pins(args.profile, args.platform, args.key,
                                       args.kind[0], args.reason,
                                       dry_run=args.dry_run)
    except books.BooksRefused as exc:
        print("%s: REFUSED: %s" % (name, exc))
        return books.EXIT_REFUSED
    return code


def _youtube_engage_command(ap, args, name, out=print):
    """The Y1 commands. Each returns its exit code."""
    if args.scheduled and name not in ("engage", "morning"):
        ap.error("--scheduled is for youtube-engage and youtube-morning only")
    if name == "morning":
        return ye.morning(args.profile, dry_run=args.dry_run,
                          scheduled=args.scheduled, out=out)[0]
    if name == "discover":
        if not args.query:
            ap.error("youtube-discover needs --query")
        return ye.discover(args.profile, args.query, dry_run=args.dry_run, out=out)[0]
    if name == "grow":
        return ye.grow_watch_list(args.profile, dry_run=args.dry_run,
                                  max_units=args.max_units, out=out)[0]
    if name == "find":
        return ye.find(args.profile, dry_run=args.dry_run, out=out)[0]
    if name == "draft":
        if args.limit < 0:
            ap.error("--limit must be >= 0")
        return ye.draft(args.profile, limit=args.limit, dry_run=args.dry_run,
                        out=out, redraft=args.redraft)[0]
    if name == "engage":
        return ye.engage(args.profile, dry_run=args.dry_run,
                         scheduled=args.scheduled, out=out)[0]
    # watch
    if args.add and args.remove:
        ap.error("youtube-watch takes --add or --remove, not both")
    try:
        if args.add:
            added = ye.add_to_watch_list(args.profile, args.add, title=args.title)
            print("youtube-watch %s: %s %s" % (
                args.profile, "added" if added else "already listed:", args.add))
        elif args.remove:
            removed = ye.remove_from_watch_list(args.profile, args.remove)
            print("youtube-watch %s: %s %s" % (
                args.profile, "removed" if removed else "not listed:", args.remove))
        cfg = ye.engage_config(args.profile)
    except yt.YouTubeRefused as exc:
        print("youtube-watch %s: REFUSED: %s" % (args.profile, exc))
        return ye.EXIT_REFUSED
    for e in cfg.watch_list:
        subs = e.get("subscribers")
        print("  %s  %-40s %-8s %s" % (
            e["channel_id"], (e.get("title") or "")[:40], ye.entry_tier(e),
            "-" if subs is None else "%s subscribers" % subs))
    print("youtube-watch %s: %d channel(s) on the watch list"
          % (args.profile, len(cfg.watch_list)))
    return ye.EXIT_OK


def _printer_that_also_logs(handler):
    """``print``, plus the same line into the ``--log-file`` handler only.

    A Windows task has no console, so a command's printed lines (what it
    posted, what it refused, when the next comment is allowed) must also reach
    the log file, or a scheduled run says nothing. The logger does not
    propagate, so the console does not see each line twice."""
    lines = logging.getLogger("run_scheduled_posts.out")
    lines.propagate = False
    lines.setLevel(logging.INFO)
    lines.handlers = [handler]   # one run, one file

    def out(line):
        print(line)
        lines.info(line)
    return out


def _topical_post_command(ap, args, out=print):
    """``topical-post``: build the row from the flags and hand it to
    ``topical_posts.topical_post``. Never --allow-production: a bare CLI run
    is refused on a declared-production identity, as topup is."""
    if not args.profile:
        ap.error("topical-post needs --profile")
    if bool(args.extra) == bool(args.bump):
        ap.error("topical-post needs exactly one of --extra or --bump")
    if (args.text is None) == (args.text_file is None):
        ap.error("topical-post needs exactly one of --text or --text-file")
    if args.allow_production:
        ap.error("topical-post does not take --allow-production")
    text = args.text
    if args.text_file is not None:
        with open(args.text_file, encoding="utf-8") as f:
            text = f.read()
    row = {"post_text": text, "topic": "", "tags": "",
           "image_path": args.image_url or "", "first_comment_link": ""}
    if args.link:
        row[cp.LINK_COLUMN] = args.link
    code, _s = topical_posts.topical_post(
        args.profile, args.platform, row,
        topical_posts.MODE_EXTRA if args.extra else topical_posts.MODE_BUMP,
        date=args.date, window=args.window, dry_run=args.dry_run, out=out)
    return code


def _youtube_plan_command(ap, args, name, out=print):
    """R14 (DEC-097): held days, retire, title, plan files."""
    if name in ("hold", "unhold"):
        if args.date in (None, "next"):
            ap.error("youtube-%s needs --date YYYY-MM-DD" % name)
        if name == "hold":
            if not args.label:
                ap.error("youtube-hold needs --label")
            code, _s = yplan.hold(args.profile, args.date, args.label, out=out)
        else:
            code, _s = yplan.unhold(args.profile, args.date, out=out)
        return code
    if name == "apply-plan":
        if not args.plan:
            ap.error("youtube-apply-plan needs --plan")
        code, _s = yplan.apply_plan(args.profile, args.plan, dry_run=args.dry_run, out=out)
        return code
    if not args.item:
        ap.error("youtube-%s needs --item" % name)
    if name == "retire":
        code, _s = yplan.retire(args.profile, args.item, dry_run=args.dry_run, out=out)
        return code
    if name == "description":
        if not args.file:
            ap.error("youtube-description needs --file")
        code, _s = yplan.set_description(args.profile, args.item, args.file,
                                         dry_run=args.dry_run, out=out)
        return code
    if not args.title:
        ap.error("youtube-title needs --title")
    code, _s = yplan.set_title(args.profile, args.item, args.title, dry_run=args.dry_run,
                               out=out)
    return code


def _mirror_after_schedule(profile, out=print):
    """S1b: run social-mirror at the end of youtube-schedule when any platform
    overlay has a ``mirror`` section. Its failure is printed and logged and
    never changes youtube-schedule's exit code. Returns the mirror's exit
    code, or None when it did not run."""
    try:
        if not social_mirror.any_mirrored(pm.get_profile_config(profile)):
            return None
        code, _s = social_mirror.run(profile, out=out)
    except Exception as exc:  # the upload already happened; report, go on
        logging.getLogger(__name__).exception("social-mirror %s crashed", profile)
        out("social-mirror %s: FAILED (%s: %s); youtube-schedule's exit code is "
            "unchanged" % (profile, type(exc).__name__, exc))
        return social_mirror.EXIT_ERROR
    if code:
        logging.getLogger(__name__).error("social-mirror %s exited %d", profile, code)
        out("social-mirror %s: exited %d; youtube-schedule's exit code is "
            "unchanged" % (profile, code))
    return code


def _direct_command(ap, args, platform_given, out=print):
    """post-due and direct-queue (D-065): a direct channel's own queue."""
    if not args.profile:
        ap.error("%s needs --profile" % args.pass_name)
    if not platform_given:
        ap.error("%s needs --platform (%s)"
                 % (args.pass_name, "|".join(sorted(channels.DIRECT))))
    platform = platform_given.strip().lower()
    if args.pass_name == "direct-queue":
        if not args.csv:
            ap.error("direct-queue needs --csv")
        rows = cp.read_rows(args.csv)
        out("read %d rows from %s" % (len(rows), args.csv))
        code, _s = direct_publish.queue_csv(args.profile, platform, rows,
                                            dry_run=args.dry_run, out=out)
        return code
    now = None
    if args.now:
        now = direct_publish.parse_utc(args.now)
        if now is None:
            ap.error("--now must be a UTC ISO time with a zone, e.g. "
                     "2027-01-02T16:50:00Z")
    code, _s = direct_publish.post_due(args.profile, platform,
                                       dry_run=args.dry_run, now=now, out=out)
    return code


def main():
    _make_output_unicode_safe()
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pass_name", choices=[
        "schedule", "comment", "status", "topup", "topical-post",
        "books", "add-book", "recheck-holds", "release-hold", "hold", "holds",
        "youtube-intake", "youtube-schedule", "youtube-status", "youtube-import",
        "youtube-cutover", "youtube-thumbnails", "youtube-discover", "youtube-watch",
        "youtube-series", "youtube-replan", "youtube-retime", "youtube-links", "youtube-playlists",
        "youtube-move", "youtube-hold", "youtube-unhold", "youtube-retire",
        "youtube-title", "youtube-description", "youtube-apply-plan", "youtube-footer",
        "youtube-grow", "youtube-find",
        "youtube-draft", "youtube-engage", "youtube-morning", "instagram-from-youtube",
        "social-mirror", "post-due", "direct-queue", "engage-report"])
    ap.add_argument("--csv", help="the content calendar (schedule pass)")
    ap.add_argument("--channel-id",
                    help="Buffer channel id. Defaults to the resolved "
                         "value for --profile/--platform; pass it only "
                         "to override.")
    ap.add_argument("--platform", default=None,
                    help="which platform's settings to resolve "
                         "(default linkedin)")
    ap.add_argument("--profile", default=None,
                    help="browser profile for the comment pass")
    ap.add_argument("--expect-identity", default=None, metavar="SLUG",
                    help="abort commenting unless the logged-in profile URL "
                         "contains this. The DEFAULT profile is the real "
                         "account, so set it.")
    ap.add_argument("--wait", action="store_true",
                    help="comment pass: block until a due post publishes, "
                         "instead of leaving it for the next sweep")
    ap.add_argument("--allow-production", action="store_true",
                    help="allow the schedule or comment pass to run against "
                         "a declared PRODUCTION identity")
    ap.add_argument("--reserve", type=int, default=None,
                    help="topup: Buffer slots to leave free (default: the "
                         "overlay's topup_reserve, else 2)")
    ap.add_argument("--dry-run", action="store_true",
                    help="topup: say what would be sent; no Buffer or state "
                         "write")
    ap.add_argument("--book", default=None,
                    help="add-book: the book folder under the content root")
    ap.add_argument("--kind", action="append", default=None,
                    choices=["board", "link", "review", "operator"],
                    help="recheck-holds: board or link (repeatable; default "
                         "both). hold: the hold kind")
    ap.add_argument("--key", nargs="+", default=None, metavar="SOURCE_ID",
                    help="release-hold / hold: the pins' source ids")
    ap.add_argument("--reason", default=None, help="hold: why")
    ap.add_argument("--max-uploads", type=int, default=None, metavar="N",
                    help="youtube-schedule: upload at most N this run")
    ap.add_argument("--max", type=int, default=None, metavar="N",
                    help="youtube-thumbnails: set at most N this run")
    ap.add_argument("--query", default=None,
                    help="youtube-discover: what to search channels for")
    ap.add_argument("--add", default=None, metavar="CHANNEL_ID",
                    help="youtube-watch: add this channel to the watch list")
    ap.add_argument("--remove", default=None, metavar="CHANNEL_ID",
                    help="youtube-watch: remove this channel")
    ap.add_argument("--title", default="",
                    help="youtube-watch --add: the channel's title, shown in lists. "
                         "youtube-title: the new video title, used verbatim")
    ap.add_argument("--limit", type=int, default=5,
                    help="youtube-draft: draft at most N (default 5)")
    ap.add_argument("--redraft", nargs="+", default=None, metavar="KEY",
                    help="youtube-draft: rewrite these GENERATED, unapproved "
                         "drafts in the profile's current register")
    ap.add_argument("--max-units", type=int, default=None, metavar="N",
                    help="youtube-grow: spend at most N quota units (lowers the "
                         "320 default)")
    ap.add_argument("--scheduled", action="store_true",
                    help="youtube-engage / youtube-morning: a run from a "
                         "Windows task; refuses unless engagement.auto_run is "
                         "true for --profile")
    ap.add_argument("--item", default=None, metavar="ID",
                    help="youtube-move: the item to put out (e.g. TH-029-leave-at-the-scene)")
    ap.add_argument("--extra", action="store_true",
                    help="youtube-move: publish it as an extra at the day's extra_time; "
                         "nothing else moves. Refused while the profile's "
                         "extra_videos is off (the default, DEC-109)")
    ap.add_argument("--bump", action="store_true",
                    help="youtube-move: take the day's normal slot; that video and every "
                         "later one move a day later")
    ap.add_argument("--date", default="next", metavar="YYYY-MM-DD|next",
                    help="youtube-move: the day (default next: the earliest day whose "
                         "slot is 2 hours away)")
    ap.add_argument("--through", default=None, metavar="YYYY-MM-DD",
                    help="youtube-retime: only videos dated on or before this day")
    ap.add_argument("--label", default=None, metavar="TEXT",
                    help="youtube-hold: what the held day is for")
    ap.add_argument("--plan", default=None, metavar="F.json",
                    help="youtube-apply-plan: the plan file")
    ap.add_argument("--file", default=None, metavar="F",
                    help="youtube-description: the UTF-8 file holding the new "
                         "description, used verbatim")
    ap.add_argument("--window", default=None, metavar="NAME",
                    help="topical-post: the time window (morning, afternoon, "
                         "late_afternoon, evening, night)")
    ap.add_argument("--text", default=None,
                    help="topical-post: the post text, sent as given")
    ap.add_argument("--text-file", default=None, metavar="F",
                    help="topical-post: read the post text from this UTF-8 file")
    ap.add_argument("--image-url", default=None, metavar="PATH",
                    help="topical-post: the post's image (the row's "
                         "image_path: a local file, uploaded when sent)")
    ap.add_argument("--link", default=None, metavar="U",
                    help="topical-post: the post's link")
    ap.add_argument("--now", default=None, metavar="ISO",
                    help="post-due: the time to act as (UTC ISO, e.g. "
                         "2027-01-02T16:50:00Z); default the real time")
    ap.add_argument("--days", type=int, default=14, metavar="N",
                    help="engage-report: the last N days (default 14)")
    ap.add_argument("--log-file", default=None,
                    help="also append this run's log to this file")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    # None until here so social-mirror can tell "no --platform" (every
    # mirrored platform) from an explicit one; every other pass gets the
    # default it always had.
    platform_given = args.platform
    if args.platform is None:
        args.platform = platforms.DEFAULT

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    out = print
    if args.log_file:
        parent = os.path.dirname(args.log_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
        handler = logging.FileHandler(args.log_file, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s"))
        logging.getLogger().addHandler(handler)
        out = _printer_that_also_logs(handler)

    if args.pass_name in ("books", "add-book", "recheck-holds", "release-hold",
                          "hold", "holds"):
        return _books_command(ap, args)

    if args.pass_name == "instagram-from-youtube":
        if not args.profile:
            ap.error("instagram-from-youtube needs --profile")
        code, _s = ig.from_youtube(args.profile, dry_run=args.dry_run)
        return code

    if args.pass_name == "engage-report":
        if not args.profile:
            ap.error("engage-report needs --profile")
        if args.days < 1:
            ap.error("--days must be >= 1")
        code, _s = ye.engage_report(args.profile, days=args.days, out=out)
        return code

    if args.pass_name == "social-mirror":
        if not args.profile:
            ap.error("social-mirror needs --profile")
        # No --platform means every mirrored platform.
        code, _s = social_mirror.run(args.profile, platform=platform_given,
                                     dry_run=args.dry_run, out=out)
        return code

    if args.pass_name.startswith("youtube-"):
        if not args.profile:
            ap.error("%s needs --profile" % args.pass_name)
        if args.max_uploads is not None and args.max_uploads < 0:
            ap.error("--max-uploads must be >= 0")
        name = args.pass_name[len("youtube-"):]
        if args.max_units is not None and args.max_units < 0:
            ap.error("--max-units must be >= 0")
        if name in ("discover", "watch", "grow", "find", "draft", "engage", "morning"):
            return _youtube_engage_command(ap, args, name, out=out)
        if name == "move":
            if bool(args.extra) == bool(args.bump):
                ap.error("youtube-move needs exactly one of --extra or --bump")
            if not args.item:
                ap.error("youtube-move needs --item")
            code, _s = ys.move_item(args.profile, args.item,
                                    ys.MODE_EXTRA if args.extra else ys.MODE_BUMP,
                                    date=args.date, dry_run=args.dry_run, out=out)
            return code
        if name == "footer":
            code, _s = yplan.backfill_footer(args.profile, dry_run=args.dry_run, out=out)
            return code
        if name in ("hold", "unhold", "retire", "title", "description", "apply-plan"):
            return _youtube_plan_command(ap, args, name, out=out)
        if name == "schedule":
            # R12: `Priority:` lines first, so a topical video is dated and
            # uploaded before the queue is (DEC-092(4)).
            prio_code, _p = ys.apply_priorities(args.profile, dry_run=args.dry_run,
                                                out=out)
            code, _s = yt.schedule(args.profile, max_uploads=args.max_uploads,
                                   dry_run=args.dry_run)
            code = max(code, prio_code)
            # R11: the daily upload task fills links in the same command
            # (no task change); it keeps the comment reserve.
            link_code, _l = ys.fill_links(args.profile, dry_run=args.dry_run, out=out)
            code = max(code, link_code)
            if not args.dry_run:
                _mirror_after_schedule(args.profile, out)
        elif name in ("replan", "links", "playlists"):
            code, _s = {"replan": ys.replan, "links": ys.fill_links,
                        "playlists": ys.sync_playlists}[name](
                args.profile, dry_run=args.dry_run, out=out)
        elif name == "retime":
            try:
                through = ys.parse_through(args.through)
            except ValueError as exc:
                ap.error(str(exc))
            code, _s = ys.retime(args.profile, dry_run=args.dry_run, through=through,
                                 out=out)
        elif name == "series":
            code, _s = yt.backfill(args.profile, dry_run=args.dry_run, out=out)
        elif name == "status":
            code, _s = yt.status(args.profile)
        elif name == "thumbnails":
            if args.max is not None and args.max < 0:
                ap.error("--max must be >= 0")
            code, _s = yt.thumbnails(args.profile, dry_run=args.dry_run,
                                     max_items=args.max)
        else:
            code, _s = {"intake": yt.intake, "import": yt.import_history,
                        "cutover": yt.cutover}[name](args.profile,
                                                    dry_run=args.dry_run)
        return code

    if args.pass_name == "topical-post":
        return _topical_post_command(ap, args, out=out)

    if args.pass_name in ("post-due", "direct-queue"):
        return _direct_command(ap, args, platform_given, out=out)

    if args.pass_name == "topup":
        if not args.profile:
            ap.error("topup needs --profile")
        code, _summary = topup.run(args.profile, args.platform,
                                   reserve=args.reserve, dry_run=args.dry_run)
        return code

    # ONE source for the channel id and the identity. These used to be
    # CLI-only, which made this tool an independent SECOND source of the
    # same settings the dashboard read from config - and two sources are
    # two chances to post to the wrong account. The flags now OVERRIDE
    # the resolver rather than replacing it.
    try:
        resolved = pm.resolve_scheduled(args.profile, args.platform)
    except pm.ScheduledConfigError as exc:
        print("REFUSING: %s" % exc)
        return 2
    channel_id = args.channel_id or resolved["channel_id"]
    expect_identity = args.expect_identity or resolved["identity_slug"]

    state = cp.PipelineState(profile_name=args.profile,
                             platform=args.platform)

    if args.pass_name == "status":
        print(cp.summarize(
            [dict(key=k, row={}, **{kk: vv for kk, vv in v.items()
                                    if kk != "row"})
             for k, v in state.rows.items()], []))
        return 0

    if args.pass_name == "schedule":
        if not args.csv:
            ap.error("schedule needs --csv")
        if not channel_id:
            ap.error(
                "no Buffer channel id: pass --channel-id, or set the "
                "buffer_channel_id for profile %r on platform %r"
                % (args.profile, args.platform))
        rows = cp.read_rows(args.csv)
        print("read %d rows from %s" % (len(rows), args.csv))
        # The identity guard now lives INSIDE schedule_pass, so every caller
        # is covered rather than just this one. It raises rather than returning
        # a value that could be ignored.
        try:
            results = cp.schedule_pass(rows, channel_id, state,
                                       profile_name=args.profile,
                                       key=resolved["api_key"],
                                       platform=args.platform,
                                       identity_slug=expect_identity,
                                       allow_production=args.allow_production)
        except cp.IdentityRefused as exc:
            print("REFUSING: %s" % exc)
            return 2
        except pm.ProductionAccessRefused as exc:
            print("REFUSING: %s" % exc)
            return pm.EXIT_PRODUCTION_REFUSED
        print(cp.summarize(results, []))
        failed = [r for r in results if r.get("status") == cp.FAILED]
        return 1 if failed else 0

    # Checked FIRST, because it is the more specific answer. Asking an X run
    # to set an identity_slug sends the operator to fix a config field that
    # would not have helped: X has no comment pass at all. Only a channel whose
    # link_placement is first_comment has one.
    if (channels.resolve(args.platform).link_placement
            != channels.FIRST_COMMENT):
        print("REFUSING: the comment pass is LinkedIn-only. On %s the link "
              "rides in the post body, so there is nothing left to comment "
              "and no browser to comment with." % args.platform)
        return 2

    # The refusal STAYS. An empty slug now fails closed inside
    # verify_identity too, but this one names the fix, and it stops the run
    # before a browser is ever opened.
    if not expect_identity:
        print("REFUSING: no expected identity. Pass --expect-identity, or "
              "set scheduled_posting.identity_slug for profile %r.\n"
              "The default browser profile is the real account, and a "
              "comment on a live post cannot be undone." % args.profile)
        return 2

    try:
        # key=: the profile's resolved Buffer key (DEC-118). Without it the
        # publish check would read the bare BUFFER_API_KEY, another account's.
        results = cp.comment_pass(state, profile_name=args.profile,
                                  key=resolved["api_key"],
                                  platform=args.platform,
                                  expect_slug=expect_identity,
                                  wait=args.wait,
                                  allow_production=args.allow_production)
    except pm.ProductionAccessRefused as e:
        print(f"REFUSING: {e}")
        return pm.EXIT_PRODUCTION_REFUSED
    print(cp.summarize([], results))
    return 1 if any(r.get("status") == cp.COMMENT_FAILED for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
