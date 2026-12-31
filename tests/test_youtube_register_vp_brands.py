"""Blockchain Otter's and The Benchwarmer Genius's YouTube registers are the
strategist's text, verbatim (D-062 Y3-B, DEC-005, DEC-121), and a profile
picks one by name.

``tests/fixtures/engagement/youtube-register-blockchainotter.md`` and
``youtube-register-benchwarmer.md`` are copies of the strategist's files taken
at build time; nothing reads the strategy repo here or at runtime. The method
is Teratoma House's (``test_youtube_register_teratomahouse.py``): parse the
copy with ``register_markdown.parse_register`` and compare every field. Top
Five's, LinkedIn's and X's registers stay pinned by their own golden tests.
"""

import dataclasses
import os

import pytest

from linkedin_automation import comment_generator as gen
from linkedin_automation import platform_policy as pp
from linkedin_automation import profile_manager as pm
from linkedin_automation import youtube_engage as ye
from register_markdown import parse_register
import test_youtube_engage as base
from test_youtube_engage import PROFILE, write_config

env = base.env

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures", "engagement")
NAMES = ("blockchainotter", "benchwarmer")
REPLY_FIELDS = ("system_voice", "extra_rules", "tone_balance", "opening_styles",
                "overuse_guidance", "good_question_endings", "short_examples")
LENGTH_FIELDS = [f.name for f in dataclasses.fields(pp.LengthPolicy)]
REGISTER_FIELDS = [f.name for f in dataclasses.fields(pp.Register)]


def path_of(name):
    return os.path.join(FIXTURES, "youtube-register-%s.md" % name)


def raw_of(name):
    with open(path_of(name), encoding="utf-8") as f:
        return f.read()


_PARSED = {name: parse_register(raw_of(name)) for name in NAMES}


def policy(name, variant=None):
    return pp.policy_for("youtube", variant, name)


# ── verbatim ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", NAMES)
def test_the_register_copy_parses_into_every_section(name):
    assert set(_PARSED[name]) == {"length", "register", "reply"}
    assert set(_PARSED[name]["reply"]) == set(REPLY_FIELDS)


@pytest.mark.parametrize("field", LENGTH_FIELDS)
@pytest.mark.parametrize("name", NAMES)
def test_length_field_matches_the_register(name, field):
    reg = _PARSED[name]
    assert field in reg["length"], "the register has no length.%s" % field
    assert getattr(policy(name).length, field) == reg["length"][field]


@pytest.mark.parametrize("field", [f for f in REGISTER_FIELDS if f != "style_examples"])
@pytest.mark.parametrize("name", NAMES)
def test_register_field_matches_the_register(name, field):
    reg = _PARSED[name]
    assert field in reg["register"], "the register has no register.%s" % field
    assert getattr(policy(name).register, field) == reg["register"][field]


@pytest.mark.parametrize("name", NAMES)
def test_the_register_declares_nothing_the_policy_drops(name):
    reg = _PARSED[name]
    assert set(reg["length"]) <= set(LENGTH_FIELDS)
    assert set(reg["register"]) <= set(REGISTER_FIELDS)
    assert policy(name).register.style_examples == {}
    assert policy(name).input_chars == 3000


@pytest.mark.parametrize("name", NAMES)
def test_the_reply_variant_differs_only_where_the_register_says(name):
    reg = _PARSED[name]
    main, reply = policy(name), policy(name, pp.REPLY)
    for field in REPLY_FIELDS:
        assert getattr(reply.register, field) == reg["reply"][field], field
    assert reply.length == main.length and reply.input_chars == main.input_chars
    for field in REGISTER_FIELDS:
        if field not in REPLY_FIELDS:
            assert getattr(reply.register, field) == getattr(main.register, field), field


@pytest.mark.parametrize("name", NAMES)
def test_the_reply_voice_is_the_creators_not_a_viewers(name):
    main, reply = policy(name).register, policy(name, pp.REPLY).register
    for field in ("system_voice", "tone_balance", "opening_styles", "short_examples"):
        assert getattr(reply, field) != getattr(main, field), field
    assert reply.system_voice.startswith("You're the creator of this")
    assert "anyone else" in main.opening_styles
    assert "anyone else" not in reply.opening_styles + reply.short_examples
    assert reply.good_question_endings == ""


# Spot checks on the raw file, not through the parser: the text a reader of
# the file sees is the text the policy carries.
SPOT = {
    "blockchainotter": {
        None: ["a curious viewer reacting to this one crypto explainer",
               "No financial advice: never say to buy, sell, hold or stake anything",
               "Never recommend or praise a coin, token, exchange, wallet, app or project by name.",
               "Never ask anyone for a wallet address, seed phrase, key or screenshot",
               "Telegram or WhatsApp. These are what scam accounts say."],
        pp.REPLY: ["If they ask for private help, say only that you never help in DMs",
                   "never in DMs, anyone offering that is a scam"],
    },
    "benchwarmer": {
        None: ["a stats-minded NBA fan reacting to this one video",
               "No betting words: no odds, picks, locks, parlays, spreads or bets.",
               "Never give or guess a reason a player missed games"],
        pp.REPLY: ["No betting words, nothing about injuries or reasons for missed games"],
    },
}


@pytest.mark.parametrize("name", NAMES)
def test_some_literal_text_from_the_file_is_in_the_policy(name):
    raw = raw_of(name)
    for variant, needles in SPOT[name].items():
        r = policy(name, variant).register
        carried = "\n".join(str(getattr(r, f)) for f in REGISTER_FIELDS)
        for s in needles:
            assert s in raw, s
            assert s in carried, s


def test_the_literal_check_can_fail():
    """The other register's safety rules are not in this one's text."""
    otter = policy("blockchainotter").register.extra_rules
    bench = policy("benchwarmer").register.extra_rules
    assert "No betting words" not in otter and "No betting words" in bench
    assert "No financial advice" not in bench and "No financial advice" in otter


def test_the_four_youtube_registers_are_distinct_and_the_default_is_top_fives():
    voices = [pp.policy_for("youtube", None, n).register.system_voice
              for n in pp.register_names("youtube")]
    assert len(set(voices)) == 4
    assert pp.policy_for("youtube", None, pp.DEFAULT_REGISTER) is pp.policy_for("youtube")
    assert pp.policy_for("youtube", pp.REPLY, pp.DEFAULT_REGISTER) is pp.policy_for(
        "youtube", pp.REPLY)


@pytest.mark.parametrize("platform,variant,name", [
    ("linkedin", None, "blockchainotter"), ("x", None, "benchwarmer"),
    ("youtube", "thread", "blockchainotter"), ("youtube", None, "Benchwarmer")])
def test_an_unknown_register_or_variant_raises_and_never_falls_back(platform, variant, name):
    with pytest.raises(pp.UnknownPlatform):
        pp.policy_for(platform, variant, name)


# ── per-profile config ──────────────────────────────────────────────────────

def set_register(env, value):
    eng = env["cfg"]["scheduled_posting"]["platforms"]["youtube"]["engagement"]
    eng["register"] = value
    write_config(env["cfg"])


@pytest.mark.parametrize("name", NAMES)
def test_the_register_is_read_from_config(env, name):
    set_register(env, name)
    assert ye.engage_config(PROFILE).register == name


@pytest.mark.parametrize("name,opener", [("blockchainotter", "Bullish"),
                                         ("benchwarmer", "Facts")])
def test_the_validator_uses_the_profiles_register(env, name, opener):
    """Each brand's own banned opener is refused under its register only."""
    rec = {"comment": "%s, the second chart says it all" % opener,
           "youtube": {"kind": ye.KIND_VIDEO}}
    assert ye.promotion_refusal(rec, ye.engage_config(PROFILE)) is None
    set_register(env, name)
    assert "banned opener '%s'" % opener in ye.promotion_refusal(
        rec, ye.engage_config(PROFILE))


@pytest.mark.parametrize("name", NAMES)
def test_the_default_generator_is_built_in_the_profiles_register(env, name):
    set_register(env, name)
    assert ye.default_generator(PROFILE, None).policy is policy(name)
    assert ye.default_generator(PROFILE, pp.REPLY).policy is policy(name, pp.REPLY)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("variant", [None, pp.REPLY])
def test_the_prompt_carries_the_registers_voice_and_rules(tmp_path, monkeypatch, name,
                                                          variant):
    monkeypatch.setattr(pm, "get_comments_dir", lambda profile_name=None: str(tmp_path))
    monkeypatch.setattr(pm, "get_progress_file",
                        lambda profile_name=None: str(tmp_path / "p.json"))
    monkeypatch.setattr(pm, "get_profile_config", lambda profile_name=None: {})
    g = gen.AuthenticCommentGenerator("d.json", profile_name="t", platform="youtube",
                                      variant=variant, register_name=name)
    r = g.policy.register
    prompt = g.create_authentic_comment_prompt(
        {"author_name": "A", "text": "Video: t\n\nComment by A:\nhi"},
        {"name": "add_insight", "instruction": "i", "example": "e"}, "add_perspective")
    assert r.extra_rules in prompt and r.tone_balance in prompt
    assert r.opening_styles in prompt and r.short_examples in prompt
    assert pp.policy_for("youtube", variant).register.extra_rules not in prompt
    other = "benchwarmer" if name == "blockchainotter" else "blockchainotter"
    assert policy(other, variant).register.extra_rules not in prompt
