"""CSV -> scheduled LinkedIn post -> first comment. Phase 5 of the hybrid.

Ties Phases 1-4 together:

    validate -> generate text if blank -> R2 upload -> Buffer createPost
             -> (later) poll to sent -> browser first comment

**TWO PASSES, NOT ONE.** Buffer publishes at ``dueAt``, and a content calendar
schedules days apart. An inline model - create a post, wait for it to publish,
comment, move on - would mean a process sitting for days, where a crash or a
closed laptop loses every row after the current one. So:

    SCHEDULE pass   validates and creates every post now. Minutes, not days.
    COMMENT pass    sweeps for posts that have since published and comments
                    them. Non-blocking: a row not yet due is simply left for
                    the next sweep, so this is safe to run on a timer.

The comment pass is idempotent by construction, which is what makes the whole
thing resumable: run it as often as you like.

**THE POST IS IRREVERSIBLE ONCE PUBLISHED**, and the state machine is built
around that. A row that already has a ``post_id`` is NEVER passed to createPost
again, whatever else failed. Re-running the CSV after a partial failure retries
the comment, never the post.
"""

import csv
import hashlib
import io
import json
import logging
import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from . import buffer_client as bc
from . import channels
from . import first_comment as fc
from . import image_host
from . import platforms
from . import profile_manager as pm

from urllib.parse import unquote, urlparse

logger = logging.getLogger(__name__)

STATE_NAME = "scheduled_posts_state.json"

#: Kept for callers that import it. The id itself lives in platforms.py, and
#: nothing in this module branches on it: X's behaviour is its declaration in
#: channels.py.
X_PLATFORM = platforms.X

COLUMNS = ("date", "time_window", "post_text", "topic", "tags", "image_path",
           "first_comment_link")

# Row states. The ordering matters: nothing ever moves backwards past SCHEDULED,
# because past SCHEDULED a real post exists on LinkedIn.
PENDING = "pending"
# Ready to go, but Buffer had no scheduled-post slot free. NOT a failure: the
# row is correct and needs nothing from anyone. Keeping it distinct from FAILED
# is the whole point - telling someone to "fix the row and schedule again" when
# the row is fine and the plan is simply full is worse than saying nothing.
HELD = "held"
SCHEDULED = "scheduled"      # createPost done; not yet published
PUBLISHED = "published"      # live, comment still owed
COMMENTED = "commented"      # fully done
COMMENT_FAILED = "comment_failed"   # LIVE post, comment needs a human
FAILED = "failed"            # failed BEFORE publishing; nothing exists

DONE_STATES = (COMMENTED,)
# States where a post exists on LinkedIn. createPost must never run again.
PUBLISHED_STATES = (SCHEDULED, PUBLISHED, COMMENTED, COMMENT_FAILED)
# States whose rows are still waiting to be sent to Buffer. A held row is
# schedulable the moment a slot frees, with no human involvement.
SCHEDULABLE_STATES = (PENDING, HELD)

#: Failure stages. "prepare" means nothing left this machine. "createPost"
#: means Buffer answered and refused. "createPost_unknown" means the request
#: was in flight when it failed - a post MAY exist, and only Buffer knows.
STAGE_PREPARE = "prepare"
STAGE_CREATE_REFUSED = "createPost"
STAGE_CREATE_UNKNOWN = "createPost_unknown"
#: Buffer accepted the post and then the network refused to publish it.
#: A FOURTH failure shape, distinct from the three above: the request
#: succeeded, the post exists, and it still did not go out.
STAGE_PUBLISH = "publish"

#: What to tell an operator holding a row whose outcome is genuinely unknown.
UNKNOWN_POST_WARNING = (
    "The request to Buffer was IN FLIGHT when this failed, so a post may or "
    "may not have been created. Check Buffer for a post on this row's date "
    "BEFORE re-queueing it - re-queueing blind can publish it twice.")


class RowError(Exception):
    """A row that cannot be acted on. Reported, then skipped."""


# Columns that mean "the local image for this post". `image_path` is the
# documented name; `asset_path` is what the media-gen export writes, and a CSV
# straight out of that tool would otherwise publish every post text-only while
# reporting success - which is exactly what happened on 2026-09-09.
IMAGE_PATH_COLUMNS = ("image_path", "asset_path")


def row_image_path(row):
    """The local image path for a row, under any of its accepted names."""
    for column in IMAGE_PATH_COLUMNS:
        value = (row.get(column) or "").strip()
        if value:
            return value
    return ""


#: The canonical name of the link slot. ``first_comment_link`` is the older
#: name and stays accepted forever; both fill the same slot. It is deliberately
#: NOT in COLUMNS, because row_key iterates COLUMNS and a new entry there would
#: move every existing key.
LINK_COLUMN = "link"


def row_link(row):
    """The row's link, under either of its accepted names.

    ``first_comment_link`` wins when both are filled; validate_row rejects a
    row where they disagree, so the choice only matters for a row that is
    already refused.
    """
    return (str(row.get("first_comment_link") or "").strip()
            or str(row.get(LINK_COLUMN) or "").strip())


def unknown_columns(row, platform=None):
    """Columns present in the row that the pipeline does not read.

    Reported rather than ignored. A column the pipeline has never heard of is
    usually a rename - `asset_path` for `image_path` - and silently dropping it
    turns a wrong result into one that looks right. ``link`` and the extra
    columns the row's channel declares are read, so they are not reported.
    """
    extras = {c.name for c in channels.resolve((platform or "").lower()).extra_columns}
    known = set(COLUMNS) | set(IMAGE_PATH_COLUMNS) | {LINK_COLUMN} | extras
    return sorted(k for k in row if k and k not in known)


def row_key(row, platform=None):
    """A stable identity for a row, independent of its position in the file.

    Content-hashed rather than row-numbered on purpose: inserting a row at the
    top of a CSV must not renumber every later row and make the whole calendar
    look unpublished. Editing a row's content does make it a new row, which is
    the honest reading - different text is a different post.

    The base seven slots hash exactly as they always have, so no existing row's
    key moves. A channel that declares extra columns adds them to the hash
    input only when at least one is filled, so two rows that differ only in an
    extra are different posts and a row with every extra empty is its base key.
    """
    parts = []
    for c in COLUMNS:
        # The image is hashed by its RESOLVED path, so the same picture under
        # `image_path` or `asset_path` is recognised as the same row rather
        # than queued twice. The link slot is hashed through row_link, so
        # `link` and `first_comment_link` are one slot.
        if c == "image_path":
            parts.append(row_image_path(row))
        elif c == "first_comment_link":
            parts.append(row_link(row))
        else:
            parts.append(str(row.get(c) or "").strip())
    material = "\x1f".join(parts)
    channel = channels.resolve((platform or "").lower())
    pairs = []
    for extra in channel.extra_columns:
        value = str(row.get(extra.name) or "").strip()
        if value:
            pairs.append("%s=%s" % (extra.name, value))
    if pairs:
        material += "\x1e" + "\x1f".join(sorted(pairs))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def row_preview(row, limit=160):
    """A short identifier for a row, for reports and the queue table.

    Failed rows never reached the point of composing their text, so without this
    a failure is identifiable only by its hash - which tells a human nothing
    about WHICH row of their CSV to go and fix.
    """
    text = (row.get("post_text") or "").strip() or (row.get("topic") or "").strip()
    if not text:
        return ""
    return text[:limit] + "…" if len(text) > limit else text


def parse_rows(text):
    """Parse CSV text into row dicts.

    Split out from read_rows so an uploaded file and a file on disk go through
    exactly the same parser - a second reader for the UI is how the two inputs
    would drift apart.
    """
    reader = csv.DictReader(io.StringIO(text))
    missing = [c for c in ("date", "time_window")
               if c not in (reader.fieldnames or [])]
    if missing:
        raise RowError("CSV is missing required column(s): %s. Found: %s"
                       % (", ".join(missing), ", ".join(reader.fieldnames or [])))
    return [dict(r) for r in reader]


def read_rows(path):
    if not os.path.isfile(path):
        raise RowError("CSV not found: %s" % path)
    with open(path, encoding="utf-8-sig", newline="") as f:
        return parse_rows(f.read())


def channel_post_extras(channel, row, board_service_id=None):
    """The createPost keywords this channel's declaration adds for ``row``.

    Only what the channel declares is returned, so a channel with no
    ``metadata_builder`` and no ``alt_text_column`` calls ``create_post``
    exactly as it always has.
    """
    extras = {}
    if channel.metadata_builder is not None:
        extras["metadata"] = channel.metadata_builder(row, board_service_id)
    if channel.alt_text_column is not None:
        extras["alt_text"] = row.get(channel.alt_text_column)
    return extras


class IdentityRefused(RuntimeError):
    """The account a run would post as is not the one configured.

    Raised rather than returned so the whole run stops. A caller that ignored a
    return value would schedule to the wrong account, and there is no undo.
    """


class PreflightRefused(IdentityRefused):
    """The channel's own ``preflight`` refused the pass (Instagram: another app
    still means to publish there, or the overlay has no cadence). A subclass
    of :class:`IdentityRefused`, so every caller that stops on a wrong account
    stops on this too, with nothing created."""


class DirectChannelRefused(IdentityRefused):
    """A Buffer path was handed a channel the app publishes directly (D-065).
    Nothing was sent: two publishers on one channel could post twice."""


def refuse_direct(platform, what):
    """Raise :class:`DirectChannelRefused` when ``platform`` is a direct
    channel. Every Buffer entry point calls this before anything else."""
    if channels.is_direct(platform):
        raise DirectChannelRefused(
            "refusing to %s on %s: it publishes through its own API (%s), "
            "never Buffer. Use run_scheduled_posts.py post-due. Nothing was "
            "sent." % (what, platform, channels.DIRECT[platform].publisher))


class BoardLookupUnavailable(IdentityRefused):
    """A board_lookup channel's boards could not be read or were not given.

    Raised before anything is uploaded or created. A subclass of
    :class:`IdentityRefused` on purpose: it is the same kind of whole-run
    refusal ("cannot tell where this would post"), and every caller that
    already stops on an identity refusal stops on this one with no change.
    """


#: The FAILED stage for a row whose board does not resolve on the channel.
STAGE_BOARD = "board"


def row_board(row):
    """The row's board name as written: not stripped, because the match is
    exact and a name with a stray space is not the board's name."""
    return str(row.get("board") or "")


def board_problem(channel, row, boards):
    """Why the row's board does not resolve to one board, or None.

    Only for a ``board_lookup`` channel, and only when the row names a board
    (an empty board is already refused by its extra column).
    """
    if not channel.board_lookup or not row_board(row).strip():
        return None
    try:
        bc.resolve_board(boards, row_board(row))
    except bc.BoardLookupError as exc:
        return str(exc)
    return None


#: Every link on X is rewritten to a t.co shortlink of FIXED width, so a URL
#: costs the same however long it is. Counting the raw URL would reject posts
#: that fit and accept ones that do not. Declared on X's channel; kept here
#: for callers that import it.
X_URL_COST = channels.X.text_limit.url_cost

#: Anything link-shaped. Deliberately loose: over-counting a non-link is a
#: rejected row a human can look at, while under-counting produces a post
#: Buffer refuses at publish time.
_URL_RE = re.compile(r"https?://\S+|\bwww\.\S+", re.IGNORECASE)


def counted_length(text, url_cost=None):
    """Length as a channel counts it: every URL charged at ``url_cost`` when
    the channel fixes one, otherwise at its real length."""
    if not text:
        return 0
    if url_cost is None:
        return len(text)
    return len(_URL_RE.sub("u" * url_cost, text))


_ZWJ = "\u200d"


def _extends_cluster(cp):
    """Does code point ``cp`` continue the grapheme cluster before it?

    Combining marks, the zero-width joiner, variation selectors, emoji skin
    tone modifiers and emoji tag characters. A stdlib approximation of
    Unicode UAX #29, which Python does not ship: it agrees with it on text,
    accents, emoji with modifiers, ZWJ sequences and flags.
    """
    ch = chr(cp)
    return (unicodedata.combining(ch) != 0
            or unicodedata.category(ch) in ("Mn", "Me", "Mc")
            or ch == _ZWJ
            or 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF
            or 0x1F3FB <= cp <= 0x1F3FF
            or 0xE0020 <= cp <= 0xE007F)


def grapheme_count(text):
    """User-perceived characters in ``text``, as Bluesky counts a post.

    One cluster per base character, with marks and modifiers folded in; a
    ZWJ joins the next character to the cluster; two regional indicators are
    one flag; CR LF is one.
    """
    count = 0
    prev = None
    joined = False
    ri_open = False
    for ch in text or "":
        cp = ord(ch)
        is_ri = 0x1F1E6 <= cp <= 0x1F1FF
        if prev is None:
            new = True
        elif joined or _extends_cluster(cp):
            new = False
        elif prev == "\r" and ch == "\n":
            new = False
        elif is_ri and ri_open:
            new = False
        else:
            new = True
        if new:
            count += 1
            ri_open = is_ri
        elif is_ri:
            ri_open = False
        joined = ch == _ZWJ
        prev = ch
    return count


def x_counted_length(text):
    """Length as X counts it, with every URL charged at :data:`X_URL_COST`."""
    return counted_length(text, X_URL_COST)


def compose_for_platform(text, tags, link=None, platform=None):
    """The post body, with the first-comment link placed per PLATFORM.

    WHERE THE LINK GOES IS A PLATFORM DECISION, not a new CSV column. The same
    row means "put this link with the post"; what differs is how each site lets
    you do that. It is the channel's ``link_placement`` (channels.py):

    * **first_comment** (LinkedIn) — the link stays out of the body and is
      posted as a FIRST COMMENT by the browser pass after publication.
      Buffer's ``firstComment`` is paywalled on the free plan and rejects the
      whole post, so the browser owns that half.
    * **body** (X) — the link goes in the BODY, one tweet carrying image, text
      and link together. X's threaded self-reply (``metadata.twitter.thread``)
      is free, but Phase 1's live run showed it DROPS THE BASE POST'S IMAGE,
      and trading the image for a threaded reply is the wrong trade here.
    """
    body = bc.compose_text(text, tags)
    link = (link or "").strip()
    channel = channels.resolve((platform or "").lower())
    if link and channel.link_placement == channels.BODY:
        body = "%s\n\n%s" % (body, link)
    return body


def validate_row(row, now=None, tz=None, platform=None):
    """Return a list of problems. Empty means the row is actionable.

    Everything is checked BEFORE any row is acted on, so a bad row is never
    half-processed - an image uploaded for a row whose date is malformed would
    be work done for a post that can never be created.
    """
    problems = []
    text = (row.get("post_text") or "").strip()
    topic = (row.get("topic") or "").strip()
    channel_id = (platform or "").lower()
    channel = channels.resolve(channel_id)
    if not text and not topic:
        problems.append("post_text and topic are both empty - nothing to post")
    elif not text and channel.text_limit is not None:
        # Topic generation writes LinkedIn-length posts (the generator has one
        # voice, and its prompt is out of bounds here - DEC-005). On a channel
        # with a hard length limit that text could only be trimmed or refused
        # at send time, so the row is refused now, while a person is looking.
        problems.append(
            "%s needs post_text: topic generation writes LinkedIn-length "
            "posts and is not supported on %s." % (channel.label, channel.label))

    try:
        bc.due_at(row.get("date"), row.get("time_window"),
                  tz=tz or bc.posting_timezone(), now=now)
    except bc.BufferError as exc:
        problems.append(str(exc))

    image = row_image_path(row)
    if image and channel.images_refused:
        problems.append("%s posts video only; remove image_path and give "
                        "%s." % (channel.label, channel.video_column))
    if not image and channel.image_required:
        problems.append("%s needs an image: every pin is an image."
                        % channel.label)
    video = (str(row.get(channel.video_column) or "").strip()
             if channel.video_column else "")
    if channel.media_required and not image and not video:
        problems.append("%s needs %s (%s)."
                        % (channel.label,
                           "a video" if channel.images_refused
                           else "an image or a video",
                           channel.video_column))
    if image and video:
        problems.append("%s posts one image or one video; this row has both."
                        % channel.label)
    if video:
        try:
            image_host.read_video(video, channel.video_max_bytes)
        except image_host.ImageHostError as exc:
            problems.append(str(exc))
    if channel.link_placement == channels.REFUSED and row_link(row):
        problems.append("%s cannot carry a link: a caption link is not "
                        "clickable. Remove first_comment_link/link."
                        % channel.label)
    if image:
        if not os.path.isfile(image):
            problems.append("image_path does not exist: %s" % image)
        else:
            try:
                image_host.read_image(image)
            except image_host.ImageHostError as exc:
                problems.append(str(exc))
            else:
                problem = image_size_problem(image, channel)
                if problem:
                    problems.append(problem)

    # Only a channel that declares a text_limit has one checked here: a limit
    # the channel itself enforces, so a post over it cannot go out (X: 280
    # characters, the same number platform_policy marks
    # hard_max_is_postable_limit=True). LinkedIn's 70 words is a style guide,
    # not a rule Buffer enforces, so LinkedIn declares none and stays
    # unbounded here.
    #
    # Rejected, never truncated: a post cut mid-sentence is worse than one that
    # did not go out, and the link is at the END, so truncation would silently
    # drop the thing the row exists to share.

    # The two names of the link slot may both be present. If they differ there
    # is no right answer, so the row is refused rather than one name winning.
    first_comment = str(row.get("first_comment_link") or "").strip()
    alias = str(row.get(LINK_COLUMN) or "").strip()
    if first_comment and alias and first_comment != alias:
        problems.append(
            "first_comment_link and link are both set and differ; they are "
            "two names for one link. Keep one of them.")

    # Extra columns are checked only for the channel that declares them. A
    # value over its limit is rejected, never trimmed: a cut title is a
    # different post from the one the row describes.
    for extra in channel.extra_columns:
        value = str(row.get(extra.name) or "").strip()
        if extra.required and not value:
            problems.append("%s requires %s, and it is empty"
                            % (channel.label, extra.name))
        elif extra.limit is not None and len(value) > extra.limit:
            problems.append(
                "%s %s is %d characters against a %d limit. It is never "
                "truncated automatically."
                % (channel.label, extra.name, len(value), extra.limit))

    if text:
        problem = text_limit_problem(
            compose_for_platform(text, row.get("tags"), row_link(row),
                                 channel_id), channel_id)
        if problem:
            problems.append(problem)

    # A thread reply is a post of its own, held to the same limit as the body.
    thread = (str(row.get(channel.thread_column) or "").strip()
              if channel.thread_column else "")
    if thread:
        problem = text_limit_problem(thread, channel_id)
        if problem:
            problems.append("%s (the %s reply)" % (problem,
                                                   channel.thread_column))
    return problems


#: One hashtag: ``#`` not preceded by a word character, then word characters.
HASHTAG_RE = re.compile(r"(?<!\w)#\w+")


def image_size_problem(path, channel):
    """Why the image at ``path`` is too large for ``channel``, or None.

    Refused, never resized: a resized picture is not the one the row names.
    One rule for queue time (:func:`validate_row`) and send time.
    """
    if channel.image_max_bytes is None:
        return None
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        return "could not read the size of %s: %s" % (path, exc)
    if size <= channel.image_max_bytes:
        return None
    return ("image is %d bytes, over %s's %d-byte limit: %s. Shrink it; it "
            "is never resized automatically."
            % (size, channel.label, channel.image_max_bytes, path))


def text_limit_problem(body, platform=None):
    """Why a composed body is over its channel's text limit, or None.

    One rule for the queue-time check in :func:`validate_row` and the
    send-time check in :func:`schedule_pass`, so the two cannot disagree. A
    channel with no ``text_limit`` (LinkedIn) never has a problem here.
    """
    channel = channels.resolve((platform or "").lower())
    limit = channel.text_limit
    if channel.max_hashtags is not None:
        tags = len(HASHTAG_RE.findall(body))
        if tags > channel.max_hashtags:
            return ("too many hashtags for %s: %d against a %d limit. This is "
                    "never trimmed automatically."
                    % (channel.label, tags, channel.max_hashtags))
    if limit is None:
        return None
    if limit.unit == channels.UTF16:
        used = len(body.encode("utf-16-le")) // 2
    elif limit.unit == channels.GRAPHEMES:
        used = grapheme_count(body)
    else:
        used = counted_length(body, limit.url_cost)
    if used <= limit.maximum:
        return None
    how_links_count = (
        " (every link counts as %d, whatever its real length)"
        % limit.url_cost if limit.url_cost is not None else "")
    return ("too long for %s: %d %s against a %d limit%s. Shorten "
            "post_text, tags or the link - this is never truncated "
            "automatically."
            % (channel.label, used, limit.unit_word, limit.maximum,
               how_links_count))


class PipelineState:
    """Per-row progress, so a re-run resumes instead of re-publishing."""

    def __init__(self, path=None, profile_name=None, platform=None):
        # Two platforms are two state files, for the same reason post_store
        # splits its stores: a row keyed the same way on both would let an X
        # run read LinkedIn's progress and decide a post already exists.
        # LinkedIn keeps the path it has always had, so nothing migrates.
        self.platform = (platform or platforms.DEFAULT).lower()
        if path:
            self.path = path
        elif channels.resolve(self.platform).state_path == channels.LEGACY:
            # LinkedIn's call is UNCHANGED, down to the argument count, so its
            # path cannot move and nothing needs migrating.
            self.path = os.path.join(pm.get_data_dir(profile_name), STATE_NAME)
        else:
            self.path = os.path.join(
                pm.get_data_dir(profile_name, self.platform), STATE_NAME)
        self.rows = self._load()

    def _load(self):
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            # Reading a corrupt state file as empty would re-publish every post
            # it recorded. Refuse instead.
            logger.error("pipeline state at %s is unreadable; refusing to treat "
                         "it as empty", self.path)
            raise
        return data.get("rows", {}) if isinstance(data, dict) else {}

    def reload(self):
        """Re-read the file, dropping what this object held in memory. Called
        under the channel's publisher lock, so a pass acts on what another
        process wrote, not on what it read before it got the lock."""
        self.rows = self._load()

    def get(self, key):
        return self.rows.get(key) or {"status": PENDING}

    def update(self, key, **fields):
        entry = self.rows.setdefault(key, {"status": PENDING})
        entry.update(fields)
        entry["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.save()
        return entry

    def save(self):
        # dirname is "" for a bare filename, and os.makedirs("") raises. A
        # relative path is a legitimate way to point at a state file.
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"rows": self.rows}, f, indent=2)
        os.replace(tmp, self.path)

    def has_post(self, key):
        """Does a real LinkedIn post already exist for this row?

        A post_id counts on its own, not only a published-looking status. The
        two are written together, but this is the guard against giving one row
        two posts - and a guard that trusts a status column to be consistent
        with the id beside it is trusting the thing it exists to double-check.
        Nothing can unpublish the second post.
        """
        entry = self.get(key)
        return bool(entry.get("post_id")) or entry.get("status") in PUBLISHED_STATES


def generate_text(topic, profile_name=None, generator=None):
    """Generate post text from a topic.

    The existing generator ADDS its result to the browser tool's PostQueue as a
    side effect. That queue is a different pipeline's inbox - leaving an entry
    there would let the browser poster publish this text a second time, by
    itself. So the entry it just created is removed again.
    """
    if generator is None:
        from .post_generator import PostGenerator
        generator = PostGenerator(profile_name=profile_name)

    before = {p.get("id") for p in generator.queue.list_queued()}
    post = generator.generate_thought_leadership(topic=topic)
    after = generator.queue.list_queued()
    for entry in after:
        if entry.get("id") not in before:
            generator.queue.remove(entry["id"])
            logger.debug("removed generated post %s from the browser queue",
                         entry.get("id"))
    text = (post or {}).get("text", "").strip()
    if not text:
        raise RowError("the generator returned no text for topic %r" % topic)
    return text


def profile_slug(url):
    """The vanity slug out of a LinkedIn profile URL, or None.

    Returns the ``/in/<slug>`` path segment only. Anything else - a login
    redirect, a checkpoint, a feed URL - has no slug and must not be treated
    as an identity.
    """
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return None
    parts = [p for p in (parsed.path or "").split("/") if p]
    for i, part in enumerate(parts):
        if part.lower() == "in" and i + 1 < len(parts):
            return unquote(parts[i + 1]).strip().lower() or None
    return None


def channel_handle(channel):
    """The account handle a Buffer channel actually posts as, or None.

    Buffer does not expose a field called "handle". ``name`` carries it for X
    (the spike's channel listing showed ``AI_Fun_times service=twitter``), and
    ``externalLink`` carries the profile URL, whose last segment is the same
    handle. Both are read, in that order, so the check does not depend on which
    one Buffer happens to populate for a given service.

    ``displayName`` is deliberately NOT used: it is a human-facing label ("AI
    Fun Times"), not an identity, and accepting it would let a guard pass on a
    string nobody posts as.
    """
    if not isinstance(channel, dict):
        return None
    name = (channel.get("name") or "").strip().lstrip("@")
    if name:
        return name
    link = (channel.get("externalLink") or "").strip().rstrip("/")
    if link:
        tail = link.split("/")[-1].strip().lstrip("@")
        if tail and "." not in tail:          # not a bare domain
            return tail
    return None


def verify_channel_identity(expect_slug, channel):
    """Does this Buffer channel post as ``expect_slug``? Pure; no network.

    The Buffer-side half of the guard, kept separate from fetching so it can be
    unit-tested against a dict and reused by any platform that schedules through
    Buffer. LinkedIn does not use it yet — see .dev/BACKLOG.md for why that is a
    later, separately-verified change and not a free win.

    Comparison is EXACT after case-folding, because X handles are
    case-insensitive but not otherwise fuzzy. Nothing substring-matches here:
    the LinkedIn guard learned that lesson when ``example-person`` matched
    ``example-person-011011``, a different human.
    """
    want = (expect_slug or "").strip().lstrip("@").lower()
    if not want:
        return False, ("no expected identity configured - refusing to act as "
                       "this channel")

    got = channel_handle(channel)
    if not got:
        return False, ("Buffer did not say which account this channel posts as "
                       "(no name or externalLink), so the identity cannot be "
                       "confirmed - refusing")

    if got.lower() == want:
        return True, got
    return False, ("channel posts as %r, expected %r - refusing to schedule"
                   % (got, expect_slug))


def verify_buffer_identity(expect_slug, channel_id, key=None, session=None,
                           fetch=None):
    """Fetch the channel and confirm it posts as ``expect_slug``.

    ONE request, once per run, before anything is created. A wrong channel id
    with a valid key would otherwise publish to the wrong account and there is
    no undo.

    ``fetch`` is injectable so this is testable without a network, the same way
    ``reconcile_published`` takes one.
    """
    fetch = fetch or bc.get_channel
    try:
        channel = fetch(channel_id, key=key, session=session)
    except Exception as exc:
        return False, ("could not confirm the Buffer channel's identity: %s"
                       % exc)
    return verify_channel_identity(expect_slug, channel)


def test_buffer_connection(profile_name, platform, fetch_channel=None):
    """Read-only check of whatever is CURRENTLY CONFIGURED for ``(profile,
    platform)``: resolve it, then ask Buffer who that channel actually posts
    as. The settings panel's "Test connection" button.

    The ONLY Buffer call made is ``getChannel`` - never ``createPost``, so
    this can never create a post. An incomplete pair (missing channel, missing
    or unset key variable, no overlay at all) fails during resolution, before
    ``fetch_channel`` is ever called - this never falls back to guessing.

    Returns ``{"ok": True, "channel_id", "handle", "service",
    "display_name"}`` on success, or ``{"ok": False, "error"}`` with the exact
    reason - a missing config field, or Buffer's own error - never a generic
    "failed".
    """
    try:
        resolved = pm.resolve_scheduled(profile_name, platform)
    except pm.ScheduledConfigError as exc:
        return {"ok": False, "error": str(exc)}

    channel_id = resolved.get("channel_id")
    if not channel_id:
        return {"ok": False, "error": "no Buffer channel configured"}

    fetch = fetch_channel or bc.get_channel
    try:
        channel = fetch(channel_id, key=resolved.get("api_key"), max_age=0)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    return {"ok": True, "channel_id": channel_id,
           "handle": channel_handle(channel),
           "service": channel.get("service"),
           "display_name": channel.get("displayName")}


def verify_identity(platform, expect_slug, poster=None, channel_id=None,
                    key=None, session=None, fetch_channel=None):
    """Confirm we are about to act as the account we mean to act as.

    Platform-dispatched, because the two platforms act at different moments and
    a guard must fire before ITS action, not before some other platform's:

    * **linkedin** drives a browser and acts when it comments, so the guard is
      the existing ``/in/me/`` check at comment time. Unchanged.
    * **x** never drives a browser. Its only action is the scheduled post, so
      the guard is a Buffer channel-handle check at SCHEDULE time, before any
      ``createPost``.

    **An empty slug now fails CLOSED, on both paths.** It used to return True
    with "no expected identity configured", which meant an unconfigured profile
    had no protection at all from the one control standing between this tool and
    posting as the wrong real person. A guard whose default is "allow" is a
    guard that is off. The CLI already refused to run a comment pass without a
    slug; that refusal was the only thing making the open default survivable,
    and it did not cover any other caller.
    """
    want = (expect_slug or "").strip()
    if not want:
        return False, ("no expected identity configured - refusing to act. Set "
                       "scheduled_posting.identity_slug (or the platform's "
                       "overlay) for this profile.")

    platform = (platform or platforms.DEFAULT).strip().lower()

    if channels.resolve(platform).identity_check == channels.BUFFER_HANDLE:
        if not channel_id:
            return False, ("no Buffer channel to check the %s identity against "
                           "- refusing" % platform)
        return verify_buffer_identity(want, channel_id, key=key,
                                      session=session, fetch=fetch_channel)

    if poster is None:
        return False, ("no browser session to confirm the LinkedIn identity "
                       "with - refusing")
    return _verify_identity_linkedin(poster, want)


def _verify_identity_linkedin(poster, expect_slug):
    """Confirm the browser session is the account we mean to act as.

    The DEFAULT profile is the real account. Commenting from the wrong identity
    on a live post cannot be undone, so this runs before any browser action and
    a mismatch aborts the comment rather than guessing.

    The comparison is against the ``/in/<slug>`` segment, EXACTLY. It used to
    ask whether the configured slug appeared anywhere in the URL, which is a
    substring test: ``in`` matched every profile on the site, and a truncated
    vanity name like ``example-person`` matched ``example-person-011011`` - a
    different
    person. The one guard standing between this tool and commenting as the
    wrong real human cannot be the loosest comparison available.
    """
    # Reached only with a non-empty slug: the dispatcher refuses an empty one
    # for every platform, so this no longer has an open default.
    want = expect_slug.strip().lower().rstrip("/")
    # Tolerate a whole URL in the config as well as a bare slug.
    want = profile_slug(want) or want
    try:
        poster.driver.get("https://www.linkedin.com/in/me/")
        import time
        time.sleep(3)
        url = (poster.driver.current_url or "")
    except Exception as exc:
        return False, "could not resolve the logged-in identity: %s" % exc

    got = profile_slug(url)
    if got is None:
        return False, ("could not read a profile slug from %r - refusing to "
                       "comment. (Not logged in, or LinkedIn redirected to a "
                       "checkpoint.)" % url)
    if got == want:
        return True, url
    return False, ("logged in as %r, expected %r - refusing to comment"
                   % (got, want))


# ─── queueing: rows enter as PENDING, before anything is scheduled ───────────

def queue_problems(row, platform, boards=None, now=None, tz=None):
    """Every reason ``row`` cannot be queued on ``platform``; empty when it can.

    The one check :func:`queue_rows` runs on each row, shared with the
    topical-post path (D-046 R13) so a post added either way meets the same
    rules: the channel's own ``validate_row`` plus, on a channel that names
    boards, the board resolving against ``boards``.
    """
    channel = channels.resolve((platform or "").lower())
    problems = validate_row(row, now=now, tz=tz, platform=platform)
    board = board_problem(channel, row, boards)
    if board:
        problems.append(board)
    return problems


def queue_rows(rows, state, now=None, tz=None, boards=None):
    """Validate every row, then store only the ones that passed.

    Returns ``(accepted, rejected, skipped, warnings)``.

    ``boards`` is the channel's board list (``bc.channel_boards``). A channel
    that declares ``board_lookup`` requires it, and a row whose board does not
    resolve to exactly one of them is rejected with the resolver's message.
    Without it nothing is written: the board is checked while a person is
    looking, not discovered at send time.

    Validation runs over the WHOLE batch before a single row is written, so a
    file with a bad row in the middle cannot leave half a calendar queued and
    half rejected depending on ordering.

    Queueing is not scheduling. A row here is PENDING: it exists in the queue
    and nothing has been sent to Buffer. The row itself is stored alongside the
    status, because that is what the schedule pass later needs to act on - a
    PENDING entry that only remembered its hash could never be scheduled.
    """
    tz = tz or bc.posting_timezone()
    accepted, rejected, skipped = [], [], []
    warnings = []
    channel = channels.resolve((state.platform or "").lower())
    if channel.board_lookup and boards is None:
        raise BoardLookupUnavailable(
            "refusing to queue on %s: its rows name a board, and no board "
            "list was given to check them against. Nothing was written."
            % channel.label)

    if rows:
        unknown = unknown_columns(rows[0], state.platform)
        if unknown:
            warnings.append(
                "These columns are not read by the pipeline and were ignored: %s. "
                "If one of them holds the image, rename it to image_path."
                % ", ".join(unknown))
        if not any(row_image_path(r) for r in rows):
            present = [c for c in IMAGE_PATH_COLUMNS if c in rows[0]]
            if not present:
                warnings.append(
                    "No image column found (expected one of: %s), so every row "
                    "will publish WITHOUT an image."
                    % ", ".join(IMAGE_PATH_COLUMNS))

    checked = []
    for index, row in enumerate(rows, start=1):
        problems = queue_problems(row, state.platform, boards, now=now, tz=tz)
        checked.append((index, row, problems))

    for index, row, problems in checked:
        rkey = row_key(row, state.platform)
        if problems:
            rejected.append({"index": index, "key": rkey,
                             "preview": row_preview(row), "errors": problems})
            continue

        if rkey in state.rows:
            # Already known, in ANY state. Never overwrite:
            #   * a row with a post must not be reset to PENDING and posted twice
            #   * a row already PENDING is not "accepted" again - reporting it as
            #     accepted would tell the user something entered the queue when
            #     nothing did
            existing = state.get(rkey)
            status = existing.get("status")
            skipped.append({"index": index, "key": rkey,
                            "preview": row_preview(row), "status": status,
                            "reason": ("this row already has a post"
                                       if existing.get("post_id")
                                       else "this row is already in the queue as %s"
                                       % status)})
            continue

        state.update(rkey, status=PENDING, row=dict(row),
                     text=row_preview(row),
                     first_comment_link=row_link(row),
                     errors=[])
        accepted.append({"index": index, "key": rkey,
                         "preview": row_preview(row)})

    return accepted, rejected, skipped, warnings


def pending_rows(state):
    """Source rows of everything still waiting to be sent to Buffer.

    Includes HELD as well as PENDING: a held row is not waiting on a person,
    only on a slot, so the next schedule attempt should pick it up without
    anyone re-queueing it.

    Ordered by due date, so when slots are scarce the earliest post goes first
    rather than whichever row happened to be added first.
    """
    waiting = [(k, v) for k, v in state.rows.items()
               if v.get("status") in SCHEDULABLE_STATES and v.get("row")]
    waiting.sort(key=_waiting_sort_key)
    return [dict(v.get("row") or {}) for _k, v in waiting]


def row_image_column(row):
    """Which column actually supplied this row's image path, or None.

    The UI shows this so "text-only" can be told apart from "the image column
    is not the one you think". A calendar whose image column is present but
    empty on every row looks identical, in the queue, to a text-only calendar -
    until it publishes.
    """
    for column in IMAGE_PATH_COLUMNS:
        if (row.get(column) or "").strip():
            return column
    return None


def window_rank(window):
    """Sort key putting time windows in clock order (D-012 F2).

    A declared window ranks by its start minute in ``bc.TIME_WINDOWS``, so
    morning < afternoon < evening, whatever the names. A name that is not
    declared ranks after every declared one, then by name. Matching is the
    same as ``bc.due_at``: stripped and lower-cased.
    """
    key = str(window or "").strip().lower()
    spec = bc.window_spec(key)
    if spec is not None:
        return (0, spec[0] * 60 + spec[1], key)
    return (1, 0, key)


def _waiting_sort_key(kv):
    """Earliest post first: date, then window in clock order, then when it
    was queued."""
    row = kv[1].get("row") or {}
    return (row.get("date") or "9999", window_rank(row.get("time_window")),
            kv[1].get("updated_at") or "")


def held_rows(state):
    """Source rows of everything HELD - correct rows waiting only on a slot.

    The drain feeder acts on these and nothing else. A PENDING row has never
    been through the confirmation dialog that names the account it will post
    as; a HELD row already has, and was stopped only by Buffer's plan limit.
    Feeding PENDING rows automatically would publish, on a timer, posts the
    operator never confirmed - so the drain deliberately cannot.
    """
    waiting = [(k, v) for k, v in state.rows.items()
               if v.get("status") == HELD and v.get("row")]
    waiting.sort(key=_waiting_sort_key)
    return [dict(v.get("row") or {}) for _k, v in waiting]


#: Set on a stored row by :func:`redate_pending`: the key the row was queued
#: under. ``row_key`` hashes the date and window, so without it a re-dated row
#: would hash to a new key at schedule time, and the same CSV uploaded again
#: would queue it twice. It is not a CSV column and never enters a hash.
PINNED_KEY = "_queued_key"

#: Set on a state entry queued by the topical-post path (D-046 R13):
#: ``{"mode": "extra" | "bump", "at": <UTC ISO>}``. A topical row keeps the
#: slot it was given: :func:`redate_pending` never moves it and treats its
#: slot as taken. It lives on the entry, not the row, so it never enters a
#: hash.
TOPICAL = "topical"

#: Statuses in which a topical row still holds its slot. A FAILED row holds
#: nothing: no post exists and none will go out.
TOPICAL_HOLDING_STATES = SCHEDULABLE_STATES + PUBLISHED_STATES


def is_topical(entry):
    """Was this state entry queued as a topical post?"""
    return bool(isinstance(entry, dict) and entry.get(TOPICAL))


def topical_slots(state):
    """``{(YYYY-MM-DD, window)}`` held by topical rows that still hold one."""
    taken = set()
    for entry in state.rows.values():
        if is_topical(entry) and entry.get("status") in TOPICAL_HOLDING_STATES:
            row = entry.get("row") or {}
            taken.add((str(row.get("date") or "").strip(),
                       str(row.get("time_window") or "").strip().lower()))
    return taken


def effective_row_key(row, state, platform=None):
    """The key ``schedule_pass`` acts on for ``row``.

    A row carrying :data:`PINNED_KEY` keeps that key only when ``state`` holds
    an entry under it whose stored row pins the same key and has the same
    content (``row_key`` equal), i.e. it is the row this queue re-dated.
    Anything else (a CSV that happens to carry the field, an edited copy) is
    keyed from its content as always.
    """
    computed = row_key(row, platform)
    pinned = row.get(PINNED_KEY) if isinstance(row, dict) else None
    if pinned:
        stored = (state.rows.get(pinned) or {}).get("row") or {}
        if (stored.get(PINNED_KEY) == pinned
                and row_key(stored, platform) == computed):
            return pinned
    return computed


def _window_slots(day, from_window=None, windows=bc.DEFAULT_WINDOWS):
    """``(date, window)`` for ``day`` in clock order, from ``from_window`` on.

    ``windows`` defaults to ``bc.DEFAULT_WINDOWS``: the opt-in windows are
    only iterated when a caller passes them (DEC-046)."""
    names = sorted(windows, key=window_rank)
    if from_window is not None:
        names = names[names.index(from_window):]
    return [(day, n) for n in names]


def _first_open_slot(now, tz, windows=bc.DEFAULT_WINDOWS):
    """The first ``(date, window)`` of ``windows`` whose start is after ``now``."""
    local = now.astimezone(tz)
    day = local.date()
    for _ in range(3):
        for d, name in _window_slots(day, windows=windows):
            sh, sm, _eh, _em = bc.TIME_WINDOWS[name]
            if datetime(d.year, d.month, d.day, sh, sm, tzinfo=tz) > local:
                return d, name
        day = day + timedelta(days=1)
    raise ValueError("no time window starts after %s" % local.isoformat())


def _start_slot(start, now, tz, windows=bc.DEFAULT_WINDOWS):
    """Normalise ``start`` to a ``(date, window)`` of ``windows`` that has
    not begun."""
    if start is None:
        return _first_open_slot(now, tz, windows)
    if isinstance(start, datetime):
        aware = start if start.tzinfo else start.replace(tzinfo=tz)
        day, name = _first_open_slot(aware - timedelta(microseconds=1), tz,
                                     windows)
    else:
        date_str, window = start
        name = str(window or "").strip().lower()
        if name not in windows:
            raise ValueError("start window %r is not one of %s" % (
                window, ", ".join(sorted(windows, key=window_rank))))
        day = datetime.strptime(str(date_str).strip(), "%Y-%m-%d").date()
    sh, sm, _eh, _em = bc.TIME_WINDOWS[name]
    if datetime(day.year, day.month, day.day, sh, sm, tzinfo=tz) <= now.astimezone(tz):
        raise ValueError("start %s %s has already begun; re-dating would put "
                         "rows in the past" % (day.isoformat(), name))
    return day, name


#: :func:`redate_pending` gives up after this many consecutive days that
#: place no row, so a calendar of zeros cannot loop forever.
REDATE_MAX_EMPTY_DAYS = 400


def _per_day_counter(per_day, n_windows):
    """``date -> int`` from ``per_day`` (an int or a callable), validated."""
    if callable(per_day):
        def count(day):
            n = per_day(day)
            if not isinstance(n, int) or isinstance(n, bool) \
                    or not 0 <= n <= n_windows:
                raise ValueError("per_day(%s) must return 0 to %d, got %r"
                                 % (day.isoformat(), n_windows, n))
            return n
        return count
    if not isinstance(per_day, int) or isinstance(per_day, bool) \
            or not 1 <= per_day <= n_windows:
        raise ValueError("per_day must be 1 to %d, got %r" % (n_windows, per_day))
    return lambda _day: per_day


def _day_windows(n, windows, windows_for):
    """The ``n`` window names a day with ``n`` rows uses, in clock order."""
    if windows_for is None:
        return windows[:n]
    names = [str(w or "").strip().lower() for w in windows_for(n)]
    if len(names) != n or len(set(names)) != n \
            or any(w not in windows for w in names):
        raise ValueError("windows_for(%d) must name %d distinct windows of %s, "
                         "got %r" % (n, n, ", ".join(windows), names))
    return sorted(names, key=window_rank)


def redate_pending(profile, channel, per_day, start=None, rng=None,
                   now=None, state=None, windows_for=None, order=None):
    """Give the channel's queued, unscheduled rows consecutive dates.

    Acts on PENDING rows only: SCHEDULED and later rows already have a Buffer
    post, and HELD rows passed the confirmation dialog for their date. They
    keep their current order (:func:`pending_rows` order) and get ``per_day``
    rows a day, each in a different window in clock order, starting at
    ``start`` or else the next window that has not begun. ``start`` is a
    ``(YYYY-MM-DD, window)`` pair or a datetime (the first window starting at
    or after it). ``per_day`` is 1 to the number of default windows
    (``bc.DEFAULT_WINDOWS``, 3); with fewer, a day uses its earliest windows.

    ``per_day`` may instead be a callable ``date -> int`` giving each day its
    own count, 0 to the number of windows; a day given 0 gets no rows, and
    :data:`REDATE_MAX_EMPTY_DAYS` consecutive days placing nothing raise
    ``ValueError``. ``windows_for``, if given, is a callable ``n -> window
    names`` choosing which windows a day with ``n`` rows uses (by default its
    earliest ``n``). With ``windows_for`` every declared window
    (``bc.TIME_WINDOWS``, 5, the opt-in ``late_afternoon`` and ``night``
    included) may be named, ``per_day`` may go up to 5, and ``start`` may be
    any of them; without it only the default three exist (DEC-046).
    On the start day only windows from ``start`` on are used:
    by default the first ``n`` of those, with ``windows_for`` its choices that
    have not begun. Every check runs before the single write, so a bad count
    or window list writes nothing.

    Only ``date`` and ``time_window`` change in each stored row, plus the
    :data:`PINNED_KEY` that keeps its key: row keys never move. The minute
    inside the window is picked when the row is scheduled, by ``bc.due_at``, as
    for every row; here ``bc.due_at`` is only used (with ``rng``) to prove each
    new slot is in the future. One atomic write of the state file.

    ``order``, if given, is the list of every PENDING key in the order the
    rows are to take the slots (F7: new rows interleaved into the queue). It
    must name each PENDING row exactly once, or ``ValueError`` is raised and
    nothing is written. Without it the order is :func:`pending_rows` order,
    exactly as before.

    Topical rows (:data:`TOPICAL`, D-046 R13) are left where they are: they
    are not PENDING rows to re-date, ``order`` does not name them, and a slot
    a topical row holds is skipped, so the day carries one fewer re-dated row.

    Returns ``[{"key", "date", "time_window", "old_date", "old_window"}]`` in
    order.
    """
    tz = bc.posting_timezone()
    now = now or datetime.now(timezone.utc)
    # Without windows_for, only the default windows exist for this call, so
    # the cap stays at 3 and placement is exactly as before F5. A caller that
    # names windows may name any declared one, the opt-in ones included.
    windows = sorted(bc.DEFAULT_WINDOWS if windows_for is None
                     else bc.TIME_WINDOWS, key=window_rank)
    count = _per_day_counter(per_day, len(windows))
    if state is None:
        state = PipelineState(profile_name=profile, platform=channel)
    elif (state.platform or "") != (channel or "").lower():
        raise ValueError("state is for %r, not %r" % (state.platform, channel))

    # Topical rows keep their slot (D-046 R13): never re-dated, and their
    # slots are taken, so no other row is re-dated onto one.
    waiting = [(k, v) for k, v in state.rows.items()
               if v.get("status") == PENDING and v.get("row")
               and not is_topical(v)]
    waiting.sort(key=_waiting_sort_key)
    taken = topical_slots(state)
    if order is not None:
        order = list(order)
        by_key = dict(waiting)
        if len(order) != len(set(order)) or set(order) != set(by_key):
            raise ValueError(
                "order must name every PENDING row exactly once: %d given, "
                "%d pending, %d unknown, %d missing"
                % (len(order), len(by_key), len(set(order) - set(by_key)),
                   len(set(by_key) - set(order))))
        waiting = [(k, by_key[k]) for k in order]
    if not waiting:
        return []

    day, window = _start_slot(start, now, tz, windows)
    slots = []
    first = True
    empty_run = 0
    while len(slots) < len(waiting):
        n = count(day)
        if first:
            # The start day keeps clock order from the start window: the
            # first n of the remaining windows, or windows_for's choices that
            # have not begun.
            remaining = windows[windows.index(window):]
            if windows_for is None:
                names = remaining[:n]
            else:
                names = [w for w in _day_windows(n, windows, windows_for)
                         if w in remaining]
        else:
            names = _day_windows(n, windows, windows_for)
        names = [w for w in names if (day.isoformat(), w) not in taken]
        slots.extend((day, w) for w in names)
        empty_run = 0 if names else empty_run + 1
        if empty_run >= REDATE_MAX_EMPTY_DAYS:
            raise ValueError("per_day placed no row on %d consecutive days "
                             "up to %s" % (empty_run, day.isoformat()))
        day = day + timedelta(days=1)
        first = False

    changes = []
    for (key, entry), (d, name) in zip(waiting, slots):
        date_str = d.isoformat()
        # Proves the slot is in the future, with the same picker schedule_pass
        # uses; raises (writing nothing) if it is not.
        bc.due_at(date_str, name, rng=rng, tz=tz, now=now)
        changes.append((key, entry, date_str, name))

    out = []
    stamp = datetime.now(timezone.utc).isoformat()
    for key, entry, date_str, name in changes:
        row = entry["row"]
        out.append({"key": key, "date": date_str, "time_window": name,
                    "old_date": row.get("date"),
                    "old_window": row.get("time_window")})
        row["date"] = date_str
        row["time_window"] = name
        row[PINNED_KEY] = key
        entry["redated_at"] = stamp
    state.save()
    return out


#: Statuses a row can be in and still be owed a first comment. Matches
#: comment_pass's own retry set MINUS SCHEDULED: a SCHEDULED row normally
#: has no permalink yet (comment_pass still has to poll Buffer for one), so
#: it can usually never pass the permalink check below anyway - keeping it
#: out of this set makes that the common case explicit. It is not the ONLY
#: thing excluding a permalink-less row, though: comment_pass's identity-
#: guard failure path marks EVERY pending row COMMENT_FAILED in one sweep
#: (see comment_pass), including a still-permalink-less SCHEDULED one - for
#: that row, it really is the permalink check below doing the excluding,
#: this status filter alone would have let it through.
FIRST_COMMENT_OWED_STATES = (PUBLISHED, COMMENT_FAILED)


def rows_awaiting_first_comment(state, ledger):
    """(key, entry) pairs for rows whose first comment is still owed.

    A row qualifies when its status is PUBLISHED or COMMENT_FAILED, it
    carries a first_comment_link, has a permalink, and that permalink is not
    yet in the FirstCommentLedger. The permalink check is what actually
    excludes a still-SCHEDULED row that an identity-guard failure marked
    COMMENT_FAILED before it ever got a permalink (see
    FIRST_COMMENT_OWED_STATES and comment_pass) - the status filter alone
    would let it through. These are exactly the conditions comment_pass
    itself checks before calling post_first_comment, exposed here so the
    first-comment drain (first_comment_drain.py) can ask "is there anything
    waiting on its first comment" without driving a browser or calling
    Buffer - the same cheap-test-first shape post_drain.py uses for
    "nothing held".

    COMMENT_FAILED is included so a row that failed once (a transient login
    problem, an identity-guard refusal, a thread the verifier could not
    read) is retried by the drain rather than stranded until someone runs
    the CLI by hand - comment_pass itself already retries COMMENT_FAILED
    rows on its own next sweep, and the drain disagreeing with that would
    silently narrow what gets cleared automatically. The FirstCommentLedger
    - not the status - remains the only thing that can ever say "this one is
    truly done": a COMMENT_FAILED row with a ledger entry already (it posted,
    then failed on a LATER call for an unrelated reason, or the ledger write
    and the status write raced) is excluded exactly like a PUBLISHED one
    would be, never double-commented just because its status still reads
    COMMENT_FAILED.

    Returns full state entries, not just the source row (unlike held_rows/
    pending_rows), because the caller needs ``updated_at`` to judge how long
    a row has been eligible - the first-comment drain's delay is measured
    from it.
    """
    out = []
    for key, entry in state.rows.items():
        if entry.get("status") not in FIRST_COMMENT_OWED_STATES:
            continue
        link = (entry.get("first_comment_link") or "").strip()
        if not link:
            continue
        permalink = entry.get("permalink")
        if not permalink:
            continue
        if ledger.already_posted(permalink):
            continue
        out.append((key, entry))
    return out


def delete_row(state, key):
    """Remove a row from OUR queue. Returns the removed entry, or None.

    This deletes a record, never a post. A row that has a post_id refers to
    something that exists on Buffer and possibly on LinkedIn, and nothing here
    can take that back - the caller is responsible for saying so plainly before
    offering the action.
    """
    entry = state.rows.pop(key, None)
    if entry is None:
        return None
    state.save()
    return entry


def delete_rows(state, keys, confirm_live=False):
    """Delete many rows in one call, looping :func:`delete_row`.

    ALL-OR-NOTHING on the live-row guard: if any selected row has a real post
    and ``confirm_live`` is not set, NOTHING is deleted - not even the
    harmless rows in the same batch. The single-row DELETE route's
    confirm_live rule (one live row needs an explicit, informed yes) must not
    become bypassable by hiding a live row inside a larger selection that is
    mostly safe.

    Once past that gate, each row is deleted independently and a failure on
    one key must not stop the rest: the loop reports per-key outcomes rather
    than raising, so a batch of 20 with one bad key still removes the other
    19 and says which one did not go, rather than stopping silently or
    claiming success for the whole batch.

    Returns ``(results, live_without_confirm)``:

    * ``live_without_confirm`` - ``[{key, post_id}, ...]`` for every row that
      blocked the whole batch. Empty when nothing was blocked.
    * ``results`` - ``[{key, status, had_post, post_id, error}, ...]``, one
      entry per unique key, ``status`` one of ``"deleted"``, ``"not_found"``
      or ``"error"``. Empty when the batch was blocked by the guard above -
      a blocked batch has no outcomes to report because nothing ran.

    Duplicate keys in ``keys`` are deduplicated, order preserved; deleting the
    same key twice would mean nothing.
    """
    seen = []
    for k in keys:
        if k not in seen:
            seen.append(k)

    if not confirm_live:
        live = [{"key": k, "post_id": state.get(k).get("post_id")}
                for k in seen if k in state.rows and state.has_post(k)]
        if live:
            return [], live

    results = []
    for k in seen:
        if k not in state.rows:
            results.append({"key": k, "status": "not_found", "had_post": False,
                            "post_id": None,
                            "error": "no such row in the queue"})
            continue
        had_post = state.has_post(k)
        post_id = state.get(k).get("post_id")
        try:
            removed = delete_row(state, k)
        except Exception as exc:
            results.append({"key": k, "status": "error", "had_post": had_post,
                            "post_id": post_id, "error": str(exc)})
            continue
        if removed is None:
            # Raced with something else that deleted it first, between the
            # membership check above and this call.
            results.append({"key": k, "status": "not_found",
                            "had_post": had_post, "post_id": post_id,
                            "error": "no such row in the queue"})
            continue
        results.append({"key": k, "status": "deleted", "had_post": had_post,
                        "post_id": post_id, "error": None})
    return results, []


#: Rows worth asking Buffer about. A row Buffer has already published tells us
#: nothing new on a second look, and a row with no post id has nothing to look
#: up - so neither is ever re-polled.
RECONCILABLE_STATES = (SCHEDULED,)


def reconcile_published(state, channel_id, key=None, session=None, fetch=None,
                        limit=100, platform=None):
    """Ask Buffer what actually happened to rows we still believe are SCHEDULED.

    Buffer publishes on its own timetable. Nothing in this tool notices unless
    something asks, so a post that went out days ago sat in the queue reading
    "created in Buffer, not published yet" until a background loop happened to
    be running. That made the truth depend on a toggle.

    This is the ask. It is cheap on purpose: ONE batched request covers every
    row, and only rows in :data:`RECONCILABLE_STATES` are considered, so the
    cost does not grow as the calendar fills up with finished work.

    Returns a list of ``{key, post_id, status, permalink}`` for rows that moved.
    Rows Buffer does not mention are left exactly as they were - silence from
    the API is not evidence that something did not publish.
    """
    waiting = [(k, v) for k, v in state.rows.items()
               if v.get("status") in RECONCILABLE_STATES and v.get("post_id")]
    if not waiting:
        return []

    platform = (platform or platforms.DEFAULT).lower()

    # CREATE-SUCCESS IS NOT PUBLISH-SUCCESS ON X (Phase 1, live). A post that
    # createPost accepted can still fail at publish time - the picsum run came
    # back HTTP 405 "Media URL not publicly accessible" AFTER a clean create.
    # A reconcile that only asks about `sent` never learns that, and the row
    # sits reading "scheduled" forever while the truth is that it failed.
    #
    # So X's declaration asks about errors too. LinkedIn's query is untouched:
    # adding a status to it would change which posts the production path
    # reconciles.
    statuses = channels.resolve(platform).reconcile_statuses

    fetch = fetch or bc.posts_by_status
    sent = fetch(channel_id, statuses=statuses, limit=limit, key=key,
                 session=session) or {}

    changed = []
    for rkey, entry in waiting:
        node = sent.get(entry.get("post_id"))
        if not node:
            continue

        if (node.get("status") or "").lower() == "error":
            # Buffer tried and the network refused it. FAILED, not published:
            # calling it published would send the comment pass chasing a post
            # that does not exist, and would hide the reason from the operator.
            reason = ((node.get("error") or {}).get("message")
                      if isinstance(node.get("error"), dict)
                      else node.get("error")) or "Buffer reported status=error"
            state.update(rkey, status=FAILED, stage=STAGE_PUBLISH,
                         errors=["publish failed: %s" % reason])
            changed.append({"key": rkey, "post_id": entry.get("post_id"),
                            "status": FAILED, "permalink": None,
                            "error": reason})
            logger.warning("reconciled %s: Buffer FAILED to publish it (%s)",
                           rkey, reason)
            continue

        permalink = (node.get("externalLink") or "").strip() or None
        fields = {"status": PUBLISHED,
                  "published_at": node.get("sentAt") or entry.get("published_at")}
        # Never overwrite a permalink we already hold with a blank one: the
        # link and the status are not written atomically by Buffer, so a post
        # can read `sent` a moment before externalLink appears.
        if permalink:
            fields["permalink"] = permalink
        state.update(rkey, **fields)
        changed.append({"key": rkey, "post_id": entry.get("post_id"),
                        "status": PUBLISHED,
                        "permalink": permalink or entry.get("permalink")})
        logger.info("reconciled %s: Buffer published it at %s (%s)",
                    rkey, node.get("sentAt"), permalink or "no link yet")
    return changed


# ─── pass 1: create the posts ────────────────────────────────────────────────

def _organization_id(channel_id, key=None, session=None, fetch_channel=None):
    """The Buffer organization a channel belongs to, which a video asset is
    uploaded into. ``get_channel`` is cached, so this is usually no request."""
    channel = (fetch_channel or bc.get_channel)(channel_id, key=key,
                                                session=session)
    org = str((channel or {}).get("organizationId") or "").strip()
    if not org:
        raise bc.BufferError("channel %r has no organizationId, so its video "
                             "cannot be uploaded to Buffer" % channel_id)
    return org


def schedule_pass(rows, channel_id, state, rng=None, key=None, session=None,
                  upload=None, generate=None, profile_name=None, now=None,
                  max_new=None, slot_limit=None, platform=None,
                  identity_slug=None, fetch_channel=None,
                  allow_production=False, fetch_boards=None, upload_video=None,
                  upload_asset=None):
    """Validate and create every post that does not already have one.

    A video row (S1a, DEC-113) is hosted on R2 and verified public
    (``upload_video``, default :func:`image_host.upload_video`), then made a
    Buffer asset from that URL (``upload_asset``, default
    :func:`buffer_client.upload_video_from_url`) in the channel's organization
    (read once per pass through ``fetch_channel``, default
    :func:`buffer_client.get_channel`, which is cached), and attached by id.
    The asset id is recorded on the row's state.

    On a ``board_lookup`` channel the boards are read once per pass, after the
    identity gate and before any upload (``fetch_boards``, default
    :func:`buffer_client.channel_boards` with this pass's key). A failed read
    raises :class:`BoardLookupUnavailable` with nothing sent. A row whose board
    no longer resolves is FAILED at stage ``board``, with no upload and no
    createPost.

    ``max_new`` is the number of scheduled-post slots Buffer actually has free.
    Rows beyond it are marked HELD rather than sent, because sending them would
    produce a wall of LimitReachedError - one rejection per row, none of which
    means anything is wrong with the row.

    ``None`` means no budget was supplied and every row is attempted; a
    LimitReachedError still maps to HELD rather than FAILED.
    """
    results = []
    tz = bc.posting_timezone()
    platform = (platform or platforms.DEFAULT).lower()
    # Before anything: a direct channel never reaches Buffer (D-065). The
    # state's platform too, so a direct state file handed in under another
    # name is refused the same way.
    refuse_direct(platform, "schedule a Buffer post")
    refuse_direct((state.platform or "").lower(), "schedule a Buffer post")
    channel = channels.resolve(platform)

    # THE IDENTITY GUARD LIVES HERE, not in the CLI.
    #
    # Phase 3 wired it into tools/run_scheduled_posts.py, which covered the one
    # caller that existed. This is the chokepoint every X schedule must pass
    # through - the CLI, the Phase 5 drain, and anything added later - so no
    # future caller can reach createPost without it. A guard one caller can
    # skip is a guard that will eventually be skipped.
    #
    # Once per CALL, not per row: one request, before anything is created.
    #
    # LinkedIn is deliberately not gated here - see .dev/BACKLOG.md. Its
    # declaration's identity_check is UNGATED, so this branch simply does not
    # run and its schedule path is byte-identical.
    # A channel's own preflight runs first, once per pass: it reads only local
    # files, so a refusal costs no Buffer call and sends nothing.
    if channel.preflight is not None:
        refusal = channel.preflight(profile_name)
        if refusal:
            raise PreflightRefused("refusing to schedule on %s: %s. Nothing was "
                                   "created." % (platform, refusal))

    if channel.identity_check == channels.BUFFER_HANDLE:
        # PRODUCTION GATE, before verify_identity - which itself is a live
        # Buffer call. verify_identity answers "is this the right channel";
        # this answers "did the caller declare authorization to touch a
        # declared-production identity" (docs/ARCHITECTURE.md §9). Both must
        # run; this one runs first so a declared-production identity never
        # reaches Buffer at all, not even for the identity check itself.
        pm.check_declared_production(
            identity_slug, "schedule a Buffer post on %s" % platform,
            allow_production=allow_production)

        ok, detail = verify_identity(platform, identity_slug,
                                     channel_id=channel_id, key=key,
                                     session=session,
                                     fetch_channel=fetch_channel)
        if not ok:
            raise IdentityRefused(
                "refusing to schedule on %s: %s. Nothing was created."
                % (platform, detail))
        logger.info("identity confirmed on %s: channel posts as %s",
                    platform, detail)

    # A channel that names its board per row resolves it against the boards
    # as they are NOW: a board renamed or deleted since the row was queued
    # must not get a pin. Read once per pass, after the identity gate (the
    # board list of a channel we would refuse is not worth a request), and
    # before any upload. A failed read sends nothing: falling through to
    # sending would be a pin with no board, or on the wrong one.
    boards = None
    if channel.board_lookup:
        try:
            boards = (fetch_boards or bc.channel_boards)(
                channel_id, key=key, session=session)
        except Exception as exc:
            raise BoardLookupUnavailable(
                "refusing to schedule on %s: its boards could not be read "
                "(%s). Nothing was created." % (channel.label, exc)) from exc

    created = 0
    held = 0
    organization_id = None
    for row in rows:
        rkey = effective_row_key(row, state, platform)
        entry = state.get(rkey)
        result = {"key": rkey, "row": row, "status": entry.get("status")}

        # THE GUARD THAT MATTERS: a row with a post never gets another one.
        if state.has_post(rkey):
            result["status"] = entry.get("status")
            result["post_id"] = entry.get("post_id")
            result["permalink"] = entry.get("permalink")
            result["note"] = "already has a post - not re-created"
            results.append(result)
            continue

        problems = validate_row(row, now=now, tz=tz, platform=platform)
        if problems:
            state.update(rkey, status=FAILED, stage="validate", errors=problems,
                         text=row_preview(row))
            result.update(status=FAILED, stage="validate", errors=problems)
            results.append(result)
            continue

        # Resolved before the slot check: a row whose board is gone is not
        # waiting for a slot, it can never go out as written.
        board_service_id = None
        if channel.board_lookup:
            try:
                board_service_id = bc.resolve_board(boards, row_board(row))
            except bc.BoardLookupError as exc:
                errors = [str(exc)]
                state.update(rkey, status=FAILED, stage=STAGE_BOARD,
                             errors=errors, text=row_preview(row))
                result.update(status=FAILED, stage=STAGE_BOARD, errors=errors)
                results.append(result)
                logger.error("row %s failed at %s: %s", rkey, STAGE_BOARD, exc)
                continue

        if max_new is not None and created >= max_new:
            # Validated and fine - there is simply no room. Held, not failed.
            held += 1
            # The number quoted must be the PLAN LIMIT, not the free count.
            # "Buffer allows 2 scheduled posts" when the cap is 10 and 2 happen
            # to be free reads as a much smaller plan than the operator has.
            ahead = held - 1
            if slot_limit:
                note = ("waiting for a slot - Buffer allows %d scheduled posts "
                        "at once; %d ahead of this one" % (slot_limit, ahead))
            else:
                note = ("waiting for a slot - %d ahead of this one" % ahead)
            state.update(rkey, status=HELD, row=dict(row),
                         text=row_preview(row), hold_reason=note, errors=[])
            result.update(status=HELD, note=note)
            results.append(result)
            continue

        in_flight = False
        video_asset_id = None
        try:
            text = (row.get("post_text") or "").strip()
            if not text:
                text = (generate or generate_text)(
                    (row.get("topic") or "").strip(), profile_name=profile_name)
            # On X the link rides in the body; on LinkedIn it stays out and
            # the browser pass comments it. Same row, different placement.
            body = compose_for_platform(text, row.get("tags"),
                                        row_link(row), platform)

            # The last check before anything leaves this machine: the body as
            # it will actually be sent, generated text included. Over the
            # channel's limit is FAILED at validate, never trimmed, and no
            # image is uploaded for a post that cannot be created.
            too_long = text_limit_problem(body, platform)
            if too_long:
                state.update(rkey, status=FAILED, stage="validate",
                             errors=[too_long], text=row_preview(row))
                result.update(status=FAILED, stage="validate",
                              errors=[too_long])
                results.append(result)
                continue

            # Built before the upload: a builder that refuses the row (a
            # blank board) costs nothing and leaves nothing hosted.
            extras = channel_post_extras(channel, row, board_service_id)

            image_url = None
            image = row_image_path(row)
            if image:
                image_url = (upload or image_host.upload_image)(image)
            video = (str(row.get(channel.video_column) or "").strip()
                     if channel.video_column else "")
            if video:
                video_url = (upload_video or image_host.upload_video)(
                    video, channel.video_max_bytes)
                if organization_id is None:
                    organization_id = _organization_id(
                        channel_id, key=key, session=session,
                        fetch_channel=fetch_channel)
                video_asset_id = (upload_asset or bc.upload_video_from_url)(
                    video_url, organization_id, key=key, session=session)
                extras["video_asset_id"] = video_asset_id

            when = bc.due_at(row.get("date"), row.get("time_window"),
                             rng=rng, tz=tz, now=now)
            # Everything above this line is local. From here until create_post
            # returns, a failure cannot tell us whether Buffer committed.
            in_flight = True
            post = bc.create_post(channel_id, body, image_url, when,
                                  key=key, session=session, **extras)
            in_flight = False
        except bc.BufferAtCapacity as exc:
            # Buffer said it is full. The row is correct; it waits.
            held += 1
            note = "waiting for a slot - %s" % exc
            state.update(rkey, status=HELD, row=dict(row),
                         text=row_preview(row), hold_reason=note, errors=[])
            result.update(status=HELD, note=note)
            results.append(result)
            continue
        except Exception as exc:
            # Three different failures that must NOT read alike:
            #
            #   prepare            - nothing left this machine. Retry freely.
            #   createPost         - Buffer answered and refused. Nothing
            #                        exists; it says so itself.
            #   createPost_unknown - the request was in flight. A post may
            #                        exist. Retrying blind can publish twice,
            #                        and nothing can unpublish the second one.
            #
            # The old code called the third one "prepare", which reads as
            # "nothing was sent" - the most dangerous thing it could say.
            errors = [str(exc)]
            if isinstance(exc, bc.BufferRejected):
                stage = STAGE_CREATE_REFUSED
            elif in_flight:
                stage = STAGE_CREATE_UNKNOWN
                errors.append(UNKNOWN_POST_WARNING)
            else:
                stage = STAGE_PREPARE
            asset = {"video_asset_id": video_asset_id} if video_asset_id else {}
            state.update(rkey, status=FAILED, stage=stage, errors=errors,
                         text=row_preview(row), **asset)
            result.update(status=FAILED, stage=stage, errors=errors)
            results.append(result)
            logger.error("row %s failed at %s: %s", rkey, stage, exc)
            continue

        created += 1
        asset = {"video_asset_id": video_asset_id} if video_asset_id else {}
        state.update(rkey, status=SCHEDULED, hold_reason=None,
                     post_id=post.get("id"),
                     due_at=post.get("dueAt") or when, image_url=image_url,
                     text=body, first_comment_link=row_link(row), errors=[],
                     **asset)
        result.update(status=SCHEDULED, post_id=post.get("id"),
                      due_at=post.get("dueAt") or when, image_url=image_url)
        results.append(result)
        logger.info("row %s scheduled: post %s due %s", rkey, post.get("id"),
                    post.get("dueAt") or when)
    return results


# ─── pass 2: comment the ones that have published ────────────────────────────

def comment_pass(state, key=None, session=None, poster=None, ledger=None,
                 profile_name=None, expect_slug=None, wait=False,
                 wait_timeout=1800, platform=platforms.DEFAULT,
                 allow_production=False):
    """Sweep for published posts and add their first comments.

    Non-blocking by default: a row whose post has not published yet is left
    alone for the next sweep. ``wait=True`` blocks for a row that is due
    imminently, which is what an end-to-end test wants and a timer does not.
    """
    results = []
    pending = [(k, e) for k, e in state.rows.items()
               if e.get("status") in (SCHEDULED, PUBLISHED, COMMENT_FAILED)]
    if not pending:
        return results

    identity_checked = False
    for rkey, entry in pending:
        out = {"key": rkey, "post_id": entry.get("post_id"),
               "permalink": entry.get("permalink")}
        link = (entry.get("first_comment_link") or "").strip()

        permalink = entry.get("permalink")
        if not permalink:
            try:
                if wait:
                    permalink = bc.wait_for_publish(entry["post_id"], key=key,
                                                    session=session,
                                                    timeout=wait_timeout)
                else:
                    post = bc.get_post(entry["post_id"], key=key, session=session)
                    if post.get("status") != "sent":
                        out.update(status=entry.get("status"),
                                   note="not published yet (%s)" % post.get("status"))
                        results.append(out)
                        continue
                    permalink = (post.get("externalLink") or "").strip()
                    if not permalink:
                        out.update(status=entry.get("status"),
                                   note="sent but no externalLink yet")
                        results.append(out)
                        continue
            except bc.BufferError as exc:
                state.update(rkey, stage="poll", errors=[str(exc)])
                out.update(status=entry.get("status"), note=str(exc))
                results.append(out)
                continue
            state.update(rkey, status=PUBLISHED, permalink=permalink)
            out["permalink"] = permalink

        if not link:
            state.update(rkey, status=COMMENTED, comment="skipped - no link")
            out.update(status=COMMENTED, note="published; no first_comment_link")
            results.append(out)
            continue

        # The post is LIVE from here on. Nothing below may re-publish.
        if poster is None:
            from .comment_poster import LinkedInCommentPoster
            poster = LinkedInCommentPoster(profile_name=profile_name,
                                            allow_production=allow_production)
            poster.setup_driver()
            if not poster.login():
                out.update(status=COMMENT_FAILED, note="could not log in")
                state.update(rkey, status=COMMENT_FAILED,
                             errors=["could not log in to comment"])
                results.append(out)
                continue

        if not identity_checked:
            ok, detail = verify_identity(platform, expect_slug,
                                         poster=poster)
            if not ok:
                logger.error("IDENTITY GUARD: %s", detail)
                for k2, _ in pending:
                    state.update(k2, status=COMMENT_FAILED,
                                 errors=["identity guard: %s" % detail])
                out.update(status=COMMENT_FAILED, note="identity guard: %s" % detail)
                results.append(out)
                return results
            identity_checked = True
            logger.info("identity confirmed: %s", detail)

        ledger = ledger if ledger is not None else fc.FirstCommentLedger(
            profile_name=profile_name)
        res = fc.post_first_comment(permalink, link, poster=poster,
                                    ledger=ledger)
        if res["status"] in (fc.POSTED, fc.ALREADY, fc.SKIPPED):
            state.update(rkey, status=COMMENTED, comment=res["status"], errors=[])
            out.update(status=COMMENTED, note=res["status"])
        else:
            # The post stays live. This is a manual fixup, never a re-post.
            state.update(rkey, status=COMMENT_FAILED, errors=[res.get("error")])
            out.update(status=COMMENT_FAILED, note=res.get("error"))
        results.append(out)
    return results


# ─── reporting ───────────────────────────────────────────────────────────────

def summarize(schedule_results, comment_results, invalid=None):
    """A human-readable account of what happened to every row."""
    lines = []
    by_key = {r["key"]: r for r in (schedule_results or [])}
    for r in comment_results or []:
        by_key.setdefault(r["key"], {}).update(r)

    lines.append("=" * 72)
    lines.append("RUN SUMMARY")
    lines.append("=" * 72)
    counts = {}
    for key, r in by_key.items():
        status = r.get("status") or PENDING
        counts[status] = counts.get(status, 0) + 1
        row = r.get("row") or {}
        label = (row.get("post_text") or row.get("topic") or "")[:44]
        lines.append("")
        lines.append("row %s  [%s]  %s" % (key, status.upper(), label))
        if r.get("post_id"):
            lines.append("    buffer post : %s  due %s"
                         % (r["post_id"], r.get("due_at", "?")))
        if r.get("permalink"):
            lines.append("    published   : %s" % r["permalink"])
        if r.get("image_url"):
            lines.append("    image       : %s" % r["image_url"])
        if r.get("note"):
            lines.append("    note        : %s" % r["note"])
        for err in r.get("errors") or []:
            lines.append("    ERROR       : %s" % err)
        if status == COMMENT_FAILED:
            lines.append("    ACTION      : the post is LIVE. Add the comment by "
                         "hand; do NOT re-run the post.")
        if status == FAILED:
            lines.append("    ACTION      : nothing was published. Fix the row "
                         "and re-run.")

    for row, problems in (invalid or []):
        lines.append("")
        lines.append("row (invalid)  %s" % (row.get("post_text")
                                            or row.get("topic") or "")[:44])
        for p in problems:
            lines.append("    INVALID     : %s" % p)

    lines.append("")
    lines.append("-" * 72)
    lines.append("totals: " + ", ".join("%s=%d" % kv for kv in sorted(counts.items()))
                 or "nothing to do")
    if invalid:
        lines.append("invalid rows skipped: %d" % len(invalid))
    return "\n".join(lines)
