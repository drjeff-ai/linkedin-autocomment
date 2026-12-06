"""R6 (D-039): YouTube Shorts publishing in the dashboard.

Three things are proved here:

* ``video_suffix`` may be a list, tried in order, and a string config is unchanged.
* ``GET /api/youtube/<profile>/publishing`` reads local files only and agrees
  with intake, because it runs intake as a dry run.
* The two actions call the same ``intake`` and ``schedule`` the CLI does, and
  nothing uploads without ``confirm``, while another run holds the lock, or
  from a profile with no YouTube channel.

Google is the ``FakeApi`` of ``test_youtube_channel``; any socket connect fails
the test.
"""
# ruff: noqa: F811
import json
import os
import re
import socket
import sys
from datetime import timedelta

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import dashboard  # noqa: E402
from linkedin_automation import publisher_lock  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402
from test_youtube_channel import (  # noqa: E402,F401
    NOW, PROFILE, FakeApi, env, give_token, mark_moved, overlay, state, tree,
    without_locks)

TEMPLATE = os.path.join(REPO_ROOT, "linkedin_automation", "templates", "dashboard.html")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class NoGoogle:
    """Fails the test on any call at all. ``TOKEN_FIELDS`` is data the local
    token check reads, not a call."""

    TOKEN_FIELDS = yt.youtube_api.TOKEN_FIELDS

    def __getattr__(self, name):
        raise AssertionError("youtube_api.%s was used" % name)


@pytest.fixture
def client(env, monkeypatch):
    """The dashboard client with the YouTube commands pinned at NOW."""
    dashboard.app.config["TESTING"] = True
    real = {n: getattr(yt, n) for n in ("intake", "schedule", "publishing_view")}

    def pinned(name):
        def run(profile, *a, **k):
            k.setdefault("now", NOW)
            return real[name](profile, *a, **k)
        return run
    for name in real:
        monkeypatch.setattr(yt, name, pinned(name))
    c = dashboard.app.test_client()
    c.env = env
    return c


class Api(FakeApi):
    TOKEN_FIELDS = yt.youtube_api.TOKEN_FIELDS


def url(path=""):
    return "/api/youtube/%s/publishing%s" % (PROFILE, path)


def ready(env):
    assert yt.intake(PROFILE, now=NOW, out=env["out"])[0] == 0
    give_token(env)
    mark_moved(env)


def scheduled_env(env, monkeypatch, n=None):
    """Intake done, then ``schedule`` uploaded as many as the quota allows."""
    ready(env)
    api = Api()
    monkeypatch.setattr(yt, "youtube_api", api)
    code, s = yt.schedule(PROFILE, max_uploads=n, now=NOW, api=api, out=env["out"])
    assert code in (0, 1)           # 1: the daily quota stopped the last two
    return api, s


def touch_mp4(folder, name):
    with open(os.path.join(folder, name), "wb") as f:
        f.write(b"\x00")


# ── 1. several suffixes ─────────────────────────────────────────────────────

def test_a_string_suffix_config_loads_unchanged(env):
    assert yt.youtube_config(PROFILE).video_suffix == "-vertical.mp4"
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["video_suffix"] = "-vertical-post.mp4"
    assert yt.youtube_config(PROFILE).video_suffix == "-vertical-post.mp4"


def test_a_list_suffix_config_loads_in_order(env):
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["video_suffix"] = [
        "-vertical-post.mp4", "-vertical.mp4"]
    assert yt.youtube_config(PROFILE).video_suffix == ("-vertical-post.mp4", "-vertical.mp4")


@pytest.mark.parametrize("bad", [[], ["-vertical.mp4", "-x"], [7], ["-vertical.mp4", ""]])
def test_a_bad_list_is_refused(env, bad):
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["video_suffix"] = bad
    with pytest.raises(yt.YouTubeRefused, match="video_suffix must end in .mp4"):
        yt.youtube_config(PROFILE)


def test_the_first_suffix_in_list_order_wins(tmp_path):
    folder = str(tmp_path / "C-001-x")
    os.makedirs(folder)
    touch_mp4(folder, "a-vertical.mp4")
    touch_mp4(folder, "a-vertical-post.mp4")   # a folder holding both
    both = ["-vertical-post.mp4", "-vertical.mp4"]
    assert yt.find_vertical_mp4(folder, both)[0].endswith("a-vertical-post.mp4")
    assert yt.find_vertical_mp4(folder, both[::-1])[0].endswith("a-vertical.mp4")


def test_a_later_suffix_is_used_when_the_first_has_no_file(tmp_path):
    folder = str(tmp_path / "C-001-x")
    os.makedirs(folder)
    touch_mp4(folder, "a-vertical.mp4")
    path, reason = yt.find_vertical_mp4(folder, ("-vertical-post.mp4", "-vertical.mp4"))
    assert path.endswith("a-vertical.mp4") and reason is None
    # and the single-string form still says what it always said
    assert yt.find_vertical_mp4(folder, "-vertical-post.mp4") == (
        None, "no -vertical-post.mp4")


def test_no_match_names_every_suffix_and_ambiguity_does_not_fall_through(tmp_path):
    folder = str(tmp_path / "C-001-x")
    os.makedirs(folder)
    assert yt.find_vertical_mp4(folder, ["-a.mp4", "-b.mp4"]) == (None, "no -a.mp4 or -b.mp4")
    touch_mp4(folder, "one-a.mp4")
    touch_mp4(folder, "two-a.mp4")
    touch_mp4(folder, "one-b.mp4")
    path, reason = yt.find_vertical_mp4(folder, ["-a.mp4", "-b.mp4"])
    assert path is None and reason == "2 -a.mp4 files, expected one"


def test_intake_reads_a_list_suffix_end_to_end(env):
    root = env["content_root"]
    folder = os.path.join(root, "C-006-borrow-the-wheels")
    os.remove(os.path.join(folder, "C-006-borrow-the-wheels-vertical.mp4"))
    touch_mp4(folder, "C-006-borrow-the-wheels-vertical-post.mp4")
    code, s = yt.intake(PROFILE, dry_run=True, now=NOW, out=env["out"])
    assert ("C-006-borrow-the-wheels", "no -vertical.mp4") in s["skipped"]
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["video_suffix"] = [
        "-vertical-post.mp4", "-vertical.mp4"]
    code, s = yt.intake(PROFILE, dry_run=True, now=NOW, out=env["out"])
    assert s["skipped"] == [] and "C-006-borrow-the-wheels" in s["new"]


# ── 2. the read-only view ───────────────────────────────────────────────────

def test_view_counts_runway_and_quota(env, monkeypatch):
    _api, s = scheduled_env(env, monkeypatch)
    view = yt.publishing_view(PROFILE, now=NOW)
    n_up = len(s["uploaded"])
    assert 0 < n_up < len(state(env)["items"])        # the quota stopped it
    assert view["counts"]["scheduled"] == n_up
    assert view["counts"]["queued"] == len(state(env)["items"]) - n_up
    dates = sorted(r["publish_at"] for r in state(env)["items"].values()
                   if r["status"] == "uploaded")
    last = yt.parse_instant(dates[-1]).astimezone(yt.PACIFIC).date()
    assert view["last_scheduled"] == last.isoformat()
    assert view["runway_days"] == (last - NOW.astimezone(yt.PACIFIC).date()).days
    q = view["quota"]
    assert (q["used"], q["limit"]) == (yt.CHANNEL_CHECK_UNITS + 1600 * n_up, 10000)
    assert q["uploads_left"] == (10000 - q["used"] - yt.CHANNEL_CHECK_UNITS) // 1600
    assert [i["id"] for i in view["items"]][:n_up] == sorted(
        (i for i in state(env)["items"] if state(env)["items"][i]["status"] == "uploaded"),
        key=lambda i: state(env)["items"][i]["publish_at"])


def test_runway_is_zero_with_nothing_scheduled(env):
    ready(env)
    view = yt.publishing_view(PROFILE, now=NOW)
    assert view["runway_days"] == 0 and view["last_scheduled"] is None
    assert view["counts"]["scheduled"] == 0 and view["counts"]["queued"] == 8


def test_runway_shrinks_as_days_pass(env, monkeypatch):
    scheduled_env(env, monkeypatch)
    now_view = yt.publishing_view(PROFILE, now=NOW)
    later = yt.publishing_view(PROFILE, now=NOW + timedelta(days=2))
    assert later["runway_days"] == now_view["runway_days"] - 2
    assert yt.publishing_view(PROFILE, now=NOW + timedelta(days=60))["runway_days"] == 0


def test_view_writes_nothing_and_reaches_no_google(env, monkeypatch):
    scheduled_env(env, monkeypatch)
    monkeypatch.setattr(yt, "youtube_api", NoGoogle())
    before = without_locks(tree(env["data_root"]))
    yt.publishing_view(PROFILE, now=NOW)
    assert without_locks(tree(env["data_root"])) == before


def test_skipped_folders_surface_with_a_plain_reason(env, client):
    ready(env)
    root = env["content_root"]
    os.remove(os.path.join(root, "C-006-borrow-the-wheels", "C-006-borrow-the-wheels-vertical.mp4"))
    os.remove(os.path.join(root, "C-001-where-did-my-rule-go", "youtube.md"))
    # known folders are never "skipped": remove them from state to make both new
    st = state(env)
    del st["items"]["C-006-borrow-the-wheels"]
    del st["items"]["C-001-where-did-my-rule-go"]
    yt.save_state(PROFILE, st)
    data = client.get(url()).get_json()
    by = {s["folder"]: s for s in data["skipped"]}
    assert by["C-006-borrow-the-wheels"]["reason"] == "no -vertical.mp4"
    assert by["C-006-borrow-the-wheels"]["plain"] == "No video file ending in -vertical.mp4."
    assert by["C-001-where-did-my-rule-go"]["plain"] == "The folder has no youtube.md file."
    # intake itself says the same thing: the two cannot disagree
    _c, s = yt.intake(PROFILE, dry_run=True, now=NOW, out=env["out"])
    assert sorted(s["skipped"]) == sorted((x["folder"], x["reason"]) for x in data["skipped"])


def test_a_clean_content_root_has_no_skips_and_new_folders_are_listed(env, client):
    ready(env)
    assert client.get(url()).get_json()["skipped"] == []        # can say "none"
    new = os.path.join(env["content_root"], "C-099-fresh")
    os.makedirs(new)
    # copy a good folder's metadata so intake would add it
    src = os.path.join(env["content_root"], "C-006-borrow-the-wheels")
    with open(os.path.join(src, "youtube.md"), "rb") as f:
        open(os.path.join(new, "youtube.md"), "wb").write(f.read())
    touch_mp4(new, "C-099-fresh-vertical.mp4")
    data = client.get(url()).get_json()
    assert data["new_folders"] == ["C-099-fresh"] and data["skipped"] == []


def test_log_tail_is_the_last_ten_lines_and_absent_is_empty(env, client):
    ready(env)
    assert client.get(url()).get_json()["log_tail"] == []
    logdir = os.path.join(env["data_root"], "logs")
    os.makedirs(logdir)
    with open(os.path.join(logdir, "youtube-upload.log"), "w", encoding="utf-8") as f:
        f.write("\n".join("line %d" % i for i in range(1, 26)) + "\n")
    tail = client.get(url()).get_json()["log_tail"]
    assert tail == ["line %d" % i for i in range(16, 26)]


def test_view_reports_a_busy_lock_instead_of_hiding_the_skips(env, client):
    ready(env)
    with publisher_lock.channel_lock(yt.state_path(PROFILE), "someone else"):
        data = client.get(url()).get_json()
    assert data["configured"] and data["skipped"] is None and data["new_folders"] is None
    assert data["intake_note"] and "nothing was sent" in data["intake_note"]


def test_a_profile_with_no_youtube_channel_gets_no_panel(env, client):
    del env["cfg"]["scheduled_posting"]["platforms"]["youtube"]
    data = client.get(url()).get_json()
    assert data["configured"] is False and "YouTube is not set up" in data["reason"]
    # and the page keeps the card hidden until the server says configured
    html = open(TEMPLATE, encoding="utf-8").read()
    assert re.search(r'id="ytpCard"\s+style="display:none"', html)
    assert "if (!d.configured) return;" in html
    # an unregistered profile is the same answer, and creates nothing
    res = client.get("/api/youtube/nobody/publishing")
    assert res.get_json()["configured"] is False
    assert not os.path.exists(os.path.join(env["data_root"], "nobody"))


def test_the_page_redraws_the_panel_on_a_profile_switch():
    html = open(TEMPLATE, encoding="utf-8").read()
    body = html[html.index("function switchProfile()"):]
    body = body[:body.index("\n}\n")]
    assert "ytpLoad();" in body
    load = html[html.index("async function ytpLoad()"):]
    load = load[:load.index("\n}\n")]
    # the old rows are hidden before the fetch, and a late answer for the old
    # profile is dropped
    assert load.index("display = 'none'") < load.index("await fetch")
    assert "if (profile !== currentProfile) return;" in load


# ── 3. the two actions ──────────────────────────────────────────────────────

def test_intake_route_runs_intake_for_real(env, client):
    res = client.post(url("/intake"), json={})
    data = res.get_json()
    assert res.status_code == 200 and data["ok"] is True
    assert len(data["new"]) == 8 and len(state(env)["items"]) == 8
    assert any(line.startswith("youtube-intake topfive: added 8") for line in data["lines"])
    again = client.post(url("/intake"), json={}).get_json()
    assert again["new"] == [] and again["ok"]


def test_intake_route_returns_skips(env, client):
    os.remove(os.path.join(env["content_root"], "C-006-borrow-the-wheels",
                           "C-006-borrow-the-wheels-vertical.mp4"))
    data = client.post(url("/intake"), json={}).get_json()
    assert data["skipped"] == [["C-006-borrow-the-wheels", "no -vertical.mp4"]]
    assert "C-006-borrow-the-wheels" not in state(env)["items"]


def test_upload_needs_dry_run_or_confirm(env, client, monkeypatch):
    ready(env)
    api = NoGoogle()
    monkeypatch.setattr(yt, "youtube_api", api)
    for body in ({}, {"confirm": "yes"}, {"confirm": 1}, {"confirm": False}):
        res = client.post(url("/upload"), json=body)
        assert res.status_code == 400, body
    assert len(state(env)["items"]) == 8
    assert all(r["status"] == "queued" for r in state(env)["items"].values())


def test_upload_dry_run_names_the_videos_and_sends_nothing(env, client, monkeypatch):
    ready(env)
    monkeypatch.setattr(yt, "youtube_api", NoGoogle())
    before = without_locks(tree(env["data_root"]))
    data = client.post(url("/upload"), json={"dry_run": True}).get_json()
    assert data["ok"] and data["dry_run"] is True
    assert len(data["would_upload"]) == 6                       # 10000 // 1600, less the check
    ids = [x[0] for x in data["would_upload"]]
    assert ids == sorted(ids) and all(re.fullmatch(r"\d{4}-\d\d-\d\dT.*Z", x[1])
                                      for x in data["would_upload"])
    assert any("WOULD UPLOAD" in line for line in data["lines"])
    assert without_locks(tree(env["data_root"])) == before      # not even the dates


def test_upload_route_calls_schedule_with_a_mocked_api(env, client, monkeypatch):
    ready(env)
    api = Api()
    monkeypatch.setattr(yt, "youtube_api", api)
    res = client.post(url("/upload"), json={"confirm": True})
    data = res.get_json()
    # 8 queued, quota for 6: the run uploads 6 and stops at the quota. That is
    # an outcome the page reports (200, ok false, stopped), not a failed request.
    assert res.status_code == 200 and data["dry_run"] is False
    assert data["ok"] is False and data["stopped"]["quota"] is True
    assert len(api.uploads) == 6 and len(data["uploaded"]) == 6
    assert [u[0] for u in data["uploaded"]] == [x[0] for x in sorted(
        ((i, r["publish_at"]) for i, r in state(env)["items"].items()
         if r["status"] == "uploaded"), key=lambda x: x[1])]
    assert sum(r["status"] == "uploaded" for r in state(env)["items"].values()) == 6
    assert any("UPLOADED" in line or "uploaded" in line for line in data["lines"])


def test_upload_route_stays_inside_the_quota_stop(env, client, monkeypatch):
    ready(env)
    api = Api()
    monkeypatch.setattr(yt, "youtube_api", api)
    client.post(url("/upload"), json={"confirm": True})
    before = len(api.uploads)
    res = client.post(url("/upload"), json={"confirm": True})
    second = res.get_json()
    assert res.status_code == 409 and "quota:" in second["refused"]
    assert "nothing was uploaded" in second["refused"]
    plan = client.post(url("/upload"), json={"dry_run": True}).get_json()
    assert plan["would_upload"] == []                      # the page says "nothing to upload"
    assert len(api.uploads) == before
    assert len(api.uploads) <= 6                                # never past 6 in a day
    view = client.get(url()).get_json()
    assert view["quota"]["uploads_left"] == 0


def test_upload_refuses_while_another_run_holds_the_lock(env, client, monkeypatch):
    ready(env)
    api = Api()
    monkeypatch.setattr(yt, "youtube_api", api)
    with publisher_lock.channel_lock(yt.state_path(PROFILE), "youtube-schedule topfive"):
        res = client.post(url("/upload"), json={"confirm": True})
        res2 = client.post(url("/upload"), json={"dry_run": True})
        res3 = client.post(url("/intake"), json={})
    for r in (res, res2, res3):
        assert r.status_code == 409 and r.get_json()["ok"] is False
        assert "youtube-schedule topfive" in r.get_json()["refused"]
    assert api.calls == [] and api.uploads == []
    # the lock was the only thing in the way
    after = client.post(url("/upload"), json={"confirm": True})
    assert after.status_code == 200 and len(api.uploads) == 6


def test_upload_refuses_when_the_brand_is_not_moved_and_says_why(env, client, monkeypatch):
    assert yt.intake(PROFILE, now=NOW, out=env["out"])[0] == 0
    give_token(env)                                             # no marker
    api = Api()
    monkeypatch.setattr(yt, "youtube_api", api)
    res = client.post(url("/upload"), json={"confirm": True})
    assert res.status_code == 409
    assert "video-publisher still publishes brand" in res.get_json()["refused"]
    assert api.uploads == []


def test_routes_for_a_profile_with_no_youtube_channel_refuse(env, client, monkeypatch):
    del env["cfg"]["scheduled_posting"]["platforms"]["youtube"]
    monkeypatch.setattr(yt, "youtube_api", NoGoogle())
    for path, body in (("/intake", {}), ("/upload", {"confirm": True}),
                       ("/upload", {"dry_run": True})):
        res = client.post(url(path), json=body)
        assert res.status_code == 409 and "YouTube is not set up" in res.get_json()["refused"]


def test_json_is_serialisable_for_a_failed_upload(env, client, monkeypatch):
    ready(env)
    api = Api(fail_on=2)
    monkeypatch.setattr(yt, "youtube_api", api)
    res = client.post(url("/upload"), json={"confirm": True})
    data = json.loads(res.get_data(as_text=True))
    assert data["stopped"]["error"] and len(data["uploaded"]) == 1
    view = client.get(url()).get_json()
    assert view["counts"]["failed"] + view["counts"]["attempting"] >= 0


def test_view_counts_uploads_left_against_the_reserve(env):
    ready(env)
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["quota"]["engage_reserve"] = 1500
    q = yt.publishing_view(PROFILE, now=NOW)["quota"]
    assert q["engage_reserve"] == 1500
    # (10000 - 1500 - 1) // (1600 + 50) == 5
    assert q["uploads_left"] == 5
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["quota"]["engage_reserve"] = 0
    q = yt.publishing_view(PROFILE, now=NOW)["quota"]
    assert q["engage_reserve"] == 0 and q["uploads_left"] == (10000 - 1) // 1650
    assert "kept for comments" in open(
        os.path.join("linkedin_automation", "templates", "dashboard.html"),
        encoding="utf-8").read()
