"""The LinkedIn comment register for profile ``jeff`` (D-066, DEC-135).

Every string here is copied **verbatim** from the strategist's
``content/engagement/linkedin-register-jeff.md`` (DEC-005, DEC-061(6)); the
copy in ``tests/fixtures/engagement/`` is what
``tests/test_linkedin_register_golden.py`` checks these against, field by
field. Jeff edits the register; the coder re-copies. Nothing here is authored.

What code adds is only mechanics: which profiles use the register, the gate's
numbers as the register states them, and the slot filling.
"""

import re

#: LinkedIn profiles whose evaluator and generation use this register. Other
#: profiles keep the code's old evaluator and prompt until they get one.
PROFILES = frozenset({"jeff"})

EVALUATOR_SYSTEM = 'You pick which LinkedIn posts are worth a comment from one specific professional. You are strict. Most posts in a feed are not worth his comment.'

EVALUATOR_USER = """\
Decide whether this person should comment on this LinkedIn post.

WHO HE IS: an AI tech lead at a Hollywood previs and virtual production studio. He works hands on with generative image and video tools in real production pipelines. He also follows AI engineering, agents, LLM tooling and how AI changes creative work.

POST:
{text}

AUTHOR: {author_name} ({author_headline})
POSTED: {age}
ENGAGEMENT: {likes} reactions, {comments} comments

Say "skip" if ANY of these is true:
- It is a job post, a hiring post, a recruiter post, a contract role, a "looking for" post, an "open to work" post, or a list of openings, pay rates or qualifications.
- It is someone introducing themselves, celebrating a new role, a work anniversary, a certification or a course completion.
- It is an ad, a product pitch, a webinar or event signup, a giveaway, a "comment YES to get the PDF" post, or a newsletter plug.
- It is a generic listicle or tool roundup with no argument of its own ("10 AI tools you need").
- It is engagement bait ("agree?", "thoughts?", a poll with nothing behind it).
- It is politics, religion, a tragedy, layoffs of named people, or a personal crisis.
- He could only add praise or a generic question. If the best comment would be "great point, how do you handle X?", skip.

Say "engage" only if the post makes a specific claim, shares a real result, shows real work, or asks a real question, AND he could add something specific: a concrete angle from production, a precise question about a detail in the post, or a respectful different view.

Rate 0-10:
- fit: how close the topic is to what he actually knows (10 = gen AI in VFX, previs, virtual production; 7 = AI image or video tools, AI engineering, agents; 4 = general AI business; 0 = unrelated)
- substance: how much specific content the post has to react to
- conversation_potential: how likely the author and readers are to reply to a good comment

RESPOND WITH JSON:
{"verdict": "<engage|skip>", "skip_reason": "<job|self_intro|ad|listicle|bait|sensitive|nothing_to_add|off_topic|none>", "fit": <n>, "substance": <n>, "conversation_potential": <n>, "hook": "<the one specific detail in the post worth reacting to, quoted or named, or empty>", "approach": "<production_angle|precise_question|different_view|short_reaction>", "reason": "<one sentence>"}"""

SYSTEM_VOICE = "You are Jeff, an AI tech lead at a Hollywood previs and virtual production studio, leaving a comment on someone's LinkedIn post. You write like a sharp, friendly colleague: specific, plain, a little witty. Short."

APPROACH_INSTRUCTIONS = {'production_angle': 'Add one concrete angle from how this actually works in a '
                     'production pipeline. Only if the post is about image, video, 3D, '
                     'VFX or creative tools. State it as a view, not a story with '
                     'numbers.',
 'precise_question': 'Ask one question about the specific detail named in HOOK, a '
                     'question the author can answer in a reply and that you would '
                     'actually want answered.',
 'different_view': 'Respectfully offer a different view on the specific detail named '
                   'in HOOK, with the reason in one sentence. Warm, never a dunk.',
 'short_reaction': 'React to the specific detail named in HOOK in one or two short '
                   'sentences. No question.'}

LENGTH_UNIT = 'words'

LENGTH_BUCKETS = ('Very short - 8-20 words (one reaction to the hook)',
 'Short - 20-35 words (one clear point)',
 'Medium - 35-55 words (a point plus the reason)')

BUCKET_WEIGHTS = (0.3, 0.5, 0.2)

HARD_MAX = 60

RULES = ('React to the HOOK. Name it or quote a few words of it. Never comment on the post in '
 'general.',
 'Never invent an experience, a number, a project, a client, a tool you used, or a '
 'result. No "I tried", "I\'ve seen", "I recently", "in my last project", "cut my X by '
 '40%". Opinions and questions are fine; made-up stories are not.',
 'Mention VFX, previs or virtual production only when the post is about images, video, '
 '3D or creative work. Never force it in.',
 'Never mention his employer, his studio, or any product. No links, no hashtags, no '
 '@-mentions.',
 'Speak as I, never we or our.',
 'One thought. Stop when it lands. Not every comment ends with a question; about half '
 'do not.',
 'No praise openers and no summary of the post back to the author.',
 'Commas and periods. Never a dash as punctuation.',
 'Plain words. If a sentence would fit under any post, delete it.')

BANNED_WORDS = ('thought-provoking',
 'intriguing',
 'fascinating',
 'insightful',
 'compelling',
 'innovative',
 'kudos',
 'hats off',
 'resonate',
 'resonates',
 'leverage',
 'synergy',
 'game changer',
 'game-changer',
 'deep dive',
 'double-click',
 'at the end of the day',
 'spot on',
 'crucial',
 'key takeaway',
 'spot-on',
 'really stands out',
 'totally agree',
 'so true',
 'this is huge',
 'exciting opportunity',
 'love this',
 'great post',
 'great share',
 'thanks for sharing',
 'well said',
 "couldn't agree more",
 'the part about',
 'interesting that',
 'interesting perspective',
 'curious how',
 "I'm curious")

BANNED_PHRASES = ('I tried',
 "I've seen",
 'I have seen',
 'I recently',
 'I ran into',
 'I hit this',
 'in my experience',
 'my team',
 'in my last project',
 'we ',
 ' our ')

BANNED_ENDINGS = ('right?', "isn't it?", "don't you think?", 'huh?', 'no?', 'yeah?')

EXAMPLES = ('Splitting the planner from the executor is the part that made this click. Does the '
 "planner ever get to see the executor's failures?",
 'Shot consistency is still where these video models fall apart for me as a viewer. '
 'Character drift over 8 seconds is fine for a demo, not for an edit.',
 'Versioning the decision instead of the code is a great frame. Who owns the decision '
 'log when two agents disagree?',
 'Fair, though the benchmark is doing a lot of the work here. Would love to see it on '
 'messier footage.',
 'The 24,000 token prompt is the funniest line item in this whole audit.')


# ─── Mechanics (code, not register text) ─────────────────────────────────────

#: evaluator_gate's numbers: verdict "engage", fit >= 6, substance >= 6, a hook.
GATE_MIN_FIT = 6
GATE_MIN_SUBSTANCE = 6
#: D-066 Q1.7: JSON mode at temperature 0.2.
EVALUATOR_TEMPERATURE = 0.2
#: How much of the post the evaluator sees (it must see enough to spot a job
#: listing below the first paragraph).
EVALUATOR_TEXT_CHARS = 1500
#: The approach used when the evaluator names none of the four (DEC-136).
DEFAULT_APPROACH = "short_reaction"
#: The sentence shown after the tone example (D-066 Q2.1, the dispatch's words).
EXAMPLE_WARNING = "Never reuse a detail from this example."

_SLOTS = ("text", "author_name", "author_headline", "age", "likes", "comments")


def fill_slots(template, values):
    """Fill the register's ``{slot}`` names only; the JSON braces stay as written."""
    out = template
    for slot in _SLOTS:
        out = out.replace("{" + slot + "}", str(values.get(slot, "")))
    return out


def age_phrase(hours):
    """The POSTED slot: "5 hours ago", "3 days ago", or "unknown"."""
    if hours is None:
        return "unknown"
    hours = float(hours)
    if hours < 1:
        return "less than an hour ago"
    if hours < 48:
        return "%d hours ago" % int(hours)
    return "%d days ago" % int(hours // 24)


def _count(value):
    return "unknown" if value is None else str(value)


def evaluator_user(post):
    """The evaluator's user message for one post, slots filled from real data."""
    return fill_slots(EVALUATOR_USER, {
        "text": (post.get("text") or "")[:EVALUATOR_TEXT_CHARS],
        "author_name": post.get("author_name") or "Unknown",
        "author_headline": post.get("author_headline") or "headline not shown",
        "age": age_phrase(post.get("posted_age_hours")),
        "likes": _count(post.get("likes")),
        "comments": _count(post.get("comments")),
    })


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def gate(evaluation):
    """Apply evaluator_gate. Returns ``(passed, why_not)``; ``why_not`` is "" on a pass."""
    if not isinstance(evaluation, dict):
        return False, "not a JSON object"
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


def rank(evaluation):
    """Drafting order (D-066 Q1.8): fit + substance + conversation_potential."""
    return sum(_number(evaluation.get(k)) or 0
               for k in ("fit", "substance", "conversation_potential"))


def approach_instruction(approach):
    return APPROACH_INSTRUCTIONS.get(approach) or APPROACH_INSTRUCTIONS[DEFAULT_APPROACH]


def render_prompt(post, evaluation, rng, input_chars):
    """The generation prompt for one post, built only from the register."""
    bucket = rng.choices(list(LENGTH_BUCKETS), weights=list(BUCKET_WEIGHTS))[0]
    rules = "\n".join("%d. %s" % (i, rule) for i, rule in enumerate(RULES, 1))
    example = rng.choice(EXAMPLES)
    return (
        "%s\n"
        "Length: %s\n\n"
        "HOOK: %s\n\n"
        "POST TO RESPOND TO:\n"
        "Author: %s\n"
        "%s\n\n"
        "RULES:\n%s\n\n"
        "Example of the tone: \"%s\"\n"
        "%s\n\n"
        "Write ONLY the comment text:"
    ) % (approach_instruction(evaluation.get("approach")), bucket,
         (evaluation.get("hook") or "").strip(), post.get("author_name") or "Unknown",
         (post.get("text") or "")[:input_chars], rules, example, EXAMPLE_WARNING)


def _phrase_re(phrase):
    """Whole-word match for a word or phrase; the register's "we " / " our "
    entries are the words we and our."""
    return re.compile(r"(?<!\w)" + re.escape(phrase.strip().lower()) + r"(?!\w)")


_BANNED_WORD_RES = tuple((w, _phrase_re(w)) for w in BANNED_WORDS)
_BANNED_PHRASE_RES = tuple((p, _phrase_re(p)) for p in BANNED_PHRASES)


def validate(comment, author_name=""):
    """The register's validators. Returns the list of issues; empty means it passes."""
    text = (comment or "").replace("\u2019", "'")
    low = text.lower()
    issues = []
    for word, rx in _BANNED_WORD_RES:
        if rx.search(low):
            issues.append("banned_word: %r" % word)
    for phrase, rx in _BANNED_PHRASE_RES:
        if rx.search(low):
            issues.append("banned_pattern: %r" % phrase)
    first = (author_name or "").strip().split(" ")[0].lower()
    if first and re.match(re.escape(first) + r"\s*,", low.lstrip(" \"'")):
        issues.append("banned_pattern: starts with the author's first name")
    tail = low.rstrip().rstrip("\"'").rstrip()
    for ending in BANNED_ENDINGS:
        # Whole word: "piano?" does not end with the banned "no?".
        if re.search(r"(?<!\w)" + re.escape(ending.lower()) + r"$", tail):
            issues.append("banned_pattern: ends with %r" % ending)
            break
    if " - " in text or "\u2014" in text or "\u2013" in text:
        issues.append("banned_pattern: a dash between clauses")
    if text.count("?") > 1:
        issues.append("banned_pattern: more than one question mark")
    words = len(text.split())
    if words > HARD_MAX:
        issues.append("too_long: %d words (hard max %d)" % (words, HARD_MAX))
    return issues
