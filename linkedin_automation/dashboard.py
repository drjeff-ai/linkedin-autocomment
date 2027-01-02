# Flask backend for the LinkedIn Automation Dashboard
"""Flask backend for the LinkedIn Automation Dashboard.

Serves the single-page UI and the JSON API that drives the scrape → generate →
review → post pipeline. Long-running browser/AI tasks run as background jobs
(see ``run_job`` / ``run_subprocess``); profile management is delegated to
``linkedin_profile_manager``. Runs on port 6500.
"""

import os
import re
import sys
import json
import time
import random
import threading
import subprocess
import glob
import logging
from datetime import datetime
from flask import Flask, request, jsonify, render_template
from dotenv import load_dotenv

from .comment_fields import normalize_comment_fields, comments_to_txt
# Profile manager calls load_dotenv() on import; importing it here (before our
# own load_dotenv) is intentional and order-independent.
from . import channels
from . import platforms
from . import profile_manager as pm
from . import linkedin_adapter
from . import post_store
from . import scheduler as scheduler_mod
from . import post_drain as post_drain_mod
from . import first_comment_drain as first_comment_drain_mod
from . import first_comment as fc
from . import buffer_client
from . import csv_pipeline
from . import content_calendar
from . import books as books_mod
from . import publisher_lock
from . import topical_posts
from . import youtube_channel
from . import youtube_series
from . import youtube_engage

load_dotenv()

# Directory holding this package's bundled files (the dashboard HTML template).
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)

logger = logging.getLogger(__name__)

# ─── Subprocess Environment (fix Windows cp1252 encoding) ─────────────────────

_subprocess_env = os.environ.copy()
_subprocess_env['PYTHONIOENCODING'] = 'utf-8'
_subprocess_env['PYTHONUNBUFFERED'] = '1'

# ─── Job Tracking ─────────────────────────────────────────────────────────────

jobs = {}  # job_id -> {status, progress, result, error, log, profile, task_type}

# Task types:
#   "browser" = needs a Chrome instance (connect, post_comments, publish)
#   "api"     = just API calls, no browser (generate_comments, generate_posts, article_gen)
# Rule: Only ONE browser task per profile at a time. API tasks are unlimited.

def get_active_jobs(profile=None, task_type=None):
    """Get currently running jobs, optionally filtered."""
    active = {jid: j for jid, j in jobs.items() if j["status"] == "running"}
    if profile:
        active = {jid: j for jid, j in active.items() if j.get("profile") == profile}
    if task_type:
        active = {jid: j for jid, j in active.items() if j.get("task_type") == task_type}
    return active


def can_start_browser_task(profile):
    """Check if a browser task can start for this profile."""
    return len(get_active_jobs(profile=profile, task_type="browser")) == 0


#: Job categories that run ``csv_pipeline.schedule_pass`` against one profile's
#: state file. They must never overlap.
SCHEDULING_CATEGORIES = ("buffer_schedule", post_drain_mod.JOB_CATEGORY)


def can_start_scheduling_task(profile):
    """True when no schedule pass is already in flight for this profile.

    The Schedule button and the post drain both call ``schedule_pass`` on the
    same state file, and both are task_type="api", so the browser lock does not
    separate them. Two overlapping passes could each read a row as HELD before
    either wrote its post_id back, and create two Buffer posts for one row -
    the same post published twice, with no way to unpublish either.

    This is why the drain has its own category but shares this gate.
    """
    active = get_active_jobs(profile=profile, task_type="api")
    return not any(j.get("category") in SCHEDULING_CATEGORIES
                   for j in active.values())


def run_job(job_id, func, *args, profile=None, task_type="api", category="",
            on_complete=None, **kwargs):
    """Run a function in a background thread and track its progress.

    ``on_complete(job_dict)``, if given, runs after status/result/error are
    finalized (so it always sees the terminal state), still on the
    background thread - never blocking the caller of ``run_job`` itself. A
    callback that raises is logged, not re-raised: a bug in a feedback hook
    (e.g. the scheduler's auto_mode circuit breaker, scheduler.py) must never
    take down the job thread or hide the job's own result/error.
    """
    jobs[job_id] = {
        "status": "running",
        "progress": "",
        "log": [],
        "result": None,
        "error": None,
        "started": datetime.now().isoformat(),
        "profile": profile,
        "task_type": task_type,
        "category": category,
    }

    def wrapper():
        """Run the job function in the thread, recording result/error + status."""
        # Record result/error and logs BEFORE flipping status, so a poller that
        # observes a terminal status always sees the accompanying data.
        try:
            result = func(job_id, *args, **kwargs)
            jobs[job_id]["result"] = result
            jobs[job_id]["status"] = "completed"
        except pm.LoginRequiredError as e:
            # Actionable, traceback-free: the user just needs to log in.
            jobs[job_id]["error"] = str(e)
            jobs[job_id]["login_required"] = True
            jobs[job_id]["log"].append(str(e))
            jobs[job_id]["status"] = "failed"
        except FileNotFoundError as e:
            msg = f"File not found: {e.filename or e}. The expected input/output file is missing."
            jobs[job_id]["error"] = msg
            jobs[job_id]["log"].append(msg)
            jobs[job_id]["status"] = "failed"
        except PermissionError as e:
            msg = f"Permission denied: {e.filename or e}. Check the file is not open elsewhere and is writable."
            jobs[job_id]["error"] = msg
            jobs[job_id]["log"].append(msg)
            jobs[job_id]["status"] = "failed"
        except Exception as e:
            jobs[job_id]["error"] = str(e)
            import traceback
            jobs[job_id]["log"].append(f"ERROR: {traceback.format_exc()}")
            jobs[job_id]["status"] = "failed"
        if on_complete is not None:
            try:
                on_complete(jobs[job_id])
            except Exception:
                logger.exception("run_job on_complete callback failed for %s", job_id)

    t = threading.Thread(target=wrapper, daemon=True)
    t.start()
    return job_id


def log_job(job_id, message):
    """Append a log message to a job."""
    if job_id in jobs:
        jobs[job_id]["log"].append(message)
        jobs[job_id]["progress"] = message


def run_subprocess(job_id, cmd, on_start=None):
    """Run ``cmd``, streaming stdout to the job log while capturing stderr
    separately. On a non-zero exit, the captured stderr is logged so failures
    are diagnosable instead of silently merged into stdout.

    ``on_start(process)``, if given, is called right after the process starts
    (e.g. to register the handle so the job can be killed).

    Returns ``(returncode, stderr_text)``.
    """
    log_job(job_id, f"Running: {' '.join(cmd)}")

    process = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', errors='replace',
        env=_subprocess_env,
    )

    if on_start is not None:
        on_start(process)

    # Drain stderr on a separate thread so a large stderr cannot deadlock the
    # process while we stream stdout.
    stderr_chunks = []

    def _drain_stderr():
        for err_line in process.stderr:
            stderr_chunks.append(err_line)

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    for line in process.stdout:
        line = line.strip()
        if line:
            log_job(job_id, line)

    process.wait()
    stderr_thread.join(timeout=5)

    stderr_text = "".join(stderr_chunks).strip()
    if process.returncode != 0 and stderr_text:
        log_job(job_id, f"stderr: {stderr_text}")

    return process.returncode, stderr_text


# ─── Reusable browser-task job bodies ─────────────────────────────────────────
# Extracted from the scrape/post endpoints so the scheduler can run the exact
# same jobs (via run_job / the browser lock) that a manual click would.

def _scrape_job(job_id, profile_name, max_posts, min_quality):
    """Run the post finder subprocess and return the newest output file."""
    log_job(job_id, "Starting post finder...")
    # LinkedIn's find, as its engagement adapter spells it (D-027 E1),
    # --allow-production included: the dashboard is always an authorized caller.
    cmd = linkedin_adapter.finder_command(max_posts, min_quality, profile_name)
    returncode, _ = run_subprocess(job_id, cmd)

    if returncode == pm.EXIT_LOGIN_REQUIRED:
        raise pm.LoginRequiredError(
            f"Login required. Run: python tools/login_check.py --profile {profile_name}"
        )
    if returncode != 0:
        raise RuntimeError(f"Post finder exited with code {returncode}")

    timeline_dir = pm.get_timeline_dir(profile_name)
    json_files = sorted(
        glob.glob(os.path.join(timeline_dir, "ai_posts_*.json")),
        key=os.path.getmtime, reverse=True,
    )
    if json_files:
        log_job(job_id, f"Posts saved to: {json_files[0]}")
        data = _load_json(json_files[0]) or {}
        # 'quality_found' (post_finder.py) over len(quality_posts): the field
        # is what post_finder itself reports finding, so a malformed/partial
        # posts list still yields the real count - including to the
        # auto_cycle scrape stage, which reads it to decide whether a quiet
        # scrape (count == 0) is fine to continue past (scheduler.
        # run_auto_cycle never treats that as an error).
        count = data.get("quality_found", len(data.get("quality_posts", [])))
        return {"file": json_files[0], "count": count}
    raise RuntimeError("No output file found")


def _generate_job(job_id, profile_name, cap):
    """Run the comment generator for the store's NEW bin, capped at ``cap``.

    The scheduled counterpart to the manual Generate endpoint's ``do_generate``
    closure below (``generate_comments``) - written as its own top-level
    function rather than sharing that closure, so a change to one can never
    silently reshape the other's behavior (the manual endpoint's own gate
    gives it no cap at all; this one always has one - see scheduler.py's
    GENERATE_DEFAULT_CAP and .dev/DECISIONS.md).

    Generate is an API job - OpenAI only, no Selenium - so unlike
    ``_scrape_job``/``_post_comments_job`` it never touches the browser lock;
    see .dev/DECISIONS.md for the explicit confirmation.
    """
    store = post_store.load_synced_store(profile_name)
    new_posts = store.get_posts_by_status(post_store.NEW)
    input_file, actionable = _write_lifecycle_input(profile_name, new_posts)
    if actionable == 0:
        log_job(job_id, "No NEW posts to generate for; skipping.")
        return {"generated": 0, "count": 0, "note": "no NEW posts"}

    log_job(job_id, f"Generating up to {cap} comment(s) from: {input_file}")
    cmd = [
        sys.executable, "-m", "linkedin_automation.comment_generator",
        input_file,
        "--model", "gpt-4o-mini",
        "--profile", profile_name,
        "--platform", post_store.LINKEDIN,
        "--limit", str(cap),
    ]
    returncode, _ = run_subprocess(job_id, cmd)

    if returncode != 0:
        raise RuntimeError(f"Comment generator exited with code {returncode}")

    log_job(job_id, "Finished generating")
    return {"generated": cap, "count": cap}


def _post_comments_job(job_id, profile_name, comments_file, count):
    """Run the comment poster subprocess for ``count`` comments from a TXT file."""
    log_job(job_id, f"Posting {count} comment(s) from: {comments_file}")
    # See _scrape_job: the command is the LinkedIn adapter's (D-027 E1).
    cmd = linkedin_adapter.poster_command(comments_file, count, profile_name)
    returncode, _ = run_subprocess(job_id, cmd)

    if returncode == pm.EXIT_LOGIN_REQUIRED:
        raise pm.LoginRequiredError(
            f"Login required. Run: python tools/login_check.py --profile {profile_name}"
        )
    if returncode != 0:
        raise RuntimeError(f"Comment poster exited with code {returncode}")

    log_job(job_id, "Finished posting")
    return {"posted": count}


def _auto_cycle_job(job_id, profile_name, job_cfg):
    """Run scrape -> generate -> post for one profile, in order, stopping at
    the first stage that fails (Dispatch 40).

    One job, one ``run_job`` call, ``task_type="browser"`` for the WHOLE
    duration - the browser-task lock (``can_start_browser_task``) is just
    this job entry's status, so holding it continuously across all three
    stages (even generate, which is API-only) falls out for free; see
    .dev/DECISIONS.md. Each stage reuses the exact same job body the
    independent scrape/generate/post endpoints already use
    (``_scrape_job``/``_generate_job``/``_post_comments_job``), wrapped so a
    raised exception becomes a dict with an ``"error"`` key instead of
    propagating - ``run_auto_cycle`` (scheduler.py) is what decides whether
    that stops the cycle.
    """
    max_posts = int(job_cfg.get("max_posts", 100))
    min_quality = int(job_cfg.get("min_quality", 10))
    cap = int(job_cfg.get("max_comments", scheduler_mod.GENERATE_DEFAULT_CAP))
    count_min = int(job_cfg.get("count_min", 4))
    count_max = int(job_cfg.get("count_max", 8))
    if count_max < count_min:
        count_min, count_max = count_max, count_min

    def run_scrape():
        try:
            result = _scrape_job(job_id, profile_name, max_posts, min_quality)
            return {"error": None, "count": result.get("count", 0)}
        except Exception as exc:
            return {"error": str(exc), "count": 0}

    def switched_off(stage):
        """The master switch, re-read between stages. A cycle already running
        when automations are turned off stops before its next stage. That
        is not reported as an error: an error trips the auto_mode circuit
        breaker, which would write scheduler.auto_mode, and the switch never
        writes an individual flag."""
        if pm.profile_automations_enabled(profile_name):
            return None
        log_job(job_id, "Automations were turned off for this profile; "
                        "skipping the %s stage." % stage)
        return {"error": None, "note": "automations disabled, %s skipped" % stage}

    def run_generate():
        skipped = switched_off("generate")
        if skipped:
            return dict(skipped, generated=0)
        try:
            result = _generate_job(job_id, profile_name, cap)
            return {"error": None, "generated": result.get("generated", 0)}
        except Exception as exc:
            return {"error": str(exc), "generated": 0}

    def run_post():
        skipped = switched_off("post")
        if skipped:
            return dict(skipped, posted=0)
        try:
            store = post_store.load_synced_store(profile_name)
            # job_cfg is the auto_cycle section only; draft_max_age_days sits
            # at the top of the scheduler section, so read the full config.
            expired = scheduler_mod.expire_stale_drafts(
                store, pm.get_profile_config(profile_name), datetime.now())
            if expired:
                log_job(job_id, "Moved %d stale draft(s) to Trash before posting."
                        % expired)
            # E0: only approved drafts go to the poster. A fresh unattended
            # draft is never approved, so this stage posts only what a human
            # approved earlier.
            generated, refused = post_store.split_approved(
                store.by_status(post_store.GENERATED))
            for rec, reason in refused:
                logger.info("auto_cycle[%s] post: refused %s (%s)",
                            profile_name, rec.get("key"), reason)
            if not generated:
                if refused:
                    note = post_store.not_approved_message(len(refused))
                    log_job(job_id, note + "; nothing to post.")
                    return {"error": None, "posted": 0, "note": note,
                            "not_approved": len(refused)}
                log_job(job_id, "No comments queued; nothing to post.")
                return {"error": None, "posted": 0, "note": "no comments queued"}
            count = min(random.randint(count_min, count_max), len(generated))
            comments_file = scheduler_mod.write_comments_file(
                profile_name, generated[:count], datetime.now())
            result = _post_comments_job(job_id, profile_name, comments_file, count)
            return {"error": None, "posted": result.get("posted", 0)}
        except Exception as exc:
            return {"error": str(exc), "posted": 0}

    return scheduler_mod.run_auto_cycle(profile_name, run_scrape, run_generate, run_post)


# ─── Scrape-file helpers ───────────────────────────────────────────────────────
# Every pipeline list is now served from the lifecycle store; scrape files are
# read only to *enrich* store records with display metadata (likes/quality) that
# the trimmed record doesn't keep. The pre-store merge/dedupe/filter helpers that
# used to build those lists (merge_posts, merge_comments, _pipeline_comment_urls,
# _posted_urls, _post_score) are gone — see docs/ARCHITECTURE.md §1 "Post lifecycle".

MERGE_WINDOW_DAYS = 7    # only read scrape files touched in the last week


def _files_within_days(dirpath, pattern, days, now=None):
    """Return JSON files in ``dirpath`` matching ``pattern`` whose mtime is within
    ``days``, newest first. Non-recursive (so a ``archived/`` subdir is skipped)."""
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    dated = []
    for fp in glob.glob(os.path.join(dirpath, pattern)):
        try:
            mtime = os.path.getmtime(fp)
        except OSError:
            continue
        if mtime >= cutoff:
            dated.append((fp, mtime))
    dated.sort(key=lambda t: t[1], reverse=True)
    return [fp for fp, _ in dated]


def _load_json(path):
    """Read a JSON file, returning None (and logging) on any error."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        logger.debug("Could not read JSON file %s", path, exc_info=True)
        return None


def _dedupe_key(item):
    """Identity for a post or comment: its URL, else a hash of author + first 100
    chars of text. Delegates to ``post_store.post_key`` so the file-merge dedup
    and the lifecycle store share one identity rule and can never diverge."""
    return post_store.post_key(item)


# ─── API: Profiles ───────────────────────────────────────────────────────────

def _public_profile(record) -> dict:
    """A stored profile record as the browser may see it: every field except
    ``password``, which becomes ``has_password: true|false``. The LinkedIn
    password never leaves the server (D-012 F1)."""
    if not isinstance(record, dict):
        return {"has_password": False}
    public = {k: v for k, v in record.items() if k != "password"}
    public["has_password"] = bool(record.get("password"))
    return public


@app.route('/api/profiles', methods=['GET'])
def get_profiles():
    """GET /api/profiles — list all profiles (auto-migrating from .env first).

    Passwords are replaced by ``has_password``; see ``_public_profile``.
    """
    pm.auto_migrate_from_env()
    data = pm.list_profiles()
    profiles = {name: _public_profile(rec)
                for name, rec in data.get("profiles", {}).items()}
    return jsonify({"profiles": profiles, "default": data.get("default")})


@app.route('/api/profiles', methods=['POST'])
def create_profile():
    """POST /api/profiles — create a new profile from name/username/password.

    Username and password both set: a LinkedIn profile. Both present and
    blank: a publishing-only profile (Buffer only, no LinkedIn login). One set
    and the other blank is refused, naming the missing one. A body that leaves
    the fields out entirely is refused: blank is a choice the form sends,
    absent is a malformed request.
    """
    body = request.json
    name = (body.get('name') or '').strip()
    username = (body.get('username') or '').strip()
    password = (body.get('password') or '').strip()
    is_default = body.get('set_default', False)
    publishing_only = not username and not password

    if not name:
        return jsonify({"error": "name is required"}), 400
    if bool(username) != bool(password):
        missing = "password" if username else "username"
        return jsonify({"error": f"LinkedIn {missing} is missing: give both a username "
                                 f"and a password, or neither for a publishing-only "
                                 f"profile"}), 400
    if publishing_only and ('username' not in body or 'password' not in body):
        return jsonify({"error": "name, username, and password are required "
                                 "(send both blank for a publishing-only "
                                 "profile)"}), 400

    if pm.get_profile(name):
        return jsonify({"error": f"Profile '{name}' already exists"}), 409

    pm.add_profile(name, username, password, set_default=is_default)
    kind = "Publishing-only profile" if publishing_only else "Profile"
    return jsonify({"ok": True, "message": f"{kind} '{name}' created"})


@app.route('/api/profiles/<name>/default', methods=['POST'])
def set_default_route(name):
    """POST /api/profiles/<name>/default — set the default profile."""
    if not pm.get_profile(name):
        return jsonify({"error": f"Profile '{name}' not found"}), 404
    pm.set_default_profile(name)
    return jsonify({"ok": True})


@app.route('/api/profiles/<name>', methods=['DELETE'])
def delete_profile(name):
    """DELETE /api/profiles/<name> — remove a profile."""
    if not pm.get_profile(name):
        return jsonify({"error": f"Profile '{name}' not found"}), 404
    pm.remove_profile(name)
    return jsonify({"ok": True})


@app.route('/api/profiles/<name>/config', methods=['GET'])
def get_profile_config_route(name):
    """GET /api/profiles/<name>/config — return the profile's config (creates default on first use)."""
    return jsonify(pm.get_profile_config(name))


@app.route('/api/profiles/<name>/config', methods=['POST'])
def update_profile_config_route(name):
    """POST /api/profiles/<name>/config — deep-merge a PARTIAL config update.

    The body is merged onto what is already stored, so posting one section
    leaves the rest alone.

    It did not used to be. save_profile_config REPLACES the file, and this route
    handed it the request body directly - so a partial update silently deleted
    every key it did not mention. The dashboard's own editor happens to post the
    whole config, which hid the problem; posting just one section wiped the
    profile's persona, keywords, behaviour and scheduler settings, with no
    backup, because data/ is gitignored. That is what "update" must never mean.
    """
    body = request.json
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    # This editor can write the same field as the Buffer settings form.
    section = body.get("scheduled_posting")
    overlays = section.get("platforms") if isinstance(section, dict) else None
    # The flat section is LinkedIn's (DEC-118), checked like any overlay.
    holders = [section] + list(overlays.values() if isinstance(overlays, dict) else ())
    for overlay in holders:
        key_env = overlay.get("buffer_api_key_env") if isinstance(overlay, dict) else None
        if pm.buffer_key_env_rejected(key_env):
            return jsonify({"error": _key_env_refusal(key_env)}), 400
    # The master switch has its own route. A stale editor copy (a second tab,
    # or a modal opened before the header was toggled) posting the whole
    # config back must not silently turn automations on again, so the editor
    # neither sets nor clears it: the stored value is kept as it is.
    body = {k: v for k, v in body.items() if k != pm.AUTOMATIONS_ENABLED_KEY}
    stored = pm.read_stored_config(name)
    pm.save_profile_config(name, pm._deep_merge(stored, body))
    # Return the effective (default-merged) config so the client sees the result.
    return jsonify({"ok": True, "config": pm.get_profile_config(name)})


@app.route('/api/profiles/<name>/config/reset', methods=['POST'])
def reset_profile_config_route(name):
    """POST /api/profiles/<name>/config/reset — regenerate the config from defaults."""
    return jsonify({"ok": True, "config": pm.reset_profile_config(name)})


# ─── Per-profile master switch ───────────────────────────────────────────────
#
# ``automations_enabled`` (top level of profile_config.json) stops everything
# for one profile: the scheduler's four jobs and both drains (each engine's
# _tick_profile and run_now read it), and every route below that starts a job.
# Each feature's own flag stays untouched underneath, so turning this back on
# restores exactly what was configured.

def _automations_refusal(profile_name):
    """None while the profile's master switch is on, else the 409 to return.

    Every route that starts a job calls this FIRST, before any side effect
    (writing a poster input file, advancing the connector's URL rotation,
    reading Buffer), so a refused request leaves nothing behind.
    """
    if pm.profile_automations_enabled(profile_name):
        return None
    return jsonify({"error": pm.automations_disabled_message(profile_name),
                    "automations_enabled": False}), 409


@app.route('/api/profiles/<name>/automations', methods=['GET'])
def get_automations_route(name):
    """GET — the profile's master switch: ``{"enabled": bool}``."""
    if not pm.get_profile(name):
        return jsonify({"error": f"Profile '{name}' not found"}), 404
    return jsonify({"enabled": pm.profile_automations_enabled(name)})


@app.route('/api/profiles/<name>/automations', methods=['POST'])
def set_automations_route(name):
    """POST — turn the profile's master switch on or off. Body: ``{"enabled": bool}``.

    Writes only ``automations_enabled``; no individual flag is read back or
    rewritten. A job already running is not stopped by this.
    """
    if not pm.get_profile(name):
        return jsonify({"error": f"Profile '{name}' not found"}), 404
    body = request.json if request.is_json else None
    enabled = body.get("enabled") if isinstance(body, dict) else None
    if not isinstance(enabled, bool):
        return jsonify({"error": "enabled (true or false) is required"}), 400
    try:
        pm.set_automations_enabled(name, enabled)
    except (OSError, ValueError) as exc:
        return jsonify({"error": "Could not read this profile's config, so the "
                                 "switch was not written: %s" % exc}), 500
    return jsonify({"ok": True, "enabled": pm.profile_automations_enabled(name)})


# ─── API: Posts ───────────────────────────────────────────────────────────────

@app.route('/api/posts/<profile_name>', methods=['GET'])
def get_posts(profile_name):
    """Review Posts list = the lifecycle store's NEW bin (the source of truth).

    Reads the reconciled store, so ``len(posts)`` here always equals the NEW
    lifecycle bin. (These used to diverge: this endpoint read only the recent
    ``ai_posts_*.json`` files, while NEW posts live across *every* scrape and in
    the store — so the store could show 48 NEW while this showed 37.) Recent
    scrape files are still read, but only to *enrich* each NEW post with
    display-only metadata (likes/comments/reposts/quality) that the trimmed store
    record doesn't keep.
    """
    store = post_store.load_synced_store(profile_name)
    new_recs = store.by_status(post_store.NEW)

    # Enrichment map: post key → scrape post dict (display metadata only).
    timeline_dir = pm.get_timeline_dir(profile_name)
    files = _files_within_days(timeline_dir, "ai_posts_*.json", MERGE_WINDOW_DAYS)
    enrich = {}
    for data in (d for d in (_load_json(fp) for fp in files) if d is not None):
        for p in data.get("quality_posts", []) or []:
            enrich[post_store.post_key(p)] = p

    posts = []
    for r in new_recs:
        meta = enrich.get(r["key"], {})
        posts.append({
            # Display-only extras from the scrape file (absent for store-only posts).
            "likes": meta.get("likes"),
            "comments": meta.get("comments"),
            "reposts": meta.get("reposts"),
            "quality": meta.get("quality"),
            # The store is the source of truth for identity / content / status.
            "key": r["key"],
            "url": r.get("url", ""),
            "author_name": r.get("author", ""),
            "author": r.get("author", ""),
            "text": r.get("text", ""),
            "post_type": r.get("category", "") or meta.get("post_type", ""),
            "relevance_score": r.get("relevance_score", 0),
            "status": post_store.NEW,
        })

    counts = store.counts()
    logger.info("Review Posts for %s: %d NEW from store (bin=%d), enriched from %d file(s).",
                profile_name, len(posts), counts["NEW"], len(files))
    return jsonify({
        "posts": posts,
        "counts": counts,
        "source": "lifecycle_store",
        "file": files[0] if files else None,
        "files": files,
    })


@app.route('/api/posts/<profile_name>/scrape', methods=['POST'])
def scrape_posts(profile_name):
    """Start a post scraping job."""
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    body = request.json or {}
    max_posts = body.get('max_posts', 50)
    min_quality = body.get('min_quality', 10)
    
    job_id = f"scrape_{profile_name}_{int(time.time())}"

    if not can_start_browser_task(profile_name):
        return jsonify({"error": f"A browser task is already running for {profile_name}. Wait for it to finish."}), 409
    run_job(job_id, _scrape_job, profile_name, max_posts, min_quality,
            profile=profile_name, task_type="browser", category="scrape")
    return jsonify({"job_id": job_id})


@app.route('/api/posts/<profile_name>/save', methods=['POST'])
def save_posts(profile_name):
    """Save curated posts (after user deletes some)."""
    body = request.json
    posts = body.get('posts', [])
    source_file = body.get('source_file', '')
    
    # Load the original file to preserve metadata
    if source_file and os.path.exists(source_file):
        with open(source_file, 'r', encoding='utf-8') as f:
            data = json.load(f)
    else:
        data = {}
    
    # Update with curated posts
    data['quality_posts'] = posts
    data['quality_found'] = len(posts)
    data['curated_at'] = datetime.now().isoformat()
    
    # Save as a new curated file
    timeline_dir = pm.get_timeline_dir(profile_name)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    curated_file = os.path.join(timeline_dir, f'ai_posts_curated_{timestamp}.json')
    
    with open(curated_file, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    
    return jsonify({"ok": True, "file": curated_file, "count": len(posts)})


# ─── API: Post lifecycle (NEW / GENERATED / COMMENTED / TRASH / UNAVAILABLE) ──

def _lifecycle_record_view(rec):
    """Trim a store record to the fields the dashboard UI needs."""
    return {
        "key": rec.get("key"),
        "url": rec.get("url", ""),
        "author": rec.get("author", ""),
        "text": rec.get("text", ""),
        "category": rec.get("category", ""),
        "relevance_score": rec.get("relevance_score", 0),
        "status": rec.get("status"),
        "trash_reason": rec.get("trash_reason"),
        "comment": rec.get("comment"),
        "scraped_at": rec.get("scraped_at"),
        "generated_at": rec.get("generated_at"),
        "commented_at": rec.get("commented_at"),
    }


@app.route('/api/posts/<profile_name>/lifecycle', methods=['GET'])
def posts_lifecycle(profile_name):
    """Lifecycle counts + posts for a profile.

    Migrates the store from legacy files on first use and reconciles COMMENTED
    from posting_progress.json, so the four bins are always consistent with the
    authoritative posted ledger. Optional
    ``?status=NEW|GENERATED|COMMENTED|TRASH|UNAVAILABLE``
    returns just that bin; otherwise all posts are returned grouped under
    ``posts`` keyed by status.
    """
    store = post_store.load_synced_store(profile_name)
    counts = store.counts()

    status = (request.args.get("status") or "").upper()
    if status in post_store.STATUSES:
        posts = [_lifecycle_record_view(r) for r in store.by_status(status)]
        return jsonify({"counts": counts, "status": status, "posts": posts})

    grouped = {
        s: [_lifecycle_record_view(r) for r in store.by_status(s)]
        for s in post_store.STATUSES
    }
    return jsonify({"counts": counts, "posts": grouped})


@app.route('/api/posts/<profile_name>/reject', methods=['POST'])
def reject_post(profile_name):
    """Move a post → TRASH (manual). Body: ``{"key"|"url": ...}``."""
    body = request.json or {}
    mismatch = _profile_mismatch(body, profile_name)
    if mismatch:
        return mismatch
    ident = body.get("key") or body.get("url")
    if not ident:
        return jsonify({"error": "key or url is required"}), 400
    platform, bad = _comment_platform()
    if bad:
        return bad
    store = post_store.PostStore(profile_name, platform=platform)
    if not store.reject(ident, save=True):
        return jsonify({"error": "Post not found in store"}), 404
    return jsonify({"ok": True, "counts": store.counts()})


@app.route('/api/posts/<profile_name>/restore', methods=['POST'])
def restore_post(profile_name):
    """Restore a trashed post → NEW (or GENERATED if it has a draft).

    Body: ``{"key"|"url": ...}``.
    """
    body = request.json or {}
    ident = body.get("key") or body.get("url")
    if not ident:
        return jsonify({"error": "key or url is required"}), 400
    platform, bad = _comment_platform()
    if bad:
        return bad
    store = post_store.PostStore(profile_name, platform=platform)
    if not store.restore(ident, save=True):
        return jsonify({"error": "Post not found in trash"}), 404
    return jsonify({"ok": True, "counts": store.counts()})


# ─── API: Comments ────────────────────────────────────────────────────────────

#: The engagement stores the Review routes serve. ``?platform=`` picks one; no
#: parameter is LinkedIn, exactly as before Y1.
_COMMENT_PLATFORMS = (post_store.LINKEDIN, youtube_engage.PLATFORM)


def _profile_mismatch(body, profile_name):
    """A 409 when the body names a different profile than the URL, else None.

    The Review page sends the profile its shown drafts were loaded for. If that
    is not the profile in the URL, the request is refused rather than acting on
    a store the person was not looking at (D-034). A body without the field is
    accepted: older callers never sent it.
    """
    named = body.get("profile") if isinstance(body, dict) else None
    if named is not None and named != profile_name:
        return jsonify({"error": "not applied: these drafts were loaded for %r, "
                                 "not %r" % (named, profile_name),
                        "reason": "profile_mismatch"}), 409
    return None


def _comment_platform():
    """``(platform, None)`` from ``?platform=``, or ``(None, 400 response)``."""
    platform = (request.args.get("platform") or post_store.LINKEDIN).strip().lower()
    if platform not in _COMMENT_PLATFORMS:
        return None, (jsonify({"error": "unknown platform %r for comments - known: %s"
                                        % (platform, ", ".join(_COMMENT_PLATFORMS))}), 400)
    return platform, None


def _youtube_comment_view(rec):
    """A YouTube store record in the Review UI's shape, plus its YouTube
    fields (kind, video title, the no-promotion check's findings)."""
    view = _record_to_comment(rec)
    yd = rec.get("youtube") or {}
    meta = rec.get("comment_meta") or {}
    view.update(platform=youtube_engage.PLATFORM, kind=yd.get("kind"),
                video_title=yd.get("title") or "", channel_title=yd.get("channel_title"),
                commenter=yd.get("commenter"), chars=len(rec.get("comment") or ""),
                promotion=meta.get("promotion") or [],
                flags=meta.get("flags") or [],
                outcome=yd.get("outcome"))
    return view


def _record_to_comment(rec):
    """Render a GENERATED store record in the shape the Review UI + poster expect.

    Emits BOTH naming conventions (``url``/``post_url``, ``author``/``post_author``)
    because the frontend and ``comment_fields`` each historically read one of them.
    """
    meta = rec.get("comment_meta") or {}
    return {
        "key": rec.get("key"),
        "url": rec.get("url", ""),
        "post_url": rec.get("url", ""),
        "author": rec.get("author", ""),
        "post_author": rec.get("author", ""),
        "post_text": rec.get("text", ""),
        "post_preview": rec.get("text", ""),
        "category": rec.get("category", ""),
        "post_category": rec.get("category", ""),
        "comment": rec.get("comment", "") or "",
        "word_count": meta.get("word_count"),
        "style": meta.get("style", ""),
        "approach": meta.get("approach", ""),
        "reviewed_at": rec.get("reviewed_at"),
        "approved": post_store.is_approved(rec),
    }


@app.route('/api/comments/<profile_name>', methods=['GET'])
def get_comments(profile_name):
    """Review Comments list = the lifecycle store's GENERATED bin (source of truth).

    This used to glob ``comments_*.json``. That was the last file-based reader in
    the pipeline, and ``save_comments`` archives every one of those files on each
    save — so the step went **permanently** empty while the store still held the
    drafts (87 GENERATED vs. 0 shown). Drafts live on the record, so we serve them
    from the store and the tab can no longer disagree with the bin.

    "Already reviewed" is now store state (``reviewed_at``) rather than the
    absence of a file: approving a draft is what removes it from this queue. The
    reviewed count is returned alongside, so a short queue is always explained by
    a number instead of looking like data loss. ``?include_reviewed=1`` returns
    the whole GENERATED bin.

    Invariant: ``total + reviewed_count == counts["GENERATED"]``.
    """
    include_reviewed = (request.args.get("include_reviewed") or "").lower() in ("1", "true", "yes")
    platform, bad = _comment_platform()
    if bad:
        return bad

    if platform == youtube_engage.PLATFORM:
        store = youtube_engage.load_store(profile_name)
        view = _youtube_comment_view
    else:
        store = post_store.load_synced_store(profile_name)
        view = _record_to_comment
    recs = store.review_queue(include_reviewed=include_reviewed)
    comments = [view(r) for r in recs]
    counts = store.counts()
    reviewed = store.reviewed_count()

    logger.info(
        "Review Comments for %s: %d draft(s) from store (GENERATED bin=%d, "
        "already reviewed=%d, include_reviewed=%s).",
        profile_name, len(comments), counts["GENERATED"], reviewed, include_reviewed,
    )

    return jsonify({
        "comments": comments,
        "total": len(comments),
        "counts": counts,
        "reviewed_count": reviewed,
        "include_reviewed": include_reviewed,
        "source": "lifecycle_store",
        "platform": platform,
    })


def _current_age_hours(record, now):
    """A post's age now, from the finder's estimated ``posted_at``; else None."""
    try:
        posted = datetime.fromisoformat(record["posted_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return round(max(0.0, (now - posted).total_seconds() / 3600), 1)


def _write_lifecycle_input(profile_name, records):
    """Serialize the store's NEW records to a generator-shaped input JSON file.

    The generator reads ``{"quality_posts": [...]}`` with per-post ``url`` /
    ``text`` / ``author_name`` keys, then marks each commented post GENERATED in
    the same store (by URL). Only URL-bearing records are written — a post with
    no URL can't be commented on or posted, so it stays NEW.
    """
    quality_posts = []
    now = datetime.now()
    for r in records:
        if not r.get("url"):
            continue
        post = {
            "url": r["url"],
            "text": r.get("text", ""),
            "author_name": r.get("author", ""),
            "relevance_score": r.get("relevance_score", 0),
            "post_type": r.get("category", ""),
            "should_engage": True,
        }
        # D-066 Q1.6: the evaluator's slots get the scraped values. A field an
        # old record lacks is left out, and the evaluator reads it as unknown.
        for f in ("likes", "comments", "author_headline"):
            if r.get(f) is not None:
                post[f] = r[f]
        age = _current_age_hours(r, now)
        if age is not None:
            post["posted_age_hours"] = age
        quality_posts.append(post)
    timeline_dir = pm.get_timeline_dir(profile_name)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    path = os.path.join(timeline_dir, f'lifecycle_new_{ts}.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({
            "source": "lifecycle_store",
            "generated_at": datetime.now().isoformat(),
            "quality_posts": quality_posts,
        }, f, indent=2, ensure_ascii=False)
    return path, len(quality_posts)


@app.route('/api/comments/<profile_name>/generate', methods=['POST'])
def generate_comments(profile_name):
    """Start a comment generation job driven by the lifecycle store.

    The lifecycle store (posts_db.json) is the source of truth for which posts
    are actionable. We reconcile it, take every NEW post (across ALL scrapes, not
    just the latest file), write those to a generator-shaped input file, and run
    the generator on it.

    There is deliberately **no** ``input_file`` override any more. It existed for
    "advanced use" but in practice the dashboard sent it on every click that
    followed "Save & Continue", which routed generation through a curated file
    instead of the store — including, once, an *empty* one. That silently
    bypassed this whole endpoint for three weeks. The genuine advanced path is
    the CLI: ``python -m linkedin_automation.comment_generator <file>``.
    """
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    body = request.json or {}
    model = body.get('model', 'gpt-4o-mini')
    # Optional cap. None/blank/<=0 means "generate for all engaging posts" — there
    # is no rate-limit reason to cap (it's OpenAI-only). A positive int is a ceiling.
    limit = body.get('limit')
    if limit in (None, "", 0):
        limit = None
    else:
        try:
            limit = int(limit)
            if limit <= 0:
                limit = None
        except (TypeError, ValueError):
            limit = None

    # Source of truth: the reconciled lifecycle store, NOT a scrape/curated file.
    # NEW posts live across many scrape files, and the latest file's posts may all
    # already be handled.
    store = post_store.load_synced_store(profile_name)
    new_posts = store.get_posts_by_status(post_store.NEW)
    input_file, actionable = _write_lifecycle_input(profile_name, new_posts)
    if actionable == 0:
        counts = store.counts()
        return jsonify({
            "error": "No NEW posts to generate for. Scrape fresh posts, or "
                     "the queue may already be generated/commented.",
            "counts": counts,
        }), 400

    job_id = f"generate_{profile_name}_{int(time.time())}"
    
    def do_generate(jid, pname, infile, mdl, lmt):
        """Background job: run the comment generator subprocess."""
        log_job(jid, f"Generating comments from: {infile}")
        log_job(jid, f"Comment cap: {lmt if lmt is not None else 'none (all engaging posts)'}")

        cmd = [
            sys.executable, "-m", "linkedin_automation.comment_generator",
            infile,
            "--model", mdl,
            "--profile", pname,
            # Named explicitly, never defaulted. This endpoint is LinkedIn-only
            # until Phase F gives the routes a ?platform= parameter; when it
            # does, this literal becomes the request's platform. Spelling it out
            # means the day X is wired in, an unconverted call site is a visible
            # "linkedin" in the diff rather than an invisible default.
            "--platform", post_store.LINKEDIN,
        ]
        # Only pass --limit when the user set a cap; omitting it means no limit.
        if lmt is not None:
            cmd.extend(["--limit", str(lmt)])

        returncode, _ = run_subprocess(jid, cmd)

        if returncode != 0:
            raise RuntimeError(f"Comment generator exited with code {returncode}")
        
        # Find the output file
        comments_dir = pm.get_comments_dir(pname)
        json_files = sorted(
            glob.glob(os.path.join(comments_dir, "comments_*.json")),
            key=os.path.getmtime, reverse=True
        )
        
        if json_files:
            log_job(jid, f"Comments saved to: {json_files[0]}")
            return {"file": json_files[0]}
        
        raise RuntimeError("No comments file found")
    
    run_job(job_id, do_generate, profile_name, input_file, model, limit,
            profile=profile_name, task_type="api", category="generate_comments")
    return jsonify({"job_id": job_id})


@app.route('/api/comments/<profile_name>/save', methods=['POST'])
def save_comments(profile_name):
    """Save edits to the store, then write the derived files. Approves NOTHING.

    E0 (DEC-060): Save used to stamp ``reviewed_at`` on every item in the queue,
    which made "Save" an approve-all. Now it only writes the user's edited text
    back onto each record (``save_edit``), and an edit clears any approval so the
    draft is reviewed again. Approval is per item: ``/approve``, or
    ``/approve_all`` with the stated count and a confirm.

    An empty list is rejected rather than written: saving nothing used to produce
    a ``Total: 0`` TXT that then became the poster's default input.
    """
    body = request.json or {}
    mismatch = _profile_mismatch(body, profile_name)
    if mismatch:
        return mismatch
    comments = body.get('comments', [])
    platform, bad = _comment_platform()
    if bad:
        return bad

    if not comments:
        return jsonify({"error": "No comments to save. The review queue is empty."}), 400

    if platform == youtube_engage.PLATFORM:
        # YouTube has no poster file handoff: the store is all there is.
        store = youtube_engage.load_store(profile_name)
        edited = 0
        for c in comments:
            ident = c.get("key") if isinstance(c, dict) else None
            text = c.get("comment") if isinstance(c, dict) else None
            if isinstance(ident, str) and isinstance(text, str) \
                    and store.save_edit(ident, comment=text):
                edited += 1
        store.save()
        return jsonify({"ok": True, "count": len(comments), "edited": edited,
                        "approved": 0, "counts": store.counts(),
                        "platform": platform})

    # 1. Store first — it is the source of truth for what gets posted. Loaded via
    #    load_synced_store so a first-run store is seeded/reconciled before we
    #    mark anything reviewed (a bare PostStore would write an empty store file
    #    here and permanently block the legacy migration).
    store = post_store.load_synced_store(profile_name)
    edited = 0
    for c in comments:
        norm = normalize_comment_fields(c)
        ident = c.get("key") or norm["url"]
        if ident and store.save_edit(ident, comment=norm["comment"]):
            edited += 1
    store.save()

    comments_dir = pm.get_comments_dir(profile_name)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')

    # 2. Files are now derived output for the poster / the record, not state.
    json_file = os.path.join(comments_dir, f'ready_{timestamp}.json')
    json_data = {
        "generated_at": datetime.now().isoformat(),
        "total": len(comments),
        "curated": False,
        "comments": comments
    }
    with open(json_file, 'w', encoding='utf-8') as f:
        json.dump(json_data, f, indent=2, ensure_ascii=False)

    # Save TXT for the poster script (canonical format owned by comment_fields)
    txt_file = os.path.join(comments_dir, f'daily_comments_curated_{timestamp}.txt')
    txt_content = comments_to_txt(comments, datetime.now().strftime('%Y-%m-%d %H:%M'))
    with open(txt_file, 'w', encoding='utf-8') as f:
        f.write(txt_content)

    # Archive originals so a stale comments_*.json can't be re-read by the legacy
    # tools. This no longer affects what the Review step shows.
    archive_dir = os.path.join(comments_dir, "archived")
    os.makedirs(archive_dir, exist_ok=True)
    for f_path in glob.glob(os.path.join(comments_dir, "comments_*.json")):
        try:
            dest = os.path.join(archive_dir, os.path.basename(f_path))
            os.rename(f_path, dest)
        except Exception:
            logger.warning("Could not archive original comments file %s", f_path, exc_info=True)

    logger.info("Saved %d comment(s) for %s; %d edited in the store, 0 approved.",
                len(comments), profile_name, edited)
    return jsonify({"ok": True, "json_file": json_file, "txt_file": txt_file,
                    "count": len(comments), "edited": edited, "approved": 0,
                    "counts": store.counts()})


@app.route('/api/comments/<profile_name>/approve', methods=['POST'])
def approve_comment(profile_name):
    """Approve ONE draft (E0). Body: ``{"key": ..., "comment": <text shown>}``.

    The text sent is the text approved: it is stored, and its sha256 becomes
    ``approved_hash``. Only a GENERATED record can be approved.
    """
    body = request.json or {}
    mismatch = _profile_mismatch(body, profile_name)
    if mismatch:
        return mismatch
    key = body.get("key")
    if not isinstance(key, str) or not key:
        return jsonify({"error": "key is required"}), 400
    comment = body.get("comment")
    if comment is not None and not isinstance(comment, str):
        return jsonify({"error": "comment must be text"}), 400
    platform, bad = _comment_platform()
    if bad:
        return bad
    if platform == youtube_engage.PLATFORM:
        store = youtube_engage.load_store(profile_name)
        rec = store.get(key)
        refusal = youtube_engage.approve_refusal(profile_name, rec, comment) if rec else None
        if refusal:
            # The no-promotion validator (DEC-061(3)): edit the draft first.
            return jsonify({"error": "not approved: %s" % refusal,
                            "reason": refusal}), 409
    else:
        store = post_store.load_synced_store(profile_name)
    if not store.approve(key, comment=comment):
        rec = store.get(key)
        reason = post_store.REFUSE_NO_RECORD if rec is None else (
            post_store.REFUSE_WRONG_STATUS if rec.get("status") != post_store.GENERATED
            else "empty_text")
        return jsonify({"error": "not approved: %s" % reason, "reason": reason}), 409
    store.save()
    logger.info("Approved 1 draft for %s: %s", profile_name, key)
    return jsonify({"ok": True, "approved": 1, "key": key,
                    "reviewed_count": store.reviewed_count(),
                    "counts": store.counts()})


@app.route('/api/comments/<profile_name>/approve_all', methods=['POST'])
def approve_all_comments(profile_name):
    """Approve every draft shown (E0). Body: ``{"items": [{"key", "comment"}...],
    "count": N, "confirm": true}``.

    Refused unless ``confirm`` is the JSON ``true`` and ``count`` equals the
    number of items: the UI states the count and asks before sending.
    """
    body = request.json or {}
    mismatch = _profile_mismatch(body, profile_name)
    if mismatch:
        return mismatch
    items = body.get("items")
    if not isinstance(items, list) or not items:
        return jsonify({"error": "items must be a non-empty list"}), 400
    if body.get("confirm") is not True:
        return jsonify({"error": "approve all needs confirm=true"}), 400
    if body.get("count") != len(items):
        return jsonify({"error": "count %r does not match %d item(s)"
                                 % (body.get("count"), len(items))}), 400
    platform, bad = _comment_platform()
    if bad:
        return bad
    youtube = platform == youtube_engage.PLATFORM
    store = (youtube_engage.load_store(profile_name) if youtube
             else post_store.load_synced_store(profile_name))
    approved, failed = 0, []
    for it in items:
        key = (it or {}).get("key") if isinstance(it, dict) else None
        comment = it.get("comment") if isinstance(it, dict) else None
        if youtube and isinstance(key, str) and store.get(key) is not None \
                and youtube_engage.approve_refusal(profile_name, store.get(key), comment):
            failed.append(key)
            continue
        if (isinstance(key, str) and key
                and (comment is None or isinstance(comment, str))
                and store.approve(key, comment=comment)):
            approved += 1
        else:
            failed.append(key)
    store.save()
    logger.info("Approve all for %s: %d approved, %d refused.",
                profile_name, approved, len(failed))
    return jsonify({"ok": not failed, "approved": approved, "refused": failed,
                    "reviewed_count": store.reviewed_count(),
                    "counts": store.counts()})


# ─── API: Posting ─────────────────────────────────────────────────────────────

def _write_poster_input(profile_name, records):
    """Serialize GENERATED store records to a poster-readable TXT file.

    Mirrors what the scheduler already does (``scheduler.write_comments_file``),
    so the manual Post step and the scheduled one post the same drafts from the
    same source. The file itself is the LinkedIn adapter's handoff (D-027 E1).
    """
    comments = [_record_to_comment(r) for r in records]
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    return linkedin_adapter.write_handoff(
        profile_name, comments, f'daily_comments_curated_{ts}.txt',
        datetime.now().strftime('%Y-%m-%d %H:%M'))


@app.route('/api/post/<profile_name>', methods=['POST'])
def post_comments(profile_name):
    """Start posting comments: the store's APPROVED drafts, and nothing else.

    Only ``post_store.is_approved`` records reach the poster (E0, DEC-060). The
    old "reviewed first, then fall back to the rest of the bin" is gone, and so
    is the hand-built ``comments_file`` override: the poster is given store
    records, never free text. A GENERATED draft nobody approved is refused with
    its reason; with none approved the route answers "0 posted: N not approved".
    """
    blocked = _automations_refusal(profile_name)
    if blocked:
        return blocked
    body = request.json or {}
    if body.get('comments_file'):
        return jsonify({
            "error": "comments_file is not accepted: posting takes approved "
                     "store records only. Approve drafts in Review Comments.",
        }), 400
    count = body.get('count', 1)

    store = post_store.load_synced_store(profile_name)
    drafts = store.by_status(post_store.GENERATED)
    approved, refused = post_store.split_approved(drafts)
    for rec, reason in refused:
        logger.info("Post[%s]: refused %s (%s)", profile_name, rec.get("key"), reason)
    if not approved:
        if refused:
            return jsonify({
                "error": post_store.not_approved_message(len(refused))
                         + ". Approve drafts in Review Comments first.",
                "not_approved": len(refused),
                "counts": store.counts(),
            }), 400
        return jsonify({
            "error": "No drafted comments to post. Generate comments first.",
            "counts": store.counts(),
        }), 400
    comments_file = _write_poster_input(profile_name, approved)

    job_id = f"post_{profile_name}_{int(time.time())}"

    if not can_start_browser_task(profile_name):
        return jsonify({"error": f"A browser task is already running for {profile_name}. Wait for it to finish."}), 409
    run_job(job_id, _post_comments_job, profile_name, comments_file, count,
            profile=profile_name, task_type="browser", category="post_comments")
    return jsonify({"job_id": job_id, "approved": len(approved),
                    "not_approved": len(refused)})


# ─── API: YouTube commenting (Y1, D-027) ─────────────────────────────────────
#
# A person's clicks, not automation: none of these is a job, none is on a
# schedule, and engage posts at most one approved comment per click, under the
# same pacing, gate and lock as ``youtube-engage``. Discover suggests and adds
# nothing; adding is its own route.

def _youtube_result(code, summary):
    status = 200 if code == youtube_engage.EXIT_OK else (
        409 if code in (youtube_engage.EXIT_REFUSED,
                        youtube_engage.EXIT_PRODUCTION_REFUSED) else 502)
    return jsonify({"ok": code == youtube_engage.EXIT_OK, "exit_code": code,
                    **{k: v for k, v in summary.items()}}), status


@app.route('/api/youtube/<profile_name>/status', methods=['GET'])
def youtube_engage_status(profile_name):
    """Watch list, pacing and outcome counts. Local files only."""
    return jsonify(youtube_engage.status_view(profile_name))


# ── YouTube publishing (R6) ─────────────────────────────────────────────────
# The same functions the CLI runs (``youtube_channel.intake`` and ``schedule``),
# with their output lines returned to the page. The view reads local files only.

def _publishing_result(code, summary, lines, **extra):
    # A run that stopped part way (the daily quota, an API error) is an outcome
    # the page reports, not a failed request: ``ok`` is false and ``stopped``
    # says why, with what was uploaded before it.
    stopped = summary.get("stopped")
    status = 200 if code == youtube_channel.EXIT_OK or stopped else (
        409 if code in (youtube_channel.EXIT_REFUSED,
                        youtube_channel.EXIT_PRODUCTION_REFUSED) else 502)
    return jsonify({"ok": code == youtube_channel.EXIT_OK, "exit_code": code,
                    "lines": lines, "refused": summary.get("refused"),
                    **extra}), status


@app.route('/api/youtube/<profile_name>/publishing', methods=['GET'])
def youtube_publishing_view(profile_name):
    """Queue, folders that need attention, quota, runway and the log tail.
    Local files only; no Google call."""
    try:
        view = youtube_channel.publishing_view(profile_name)
    except youtube_channel.YouTubeRefused as exc:
        return jsonify({"configured": False, "reason": str(exc)})
    # R11: series order, playlists and the Studio checklist. Local only; a
    # problem here is shown, it does not hide the rest of the panel.
    try:
        view["series"] = youtube_series.panel_view(profile_name)
    except youtube_channel.YouTubeRefused as exc:
        view["series"] = {"error": str(exc)}
    return jsonify(view)


@app.route('/api/youtube/<profile_name>/publishing/intake', methods=['POST'])
def youtube_publishing_intake(profile_name):
    """"Check for new videos": ``youtube-intake``, for real. Local only."""
    lines = []
    code, summary = youtube_channel.intake(profile_name, out=lines.append)
    return _publishing_result(code, summary, lines, new=summary.get("new", []),
                              skipped=[list(x) for x in summary.get("skipped", [])])


@app.route('/api/youtube/<profile_name>/publishing/upload', methods=['POST'])
def youtube_publishing_upload(profile_name):
    """"Upload next now": ``youtube-schedule``. ``{"dry_run": true}`` returns
    what would upload and when, and sends nothing. ``{"confirm": true}`` uploads
    to YouTube. Neither is a 400, so a stray POST never uploads."""
    body = (request.json if request.is_json else None) or {}
    dry_run = body.get("dry_run") is True
    if not dry_run and body.get("confirm") is not True:
        return jsonify({"error": "send {\"dry_run\": true} to preview or "
                                 "{\"confirm\": true} to upload"}), 400
    lines = []
    code, summary = youtube_channel.schedule(profile_name, dry_run=dry_run,
                                             out=lines.append)
    return _publishing_result(
        code, summary, lines, dry_run=dry_run,
        would_upload=[list(x) for x in summary.get("would_upload", [])],
        uploaded=[x if isinstance(x, str) else list(x)
                  for x in summary.get("uploaded", [])],
        stopped=summary.get("stopped"))


@app.route('/api/youtube/<profile_name>/publishing/replan', methods=['POST'])
def youtube_publishing_replan(profile_name):
    """"Fix order": ``youtube-replan``. ``{"dry_run": true}`` lists the moves
    and their units and sends nothing; ``{"confirm": true}`` moves them on
    YouTube. Neither is a 400, so a stray POST never moves a video."""
    body = (request.json if request.is_json else None) or {}
    dry_run = body.get("dry_run") is True
    if not dry_run and body.get("confirm") is not True:
        return jsonify({"error": "send {\"dry_run\": true} to preview or "
                                 "{\"confirm\": true} to move"}), 400
    lines = []
    code, summary = youtube_series.replan(profile_name, dry_run=dry_run, out=lines.append)
    return _publishing_result(code, summary, lines, dry_run=dry_run,
                              moves=summary.get("moves", []),
                              moved=summary.get("moved", []),
                              units=summary.get("units"),
                              stopped=summary.get("stopped"))


def yt_label(iso):
    """A stored UTC time as Pacific text, ``-`` for none."""
    return youtube_channel._local_label(iso, youtube_channel.PACIFIC) if iso else "-"


@app.route('/api/youtube/<profile_name>/publishing/move', methods=['POST'])
def youtube_publishing_move(profile_name):
    """"Move...": ``youtube-move`` for ``{"item", "mode": "extra"|"bump",
    "date": "next"|"YYYY-MM-DD"}``. ``{"dry_run": true}`` lists every move and
    the quota units and changes nothing; ``{"confirm": true}`` applies it
    (uploading the item first if it is not up). Neither is a 400, so a stray
    POST never moves a video."""
    body = (request.json if request.is_json else None) or {}
    dry_run = body.get("dry_run") is True
    if not dry_run and body.get("confirm") is not True:
        return jsonify({"error": "send {\"dry_run\": true} to preview or "
                                 "{\"confirm\": true} to move"}), 400
    item, mode, date = body.get("item"), body.get("mode"), body.get("date", "next")
    if not isinstance(item, str) or not item.strip():
        return jsonify({"error": "item is required"}), 400
    if mode not in youtube_series.MODES:
        return jsonify({"error": "mode must be \"extra\" or \"bump\""}), 400
    if not isinstance(date, str) or not (
            date == youtube_series.NEXT or re.fullmatch(r"\d{4}-\d{2}-\d{2}", date)):
        return jsonify({"error": "date must be \"next\" or YYYY-MM-DD"}), 400
    lines = []
    code, summary = youtube_series.move_item(profile_name, item.strip(), mode, date=date,
                                             dry_run=dry_run, out=lines.append)
    return _publishing_result(code, summary, lines, dry_run=dry_run,
                              moves=summary.get("moves", []),
                              moves_pt=[[i, yt_label(o), yt_label(n)]
                                        for i, o, n in summary.get("moves", [])],
                              moved=summary.get("moved", []),
                              upload=summary.get("upload"),
                              uploaded=[list(x) for x in summary.get("uploaded", [])],
                              units=summary.get("total_units"),
                              stopped=summary.get("stopped"))


@app.route('/api/youtube/<profile_name>/publishing/checklist', methods=['POST'])
def youtube_publishing_checklist(profile_name):
    """Tick a "Do in YouTube Studio" line: ``{"key": "pin:<id>" or
    "related:<id>", "done": true|false}``. Local file only."""
    body = (request.json if request.is_json else None) or {}
    if not isinstance(body.get("done"), bool):
        return jsonify({"error": "done must be true or false"}), 400
    try:
        youtube_channel.youtube_config(profile_name)
        youtube_series.set_checklist(profile_name, body.get("key"), body["done"])
    except youtube_channel.YouTubeRefused as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True})


@app.route('/api/youtube/<profile_name>/discover', methods=['POST'])
def youtube_discover(profile_name):
    """Suggest channels for ``{"query"}``. Spends 101 quota units; adds nothing."""
    body = request.json if request.is_json else {}
    query = (body or {}).get("query")
    if not isinstance(query, str) or not query.strip():
        return jsonify({"error": "query is required"}), 400
    code, summary = youtube_engage.discover(profile_name, query.strip(),
                                            out=lambda line: None)
    return _youtube_result(code, summary)


@app.route('/api/youtube/<profile_name>/watch/add', methods=['POST'])
def youtube_watch_add(profile_name):
    """Add ``{"channel_id", "title", "subscribers"}`` to the watch list."""
    body = request.json if request.is_json else {}
    body = body or {}
    subs = body.get("subscribers")
    try:
        added = youtube_engage.add_to_watch_list(
            profile_name, body.get("channel_id"), title=body.get("title") or "",
            subscribers=subs if isinstance(subs, int) and not isinstance(subs, bool)
            else None)
    except youtube_channel.YouTubeRefused as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "added": added,
                    **youtube_engage.status_view(profile_name)})


@app.route('/api/youtube/<profile_name>/watch/remove', methods=['POST'])
def youtube_watch_remove(profile_name):
    """Remove ``{"channel_id"}`` from the watch list."""
    body = request.json if request.is_json else {}
    try:
        removed = youtube_engage.remove_from_watch_list(
            profile_name, (body or {}).get("channel_id"))
    except youtube_channel.YouTubeRefused as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "removed": removed,
                    **youtube_engage.status_view(profile_name)})


@app.route('/api/youtube/<profile_name>/engage', methods=['POST'])
def youtube_engage_post(profile_name):
    """Post at most ONE approved YouTube comment now, if pacing allows; the
    answer says what happened or when the next is allowed. ``{"dry_run":
    true}`` only says what it would do."""
    body = request.json if request.is_json else {}
    dry_run = (body or {}).get("dry_run") is True
    code, summary = youtube_engage.engage(profile_name, dry_run=dry_run,
                                          out=lambda line: None)
    return _youtube_result(code, summary)


# ─── API: Selector Health ─────────────────────────────────────────────────────

@app.route('/api/health/<profile_name>/selectors', methods=['POST'])
def selector_health(profile_name):
    """POST /api/health/<name>/selectors — run the selector health check as a job.

    The job result is the structured health report (status HEALTHY/DEGRADED/BROKEN
    plus per-selector counts) that the selector-health module writes; poll
    /api/jobs/<job_id> for it.
    """
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    job_id = f"health_{profile_name}_{int(time.time())}"

    def do_health(jid, pname):
        cmd = [sys.executable, "-m", "linkedin_automation.selector_health",
               "--profile", pname, "--allow-production"]
        returncode, _ = run_subprocess(jid, cmd)

        if returncode == pm.EXIT_LOGIN_REQUIRED:
            raise pm.LoginRequiredError(
                f"Login required. Run: python tools/login_check.py --profile {pname}"
            )

        # The script writes the structured result even when status is BROKEN
        # (exit code 1), so read it rather than treating non-zero as failure.
        result_path = os.path.join(pm.get_data_dir(pname), "selector_health.json")
        if os.path.exists(result_path):
            with open(result_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        return {"status": "UNKNOWN", "returncode": returncode}

    if not can_start_browser_task(profile_name):
        return jsonify({"error": f"A browser task is already running for {profile_name}. Wait for it to finish."}), 409
    run_job(job_id, do_health, profile_name,
            profile=profile_name, task_type="browser", category="selector_health")
    return jsonify({"job_id": job_id})


# ─── API: Auto-Connector ─────────────────────────────────────────────────────

@app.route('/api/connector/<profile_name>/stats', methods=['GET'])
def connector_stats(profile_name):
    """Get connection stats for a profile."""
    from .auto_connector import ConnectionTracker
    tracker = ConnectionTracker(profile_name)
    stats = tracker.get_stats()
    return jsonify(stats)


@app.route('/api/connector/<profile_name>/start', methods=['POST'])
def start_connector(profile_name):
    """Start the auto-connector.

    ``search_url`` is optional: when omitted, the next URL in the profile's
    ``connector.search_urls`` rotation is used (and the rotation pointer
    advances); an explicit URL is used as-is and never advances it.
    """
    # Before resolve_search_url: that call advances the rotation pointer.
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    from .auto_connector import resolve_search_url
    body = request.json or {}
    explicit_url = body.get('search_url') or None
    max_requests = body.get('max_requests', 25)
    max_pages = body.get('max_pages', 10)
    note = body.get('note', '')

    try:
        search_url = resolve_search_url(profile_name, explicit_url)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    job_id = f"connect_{profile_name}_{int(time.time())}"

    def do_connect(jid, pname, url, mx, pg, nt):
        """Background job: run the auto-connector subprocess."""
        log_job(jid, f"Starting auto-connector for {pname}...")

        cmd = [
            sys.executable, "-m", "linkedin_automation.auto_connector",
            url,
            "--max", str(mx),
            "--pages", str(pg),
            "--profile", pname,
            "--allow-production",
        ]

        if nt:
            cmd.extend(["--note", nt])

        def _register(proc):
            # Store process ref so the stop-connector endpoint can kill it.
            jobs[jid]["process"] = proc
            jobs[jid]["profile"] = pname

        returncode, _ = run_subprocess(jid, cmd, on_start=_register)

        if returncode == pm.EXIT_LOGIN_REQUIRED:
            raise pm.LoginRequiredError(
                f"Login required. Run: python tools/login_check.py --profile {pname}"
            )
        if returncode != 0:
            raise RuntimeError(f"Auto-connector exited with code {returncode}")

        log_job(jid, "Connector finished")
        return {"completed": True}

    if not can_start_browser_task(profile_name):
        return jsonify({"error": f"A browser task is already running for {profile_name}. Wait for it to finish."}), 409
    run_job(job_id, do_connect, profile_name, search_url, max_requests, max_pages, note,
            profile=profile_name, task_type="browser", category="connector")
    return jsonify({"job_id": job_id})


@app.route('/api/connector/<profile_name>/stop', methods=['POST'])
def stop_connector(profile_name):
    """Stop a running auto-connector."""
    # Method 1: Create a stop file that the connector checks for
    stop_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), f".stop_connector_{profile_name}")
    try:
        with open(stop_file, 'w') as f:
            f.write("stop")
    except Exception as e:
        return jsonify({"error": f"Failed to create stop file: {e}"}), 500

    # Method 2: Also try to terminate the subprocess directly
    for jid, job in jobs.items():
        if (job.get("status") == "running" and
            job.get("profile") == profile_name and
            "process" in job):
            try:
                proc = job["process"]
                if proc.poll() is None:  # Still running
                    proc.terminate()
                    log_job(jid, "⛔ Stop requested — terminating process...")
                    job["status"] = "stopped"
            except Exception as e:
                log_job(jid, f"Error terminating: {e}")

    return jsonify({"stopped": True, "message": f"Stop signal sent for {profile_name}"})


@app.route('/api/connector/<profile_name>/history', methods=['GET'])
def connector_history(profile_name):
    """Get recent connection request history."""
    from .auto_connector import ConnectionTracker
    tracker = ConnectionTracker(profile_name)
    recent = tracker.data.get("sent_requests", [])[-50:]  # Last 50
    recent.reverse()
    return jsonify({"requests": recent})


# ─── API: Post Generator & Queue ─────────────────────────────────────────────

@app.route('/api/poster/<profile_name>/queue', methods=['GET'])
def poster_queue(profile_name):
    """Get the post queue."""
    from .post_generator import PostQueue
    queue = PostQueue(profile_name)
    posts = queue.list_queued()
    next_post = queue.get_next()
    next_id = next_post["id"] if next_post else None
    history = queue.history[-20:]
    history.reverse()
    return jsonify({"posts": posts, "next_id": next_id, "history": history})


@app.route('/api/poster/<profile_name>/generate', methods=['POST'])
def poster_generate(profile_name):
    """Generate thought leadership post(s)."""
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    body = request.json or {}
    count = body.get('count', 1)
    style = body.get('style', None)
    topic = body.get('topic', None)
    model = body.get('model', 'gpt-4o-mini')

    job_id = f"postgen_{profile_name}_{int(time.time())}"

    def do_generate(jid, pname, cnt, sty, top, mdl):
        """Background job: run the LinkedIn post generator subprocess."""
        from .post_generator import PostGenerator
        gen = PostGenerator(profile_name=pname, model=mdl)
        results = []
        for i in range(cnt):
            log_job(jid, f"Generating post {i+1}/{cnt}...")
            post = gen.generate_thought_leadership(style=sty, topic=top)
            log_job(jid, f"✓ Post #{post.get('id', '?')} created [{post.get('style', '')}]")
            log_job(jid, f"  {post['text'][:120]}...")
            results.append(post)
            if i < cnt - 1:
                time.sleep(1)
        log_job(jid, f"Done — {len(results)} post(s) generated")
        return {"posts": results}

    run_job(job_id, do_generate, profile_name, count, style, topic, model,
            profile=profile_name, task_type="api", category="generate_posts")
    return jsonify({"job_id": job_id})


@app.route('/api/poster/<profile_name>/article', methods=['POST'])
def poster_article(profile_name):
    """Generate a post from an article URL."""
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    body = request.json or {}
    url = body.get('url', '')
    model = body.get('model', 'gpt-4o-mini')

    if not url:
        return jsonify({"error": "url is required"}), 400

    job_id = f"article_{profile_name}_{int(time.time())}"

    def do_article(jid, pname, article_url, mdl):
        """Background job: generate a post from an article URL."""
        from .post_generator import PostGenerator
        gen = PostGenerator(profile_name=pname, model=mdl)
        log_job(jid, f"Fetching article: {article_url}")
        post = gen.generate_from_article(article_url)
        log_job(jid, f"✓ Article post #{post.get('id', '?')} created")
        log_job(jid, f"  {post['text'][:120]}...")
        return {"post": post}

    run_job(job_id, do_article, profile_name, url, model,
            profile=profile_name, task_type="api", category="generate_article")
    return jsonify({"job_id": job_id})


@app.route('/api/poster/<profile_name>/post', methods=['POST'])
def poster_publish(profile_name):
    """Publish a post to LinkedIn."""
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    body = request.json or {}
    post_id = body.get('id', None)

    job_id = f"publish_{profile_name}_{int(time.time())}"

    def do_publish(jid, pname, pid):
        """Background job: publish a queued post to the feed."""
        from .post_generator import PostGenerator
        gen = PostGenerator(profile_name=pname)

        # The dashboard is always an authorized caller (see _scrape_job).
        if pid:
            log_job(jid, f"Publishing post #{pid}...")
            success = gen.post_by_id(pid, profile_name=pname, allow_production=True)
        else:
            log_job(jid, "Publishing next post in queue...")
            success = gen.post_next(profile_name=pname, allow_production=True)

        if success:
            log_job(jid, "✓ Post published to LinkedIn!")
        else:
            raise RuntimeError("Failed to publish post")
        return {"published": success}

    if not can_start_browser_task(profile_name):
        return jsonify({"error": f"A browser task is already running for {profile_name}. Wait for it to finish."}), 409
    run_job(job_id, do_publish, profile_name, post_id,
            profile=profile_name, task_type="browser", category="publish")
    return jsonify({"job_id": job_id})


@app.route('/api/poster/<profile_name>/queue/<int:post_id>', methods=['DELETE'])
def poster_remove(profile_name, post_id):
    """Remove a post from the queue."""
    from .post_generator import PostQueue
    queue = PostQueue(profile_name)
    if queue.remove(post_id):
        return jsonify({"removed": True})
    return jsonify({"error": "Post not found"}), 404


# ─── API: Jobs ────────────────────────────────────────────────────────────────

@app.route('/api/jobs/active', methods=['GET'])
def active_jobs_list():
    """List all active/running jobs."""
    active = get_active_jobs()
    result = []
    for jid, j in active.items():
        result.append({
            "job_id": jid,
            "profile": j.get("profile", ""),
            "task_type": j.get("task_type", ""),
            "category": j.get("category", ""),
            "started": j.get("started", ""),
            "last_log": j["log"][-1] if j["log"] else "",
        })
    return jsonify({"jobs": result})


@app.route('/api/jobs/<job_id>', methods=['GET'])
def get_job(job_id):
    """GET /api/jobs/<job_id> — return a serializable snapshot of a job's state."""
    if job_id not in jobs:
        return jsonify({"error": "Job not found"}), 404
    # Filter out non-serializable keys (like subprocess.Popen objects)
    safe_keys = {"status", "progress", "log", "result", "error", "started", "login_required"}
    safe_job = {k: v for k, v in jobs[job_id].items() if k in safe_keys}
    return jsonify(safe_job)


# ─── Scheduled posting (Buffer hybrid) ───────────────────────────────────────
# A front end over the proven pipeline. Every operation here calls the same
# csv_pipeline functions the CLI calls; nothing is reimplemented.
#
# scheduled_posts_state.json remains the single source of truth. These routes
# read it through PipelineState and never keep a parallel copy.

# What a human needs to know per state, in the state's own terms. FAILED and
# COMMENT_FAILED look similar in a table and could not be more different: one
# published nothing, the other left a real post live without its comment.
_SCHEDULED_STATE_HELP = {
    csv_pipeline.PENDING: {
        "label": "Pending",
        "meaning": "queued, not sent to Buffer yet",
        "action": "",
    },
    csv_pipeline.HELD: {
        "label": "Held",
        "meaning": "ready, but Buffer has no scheduled-post slot free",
        "action": "nothing to fix - it goes as soon as a slot opens",
    },
    csv_pipeline.SCHEDULED: {
        "label": "Scheduled",
        "meaning": "created in Buffer, not published yet",
        "action": "",
    },
    csv_pipeline.PUBLISHED: {
        "label": "Published",
        "meaning": "live on LinkedIn, first comment still owed",
        "action": "the comment sweep will pick it up",
    },
    csv_pipeline.COMMENTED: {
        "label": "Done",
        "meaning": "published and commented",
        "action": "",
    },
    csv_pipeline.COMMENT_FAILED: {
        "label": "Comment failed",
        "meaning": "THE POST IS LIVE - the comment did not land",
        "action": "add the comment by hand. Do NOT re-run the post.",
    },
    csv_pipeline.FAILED: {
        "label": "Failed",
        "meaning": "failed before publishing - nothing exists",
        "action": "fix the row and schedule again",
    },
}

# Display order: PROBLEMS, then work to do, then finished.
#
# PENDING heads the work-to-do band - it is the queue you are about to act on.
# But the two problem states stay above it, deliberately: a large pending batch
# must not push a live-but-uncommented post off the top of the table, which is
# the one row where delay actually costs something.
#
# Within work-to-do: PENDING needs a human click, SCHEDULED is waiting on
# Buffer, PUBLISHED is waiting on the sweep. Descending order of "needs you".
_SCHEDULED_STATE_ORDER = (
    csv_pipeline.COMMENT_FAILED,
    csv_pipeline.FAILED,
    csv_pipeline.PENDING,
    csv_pipeline.HELD,
    csv_pipeline.SCHEDULED,
    csv_pipeline.PUBLISHED,
    csv_pipeline.COMMENTED,
)


#: What happened to a row's image, as one value the table can render.
IMAGE_ATTACHED = "attached"   # uploaded to R2 and on the Buffer post
IMAGE_READY = "ready"         # a local file that exists, not uploaded yet
IMAGE_MISSING = "missing"     # a path was given; nothing is there
IMAGE_LOST = "lost"           # a path was given, the post went out without it
IMAGE_NONE = "none"           # no image asked for: text-only, on purpose


def _scheduled_image_view(rec):
    """What happened to this row's image, end to end.

    An image that was asked for and did not make it must never render as a
    blank cell. Blank reads as "text-only, on purpose", which is exactly how a
    calendar-wide image loss stayed invisible until the posts published.
    """
    source_row = rec.get("row") or {}
    url = (rec.get("image_url") or "").strip()
    path = csv_pipeline.row_image_path(source_row)
    column = csv_pipeline.row_image_column(source_row)
    view = {"state": IMAGE_NONE, "url": None, "path": path or None,
            "column": column, "filename": None, "problem": False,
            "label": "Text-only", "detail": "No image for this row."}
    if path:
        view["filename"] = os.path.basename(path)

    if url:
        view.update(state=IMAGE_ATTACHED, url=url, problem=False,
                    label="Image attached",
                    detail="Uploaded and attached to the scheduled post.")
        return view

    if not path:
        # No path at all. Say which column was looked in, so a calendar that
        # is unexpectedly text-only points at the column rather than the rows.
        looked = ", ".join(csv_pipeline.IMAGE_PATH_COLUMNS)
        view["detail"] = ("No image path in this row (looked in: %s)." % looked)
        return view

    if not os.path.isfile(path):
        view.update(state=IMAGE_MISSING, problem=True,
                    label="Image file not found",
                    detail="%s names %s, which is not on disk."
                           % (column, path))
        return view

    if rec.get("post_id"):
        # The post exists and carries no image URL, but the row asked for one.
        view.update(state=IMAGE_LOST, problem=True,
                    label="Image did NOT make it",
                    detail="%s names %s and the file is there, but this post "
                           "was created without it." % (column, path))
        return view

    view.update(state=IMAGE_READY, problem=False, label="Image ready",
                detail="%s - will upload when this row is scheduled." % path)
    return view


def _scheduled_row_view(key, rec):
    """Trim a pipeline state row to what the queue table needs."""
    status = rec.get("status") or csv_pipeline.PENDING
    help_ = _SCHEDULED_STATE_HELP.get(status, {})
    # "failed before publishing - nothing exists" is the right thing to say
    # about almost every FAILED row, and exactly the wrong thing to say about
    # one whose Buffer request was in flight when it died. That row invites a
    # blind re-queue, which is how the same post goes out twice.
    if rec.get("stage") == csv_pipeline.STAGE_CREATE_UNKNOWN:
        help_ = {
            "label": "Failed - outcome UNKNOWN",
            "meaning": "the Buffer request was in flight - a post MAY exist",
            "action": ("check Buffer for a post on this row's date BEFORE "
                       "re-queueing. Do NOT schedule again blind."),
        }
    text = (rec.get("text") or "").strip()
    # `text` is only a LABEL for a row that has not been scheduled yet -
    # queue_rows stores row_preview(), which is already truncated. The whole
    # post lives on the stored row until scheduling composes the final body,
    # so the expand control has to read from whichever is actually complete.
    source_row = rec.get("row") or {}
    composed = text if rec.get("post_id") else ""
    full_text = composed or (source_row.get("post_text") or "").strip() or text
    return {
        "key": key,
        "status": status,
        "label": help_.get("label", status),
        "meaning": help_.get("meaning", ""),
        "action": help_.get("action", ""),
        # Truncated for the table; the full text is not needed to identify a row
        # and a whole post in a cell makes the table unreadable.
        "preview": (text[:160] + "\u2026") if len(text) > 160 else text,
        # The whole post, for the expand control. An operator reviewing what is
        # about to go out needs to read it, not its first line.
        "full_text": full_text,
        "hold_reason": rec.get("hold_reason"),
        "stage": rec.get("stage"),
        # A row whose Buffer request was in flight when it failed is NOT
        # "nothing exists". The queue must not invite a blind re-queue.
        "outcome_unknown": rec.get("stage") == csv_pipeline.STAGE_CREATE_UNKNOWN,
        "post_id": rec.get("post_id"),
        "due_at": rec.get("due_at"),
        "permalink": rec.get("permalink"),
        "image_url": rec.get("image_url"),
        # Not just the URL: what happened to the image, for every state a row
        # can be in. The table renders this, never a bare blank.
        "image": _scheduled_image_view(rec),
        "first_comment_link": rec.get("first_comment_link"),
        # When the row is planned to go out, for a row Buffer has not dated
        # yet (U1). Additive: a row with a due_at still shows due_at.
        "date": source_row.get("date") or None,
        "time_window": source_row.get("time_window") or None,
        "planned": content_calendar.planned_label(
            source_row.get("date"), source_row.get("time_window")),
        "errors": rec.get("errors") or [],
        "updated_at": rec.get("updated_at"),
        # Anything with a post_id exists on LinkedIn. The UI uses this to refuse
        # to offer any control that would imply re-posting.
        "has_post": bool(rec.get("post_id")),
        # D-046 R13: queued by the topical-post path ({mode, at}), or None.
        # The chip and queue row carry a "topical" tag from it.
        "topical": rec.get(csv_pipeline.TOPICAL) or None,
    }


def _req_platform():
    """Which platform this request is about. LinkedIn unless asked otherwise.

    Read from the query string for GETs and the JSON body for POSTs, so every
    route in the section takes it the same way. An UNKNOWN value is rejected
    rather than passed through: `resolve_scheduled` refuses an unknown platform
    (it will not fall back to LinkedIn's channel), and a 400 here says so in
    one place instead of surfacing as a 500 from six routes.

    "Known" means a declared publishing CHANNEL (channels.REGISTRY), not a
    comment-generator voice: this section only publishes.
    """
    raw_value = request.args.get("platform")
    if raw_value is None and request.method in ("POST", "DELETE"):
        raw_value = (request.get_json(silent=True) or {}).get("platform")
    platform = str(raw_value or platforms.DEFAULT).strip().lower()
    if platform not in channels.REGISTRY:
        raise ValueError("unknown platform %r - known: %s"
                         % (platform, ", ".join(sorted(channels.REGISTRY))))
    return platform


def _scheduled_account(profile_name, platform):
    """Who this (profile, platform) is about to post AS, without a Buffer call.

    The acting-account header. It reports the CONFIGURED identity rather than
    asking Buffer for the channel's real handle, for two reasons: the queue is
    re-fetched on every tab switch and after every action, so a request here
    would be spent constantly against a ~100/day budget; and the configured
    slug is what the Phase 3 guard compares against, so it is the value that
    decides whether a schedule will go through.

    The ACTUAL handle Buffer reports still appears in the preflight dialog,
    which is the moment before anything is created and the place a stale or
    wrong channel must be caught.

    An unconfigured platform reports its fail-closed state rather than a blank,
    so the refusal is visible BEFORE the button is pressed.
    """
    try:
        resolved = pm.resolve_scheduled(profile_name, platform)
    except pm.ScheduledConfigError as exc:
        return {"platform": platform, "configured": False,
                "identity_slug": None, "channel_id": None,
                "problem": str(exc)}

    channel_id = (resolved.get("channel_id") or "").strip()
    slug = (resolved.get("identity_slug") or "").strip()

    missing = []
    if not channel_id:
        missing.append("no Buffer channel")
    # The identity guard only runs for a channel whose identity_check is the
    # Buffer handle (LinkedIn's schedule path is deliberately ungated - see
    # .dev/BACKLOG.md), so a blank slug is only a scheduling blocker there.
    if not slug and channels.resolve(platform).identity_check == channels.BUFFER_HANDLE:
        missing.append("no identity_slug")

    problem = None
    if missing:
        problem = ("%s not configured (%s) - scheduling will refuse"
                   % (platform, ", ".join(missing)))

    return {"platform": platform, "configured": not missing,
            "identity_slug": slug or None, "channel_id": channel_id or None,
            "problem": problem}


def _scheduled_settings_view(profile_name, platform):
    """Everything the Buffer-settings form needs for one (profile, platform)
    pair: the saved values, which field(s) are missing, and whether the key
    variable is set - NEVER the key's value.

    Reads the SAVED config directly rather than depending on
    ``resolve_scheduled`` succeeding, so an incomplete pair still shows what
    IS saved (the whole point of a settings form) instead of nothing.

    LinkedIn's ``buffer_api_key_env`` is the flat optional field (DEC-118):
    blank shows the fixed ``BUFFER_API_KEY`` it falls back to; a name set is
    shown, and is required to be set in the environment, as
    ``resolve_scheduled`` requires it. A platform with no overlay yet behaves
    exactly like one with every field blank, so a brand-new platform can be
    filled in from scratch.
    """
    section = (pm.get_profile_config(profile_name) or {}).get("scheduled_posting")
    section = section if isinstance(section, dict) else {}
    channel = channels.resolve(platform)
    key_env_editable = channel.key_env_editable
    key_env_required = channel.key_env_editable

    if channel.config_layout == channels.FLAT:
        channel_id = pm.scheduled_config_str(section.get("buffer_channel_id"))
        identity_slug = pm.scheduled_config_str(section.get("identity_slug"))
        key_env_editable = True
        raw_key_env = section.get("buffer_api_key_env")
        named = pm.scheduled_key_env(raw_key_env)
        api_key_env = named or channel.key_env
        # Only a NAMED variable is hard-required, as in resolve_scheduled; the
        # fixed fallback still is not (buffer_client raises at use time).
        key_env_required = bool(pm.scheduled_config_str(raw_key_env))
        key_env_problem = None
        if pm.buffer_key_env_rejected(raw_key_env):
            api_key_env = ""
            key_env_problem = ("The saved buffer_api_key_env is not allowed, so "
                               "scheduling refuses and nothing is sent to "
                               "Buffer. Only %s can be used."
                               % pm.BUFFER_KEY_ENV_RULE)
    else:
        overlays = section.get("platforms")
        overlay = (overlays or {}).get(platform) if isinstance(overlays, dict) else None
        overlay = overlay if isinstance(overlay, dict) else {}
        channel_id = pm.scheduled_config_str(overlay.get("buffer_channel_id"))
        identity_slug = pm.scheduled_config_str(overlay.get("identity_slug"))
        # A name resolve_scheduled would refuse reads as blank here too, so its
        # variable is not even checked for being set, and the form never shows it.
        api_key_env = pm.scheduled_key_env(overlay.get("buffer_api_key_env"))
        key_env_problem = None
        if pm.buffer_key_env_rejected(overlay.get("buffer_api_key_env")):
            key_env_problem = ("The saved buffer_api_key_env is not allowed, so it "
                               "is ignored and nothing is sent to Buffer. Only %s "
                               "can be used." % pm.BUFFER_KEY_ENV_RULE)

    api_key_env_set = bool(api_key_env) and bool((os.environ.get(api_key_env) or "").strip())

    missing = []
    if not channel_id:
        missing.append("buffer_channel_id")
    # Same asymmetry as _scheduled_account: LinkedIn's schedule path is
    # deliberately ungated (see .dev/BACKLOG.md), so a blank identity_slug is
    # only a scheduling blocker for a channel checked by its Buffer handle.
    if not identity_slug and channel.identity_check == channels.BUFFER_HANDLE:
        missing.append("identity_slug")
    # The key variable is likewise only HARD-required where each profile names
    # its own - resolve_scheduled never raises for LinkedIn's fixed
    # BUFFER_API_KEY being missing (a caller that needs it gets buffer_client's
    # own error at use time), so this mirrors that rather than inventing a
    # stricter gate than the one that actually runs.
    if key_env_required:
        if not api_key_env:
            missing.append("buffer_api_key_env")
        elif not api_key_env_set:
            missing.append("%s environment variable" % api_key_env)

    return {
        "platform": platform,
        "buffer_channel_id": channel_id,
        "identity_slug": identity_slug,
        "buffer_api_key_env": api_key_env,
        "buffer_api_key_env_editable": key_env_editable,
        "api_key_env_set": api_key_env_set,
        "key_env_problem": key_env_problem,
        "missing": missing,
        "configured": not missing,
    }


#: Poll-on-render must not become poll-on-every-keystroke. The queue view is
#: re-fetched on tab switches and after every action, and Buffer's free plan
#: allows about a hundred requests a DAY, so the reconcile is shared by every
#: render inside this window.
_RECONCILE_TTL_SECONDS = 120
# Keyed on (profile, PLATFORM): two platforms are two Buffer accounts with
# their own posts, so sharing a cache entry would let an X render be answered
# by LinkedIn's reconcile and vice versa.
_reconcile_cache = {}   # (profile, platform) -> {"at", "changed", "error"}


def _reconcile_on_render(profile_name, force=False,
                         platform=None):
    """Bring SCHEDULED rows up to date with what Buffer actually did.

    Runs when the queue is rendered, so the view tells the truth without
    depending on any background loop being switched on - which is exactly how a
    post that published two days ago kept reading "not published yet".

    Never raises. A Buffer outage, a rate limit or a missing channel must leave
    the queue rendering the last known state with a note, not an error page:
    the stale answer is still useful, and a blank screen is not.
    """
    import time as _time

    platform = platform or platforms.DEFAULT
    try:
        resolved = pm.resolve_scheduled(profile_name, platform)
    except pm.ScheduledConfigError as exc:
        return {"ran": False, "changed": [], "error": None, "note": str(exc)}

    channel_id = (resolved.get("channel_id") or "").strip()
    if not channel_id:
        return {"ran": False, "changed": [], "error": None,
                "note": "no Buffer channel configured"}

    cache_key = (profile_name, platform)
    cached = _reconcile_cache.get(cache_key)
    if not force and cached and (_time.time() - cached["at"]) < _RECONCILE_TTL_SECONDS:
        return {"ran": False, "changed": cached["changed"],
                "error": cached["error"], "note": "cached",
                "age_seconds": int(_time.time() - cached["at"])}

    state = csv_pipeline.PipelineState(profile_name=profile_name,
                                       platform=platform)
    # Cheapest possible early exit: if nothing is awaiting publication there is
    # nothing Buffer can tell us, so do not spend a request finding that out.
    if not [v for v in state.rows.values()
            if v.get("status") in csv_pipeline.RECONCILABLE_STATES
            and v.get("post_id")]:
        _reconcile_cache[cache_key] = {"at": _time.time(), "changed": [],
                                       "error": None}
        return {"ran": False, "changed": [], "error": None,
                "note": "nothing awaiting publication"}

    error = None
    changed = []
    try:
        # platform= is what makes X ask Buffer about `error` as well as
        # `sent`, so a post that failed to publish shows as FAILED instead of
        # sitting on SCHEDULED forever. LinkedIn's query is unchanged.
        changed = csv_pipeline.reconcile_published(
            state, channel_id, key=resolved.get("api_key"), platform=platform)
    except buffer_client.BufferRateLimited as exc:
        error = str(exc)
        logger.warning("Reconcile skipped for %s: %s", profile_name, exc)
    except Exception as exc:
        error = "Could not reach Buffer to check for published posts: %s" % exc
        logger.warning("Reconcile failed for %s: %s", profile_name, exc)

    _reconcile_cache[cache_key] = {"at": _time.time(), "changed": changed,
                                   "error": error}
    return {"ran": True, "changed": changed, "error": error, "note": None}


@app.route('/api/scheduled/<profile_name>/settings', methods=['GET'])
def scheduled_settings_get(profile_name):
    """GET - the Buffer settings saved for this (profile, platform) pair."""
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(_scheduled_settings_view(profile_name, platform))


def _key_env_refusal(name):
    return ("%r cannot be used as the Buffer key variable. Its value would be "
            "sent to Buffer as the API key, so only %s is accepted."
            % (name, pm.BUFFER_KEY_ENV_RULE))


@app.route('/api/scheduled/<profile_name>/settings', methods=['POST'])
def scheduled_settings_save(profile_name):
    """POST - save buffer_channel_id / identity_slug / buffer_api_key_env for
    ONE (profile, platform) pair.

    Writes ONLY the keys this pair owns: the flat ``scheduled_posting.*``
    fields for LinkedIn, ``scheduled_posting.platforms.<platform>.*`` for
    every other platform - via the same read-merge-write
    (``read_stored_config`` + ``_deep_merge`` + ``save_profile_config``) the
    general config editor already uses (``update_profile_config_route``), so
    nothing else in this profile's config, another platform's overlay, or any
    other profile's file is ever touched.

    The API key VALUE is never accepted here - only the NAME of the
    environment variable that holds it, and that name is rejected if it does
    not look like a variable name (``profile_manager.valid_env_var_name``) or
    is outside ``profile_manager.BUFFER_KEY_ENV_RULE``.
    """
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    channel_id = (body.get("buffer_channel_id") or "").strip()
    identity_slug = (body.get("identity_slug") or "").strip()
    api_key_env = (body.get("buffer_api_key_env") or "").strip()
    channel = channels.resolve(platform)

    if api_key_env and not pm.valid_env_var_name(api_key_env):
        return jsonify({
            "error": "%r does not look like an environment variable name - "
                     "it looks like a secret value. Enter the NAME of the "
                     "variable that holds the key (e.g. BUFFER_API_KEY_%s), "
                     "never the key itself." % (api_key_env, platform.upper())
        }), 400

    stored = pm.read_stored_config(profile_name)
    if channel.config_layout == channels.FLAT:
        if pm.buffer_key_env_rejected(api_key_env):
            return jsonify({"error": _key_env_refusal(api_key_env)}), 400
        patch = {"scheduled_posting": {"buffer_channel_id": channel_id,
                                       "identity_slug": identity_slug}}
        # Blank, or the fixed name itself, means "the fixed variable" and is
        # stored blank, so the profile resolves exactly as one that never had
        # the field (DEC-118). A profile without the field does not gain it.
        if api_key_env == channel.key_env:
            api_key_env = ""
        stored_section = stored.get("scheduled_posting")
        has_field = (isinstance(stored_section, dict)
                     and "buffer_api_key_env" in stored_section)
        if api_key_env or has_field:
            patch["scheduled_posting"]["buffer_api_key_env"] = api_key_env
    else:
        if pm.buffer_key_env_rejected(api_key_env):
            return jsonify({"error": _key_env_refusal(api_key_env)}), 400
        patch = {"scheduled_posting": {"platforms": {platform: {
            "buffer_channel_id": channel_id,
            "identity_slug": identity_slug,
            "buffer_api_key_env": api_key_env}}}}

    pm.save_profile_config(profile_name, pm._deep_merge(stored, patch))

    return jsonify({"ok": True,
                    "settings": _scheduled_settings_view(profile_name, platform)})


@app.route('/api/scheduled/<profile_name>/settings/test', methods=['POST'])
def scheduled_settings_test(profile_name):
    """POST - read-only Buffer connection test for the SAVED settings.

    Resolves whatever is currently configured and asks Buffer who that
    channel posts as. The only Buffer call made is ``getChannel`` - this
    never creates a post, and never contacts Buffer at all for a pair that is
    not fully configured (``resolve_scheduled`` raises first).
    """
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(csv_pipeline.test_buffer_connection(profile_name, platform))


@app.route('/api/scheduled/<profile_name>/reconcile', methods=['POST'])
def scheduled_reconcile(profile_name):
    """POST - force a reconcile now, ignoring the render cache."""
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(_reconcile_on_render(profile_name, force=True,
                                        platform=platform))


@app.route('/api/scheduled/<profile_name>/queue', methods=['GET'])
def scheduled_queue(profile_name):
    """GET - the scheduled-posting queue, grouped by status.

    Same shape as the posts lifecycle endpoint: counts plus records grouped, in
    one payload, so the front end renders the whole table from a single fetch.

    READ-ONLY. This reads scheduled_posts_state.json and writes nothing.
    """
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # Ask Buffer what it actually did BEFORE reading the state file, so the
    # table below renders the reconciled truth rather than last-known state.
    reconcile = _reconcile_on_render(profile_name, platform=platform)

    state = csv_pipeline.PipelineState(profile_name=profile_name,
                                       platform=platform)
    rows = [_scheduled_row_view(k, v) for k, v in state.rows.items()]

    counts = {s: 0 for s in _SCHEDULED_STATE_ORDER}
    grouped = {s: [] for s in _SCHEDULED_STATE_ORDER}
    for row in rows:
        status = row["status"]
        counts[status] = counts.get(status, 0) + 1
        grouped.setdefault(status, []).append(row)

    for bucket in grouped.values():
        bucket.sort(key=lambda r: (r.get("due_at") or "", r.get("updated_at") or ""))

    # Resolved per (profile, platform). This used to read the FLAT config
    # fields, which are LinkedIn's - on X it would have shown LinkedIn's
    # identity beside X's queue, which is exactly the confusion the acting-
    # account header exists to prevent.
    account = _scheduled_account(profile_name, platform)
    identity = account.get("identity_slug") or ""
    settings_view = _scheduled_settings_view(profile_name, platform)
    return jsonify({
        "counts": counts,
        "order": list(_SCHEDULED_STATE_ORDER),
        # What the poll-on-render just learned. `error` being set means the
        # table is last-known state, and the UI says so rather than implying
        # these statuses were confirmed this second.
        "platform": platform,
        # X carries its link in the post BODY - there is no first-comment step
        # and no browser. Told to the UI rather than inferred there, so the two
        # cannot drift. The answer is the channel's link_placement.
        "first_comment": (channels.resolve(platform).link_placement
                          == channels.FIRST_COMMENT),
        "reconcile": {
            "ran": reconcile.get("ran"),
            "changed": len(reconcile.get("changed") or []),
            "error": reconcile.get("error"),
            "note": reconcile.get("note"),
        },
        # Labels come from the server, not from the first row in a bucket - an
        # empty bucket has no first row, and derived labels made the chips read
        # "comment_failed 0" instead of "Comment failed 0".
        "labels": {s: _SCHEDULED_STATE_HELP.get(s, {}).get("label", s)
                   for s in _SCHEDULED_STATE_ORDER},
        "meanings": {s: _SCHEDULED_STATE_HELP.get(s, {}).get("meaning", "")
                     for s in _SCHEDULED_STATE_ORDER},
        "posts": grouped,
        "total": len(rows),
        "state_file": state.path,
        "config": {
            "buffer_channel_id": account.get("channel_id") or "",
            "identity_slug": identity,
            # The fail-closed state, said before anything is clicked: an
            # unconfigured platform will have its schedule REFUSED by the
            # guard, and a blank header would not say so.
            "problem": account.get("problem"),
            "configured": account.get("configured"),
            # What scheduling needs: the list the Settings form reports, so
            # neither keeps its own idea of it. The banner also names a blank
            # LinkedIn identity, from identity_configured below; that blocks
            # browser jobs, not scheduling, so it is deliberately not in here.
            "missing": settings_view["missing"],
            "key_env_problem": settings_view["key_env_problem"],
            # The sweeper cannot be enabled without an identity to enforce.
            # Surfaced here so the UI can disable the control and say why,
            # rather than letting someone turn it on and find out later.
            "identity_configured": bool(identity),
            # From the channel declaration, so the banner names the channel
            # and knows its config layout without a platform id in the page.
            "label": channels.resolve(platform).label,
            "config_layout": channels.resolve(platform).config_layout,
        },
    })


def _calendar_state_source(profile_name):
    return content_calendar.state_file_items(profile_name,
                                             row_view=_scheduled_row_view)


def _calendar_hold_source(profile_name):
    return content_calendar.hold_items(profile_name,
                                       row_view=_scheduled_row_view)


def _calendar_youtube_source(profile_name):
    """V1: the YouTube channel's own state (``data/<p>/youtube/``), read only."""
    return youtube_channel.calendar_items(profile_name)


#: Where the calendar's items come from, in order. A new channel kind adds a
#: source here (``profile -> items``); the route below does not change.
#: App holds (F7) have no date, so they land in the calendar's side list.
_CALENDAR_SOURCES = [_calendar_state_source, _calendar_hold_source,
                     _calendar_youtube_source]


# ─── Books and holds (F7) ────────────────────────────────────────────────────
#
# The same commands as the CLI (books.py), so the same production gate and the
# same per-channel publisher lock as topup. A write needs "confirm": true in
# the body; without it the route runs the command as a dry run and returns the
# plan, which is what the page shows before asking.

def _books_response(code, summary):
    status = {books_mod.EXIT_OK: 200, books_mod.EXIT_REFUSED: 409,
              books_mod.EXIT_PRODUCTION_REFUSED: 403,
              books_mod.EXIT_BUFFER_ERROR: 502}.get(code, 500)
    body = {k: v for k, v in summary.items()}
    body["exit"] = code
    return jsonify(body), status


def _quiet(_line):
    return None


@app.route('/api/scheduled/<profile_name>/books', methods=['GET'])
def scheduled_books(profile_name):
    """GET - the channel's books (pins, in state, held, new) and its holds.
    ``configured: false`` for a channel with no books config."""
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        books_mod.books_config(profile_name, platform)
    except books_mod.BooksRefused as exc:
        return jsonify({"configured": False, "reason": str(exc)})
    code, summary = books_mod.list_books(profile_name, platform, out=_quiet)
    if code != books_mod.EXIT_OK:
        return _books_response(code, summary)
    hcode, hsummary = books_mod.list_holds(profile_name, platform, out=_quiet)
    if hcode != books_mod.EXIT_OK:
        return _books_response(hcode, hsummary)
    summary["holds"] = hsummary["holds"]
    summary["configured"] = True
    return _books_response(code, summary)


def _confirmed(body):
    return body.get("confirm") is True


@app.route('/api/scheduled/<profile_name>/books/add', methods=['POST'])
def scheduled_books_add(profile_name):
    """POST {platform, book, confirm} - add-book. Without ``confirm: true``
    it is a dry run: the plan, nothing written."""
    body = request.get_json(silent=True) or {}
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    book = str(body.get("book") or "").strip()
    if not book:
        return jsonify({"error": "book is required"}), 400
    code, summary = books_mod.add_book(profile_name, platform, book,
                                       dry_run=not _confirmed(body), out=_quiet)
    return _books_response(code, summary)


@app.route('/api/scheduled/<profile_name>/holds/recheck', methods=['POST'])
def scheduled_holds_recheck(profile_name):
    """POST {platform, kind?, confirm} - recheck-holds (board and link
    holds). Without ``confirm: true`` it is a dry run."""
    body = request.get_json(silent=True) or {}
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    kind = body.get("kind")
    try:
        code, summary = books_mod.recheck_holds(
            profile_name, platform, kinds=[kind] if kind else None,
            dry_run=not _confirmed(body), out=_quiet)
    except books_mod.BooksRefused as exc:
        return jsonify({"error": str(exc)}), 400
    return _books_response(code, summary)


@app.route('/api/scheduled/<profile_name>/holds/release', methods=['POST'])
def scheduled_holds_release(profile_name):
    """POST {platform, key, confirm} - release-hold. Without ``confirm:
    true`` it is a dry run."""
    body = request.get_json(silent=True) or {}
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    key = str(body.get("key") or "").strip()
    if not key:
        return jsonify({"error": "key is required"}), 400
    code, summary = books_mod.release_hold(profile_name, platform, [key],
                                           dry_run=not _confirmed(body),
                                           out=_quiet)
    return _books_response(code, summary)


@app.route('/api/scheduled/<profile_name>/calendar', methods=['GET'])
def scheduled_calendar(profile_name):
    """GET ?from=YYYY-MM-DD&to=YYYY-MM-DD[&platform=P] - the content calendar.

    READ-ONLY, and local only: it reads the profile's state files and makes no
    Buffer or other network call (no reconcile-on-render, unlike the queue).
    Every platform the profile has a state file for, unless ``platform`` names
    one.
    """
    try:
        start = content_calendar.parse_day(request.args.get("from"), "from")
        end = content_calendar.parse_day(request.args.get("to"), "to")
        platform = (request.args.get("platform") or "").strip().lower() or None
        # Every declared channel, not only the Buffer ones: YouTube is on
        # the calendar too (V1).
        if platform and platform not in channels.CHANNELS:
            raise ValueError("unknown platform %r" % platform)
        if not profile_name or os.path.basename(profile_name) != profile_name \
                or profile_name in (".", ".."):
            raise ValueError("bad profile name %r" % profile_name)
        out = content_calendar.collect(profile_name, start, end,
                                       _CALENDAR_SOURCES, platform=platform)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    out.update({
        "from": start.isoformat(),
        "to": end.isoformat(),
        "platform": platform,
        "groups": content_calendar.GROUP_LABELS,
        "timezone": content_calendar.zone_name(buffer_client.posting_timezone()),
    })
    return jsonify(out)


@app.route('/api/scheduled/<profile_name>/rows', methods=['POST'])
def scheduled_add_rows(profile_name):
    """POST - add rows to the queue as PENDING. Does NOT schedule anything.

    Two inputs, ONE path. A CSV upload (multipart ``file``) and the add-post
    form (a JSON body) are both turned into row dicts and handed to the same
    ``queue_rows``, so a post added by hand and a post from a spreadsheet are
    indistinguishable once queued.

    Queueing is not scheduling. Nothing here contacts Buffer, uploads an image
    or opens a browser - PENDING rows simply sit in the queue until the
    schedule action is used.
    """
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    state = csv_pipeline.PipelineState(profile_name=profile_name,
                                       platform=platform)

    upload = request.files.get("file")
    if upload is not None:
        raw = upload.read()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return jsonify({"error": "The file is not UTF-8 text. Save the CSV "
                                     "as UTF-8 and try again."}), 400
        try:
            rows = csv_pipeline.parse_rows(text)
        except csv_pipeline.RowError as exc:
            return jsonify({"error": str(exc)}), 400
        source = "csv"
    else:
        body = request.json or {}
        if not isinstance(body, dict):
            return jsonify({"error": "Request body must be a JSON object"}), 400
        # Only the known columns, so a stray field cannot change a row's
        # identity hash and silently create a duplicate. `link` and this
        # channel's declared extras are known too, but are kept only when the
        # body fills them, so a row without them stores exactly COLUMNS.
        row = {c: (body.get(c) or "") for c in csv_pipeline.COLUMNS}
        optional = (csv_pipeline.LINK_COLUMN,) + tuple(
            c.name for c in channels.resolve(platform).extra_columns)
        for name in optional:
            if body.get(name):
                row[name] = body[name]
        rows = [row]
        source = "form"

    if not rows:
        return jsonify({"error": "No rows found"}), 400

    # A channel whose rows name a board checks each one against the channel's
    # boards as Buffer reports them now, so a typo is refused while the person
    # is looking at the upload. If the boards cannot be read, the whole upload
    # is refused and nothing is written: queueing unchecked boards would only
    # move the refusal to send time.
    boards = None
    if channels.resolve(platform).board_lookup:
        try:
            resolved = pm.resolve_scheduled(profile_name, platform)
            if not resolved.get("channel_id"):
                raise buffer_client.BufferError(
                    "no Buffer channel id is configured for %s"
                    % channels.resolve(platform).label)
            boards = buffer_client.channel_boards(resolved["channel_id"],
                                       key=resolved.get("api_key"))
        except (pm.ScheduledConfigError, buffer_client.BufferError) as exc:
            return jsonify({"error": "Could not read the %s boards to check "
                                     "this upload against, so nothing was "
                                     "queued: %s"
                                     % (channels.resolve(platform).label, exc)}), 400

    accepted, rejected, skipped, warnings = csv_pipeline.queue_rows(
        rows, state, boards=boards)
    return jsonify({
        "ok": True,
        "source": source,
        "accepted": accepted,
        "rejected": rejected,
        "skipped": skipped,
        "warnings": warnings,
        "counts": {"accepted": len(accepted), "rejected": len(rejected),
                   "skipped": len(skipped), "read": len(rows)},
    })


@app.route('/api/scheduled/<profile_name>/topical', methods=['POST'])
def scheduled_topical(profile_name):
    """POST - a topical post: Extra or Bump (D-046 R13, DEC-095).

    Body: ``{platform, row, mode, date, window, dry_run, confirm}``. ``row``
    takes the same columns as the add-post form. ``dry_run: true`` is the
    Preview: the plan (the new post's slot, each moved post, whether it goes
    to Buffer now), with nothing written or sent. A real run needs
    ``"confirm": true``, because it can send a post to Buffer that cannot be
    taken back from here.

    Refusals answer 409 (403 for the production gate, 502 for a Buffer error),
    with the plan's lines so the page can show why.
    """
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    body = request.json if request.is_json else None
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    raw = body.get("row")
    if not isinstance(raw, dict):
        return jsonify({"error": "row must be an object of the post's "
                                 "columns"}), 400
    mode = body.get("mode")
    if mode not in topical_posts.MODES:
        return jsonify({"error": "mode must be extra or bump"}), 400
    dry_run = body.get("dry_run") is True
    if not dry_run and body.get("confirm") is not True:
        return jsonify({"error": "A topical post is sent to Buffer and cannot "
                                 "be taken back from here. Preview it, then "
                                 "confirm (confirm: true)."}), 400
    # The add-post form's columns, nothing else: a stray field must not
    # change the row's identity hash. date and time_window come from the plan.
    row = {c: (raw.get(c) or "") for c in csv_pipeline.COLUMNS
           if c not in ("date", "time_window")}
    optional = (csv_pipeline.LINK_COLUMN,) + tuple(
        c.name for c in channels.resolve(platform).extra_columns)
    for name in optional:
        if raw.get(name):
            row[name] = raw[name]
    code, summary = topical_posts.topical_post(
        profile_name, platform, row, mode,
        date=body.get("date") or topical_posts.NEXT,
        window=body.get("window") or None, dry_run=dry_run,
        out=lambda _line: None, allow_production=True,
        scheduling_busy=lambda: not can_start_scheduling_task(profile_name))
    status = {topical_posts.EXIT_OK: 200,
              topical_posts.EXIT_REFUSED: 409,
              topical_posts.EXIT_PRODUCTION_REFUSED: 403,
              topical_posts.EXIT_BUFFER_ERROR: 502}.get(code, 500)
    payload = dict(summary, ok=code == topical_posts.EXIT_OK)
    if summary.get("refused"):
        payload["error"] = summary["refused"]
    elif code != topical_posts.EXIT_OK:
        payload["error"] = summary.get("note")
    return jsonify(payload), status


def _scheduled_channel_id(profile_name, platform=platforms.DEFAULT):
    """The Buffer channel this (profile, platform) posts to.

    Still the single config read for the dashboard AND the drain — the drain
    takes this function by injection and never reads config itself — but the
    answer now comes from :func:`profile_manager.resolve_scheduled` instead of
    being spelled out here, so the CLI cannot drift from it.

    ``platform`` defaults to LinkedIn, and for LinkedIn the resolver reads the
    same flat fields with the same expression this function used, so every
    existing caller is unchanged.
    """
    return pm.resolve_scheduled(profile_name, platform)["channel_id"]


@app.route('/api/scheduled/<profile_name>/schedule/preflight', methods=['GET'])
def scheduled_preflight(profile_name):
    """GET - everything the confirmation dialog needs, before anything fires.

    Read-only. Scheduling creates real posts that publish on a timer and cannot
    be unpublished, so the dialog names the account the channel id ACTUALLY
    resolves to rather than a label kept in local config, which could go stale
    and still read like the dev account.
    """
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    state = csv_pipeline.PipelineState(profile_name=profile_name,
                                       platform=platform)
    pending = csv_pipeline.pending_rows(state)
    account = _scheduled_account(profile_name, platform)
    channel_id = account.get("channel_id")
    key = None
    try:
        key = pm.resolve_scheduled(profile_name, platform).get("api_key")
    except pm.ScheduledConfigError:
        pass      # already reported through `account`

    problems = []
    if not channel_id:
        problems.append("No Buffer channel configured. Set "
                        "scheduled_posting.buffer_channel_id in this profile.")
    if account.get("problem"):
        # The fail-closed state, said BEFORE the button rather than after the
        # guard refuses.
        problems.append(account["problem"])
    if not pending:
        problems.append("Nothing is pending. Add rows to the queue first.")

    slots = None
    channel = None
    if channel_id:
        try:
            slots = buffer_client.scheduled_slots(channel_id, key=key)
        except Exception as exc:
            problems.append("Could not read Buffer's scheduled-post limit: %s" % exc)
        try:
            channel = buffer_client.get_channel(channel_id, key=key)
        except Exception as exc:
            # Never invent a name. If the id cannot be resolved, say so and let
            # the dialog show the raw id instead of a reassuring guess.
            problems.append("Could not resolve the Buffer channel: %s" % exc)

    will_send = len(pending) if slots is None else min(len(pending), slots["free"])
    return jsonify({
        "pending_count": len(pending),
        "slots": slots,
        # What the confirmation must actually say. Promising to schedule 15 when
        # Buffer will take 3 is how the wall of LimitReachedError read as a bug
        # in the calendar rather than a plan limit.
        "will_send": will_send,
        "will_hold": max(0, len(pending) - will_send),
        "channel_id": channel_id,
        "channel": channel,
        "platform": platform,
        "account": account,
        # The handle Buffer ACTUALLY reports for this channel, which is what
        # the identity guard will compare the configured slug against. None
        # when the channel could not be resolved - never a guess.
        "actual_handle": csv_pipeline.channel_handle(channel),
        "ready": not problems,
        "problems": problems,
        "previews": [csv_pipeline.row_preview(r, 80) for r in pending[:5]],
    })


def _refused(job_id, exc):
    """The one shape every scheduling refusal returns, logged the one way."""
    log_job(job_id, "REFUSED: %s" % exc)
    return {"scheduled": 0, "failed": 0, "held": 0, "results": [],
            "error": str(exc)}


def _production_gate(platform, resolved):
    """The production gate both scheduling paths apply before ANY Buffer call.

    Shared by the Schedule button's job and the post drain (job and check), so
    there is one copy. Redundant with the check inside schedule_pass on
    purpose: an unresolvable identity (refused even with
    allow_production=True) must never even reach a slot read - the gate runs
    before ANY Buffer call, not just before create_post (docs/ARCHITECTURE.md
    §9). A declared-production identity WITH allow_production=True (always
    true here: this is the dashboard, production doing its job) proceeds, so
    this only refuses the unresolvable-identity case.

    Raises pm.ProductionAccessRefused.
    """
    if channels.resolve(platform).identity_check == channels.BUFFER_HANDLE:
        pm.check_declared_production(
            resolved.get("identity_slug"),
            "schedule a Buffer post on %s" % platform,
            allow_production=True)


def _rows_still_schedulable(job_id, rows, state, platform):
    """``rows`` minus any that changed in ``state`` since they were read.

    Both callers read their rows from the state file before taking the
    publisher lock. A row whose entry is no longer PENDING or HELD, or no
    longer stores this row, is dropped; so is a row pinned to a key it no
    longer resolves to (it was re-dated, and its stale copy would hash to a
    new key). A row with no entry and no pin is kept, as before the lock."""
    keep = []
    for row in rows:
        key = csv_pipeline.effective_row_key(row, state, platform)
        entry = state.rows.get(key)
        pinned = row.get(csv_pipeline.PINNED_KEY)
        if pinned and pinned != key:
            continue
        if entry is not None and (
                entry.get("status") not in csv_pipeline.SCHEDULABLE_STATES
                or entry.get("row") != row):
            continue
        keep.append(row)
    if len(keep) != len(rows):
        log_job(job_id, "Skipped %d row(s) another publisher changed since "
                        "this job read them" % (len(rows) - len(keep)))
    return keep


def _gated_schedule_pass(job_id, rows, channel_id, state, profile_name,
                         platform, resolved, max_new, slot_limit):
    """schedule_pass with the resolved settings, as both scheduling paths call
    it. Returns ``(results, refusal)``; exactly one is None."""
    # The identity guard lives INSIDE schedule_pass (Phase 4a), so this route
    # is covered by the same check the CLI is - no second implementation, and
    # no way for a new caller to skip it. It raises rather than returning, so a
    # refusal cannot be mistaken for "scheduled nothing".
    #
    # allow_production=True: this IS the dashboard, which - like the
    # scheduler - is production doing its job (docs/ARCHITECTURE.md §9). A
    # bare CLI/module run does not pass this, and is refused by default.
    #
    # The channel's publisher lock (D-022 F6): the headless `topup` command
    # writes this same state file from another process, which
    # can_start_scheduling_task cannot see. Whoever holds the lock sends; the
    # other refuses. The state is re-read under the lock, and a row is sent
    # only if it is still schedulable and stored exactly as this job read it.
    # A row the other process scheduled, or re-dated (which changes the key a
    # stale copy hashes to), is dropped here and never sent twice.
    try:
        with publisher_lock.channel_lock(state.path,
                                         "dashboard job %s" % job_id):
            state.reload()
            rows = _rows_still_schedulable(job_id, rows, state, platform)
            return csv_pipeline.schedule_pass(
                rows, channel_id, state, profile_name=profile_name,
                max_new=max_new, slot_limit=slot_limit, platform=platform,
                identity_slug=resolved.get("identity_slug"),
                key=resolved.get("api_key"), allow_production=True), None
    except (csv_pipeline.IdentityRefused, pm.ProductionAccessRefused,
            publisher_lock.PublisherBusy) as exc:
        return None, _refused(job_id, exc)


def _scheduled_schedule_job(job_id, profile_name, channel_id,
                            platform=None):
    """Run the proven schedule pass. Nothing here is a reimplementation."""
    platform = platform or platforms.DEFAULT
    resolved = {}
    try:
        resolved = pm.resolve_scheduled(profile_name, platform)
    except pm.ScheduledConfigError as exc:
        return _refused(job_id, exc)

    state = csv_pipeline.PipelineState(profile_name=profile_name,
                                       platform=platform)
    rows = csv_pipeline.pending_rows(state)
    log_job(job_id, "Scheduling %d pending row(s) to channel %s"
            % (len(rows), channel_id))
    if not rows:
        return {"scheduled": 0, "failed": 0, "results": [],
                "note": "nothing pending"}

    try:
        _production_gate(platform, resolved)
    except pm.ProductionAccessRefused as exc:
        return _refused(job_id, exc)

    try:
        # max_age=0: this decides what actually gets sent, so it must not act
        # on a cached count.
        slots = buffer_client.scheduled_slots(channel_id, max_age=0,
                                              key=resolved.get("api_key"))
        log_job(job_id, "Buffer slots: %d of %d used, %d free"
                % (slots["used"], slots["limit"], slots["free"]))
        max_new = slots["free"]
        slot_limit = slots["limit"]
    except Exception as exc:
        # Without a slot count we still schedule, and a capacity error maps to
        # HELD anyway - we simply lose the ability to hold rows in advance.
        log_job(job_id, "Could not read Buffer's slot count (%s); "
                        "scheduling without a budget" % exc)
        max_new = None
        slot_limit = None

    results, refusal = _gated_schedule_pass(
        job_id, rows, channel_id, state, profile_name, platform, resolved,
        max_new, slot_limit)
    if refusal:
        return refusal
    scheduled =[r for r in results if r.get("status") == csv_pipeline.SCHEDULED]
    failed = [r for r in results if r.get("status") == csv_pipeline.FAILED]
    on_hold = [r for r in results if r.get("status") == csv_pipeline.HELD]
    for r in results:
        if r.get("status") == csv_pipeline.SCHEDULED:
            log_job(job_id, "scheduled %s due %s"
                    % (r.get("post_id"), r.get("due_at")))
        elif r.get("status") == csv_pipeline.HELD:
            log_job(job_id, "held: %s" % r.get("note"))
        else:
            log_job(job_id, "FAILED at %s: %s"
                    % (r.get("stage"), "; ".join(r.get("errors") or [])))
    if on_hold:
        log_job(job_id, "%d row(s) held - no Buffer slot free" % len(on_hold))
    return {
        "scheduled": len(scheduled),
        "failed": len(failed),
        "held": len(on_hold),
        "results": [{"key": r["key"], "status": r.get("status"),
                     "post_id": r.get("post_id"), "due_at": r.get("due_at"),
                     "stage": r.get("stage"), "errors": r.get("errors") or []}
                    for r in results],
    }


@app.route('/api/scheduled/<profile_name>/schedule', methods=['POST'])
def scheduled_schedule(profile_name):
    """POST - schedule every PENDING row through Buffer.

    task_type is "api": this uploads to R2 and calls Buffer, and never opens a
    browser, so it neither takes nor waits on the browser lock.

    Acts on PENDING rows ONLY. A row that already has a post is not in
    pending_rows, and schedule_pass refuses it again on its own - two
    independent guards against the one thing that must never happen.
    """
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    try:
        channel_id = _scheduled_channel_id(profile_name, platform)
    except pm.ScheduledConfigError as exc:
        return jsonify({"error": str(exc)}), 400
    if not channel_id:
        return jsonify({"error": "No Buffer channel configured for this "
                                 "profile. Set scheduled_posting."
                                 "buffer_channel_id first."}), 400

    if not can_start_scheduling_task(profile_name):
        return jsonify({"error": "A scheduling pass is already running for this "
                                 "profile (the post drain, or another Schedule "
                                 "click). Wait for it to finish - running two "
                                 "at once could post the same row twice."}), 409

    state = csv_pipeline.PipelineState(profile_name=profile_name,
                                       platform=platform)
    if not csv_pipeline.pending_rows(state):
        return jsonify({"ok": True, "job_id": None,
                        "note": "Nothing pending or held - nothing to schedule."})

    job_id = f"buffer_schedule_{profile_name}_{int(time.time())}"
    run_job(job_id, _scheduled_schedule_job, profile_name, channel_id, platform,
            profile=profile_name, task_type="api", category="buffer_schedule")
    return jsonify({"ok": True, "job_id": job_id})


@app.route('/api/scheduled/<profile_name>/rows/<key>', methods=['DELETE'])
def scheduled_delete_row(profile_name, key):
    """DELETE - remove a row from OUR queue.

    This deletes a RECORD, not a post. A row with a post_id refers to something
    that already exists on Buffer, and possibly on LinkedIn, and nothing here
    can take that back.

    Deleting such a row is allowed - an operator may legitimately want the
    record gone - but only with ``?confirm_live=1``, so it cannot happen from a
    single click by someone who thinks it unschedules the post. The response
    says exactly what was and was not affected.
    """
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    state = csv_pipeline.PipelineState(profile_name=profile_name,
                                       platform=platform)
    entry = state.get(key)
    if key not in state.rows:
        return jsonify({"error": "No such row in the queue"}), 404

    has_post = bool(entry.get("post_id"))
    confirmed = request.args.get("confirm_live") in ("1", "true", "yes")
    if has_post and not confirmed:
        return jsonify({
            "error": "This row has a live Buffer post (%s). Removing it here "
                     "deletes only our record - the post stays scheduled or "
                     "published. Re-send with confirm_live=1 to remove the "
                     "record anyway." % entry.get("post_id"),
            "has_post": True,
            "post_id": entry.get("post_id"),
            "permalink": entry.get("permalink"),
        }), 409

    removed = csv_pipeline.delete_row(state, key)
    return jsonify({
        "ok": True,
        "removed": key,
        "had_post": has_post,
        "post_id": removed.get("post_id") if removed else None,
        "note": ("Our record is gone. The Buffer post still exists - this did "
                 "not unschedule or unpublish anything."
                 if has_post else "Removed from the queue."),
    })


@app.route('/api/scheduled/<profile_name>/rows/delete', methods=['POST'])
def scheduled_delete_rows_batch(profile_name):
    """POST - remove many rows from OUR queue in one call.

    Loops csv_pipeline.delete_row per key via csv_pipeline.delete_rows; no
    deletion logic is reimplemented here (Dispatch 27).

    The single-row confirm_live rule carries over to the WHOLE batch: if any
    selected row has a live post and confirm_live is not set, nothing in the
    batch is deleted - not even the harmless rows alongside it. That is what
    keeps a bulk click from quietly taking out a live post's record because
    it was hiding in a long selection nobody individually confirmed.

    Past that gate, a failure on one key does not stop the rest: the response
    always carries both the selected count and the deleted count, plus a
    per-key result, so a partial batch is reported as partial rather than
    silently short or falsely claimed complete.
    """
    try:
        platform = _req_platform()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    body = request.get_json(silent=True) or {}
    keys = body.get("keys")
    if not isinstance(keys, list) or not keys:
        return jsonify({"error": "keys must be a non-empty list of row keys"}), 400
    if not all(isinstance(k, str) and k for k in keys):
        return jsonify({"error": "every key must be a non-empty string"}), 400

    # Whitelisted, not bare truthiness: this flag is what stands between a
    # bulk click and a live post's record. Python truthiness would read a
    # JSON string like "false" or "no" as True (non-empty string), silently
    # defeating the one guard this whole endpoint exists to enforce. Mirrors
    # the single-row DELETE route's own whitelist, extended to accept a real
    # JSON boolean from the body as well as the string forms.
    raw_confirm = body.get("confirm_live")
    confirmed = (raw_confirm is True or
                str(raw_confirm).strip().lower() in ("1", "true", "yes") or
                request.args.get("confirm_live") in ("1", "true", "yes"))

    state = csv_pipeline.PipelineState(profile_name=profile_name,
                                       platform=platform)
    results, live_without_confirm = csv_pipeline.delete_rows(
        state, keys, confirm_live=confirmed)

    if live_without_confirm:
        selected = len(set(keys))
        return jsonify({
            "error": "%d of %d selected row(s) have a live Buffer post. "
                     "Nothing was deleted - this only ever removes OUR "
                     "record, and the live post(s) stay scheduled or "
                     "published either way. Re-send with confirm_live=true "
                     "to remove all selected records, the live ones "
                     "included." % (len(live_without_confirm), selected),
            "live_count": len(live_without_confirm),
            "live_rows": live_without_confirm,
            "selected_count": selected,
            "deleted_count": 0,
            "results": [],
        }), 409

    deleted = [r for r in results if r["status"] == "deleted"]
    return jsonify({
        "ok": len(deleted) == len(results),
        "selected_count": len(results),
        "deleted_count": len(deleted),
        "results": results,
    })


# ─── Scheduler ────────────────────────────────────────────────────────────────
# The scheduler runs its own actions through run_job / the browser lock, exactly
# like a manual click. These executor callbacks are the only coupling; the engine
# itself (scheduler.py) has no Flask imports.

def _sched_submit_post_job(profile_name, comments_file, count):
    """Start a scheduled posting job unless the browser lock is held."""
    if not can_start_browser_task(profile_name):
        logger.info("Scheduler: browser busy for %s, post job not submitted", profile_name)
        return None
    job_id = f"sched_post_{profile_name}_{int(time.time())}"
    run_job(job_id, _post_comments_job, profile_name, comments_file, count,
            profile=profile_name, task_type="browser", category="scheduled_post")
    return job_id


def _sched_submit_scrape_job(profile_name, max_posts, min_quality):
    """Start a scheduled scrape job unless the browser lock is held.

    This is the INDEPENDENT scrape job type (Audit 36: runs unattended under
    the plain master+job enabled flags, with no auto_mode involved) - it
    feeds no circuit breaker. The auto_cycle job's own scrape stage is a
    separate code path (``_auto_cycle_job``'s ``run_scrape`` closure) whose
    outcome is scored by ``scheduler.report_cycle_outcome`` instead.
    """
    if not can_start_browser_task(profile_name):
        logger.info("Scheduler: browser busy for %s, scrape job not submitted", profile_name)
        return None
    job_id = f"sched_scrape_{profile_name}_{int(time.time())}"

    run_job(job_id, _scrape_job, profile_name, max_posts, min_quality,
            profile=profile_name, task_type="browser", category="scheduled_scrape")
    return job_id


def _sched_submit_cycle_job(profile_name, job_cfg):
    """Start the scheduled auto_cycle job unless the browser lock is held.

    One job, one browser-lock hold, for scrape -> generate -> post in order
    (see ``_auto_cycle_job`` / ``scheduler.run_auto_cycle``) - ``task_type``
    is ``"browser"`` for the whole thing even though the generate stage in
    the middle is API-only, because the lock is this one job entry's status,
    not a literal webdriver handle (.dev/DECISIONS.md). ``on_complete`` feeds
    the outcome back to the circuit breaker (scheduler.report_cycle_outcome)
    once the whole sequence actually finishes - this function itself returns
    long before that, same as every other scheduled submit here.
    """
    if not can_start_browser_task(profile_name):
        logger.info("Scheduler: browser busy for %s, auto_cycle job not submitted", profile_name)
        return None
    job_id = f"sched_cycle_{profile_name}_{int(time.time())}"

    def _report(job):
        if job.get("status") != "completed":
            scheduler_engine.report_cycle_outcome(
                profile_name, False, "cycle", job.get("error") or "job crashed")
            return
        result = job.get("result") or {}
        scheduler_engine.report_cycle_outcome(
            profile_name, result.get("ok", False),
            result.get("failed_stage"), result.get("note"))

    run_job(job_id, _auto_cycle_job, profile_name, job_cfg,
            profile=profile_name, task_type="browser", category="scheduled_auto_cycle",
            on_complete=_report)
    return job_id


def _connector_job(job_id, profile_name, pages):
    """Background job: a scheduled auto-connector run.

    A scheduled run never has an operator-supplied URL, so it always goes
    through the search-URL rotation. If the profile has no ``search_urls``
    configured, that is reported as a job failure (not a silent no-op) —
    the scheduler already confirmed the daily/weekly cap has room, so a
    missing URL list is a real configuration gap worth surfacing.
    """
    from .auto_connector import resolve_search_url
    log_job(job_id, f"Starting scheduled auto-connector for {profile_name}...")
    search_url = resolve_search_url(profile_name)

    cmd = [
        sys.executable, "-m", "linkedin_automation.auto_connector",
        search_url,
        "--pages", str(pages),
        "--profile", profile_name,
        "--allow-production",
    ]

    def _register(proc):
        jobs[job_id]["process"] = proc
        jobs[job_id]["profile"] = profile_name

    returncode, _ = run_subprocess(job_id, cmd, on_start=_register)

    if returncode == pm.EXIT_LOGIN_REQUIRED:
        raise pm.LoginRequiredError(
            f"Login required. Run: python tools/login_check.py --profile {profile_name}"
        )
    if returncode != 0:
        raise RuntimeError(f"Auto-connector exited with code {returncode}")

    log_job(job_id, "Connector finished")
    return {"completed": True}


def _sched_submit_connector_job(profile_name, pages):
    """Start a scheduled connector job unless the browser lock is held."""
    if not can_start_browser_task(profile_name):
        logger.info("Scheduler: browser busy for %s, connector job not submitted", profile_name)
        return None
    job_id = f"sched_connect_{profile_name}_{int(time.time())}"
    run_job(job_id, _connector_job, profile_name, pages,
            profile=profile_name, task_type="browser", category="scheduled_connector")
    return job_id


scheduler_engine = scheduler_mod.Scheduler(
    submit_post_job=_sched_submit_post_job,
    submit_scrape_job=_sched_submit_scrape_job,
    submit_cycle_job=_sched_submit_cycle_job,
    submit_connector_job=_sched_submit_connector_job,
    browser_available=can_start_browser_task,
    list_profiles=lambda: list(pm.list_profiles().get("profiles", {}).keys()),
    # Today's schedule and run history survive a restart (S1).
    state_path_fn=lambda p: os.path.join(pm.get_data_dir(p), "scheduler_state.json"),
)


# --- Post drain feeder -------------------------------------------------------
#
# The second background feeder. Where the scheduler above drives the BROWSER to
# post comments, this one only talks to Buffer's API to push HELD posts into
# slots that have freed up. Separate engine, separate switch, separate status -
# the two must never be mistaken for each other in the UI.

def _drain_feed_job(job_id, profile_name, channel_id, free, platform=None):
    """Feed up to ``free`` HELD rows of one platform into Buffer.

    The Schedule button's steps, for HELD rows instead of PENDING ones: the
    same resolution, the same production gate, the same schedule_pass call
    with that platform's identity and key. Refuses exactly where that job does.
    """
    platform = platform or platforms.DEFAULT
    try:
        resolved = pm.resolve_scheduled(profile_name, platform)
    except pm.ScheduledConfigError as exc:
        return _refused(job_id, exc)
    state = csv_pipeline.PipelineState(profile_name=profile_name,
                                       platform=platform)
    rows = csv_pipeline.held_rows(state)
    if not rows:
        return {"scheduled": 0, "held": 0, "failed": 0, "results": [],
                "note": "nothing held"}

    log_job(job_id, "Drain %s: %d held row(s), %d slot(s) free"
            % (platform, len(rows), free))
    try:
        _production_gate(platform, resolved)
    except pm.ProductionAccessRefused as exc:
        return _refused(job_id, exc)
    slot_limit = None
    try:
        slots = buffer_client.scheduled_slots(channel_id, max_age=0,
                                              key=resolved.get("api_key"))
        # Re-read rather than trusting the count the tick passed in: minutes may
        # have passed, and over-sending is what HELD exists to prevent.
        free = slots["free"]
        slot_limit = slots["limit"]
        log_job(job_id, "Buffer slots now: %d of %d used, %d free"
                % (slots["used"], slots["limit"], free))
    except Exception as exc:
        log_job(job_id, "Could not re-read Buffer's slot count (%s); "
                        "using the count from the check" % exc)

    if free <= 0:
        return {"scheduled": 0, "held": len(rows), "failed": 0, "results": [],
                "note": "no slot free by the time the feed ran"}

    results, refusal = _gated_schedule_pass(
        job_id, rows, channel_id, state, profile_name, platform, resolved,
        free, slot_limit)
    if refusal:
        return refusal
    scheduled = [r for r in results if r.get("status") == csv_pipeline.SCHEDULED]
    failed = [r for r in results if r.get("status") == csv_pipeline.FAILED]
    on_hold = [r for r in results if r.get("status") == csv_pipeline.HELD]
    for r in scheduled:
        log_job(job_id, "drained %s -> scheduled %s due %s"
                % (r["key"], r.get("post_id"), r.get("due_at")))
    for r in failed:
        log_job(job_id, "FAILED at %s: %s"
                % (r.get("stage"), "; ".join(r.get("errors") or [])))
    log_job(job_id, "Drain %s done: %d fed, %d still held, %d failed"
            % (platform, len(scheduled), len(on_hold), len(failed)))
    return {
        "scheduled": len(scheduled), "held": len(on_hold),
        "failed": len(failed),
        "results": [{"key": r["key"], "status": r.get("status"),
                     "post_id": r.get("post_id"), "due_at": r.get("due_at"),
                     "errors": r.get("errors") or []} for r in results],
    }


def _drain_feed_profile_job(job_id, profile_name, feeds):
    """One drain job for every channel of a profile that had room.

    One job, not one per channel: the busy check is per profile, so a second
    job would be turned away by the first and that channel would wait a whole
    interval. Channels run one after another; each re-reads its slot count, so
    two channels sharing one Buffer organisation never over-send. One channel
    failing does not stop the next.
    """
    totals = {"scheduled": 0, "held": 0, "failed": 0, "results": [],
              "platforms": {}}
    for feed in feeds:
        platform = feed["platform"]
        try:
            out = _drain_feed_job(job_id, profile_name, feed["channel_id"],
                                  feed["free"], platform=platform)
        except Exception as exc:
            logger.exception("PostDrain: %s feed for %s failed",
                             platform, profile_name)
            log_job(job_id, "Drain %s FAILED: %s" % (platform, exc))
            out = {"scheduled": 0, "held": 0, "failed": 0, "results": [],
                   "error": str(exc)}
        totals["platforms"][platform] = out
        for field in ("scheduled", "held", "failed"):
            totals[field] += out.get(field) or 0
        totals["results"].extend(dict(r, platform=platform)
                                 for r in out.get("results") or [])
    return totals


def _drain_submit_feed(profile_name, feeds):
    """Start one drain feed for ``feeds`` unless a schedule pass is running."""
    if not can_start_scheduling_task(profile_name):
        logger.info("PostDrain: a schedule pass is already running for %s, "
                    "feed not submitted", profile_name)
        return None
    job_id = f"post_drain_{profile_name}_{int(time.time())}"
    run_job(job_id, _drain_feed_profile_job, profile_name, list(feeds),
            profile=profile_name, task_type="api",
            category=post_drain_mod.JOB_CATEGORY)
    return job_id


def _drain_held_rows(profile_name, platform=None):
    """HELD source rows for one (profile, platform), earliest first."""
    return csv_pipeline.held_rows(
        csv_pipeline.PipelineState(profile_name=profile_name,
                                   platform=platform or platforms.DEFAULT))


def _drain_gate(profile_name, platform):
    """The drain check's gate, before its slot read: resolve the platform's
    settings and apply the Schedule button's production gate. Returns the
    platform's Buffer key; raises to refuse."""
    resolved = pm.resolve_scheduled(profile_name, platform)
    _production_gate(platform, resolved)
    return resolved.get("api_key")


drain_engine = post_drain_mod.PostDrain(
    channel_fn=_scheduled_channel_id,
    held_fn=_drain_held_rows,
    gate_fn=_drain_gate,
    slots_fn=buffer_client.scheduled_slots,
    submit_feed=_drain_submit_feed,
    scheduling_available=can_start_scheduling_task,
    list_profiles=lambda: list(pm.list_profiles().get("profiles", {}).keys()),
)


def _any_drain_channel(profile_name):
    """Does any declared channel of this profile have a Buffer channel id?

    The drain covers every channel, so a profile that only posts to X can
    switch it on. A platform with no settings simply does not count.
    """
    for platform in channels.REGISTRY:
        try:
            if _scheduled_channel_id(profile_name, platform):
                return True
        except pm.ScheduledConfigError:
            continue
    return False


@app.route('/api/drain/<profile_name>/status', methods=['GET'])
def drain_status(profile_name):
    """GET - post-drain state: on/off, interval, held count, last check/feed.

    ``?slots=1`` adds a live Buffer slot read (one round trip); the polling
    status line omits it.
    """
    want_slots = request.args.get("slots") in ("1", "true", "yes")
    return jsonify(drain_engine.status(profile_name, include_slots=want_slots))


@app.route('/api/drain/<profile_name>/toggle', methods=['POST'])
def drain_toggle(profile_name):
    """POST - turn the post drain on or off. Body: ``{"enabled": bool}``."""
    body = request.json or {}
    enabled = body.get("enabled")
    if enabled is None:
        return jsonify({"error": "enabled (bool) is required"}), 400
    if enabled and not _any_drain_channel(profile_name):
        # Switching on a feeder that cannot possibly feed anything would show a
        # green light and do nothing at all.
        return jsonify({"error": "No Buffer channel configured for this "
                                 "profile. Set scheduled_posting."
                                 "buffer_channel_id before enabling the "
                                 "drain."}), 400
    drain = drain_engine.toggle(profile_name, bool(enabled))
    return jsonify({"ok": True, "drain": drain})


@app.route('/api/drain/<profile_name>/config', methods=['POST'])
def drain_config_route(profile_name):
    """POST - deep-merge a partial drain config (``interval_minutes``)."""
    body = request.json
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    drain = drain_engine.update_config(profile_name, body)
    return jsonify({"ok": True, "drain": drain})


@app.route('/api/drain/<profile_name>/run-now', methods=['POST'])
def drain_run_now(profile_name):
    """POST - run one drain check immediately, ignoring the interval."""
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    result = drain_engine.run_now(profile_name)
    return jsonify({"ok": True, "result": result})


# --- First-comment drain (places first comments on our own published rows,
# including a row retried after a prior COMMENT_FAILED) -----------------------
#
# A THIRD background feeder, and the odd one out: post_drain and the scheduler
# above both call Buffer only or route through run_job's existing categories.
# This one drives a REAL BROWSER (first_comment.py -> comment_poster.py), so
# it is gated by can_start_browser_task - the SAME lock the comment poster and
# the scheduler's post job use - never can_start_scheduling_task, which guards
# a completely different collision (two schedule_pass calls, not two browser
# sessions).

def _first_comment_drain_job(job_id, profile_name):
    """Run the first-comment CLI as a subprocess - mirrors _post_comments_job
    and _scrape_job: a browser-driving action gets its own process, never an
    in-process call from the Flask thread.
    """
    try:
        resolved = pm.resolve_scheduled(profile_name, platforms.DEFAULT)
    except pm.ScheduledConfigError as exc:
        log_job(job_id, "REFUSED: %s" % exc)
        raise RuntimeError(str(exc))

    expect_identity = resolved.get("identity_slug")
    if not expect_identity:
        msg = ("no identity_slug configured for profile %r - refusing to run "
              "the first-comment pass" % profile_name)
        log_job(job_id, "REFUSED: %s" % msg)
        raise RuntimeError(msg)

    log_job(job_id, "Running the first-comment pass for %s" % profile_name)
    cmd = [
        sys.executable, "-m", "tools.run_scheduled_posts", "comment",
        "--profile", profile_name,
        "--expect-identity", expect_identity,
        # See _scrape_job: the dashboard is always an authorized caller.
        "--allow-production",
    ]
    returncode, _ = run_subprocess(job_id, cmd)

    if returncode == pm.EXIT_LOGIN_REQUIRED:
        raise pm.LoginRequiredError(
            "Login required. Run: python tools/login_check.py --profile %s"
            % profile_name)
    # 1 means some row went COMMENT_FAILED - csv_pipeline.comment_pass already
    # recorded that on the row and moved on (the soft-failure contract this
    # drain exists to preserve). Only an exit code OUTSIDE {0, 1} - a refusal
    # (identity/production guard) or a crash - is a job failure.
    if returncode not in (0, 1):
        raise RuntimeError("comment pass exited with code %d" % returncode)

    log_job(job_id, "Finished the first-comment pass")
    return {"returncode": returncode}


def _first_comment_drain_submit(profile_name):
    """Start the first-comment pass unless the browser lock is held."""
    if not can_start_browser_task(profile_name):
        logger.info("FirstCommentDrain: browser busy for %s, pass not submitted",
                    profile_name)
        return None
    job_id = f"first_comment_drain_{profile_name}_{int(time.time())}"
    run_job(job_id, _first_comment_drain_job, profile_name,
            profile=profile_name, task_type="browser",
            category=first_comment_drain_mod.JOB_CATEGORY)
    return job_id


def _first_comment_drain_state_fn(profile_name):
    return csv_pipeline.PipelineState(profile_name=profile_name)


def _first_comment_drain_ledger_fn(profile_name):
    return fc.FirstCommentLedger(profile_name=profile_name)


first_comment_drain_engine = first_comment_drain_mod.FirstCommentDrain(
    state_fn=_first_comment_drain_state_fn,
    ledger_fn=_first_comment_drain_ledger_fn,
    browser_available=can_start_browser_task,
    submit_comment_pass=_first_comment_drain_submit,
    list_profiles=lambda: list(pm.list_profiles().get("profiles", {}).keys()),
)


@app.route('/api/first-comment-drain/<profile_name>/status', methods=['GET'])
def first_comment_drain_status(profile_name):
    """GET - first-comment-drain state: on/off, interval/delay/jitter, how
    many rows (PUBLISHED or retrying after COMMENT_FAILED) are waiting on
    their first comment, last/next check."""
    return jsonify(first_comment_drain_engine.status(profile_name))


@app.route('/api/first-comment-drain/<profile_name>/toggle', methods=['POST'])
def first_comment_drain_toggle(profile_name):
    """POST - turn the first-comment drain on or off. Body: ``{"enabled": bool}``."""
    body = request.json or {}
    enabled = body.get("enabled")
    if enabled is None:
        return jsonify({"error": "enabled (bool) is required"}), 400
    if enabled:
        # Switching on a feeder that cannot possibly run would show a green
        # light and do nothing at all - same guard the post drain's toggle
        # applies for its own Buffer channel requirement.
        try:
            resolved = pm.resolve_scheduled(profile_name, platforms.DEFAULT)
        except pm.ScheduledConfigError as exc:
            return jsonify({"error": str(exc)}), 400
        if not resolved.get("identity_slug"):
            return jsonify({"error": "No identity_slug configured for this "
                                     "profile. Set scheduled_posting."
                                     "identity_slug before enabling the "
                                     "first-comment drain."}), 400
    drain = first_comment_drain_engine.toggle(profile_name, bool(enabled))
    return jsonify({"ok": True, "drain": drain})


@app.route('/api/first-comment-drain/<profile_name>/config', methods=['POST'])
def first_comment_drain_config_route(profile_name):
    """POST - deep-merge a partial config (interval/delay/jitter minutes)."""
    body = request.json
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    drain = first_comment_drain_engine.update_config(profile_name, body)
    return jsonify({"ok": True, "drain": drain})


@app.route('/api/first-comment-drain/<profile_name>/run-now', methods=['POST'])
def first_comment_drain_run_now(profile_name):
    """POST - run one first-comment-drain check immediately, ignoring the
    interval (the delay still applies - this does not bypass it)."""
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    result = first_comment_drain_engine.run_now(profile_name)
    return jsonify({"ok": True, "result": result})


@app.route('/api/scheduler/<profile_name>/status', methods=['GET'])
def scheduler_status(profile_name):
    """GET — scheduler state: master flag, per-job windows with today's rolled
    fire times + skip flags, count ranges, and recent scheduled runs."""
    return jsonify(scheduler_engine.status(profile_name))


@app.route('/api/scheduler/<profile_name>/toggle', methods=['POST'])
def scheduler_toggle(profile_name):
    """POST — enable/disable the master switch, auto_mode, or a specific job.

    Body: ``{"job": "master"|"auto_mode"|"post_comments"|"scrape"|"auto_cycle"
    |"connector", "enabled": bool}``. Turning ``auto_mode`` on is the single
    toggle that enables the one-job scrape->generate->post cycle in one write
    (see ``scheduler.Scheduler.toggle``) — it never touches ``connector``,
    which is an unrelated feature sharing the same toggle endpoint.
    """
    body = request.json or {}
    target = body.get("job", "master")
    enabled = body.get("enabled")
    if enabled is None:
        return jsonify({"error": "enabled (bool) is required"}), 400
    if target not in ("master", "auto_mode") + scheduler_mod.JOB_TYPES:
        return jsonify({"error": f"unknown job target '{target}'"}), 400
    sched = scheduler_engine.toggle(profile_name, target, bool(enabled))
    return jsonify({"ok": True, "scheduler": sched})


@app.route('/api/scheduler/<profile_name>/config', methods=['POST'])
def scheduler_config(profile_name):
    """POST — deep-merge a partial scheduler config (windows/counts/skip_chance)."""
    body = request.json
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    sched = scheduler_engine.update_config(profile_name, body)
    return jsonify({"ok": True, "scheduler": sched})


@app.route('/api/scheduler/<profile_name>/run-now', methods=['POST'])
def scheduler_run_now(profile_name):
    """POST — fire a job immediately for testing, ignoring window/skip/min-gap.

    Body: ``{"job": "post_comments"|"scrape"|"auto_cycle"|"connector"}``.
    Bypasses the auto_mode gate on purpose, same as it already bypasses each
    job's own ``enabled`` flag - this is an explicit manual action, not the
    unattended tick loop auto_mode polices. It does NOT bypass the
    per-profile master switch.
    """
    refused = _automations_refusal(profile_name)
    if refused:
        return refused
    body = request.json or {}
    job = body.get("job")
    if job not in scheduler_mod.JOB_TYPES:
        return jsonify({"error": "job must be post_comments, scrape, auto_cycle, or connector"}), 400
    result = scheduler_engine.run_now(profile_name, job)
    return jsonify({"ok": True, "result": result})


@app.route('/api/scheduler/<profile_name>/connector/status', methods=['GET'])
def scheduler_connector_status(profile_name):
    """GET — the connector scheduler's search-URL rotation and cap stats.

    Separate from the generic ``/connector/stats`` endpoint (which the manual
    Auto-Connector panel uses and which does not read a profile's configured
    caps at all): this one builds :class:`ConnectionTracker` with the
    profile's actual ``connector.max_daily_requests`` / ``connector.weekly_limit``
    config, the same way ``Scheduler._fire_connector`` does, so the numbers
    shown here are never a separate calculation from what governs a real run.
    """
    from .auto_connector import ConnectionTracker
    conn = pm.get_profile_config(profile_name).get("connector", {}) or {}
    urls = conn.get("search_urls") or []
    daily_limit = conn.get("max_daily_requests", ConnectionTracker.DEFAULT_DAILY_LIMIT)
    weekly_limit = conn.get("weekly_limit", ConnectionTracker.DEFAULT_WEEKLY_LIMIT)
    tracker = ConnectionTracker(profile_name, weekly_limit=weekly_limit, daily_limit=daily_limit)
    stats = tracker.get_stats()
    return jsonify({
        "search_urls": urls,
        "next_url": tracker.peek_next_search_url(urls),
        "sent_today": stats["today"],
        "sent_this_week": stats["this_week"],
        "daily_limit": stats["daily_limit"],
        "weekly_limit": stats["weekly_limit"],
        "remaining": stats["remaining"],
        "at_cap": stats["remaining"] <= 0,
    })


@app.route('/api/scheduler/<profile_name>/connector/urls', methods=['POST'])
def scheduler_connector_urls(profile_name):
    """POST — replace the connector's ``search_urls`` rotation list.

    Body: ``{"search_urls": [url, ...]}``. The client sends the full desired
    list; add/remove/reorder are all expressed as "here is the new list", one
    write, same shape as ``schedSaveConfig`` already uses for job windows.
    Blank entries are dropped; order and duplicates are otherwise kept as
    given. This writes the profile's top-level ``connector`` section, not the
    ``scheduler`` section — ``search_urls`` is read by the same
    ``resolve_search_url``/manual-run path the scheduler's connector job
    shares, not a scheduler-only setting.
    """
    body = request.json or {}
    urls = body.get("search_urls")
    if not isinstance(urls, list) or not all(isinstance(u, str) for u in urls):
        return jsonify({"error": "search_urls must be a list of strings"}), 400
    cleaned = [u.strip() for u in urls if u.strip()]
    # read_stored_config, not get_profile_config, is the correct base for a
    # partial update - get_profile_config deep-merges the default template
    # in, and writing that back would bake every default key (persona,
    # keywords, behaviour, ...) into this profile's file (see
    # update_profile_config_route above, same lesson).
    stored = pm.read_stored_config(profile_name)
    merged = pm._deep_merge(stored, {"connector": {"search_urls": cleaned}})
    pm.save_profile_config(profile_name, merged)
    return jsonify({"ok": True, "search_urls": cleaned})


# ─── Serve Frontend ──────────────────────────────────────────────────────────

def _page_channels():
    """The scheduled-posting panel's channel list, from the registry, in
    registry order. The page renders its platform pills and labels from this,
    so a declared channel appears with no change to the template."""
    return [{"id": c.id, "label": c.label, "config_layout": c.config_layout,
             "extra_columns": [e.name for e in c.extra_columns]}
            for c in channels.REGISTRY.values()]


@app.route('/')
def index():
    """GET / — serve the single-page dashboard UI."""
    return render_template('dashboard.html', channels=_page_channels())


# ─── Main ─────────────────────────────────────────────────────────────────────

def _should_start_engines(use_reloader: bool, environ) -> bool:
    """Should this process start the background engines?

    With the reloader on, werkzeug runs this module twice: a parent that only
    watches files and restarts, and a serving child with
    ``WERKZEUG_RUN_MAIN=true``. Only the child may start engines. The old
    guard, ``not app.debug or ...``, was always true in the parent, because
    ``app.debug`` is only set inside ``app.run``: the parent ran a second
    scheduler and second drains (DEC-016).
    """
    return (not use_reloader) or environ.get("WERKZEUG_RUN_MAIN") == "true"


def main():
    """Start the dashboard: engines in the serving process only, then Flask."""
    pm.auto_migrate_from_env()
    print("\n" + "=" * 50)
    print("  LinkedIn Automation Dashboard")
    print("  http://localhost:6500")
    print("=" * 50 + "\n")
    use_reloader = True
    if _should_start_engines(use_reloader, os.environ):
        scheduler_engine.start()
        drain_engine.start()
        first_comment_drain_engine.start()
        logger.info("Background engines started in process %s", os.getpid())
    app.run(debug=True, port=6500, use_reloader=use_reloader)


if __name__ == '__main__':
    main()