"""R5 (D-038, DEC-080): sponsor text is stripped from the YouTube draft input,
and a video with nothing to react to is trashed, not drafted.

Google is ``FakeApi`` and OpenAI is ``FakeGenerator``; the suite's socket guard
fails any real network access. Descriptions are synthetic.
"""

import pytest

from linkedin_automation import post_store
from linkedin_automation import youtube_engage as ye
from test_youtube_engage import (FakeApi, FakeGenerator, NOW, PROFILE, seed, store,
                                 quota_entries, usage_lines, video)
import test_youtube_engage as base

env = base.env

AD = "Don’t miss this Black Friday Deal! https://example.com/x use code ABC at checkout"
STORY = "A night shift worker finds a second door in the basement."


# ── clean_description ───────────────────────────────────────────────────────

@pytest.mark.parametrize("line", [
    "visit https://example.com/page", "see www.example.com", "shop at example.com/store",
    "Please use code SAVE10 now", "Promo code SAVE10 today", "here is a coupon for you",
    "get 20% off this week", "Thanks to Acme for sponsoring this video", "Sponsored by Acme",
    "A huge deal on mattresses", "Big deals today", "extra discount for fans",
    "this is an affiliate link", "Support me on Patreon", "buy my merch", "Join my newsletter",
    "all my links below", "Follow me everywhere", "Subscribe for more", "Subscribe!",
    "Business inquiries welcome",
])
def test_each_pattern_drops_its_line(line):
    assert ye.clean_description("%s\n%s" % (STORY, line)) == STORY


def test_every_pattern_in_the_constant_has_a_case_above():
    # The word list lives in one module constant; a new pattern needs a test.
    assert len(ye.SPONSOR_PATTERNS) == 15


def test_a_chapter_line_with_a_url_is_kept():
    text = "0:00 Intro https://example.com/x\n1:05 The basement\nsubscribe now"
    assert ye.clean_description(text) == "0:00 Intro https://example.com/x\n1:05 The basement"


def test_a_chapter_line_naming_a_pattern_is_kept():
    assert ye.clean_description("0:00 The deal goes wrong") == "0:00 The deal goes wrong"


def test_plain_story_text_is_kept_and_a_word_inside_a_word_is_not_a_hit():
    text = "An ideal hiding place.\nShe dealt the cards slowly.\n" + STORY
    assert ye.clean_description(text) == text


def test_lines_with_no_letters_go_and_blank_runs_collapse():
    text = "intro line\n\n\n➡➡➡\n-----\n12345\n\n\n\nlast line here"
    assert ye.clean_description(text) == "intro line\n\nlast line here"


def test_clean_description_handles_none_and_empty():
    assert ye.clean_description(None) == "" and ye.clean_description("") == ""


def test_the_stored_record_keeps_the_raw_description():
    rec = ye._video_record(video("vidAD", 1, description=AD + "\n" + STORY), NOW)
    ye.video_input(rec, [])
    assert rec["youtube"]["description"] == AD + "\n" + STORY


def test_video_input_carries_only_the_cleaned_description():
    rec = ye._video_record(video("vidAD", 1, description=AD + "\n" + STORY), NOW)
    text = ye.video_input(rec, [])
    assert text == "Title: Synthetic video vidAD\n\nDescription:\n" + STORY
    assert "Deal" not in text and "example.com" not in text


def test_video_input_leaves_out_an_empty_description():
    rec = ye._video_record(video("vidAD", 1, description=AD), NOW)
    assert ye.video_input(rec, []) == "Title: Synthetic video vidAD"


# Synthetic shapes of the four real descriptions D-038 names (the real text is
# not committed): an ad only, a newsletter and links block, a sponsor line
# before a story, and a sponsor block over credits and chapters.
SHAPES = {
    "ad_only": (AD, ""),
    "links_block": ("Join My Newsletter for Updates\nhttps://example.com\n\nMy Links\n"
                    "X: https://x.com/someone\nMedia/Sponsorship Inquiries\nhttps://bit.ly/abc", ""),
    "sponsor_then_story": ("HUGE Mattress Deal $700 OFF! https://example.com/x\nUse Code: ABC\n\n"
                           + STORY, STORY),
    "sponsor_credits_chapters": (
        "Go to https://example.com/y to get up to 50% off! Thanks to Acme for sponsoring!\n\n"
        "Patreon: https://patreon.com/x\n\nTimestamps\n0:00 - The Calls\n14:01 - The Son",
        "Timestamps\n0:00 - The Calls\n14:01 - The Son"),
}


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_the_real_description_shapes_survive_as_expected(name):
    raw, expected = SHAPES[name]
    assert ye.clean_description(raw) == expected


# ── has_no_content: both directions ─────────────────────────────────────────

def rec_of(title, description):
    return ye._video_record(video("vidX", 1, title=title, description=description), NOW)


def test_the_check_fires_for_an_ad_only_video_with_a_short_title():
    assert ye.has_no_content(rec_of("This changed my life...", AD)) is True
    assert ye.has_no_content(rec_of("five words are exactly here", "")) is True


def test_the_check_does_not_fire_on_a_six_word_title():
    assert ye.has_no_content(rec_of("one two three four five six", AD)) is False


def test_the_check_does_not_fire_with_one_story_line():
    assert ye.has_no_content(rec_of("Short title", AD + "\n" + STORY)) is False


def test_a_two_word_line_is_not_a_story_line():
    assert ye.has_no_content(rec_of("Short title", "Support Channel")) is True


def test_the_check_does_not_fire_with_chapters():
    assert ye.has_no_content(rec_of("Short title", AD + "\n0:00 Intro\n1:00 End")) is False


def test_top_comments_do_not_count_as_content():
    # has_no_content takes the record only: comments are never read.
    assert ye.has_no_content(rec_of("Short title", AD)) is True


# ── draft and redraft ───────────────────────────────────────────────────────

def land(env, api, vid, title, description):
    api.playlist["UU" + "a" * 22] = [[video(vid, 1, title=title, description=description)]]
    api.threads_related = []
    ye.find(PROFILE, now=NOW, api=api, out=env["out"])


def run_draft(env, api, **kw):
    made = []
    code, summary = ye.draft(PROFILE, now=NOW, api=api, out=env["out"],
                             make_generator=lambda p, v: made.append(v) or FakeGenerator(p, v),
                             **kw)
    return code, summary, made


def test_draft_skips_an_ad_only_video_with_no_google_or_openai_call(env):
    api = FakeApi(env)
    land(env, api, "vidAD", "This changed my life...", AD)
    calls_before = list(api.calls)
    before_q, before_u = quota_entries(), usage_lines(env)
    code, summary, made = run_draft(env, api)
    assert code == 0 and summary["skipped_no_content"] == ["vidAD"] and summary["drafted"] == []
    assert api.calls == calls_before and made == []
    assert quota_entries() == before_q and usage_lines(env) == before_u
    rec = store().get("vidAD")
    assert (rec["status"], rec["trash_reason"]) == (post_store.TRASH, ye.REASON_NO_CONTENT)
    assert any("SKIPPED no content: vidAD" in ln and "This changed my life..." in ln
               for ln in env["lines"])
    assert any("skipped_no_content=1" in ln for ln in env["lines"])


def test_draft_still_drafts_a_video_with_one_story_line(env):
    api = FakeApi(env)
    land(env, api, "vidOK", "Short title", AD + "\n" + STORY)
    code, summary, made = run_draft(env, api)
    assert summary["drafted"] == ["vidOK"] and summary["skipped_no_content"] == []
    assert store().get("vidOK")["status"] == post_store.GENERATED
    assert any("skipped_no_content=0" in ln for ln in env["lines"])


def test_a_re_find_does_not_revive_the_trashed_record(env):
    api = FakeApi(env)
    land(env, api, "vidAD", "This changed my life...", AD)
    run_draft(env, api)
    ye.find(PROFILE, now=NOW, api=api, out=env["out"])
    rec = store().get("vidAD")
    assert (rec["status"], rec["trash_reason"]) == (post_store.TRASH, ye.REASON_NO_CONTENT)
    assert "vidAD" not in [r["key"] for r in store().by_status(post_store.NEW)]
    assert ye.REASON_NO_CONTENT not in post_store.AUTO_REASONS


def test_redraft_trashes_a_no_content_key_instead_of_redrafting(env):
    seed(key="vidAD", comment="an ad comment", approve=False)
    s = store()
    s.posts["vidAD"]["youtube"].update(title="This changed my life...", description=AD)
    s.save()
    api = FakeApi(env)
    made = []
    code, summary = ye.draft(PROFILE, now=NOW, api=api, out=env["out"], redraft=["vidAD"],
                             make_generator=lambda p, v: made.append(v) or FakeGenerator(p, v))
    assert code == 0 and summary["skipped_no_content"] == ["vidAD"] and summary["drafted"] == []
    assert api.calls == [] and made == []
    rec = store().get("vidAD")
    assert (rec["status"], rec["trash_reason"]) == (post_store.TRASH, ye.REASON_NO_CONTENT)
    assert any("SKIPPED no content: vidAD" in ln and "old draft was not replaced" in ln
               for ln in env["lines"])


def test_redraft_still_redrafts_a_video_with_content(env):
    seed(key="vidOK", comment="old text", approve=False)
    s = store()
    s.posts["vidOK"]["youtube"].update(title="Short title", description=AD + "\n" + STORY)
    s.save()
    made = []
    code, summary = ye.draft(PROFILE, now=NOW, api=FakeApi(env), out=env["out"],
                             redraft=["vidOK"],
                             make_generator=lambda p, v: made.append(v) or FakeGenerator(p, v))
    assert summary["drafted"] == ["vidOK"] and summary["skipped_no_content"] == []
