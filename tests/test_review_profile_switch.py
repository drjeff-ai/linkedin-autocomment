"""D-034 R1: the Review list follows the selected profile, and approvals never
cross profiles.

The suite has no browser tests, so the page's behaviour is pinned two ways:
the API each profile/platform serves (what the page draws and counts), and the
served HTML's function bodies (parsed, not grepped for a mention), checking the
wiring that made the list stay on the previous profile. The in-browser run is a
human check, named in UPDATES.
"""

import re

import pytest

from linkedin_automation import dashboard
from linkedin_automation import post_store
from linkedin_automation import youtube_engage as ye
from test_youtube_engage import NOW, PROFILE, env, seed, store, video  # noqa: F401  (env is a fixture)

OTHER = "teratomahouse"


@pytest.fixture
def client(env):  # noqa: F811
    dashboard.app.config["TESTING"] = True
    return dashboard.app.test_client()


def seed_other(key="vidHORROR", comment="that reveal at 6:10 earned the dread"):
    """One drafted, unapproved YouTube record in the OTHER profile's store."""
    s = ye.load_store(OTHER)
    s.posts[key] = ye._video_record(video(key, 1), NOW)
    s.mark_generated(key, comment, {})
    s.save()
    return key


# ── the API each profile and platform serves ────────────────────────────────

def test_each_profile_lists_its_own_drafts(client):
    seed(approve=False)
    seed_other()
    mine = client.get("/api/comments/%s?platform=youtube" % PROFILE).get_json()
    theirs = client.get("/api/comments/%s?platform=youtube" % OTHER).get_json()
    assert [c["key"] for c in mine["comments"]] == ["vidNEW1"]
    assert [c["key"] for c in theirs["comments"]] == ["vidHORROR"]
    assert mine["comments"] != theirs["comments"]


def test_tab_counts_are_total_per_platform_and_profile(client):
    seed("vidNEW1", approve=False)
    seed("vidNEW2", approve=False)
    seed_other()
    assert client.get("/api/comments/%s?platform=youtube" % PROFILE).get_json()["total"] == 2
    assert client.get("/api/comments/%s?platform=youtube" % OTHER).get_json()["total"] == 1
    # LinkedIn has none for either; an approved draft is not "waiting".
    assert client.get("/api/comments/%s" % PROFILE).get_json()["total"] == 0
    seed("vidNEW2", approve=True)
    assert client.get("/api/comments/%s?platform=youtube" % PROFILE).get_json()["total"] == 1


# ── approvals never cross profiles ──────────────────────────────────────────

def test_approve_refuses_a_key_the_profile_does_not_hold(client):
    seed(approve=False)
    res = client.post("/api/comments/%s/approve?platform=youtube" % OTHER,
                      json={"key": "vidNEW1", "comment": "the 4:10 chart made it click"})
    assert res.status_code == 409 and res.get_json()["reason"] == post_store.REFUSE_NO_RECORD
    assert not post_store.is_approved(store().get("vidNEW1"))


def test_a_body_naming_another_profile_is_refused_even_when_the_key_exists(client):
    """The shown drafts were loaded for OTHER; the URL says PROFILE."""
    seed(approve=False)
    for route, body in (
        ("approve", {"key": "vidNEW1", "comment": "fine text here", "profile": OTHER}),
        ("approve_all", {"items": [{"key": "vidNEW1"}], "count": 1, "confirm": True,
                         "profile": OTHER}),
        ("save", {"comments": [{"key": "vidNEW1", "comment": "edited"}], "profile": OTHER}),
    ):
        res = client.post("/api/comments/%s/%s?platform=youtube" % (PROFILE, route), json=body)
        assert res.status_code == 409, route
        assert res.get_json()["reason"] == "profile_mismatch", route
    res = client.post("/api/posts/%s/reject?platform=youtube" % PROFILE,
                      json={"key": "vidNEW1", "profile": OTHER})
    assert res.status_code == 409 and res.get_json()["reason"] == "profile_mismatch"
    rec = store().get("vidNEW1")
    assert not post_store.is_approved(rec) and rec["status"] == post_store.GENERATED
    assert rec["comment"] == "the eval drift point is the useful bit"


def test_a_body_naming_the_same_profile_is_accepted(client):
    """The refusal can fire AND pass: the matching profile still approves."""
    seed(approve=False)
    res = client.post("/api/comments/%s/approve?platform=youtube" % PROFILE,
                      json={"key": "vidNEW1", "comment": "the 4:10 chart made it click",
                            "profile": PROFILE})
    assert res.status_code == 200
    assert post_store.is_approved(store().get("vidNEW1"))


# ── the page's wiring (parsed function bodies) ──────────────────────────────

@pytest.fixture(scope="module")
def html():
    with dashboard.app.test_client() as c:
        return c.get("/").get_data(as_text=True)


def body_of(html, name):
    """The text of ``function name(...) {...}`` by brace matching."""
    m = re.search(r"(?:async )?function %s\(" % re.escape(name), html)
    assert m, name
    start = html.index("{", html.index(")", m.end()))
    depth, i = 0, start
    while True:
        ch = html[i]
        depth += (ch == "{") - (ch == "}")
        i += 1
        if depth == 0:
            return html[m.start():i]


def test_switch_profile_redraws_the_review_list(html):
    sp = body_of(html, "switchProfile")
    assert re.search(r"loadExistingComments\(\)\.then\(renderComments\)", sp)
    # and clears the previous profile's list before the new one arrives
    assert "commentsLoadedFor = null" in sp


def test_render_drops_drafts_loaded_for_another_profile_or_tab(html):
    rc = body_of(html, "renderComments")
    assert "reviewShownIsCurrent()" in rc
    assert rc.index("reviewShownIsCurrent()") < rc.index("commentsData.comments")
    shown = body_of(html, "reviewShownIsCurrent")
    assert "commentsLoadedFor.profile === currentProfile" in shown
    assert "commentsLoadedFor.platform === reviewPlatform" in shown


def test_a_stale_load_is_dropped_and_the_later_one_wins(html):
    ld = body_of(html, "loadExistingComments")
    assert "++reviewLoadSeq" in ld
    guard = ld.index("seq !== reviewLoadSeq")
    assert guard < ld.index("commentsData = data")
    assert "profile !== currentProfile" in ld and "platform !== reviewPlatform" in ld


@pytest.mark.parametrize("fn,route", [
    ("approveComment", "/approve"), ("approveAllShown", "/approve_all"),
    ("saveComments", "/save"), ("removeComment", "/reject")])
def test_every_review_mutation_targets_the_loaded_profile(html, fn, route):
    b = body_of(html, fn)
    assert "reviewTarget()" in b
    assert "t.profile" in b and route in b
    assert "profile: t.profile" in b
    # the request URL is built from the loaded target, not from currentProfile
    assert not re.search(r"fetch\(`[^`]*\$\{currentProfile\}", b)


def test_the_tab_buttons_carry_a_count_and_refresh_on_every_change(html):
    assert "reviewTab-linkedin" in html and "reviewTab-youtube" in html
    assert "(${n})" in body_of(html, "updateReviewTabButtons")
    assert "loadReviewTabCounts();" in body_of(html, "loadExistingComments")
    # approve, remove, save and approve-all all re-read through that loader
    for fn in ("approveComment", "approveAllShown", "saveComments", "removeComment"):
        assert "loadExistingComments()" in body_of(html, fn), fn
    assert "loadExistingComments()" in body_of(html, "setReviewPlatform")
    assert "loadExistingComments()" in body_of(html, "switchProfile")
