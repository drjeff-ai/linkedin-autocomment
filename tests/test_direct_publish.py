"""D-065 P1: direct channels, their queue and the due-post sender.

The publisher is a fake injected through ``publisher_factory``, so nothing
leaves the machine (the suite's socket guard would fail the test if it did).
Times are fixed; 2036-11-03 is a Monday in PST (UTC-8).
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from linkedin_automation import channels  # noqa: E402
from linkedin_automation import csv_pipeline as cp  # noqa: E402
from linkedin_automation import direct_publish as dp  # noqa: E402
from linkedin_automation import platforms  # noqa: E402
from linkedin_automation import post_drain  # noqa: E402
from linkedin_automation import profile_manager as pm  # noqa: E402
from linkedin_automation import publisher_lock  # noqa: E402
from linkedin_automation import social_mirror  # noqa: E402
from linkedin_automation import topical_posts  # noqa: E402
from linkedin_automation import topup  # noqa: E402

PROFILE = "brand"
HANDLE = "brand.bsky.social"
PW_ENV = "BLUESKY_APP_PASSWORD_BRAND"
# 07:00 PST on Mon 2036-11-03.
NOW = datetime(2036, 11, 3, 15, 0, tzinfo=timezone.utc)


def row(i, date="2036-11-03", window="06:00-06:01", text=None, **extra):
    r = {"date": date, "time_window": window,
         "post_text": text or "Post number %d." % i, "topic": "", "tags": "",
         "image_path": "", "first_comment_link": ""}
    r.update(extra)
    return r


class FakePublisher(object):
    def __init__(self, fail=()):
        self.sent = []
        self.fail = set(fail)

    def publish(self, body, r):
        self.sent.append(body)
        if body in self.fail:
            raise dp.DirectPublishError("platform said no")
        n = len(self.sent)
        return {"post_id": "at://did/app.bsky.feed.post/r%d" % n,
                "url": "https://bsky.app/profile/%s/post/r%d" % (HANDLE, n)}


class World(object):
    def __init__(self, monkeypatch, platform=platforms.BLUESKY):
        self.platform = platform
        self.overlay = {"publisher": channels.BLUESKY_API,
                        "bluesky_handle": HANDLE,
                        "bluesky_app_password_env": PW_ENV}
        self.section = {"platforms": {platform: self.overlay}}
        self.publisher = FakePublisher()
        self.built = 0
        monkeypatch.setenv("POST_TIMEZONE", "America/Los_Angeles")
        monkeypatch.setenv(PW_ENV, "app-pass-xxxx")
        monkeypatch.setenv(pm.PRODUCTION_IDENTITY_SLUGS_ENV, "someone.else")
        monkeypatch.delenv("LINKEDIN_ALLOW_PRODUCTION", raising=False)
        monkeypatch.setattr(pm, "get_profile_config",
                            lambda name=None: {"scheduled_posting": self.section})

    def factory(self, channel, profile, overlay, env, now):
        self.built += 1
        return self.publisher

    def state(self):
        return cp.PipelineState(profile_name=PROFILE, platform=self.platform)

    def put(self, r, status=dp.SCHEDULED, due_at=None):
        st = self.state()
        k = cp.row_key(r, self.platform)
        fields = {"status": status, "row": dict(r), "errors": []}
        if due_at is not None:
            fields["due_at"] = due_at
        st.update(k, **fields)
        return k

    def run(self, dry_run=False, now=NOW):
        lines = []
        code, summary = dp.post_due(PROFILE, self.platform, dry_run=dry_run,
                                    now=now, out=lines.append,
                                    publisher_factory=self.factory)
        return code, summary, lines


def z(dt):
    return dt.isoformat().replace("+00:00", "Z")


@pytest.fixture
def w(monkeypatch):
    return World(monkeypatch)


# ── declarations ────────────────────────────────────────────────────────────

def test_direct_channels_are_declared_and_never_in_the_buffer_registry():
    assert set(channels.DIRECT) == {"bluesky", "threads"}
    assert not set(channels.DIRECT) & set(channels.REGISTRY)
    b, t = channels.DIRECT["bluesky"], channels.DIRECT["threads"]
    assert b.publisher == "bluesky_api" and t.publisher == "threads_api"
    assert b.text_limit.unit == channels.GRAPHEMES and b.text_limit.maximum == 300
    assert b.text_limit.url_cost is None
    assert t.text_limit.maximum == 500
    assert b.link_placement == t.link_placement == channels.BODY
    assert b.alt_text_column == "alt_text" and b.thread_column == "thread"
    assert b.image_max_bytes == 1000000
    assert channels.resolve("bluesky") is b and channels.resolve("threads") is t
    # YouTube still gets the old else-branch.
    assert channels.resolve("youtube") == channels.undeclared("youtube")


def test_row_keys_of_existing_channels_do_not_move():
    # Captured from main at b4f49bf with the same rows (D-065 gate).
    rows = {
        "linkedin": {"date": "2036-11-03", "time_window": "morning",
                     "post_text": "Hello LinkedIn.", "topic": "", "tags": "#a",
                     "image_path": "", "first_comment_link": "https://example.test/a"},
        "x": {"date": "2036-11-03", "time_window": "evening",
              "post_text": "Hello X \U0001F600", "topic": "", "tags": "",
              "image_path": "", "link": "https://example.test/x"},
        "pinterest": {"date": "2036-11-04", "time_window": "afternoon",
                      "post_text": "Pin.", "topic": "", "tags": "",
                      "image_path": "pixel.png", "link": "https://example.test/p",
                      "title": "T", "board": "B", "alt_text": "alt"},
    }
    assert {p: cp.row_key(r, p) for p, r in rows.items()} == {
        "linkedin": "122d9f566440805c", "x": "55f1f7986e78581d",
        "pinterest": "8c9ddb0e736535ed"}


@pytest.mark.parametrize("text,count", [
    ("hello", 5),
    ("e\u0301", 1),                                  # e + combining acute
    ("\U0001F44D\U0001F3FD", 1),                     # thumbs up, skin tone
    ("\U0001F468\u200d\U0001F469\u200d\U0001F467", 1),  # family ZWJ sequence
    ("\U0001F1FA\U0001F1F8\U0001F1EC\U0001F1E7", 2),   # two flags
    ("\u2764\ufe0f", 1),                             # heart + VS16
    ("a\r\nb", 3),
    ("", 0),
])
def test_grapheme_count(text, count):
    assert cp.grapheme_count(text) == count


def test_bluesky_limit_counts_graphemes_and_full_urls():
    ok = "\U0001F44D\U0001F3FD" * 300          # 600 code points, 300 graphemes
    assert cp.text_limit_problem(ok, "bluesky") is None
    assert "too long for Bluesky: 301" in cp.text_limit_problem(ok + "a", "bluesky")
    # A URL counts its length: 280 letters plus a 30-character link is over.
    body = cp.compose_for_platform("a" * 280, "", "https://example.test/" + "p" * 9,
                                   "bluesky")
    assert body.endswith("\n\nhttps://example.test/ppppppppp")
    assert cp.text_limit_problem(body, "bluesky")
    assert cp.text_limit_problem("a" * 500, "threads") is None
    assert "too long for Threads" in cp.text_limit_problem("a" * 501, "threads")


def test_validate_row_checks_the_thread_reply_and_image_size(tmp_path):
    big = tmp_path / "big.png"
    big.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 1000001)
    r = row(1, date="2036-11-04", thread="b" * 301, image_path=str(big),
            alt_text="x")
    problems = cp.validate_row(r, now=NOW, platform="bluesky")
    assert any("(the thread reply)" in p for p in problems)
    assert any("1000000-byte limit" in p for p in problems)
    small = tmp_path / "small.png"
    small.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 100)
    assert cp.validate_row(row(1, date="2036-11-04", thread="fine",
                               image_path=str(small)),
                           now=NOW, platform="bluesky") == []


# ── the sender ──────────────────────────────────────────────────────────────

def test_due_rows_are_sent_in_order_and_not_due_rows_wait(w):
    late = w.put(row(1), due_at=z(NOW - timedelta(minutes=30)))
    early = w.put(row(2), due_at=z(NOW - timedelta(hours=2)))
    exact = w.put(row(3), due_at=z(NOW))
    future = w.put(row(4), due_at=z(NOW + timedelta(minutes=1)))
    code, summary, lines = w.run()
    assert code == dp.EXIT_OK
    assert summary["sent"] == [early, late, exact]
    assert w.publisher.sent == ["Post number 2.", "Post number 1.", "Post number 3."]
    st = w.state()
    assert st.rows[early]["status"] == dp.SENT
    assert st.rows[early]["url"].startswith("https://bsky.app/profile/")
    assert st.rows[early]["post_id"].startswith("at://")
    assert st.rows[future]["status"] == dp.SCHEDULED
    assert summary["waiting"] == 1
    assert lines[-1].endswith("sent 3, missed 0, errors 0, not due yet 1")
    # A second run sends nothing again.
    w.publisher.sent.clear()
    code, summary, _ = w.run()
    assert summary["sent"] == [] and w.publisher.sent == []


def test_a_row_over_six_hours_late_is_missed_not_posted(w):
    missed = w.put(row(1), due_at=z(NOW - timedelta(hours=6, seconds=1)))
    edge = w.put(row(2), due_at=z(NOW - timedelta(hours=6)))
    code, summary, lines = w.run()
    assert code == dp.EXIT_ERROR
    assert summary["missed"] == [missed] and summary["sent"] == [edge]
    assert w.publisher.sent == ["Post number 2."]
    st = w.state()
    assert st.rows[missed]["status"] == dp.ERROR
    assert st.rows[missed]["errors"] == ["missed its window"]
    assert any(line.startswith("  MISSED %s" % missed) and "missed its window" in line
               for line in lines)


def test_a_failure_does_not_stop_the_next_row_and_is_not_retried(w):
    a = w.put(row(1), due_at=z(NOW - timedelta(minutes=2)))
    b = w.put(row(2), due_at=z(NOW - timedelta(minutes=1)))
    w.publisher.fail = {"Post number 1."}
    code, summary, _ = w.run()
    assert code == dp.EXIT_ERROR
    assert summary["errors"] == [a] and summary["sent"] == [b]
    assert w.publisher.sent.count("Post number 1.") == 1
    st = w.state()
    assert st.rows[a]["status"] == dp.ERROR
    assert st.rows[a]["errors"] == ["platform said no"]
    # ERROR is terminal: the next run does not try it again.
    w.publisher.sent.clear()
    w.run()
    assert w.publisher.sent == []


def test_a_row_left_sending_by_a_dead_run_is_never_resent(w):
    k = w.put(row(1), status=dp.SENDING, due_at=z(NOW - timedelta(minutes=1)))
    code, summary, _ = w.run()
    assert code == dp.EXIT_ERROR and w.publisher.sent == []
    assert w.state().rows[k]["status"] == dp.ERROR
    assert "whether it posted is unknown" in w.state().rows[k]["errors"][0]


def test_a_live_thread_whose_reply_failed_is_recorded_sent(w):
    k = w.put(row(1), due_at=z(NOW - timedelta(minutes=1)))

    class Half(FakePublisher):
        def publish(self, body, r):
            raise dp.DirectPublishError("reply failed", posted=True,
                                        result={"post_id": "at://x/p/1",
                                                "url": "https://bsky.app/x"})
    w.publisher = Half()
    code, summary, _ = w.run()
    assert code == dp.EXIT_ERROR
    entry = w.state().rows[k]
    assert entry["status"] == dp.SENT and entry["post_id"] == "at://x/p/1"
    assert entry["errors"] == ["reply failed"]


def test_pending_rows_are_accepted_with_a_due_at(w):
    k = w.put(row(1, window="08:45-08:46"), status=dp.PENDING)
    code, summary, lines = w.run()
    entry = w.state().rows[k]
    assert entry["status"] == dp.SCHEDULED
    due = dp.parse_utc(entry["due_at"])
    # 08:45-08:46 PST is 16:45-16:46 UTC.
    assert datetime(2036, 11, 3, 16, 45, tzinfo=timezone.utc) <= due \
        <= datetime(2036, 11, 3, 16, 46, tzinfo=timezone.utc)
    assert summary["accepted"] == 1 and summary["waiting"] == 1
    # At 08:50 PST it is due and goes out.
    code, summary, _ = w.run(now=datetime(2036, 11, 3, 16, 50, tzinfo=timezone.utc))
    assert summary["sent"] == [k]


def test_a_dry_run_writes_nothing_and_builds_no_publisher(w):
    k = w.put(row(1), due_at=z(NOW - timedelta(minutes=1)))
    m = w.put(row(2), due_at=z(NOW - timedelta(hours=7)))
    p = w.put(row(3, date="2036-11-04"), status=dp.PENDING)
    before = open(w.state().path, encoding="utf-8").read()
    code, summary, lines = w.run(dry_run=True)
    assert open(w.state().path, encoding="utf-8").read() == before
    assert w.built == 0 and w.publisher.sent == []
    assert summary["would_send"] == [k] and summary["missed"] == [m]
    assert summary["accepted"] == 1
    assert any("would accept %s" % p in line for line in lines)
    assert lines[-1].startswith("post-due brand/bluesky [dry-run]: would send 1")


def test_a_send_time_limit_problem_is_an_error_without_a_call(w):
    k = w.put(row(1, text="a" * 301), due_at=z(NOW - timedelta(minutes=1)))
    code, summary, _ = w.run()
    assert code == dp.EXIT_ERROR and w.publisher.sent == [] and w.built == 0
    assert "too long for Bluesky" in w.state().rows[k]["errors"][0]


def test_the_sender_refuses_while_another_publisher_holds_the_lock(w):
    w.put(row(1), due_at=z(NOW - timedelta(minutes=1)))
    with publisher_lock.channel_lock(w.state().path, "someone else"):
        code, summary, lines = w.run()
    assert code == dp.EXIT_REFUSED and w.publisher.sent == []
    assert "someone else" in summary["refused"]


# ── one publisher per channel and config ────────────────────────────────────

@pytest.mark.parametrize("key,value", [("buffer_channel_id", "chan_1"),
                                       ("buffer_api_key_env", "BUFFER_API_KEY_X")])
def test_an_overlay_with_a_buffer_publisher_too_is_refused(w, key, value):
    w.put(row(1), due_at=z(NOW - timedelta(minutes=1)))
    w.overlay[key] = value
    code, summary, _ = w.run()
    assert code == dp.EXIT_REFUSED and w.publisher.sent == []
    assert "two publishers" in summary["refused"]


@pytest.mark.parametrize("publisher", [None, "", "buffer", "threads_api"])
def test_the_overlay_must_name_its_publisher_explicitly(w, publisher):
    if publisher is None:
        del w.overlay["publisher"]
    else:
        w.overlay["publisher"] = publisher
    code, summary, _ = w.run()
    assert code == dp.EXIT_REFUSED
    assert "must say publisher: bluesky_api" in summary["refused"]


def test_unknown_overlay_keys_are_refused(w):
    w.overlay["cadence"] = {}
    code, summary, _ = w.run()
    assert code == dp.EXIT_REFUSED and "cadence" in summary["refused"]


def test_a_buffer_channel_is_not_a_direct_channel(w):
    code, summary = dp.post_due(PROFILE, "x", now=NOW, out=lambda s: None)
    assert code == dp.EXIT_REFUSED and "not a direct channel" in summary["refused"]


def test_a_declared_production_identity_is_refused(w, monkeypatch):
    monkeypatch.setenv(pm.PRODUCTION_IDENTITY_SLUGS_ENV, HANDLE)
    w.put(row(1), due_at=z(NOW - timedelta(minutes=1)))
    code, summary, _ = w.run()
    assert code == dp.EXIT_PRODUCTION_REFUSED and w.publisher.sent == []


# ── every Buffer path refuses a direct channel ──────────────────────────────

@pytest.mark.parametrize("platform", ["bluesky", "threads"])
def test_resolve_scheduled_refuses_a_direct_channel_even_with_buffer_keys(
        w, monkeypatch, platform):
    w.section["platforms"][platform] = {"buffer_api_key_env": "BUFFER_API_KEY_X",
                                        "buffer_channel_id": "c"}
    monkeypatch.setenv("BUFFER_API_KEY_X", "k")
    with pytest.raises(pm.ScheduledConfigError, match="not Buffer"):
        pm.resolve_scheduled(PROFILE, platform)


def test_schedule_pass_refuses_a_direct_channel(w):
    state = w.state()
    with pytest.raises(cp.DirectChannelRefused, match="never Buffer"):
        cp.schedule_pass([row(1)], "chan", state, platform="bluesky",
                         profile_name=PROFILE)
    # Handed a direct state file under a Buffer name, it still refuses.
    with pytest.raises(cp.DirectChannelRefused):
        cp.schedule_pass([row(1)], "chan", state, platform="x",
                         profile_name=PROFILE)


def test_schedule_pass_still_runs_for_a_buffer_channel():
    # The refusal is not a blanket one: an empty LinkedIn pass returns.
    state = cp.PipelineState(profile_name=PROFILE, platform="linkedin")
    assert cp.schedule_pass([], "chan", state, platform="linkedin") == []


def test_topup_refuses_a_direct_channel(w):
    lines = []
    code, summary = topup.run(PROFILE, "bluesky", out=lines.append)
    assert code == topup.EXIT_REFUSED
    assert any("not Buffer" in line for line in lines)


def test_the_drain_never_iterates_a_direct_channel():
    drain = post_drain.PostDrain()
    checked = drain._platforms_fn()
    assert "x" in checked and not set(checked) & set(channels.DIRECT)


def test_social_mirror_refuses_a_direct_channel(w):
    lines = []
    code, _s = social_mirror.run(PROFILE, platform="bluesky", out=lines.append)
    assert code != 0
    assert any("bluesky" in line for line in lines)


def test_topical_post_refuses_a_direct_channel(w):
    code, summary = topical_posts.topical_post(PROFILE, "bluesky", row(1),
                                               topical_posts.MODE_EXTRA,
                                               now=NOW, out=lambda s: None)
    assert code == topical_posts.EXIT_REFUSED
    assert "unknown channel 'bluesky'" in summary["refused"]


@pytest.mark.parametrize("platform", ["bluesky", "threads"])
def test_the_dashboard_schedule_routes_refuse_a_direct_channel(platform):
    from linkedin_automation import dashboard
    dashboard.app.config["TESTING"] = True
    client = dashboard.app.test_client()
    res = client.get("/api/scheduled/p/settings?platform=%s" % platform)
    assert res.status_code == 400
    assert "unknown platform %r" % platform in res.get_json()["error"]


# ── queueing ────────────────────────────────────────────────────────────────

def test_queue_csv_validates_queues_and_accepts(w):
    rows = [row(1, date="2036-11-04", window="08:45-08:46"),
            row(2, date="2036-11-04", text="a" * 301)]
    lines = []
    code, summary = dp.queue_csv(PROFILE, "bluesky", rows, now=NOW, out=lines.append)
    assert code == dp.EXIT_ERROR
    assert summary == {"accepted": 1, "rejected": 1, "skipped": 0}
    st = w.state()
    (entry,) = st.rows.values()
    assert entry["status"] == dp.SCHEDULED and entry["due_at"].startswith("2036-11-04T16:45")
    # Queued again: skipped, nothing moves.
    code, summary = dp.queue_csv(PROFILE, "bluesky", rows[:1], now=NOW,
                                 out=lines.append)
    assert summary["skipped"] == 1 and code == dp.EXIT_OK


def test_queue_csv_dry_run_writes_nothing(w):
    lines = []
    code, summary = dp.queue_csv(PROFILE, "bluesky", [row(1, date="2036-11-04")],
                                 dry_run=True, now=NOW, out=lines.append)
    assert code == dp.EXIT_OK and summary["accepted"] == 1
    assert not os.path.exists(w.state().path)


def test_the_cli_runs_post_due_and_refuses_without_platform(w, monkeypatch, capsys):
    sys.path.insert(0, os.path.join(REPO, "tools"))
    import run_scheduled_posts as rsp
    w.put(row(1), due_at=z(NOW - timedelta(hours=1)))
    monkeypatch.setattr(sys, "argv", ["rsp", "post-due", "--profile", PROFILE,
                                      "--platform", "bluesky", "--dry-run",
                                      "--now", z(NOW)])
    assert rsp.main() == 0
    assert "would send 1" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["rsp", "post-due", "--profile", PROFILE])
    with pytest.raises(SystemExit):
        rsp.main()
    monkeypatch.setattr(sys, "argv", ["rsp", "status", "--profile", PROFILE,
                                      "--platform", "bluesky"])
    assert rsp.main() == 2
    assert "not Buffer" in capsys.readouterr().out
