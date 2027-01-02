# LinkedIn Automation Dashboard

Automated LinkedIn engagement system with a web dashboard for managing comments, posts, and connections across multiple LinkedIn profiles.

It finds relevant posts in your feed, drafts authentic first-person comments with
GPT, lets you review them, and posts them with human-like browser behavior. It can
also send connection requests and publish your own thought-leadership posts, all on
a randomized, human-paced schedule.

> ### ⚠️ Personal use only — read this first
>
> This project **automates a real LinkedIn account** using your own logged-in
> browser session. Automating LinkedIn is against
> [LinkedIn's User Agreement](https://www.linkedin.com/legal/user-agreement) and
> can get your account **restricted or permanently banned**.
>
> - It is provided **as-is, for personal and educational use, with no warranty.**
> - **Use it at your own risk.** You are solely responsible for how you use it and
>   for any consequences to your account.
> - Respect other people: don't spam, don't harvest data, keep volumes low, and
>   keep the human-in-the-loop review steps on.
>
> The author does not endorse violating any platform's terms of service.

## Quick Start

On Windows you can just run `setup.bat` (installs deps, creates `.env`, makes
`data/`) then `run.bat`. Or do it manually:

```bash
# 1. Install uv (if you don't have it)
# Windows: powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
# Mac/Linux: curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Create venv and install dependencies
uv venv
uv pip install -r requirements.txt
uv pip install -r requirements-dev.txt   # test/lint tooling (optional)

# 3. Set up credentials
copy .env.example .env
# Edit .env with your OpenAI API key

# 4. Add a LinkedIn profile (prompts for username/password; special chars OK)
uv run python -m linkedin_automation.profile_manager add <name>

# 5. Log in once (opens Chrome; log in, then close it — the session persists)
uv run python tools/login_check.py --profile <name>

# 6. Launch dashboard
uv run python -m linkedin_automation.dashboard
# Open http://localhost:6500
```

> If a scrape/post/connect run reports **"Login required. Run tools/login_check.py
> --profile <name>"**, your LinkedIn session has expired — re-run step 5.

## Project Structure

The core code is a Python package (`linkedin_automation/`); standalone
maintenance scripts live in `tools/`. Launch everything from the project root.
For how the pieces fit together — and the rules a change must not break — read
**[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

```
linkedin-automation/
├── linkedin_automation/                # the application package
│   ├── __init__.py
│   ├── dashboard.py                    # Flask backend + JSON API (the entry point)
│   ├── templates/dashboard.html        # Web UI (served by the dashboard)
│   ├── profile_manager.py              # Multi-profile credentials, sessions, exit codes, CLI
│   ├── comment_fields.py               # Canonical comment-field normalization + TXT format
│   ├── human_behavior.py               # Human-like browser behavior (mouse/typing/scroll/breaks)
│   ├── post_finder.py                  # Scrapes the feed + classifies ads/job cards
│   ├── comment_generator.py            # GPT comment generation
│   ├── comment_poster.py               # Posts comments via Selenium
│   ├── engagement_adapter.py           # Engagement adapter interface + shared approval check
│   ├── linkedin_adapter.py             # LinkedIn's adapter: poster/finder wrapper, TXT handoff
│   ├── instagram_engage.py             # Instagram config, draft rules, account filter (E2)
│   ├── instagram_adapter.py            # Instagram's Selenium adapter + live selector pass (E3, offline only)
│   ├── auto_connector.py               # Sends connection requests
│   ├── post_generator.py               # Generates LinkedIn posts (thought leadership + articles)
│   ├── poster.py                       # Publishes posts to the LinkedIn feed
│   ├── post_store.py                   # Central per-profile post lifecycle store
│   ├── scheduler.py                    # Randomized twice-daily auto-post engine
│   ├── failure_capture.py              # Screenshots + DOM sidecars on browser errors
│   ├── run_log.py                      # Per-run file log + per-step timing for the poster
│   ├── post_urn.py                     # One grammar for LinkedIn post URNs (scraper + poster)
│   ├── direct_publish.py               # Bluesky/Threads queue + due-post sender (D-065)
│   ├── bluesky_client.py               # Bluesky over the AT Protocol
│   ├── threads_client.py               # Threads API client + token refresh
│   └── selector_health.py              # Detects when LinkedIn's DOM breaks selectors
├── tools/                              # standalone maintenance / diagnostic scripts
│   ├── login_check.py                  # Check/establish a profile's LinkedIn session
│   ├── reconcile_bins.py               # Reconcile + print lifecycle bins
│   ├── feed_dump.py / connector_dump.py  # Selector-debug helpers (dump live DOM)
│   ├── threads_auth.py                 # Mint a profile's Threads token (Jeff runs it)
│   └── run_linkedin_workflow.py        # Non-dashboard CLI pipeline runner
├── tests/                              # pytest suite (no browser/network/OpenAI)
├── default_profile_config.json         # Per-profile config template
├── requirements.txt
├── requirements-dev.txt                # pytest, pytest-cov, ruff, pre-commit (pinned)
├── conftest.py                         # puts project root on sys.path for tests
├── setup.bat / run.bat
├── .env                                # Your API keys (create from .env.example)
├── .env.example
├── .gitignore
├── docs/
│   ├── ARCHITECTURE.md                 # Pipeline, state model, data layout, rules
│   ├── MAINTENANCE.md                  # Selector-repair runbook + live DOM facts
│   ├── PRINCIPLES.md                   # How work is done on this repo
│   ├── SCHEDULED_POSTING.md            # Buffer/CSV scheduled posting
│   └── HANDOFF.md                      # Executor pointer: branches, next action
├── README.md / CONTRIBUTING.md / LICENSE
├── logs/                               # run_<profile>_<ts>.log per comment-posting run (git-ignored):
│                                       #   STEP/POLL/COMMENT/RUN timing lines, file only
└── data/                               # Auto-created at runtime (git-ignored)
    ├── profiles/
    │   ├── profiles.json               # Encrypted credentials
    │   └── chrome_sessions/            # Per-profile Chrome data
    └── <profile_name>/
        ├── posts_db.json               # Central post lifecycle store (status per post)
        ├── linkedin_timeline/          # Scraped posts JSON (stage transport)
        └── quality_comments/           # Generated comments, progress tracking
            ├── comments_*.json
            ├── daily_comments_*.txt
            ├── posting_progress.json   # Authoritative posted ledger
            └── archived/
```

Everything runs from the project root: the app as `python -m
linkedin_automation.dashboard`, package modules the dashboard shells out to as
`python -m linkedin_automation.<module>`, and the `tools/` scripts as `python
tools/<script>.py` (each puts the project root on `sys.path` so
`import linkedin_automation` resolves). Runtime data always lands in `data/` at
the project root, regardless of where you launch from.

### Post lifecycle (`posts_db.json`)

> **See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) §1** for the full contract — every
> reader and its source, the reconciliation order, the load-bearing gotchas, and
> the invariants. This section is the summary.

Every scraped post has one explicit status in a central per-profile store
(`linkedin_automation/post_store.py` → `data/<profile>/posts_db.json`) instead of its state being
scattered across files:

```
NEW ──generate──▶ GENERATED ──post──▶ COMMENTED
 │                    │  │
 │                    │  └──post gone from LinkedIn──▶ UNAVAILABLE (terminal)
 │                    │
 └────reject──────────┴──────▶ TRASH (ad | job_card | low_quality | no_url |
                                      evaluator_rejected | manual)
                                  └──restore──▶ NEW / GENERATED
```

**The store is the source of truth for every list the dashboard shows, not just
for the counts.** Files on disk are derived output, never state.

- **Scrape** writes quality posts as `NEW`; ads/job cards and below-threshold
  posts go straight to `TRASH` with a reason (previously they were silently
  dropped). **Generate** moves `NEW → GENERATED` and attaches the draft.
  **Reject** (or "Remove Unchecked" in Review Posts) sends a post to
  `TRASH(manual)` — remembered, not lost — and **Restore** brings it back.
- Recruiter job ads are caught at scrape time as `TRASH(job_card)`. Detection
  needs *both* a hiring headline and the structural shape of a job listing
  (`Location:` / `Experience:` / `send your resume` / `(1–2 years)` …), so a post
  that merely mentions hiring — including someone sharing a role with their own
  commentary — is not filtered. If you tune this, re-check it against your own
  `COMMENTED` + `GENERATED` posts first: a false positive silently costs you real
  engagement.
- A post with **no URL** can't be commented on or posted (nothing to link to),
  so it is trashed as `TRASH(no_url)` — at scrape time if URL extraction failed,
  and on `reconcile` for any URL-less post still stuck in `NEW`. A large `no_url`
  pile in the Trash view is a signal that clipboard URL extraction is missing
  posts. Restoring one puts it back in `NEW`; if it still has no URL the next
  reconcile re-trashes it.
- A post the comment **evaluator** turns down becomes `TRASH(evaluator_rejected)`.
  Without that transition it stayed `NEW` and was re-sent to the LLM — and
  re-billed — on every run. It is restorable like any trashed post.
- A post that is **gone from LinkedIn** (deleted, taken down, made private)
  becomes `UNAVAILABLE`. Only the poster can observe that, so it records the URL
  under `unavailable_posts` in `posting_progress.json` and the store reconciles
  from there. It is terminal and leaves the posting queue for good, is never set
  over `COMMENTED`, and is not a failure: the run counts it separately. It is set
  only on a positive signal (a redirect off the post, or an explicit removed
  notice). A page that never loads, a login wall, or a page-load timeout stays
  queued and is retried. See [docs/MAINTENANCE.md](docs/MAINTENANCE.md) §7.
- **Every tab reads this store, so bin counts and tab contents always agree.**
  Review Posts lists the `NEW` bin (across every scrape, not just the latest
  file); Review Comments lists the `GENERATED` bin with each draft; the Post step
  posts from the `GENERATED` bin. `bin count N` ⇒ the tab shows `N`.
- **A filtered list always says what it filtered.** Once you approve a draft in
  Review Comments it is stamped `reviewed_at` and leaves the review queue, and the
  subtitle then reads "N already reviewed and awaiting posting (M drafted in
  total)". A short list is never ambiguous with data loss.
- **Comment generation is driven by this store**, not by "the latest scrape
  file" and not by whatever you selected in Review Posts. Clicking *Generate*
  reconciles the store, takes every `NEW` post (across all scrapes), and generates
  for those. To generate from a specific file instead, use the CLI:
  `uv run python -m linkedin_automation.comment_generator <file> --profile <name>`.
- `posting_progress.json` stays the authoritative record of what was actually
  posted; the store *reconciles* on every read (`reconcile`): a `NEW` post whose
  URL was already posted becomes `COMMENTED`, a post the poster found gone becomes
  `UNAVAILABLE` (before the draft steps, so a leftover draft cannot revive it), a
  `NEW` post that already has a
  draft in a `comments_*`/`ready_*` file becomes `GENERATED`, a `GENERATED` post
  whose draft went missing has it recovered from a comment file (or is demoted to
  `NEW` to regenerate), and any post still `NEW` with no URL becomes
  `TRASH(no_url)` (that step runs last, so a post reconciled to
  COMMENTED/GENERATED is never trashed). This keeps the bin counts honest and
  never resurrects a manually-trashed post.
- On first use the store is seeded from existing scrape/comment/progress files
  (`migrate_from_legacy`), so no history is lost. Identity/dedup matches the
  dashboard's existing URL/hash rule.
- Diagnostic: `uv run python tools/reconcile_bins.py --profile <name>` reconciles the
  store and prints before/after bin counts, per-rule actions, and a TRASH-by-reason
  breakdown (add `--dry-run` to preview without saving). One-off cleanup for stores
  predating the `evaluator_rejected` state:
  `--backfill-evaluator-rejected` moves `NEW` posts that a past generator run
  evaluated and dropped into `TRASH(evaluator_rejected)`. That is *inferred* from
  past generator input files rather than recorded, so it is opt-in and restorable —
  preview it with `--dry-run` first.
- API: `GET /api/posts/<profile>/lifecycle[?status=]` (counts + posts),
  `GET /api/posts/<profile>` (the `NEW` bin), `GET /api/comments/<profile>`
  (the `GENERATED` bin; `?include_reviewed=1` for the whole bin),
  `POST .../reject`, `POST .../restore`. The dashboard shows a counts strip for
  all four bins and a Trash view (grouped by reason, with Restore).

## Dashboard Features

### Comment Pipeline (5-step)
1. **Scrape** — Find quality AI-related posts on LinkedIn
2. **Review Posts** — Remove low-quality posts before generating
3. **Generate** — Create authentic comments via GPT-4o-mini (no cap by default — generates for every engaging post; check "no limit" or set a max). Generation is OpenAI-only, so there's no rate-limit reason to cap it
4. **Review Comments** — Edit/remove before posting
5. **Post** — Automatically post comments with human-like behavior

### Post Creator
- Generate thought leadership posts (8 style types)
- Generate article reaction posts from URLs
- Queue system with publish controls

### Auto-Connector
- Bulk send connection requests from search results
- Handles LinkedIn's shadow DOM for "Send without a note"
- Rate limiting and daily caps

### Scheduler
- Auto-posts queued comments on a **randomized twice-daily** schedule (default
  morning 8–11am, afternoon 2–5pm), plus an optional daily scrape to refill the
  pipeline (off by default).
- Randomization is deliberate (avoids LinkedIn automation detection): the exact
  fire time within each window is re-rolled daily, the count per run is random
  within `count_min`–`count_max` (default 4–8), and each run has a `skip_chance`
  (default 0.1) of being skipped entirely. Two runs never fire closer than a
  minimum gap.
- Runs as a background thread **inside the dashboard** — active only while the
  dashboard is open. Missed windows (dashboard closed) are not caught up.
- Works through the GENERATED lifecycle queue until empty; an empty queue logs
  "No comments queued" and does nothing. Scheduled runs reuse the same
  `run_job` / one-browser-task-per-profile lock as manual actions.
- Config lives under `"scheduler"` in the profile config. API:
  `GET /api/scheduler/<profile>/status`, `POST .../toggle` (master or a job),
  `POST .../config` (windows/counts), `POST .../run-now` (fire immediately).

### Buffer top-up (`topup`)
- One headless command sends a channel's earliest queued rows into Buffer, up
  to its free slots minus a reserve (default 2), from stored state:
  `uv run python tools/run_scheduled_posts.py topup --profile <p> --platform <ch> [--reserve N] [--dry-run] [--log-file F]`.
- Each row must pass a board check (in the overlay's `approved_boards` and on
  Buffer's board list) and a link check (2xx, no redirect, a real page title),
  or it is skipped and left queued. An overdue queue is re-dated first from the
  overlay's `cadence`. Row keys never move.
- Needs `approved_boards` and `cadence` in `scheduled_posting.platforms.<ch>`
  of the profile config (`topup_reserve` optional); a channel without them is
  refused. It also refuses while the profile's drain is on, and while the
  dashboard is scheduling that channel (a shared per-channel lock file).
- Exit codes: 0 ok (including nothing to do), 1 Buffer error, 2 refused,
  3 production identity refused.
- `tools/setup_topup_task.ps1 -Profile <p> -Platform <ch> [-Remove]` registers
  a Windows task that runs it daily at 07:00, 13:00 and 21:00, logging to
  `data/logs/topup.log`. Run it yourself; nothing registers it for you.

### Topical posts (`topical-post`)
- Put out a post that cannot wait for its turn, on a Buffer channel (LinkedIn,
  X, Pinterest). Two modes:
  - **Extra**: queued at its slot and sent to Buffer now; nothing else moves.
  - **Bump**: takes the slot; that queued post and every later one shift one
    slot. Sent now only when it is first in line.
- `uv run python tools/run_scheduled_posts.py topical-post --profile <p> --platform <ch> (--extra | --bump) [--date YYYY-MM-DD|next] [--window NAME] (--text TEXT | --text-file F) [--image-url PATH] [--link U] [--dry-run]`.
  `--image-url` is a local image file (the row's `image_path`).
- A bump is refused on or before the last post already in Buffer ("use
  Extra"), and when the queue's first post is overdue. Posts already in Buffer
  and held posts never move; row keys never move. The re-date and the top-up
  leave a topical post's slot alone.
- Dashboard: the add-post form's Topical choice (Normal, Extra, Bump), then
  Preview and Confirm. Exit codes as `topup`.

### Books and holds (Pinterest)
- For a channel whose overlay has a `books` section (`content_root`,
  `series_order`, `csv_board_series`, `board_map`, `link_keep_prefix_series`),
  new books in the content folder are queued from the app, without a dispatch:
  - `run_scheduled_posts.py books --profile <p> --platform <ch>`: every book
    folder with its pins, already queued, held, and new.
  - `add-book --book <folder> [--dry-run]`: map the book's new pins, queue the
    ones that pass the board and link checks as Pending (interleaved by series
    and re-dated with the overlay cadence; no row key moves), and hold the rest
    with the reason.
  - `recheck-holds [--kind board|link] [--dry-run]`, `release-hold --key <source_id>`,
    `hold --key <id> --kind <k> --reason <r>`, `holds`.
- Holds live in `data/<p>/<ch>/pin_holds.json`, never in the state file. None of
  these commands writes to Buffer; `topup` sends what they queue. They take the
  same production gate and per-channel lock as `topup`.
- The dashboard's Scheduled Posting tab shows a Books and holds card for such a
  channel. Add, Recheck and Release show the plan first and act on a confirm.
- The Content calendar card on the same tab shows every post on its day (read
  only), with held pins listed beside it.

### YouTube Shorts (`youtube-*`)
- For a profile with a `scheduled_posting.platforms.youtube` overlay (`vp_brand`,
  `vp_root`, `channel_id`, `content_root`, `publish_time`, `tz`, `per_day`,
  `quota`, and optionally `item_prefix`, `video_suffix` (a string, or a list of
  suffixes tried in order), `metadata_format` (a string, or a list tried in order) for a content folder not laid out
  like Top Five's, and `quota_group` (for example `"project-a"`) for profiles
  whose tokens come from the same Google Cloud project: they share one daily
  quota, kept in `data/_quota/<group>/quota_ledger.json`). Two profiles may
  read the same `content_root` only with different `item_prefix` values.
  `intake` and `schedule` refuse when `content_root` is missing
  (Google Drive for desktop not running). It goes through the YouTube Data API, not Buffer
  (`linkedin_automation/youtube_channel.py`, docs/ARCHITECTURE.md §10.13).
- Dashboard: Scheduled Posting shows a YouTube Shorts panel (queue, runway,
  folders that need attention, quota, log tail) with "Check for new videos"
  (local) and "Upload next now" (uploads to YouTube after a confirmation).
- Auth, once per channel. It opens Google's consent page in your browser and
  stores the token in `data/<p>/youtube/oauth_token.json` (gitignored):
  `.venv\Scripts\python.exe tools\youtube_auth.py --profile <p> --client-secrets <file.json>`.
  It refuses a Google account whose channel is not `channel_id`. It asks for
  `youtube.upload`, `youtube` and `youtube.force-ssl`; the consent screen lists
  the last as managing your YouTube comments. The `youtube-find`, `-draft` and
  `-engage` comment paths refuse until the token holds force-ssl, so a token
  minted before 2026-11-26 must re-run this to comment. Uploads keep working on
  an old token, which is always refreshed with the scopes stored in it.
  For a brand video-publisher already publishes, use its stored credentials
  instead of a client secrets file:
  `.venv\Scripts\python.exe tools\youtube_auth.py --profile <p> --from-video-publisher`.
  It takes the one YouTube account in video-publisher's `config/accounts.yaml`
  with the profile's `vp_brand` and `channel_id`, tries its refresh token, and
  opens the consent page with that client only if Google refuses it.
- `run_scheduled_posts.py youtube-cutover --profile <p> [--dry-run]` takes the
  channel over from video-publisher. It imports its history and lists the brand
  in video-publisher's `config/moved_to_platform.yaml`, after which
  video-publisher refuses that brand. Until then the commands below refuse to
  upload.
- `youtube-intake [--dry-run]` queues new `C-NNN-<slug>/` folders (Shorts text
  from `youtube.md`, verbatim). Teratoma House sets `item_prefix: "TH"`,
  `video_suffix: "-vertical-post.mp4"` and `metadata_format: "title_sections"`
  (`## Title`, `## Description`, `## Tags`). Folders starting with `_` are
  skipped. `youtube-schedule [--max-uploads N] [--dry-run]`
  dates them one a day at `publish_time` and uploads each as private with
  `publishAt`, within the daily quota. `youtube-status` shows state and quota.
  `youtube-import [--dry-run]` re-reads video-publisher's history.
- Thumbnails. After each upload, the item folder's
  `<folder name>-poster-vertical.png` is set as the custom thumbnail (50 quota
  units). A poster over 2 MB is sent as a JPEG copy in
  `data/<p>/youtube/thumbnails/`. A thumbnail failure never fails the upload;
  `youtube-status` shows each item's outcome (`set`, `none`, `failed: ...`,
  `deferred_quota: ...`). For videos already uploaded:
  `youtube-thumbnails --profile <p> [--max N] [--dry-run]`, which refuses until
  the brand is cut over. The channel must be phone-verified in YouTube to take
  custom thumbnails. Needs Pillow (in `requirements.txt`).
- Series (R11, docs/ARCHITECTURE.md §10.13). A `Series: <Name>, part N of M`
  line in `youtube.md`, a `<key>-full-story` folder, or the overlay's
  `series_groups` (`{"one-tip": {"name": "ONE TIP"}}`) makes a series.
  `youtube-series [--dry-run]` reads the series fields from each item's folder
  (intake does this too). `youtube-replan [--dry-run]` puts the future videos
  in series order over the dates they already hold. `youtube-links [--dry-run]`
  fills `[LINK FULL VIDEO]`, `[LINK PART N]` and `[LINK NEXT PART]`, and removes
  any placeholder line still there 3 hours before a video publishes.
  `youtube-schedule` runs it after uploading, and `youtube-engage` runs the
  3-hour check. `youtube-playlists [--dry-run]` keeps one public playlist per
  series. Pinned comments arrive in Review once a video is public; you pin them
  in Studio, from the panel's "Do in YouTube Studio" box.
- Publish times (T1, docs/ARCHITECTURE.md §10.13). After changing a profile's
  `publish_time`, `youtube-retime --profile P [--through YYYY-MM-DD]
  [--dry-run]` moves each future video to the new time on the same day (50
  units per uploaded video). A video whose new time is past or under 2 hours
  away keeps its time and is printed `HELD`. `--through` re-times only the
  days up to that date, for when quota is short.
- Topical videos (R12, docs/ARCHITECTURE.md §10.13). To put one out ahead of
  the queue, drop its folder in Drive, then press "Move…" on it in the
  dashboard (Extra or Bump, Next or a date; Preview, then Confirm), or add a
  `Priority: next` (bump) or `Priority: extra` line above the first `##` of its
  `youtube.md`, and the daily run does it once. From the command line:
  `youtube-move --profile P --item ID (--extra | --bump) [--date YYYY-MM-DD|next]
  [--dry-run]`. An extra goes out the same day at the overlay's `extra_time`
  (default `"17:00"`) and nothing else moves, but only for a profile whose
  overlay sets `extra_videos: true` (default false: one video a day, DEC-109;
  `--extra`, `Priority: extra` and trend videos bump instead); a bump takes the day's normal slot
  and moves that video and every later one a day later.
- Lead series (R20, docs/ARCHITECTURE.md §10.13). A YouTube overlay key
  `lead_series: ["curfew-day"]` places a newly taken-in episode whose id
  contains the fragment on the day after the series' latest dated episode, once,
  in the daily run. A posting line `**Post Thu Dec 24, 2026.**` is read too.
- Posting plans (R14, docs/ARCHITECTURE.md §10.13). `youtube-hold --profile P
  --date YYYY-MM-DD --label TEXT` keeps a day free for a video that is not
  here yet (`youtube-unhold --profile P --date D` frees it); nothing fills a
  held day by itself. To give it its video, put `Date: YYYY-MM-DD` above the
  first `##` of that video's `youtube.md` (the daily run moves it there once),
  or press "Move…" (Bump, that date). `youtube-retire --profile P --item ID
  [--dry-run]` sets a not-yet-public video private with no publish time and
  takes it out of its playlist; it is never deleted or published again.
  `youtube-title --profile P --item ID --title TEXT [--dry-run]` changes one
  title, verbatim. `youtube-description --profile P --item ID --file F
  [--dry-run]` replaces one description with a UTF-8 file's text, verbatim;
  it wins over youtube.md from then on. A series' full story is a long video:
  it posts on its Part 1's day beside the Short and never moves the Shorts
  queue, and a `[LINK ...]` placeholder fills only once its target is public
  by the time the linking video is. `youtube-apply-plan --profile P --plan F.json [--dry-run]`
  applies a whole plan (retire, moves, holds, titles) and refuses before any
  call if it does not fit today's quota.
  `youtube-footer --profile P [--dry-run]` adds the profile's
  `description_footer` (a key of its YouTube overlay in `profile_config.json`)
  to every video on YouTube that lacks it, oldest first; new uploads carry it
  already. It keeps the comment reserve and stops cleanly on the quota limit;
  a dry run makes only the list calls.
- Tasks: the daily upload task runs intake, schedule and links. The Engage task
  runs the 3-hour link check, and the Morning task drafts pinned comments.
  Replan, playlists and thumbnails run only when you run them.

### YouTube commenting (`youtube-*`, Y1)
- Comments as the channel on watch-list creators' videos, and replies to
  viewers on our own Shorts, through the API (docs/ARCHITECTURE.md §11). Set
  `scheduled_posting.platforms.youtube.engagement.channel_name` and
  `channel_handle` first: the no-promotion check needs them. Optional
  `engagement.register` picks the voice: `"default"` (Top Five's) or
  `"teratomahouse"`.
- `youtube-discover --profile <p> --query "<q>" [--dry-run]` suggests channels
  (100 quota units) and adds nothing. `youtube-watch --profile <p>
  [--add <channel id> [--title T] | --remove <channel id>]` shows or edits the
  watch list (a removed channel is never re-added by growth); the dashboard's
  Review panel, YouTube tab, does the same and shows each channel's tier
  (collab is 5,000 to 15,000 subscribers).
- `youtube-grow --profile <p> [--dry-run] [--max-units N]` (R10) adds channels
  to the watch list toward `engagement.watch_target` (default 150, at most 200)
  from `engagement.discover_queries`, at most 320 quota units a run;
  `youtube-morning` runs it first. `find` then reads the 40 channels read
  longest ago each morning.
- `youtube-find` lands recent videos and unanswered viewer comments as NEW;
  `youtube-draft [--limit N]` drafts them for review (`--redraft KEY [KEY...]` rewrites waiting, unapproved drafts in the current register). Approve each in the
  Review panel's YouTube tab.
- `youtube-engage --profile <p> [--dry-run]`, or the tab's Post button, posts at
  most one approved comment, within the pacing rules (10 a day on others' videos,
  20 replies a day, 08:00-21:00 Pacific, a 15-45 minute gap, one per creator per
  day), or says when the next one is allowed. After that it reads back, by id,
  each comment posted 24 h and 72 h ago (once each, at most 100 a run, 1 quota
  unit per 50) and records whether it is publicly visible, its likes and its
  replies on the ledger entry.
- `engage-report --profile <p> [--days 14]` prints, per week and kind (video,
  reply, pinned), what was posted, how many were visible at 24 h and 72 h,
  likes, replies, the top 5 comments and the selection gate's skip reasons.
  Read only: no API call, nothing written. "unknown" means not checked yet.
- On a schedule (Y2-S): `youtube-morning --profile <p> [--dry-run]` runs growth,
  then find, then drafts up to 12 videos (one per creator) minus the drafts
  still waiting for approval (approved ones do not count), and up to 5
  replies. `--scheduled` on `youtube-morning` or `youtube-engage` refuses
  unless `engagement.auto_run` is `true` for that profile.
  `tools/setup_youtube_engage_tasks.ps1 -Profile <p> [-Remove]` registers two
  Windows tasks: morning at 07:30 and engage every 15 minutes from 08:00 to
  21:00, logging to `data/logs/youtube-engage.log`. Run it yourself; nothing
  registers it for you. Approval stays yours, per draft, in Review.

### LinkedIn's Buffer key per profile (L1)
- LinkedIn reads `BUFFER_API_KEY` unless the profile names another variable in
  `scheduled_posting.buffer_api_key_env` (flat, beside `buffer_channel_id`).
  It must be `BUFFER_API_KEY_<SUFFIX>` and set in `.env`; if it is missing,
  every LinkedIn Buffer path refuses rather than using `BUFFER_API_KEY`, which
  belongs to another Buffer account. The Buffer settings form edits it.
  Profile `jeff` uses `BUFFER_API_KEY_JEFF`.

### Instagram posts through Buffer (I1)
- Images and Reels go through Buffer like Pinterest, on the `instagram`
  platform. No profile is wired yet. To wire one, connect an Instagram
  professional account in Buffer, then add a
  `scheduled_posting.platforms.instagram` overlay with `buffer_channel_id`,
  `identity_slug`, `buffer_api_key_env` (a `BUFFER_API_KEY_*` variable in
  `.env`), `"drain": false` and a `cadence` in topup's format.
- A row needs an image (`image_path`) or a vertical mp4 (`video_path`, up to
  300 MB). Captions over 2,200 characters, more than 30 hashtags, or any link
  are refused at queue time.
- The platform refuses to post while video-publisher still has Instagram items
  queued for the profile's YouTube `vp_brand`.
- `.venv\Scripts\python.exe tools\run_scheduled_posts.py instagram-from-youtube --profile <p> --dry-run`
  proposes one Reel row per YouTube item with a caption copied from
  `youtube.md`. Without `--dry-run` it writes
  `data\<p>\instagram\proposed_reels.csv` for review and queues nothing.
  Fill in `date` and `time_window`, then queue it with `--platform instagram`.
- Videos go to Buffer as uploaded assets: the mp4 is hosted on R2, then Buffer
  fetches it from that URL (`uploads.buffer.com`). The profile's Buffer key
  needs the `assets:write` and `assets:read` scopes.

### TikTok posts through Buffer (S1)
- The `tiktok` platform posts vertical mp4s only (`video_path`, up to 1 GB);
  an image, a link, or a caption over 2,200 UTF-16 units is refused. No
  profile is wired yet. To wire one, connect the TikTok account in Buffer and
  add a `scheduled_posting.platforms.tiktok` overlay with the same keys as
  Instagram's (`buffer_channel_id`, `identity_slug`, `buffer_api_key_env`,
  `"drain": false`, `cadence`).

### Mirroring YouTube Shorts (S1b)
- Add `"mirror": {"from": "YYYY-MM-DD", "time_window": "HH:MM-HH:MM"}` to a
  wired `instagram` or `tiktok` overlay. Then each public YouTube Short
  published on or after `from` is queued there, oldest first, at most one a
  day per platform, and sent through Buffer.
- `.venv\Scripts\python.exe tools\run_scheduled_posts.py social-mirror --profile <p> [--platform instagram|tiktok] --dry-run`
  shows what it would queue. `youtube-schedule` runs it after uploading; if the
  mirror fails, youtube-schedule's exit code does not change.

### Direct posting: Bluesky and Threads (D-065)
- These two post through their own APIs, not Buffer
  (`linkedin_automation/direct_publish.py`, docs/ARCHITECTURE.md §10.16). The
  app keeps their queue, and `post-due` sends each row when it is due. No
  profile is wired yet, and no task runs `post-due` yet.
- Bluesky overlay, `scheduled_posting.platforms.bluesky`:
  `{"publisher": "bluesky_api", "bluesky_handle": "<handle>.bsky.social",
  "bluesky_app_password_env": "BLUESKY_APP_PASSWORD_<SUFFIX>"}` (optional
  `identity_slug`, default the handle; optional `pds`, default
  `https://bsky.social`). Put the app password in `.env` under that name.
  Rows may carry `alt_text` (for the image) and `thread` (a reply). Images are
  at most 1,000,000 bytes, and posts at most 300 characters.
- Threads overlay, `scheduled_posting.platforms.threads`:
  `{"publisher": "threads_api", "identity_slug": "<threads username>"}`. Put
  `THREADS_APP_ID` and `THREADS_APP_SECRET` in `.env`, then mint the token once:
  `.venv\Scripts\python.exe tools\threads_auth.py --profile <p>` (it prints
  the redirect URI to add to the Meta app, and a link to open). Posts are at
  most 500 characters. Images are hosted on R2 first.
- A direct overlay may not also name `buffer_channel_id` or
  `buffer_api_key_env`. A channel has one publisher, so it moves off Buffer
  only once its Buffer queue is empty.
- Queue a calendar, then send what is due:
  `.venv\Scripts\python.exe tools\run_scheduled_posts.py direct-queue --profile <p> --platform bluesky --csv F [--dry-run]`
  `.venv\Scripts\python.exe tools\run_scheduled_posts.py post-due --profile <p> --platform bluesky [--dry-run] [--now 2027-01-02T16:50:00Z]`.
  A row more than 6 hours late is not posted ("missed its window"), and
  nothing is retried within a run.

### Instagram engagement (E2/E3, not live yet)
- An Instagram adapter exists but has never run live: every selector is
  unverified (docs/ARCHITECTURE.md §12.1). It refuses a live browser until a
  live selector-health pass is recorded for the dev account.
- Config, in the profile's `scheduled_posting.platforms.instagram` overlay:
  `identity_slug` (the dev account's handle) and
  `engagement.max_followers` (no default: unset skips every account).
- The live pass is read-only (it clicks and types nothing). Sign in to the dev
  Instagram account by hand in the profile's browser first, then:
  `.venv\Scripts\python.exe -m linkedin_automation.instagram_adapter health --profile <p> --post-url https://www.instagram.com/p/<code>/`
  (a post on someone else's account with at least one comment).

### Multi-Profile
- Manage multiple LinkedIn accounts
- Per-profile Chrome sessions (no cookie conflicts)
- One browser task per profile at a time, unlimited API tasks

## Profile Management

```bash
# Add a new profile
uv run python -m linkedin_automation.profile_manager add

# Add a publishing-only profile (Buffer posting only, no LinkedIn login;
# every LinkedIn command refuses it)
uv run python -m linkedin_automation.profile_manager add <name> --publishing-only

# List profiles
uv run python -m linkedin_automation.profile_manager list

# Set default profile
uv run python -m linkedin_automation.profile_manager default <name>

# Migrate from .env (auto-runs on first dashboard launch)
uv run python -m linkedin_automation.profile_manager migrate
```

## Per-Profile Configuration

Each profile has its own config controlling the post finder's keywords/quality
and the comment generator's persona, tone, voice, topics, and style. It is
created from `default_profile_config.json` (project root) at
`data/<profile>/profile_config.json` the first time the profile is used, and is
deep-merged onto the defaults on read (so new default keys are picked up without
clobbering your edits).

```bash
uv run python -m linkedin_automation.profile_manager config <name>          # print the config
uv run python -m linkedin_automation.profile_manager config <name> --edit   # open it in $EDITOR
uv run python -m linkedin_automation.profile_manager config <name> --reset  # regenerate from default
```

The dashboard also exposes `GET`/`POST /api/profiles/<name>/config`.

The post finder loads `post_finder.keywords_tier1/tier2`, `min_quality_score`,
`max_posts_per_scan`, and `post_types_to_engage`. The comment generator injects
`comment_generator.persona/tone/voice/topics_of_expertise/things_to_avoid/
style_mix` into the prompt. The hard comment-style rules (no dash punctuation,
charming-not-snarky, first-person singular) are always enforced in the generator
regardless of config. Profiles without a config fall back to defaults.

### Human-behavior tuning (`behavior`)

Every script that drives a real LinkedIn session routes its clicks, typing,
scrolling, delays, and breaks through `human_behavior_selenium` (Bezier mouse
paths, char-by-char typing, variable scrolls, reading pauses, non-uniform breaks)
so behavior doesn't look automated. The timing ranges are tunable per profile
under a `behavior` section, applied at startup via `hb.configure_behavior()`:

| Key | Meaning |
|-----|---------|
| `typing_speed_range` | per-keystroke delay seconds `[min, max]` |
| `typing_pause_chance` | probability of a "thinking" pause between keystrokes |
| `reading_time_range` | base read-pause seconds (scaled up by post length) |
| `action_delay_range` | default between-action pause seconds |
| `scroll_pixels_range` | per-scroll distance in pixels |
| `scroll_delay_range` | pause after a scroll |
| `break_frequency` | actions between break checks |
| `break_duration_range` | longer-break length seconds |
| `posts_per_break_range` | re-rolled count of posts before a longer break, so the work-then-pause rhythm is never identical between runs |

Omitted keys keep the human-like defaults in `default_profile_config.json`.

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `OPENAI_API_KEY` | Yes | For comment and post generation |
| `LINKEDIN_USERNAME` | No | Auto-migrates to a `default` profile on first run |
| `LINKEDIN_PASSWORD` | No | Auto-migrates to a `default` profile on first run |
| `LINKEDIN_ALT_USERNAME` | No | Fallback username for auto-migration |
| `LINKEDIN_ALT_PASSWORD` | No | Fallback password for auto-migration |
| `PRODUCTION_IDENTITY_SLUGS` | No | Comma-separated `/in/<slug>` value(s) that are the real, production LinkedIn account(s) — see [Production identity guard](#production-identity-guard) |
| `LINKEDIN_ALLOW_PRODUCTION` | No | Set to `1` as the environment equivalent of `--allow-production` |
| `BLUESKY_APP_PASSWORD_<SUFFIX>` | No | A Bluesky app password, named by a profile's `bluesky_app_password_env` |
| `THREADS_APP_ID`, `THREADS_APP_SECRET` | No | The Meta app `tools/threads_auth.py` mints Threads tokens with |

## Production identity guard

A profile *name* does not say which LinkedIn account it drives — `jeff` and
`prod` can both resolve to the real account, and an unregistered profile
resolves to no identity at all. So every browser-driving CLI/module run
(`post_finder`, `comment_poster`, `auto_connector`, `selector_health`,
`poster`, `profile_manager test`, and the `tools/` scripts) refuses to
proceed if the resolved profile's declared identity
(`scheduled_posting.identity_slug` in its `profile_config.json`) is either:

- **a declared production identity** (listed in `PRODUCTION_IDENTITY_SLUGS`), or
- **unresolvable** (no `identity_slug` set at all) — unknown is not the same
  as a known dev identity, so it is refused rather than assumed safe.

Pass `--allow-production` (or set `LINKEDIN_ALLOW_PRODUCTION=1`) to proceed
anyway. The dashboard and the scheduler pass this automatically — that is
production doing its job — so only an ad-hoc CLI/module run is affected. The
refusal happens before any browser is created and exits with a distinct code
(`3`, `profile_manager.EXIT_PRODUCTION_REFUSED`).

## Login & Sessions

LinkedIn login happens in a real Chrome window (anti-automation friendly) and is
persisted per profile under `data/profiles/chrome_sessions/<name>/`.

```bash
uv run python tools/login_check.py --profile <name>   # opens Chrome, reports status, waits for manual login
uv run python tools/login_check.py --profile <name> --no-wait   # just report, don't wait
```

CLI scripts exit `0` on success, `2` when login is required, `1` on other
errors, so the dashboard can show an actionable "Login required" message instead
of a cryptic failure.

## Testing & Development

```bash
uv pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pre_commit install   # ruff and staged tests on each commit
uv run pytest tests/ -v        # full suite (no browser, network, or OpenAI)
uv run ruff check .            # lint
```

The suite covers profile management, comment-field normalization, the
save→archive→post pipeline, the comment TXT parser, login/error handling, the
post lifecycle store, ad/job-card classification, the scheduler, and the
dashboard HTTP endpoints (via the Flask test client). No test touches the
network, a browser, or OpenAI. See [CONTRIBUTING.md](CONTRIBUTING.md) for the
branch/commit conventions and the ruff lint gate.

## Maintenance: Selector Health Check

LinkedIn changes its DOM every few months, which breaks the scraper's CSS
selectors. This is the project's one recurring chore — **[docs/MAINTENANCE.md](docs/MAINTENANCE.md)
is the full runbook** (symptoms, the exact durable hooks to target, which
constant to edit in which module, and the hard-won gotchas). The short version:
`linkedin_automation/selector_health.py` detects the breakage:

```bash
uv run python -m linkedin_automation.selector_health --profile <name>
```

It opens the feed, tests every selector the scraper uses (pulled from
`linkedin_automation/post_finder.py` so the registry stays in sync), and reports
**HEALTHY / DEGRADED / BROKEN**. On failure it dumps the current DOM to
`selector_debug_dump.html`, suggests replacement selectors, and — if a critical
selector broke — writes `.dev/SELECTOR_FIX_NEEDED.md` with a ready-to-paste fix
prompt. It never auto-edits selectors. The dashboard exposes the same check at
`POST /api/health/<profile>/selectors` (runs as a background job).

When you need to hand-inspect the live DOM to write new selectors, the two
dumpers save the current HTML (git-ignored, since they contain feed content):

```bash
uv run python tools/feed_dump.py --profile <name>              # feed page + a selector probe
uv run python tools/connector_dump.py "<people-search-url>" --profile <name>   # search results
```

## Notes

- Chrome must be installed (Selenium uses your real Chrome)
- First run per profile will require LinkedIn login in the browser
- The dashboard runs on port 6500 by default
- Comments use GPT-4o-mini for cost efficiency
- All tracking files prevent duplicate actions (won't repost or regenerate)

## License

Released under the [MIT License](LICENSE).
