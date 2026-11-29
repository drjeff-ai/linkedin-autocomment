"""Review flags on YouTube drafts (D-036 R3): ``unfilled slot`` and ``same
opening as <key>``. Advisory only: they never change the text and never block
an approval. Google is ``FakeApi``, OpenAI is ``FakeGenerator``.
"""

import pytest

from linkedin_automation import post_store
from linkedin_automation import youtube_engage as ye
from test_youtube_engage import CREATOR_B, PROFILE, seed, store
from test_youtube_redraft import redraft
from test_youtube_engage_dashboard import client  # noqa: F401  (a fixture)
import test_youtube_engage as base

env = base.env

OLD = "an older draft that is waiting"


def flags_of(key):
    return store().get(key)["comment_meta"]["flags"]


# ── unfilled slot: fires and does not fire ──────────────────────────────────

@pytest.mark.parametrize("text", [
    "[a detail from this video]. nope.", "wait, why does [the door] open", "oops ] only"])
def test_an_unfilled_slot_is_flagged(env, text):
    seed(comment=OLD, approve=False)
    redraft(env, ["vidNEW1"], text=text)
    assert flags_of("vidNEW1") == [ye.FLAG_UNFILLED_SLOT]
    assert store().get("vidNEW1")["comment"] == text  # the text is never changed


def test_a_filled_comment_has_no_slot_flag(env):
    seed(comment=OLD, approve=False)
    redraft(env, ["vidNEW1"], text="wait, why does the door open twice")
    assert flags_of("vidNEW1") == []


# ── same opening: fires and does not fire ───────────────────────────────────

def test_the_same_first_two_words_as_another_draft_are_flagged(env):
    seed("vidNEW1", comment="that last twist was rough", approve=False)
    seed("vidNEW2", comment=OLD, approve=False, creator=CREATOR_B)
    _c, summary, _a, _m = redraft(env, ["vidNEW2"], text="THAT, last frame? nope.")
    assert flags_of("vidNEW2") == [ye.FLAG_SAME_OPENING % "vidNEW1"]
    assert summary["review_flagged"] == ["vidNEW2"]
    assert any("1 with review flags" in ln for ln in env["lines"])
    # The other draft is untouched by this run.
    assert store().get("vidNEW1")["comment"] == "that last twist was rough"


def test_a_different_second_word_or_one_word_is_not_flagged(env):
    seed("vidNEW1", comment="that last twist was rough", approve=False)
    seed("vidNEW2", comment=OLD, approve=False, creator=CREATOR_B)
    redraft(env, ["vidNEW2"], text="that first twist was rough")
    assert flags_of("vidNEW2") == []
    redraft(env, ["vidNEW2"], text="that.")
    assert flags_of("vidNEW2") == []


def test_a_posted_draft_and_the_draft_itself_do_not_count(env):
    seed("vidNEW1", comment="that last twist was rough", approve=True,
         status=post_store.COMMENTED)
    seed("vidNEW2", comment="that last twist was OLD", approve=False, creator=CREATOR_B)
    # vidNEW1 is posted, and vidNEW2's own old text is being replaced.
    _c, summary, _a, _m = redraft(env, ["vidNEW2"], text="that last twist, again")
    assert flags_of("vidNEW2") == [] and summary["review_flagged"] == []


def test_review_flags_helper_both_directions(env):
    seed("vidNEW1", comment="that last twist", approve=False)
    s = store()
    assert ye.review_flags("that last one", "x", s) == [ye.FLAG_SAME_OPENING % "vidNEW1"]
    assert ye.review_flags("this last one", "x", s) == []
    assert ye.review_flags(None, "x", s) == []


# ── the API view, and approval still works ──────────────────────────────────

def test_the_flags_show_in_the_api_view_and_approval_still_works(client, env):  # noqa: F811
    seed("vidNEW1", comment="that last twist was rough", approve=False)
    seed("vidNEW2", comment=OLD, approve=False, creator=CREATOR_B)
    redraft(env, ["vidNEW2"], text="that last [detail] twist")
    view = {c["key"]: c for c in client.get(
        "/api/comments/%s?platform=youtube" % PROFILE).get_json()["comments"]}
    assert view["vidNEW2"]["flags"] == [ye.FLAG_UNFILLED_SLOT, ye.FLAG_SAME_OPENING % "vidNEW1"]
    assert view["vidNEW1"]["flags"] == []
    res = client.post("/api/comments/%s/approve?platform=youtube" % PROFILE,
                      json={"key": "vidNEW2", "comment": "that last [detail] twist"})
    assert res.status_code == 200
    rec = store().get("vidNEW2")
    assert post_store.is_approved(rec) and rec["comment"] == "that last [detail] twist"
    assert ye.approve_refusal(PROFILE, rec, None) is None
