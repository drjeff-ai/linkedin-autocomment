"""Central per-profile, per-platform post lifecycle store.

Every scraped post lives in one place — ``data/<profile>/posts_db.json`` for
LinkedIn, ``data/<profile>/<platform>/posts_db.json`` for anything else — with an
explicit status in its lifecycle instead of being scattered across ``ai_posts_*``,
``comments_*``, ``ready_*`` and ``posting_progress.json``.

**Platforms are separate stores, not a column.** One profile can hold several
independent stores; they share this class and share nothing else. ``platform``
defaults to ``LINKEDIN`` everywhere, so LinkedIn's file, its path and its
behaviour are exactly what they were before platforms existed — no migration, no
move. The isolation is the path: two platforms are two files, so a write to one
cannot corrupt the other.

Lifecycle:

    NEW ──generate──▶ GENERATED ──post──▶ COMMENTED
     │                    │
     └────reject──────────┴──────▶ TRASH (ad | job_card | low_quality | no_url | manual)
                                      └──restore──▶ NEW / GENERATED

``posting_progress.json`` stays the authoritative ledger of what was actually
posted; this store *reconciles* COMMENTED from it (``sync_with_progress``) rather
than keeping a competing record, so the two can never diverge.

Identity/dedup uses the same rule as the dashboard's ``_dedupe_key`` (URL, else a
hash of author + first 100 chars of text), implemented here as ``post_key`` and
delegated to from the dashboard so dedup stays identical everywhere.
"""

import os
import json
import hashlib
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from .comment_fields import normalize_comment_fields

logger = logging.getLogger(__name__)

# ─── Status constants ─────────────────────────────────────────────────────────

NEW = "NEW"
GENERATED = "GENERATED"
COMMENTED = "COMMENTED"
TRASH = "TRASH"
# The post is GONE from LinkedIn - deleted, taken down, or made private. A
# TERMINAL state, and deliberately not TRASH: trash means "we judged this not
# worth commenting on", and its auto reasons are restorable so a re-scrape can
# let the post back in. Neither is true here. There is nothing to reconsider
# and nothing to re-scrape; the post does not exist.
#
# Also not FAILED: nothing failed. The tool did exactly the right thing and the
# post was not there. Counting it as a failure buries real failures in noise
# and makes a clean run look broken.
UNAVAILABLE = "UNAVAILABLE"

STATUSES = (NEW, GENERATED, COMMENTED, TRASH, UNAVAILABLE)

# ─── Platforms ────────────────────────────────────────────────────────────────

# LinkedIn is the default everywhere a platform is accepted, so every existing
# caller keeps the store it has always had. A new platform is a new value here
# plus its own subdirectory — nothing in the record schema changes, because a
# platform is a separate store rather than a field on a shared one. The ids
# themselves come from platforms.py, the one place any platform is spelled.
from .platforms import LINKEDIN, X  # noqa: E402, F401  (X: re-exported, post_store.X)

# Trash reasons.
REASON_AD = "ad"
REASON_JOB = "job_card"
REASON_LOW_QUALITY = "low_quality"
# A post with no URL can't be commented on or posted (nothing to link to), so it
# is not actionable and is trashed rather than left stuck in NEW forever. Unlike
# ``manual``, this is a computed/auto reason: if a later scrape produces a URL for
# the same post it can re-enter the pipeline.
REASON_NO_URL = "no_url"
# The comment generator's evaluator looked at this post and said "skip" (or a
# cheap pre-filter rejected it as spam/hashtag-stuffed). Without a terminal state
# such a post stays NEW forever and is re-sent to the LLM — and re-billed — on
# every run. Auto, so it is restorable and a re-scrape can let it back in.
REASON_EVALUATOR_REJECTED = "evaluator_rejected"
REASON_MANUAL = "manual"
# A GENERATED draft older than the scheduler's ``draft_max_age_days``, trashed
# before a scheduled post selects drafts (S1). Not an auto reason: like
# ``manual``, a re-scrape never puts it back; ``restore()`` returns it to
# GENERATED with its draft.
REASON_STALE = "stale"
# D-066 reasons. ``self_intro``: a self-introduction or milestone post (Q1.3).
# ``too_old``: the card said it was older than the finder's age limit (Q1.5).
# ``evaluator_error``: the strict evaluator failed (API or JSON), so the post was
# skipped, never engaged (Q1.7). ``generation_failed``: no draft passed the
# validators in 3 tries; the last attempt is kept in ``comment_meta`` (Q2.3).
REASON_SELF_INTRO = "self_intro"
REASON_TOO_OLD = "too_old"
REASON_EVALUATOR_ERROR = "evaluator_error"
REASON_GENERATION_FAILED = "generation_failed"
# Computed reasons. A TRASH record whose reason is in here adopts the freshly
# computed status on a re-scrape; any other reason (``manual``, ``stale``) is
# sticky. See ``_is_sticky_trash``.
AUTO_REASONS = (REASON_AD, REASON_JOB, REASON_LOW_QUALITY, REASON_NO_URL,
                REASON_EVALUATOR_REJECTED, REASON_SELF_INTRO, REASON_TOO_OLD,
                REASON_EVALUATOR_ERROR, REASON_GENERATION_FAILED)
# Computed, but sticky all the same (D-066 Q1.4): a post filtered as a job post,
# an ad or a self-intro never returns to NEW on a re-scrape, whatever the new
# scrape computes. restore() still brings one back by hand.
STICKY_FILTER_REASONS = (REASON_JOB, REASON_AD, REASON_SELF_INTRO)

# Optional fields the finder carries for the strict evaluator (D-066 Q1.6).
# Old records simply lack them and are read as missing.
EVALUATOR_FIELDS = ("likes", "comments", "author_headline", "posted_age_hours",
                    "posted_at")

# Rank used so re-scrape / migration never downgrade a post we've acted on. A
# higher rank "wins". Manual trash is handled separately (it is sticky).
_RANK = {TRASH: 0, NEW: 1, GENERATED: 2, COMMENTED: 3, UNAVAILABLE: 4}

# 2 adds ``reviewed_at`` — when the user last approved a GENERATED draft in the
# Review Comments step. Records written by v1 lack the field; ``_load`` backfills
# it to None so every reader can use plain ``rec["reviewed_at"]`` semantics.
SCHEMA_VERSION = 2


# ─── Approval (E0, DEC-060) ──────────────────────────────────────────────────
#
# An approval is two fields on a GENERATED record: ``reviewed_at`` (when a human
# approved it) and ``approved_hash`` (sha256 of the exact text approved). The
# hash is what makes an approval belong to one text: an edit after approval no
# longer matches, so the record is unapproved until approved again. A record
# with ``reviewed_at`` and no hash (written before E0) is NOT approved.
#
# Every engagement post path calls ``approval_refusal`` / ``is_approved`` at the
# last step before posting and posts nothing that fails it.

REFUSE_WRONG_STATUS = "wrong_status"
REFUSE_NOT_REVIEWED = "not_reviewed"
REFUSE_NO_HASH = "no_approved_hash"
REFUSE_EDITED = "edited_after_approval"
REFUSE_NO_RECORD = "no_record"
REFUSE_TEXT_DIFFERS = "text_differs_from_approved"


def text_hash(text) -> str:
    """sha256 hex of ``text`` exactly as stored (UTF-8). ``None`` hashes as ""."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def approval_refusal(record: Optional[Dict]) -> Optional[str]:
    """Why ``record`` may not be posted, or ``None`` when it is approved.

    Approved means: ``status == GENERATED``, ``reviewed_at`` set, and
    ``approved_hash`` equal to the hash of the current ``comment``.
    """
    if not record:
        return REFUSE_NO_RECORD
    if record.get("status") != GENERATED:
        return REFUSE_WRONG_STATUS
    if not record.get("reviewed_at"):
        return REFUSE_NOT_REVIEWED
    stored = record.get("approved_hash")
    if not stored:
        return REFUSE_NO_HASH
    if stored != text_hash(record.get("comment")):
        return REFUSE_EDITED
    return None


def is_approved(record: Optional[Dict]) -> bool:
    """The one shared approval check. True only for an approved GENERATED record."""
    return approval_refusal(record) is None


def split_approved(records) -> tuple:
    """``(approved, refused)`` where ``refused`` is ``[(record, reason), ...]``."""
    approved, refused = [], []
    for rec in records:
        reason = approval_refusal(rec)
        if reason is None:
            approved.append(rec)
        else:
            refused.append((rec, reason))
    return approved, refused


def not_approved_message(n_refused: int, posted: int = 0) -> str:
    """The run line every post path prints when the gate refused records."""
    return "%d posted: %d not approved" % (posted, n_refused)


# ─── Identity ─────────────────────────────────────────────────────────────────

def post_key(item: Dict) -> str:
    """Stable identity for a post/comment dict — its URL, else a content hash.

    Matches the dashboard's historical ``_dedupe_key`` exactly (via
    ``normalize_comment_fields``) so dedup is identical across the store and the
    file-merge helpers.
    """
    norm = normalize_comment_fields(item or {})
    url = (norm["url"] or "").strip()
    if url:
        return url
    text = (item.get("text") or norm["post_text"] or norm["comment"] or "")[:100]
    digest = hashlib.md5(f"{norm['author']}:{text}".encode("utf-8")).hexdigest()
    return f"hash:{digest}"


def _now() -> str:
    return datetime.now().isoformat()


def _parse_local_iso(value) -> Optional[datetime]:
    """Parse a timestamp ``_now()`` wrote (naive local ISO). An aware value is
    converted to naive local time; anything unparseable is ``None``."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _read_json(path):
    """Read a JSON file, returning None (and logging) on any error."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        logger.debug("post_store: could not read %s", path, exc_info=True)
        return None


# ─── Store ────────────────────────────────────────────────────────────────────

class PostStore:
    """Load/mutate/save a profile's ``posts_db.json`` lifecycle store.

    Cheap to construct; reads the file once. Mutations are in-memory until
    ``save()``. The transition helpers (``upsert_scraped``/``mark_generated``/
    ``reject``/``restore``) save by default so callers in separate processes
    (finder, generator) don't have to remember to.
    """

    def __init__(self, profile_name: str = None, path: str = None,
                 platform: str = LINKEDIN):
        self.profile_name = profile_name
        self.platform = platform or LINKEDIN
        self.path = path or self._default_path(profile_name, self.platform)
        self.data = self._load()

    # ── persistence ──────────────────────────────────────────────────────────

    @staticmethod
    def _default_path(profile_name: str = None, platform: str = LINKEDIN) -> str:
        """Where this ``(profile, platform)`` store lives on disk.

        LinkedIn keeps ``data/<profile>/posts_db.json`` unchanged — the working
        side does not move, so there is nothing to migrate. Every other platform
        gets ``data/<profile>/<platform>/posts_db.json`` via the ``subdir``
        argument ``get_data_dir`` already supported.
        """
        # Imported lazily so post_store stays importable without a configured
        # profile manager (e.g. in unit tests that pass an explicit path).
        from . import profile_manager as pm
        subdir = None if (platform or LINKEDIN) == LINKEDIN else platform
        return os.path.join(pm.get_data_dir(profile_name, subdir), "posts_db.json")

    def _empty(self) -> Dict:
        return {"version": SCHEMA_VERSION, "updated_at": _now(), "posts": {}}

    def _load(self) -> Dict:
        if not os.path.exists(self.path):
            return self._empty()
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("posts"), dict):
                raise ValueError("posts_db.json is not a valid store object")
            data.setdefault("version", SCHEMA_VERSION)
            # Forward-migrate v1 records: give every record the fields added by
            # later schema versions so readers never have to branch on version.
            for rec in data["posts"].values():
                rec.setdefault("reviewed_at", None)
            data["version"] = SCHEMA_VERSION
            return data
        except (OSError, json.JSONDecodeError, ValueError) as e:
            logger.warning("posts_db.json unreadable (%s); starting a fresh store", e)
            return self._empty()

    def save(self):
        """Atomically write the store (temp file + replace)."""
        self.data["updated_at"] = _now()
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    # ── helpers ──────────────────────────────────────────────────────────────

    @property
    def posts(self) -> Dict[str, Dict]:
        """The ``key -> record`` map of every post in the store."""
        return self.data["posts"]

    def get(self, key: str) -> Optional[Dict]:
        """Return the record for ``key``, or None if it isn't in the store."""
        return self.posts.get(key)

    @staticmethod
    def _record_from_post(post: Dict) -> Dict:
        """Project a finder/generator post dict onto the store's record fields."""
        norm = normalize_comment_fields(post)
        return {
            "url": norm["url"],
            "author": post.get("author_name") or norm["author"],
            "text": post.get("text") or norm["post_text"] or "",
            "category": post.get("post_type") or norm["category"] or "",
            "relevance_score": post.get("relevance_score", 0) or 0,
            **{f: post[f] for f in EVALUATOR_FIELDS if post.get(f) is not None},
        }

    @staticmethod
    def _is_sticky_trash(rec: Dict) -> bool:
        """TRASH that a re-scrape must not undo: a decision, not a computation.

        ``manual`` (the user rejected it) and ``stale`` (an expired draft) are
        sticky; the computed ``AUTO_REASONS`` are not. A TRASH record with no
        reason at all predates reasons and stays non-sticky, as before S1.
        """
        reason = rec.get("trash_reason")
        return (rec.get("status") == TRASH and reason is not None
                and (reason in STICKY_FILTER_REASONS or reason not in AUTO_REASONS))

    # ── transitions ──────────────────────────────────────────────────────────

    def upsert_scraped(self, post: Dict, status: str = NEW,
                       reason: str = None, save: bool = False) -> str:
        """Insert or refresh a scraped post.

        ``status`` is the computed landing state (NEW for a quality post, TRASH
        with ``reason`` for ad/job/low-quality). Existing records are protected:
        COMMENTED/GENERATED are never downgraded by a re-scrape, and a manual
        TRASH (user reject) is never resurrected. NEW / auto-TRASH records get
        their text/score refreshed and their status set to the new computation.
        Returns the post key.
        """
        key = post_key(post)
        fields = self._record_from_post(post)
        existing = self.posts.get(key)

        if existing is not None:
            # Refresh content either way (text/score can improve between scrapes).
            existing.update(fields)
            existing["key"] = key
            # Protect acted-on / user-decided records from a re-scrape.
            # UNAVAILABLE is in here because it is TERMINAL: the post is gone,
            # so a stale scrape file mentioning it must not put it back in the
            # queue to be tried (and to burn the navigation timeout) again.
            if existing.get("status") in (COMMENTED, GENERATED, UNAVAILABLE) \
                    or self._is_sticky_trash(existing):
                if save:
                    self.save()
                return key
            # Otherwise (NEW or auto-TRASH) adopt the freshly computed status.
            existing["status"] = status
            existing["trash_reason"] = reason if status == TRASH else None
            existing["updated_at"] = _now()
            if save:
                self.save()
            return key

        rec = {
            "key": key,
            **fields,
            "status": status,
            "trash_reason": reason if status == TRASH else None,
            "comment": None,
            "comment_meta": None,
            "scraped_at": _now(),
            "generated_at": None,
            "commented_at": None,
            "reviewed_at": None,
            "updated_at": _now(),
        }
        self.posts[key] = rec
        if save:
            self.save()
        return key

    def mark_generated(self, key_or_url: str, comment: str,
                       meta: Dict = None, save: bool = False) -> bool:
        """Attach a draft comment and move NEW → GENERATED.

        No-op (returns False) for an already-COMMENTED post. If the post isn't in
        the store yet it's created as GENERATED (defensive — the generator should
        have scraped it first, but a stray input file shouldn't lose data).
        """
        rec = self._resolve(key_or_url)
        if rec is None:
            # Create a minimal GENERATED record keyed by URL.
            key = post_key({"url": key_or_url})
            rec = {
                "key": key, "url": key_or_url if "://" in str(key_or_url) else "",
                "author": "", "text": "", "category": "", "relevance_score": 0,
                "status": NEW, "trash_reason": None, "comment": None,
                "comment_meta": None, "scraped_at": _now(), "generated_at": None,
                "commented_at": None, "reviewed_at": None, "updated_at": _now(),
            }
            self.posts[key] = rec

        if rec.get("status") == COMMENTED:
            return False

        rec["status"] = GENERATED
        rec["trash_reason"] = None
        rec["comment"] = comment
        rec["comment_meta"] = meta or {}
        rec["generated_at"] = _now()
        # A freshly-generated draft has not been reviewed, even if an older draft
        # for the same post had been — otherwise a regenerated comment would skip
        # the Review step silently.
        rec["reviewed_at"] = None
        rec["approved_hash"] = None
        rec["updated_at"] = _now()
        if save:
            self.save()
        return True

    def mark_unavailable(self, key_or_url: str, reason: str = None,
                         save: bool = False) -> bool:
        """The post is gone from LinkedIn. Terminal.

        Never applied over COMMENTED: that we commented is history, and it
        stays true after the post comes down. Everything else moves, including
        TRASH - a removed post is removed whatever we previously thought of it.
        """
        rec = self._resolve(key_or_url)
        if rec is None:
            return False
        if rec.get("status") == COMMENTED:
            return False
        rec["status"] = UNAVAILABLE
        rec["unavailable_reason"] = reason or "post not reachable"
        rec["unavailable_at"] = _now()
        rec["updated_at"] = _now()
        if save:
            self.save()
        return True

    def reject_by_evaluator(self, key_or_url: str, save: bool = False,
                            reason: str = REASON_EVALUATOR_REJECTED,
                            skip_reason: str = None) -> bool:
        """Move a NEW post → TRASH(evaluator_rejected) after the generator skips it.

        Only records still in NEW are touched, so a post that raced to
        GENERATED/COMMENTED, or one the user manually trashed, is never affected.
        ``reason`` is ``evaluator_error`` when the evaluator itself failed, and
        ``skip_reason`` is the evaluator's own one (D-066 Q1.7), kept on the
        record. Returns True when a record actually moved.
        """
        rec = self._resolve(key_or_url)
        if rec is None or rec.get("status") != NEW:
            return False
        rec["status"] = TRASH
        rec["trash_reason"] = reason
        if skip_reason is not None:
            rec["skip_reason"] = skip_reason
        rec["updated_at"] = _now()
        if save:
            self.save()
        return True

    def mark_generation_failed(self, key_or_url: str, last_attempt: Dict = None,
                               save: bool = False) -> bool:
        """NEW → TRASH(generation_failed), keeping the last attempt (D-066 Q2.3).

        No draft is stored as ``comment``: a failed attempt is never a draft.
        Only a NEW record moves. Returns True when it did.
        """
        rec = self._resolve(key_or_url)
        if rec is None or rec.get("status") != NEW:
            return False
        rec["status"] = TRASH
        rec["trash_reason"] = REASON_GENERATION_FAILED
        rec["comment_meta"] = {"last_attempt": last_attempt or {}}
        rec["updated_at"] = _now()
        if save:
            self.save()
        return True

    def save_edit(self, key_or_url: str, comment: str = None,
                  save: bool = False) -> bool:
        """Store the user's edited text on a GENERATED draft. Approves nothing.

        An edit that changes the text clears any approval (``reviewed_at`` and
        ``approved_hash``), so the record goes back to the review queue. An
        unchanged or empty text leaves the record as it was. Returns True when
        the text changed.
        """
        rec = self._resolve(key_or_url)
        if rec is None or rec.get("status") != GENERATED:
            return False
        if comment is None or not comment.strip() or comment == rec.get("comment"):
            return False
        rec["comment"] = comment
        rec["reviewed_at"] = None
        rec["approved_hash"] = None
        rec["updated_at"] = _now()
        if save:
            self.save()
        return True

    def approve(self, key_or_url: str, comment: str = None,
                save: bool = False) -> bool:
        """Approve one GENERATED draft: the exact text, by hash.

        ``comment``, when given and non-empty, is the text the user approved and
        replaces the stored draft first, so what is approved is what they saw.
        Stores ``reviewed_at`` and ``approved_hash`` = sha256 of the text. Only
        GENERATED records are touched. Returns True when a record was approved.
        """
        rec = self._resolve(key_or_url)
        if rec is None or rec.get("status") != GENERATED:
            return False
        if comment is not None and comment.strip():
            rec["comment"] = comment
        if not (rec.get("comment") or "").strip():
            return False
        rec["reviewed_at"] = _now()
        rec["approved_hash"] = text_hash(rec.get("comment"))
        rec["updated_at"] = _now()
        if save:
            self.save()
        return True

    def unapproved_reviewed_count(self) -> int:
        """GENERATED records with ``reviewed_at`` but no valid approval.

        The pre-E0 records: stamped by the old Save-all, never hashed. They are
        not approved and are back in the review queue.
        """
        return sum(1 for r in self.posts.values()
                   if r.get("status") == GENERATED and r.get("reviewed_at")
                   and not is_approved(r))

    def reject(self, key_or_url: str, save: bool = False) -> bool:
        """Move any post → TRASH(manual). Keeps the draft so it can be restored."""
        rec = self._resolve(key_or_url)
        if rec is None:
            return False
        rec["status"] = TRASH
        rec["trash_reason"] = REASON_MANUAL
        rec["updated_at"] = _now()
        if save:
            self.save()
        return True

    def restore(self, key_or_url: str, save: bool = False) -> bool:
        """Move a TRASH post back to GENERATED (if it has a draft) else NEW.

        A restored ``stale`` draft gets a fresh ``generated_at``: restoring it
        is the user saying it is still worth posting, and with its old
        timestamp the next scheduled post would expire it again at once.
        """
        rec = self._resolve(key_or_url)
        if rec is None or rec.get("status") != TRASH:
            return False
        was_stale = rec.get("trash_reason") == REASON_STALE
        rec["status"] = GENERATED if rec.get("comment") else NEW
        rec["trash_reason"] = None
        rec["updated_at"] = _now()
        if was_stale and rec["status"] == GENERATED:
            rec["generated_at"] = rec["updated_at"]
        if save:
            self.save()
        return True

    def expire_stale_generated(self, max_age_days, now: datetime = None,
                               save: bool = False) -> int:
        """Move GENERATED drafts older than ``max_age_days`` → TRASH(stale).

        Age is measured from ``generated_at``, or ``updated_at`` when that is
        missing; a record with neither, or with one that does not parse, is
        left alone. The draft is kept, so ``restore()`` brings it back.
        ``max_age_days`` of 0 (or less) expires nothing. ``now`` is a naive
        local datetime, matching the naive local ISO strings ``_now()`` writes.
        Returns the count moved.
        """
        if not max_age_days or max_age_days <= 0:
            return 0
        now = now or datetime.now()
        cutoff = now - timedelta(days=max_age_days)
        changed = 0
        for rec in self.posts.values():
            if rec.get("status") != GENERATED:
                continue
            stamp = _parse_local_iso(rec.get("generated_at") or rec.get("updated_at"))
            if stamp is None or stamp >= cutoff:
                continue
            rec["status"] = TRASH
            rec["trash_reason"] = REASON_STALE
            rec["updated_at"] = _now()
            changed += 1
        if changed and save:
            self.save()
        return changed

    def trash_urlless_new(self, save: bool = False) -> int:
        """Move NEW posts that have no URL → TRASH(no_url). Returns the count moved.

        A post with no URL can't be commented on or posted (there is nothing to
        link to), so it is not actionable and doesn't belong in NEW. Only records
        currently in NEW are touched, so a post that reached COMMENTED/GENERATED
        (or was manually trashed) is never affected. Idempotent: a post the user
        restores that still has no URL is simply re-trashed on the next call.
        """
        changed = 0
        for rec in self.posts.values():
            if rec.get("status") == NEW and not (rec.get("url") or "").strip():
                rec["status"] = TRASH
                rec["trash_reason"] = REASON_NO_URL
                rec["updated_at"] = _now()
                changed += 1
        if changed and save:
            self.save()
        return changed

    def recover_or_demote_generated(self, drafts: Dict[str, Dict],
                                    save: bool = False):
        """Repair GENERATED records whose draft comment went missing.

        A GENERATED post must carry its draft (that's what the Generated tab
        renders). If a record is GENERATED but its ``comment`` is empty, its
        status and draft got separated. For each such record: if ``drafts`` (a
        ``url -> normalized-comment`` map from the comment files) has its draft,
        re-attach it (stay GENERATED); otherwise demote it to NEW so it will be
        regenerated. Returns ``(recovered, demoted)`` counts.
        """
        recovered = demoted = 0
        for rec in self.posts.values():
            if rec.get("status") != GENERATED or (rec.get("comment") or "").strip():
                continue
            url = (rec.get("url") or "").strip()
            norm = drafts.get(url) if url else None
            if norm:
                rec["comment"] = norm["comment"]
                rec["comment_meta"] = {
                    "style": norm["style"], "approach": norm["approach"],
                    "word_count": norm["word_count"],
                }
                rec["updated_at"] = _now()
                recovered += 1
            else:
                rec["status"] = NEW
                rec["comment"] = None
                rec["comment_meta"] = None
                rec["generated_at"] = None
                rec["updated_at"] = _now()
                demoted += 1
        if (recovered or demoted) and save:
            self.save()
        return recovered, demoted

    @staticmethod
    def _match_url(url: str) -> str:
        """Normalise a post URL for comparison against the posted ledger.

        The ledger records whatever URL the poster was handed, and the store
        holds whatever the scraper resolved. Those come from different places
        and have drifted before - a trailing slash, a ?utm_source, or the
        switch from /feed/update/ to /posts/ permalinks is enough to make an
        exact string compare miss.

        A miss here is not cosmetic: the post was commented on for real, but
        stays GENERATED, so it sits in the review queue forever and can be
        offered for commenting a second time.
        """
        u = (url or "").strip().split("?")[0].split("#")[0]
        return u.rstrip("/").lower()

    def sync_with_progress(self, posted_urls, save: bool = False) -> int:
        """Reconcile COMMENTED from posting_progress.json (the posted source-of-truth).

        Any post whose URL is in ``posted_urls`` and isn't already COMMENTED is
        marked COMMENTED. Returns the number of records changed.

        Matching is normalised (see :meth:`_match_url`), so a query string or a
        trailing slash cannot leave a genuinely commented post in the queue.
        """
        posted = {self._match_url(u) for u in (posted_urls or []) if u}
        changed = 0
        for rec in self.posts.values():
            url = (rec.get("url") or "").strip()
            # UNAVAILABLE is excluded as well as already-COMMENTED: a gone
            # post has no business being resurrected by a stale ledger entry.
            if (url and self._match_url(url) in posted
                    and rec.get("status") not in (COMMENTED, UNAVAILABLE)):
                rec["status"] = COMMENTED
                rec["trash_reason"] = None
                rec["commented_at"] = rec.get("commented_at") or _now()
                rec["updated_at"] = _now()
                changed += 1
        if changed and save:
            self.save()
        return changed

    def _resolve(self, key_or_url: str) -> Optional[Dict]:
        """Find a record by exact key, else by treating the arg as a URL."""
        if key_or_url in self.posts:
            return self.posts[key_or_url]
        key = post_key({"url": key_or_url})
        return self.posts.get(key)

    # ── queries ──────────────────────────────────────────────────────────────

    def counts(self) -> Dict[str, int]:
        """Count of posts in each lifecycle state (all four keys always present)."""
        out = {s: 0 for s in STATUSES}
        for rec in self.posts.values():
            status = rec.get("status")
            if status in out:
                out[status] += 1
        return out

    def trash_reason_counts(self) -> Dict[str, int]:
        """Count of TRASH records grouped by ``trash_reason`` (for diagnostics).

        A large ``no_url`` pile is a signal that URL extraction is missing posts.
        """
        out: Dict[str, int] = {}
        for rec in self.posts.values():
            if rec.get("status") == TRASH:
                reason = rec.get("trash_reason") or "unknown"
                out[reason] = out.get(reason, 0) + 1
        return out

    def by_status(self, status: str) -> List[Dict]:
        """Records in ``status``, newest-relevant first.

        NEW/COMMENTED sort by relevance score; GENERATED/TRASH by recency.
        """
        recs = [r for r in self.posts.values() if r.get("status") == status]
        if status in (NEW, COMMENTED):
            recs.sort(key=lambda r: r.get("relevance_score", 0) or 0, reverse=True)
        else:
            recs.sort(key=lambda r: r.get("updated_at", ""), reverse=True)
        return recs

    # Public alias — the lifecycle store is the source of truth for "what posts
    # are available to act on", so callers (e.g. the comment generator) ask for
    # a status explicitly rather than reading scrape files.
    def get_posts_by_status(self, status: str) -> List[Dict]:
        """Records currently in ``status`` (e.g. all NEW posts awaiting a draft)."""
        return self.by_status(status)

    def review_queue(self, include_reviewed: bool = False) -> List[Dict]:
        """GENERATED drafts for the Review Comments step.

        By default only drafts that are not approved (``is_approved`` is
        False): approving a draft is what removes it from the queue. A draft
        edited after approval, or stamped ``reviewed_at`` before E0 with no
        ``approved_hash``, is not approved and is back here. Pass
        ``include_reviewed`` for the whole GENERATED bin.

        Invariant: ``len(review_queue()) + reviewed_count() == counts()["GENERATED"]``.
        """
        recs = self.by_status(GENERATED)
        if include_reviewed:
            return recs
        return [r for r in recs if not is_approved(r)]

    def reviewed_count(self) -> int:
        """GENERATED drafts that are approved (``is_approved``), not yet posted.

        Surfaced by the API so a short review queue is always explained by a
        number rather than looking like data loss.
        """
        return sum(1 for r in self.posts.values() if is_approved(r))


# ─── Mapping helpers ──────────────────────────────────────────────────────────

def ad_reason_to_trash_reason(ad_reason: str) -> str:
    """Map ``classify_ad`` output to a store trash reason.

    classify_ad returns strings like "promoted/sponsored", "blocklisted
    advertiser", "job/recommendation card", "recommendation card", "likely ad".
    Job/recommendation cards become ``job_card``, self-intro/milestone posts
    ``self_intro``; everything else is ``ad``.
    """
    low = (ad_reason or "").lower()
    if "job" in low or "recommendation" in low:
        return REASON_JOB
    if "self-intro" in low:
        return REASON_SELF_INTRO
    return REASON_AD


# ─── Migration ────────────────────────────────────────────────────────────────

def migrate_from_legacy(profile_name: str = None, store: PostStore = None,
                        window_days: int = 7) -> Dict[str, int]:
    """Seed a store from existing scrape/comment/progress files (idempotent).

    Precedence COMMENTED > GENERATED > NEW > TRASH(low_quality):
      1. ai_posts_*.json (within ``window_days``): quality_posts → NEW;
         all_posts with should_engage == False → TRASH(low_quality).
      2. comments_*.json + ready_*.json: each post → GENERATED with its draft.
      3. posting_progress.json posted_comments → COMMENTED.

    Returns a summary dict of how many records landed in each state. Safe to run
    repeatedly: the transition guards prevent downgrades, so a second run is a
    no-op for already-classified posts.
    """
    import glob
    import time as _time
    from . import profile_manager as pm

    store = store or PostStore(profile_name)

    timeline_dir = pm.get_timeline_dir(profile_name)
    comments_dir = pm.get_comments_dir(profile_name)
    cutoff = _time.time() - window_days * 86400

    def _recent(dirpath, pattern):
        files = []
        for fp in glob.glob(os.path.join(dirpath, pattern)):
            try:
                if os.path.getmtime(fp) >= cutoff:
                    files.append(fp)
            except OSError:
                continue
        return files

    def _read(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            logger.debug("migrate: could not read %s", path, exc_info=True)
            return None

    # 1. Scrape files → NEW / TRASH(low_quality).
    for fp in _recent(timeline_dir, "ai_posts_*.json"):
        data = _read(fp)
        if not isinstance(data, dict):
            continue
        for post in data.get("quality_posts", []) or []:
            store.upsert_scraped(post, status=NEW)
        for post in data.get("all_posts", []) or []:
            if not post.get("should_engage", False):
                store.upsert_scraped(post, status=TRASH, reason=REASON_LOW_QUALITY)

    # 2. Generated/curated comments → GENERATED (attach the draft). A draft found
    #    in a ``ready_*.json`` is seeded unapproved like any other (E0, DEC-062):
    #    a file is not an approval, so it waits in the Review Comments queue.
    for pattern in ("comments_*.json", "ready_*.json"):
        for fp in glob.glob(os.path.join(comments_dir, pattern)):
            data = _read(fp)
            if data is None:
                continue
            comments = data if isinstance(data, list) else data.get("comments", []) or []
            for c in comments:
                norm = normalize_comment_fields(c)
                # Seed a record so a comment whose post wasn't in a scrape file
                # still appears; upsert is a no-op-content refresh if it exists.
                key = store.upsert_scraped({
                    "url": norm["url"], "author_name": norm["author"],
                    "text": norm["post_text"], "post_type": norm["category"],
                }, status=NEW)
                if norm["comment"]:
                    store.mark_generated(key, norm["comment"], meta={
                        "style": norm["style"], "approach": norm["approach"],
                        "word_count": norm["word_count"],
                    })

    # 3. posting_progress.json → COMMENTED (authoritative).
    progress_file = pm.get_progress_file(profile_name)
    progress = _read(progress_file) or {}
    store.sync_with_progress(progress.get("posted_comments", []) or [])

    store.save()
    return store.counts()


def _collect_drafts(comments_dir: str) -> Dict[str, Dict]:
    """Build ``url -> normalized-comment`` from every comment file for a profile.

    Scans active files (``comments_*.json``, ``ready_*.json``) *and* the
    ``archived/`` originals, so a draft can be recovered even after the
    save-workflow archived its source file. Later, more-authoritative sources
    overwrite earlier ones (archived < generated < curated).
    """
    import glob

    drafts: Dict[str, Dict] = {}
    patterns = (
        os.path.join(comments_dir, "archived", "*.json"),   # lowest priority
        os.path.join(comments_dir, "comments_*.json"),
        os.path.join(comments_dir, "ready_*.json"),          # curated, highest
    )
    for pattern in patterns:
        for fp in sorted(glob.glob(pattern)):
            data = _read_json(fp)
            if data is None:
                continue
            comments = data if isinstance(data, list) else data.get("comments", []) or []
            for c in comments:
                norm = normalize_comment_fields(c)
                if norm["url"] and norm["comment"]:
                    drafts[norm["url"]] = norm
    return drafts


def reconcile(profile_name: str = None, store: PostStore = None,
              stats: Dict[str, int] = None) -> Dict[str, int]:
    """Fix drifted bins for an existing store against the authoritative files.

    The store's bin counts are the source of truth for the dashboard; this keeps
    them honest so a tab that reads the store always agrees with its bin:

      1. **COMMENTED** — any post whose URL is in ``posting_progress.json`` and
         isn't already COMMENTED (``sync_with_progress``, authoritative).
      2. **GENERATED (from files)** — any *currently-NEW* post that already has a
         draft in a comment file is moved NEW → GENERATED (its draft attached).
      3. **GENERATED integrity** — a GENERATED post whose draft comment is missing
         (status/draft got separated) has its draft *recovered* from a comment
         file if one exists, else is *demoted* back to NEW so it regenerates.
      4. **no_url** — any post still NEW with no URL is not actionable → TRASH.
      5. **UNAVAILABLE** — any post the poster found GONE from LinkedIn
         (recorded in ``posting_progress.json`` under ``unavailable_posts``).
         Terminal, like COMMENTED: reconciled FROM the poster's record rather
         than kept as a competing one, so the two cannot diverge.

    Idempotent and conservative: steps 2 and 4 only touch records still NEW, so a
    manually-trashed post is never resurrected and COMMENTED/GENERATED are never
    downgraded. Returns the reconciled bin counts; if ``stats`` is passed it is
    filled with per-rule change counts (for the diagnostic).
    """
    from . import profile_manager as pm

    store = store or PostStore(profile_name)
    if stats is None:
        stats = {}
    changed = 0

    # 1. posting_progress.json → COMMENTED (the posted ledger is authoritative).
    progress_file = pm.get_progress_file(profile_name)
    posted = []
    if os.path.exists(progress_file):
        posted = (_read_json(progress_file) or {}).get("posted_comments", []) or []
    commented = store.sync_with_progress(posted)
    changed += commented

    # 5 (run here, before the draft steps, so a gone post is never revived into
    # GENERATED by a draft that is still sitting on disk for it).
    #
    # The poster writes the URL here when a post turns out to be gone; the
    # store reconciles from that, exactly as COMMENTED is reconciled from
    # posted_comments. One writer, one reader, no competing record.
    unavailable_entries = []
    if os.path.exists(progress_file):
        unavailable_entries = (_read_json(progress_file) or {}).get(
            "unavailable_posts", []) or []
    gone = 0
    for entry in unavailable_entries:
        url = entry.get("url") if isinstance(entry, dict) else entry
        reason = (entry.get("reason") if isinstance(entry, dict)
                  else "post not reachable")
        if url and store.mark_unavailable(url, reason=reason):
            gone += 1
    stats["unavailable"] = gone
    changed += gone

    # Draft lookup shared by steps 2 and 3.
    drafts = _collect_drafts(pm.get_comments_dir(profile_name))

    # 2. NEW post with a draft on disk → GENERATED (only currently-NEW records).
    generated = 0
    for url, norm in drafts.items():
        rec = store._resolve(url)
        if rec is not None and rec.get("status") == NEW:
            if store.mark_generated(url, norm["comment"], meta={
                "style": norm["style"], "approach": norm["approach"],
                "word_count": norm["word_count"],
            }):
                generated += 1
    changed += generated

    # 3. GENERATED whose draft went missing → recover from a file, else demote.
    recovered, demoted = store.recover_or_demote_generated(drafts)
    changed += recovered + demoted

    # 4. Any post STILL NEW with no URL is not actionable → TRASH(no_url). Done
    #    last, so a record that reconciled to COMMENTED/GENERATED above (or was
    #    demoted then still has a URL) is never wrongly trashed here.
    trashed_no_url = store.trash_urlless_new()
    changed += trashed_no_url

    stats.update({
        "commented": commented, "generated_from_files": generated,
        "recovered_drafts": recovered, "demoted_generated": demoted,
        "trashed_no_url": trashed_no_url,
    })

    if changed:
        store.save()
        logger.info(
            "reconcile(%s): commented=%d unavailable=%d generated=%d "
            "recovered=%d demoted=%d no_url=%d; counts now %s", profile_name,
            commented, gone, generated, recovered, demoted, trashed_no_url,
            store.counts())
    return store.counts()


def generator_input_urls(profile_name: str = None) -> set:
    """URLs that were handed to the comment generator by some past run.

    The generator's inputs are the store-driven ``lifecycle_new_*.json`` files
    and the ``ai_posts_curated_*.json`` files the old "Save & Continue" flow
    wrote. Raw ``ai_posts_*.json`` scrapes are deliberately excluded — being
    scraped is not the same as being offered to the evaluator.
    """
    import glob
    from . import profile_manager as pm

    timeline_dir = pm.get_timeline_dir(profile_name)
    urls = set()
    for pattern in ("lifecycle_new_*.json", "ai_posts_curated_*.json"):
        for fp in glob.glob(os.path.join(timeline_dir, pattern)):
            data = _read_json(fp)
            if not isinstance(data, dict):
                continue
            for post in data.get("quality_posts", []) or []:
                url = (post.get("url") or "").strip()
                if url:
                    urls.add(url)
    return urls


def backfill_evaluator_rejected(profile_name: str = None, store: PostStore = None,
                                apply: bool = False) -> List[Dict]:
    """Find NEW posts that a past generator run offered to the evaluator and dropped.

    Before ``REASON_EVALUATOR_REJECTED`` existed the generator wrote nothing back
    when the evaluator said "skip", so those posts stayed NEW forever and were
    re-sent (and re-billed) on every run. This identifies them retroactively: a
    record still in NEW whose URL appears in a past generator **input** file was,
    by construction, evaluated and not turned into a draft.

    This is an **inference**, not a recorded fact — a post could also have been
    cut by an explicit ``--limit`` on that run. It is therefore opt-in (``apply``)
    and lands in TRASH, which is fully restorable. Returns the affected records
    (the caller decides whether to report or save).
    """
    store = store or PostStore(profile_name)
    offered = generator_input_urls(profile_name)
    affected = [
        rec for rec in store.posts.values()
        if rec.get("status") == NEW and (rec.get("url") or "").strip() in offered
    ]
    if apply and affected:
        for rec in affected:
            rec["status"] = TRASH
            rec["trash_reason"] = REASON_EVALUATOR_REJECTED
            rec["updated_at"] = _now()
        store.save()
        logger.info("backfill_evaluator_rejected(%s): moved %d NEW -> TRASH(%s)",
                    profile_name, len(affected), REASON_EVALUATOR_REJECTED)
    return affected


def load_synced_store(profile_name: str = None, migrate_if_empty: bool = True,
                      platform: str = LINKEDIN, reconciler=None) -> PostStore:
    """Return a store reconciled with the authoritative files, seeding on first use.

    The canonical entry point for readers (the dashboard) and the comment
    generator: if the store file doesn't exist yet it's seeded from legacy files;
    then :func:`reconcile` corrects any drifted bins (falsely-NEW posts that were
    actually already commented or generated) so the counts reflect reality.

    **``platform`` / ``reconciler`` — why the reconciler is injected rather than
    gated.** Both seeding (:func:`migrate_from_legacy`) and reconciliation
    (:func:`reconcile`) read LinkedIn's *derived* files — ``posting_progress.json``
    and ``comments_*``/``ready_*``. That is LinkedIn's reconciliation policy, not
    generic store logic, and for another platform it is simply wrong: it starts
    empty and has no legacy files to migrate from. So a non-LinkedIn store is
    neither seeded nor reconciled unless the caller injects a
    ``reconciler(profile_name, store=...)`` of its own.

    Gating on ``if platform == "linkedin"`` inside the store would have worked too,
    but it bakes a platform conditional into the shared class — which is the thing
    the separate-store decision exists to avoid. Injection keeps the store ignorant
    of what a platform is.

    LinkedIn's default is :func:`reconcile`, so its behaviour is unchanged.
    """
    platform = platform or LINKEDIN
    is_linkedin = platform == LINKEDIN
    if reconciler is None and is_linkedin:
        reconciler = reconcile

    path = PostStore._default_path(profile_name, platform)
    if migrate_if_empty and is_linkedin and not os.path.exists(path):
        store = PostStore(profile_name, path=path, platform=platform)
        if not store.posts:
            migrate_from_legacy(profile_name, store=store)
    else:
        store = PostStore(profile_name, path=path, platform=platform)

    if reconciler is not None:
        reconciler(profile_name, store=store)
    return store
