"""R7 (D-040, DEC-084): Google Drive as the YouTube content root.

* ``metadata_format`` may be a list; the first layout that yields fields wins.
* A missing ``content_root`` refuses intake and schedule before any Google call.
* An item queued from an old root uploads from the same-named folder under the
  current root (and gets its poster there), falling back to what was stored.

The two ``youtube.md`` fixtures copy the structure of the real Top Five
``C-026`` (``## Title`` layout) and ``C-014`` (``### YouTube Shorts`` layout)
files with synthetic text, so no post text is committed (PRINCIPLES §10).
Google and Drive are never reached.
"""
# ruff: noqa: F811
import os
import socket
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from linkedin_automation import youtube_channel as yt  # noqa: E402
from test_youtube_channel import (  # noqa: E402,F401
    NOW, PROFILE, FakeApi, env, give_token, mark_moved, state)

TITLE_SECTIONS_MD = """# C-026 ONE TIP, tip 1: Synthetic Tip: YouTube Shorts

Post: C-026-one-tip-01-vertical-post.mp4 (1 MB, 60 s, 9:16). Thumbnail: poster.

## Title
Synthetic tip title #shorts

## Description
https://example.invalid/newsletter?utm_source=youtube

Synthetic description paragraph one.

More at example.invalid

#AI #shorts

## Pinned comment (Jeff posts it)
Synthetic pinned comment.

## Tags
tip one, tip two, tip three
"""

SHORTS_SECTION_MD = """## C-014 · Synthetic Build (30 s, vertical only)
- **Files:** `C-014-synthetic-vertical.mp4`.
- **Tags:** #AI #Leadership

### YouTube Shorts (2026-11-29)
- **Title:** Synthetic shorts title #shorts
- **Description:**
  Synthetic description line one.

  More at example.invalid

  #AI #shorts
- **Tags:** tag one, tag two, tag three
"""

BOTH = (yt.METADATA_SHORTS_SECTION, yt.METADATA_TITLE_SECTIONS)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def _overlay(env):
    return env["cfg"]["scheduled_posting"]["platforms"]["youtube"]


# ── 1. the format list ──────────────────────────────────────────────────────

def test_a_string_format_works_as_before():
    f, r = yt.metadata_fields(SHORTS_SECTION_MD, yt.METADATA_SHORTS_SECTION)
    assert r is None and f["title"] == "Synthetic shorts title #shorts"
    f, r = yt.metadata_fields(TITLE_SECTIONS_MD, yt.METADATA_TITLE_SECTIONS)
    assert r is None and f["title"] == "Synthetic tip title #shorts"
    # and a string still refuses the other layout with today's reason
    f, r = yt.metadata_fields(TITLE_SECTIONS_MD, yt.METADATA_SHORTS_SECTION)
    assert f is None and r == "no YouTube Shorts section in youtube.md"


@pytest.mark.parametrize("text,title", [
    (SHORTS_SECTION_MD, "Synthetic shorts title #shorts"),
    (TITLE_SECTIONS_MD, "Synthetic tip title #shorts"),
])
def test_a_list_reads_either_layout(text, title):
    for order in (BOTH, list(BOTH), BOTH[::-1]):
        f, r = yt.metadata_fields(text, order)
        assert r is None and f["title"] == title


def test_list_order_decides_when_both_layouts_parse():
    both = SHORTS_SECTION_MD + "\n" + TITLE_SECTIONS_MD
    f, _ = yt.metadata_fields(both, BOTH)
    assert f["title"] == "Synthetic shorts title #shorts"
    f, _ = yt.metadata_fields(both, BOTH[::-1])
    assert f["title"] == "Synthetic tip title #shorts"


def test_a_file_matching_neither_names_the_layouts_tried():
    f, r = yt.metadata_fields("# nothing useful here\n", BOTH)
    assert f is None
    assert "shorts_section" in r and "title_sections" in r
    assert "no YouTube Shorts section in youtube.md" in r


def test_config_accepts_a_format_list_and_refuses_a_bad_one(env):
    _overlay(env)["metadata_format"] = list(BOTH)
    assert yt.youtube_config(PROFILE).metadata_format == BOTH
    for bad in ([], ["nope"], ["shorts_section", 3], 7):
        _overlay(env)["metadata_format"] = bad
        with pytest.raises(yt.YouTubeRefused, match="metadata_format"):
            yt.youtube_config(PROFILE)


def test_intake_reads_a_mixed_root_with_a_format_list(env, tmp_path):
    root = tmp_path / "mixed"
    for name, text in (("C-014-synthetic", SHORTS_SECTION_MD),
                       ("C-026-one-tip-01", TITLE_SECTIONS_MD)):
        d = root / name
        d.mkdir(parents=True)
        (d / "youtube.md").write_text(text, encoding="utf-8")
        (d / (name + "-vertical.mp4")).write_bytes(b"v")
    _overlay(env).update(content_root=str(root), metadata_format=list(BOTH))
    code, s = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == 0 and sorted(s["new"]) == ["C-014-synthetic", "C-026-one-tip-01"]
    assert s["skipped"] == []


# ── 3. a missing root ───────────────────────────────────────────────────────

def _gone(env, tmp_path):
    gone = str(tmp_path / "no-drive")
    _overlay(env)["content_root"] = gone
    return gone


def test_intake_refuses_a_missing_root_with_the_drive_line(env, tmp_path):
    gone = _gone(env, tmp_path)
    code, s = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == yt.EXIT_REFUSED
    assert s["refused"] == ("content_root %s is not available. Is Google Drive for "
                            "desktop running and signed in?" % gone)


def test_a_root_that_is_a_file_is_also_refused(env, tmp_path):
    f = tmp_path / "afile"
    f.write_text("x")
    _overlay(env)["content_root"] = str(f)
    code, s = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == yt.EXIT_REFUSED and "is not available" in s["refused"]


def test_schedule_refuses_a_missing_root_before_any_google_call(env, tmp_path):
    give_token(env)
    mark_moved(env)
    gone = _gone(env, tmp_path)
    api = FakeApi()
    code, s = yt.schedule(PROFILE, now=NOW, api=api, out=env["out"])
    assert code == yt.EXIT_REFUSED
    assert "content_root %s is not available" % gone in s["refused"]
    assert api.calls == []


def test_the_publishing_view_shows_the_line_instead_of_failing(env, tmp_path):
    gone = _gone(env, tmp_path)
    view = yt.publishing_view(PROFILE, now=NOW)
    assert view["skipped"] is None
    assert "content_root %s is not available" % gone in view["intake_note"]


def test_an_existing_root_still_runs(env):
    code, s = yt.intake(PROFILE, now=NOW, out=env["out"])
    assert code == 0 and s["new"]


# ── 4. items queued from an old root ────────────────────────────────────────

def _move_root(env, tmp_path):
    """Queue everything from the fixture root, then point the profile at a new
    root holding the same folders (Drive) with different file bytes."""
    assert yt.intake(PROFILE, now=NOW, out=env["out"])[0] == 0
    old = env["content_root"]
    new = str(tmp_path / "drive")
    os.makedirs(new)
    for name in os.listdir(old):
        src = os.path.join(old, name)
        if os.path.isdir(src) and name[0] == "C":
            os.makedirs(os.path.join(new, name))
            for fn in os.listdir(src):
                with open(os.path.join(new, name, fn), "wb") as f:
                    f.write(b"drive")
    _overlay(env)["content_root"] = new
    return old, new


def test_schedule_uploads_from_the_current_root_not_the_stored_path(env, tmp_path):
    old, new = _move_root(env, tmp_path)
    give_token(env)
    mark_moved(env)
    api = FakeApi()
    code, _s = yt.schedule(PROFILE, max_uploads=1, now=NOW, api=api, out=env["out"])
    assert code == 0
    media = api.uploads[0][0]
    assert os.path.normcase(os.path.normpath(media)).startswith(
        os.path.normcase(os.path.normpath(new)))
    rec = state(env)["items"]["C-001-where-did-my-rule-go"]
    assert os.path.normpath(rec["source_folder"]).startswith(os.path.normpath(old))


def test_a_folder_gone_from_the_new_root_falls_back_to_the_stored_path(env, tmp_path):
    old, new = _move_root(env, tmp_path)
    import shutil
    shutil.rmtree(os.path.join(new, "C-001-where-did-my-rule-go"))
    give_token(env)
    mark_moved(env)
    api = FakeApi()
    code, _s = yt.schedule(PROFILE, max_uploads=1, now=NOW, api=api, out=env["out"])
    assert code == 0
    assert os.path.normpath(api.uploads[0][0]).startswith(os.path.normpath(old))


def test_the_poster_comes_from_the_current_root(env, tmp_path):
    old, new = _move_root(env, tmp_path)
    name = "C-001-where-did-my-rule-go"
    rec = state(env)["items"][name]
    cfg = yt.youtube_config(PROFILE)
    assert yt.poster_path(rec, cfg) is None
    poster = os.path.join(new, name, name + yt.POSTER_SUFFIX)
    with open(poster, "wb") as f:
        f.write(b"png")
    assert yt.poster_path(rec, cfg) == poster
