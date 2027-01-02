"""D-066 Q1 and Q2: stricter LinkedIn selection and generation from the jeff register.

No network: the OpenAI client is a scripted fake. The Dec 29-30 fixture holds
the redacted texts of the 8 job/recruiter posts Jeff trashed by hand and the 9
good posts (10 records; one author appears twice) named in D-066.
"""

import json
import os
import random

import pytest

from linkedin_automation import comment_generator as gen
from linkedin_automation import dashboard
from linkedin_automation import linkedin_register as lr
from linkedin_automation import post_finder as pf
from linkedin_automation import post_store
from linkedin_automation import profile_manager as pm
from linkedin_automation.post_store import NEW, TRASH, GENERATED, PostStore

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(HERE, "fixtures", "engagement", "linkedin_dec29_30.json")
ACTIVITY = "https://www.linkedin.com/feed/update/urn:li:activity:{}/"

with open(FIXTURE, encoding="utf-8") as _f:
    DEC = json.load(_f)


# ─── Q1.2 / Q1.3: job posts and self-intros are caught before the evaluator ──

def test_the_fixture_holds_8_job_posts_and_the_good_posts():
    assert len(DEC["job"]) == 8
    assert len(DEC["good"]) == 10


@pytest.mark.parametrize("text", DEC["job"], ids=lambda t: t[:30])
def test_each_dec_job_post_is_caught_by_the_job_or_self_intro_rule(text):
    assert pf.is_job_post(text) or pf.is_self_intro(text)
    reason = pf.classify_ad("Someone", text, "https://www.linkedin.com/in/someone", False)
    assert post_store.ad_reason_to_trash_reason(reason) in (
        post_store.REASON_JOB, post_store.REASON_SELF_INTRO)


@pytest.mark.parametrize("text", DEC["good"], ids=lambda t: t[:30])
def test_each_dec_good_post_is_not_caught(text):
    assert not pf.is_job_post(text)
    assert not pf.is_self_intro(text)
    assert pf.classify_ad("Someone", text, "https://www.linkedin.com/in/someone", False) is None


@pytest.mark.parametrize("text", [
    "Job Title: Data Engineer. Remote.",
    "Pay: $60-$120/hour, fully remote",
    "We pay $45 per hour for this",
    "Great role #hiring in Austin",
    "Please send me your updated resume today",
    "Apply here for the role",
    "I am looking for a Senior Data Engineer in Dallas",
    "We're hiring across the org",
    "REQUIRED QUALIFICATIONS: Python",
    "Contract length: 12 months, start ASAP",
    "Local candidates only",
    "visa: H1B, GC and USC welcome",
    "hiring now. Location: Remote",
])
def test_one_strong_signal_is_enough(text):
    assert pf.is_job_post(text)


@pytest.mark.parametrize("text", [
    "Much of the IT industry remains cautious on hiring this quarter.",
    "The position of the model in the pipeline matters more than its size.",
    "I'm hiring for a role at the intersection of research and ML.",
])
def test_a_post_about_work_is_not_a_job_post(text):
    assert not pf.is_job_post(text)


@pytest.mark.parametrize("text", [
    "Happy to share that I joined a new team",
    "I'm happy to share my news",
    "Excited to announce that I am starting at Acme",
    "Today marks my work anniversary",
    "I've completed the course",
    "Proud of this certificate",
    "A little digital introduction to what I do",
    "I am open to work in ML",
])
def test_self_intro_and_milestone_posts_are_caught(text):
    assert pf.is_self_intro(text)
    reason = pf.classify_ad("Someone", text, "https://www.linkedin.com/in/someone", False)
    assert post_store.ad_reason_to_trash_reason(reason) == post_store.REASON_SELF_INTRO


# ─── Q1.1: word boundaries ───────────────────────────────────────────────────

def test_keywords_match_whole_words_only():
    analyzer = pf.ContentAnalyzer(keywords_tier1=["ai", "unity"], keywords_tier2=["ml"])
    miss = analyzer.analyze("Send me an email about the opportunity, it is html heavy work.")
    assert miss[2] == []
    hit = analyzer.analyze("AI changes how unity gets built, and ML too. A longer sentence.")
    assert hit[2] == ["ai", "unity", "ml"]


def test_multi_word_terms_match_as_phrases():
    assert pf.has_term("ai agents", "new ai agents ship")
    assert not pf.has_term("ai agents", "a paid agents list")
    assert pf.has_term("#opentowork", "i am #opentowork now")
    assert not pf.has_term("intern", "an internal tool")


# ─── Q1.4: sticky trash ──────────────────────────────────────────────────────

@pytest.fixture
def store(tmp_path):
    return PostStore(path=str(tmp_path / "posts_db.json"))


def _post(n, text="some post text about agents"):
    return {"url": ACTIVITY.format(n), "author_name": "A", "text": text}


@pytest.mark.parametrize("reason", [post_store.REASON_JOB, post_store.REASON_AD,
                                    post_store.REASON_SELF_INTRO])
def test_filter_trash_never_returns_to_new_on_a_rescrape(store, reason):
    key = store.upsert_scraped(_post(1), status=TRASH, reason=reason)
    store.upsert_scraped(_post(1), status=NEW)
    assert store.get(key)["status"] == TRASH
    assert store.get(key)["trash_reason"] == reason


@pytest.mark.parametrize("reason", [post_store.REASON_LOW_QUALITY, post_store.REASON_NO_URL,
                                    post_store.REASON_EVALUATOR_REJECTED,
                                    post_store.REASON_TOO_OLD])
def test_other_auto_trash_still_adopts_the_new_computation(store, reason):
    key = store.upsert_scraped(_post(2), status=TRASH, reason=reason)
    store.upsert_scraped(_post(2), status=NEW)
    assert store.get(key)["status"] == NEW


def test_sticky_filter_trash_can_still_be_restored_by_hand(store):
    key = store.upsert_scraped(_post(3), status=TRASH, reason=post_store.REASON_JOB)
    assert store.restore(key) is True
    assert store.get(key)["status"] == NEW


# ─── Q1.5: post age ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("card, hours, headline", [
    ("Feed post\nJane Doe\n• 3rd+\nAI Developer | Builder\n2d •\nPost text", 48.0,
     "AI Developer | Builder"),
    ("Feed post\nSome Company\n16h •\nPost text", 16.0, ""),
    ("Jane Doe\nEngineer\n3w • Edited •\ntext", 504.0, "Engineer"),
    ("Jane Doe\nEngineer\n45m •\ntext", 0.75, "Engineer"),
    ("Jane Doe\nEngineer\nnow •\ntext", 0.0, "Engineer"),
    ("Jane Doe\nEngineer\n5h\ntext", 5.0, "Engineer"),
])
def test_relative_age_and_headline_are_parsed(card, hours, headline):
    age, head = pf.parse_card_header(card, "Jane Doe" if "Jane" in card else "Some Company")
    assert age == pytest.approx(hours)
    assert head == headline


@pytest.mark.parametrize("card", ["", "Jane Doe\nNo time here\nSome text 2d later",
                                  "Jane Doe\n12 dogs • walked\ntext"])
def test_a_card_without_a_time_line_has_unknown_age(card):
    assert pf.parse_card_header(card, "Jane Doe") == (None, "")


def test_the_store_record_carries_the_evaluator_fields_and_a_posted_at():
    post = pf.LinkedInPost(url=ACTIVITY.format(4), author_name="A", text="t" * 40,
                           likes=12, comments=3, posted_age_hours=5.0,
                           author_headline="Engineer",
                           extracted_at="2027-01-01T12:00:00")
    rec = pf.LinkedInAIPostFinder._store_record(post)
    assert rec["likes"] == 12 and rec["comments"] == 3
    assert rec["author_headline"] == "Engineer"
    assert rec["posted_at"] == "2027-01-01T07:00:00"


def test_the_age_limit_is_96_hours():
    assert pf.MAX_POST_AGE_HOURS == 96


# ─── Q1.6: the generate input carries the real data ─────────────────────────

def test_generate_input_carries_likes_comments_headline_and_age(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "get_timeline_dir", lambda profile_name=None: str(tmp_path))
    posted = "2027-01-01T00:00:00"
    recs = [{"url": ACTIVITY.format(5), "text": "x", "author": "A", "likes": 12,
             "comments": 3, "author_headline": "Engineer", "posted_at": posted},
            {"url": ACTIVITY.format(6), "text": "y", "author": "B"}]
    path, n = dashboard._write_lifecycle_input("t", recs)
    with open(path, encoding="utf-8") as f:
        posts = json.load(f)["quality_posts"]
    assert n == 2
    assert posts[0]["likes"] == 12 and posts[0]["comments"] == 3
    assert posts[0]["author_headline"] == "Engineer"
    assert posts[0]["posted_age_hours"] > 0
    assert "likes" not in posts[1] and "posted_age_hours" not in posts[1]


def test_evaluator_slots_show_real_values_and_unknown_when_missing():
    full = lr.evaluator_user({"text": "Post body", "author_name": "Jane", "likes": 12,
                              "comments": 3, "author_headline": "Engineer",
                              "posted_age_hours": 5})
    assert "ENGAGEMENT: 12 reactions, 3 comments" in full
    assert "AUTHOR: Jane (Engineer)" in full
    assert "POSTED: 5 hours ago" in full
    bare = lr.evaluator_user({"text": "Post body", "author_name": "Jane"})
    assert "ENGAGEMENT: unknown reactions, unknown comments" in bare
    assert "POSTED: unknown" in bare
    assert "0 likes, 0 comments" not in bare
    assert '{"verdict": "<engage|skip>"' in bare      # the JSON braces stay


# ─── Q1.7 / Q1.8: the strict evaluator, its gate and the order ──────────────

class _Resp:
    def __init__(self, content):
        self.choices = [type("C", (), {"message": type("M", (), {"content": content})})]


class FakeClient:
    """Evaluator calls get ``evaluations`` in order (an Exception is raised);
    generation calls get ``drafts``; relevance calls get YES."""

    def __init__(self, evaluations=(), drafts=()):
        self.evaluations = list(evaluations)
        self.drafts = list(drafts)
        self.calls = []
        owner = self

        class _Completions:
            def create(self, model, messages, **kwargs):
                owner.calls.append((messages, kwargs))
                user = messages[-1]["content"]
                if "Answer with exactly YES or NO" in user:
                    return _Resp("YES")
                if kwargs.get("response_format"):
                    item = owner.evaluations.pop(0)
                    if isinstance(item, Exception):
                        raise item
                    return _Resp(item if isinstance(item, str) else json.dumps(item))
                return _Resp(owner.drafts.pop(0) if owner.drafts else "default comment.")

        self.chat = type("Chat", (), {"completions": _Completions()})()


@pytest.fixture
def make_generator(monkeypatch, comments_dir, tmp_path):
    monkeypatch.chdir(tmp_path)                    # api_usage.jsonl lands in tmp
    monkeypatch.setattr(gen, "OpenAI", lambda **k: object())
    monkeypatch.setattr(pm, "get_profile_config", lambda profile_name=None: {})
    monkeypatch.setattr(gen.time, "sleep", lambda s: None)

    def _make(profile="jeff", client=None):
        g = gen.AuthenticCommentGenerator("in.json", profile_name=profile,
                                          platform=gen.platform_policy.LINKEDIN)
        g.client = client or FakeClient()
        return g
    return _make


def _ev(**kw):
    base = {"verdict": "engage", "skip_reason": "none", "fit": 7, "substance": 7,
            "conversation_potential": 5, "hook": "the planner/executor split",
            "approach": "precise_question", "reason": "r"}
    base.update(kw)
    return base


def test_only_jeff_uses_the_register(make_generator):
    assert make_generator("jeff").uses_linkedin_register is True
    assert make_generator("other").uses_linkedin_register is False


def test_the_evaluator_sends_the_register_verbatim_in_json_mode_at_0_2(make_generator):
    client = FakeClient(evaluations=[_ev()])
    g = make_generator(client=client)
    g.evaluate_post_quality({"text": "Post", "author_name": "Jane"})
    messages, kwargs = client.calls[0]
    assert messages[0]["content"] == lr.EVALUATOR_SYSTEM
    assert messages[1]["content"] == lr.evaluator_user({"text": "Post", "author_name": "Jane"})
    assert kwargs["temperature"] == 0.2
    assert kwargs["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("evaluation, passed", [
    (_ev(), True),
    (_ev(fit=6, substance=6), True),
    (_ev(fit=5), False),
    (_ev(substance=5), False),
    (_ev(hook=""), False),
    (_ev(hook="   "), False),
    (_ev(verdict="skip"), False),
    (_ev(fit="high"), False),
    ("not a dict", False),
])
def test_the_gate(evaluation, passed):
    assert lr.gate(evaluation)[0] is passed


@pytest.mark.parametrize("failure", [RuntimeError("API down"), "not json at all", "[1, 2]"])
def test_an_evaluator_error_means_skip_and_trash_evaluator_error(make_generator, failure):
    g = make_generator(client=FakeClient(evaluations=[failure]))
    store = PostStore("jeff")
    store.upsert_scraped(_post(7), status=NEW)
    store.save()
    selected = g.select_best_posts([dict(_post(7))])
    assert selected == []
    g._trash_rejected_in_store()
    rec = PostStore("jeff").get(post_store.post_key(_post(7)))
    assert rec["status"] == TRASH
    assert rec["trash_reason"] == post_store.REASON_EVALUATOR_ERROR


def test_a_gate_skip_is_trashed_with_the_skip_reason(make_generator):
    g = make_generator(client=FakeClient(evaluations=[_ev(verdict="skip", skip_reason="job")]))
    store = PostStore("jeff")
    store.upsert_scraped(_post(8), status=NEW)
    store.save()
    assert g.select_best_posts([dict(_post(8))]) == []
    g._trash_rejected_in_store()
    rec = PostStore("jeff").get(post_store.post_key(_post(8)))
    assert rec["trash_reason"] == post_store.REASON_EVALUATOR_REJECTED
    assert rec["skip_reason"] == "job"


def test_passing_posts_are_ordered_by_fit_substance_conversation(make_generator):
    evs = [_ev(fit=6, substance=6, conversation_potential=1),
           _ev(fit=9, substance=8, conversation_potential=7),
           _ev(fit=7, substance=7, conversation_potential=3),
           _ev(fit=4)]
    g = make_generator(client=FakeClient(evaluations=evs))
    posts = [dict(_post(n)) for n in (10, 11, 12, 13)]
    selected = g.select_best_posts(posts)
    assert [p["url"] for p in selected] == [ACTIVITY.format(11), ACTIVITY.format(12),
                                          ACTIVITY.format(10)]


def test_other_profiles_keep_the_old_evaluator(make_generator):
    client = FakeClient(evaluations=[{"verdict": "engage"}])
    g = make_generator("other", client=client)
    g.evaluate_post_quality({"text": "Post"})
    assert client.calls[0][0][0]["content"] != lr.EVALUATOR_SYSTEM


# ─── Q2.1: the prompt is built from the register ─────────────────────────────

def test_the_jeff_prompt_holds_the_register_and_none_of_the_old_table(make_generator):
    g = make_generator()
    post = {"text": "We version code. Why not decisions?", "author_name": "Jane"}
    prompt = g.register_prompt(post, _ev(approach="different_view"))
    assert "HOOK: the planner/executor split" in prompt
    assert lr.APPROACH_INSTRUCTIONS["different_view"] in prompt
    for i, rule in enumerate(lr.RULES, 1):
        assert "%d. %s" % (i, rule) in prompt
    assert sum(1 for ex in lr.EXAMPLES if ex in prompt) == 1
    assert "Never reuse a detail from this example." in prompt
    assert any(b in prompt for b in lr.LENGTH_BUCKETS)
    for old in ("SHORT EXAMPLES", "Opening styles", "PROFILE (write as", "Style: ",
                "genuine_curious", "THREE HARD RULES", "I tried something similar"):
        assert old not in prompt


def test_the_generation_call_uses_the_register_system_voice(make_generator):
    client = FakeClient(drafts=["The planner split is the clever part here."])
    g = make_generator(client=client)
    out = g.generate_comment({"text": "Post", "author_name": "Jane", "url": "u"}, _ev())
    assert out and out["comment"] == "The planner split is the clever part here."
    assert client.calls[0][0][0]["content"] == lr.SYSTEM_VOICE


# ─── Q2.2: validators ────────────────────────────────────────────────────────

CLEAN = "Versioning the decision instead of the code is a sharp frame."


def test_a_clean_comment_passes():
    assert lr.validate(CLEAN, "Jane Doe") == []


@pytest.mark.parametrize("word", lr.BANNED_WORDS)
def test_each_banned_word_rejects(word):
    assert lr.validate("Honestly %s for the pipeline." % word, "Jane")


@pytest.mark.parametrize("phrase", lr.BANNED_PHRASES)
def test_each_banned_phrase_rejects(phrase):
    assert lr.validate("So %s this with the planner." % phrase.strip(), "Jane")


@pytest.mark.parametrize("ending", lr.BANNED_ENDINGS)
def test_each_banned_ending_rejects(ending):
    assert lr.validate("The planner split is clever, %s" % ending, "Jane")


@pytest.mark.parametrize("text", [
    "Jane, the planner split is clever.",
    "The planner split is clever - and cheap.",
    "The planner split is clever\u2014and cheap.",
    "The planner split is clever\u2013and cheap.",
    "Is it cheap? Is it fast?",
])
def test_each_banned_shape_rejects(text):
    assert lr.validate(text, "Jane Doe")


def test_i_have_seen_rejects_with_either_apostrophe():
    assert lr.validate("I've seen it balloon budgets.", "Jane")
    assert lr.validate("I\u2019ve seen it balloon budgets.", "Jane")


def test_61_words_rejects_and_60_passes():
    assert lr.validate(" ".join(["word"] * 60) + ".", "Jane") == []
    assert any("too_long" in i for i in lr.validate(" ".join(["word"] * 61), "Jane"))


def test_whole_words_only_for_endings_and_words():
    assert lr.validate("Would this run on a Nano?", "Jane") == []
    assert lr.validate("The crucible of agents.", "Jane") == []       # not "crucial"


def test_the_generator_rejects_what_the_register_rejects(make_generator):
    g = make_generator(client=FakeClient(drafts=["I've seen it balloon budgets."] * 3))
    assert g.generate_comment({"text": "Post", "author_name": "Jane", "url": "u"}, _ev()) is None
    assert any("I've seen" in i for i in g.last_failed_attempt["issues"])


# ─── Q2.3: no fallback ───────────────────────────────────────────────────────

@pytest.mark.parametrize("profile", ["jeff", "other"])
def test_a_failed_generation_returns_no_draft(make_generator, profile):
    bad = "Great post, thanks for sharing - right?"
    g = make_generator(profile, client=FakeClient(drafts=[bad] * 3))
    assert g.generate_comment({"text": "Post", "author_name": "Jane", "url": "u"}, _ev()) is None
    assert g.last_failed_attempt["comment"] == bad
    assert g.last_failed_attempt["attempt"] == 3


def test_a_failed_generation_is_trashed_and_never_becomes_a_draft(make_generator, tmp_path):
    bad = "Great post, thanks for sharing - right?"
    evs = [_ev()]
    g = make_generator(client=FakeClient(evaluations=evs, drafts=[bad] * 3))
    store = PostStore("jeff")
    store.upsert_scraped(_post(20), status=NEW)
    store.save()
    with open(g.input_file, "w", encoding="utf-8") as f:
        json.dump({"quality_posts": [_post(20)]}, f)
    results = g.generate_all_comments()
    assert results == []
    rec = PostStore("jeff").get(post_store.post_key(_post(20)))
    assert rec["status"] == TRASH
    assert rec["trash_reason"] == post_store.REASON_GENERATION_FAILED
    assert rec["comment"] is None
    assert rec["comment_meta"]["last_attempt"]["comment"] == bad


def test_an_api_error_is_not_a_generation_failure(make_generator):
    class Boom(FakeClient):
        def __init__(self):
            super().__init__()
            self.chat = type("Chat", (), {"completions": type(
                "X", (), {"create": lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))})()})()
    g = make_generator(client=Boom())
    assert g.generate_comment({"text": "Post", "author_name": "Jane"}, _ev()) is None
    assert g.last_failed_attempt is None


def test_mark_generation_failed_moves_only_new(store):
    key = store.upsert_scraped(_post(21), status=NEW)
    store.mark_generated(key, "draft")
    assert store.mark_generation_failed(key, {"comment": "x"}) is False
    assert store.get(key)["status"] == GENERATED


def test_random_is_not_reseeded_by_the_prompt():
    rng = random.Random(1)
    a = lr.render_prompt({"text": "t"}, _ev(), rng, 500)
    rng = random.Random(1)
    assert lr.render_prompt({"text": "t"}, _ev(), rng, 500) == a
