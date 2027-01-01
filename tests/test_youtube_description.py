"""D-064 L3: ``youtube-description``, a verbatim description replace.

Mirrors the ``youtube-title`` tests. Google is :class:`PlanApi` (records every
call and asserts both ledgers were written first) or :class:`NoGoogle` (fails
on any use). Any socket connect fails the test.
"""
# ruff: noqa: F811
import os
import socket
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import youtube_channel as yt  # noqa: E402
from linkedin_automation import youtube_plan as yplan  # noqa: E402
from linkedin_automation import youtube_series as ys  # noqa: E402
from test_youtube_plan import PlanApi, server, titled_server  # noqa: E402
from test_youtube_series import (  # noqa: E402,F401
    NOW, PROFILE, NoGoogle, cfg, env, item, noon, quota_entries, seed, state,
    usage_lines)
from test_youtube_topical import folder  # noqa: E402


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


TEXT = "  First line, as written.\n\n\nSecond paragraph   with  spaces.\n#horror"


def text_file(env, text=TEXT, raw=None):
    path = env["tmp"] / "desc.txt"
    path.write_bytes(raw if raw is not None else text.encode("utf-8"))
    return str(path)


def test_description_reads_first_and_changes_only_the_description(env):
    api = titled_server(env)
    before = dict(api.videos["v001"]["snippet"])
    code, s = yplan.set_description(PROFILE, "TH-001-a", text_file(env), now=NOW, api=api,
                                    out=env["out"])
    assert code == 0, env["lines"]
    assert api.calls.index(("videos.list parts", ("v001",))) < api.calls.index(
        ("videos.update", "snippet", "v001"))
    (_p, _v, sent), = api.updates
    assert sent["description"] == TEXT                  # no trim, no rewrite
    assert {k: v for k, v in sent.items() if k != "description"} == \
        {k: v for k, v in before.items() if k != "description"}
    rec = state()["items"]["TH-001-a"]
    assert rec["description"] == TEXT and rec[yt.DESCRIPTION_OVERRIDE] == TEXT
    assert rec["description_changes"][0]["from"] == "Description of TH-001-a."
    assert rec["title"] == "Title of TH-001-a"          # title untouched
    assert sum(e["units"] for e in quota_entries()) == 1 + 1 + 50
    assert [x["endpoint"].split(" TH-")[0] for x in usage_lines(env)][-2:] == [
        "videos.list snippet,status", "videos.update snippet"]


def test_the_file_is_verbatim_apart_from_its_bom_crlf_and_last_line_break(env):
    raw = b"\xef\xbb\xbfLine one\r\n\r\n  indented <- no\r\n\r\n"
    path = text_file(env, raw=raw.replace(b"<- ", b""))
    assert yplan.read_description_file(path) == "Line one\n\n  indented no"


def test_description_refusals_come_before_any_call(env):
    titled_server(env)
    for text, match in (("x" * 5001, "5001 characters"), ("   \n", "empty"),
                        ("a <b> c", "< and >")):
        code, s = yplan.set_description(PROFILE, "TH-001-a", text_file(env, text), now=NOW,
                                        api=NoGoogle(), out=env["out"])
        assert code == yt.EXIT_REFUSED and match in s["refused"], s
    code, _s = yplan.set_description(PROFILE, "TH-001-a", text_file(env, "x" * 5000),
                                     dry_run=True, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0
    code, s = yplan.set_description(PROFILE, "TH-001-a", str(env["tmp"] / "missing.txt"),
                                    now=NOW, api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "unreadable" in s["refused"]
    assert quota_entries() == [] and usage_lines(env) == []


def test_a_retired_item_is_refused(env):
    seed([item("TH-001-a", None, status=yt.RETIRED)])
    code, s = yplan.set_description(PROFILE, "TH-001-a", text_file(env), now=NOW,
                                    api=NoGoogle(), out=env["out"])
    assert code == yt.EXIT_REFUSED and "retired" in s["refused"]


def test_dry_run_calls_nothing_and_writes_nothing(env):
    titled_server(env)
    before = open(yt.state_path(PROFILE), "rb").read()
    code, s = yplan.set_description(PROFILE, "TH-001-a", text_file(env), dry_run=True,
                                    now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and s["changed"]
    assert open(yt.state_path(PROFILE), "rb").read() == before
    assert any("WOULD SET DESCRIPTION: TH-001-a" in x and "51 units" in x
               for x in env["lines"])


def test_a_state_only_item_changes_in_state_and_uploads_with_it(env):
    seed([item("TH-002-q", noon(12, 20), status=yt.QUEUED)])
    code, _s = yplan.set_description(PROFILE, "TH-002-q", text_file(env), now=NOW,
                                     api=NoGoogle(), out=env["out"])
    assert code == 0, env["lines"]
    rec = state()["items"]["TH-002-q"]
    assert rec[yt.DESCRIPTION_OVERRIDE] == TEXT
    assert yt.build_upload_body(rec, cfg())["snippet"]["description"] == TEXT
    assert quota_entries() == []
    # Running it again changes nothing.
    code, s = yplan.set_description(PROFILE, "TH-002-q", text_file(env), now=NOW,
                                    api=NoGoogle(), out=env["out"])
    assert code == 0 and not s["changed"]


def test_the_override_survives_intake_and_import(env):
    titled_server(env)
    yplan.set_description(PROFILE, "TH-001-a", text_file(env), now=NOW,
                          api=server(PlanApi(env)), out=env["out"])
    folder(env, "TH-001-a", "")                         # its youtube.md has other text
    yt.intake(PROFILE, now=NOW, out=env["out"])
    existing = state()["items"]["TH-001-a"]
    assert existing["description"] == TEXT
    incoming = dict(existing, description="Old VP description", video_id="v001")
    _a, merged, _n = yt.merge_item(existing, incoming, NOW)
    assert merged["description"] == TEXT
    # control: without the override the import's text is taken
    plain = {k: v for k, v in existing.items() if k != yt.DESCRIPTION_OVERRIDE}
    _a, merged, _n = yt.merge_item(plain, dict(incoming), NOW)
    assert merged["description"] == "Old VP description"


def test_links_and_the_guard_still_work_on_an_override(env):
    seed([item("TH-011-tos-1-p", noon(12, 13), status=yt.QUEUED, series_key="tos",
               series_name="Terms", part=1),
          item("TH-020-tos-full-story", noon(12, 13), series_key="tos", part="full")])
    code, _s = yplan.set_description(PROFILE, "TH-011-tos-1-p",
                                     text_file(env, "Story.\nAll: [LINK FULL VIDEO]"),
                                     now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0, env["lines"]
    code, s = ys.fill_links(PROFILE, now=NOW, api=NoGoogle(), out=env["out"])
    assert code == 0 and s["state_only"] == ["TH-011-tos-1-p"]
    rec = state()["items"]["TH-011-tos-1-p"]
    assert rec["description"] == "Story.\nAll: https://youtu.be/v020"
    assert rec[yt.DESCRIPTION_OVERRIDE] == "Story.\nAll: [LINK FULL VIDEO]"
    # On an uploaded video with a placeholder left, the guard drops the line.
    seed([item("TH-011-tos-1-p", noon(12, 13), series_key="tos", part=1)])
    code, _s = yplan.set_description(PROFILE, "TH-011-tos-1-p",
                                     text_file(env, "Story.\nAll: [LINK FULL VIDEO]"),
                                     dry_run=True, now=NOW, api=NoGoogle(), out=env["out"])
    st = state()
    st["items"]["TH-011-tos-1-p"]["description"] = "Story.\nAll: [LINK FULL VIDEO]"
    yt.save_state(PROFILE, st)
    late = yt.parse_instant(noon(12, 13)) - ys.GUARD_AHEAD
    assert [r["id"] for r in ys.guard_candidates(state(), late)] == ["TH-011-tos-1-p"]


def test_the_cli_needs_a_file_and_runs_the_command(env, monkeypatch, capsys):
    import run_scheduled_posts as cli
    seed([item("TH-002-q", noon(12, 20), status=yt.QUEUED)])
    monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", "youtube-description",
                                      "--profile", PROFILE, "--item", "TH-002-q"])
    with pytest.raises(SystemExit):
        cli.main()
    assert "needs --file" in capsys.readouterr().err
    seen = []
    monkeypatch.setattr(cli.yplan, "set_description",
                        lambda *a, **k: seen.append((a, k)) or (0, {}))
    monkeypatch.setattr(sys, "argv", ["run_scheduled_posts.py", "youtube-description",
                                      "--profile", PROFILE, "--item", "TH-002-q",
                                      "--file", "d.txt", "--dry-run"])
    assert cli.main() == 0
    assert seen[0][0] == (PROFILE, "TH-002-q", "d.txt") and seen[0][1]["dry_run"]
