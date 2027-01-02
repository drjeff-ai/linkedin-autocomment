"""The YouTube video selection gate and per-brand style examples (D-066 Q3, DEC-135).

Every string in the first part is copied **verbatim** from the strategist's
``content/engagement/youtube-selection.md`` (DEC-005, DEC-061(6)); the copy in
``tests/fixtures/engagement/`` is what ``tests/test_youtube_selection_golden.py``
checks these against, field by field. Jeff edits the file; the coder re-copies.
Nothing here is authored.

What code adds is only mechanics: the gate's numbers as the file states them,
the slot filling, the language check, the 48-hour preference and the choice of
the one example a YouTube prompt shows.
"""

import re
import unicodedata
from datetime import datetime, timedelta, timezone

EVALUATOR_SYSTEM = 'You pick which YouTube videos are worth a comment from one specific channel. You are strict. Most videos are not a fit.'

EVALUATOR_USER = """\
Decide whether this channel should leave a comment under this video.

OUR CHANNEL: {brand_description}

VIDEO
Title: {title}
Channel: {channel_title}
Published: {age}
Length: {duration}
Views: {views}
Language of title and description: {language}
Description (cleaned): {description}
Top comments: {top_comments}

Say "skip" if ANY of these is true:
- The title or description is mainly in a language other than English.
- The video is not about our channel's topic (see OUR CHANNEL). A loosely related video is a skip.
- It is a compilation, a reaction or challenge video, a livestream replay, a music video, or a kids' video.
- It is mainly an ad, a course pitch, a giveaway or a sponsor read.
- It is about a real tragedy, a real crime victim, politics or religion.
- There is no specific moment, claim, detail or question in the title, description or chapters to react to.

Say "engage" only if a viewer who really knows our topic could react to one specific thing in it.

Rate 0-10:
- fit: how central the video is to our topic
- substance: how much specific content there is to react to

RESPOND WITH JSON:
{"verdict": "<engage|skip>", "skip_reason": "<language|off_topic|format|ad|sensitive|nothing_to_react_to|none>", "fit": <n>, "substance": <n>, "hook": "<the one specific detail worth reacting to, or empty>", "reason": "<one sentence>"}"""

#: Fills ``{brand_description}``, by brand.
BRAND_DESCRIPTIONS = {'benchwarmer': 'The Benchwarmer Genius. NBA analytics: player value, contracts, '
                'trades, the draft, stats explained. Not: highlight-only compilations, '
                'betting picks, gossip, other sports.',
 'blockchainotter': 'Blockchain Otter. Beginner-friendly crypto and blockchain '
                    'explainers: how wallets, chains, tokens, DeFi and security work. '
                    'Not: price predictions, trading signals, giveaways, memecoin '
                    'shilling.',
 'teratomahouse': 'Teratoma House. Narrated horror: scary stories, creepypasta, true '
                  'horror stories, analog horror, horror shorts and short horror '
                  'films. Not: comedy, pranks, animal or nature videos, gaming without '
                  'a story, true crime about real victims.',
 'topfive': 'Top Five AI Tech. Practical AI for everyday people and builders: AI '
            'tools, ChatGPT and Claude tips, AI agents, automation, coding assistants, '
            'new model releases. Not: robotics news, general tech gadgets, crypto, '
            'finance, motivational content.'}

#: Replace the LinkedIn style examples for YouTube; one is shown as
#: "Example of natural comment". The other brands use their own register's
#: ``short_examples`` (see :func:`style_examples`).
STYLE_EXAMPLES = {'topfive': ('the side by side at 4:10 is the whole argument',
             'does this still work once the context gets long, or only in the demo',
             'fair, though the benchmark is doing a lot of the work here',
             'skipping the vector db entirely is a bold call. how does it hold past a '
             'few hundred docs')}


# ─── Mechanics (code, not selection text) ────────────────────────────────────

#: The default YouTube register is the Top Five register (youtube-register.md),
#: so a profile with no ``engagement.register`` is the topfive brand. A named
#: register is its own brand.
DEFAULT_BRAND = "topfive"
#: evaluator_gate's numbers: verdict "engage", fit >= 7, substance >= 5, a hook.
GATE_MIN_FIT = 7
GATE_MIN_SUBSTANCE = 5
#: D-066 Q3.3: gpt-4o-mini, JSON mode, temperature 0.2.
EVALUATOR_MODEL = "gpt-4o-mini"
EVALUATOR_TEMPERATURE = 0.2
#: D-066 Q3.3: at most this many fresh evaluations a run, the newest first.
MAX_EVALUATIONS = 40
#: The timing preference: videos published in the last 48 hours go first.
FRESH_WINDOW = timedelta(hours=48)
#: How much of the cleaned description the evaluator sees.
DESCRIPTION_CHARS = 1500
#: D-066 Q3.2: more than this share of non-Latin letters is "non-English".
NON_LATIN_SHARE = 0.30
ENGLISH = "English"
NON_ENGLISH = "non-English"
#: The skip_reason stored when the language check skips a video before any
#: OpenAI call (the evaluator's own word for it).
SKIP_LANGUAGE = "language"
#: The skip_reason stored when the evaluator call failed (error means skip).
SKIP_ERROR = "evaluator_error"

_SLOTS = ("brand_description", "title", "channel_title", "age", "duration", "views",
          "language", "description", "top_comments")


def brand_for(register_name):
    """The brand whose description and examples a register uses."""
    if register_name in (None, "", "default"):
        return DEFAULT_BRAND
    return register_name


def fill_slots(template, values):
    """Fill the file's ``{slot}`` names only; the JSON braces stay as written."""
    out = template
    for slot in _SLOTS:
        out = out.replace("{" + slot + "}", str(values.get(slot, "")))
    return out


def parse_time(iso):
    """An RFC 3339 time as an aware datetime, or None."""
    if not iso:
        return None
    try:
        when = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def age_phrase(published_at, now):
    """The Published slot: "5 hours ago", "3 days ago", or "unknown"."""
    when = parse_time(published_at)
    if when is None or now is None:
        return "unknown"
    hours = max(0.0, (now - when).total_seconds() / 3600)
    if hours < 1:
        return "less than an hour ago"
    if hours < 48:
        return "%d hours ago" % int(hours)
    return "%d days ago" % int(hours // 24)


_DURATION_RE = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def duration_phrase(iso):
    """``contentDetails.duration`` (ISO 8601, ``PT12M3S``) as ``12:03``."""
    m = _DURATION_RE.match(iso or "")
    if not iso or not m or not any(m.groups()):
        return "unknown"
    d, h, mi, s = (int(x or 0) for x in m.groups())
    h += 24 * d
    return "%d:%02d:%02d" % (h, mi, s) if h else "%d:%02d" % (mi, s)


def views_phrase(views):
    return "unknown" if views is None else str(views)


def non_latin_share(text):
    """The share of ``text``'s letters that are outside the Latin script."""
    letters = [ch for ch in text or "" if ch.isalpha()]
    if not letters:
        return 0.0
    other = sum(1 for ch in letters
                if not unicodedata.name(ch, "").startswith("LATIN"))
    return other / len(letters)


def _declared(code):
    """A declared language code, or None for none / undetermined ones."""
    code = (code or "").strip()
    return None if code.lower() in ("", "und", "zxx", "mul") else code


def language_for(default_language, default_audio_language, title, description):
    """``(language, is_english)`` for the gate (D-066 Q3.2).

    ``defaultLanguage``, else ``defaultAudioLanguage``, when Google states one;
    English is any ``en`` code. Otherwise the script decides: more than 30% of
    the title's and description's letters outside Latin is non-English.
    """
    code = _declared(default_language) or _declared(default_audio_language)
    if code:
        return code, code.lower().split("-")[0] == "en"
    if non_latin_share((title or "") + " " + (description or "")) > NON_LATIN_SHARE:
        return NON_ENGLISH, False
    return ENGLISH, True


def evaluator_user(fields, brand):
    """The evaluator's user message for one video, slots filled from real data.

    Raises KeyError for a brand the file does not describe: the caller treats
    that as an evaluator error, which is a skip.
    """
    values = dict(fields)
    values["brand_description"] = BRAND_DESCRIPTIONS[brand]
    values["description"] = (fields.get("description") or "")[:DESCRIPTION_CHARS] or "none"
    values["top_comments"] = fields.get("top_comments") or "none"
    return fill_slots(EVALUATOR_USER, values)


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def gate(evaluation):
    """Apply evaluator_gate. Returns ``(passed, why_not)``; ``why_not`` is "" on a pass."""
    if not isinstance(evaluation, dict):
        return False, "not a JSON object"
    if evaluation.get("error"):
        return False, "evaluator error: %s" % evaluation.get("error")
    if evaluation.get("verdict") != "engage":
        return False, "verdict %r" % evaluation.get("verdict")
    fit = _number(evaluation.get("fit"))
    if fit is None or fit < GATE_MIN_FIT:
        return False, "fit %r < %d" % (evaluation.get("fit"), GATE_MIN_FIT)
    substance = _number(evaluation.get("substance"))
    if substance is None or substance < GATE_MIN_SUBSTANCE:
        return False, "substance %r < %d" % (evaluation.get("substance"), GATE_MIN_SUBSTANCE)
    hook = evaluation.get("hook")
    if not isinstance(hook, str) or not hook.strip():
        return False, "empty hook"
    return True, ""


def skip_reason(evaluation, why_not):
    """What a gate skip stores as ``skip_reason``: the evaluator's own reason
    when it gave one other than "none", ``evaluator_error`` on an error, else
    the gate's own words (a low score or an empty hook)."""
    if isinstance(evaluation, dict):
        if evaluation.get("error"):
            return SKIP_ERROR
        given = evaluation.get("skip_reason")
        if isinstance(given, str) and given.strip() and given.strip() != "none":
            return given.strip()
    return why_not


def score(evaluation):
    """fit + substance, the order within the 48-hour split."""
    return sum(_number((evaluation or {}).get(k)) or 0 for k in ("fit", "substance"))


def rank_key(evaluation, published_at, now):
    """Sort key, smallest first: published in the last 48 hours first, then
    the highest fit + substance, then the newest."""
    when = parse_time(published_at)
    fresh = when is not None and now is not None and now - when <= FRESH_WINDOW
    return (0 if fresh else 1, -score(evaluation),
            -(when.timestamp() if when else 0.0))


def _unquote(line):
    line = line.strip()
    if len(line) >= 2 and line[0] == line[-1] == '"':
        return line[1:-1]
    return line


def examples_from_register(short_examples):
    """A register's ``short_examples`` block as one example per line."""
    return tuple(_unquote(ln) for ln in (short_examples or "").split("\n") if ln.strip())


def style_examples(register_name, register, reply=False):
    """The examples one of which a YouTube prompt shows as its example.

    topfive video comments: this file's ``style_examples``. Every other brand,
    and every own-video reply: the register's own ``short_examples``. Never the
    LinkedIn style table's examples.
    """
    brand = brand_for(register_name)
    if not reply and brand in STYLE_EXAMPLES:
        return STYLE_EXAMPLES[brand]
    return examples_from_register(register.short_examples)
