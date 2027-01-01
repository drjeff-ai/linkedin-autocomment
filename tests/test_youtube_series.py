"""R11 (D-044, DEC-091): YouTube series.

Series fields from the real youtube.md files in ``tests/fixtures/youtube_series``
(copied read-only from Drive, as D-044 asks: the channel's own metadata, no
third-party text); the date-move primitive and the replan, rebuilt on the
2026-12-12 Teratoma House and Top Five dates; link filling and the 3-hour
guard; playlists; pinned-comment drafts; the Studio checklist.

Google is :class:`SeriesApi`, which records every call and asserts that the
quota ledger and the paid-call ledger were written BEFORE it, or
:class:`NoGoogle`, which fails on any use. Any socket connect fails the test.
"""

import json
import os
import shutil
import socket
import sys
from datetime import datetime, timedelta, timezone

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import post_store  # noqa: E402
from linkedin_automation import youtube_api  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402

FIXTURES = os.path.join(REPO_ROOT, "tests", "fixtures", "youtube_series")
PROFILE = "teratomahouse"
OURS = "UC" + "t" * 22
UTC = timezone.utc
PT = yt.PACIFIC
#: Saturday 2026-12-12 10:00 Pacific (18:00 UTC), the day D-044 was written.
NOW = datetime(2026, 12, 12, 10, 0, tzinfo=PT).astimezone(UTC)


def noon(month, day, year=2026):
    """12:00 Pacific on that day, as stored (``...T20:00:00Z`` in winter)."""
    return yt.utc_z(datetime(year, month, day, 12, 0, tzinfo=PT))


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_the_network_guard_bites():
    with pytest.raises(AssertionError, match="reached the network"):
        socket.create_connection(("youtube.googleapis.com", 443), timeout=1)


# ── the environment ─────────────────────────────────────────────────────────

def overlay(env, **over):
    o = {"vp_brand": "teratomahouse", "vp_root": str(env["tmp"] / "vp"),
         "channel_id": OURS, "content_root": env["content_root"],
         "item_prefix": "TH", "video_suffix": "-vertical-post.mp4",
         "metadata_format": "title_sections", "publish_time": "12:00",
         "tz": "America/Los_Angeles", "per_day": 1,
         "quota": {"daily_limit": 10000, "upload_units": 1600, "comment_units": 50}}
    o.update(over)
    return o


@pytest.fixture
def env(tmp_path, monkeypatch):
    data_root = str(tmp_path / "data")
    e = {"tmp": tmp_path, "content_root": str(tmp_path / "content"), "lines": []}
    os.makedirs(data_root)
    os.makedirs(e["content_root"])
    e["cfg"] = {"scheduled_posting": {"platforms": {"youtube": overlay(e)}}}
    monkeypatch.setattr(yt.pm, "DATA_ROOT", data_root)
    monkeypatch.setattr(yt.pm, "load_profiles",
                        lambda: {"profiles": {PROFILE: {}, "topfive": {}}, "default": None})
    monkeypatch.setattr(yt.pm, "get_profile_config", lambda p=None: e["cfg"])
    monkeypatch.setattr(yt, "USAGE_LOG", str(tmp_path / "api_usage.jsonl"))
    monkeypatch.delenv("PRODUCTION_IDENTITY_SLUGS", raising=False)
    monkeypatch.delenv("LINKEDIN_ALLOW_PRODUCTION", raising=False)
    yt.save_token(PROFILE, {"client_id": "cid", "client_secret": "SECRET-xyz",
                            "refresh_token": "REFRESH-abc", "channel_id": OURS})
    e["out"] = e["lines"].append
    return e


def set_overlay(env, **over):
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"].update(over)


def cfg():
    return yt.youtube_config(PROFILE)


def quota_entries():
    if not os.path.exists(yt.quota_path(PROFILE)):
        return []
    return [x for d in yt.load_quota(PROFILE)["days"].values() for x in d["entries"]]


def usage_lines(env):
    path = env["tmp"] / "api_usage.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def spend_today(units):
    """Pre-fill today's quota as if earlier runs had spent ``units``."""
    led = yt.load_quota(PROFILE)
    led["days"][yt.quota_day(NOW)] = {"units": units, "entries": []}
    yt.write_json_atomic(yt.quota_path(PROFILE), led)


def item(item_id, publish_at, status=yt.UPLOADED, video_id=None, **fields):
    rec = yt.new_record(item_id, NOW, prefix="TH" if item_id.startswith("TH") else "C",
                        status=status, publish_at=publish_at,
                        video_id=video_id if status == yt.UPLOADED else None,
                        title="Title of %s" % item_id,
                        description="Description of %s." % item_id,
                        tags=["horror", "tag %s" % item_id])
    if status == yt.UPLOADED and not video_id:
        rec["video_id"] = "v" + item_id.split("-")[1]
    rec.update(fields)
    return rec


def seed(records):
    state = {"version": 1, "items": {r["id"]: r for r in records}}
    yt.save_state(PROFILE, state)
    return state


def state():
    return yt.load_state(PROFILE)


def dates():
    return {i: r.get("publish_at") for i, r in state()["items"].items()}


class NoGoogle:
    """Fails the test on any call at all."""

    TOKEN_FIELDS = youtube_api.TOKEN_FIELDS

    def __getattr__(self, name):
        raise AssertionError("youtube_api.%s was used" % name)


class SeriesApi:
    """``youtube_api`` for the series calls. ``videos`` is the server's view:
    ``{video_id: {"status": {...}, "snippet": {...}}}``. Every call checks the
    two ledgers were written first."""

    YouTubeApiError = youtube_api.YouTubeApiError
    TOKEN_FIELDS = youtube_api.TOKEN_FIELDS

    def __init__(self, env, channel=OURS):
        self.env = env
        self.channel = channel
        self.calls = []
        self.videos = {}
        self.playlists = {}          # id -> {"title", "items": [video ids]}
        self.fail_update_at = None   # 1-based count of videos.update that fails
        self.updates = []
        self.next_playlist = 1

    def _check(self, op):
        q = quota_entries()
        assert q and q[-1]["op"].startswith(op), (op, q[-1:])
        u = usage_lines(self.env)
        assert u and u[-1]["endpoint"].startswith(op), (op, u[-1:])

    def credentials_from_token(self, token):
        self.calls.append("creds")
        return object()

    def refresh(self, creds):
        self.calls.append("refresh")

    def build_service(self, creds):
        self.calls.append("build")
        return "service"

    def my_channel_id(self, service):
        self.calls.append("channels.list")
        return self.channel

    def video_statuses(self, service, ids):
        self._check("videos.list")
        self.calls.append(("videos.list", tuple(ids)))
        assert len(ids) <= 50
        return {i: dict(self.videos[i]["status"]) for i in ids if i in self.videos}

    def _update(self, part, video_id, body):
        self._check("videos.update")
        self.updates.append((part, video_id, body))
        self.calls.append(("videos.update", part, video_id))
        if self.fail_update_at is not None and len(self.updates) == self.fail_update_at:
            raise youtube_api.YouTubeApiError("videos.update failed (HTTP 500): boom",
                                              ambiguous=True, status=500)
        self.videos.setdefault(video_id, {"status": {}, "snippet": {}})[part] = dict(body)

    def update_video_status(self, service, video_id, status):
        self._update("status", video_id, status)

    def update_video_snippet(self, service, video_id, snippet):
        self._update("snippet", video_id, snippet)

    def my_playlists_page(self, service, page_token=None):
        self._check("playlists.list")
        self.calls.append("playlists.list")
        return [{"playlist_id": k, "title": v["title"]}
                for k, v in self.playlists.items()], None

    def insert_playlist(self, service, title, privacy):
        self._check("playlists.insert")
        self.calls.append(("playlists.insert", title, privacy))
        pid = "PL%d" % self.next_playlist
        self.next_playlist += 1
        self.playlists[pid] = {"title": title, "items": []}
        return pid

    def playlist_page(self, service, playlist_id, page_token=None):
        self._check("playlistItems.list")
        self.calls.append(("playlistItems.list", playlist_id))
        return [{"video_id": v} for v in self.playlists[playlist_id]["items"]], None

    def insert_playlist_item(self, service, playlist_id, video_id, position):
        self._check("playlistItems.insert")
        self.calls.append(("playlistItems.insert", playlist_id, video_id, position))
        items = self.playlists[playlist_id]["items"]
        assert 0 <= position <= len(items)
        items.insert(position, video_id)
        return "PLI-%s" % video_id

    def writes(self):
        return [c for c in self.calls if isinstance(c, tuple)
                and c[0] in ("videos.update", "playlists.insert", "playlistItems.insert")]


def scheduled_on_server(api, records):
    """The server holds each uploaded record private at its stored date, with
    the writable status fields an upload leaves, plus a read-only one."""
    for r in records:
        if r.get("video_id"):
            api.videos[r["video_id"]] = {
                "status": {"privacyStatus": "private", "publishAt": r["publish_at"],
                           "license": "youtube", "embeddable": True,
                           "publicStatsViewable": True, "selfDeclaredMadeForKids": False,
                           "madeForKids": False, "uploadStatus": "processed"},
                "snippet": {"title": r["title"], "description": r["description"],
                            "tags": list(r["tags"]), "categoryId": "27"}}


# ── 1. series fields from the real files ────────────────────────────────────

def read_fixture(name):
    with open(os.path.join(FIXTURES, name, "youtube.md"), encoding="utf-8") as f:
        return f.read()


def test_tos_part_1_real_file():
    f = yt.series_fields("TH-030-tos-1-the-driver-doesnt-leave",
                         read_fixture("TH-030-tos-1-the-driver-doesnt-leave"), "TH")
    assert f == {"series_key": "tos", "series_name": "Terms of Service", "part": 1,
                 "part_total": 5,
                 "pinned_comment": "Part 2: [LINK PART 2]\n"
                                   "The full story in one video: [LINK FULL VIDEO]"}


def test_tos_part_5_and_ns_part_1_real_files():
    f5 = yt.series_fields("TH-034-tos-5-youre-up-next",
                          read_fixture("TH-034-tos-5-youre-up-next"), "TH")
    assert (f5["series_key"], f5["series_name"], f5["part"], f5["part_total"]) == \
        ("tos", "Terms of Service", 5, 5)
    assert f5["pinned_comment"].splitlines() == [
        "Part 4: [LINK PART 4]", "Start from part 1: [LINK PART 1]",
        "The full story in one video: [LINK FULL VIDEO]"]
    ns = yt.series_fields("TH-035-ns-1-graveyard", read_fixture("TH-035-ns-1-graveyard"), "TH")
    assert (ns["series_key"], ns["series_name"], ns["part"]) == ("ns", "Night Shift", 1)


def test_full_story_real_file_takes_its_name_from_its_parts():
    f = yt.series_fields("TH-045-tos-full-story", read_fixture("TH-045-tos-full-story"), "TH")
    assert f["series_key"] == "tos" and f["part"] == yt.PART_FULL
    assert f["series_name"] is None
    assert f["pinned_comment"].splitlines() == [
        "Part %d: [LINK PART %d]" % (n, n) for n in range(1, 6)]
    st = {"items": {"TH-045-tos-full-story": dict(f, id="TH-045-tos-full-story"),
                    "TH-030-x": {"id": "TH-030-x", "series_key": "tos", "part": 1,
                                 "series_name": "Terms of Service"}}}
    assert yt.resolve_series_names(st) == ["TH-045-tos-full-story"]
    assert st["items"]["TH-045-tos-full-story"]["series_name"] == "Terms of Service"


def test_a_full_story_with_no_parts_is_not_a_series():
    st = {"items": {"TH-045-tos-full-story": {"id": "TH-045-tos-full-story",
                                              "series_key": "tos", "part": "full"}}}
    yt.resolve_series_names(st)
    assert st["items"]["TH-045-tos-full-story"]["series_key"] is None


def test_one_tip_real_file_joins_the_config_group():
    text = read_fixture("C-026-one-tip-01")
    plain = yt.series_fields("C-026-one-tip-01", text, "C")
    assert plain["series_key"] is None
    assert plain["pinned_comment"] == "Before you start, ask me what you need to know."
    grouped = yt.series_fields("C-026-one-tip-01", text, "C", (("one-tip", "ONE TIP"),))
    assert (grouped["series_key"], grouped["series_name"], grouped["part"],
            grouped["part_total"]) == ("one-tip", "ONE TIP", 1, None)
    assert yt.series_fields("C-045-one-tip-20", "", "C",
                            (("one-tip", "ONE TIP"),))["part"] == 20


@pytest.mark.parametrize("item_id,text", [
    # A number in the slug is not a part without a Series line.
    ("TH-011-the-214-call", "# x\n\n## Title\nT\n"),
    # A Series line below the first ## is not read.
    ("TH-030-tos-1-x", "# x\n\n## Title\nT\n\nSeries: Terms of Service, part 1 of 5.\n"),
    # A Series line whose part is not the slug's -N- is not trusted.
    ("TH-030-tos-1-x", "Series: Terms of Service, part 2 of 5.\n## Title\nT\n"),
])
def test_series_negatives(item_id, text):
    assert yt.series_fields(item_id, text, "TH")["series_key"] is None


def test_series_line_is_case_insensitive_anywhere_above_the_first_heading():
    text = "# head\n\nPost: a.mp4. series: Night Shift, Part 3 of 5. Sound: none.\n## Title\nT\n"
    assert yt.parse_series_line(text) == ("Night Shift", 3, 5)


def test_metadata_still_parses_on_the_real_files():
    for name in ("TH-030-tos-1-the-driver-doesnt-leave", "TH-045-tos-full-story"):
        fields, reason = yt.metadata_fields(read_fixture(name), "title_sections")
        assert reason is None and fields["title"]
        assert "Pinned" not in fields["description"]
    fields, reason = yt.metadata_fields(read_fixture("C-026-one-tip-01"),
                                        ("shorts_section", "title_sections"))
    assert reason is None and fields["title"] == "Why AI writes such generic emails #shorts"


def copy_folder(env, name, prefix="TH"):
    dst = os.path.join(env["content_root"], name)
    shutil.copytree(os.path.join(FIXTURES, name), dst)
    with open(os.path.join(dst, name + "-vertical-post.mp4"), "wb") as f:
        f.write(b"v" * 32)
    return dst


def test_read_item_folder_and_intake_store_the_series_fields(env):
    for name in ("TH-030-tos-1-the-driver-doesnt-leave", "TH-034-tos-5-youre-up-next",
                 "TH-045-tos-full-story", "TH-035-ns-1-graveyard"):
        copy_folder(env, name)
    fields, reason = yt.read_item_folder(
        os.path.join(env["content_root"], "TH-030-tos-1-the-driver-doesnt-leave"),
        "-vertical-post.mp4", "title_sections", "TH")
    assert reason is None and fields["series_key"] == "tos" and fields["part"] == 1
    code, summary = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == 0 and len(summary["new"]) == 4
    items = state()["items"]
    assert items["TH-045-tos-full-story"]["series_name"] == "Terms of Service"
    assert items["TH-035-ns-1-graveyard"]["series_key"] == "ns"
    assert items["TH-034-tos-5-youre-up-next"]["pinned_comment"].startswith("Part 4:")


def test_backfill_sets_existing_records_and_keeps_filled_pinned_text(env):
    copy_folder(env, "TH-030-tos-1-the-driver-doesnt-leave")
    copy_folder(env, "TH-045-tos-full-story")
    seed([item("TH-030-tos-1-the-driver-doesnt-leave", noon(12, 25),
               source_folder="/old/root/TH-030-tos-1-the-driver-doesnt-leave"),
          item("TH-045-tos-full-story", noon(12, 30),
               pinned_comment="Part 1: https://youtu.be/already")])
    code, summary = yt.backfill(PROFILE, now=NOW, out=env["out"])
    assert code == 0
    items = state()["items"]
    assert items["TH-030-tos-1-the-driver-doesnt-leave"]["series_key"] == "tos"
    assert items["TH-030-tos-1-the-driver-doesnt-leave"]["pinned_comment"].startswith("Part 2:")
    assert items["TH-045-tos-full-story"]["pinned_comment"] == "Part 1: https://youtu.be/already"
    assert items["TH-045-tos-full-story"]["series_name"] == "Terms of Service"
    assert summary["series"] == {"tos": ["TH-030-tos-1-the-driver-doesnt-leave",
                                         "TH-045-tos-full-story"]}
    # A rerun changes nothing.
    assert yt.backfill(PROFILE, now=NOW, out=env["out"])[1]["changed"] == []


def test_backfill_dry_run_writes_nothing(env):
    copy_folder(env, "TH-030-tos-1-the-driver-doesnt-leave")
    seed([item("TH-030-tos-1-the-driver-doesnt-leave", noon(12, 25))])
    yt.backfill(PROFILE, dry_run=True, now=NOW, out=env["out"])
    assert "series_key" not in state()["items"]["TH-030-tos-1-the-driver-doesnt-leave"]


@pytest.mark.parametrize("bad", [[], {"One Tip": {"name": "x"}}, {"one-tip": {"name": ""}},
                                 {"one-tip": {"name": "x", "extra": 1}}, {"one-tip": "x"}])
def test_series_groups_config_refuses_a_bad_shape(env, bad):
    set_overlay(env, series_groups=bad)
    with pytest.raises(yt.YouTubeRefused, match="series_groups"):
        cfg()


def test_series_groups_config_reads(env):
    set_overlay(env, series_groups={"one-tip": {"name": "ONE TIP"}})
    assert cfg().series_groups == (("one-tip", "ONE TIP"),)


# ── the 2026-12-12 cases ────────────────────────────────────────────────────

def tos(n, day, month=12, year=2026, **kw):
    names = {1: "the-driver-doesnt-leave", 2: "launch-requirements", 3: "the-customer",
             4: "delivered", 5: "youre-up-next"}
    return item("TH-%03d-tos-%d-%s" % (29 + n, n, names[n]), noon(month, day, year),
                series_key="tos", series_name="Terms of Service", part=n, part_total=5,
                **kw)


def ns(n, day, month=12, year=2026, **kw):
    names = {1: "graveyard", 2: "under-your-bed", 3: "footprints", 4: "its-in-yours",
             5: "214"}
    return item("TH-%03d-ns-%d-%s" % (34 + n, n, names[n]), noon(month, day, year),
                series_key="ns", series_name="Night Shift", part=n, part_total=5, **kw)


def teratoma_today():
    """Teratoma House as youtube-status showed it on 2026-12-12 (from TH-017)."""
    plain = [item("TH-%03d-plain" % n, noon(12, n - 5)) for n in range(17, 30)]
    plain[0]["publish_at"] = noon(12, 12)          # TH-017 publishes today
    return plain + [
        tos(1, 25), tos(2, 26), tos(3, 27), tos(4, 28),
        ns(1, 29), ns(2, 30), ns(3, 31), ns(4, 1, 1, 2027), ns(5, 2, 1, 2027),
        item("TH-046-ns-full-story", noon(1, 3, 2027), series_key="ns",
             series_name="Night Shift", part="full"),
        tos(5, 4, 1, 2027),
        item("TH-045-tos-full-story", noon(1, 5, 2027), series_key="tos",
             series_name="Terms of Service", part="full"),
    ]


def test_teratoma_replan_matches_the_dispatch(env):
    recs = teratoma_today()
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    code, summary = ys.replan(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    d = dates()
    # D-064: the full stories are long videos in their own lane. Replan deals
    # the Shorts over the Short slots only; the full stories keep their dates.
    want = {"TH-030-tos-1-the-driver-doesnt-leave": noon(12, 25),
            "TH-031-tos-2-launch-requirements": noon(12, 26),
            "TH-032-tos-3-the-customer": noon(12, 27),
            "TH-033-tos-4-delivered": noon(12, 28),
            "TH-034-tos-5-youre-up-next": noon(12, 29),
            "TH-035-ns-1-graveyard": noon(12, 30),
            "TH-036-ns-2-under-your-bed": noon(12, 31),
            "TH-037-ns-3-footprints": noon(1, 1, 2027),
            "TH-038-ns-4-its-in-yours": noon(1, 2, 2027),
            "TH-039-ns-5-214": noon(1, 4, 2027),
            "TH-046-ns-full-story": noon(1, 3, 2027),
            "TH-045-tos-full-story": noon(1, 5, 2027)}
    for k, v in want.items():
        assert d[k] == v, (k, d[k], v)
    # The plain items and today's TH-017 did not move.
    assert d["TH-017-plain"] == noon(12, 12) and d["TH-029-plain"] == noon(12, 24)
    moved = [u[1] for u in api.updates]
    assert len(moved) == 6 and "v045" not in moved and "v046" not in moved
    # Latest new date first.
    assert moved[0] == "v039" and moved[-1] == "v034"
    for vid, rec in ((r["video_id"], r) for r in state()["items"].values()):
        assert api.videos[vid]["status"]["publishAt"] == rec["publish_at"]
    assert summary["units"] == 1 + 1 + 6 * 50
    assert state()["move_batch"] is None
    assert state()["items"]["TH-034-tos-5-youre-up-next"]["moves"][0]["reason"] == "replan"


def tip(n, publish_at):
    return item("C-%03d-one-tip-%02d" % (25 + n, n), publish_at, series_key="one-tip",
                series_name="ONE TIP", part=n)


def topfive_today():
    """Top Five as youtube-status showed it on 2026-12-12."""
    held = {1: (12, 13), 2: (12, 14), 3: (12, 15), 5: (12, 16), 6: (12, 17), 7: (12, 18),
            4: (12, 19), 9: (12, 20), 10: (12, 21), 11: (12, 22), 12: (12, 23),
            16: (12, 24), 8: (12, 25), 13: (12, 26), 14: (12, 27), 17: (12, 28),
            18: (12, 29), 19: (12, 30), 20: (12, 31), 15: (1, 1)}
    recs = [item("C-024-designed-around", noon(12, 11)),
            item("C-025-then-what", noon(12, 12))]
    for n, (m, d) in held.items():
        recs.append(tip(n, noon(m, d, 2027 if m == 1 else 2026)))
    return recs


def test_topfive_replan_puts_tips_in_number_order(env):
    set_overlay(env, item_prefix="C", series_groups={"one-tip": {"name": "ONE TIP"}})
    recs = topfive_today()
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    now = NOW + timedelta(minutes=30)      # C-025 is under 2 hours away
    code, summary = ys.replan(PROFILE, now=now, api=api, out=env["out"])
    assert code == 0, env["lines"]
    d = dates()
    days = [(12, 13 + i) for i in range(19)] + [(1, 1)]
    for n, (m, day) in enumerate(days, start=1):
        assert d["C-%03d-one-tip-%02d" % (25 + n, n)] == noon(m, day, 2027 if m == 1 else 2026)
    assert d["C-025-then-what"] == noon(12, 12)
    assert len(api.updates) == 17


def test_a_locked_first_item_stays_and_the_rest_fill_around_it(env):
    set_overlay(env, item_prefix="C", series_groups={"one-tip": {"name": "ONE TIP"}})
    recs = [tip(2, noon(12, 13)), tip(1, noon(12, 14)), tip(3, noon(12, 15))]
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    now = datetime(2026, 12, 13, 11, 0, tzinfo=PT)    # tip 2 publishes in 1 hour
    ys.replan(PROFILE, now=now, api=api, out=env["out"])
    d = dates()
    assert d["C-027-one-tip-02"] == noon(12, 13)
    assert (d["C-026-one-tip-01"], d["C-028-one-tip-03"]) == (noon(12, 14), noon(12, 15))
    assert api.updates == []


def test_replan_in_order_is_a_no_op_with_no_google(env):
    seed([tos(1, 25), tos(2, 26), item("TH-045-tos-full-story", noon(12, 27),
                                       series_key="tos", part="full")])
    code, summary = ys.replan(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and summary["moves"] == []
    assert quota_entries() == [] and usage_lines(env) == []


def test_a_plain_item_between_series_keeps_its_relative_order(env):
    # Plain 30, series A at 31-32, plain 33, series B at 34-35 - dated scrambled.
    recs = [item("TH-030-plain", noon(12, 20)),
            item("TH-031-a-1-x", noon(12, 24), series_key="a", series_name="A", part=1),
            item("TH-032-a-2-x", noon(12, 21), series_key="a", series_name="A", part=2),
            item("TH-033-plain", noon(12, 22)),
            item("TH-034-b-1-x", noon(12, 23), series_key="b", series_name="B", part=1),
            item("TH-035-b-2-x", noon(12, 25), series_key="b", series_name="B", part=2)]
    seed(recs)
    plan = ys.plan_replan(state(), cfg(), NOW)
    final = dates()
    for i, _o, n in plan:
        final[i] = n
    order = [i for i, _d in sorted(final.items(), key=lambda kv: kv[1])]
    assert order == ["TH-030-plain", "TH-031-a-1-x", "TH-032-a-2-x", "TH-033-plain",
                     "TH-034-b-1-x", "TH-035-b-2-x"]


def test_replan_dry_run_lists_moves_and_units_and_calls_nothing(env):
    recs = teratoma_today()
    seed(recs)
    before = dates()
    code, summary = ys.replan(PROFILE, dry_run=True, now=NOW, api=NoGoogle(), out=env["out"])
    # D-064: the two full stories keep their dates (long lane), so 6 moves.
    assert code == 0 and len(summary["moves"]) == 6 and summary["units"] == 302
    assert dates() == before and quota_entries() == []
    assert any("WOULD MOVE: TH-034-tos-5-youre-up-next" in x for x in env["lines"])


def test_replan_over_budget_refuses_and_makes_no_call(env):
    recs = teratoma_today()
    seed(recs)
    spend_today(10000 - 1500 - 300)        # 300 left above the reserve; 302 needed
    before = dates()
    code, summary = ys.replan(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "302" in summary["refused"]
    assert dates() == before
    assert quota_entries() == [] and usage_lines(env) == []


# ── 2. move_dates ───────────────────────────────────────────────────────────

def test_move_keeps_every_writable_status_field(env):
    recs = [tos(1, 25)]
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    api.videos["v030"]["status"]["containsSyntheticMedia"] = True
    code, summary = ys.move_dates(PROFILE, [(recs[0]["id"], noon(12, 27))], now=NOW,
                                  api=api, out=env["out"])
    assert code == 0
    part, vid, body = api.updates[0]
    assert (part, vid) == ("status", "v030")
    assert body == {"privacyStatus": "private", "publishAt": noon(12, 27),
                    "license": "youtube", "embeddable": True, "publicStatsViewable": True,
                    "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True}
    assert any(x.startswith("  MOVED: TH-030") for x in env["lines"])


def test_move_of_a_not_uploaded_item_is_state_only(env):
    seed([item("TH-040-plain", noon(12, 28), status=yt.QUEUED)])
    code, summary = ys.move_dates(PROFILE, [("TH-040-plain", noon(12, 29))], now=NOW,
                                  api=NoGoogle(), out=env["out"])
    assert code == 0 and dates()["TH-040-plain"] == noon(12, 29) and summary["units"] == 0


@pytest.mark.parametrize("case,match", [
    ("target_soon", "under 2 hours away"),
    ("item_soon", "publishes within 2 hours"),
    ("public", "is public"),
    ("clash", "would share the slot"),
    ("twice", "moved twice"),
])
def test_move_refusals_come_before_any_call(env, case, match):
    soon = yt.utc_z(NOW + timedelta(minutes=90))
    recs = [tos(1, 25), tos(2, 26), item("TH-020-plain", soon),
            item("TH-016-plain", yt.utc_z(NOW - timedelta(days=1)))]
    seed(recs)
    moves = {"target_soon": [(recs[0]["id"], soon)],
             "item_soon": [("TH-020-plain", noon(12, 29))],
             "public": [("TH-016-plain", noon(12, 29))],
             "clash": [(recs[0]["id"], noon(12, 26))],
             "twice": [(recs[0]["id"], noon(12, 29)), (recs[0]["id"], noon(12, 30))]}[case]
    before = dates()
    code, summary = ys.move_dates(PROFILE, moves, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and match in summary["refused"]
    assert dates() == before and quota_entries() == []


def test_a_swap_is_not_a_clash(env):
    recs = [tos(1, 26), tos(2, 25)]
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    code, _s = ys.move_dates(PROFILE, [(recs[0]["id"], noon(12, 25)),
                                       (recs[1]["id"], noon(12, 26))], now=NOW, api=api,
                             out=env["out"])
    assert code == 0 and len(api.updates) == 2


def test_youtube_saying_public_refuses_the_whole_batch(env):
    recs = [tos(1, 26), tos(2, 25)]
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    api.videos["v031"]["status"]["privacyStatus"] = "public"
    code, summary = ys.move_dates(PROFILE, [(recs[0]["id"], noon(12, 25)),
                                            (recs[1]["id"], noon(12, 26))],
                                  now=NOW, api=api, out=env["out"])
    assert code == yt.EXIT_REFUSED and "public on YouTube" in summary["refused"]
    assert api.updates == [] and state().get("move_batch") is None


def test_move_over_budget_refuses_before_any_call_and_use_reserve_lifts_it(env):
    recs = [tos(1, 26), tos(2, 25)]
    seed(recs)
    spend_today(10000 - 1500 - 50)
    moves = [(recs[0]["id"], noon(12, 25)), (recs[1]["id"], noon(12, 26))]
    code, summary = ys.move_dates(PROFILE, moves, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "kept for comments" in summary["refused"]
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    assert ys.move_dates(PROFILE, moves, now=NOW, api=api, out=env["out"],
                         use_reserve=True)[0] == 0


def test_a_stopped_batch_leaves_a_gap_and_replan_finishes_it(env):
    recs = teratoma_today()
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    api.fail_update_at = 3
    code, summary = ys.replan(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == yt.EXIT_ERROR and summary["stopped"]["item"]
    assert len(summary["moved"]) == 2
    st = state()
    assert st["move_batch"] and sum(m["done"] for m in st["move_batch"]["moves"]) == 2
    # The two moves made were the two latest new dates: Jan 4 (ns 5) and Jan 2
    # (ns 4). In a reorder those dates are still held by items yet to move, so
    # a stop can leave a shared day; the batch's original dates are what the
    # rerun plans from (DEC-093). The full stories are long videos and never
    # move in a replan (D-064).
    assert dates()["TH-039-ns-5-214"] == noon(1, 4, 2027)
    assert dates()["TH-046-ns-full-story"] == noon(1, 3, 2027)
    # move_dates alone refuses while a batch is unfinished.
    code, s2 = ys.move_dates(PROFILE, [("TH-020-plain", noon(2, 1, 2027))], now=NOW,
                             api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "youtube-replan" in s2["refused"]
    api.fail_update_at = None
    code, summary = ys.replan(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    d = dates()
    assert d["TH-034-tos-5-youre-up-next"] == noon(12, 29)
    assert d["TH-045-tos-full-story"] == noon(1, 5, 2027)
    assert d["TH-035-ns-1-graveyard"] == noon(12, 30)
    assert len(set(d.values())) == len(d)
    assert state()["move_batch"] is None


# ── 4. links ────────────────────────────────────────────────────────────────

TH_DESC = ("Some story.\n\nTerms of Service, part %d of 5. A Teratoma House horror series.\n"
           "Watch all five parts as one video: [LINK FULL VIDEO]\n\nNow let me back in.")


def linked_teratoma():
    """Teratoma with link placeholders, each full story on its Part 1's day
    (D-064: a link fills only to a video public by the time the linker is)."""
    recs = teratoma_today()
    for r in recs:
        if r["id"] == "TH-045-tos-full-story":
            r["publish_at"] = noon(12, 25)
        if r["id"] == "TH-046-ns-full-story":
            r["publish_at"] = noon(12, 29)
        if r.get("series_key") and r.get("part") != "full":
            r["description"] = TH_DESC % r["part"]
            r["pinned_comment"] = ("Part %d: [LINK NEXT PART]\nThe full story in one video: "
                                   "[LINK FULL VIDEO]" % (r["part"] + 1))
    return recs


def test_fill_links_fills_the_ten_descriptions_and_keeps_tags(env):
    recs = linked_teratoma()
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    code, summary = ys.fill_links(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert len(summary["filled"]) == 10 and summary["units"] == 500
    st = state()["items"]
    for r in recs:
        if not (r.get("series_key") and r.get("part") != "full"):
            continue
        full = "v045" if r["series_key"] == "tos" else "v046"
        rec = st[r["id"]]
        assert "Watch all five parts as one video: https://youtu.be/%s" % full in rec["description"]
        assert yt.LINK_MARK not in rec["description"]
        snippet = api.videos[r["video_id"]]["snippet"]
        assert snippet == {"title": r["title"], "description": rec["description"],
                           "tags": r["tags"], "categoryId": "27"}
        assert rec.get("unresolved_links") is None
    # Pinned text is filled in state only. NEXT PART goes public a day later,
    # so it waits until that part is public (D-064 L2); never after part 5.
    assert st["TH-030-tos-1-the-driver-doesnt-leave"]["pinned_comment"] == (
        "Part 2: [LINK NEXT PART]\nThe full story in one video: https://youtu.be/v045")
    assert "[LINK NEXT PART]" in st["TH-034-tos-5-youre-up-next"]["pinned_comment"]
    assert all(u[0] == "snippet" for u in api.updates) and len(api.updates) == 10
    # A rerun has nothing left to send.
    api2 = SeriesApi(env)
    assert ys.fill_links(PROFILE, now=NOW, api=api2, out=env["out"])[1]["filled"] == []
    assert api2.calls == []


def test_fill_links_unresolved_and_state_only(env):
    recs = [tos(1, 25, description=TH_DESC % 1),
            tos(2, 26, status=yt.QUEUED, description=TH_DESC % 2 + " [LINK PART 1]")]
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    code, summary = ys.fill_links(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0
    st = state()["items"]
    # No full story uploaded: the full-video link stays, recorded.
    assert st[recs[0]["id"]]["unresolved_links"] == ["[LINK FULL VIDEO]"]
    assert api.updates == []
    # The queued part: state only, part 1's link filled.
    assert "https://youtu.be/v030" in st[recs[1]["id"]]["description"]
    assert recs[1]["id"] in summary["state_only"]


def test_fill_links_stops_before_the_reserve(env):
    recs = linked_teratoma()
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    spend_today(10000 - 1500 - 151)     # identity check + 3 updates fit
    code, summary = ys.fill_links(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0 and summary["stopped"]["quota"]
    assert len(summary["filled"]) == 3
    assert yt.quota_used(yt.load_quota(PROFILE), yt.quota_day(NOW)) <= 8500
    # The three soonest went first.
    assert summary["filled"][0] == "TH-030-tos-1-the-driver-doesnt-leave"


def test_upload_fills_what_it_can_and_records_the_rest(env):
    from test_youtube_channel import FakeApi as UploadApi
    folder = copy_folder(env, "TH-034-tos-5-youre-up-next")
    # The full story goes public with part 5 (D-064), so its link may go in.
    full = item("TH-045-tos-full-story", noon(12, 29), series_key="tos", part="full",
                series_name="Terms of Service")
    part4 = tos(4, 28)
    seed([part4, full, tos(5, 29, status=yt.QUEUED, source_folder=folder,
                           media_path=os.path.join(folder, "TH-034-tos-5-youre-up-next-vertical-post.mp4"),
                           description="Watch: [LINK FULL VIDEO] then [LINK NEXT PART]")])
    yt.write_marker(yt.marker_path(cfg()), {"teratomahouse"})
    api = UploadApi(channel=OURS, ids=["NEW5"])
    code, summary = yt.schedule(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    body = api.uploads[0][1]
    assert body["snippet"]["description"] == \
        "Watch: https://youtu.be/v045 then [LINK NEXT PART]"
    assert body["status"]["privacyStatus"] == "private"
    rec = state()["items"]["TH-034-tos-5-youre-up-next"]
    assert rec["unresolved_links"] == ["[LINK NEXT PART]"]


def test_guard_removes_a_placeholder_line_3_hours_out(env):
    soon = yt.utc_z(NOW + timedelta(hours=2, minutes=50))
    rec = item("TH-030-tos-1-x", soon, series_key="tos", part=1,
               description="Story.\nWatch all five: [LINK FULL VIDEO]\n\n#horror")
    later = item("TH-031-tos-2-x", noon(12, 26), series_key="tos", part=2,
                 description="Two.\nWatch: [LINK FULL VIDEO]")
    seed([rec, later])
    api = SeriesApi(env)
    scheduled_on_server(api, [rec, later])
    spend_today(10000 - 100)     # inside the reserve: the guard may still spend
    removed = ys.guard_links(PROFILE, now=NOW, api=api, out=env["out"])
    assert removed == ["TH-030-tos-1-x"]
    assert api.videos["v030"]["snippet"]["description"] == "Story.\n\n#horror"
    assert api.videos["v030"]["snippet"]["tags"] == rec["tags"]
    st = state()["items"]
    assert st["TH-030-tos-1-x"]["link_unresolved_removed"][0]["lines"] == [
        "Watch all five: [LINK FULL VIDEO]"]
    assert yt.LINK_MARK in st["TH-031-tos-2-x"]["description"]   # not due yet
    assert any(x.startswith("  link_unresolved_removed: TH-030") for x in env["lines"])


def test_guard_with_nothing_due_makes_no_call(env):
    seed([item("TH-030-tos-1-x", noon(12, 25), description="[LINK FULL VIDEO]")])
    assert ys.guard_links(PROFILE, now=NOW, api=NoGoogle(), out=env["out"]) == []
    assert quota_entries() == []


def test_no_path_makes_a_video_public_with_a_placeholder(env):
    """A video whose link never resolves, followed from upload to publish:
    every status any path sends is private, and by its publish time the
    description on YouTube holds no ``[LINK``."""
    publish = noon(12, 20)
    recs = [tos(1, 20, description="One.\nFull: [LINK FULL VIDEO]"), tos(2, 21),
            item("TH-040-plain", noon(12, 22))]
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)
    when = yt.parse_instant(publish)
    # Daily run the morning before, then the 15-minute engage checks up to it.
    for t in [when - timedelta(hours=30), when - timedelta(hours=6)] + \
             [when - timedelta(minutes=m) for m in range(240, -1, -15)]:
        ys.fill_links(PROFILE, now=t, api=api, out=env["out"])
        ys.guard_links(PROFILE, now=t, api=api, out=env["out"])
        ys.replan(PROFILE, now=t, api=api, out=env["out"])
        ys.sync_playlists(PROFILE, now=t, api=api, out=env["out"])
        server = api.videos["v030"]
        if t >= when:
            assert yt.LINK_MARK not in server["snippet"]["description"]
    assert yt.LINK_MARK not in api.videos["v030"]["snippet"]["description"]
    for part, _vid, body in api.updates:
        if part == "status":
            assert body["privacyStatus"] == "private"


def test_the_daily_schedule_command_runs_fill_links_after_schedule(monkeypatch):
    import run_scheduled_posts as rsp
    order = []
    monkeypatch.setattr(rsp.ys, "apply_priorities",
                        lambda p, **k: (order.append(("priority", p)), (0, {}))[1])
    monkeypatch.setattr(rsp.yt, "schedule",
                        lambda p, **k: (order.append(("schedule", p)), (0, {}))[1])
    monkeypatch.setattr(rsp.ys, "fill_links",
                        lambda p, **k: (order.append(("links", p)), (0, {}))[1])
    monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", "youtube-schedule",
                                      "--profile", "topfive"])
    assert rsp.main() == 0
    assert order == [("priority", "topfive"), ("schedule", "topfive"),
                     ("links", "topfive")]


# ── 5. playlists ────────────────────────────────────────────────────────────

def series_state():
    return [tos(1, 25), tos(2, 26), tos(3, 27), tos(4, 28), tos(5, 29),
            item("TH-045-tos-full-story", noon(12, 30), series_key="tos",
                 series_name="Terms of Service", part="full"),
            ns(1, 31), ns(2, 1, 1, 2027, status=yt.QUEUED)]


def test_playlists_created_in_order_with_the_full_story_last(env):
    seed(series_state())
    api = SeriesApi(env)
    code, summary = ys.sync_playlists(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    assert [c for c in api.calls if c[0] == "playlists.insert"] == [
        ("playlists.insert", "Terms of Service", "public"),
        ("playlists.insert", "Night Shift", "public")]
    tos_pl = state()["playlists"]["tos"]["playlist_id"]
    assert api.playlists[tos_pl]["items"] == ["v030", "v031", "v032", "v033", "v034", "v045"]
    positions = [c[3] for c in api.calls if c[0] == "playlistItems.insert" and c[1] == tos_pl]
    assert positions == [0, 1, 2, 3, 4, 5]
    ns_pl = state()["playlists"]["ns"]["playlist_id"]
    assert api.playlists[ns_pl]["items"] == ["v035"]      # part 2 not uploaded
    assert summary["playlists"]["tos"]["title"] == "Terms of Service"


def test_a_playlist_made_this_run_is_not_read(env):
    """Live 2026-12-12: playlistItems.list on a playlist made seconds earlier
    answered 404 playlistNotFound. A new playlist is empty; it is not read."""
    seed(series_state()[:6])
    api = SeriesApi(env)
    real = api.playlist_page

    def not_yet(service, playlist_id, page_token=None):
        if playlist_id in api.playlists and not api.playlists[playlist_id]["items"]:
            raise youtube_api.YouTubeApiError(
                "playlistItems.list failed (HTTP 404): playlistNotFound", status=404)
        return real(service, playlist_id, page_token)
    api.playlist_page = not_yet
    code, summary = ys.sync_playlists(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0, env["lines"]
    pid = state()["playlists"]["tos"]["playlist_id"]
    assert api.playlists[pid]["items"] == ["v030", "v031", "v032", "v033", "v034", "v045"]
    assert not any(c[0] == "playlistItems.list" for c in api.calls if isinstance(c, tuple))


def test_playlists_rerun_inserts_nothing(env):
    seed(series_state())
    api = SeriesApi(env)
    ys.sync_playlists(PROFILE, now=NOW, api=api, out=env["out"])
    n = len(api.writes())
    code, summary = ys.sync_playlists(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0 and summary["inserted"] == [] and len(api.writes()) == n


def test_playlists_partial_rerun_inserts_the_missing_at_their_positions(env):
    seed(series_state())
    st = state()
    st["playlists"] = {"tos": {"playlist_id": "PLX", "title": "My renamed list"}}
    yt.save_state(PROFILE, st)
    api = SeriesApi(env)
    api.playlists["PLX"] = {"title": "My renamed list", "items": ["v030", "v032"]}
    api.next_playlist = 5
    ys.sync_playlists(PROFILE, now=NOW, api=api, out=env["out"])
    assert api.playlists["PLX"]["items"] == ["v030", "v031", "v032", "v033", "v034", "v045"]
    inserted = [(c[2], c[3]) for c in api.calls
                if c[0] == "playlistItems.insert" and c[1] == "PLX"]
    assert inserted == [("v031", 1), ("v033", 3), ("v034", 4), ("v045", 5)]
    # The stored id is used and never retitled.
    assert state()["playlists"]["tos"]["title"] == "My renamed list"
    assert not any(c[0] == "playlists.insert" and c[1] == "Terms of Service"
                   for c in api.calls)


def test_playlists_find_one_by_title_instead_of_creating(env):
    seed(series_state()[:6])
    api = SeriesApi(env)
    api.playlists["PLOLD"] = {"title": "Terms of Service", "items": ["v031"]}
    ys.sync_playlists(PROFILE, now=NOW, api=api, out=env["out"])
    assert state()["playlists"]["tos"]["playlist_id"] == "PLOLD"
    assert not any(c[0] == "playlists.insert" for c in api.calls)
    # A found playlist is read first: what it holds is not inserted again.
    assert api.playlists["PLOLD"]["items"] == ["v030", "v031", "v032", "v033", "v034", "v045"]


def test_playlists_dry_run_calls_nothing(env):
    seed(series_state())
    code, summary = ys.sync_playlists(PROFILE, dry_run=True, now=NOW, api=NoGoogle(),
                                      out=env["out"])
    assert code == 0 and quota_entries() == []
    assert any("would find or create a public playlist 'Terms of Service'" in x
               for x in env["lines"])


def test_playlists_stop_at_the_reserve(env):
    seed(series_state())
    spend_today(10000 - 1500 - 120)
    api = SeriesApi(env)
    code, summary = ys.sync_playlists(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0 and summary["stopped"]["quota"]
    assert yt.quota_used(yt.load_quota(PROFILE), yt.quota_day(NOW)) <= 8500


def test_one_tip_group_gets_one_playlist_in_number_order(env):
    set_overlay(env, item_prefix="C", series_groups={"one-tip": {"name": "ONE TIP"}})
    recs = topfive_today()
    seed(recs)
    api = SeriesApi(env)
    ys.sync_playlists(PROFILE, now=NOW, api=api, out=env["out"])
    pid = state()["playlists"]["one-tip"]["playlist_id"]
    assert api.playlists[pid]["title"] == "ONE TIP"
    assert api.playlists[pid]["items"] == ["v%03d" % (25 + n) for n in range(1, 21)]


# ── 6. pinned-comment drafts ────────────────────────────────────────────────

def ytstore():
    return post_store.PostStore(profile_name=PROFILE, platform="youtube")


def public_on_server(api, recs):
    scheduled_on_server(api, recs)
    for r in recs:
        api.videos[r["video_id"]]["status"]["privacyStatus"] = "public"


def test_a_public_video_gets_one_unapproved_pinned_draft(env):
    # Both targets are public by now (D-064 L2: a link goes in once it works).
    part1 = tos(1, 10, pinned_comment="Part 2: [LINK PART 2]\nFull: [LINK FULL VIDEO]")
    recs = [part1, tos(2, 11), item("TH-045-tos-full-story", noon(12, 10), series_key="tos",
                                    part="full", series_name="Terms of Service")]
    seed(recs)
    api = SeriesApi(env)
    public_on_server(api, recs[:1])
    code, summary = ys.create_pinned_drafts(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == 0 and summary["created"] == [part1["id"]]
    rec = ytstore().get("pinned:v030")
    assert rec["status"] == post_store.GENERATED
    assert rec["comment"] == "Part 2: https://youtu.be/v031\nFull: https://youtu.be/v045"
    assert rec["youtube"]["kind"] == "pinned" and not post_store.is_approved(rec)
    # Never re-added, whatever its state.
    rec["status"] = post_store.TRASH
    s = ytstore()
    s.posts["pinned:v030"] = rec
    s.save()
    code, summary = ys.create_pinned_drafts(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert summary["created"] == [] and ytstore().get("pinned:v030")["status"] == post_store.TRASH


def test_pinned_waits_until_youtube_says_public(env):
    recs = [tos(1, 11, pinned_comment="Hello")]
    seed(recs)
    api = SeriesApi(env)
    scheduled_on_server(api, recs)          # still private
    code, summary = ys.create_pinned_drafts(PROFILE, now=NOW, api=api, out=env["out"])
    assert summary["waiting"] == [recs[0]["id"]] and ytstore().get("pinned:v030") is None


def test_pinned_before_its_publish_time_makes_no_call(env):
    seed([tos(1, 25, pinned_comment="Hello")])
    code, summary = ys.create_pinned_drafts(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and quota_entries() == []


def test_pinned_unresolved_waits_3_days_then_drops_the_lines(env):
    recs = [tos(1, 10, pinned_comment="Part 2: [LINK PART 2]\nThanks for watching.")]
    seed(recs)
    api = SeriesApi(env)
    public_on_server(api, recs)
    _c, summary = ys.create_pinned_drafts(PROFILE, now=NOW, api=api, out=env["out"])
    assert summary["waiting"] == [recs[0]["id"]]
    later = NOW + timedelta(days=1, hours=2)        # 3 days after Dec 10 noon
    _c, summary = ys.create_pinned_drafts(PROFILE, now=later, api=api, out=env["out"])
    assert ytstore().get("pinned:v030")["comment"] == "Thanks for watching."


def test_morning_creates_pinned_drafts(monkeypatch):
    from linkedin_automation import youtube_engage as ye
    seen = []
    monkeypatch.setattr(ye, "engage_config", lambda p: type("C", (), {"auto_run": True})())
    monkeypatch.setattr(ye, "grow_watch_list", lambda p, **k: (0, {}))
    monkeypatch.setattr(ye, "find", lambda p, **k: (0, {}))
    monkeypatch.setattr(ye.ys, "create_pinned_drafts",
                        lambda p, **k: (seen.append(p), (0, {"created": []}))[1])
    monkeypatch.setattr(ye, "morning_limits", lambda *a: ({"video": 0, "reply": 0}, {
        "cap": 10, "video_target": 12, "waiting_videos": 0, "waiting_replies": 0,
        "approved_videos": 0, "approved_replies": 0, "reply_target": 5}))
    monkeypatch.setattr(ye, "load_ledger", lambda p: {})
    monkeypatch.setattr(ye, "load_store", lambda p: None)
    monkeypatch.setattr(ye, "draft", lambda p, **k: (0, {}))
    code, summary = ye.morning(PROFILE, now=NOW, out=lambda x: None)
    assert code == 0 and seen == [PROFILE]


# ── 7. the Studio checklist ─────────────────────────────────────────────────

def test_studio_checklist_lists_pins_and_related_and_keeps_ticks(env):
    recs = [tos(1, 25), tos(2, 26), tos(3, 27, status=yt.QUEUED),
            item("TH-045-tos-full-story", noon(12, 30), series_key="tos", part="full",
                 series_name="Terms of Service")]
    seed(recs)
    s = ytstore()
    pinned = ys.pinned_record(dict(recs[0]), "Part 2: x", cfg(), NOW)
    pinned.update(status=post_store.COMMENTED)
    pinned["youtube"]["comment_id"] = "CMT1"
    s.posts[pinned["key"]] = pinned
    s.save()
    c = ys.studio_checklist(PROFILE)
    assert [p["url"] for p in c["pins"]] == ["https://studio.youtube.com/video/v030/comments"]
    assert [(r["item_id"], r["full_story_title"]) for r in c["related"]] == [
        ("TH-030-tos-1-the-driver-doesnt-leave", "Title of TH-045-tos-full-story"),
        ("TH-031-tos-2-launch-requirements", "Title of TH-045-tos-full-story")]
    assert c["related"][0]["url"] == "https://studio.youtube.com/video/v030/edit"
    ys.set_checklist(PROFILE, "related:v030", True, now=NOW)
    c = ys.studio_checklist(PROFILE)
    assert c["related"][0]["done"] and not c["related"][1]["done"]
    ys.set_checklist(PROFILE, "related:v030", False, now=NOW)
    assert not ys.studio_checklist(PROFILE)["related"][0]["done"]
    with pytest.raises(yt.YouTubeRefused):
        ys.set_checklist(PROFILE, "../evil", True)


# ── the dashboard ───────────────────────────────────────────────────────────

@pytest.fixture
def client(env, monkeypatch):
    from linkedin_automation import dashboard
    dashboard.app.config["TESTING"] = True
    for name in ("panel_view", "replan"):
        real = getattr(ys, name)
        monkeypatch.setattr(ys, name, (lambda r: lambda p, *a, **k: r(
            p, *a, **dict(k, now=k.get("now", NOW))))(real))
    monkeypatch.setattr(yt, "publishing_view", lambda p, now=None: {"configured": True})
    return dashboard.app.test_client()


def test_dashboard_view_shows_series_out_of_order(client):
    seed(teratoma_today())
    d = client.get("/api/youtube/%s/publishing" % PROFILE).get_json()
    assert len(d["series"]["out_of_order"]) == 6 and d["series"]["move_units"] == 302


def test_dashboard_fix_order_needs_dry_run_or_confirm(client):
    seed(teratoma_today())
    r = client.post("/api/youtube/%s/publishing/replan" % PROFILE, json={})
    assert r.status_code == 400
    r = client.post("/api/youtube/%s/publishing/replan" % PROFILE, json={"dry_run": True})
    body = r.get_json()
    assert r.status_code == 200 and len(body["moves"]) == 6 and body["units"] == 302
    assert quota_entries() == []


def test_dashboard_checklist_tick(client):
    seed([])
    r = client.post("/api/youtube/%s/publishing/checklist" % PROFILE,
                    json={"key": "pin:abc", "done": True})
    assert r.status_code == 200 and "pin:abc" in ys.load_checklist(PROFILE)["done"]
    r = client.post("/api/youtube/%s/publishing/checklist" % PROFILE,
                    json={"key": "pin:abc", "done": "yes"})
    assert r.status_code == 400
