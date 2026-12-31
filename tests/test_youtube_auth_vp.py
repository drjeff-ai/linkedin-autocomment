"""R17 (D-050, DEC-103): ``youtube_auth.py --from-video-publisher`` and the
benchwarmer profile shape.

Google is mocked at ``youtube_api``'s functions; the credentials object on the
refresh route is the real ``google.oauth2.credentials.Credentials`` (building
one makes no call), so the scopes it is built with are the real ones. Any real
socket connect fails the test. Every credential value here is synthetic and
distinctive, so the secret checks can find them if they leak.
"""

import json
import logging
import os
import socket
import sys

import pytest
import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))

import youtube_auth  # noqa: E402

from linkedin_automation import youtube_api  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402

PROFILE = "benchwarmer"
CHANNEL = "UC_bench_test"
CLIENT_ID = "cid-bench.apps.example"
SECRET = "GOCSPX-SYNTHETIC-SECRET-7f3a"
REFRESH = "1//SYNTHETIC-REFRESH-9b2c"
CONSENT_REFRESH = "1//SYNTHETIC-CONSENT-REFRESH-4d1e"
SECRETS = (SECRET, REFRESH, CONSENT_REFRESH)

#: The overlay D-050 R17 step 1 names for benchwarmer, with the two paths
#: pointed at the test's tmp folders.
BENCHWARMER_OVERLAY = {
    "vp_brand": "benchwarmer",
    "vp_root": "S:/new_comp/coding.projects/video-publisher",
    "channel_id": "UCFwZMmJ1GQdiizTBf4VPpBw",
    "content_root": "I:/My Drive/ready-to-publish",
    "item_prefix": "TO",
    "video_suffix": ["-vertical-post.mp4", "-vertical.mp4"],
    "metadata_format": "title_sections",
    "publish_time": "12:00", "tz": "America/Los_Angeles", "per_day": 1,
    "quota": {"daily_limit": 10000, "upload_units": 1600, "comment_units": 50},
}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def account(brand="benchwarmer", channel=CHANNEL, **over):
    a = {"platform": "youtube", "brand": brand, "gcp_project": "project-test",
         "client_id": CLIENT_ID, "client_secret": SECRET, "refresh_token": REFRESH,
         "channel_id": channel}
    a.update(over)
    return a


def write_accounts(env, accounts):
    path = os.path.join(env["vp_root"], "config", "accounts.yaml")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump({"accounts": accounts}, f)


@pytest.fixture
def env(tmp_path, monkeypatch):
    data_root = str(tmp_path / "data")
    os.makedirs(data_root)
    vp_root = str(tmp_path / "vp")
    overlay = dict(BENCHWARMER_OVERLAY, vp_root=vp_root, channel_id=CHANNEL,
                   content_root=str(tmp_path / "drive"))
    cfg = {"display_name": "Benchwarmer Genius", "automations_enabled": False,
           "scheduled_posting": {"platforms": {"youtube": overlay}}}
    monkeypatch.setattr(yt.pm, "DATA_ROOT", data_root)
    monkeypatch.setattr(yt.pm, "load_profiles",
                        lambda: {"profiles": {PROFILE: {}}, "default": None})
    monkeypatch.setattr(yt.pm, "get_profile_config", lambda p=None: cfg)
    ledger = str(tmp_path / "api_usage.jsonl")
    monkeypatch.setattr(yt, "USAGE_LOG", ledger)
    e = {"tmp": tmp_path, "vp_root": vp_root, "ledger": ledger, "lines": []}
    write_accounts(e, {"benchwarmer-yt": account(),
                       "aws-yt": account(brand="aws", channel="UC_other",
                                         client_secret="other-secret")})
    return e


class ConsentCreds:
    client_id = CLIENT_ID
    client_secret = SECRET
    refresh_token = CONSENT_REFRESH
    token_uri = youtube_api.TOKEN_URI
    granted_scopes = list(youtube_api.SCOPES)


class FakeApi:
    """``youtube_api`` with Google mocked: the refresh, the consent and the
    channel check are fakes; building credentials is the real function."""

    YouTubeApiError = youtube_api.YouTubeApiError
    LEGACY_SCOPES = youtube_api.LEGACY_SCOPES

    def __init__(self, channel=CHANNEL, refresh_fails=False, consent_channel=None,
                 reported_scopes=None):
        self.channel = channel
        self.consent_channel = consent_channel
        self.refresh_fails = refresh_fails
        self.reported_scopes = reported_scopes
        self.calls = []
        self.built = None
        self.consent_args = None

    def credentials_from_token(self, token):
        self.calls.append("creds")
        self.built = youtube_api.credentials_from_token(token)
        return self.built

    def refresh(self, creds):
        self.calls.append("refresh")
        if self.refresh_fails:
            raise youtube_api.YouTubeApiError("token refresh failed: RefreshError")
        if self.reported_scopes is not None:
            # What google-auth does with the "scope" of Google's answer.
            creds._granted_scopes = list(self.reported_scopes)

    def run_consent_with_client(self, client_id, client_secret):
        self.calls.append("consent")
        self.consent_args = (client_id, client_secret)
        return ConsentCreds()

    def run_consent(self, path):
        raise AssertionError("the --from-video-publisher route used a secrets file")

    def build_service(self, creds):
        self.calls.append("build")
        return creds

    def my_channel_id(self, service):
        self.calls.append("channels.list")
        if isinstance(service, ConsentCreds) and self.consent_channel:
            return self.consent_channel
        return self.channel


def run(env, api):
    return youtube_auth.run_from_video_publisher(PROFILE, api=api,
                                                 out=env["lines"].append)


def stored():
    with open(yt.token_path(PROFILE), encoding="utf-8") as f:
        return json.load(f)


def ledger(env):
    if not os.path.exists(env["ledger"]):
        return []
    with open(env["ledger"], encoding="utf-8") as f:
        return [json.loads(line)["endpoint"] for line in f]


def leaked(text):
    return [s for s in SECRETS if s in text]


# ── the profile shape ───────────────────────────────────────────────────────

def test_the_benchwarmer_overlay_loads_with_teratomas_layout_and_prefix_to(monkeypatch):
    cfg = {"display_name": "Benchwarmer Genius", "automations_enabled": False,
           "scheduled_posting": {"platforms": {"youtube": BENCHWARMER_OVERLAY}}}
    monkeypatch.setattr(yt.pm, "load_profiles",
                        lambda: {"profiles": {PROFILE: {}}, "default": None})
    c = yt.youtube_config(PROFILE, cfg)
    assert (c.vp_brand, c.channel_id, c.content_root) == (
        "benchwarmer", "UCFwZMmJ1GQdiizTBf4VPpBw", "I:/My Drive/ready-to-publish")
    assert (c.item_prefix, c.video_suffix, c.metadata_format) == (
        "TO", ("-vertical-post.mp4", "-vertical.mp4"), "title_sections")
    assert (c.hour, c.minute, str(c.tz), c.per_day) == (12, 0, "America/Los_Angeles", 1)
    assert (c.daily_limit, c.upload_units, c.comment_units) == (10000, 1600, 50)
    assert "engagement" not in BENCHWARMER_OVERLAY
    assert yt.pm.automations_enabled(cfg) is False
    assert yt.c_number("TO-010-takeone-philly-lebron", c.item_prefix) == 10


# ── the stored refresh token works ──────────────────────────────────────────

def test_one_match_refreshes_checks_the_channel_and_stores_the_token(env):
    api = FakeApi(reported_scopes=youtube_api.LEGACY_SCOPES)
    assert run(env, api) == 0
    assert api.calls == ["creds", "refresh", "build", "channels.list"]
    # Built with the scopes video-publisher refreshes with, never force-ssl.
    assert list(api.built.scopes) == youtube_api.LEGACY_SCOPES
    token = stored()
    assert (token["client_id"], token["client_secret"], token["refresh_token"]) == (
        CLIENT_ID, SECRET, REFRESH)
    assert token["channel_id"] == CHANNEL
    assert token["scopes"] == youtube_api.LEGACY_SCOPES
    assert yt.token_problem(PROFILE) is None
    assert any("NOTE: Google did not grant youtube.force-ssl" in x for x in env["lines"])
    assert ledger(env) == [
        "oauth2 token refresh (benchwarmer, video-publisher benchwarmer-yt)",
        "channels.list mine (auth channel check, 1 unit)"]


def test_the_scopes_google_reports_are_recorded_and_no_note_when_force_ssl_is_there(env):
    api = FakeApi(reported_scopes=youtube_api.SCOPES)
    assert run(env, api) == 0
    assert stored()["scopes"] == youtube_api.SCOPES
    assert not any("NOTE" in x for x in env["lines"])


# ── refusals: nothing stored, no Google call ────────────────────────────────

@pytest.mark.parametrize("accounts,needle", [
    ({"aws-yt": account(brand="aws")}, "no youtube account with brand 'benchwarmer'"),
    ({"benchwarmer-ig": account(platform="instagram")},
     "no youtube account with brand 'benchwarmer'"),
    ({"benchwarmer-yt": account(), "benchwarmer-yt2": account()},
     "2 youtube accounts with brand 'benchwarmer' (benchwarmer-yt, benchwarmer-yt2)"),
    ({"benchwarmer-yt": account(channel="UC_wrong")},
     "is channel 'UC_wrong', not this profile's UC_bench_test"),
    ({"benchwarmer-yt": account(refresh_token="")}, "has no refresh_token"),
], ids=["no-match", "instagram-only", "two-matches", "wrong-channel", "no-refresh-token"])
def test_refused_before_any_google_call(env, accounts, needle):
    write_accounts(env, accounts)
    api = FakeApi()
    assert run(env, api) == yt.EXIT_REFUSED
    assert env["lines"][-1].startswith("REFUSED:") and needle in env["lines"][-1]
    assert api.calls == [] and ledger(env) == []
    assert not os.path.exists(yt.token_path(PROFILE))
    assert leaked("\n".join(env["lines"])) == []


def test_a_missing_accounts_file_is_refused(env):
    os.remove(os.path.join(env["vp_root"], "config", "accounts.yaml"))
    api = FakeApi()
    assert run(env, api) == yt.EXIT_REFUSED and "has no" in env["lines"][-1]
    assert api.calls == [] and not os.path.exists(yt.token_path(PROFILE))


def test_an_unparseable_accounts_file_names_no_line_of_it(env):
    path = os.path.join(env["vp_root"], "config", "accounts.yaml")
    with open(path, "w", encoding="utf-8") as f:
        f.write("accounts:\n  b:\n    client_secret: \"%s\n   : [" % SECRET)
    assert run(env, FakeApi()) == yt.EXIT_REFUSED
    assert "cannot read" in env["lines"][-1] and leaked(env["lines"][-1]) == []


def test_the_token_answering_for_another_channel_is_refused(env):
    api = FakeApi(channel="UC_someone_else")
    assert run(env, api) == yt.EXIT_REFUSED
    assert "UC_someone_else" in env["lines"][-1]
    assert not os.path.exists(yt.token_path(PROFILE))


# ── a dead refresh token falls back to consent with the same client ────────

def test_a_refused_refresh_runs_consent_with_the_client_in_memory(env):
    api = FakeApi(refresh_fails=True)
    before = sorted(p.name for p in env["tmp"].rglob("*"))
    assert run(env, api) == 0
    assert api.calls == ["creds", "refresh", "consent", "build", "channels.list"]
    assert api.consent_args == (CLIENT_ID, SECRET)
    token = stored()
    assert token["refresh_token"] == CONSENT_REFRESH
    assert token["scopes"] == youtube_api.SCOPES
    # Only the token, its folder and the ledger are new: no secrets file.
    after = sorted(p.name for p in env["tmp"].rglob("*"))
    assert sorted(set(after) - set(before)) == sorted(
        ["api_usage.jsonl", PROFILE, "youtube", "oauth_token.json"])
    assert ledger(env) == [
        "oauth2 token refresh (benchwarmer, video-publisher benchwarmer-yt)",
        "oauth2 installed-app consent (benchwarmer, video-publisher client)",
        "channels.list mine (auth channel check, 1 unit)"]


def test_consent_giving_the_wrong_channel_stores_nothing(env):
    api = FakeApi(refresh_fails=True, consent_channel="UC_wrong_account")
    assert run(env, api) == yt.EXIT_REFUSED
    assert "UC_wrong_account" in env["lines"][-1]
    assert not os.path.exists(yt.token_path(PROFILE))


def test_consent_giving_no_refresh_token_stores_nothing(env, monkeypatch):
    class NoRefresh(ConsentCreds):
        refresh_token = None
    api = FakeApi(refresh_fails=True)
    monkeypatch.setattr(api, "run_consent_with_client", lambda cid, sec: NoRefresh())
    assert run(env, api) == yt.EXIT_REFUSED
    assert not os.path.exists(yt.token_path(PROFILE))


def test_a_failed_consent_is_a_failure_and_stores_nothing(env, monkeypatch):
    def boom(cid, sec):
        raise youtube_api.YouTubeApiError("consent failed")
    api = FakeApi(refresh_fails=True)
    monkeypatch.setattr(api, "run_consent_with_client", boom)
    assert run(env, api) == yt.EXIT_ERROR
    assert not os.path.exists(yt.token_path(PROFILE))


# ── no secret leaves the token file ─────────────────────────────────────────

@pytest.mark.parametrize("api_kw", [
    {"reported_scopes": youtube_api.LEGACY_SCOPES},
    {"refresh_fails": True},
    {"channel": "UC_someone_else"},
    {"refresh_fails": True, "consent_channel": "UC_wrong_account"},
], ids=["refresh-stored", "consent-stored", "refresh-wrong-channel",
        "consent-wrong-channel"])
def test_no_secret_value_reaches_stdout_the_log_or_the_ledger(env, api_kw, capsys,
                                                               caplog):
    caplog.set_level(logging.DEBUG)
    code = youtube_auth.run_from_video_publisher(PROFILE, api=FakeApi(**api_kw))
    printed = capsys.readouterr()
    with open(env["ledger"], encoding="utf-8") as f:
        ledger_text = f.read()
    assert printed.out.strip(), "nothing was printed, so the check saw nothing"
    for where in (printed.out, printed.err, caplog.text, ledger_text):
        assert leaked(where) == []
    if code == 0:
        # The check can fail: the values are in the token file, the one place
        # they are allowed.
        with open(yt.token_path(PROFILE), encoding="utf-8") as f:
            assert leaked(f.read())


def test_the_leak_check_finds_a_printed_secret():
    assert leaked("token %s here" % REFRESH) == [REFRESH]


# ── the Google boundary and the command line ────────────────────────────────

def test_consent_with_client_builds_the_config_in_memory(monkeypatch, tmp_path):
    import google_auth_oauthlib.flow as gflow
    seen = {}

    class Flow:
        @classmethod
        def from_client_config(cls, config, scopes):
            seen["config"], seen["scopes"] = config, scopes
            return cls()

        @classmethod
        def from_client_secrets_file(cls, *a, **k):
            raise AssertionError("a secrets file was read")

        def run_local_server(self, **kw):
            seen.update(kw)
            return "creds"
    monkeypatch.setattr(gflow, "InstalledAppFlow", Flow)
    monkeypatch.chdir(tmp_path)
    assert youtube_api.run_consent_with_client(CLIENT_ID, SECRET) == "creds"
    installed = seen["config"]["installed"]
    assert (installed["client_id"], installed["client_secret"]) == (CLIENT_ID, SECRET)
    assert installed["token_uri"] == youtube_api.TOKEN_URI
    assert seen["scopes"] == youtube_api.SCOPES
    assert seen["access_type"] == "offline" and seen["prompt"] == "consent"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("argv", [
    ["--profile", PROFILE],
    ["--profile", PROFILE, "--client-secrets", "x.json", "--from-video-publisher"],
], ids=["neither", "both"])
def test_the_two_sources_are_mutually_exclusive_and_one_is_required(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        youtube_auth.main(argv)
    assert exc.value.code == 2


def test_the_flag_selects_the_video_publisher_route(monkeypatch):
    seen = []
    monkeypatch.setattr(youtube_auth, "run_from_video_publisher",
                        lambda p, consent: seen.append(("vp", p, consent)) or 0)
    monkeypatch.setattr(youtube_auth, "run", lambda p, s: seen.append(("file", p, s)) or 0)
    assert youtube_auth.main(["--profile", PROFILE, "--from-video-publisher"]) == 0
    assert youtube_auth.main(["--profile", PROFILE, "--client-secrets", "c.json"]) == 0
    assert youtube_auth.main(["--profile", PROFILE, "--from-video-publisher",
                              "--consent"]) == 0
    assert seen == [("vp", PROFILE, False), ("file", PROFILE, "c.json"),
                    ("vp", PROFILE, True)]


# ── --consent (D-062 Y3-A): skip the refresh, ask for every scope ──────────

def run_consent(env, api):
    return youtube_auth.run_from_video_publisher(PROFILE, api=api, consent=True,
                                                 out=env["lines"].append)


def test_consent_never_refreshes_and_stores_the_consented_token(env):
    api = FakeApi()
    assert run_consent(env, api) == 0
    assert api.calls == ["consent", "build", "channels.list"]
    assert "refresh" not in api.calls and "creds" not in api.calls
    assert api.consent_args == (CLIENT_ID, SECRET)
    token = stored()
    assert token["refresh_token"] == CONSENT_REFRESH
    assert token["scopes"] == youtube_api.SCOPES
    assert youtube_api.SCOPE_COMMENTS in token["scopes"]
    assert not any("NOTE" in x for x in env["lines"])
    assert ledger(env) == [
        "oauth2 installed-app consent (benchwarmer, video-publisher client)",
        "channels.list mine (auth channel check, 1 unit)"]


def test_consent_even_when_the_refresh_would_work_does_not_refresh(env):
    # A working refresh token is exactly the case --consent exists for.
    api = FakeApi(refresh_fails=False, reported_scopes=youtube_api.LEGACY_SCOPES)
    assert run_consent(env, api) == 0
    assert api.calls == ["consent", "build", "channels.list"]


def test_consent_requests_the_full_scope_list_with_force_ssl(env, monkeypatch):
    """Down to the Google flow: the real ``run_consent_with_client`` is what
    ``--consent`` calls, and it hands the flow ``SCOPES``."""
    import google_auth_oauthlib.flow as gflow
    seen = {}

    class Flow:
        @classmethod
        def from_client_config(cls, config, scopes):
            seen["scopes"] = scopes
            return cls()

        def run_local_server(self, **kw):
            return ConsentCreds()
    monkeypatch.setattr(gflow, "InstalledAppFlow", Flow)
    api = FakeApi()
    monkeypatch.setattr(api, "run_consent_with_client",
                        youtube_api.run_consent_with_client)
    assert run_consent(env, api) == 0
    assert seen["scopes"] == youtube_api.SCOPES
    assert youtube_api.SCOPE_COMMENTS in seen["scopes"]
    assert api.calls == ["build", "channels.list"]


def test_consent_giving_another_channel_stores_nothing(env):
    api = FakeApi(consent_channel="UC_wrong_account")
    assert run_consent(env, api) == yt.EXIT_REFUSED
    assert "UC_wrong_account" in env["lines"][-1]
    assert env["lines"][-1].startswith("REFUSED:")
    assert not os.path.exists(yt.token_path(PROFILE))
    assert "refresh" not in api.calls


def test_consent_that_fails_stores_nothing_and_is_an_error(env, monkeypatch):
    def boom(cid, sec):
        raise youtube_api.YouTubeApiError("consent failed")
    api = FakeApi()
    monkeypatch.setattr(api, "run_consent_with_client", boom)
    assert run_consent(env, api) == yt.EXIT_ERROR
    assert env["lines"][-1].startswith("FAILED:")
    assert not os.path.exists(yt.token_path(PROFILE))


def test_consent_without_force_ssl_granted_still_stores_and_notes(env, monkeypatch):
    class Partial(ConsentCreds):
        granted_scopes = list(youtube_api.LEGACY_SCOPES)
    api = FakeApi()
    monkeypatch.setattr(api, "run_consent_with_client", lambda cid, sec: Partial())
    assert run_consent(env, api) == 0
    assert stored()["scopes"] == youtube_api.LEGACY_SCOPES
    assert any("NOTE: Google did not grant youtube.force-ssl" in x for x in env["lines"])


def test_consent_is_refused_before_google_on_a_config_problem(env):
    write_accounts(env, {"aws-yt": account(brand="aws")})
    api = FakeApi()
    assert run_consent(env, api) == yt.EXIT_REFUSED
    assert api.calls == [] and ledger(env) == []


def test_consent_with_client_secrets_is_an_argparse_error(monkeypatch, capsys):
    monkeypatch.setattr(youtube_auth, "run",
                        lambda *a: pytest.fail("ran despite the bad flags"))
    with pytest.raises(SystemExit) as exc:
        youtube_auth.main(["--profile", PROFILE, "--client-secrets", "c.json",
                           "--consent"])
    assert exc.value.code == 2
    assert "--consent goes with --from-video-publisher only" in capsys.readouterr().err


def test_without_consent_the_route_still_refreshes_first(env):
    api = FakeApi(reported_scopes=youtube_api.LEGACY_SCOPES)
    assert run(env, api) == 0
    assert api.calls[:2] == ["creds", "refresh"] and "consent" not in api.calls


# ── the re-run messages name the video-publisher route (R17 BACKLOG) ───────

def test_token_problem_names_from_video_publisher_for_a_vp_brand(env):
    problem = yt.token_problem(PROFILE)
    assert problem.startswith("no OAuth token at")
    assert ("--profile benchwarmer --from-video-publisher (or --client-secrets "
            "<path>)") in problem


def test_token_problem_without_a_youtube_overlay_names_the_file(env, monkeypatch):
    monkeypatch.setattr(yt.pm, "get_profile_config", lambda p=None: {})
    problem = yt.token_problem(PROFILE)
    assert problem.endswith("--profile benchwarmer --client-secrets <path>")
    assert "--from-video-publisher" not in problem


def test_the_comment_refusal_names_the_consent_rerun_for_a_vp_brand(env):
    yt.save_token(PROFILE, {"client_id": CLIENT_ID, "client_secret": SECRET,
                            "refresh_token": REFRESH, "channel_id": CHANNEL,
                            "scopes": list(youtube_api.LEGACY_SCOPES)})
    problem = yt.comment_scope_problem(PROFILE)
    assert ("--profile benchwarmer --from-video-publisher --consent (or "
            "--client-secrets <path>)") in problem
    assert leaked(problem) == []
