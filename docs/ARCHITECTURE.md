# ARCHITECTURE

How this system is put together, why the pieces are arranged that way, and the
non-obvious rules a change must not break.

This file is **architecture only**. It says what the parts are and how state
moves between them. It does not record run results, record counts, what has or
has not been live-verified lately, or what is in flight. That is current state,
and it lives in the handoff (see `docs/HANDOFF.md`). If the code and this
document disagree about *structure*, the document is the bug. Sections marked
_(sketch)_ are deliberately shallow and should be deepened when that subsystem
is next worked on.

---

## 0. Where the documentation lives

| File | Contains |
|---|---|
| `docs/ARCHITECTURE.md` | This file. Pipeline, state model, data layout, the rules a change must not break |
| `docs/MAINTENANCE.md` | The selector-repair runbook, plus the live DOM facts for commenting (§6), liking (§6.8) and dead-post detection (§7) |
| `docs/PRINCIPLES.md` | How work is done on this repo: evidence over hypothesis, bounded waits, terminal vs transient, and the rest |
| `docs/SCHEDULED_POSTING.md` | The Buffer/CSV scheduled-posting path |
| `docs/HANDOFF.md` | A thin pointer for an executor session: where the canonical handoff is, and the next action |

Everything about *running* the project lives in `.dev/`, which is gitignored.
Those files are the operating layer: they record cost limits, host-specific
constraints, and the project's own history, none of which belongs in a public
tree. A clone will not have them, and does not need them to understand the code.

| File | Contains |
|---|---|
| `.dev/PROJECT.md` | Cost caps, APIs touched, filesystem rules, known failure modes, and the recurring environment gotchas (TLS-intercepting proxy, chromedriver drift, Windows specifics, LinkedIn selector rotation) |
| `.dev/ROADMAP*.md` | Phased plans for work in flight. Written per feature when one is scoped |
| `.dev/DECISIONS.md` | Architectural decision log — date, decision, rationale, alternatives considered. The "why" behind choices this file only states |
| `.dev/UPDATES.md` | Session/phase log: what changed, what was tested, what was deferred |
| `.dev/BACKLOG.md` | Known-but-unfixed items and out-of-scope ideas |
| `.dev/AUDIT_*.md` | Forensic write-ups for specific investigations, referenced from the sections below |
| `CLAUDE.md` | AI-assistant guardrails. Local, gitignored — no AI operating instructions in the public tree |

If this file and a `.dev/` document disagree about a decision,
`.dev/DECISIONS.md` holds the reasoning and wins on *why*; this file wins on
*what the structure is*.

---

## 1. Post lifecycle / data flow

This is the core of the system and the part that has broken repeatedly. Read
`.dev/AUDIT_bin_mismatch.md` for the full forensic history; this section is the
resulting contract.

### 1.0 The pipeline

```
 scrape ──▶ generate ──▶ review / approve ──▶ post + like ──▶ reconcile
 post_finder  comment_generator   dashboard       comment_poster   post_store
```

| Stage | Module | Reads | Writes |
|---|---|---|---|
| **Scrape** | `post_finder.py` | the logged-in feed (Selenium) | `linkedin_timeline/ai_posts_<ts>.json` **and** a store upsert per post: `NEW`, or `TRASH(<reason>)` |
| **Generate** | `comment_generator.py` | the store's `NEW` bin (URL-bearing only) | a draft on the record → `GENERATED`; or `TRASH(evaluator_rejected)` |
| **Review / approve** | `dashboard.py` (Review Comments) | `GENERATED` records with `reviewed_at is None` | the edited text onto the record, and `reviewed_at` |
| **Post + like** | `comment_poster.py` | a TXT file built from `by_status(GENERATED)` | `posting_progress.json` only — never the store (§1.5) |
| **Reconcile** | `post_store.reconcile()` | `posting_progress.json` + comment files on disk | the store: `COMMENTED`, `UNAVAILABLE`, draft repair, `no_url` trash (§1.6) |

The poster is fed either by the dashboard's Post step (`POST /api/post/<p>`) or
by the scheduler (`_fire_post_comments`). Both build the same TXT block format
(`comment_fields.py`) from the store's `GENERATED` bin.

### 1.1 The one rule

> **`data/<profile>/posts_db.json` is the source of truth for which posts exist
> and what state they are in. Every list the user sees is a query against it.
> Files on disk are derived output or process scratch — never state.**
>
> **The one exception is `posting_progress.json`, which is the authoritative
> ledger of what the poster actually did on LinkedIn (§1.5). The store is
> reconciled *from* it, never the other way round.**

The system spent three fix cycles violating the first rule in a narrower way
each time. The failure mode was always identical: a *count* came from the store
while a *list* came from a file glob or a browser variable, and the two
disagreed. The user saw "49 NEW" next to an empty tab.

**Corollary — the trap that keeps catching us:** "bin == tab" must mean *the
rendered list*, not *the HTTP response*. See §1.8.

### 1.2 States

```
                                         ┌──────────────── (poster: post is gone) ──────────┐
                                         │                                                   ▼
  scrape ──▶ NEW ──generate──▶ GENERATED ──post──▶ COMMENTED                          UNAVAILABLE
              │                    │
              │  evaluator says    │ (draft attached; APPROVED = reviewed_at set)
              │  "skip"            │
              ▼                    ▼
            TRASH ◀────reject──────┘
              │
              └──restore──▶ GENERATED (if a draft survives) else NEW
```

| Status | Meaning |
|---|---|
| `NEW` | Scraped, passed the cheap filters, not yet evaluated or drafted. **A work queue** — if something can never be acted on, it does not belong here. |
| `GENERATED` | Has a draft comment on the record. Awaiting review and/or posting. |
| `COMMENTED` | The comment was posted to LinkedIn. Terminal. |
| `TRASH` | Rejected: not worth commenting on, with a reason. Always restorable. `manual` and `stale` (a draft past `draft_max_age_days`, §6.2) are sticky against a re-scrape; the computed reasons are not. |
| `UNAVAILABLE` | The post is **gone from LinkedIn** — deleted, taken down, made private. Terminal. |

**Approved is not a status.** A draft is approved when its `GENERATED` record
carries a `reviewed_at` timestamp. `mark_generated` clears it, so a regenerated
draft goes back through review rather than inheriting the old approval.

**The posting queue is `by_status(GENERATED)`, sorted reviewed-first**
(`reviewed_at` set sorts ahead of `reviewed_at is None`). Approval changes the
order, not membership: an unreviewed draft is still postable, just after every
approved one.

**Why `UNAVAILABLE` is none of the statuses it resembles:**

| not | because |
|---|---|
| `TRASH` | trash is "we judged this not worth commenting on", and its auto reasons are restorable so a re-scrape can let the post back in. Nothing about a deleted post is reconsiderable. |
| `FAILED` | nothing failed. Counting a gone post as a failure buries real failures in permanent noise. |
| `COMMENTED` | `mark_unavailable` refuses to overwrite `COMMENTED`: that we commented stays true after the post comes down, and it is what the double-post guard reads. |

It leaves the run queue for free, because the queue is `by_status(GENERATED)`.
`upsert_scraped` treats it as protected (a stale scrape file must not put a
dead post back in the queue), and it outranks every other status in `_RANK`.

**Trash reasons** (`post_store.py`). All except `manual` are "auto": a re-scrape
that produces better data can pull the post back out.

| Reason | Set by | Meaning |
|---|---|---|
| `ad` | `classify_ad` at scrape time | Promoted/sponsored, blocklisted advertiser, or company self-promotion |
| `job_card` | `classify_ad` at scrape time | LinkedIn job/recommendation card, **or** a member-authored recruiter ad (§1.7) |
| `low_quality` | scorer at scrape time | Below the relevance threshold |
| `no_url` | `trash_urlless_new`, reconcile step 4 | No URL, so it can never be commented on or posted |
| `evaluator_rejected` | the generator, on `verdict == "skip"` | The LLM evaluator (or a cheap spam pre-filter) turned it down |
| `manual` | the user, via the Reject button | Sticky — never resurrected by a re-scrape |

**Why `evaluator_rejected` exists.** Before it, a post the evaluator declined was
silently dropped from the generator's output and left in `NEW` — so it was
re-sent to the LLM, and re-billed, on every subsequent run. `NEW` was an
accumulator, not a queue.

### 1.3 Record schema (`SCHEMA_VERSION = 2`)

```json
{ "version": 2, "updated_at": "<iso>", "posts": { "<key>": { ...record } } }
```

| Field | Notes |
|---|---|
| `key` | Identity. Always equals the dict key. |
| `url` `author` `text` `category` `relevance_score` | Content, refreshed by re-scrapes |
| `status` `trash_reason` | The lifecycle state |
| `unavailable_reason` `unavailable_at` | Set only by `mark_unavailable` |
| `comment` `comment_meta` | The draft, and its style/approach/word_count |
| `scraped_at` `generated_at` `commented_at` `reviewed_at` `updated_at` | Timestamps |
| `approved_hash` | sha256 of the approved `comment` (E0, §4.1). Absent or `None` means not approved; no schema bump, because absent already denies |

**Identity** is the post's URL, else `hash:md5(author + text[:100])` —
`post_store.post_key`. There is exactly one identity function in the codebase;
anything that needs a post key calls it.

`reviewed_at` was added in v2. `PostStore._load` forward-migrates v1 records by
defaulting it to `None`, so no reader ever branches on version.

### 1.4 Every reader of post state

**Every entry in this table reads the store.** If a future row says "files",
that is the bug returning.

| Reader | Endpoint / entry point | Source | Filtering |
|---|---|---|---|
| Bin chips | `GET /api/posts/<p>/lifecycle` | store `counts()` | none |
| New chip | → `showNewPosts()` → `GET /api/posts/<p>` | store `by_status(NEW)` | none |
| Other lifecycle chips | `GET /api/posts/<p>/lifecycle?status=X` | store `by_status(X)` | none |
| Review Posts (step 02) | `GET /api/posts/<p>` | store `by_status(NEW)` | none; scrape files read **only** to enrich display metadata (likes/quality) |
| Review Comments (step 04) | `GET /api/comments/<p>` | store `review_queue()` | `reviewed_at is None`, unless `?include_reviewed=1` |
| Review tab counts | `GET /api/comments/<p>` and `?platform=youtube` | `total` of each | waiting drafts; drawn as `LinkedIn (N)` / `YouTube (N)`. The page draws and mutates only for the profile+platform the list was loaded for (`commentsLoadedFor`); approve/save/reject bodies carry `profile`, and the server returns 409 `profile_mismatch` if it differs from the URL (D-034) |
| Post preview (step 05) | `GET /api/comments/<p>?include_reviewed=1` | store `by_status(GENERATED)` | none |
| Generate input | `POST /api/comments/<p>/generate` | store `by_status(NEW)` | URL-bearing only |
| Post input (manual) | `POST /api/post/<p>` | store `by_status(GENERATED)` | reviewed drafts sorted first |
| Post input (scheduled) | `scheduler._fire_post_comments`, auto_cycle post stage | store `by_status(GENERATED)` after stale expiry (§6.2) | random count in `[count_min, count_max]` |
| `tools/reconcile_bins.py` | CLI | store | diagnostic only |

**Writers:**

| Writer | Writes to store? | Notes |
|---|---|---|
| `post_finder` | ✅ | Dual-writes: `ai_posts_<ts>.json` **and** an upsert per post with its classification |
| `comment_generator` | ✅ | `mark_generated` on success, `reject_by_evaluator` on turn-down |
| `save_comments` | ✅ | Writes the **edited** text back and stamps `reviewed_at` |
| `comment_poster` | ❌ **by design** | Writes `posting_progress.json` only; reconcile syncs `COMMENTED` and `UNAVAILABLE` back on the next load |

### 1.5 Authority split — `posting_progress.json` is the ledger

`data/<profile>/quality_comments/posting_progress.json` is authoritative for
**what the poster actually found and did on LinkedIn**:

| Key | Written when | Reconciled into |
|---|---|---|
| `posted_comments` | a comment was posted and verified in the thread, or the thread already carried ours | `COMMENTED` |
| `unavailable_posts` — `[{url, reason, at}]` | navigation classified the post as gone (MAINTENANCE §7) | `UNAVAILABLE` |
| `skipped_already_commented` — `[{url, reason, at}]` | the thread already carried our comment; the URL also goes into `posted_comments` | (via `posted_comments`) |
| `failed_comments` — `[{url, reason, at, evidence}]` | a comment could not be confirmed posted | nothing — the record stays `GENERATED` and is retried |

The store never competes with the ledger: reconcile flips records *from* it.
This is the only cross-file authority relationship in the system and it is
deliberate. The poster is store-blind so that a store failure can never lose the
record of a real LinkedIn action, and because the poster is the only component
that can observe a post being gone or a comment being live: one writer, one
reader, no competing record.

### 1.6 Reconciliation

_Verified against the code: `post_store.reconcile()` and the store methods it
calls, at `edae1dd`, 2026-09-25._

**Who runs it.** `post_store.reconcile()` runs inside `load_synced_store()`, which
the dashboard's read and bulk-action endpoints (generate, save, post) and the scheduler's `post_comments` job use. The
`tools/reconcile_bins.py` diagnostic calls it directly. It runs for the LinkedIn
store only: another platform's store is reconciled only if its caller injects
a `reconciler=`. The store **writers** (`post_finder`, `comment_generator`, and
the dashboard's per-post mutation endpoints) open `PostStore` directly and do
**not** reconcile. Their changes are picked up by the next reconciling read.

**The steps, in execution order.** The docstring numbers them 1–5, but the code
runs them **1 → 5 → 2 → 3 → 4**, and that order is load-bearing:

1. **step 1: posted ledger → `COMMENTED`** (`sync_with_progress`). Every URL in
   `posting_progress.json` `posted_comments` marks its record `COMMENTED` and
   clears `trash_reason`, **whatever its status**, except a record that is
   already `COMMENTED` or is `UNAVAILABLE`. URLs are compared *normalised*
   (query and fragment stripped, trailing slash removed, lowercased).
2. **step 5: gone posts → `UNAVAILABLE`** (`mark_unavailable`). Every entry in
   `posting_progress.json` `unavailable_posts` marks its record `UNAVAILABLE`,
   with `unavailable_reason` and `unavailable_at`, from **any** status except
   `COMMENTED`, including `TRASH`. The URL is matched exactly (store key or
   URL), not normalised. It runs before the draft steps because the comment
   file written before the post was deleted is still on disk, and step 2 would
   otherwise pull the record back to `GENERATED`.
3. **step 2: `NEW` with a draft on disk → `GENERATED`** (`mark_generated`).
   Drafts come from `_collect_drafts`: `archived/*.json`, then `comments_*.json`,
   then `ready_*.json`, and a later source overwrites an earlier one for the
   same URL. **Only records currently `NEW`** are touched.
4. **step 3: `GENERATED` without a draft → recover or demote**
   (`recover_or_demote_generated`). A `GENERATED` record whose `comment` is
   empty gets its draft re-attached from the same collection, and stays
   `GENERATED`. If no draft exists it is demoted to `NEW`, with the comment,
   metadata and `generated_at` cleared, so it regenerates.
5. **step 4: `NEW` without a URL → `TRASH(no_url)`** (`trash_urlless_new`).
   Last, so anything the earlier steps moved out of `NEW` is never trashed.

**What that guarantees, and what it doesn't.**
- **Statuses** are idempotent: a second run moves no record to a different
  status.
- The second run is **not a no-op** while `unavailable_posts` has any entry.
  Step 5 re-asserts an already-`UNAVAILABLE` record: it re-stamps
  `unavailable_at` and `updated_at`, counts it again in `stats["unavailable"]`,
  and that count makes the store save. So a store with any gone post is
  rewritten on every reconciling read. Every other step does count only real
  changes.
- The store is saved only when some step reports a change. Per-step counts come
  back in `stats`: `commented`, `unavailable`, `generated_from_files`,
  `recovered_drafts`, `demoted_generated`, `trashed_no_url`.
- Steps 2 and 4 touch only `NEW`, and step 3 only draftless `GENERATED`, so
  none of them resurrects a trashed post or downgrades `COMMENTED` or
  `UNAVAILABLE`.
- The two ledger steps are **not** restricted that way, on purpose. A post
  that is on the posted ledger is `COMMENTED` even if it was trashed. A post
  the poster found gone is `UNAVAILABLE` even if it was trashed.
- `COMMENTED` and `UNAVAILABLE` never overwrite each other. Step 1 skips an
  `UNAVAILABLE` record and step 5 skips a `COMMENTED` one, so whichever a record
  reached first is kept. A URL on both ledgers that reaches its first reconcile
  still unmarked ends up `COMMENTED`, because step 1 runs first.

Reconcile is a **repair** mechanism for the store-writing stages and the
**primary** path for the poster's outcomes. If it is routinely changing
anything other than `COMMENTED`/`UNAVAILABLE`, a writer is failing to write.

### 1.7 The recruiter-ad filter

Member-authored recruiter posts are not LinkedIn feed cards, so the
`JOB_CARD_PATTERNS` list misses them; they landed in `NEW` and burned an LLM call
each. `post_finder.is_recruiter_job_ad` catches them at scrape time, requiring
**both**:

- a hiring **headline** (`now hiring`, `we're hiring`, `Hiring:`, `open
  position`, `vacancy`, …), **and**
- ≥2 **structural job-listing signals** (`Location:`, `Experience:`, `Job Type:`,
  `send your resume`, `(1–2 years)`, `3 Positions`, …).

**The two-signal rule is a calibration, not a style choice.** The profile
genuinely engages with conversational AI-hiring posts ("I'm hiring for a role at
the intersection of quant research and ML…"). Those carry a headline and no
listing structure. Loosening either half of the rule reintroduces false
positives. If you change it, re-run the calibration against `COMMENTED` +
`GENERATED` before shipping.

**D-066 (DEC-135, DEC-136) added a one-signal rule beside it.** `is_job_post`
files a post as `job_card` on ONE strong signal (`job title:`, `pay:`, a pay
rate, `#hiring`, `we're hiring`, `apply here`, `required qualifications`, a
fielded `Role:` line, "looking for a <role> to join", ...); `hiring` alone still
is not one, so "cautious on hiring" news passes. `is_self_intro` files
self-introductions and milestones (`happy to share`, `new role`, `certificate`,
`open to work`, ...) as `self_intro`. Both run in `classify_ad`, before any
scoring or LLM call. The conversational hiring posts the two-signal rule was
calibrated to keep are now filtered on purpose: a hiring post is a skip.
`job_card`, `ad` and `self_intro` are **sticky** (`STICKY_FILTER_REASONS`): a
re-scrape never returns them to NEW; `restore()` still can. Calibration set:
`tests/fixtures/engagement/linkedin_dec29_30.json` (8 job posts caught, 9 good
posts pass).

### 1.8 Load-bearing gotchas

- **The rendered DOM is the contract, not the HTTP response.** Three fixes
  asserted `bin == endpoint` and all three passed while the user saw empty tabs.
  `tests/test_lifecycle_consistency.py` asserts on `dashboard.html` source
  directly for this reason.
- **`postsData` / `commentsData` / `postQueue` are render state, never truth.**
  All three of `goStep('posts')`/`goStep('review')`/`goStep('post')` re-read
  their cache unconditionally on every visit — not only when it happens to be
  empty. `goStep('post')` got this first (Dispatch 23: the Post step is the
  one that actually fires a write, so a stale-but-nonempty queue there risks
  posting the wrong drafts); `'posts'`/`'review'` followed in the same
  dispatch's immediate follow-up once the same staleness risk was recognized
  as structural rather than Post-step-specific — a non-empty-but-stale cache
  was rendering untouched on navigation back to either panel after a mutation
  made elsewhere. `.dev/scratch/AUDIT_22.md` is the audit that found the
  original gap. Every mutation that can change the
  GENERATED bin (reject, restore, save/approve, generate, post) re-reads both
  `lifecycleCounts` and `postQueue` after its own request, rather than
  splicing — `removeComment` included: "Remove" is a real store mutation
  (`TRASH(manual)` via the same reject endpoint the Posts panel uses), not a
  local array splice. A scheduled run, a second tab, or a CLI run can still
  change the store with no request this tab makes; `startCacheRefreshPolling()`
  polls `lifecycleCounts`/`postQueue` every 20s as the one mechanism that
  catches that case (`postsData`/`commentsData` are deliberately excluded —
  Review Comments holds live unsaved per-draft edits a poll-triggered
  re-render would discard).
- **The New chip must do a server read.** It is the only chip that ever pointed
  at a client cache, and that is exactly the chip that broke.
- **`save_comments` archives every `comments_*.json`.** Harmless now — nothing
  reads them for state — but a file-based reader introduced later will go
  *permanently* empty after the first save, not transiently.
- **`_files_within_days` is non-recursive** (skips `archived/`);
  `_collect_drafts` **is** recursive into `archived/`. Two globs over one
  directory with opposite intent. Know which you want.
- **`glob("daily_comments_*.txt")` also matches `daily_comments_curated_*.txt`**,
  and `glob("ai_posts_*.json")` also matches `ai_posts_curated_*.json` but *not*
  `lifecycle_new_*.json`.
- **`upsert_scraped` never downgrades.** COMMENTED/GENERATED/UNAVAILABLE and
  manual TRASH are immune to a re-scrape; only NEW and auto-TRASH adopt a freshly
  computed status.
- **`mark_generated` resolves by URL.** A post with no URL can never become
  GENERATED — which is why `TRASH(no_url)` exists.
- **Edits must reach the store.** The scheduler posts from the store, so a draft
  edited in the Review tab and saved only to a TXT file would be posted in its
  *unedited* form. `save_comments` writes the edited text onto the record.
- **Never show a filtered subset without saying what was filtered.** The review
  queue returns `reviewed_count` and the UI renders it. An unexplained short list
  is indistinguishable from data loss.
- **No cross-request locking on the store.** Concurrent mutation endpoints
  read-modify-write the whole file under Flask's threaded dev server. Known
  lost-update risk (see `.dev/BACKLOG.md`).
- **Tests must never touch real user data.** `tests/conftest.py` has an autouse
  fixture pinning `pm.DATA_ROOT` to a temp dir for every test.

### 1.9 Invariants

Asserted in `tests/test_lifecycle_consistency.py`,
`tests/test_tab_bin_consistency.py` and `tests/test_unavailable_posts.py`:

| Invariant | |
|---|---|
| `counts()[s] == len(by_status(s))` | by construction |
| `len(GET /api/posts) == counts["NEW"]` | ✅ |
| `len(GET /lifecycle?status=X) == counts[X]` | ✅ |
| `len(review queue) + reviewed_count == counts["GENERATED"]` | ✅ |
| all pipeline endpoints return the same `counts` object | ✅ |
| every GENERATED record has a non-empty `comment` | ✅ (reconcile step 3 enforces) |
| every NEW record has a URL | ✅ (reconcile step 4 enforces) |
| every URL in `posted_comments` is COMMENTED | ✅ (reconcile step 1 enforces) |
| every URL in `unavailable_posts` is UNAVAILABLE, unless COMMENTED | ✅ (reconcile step 5 enforces) |
| a post the evaluator rejects leaves NEW | ✅ |
| rendered card count == bin count | ⚠️ **requires a human browser check** |

### 1.10 On-disk layout

Everything under `data/` is runtime output and gitignored. Paths are anchored to
`profile_manager.PROJECT_ROOT`, never to cwd or `__file__`.

```
data/
  profiles/
    profiles.json                ← profile registry + encrypted credentials
    chrome_sessions/<profile>/   ← per-profile Chrome user-data dir (the LinkedIn session)
  <profile>/
    posts_db.json                ← THE STORE (source of truth) — LinkedIn
    <platform>/posts_db.json     ← a second platform's OWN store, e.g. x/posts_db.json
    profile_config.json          ← deep-merged over default_profile_config.json
    scheduler_state.json         ← today's scheduler slots, last_fire, recent runs (§6.2)
    linkedin_timeline/
      ai_posts_<ts>.json           scrape output (also enrichment metadata)
      ai_posts_curated_<ts>.json   "Save & Continue" snapshot — NOT a generator input
      lifecycle_new_<ts>.json      store-driven generator input
    quality_comments/
      comments_<ts>.json           generator output (archived on save)
      ready_<ts>.json              curated snapshot
      daily_comments*<ts>.txt      poster input format
      scheduled_comments_<ts>.txt  scheduler-built poster input
      archived/                    drained comments_* files
      debug_screenshots/
      posting_progress.json      ← THE LEDGER: posted_comments, unavailable_posts, failed_comments
    failures/                    ← failure_<reason>_<ts>.{png,html,json} (raw), *_submitdom.json (PII-scrubbed)
    connections/  posts/         ← auto-connector state, scheduled-posting state
    selector_health*.json        ← last selector-health report per page
```

**A platform is a separate store, not a column** (`post_store.py`). `PostStore`
and `load_synced_store` take `platform=`, defaulting to `"linkedin"`. Isolation
is the *path*: two platforms are two files, so a write to one cannot corrupt the
other, and the record schema is unchanged.

The one thing that is **not** shared is reconciliation. `reconcile()` and
`migrate_from_legacy()` read LinkedIn's derived files, which is LinkedIn's
policy rather than generic store logic. `load_synced_store` therefore takes an
injectable `reconciler=`: LinkedIn gets `reconcile` by default, another platform
gets none unless its caller supplies one.

---

## 2. Dashboard

Flask app on port 6500 (`dashboard.py`) serving a single-page UI
(`templates/dashboard.html`) plus a JSON API. Long-running browser/AI work runs
as background jobs (`run_job`) tracked in an in-memory `jobs` dict and polled via
`GET /api/jobs/<id>`.

**Browser lock:** at most one `task_type="browser"` job per profile at a time
(`can_start_browser_task`); `task_type="api"` jobs are unlimited. The scheduler
submits through the same lock as a manual click, so the two can never collide.

The pipeline is five steps — Scrape → Review Posts → Generate → Review Comments →
Post — plus one lifecycle chip per status. All of these views read the store
(§1.4).

### 2.1 Content calendar and due times (U1)

**Every queue row says when it goes out.** `_scheduled_row_view` carries
`date`, `time_window` and `planned` (`content_calendar.planned_label`, e.g.
`Tue 11-24 morning, 8-11 PT`) from the stored row, alongside `due_at`. The row
shows `due <exact time>` once Buffer has a `due_at`, otherwise `planned
<label>`. Times are shown in Pacific with the zone named (`schpWhen`).

**The calendar** is the `📅 Content calendar` card in the Scheduled Posting
section: month and week views, previous/next, a platform filter, per-day counts
and one chip per post, coloured by group: queued (PENDING), held (HELD),
in Buffer (SCHEDULED), sent (PUBLISHED, COMMENTED, COMMENT_FAILED), failed
(FAILED). Clicking a chip shows `schpRow(detail, true)`, the queue row's own
detail with no checkbox and no Delete. **It has no write action of any kind.**
Moving a post is a later phase, because a move must go through
`redate_pending` so keys never move (DEC-033).

`GET /api/scheduled/<p>/calendar?from=YYYY-MM-DD&to=YYYY-MM-DD[&platform=C]`
(`scheduled_calendar`) returns `{items, undated, counts, groups, timezone}`.
`items` are ordered by Pacific day, then time (`due_at`, else the window's
start; none last), then platform and key; each has platform, key, state,
group, title, preview, image url, day, `due_at` or window, `time_label`,
`hold_reason`, errors and `detail`. `undated` holds rows with no day, which
the panel lists beside the grid. The day of a Buffer row comes from its
`due_at` in Pacific, not from the UTC date. It reads **local files only**: no
reconcile-on-render (unlike the queue), no Buffer or other network call, no
write (state paths are computed by `content_calendar.state_path`, so not even
a data directory is created). It therefore shows last-known state.

The route collects from `dashboard._CALENDAR_SOURCES`, a list of callables
`profile -> items`. Today there is one, every scheduled-posting state file the
profile has (`content_calendar.state_file_items`), then the app holds, then
the YouTube channel's own state (`youtube_channel.calendar_items`, V1,
§10.13). A YouTube video sits on its `publishAt` day in Pacific: uploaded
and still private reads "Scheduled on YouTube" (group `scheduled_youtube`),
past its `publishAt` (or live with none, on its upload day) reads "Sent".
`?platform=` accepts any declared channel (`channels.CHANNELS`).

*Verification anchor (2.1): 2026-11-22, branch `u1-calendar`;
`tests/test_content_calendar.py` covers the view fields for PENDING, HELD and
SCHEDULED rows, the label of all five windows, the route's range, states,
order and counts against fixture state files, a no-network guard that is
shown to fail on a real attempt, no write, and the rendered panel with no
write action. Refreshed 2026-11-22, branch `v1-youtube`: the route shows
YouTube items from `tests/test_youtube_channel.py`'s fixture state.*

---

## 3. Scraper — `post_finder.py` _(sketch)_

Selenium against the logged-in feed. Per post: extract author/text/URL/engagement
and, from the card's header lines, the relative time and the author headline
(`parse_card_header`) → `classify_ad` (promoted → blocklist → job card →
recruiter ad / one-signal job post → self-intro → company self-promotion) →
age check (older than `MAX_POST_AGE_HOURS` = 96 → `TRASH(too_old)`; an unknown
age is kept and counted in the scan log) → relevance scoring against tiered AI
keyword sets from the profile config, matched as **whole words and phrases**
(`has_term`; "ai" does not score "email") → `should_engage`.

The store record carries `likes`, `comments`, `author_headline`,
`posted_age_hours` and an estimated `posted_at` (D-066 Q1.6); the generate
input (`dashboard._write_lifecycle_input`) passes them on, with the age
recomputed from `posted_at`. Old records lack them and the evaluator reads
"unknown", never 0.

Dual-writes `ai_posts_<ts>.json` and the store, mapping each outcome to a
lifecycle state: ad/job → `TRASH(ad|job_card)`, `!should_engage` →
`TRASH(low_quality)`, engageable but URL-less → `TRASH(no_url)`, else `NEW`.

URL extraction has a clipboard-based fallback; when it fails the post is trashed
as `no_url` rather than left stuck. A large `no_url` pile is the signal that URL
extraction is degrading.

---

## 4. Comment generator — `comment_generator.py` _(sketch)_

OpenAI; never touches a browser. Input is a `{"quality_posts": [...]}` JSON file
written from the store's NEW bin. **There is no `input_file` override on the
endpoint** — the CLI (`python -m linkedin_automation.comment_generator <file>`)
is the advanced path.

`select_best_posts`: drop already-posted → cheap spam/hashtag rejects → LLM
`evaluate_post_quality` → require a URL → sort by conversation potential +
authenticity. Scores are advisory (used for ranking and style), **not** hard
gates.

**Profiles with a register (today `jeff`, D-066) work differently.**
`linkedin_register.py` holds the strategist's
`content/engagement/linkedin-register-jeff.md` verbatim (golden:
`tests/test_linkedin_register_golden.py`). The evaluator is the register's,
JSON mode at temperature 0.2, and its gate decides (verdict engage, fit ≥ 6,
substance ≥ 6, a hook). A gate skip is `TRASH(evaluator_rejected)` with the
evaluator's `skip_reason` on the record; an API or JSON error is
`TRASH(evaluator_error)`, never an engage. Passing posts are drafted highest
fit + substance + conversation_potential first. The prompt is built only from
the register (system voice, `HOOK:`, the approach instruction, a length
bucket, the numbered rules, one tone example); the old style table, persona and
topic blocks are not rendered. Validators add the register's banned words and
patterns and a 60-word cap to the existing dash, tag-question and
first-person-plural checks. The register applies when the generator holds
`platform_policy.LINKEDIN_POLICY` and the profile is in
`linkedin_register.PROFILES`; no platform id is compared.

**No fallback draft, any profile or platform (D-066 Q2.3).** If none of 3
attempts passes the validators and the relevance check, `generate_comment`
returns None and keeps the last attempt in `last_failed_attempt`; the caller
moves the post to `TRASH(generation_failed)` with that attempt in
`comment_meta`. An API error is not a generation failure and leaves the post
NEW.

Every turn-down — cheap pre-filter or LLM verdict — is written back as
`TRASH(evaluator_rejected)`. Accepted comments go through style/persona rules
and an on-topic relevance check before `mark_generated`.

Cost discipline: every paid call is appended to `api_usage.jsonl`; the
`PROJECT.md` per-session cap applies.

### 4.1 Approval: the generator's output waits for a human (E0, DEC-060)

A draft leaves the generator `GENERATED` and **unapproved**. Approval is per
item, on the record: `reviewed_at` plus `approved_hash`, the sha256 of the exact
approved text (`post_store.approve`). `post_store.is_approved(record)` is the
one shared check: `status == GENERATED`, `reviewed_at` set, and `approved_hash`
equal to the hash of the current `comment`. `approval_refusal` names the reason
when it is not (`wrong_status`, `not_reviewed`, `no_approved_hash`,
`edited_after_approval`, `no_record`).

- **Review panel.** Each card has an Approve button
  (`POST /api/comments/<p>/approve`, `{key, comment}`): the text in the box is
  the text approved. "Approve all shown (N)" states the count and asks to
  confirm; `/approve_all` refuses unless `confirm` is the JSON `true` and
  `count` equals the number of items.
- **Save stores edits only.** `/save` calls `save_edit`, which approves
  nothing, and an edit that changes the text clears `reviewed_at` and
  `approved_hash`, so the draft is back in the queue. `mark_generated` clears
  both too: a regenerated draft is a new draft.
- **Records stamped before E0** (`reviewed_at`, no hash) are not approved and
  are back in the review queue (`unapproved_reviewed_count`). A legacy
  `ready_*.json` seeds unapproved: a file is not an approval.
- `review_queue()` is the GENERATED drafts that are not approved, and
  `reviewed_count()` the approved ones, so queue + approved = the bin.

Every engagement post path calls the check at its last step before posting
and posts nothing that fails it, logging each refusal with its reason and
saying `0 posted: N not approved`:

| Path | Where |
|---|---|
| Dashboard Post route | `dashboard.post_comments`: approved only; the old "fall back to the rest of the bin" and the hand-built `comments_file` are gone |
| Scheduler `post_comments` | `Scheduler._fire_post_comments` |
| `auto_cycle` post stage | `dashboard._auto_cycle_job.run_post`. A draft the cycle just generated is never approved, so the cycle posts only what a human approved earlier |
| `comment_poster` subprocess | `LinkedInCommentPoster.approval_refusal`, re-reading the store before each comment of the TXT handoff (§5), and the `--test-url` mode; the check itself is the shared `engagement_adapter.approval_refusal_for` (§12) |
| YouTube `youtube-engage` and the panel's Post button | `youtube_engage._post_one`: a fresh read of the YouTube store and `approval_refusal` just before the insert (§11) |

*Verification anchor (4.1): 2026-11-22, branch `e0-approval-gate`;
`tests/test_approval_gate.py`, `tests/test_generate_from_lifecycle.py`
(`test_auto_cycle_posts_nothing_unapproved`).*

---

## 5. Comment poster — `comment_poster.py`

Selenium. Reads the TXT block format defined by `comment_fields.py` (one writer,
one parser, one module, so they cannot drift). All browser interaction is routed
through `human_behavior.py`. Writes `posting_progress.json` and **never the
store** (§1.5). The DOM facts behind every step are in `docs/MAINTENANCE.md`
§6–§7.

The TXT file is a handoff, not an authority (E0). The poster is only ever
given approved store records serialized to TXT, and before each comment it
re-reads the store: the URL's record must be `post_store.is_approved` and its
text must equal the text in the file, or the comment is refused with its
reason and counted `not_approved` in the run summary. `--test-url` posts only
an approved record's text; free text is refused.

Per post, in order:

1. **Ledger check.** A URL already in `posted_comments` is skipped.
   **Approval check.** `approval_refusal` against the store, as above.
2. **Navigate and classify** (`classify_navigation`, one bounded budget):
   `OK`, `UNAVAILABLE` (redirected off the activity id, or an explicit removed
   marker — recorded in `unavailable_posts`, terminal), or `UNCLEAR` (anything
   else, including an auth-wall redirect — retryable, never terminal).
3. **Ask the thread.** If a self-authored comment or the exact text is already
   there, record the URL as posted and stop. This guard does not depend on any
   of our own state being right.
4. **Like** — one exact selector, bounded in total, non-critical: a failed like
   never blocks the comment.
5. **Comment** — open the composer, type with human cadence, wait for the
   submit to *enable*, click the submit **scoped to the composer** (never
   page-wide).
6. **Verify** — poll for the comment text under the `-commentList` container.
   Only positive proof goes into `posted_comments`; anything else is a
   `failed_comments` entry plus a failure capture.

**Terminal vs transient is the design axis.** Only a positive signal marks a
record terminal (`posted_comments`, `unavailable_posts`); every ambiguous
outcome leaves it `GENERATED` for the next run.

*Verification anchor (5, approval re-check): 2026-11-22, branch
`e0-approval-gate`; `tests/test_approval_gate.py` (`test_poster_*`).*

---

## 6. Scheduler — `scheduler.py` _(sketch)_

In-process thread, no Flask imports; the dashboard injects executor callbacks.
Per-profile randomized windows for `post_comments`, `scrape`, `auto_cycle`, and
`connector` (§7), with a skip chance, a minimum gap between fires, and daily
roll of fire times. Submits through the dashboard's `run_job` + browser lock.

`_fire_post_comments` reads the store's GENERATED bin and writes
`scheduled_comments_<ts>.txt` for the poster. `_fire_connector` reads
`ConnectionTracker`'s cross-run cap directly and never submits a job for a
profile already at it (§7) — the one job type whose fire decision depends on
state outside this module.

`auto_cycle` is the third job type (Dispatch 40, replacing Dispatch 37's
separate `generate` job): unlike `post_comments` and `scrape`, it only ever
fires from the unattended tick loop when a profile's `auto_mode` is also on.
It is ONE job with ONE window: firing it submits a single async job
(`submit_cycle_job`) whose real body (`dashboard._auto_cycle_job`) runs
scrape, then generate against what the scrape produced, then post, in that
order, waiting for each stage to finish before starting the next and
stopping at the first one that fails — sequenced by the pure, module-level
`scheduler.run_auto_cycle(profile, run_scrape, run_generate, run_post)`,
which takes the three stage runners as plain injected callables and is
exactly what tests target for call-order and short-circuit behavior, with no
engine, Flask, or subprocess involved. A scrape that finds zero posts is not
a failure — the cycle still runs generate and post.

Any stage failing disables `auto_mode` on that FIRST failure (no
consecutive-failure counting — see `scheduler.report_cycle_outcome` /
`_disable_auto_mode`), writing `auto_mode_stopped_reason` naming the failing
stage. `auto_mode`'s single-toggle convenience now governs only `auto_cycle`'s
`enabled` flag; `post_comments`/`scrape` keep their own independent toggles
(Audit 36 — they can run unattended under the plain master+job `enabled`
flags, with no auto_mode involved) and their config is never written to by
`auto_mode` in either direction, same as `connector`.

**But while `auto_mode` is ON, `_tick_profile` suppresses `post_comments` and
`scrape` from firing unattended (Dispatch 41).** `auto_cycle` already runs a
scrape and a post stage itself; without the suppression, a profile with
`auto_mode` on and `scrape.enabled`/`post_comments.enabled` also true gets
the cycle's scrape/post AND the standalone jobs' own independent windows
firing — duplicated work, not a second opinion. The gate is in the tick loop
only: it reads `enabled` on both standalone jobs and skips evaluating their
windows entirely while `auto_mode` is on, but never writes to their config,
so turning `auto_mode` back off restores their own schedules exactly as
configured, with no separate re-toggle. `run_now()` bypasses the gate (same
as it already bypasses `enabled`), so a profile can still manually fire
`scrape`/`post_comments` on demand regardless of `auto_mode`. `connector` is
untouched by any of this, in both directions.

Holding the browser lock across the whole cycle, rather than taking it in
turn per stage, is possible and is what `_auto_cycle_job` does: the lock
(`can_start_browser_task`) is just whether a `task_type="browser"` job entry
is still `running`, not a literal webdriver handle, so one `run_job` call
covering all three stages (even the API-only generate stage in the middle)
holds it continuously for free. An existing config that still carries the
old `scheduler.generate` section keeps it as inert data — nothing reads it,
nothing fires from it, nothing deletes it.

### 6.1 Config isolation between profiles

> **A merged scheduler config must never alias `DEFAULT_SCHEDULER`.** One
> long-running process serves every profile, so a shared nested section is a
> cross-profile leak.

`_deep_merge` deep-copies both the base and each override value. A shallow copy
leaves any section a profile did not override as the *same object* as the
module-level default, and `toggle()`'s `setdefault(...)["enabled"] = ...` then
writes straight through into `DEFAULT_SCHEDULER`: enabling `scrape` for one
profile silently enables it for every profile that never configured one.

That is an account-safety problem, not a config bug — unexpected automated
activity is exactly what gets an account restricted. Regression coverage is in
`tests/test_scheduler.py` ("Config isolation between profiles").

### 6.2 One engine process, persisted state, honest misses, stale drafts (S1)

**One engine process.** `run.bat` runs `python -m linkedin_automation.dashboard`,
whose `main()` calls `app.run(debug=True, use_reloader=True)`. The reloader runs
the module twice: a parent that only watches files, and a serving child with
`WERKZEUG_RUN_MAIN=true`. `_should_start_engines(use_reloader, environ)` starts
the scheduler, the post drain and the first-comment drain only in the child, and
logs `Background engines started in process <pid>`. The old guard,
`not app.debug or ...`, was always true in the parent because `app.debug` is set
only inside `app.run`, so production ran two schedulers and two of each drain
(DEC-014, DEC-016). The scheduler status JSON carries `engine_pid`, the pid of the
process serving it; it should equal the logged pid.

**One predicate for tick and status.** `_job_runs_unattended(cfg, job_type)`
(job enabled; `auto_cycle` only with `auto_mode`; `scrape` and `post_comments`
not while `auto_mode` is on) gates both `_tick_profile` and `status()`. Before
S1, `status()` rolled every enabled job, so opening the page recorded a MISSED
run for jobs the tick never ran. A job `auto_mode` suppresses reports
`paused_by: "auto_mode"` and windows with `fire_at: null`, `status: "paused"`;
the dashboard shows `Paused: auto mode runs this as part of the cycle.`

**Persisted state.** `Scheduler(state_path_fn=...)`; the dashboard injects
`data/<profile>/scheduler_state.json`. It holds today's slots (job_type, window
index, window, rolled_window, rolled_date, fire_at, will_skip, status),
`last_fire` and `recent_runs`, written temp-then-`os.replace` after every roll,
fire and record (including `run_now`), and read once per profile on first
access. Slots rolled on another day are dropped; runs and `last_fire` are kept,
so MIN_GAP holds across a restart and across midnight. A missing, unreadable or
malformed file logs a warning and starts empty. With `state_path_fn=None` (every
older test) nothing is read or written.

**Roll rules.**

| Case | Result | Note on the run record |
|---|---|---|
| Fresh roll, time after now | PENDING | — |
| Fresh roll, time at or before now, window open | re-drawn uniformly in `[now, end]`, PENDING | — |
| Fresh roll, window closed | MISSED | `dashboard started after this window closed` |
| Slot loaded from the file, PENDING, time passed, window open | fires on the normal `_maybe_fire` path | — |
| Slot loaded from the file, PENDING, time passed, window closed | MISSED | `dashboard was not running at the scheduled time` |

A slot already FIRED, SKIPPED or MISSED today is loaded as such and never fires
again. MIN_GAP, the skip chance and the browser-busy wait are unchanged; a
PENDING slot deferred by them while the dashboard runs still fires late, as
before.

**Stale drafts.** `scheduler.draft_max_age_days` (default 3, top level beside
`auto_mode`, 0 disables, no UI field). `scheduler.expire_stale_drafts` calls
`PostStore.expire_stale_generated`, which moves GENERATED records whose
`generated_at` (else `updated_at`) is more than that many days old to TRASH with
reason `stale`, draft kept. Records with no or an unparseable timestamp are left
alone. Both scheduled post paths call it before selecting: `_fire_post_comments`
and the auto_cycle post stage (`dashboard._auto_cycle_job.run_post`, which reads
the full profile config because its `job_cfg` is the auto_cycle section only).
The manual Post button does not. `stale` is not in `AUTO_REASONS`, so a re-scrape
leaves it in TRASH (`_is_sticky_trash`); `restore()` returns it to GENERATED with
a fresh `generated_at`, so the next expiry does not take it straight back.

*Verification anchor (6.2): 2026-11-13, branch `s1-scheduler`;
`tests/test_scheduler_s1.py` covers the engine guard, status vs tick over 48
simulated hours, persistence across a restart, the roll rules and stale expiry.*

---

## 7. Auto-connector — `auto_connector.py` _(sketch)_

Selenium over search-result pages, iterating Connect links (not result cards).
Handles the shadow-DOM Send button via JS injection. State in
`connections/connection_tracker.json` (`ConnectionTracker`) + per-session JSON.
A stop file (`.stop_connector_<profile>`) and subprocess termination both halt
a run.

**The real config fields, measured against the code (`AUDIT_36.md` §6), not
assumed from naming.** The profile config's `connector` section has exactly
three fields the code reads: `max_daily_requests` (daily cap, default 25),
`weekly_limit` (weekly cap, default 100), `note_template` (optional note
text). **There is no "randomized session target."** A profile config was once
found carrying `daily_limit`/`session_min`/`session_max` that nothing in
`auto_connector.py` ever read (`conn.get(...)` only ever reads the three names
above) — dead config that would be tuned and believed
(`docs/PRINCIPLES.md` §2's "a silent failure is the bug" applies to config as
much as runtime behavior). Those three keys were removed from the live
profile that carried them rather than wired to a feature nothing asked for.

**Both caps are cross-run, not per-session.** `ConnectionTracker.get_remaining()`
sums every `record_sent()` ever made for that profile against the calendar
day / ISO week, read from `connection_tracker.json` — the file is the
authority, not any in-memory count. `run()` reads it and clamps
`max_requests` to `remaining` **before `setup()` ever opens a browser**: a
profile already at its daily or weekly cap returns a (non-failure) result
with zero sent and never calls `pm.create_driver` at all. Before this, the
clamp happened after `setup()`, so a capped-out profile still paid for a full
browser session that could never send anything.

**Search-URL rotation.** `connector.search_urls` (a list) is the per-profile
home for a rotating queue of search-results URLs. `resolve_search_url(profile,
explicit_url)` is the one decision point: an explicit URL (a human pasting a
fresh one, in the dashboard or on the CLI) is used as-is and never touches the
rotation; with none given, `ConnectionTracker.next_search_url(urls)` returns
the next URL and persists the advance **in the tracker file**, not memory, so
it survives a restart and wraps at the end — a single-URL list therefore
behaves exactly as it always did. Nothing else about the connector gained
"resume where I left off" state; the pointer is specifically about which URL a
run uses, not which page or which candidate within a run.

**Scheduling.** `connector` is a fourth `scheduler.py` job type (alongside
`post_comments`/`scrape`/`generate`, §6), default off, with its own randomized windows
and a `pages` field (how many search-result pages one scheduled session
paginates — deliberately half the CLI's own manual default of 10, since this
fires unattended). It goes through the same browser-task lock every other
scheduled job does. Unlike `post_comments` (queue-gated on the GENERATED bin)
or `scrape` (nothing to pre-check), `connector` is **cap-gated**:
`_fire_connector` reads `ConnectionTracker.get_remaining()` before ever
calling the executor, so a profile already at its cap never submits a job,
let alone reaches the browser factory — mirroring how a queue-empty check
keeps `post_comments` from submitting a pointless job.

---

## 8. Selector health — `selector_health.py` _(sketch)_

Runs the live DOM against `SELECTOR_REGISTRY` and reports HEALTHY/DEGRADED/BROKEN
with per-selector match counts. Exposed in the dashboard as "Check Selectors".
`docs/MAINTENANCE.md` is the repair runbook; `tools/feed_dump.py` and
`tools/connector_dump.py` dump live DOM for writing new selectors.

### 8.1 The registry covers three pages, not one

Each automation path's selectors live on a different LinkedIn page, and no single
run can reach them all. Every entry carries a `page` key, and each run filters to
its own:

| `page` | Owner class | Reached by | Result file |
|---|---|---|---|
| `feed` (default) | `LinkedInScraper` | default run | `selector_health.json` |
| `search` | `LinkedInAutoConnector` | `--search-url` | `selector_health_search.json` |
| `post` | `LinkedInCommentPoster` | `--post-url` | `selector_health_post.json` |

> **The registry is built from class constants, and that is load-bearing.** A
> selector inlined in a method body cannot be registered, so it cannot be
> watched. Every selector the automation depends on must be hoisted to a class
> constant on its owner class, and pulled into the registry from there.

### 8.2 Why the posting path is registered

The registry originally held only scraping selectors. When LinkedIn moved the
post permalink page to `data-testid` attributes, the poster's inline selectors
all went dead and every post failed — while a health check still reported
**HEALTHY**, because nothing on the posting path was registered to fail. A
monitor that does not cover the risky path turns a loud failure into a
confident all-clear, which is worse than no monitor.

The posting path is five registry entries (`post_detail`, `post_like_button`,
`comment_open_button`, `comment_input`, `comment_submit_button`), all
`page="post"`. Since E1 (§12) they are defined beside LinkedIn's engagement
adapter, `linkedin_adapter.registry_entries`, and spliced into the registry at
the same place in its order; the selectors are still the poster's class
constants. The editor and the submit button do not exist until the comment
box is opened, so they carry `requires_comment_box: True` and are checked by
`_check_comment_box()`, which opens the box and counts. **It never types and
never clicks submit**, so a health run cannot post a comment.

`comment_submit_button` is a presence check: its XPath
(`//button[normalize-space(.)='Comment']`) matches the action-bar button too.
The poster itself never uses it page-wide — it scopes the search to the
composer (MAINTENANCE §6.2).

### 8.3 Two gates: offline fixtures and the live check

Selector health has two halves, and **neither substitutes for the other**.

| Gate | Answers | Catches | Misses | Cost |
|---|---|---|---|---|
| **Offline** — `--fixture`, `dom_probe` | does the code still match the shape it was written for? | *someone edited a selector and broke the match* | LinkedIn changing its DOM | ms, in CI, no session |
| **Live** — feed run / `--search-url` / `--post-url` | does the code still match what LinkedIn serves today? | *LinkedIn changed its DOM* | nothing — but needs a browser and a human | minutes, manual |

A fixture is a frozen snapshot of a DOM shape that was once correct. Passing
against it proves the selector constants still match that shape. It proves
**nothing** about today's live LinkedIn. Conversely the live check cannot run in
CI and only runs when a human remembers to run it.

#### The offline gate

`linkedin_automation/dom_probe.py` is a pure-stdlib subset engine for CSS and the
XPath the codebase uses. `selector_health.check_fixture()` / `fixture_report()`
run the same `check_registry` logic a browser run uses, against saved HTML.

```
python -m linkedin_automation.selector_health --fixture tests/fixtures/post_box_open.html --page post
```

Fixtures live in `tests/fixtures/` (see its README) and are hand-authored
synthetic markup — never captured from a live session. `feed_healthy` /
`feed_degraded` / `feed_broken` differ by exactly one attribute each, so the gate
is asserted to distinguish HEALTHY / DEGRADED / BROKEN rather than merely "runs".

> **A selector the engine cannot parse raises `UnsupportedSelector`; it is never
> scored 0.** `check_registry` swallows browser-side errors — one bad selector
> must not abort a live run — but deliberately re-raises this one. Silently
> counting an unreadable selector as zero manufactures exactly the false
> all-clear §8.2 is about.

#### Honesty of a report (schema v2)

Every check result carries `checked` and `skip_reason`, and every report carries
`schema_version`, `source` (`live` | `fixture`) and a `not_checked` list. An entry
a run could not reach is reported as **not checked, with the reason** — never as a
silent pass and never as a failure. The gate flags are `requires_menu_open`,
`requires_comment_box`, `modal_only`.

---

## 9. Cross-cutting

- **Profiles.** `profile_manager.py` owns per-profile credentials, Chrome session
  dirs, data dirs, and config. All paths anchor to a computed `PROJECT_ROOT` —
  never `__file__`-relative, never cwd-relative.
- **Publishing-only profiles (B0).** A brand that only publishes through Buffer
  has no LinkedIn login. `add_profile(name)` with both credentials blank (None or
  `""`) stores `username: null, password: null, session_dir: null` and creates
  no Chrome session dir; exactly one blank raises `ValueError` naming it. Such a
  profile never becomes the default implicitly (first-profile rule, the
  single-profile fallback in `get_default_profile_name`, or reassignment on
  remove), because the default is what LinkedIn tools run as. `create_driver`
  and `login` raise `PublishingOnlyProfileError` ("Profile '<name>' is
  publishing-only: it has no LinkedIn login.") before any browser exists, so
  every LinkedIn entry point refuses it at the same chokepoint as the
  production guard. Scheduled-posting overlays, `resolve_scheduled`,
  `queue_rows` and `schedule_pass` never read credentials and work unchanged.
  `POST /api/profiles` takes both credential fields present and blank (a body
  without the fields is refused); the dashboard form gates it behind a
  Publishing-only checkbox, and the CLI uses `add <name> --publishing-only`.
  *Verification anchor (9, publishing-only): 2026-11-16, branch
  `b0-publishing-only`, `tests/test_profile_manager.py` B0 section.*
- **Passwords never reach the browser (F1).** `GET /api/profiles` passes each
  stored record through `dashboard._public_profile`, which drops `password`
  and adds `has_password: true|false`; the username and every other field stay.
  It is the only route that returns profile records, and the page reads
  `has_password` for its publishing-only label. There is no edit-profile route,
  so nothing ever needs the password back on the client.
  *Verification anchor (9, password): 2026-11-16, branch `f1-profile-secrets`,
  `tests/test_profile_api_secrets.py` (walks every `/api/profiles*` rule in the
  URL map).*
- **Config.** `default_profile_config.json` is deep-merged under each profile's
  `profile_config.json`, so new default keys appear without clobbering user
  values. A corrupt config falls back to the default rather than raising.
- **Identity guard (`identity_slug`).** Acting as the wrong real person cannot
  be undone, so the write paths that act on a live account verify who is logged
  in first. For LinkedIn (`csv_pipeline.verify_identity`) the comparison is the
  `/in/<slug>` segment of the resolved profile URL, **exactly** — not a
  substring, and a login or checkpoint redirect is a refusal, not a pass. A
  mismatch aborts the sweep. The expected slug comes only from profile config
  (`identity_slug`); **an empty `identity_slug` disables THIS guard**, so it must
  be set for any profile that posts. (The production access guard below reads
  the same field but has the opposite failure direction: for IT, an empty
  `identity_slug` is a refusal, not a no-op — so as of that guard,
  `identity_slug` must be set for every profile that drives a browser at all,
  not only ones that post.) X has its own fail-closed guard against the
  Buffer channel handle. See `docs/SCHEDULED_POSTING.md`.
- **Production access guard (`check_production_guard`).** A different risk from
  the one above: `verify_identity` guards against being the *wrong* account,
  live, mid-run — this guards against being the *real* one at all, before any
  browser exists. A profile *name* does not say which account it drives
  (`jeff` and `prod` can both be production; an unregistered profile resolves
  to no identity at all), so production is **declared**, in
  `PRODUCTION_IDENTITY_SLUGS` (an environment variable, not committed config —
  a LinkedIn vanity slug identifies a real person, §10), never inferred from a
  profile's name. `profile_manager.create_driver` — the one function every
  browser-driving entry point in the project funnels through — refuses
  (`ProductionAccessRefused`, exit code `EXIT_PRODUCTION_REFUSED`) if the
  resolved profile's declared `scheduled_posting.identity_slug` is either a
  listed production identity, or empty (unresolvable is not the same as known
  dev — it is refused, not assumed safe). `--allow-production` (or
  `LINKEDIN_ALLOW_PRODUCTION=1`) overrides the production case. The dashboard
  and the scheduler always pass it — both route every action through the same
  job bodies in `dashboard.py`, and that is production doing its job — so only
  an ad-hoc CLI/module run is ever refused.

  X's Buffer write path has no browser and so never reaches `create_driver`,
  which means it bypasses `check_production_guard` entirely — `verify_identity`
  (above) checks it is the *right* channel, but nothing checked it was
  *authorized to be a production one at all*. `profile_manager.
  check_declared_production(identity_slug, context, allow_production=False)`
  is the sibling for that path: same two rules, same env vars, same exception
  and exit code, but it takes an already-resolved identity_slug (X's resolves
  from `scheduled_posting.platforms.x.identity_slug`, not the flat field
  LinkedIn profiles use) rather than a profile name. It is called from inside
  `csv_pipeline.schedule_pass` — the one chokepoint every Buffer write passes
  through — **before** `verify_identity`, so a declared-production identity
  without authorization never reaches Buffer at all, not even for the identity
  check's own request. Deliberately a separate function rather than a second
  call into `check_production_guard`, so LinkedIn's guard and its exact-message
  tests are untouched by a change on a path LinkedIn doesn't use. Rationale in
  `.dev/DECISIONS.md`'s 2026-09-29 entry.
- **Per-profile master switch (`automations_enabled`).** A top-level key in
  `profile_config.json`, not under `scheduler` or `scheduled_posting`, because it
  governs both. While it is off, nothing acts for that profile:
  - **The background loops.** `pm.automations_enabled(config)` is the first check
    in each engine's `_tick_profile` (`scheduler.py`, `post_drain.py`,
    `first_comment_drain.py`), ahead of every feature flag, and in each engine's
    `run_now`.
  - **Manual jobs.** `dashboard._automations_refusal` is the first statement of
    every route that calls `run_job` or an engine's `run_now`. Those routes return
    409 with the reason before any side effect.

  `tests/test_automations_master_switch.py` fails any new job route that lacks
  the guard. An absent key is on, so a profile that never set it behaves as before.
  A present key is on only when it is `true`, so a value that does not clearly
  mean on stops things. The switch never writes an individual flag, so turning it
  back on restores exactly what was configured.

  **What it cannot stop:**
  - a job that is already running;
  - anything outside the dashboard process (CLI and `tools/` runs, another
    dashboard process).
- **Field naming.** `comment_fields.normalize_comment_fields` maps both historical
  conventions (`post_url`/`url`, `post_author`/`author`) to one canonical shape.
  Anything consuming a comment dict calls it.
- **Windows-only assumptions.** Task Scheduler (not cron), `.venv/Scripts/`,
  backslash paths in PowerShell.
- **Secrets and PII.** Secrets come from environment variables only; `.env*` is
  never committed. `data/`, DOM dumps and `api_usage.jsonl` are gitignored
  because they carry account and member content. The `*_submitdom.json`
  capture is PII-scrubbed at write (`failure_capture.scrub_pii`); the `.png` /
  `.html` page captures are raw and must never leave `data/`.

---

## 10. X / Buffer scheduled posting

X is a second platform bolted onto the LinkedIn-shaped pipeline without
reshaping it: one store per platform (§1.10), one policy module for
per-platform text rules, and one scheduling chokepoint both platforms share.
The write path never opens a browser at all; the read path (`x_finder.py`) is
scrape-only and does not post.

### 10.1 The read path — a pure function from HTML to posts

`linkedin_automation/x_finder.py`. Structurally the opposite of
`post_finder.py`: LinkedIn's scraper must **interact** with the page (open the
"…" menu, click Copy link, read the clipboard) to learn a post's URL.
`x_finder.py:158` (`canonical_permalink`) never has to — every X card's
permalink is a plain `<a href>` — so the whole parse is a pure function,
`parse_timeline(html) -> [XPost]` (`x_finder.py:292`), tested offline against
saved DOM with no browser and no session. `XTimelineFinder` (`x_finder.py:421`)
is the thin live half: navigate, scroll, hand HTML to the pure parser. Scrolling
is not optional — X virtualizes the timeline, so a harvester that scrolls first
and reads once misses everything that scrolled past; `collect()`
(`x_finder.py:450`) reads after every scroll and accumulates by permalink.

Cards nest: a quote-tweet carries two `User-Name` blocks and two avatars, and
every extractor (`_author_name`, `_posted_at`, `canonical_permalink`) takes the
**first** match inside the card, not the only one, for exactly that reason.

**What is confirmed against saved DOM vs. inferred**, per the module's own
docstring (`x_finder.py:14-52`): the card/action-row/permalink selectors and
engagement-count parsing are confirmed. `_author_name`'s `@`-split
(`x_finder.py:235`) and `parse_search_results`'s aliasing to `parse_timeline`
(`x_finder.py:314`) are marked `PROVISIONAL` — the scrubbed captures prove
structure, not real text content, and no search-page DOM was ever saved to test
against. A wrong display name costs a label, never a mis-addressed post — the
post's identity (`get_identifier`, `x_finder.py:121`) is always the permalink,
confirmed separately.

**Selector health does not reach this page yet.** `SELECTOR_REGISTRY` in
`selector_health.py` registers `x_timeline`/`x_status`/`x_search` entries
built from `x_selectors.py`'s constants (e.g. `selector_health.py:471`), but
the module's `--page` CLI flag only accepts `feed`/`search`/`post`/`composer`
(`selector_health.py:1304-1305`) — LinkedIn's four pages. There is no live or
fixture path to check an X selector through the shipped tool today; logged in
`.dev/BACKLOG.md`.

### 10.2 The write path — Buffer only, never a browser

X posts through Buffer's API; nothing on this path constructs a `webdriver`.
`csv_pipeline.schedule_pass()` (`csv_pipeline.py:776`) is the one chokepoint
every platform's Buffer write passes through, reached by the dashboard's manual
"Schedule" route, the CLI (`tools/run_scheduled_posts.py`), and the automatic
drain, per channel (§10.7). `buffer_client.create_post()`
(`buffer_client.py:431`) is the sole GraphQL mutation that actually creates a
post; `schedule_pass` is its only live caller.

**Metadata and alt text come from the declaration (P3).** `build_post_input`
and `create_post` take `metadata=None, alt_text=None` after the old
arguments. `metadata` is added under `"metadata"` only when it is not None.
A non-blank stripped `alt_text` on a post with an image makes the asset
`{"image": {"url": ..., "metadata": {"altText": ...}}}`; otherwise the asset is
`{"image": {"url": ...}}` as before, because Buffer requires `altText`
whenever the image's `metadata` is sent. `schedule_pass` passes these keywords
only for a channel that declares a `metadata_builder` or `alt_text_column`
(`channel_post_extras`), so LinkedIn and X call `create_post` with exactly the
arguments they always did. The builder runs before the image upload, and one
that raises fails the row at `prepare` with nothing hosted.

**Where the link goes is a platform decision** (`compose_for_platform`, reading
the channel's `link_placement`, §10.9), not a CSV column: LinkedIn's link is
posted as a first comment by the browser pass (Buffer's `firstComment` field is
paywalled and rejects the whole post on the free plan); X has no comment pass
at all, so the link is appended to the tweet body instead.

**`link` is the canonical name of the link slot; `first_comment_link` is an
accepted alias, forever.** `csv_pipeline.row_link(row)` reads either (the older
name wins), and every place that read `first_comment_link` — validation, the
queue, `schedule_pass`, the state entry — goes through it. `link` is not in
`COLUMNS`, because `row_key` iterates `COLUMNS` and adding it would move every
key. A row that fills both names with different values is rejected on every
channel rather than letting one win.

> **Measured, 2026-09-19 (`.dev/DECISIONS.md`).** X's `metadata.twitter.thread`
> field — a free threaded self-reply — is not paywalled the way LinkedIn's
> `firstComment` is, but a live `--create` run through the Buffer spike showed
> it **drops the base post's image**. Trading the image for a threaded reply
> was the wrong trade for this project's posts, which is why X uses
> link-in-body rather than a self-reply thread. `--thread-text` stays in
> `tools/buffer_spike.py` as the evidence for that decision, not as a path
> production takes.

**Validation is platform-aware.** `validate_row()` enforces a body limit only
for a channel that declares a `text_limit` (§10.9): X's 280 characters, the
same number as `platform_policy.policy_for(X).length.hard_max`, counted by
`counted_length()` with every URL charged at X's fixed t.co cost, not its
literal length. **`queue_rows()` validates for the row's own channel**
(`state.platform`), so an over-limit X row is rejected at queue time and written
nowhere; before P2 it validated with no channel, queued the row, and failed it
later in `schedule_pass`. A row already in state that is over the limit now
reads as `rejected` rather than `skipped`, because validation runs before the
duplicate check.

**A topic-only row is refused on a channel with a `text_limit`** (X1):
`X needs post_text: topic generation writes LinkedIn-length posts and is not
supported on X.` The generator has one voice, and its prompt is out of bounds
(DEC-005), so this is refused at queue time while a person is looking. A
topic-only LinkedIn row is unchanged. As a last check, `schedule_pass` runs
`text_limit_problem()` on the body as it will actually be sent, after
composing and before any image upload or Buffer call. A body over the limit is
`FAILED` at stage `validate`, never trimmed. `validate_row` uses the same
function, so the two checks cannot disagree. `PipelineState` takes a `platform=` argument. A channel whose
`state_path` is `legacy` (LinkedIn) keeps the original on-disk state file path
verbatim, while every other platform gets its own file — the same "isolation
is the path" pattern the post store uses (§1.10).

**`comment_pass()` refuses outright for any platform but LinkedIn** — X has no
comment pass, because the link already rode in the body; asking it to comment
would imply a browser action that makes no sense for this platform. The CLI
names this explicitly rather than trying and failing.

**Waiting rows go out in clock order (F2).** `pending_rows` and `held_rows`
order by date, then by `window_rank(time_window)` (the window's start minute
in `buffer_client.TIME_WINDOWS`, so morning, afternoon, late_afternoon,
evening, night), then by
queue time. An undeclared window name sorts after every declared one. Before
F2 the window sorted by name, so a day's evening row went ahead of its morning
row when slots were scarce.

**Re-dating queued rows (F3).** `redate_pending(profile, channel, per_day,
start=None, rng=None)` gives a channel's PENDING rows (not HELD, not
SCHEDULED or later) consecutive dates in their current order, `per_day` a day
in clock-ordered windows, from `start` (a `(date, window)` pair or a datetime)
or else the next window not yet begun. A start that has begun is refused with
nothing written. It changes only each stored row's `date` and `time_window`,
and writes the state file once, atomically. The minute is still picked at
schedule time by `bc.due_at`. **Keys never move:** `row_key` hashes the date
and window, so the stored row also gets `_queued_key` (`PINNED_KEY`), the key
it was queued under. `schedule_pass` keys each row through
`effective_row_key`, which honours the pin only when the state entry under it
pins the same key and holds the same content. Otherwise, as for a CSV that
happens to carry the field, the row is keyed from its content. The same CSV
queued again therefore still reads as already queued. Rows queued as topical
posts (R13, section 10.15) are not re-dated, and the slots they hold are
skipped, so no other row is re-dated onto one.

**Per-day counts (F4).** `per_day` may also be a callable `date -> int`, 0 to
the number of windows, so each day gets its own count; a day given 0 gets no
rows. `windows_for=None` (keyword) is an optional callable `n -> window names`
choosing which windows a day with `n` rows uses; the default is the earliest
`n`, as with an int. On the start day only windows from `start` on are used.
A count out of range, a bad window list, or 400 consecutive days placing
nothing (`REDATE_MAX_EMPTY_DAYS`) raise `ValueError` before the write. The
calendar itself lives in the caller (for Tinderbox, operator scratch), not
the app.

**Opt-in windows (F5, DEC-046).** `buffer_client.TIME_WINDOWS` declares five
windows, Pacific: morning 8-11, afternoon 12-15, `late_afternoon` 15-17,
evening 17-20, `night` 20-22. It is the lookup and validation table: `due_at`,
`validate_row` (so a CSV row) and `window_rank` accept and order all five.
`buffer_client.DEFAULT_WINDOWS` is the three a caller gets without naming
any. Everything that picks windows on its own iterates only those:
`_window_slots`, `_first_open_slot`, `_start_slot`, and `redate_pending`
without `windows_for` (cap 3, start must be a default window). With
`windows_for`, `redate_pending` may name any of the five, `per_day` may go up
to 5, and the default start is the next of the five not yet begun. So the new
windows are placed only when a caller names them, and LinkedIn, X and
Pinterest placement without one is unchanged
(`tests/fixtures/window_placement_golden.json`, generated before F5). The
dashboard's add-one-post dropdown still offers the three defaults.

`schedule_pass` refuses a direct channel (§10.16) before anything else.

*Verification anchor (10.2): 2027-01-01, branch `p1-direct-seam` (the direct
refusal); 2026-12-12, branch `r13-buffer-topical` (the
topical skip, `tests/test_topical_posts.py`); 2026-11-20, branch `f5-extra-windows`
(`tests/test_extra_windows.py`, `tests/test_window_defaults_golden.py`);
2026-11-17, branch `f4-per-day-count`
(`tests/test_redate_pending.py`); 2026-11-16, branch `f3-redate-pending`
(`tests/test_redate_pending.py`); `f2-window-order`
(`tests/test_window_order.py`); before that 2026-11-14, branch
`p3-buffer-metadata` (metadata and alt text, `tests/test_channel_metadata.py`); before that
2026-11-11, branch `x1-x-csv-drain`;
`tests/test_channel_extras.py` carries the CSV-to-createPost `link` proof and the
X queue-time limit, and `tests/test_x_drain.py` covers the topic-only refusal
and the send-time length check.*

### 10.3 Two identity guards, answering two different questions

- **`verify_identity` / `verify_channel_identity` / `verify_buffer_identity`**
  (`csv_pipeline.py:468,418,448`) — "is this the right account". For X this
  compares Buffer's own channel handle (`channel_handle`, `csv_pipeline.py:392`,
  reading `name` then falling back to `externalLink`'s last segment) against
  the configured `identity_slug`, exact after case-folding and a stripped
  leading `@`. This is the Buffer-channel analogue of LinkedIn's browser
  profile-URL check (§9) — same shape, different surface, because X has no
  browser session to read a URL from.
- **`profile_manager.check_declared_production`** (§9) — "was this run
  authorized to touch a declared-production identity at all". A different
  axis entirely: a *correctly configured*, genuinely-production X channel
  passes `verify_identity` every time. `check_declared_production` is what
  refuses it without `--allow-production`, called inside `schedule_pass`
  before `verify_identity`, so a refused identity never reaches Buffer even
  for the identity check's own request.

Both checks run; neither substitutes for the other.

### 10.4 Config resolution — LinkedIn is flat, every other platform is an overlay

`profile_manager.resolve_scheduled(profile_name, platform)`
(`profile_manager.py:669`) is the one place `(profile, platform)` becomes
usable settings (`api_key`, `channel_id`, `identity_slug`, `drain`).
**LinkedIn resolves exactly as it always has** — the flat `scheduled_posting.*`
fields, key from the bare `BUFFER_API_KEY`, missing key tolerated (`api_key`
comes back `None` rather than raising, since resolving a channel id must not
fail on an unrelated variable). **One exception (L1, DEC-118):** a profile may
name its own LinkedIn key with the optional flat
`scheduled_posting.buffer_api_key_env` (`_flat_key`), so one install posts to
LinkedIn accounts in different Buffer accounts (jeff: `BUFFER_API_KEY_JEFF`).
Absent or blank is the bare variable exactly as above, and the golden fixture
is unchanged. A name set is held to the same rule as an overlay's: outside it,
`ScheduledConfigError` without reading or echoing it; inside it but unset or
blank, `ScheduledConfigError` naming the variable. A set name never falls back
to `BUFFER_API_KEY`, which is another account's key. Every LinkedIn Buffer call
(dashboard queue, reconcile, preflight, connection test, Schedule job, post
drain, CLI schedule and comment pass, top-up, topical, mirror, books) passes
`resolved["api_key"]` explicitly; `tests/test_linkedin_key_env.py` holds a
sentinel in `BUFFER_API_KEY` and asserts at the transport that it never goes
out for such a profile. The settings form shows LinkedIn's key name editable;
saving `BUFFER_API_KEY` or blank stores blank. **Every other platform requires its own
`scheduled_posting.platforms.<platform>` overlay** naming its own
`buffer_api_key_env`, and raises `ScheduledConfigError` if the overlay, the key
variable name, or the variable's value is missing — there is no fallback to
LinkedIn's flat fields. The named variable's value goes to Buffer as the Bearer
token, so only `BUFFER_API_KEY` or `BUFFER_API_KEY_<SUFFIX>` is ever read: any
other name raises here, whether it came through the dashboard or a hand edit. An unknown platform with no overlay is an error, not a
silent LinkedIn default: returning LinkedIn's channel for a typo'd platform
name would publish X content to LinkedIn, unrecoverably and silently.

A direct channel (§10.16) has no Buffer settings: `resolve_scheduled` refuses
its id before reading any overlay.

*Verification anchor (10.4): 2027-01-01, branch `p1-direct-seam` (the direct
refusal, `tests/test_direct_publish.py`); 2026-12-30, branch
`l1-linkedin-key-env`; `resolve_scheduled` and `_flat_key` in
`profile_manager.py`, `tests/test_linkedin_key_env.py`,
`tests/test_scheduled_resolver.py`.*

### 10.5 Multi-account Buffer caching

`buffer_client.get_channel`/`scheduled_slots` used to cache on `channel_id`
alone, which is a cross-account leak the moment a second Buffer key exists: the
same channel id under a different key would silently serve the *first* key's
channel, org id, and slot count. `_key_fingerprint(key)`
(`buffer_client.py:309`) — a 12-hex SHA-256 prefix, never the raw key, since
cache dicts get logged and repr'd — is folded into both cache keys so two
accounts' reads can never cross. `clear_caches()` (`buffer_client.py:335`) is
the reset used by tests and forced refreshes.

### 10.6 Platform policy — text rules, not posting rules

`platform_policy.policy_for(platform)` (`platform_policy.py:363`) is the
generator's per-platform contract: length unit and ceiling (`LengthPolicy`),
whether exceeding it makes a draft literally unpostable (X, 280 chars, a hard
API limit) or merely too long to be good (LinkedIn, a quality heuristic), and
voice. **There is no default** — an empty or unrecognized platform raises
`UnknownPlatform` rather than falling back to LinkedIn's policy, because a
silent LinkedIn default here would generate LinkedIn-voiced text for X and pass
every automated gate on the way out. This is the same "refuse rather than
default" shape `resolve_scheduled` (§10.4) and the identity guards (§10.3) all
share.

### 10.7 The post drain covers every channel (X1)

The drain (`post_drain.py`) feeds HELD rows, never PENDING ones, into Buffer as
slots free up. **One check covers every channel in `channels.REGISTRY`** that
holds rows for the profile, and each channel uses its own state file
(`_drain_held_rows(profile, platform)`), its own Buffer channel
(`_scheduled_channel_id(profile, platform)`) and its own key. The switch, the
interval, the busy check and the master switch stay per *profile*.

**The gate runs before any Buffer call, the slot read included.** For each
channel with held rows, the check calls `gate_fn` (`dashboard._drain_gate`):
`pm.resolve_scheduled(profile, platform)`, then `_production_gate`, the same
`check_declared_production(..., allow_production=True)` the Schedule button
applies to `BUFFER_HANDLE` channels. Only then does it read slots with that
channel's key. Missing settings, a missing key variable, or an empty identity
are recorded as an `error` run naming the platform, and nothing goes to Buffer.
A declared-production identity proceeds, exactly as it does through the
Schedule button (DEC-013): the dashboard is production doing its job (§9).

**One feed job per profile, not per channel.** Every channel with room goes
into one `submit_feed(profile, feeds)` call, so one `post_drain` job
(`_drain_feed_profile_job`) runs `_drain_feed_job` for each channel in turn. A
job per channel would be refused by the per-profile busy check, and the second
channel would wait out a whole interval. Each channel re-reads its slot count
(`max_age=0`) before its pass, so two channels in one Buffer organisation never
over-send. One channel failing does not stop the next.

**`_drain_feed_job` is the Schedule button's steps for HELD rows.** It resolves,
builds `PipelineState(profile_name=..., platform=...)`, applies
`_production_gate`, reads slots, and calls `_gated_schedule_pass`, the helper
`_scheduled_schedule_job` also uses. That helper is `schedule_pass(...,
platform=, identity_slug=, key=, allow_production=True)`, with the same
refusals. There is one copy of the gate, not two. Since D-022 the helper runs
under the channel's publisher lock and re-reads the state first (§10.11).

`recent_runs` entries carry `platform`; `status()["held_count"]` is the total
across channels; the panel's slot count is read for the first channel holding
rows, gated the same way. The toggle accepts a profile whose only configured
channel is X.

The drain iterates `channels.REGISTRY`, so a direct channel (§10.16) is never
drained.

*Verification anchor (10.7): 2027-01-01, branch `p1-direct-seam` (the drain's
channels exclude `channels.DIRECT`, `tests/test_direct_publish.py`);
2026-11-11, branch `x1-x-csv-drain`;
`tests/test_x_drain.py` asserts channel and key on the recorded Buffer calls.*

### 10.8 What is not covered here

`docs/SCHEDULED_POSTING.md` is the operator runbook for this path. It predates
most of the X work. It now covers X's `post_text` requirement, X's length
limit and the drain feeding X, but not yet the CLI's `--platform` or
`--allow-production` flags on the schedule pass.

### 10.9 Platform ids and the channel registry

**One spelling of every platform id.** `linkedin_automation/platforms.py`
defines `LINKEDIN`, `X`, `PINTEREST`, `YOUTUBE`, `ALL` and `DEFAULT`
(`ALL` is the Buffer and engagement ids; YouTube is not in it, §10.13). The older names
(`platform_policy.LINKEDIN/X`, `post_store.LINKEDIN/X`,
`csv_pipeline.X_PLATFORM`, `profile_manager.SCHEDULED_DEFAULT_PLATFORM`) are
imports of it, not second definitions.

**A publishing channel is a declaration in `linkedin_automation/channels.py`.**
Shared publishing code reads the declaration's fields and never asks which
channel it is. The fields are:

| Field | LinkedIn | X | Pinterest | Read by |
|---|---|---|---|---|
| `label` | LinkedIn | X | Pinterest | validation and settings messages |
| `link_placement` | `first_comment` | `body` | `metadata` (the pin's `url`) | `compose_for_platform`, the queue's `first_comment` flag, the CLI's comment pass |
| `text_limit` | none | 280 chars, a URL counts 23 | 500 chars, a URL counts its length | `validate_row` (length, and refusing topic-only rows), `schedule_pass`'s send-time check, both through `text_limit_problem` |
| `identity_check` | `ungated` (the browser checks the account at comment time) | `buffer_handle` | `buffer_handle` | `verify_identity`, `schedule_pass`'s production gate and identity guard, the dashboard's account header, settings view and schedule job |
| `config_layout` | `flat` | `overlay` | `overlay` | `resolve_scheduled`, the settings view and save |
| `key_env` | `BUFFER_API_KEY`, unless the profile's flat `buffer_api_key_env` names another (DEC-118) | each profile's overlay names it | each profile's overlay names it | `resolve_scheduled`, the settings view and save |
| `state_path` | `legacy` | `platform_dir` | `platform_dir` | `PipelineState` |
| `reconcile_statuses` | `sent` | `sent`, `error` | `sent`, `error` | `reconcile_published` |
| `extra_columns` | none | none | `title` (required, 100), `alt_text` (500), `board` (required) | `row_key`, `unknown_columns`, `validate_row`, the dashboard form route |
| `metadata_builder` | none | none | `_pinterest_metadata` | `schedule_pass`, through `channel_post_extras`: its result is createPost's `metadata` |
| `alt_text_column` | none | none | `alt_text` | `schedule_pass`, through `channel_post_extras`: the column's stripped value is the image's `altText` |
| `image_required` | no | no | yes | `validate_row` (`<label> needs an image: every pin is an image.`) |
| `board_lookup` | no | no | yes | `queue_rows` (the board list is required), `schedule_pass` (boards read once per pass, row resolved), the dashboard's CSV queue route (§10.10) |
| `publisher` | `buffer` | `buffer` | `buffer` | `REGISTRY` is built from it (Buffer channels only); `youtube_channel` refuses unless YouTube is `youtube_api` (§10.13) |

**Only fields something reads are declared.** The rest of the design
(`media`, `drain`) arrives with the phase that first reads it; see
`PLATFORM_REFACTOR.md` in the strategy repo. The design's `build_metadata`
and `lookups` arrived in P3 as `metadata_builder` and `board_lookup`.

`config_layout` and `key_env` are checked against each other when a channel is
declared: a flat channel must fix its key, and an overlay channel must not.

**Extra columns and row identity.** `extra_columns` is a tuple of
`ExtraColumn(name, required=False, limit=None)`; a duplicate name is refused at
declaration. Pinterest (P5) is the first shipped channel that declares any. For
a channel that does:
- `validate_row` rejects a missing or whitespace-only required value, and a
  stripped value longer than `limit` characters, naming the channel, column,
  length and limit. It is never truncated.
- `unknown_columns` does not report `link` or the channel's declared extras;
  everything else is still reported, and an undeclared column never affects a key.
- `row_key(row, platform)` hashes the seven base slots exactly as before (the
  link slot through `row_link`), then appends `\x1e` and the sorted
  `name=value` pairs of the non-empty extras, and only if there is at least one.
  Every existing LinkedIn and X row therefore keeps its key; rows with every
  extra empty equal their base key; declaration order does not matter. A caller
  must pass the channel for the key to include extras: `queue_rows` and
  `schedule_pass` do. The dispatch left the seven other no-platform sites (the
  dashboard's `PipelineState(profile_name=...)` constructions and
  `first_comment_drain.py`) to P4.
- The dashboard form route stores exactly `COLUMNS`, plus `link` and the route
  channel's extras only when the request body fills them.

**An undeclared name gets the old non-LinkedIn branch.** `channels.resolve()`
returns the declaration, or for any other name `channels.undeclared()`. That
reproduces what every site's `else` did before the registry existed, so routing
through it changed nothing.

The dashboard's `_req_platform` validates against `channels.REGISTRY`, not the
comment generator's `platform_policy.PLATFORMS`. A channel that is only
published to never needs a voice.

**The scheduled-posting panel is rendered from the registry (P4).** `GET /`
renders `templates/dashboard.html` through Jinja with `channels`, a list of
`{id, label, config_layout, extra_columns}` from `channels.REGISTRY` in
registry order (`dashboard._page_channels`). The platform pills are one button
per entry, the page's `SCHP_CHANNELS` is the same list, the default platform is
its first id, and the settings and identity lines read labels through
`schpChannel(id)`. The queue payload's `config` carries the channel's `label`
and `config_layout`, so the unconfigured banner (`schpPaintConfigWarn`) names
the channel and shows the flat-only identity line without a platform id in the
page. A declared channel therefore appears in the panel with no template change.

**Two tests hold this:**
- `tests/test_channel_registry.py` parses `linkedin_automation/` and `tools/`
  and fails on any branch on a platform id outside `platforms.py` and
  `channels.py`. A branch means a comparison, a `case`, `startswith`, or a
  dict-literal dispatch keyed by ids. It allows three named exemptions:
  - `post_store.py`, the engagement store;
  - `tools/x_dump.py`, X discovery;
  - `tools/buffer_spike.py`, the spike.

  It also fails if an exemption goes stale.
- `tests/test_platform_golden.py` runs real scheduled-post rows (scrubbed) and
  synthetic rows through the publishing path, under each declared and
  undeclared name. It compares the output against a capture taken from the
  code before the registry existed. `tests/test_channel_extras.py` additionally
  recomputes every golden row's `row_key` with and without a channel.

*Verification anchor (10.9): 2026-11-14, branch `p5-pinterest`; the golden's
undeclared probe is `mastodon` since P5's rename commit (DEC-021), otherwise
unchanged from P1; `tests/test_channel_metadata.py` asserts the P3 fields on
the captured createPost input; `tests/test_dashboard_registry.py` renders the
three shipped pills and a test channel's, and drives its settings, CSV and
banner. Refreshed 2026-11-22, branch `v1-youtube`: the `publisher` field;
`tests/test_channel_registry_golden.py` pins every Buffer channel's fields
to their values before it. Refreshed 2026-11-26, branch `i1-instagram-buffer`:
I1's five fields (§10.14) are popped at their defaults and Instagram is
pinned in full. Refreshed 2027-01-01, branch `p1-direct-seam`: D-065's
`image_max_bytes` and `thread_column` are popped at None for every Buffer
channel; `channels.DIRECT` holds Bluesky and Threads and `resolve` returns
them (§10.16).*

### 10.10 Pinterest (P5)

Pinterest is a declaration (`channels.PINTEREST`, after X in `REGISTRY`), not a
branch. A pin goes through the same `schedule_pass`, the same `BUFFER_HANDLE`
identity check and the same production gate as an X post.

**The CSV.** `post_text` is the pin description (top-level `text`, at most 500
characters). `title` (required, at most 100), `board` (required), `alt_text`
(at most 500), `link` (or `first_comment_link`) and `image_path` (required: every
pin is an image). A topic-only row is refused, as on X. Nothing generates pin
text; `platform_policy` has no Pinterest entry.

**The createPost input** is the shape `pin.publisher` sends
(`buffer_publisher.build_create_post_input`): `text` is the description, the
link never enters it; `metadata = {"pinterest": {"boardServiceId", "title",
"url"}}`, `title` and `url` only when filled, from `_pinterest_metadata`, which
refuses a blank board; the asset is `{"image": {"url", "metadata": {"altText"}}}`
when `alt_text` is filled. `mode`, `schedulingType` and `dueAt` follow this
repo (`customScheduled`, `automatic`, the row's window).

**Board lookup.** `buffer_client.channel_boards(channel_id, key, session)` runs
`pin.publisher`'s `GetChannelBoards` query and returns `[{id, serviceId, name}]`.
It is never cached. `resolve_board(boards, name)` is pure and exact: case and
whitespace count, so the row's `board` is matched unstripped. It returns the
board's `serviceId`, never Buffer's `id`. No match raises `BoardNotFound`
listing every board name; two matches raise `BoardAmbiguous`.

- `queue_rows(..., boards=)`: a `board_lookup` channel with no board list raises
  `BoardLookupUnavailable` before anything is written. A row whose board does
  not resolve is rejected with the resolver's message.
- `schedule_pass(..., fetch_boards=)`: after the identity gate and before any
  upload, the boards are read once per pass (default `bc.channel_boards` with
  the pass's key and session). A failed read raises `BoardLookupUnavailable`
  (`Nothing was created`). It subclasses `IdentityRefused`, so every caller
  that stops on an identity refusal stops on it (DEC-022). A row whose board no
  longer resolves is `FAILED` at stage `board` (`STAGE_BOARD`), after
  validation and before the HELD slot check, with no upload and no createPost.
- The dashboard's queue route (`scheduled_add_rows`) reads the boards with the
  profile's resolved Pinterest channel and key and passes them to
  `queue_rows`. A missing config or a failed read refuses the whole upload with
  the error, and nothing is written. The drain and the Schedule button pass
  nothing new: `schedule_pass` reads the boards itself.

**Profile config.** `scheduled_posting.platforms.pinterest = {buffer_channel_id,
identity_slug, buffer_api_key_env, drain}`, an overlay like X's (§10.4). The
identity is the Buffer channel's `name`, which for a Pinterest channel is the
account's handle. The overlay's `drain` value is resolved but nothing reads it
yet: the drain switch is per profile (§10.7).

**One publisher per channel.** `pin.publisher` also publishes to Pinterest
through Buffer. Once this repo posts pins to a channel, `pin.publisher`'s
scheduled task for it (`PinPublisherBufferDrain`) stays Disabled: two
publishers draining one channel would double-post.

*Verification anchor (10.10): 2026-11-14, branch `p5-pinterest`;
`tests/test_pinterest.py` compares the captured createPost input with
`pin.publisher`'s shape and covers board lookup, the row rules, identity and the
drain.*

### 10.11 Headless top-up and the publisher lock (F6, DEC-048)

`linkedin_automation/topup.py`, run as `tools/run_scheduled_posts.py topup
--profile P --platform C [--reserve N] [--dry-run] [--log-file F]`, is the one
headless path that sends **PENDING** rows to Buffer. A Windows task
(`tools/setup_topup_task.ps1`, 07:00, 13:00 and 21:00 local) runs it; the
dashboard does not need to be open. In order, it:

1. resolves the channel with `pm.resolve_scheduled` (no key fallback) and reads
   the overlay's top-up config (`topup_config`): `approved_boards`, `cadence`
   and `topup_reserve` (default 2) in `scheduled_posting.platforms.<C>`.
   Missing `approved_boards` or `cadence` is a refusal, never a default;
2. applies `check_declared_production(..., allow_production=False)`: a
   declared-production identity is refused (exit 3);
3. refuses while the post drain is on for the profile (the engine's
   `drain_config(...)["enabled"]`) or the overlay's own `drain` is truthy;
4. takes the channel's publisher lock and re-reads the state under it;
5. reads `scheduled_slots(max_age=0)`; `N = free - reserve`; `N <= 0` is a
   clean exit 0;
6. if the first PENDING row's window has begun, re-dates every PENDING row
   with `redate_pending` and the cadence (`Cadence.per_day`,
   `Cadence.windows_for`), from the first window that has not begun and is after
   the last SCHEDULED `due_at` (DEC-033: keys and order do not move);
7. walks PENDING rows in `_waiting_sort_key` order. A row on a board not in
   `approved_boards`, or not resolvable in `channel_boards` (read once), or
   whose link fails `link_problem` (2xx only, no redirect hop since redirects
   are not followed, a title that is present and neither "Redirecting..." nor
   "Page not found"), is skipped, stays PENDING, and the next row takes its
   place. Each URL is fetched once per run;
8. sends the chosen rows one `schedule_pass` call at a time (`max_new=1`, the
   boards read in step 7 injected) and stops at the first row that does not
   come back SCHEDULED (exit 1);
9. prints and logs one summary line: free, reserve, N, scheduled, skipped with
   reasons, re-dated count, the last Buffer due time, the first pending slot.

`--dry-run` does steps 1 to 7 on a copy of the state whose `save()` is a no-op:
no Buffer write and no state write. It reads slots and boards and fetches
links, and prints what it would send.

**The publisher lock** (`publisher_lock.channel_lock(state_path, holder)`) is an
OS byte-range lock on `<state file>.lock` (`msvcrt` on Windows, `fcntl`
elsewhere). The OS drops it when the holder dies, so a crash never leaves a
channel locked. It never waits: the second publisher refuses with the holder's
name. `topup` holds it for its whole run. `dashboard._gated_schedule_pass`
(the Schedule button and the post drain's feed) holds it around
`schedule_pass`, after `PipelineState.reload()`, and first drops rows that
changed since the job read them (`_rows_still_schedulable`): a row now
scheduled, a row stored differently, or a row pinned to a key it no longer
hashes to. Without that, a stale copy of a row a top-up had re-dated would hash
to a new key and be posted a second time. The CLI's `schedule --csv` pass does
not take the lock.

`post-due` and `direct-queue` (§10.16) take the same lock on a direct
channel's state file.

*Verification anchor (10.11): 2027-01-01, branch `p1-direct-seam` (post-due
refused while the lock is held, `tests/test_direct_publish.py`); 2026-11-20,
branch `f6-topup`;
`tests/test_topup.py` covers N and the reserve, order, each board and link
failure, the overdue re-date, both directions of the lock (a drain and a
Schedule-button job run from inside a live top-up are refused), the
read-then-top-up interleaving, the drain-on refusal, a dry run against a
snapshot, missing config, and the task script parsed (never run) by
PowerShell's parser.*

### 10.12 Books and app holds (F7)

`linkedin_automation/books.py` moves the Tinderbox operator flow (DEC-042,
DEC-043, DEC-044, scratch `tinderbox_map.map_all`, `ops6.round_robin`,
`ops7.plan`) into the app. A channel opts in with
`scheduled_posting.platforms.<C>.books`: `content_root`, `series_order`,
`csv_board_series` (series whose CSV `board` is used), `board_map`
(`source_id -> board` for the rest) and `link_keep_prefix_series`. A channel
without it is refused by these commands; nothing else reads it. The app never
reads `$STRAT`: the board maps were copied into the overlay.

**Identity and dedupe.** A pin is its `pins.csv` `source_id`. State rows carry
no source id, so a state row is matched to a pin by its resolved `image_path`
(`PinIndex.pin_of_row`, case and separator folded). A pin in the state file in
any state, or in the hold file, is never queued again; two pins sharing an id
refuse the whole run.

**Mapping.** Order within a series: one cover per book (books in name order),
then round-robin across its books in file order. Board: the CSV board for a
`csv_board_series` pin, else `board_map`; it must be approved and resolve on
the channel's live board list (`topup.board_problem`, boards read once per
run). Link: a `link_keep_prefix_series` pin uses its CSV link; any other uses
`/books/<folder minus its series prefix>`, never the prefixed form
(DEC-043(2)); it must pass `topup.link_problem` (each URL fetched once). Then
`validate_row` on a provisional slot.

**Queueing.** Passing pins are queued PENDING with `queue_rows` (boards
injected) on the provisional slot, interleaved into the pending queue by
`merge` (the round-robin across `series_order`, existing rows emitted in their
own order: `ops7.plan`), then the whole pending queue is re-dated with the
overlay `cadence` from the first window after the last SCHEDULED `due_at`, via
`redate_pending(..., order=)`. `order` is an optional list naming every
PENDING key once; without it `redate_pending` is unchanged. After the re-date
the module asserts the pending order is the merged order and the existing
rows' relative order is unchanged; keys are pinned as in DEC-033.

**Holds** (`linkedin_automation/holds.py`, the only writer) live in
`<state dir>/pin_holds.json`, keyed by source id, each with the full source
row, the mapped row, `kind` (`board`, `link`, `review`, `operator`), reason,
`held_at` (kept across updates) and `checked_at`. **Held pins are not in the
state file**, so `topup`, `pending_rows` and every state reader are
unchanged, and `csv_pipeline` has no new state. A failing pin goes to holds;
`recheck-holds` re-runs the checks on `board` and `link` holds; `review` and
`operator` holds move only by `release-hold`, which re-runs the checks (a pin
that still fails stays held under the failing check's kind). The state is
saved before the hold file, so a crash between leaves a pin queued and still
listed as held, which dedupe reads as present.

**Commands** (`tools/run_scheduled_posts.py`): `books`, `holds`, `add-book`,
`recheck-holds`, `release-hold`, `hold`, each with `--dry-run` where it
writes. Each resolves the channel (`pm.resolve_scheduled`), runs the
production gate, and holds the channel's publisher lock (§10.11) for the whole
run, so it and `topup`, the drain and the Schedule button refuse each other.
A dry run works on copies whose `save()` is a no-op. **None writes to
Buffer**; `topup` sends what they queue.

**Dashboard.** `GET /api/scheduled/<p>/books` (books and holds, or
`configured: false`), `POST .../books/add`, `.../holds/recheck`,
`.../holds/release` call the same functions. A POST writes only with
`"confirm": true`; otherwise it is a dry run returning the plan, which the
Books and holds card shows in a confirm dialog first. The calendar's sources
include the hold files, so held pins appear in its `undated` side list.

*Verification anchor (10.12): 2026-11-22, branch `f7-books`;
`tests/test_books.py` covers config refusal and validation, parity with the
scratch mapper on two real books' structure (`tests/fixtures/books`), board,
link and row failures to holds, the round-robin and merge, the re-date keeping
keys and order, dedupe across states and holds, dry runs against a snapshot,
the lock both ways, the routes' confirm and lock, and the calendar's held
list.*

### 10.13 YouTube Shorts (V1, DEC-058, DEC-059; layouts V3, DEC-069)

YouTube is a channel of the platform, published through the YouTube Data API
rather than Buffer. `channels.YOUTUBE` carries `publisher=youtube_api`; every
other channel carries the default `buffer`. `channels.REGISTRY` is the Buffer
channels only, so the queue, the drain, the Schedule button and the panel's
pills never see YouTube. `channels.CHANNELS` (and `channels.get`) holds all
four. `channels.resolve("youtube")` still answers the old else-branch, so no
Buffer site changed. `tests/test_channel_registry_golden.py` pins every field of
the three Buffer channels to their values before V1.

**Code.** `youtube_api.py` is the only module that imports Google: credentials
from the stored token, the refresh, `channels.list mine`, one resumable
`videos.insert`, one `thumbnails.set`, and the installed-app consent. It never retries: an upload
error stops the run. `youtube_channel.py` holds the rest, ported from
video-publisher (reference only, not imported).

**Scopes (Y1-S, D-032).** `tools/youtube_auth.py` mints a new token with
`youtube_api.SCOPES`: `youtube.upload`, `youtube` and `youtube.force-ssl` (the
only scope Google's comment endpoints accept). It stores the scopes Google
says it granted (`granted_scopes`, else what the flow asked for) and prints a
NOTE if force-ssl was not granted; its channel check and its refusal of a
wrong channel are unchanged. A stored token is always built and refreshed
with **its own stored scopes**, never the constant, because a refresh naming
a scope the token was never granted fails `invalid_scope` and would stop every
upload. A token that records no scopes (teratomahouse's) is built with
`LEGACY_SCOPES` (`youtube.upload`, `youtube`), the request it sent before.
`yt.comment_scope_problem(profile)` is the comment gate (§11).

**Credentials from video-publisher (R17, DEC-103).** `youtube_auth.py
--from-video-publisher` (mutually exclusive with `--client-secrets`) reads
`<vp_root>/config/accounts.yaml` through `yt.vp_youtube_account(cfg)`: exactly
one `platform: youtube` account whose `brand` is `vp_brand`, whose
`channel_id` is the profile's, with non-empty `client_id`, `client_secret` and
`refresh_token` (the key names video-publisher's `src/config.py` and
`src/platforms/youtube.py` read). Anything else refuses before a Google call,
naming account ids and key names only. The credentials are built with
`LEGACY_SCOPES`, the scopes video-publisher refreshes with, and refreshed. If
Google refuses the refresh, the installed-app consent runs with a client
config built in memory (`youtube_api.run_consent_with_client`,
`InstalledAppFlow.from_client_config`); no secrets file is written. Both
routes then share the no-refresh-token refusal, the channel check, the store
and the force-ssl NOTE. On the refresh route the stored scopes are what Google
reported for the refresh, else `LEGACY_SCOPES`, so the NOTE prints unless
Google says the token holds force-ssl.

**Consent re-auth for a video-publisher brand (D-062 Y3-A).** A refresh
cannot add a scope, so `--from-video-publisher` alone never yields
force-ssl. `--consent` (an argparse error without `--from-video-publisher`)
skips the refresh and runs `run_consent_with_client` with the brand's client
and the full `SCOPES`; the channel check, wrong-channel refusal, store and
NOTE are the shared path. `token_problem` and `comment_scope_problem` name
`--from-video-publisher` (with `--consent` for the comment refusal) when the
profile's overlay loads, `--client-secrets <path>` as the alternative, and
the file route only when the overlay does not load.

**Missing root (R7).** `intake` and `schedule` refuse before any Google call when `content_root` is not a folder: `content_root <path> is not available. Is Google Drive for desktop running and signed in?` The publishing view shows that line as its intake note.

**Engage reserve (R9, DEC-088).** `schedule` (and its dry run) stops before an upload when today's used units plus `upload_units` plus `thumbnail_units` would exceed `daily_limit - engage_reserve`: `quota: N of L used; next upload would leave under the R kept for comments; stopping`. `0` disables it. Comment, find, draft and discovery checks (`quota_refusal` in `youtube_engage`) ignore it. The publishing view's `uploads_left` counts against `daily_limit - engage_reserve`.

**Quota groups (R18, DEC-107).** YouTube's 10,000 units a day are per Google
Cloud project, so profiles whose tokens come from one project set the same
`quota_group` (`[a-z0-9-]+`) and share `data/_quota/<group>/quota_ledger.json`.
`load_quota` returns a `GroupLedger` for them and a plain dict, as before, for a
profile with no group. `quota_used` re-reads the group file on every check, so a
run already open sees what another profile spends. `charge` re-reads, checks the
daily limit and writes in one hold of the group's OS lock
(`quota_ledger.json.lock`, waited for at most 30 s in total); a charge refused
there leaves an upload `queued`, since nothing was sent. The comment reserve is
checked against the group total, but not inside the lock: two uploads starting
in the same instant can dip into the reserve, never past the daily limit. Each
entry names its `profile`. The first charge folds in each member's own ledger
once (`migrated` lists them), date by date; a profile that joins later is folded
in then. The per-profile files stay, unused. Reads write no ledger. Status, dry
runs, refusals and the dashboard panel name the group and its members. The
project is the number before the `-` in the token's `client_id`: two different
OAuth clients with the same number spend the same quota.

**Shared content folder (R18b, DEC-107).** Two profiles may read one
`content_root` only with different `item_prefix` values; config load refuses
both otherwise, naming them (paths are compared normalized). Intake ignores the
other profile's `<prefix>-NNN-<slug>` folders without a line. A folder that
belongs to no profile still gets its `SKIP` line.

**Config.** `scheduled_posting.platforms.youtube` of a profile:
`vp_brand`, `vp_root`, `channel_id`, `content_root`, `publish_time`, `tz`,
`per_day`, optional `quota {daily_limit, upload_units, comment_units,
thumbnail_units, engage_reserve}` (10,000 / 1,600 / 50 / 50 / 1,500 by default), `category_id` (27) and `quota_group`. Unknown keys are refused. The
profile must be registered. `topfive` is publishing-only, automations off.
`benchwarmer` (Benchwarmer Genius, R17, DEC-103) is publishing-only with
`automations_enabled: false` set explicitly (absent reads as on), YouTube only,
no `engagement`: `vp_brand: benchwarmer`, channel `UCFwZMmJ1GQdiizTBf4VPpBw`,
`content_root: I:/My Drive/ready-to-publish` (the aifilmtools Drive),
`item_prefix: TO`, `video_suffix: ["-vertical-post.mp4", "-vertical.mp4"]`,
`metadata_format: title_sections`, noon Pacific, one a day. Its files are
under the gitignored `data/`; `tests/test_youtube_auth_vp.py` pins the shape.
`blockchainotter` (Blockchain Otter, R18b, DEC-107) is the same shape:
`automations_enabled: false`, no `engagement`, `vp_brand: blockchainotter`,
channel `UCEEIiYsQOlglxwQ6yHezBgg`, `item_prefix: CO`, its own subfolder of Top
Five's folder (`content_root: H:/My Drive/ready-to-publish/blockchain-otter`),
`video_suffix: ["-vertical-post.mp4", "-vertical.mp4"]`, `metadata_format:
title_sections`, noon Pacific, one a day. `topfive` and `blockchainotter` are
in `quota_group: project-a`, `benchwarmer` in `project-c`, `teratomahouse` in
none. `tests/test_youtube_quota_group.py` pins the shape.
Three optional layout keys (V3) say how the profile's content folder is laid
out; each default is the topfive layout:

| key | default | teratomahouse |
|---|---|---|
| `item_prefix` (letters only) | `C` | `TH` |
| `video_suffix` (ends in `.mp4`; a string, or a list tried in order, first match wins) | `-vertical.mp4` (Top Five's live config: `["-vertical-post.mp4", "-vertical.mp4"]`) | `-vertical-post.mp4` |
| `metadata_format` (a string, or a list: the first layout that yields fields wins) | `shorts_section` | `title_sections` (Top Five's live config: `["shorts_section", "title_sections"]`) |

A bad value refuses at config load. The metadata format is only ever what the
config says (a list tries each in order; when none yields fields the skip reason
names every layout tried); nothing detects it from a file, and each parser skips a file in
the other layout (`no YouTube Shorts section in youtube.md`, `youtube.md has
no ## Title section`).

**Files**, under `data/<profile>/youtube/`, all written temp-then-rename:
`youtube_state.json` (one record per video, keyed by its source folder name
without video-publisher's `-yt`), `quota_ledger.json` (units per Pacific
date, charged before each call), and `oauth_token.json` (from
`tools/youtube_auth.py`; never printed). An unreadable state file refuses: it
never reads as empty. Every paid call is also logged to `api_usage.jsonl`
first.

**States.** `queued`, `attempting` (saved before the upload call), `uploaded`
(shown as *scheduled* while `publish_at` is ahead, *live* after) and `failed`.
Any `attempting` record refuses the whole next upload run until a person has
checked Studio and set the record by hand: nobody knows whether that upload
created a video. A Google quota error is the one exception: nothing was
created, so the item returns to `queued`.

**Commands** (`tools/run_scheduled_posts.py`). Each takes the declared
production gate on `channel_id` and the channel's `publisher_lock` on the
state file:

- `youtube-intake`: queues every new `<item_prefix>-NNN-<slug>/` under
  `content_root` in number order (by the number, not the name, so `C-50`
  comes before `C-100`), with its `youtube.md` text verbatim and the one mp4
  ending in `video_suffix`. `ready-to-publish/` and every folder whose name
  starts with `_` (`_posted/`, `_superseded/`) are skipped as not video
  folders. Over a YouTube limit is a skip, never a cut.
  - `shorts_section`: the `- **Title:**`, `- **Description:**` and
    `- **Tags:**` bullets of the `### YouTube Shorts` section.
  - `title_sections`: the bodies of the `## Title`, `## Description` and
    `## Tags` headings, each running to the next heading of any level; the
    rest of the file (the H1, the `Post: ... Thumbnail: ...` note) is
    ignored. A section given twice is a skip.
  - Both: the title is the first paragraph only (up to the first blank line,
    DEC-105); later paragraphs are alternates, never uploaded, and intake
    prints `NOTE: <id> title section has N other paragraph(s), not uploaded`.
  - Both: that paragraph joined to one line, description paragraphs with their
    indentation removed and joined by one blank line, tags comma separated,
    then the same limits (title 100, description 4,900, tags 500 as YouTube
    counts them).
  The number is what `c_number` returns and what the record's `c_number`
  field holds for any prefix; dates, the upload order, the thumbnail backfill,
  status and the import all order by it.
- `youtube-schedule`: refuses unless `vp_brand` is in video-publisher's
  marker, the token exists and nothing is `attempting`. It dates undated queued
  items: the next day with a free slot at `publish_time` that is at least 15
  minutes ahead. Held days are never reused, and existing dates never change.
  It then checks that the token answers for `channel_id` (1 unit), and uploads
  dated items earliest first. Each upload is private with `status.publishAt`,
  refused if under 15 minutes ahead, and refused if the quota day would go over
  the limit. It stops at the first error.
- `youtube-status`: read-only, from the state, the ledger and the marker.
  Each line ends with the item's thumbnail outcome.
- `youtube-thumbnails [--max N] [--dry-run]` (V2): the backfill. It refuses
  unless `vp_brand` is in the marker. It covers items with a `video_id` and a
  poster whose outcome is not `set`, in C-number order. It checks the token's
  channel (1 unit), then sets each one, and stops at the first item that does
  not come back `set`. `--dry-run` lists each item and its units and writes
  nothing except the lock file.
- `youtube-import` (V1-M): reads video-publisher's `content/<brand>/{queue,
  published}` manifests and the latest `publish_log` row per item, opened
  `mode=ro` and closed at once, never through its `get_connection`. It
  excludes Instagram. It is idempotent. It never moves an existing date. Two
  video ids for one item are a conflict, reported and left alone.
- `youtube-cutover`: checks the token (no network), then checks that
  video-publisher has no `attempting` item and no undated queued item it has
  not published. It re-runs the import, adds `vp_brand` to the marker, and
  prints the state before and after. `--dry-run` writes nothing except the
  lock file.

**Thumbnails (V2, DEC-068).** The poster is exactly
`<source_folder>/<folder name>-poster-vertical.png`. There is no other name
and no fallback. The folder is the same-named folder under the *current* `content_root` (or its `_posted/`) when one exists, else the stored `source_folder` (R7, D-040: items queued from an older root upload and take their poster from the new one, with the stored `media_path` as the fallback). The folder must sit under `content_root`, so imported `aif-c01`
items, whose folders are in video-publisher, have none. A JPEG or PNG at or
under 2 MB is sent as it is. Anything else becomes a JPEG copy under 2 MB at
`data/<p>/youtube/thumbnails/<item>.jpg` (Pillow), and the content folder is
only read. After an upload is saved as `uploaded`, `youtube-schedule` runs one
thumbnail step and records `thumbnail` on the item:
- `set`;
- `none` (no poster, and no call);
- `failed`, with `thumbnail_reason`;
- `deferred_quota` (the ledger would go over the limit, and no call is made).

The ledger and `api_usage.jsonl` are charged before the call. No outcome
fails or stops the upload run, and nothing retries. A 403 whose message names
thumbnail permissions is stored as `channel not verified for custom thumbnails
(phone verification in YouTube settings)`. That message match is inferred from
Google's documented error, not from a capture.

**One publisher (DEC-058(2)).** The marker is
`<vp_root>/config/moved_to_platform.yaml`, `{brands: [names]}`. The platform
uploads only for a listed brand. video-publisher's `src/moved.py` refuses a
listed brand in `publish`, `scheduled_publish.py`, `schedule_youtube.py`,
`retry-failed` and `_publish_youtube_item`, before any `publish_log` row. An
unreadable marker refuses on both sides. No task or drain runs any of this.

*Verification anchor (10.13, Y1-S): 2026-11-26, branch `y1s-comment-scope`;
`tests/test_youtube_channel.py` pins `SCOPES` and `LEGACY_SCOPES`, checks
consent asks for `SCOPES`, auth storing the granted scopes (all three, and
force-ssl unticked with its NOTE), and runs the real `credentials_from_token`
and `refresh` against an offline token endpoint that refuses an ungranted
scope as Google does: a token stored with the old two scopes refreshes and
uploads through `schedule`, a token with no scopes refreshes with the legacy
two, a new token with its three; credentials built with `SCOPES` fail on the
same endpoint. Building with `SCOPES` again turns two of them red. Live: the
real topfive token stores the old two scopes, teratomahouse's none.*

*Verification anchor (10.13, V3): 2026-11-25, branch `v3-intake-layouts`;
`tests/test_youtube_layouts.py` holds a golden of the topfive import, intake
(dry run and real), schedule dry run and status on fixtures, taken from main
732223c before V3 and compared line for line and field for field. It also
covers the layout keys and their refusals, the `title_sections` parser on six
synthetic copies of the real files' structure, CRLF and a BOM, the heading
boundary, every skip reason and the limits uncut, each parser refusing the
other layout, the video suffix rule, `_` folders, and the Teratoma House
layout end to end (number order with unpadded names, dates, posters, schedule
dry run). Nine mutations each turn it red. The real `topfive` dry run was
byte-identical before and after, and the nine real topfive files parse
identically under both versions.*

*Verification anchor (10.13, V2): 2026-11-24, branch `v2-youtube-thumbnails`;
`tests/test_youtube_thumbnails.py` covers the exact file name rule and the
content-root check, conversion over 2 MB and of a non-PNG with the original
untouched, each of the four outcomes, the 403 message both ways, ledger and
usage charged before the call, a failed thumbnail leaving the upload and the
run intact, and the backfill: no marker, dry run writing nothing, skips,
stop on error, wrong channel, quota, production gate and lock. Nine mutations
each turn it red.*

*Verification anchor (10.13): 2026-11-22, branch `v1-youtube`;
`tests/test_youtube_channel.py` covers config refusals, the eight topfive
layouts (synthetic text), dates (today vs tomorrow at the 15-minute edge,
held days, per_day 2, DST), the request body, every schedule refusal (marker
absent, other brand or unreadable, no token, attempting, quota, near time,
wrong channel, production), the attempting record saved before the call, the
lock both ways, atomic writes, the import's mapping and idempotence and
conflicts, cutover's refusals and dry run, auth, the calendar route, and a
socket guard shown to fail on a real connect. video-publisher's
`tests/test_moved_brands.py` covers each refusing path both ways.*

*Publishing panel (R6, D-039).* The dashboard's Scheduled Posting section
shows a YouTube card for a profile with a YouTube channel (`ytpCard`, redrawn
by `switchProfile` and dropped if a late answer is for another profile).
`GET /api/youtube/<p>/publishing` is `youtube_channel.publishing_view`: local
files only; it runs `intake(dry_run=True)` for the skipped and new folders, so
the panel and the CLI cannot disagree; runway is days from today (Pacific) to
the last `scheduled` video. `POST .../publishing/intake` runs `intake`;
`POST .../publishing/upload` runs `schedule`, and needs `{"dry_run": true}`
(the page's confirmation list) or `{"confirm": true}`. Both take the channel
lock (409 when busy) and the daily quota stop. A run stopped part way returns
200 with `ok` false and `stopped`. *Verification anchor (10.13, R6):
2026-12-01, branch `r6-dashboard-youtube-publishing`;
`tests/test_youtube_publishing_dashboard.py`.*

*Series (R11, D-044, DEC-091).* **Fields.** Intake, and `youtube-series`
(`youtube_channel.backfill`), set `series_key`, `series_name`, `part`,
`part_total` and `pinned_comment` on each record from its current folder
(DEC-085's lookup). A part has a `Series: <Name>, part N of M` line above the
first `##`, and the slug before `-N-` is the key (`TH-030-tos-1-...` gives `tos`).
`<key>-full-story` is the full story (`part = "full"`, named from its parts), and
an overlay `series_groups` (`{"one-tip": {"name": "ONE TIP"}}`) collects slugs
`<key>-NN`. `## Pinned comment` (also `(Jeff posts it)`) gives `pinned_comment`.
A backfill never overwrites a pinned text already stored. **Plan order**
(`plan_sort_key`): series blocks by their lowest part number, parts ascending,
full story last; everything else by number.
**Moves** (`youtube_series.move_dates`, `apply_moves`). Uploaded items move by
`videos.update part=status`: every writable status field is kept as read,
`private`, with the new `publishAt`. Other items move in the state only. The
whole batch is refused before any call if a new time is under 2 hours away, an
item is public or publishes within 2 hours (checked locally, then by
`videos.list`), two items would share a slot, or the units (50 an update, 1 a
read of 50, 1 identity) do not fit today. DEC-088's reserve is kept unless
`use_reserve` is set. Moves run latest new date first. A `move_batch` is
written to the state before the first update and cleared after the last.
While it is pending, `move_dates` refuses, and `replan` plans from the batch's
original dates, which finishes it (DEC-093). **Replan** (`youtube-replan`, the
panel's "Fix order"): the future items more than 2 hours out, sorted into plan
order over the same slots. Only the changed ones move.
**Links** (`youtube-links`, also run by the `youtube-schedule` command after
uploading). `[LINK FULL VIDEO]`, `[LINK PART N]` and `[LINK NEXT PART]` become
`https://youtu.be/<id>` once the target has a video id and is public by the
time the linking item is (D-064 L2, below). An uploaded item gets one
`videos.update part=snippet` with title, description, tags and categoryId as
the upload built them. Others, and pinned text, change in the state only.
Upload fills what it can locally and records the rest as `unresolved_links`.
The run stops at the comment reserve. **Guard** (`guard_links`): an uploaded
item publishing within 3 hours, or already public, with `[LINK` still in its
description, has those lines removed (`link_unresolved_removed`, stored on the
record). It may use the reserve. It runs in `youtube-links` and at the start of
every `youtube-engage` (every 15 minutes), because the 06:00 daily upload is
too early to catch a noon video 3 hours out (DEC-093). It makes no Google call
when nothing is due.
**Playlists** (`youtube-playlists`): one public playlist per series or group
with an uploaded member, titled with the series name. The id is stored in
`youtube_state.json` `playlists[<key>]`. A stored id is used and never
retitled. With no stored id, it finds a playlist by exact title
(`playlists.list mine`) or creates one. It reads `playlistItems.list` first (not for a playlist created in the same run, which Google answers with 404 for a while) and
inserts the missing members at `position`, after their last predecessor in
plan order. Existing items are not reordered. A dry run calls nothing.
**Pinned drafts** (`create_pinned_drafts`, run by `youtube-morning`). Once an
item's time has passed and `videos.list` says `public`, its filled pinned text
becomes one GENERATED, unapproved record keyed `pinned:<video_id>`, kind
`pinned`. A key in the store in any state is never added again. Unresolved
links wait; after 3 days their lines are dropped. `youtube_engage` posts an
approved pinned record first, as a top-level comment on our video, outside
the cap, gap and window. It does not move `next_allowed_at`, and the
no-promotion rule is skipped for it. Dedupe finds a comment Jeff already
posted. **Studio checklist** (panel box "Do in YouTube Studio",
`studio_checklist`): posted pinned comments to pin and each part's
related-video setting, each with a Studio link and a tick stored in
`data/<p>/youtube/studio_checklist.json`. No API call.
*Verification anchor (10.13, R11): 2026-12-12, branch `r11-youtube-series`;
`tests/test_youtube_series.py` (real youtube.md fixtures; the 2026-12-12
Teratoma and Top Five dates; refusals before any call; stopped batch finished
by replan; links, reserve stop and guard; a timeline test that no path leaves
`[LINK` on a public video; playlists create, rerun, partial, position, found by
title; pinned drafts; checklist; dashboard routes) and
`tests/test_youtube_pinned_engage.py`. Disabling the guard turns 2 tests red;
ignoring series in the sort turns 2 red.*

*Topical videos (R12, D-045, DEC-092).* A video Jeff wants out ahead of the
queue goes out as an **extra** (the date at the overlay's `extra_time`, default
`"17:00"` local, beside that day's normal video; nothing else moves) or a
**bump** (the date's normal slot, taken by the item). `youtube_series.plan_extra`
and `plan_bump` are pure and return `(moves, target publish_at)`; `moves` are
the others, `[(id, old, new)]`. A bump's cascade: the holder of the slot moves
to the next normal slot, whose holder moves on, and so on until a move lands
on a free slot, so a series block moves as a whole and a free day ends the
chain. The item's own old slot counts as free. Extra-time items are never in
the chain. A date whose slot is under 2 hours away refuses ("next" is the
earliest date whose slot is 2 or more hours out; exactly 2 hours is allowed).
`move_item` (`youtube-move --profile P --item ID (--extra | --bump)
[--date YYYY-MM-DD|next] [--dry-run]`, the panel's "Move…") takes the channel
lock, builds one batch of the others plus the item (latest new date first, so
the item goes last), checks all units before any call (move units, plus the
upload and thumbnail when the item is not up; DEC-088's reserve may be used,
DEC-092(5)), runs `apply_moves`, then uploads a not-yet-uploaded item at its
new date (`youtube_channel.upload_item`, shared with `schedule`), sets its
thumbnail and runs `_fill` (which keeps the reserve). The item then carries
`topical: {mode, at}`; `plan_replan` skips such an item and its slot, so
"Fix order" does not put it back. A pending `move_batch` refuses a new move.
**Priority.** `Priority: next|extra` above the first `##` of youtube.md is read
at intake (and by intake for a known queued item that gained one) into
`priority`; any other value is a skip with a plain reason. The
`youtube-schedule` command runs `apply_priorities` first: each queued item with
a priority not yet applied gets `move_item` (next is a bump, extra an extra) for
date "next", and `priority_applied_at` records it, so it is never applied
again. An item that cannot be moved now is held: `schedule` neither dates nor
uploads a priority-pending item, and tomorrow's run tries again. **Dashboard:**
`POST /api/youtube/<p>/publishing/move` `{item, mode, date, dry_run|confirm}`
(400 unless one of the two); each queued or scheduled row has "Move…", Preview
then Confirm; a profile switch clears the panel.
*Verification anchor (10.13, R12): 2026-12-12, branch `r12-youtube-topical`;
`tests/test_youtube_topical.py` (planner cases in memory incl. the DST change
and two a day; apply order, units, refusals before any call, the reserve, the
lock, a stopped batch; the Priority line once only; routes and the confirm
rule; the CLI). Counting the item's own slot as held turns 2 tests red;
dropping the priority skip in `assign_dates` turns 1 red; not using the reserve
turns 1 red.*

*Posting plans (R14, D-047, DEC-097), `youtube_plan.py`.* **Held days.**
`held_dates: {YYYY-MM-DD: label}` lives in `youtube_state.json` (it changes
with plans, so not in config). `assign_dates` never dates a video onto one;
`plan_bump`'s cascade steps over a held day, so a held day never ends a chain;
a bump's "next" skips it (an extra's does not: an extra is not the normal
slot); `plan_replan` never deals out a slot on one. A move whose new time is
a held day's normal slot clears the hold inside `apply_moves`
(`held_day_of`), so an explicit date (Move…, `youtube-move --date`, a `Date:`
line, a plan) is the only way onto one. `youtube-hold --date D --label TEXT`
refuses a day a video publishes on or one under 2 hours away;
`youtube-unhold --date D` frees it. `attention_lines` gives Needs attention
`Held for "<label>": no video yet (<day>)` from 2 days before (DEC-097(6)),
and the calendar shows each held day in the held colour (`key: held:<day>`).
**Retire.** `youtube-retire --item ID [--dry-run]` reads the status (1 unit),
refuses a video public in state or on YouTube, then `videos.update
part=status` with every writable field as read, `private`, and no
`publishAt` (50), then removes it from its series' stored playlist
(`playlistItems.list` 1 + `playlistItems.delete` 50). The record keeps its
`video_id`, becomes status `retired` with `publish_at: null` and
`retired: {at, publish_at_was, playlist_removed}`. Nothing deletes a video.
Skips: `schedule` and `assign_dates` (queued only), `check_moves`,
`_check_target` (refuse), `plan_replan`, `_fill`, `pinned_candidates`,
`series_members` (so playlists and the Studio checklist), `link_targets`,
`thumbnail_candidates`, the calendar, `merge_item` (an import leaves it
unchanged). Intake knows its folder by name.
**Titles.** `youtube-title --item ID --title TEXT [--dry-run]` reads
`videos.list part=snippet,status` (1), sends back every writable snippet
field as read with only `title` changed (`videos.update part=snippet`, 50),
and stores `title_override`. `display_title` (override, else title) feeds
the upload body, the panel and the calendar; `merge_item` keeps the override
over video-publisher's title. Text is verbatim; over 100 characters refuses.
**`Date:` line.** `Date: YYYY-MM-DD` above the first `##` is read at intake
into `date` (a known queued item picks one up once); with a `Priority:` line
too, Date wins and a `NOTE` is printed and logged. `apply_priorities` applies
dates first: `move_item` bump onto that day, once (`date_applied_at`). A
past day, one under 2 hours away, or a refused move is `HELD: ...`, stored as
`date_held` and shown in Needs attention; `schedule` leaves a date-pending item
alone. **Plan files.** `youtube-apply-plan --plan F.json [--dry-run]`: a JSON
list of `{date, item}`, `{date, hold_label}`, `{retire: [...]}` and
`{titles: {item: title}}`. `plan_actions` checks everything first (unknown
items, duplicate days, a date under 2 hours away, slot clashes on the state as
it will be after the retirements, a hold on a day a video keeps, title
length) and sums the units; the run refuses before any call when they exceed
today's room with the comment reserve (DEC-092(5)). Order: retire, moves
(`apply_moves`, latest first, one batch), holds, titles. An entry already in
place is skipped, so a rerun does only what is left.
*Verification anchor (10.13, R14): 2026-12-13, branch `r14-held-days`;
`tests/test_youtube_plan.py` (held days in assign_dates, the cascade, next,
replan and the explicit-date clear; retire's body, refusals and skips; the
title read and snippet equality; the Date line once and against Priority;
plan order, budget refusal with no call, dry run, rerun). Dropping the held
check in `assign_dates` turns 1 test red; dropping the retired skip in
`_fill` turns 1 red.*

*Posting line (R15, D-048, DEC-099), `youtube_posting.py`.* The content team
writes the day as a bold line above the first `##`: `**Posts <Weekday>, <Month>
<D>[, <YYYY>] ...**` or `**Post by ...**`. `parse_posting_line(text, today)` is
pure and never guesses: a weekday that disagrees with the date, a date with no
weekday, or two dates in the span is `unreadable`. "as the second video that
day" makes it an extra; "If it misses ..., post it <day> or <day>" gives
fallbacks. Intake stores it as `posting_line` (and re-reads it while it is not
applied). Video already uploaded, or placed by hand (`topical`), is marked
`posting_applied_at` at once; an explicit `Date:` or `Priority:` line wins.
`apply_priorities` applies it after dates and priorities: normal is a
`move_item` bump onto the first of its days at least 2 hours out; extra takes
the first such free 17:00; "Post by" takes the latest day up to the deadline
with no video and no other video's hold, else the earliest free extra. A new
item uploads straight to that time. A bump pushes later videos, including ones
placed earlier. No possible day, or unreadable: `posting_held`, shown in Needs
attention, and neither `assign_dates` nor `schedule` touches the item until the
line is fixed or it is moved (Move..., `youtube-move`, a plan).
*Verification anchor (10.13, R15): 2026-12-17, branch `r15-posting-line`;
`tests/test_youtube_posting.py`, with the real headers in
`tests/fixtures/youtube_posting/`.*

*Trend videos (R16, D-049, DEC-101).* `is_trend_item`: a hyphen-separated
segment of the item id is `trend`, case ignored. Intake stores such an item's
`Posts` line as an extra with `"trend": true`, so its day and fallbacks are
17:00 slots and the day's video does not move. A `Post by` line keeps
`deadline`, gets the same marker, and takes the earliest free extra up to the
deadline, never a normal day. Intake's note and the `POSTING LINE` output say
`extra (trend)`. `Date:`, `Priority:`, already-placed items and unreadable lines
behave as above, and the parser itself is unchanged.
*Verification anchor (10.13, R16): 2026-12-19, branch `r16-trend-extra`;
`tests/test_youtube_posting.py`.*

*One video a day (R19, D-053, DEC-109).* The overlay key `extra_videos` (bool,
default false, a non-bool is a config error naming the key) decides whether a
second video may go out on a day. While it is false nothing is ever placed at
`extra_time`; everything that made an extra makes a bump, decided at apply time
so stored lines are not rewritten and lines picked up earlier follow the key:
`_posting_target` places a mode-`extra` line (the phrase or the trend marker)
and its fallbacks as bumps; `_deadline_target` bumps a trend `Post by` onto the
earliest day up to the deadline that is not held and whose noon is 2 hours away
(taken or not), and a non-trend `Post by` keeps the free-day search, else bumps
onto the latest such day; `apply_priorities` turns `Priority: extra` into a bump;
`_move_locked` refuses mode `extra` before any call. Notes and `POSTING LINE`
output say `normal (trend)`. The dashboard Move dialog (the view returns
`extra_videos`) offers Extra only when the key is true. With the key true every
R12/R15/R16 behavior above is unchanged (those tests set it).
*Verification anchor (10.13, R19): 2026-12-22, branch `r19-one-a-day`;
`tests/test_youtube_one_a_day.py`; reverting `youtube_series.py` turns 10 of its
tests red.*

*Lead series (R20, D-054, DEC-111).* The overlay key `lead_series` (list of
non-empty strings, default empty; anything else is a config error naming the
key) lists id fragments, matched case-blind. `apply_priorities` runs
`_apply_lead_series` after the `Date:` lines and before priorities and posting
lines. Each queued item whose id contains a fragment and has no
`lead_applied_at` is placed once, in id order, by `_move_locked` in bump mode
(so the cascade, holds and quota rules of R14/R15/R19 apply): onto the day after
the latest dated item with the same fragment (any status but retired or failed,
itself excluded), else, or when that day is past, held or inside the 2-hour
lock, the earliest day that is none of those. A refusal or quota stop is held as
`lead_held` (Needs attention) and the next run tries again. An item with a
`Date:`, `Priority:` or posting line follows that line (`NOTE:` line,
`lead_applied_at` set). Until placed, `assign_dates` and `schedule` leave the
item alone (`lead_pending`), so it stays undated and is not uploaded. A dry run
plans several episodes on successive days. Output: `LEAD SERIES <fragment>
<date>: <id>`. Pocket ids (`curfew-pNN`) do not contain the fragment.
*Posting line, R20b.* `Post <date>` (the word `Post` straight before a weekday
or month) is a `Posts` line; weekdays and months may be 3-letter (`Thu`,
`Dec`, `Dec.`), the comma after the weekday is optional, and text inside `(...)`
in the bold span is ignored when dates are counted. A sentence in "If it
misses" does not end at the period of `Dec.`. `Posted`, `Postpone` and `Posting`
are not posting lines.
*Verification anchor (10.13, R20 and R20b): 2026-12-24, branch
`r20-lead-series`; `tests/test_youtube_lead_series.py`, and the R20b tests at
the end of `tests/test_youtube_posting.py`; disabling `_apply_lead_series`
turns 7 of the lead tests red.*

**Description footer (R21, D-057, DEC-114).** The youtube overlay key
`description_footer` is `{lines, page_line, page_default, pages}`, validated
at load into a frozen `DescriptionFooter` (`_description_footer`): a
non-empty list of one-line strings, no `<` or `>`, `{page}` exactly once and
only in `lines[page_line]`, `pages` keyed by `XX-NNN` prefix (case-insensitive,
no duplicates). `footer_for(item_id, cfg)` joins the lines with `\n`, with
`{page}` replaced by `pages[prefix]` or `page_default` (an id with no `XX-NNN`
prefix, such as `bco-eg-004`, takes the default); None when the key is absent.
`with_footer(description, footer)` is `description.rstrip() + "\n\n" + footer`,
unchanged when the footer is already in the text. **Upload:** `upload_item`
appends it after the placeholders are filled and stores the result as the
record's description (so the 3-hour guard, which rewrites the stored text,
keeps it); when that would pass 5,000 characters or bytes the upload goes
without it and prints `FOOTER SKIPPED: <id> (description would pass 5000)`.
**Backfill:** `youtube-footer --profile P [--dry-run]`
(`youtube_plan.backfill_footer`) takes every record with a `video_id` that is
not retired or failed, oldest `publish_at` first, reads the snippets 50 to a
`videos.list` (1 unit), and for each live description lacking the footer sends
`videos.update part=snippet` (50) with the snippet exactly as read plus the
footer; it then stores the new text in the record. It uses the normal
`_Session` with the comment reserve kept, so it stops cleanly on the limit
(exit 0) and the next run continues; an API error stops it with exit 1. A dry
run makes only the list calls. The footer carries no `[LINK` text, so
`guard_candidates` never counts it and `drop_link_lines` never drops it.

*Verification anchor (10.13, R21): 2026-12-27, branch `r21-description-footer`;
`tests/test_youtube_footer.py` (Google mocked, network refused); neutering
the upload append and the backfill's text turns 13 of its tests red.*

*Verification anchor (10.13, R18 and R18b): 2026-12-21, branch
`r18-quota-group`; `tests/test_youtube_quota_group.py` (Google mocked, four real
processes charging one group ledger).*

*Verification anchor (10.13, R17): 2026-12-19, branch `r17-benchwarmer`;
`tests/test_youtube_auth_vp.py` (Google mocked, network refused).*

*Publish times and re-time (T1, D-063, DEC-125).* Each brand has its own
`publish_time`, stored as Pacific with `tz` America/Los_Angeles: topfive 05:30,
blockchainotter 08:45, benchwarmer 14:15, teratomahouse 17:30. A new
`publish_time` only changes where `slot_time` puts a day's slots; nothing
already dated follows it, and `youtube-replan` does not help, because
`plan_replan` deals the existing instants out again (reorder, never re-time).
`youtube-retime --profile P [--through YYYY-MM-DD] [--dry-run]`
(`youtube_series.retime`) moves each item with a future `publish_at` to
`slot_time(its local date, cfg, its slot index)`, the index being its place
among that day's dated items by time, through `apply_moves` (lock, move batch,
quota charged before each call, ledger, one `videos.update` per uploaded item,
state only otherwise; the comment reserve is kept). The date and the order
never change: an item past `per_day`, or any item on a day whose order would
change because a sibling keeps its time, is held. An item is also held when
its new time is past or under 2 hours away, or it publishes within 2 hours,
so a held item never refuses the batch; each prints `HELD: <item> keeps <old
time> (<reason>)`. `--through` limits it to items dated on or before that local
day, for when quota is short. A stopped retime batch (reason `retime`) is
finished by running `youtube-retime` again; `youtube-replan` refuses it,
because it plans from the batch's old dates and would undo the moves made.
Same-day placement at an early time (topfive 05:30, upload task 06:00):
`assign_dates` takes a slot only when it is 15 minutes ahead, so a run after
the slot dates from the next free day; an item already dated to a slot that has
passed is skipped by `publish_at_refusal` (`SKIP ... left queued, re-date it by
hand`) and never uploaded with a past `publishAt`.
*Verification anchor (10.13, T1): 2026-12-31, branch `t1-publish-time`;
`tests/test_youtube_retime.py` (Google mocked, network refused); reverting
`youtube_series.py` turns 21 of its 22 tests red (the one left is the test that
replan alone does not re-time); `tests/test_youtube_channel.py` `-k 0530`
(disabling the 15-minute check in `publish_at_refusal` turns 1 red).*

*Long-video lane, public-only links, description replace (D-064, DEC-127,
DEC-128, DEC-129).* Playbook v3.3 s3: one video a day per format. An item is
long-form when it is a series' full story, `part == "full"` (set from a
`-full-story` folder whose series has parts; `youtube_channel.item_format`,
`is_long`). No state field is added. Each format has its own slots: a long
video posts at the day's first slot time (`publish_time` + 0), the same
instant as that day's Short, and never blocks, fills or bumps a Short's day.
`held_days(state, tz, lane)` and `_holders(state, skip, lane)` count one
format; `assign_dates` dates Shorts as before and a long video on the first
day, on or after its Part 1's day, with no long video (holds are for Shorts
and do not apply); `check_moves` refuses two items of one format on one
instant and two long videos on one local day; `plan_bump` moves only Shorts in
its cascade and sends a long item to `plan_long` (that day's first slot,
nothing else moves; "next" skips days that have a long video); `plan_replan`
leaves long videos where they are; `plan_retime` ranks slot indexes per format
(a long video past its day's first is held); a long video on a held day does
not clear the hold (`held_day_of(..., rec)`); a plan file may put one Short
(or a hold) and one long video on a day, and refuses two of one format.
**Links to public targets** (`linkable_id`): a placeholder fills only when the
target is public, or goes public at or before the linking item; an undated
linker links only to public videos. It applies wherever placeholders fill
(`_fill`, upload, pinned drafts), so a pinned `[LINK NEXT PART]` waits for the
next part to go public. The 3-hour guard is unchanged.
**`youtube-description --profile P --item ID --file F [--dry-run]`**
(`youtube_plan.set_description`): the file's text (a BOM, CRLF line ends and
trailing line breaks dropped, nothing else) replaces the description, the way
`youtube-title` replaces a title: `videos.list` first, every other writable
snippet field sent back as read, 51 units charged and ledgered before the
calls, no retry; state only for an item not uploaded; a retired item is
refused. It is stored as `description_override`, and an import keeps the
stored description while that is set; links, the footer and the guard still
work on the stored text.
*Verification anchor (10.13, D-064): 2027-01-01, branch `l1-long-lane`;
`tests/test_youtube_long_lane.py`, `tests/test_youtube_description.py`
(Google mocked, network refused).*

### 10.14 Instagram through Buffer (I1, D-030, DEC-071, DEC-072)

Instagram posts (images and Reels) are a Buffer channel, `channels.INSTAGRAM`,
declared after Pinterest. Queue, schedule, lock, reconcile and the U1 calendar
are the shared Buffer paths; the calendar reads `channels.REGISTRY`, so
Instagram rows appear with no calendar change. Five fields were added to
`Channel`, last and with defaults, so every earlier declaration is unchanged
(`tests/test_channel_registry_golden.py` pops them at their defaults and
compares the rest with the 230f1fc capture):

- `video_column` (`video_path`): a row with a local mp4 there is a Reel.
  `schedule_pass` hosts it with `image_host.upload_video`, makes a Buffer
  asset from that URL and createPost carries one `{"video": {"id"}}` asset
  (`build_post_input(video_asset_id=)`; see "Video by asset id" below; the
  I1 `video_url` attach is gone, DEC-113). A row never carries an image and a
  video.
- `video_max_bytes`: 300,000,000, from Buffer's help centre ("File size:
  Below 300MB" for Reels).
- `media_required`: a row with neither image nor video is refused.
- `max_hashtags`: 30, counted by `csv_pipeline.HASHTAG_RE` on the composed
  body inside `text_limit_problem`, so queue time and send time agree. The
  caption limit is the `text_limit`, 2,200 characters. Over either is refused,
  never trimmed.
- `preflight`: `(profile) -> refusal`, run once per schedule pass before the
  production and identity gates, raising `PreflightRefused` (a subclass of
  `IdentityRefused`, so every caller that stops on a wrong account stops on it).

`link_placement` is the new `REFUSED`: a row with a link is refused at queue
time, because a caption link is not clickable and dropping it would be silent.

**Metadata.** `_instagram_metadata` sends `{"instagram": {"type": "reel" |
"post", "shouldShareToFeed": true}}`, the two required fields of Buffer's
`InstagramPostMetadataInput`. The other seven optional fields are not sent.

**Video hosting.** `image_host.read_video` refuses a file that is missing,
empty, not `.mp4`, over the cap, has no `ftyp` box first, has no video track
(`hdlr` `vide`), or is not taller than wide (the `tkhd` size, before any
rotation matrix). `upload_video` stores it content-addressed as `video/mp4`, then
`verify_public_video` fetches the public URL anonymously (streamed) and
requires HTTP 200, an `ftyp` box and a `Content-Length` equal to the file size.

**Preflight** (`instagram_channel.preflight_refusal`). It refuses when the
overlay `scheduled_posting.platforms.instagram` is missing, has no `cadence`
in topup's format (`topup.parse_cadence`), or has `drain` other than exactly
`false`. It also refuses while video-publisher has items with
`platform: instagram` in `content/<vp_brand>/queue/`, where `vp_brand` and
`vp_root` come from the profile's YouTube overlay. An unreachable `vp_root` or an
unreadable manifest also refuses. video-publisher has a Graph API Instagram path
but nothing uses it: `publish_log` has no Instagram row and nothing is in
`published/`. So the YouTube marker (`brands: [...]`) is unchanged and there is
no Instagram moved marker. The overlay also carries `buffer_channel_id`,
`identity_slug` and `buffer_api_key_env`, resolved by
`profile_manager.resolve_scheduled` like X and Pinterest. The E2/E3 engagement
keys (`engagement`) share the same section.

**Reels from YouTube items** (`instagram-from-youtube --profile P
[--dry-run]`, `instagram_channel.from_youtube`). It proposes one row per item
folder with a vertical mp4 (`find_vertical_mp4` plus `read_video`) whose
video path is in no Instagram state row. The caption is copied verbatim:
- `shorts_section`: the item section's `Caption (draft)` and `Tags` (the
  first `## ` heading's bullets). An item without `Caption (draft)` is skipped.
- `title_sections`: `## Description`.

Either way every `#shorts` token is dropped, and the title is never used. A
caption over the limits is skipped with the reason. A dry run writes nothing.
Otherwise it writes `data/<p>/instagram/proposed_reels.csv` atomically, with
`date` and `time_window` blank and a `source_item` column, and queues nothing.

**Video by asset id** (S1a, D-056, DEC-113). Buffer's `VideoAssetInput` takes an
asset `id`; its `url` field is deprecated ("Removed on April 14, 2027"), so no
video goes by URL. For a video row `schedule_pass`:
1. hosts the mp4 on R2 and verifies the public copy (`image_host.upload_video`);
2. reads the channel's `organizationId` once per pass (`get_channel`, cached, or
   the injected `fetch_channel`);
3. calls `buffer_client.upload_video_from_url(public_url, organization_id)`:
   `POST https://uploads.buffer.com/uploads/url` with `{"url", "metadata":
   {"filename", "organizationId"}}`, the Bearer key, `Prefer: wait=30` and a
   60 s timeout, logged to `api_usage.jsonl` as `upload-url`. A 200/201 with
   `status: ready` returns the asset `id`. A 202, or a reply still
   `processing`, is polled through the GraphQL `assets` query (`AssetsInput
   {organizationId, ids}`, each poll logged as `assets`) every 10 s for at most
   15 minutes; `failed` or the timeout raises a `BufferError` naming the
   asset. A 403 raises "the Buffer key lacks assets:write ..."; 401, 429
   (`BufferRateLimited`) and any other status raise with Buffer's `error`
   message or the start of a plain-text body;
4. attaches `{"video": {"id"}}` and records `video_asset_id` on the row's state
   (also on a FAILED row, when the upload got that far).
An upload failure is stage `prepare`: no post exists. Sources:
developers.buffer.com/guides/hosting-media.html and
/examples/create-video-post.html, read 2026-12-27. Images on every channel
still go by `url` until B9.

*Verification anchor (10.14): 2026-12-27, branch `s1-tiktok-mirror`;
`tests/test_buffer_video_asset.py` covers the ready reply, processing then
ready, processing past 15 minutes, a failed asset, error bodies (JSON and
plain text), 403 scope, 401, 429, a reply with no id, the createPost input
carrying `video.id` and no `url`, images unchanged, and the Reel schedule pass
from row to wire with the real upload function. Earlier anchor: 2026-11-26,
branch `i1-instagram-buffer`;
`tests/test_instagram_buffer.py` covers each refusal both ways (caption
2200/2201, hashtags 30/31, media, both media, link, missing, horizontal and
oversize video, cadence, drain, the video-publisher queue, unreachable root,
unreadable manifest), the createPost input at the transport for a Reel and an
image, video hosting and its verify step, both caption layouts, the dry run
writing nothing, and the calendar. Reverting `csv_pipeline.py` alone turns
17 of them red.*

### 10.14a TikTok through Buffer (S1, D-056, DEC-112)

TikTok is a Buffer channel, `channels.TIKTOK` (`platforms.TIKTOK = "tiktok"`,
not in `platforms.ALL`, like Instagram), declared after Instagram. It shares
I1's fields and S1a's video-by-id path:

- video only: the new `Channel.images_refused` (last, default False, so every
  earlier declaration is unchanged; the golden test pops it at its default)
  refuses a row with an image; `media_required` refuses a row with no video;
- `video_column` `video_path`, vertical by `image_host.read_video`;
  `video_max_bytes` 1,000,000,000 (Buffer's media guide: video up to 1 GB);
- `link_placement` `REFUSED`;
- `text_limit` 2,200 in the new unit `channels.UTF16` (Buffer counts TikTok
  captions in UTF-16 code units, so an astral emoji is two);
  `text_limit_problem` counts `len(body.encode("utf-16-le")) // 2` for it;
- `max_hashtags` None: neither Buffer nor TikTok publishes a cap;
- `metadata_builder` None: no `metadata` key is sent (DEC-115).

**Buffer's TikTok input** (D-055's introspection, 2026-12-27):
`PostInputMetaData.tiktok: TikTokPostMetadataInput` with `isAiGenerated`,
`isBrandedContent`, `isBrandOrganic` (Booleans) and `title` (String, "for photo
posts"), none required. `VideoAssetInput` is `{id: AssetId, metadata:
VideoMetadataInput}`. Limits from developers.buffer.com/guides/character-limits.html:
2,200 characters with a video, one video, at least one media item.

**Preflight** (`tiktok_channel.preflight_refusal`): the overlay
`scheduled_posting.platforms.tiktok` needs a `cadence` in topup's format and
`drain: false` (`instagram_channel.overlay_refusal(cfg, platform="tiktok")`,
the same rule Instagram uses). video-publisher has no TikTok path (no TikTok
code in `src/` or `tools/`, no queued `platform: tiktok` manifest, 2026-12-27),
so the one-publisher check is a no-op that says so. The overlay also carries
`buffer_channel_id`, `identity_slug` and `buffer_api_key_env`, resolved by
`profile_manager.resolve_scheduled`. TikTok rows appear in the calendar and as
a dashboard pill because both iterate `channels.REGISTRY`.

**social-mirror** (S1b, `linkedin_automation/social_mirror.py`, DEC-112(4)).
`social-mirror --profile P [--platform instagram|tiktok] [--dry-run]`. Each
platform overlay (`instagram`, `tiktok`) may carry `mirror: {from:
"YYYY-MM-DD", time_window: "HH:MM-HH:MM"}`; with none the platform is not
mirrored, and a bad value refuses naming the key. Per mirrored platform, under
its publisher lock and after `resolve_scheduled` succeeds and the drain is off:
- candidates are YouTube items whose `display_state` is `live`, published on or
  after `from` (local date), with a vertical mp4 in the item's current folder
  whose path is in no row of that platform's state; oldest publish time first;
- if the platform has any row dated today or later, nothing is queued (one a
  day per platform, sent or not, DEC-115). Otherwise the first candidate whose
  video passes `read_video` and whose caption passes
  `instagram_channel.caption_for` (I1's `from_youtube` rule, shared) is queued
  with `queue_rows` for today, or tomorrow once today's window has begun;
  each candidate before it is printed as `SKIP` with its reason;
- PENDING or HELD rows dated today or later then go through `schedule_pass`
  (preflight, production gate, identity check, S1a upload, createPost).
Output: `  MIRROR <platform> <date>: <item id>` and one
`social-mirror P: <platform> queued N, sent N, skipped N` line per platform.
A dry run writes nothing and calls nothing. `buffer_client.window_spec` accepts
a literal `HH:MM-HH:MM` window beside the named ones, so mirror rows validate,
draw their minute and sort like any other (`due_at`, `window_rank`, the
calendar).

`youtube-schedule` (not a dry run) calls `_mirror_after_schedule` after
filling links: when any platform overlay has a `mirror` key it runs
`social_mirror.run`; a crash or non-zero exit is printed and logged and
youtube-schedule's exit code is unchanged. No task changed.

*Verification anchor (10.14a): 2026-12-27, branch `s1-tiktok-mirror`;
`tests/test_tiktok_buffer.py` (declaration, image/no-video/link/horizontal/
oversize refusals both ways, 2,200/2,201 UTF-16 units, the createPost input at
the transport with `video.id` and no metadata, preflight both ways, calendar)
and `tests/test_social_mirror.py` (public only, `from` as a local date, one a
day, already mirrored, caption skips, window rollover, dry run, no mirror, bad
config, unwired platform, preflight, youtube-schedule running it and surviving
its failure). Mutating the one-a-day, public-only, `from` or rollover rule
turns 1-2 tests red each.*

### 10.15 Topical posts on Buffer channels: extra or bump (R13, DEC-095)

`linkedin_automation/topical_posts.py` lets Jeff put out a post that cannot
wait for its turn, on any channel in `channels.REGISTRY` (the dashboard shows
it on the Scheduled Posting add-post form; LinkedIn first). The text is his and
is sent as given: a row with no `post_text` is refused, and nothing generates
or edits text (DEC-005).

- **Extra** (`plan_topical_extra`): the post is queued at the chosen
  `(date, window)` and sent to Buffer now, which holds it until then. Nothing
  moves. It may share a slot or a day with a queued row.
- **Bump** (`plan_topical_bump`): the slot list is the PENDING rows that are
  not topical, in `_waiting_sort_key` order (HELD rows, topical rows and
  SCHEDULED-or-later rows are never in it and never move). The new post takes
  the chosen slot. The first listed row at or after that slot, and every later
  one, takes the next row's slot; the last takes the slot after the queue's
  end: the overlay `cadence`'s next slot if it has one (`Cadence.per_day`,
  `Cadence.windows_for`), else the next day in the last row's window. A slot
  after the last row moves nothing. `send_now` is true only when the new slot
  is earlier than every remaining PENDING slot.
- **"next"**: for an extra, the first window not begun, after the latest
  SCHEDULED `due_at`, holding no PENDING or topical row (the default windows,
  or only `--window`). For a bump, the first PENDING row's slot.
- **Refusals**, all before anything is written: a slot whose window has begun;
  a bump on or before the latest SCHEDULED `due_at` (`use Extra: posts already
  in Buffer cannot move`, since `buffer_client` can only create); a bump into a
  queue whose first PENDING row's window has begun (`the queue is overdue
  ...; use Extra, or re-date the queue first`); a profile whose automations are
  off; a scheduling pass running in the dashboard; the production gate
  (`allow_production` only from the dashboard, as `_gated_schedule_pass`); a
  row the channel's checks refuse (`csv_pipeline.queue_problems`, the same
  function `queue_rows` now calls); a post already in the queue.

**Apply** (`topical_post`). It takes the channel's publisher lock (never
waiting; the refusal names the holder), re-reads the state, plans, and writes
the moves and the new row in **one** atomic save. A moved row changes only
`date` and `time_window` and gets `_queued_key`, as `redate_pending` does, so
its key never moves (DEC-033). The new entry carries `topical: {mode, at}` on
the entry, outside the hashed row. If `send_now`, it reads the free-slot count
with `max_age=0` and runs one `schedule_pass` with `[new row]` and
`max_new=1`; with no free slot the row stays PENDING (`queued; no free Buffer
slot, it goes out with the next schedule or top-up`). A dashboard pass holding
stale copies of moved rows drops them in `_rows_still_schedulable`, so no row
is posted twice. A dry run reads without the lock, writes nothing, makes no
Buffer call, and prints each move and whether it would send now.

**Topical rows keep their slot.** `redate_pending` (and so the top-up's
overdue re-date) skips entries with `topical`, and treats the slot of every
topical row that still holds one (PENDING, HELD, SCHEDULED or later; not
FAILED) as taken, so the day carries one fewer re-dated row. `books._queue`
leaves topical rows out of its merge order for the same reason.

**Surfaces.** CLI: `tools/run_scheduled_posts.py topical-post --profile P
--platform C (--extra | --bump) [--date YYYY-MM-DD|next] [--window NAME]
(--text TEXT | --text-file F) [--image-url PATH] [--link U] [--dry-run]`;
`--image-url` fills the row's `image_path`, a local file uploaded at send
time. Route: `POST /api/scheduled/<p>/topical` with `{platform, row, mode,
date, window, dry_run}`; a real run needs `"confirm": true` (400 otherwise),
refusals are 409 (403 production, 502 Buffer). The form's Topical choice
(Normal, Extra, Bump) swaps "Add to queue" for Preview then Confirm, and
Confirm sends exactly what was previewed. `_scheduled_row_view` carries
`topical`, and the queue row and calendar chip show a "topical" tag.

*Verification anchor (10.15): 2026-12-12, branch `r13-buffer-topical`;
`tests/test_topical_posts.py` covers each planner case (extra free and held
slot, bump head, middle, free gap and past the end, with and without a
cadence, SCHEDULED overlap, overdue, begun window, HELD and topical rows never
moved), pinned keys through a later `schedule_pass`, one state write, the lock
refusal, the one-row send, no-slot PENDING, the dry run, the stale dashboard
pass after a bump, the re-date and top-up skips, the route's confirm rule and
refusals, the queue tag, the CLI, and a golden for the normal add-post form.
Mutations (no topical skip, no taken slots, no pin, sending every pending
row, no overdue or SCHEDULED check, HELD rows moved) each turn tests red.*

### 10.16 Direct publishing: Bluesky and Threads (D-065, DEC-132)

Where a platform lets the app post for free with no review, the app posts
directly instead of through Buffer: Bluesky (AT Protocol, app password) and
Threads (Threads API, a Meta app's own accounts). A direct API publishes the
moment it is called, so the app holds the queue itself.

**Declarations.** `channels.BLUESKY` and `channels.THREADS` have publisher
`bluesky_api` and `threads_api` (`channels.DIRECT_PUBLISHERS`), identity check
`direct_account`, overlay config and the `platform_dir` state path. They are in
`channels.DIRECT`, never in `REGISTRY`, so every Buffer path that iterates the
registry (drain, pills, calendar, topical posts, the dashboard's
`_req_platform`) never sees them. `channels.resolve` returns a direct
declaration too, so the shared row rules apply: `row_key`, `validate_row`,
`compose_for_platform` (link in the body) and `text_limit_problem`. Bluesky's
limit is 300 graphemes (`channels.GRAPHEMES`, counted by
`csv_pipeline.grapheme_count`, a stdlib approximation of UAX #29), a URL at its
full length; it declares `alt_text` and `thread` columns, a 1,000,000-byte
image limit (`image_max_bytes`, refused at queue and send time, never resized)
and `thread_column` (the reply is held to the same limit). Threads is 500
characters. No existing row key moved: LinkedIn, X and Pinterest keys are
pinned against main in `tests/test_direct_publish.py`.

**Kept out of Buffer.** Two explicit refusals cover every Buffer entry point:
`profile_manager.resolve_scheduled` raises for a direct id whatever its overlay
holds (topup, social-mirror, books and the CLI's schedule, comment and status
passes all resolve through it), and `csv_pipeline.schedule_pass` raises
`DirectChannelRefused` (an `IdentityRefused`) for a direct platform or a direct
state file before anything else.

**Queue and states** (`direct_publish.py`). `direct-queue --csv` validates
with the shared `queue_rows` under the publisher lock, then gives each PENDING
row its `due_at` from date and time window (`buffer_client.due_at`, the Buffer
rule, minus its past-time refusal) and makes it SCHEDULED. `post-due` runs
under the same per-channel lock (§10.11): PENDING rows are accepted first, then
every SCHEDULED row due now and at most 6 hours late is sent in `due_at`
order. A row more than 6 hours late goes to `error` "missed its window" and is
not posted. Just before the call a row is written `sending`; one still there on
the next run goes to `error` and is never resent (a duplicate cannot be taken
back). Success is `sent` with the platform's `post_id` and `url`; failure is
`error` with the message. No retry within a run; one row's failure does not
stop the next. A Bluesky thread whose first post went out but whose reply
failed is `sent`, with the error beside it. Exit 0 ok, 1 any error or miss,
2 refused, 3 production.

**One publisher per channel.** The overlay must say `publisher` explicitly,
may not also name `buffer_channel_id` or `buffer_api_key_env`, and may carry
only the keys a direct channel reads (unknown keys are refused). The
production gate is `check_declared_production` on `identity_slug` (Bluesky
falls back to its handle), `allow_production=False`.

**Bluesky** (`bluesky_client.py`). Plain HTTPS with `requests` against the PDS
(`pds`, default `https://bsky.social`). `createSession` with `bluesky_handle`
and the app password from the variable `bluesky_app_password_env` names,
which must match `BLUESKY_APP_PASSWORD(_[A-Z0-9_]+)?` or it is refused unread.
The session is memory-only, checked to answer for the configured handle, and
refreshed once on `ExpiredToken`. A post is one `createRecord`
(`app.bsky.feed.post`, `langs: ["en"]`) with link facets at UTF-8 byte
offsets; an image row embeds `app.bsky.embed.images` with alt text after
`uploadBlob`; a link row without an image gets an `app.bsky.embed.external`
card from the page's og tags (card image only if its upload succeeds); the
`thread` column is a reply with `root` and `parent` set to the first post. The
URL recorded is `https://bsky.app/profile/<handle>/post/<rkey>`. Error text is
scrubbed of the password and tokens.

**Threads** (`threads_client.py`, `tools/threads_auth.py`). A container
(`POST /{user-id}/threads`, TEXT, or IMAGE with an R2 URL from
`image_host.upload_image`), an IMAGE container polled every 5 s for at most
2 minutes until FINISHED, then `threads_publish` and a `permalink` read. The
token lives at `data/<profile>/threads/oauth_token.json`, written like
YouTube's (temp file, rename). `threads_auth.py` uses `THREADS_APP_ID` and
`THREADS_APP_SECRET`, scopes `threads_basic,threads_content_publish`, prints
the redirect URI, reads the code from the address pasted back, exchanges for a
long-lived token (`th_exchange_token`) and stores it only if `/me` answers for
the overlay's `identity_slug`. Posting refreshes a token older than 30 days
(`refresh_access_token`) and refuses one past its expiry with "run
tools/threads_auth.py". Every error text is scrubbed of the token, secret and
code. Neither client logs a paid call: both APIs are free.

No task runs `post-due` yet; registering one is the strategist's call once the
first live post has worked.

*Verification anchor (10.16): 2027-01-01, branch `p1-direct-seam`;
`tests/test_direct_publish.py` (declarations, graphemes, the sender's due,
not-due, 6-hour, sending, thread-live, dry-run, lock and config cases, and each
Buffer entry point refusing a direct id), `tests/test_bluesky_client.py`,
`tests/test_threads_client.py`. Mutations of each guard (both Buffer refusals,
the 6-hour check, the two-publisher check, byte offsets, the password-name
rule, both scrubs, refresh age, expiry, the grapheme unit) each turn tests red.*

---

## 11. Engagement on YouTube (Y1, D-027, DEC-061)

Comments post as our channel, through the YouTube Data API, in two places: on
other creators' videos from a watch list Jeff picks, and as replies under
viewers' comments on our own Shorts. `youtube_engage.py` holds the path;
`youtube_api.py` stays the only module that imports Google (the engagement
reads and the two inserts were added there). V1's config, token, quota ledger,
production gate and publisher lock are reused (§10.13). No scheduler job
knows about it. Two Windows tasks per profile can run it (Y2-S, below); nothing
ever approves a draft but a person.

**The schedule (Y2-S, D-033, DEC-076).** `tools/setup_youtube_engage_tasks.ps1
-Profile P [-Remove]`, which Jeff runs, registers
`LinkedInCommentorYouTubeMorning-P` (daily 07:30, 20-minute limit:
`youtube-morning --profile P --scheduled`) and `LinkedInCommentorYouTubeEngage-P`
(daily from 08:00, every 15 minutes for 13 hours, 10-minute limit:
`youtube-engage --profile P --scheduled`), both with `--log-file
data\logs\youtube-engage.log`, uv by full path, the current user logged on,
`StartWhenAvailable` and `IgnoreNew`, as the topup task. `--scheduled` refuses
with exit 2, before the lock and any file or network, unless
`engagement.auto_run` is `true`: `scheduled runs are off for P
(engagement.auto_run is not true)`. Without the flag nothing changes.
`youtube-morning` (`morning`) runs `grow_watch_list`, then `find`, then `draft`
with per-kind limits (`morning_limits`): video comments up to
`MORNING_VIDEO_DRAFTS` (12, the cap plus 2), replies up to `MORNING_REPLY_DRAFTS`
(5), each minus the drafts of that kind waiting **for approval** (GENERATED and
not approved; since R10 an approved draft waiting to post is not counted, and
the line says how many there are), floored at 0. It prints one line with those
counts. Growth's error, refusal or exception is printed and find and draft
still run; it never changes the exit, which is the most serious of find and
draft. (Growth and find each take the channel lock in turn, as find and draft
always have.)

**Watch-list growth, tiers and rotation (R10, D-043, DEC-089).** Each profile's
watch list grows on its own to `engagement.watch_target` (default 150, at
most `WATCH_MAX` 200; a longer list refuses at config load). New optional
`engagement` keys: `discover_queries` (the strategist's search phrases),
`watch_target`, `removed_channels` (ids growth never re-adds; the dashboard's
and CLI's remove append to it, and a manual add lifts it). Watch entries gain
optional `tier`, `source` (`manual` or `growth:<query>`) and `last_upload_at`;
an old entry without them loads, its tier computed by `entry_tier`. `tier_for`
is `collab` for 5,000 to 15,000 subscribers inclusive, else `reach` (hidden is
`reach`). `grow_watch_list` (`youtube-grow --profile P [--dry-run]
[--max-units N]`) does nothing, and makes no call, when the list is at its
target or there are no queries. Otherwise it runs at most 3 searches, taking
queries in order from `growth.next_query` in the engage ledger (wrapping; it
moves only after a search was made) and alternating, per query
(`growth.uses`), `search.list type=channel` (relevance) with `type=video
order=date` over the last 14 days (the mode that finds small channels), 50
results each. `channels.list` (batches of 50, now with `part=status`, so
`made_for_kids` is read) gives subscribers and the uploads playlist; one
`playlistItems.list` per surviving candidate gives the newest upload. A channel
is added only if it is not ours, listed or removed, has 1,000+ subscribers
(hidden fails), uploaded in the last 14 days, and is not made for kids
(unreported is not kids). While the list holds under 40 collab channels,
collab candidates are tried first; a reach candidate is added only while reach
channels number under `watch_target - 40`, and is rejected before its
playlist call. The run's budget is 320 units (`--max-units` lowers it): before
every call it checks the budget and the day's quota and stops cleanly, and
every call is charged first through `_Google`, as `discover` does. Added
channels are written to the profile config after each search (atomic), and
their uploads playlists are cached in the ledger. One line per add, one
summary line (`added N (collab C, reach R); list now M of T; collab K of 40;
spent U units`).

`find` reads only the `FIND_CHANNELS_PER_RUN` (40) channels with the oldest
`last_read_at` in the ledger (never-read first; list order breaks ties), one
playlist page each (`PLAYLIST_MAX_PAGES` is 1), and stamps each when read (a
channel with no uploads playlist is stamped too, so it rotates). The reply scan
on our own videos is every run. `_pick_new` (`pick_info` supplies its facts)
takes at most one video per creator per run, skips a creator with a GENERATED
video draft already waiting (approved or not), takes the creator's newest
video, orders creators by our last live comment on them (never-commented
first, then oldest), and puts at least `COLLAB_MIN_DRAFTS` (4) collab creators
among the run's picks when that many have new videos. Replies stay oldest
first. In `engage`, before the window and gap checks, `_sweep_stale` moves an
approved video draft whose video was published over 7 days ago to TRASH with
`REASON_STALE` (`youtube_stale`, not an auto reason, so sticky), logged with its
title; unapproved stale drafts are left for Jeff, and a dry run only reports.
The dashboard's YouTube status carries `watch_target`, `watch_collab`,
`watch_reach`, `read_per_run` and each entry's `tier`; the page shows
`Watch list: M of T channels (collab K, reach R); read 40 a morning`, each
entry's tier, subscribers, source and last upload, a sort-by-tier toggle, and a
remove confirmation that says the channel will not come back. An engage run that posts nothing makes no
Google call and spends no unit: no approved draft returns before a `_Google`
session exists, then the window and the gap, then the per-record caps, all
from the clock and local files; only a chosen record reaches `_post_one`.
With `--log-file`, every printed line also goes to the file (a task has no
console), so the log shows what was drafted, posted or refused and when the
next comment is allowed.

**Comment scope (Y1-S, D-032).** Every comment endpoint needs
`youtube.force-ssl` in the stored token (§10.13). Before any network call,
each comment path checks `yt.comment_scope_problem(profile)`, which reads the
token file only, and refuses with `the <profile> YouTube token cannot use
comments (missing youtube.force-ssl). Re-run: .venv\Scripts\python.exe
tools\youtube_auth.py --profile <profile> --client-secrets <path>`, spending no
unit. `find` still lands watch-list videos and skips only the reply scan
(exit 2, `REFUSED the reply scan`); `draft` refuses before any Google or
OpenAI call when anything is NEW; `engage` refuses before the identity check,
dedupe and insert, leaving the approval in place. `_Google.call` refuses any
`commentThreads.*` or `comments.*` op the same way as a backstop. Each dry
run names the refusal a real run would hit. `status_view` carries
`comment_scope`. A missing token is left to `token_problem`.

**Policy.** `platform_policy.policy_for("youtube")` is the strategist's
`content/engagement/youtube-register.md`, copied verbatim (DEC-005); the
register's bullet lists are laid out as prompt bullet lines, as LinkedIn's and
X's are. `policy_for("youtube", platform_policy.REPLY)` is the own-video reply
variant: the same policy with the register's two replaced fields
(`system_voice`, `extra_rules`). `VARIANTS` declares it; an undeclared variant
raises, never falls back. `PlatformPolicy.input_chars` is how much of an item's
text the draft prompt quotes: 500 for LinkedIn and X (the literal they always
used), 3,000 for YouTube, whose input is a title, description, chapters and up
to 20 top comments. The register writes banned openers capitalised, so the
generator's opener check lowers them (X's were already lower case: no change
there). `tests/fixtures/engagement/youtube-register.md` is the build-time copy
the golden test parses; nothing reads the strategy repo at runtime.

**Named registers (Y2-T, D-033, DEC-077).** A profile picks its YouTube voice
with `engagement.register`. Absent or `"default"` is the policy above,
unchanged. `"teratomahouse"` is `content/engagement/youtube-register-teratomahouse.md`,
copied verbatim (DEC-005), with its own-video reply variant. Since R4 (D-037)
the reply variant overrides seven fields, not two: `system_voice`, `extra_rules`,
`tone_balance`, `opening_styles`, `overuse_guidance`, `good_question_endings`
and `short_examples`, so it does not inherit the viewer-voice styles. Its
`good_question_endings` is empty, and `create_authentic_comment_prompt` then
renders neither that heading nor a blank list.
`platform_policy.NAMED_REGISTERS` holds them as `{(platform, name): {variant:
policy}}`. `policy_for(platform, variant, register_name)` returns one, and an
unknown name or variant raises, never falls back. `register_names(platform)`
lists the names the config may use; any other value refuses at config load.
`AuthenticCommentGenerator(..., register_name=)` and `default_generator` build
in the profile's register. `register_for(rec, cfg)` gives the no-promotion
validator the same register's banned openers, at draft, approve and engage.
The fixture copy is `tests/fixtures/engagement/youtube-register-teratomahouse.md`.

**Blockchain Otter and The Benchwarmer Genius (Y3-B, D-062, DEC-121).** Two
more named registers, `"blockchainotter"` and `"benchwarmer"`, from
`content/engagement/youtube-register-blockchainotter.md` and
`youtube-register-benchwarmer.md`, verbatim, each with its seven-field reply
variant; fixture copies sit beside Teratoma's and
`tests/test_youtube_register_vp_brands.py` compares every field. Otter's text
forbids financial advice, prices not in the input, naming a coin, exchange or
wallet, and any contact or help offer; Benchwarmer's forbids betting words and
reasons for missed games. Both profiles' `engagement` blocks were written with
the name and handle a live `channels.list part=snippet mine=true` returned
(Blockchain Otter `@blockchainotter`, The Benchwarmer Genius
`@thebenchwarmergenius`), `auto_run: true`, an empty `watch_list` that grows by
R10's rules from 12 `discover_queries` each, `watch_target: 150`.
Quota: Otter's token is from project-a, so it shares `quota_group: project-a`
with topfive; Benchwarmer is alone in `project-c` (video-publisher's
`squareone` brand uses the same Google project but is not a profile here).
`automations_enabled` stays false on both; it does not gate this path. Both
tokens lack force-ssl until `youtube_auth.py --from-video-publisher --consent`
is run, so find refuses its reply scan and draft refuses before any call.

**Config.** `scheduled_posting.platforms.youtube.engagement`:
`channel_name`, `channel_handle` (the validator's own-channel check; both
missing is itself a refusal), `watch_list`, a list of `{channel_id, title,
subscribers, added_at}`, `auto_run` (true or false, default false; any
other type refuses), the `--scheduled` switch, and `register` (a name from
`register_names("youtube")`, default `"default"`). Unknown keys refuse, at both levels; a channel id must
be `UC` plus 22 characters and may appear once. V1's `CONFIG_KEYS` gained
`engagement`, which publishing never reads. The watch list is edited by
`youtube-watch --add/--remove` or the dashboard, through
`add_to_watch_list`/`remove_from_watch_list`, which rewrite the stored config
file (never the default-merged one).

**Files**, beside V1's under `data/<p>/youtube/`: `posts_db.json`, the shared
per-platform `PostStore(platform="youtube")` (no LinkedIn reconcile runs on
it), keyed by videoId, or for a reply by the viewer's top-level comment id;
and `engage_ledger.json`: `comments` (every attempt with its outcome, kind,
creator and whether it may be live), `ramp_started_at`, `next_allowed_at`,
`attempting`, and cached `uploads_playlists`. Each YouTube record carries a
`youtube` object (kind, video id, creator channel, title, description, parent
id, outcome, comment id). V1's `youtube_state.json` is only read, for our own
videos' titles.

**The path** (each step a function; `YouTubeAdapter` wraps them as the E1
engagement adapter, §12):

- `youtube-discover --query Q` (`discover`): `search.list` type=channel (100
  units) and one `channels.list` (1 unit) for titles and subscriber counts. It
  lists suggestions, flags those already listed, drops our own channel, and
  **adds nothing**. The dashboard's discover box is the same call; its Add
  button is the separate add route.
- `youtube-find` (`find`): the watch list's uploads playlists (one cached
  `channels.list`, then `playlistItems.list`, 1 unit a page, at most 2 pages,
  stopping at the first video older than 7 days), and our channel's threads
  (`commentThreads.list allThreadsRelatedToChannelId`, 1 unit) that are not
  ours, have no reply from us and are under 7 days old. Both land NEW. A key
  already in the store, in any state, or in the ledger, is never re-added.
- `youtube-draft --limit N` (`draft`; `--redraft KEY...` rewrites unapproved GENERATED drafts through the same path, refusing unknown, non-GENERATED or approved keys, logging the old text): the shared generator with the YouTube
  policy (the reply variant for replies). A video's input is its title,
  its description with sponsor and link lines stripped (`clean_description`,
  DEC-080; the stored record keeps the raw text), the description's chapter
  lines and up to 20 top comments
  (`commentThreads.list order=relevance`, 1 unit); a reply's is our video's
  title (local first, else `videos.list`) and the viewer's comment. No
  transcript, nothing outside the API. The result is GENERATED and
  unapproved. The no-promotion check runs on it and its findings are stored
  in `comment_meta.promotion`. Two advisory review flags are computed when a
  draft or redraft is written and stored in `comment_meta.flags` (D-036):
  `unfilled slot` (the text holds `[` or `]`) and `same opening as <key>` (first
  two words, lowercased, punctuation stripped, match another GENERATED draft).
  They show on the Review card, count on the run line, and never block approval.
- Review: the panel's YouTube tab (`?platform=youtube` on the comment, approve,
  approve_all, save and reject routes; no parameter is LinkedIn, unchanged).
  Approve on YouTube runs the no-promotion validator on the exact text and
  refuses (409, with the reason) until it passes. Save edits the store only.
- `youtube-engage` (`engage`), and the panel's "Post one approved comment"
  button: posts **at most one** comment per call, else says when the next is
  allowed. Below.

**Engage, in order.** An `attempting` mark left by a run that died mid-insert
is resolved first: that record is closed `TRASH(youtube_ambiguous)` and counted
live, never retried. Then: `split_approved` over the GENERATED drafts (none
approved: `0 posted: N not approved`); the window and the gap; per draft,
oldest approval first, the daily cap for its kind, one per creator per day
and one per item; the no-promotion validator, whose refusal withdraws the
approval (`reviewed_at` and `approved_hash` cleared, text kept) so the draft is
back in review. The first draft through is the one. Live: a quota pre-check for
the worst case (1 + 3 + 50 + 1 units), the identity check (`channels.list
mine`, the token must answer for `channel_id`), and dedupe on YouTube
(`commentThreads.list` for the video matched on our channel id, or the thread's
replies, at most 3 pages). Found: the record is COMMENTED with outcome
`already_commented`, nothing inserted. Then **the last step: a fresh read of
the store and `post_store.approval_refusal` on it**, plus the text must equal
the text selected. Then the `attempting` mark is written, the insert is charged
(50) and made, once.

**Outcomes.** `posted_visible`: the insert returned a comment id and the
comment is in the public listing (1 unit). `posted_held`: the insert returned
an id but the comment is not listed, or the listing failed. Held is never
re-posted (the record is COMMENTED with `youtube.outcome = posted_held`) and is
never reported as posted. `failed`: a 4xx closes the record
`TRASH(youtube_post_failed)` and does not count against pacing; no HTTP answer,
a 5xx, or a success with no id is **ambiguous**: closed
`TRASH(youtube_ambiguous)`, counted against pacing, never retried. A Google
quota error created nothing: the draft stays GENERATED and approved. A 404 on
dedupe closes the record UNAVAILABLE; `commentsDisabled` closes it
`TRASH(youtube_comments_disabled)`; any other read error stops the run with the
draft untouched. Every live or ambiguous comment sets `next_allowed_at` to now
plus the random gap and, for others' content, records `ramp_started_at` if it
has not been set (kept as data; DEC-086 retired the ramp).

**DEC-061 pins, as changed by DEC-086** (`youtube_engage.py` constants, each refusal naming itself):

| Pin | Code | Refusal |
|---|---|---|
| Others' videos: a flat 10/day from day 1 (no ramp) | `VIDEO_DAILY_CAP`, `daily_cap`, `cap_refusal` | `daily_cap: N of 10 comments on others' videos today` |
| Replies on our own videos: 20/day, counted separately | `REPLY_DAILY_CAP` | `reply_daily_cap: N of 20` |
| 08:00-21:00 Pacific | `WINDOW_START`, `WINDOW_END`, `window_refusal` | `outside_window` |
| Random 15-45 minute gap after any comment | `GAP_MINUTES`, `draw_gap`, `gap_refusal` | `gap: ... runs to <time>` |
| One comment per creator (the video's channel) per day | `CREATOR_COOLDOWN`, `creator_refusal` | `creator_1_day` |
| One comment per item (video, or viewer comment) | `item_refusal`, the store, YouTube dedupe | `already_commented_on_item` |
| No promotion: links, @-mentions, hashtags, "subscrib", our channel's name and handle, the register's banned openers | `promotion_refusals` | `promotion: <what>`, back to review |

Pacing counts ledger entries marked `live` (visible, held, ambiguous) on their
Pacific date. Each pacing refusal carries the time the next comment is allowed.

**Quota.** Every call is charged to V1's `quota_ledger.json` and logged to
`api_usage.jsonl` before it is made (`_Google.spend`); a call that would go
over the daily limit is not made. One comment costs 53 units with a one-page
dedupe (1 identity + 1 dedupe + 50 insert + 1 verify), at most 55.

**No-content skip (R5, D-038, DEC-080).** Before the top-comments read and any
OpenAI call, a video whose cleaned description has no line of 3 or more words,
no chapter lines, and whose title is under 6 words is not drafted: it goes to
TRASH with `youtube_no_content` (not an auto reason, so a re-find leaves it and
a person can restore it). The run line counts `skipped_no_content=N` and logs
each key with its title. `--redraft` of such a key trashes it instead of
replacing its draft. Top comments do not count as content.

**Selection gate (D-066 Q3, DEC-135).** Before drafting, video candidates
(kind `video` only; replies, pinned comments and `--redraft` are not gated) go
through `youtube_selection.py`, a verbatim copy of the strategist's
`youtube-selection.md` (golden: `tests/test_youtube_selection_golden.py` over
the byte copy in `tests/fixtures/engagement/`). `draft` takes the NEW videos
of creators with no draft waiting, newest first (`gate_candidates`), and only
when the run has a video slot. Per candidate (`run_gate`): a stored pass
(`youtube.gate.passed`) is reused without a call; no content is trashed as
above; `videos.list part=snippet,contentDetails,statistics` (1 unit per 50 ids,
charged first) stores `duration`, `views` and, when Google states them,
`default_language` / `default_audio_language` on the record; the language is
the declared one (`defaultLanguage`, then `defaultAudioLanguage`, any `en`
code is English), else non-English when over 30% of the title's and
description's letters are outside Latin script. A non-English video goes to
TRASH `youtube_gate` with `skip_reason` `language` before any OpenAI call.
Then the top comments (1 unit, reused by the draft) and the evaluator
(`AuthenticCommentGenerator.evaluate_youtube_video`: gpt-4o-mini, JSON mode,
temperature 0.2, `brand_description` by brand: the default register is
topfive, a named register is its own brand). `evaluator_gate` passes only
verdict `engage`, fit >= 7, substance >= 5 and a hook; anything else, an
evaluator error included, is TRASH `youtube_gate` with the evaluator's
`skip_reason` (or `evaluator_error`, or the failed condition). `youtube_gate`
is not an auto reason, like `youtube_no_content`. At most
`youtube_selection.MAX_EVALUATIONS` (40) evaluator calls a run; after three
errors in a row the gate stops; the rest stay NEW. A video `videos.list` does
not return stays NEW. Among passes, `_pick_videos(rank=...)` orders by
published in the last 48 hours first, then fit + substance; one per creator
and the collab minimum (DEC-089) still hold. Growth's two searches send
`relevanceLanguage=en`.

**YouTube prompts render only the register (D-066 Q3.5).** For platform
YouTube, `create_authentic_comment_prompt` renders no profile persona block
(`_build_persona_block`, with its "Aim for roughly" line), no topic block
(`platform_policy.on_topic_rules`) and no LinkedIn style-table example. The
one "Example of natural comment" is a `youtube_selection.STYLE_EXAMPLES`
line for a topfive video comment, else a line of the register's own
`short_examples` (other brands, and every own-video reply). The gate's hook
is a `HOOK: ...` line after it; replies carry none. LinkedIn and X render as
before.

*Verification anchor (11, Q3): 2027-01-01, branch `q1-comment-quality`;
`tests/test_youtube_selection.py` covers the language check both ways
(declared and script, the 30% edge) and the non-English skip with no
evaluator, top-comment or generator call; the gate passing and failing on each
condition; an evaluator error as a skip, three in a row stopping the gate; at
most 40 evaluated, newest first; `videos.list` charged at 1 unit, batched 50
and 10, its fields stored; the 48-hour order, one per creator and the collab
minimum under the rank; the real evaluator's model, temperature, JSON mode
and verbatim messages, and every error a skip; and teratomahouse, otter,
benchwarmer, topfive and reply prompts holding no persona, topic block or
LinkedIn example, with the hook reaching the generation prompt.*

**Re-checks and the engage report (D-066 Q4).** The verify right after the
insert reads the listing milliseconds after the write, and about 95% of
comments came back `posted_held`, own-video pinned comments included, which no
creator can hold: held at post is mostly read-after-write lag, not
moderation. So after the posting part, inside the same lock, the engage run
calls `recheck_posted`: every ledger entry with outcome `posted_visible` or
`posted_held` and a comment id is read back by id once at 24 h and once at
72 h (`recheck_due`; an entry already past 72 h gets only the 72 h check,
and `age_h` records the real age). `comments.list id=` (up to 50 ids, 1 unit)
and, for top-level comments, `commentThreads.list id=` for the reply count (1
unit), each charged through `_Google` first; at most 100 ids a run
(`RECHECK_MAX_IDS`). Visibility: not returned is `false` (`not_returned`);
Google's `moderationStatus` (filled only on our own videos) decides when
present (`published` is `true`; `heldForReview`, `likelySpam`, `rejected` are
`false`); without it (others' videos) the public listing decides: the video's
threads newest first, at most 3 pages, `false` once a page reaches threads
older than our comment, `null` when the 3 pages cannot tell; a reply reads
one page of its parent's replies. At most 20 comments a run need a listing
(`RECHECK_MAX_LISTINGS`); the rest wait. Recorded on the entry as
`checks.24h` / `checks.72h` = `{at, age_h, visible, why, like_count,
reply_count}`; `null` is unknown, never zero; entries without `checks` read
as not checked. A dry run prints `WOULD RECHECK` and makes no call. An API
error or refusal stops the step, records nothing for the failed batch (due
again next run), prints `RECHECK FAILED`, sets `summary.recheck.error` and
turns an OK exit into `EXIT_ERROR`; the posting part is already saved. A run
with nothing due makes no re-check call. `engage-report --profile P [--days
14]` (`engage_report`, `report_data`) prints per Pacific ISO week and kind
(video, reply, pinned): posted, held at post, visible at 24 h and 72 h (yes,
no, unknown), likes and replies from the latest check (with the unknown
count), the top 5 by likes + replies (text, video title), and the gate's
`skip_reason` counts from `TRASH(youtube_gate)` records. It reads the ledger
and the store JSON directly: no API, no lock, no write.

*Verification anchor (11, Q4): 2027-01-01, branch `q1-comment-quality`;
`tests/test_youtube_rechecks.py` covers the 24 h / 72 h schedule (not before
24 h, each once, past 72 h the 72 h only), 51 ids in 2 calls and 100 a run,
1 unit per call on the quota and paid-call ledgers, visibility true and false
from the moderation status, from the listing and from a parent's replies,
an undecidable listing as unknown, the dry run with no call and no write, an
API error and a quota refusal reported without undoing the post, and the
report's totals and read-only run.*

*Verification anchor (11, R5): 2026-11-30, branch `r5-sponsor-strip-skip`;
`tests/test_youtube_sponsor_strip.py` drops one line per pattern, keeps a
chapter line with a URL and plain story text, and fires and withholds the skip
(six-word title, one story line, chapters), with no Google or OpenAI call and
no usage line on a skip, no revival by a re-find, and the redraft trashing.*

*Verification anchor (11, R3): 2026-11-29, branch `r3-register-slots-flags`;
`tests/test_youtube_review_flags.py` fires and withholds each review flag,
reads them back through the Review API view, and approves a flagged draft.
With the flags disabled 5 of its 9 tests went red.*

*Verification anchor (11, Y2-T): 2026-11-27, branch `y2t-teratoma-comments`;
`tests/test_youtube_register_teratomahouse.py` compares every length and
register field and (since R4, 2026-11-30) the reply variant's seven fields with the fixture copy,
spot-checks raw text, refuses unknown names and variants, refuses six bad
`register` values at config load, and drives the validator, generator, draft
and prompt in the named register. `tests/test_youtube_policy_golden.py`,
unchanged, still pins Top Five's register and LinkedIn and X.
`tests/test_youtube_api.py` covers `my_channel_snippet`. Live, teratomahouse:
`channels.list part=snippet mine=true` answered `UCB-uYMWucCp50Uq0dvuOOGA`,
"Teratoma House", `@teratomahouse`; 6 of 14 candidates resolved and were added.*

*Verification anchor (11, Y3-B): 2026-12-31, branch
`y3b-otter-benchwarmer-comments`; `tests/test_youtube_register_vp_brands.py`
compares every length, register and reply field of both registers with the
fixture copies, spot-checks raw text (a one-word mutation of Benchwarmer's
`extra_rules` turned 2 tests red), and drives config, validator, generator and
prompt in each register. Live: `channels.list part=snippet mine=true` answered
`UCEEIiYsQOlglxwQ6yHezBgg` "Blockchain Otter" `@blockchainotter` and
`UCFwZMmJ1GQdiizTBf4VPpBw` "The Benchwarmer Genius" `@thebenchwarmergenius`.*

*Verification anchor (11, R10): 2026-12-06, branch `r10-youtube-watch-growth`;
`tests/test_youtube_growth.py` covers the tier boundaries (4,999, 5,000,
15,000, 15,001, hidden), old entries loading, every growth filter alone, the
collab-first order and the reach ceiling, the target and `WATCH_MAX` stops, the
unit budget stopping mid-run with the ledger summing to the spend, the day's
quota stopping before any call, the query cursor wrapping and the mode
alternating, a removed channel never re-added, morning continuing after a growth
error and after a growth exception, rotation taking the oldest-read 40 and
stamping them, one draft per creator, the creator order, the collab minimum
with 0, 2 and 6 collab creators, the morning target ignoring approved drafts,
and stale approved drafts trashed while a 6-day-old one posts. Mutating each of
the reach ceiling, collab-first order, stale rule, budget check, collab minimum,
removal check and rotation turns a test red.*

*Verification anchor (11, Y2-S): 2026-11-27, branch `y2s-comment-schedule`;
`tests/test_youtube_schedule.py` covers `auto_run` absent, false, true and six
wrong types; `--scheduled` refusing engage and morning with a Google stand-in
that fails on any use, no quota or paid-call line, and no ledger written, and
proceeding when true; no approved draft, outside the window, inside the gap
and over the cap each posting nothing with no Google use, and the stand-in
failing a run that would post; morning's limits (waiting approved or not, the
floor at 0, the 12 target), never approving, both refusals printed without
force-ssl, draft after a find error, the dry run; the CLI routing,
`--scheduled` refused on other commands, the log file getting each line once;
and the task script parsed (both commands, triggers, repetition, limits,
principal, `-Remove`), never run. Turning the gate off turns four red.*

*Verification anchor (11, Y1-S): 2026-11-26, branch `y1s-comment-scope`;
`tests/test_youtube_engage.py` covers the refusal text for the old two
scopes, no scopes, malformed and empty; find landing videos with no comment
read and no unit; draft refusing with no Google, generator or ledger call;
engage refusing for a video and a reply with the approval kept; the
`_Google.call` backstop on all four comment ops; each dry run; and each path
proceeding with force-ssl. Making the gate always pass turns ten red. Live,
topfive: `youtube-draft --limit 1` printed the refusal with exit 2, and
`youtube-find --dry-run` named it; `api_usage.jsonl` and the quota ledger
were unchanged.*

*Verification anchor (11): 2026-11-22, branch `y1-youtube-comments`;
`tests/test_youtube_engage.py` (every pin both ways, each promotion kind, the
approval gate True and False: approved, unapproved, edited after approval,
wrong status, withdrawn mid-run; dedupe local, remote page 2, the 3-page cap,
replies, 404; the three outcomes plus ambiguous, quota and the mid-insert
crash; exact quota charges with each fake Google call asserting its ledger
lines were written first; discover adds nothing; find and draft inputs; the
CLI), `tests/test_youtube_engage_dashboard.py` (the YouTube tab's routes),
`tests/test_youtube_policy_golden.py` (every field against the register copy;
LinkedIn and X against `tests/goldens/platform_policies_main.json` from main
913a5ec), and `tests/test_network_guard.py` (the suite-wide socket guard fails
a raw connect, a lookup, urllib and a real Google client call).*

---

## 12. Engagement adapters (E1, D-027)

PLATFORM_REFACTOR §9's adapter boundary, extracted from the LinkedIn path with
no LinkedIn behaviour change. `engagement_adapter.py` is the interface and the
shared side; each platform's engagement is one adapter.

**The interface** (`EngagementAdapter`, an ABC), per platform:

| Method | Answers | Rule |
|---|---|---|
| `find(**options)` | candidate posts, landing NEW in the platform's store | |
| `classify(record)` | `Classification`: `ok`, `gone` or `unclear` | `gone` only on a positive signal; everything else `unclear`, retried (PRINCIPLES §5) |
| `already_commented(record)` | `ThreadCheck(already, reason, evidence)` | asked of the thread, never of our own records |
| `post_and_verify(record)` | `PostResult(posted, outcome, proof, ...)` | `posted` only on positive proof |
| `like(record)` | `LikeResult(state, proven, reason)` | `placed`, `already_liked`, `miss`, or `not_applicable`; never inferred by negation |
| `selectors()` | a **browser** adapter's selector_health entries; `None` for an **API** adapter | see below |

**Selectors (amends §9's wording).** §9 says an adapter registers its
selectors as class constants in `selector_health`. That holds for **browser**
adapters (`kind = BROWSER`): `selectors()` returns its registry entries and
`selector_contract_problems` requires each to be in `SELECTOR_REGISTRY`
exactly as declared. An **API** adapter (`kind = API`) has no page and so no
selectors: `selectors()` returns `None` and `SELECTORS_EXEMPT_REASON` must say
why. YouTube is an API adapter and is exempt.

**The shared side** keeps the E0 gate: `approval_refusal_for(record, text,
strip=)` is `post_store.approval_refusal` plus "the text to post is the
approved text". LinkedIn's poster compares stripped (its TXT parser strips),
YouTube exactly; both call it on a fresh store read, last. `engage_one(adapter,
record, reload=)` is the shared one-item order: approval, classify, thread,
like, approval again on `reload(key)`, post and verify. LinkedIn's batch run
does not use it (below); it is what a new adapter is driven by, and the tests
drive the LinkedIn adapter through it against the poster's fake page.

**LinkedIn** (`linkedin_adapter.LinkedInAdapter`, browser) is a wrapper over
`LinkedInCommentPoster` and `LinkedInAIPostFinder` with no behaviour of its
own: `classify` is `navigate_to_post` plus `last_navigation` (`UNAVAILABLE` is
`gone`; `timeout`, `unclear` and a navigation error are `unclear`, named in
`detail`); `already_commented` is `already_commented_here`; `like` is
`like_post`, its state read from `last_like_outcome`, which `note_like_state`
now records on every verdict (`already_liked` is proven by a known liked-state
selector; `placed` is reported unproven, because the liked state is not re-read
after the click); `post_and_verify` is `post_comment`, which verifies in the
thread. The batch path is unchanged: the dashboard and the scheduler still hand
a TXT file to `comment_poster` in a subprocess and its loop (§5) decides.
What moved into `linkedin_adapter`, from where E0-A found it:

| LinkedIn-specific | Now | Was |
|---|---|---|
| TXT handoff | `write_comments_file` (re-exported as `scheduler.write_comments_file`), `write_handoff` (the dashboard's `_write_poster_input` writes through it) | `scheduler.py`, `dashboard.py` |
| Subprocess commands with `--allow-production` | `poster_command`, `finder_command` | `dashboard._post_comments_job`, `_scrape_job` |
| Posting-path selector_health entries | `registry_entries` (§8.2) | `selector_health.SELECTOR_REGISTRY` literal |
| Post identity (`activity`/`ugcPost`/`share`/`groupPost`) | `LinkedInAdapter.native_id`, over the poster's `post_identity` | unchanged |
| Ledger keys the store reconciles from; `ad`/`job_card` trash reasons | `LEDGER_KEYS`, `TRASH_REASONS` (named; the reconcile is still `post_store`'s) | `post_store.py` |

Not moved, on purpose: routes defaulting to `post_store.LINKEDIN` (a missing
`?platform=` is LinkedIn, DEC-063), the store's UNAVAILABLE meaning, and the UI
step labels. First comments on our own posts (`first_comment.py`,
`csv_pipeline.py`) keep calling the poster's primitives directly: they are
publishing, not engagement, and their "already there" check deliberately
differs (`first_comment_already_present`, MAINTENANCE §6.6).

**YouTube** (`youtube_engage.YouTubeAdapter`, API) wraps the Y1 functions, and
`_post_one` now goes through it. `classify` and `already_commented` are one
read, the dedupe listing, made once per record: its items are the thread, a
404 on it is `gone`, `commentsDisabled` is `gone` with that `detail`, anything
else `unclear` (which stops the run, as before). `post_and_verify` is the one
insert plus verify; `posted` is True only for `posted_visible`, and
`posted_held` carries its comment id as proof but is not success (DEC-063).
`like` is `not_applicable` and says so; nothing is attempted.

**The no-change proof.** `tests/test_e1_golden.py` re-runs
`tests/e1_golden_harness.py` and compares, line for line, with
`tests/fixtures/e1_golden/expected.json`, which the same harness wrote from the
pre-E1 code (`main` @ `e8d58b7`): the poster's decisions over a TXT handoff
against a fake page (posted, like missing, gone, timeout, unclear, our comment
already there by marker and by text, a submit that never lands, not approved,
edited after approval, already in the ledger, past the count: what was
published and liked, the run result, the ledger, the reconciled store, the
poster's log lines, the failure captures, the RUN counts), the scheduler's and
the dashboard's selections, notes, TXT handoffs and poster argv, the composed
LinkedIn and X prompts with OpenAI faked, the selector registry, and
`post_identity`. Regenerating the golden defeats it.

*Verification anchor (12): 2026-11-22, branch `e1-adapter-boundary`;
`tests/test_e1_golden.py`, `tests/test_engagement_adapter.py` (each adapter
verdict both ways on LinkedIn's fake page and on stubbed YouTube reads, the
selector contract held and broken, the registry's selectors against the
golden's, the shared approval check, `engage_one`).*

### 12.1 Instagram (E2, E3, D-027): offline only, every selector unverified

Instagram is a **browser** adapter, `instagram_adapter.InstagramAdapter`, in
Selenium, written fresh. `instagram_bot` (Playwright, read only) was the
reference for the selectors, the `/p/<shortcode>/` permalink, the og-meta
reading and the pacing; nothing is imported from it. It has never run live.

**Policy (E2).** `policy_for("instagram")` is
`content/engagement/instagram-register.md`, copied verbatim (DEC-005), with a
golden test against the copy in `tests/fixtures/engagement/`
(`tests/test_instagram_policy_golden.py`). LinkedIn, X and YouTube are pinned
unchanged in the same test. `input_chars` is the shared 500 (one caption).
The id is `platforms.INSTAGRAM`, outside `platforms.ALL` (no Buffer channel).

**Rules that are data checks (E2).** `instagram_engage.draft_refusals(text,
caption=, cfg=, previous=)` returns named reasons, each tested both ways
(`tests/test_instagram_rules.py`):

| Rule | Check |
|---|---|
| length | over the register's `hard_max` (300 chars); `empty` |
| emoji | `emoji_count > 1`. Emoji blocks; a ZWJ sequence, flag pair, keycap or skin-tone variant is one; ©, ™, arrows are not emoji |
| hashtags, links, @-mentions, promotion | as Y1's validator: `#tag`, a URL or bare domain, `@name`, "follow me", "check out my", "link in bio"..., our `identity_slug`, the register's banned openers. No `identity_slug` refuses everything |
| caption language | `detect_language`, stdlib: dominant Unicode script, then function-word hits for en/es/fr/de/pt/it/nl (at least 2 hits, leading the runner-up by 1.5x). Only a confident disagreement refuses; short text is `latin`/`unknown` and passes; other Latin languages read as `latin`; Russian and Ukrainian are both `cyrillic` |
| near-duplicates | Jaccard similarity of character trigrams (lowercased, NFKC, punctuation as spaces) against our COMMENTED comments and other approved drafts to the same `author_handle`; refused at `NEAR_DUPLICATE_THRESHOLD = 0.6` |
| appearance | `APPEARANCE_PATTERNS`, an English phrase list ("you look", "your smile", "you're so pretty", ...), the backstop to the register's craft rule 3 |

A refusal at engage time is `instagram_rules: <reasons>`; `send_back_to_review`
withdraws the approval and keeps the text and the reason in `comment_meta`.
`approve_refusal(profile, rec, text)` is the same check for an approve route
(none is wired yet: the Review routes still serve LinkedIn and YouTube only).

**Config.** `scheduled_posting.platforms.instagram` =
`{identity_slug, engagement: {max_followers, skip_verified}}`; unknown keys
and wrong types refuse. `identity_slug` is the account we act as. The account
filter (`account_refusal`, used by `find`) skips an author over
`max_followers`, with a verified badge (when `skip_verified`, default true),
or with either one unread. `max_followers` has **no default**: unset skips
every account.

**Store.** `PostStore(platform="instagram")`, `data/<p>/instagram/posts_db.json`,
keyed by shortcode, with an `instagram` block (`author_handle`, `followers`,
`verified`, `filter_reason`, outcome, like state). `find` lands a filtered
author's post as `TRASH(instagram_account_skipped)` so the skip is counted.
A comment submitted but not seen is `TRASH(instagram_unverified)`, never
retried; gone is UNAVAILABLE; already commented and posted are COMMENTED;
anything unclear stays GENERATED and approved.

**Selectors.** Every one is a class constant on `InstagramAdapter`, with an
`UNVERIFIED` comment naming its source, registered through
`instagram_adapter.registry_entries()` with `"verified": False` on pages
`ig_feed`, `ig_post`, `ig_profile` (invisible to every LinkedIn and X check).
The offline gate is `tests/fixtures/instagram/*.html`, hand-written and
synthetic, also marked unverified. The action-bar like is scoped to
`section` because the thread's own Like hearts are decoys; the submit is the
one `Post` inside the form.

**The live gate.** The adapter treats every driver as live unless it declares
`IG_OFFLINE_FIXTURE = True` (only the test fake does). A live run needs
`live_pass_problem()` to be None: `data/<p>/instagram/selector_health_live.json`
exists, is a live run, HEALTHY, for the configured `identity_slug`, for the
exact selectors now in the code (sha256 fingerprint), covering all three
pages, and is under 7 days old. It is written only by
`python -m linkedin_automation.instagram_adapter health --profile <p>
--post-url <post>`, which opens the feed, the post and our own profile,
counts every entry and clicks and types nothing. An identity in
`PRODUCTION_IDENTITY_SLUGS` is refused with no override, on top of
`create_driver`'s own guard.

**Verdicts.** `classify`: `gone` only on Instagram's "page isn't available"
text; signed out is `unclear(auth_wall)`; the configured account not proven
signed in (its avatar link outside the post) is `unclear(identity_unproven)`;
a post that does not render as its own shortcode within the bounded wait is
`unclear`. `already_commented` asks the shown thread for a comment by
`identity_slug` (Instagram shows only part of a long thread). `like` is
`placed` only when the liked state is read after the click, `already_liked`
on the liked state, otherwise a named `miss`. `post_and_verify` re-checks the
E0 gate, refuses text ChromeDriver cannot type (outside the BMP, so most
emoji), checks the typed value, and reports posted only when a comment by
`identity_slug` with the exact text is in the thread, and still there after a
reload (Instagram draws a new comment before the server keeps it, so the
first sighting alone is not proof). Every wait is one
bounded, polled deadline; every failure is captured as `failure_ig_<reason>`.
`engage_item(profile, key, adapter)` is the one-item path: E0 gate, E2 rules,
live gate, `engage_one` with a fresh store read last, then the store outcome.

**Not here yet (E4).** No live call has been made. No CLI or dashboard
button posts, no scheduler job exists, nothing is enabled. DEC-061's pacing
pins (cap, window, gap, one per creator per day) are not applied to
Instagram; they belong with E4's run path.

*Verification anchor (12.1): 2026-11-22, branch `e3-instagram`;
`tests/test_instagram_policy_golden.py`, `tests/test_instagram_rules.py`,
`tests/test_instagram_adapter.py` (each verifier True and False against the
synthetic fixtures, the live gate shut and opened by a recorded pass, the
fixture gate per page, the registry entries unverified).*
