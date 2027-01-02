"""D-066 Q3: the YouTube selection gate, the 48-hour order, and YouTube prompts
that render only the register.

Google is the Y1 suite's ``FakeApi`` and OpenAI its ``FakeGenerator`` (or a
fake client for the real generator); the suite's socket guard stays on. No
prompt text is written here: every string checked comes from the register or
``youtube-selection.md`` through the module constants.
"""

import json
import random
from datetime import timedelta
from types import SimpleNamespace

import pytest

from linkedin_automation import comment_generator as gen
from linkedin_automation import platform_policy as pp
from linkedin_automation import post_store
from linkedin_automation import profile_manager as pm
from linkedin_automation import youtube_channel as yt
from linkedin_automation import youtube_engage as ye
from linkedin_automation import youtube_selection as ys
import test_youtube_engage as base
from test_youtube_engage import (NOW, PASSING_EVALUATION, PROFILE, FakeApi, FakeGenerator,
                                 quota_entries, store, usage_lines, video)

env = base.env


def cid(n):
    return "UC%022d" % n


def seed_new(key, hours_ago, creator, title=None,
             description="A synthetic description with enough words.", **yd):
    """A NEW video record, as find lands it."""
    s = store()
    v = video(key, 0, title=title, description=description, channel=creator)
    v["published_at"] = yt.utc_z(NOW - timedelta(hours=hours_ago))
    rec = ye._video_record(v, NOW)
    rec["youtube"].update(yd)
    s.posts[key] = rec
    s.save()
    return key


def run_draft(env, api=None, evaluation=None, limits=None, limit=12, **kw):
    api = api or FakeApi(env)
    gens = {}

    def make(profile, variant):
        gens[variant] = FakeGenerator(profile, variant, evaluation=evaluation, **kw)
        return gens[variant]
    code, summary = ye.draft(PROFILE, limit=limit, now=NOW, api=api, make_generator=make,
                             out=env["out"],
                             limits=limits if limits is not None else {ye.KIND_VIDEO: limit})
    return code, summary, api, gens


def by_title(table):
    """An evaluation per video title; titles not in ``table`` pass."""
    def evaluate(fields, brand):
        return table.get(fields["title"], PASSING_EVALUATION)
    return evaluate


# ── language (Q3.2) ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("declared,audio,title,desc,expected", [
    ("en-US", None, "x", "", ("en-US", True)),
    ("es", "en", "An English title", "", ("es", False)),
    (None, "en-GB", "x", "", ("en-GB", True)),
    (None, "pt", "x", "", ("pt", False)),
    ("und", None, "Plain words only", "", ("English", True)),
    (None, None, "Как работают агенты", "описание", ("non-English", False)),
    (None, None, "AIエージェントの使い方", "", ("non-English", False)),
    (None, None, "How agents work", "A plain description", ("English", True)),
])
def test_the_language_is_declared_first_then_the_script(declared, audio, title, desc, expected):
    assert ys.language_for(declared, audio, title, desc) == expected


def test_the_script_threshold_is_30_percent():
    seven_latin_three_other = "abcdefg" + "жзи"
    assert ys.non_latin_share(seven_latin_three_other) == pytest.approx(0.3)
    assert ys.language_for(None, None, seven_latin_three_other, "")[1] is True
    assert ys.language_for(None, None, "abcdef" + "жзий", "")[1] is False


def test_a_non_english_title_is_skipped_before_any_openai_call(env):
    # Six words and a three-word line, so the no-content skip does not fire first.
    seed_new("vidJA", 2, cid(1), title="AIエージェント の 使い方 を 解説 します",
             description="これは 詳しい 説明 です")
    seed_new("vidES", 3, cid(2))
    api = FakeApi(env)
    api.details["vidES"] = {"duration": "PT8M", "views": 50, "default_language": "es"}
    code, summary, api, gens = run_draft(env, api)
    assert code == 0 and summary["drafted"] == []
    for key in ("vidJA", "vidES"):
        rec = store().get(key)
        assert (rec["status"], rec["trash_reason"], rec["skip_reason"]) == (
            post_store.TRASH, ye.REASON_YOUTUBE_GATE, "language")
    # No evaluator or generator was even built: no OpenAI call was possible.
    assert gens == {}
    # Nor a top-comments read: the language check comes first.
    assert "commentThreads.list relevance" not in api.calls
    assert sorted(summary["gate"]["language"]) == ["vidES", "vidJA"]


# ── the gate (Q3.3) ─────────────────────────────────────────────────────────

def test_the_gate_passes_only_when_every_condition_holds():
    assert ys.gate(dict(PASSING_EVALUATION)) == (True, "")
    assert ys.gate(dict(PASSING_EVALUATION, fit=7, substance=5)) == (True, "")
    for bad in (dict(verdict="skip"), dict(fit=6), dict(substance=4), dict(hook=""),
                dict(hook="   "), dict(hook=None), dict(fit="high"), dict(error="boom")):
        ok, why = ys.gate(dict(PASSING_EVALUATION, **bad))
        assert ok is False and why, bad
    assert ys.gate(["not", "a", "dict"])[0] is False


def test_a_passing_video_is_drafted_with_its_hook_and_a_failing_one_is_trashed(env):
    seed_new("vidGOOD", 5, cid(1), title="Good video")
    seed_new("vidOFF", 6, cid(2), title="Off topic video")
    off = {"verdict": "skip", "skip_reason": "off_topic", "fit": 2, "substance": 6,
           "hook": "", "reason": "synthetic"}
    code, summary, api, gens = run_draft(env, evaluation=by_title({"Off topic video": off}))
    assert summary["drafted"] == ["vidGOOD"]
    good = store().get("vidGOOD")
    assert good["status"] == post_store.GENERATED and not post_store.is_approved(good)
    assert good["youtube"]["gate"]["passed"] is True
    # The evaluation, hook included, reached the generator.
    assert gens[None].evaluations == [PASSING_EVALUATION]
    bad = store().get("vidOFF")
    assert (bad["status"], bad["trash_reason"], bad["skip_reason"]) == (
        post_store.TRASH, ye.REASON_YOUTUBE_GATE, "off_topic")
    assert summary["gate"]["skipped"] == [("vidOFF", "off_topic")]


def test_low_scores_with_an_engage_verdict_are_still_a_skip(env):
    seed_new("vidLOW", 5, cid(1), title="Low")
    low = dict(PASSING_EVALUATION, fit=6)
    _c, summary, _a, _g = run_draft(env, evaluation=low)
    rec = store().get("vidLOW")
    assert summary["drafted"] == []
    assert rec["trash_reason"] == ye.REASON_YOUTUBE_GATE
    assert rec["skip_reason"].startswith("fit 6")


def test_a_gate_error_means_skip(env):
    seed_new("vidERR", 5, cid(1))
    err = {"verdict": "skip", "error": "RuntimeError('boom')", "reason": "error"}
    _c, summary, _a, gens = run_draft(env, evaluation=err)
    rec = store().get("vidERR")
    assert summary["drafted"] == [] and gens[None].posts == []
    assert (rec["status"], rec["trash_reason"], rec["skip_reason"]) == (
        post_store.TRASH, ye.REASON_YOUTUBE_GATE, ys.SKIP_ERROR)


def test_three_errors_in_a_row_stop_the_gate_and_leave_the_rest_new(env):
    for n in range(6):
        seed_new("vidE%d" % n, n + 1, cid(n + 1))
    err = {"verdict": "skip", "error": "APIConnectionError()"}
    _c, summary, _a, gens = run_draft(env, evaluation=err)
    assert len(gens[None].gate_calls) == ye.GATE_MAX_CONSECUTIVE_ERRORS == 3
    assert summary["gate"]["not_evaluated"] == 3
    assert [store().get("vidE%d" % n)["status"] for n in range(3, 6)] == [post_store.NEW] * 3


def test_at_most_40_are_evaluated_newest_first(env):
    for n in range(45):
        seed_new("vid%02d" % n, n + 1, cid(n + 1), title="Video number %02d" % n)
    fail = {"verdict": "skip", "skip_reason": "off_topic", "fit": 1, "substance": 1,
            "hook": ""}
    _c, summary, _a, gens = run_draft(env, evaluation=fail)
    titles = [f["title"] for f, _b in gens[None].gate_calls]
    assert titles == ["Video number %02d" % n for n in range(40)]
    assert summary["gate"]["evaluated"] == 40 and summary["gate"]["not_evaluated"] == 5
    for n in range(40, 45):
        rec = store().get("vid%02d" % n)
        assert rec["status"] == post_store.NEW and "gate" not in rec["youtube"]


def test_no_video_slots_means_no_gate_and_no_call(env):
    seed_new("vidX", 5, cid(1))
    _c, summary, api, gens = run_draft(env, limits={ye.KIND_VIDEO: 0, ye.KIND_REPLY: 5})
    assert gens == {} and "gate" not in summary
    assert "videos.list details" not in api.calls


def test_a_stored_pass_is_not_evaluated_again(env):
    seed_new("vidA", 5, cid(1))
    seed_new("vidB", 6, cid(1))            # same creator: passes, is not picked
    _c, summary, _a, gens = run_draft(env)
    assert summary["drafted"] == ["vidA"] and len(gens[None].gate_calls) == 2
    b = store().get("vidB")
    assert b["status"] == post_store.NEW and b["youtube"]["gate"]["passed"] is True
    s = store()
    s.posts["vidA"]["status"] = post_store.TRASH   # the creator has no draft waiting now
    s.save()
    _c, summary, _a, gens = run_draft(env)
    assert summary["drafted"] == ["vidB"] and summary["gate"]["reused"] == ["vidB"]
    assert gens[None].gate_calls == []
    assert gens[None].evaluations == [PASSING_EVALUATION]   # the stored hook


def test_the_evaluator_sees_the_slots_and_the_brand(env):
    seed_new("vidS", 30, cid(1), title="Agents without a vector db")
    api = FakeApi(env)
    api.details["vidS"] = {"duration": "PT12M3S", "views": 4321}
    api.top["vidS"] = ["a top comment"]
    _c, _s, _a, gens = run_draft(env, api)
    (fields, brand), = gens[None].gate_calls
    assert brand == "topfive"
    assert fields["title"] == "Agents without a vector db"
    assert (fields["age"], fields["duration"], fields["views"], fields["language"]) == (
        "30 hours ago", "12:03", "4321", "English")
    assert fields["top_comments"] == "- a top comment"
    # The top comments were read once and reused for the draft.
    assert api.calls.count("commentThreads.list relevance") == 1


def test_a_named_register_is_its_own_brand(env):
    env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["engagement"]["register"] = \
        "teratomahouse"
    base.write_config(env["cfg"])
    seed_new("vidT", 5, cid(1))
    _c, _s, _a, gens = run_draft(env)
    assert gens[None].gate_calls[0][1] == "teratomahouse"


def test_replies_are_not_gated(env):
    api = FakeApi(env)
    api.playlist = {}
    ye.find(PROFILE, now=NOW, api=api, out=env["out"])
    _c, summary, api, gens = run_draft(env, api, limits={ye.KIND_VIDEO: 5, ye.KIND_REPLY: 5})
    assert list(gens) == [pp.REPLY]
    assert gens[pp.REPLY].gate_calls == [] and gens[pp.REPLY].evaluations == [{}]
    assert "videos.list details" not in api.calls


# ── videos.list (Q3.1) ──────────────────────────────────────────────────────

def test_videos_list_is_charged_before_the_call_and_stored_on_the_record(env):
    seed_new("vidD", 5, cid(1))
    seed_new("vidN", 6, cid(2))
    api = FakeApi(env)
    api.details["vidD"] = {"duration": "PT1H2M", "views": 10,
                           "default_language": "en", "default_audio_language": None}
    run_draft(env, api)
    q = [e for e in quota_entries() if e["op"].startswith("videos.list")]
    assert [(e["op"], e["units"]) for e in q] == [("videos.list details", ye.LIST_UNITS)]
    assert ye.LIST_UNITS == 1
    assert any(u["endpoint"].startswith("videos.list details") for u in usage_lines(env))
    yd = store().get("vidD")["youtube"]
    assert (yd["duration"], yd["views"], yd["default_language"]) == ("PT1H2M", 10, "en")
    assert "default_audio_language" not in yd          # only when Google states it
    yd = store().get("vidN")["youtube"]
    assert "default_language" not in yd and yd["duration"] == "PT10M"


def test_videos_list_goes_in_batches_of_50(env, monkeypatch):
    monkeypatch.setattr(ys, "MAX_EVALUATIONS", 100)
    for n in range(60):
        seed_new("vid%02d" % n, n + 1, cid(n + 1))
    _c, _s, api, _g = run_draft(env, evaluation={"verdict": "skip", "skip_reason": "format"})
    assert [len(b) for b in api.detail_batches] == [50, 10]
    assert api.calls.count("videos.list details") == 2
    assert [e["units"] for e in quota_entries() if e["op"] == "videos.list details"] == [1, 1]


def test_a_video_google_does_not_return_is_left_new(env):
    seed_new("vidGONE", 5, cid(1))
    api = FakeApi(env)
    api.missing.add("vidGONE")
    _c, summary, _a, gens = run_draft(env, api)
    assert store().get("vidGONE")["status"] == post_store.NEW
    assert summary["gate"]["not_returned"] == ["vidGONE"]
    assert None not in gens          # no evaluator was needed, so none was built


def test_old_records_without_the_new_fields_still_load(env):
    seed_new("vidOLD", 5, cid(1))
    yd = store().get("vidOLD")["youtube"]
    assert "duration" not in yd and "gate" not in yd
    assert ye.stored_gate_pass(store().get("vidOLD")) is None


# ── order (Q3.4) ────────────────────────────────────────────────────────────

def test_the_last_48_hours_come_first_then_fit_plus_substance(env):
    seed_new("vidOLDBEST", 72, cid(1), title="Old best")
    seed_new("vidFRESHLOW", 10, cid(2), title="Fresh low")
    seed_new("vidFRESHHIGH", 20, cid(3), title="Fresh high")
    table = {"Old best": dict(PASSING_EVALUATION, fit=10, substance=10),
             "Fresh low": dict(PASSING_EVALUATION, fit=7, substance=5),
             "Fresh high": dict(PASSING_EVALUATION, fit=9, substance=9)}
    _c, summary, _a, _g = run_draft(env, evaluation=by_title(table))
    assert summary["drafted"] == ["vidFRESHHIGH", "vidFRESHLOW", "vidOLDBEST"]


def test_with_one_slot_the_fresh_video_beats_a_higher_scored_old_one(env):
    seed_new("vidOLDBEST", 72, cid(1), title="Old best")
    seed_new("vidFRESHLOW", 10, cid(2), title="Fresh low")
    table = {"Old best": dict(PASSING_EVALUATION, fit=10, substance=10),
             "Fresh low": dict(PASSING_EVALUATION, fit=7, substance=5)}
    _c, summary, _a, _g = run_draft(env, evaluation=by_title(table), limit=1)
    assert summary["drafted"] == ["vidFRESHLOW"]
    assert store().get("vidOLDBEST")["status"] == post_store.NEW


def test_one_per_creator_keeps_the_best_ranked_video():
    now = NOW

    def rec(key, hours, creator):
        return {"key": key, "youtube": {"kind": ye.KIND_VIDEO, "channel_id": creator,
                                        "published_at": yt.utc_z(now - timedelta(hours=hours))}}
    evs = {"a1": dict(PASSING_EVALUATION, fit=7, substance=5),
           "a2": dict(PASSING_EVALUATION, fit=10, substance=10)}
    videos = [rec("a1", 5, cid(1)), rec("a2", 30, cid(1))]
    picked = ye._pick_videos(videos, 5, {}, rank=lambda r: ys.rank_key(
        evs[r["key"]], r["youtube"]["published_at"], now))
    assert [r["key"] for r in picked] == ["a2"]


def test_the_collab_minimum_still_holds_under_the_rank():
    now = NOW
    collab = {cid(n) for n in range(10, 15)}

    def rec(key, creator, score):
        return {"key": key, "youtube": {"kind": ye.KIND_VIDEO, "channel_id": creator,
                                        "published_at": yt.utc_z(now - timedelta(hours=5))},
                "_s": score}
    videos = [rec("r%d" % n, cid(n), 20) for n in range(6)] + \
        [rec("c%d" % n, cid(10 + n), 12) for n in range(5)]
    picked = ye._pick_videos(videos, 6, {"collab": collab}, rank=lambda r: (0, -r["_s"]))
    keys = [r["key"] for r in picked]
    assert len(keys) == 6
    assert sum(k.startswith("c") for k in keys) == ye.COLLAB_MIN_DRAFTS


# ── prompts render only the register (Q3.5) ─────────────────────────────────

LINKEDIN_PERSONA = {"comment_generator": {
    "persona": "Professional who engages thoughtfully with industry content",
    "tone": "warm", "topics_of_expertise": ["VFX pipelines"],
    "comment_length_range": [15, 60]}}
LINKEDIN_STYLE = {"name": "genuine_curious", "instruction": "i",
                  "example": "I've been thinking about this same problem. How long did it take"}


@pytest.fixture
def make_gen(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "get_comments_dir", lambda profile_name=None: str(tmp_path))
    monkeypatch.setattr(pm, "get_progress_file",
                        lambda profile_name=None: str(tmp_path / "p.json"))
    monkeypatch.setattr(pm, "get_profile_config", lambda profile_name=None: LINKEDIN_PERSONA)
    monkeypatch.chdir(tmp_path)   # api_usage.jsonl lands here, not in the repo

    def make(platform="youtube", variant=None, register_name=None):
        return gen.AuthenticCommentGenerator("d.json", profile_name="t", platform=platform,
                                             variant=variant, register_name=register_name)
    return make


def linkedin_table_examples(g):
    """Every example in the shared LinkedIn style table."""
    seen = set()
    rng = random.getstate()
    for cat in ("personal_story", "technical_discussion", "thought_piece", "question",
                "announcement", "promotion", "fluff"):
        for appr in ("relate_experience", "ask_clarification", "add_perspective",
                     "share_similar", "respectful_disagree", "none"):
            for _ in range(20):
                style, _a = g.get_matched_comment_style(
                    {"post_category": cat, "engagement_approach": appr})
                seen.add(style["example"])
    random.setstate(rng)
    return seen


def assert_register_only(prompt, g):
    assert "PROFILE (write as this specific person)" not in prompt
    assert "Aim for roughly" not in prompt
    assert LINKEDIN_PERSONA["comment_generator"]["persona"] not in prompt
    assert "STAY ON THE" not in prompt and "VFX" not in prompt
    assert LINKEDIN_STYLE["example"] not in prompt
    for example in linkedin_table_examples(g):
        assert example not in prompt, example


def _example_line(prompt, g):
    line = [ln for ln in prompt.splitlines() if ln.startswith("Example of natural")][0]
    return line.split(": ", 1)[1].strip('"')


def test_a_teratomahouse_prompt_has_no_linkedin_example_and_no_persona(make_gen):
    g = make_gen(register_name="teratomahouse")
    prompt = g.create_authentic_comment_prompt(
        {"author_name": "A", "text": "Title: t"}, LINKEDIN_STYLE, "add_perspective",
        hook="the mirror rule")
    assert_register_only(prompt, g)
    assert "\nHOOK: the mirror rule\n" in prompt
    assert _example_line(prompt, g) in ys.examples_from_register(g.register.short_examples)
    assert g.register.short_examples in prompt


@pytest.mark.parametrize("name", ["blockchainotter", "benchwarmer"])
def test_the_other_brands_show_their_own_short_examples(make_gen, name):
    g = make_gen(register_name=name)
    prompt = g.create_authentic_comment_prompt({"text": "t"}, LINKEDIN_STYLE, "a", hook="h")
    assert_register_only(prompt, g)
    assert _example_line(prompt, g) in ys.examples_from_register(g.register.short_examples)


def test_topfive_shows_one_of_the_selection_style_examples(make_gen):
    g = make_gen()
    seen = set()
    for i in range(60):
        prompt = g.create_authentic_comment_prompt({"text": "t"}, LINKEDIN_STYLE, "a",
                                                   hook="the 4:10 side by side")
        if i == 0:
            assert_register_only(prompt, g)
        seen.add(_example_line(prompt, g))
    assert seen == set(ys.STYLE_EXAMPLES["topfive"])


def test_a_reply_prompt_has_no_hook_persona_examples_or_topic(make_gen):
    for name in (None, "teratomahouse"):
        g = make_gen(variant=pp.REPLY, register_name=name)
        prompt = g.create_authentic_comment_prompt({"text": "Video: v"}, LINKEDIN_STYLE, "a")
        assert_register_only(prompt, g)
        assert "HOOK:" not in prompt
        assert _example_line(prompt, g) in ys.examples_from_register(g.register.short_examples)


def test_linkedin_still_renders_its_persona_and_example(make_gen):
    g = make_gen(platform="linkedin")
    prompt = g.create_authentic_comment_prompt({"text": "t"}, LINKEDIN_STYLE, "a", hook="h")
    assert "PROFILE (write as this specific person)" in prompt
    assert LINKEDIN_STYLE["example"] in prompt and "HOOK:" not in prompt


class FakeClient:
    """OpenAI stand-in: records each create call, answers from a list."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=answer))])


def test_the_hook_reaches_the_generation_prompt(make_gen):
    g = make_gen()
    g.stay_on_post_topic = False
    g.client = FakeClient(["the 4:10 comparison is the useful bit"])
    out = g.generate_comment({"author_name": "A", "text": "Title: t"}, dict(PASSING_EVALUATION))
    assert out and out["comment"] == "the 4:10 comparison is the useful bit"
    prompt = g.client.calls[0]["messages"][1]["content"]
    assert "\nHOOK: %s\n" % PASSING_EVALUATION["hook"] in prompt
    assert_register_only(prompt, g)


def test_the_real_evaluator_is_verbatim_json_mode_and_logged_first(make_gen, tmp_path):
    g = make_gen()
    g.client = FakeClient([json.dumps(PASSING_EVALUATION)])
    fields = {"title": "T", "channel_title": "C", "age": "1 hours ago", "duration": "1:00",
              "views": "5", "language": "English", "description": "d", "top_comments": ""}
    assert g.evaluate_youtube_video(fields, "topfive") == PASSING_EVALUATION
    call, = g.client.calls
    assert call["model"] == ys.EVALUATOR_MODEL == "gpt-4o-mini"
    assert call["temperature"] == ys.EVALUATOR_TEMPERATURE == 0.2
    assert call["response_format"] == {"type": "json_object"}
    assert call["messages"][0] == {"role": "system", "content": ys.EVALUATOR_SYSTEM}
    assert call["messages"][1]["content"] == ys.evaluator_user(fields, "topfive")
    usage = [json.loads(x) for x in (tmp_path / "api_usage.jsonl").read_text().splitlines()]
    assert usage[-1]["endpoint"] == "chat.completions:youtube_evaluate"
    assert usage[-1]["model"] == "gpt-4o-mini"


@pytest.mark.parametrize("answer", [RuntimeError("boom"), "not json", "[1, 2]"])
def test_the_real_evaluator_turns_every_error_into_a_skip(make_gen, answer):
    g = make_gen()
    g.client = FakeClient([answer])
    ev = g.evaluate_youtube_video({"title": "T"}, "topfive")
    assert ev["verdict"] == "skip" and ev["error"]
    assert ys.gate(ev)[0] is False and ys.skip_reason(ev, "x") == ys.SKIP_ERROR


def test_an_unknown_brand_is_a_skip_and_calls_nothing(make_gen):
    g = make_gen()
    g.client = FakeClient([])
    ev = g.evaluate_youtube_video({"title": "T"}, "nobody")
    assert ev["verdict"] == "skip" and ev["error"] and g.client.calls == []


# ── helpers ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("iso,phrase", [("PT12M3S", "12:03"), ("PT45S", "0:45"),
                                        ("PT1H2M", "1:02:00"), ("P1DT1H", "25:00:00"),
                                        (None, "unknown"), ("garbage", "unknown"),
                                        ("P0D", "0:00")])
def test_duration_phrase(iso, phrase):
    assert ys.duration_phrase(iso) == phrase


def test_the_youtube_api_sends_relevance_language_and_parses_details():
    from test_youtube_api import _service
    from linkedin_automation import youtube_api
    service, http = _service((200, {"items": []}))
    youtube_api.search_channels(service, "q", relevance_language="en")
    assert "relevanceLanguage=en" in http.request_sequence[0][0]
    service, http = _service((200, {"items": []}))
    youtube_api.search_channels(service, "q")
    assert "relevanceLanguage" not in http.request_sequence[0][0]
    item = {"id": "v1", "snippet": {"defaultAudioLanguage": "en-US"},
            "contentDetails": {"duration": "PT3M"}, "statistics": {"viewCount": "77"}}
    service, http = _service((200, {"items": [item, {"id": "v2", "snippet": {}}]}))
    got = youtube_api.video_details(service, ["v1", "v2"])
    uri = http.request_sequence[0][0]
    assert "/youtube/v3/videos?" in uri and "part=snippet%2CcontentDetails%2Cstatistics" in uri
    assert got == {"v1": {"duration": "PT3M", "views": 77, "default_language": None,
                          "default_audio_language": "en-US"},
                   "v2": {"duration": None, "views": None, "default_language": None,
                          "default_audio_language": None}}
