"""LinkedIn's Buffer key name per profile (L1, D-060, DEC-118).

The flat ``scheduled_posting.buffer_api_key_env`` is optional. Absent or blank,
LinkedIn reads the bare BUFFER_API_KEY exactly as before. Set, it must be inside
BUFFER_KEY_ENV_RULE and set in the environment, and it never falls back to the
bare variable: that key is another Buffer account's.

The fall-back is asserted at the HTTP transport, on the Authorization header of
what would go out: the bare variable holds a sentinel, and the sentinel must
never reach Buffer for a profile that names its own key.
"""

import importlib.util
import json
import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linkedin_automation import csv_pipeline as cp  # noqa: E402
from linkedin_automation import dashboard  # noqa: E402
from linkedin_automation import profile_manager as pm  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SENTINEL = "bare-key-sentinel-must-not-reach-buffer"
OWN_KEY = "own-account-buffer-key"
OWN_ENV = "BUFFER_API_KEY_JEFF"
LEAK = "value-that-must-never-leave-this-machine"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("BUFFER_API_KEY", SENTINEL)
    monkeypatch.setenv(OWN_ENV, OWN_KEY)
    monkeypatch.setenv("OPENAI_API_KEY", LEAK)
    monkeypatch.delenv("PRODUCTION_IDENTITY_SLUGS", raising=False)


@pytest.fixture(autouse=True)
def _no_dotenv(monkeypatch):
    """The CLI calls load_dotenv() at import. That would refill a variable a
    test unset, with the real key from .env, so it is a no-op here."""
    import dotenv
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)


@pytest.fixture
def client():
    dashboard._reconcile_cache.clear()
    dashboard.app.config["TESTING"] = True
    yield dashboard.app.test_client()
    dashboard._reconcile_cache.clear()


@pytest.fixture
def sent(monkeypatch):
    """Every Authorization header that reached the transport. The request then
    fails as an outage would: only the header matters."""
    headers = []

    class Transport:
        RequestException = requests.RequestException

        @staticmethod
        def post(url, **kwargs):
            headers.append(kwargs["headers"]["Authorization"])
            raise requests.ConnectionError("recorded, not sent")

    monkeypatch.setattr(dashboard.buffer_client, "requests", Transport)
    return headers


@pytest.fixture
def jobs(monkeypatch):
    captured = []
    monkeypatch.setattr(dashboard, "run_job",
                        lambda job_id, func, *a, **kw: captured.append((job_id, func, a)))
    return captured


def _save(key_env=None, **extra):
    cfg = pm.load_default_config()
    section = {"buffer_channel_id": "chan_li", "identity_slug": "example-li"}
    if key_env is not None:
        section["buffer_api_key_env"] = key_env
    section.update(extra)
    cfg["scheduled_posting"] = section
    pm.save_profile_config("p", cfg)


def _seed_rows(held=False):
    row = {"date": "2036-11-02", "time_window": "morning",
           "post_text": "A short post.", "topic": "t"}
    state = cp.PipelineState(profile_name="p", platform="linkedin")
    state.rows["waiting"] = {"status": cp.SCHEDULED, "post_id": "p1",
                             "text": "Waiting.",
                             "first_comment_link": "https://example.com/a"}
    state.rows[cp.row_key(row)] = {"status": cp.HELD if held else cp.PENDING,
                                   "row": row}
    state.save()


def _cli():
    path = os.path.join(REPO, "tools", "run_scheduled_posts.py")
    spec = importlib.util.spec_from_file_location("run_scheduled_posts_l1", path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


def _drive_every_linkedin_buffer_path(client, sent, jobs, monkeypatch, tmp_path):
    """Each LinkedIn path that can call Buffer. Returns {action: headers}."""
    _seed_rows()
    seen = {}

    def step(name, call):
        del sent[:]
        call()
        seen[name] = list(sent)

    step("queue", lambda: client.get("/api/scheduled/p/queue?platform=linkedin"))
    step("reconcile", lambda: client.post("/api/scheduled/p/reconcile?platform=linkedin"))
    step("preflight", lambda: client.get(
        "/api/scheduled/p/schedule/preflight?platform=linkedin"))
    step("test connection", lambda: client.post(
        "/api/scheduled/p/settings/test?platform=linkedin"))

    def schedule():
        del jobs[:]
        client.post("/api/scheduled/p/schedule?platform=linkedin")
        for job_id, func, args in jobs:
            func(job_id, *args)

    step("schedule", schedule)

    def drain():
        _seed_rows(held=True)
        key = dashboard._drain_gate("p", "linkedin")
        dashboard.buffer_client.clear_caches()
        try:
            dashboard.buffer_client.scheduled_slots("chan_li", key=key, max_age=0)
        except dashboard.buffer_client.BufferError:
            pass
        dashboard._drain_feed_job("drain-test", "p", "chan_li", 1,
                                  platform="linkedin")

    step("drain", drain)

    cli = _cli()

    def cli_comment():
        _seed_rows()
        monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", "comment",
                                          "--profile", "p"])
        cli.main()

    step("cli comment", cli_comment)

    csv_path = tmp_path / "rows.csv"
    csv_path.write_text("date,time_window,post_text,topic\n"
                        "2036-11-03,morning,Another short post.,t\n",
                        encoding="utf-8")

    def cli_schedule():
        monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", "schedule",
                                          "--profile", "p", "--csv", str(csv_path)])
        cli.main()

    step("cli schedule", cli_schedule)
    return seen


# ─── resolution ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [None, "", "   ", 12345, ["BUFFER_API_KEY_JEFF"]])
def test_absent_or_blank_resolves_to_the_bare_variable_as_before(value):
    _save(value)
    r = pm.resolve_scheduled("p", "linkedin")
    assert r["api_key_env"] == "BUFFER_API_KEY"
    assert r["api_key"] == SENTINEL
    assert r["channel_id"] == "chan_li"


def test_absent_and_bare_unset_still_does_not_raise(monkeypatch):
    _save()
    monkeypatch.delenv("BUFFER_API_KEY")
    assert pm.resolve_scheduled("p", "linkedin")["api_key"] is None


@pytest.mark.parametrize("name", [OWN_ENV, "  %s  " % OWN_ENV])
def test_a_named_variable_is_read(name):
    _save(name)
    r = pm.resolve_scheduled("p", "linkedin")
    assert r["api_key_env"] == OWN_ENV
    assert r["api_key"] == OWN_KEY
    assert r["identity_slug"] == "example-li"


def test_the_bare_name_set_explicitly_reads_the_bare_variable():
    _save("BUFFER_API_KEY")
    r = pm.resolve_scheduled("p", "linkedin")
    assert (r["api_key_env"], r["api_key"]) == ("BUFFER_API_KEY", SENTINEL)


@pytest.mark.parametrize("unset", ["delete", "blank"])
def test_a_named_variable_that_is_missing_raises_and_never_falls_back(
        monkeypatch, unset):
    _save(OWN_ENV)
    if unset == "delete":
        monkeypatch.delenv(OWN_ENV)
    else:
        monkeypatch.setenv(OWN_ENV, "   ")
    with pytest.raises(pm.ScheduledConfigError) as exc:
        pm.resolve_scheduled("p", "linkedin")
    assert OWN_ENV in str(exc.value)
    assert SENTINEL not in str(exc.value)


@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "PATH", "path",
                                  "buffer_api_key_jeff", "sk-Abc123.def456"])
def test_a_name_outside_the_rule_raises_without_reading_or_echoing(name):
    _save(name)

    class Env(dict):
        read = []

        def get(self, key, default=None):
            self.read.append(key)
            return LEAK

    env = Env()
    with pytest.raises(pm.ScheduledConfigError, match="not an allowed name") as exc:
        pm.resolve_scheduled("p", "linkedin", env=env)
    assert env.read == []
    assert name not in str(exc.value)
    assert LEAK not in str(exc.value)


# ─── the sentinel, at the transport ──────────────────────────────────────────

def test_the_bare_key_never_reaches_buffer_for_a_profile_naming_its_own(
        client, sent, jobs, monkeypatch, tmp_path):
    _save(OWN_ENV)
    seen = _drive_every_linkedin_buffer_path(client, sent, jobs, monkeypatch,
                                             tmp_path)
    for action, headers in seen.items():
        assert headers, "%s never asked Buffer, so it proves nothing" % action
        assert set(headers) == {"Bearer %s" % OWN_KEY}, action


def test_without_a_name_every_path_still_uses_the_bare_key(
        client, sent, jobs, monkeypatch, tmp_path):
    """The other direction: the paths above do reach Buffer, and an unnamed
    profile is unchanged."""
    _save()
    seen = _drive_every_linkedin_buffer_path(client, sent, jobs, monkeypatch,
                                             tmp_path)
    for action, headers in seen.items():
        assert headers, action
        assert set(headers) == {"Bearer %s" % SENTINEL}, action


@pytest.mark.parametrize("problem", ["unset", "outside"])
def test_a_broken_name_sends_nothing_on_any_path(
        client, sent, jobs, monkeypatch, tmp_path, problem):
    if problem == "unset":
        monkeypatch.delenv(OWN_ENV)
        _save(OWN_ENV)
    else:
        _save("OPENAI_API_KEY")
    _seed_rows()
    for call in (lambda: client.get("/api/scheduled/p/queue?platform=linkedin"),
                 lambda: client.post("/api/scheduled/p/reconcile?platform=linkedin"),
                 lambda: client.get("/api/scheduled/p/schedule/preflight?platform=linkedin"),
                 lambda: client.post("/api/scheduled/p/settings/test?platform=linkedin"),
                 lambda: client.post("/api/scheduled/p/schedule?platform=linkedin")):
        body = call().get_data(as_text=True)
        assert LEAK not in body and SENTINEL not in body
    for job_id, func, args in jobs:
        func(job_id, *args)
    with pytest.raises(pm.ScheduledConfigError):
        dashboard._drain_gate("p", "linkedin")
    monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", "comment",
                                      "--profile", "p"])
    assert _cli().main() == 2
    assert len(sent) == 0


def test_the_cli_comment_pass_hands_the_resolved_key_to_the_pass(
        monkeypatch, sent):
    """The one caller L1 changed: before it, comment_pass got no key and the
    publish check read the bare variable."""
    _save(OWN_ENV)
    _seed_rows()
    monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", "comment",
                                      "--profile", "p"])
    _cli().main()
    assert sent == ["Bearer %s" % OWN_KEY]
    state = cp.PipelineState(profile_name="p", platform="linkedin")
    assert state.rows["waiting"]["status"] == cp.SCHEDULED


# ─── the settings form ───────────────────────────────────────────────────────

def test_settings_show_the_bare_name_editable_when_absent(client):
    _save()
    body = client.get("/api/scheduled/p/settings?platform=linkedin").get_json()
    assert body["buffer_api_key_env"] == "BUFFER_API_KEY"
    assert body["buffer_api_key_env_editable"] is True
    assert body["missing"] == []
    assert body["key_env_problem"] is None


def test_settings_show_a_named_variable_and_whether_it_is_set(client, monkeypatch):
    _save(OWN_ENV)
    body = client.get("/api/scheduled/p/settings?platform=linkedin").get_json()
    assert (body["buffer_api_key_env"], body["api_key_env_set"]) == (OWN_ENV, True)
    assert body["missing"] == []
    monkeypatch.delenv(OWN_ENV)
    body = client.get("/api/scheduled/p/settings?platform=linkedin").get_json()
    assert body["api_key_env_set"] is False
    assert "%s environment variable" % OWN_ENV in body["missing"]
    assert body["configured"] is False


def test_settings_report_a_name_outside_the_rule_without_echoing_it(client):
    _save("OPENAI_API_KEY")
    body = client.get("/api/scheduled/p/settings?platform=linkedin").get_json()
    assert body["buffer_api_key_env"] == ""
    assert "buffer_api_key_env" in body["missing"]
    assert pm.BUFFER_KEY_ENV_RULE in body["key_env_problem"]
    assert "OPENAI_API_KEY" not in json.dumps(body)


def _stored():
    with open(pm.get_config_path("p"), encoding="utf-8") as f:
        return json.load(f)["scheduled_posting"]


def test_the_form_saves_and_clears_a_name(client):
    _save()
    res = client.post("/api/scheduled/p/settings?platform=linkedin", json={
        "buffer_channel_id": "chan_li", "identity_slug": "example-li",
        "buffer_api_key_env": OWN_ENV})
    assert res.status_code == 200
    assert _stored()["buffer_api_key_env"] == OWN_ENV
    assert pm.resolve_scheduled("p", "linkedin")["api_key"] == OWN_KEY

    res = client.post("/api/scheduled/p/settings?platform=linkedin", json={
        "buffer_channel_id": "chan_li", "identity_slug": "example-li",
        "buffer_api_key_env": "BUFFER_API_KEY"})
    assert res.status_code == 200
    assert _stored()["buffer_api_key_env"] == ""
    assert pm.resolve_scheduled("p", "linkedin")["api_key"] == SENTINEL


def test_saving_the_default_does_not_add_the_field(client):
    _save()
    res = client.post("/api/scheduled/p/settings?platform=linkedin", json={
        "buffer_channel_id": "chan_li", "identity_slug": "example-li",
        "buffer_api_key_env": "BUFFER_API_KEY"})
    assert res.status_code == 200
    assert "buffer_api_key_env" not in _stored()


@pytest.mark.parametrize("name,why", [
    ("OPENAI_API_KEY", "sent to Buffer"),
    ("sk-Abc123.def456", "looks like a secret"),
])
def test_the_form_refuses_a_bad_name_and_writes_nothing(client, name, why):
    _save(OWN_ENV)
    before = open(pm.get_config_path("p"), encoding="utf-8").read()
    res = client.post("/api/scheduled/p/settings?platform=linkedin", json={
        "buffer_channel_id": "chan_li", "identity_slug": "example-li",
        "buffer_api_key_env": name})
    assert res.status_code == 400
    assert why in res.get_json()["error"]
    assert open(pm.get_config_path("p"), encoding="utf-8").read() == before


def test_the_general_editor_refuses_a_flat_name_outside_the_rule(client):
    _save()
    before = open(pm.get_config_path("p"), encoding="utf-8").read()
    res = client.post("/api/profiles/p/config", json={"scheduled_posting": {
        "buffer_api_key_env": "OPENAI_API_KEY"}})
    assert res.status_code == 400
    assert pm.BUFFER_KEY_ENV_RULE in res.get_json()["error"]
    assert open(pm.get_config_path("p"), encoding="utf-8").read() == before
