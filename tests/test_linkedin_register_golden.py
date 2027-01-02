"""The LinkedIn jeff register is copied verbatim (D-066 Q2.4, DEC-005, DEC-061(6)).

``tests/fixtures/engagement/linkedin-register-jeff.md`` is a byte copy of the
strategist's ``content/engagement/linkedin-register-jeff.md``. Nothing reads
the strategy repo at runtime or here. If Jeff edits the register, the copy is
retaken and ``linkedin_register.py`` re-copied; this test then says whether the
two agree, field by field, and that every field reaches the prompt or a check.
"""

import os
import random
import re

import pytest

from linkedin_automation import linkedin_register as lr
from linkedin_register_markdown import parse_linkedin_register

HERE = os.path.dirname(os.path.abspath(__file__))
REGISTER = os.path.join(HERE, "fixtures", "engagement", "linkedin-register-jeff.md")

FIELDS = {
    "evaluator_system": lambda: lr.EVALUATOR_SYSTEM,
    "evaluator_user": lambda: lr.EVALUATOR_USER,
    "system_voice": lambda: lr.SYSTEM_VOICE,
    "approach_instructions": lambda: lr.APPROACH_INSTRUCTIONS,
    "rules": lambda: list(lr.RULES),
    "banned_words": lambda: list(lr.BANNED_WORDS),
    "banned_phrases": lambda: list(lr.BANNED_PHRASES),
    "banned_endings": lambda: list(lr.BANNED_ENDINGS),
    "examples": lambda: list(lr.EXAMPLES),
}


@pytest.fixture(scope="module")
def register():
    with open(REGISTER, encoding="utf-8") as f:
        return parse_linkedin_register(f.read())


@pytest.mark.parametrize("field", sorted(FIELDS))
def test_field_matches_the_register(register, field):
    assert FIELDS[field]() == register[field]


def test_length_matches_the_register(register):
    assert lr.LENGTH_UNIT == register["length"]["unit"] == "words"
    assert list(lr.LENGTH_BUCKETS) == register["length"]["buckets"]
    assert list(lr.BUCKET_WEIGHTS) == register["length"]["bucket_weights"]
    assert lr.HARD_MAX == register["length"]["hard_max"] == 60


def test_the_gate_numbers_are_the_registers(register):
    gate = register["evaluator_gate"]
    assert gate[0] == 'verdict must be "engage"'
    nums = dict(re.findall(r"(fit|substance) >= (\d+)", gate[1]))
    assert (lr.GATE_MIN_FIT, lr.GATE_MIN_SUBSTANCE) == (int(nums["fit"]), int(nums["substance"]))
    assert gate[2] == "hook must be non-empty"
    assert gate[3].startswith("on any API or JSON error: skip")


def test_the_register_has_the_four_approaches_the_evaluator_can_name(register):
    named = re.search(r'"approach": "<([\w|]+)>"', register["evaluator_user"]).group(1)
    assert sorted(named.split("|")) == sorted(lr.APPROACH_INSTRUCTIONS)


def test_every_evaluator_slot_is_filled():
    user = lr.evaluator_user({"text": "T", "author_name": "N"})
    assert not re.search(r"\{(text|author_name|author_headline|age|likes|comments)\}", user)


def test_the_prompt_uses_every_rule_and_approach_verbatim():
    for approach, instruction in lr.APPROACH_INSTRUCTIONS.items():
        prompt = lr.render_prompt({"text": "T", "author_name": "N"},
                                  {"approach": approach, "hook": "H"}, random.Random(0), 500)
        assert instruction in prompt
        for rule in lr.RULES:
            assert rule in prompt


def test_every_example_and_bucket_can_be_shown():
    seen_ex, seen_b = set(), set()
    rng = random.Random(0)
    for _ in range(300):
        prompt = lr.render_prompt({"text": "T"}, {"hook": "H"}, rng, 500)
        seen_ex |= {e for e in lr.EXAMPLES if e in prompt}
        seen_b |= {b for b in lr.LENGTH_BUCKETS if b in prompt}
    assert seen_ex == set(lr.EXAMPLES)
    assert seen_b == set(lr.LENGTH_BUCKETS)
