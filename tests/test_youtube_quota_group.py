"""R18 and R18b (D-052, DEC-107): quota groups, and two profiles on one folder.

Real config files under a tmp ``data/``, a fake Google, synthetic content. The
network guard here and in conftest.py fails a test that reaches a socket.
"""

import json
import os
import socket
import subprocess
import sys
from datetime import datetime, timezone

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from linkedin_automation import publisher_lock  # noqa: E402
from linkedin_automation import youtube_api  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_engage as ye  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402

NOW = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)   # noon Pacific
DAY = "2026-12-21"
A, B, SOLO = "topfive", "blockchainotter", "teratomahouse"
CHANNELS = {A: "UC_five", B: "UCEEIiYsQOlglxwQ6yHezBgg", SOLO: "UC_house"}
BRANDS = {A: "aws", B: "blockchainotter", SOLO: "teratomahouse"}
PREFIXES = {A: None, B: "CO", SOLO: "TH"}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class FakeApi:
    YouTubeApiError = youtube_api.YouTubeApiError

    def __init__(self, profile):
        self.profile = profile
        self.uploads = []

    def credentials_from_token(self, token):
        return object()

    def refresh(self, creds):
        pass

    def build_service(self, creds):
        return "service"

    def my_channel_id(self, service):
        return CHANNELS[self.profile]

    def upload(self, service, media, body):
        self.uploads.append(media)
        return "VID-%s-%d" % (self.profile, len(self.uploads))


def write_config(env, profile, **over):
    raw = {"vp_brand": BRANDS[profile], "vp_root": str(env["tmp"] / "vp"),
           "channel_id": CHANNELS[profile], "content_root": env["root"],
           "publish_time": "12:00", "tz": "America/Los_Angeles", "per_day": 1,
           "video_suffix": ["-vertical-post.mp4", "-vertical.mp4"],
           "metadata_format": ["shorts_section", "title_sections"],
           "quota": {"daily_limit": 10000, "upload_units": 1600, "comment_units": 50}}
    if PREFIXES[profile]:
        raw["item_prefix"] = PREFIXES[profile]
    if profile == B:        # the live shape (D-052, amended 07:20)
        raw.update(content_root=env["otter_root"], metadata_format="title_sections")
    if profile != SOLO:
        raw["quota_group"] = "project-a"
    raw.update(over)
    raw = {k: v for k, v in raw.items() if v is not None}
    path = os.path.join(yt.pm.DATA_ROOT, profile, "profile_config.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"automations_enabled": False,
                   "scheduled_posting": {"platforms": {"youtube": raw}}}, f)


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = {"tmp": tmp_path, "root": str(tmp_path / "ready-to-publish"), "lines": []}
    e["otter_root"] = os.path.join(e["root"], "blockchain-otter")
    os.makedirs(e["otter_root"])
    monkeypatch.setattr(yt.pm, "DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(yt.pm, "load_profiles", lambda: {
        "profiles": {A: {}, SOLO: {}, B: {}}, "default": None})
    monkeypatch.setattr(yt, "USAGE_LOG", str(tmp_path / "api_usage.jsonl"))
    monkeypatch.delenv("PRODUCTION_IDENTITY_SLUGS", raising=False)
    monkeypatch.delenv("LINKEDIN_ALLOW_PRODUCTION", raising=False)
    for p in (A, B, SOLO):
        write_config(e, p)
        yt.save_token(p, {"client_id": "cid", "client_secret": "s",
                          "refresh_token": "r", "channel_id": CHANNELS[p]})
    yt.write_marker(yt.marker_path(yt.youtube_config(A)), set(BRANDS.values()))
    e["out"] = e["lines"].append
    return e


def add_folder(env, name, root=None):
    d = os.path.join(root or env["root"], name)
    os.makedirs(d)
    with open(os.path.join(d, "youtube.md"), "w", encoding="utf-8") as f:
        f.write("## Title\nSynthetic %s\n\n## Description\nWords.\n\n## Tags\na, b\n" % name)
    with open(os.path.join(d, name + "-vertical.mp4"), "wb") as f:
        f.write(b"v")


def own_ledger(profile, days):
    yt.write_json_atomic(yt.quota_path(profile), {"version": 1, "days": {
        d: {"units": u, "entries": [{"at": d + "T12:00:00Z", "op": "seed",
                                     "units": u, "item": None}]}
        for d, u in days.items()}})


def spend(profile, units):
    yt.charge(profile, yt.load_quota(profile), NOW, units, "seed")


def used(profile):
    return yt.quota_used(yt.load_quota(profile), DAY)


def group_file():
    return yt.group_quota_path("project-a")


# ── the config key ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", ["", "Project-A", "a b", "../x", "a/b", 3, None, ["a"]])
def test_a_bad_quota_group_is_refused(env, bad):
    path = os.path.join(yt.pm.DATA_ROOT, A, "profile_config.json")
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["scheduled_posting"]["platforms"]["youtube"]["quota_group"] = bad
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    with pytest.raises(yt.YouTubeRefused, match="quota_group"):
        yt.youtube_config(A)


def test_the_members_are_the_profiles_naming_the_group(env):
    assert yt.quota_group_of(A) == ("project-a", [A, B])
    assert yt.quota_group_of(B) == ("project-a", [A, B])
    assert yt.quota_group_of(SOLO) == (None, [SOLO])


# ── one ledger ──────────────────────────────────────────────────────────────

def test_two_profiles_in_a_group_see_each_others_spend(env):
    spend(A, 1600)
    assert (used(A), used(B), used(SOLO)) == (1600, 1600, 0)
    spend(B, 50)
    assert (used(A), used(B)) == (1650, 1650)
    entries = yt.load_quota(A)["days"][DAY]["entries"]
    assert [(e["profile"], e["units"]) for e in entries] == [(A, 1600), (B, 50)]
    assert not os.path.exists(yt.quota_path(A)) and not os.path.exists(yt.quota_path(B))


def test_a_run_already_open_sees_what_the_other_profile_spends_meanwhile(env):
    open_run = yt.load_quota(A)
    assert yt.quota_refusal(open_run, DAY, 1600, 10000) is None
    spend(B, 9000)
    assert "9000 of 10000" in yt.quota_refusal(open_run, DAY, 1600, 10000)
    assert "(group project-a: topfive, blockchainotter)" in yt.quota_refusal(
        open_run, DAY, 1600, 10000)


def test_a_profile_with_no_group_is_unchanged(env):
    ledger = yt.load_quota(SOLO)
    assert type(ledger) is dict
    yt.charge(SOLO, ledger, NOW, 1600, "videos.insert", "TH-001-x", limit=1)
    with open(yt.quota_path(SOLO), "rb") as f:
        raw = f.read()
    expected = json.dumps({"version": 1, "days": {DAY: {"units": 1600, "entries": [
        {"at": "2026-12-21T20:00:00Z", "op": "videos.insert", "units": 1600,
         "item": "TH-001-x"}]}}}, indent=2) + "\n"
    assert raw.decode("utf-8").replace("\r\n", "\n") == expected
    assert not os.path.exists(os.path.join(yt.pm.DATA_ROOT, yt.QUOTA_GROUP_DIR))
    assert yt.group_note(ledger) == ""


def test_a_charge_past_the_limit_is_refused_under_the_lock_and_not_recorded(env):
    ledger = yt.load_quota(A)
    spend(B, 9000)
    with pytest.raises(yt.YouTubeRefused, match="9000 of 10000"):
        yt.charge(A, ledger, NOW, 1600, "videos.insert", limit=10000)
    assert used(A) == 9000
    yt.charge(A, ledger, NOW, 1000, "videos.insert", limit=10000)
    assert used(A) == 10000


# ── the reserve is on the total ─────────────────────────────────────────────

def test_schedule_keeps_the_comment_reserve_of_the_group_total(env):
    add_folder(env, "CO-001-one", env["otter_root"])
    assert yt.intake(B, now=NOW, out=env["out"])[0] == 0
    # B itself has spent nothing. The most A may have spent is 6849: with the
    # channel check, 1600 and 50 that is 8500, where the reserve starts.
    spend(A, 6850)
    api = FakeApi(B)
    code, summary = yt.schedule(B, now=NOW, api=api, out=env["out"])
    assert code == yt.EXIT_REFUSED and api.uploads == []
    assert "6850 of 10000" in summary["refused"] and "1500 kept" in summary["refused"]


def test_schedule_uploads_when_the_group_total_leaves_the_reserve(env):
    add_folder(env, "CO-001-one", env["otter_root"])
    yt.intake(B, now=NOW, out=env["out"])
    spend(A, 6849)
    api = FakeApi(B)
    code, _summary = yt.schedule(B, now=NOW, api=api, out=env["out"])
    assert code == yt.EXIT_OK and len(api.uploads) == 1
    assert used(A) == 6849 + 1 + 1600


def test_engage_and_moves_spend_the_group_ledger(env):
    write_config(env, B, engagement={"channel_name": "Otter", "watch_list": []})
    spend(A, 8400)
    ctx = ye._Ctx(profile=B, cfg=ye.engage_config(B), dry_run=False, tag="t",
                  emit=print, refuse=None, summary={})
    g = ye._Google(ctx, FakeApi(B), NOW)
    assert g.units_left() == 1600
    g.spend(50, "commentThreads.insert")
    assert used(A) == 8450 and g.charged == 50
    session = ys._Session(B, yt.youtube_config(B), FakeApi(B), NOW)
    assert session.room() == 50                     # DEC-088: 1500 kept
    assert session.room(use_reserve=True) == 1550   # DEC-092(5)
    spend(A, 1550)
    assert g.units_left() == 0
    with pytest.raises(ye.EngageRefused):
        g.spend(1, "videos.list")


def test_losing_the_race_leaves_the_upload_queued_not_attempting(env, monkeypatch):
    add_folder(env, "CO-001-one", env["otter_root"])
    yt.intake(B, now=NOW, out=env["out"])
    api = FakeApi(B)
    real = yt.save_state

    def save_then_a_spends(profile, state):
        real(profile, state)
        if any(r["status"] == yt.ATTEMPTING for r in state["items"].values()):
            spend(A, 9000)      # between B's own check and its charge
    monkeypatch.setattr(yt, "save_state", save_then_a_spends)
    code, summary = yt.schedule(B, now=NOW, api=api, out=env["out"])
    rec = yt.load_state(B)["items"]["CO-001-one"]
    assert code == yt.EXIT_ERROR and summary["stopped"]["quota"] is True
    assert rec["status"] == yt.QUEUED and rec["attempt_started_at"] is None
    assert api.uploads == [] and used(B) == 9001


# ── reports ─────────────────────────────────────────────────────────────────

def test_status_names_the_group_and_its_total(env):
    spend(A, 1234)
    yt.status(B, now=NOW, out=env["out"])
    assert ("quota 1234 of 10000 (group project-a: topfive, blockchainotter) on "
            "2026-12-21 (Pacific)") in env["lines"][-1]
    yt.status(SOLO, now=NOW, out=env["out"])
    assert "quota 0 of 10000 on 2026-12-21 (Pacific)" in env["lines"][-1]


def test_the_publishing_view_reports_the_group(env):
    spend(A, 1234)
    q = yt.publishing_view(B, now=NOW)["quota"]
    assert (q["used"], q["group"], q["members"]) == (1234, "project-a", [A, B])
    q = yt.publishing_view(SOLO, now=NOW)["quota"]
    assert (q["used"], q["group"], q["members"]) == (0, None, [SOLO])


# ── migration ───────────────────────────────────────────────────────────────

def test_migration_sums_each_date_once_and_leaves_the_old_files(env):
    own_ledger(A, {"2026-12-20": 2023, DAY: 100})
    own_ledger(B, {DAY: 30})
    before = {p: open(yt.quota_path(p), "rb").read() for p in (A, B)}
    # Reading writes no ledger: a status or a dry run changes nothing.
    assert used(A) == 130 and not os.path.exists(group_file())
    spend(A, 5)
    spend(B, 7)
    ledger = yt.load_quota(B)
    assert yt.quota_used(ledger, "2026-12-20") == 2023
    assert yt.quota_used(ledger, DAY) == 142
    assert sorted(ledger["migrated"]) == sorted([A, B])
    assert sum(e["units"] for e in ledger["days"][DAY]["entries"]) == 142
    # Unused from now on: a later change to an old file is not read.
    assert {p: open(yt.quota_path(p), "rb").read() for p in (A, B)} == before
    own_ledger(A, {DAY: 9999})
    assert used(A) == 142


def test_a_profile_that_joins_later_is_folded_in_once(env):
    own_ledger(SOLO, {DAY: 300})
    spend(A, 10)
    write_config(env, SOLO, quota_group="project-a")
    assert used(A) == 310
    spend(SOLO, 1)
    spend(SOLO, 1)
    assert (used(A), used(SOLO)) == (312, 312)


def test_an_unreadable_member_ledger_refuses(env):
    os.makedirs(os.path.dirname(yt.quota_path(B)), exist_ok=True)
    with open(yt.quota_path(B), "w", encoding="utf-8") as f:
        f.write("{half")
    with pytest.raises(yt.YouTubeRefused, match="unreadable"):
        yt.load_quota(A)


# ── the lock ────────────────────────────────────────────────────────────────

WRITER = """
import sys
from datetime import datetime, timezone
sys.path.insert(0, sys.argv[1])
from linkedin_automation import youtube_channel as yt
yt.pm.DATA_ROOT = sys.argv[2]
yt.pm.load_profiles = lambda: {"profiles": {"topfive": {}, "blockchainotter": {}}, "default": None}
now = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)
ledger = yt.load_quota(sys.argv[3])
print("ready", flush=True)
sys.stdin.readline()
for _ in range(25):
    yt.charge(sys.argv[3], ledger, now, 1, "seed")
"""


def test_concurrent_processes_do_not_lose_a_charge(env):
    procs = [subprocess.Popen([sys.executable, "-c", WRITER, REPO_ROOT, yt.pm.DATA_ROOT, p],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
             for p in (A, B, A, B)]
    try:
        for p in procs:
            assert p.stdout.readline().strip() == "ready", p.stderr.read()
        for p in procs:         # all four start charging together
            p.stdin.write("go\n")
            p.stdin.flush()
        for p in procs:
            _out, err = p.communicate(timeout=90)
            assert p.returncode == 0, err
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.communicate()
    assert used(A) == 100
    who = [e["profile"] for e in yt.load_quota(A)["days"][DAY]["entries"]]
    assert (who.count(A), who.count(B)) == (50, 50)


def test_a_stuck_lock_refuses_in_bounded_time(env, monkeypatch):
    monkeypatch.setattr(yt, "GROUP_LOCK_SECONDS", 0.1)
    with publisher_lock.channel_lock(group_file(), "someone"):
        with pytest.raises(yt.YouTubeRefused, match="stayed locked"):
            yt.load_quota(A)
    assert used(A) == 0


# ── R18b: one content folder, two profiles ──────────────────────────────────

def test_the_blockchainotter_overlay_loads(env):
    cfg = yt.youtube_config(B)
    assert (cfg.vp_brand, cfg.channel_id, cfg.item_prefix, cfg.quota_group) == (
        "blockchainotter", "UCEEIiYsQOlglxwQ6yHezBgg", "CO", "project-a")
    assert cfg.video_suffix == ("-vertical-post.mp4", "-vertical.mp4")
    assert cfg.metadata_format == "title_sections"
    assert (cfg.hour, cfg.minute, cfg.per_day) == (12, 0, 1)
    assert cfg.sibling_prefixes == ()       # its own subfolder
    assert yt.youtube_config(A).sibling_prefixes == ("TH",)


def test_a_folder_inside_top_fives_is_read_by_otter_only(env):
    add_folder(env, "C-001-five")
    add_folder(env, "CO-001-otter", env["otter_root"])
    assert yt.intake(A, now=NOW, out=env["out"])[1]["new"] == ["C-001-five"]
    assert yt.intake(B, now=NOW, out=env["out"])[1]["new"] == ["CO-001-otter"]


@pytest.mark.parametrize("prefix", ["BO", None])
def test_the_same_root_and_prefix_is_refused_naming_both(env, prefix):
    # None: the default prefix C on one side, written out on the other.
    if prefix is None:
        write_config(env, B, item_prefix="C", content_root=env["root"])
    else:
        write_config(env, B, item_prefix="BO", content_root=env["root"])
        write_config(env, A, item_prefix="BO")
    for profile in (A, B):
        with pytest.raises(yt.YouTubeRefused) as err:
            yt.youtube_config(profile)
        assert A in str(err.value) and B in str(err.value)
    yt.youtube_config(SOLO)     # its own prefix: not part of the clash


def test_the_root_is_compared_normalized(env):
    write_config(env, B, item_prefix="C",
                 content_root=os.path.join(env["root"], "x", "..") + os.sep)
    with pytest.raises(yt.YouTubeRefused, match="both read"):
        yt.youtube_config(A)


def test_the_same_prefix_on_different_roots_is_allowed(env):
    write_config(env, B, item_prefix="C", content_root=env["root"] + "-other")
    assert yt.youtube_config(A).item_prefix == "C"


def test_each_profile_takes_only_its_own_folders_and_says_nothing_of_the_rest(env):
    write_config(env, B, item_prefix="BO", content_root=env["root"])
    for name in ("C-001-five", "BO-001-otter", "BO-002-otter"):
        add_folder(env, name)
    os.makedirs(os.path.join(env["root"], "notes"))
    code, summary = yt.intake(A, now=NOW, out=env["out"])
    assert code == 0 and summary["new"] == ["C-001-five"] and summary["skipped"] == []
    assert not any("BO-" in line for line in env["lines"])
    # A folder that is nobody's still gets its line.
    assert "  SKIP (not a C-NNN-<slug> folder): notes/" in env["lines"]
    env["lines"].clear()
    code, summary = yt.intake(B, now=NOW, out=env["out"])
    assert code == 0 and summary["new"] == ["BO-001-otter", "BO-002-otter"]
    assert summary["skipped"] == []
    assert not any("C-001" in line for line in env["lines"])
    assert list(yt.load_state(A)["items"]) == ["C-001-five"]
    assert sorted(yt.load_state(B)["items"]) == ["BO-001-otter", "BO-002-otter"]
