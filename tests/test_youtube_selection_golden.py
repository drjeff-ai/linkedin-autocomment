"""The YouTube selection file is copied verbatim (D-066 Q3, DEC-005, DEC-061(6)).

``tests/fixtures/engagement/youtube-selection.md`` is a byte copy of the
strategist's ``content/engagement/youtube-selection.md``. Nothing reads the
strategy repo at runtime or here. If Jeff edits the file, the copy is retaken
and ``youtube_selection.py`` re-copied; this test then says whether the two
agree, field by field, and that the gate's numbers are the file's.
"""

import os
import re
from datetime import timedelta

import pytest

from linkedin_automation import platform_policy as pp
from linkedin_automation import youtube_selection as ys
from youtube_selection_markdown import parse_youtube_selection

HERE = os.path.dirname(os.path.abspath(__file__))
SELECTION = os.path.join(HERE, "fixtures", "engagement", "youtube-selection.md")

FIELDS = {
    "evaluator_system": lambda: ys.EVALUATOR_SYSTEM,
    "evaluator_user": lambda: ys.EVALUATOR_USER,
    "brand_description": lambda: ys.BRAND_DESCRIPTIONS,
    "style_examples": lambda: {k: list(v) for k, v in ys.STYLE_EXAMPLES.items()},
}


@pytest.fixture(scope="module")
def selection():
    with open(SELECTION, encoding="utf-8") as f:
        return parse_youtube_selection(f.read())


@pytest.mark.parametrize("field", sorted(FIELDS))
def test_field_matches_the_file(selection, field):
    assert FIELDS[field]() == selection[field]


def test_the_gate_numbers_are_the_files(selection):
    gate = selection["evaluator_gate"]
    assert gate[0].startswith('verdict "engage"')
    nums = dict(re.findall(r"(fit|substance) >= (\d+)", gate[0]))
    assert (ys.GATE_MIN_FIT, ys.GATE_MIN_SUBSTANCE) == (int(nums["fit"]), int(nums["substance"]))
    assert gate[0].endswith("hook non-empty")
    assert gate[1] == "on any API or JSON error: skip"


def test_the_brands_are_the_youtube_registers(selection):
    """Every named YouTube register has a brand description, and the default
    register is the topfive brand."""
    named = set(pp.register_names("youtube")) - {pp.DEFAULT_REGISTER}
    assert set(ys.BRAND_DESCRIPTIONS) == named | {ys.DEFAULT_BRAND}
    assert ys.brand_for(None) == ys.brand_for(pp.DEFAULT_REGISTER) == "topfive"
    others = selection["style_examples_others"][0]
    for name in named:
        assert name in others
    assert set(ys.STYLE_EXAMPLES) == {"topfive"}


def test_the_skip_reasons_include_the_language_the_code_stores(selection):
    named = re.search(r'"skip_reason": "<([\w|]+)>"', selection["evaluator_user"]).group(1)
    assert ys.SKIP_LANGUAGE in named.split("|")


def test_the_timing_preference_is_48_hours(selection):
    assert "last 48 hours" in selection["timing"]
    assert "fit + substance" in selection["timing"]
    assert ys.FRESH_WINDOW == timedelta(hours=48)


def test_every_evaluator_slot_is_filled():
    user = ys.evaluator_user({"title": "T"}, "topfive")
    assert not re.search(r"\{(%s)\}" % "|".join(ys._SLOTS), user)
    assert ys.BRAND_DESCRIPTIONS["topfive"] in user
    # The JSON braces stay as the file writes them.
    assert '{"verdict": "<engage|skip>"' in user


def test_an_unknown_brand_raises_so_the_caller_skips():
    with pytest.raises(KeyError):
        ys.evaluator_user({}, "nobody")
