"""Parse the LinkedIn jeff register markdown into the values the code must hold.

Test-side only (DEC-005, DEC-061(6)). ``tests/fixtures/engagement/
linkedin-register-jeff.md`` is a byte copy of the strategist's
``content/engagement/linkedin-register-jeff.md``; ``test_linkedin_register_golden``
compares ``linkedin_automation/linkedin_register.py`` against what this reads.

The only transformation is layout: the outer quotes of a quoted value are
dropped, a triple-quoted block keeps its inner lines, a numbered list keeps
each item's text, and the banned-word line is split on ", ". Nothing is
reworded.
"""

import re

HEADING_RE = re.compile(r"^### (\w+)")
QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _sections(text):
    out, name = {}, None
    for line in text.split("\n"):
        m = HEADING_RE.match(line)
        if m:
            name = m.group(1)
            out[name] = []
        elif line.startswith("## "):
            name = None
        elif name:
            out[name].append(line)
    return out


def _body(lines):
    return [ln for ln in lines if ln.strip()]


def _quoted_line(lines):
    line = _body(lines)[0]
    assert line.startswith('"') and line.endswith('"'), line
    return line[1:-1]


def parse_linkedin_register(text):
    s = _sections(text)
    reg = {}
    reg["evaluator_system"] = _quoted_line(s["evaluator_system"])

    user = s["evaluator_user"]
    start = user.index('"""')
    end = user.index('"""', start + 1)
    reg["evaluator_user"] = "\n".join(user[start + 1:end])

    reg["evaluator_gate"] = [ln[2:] for ln in _body(s["evaluator_gate"])]
    reg["system_voice"] = _quoted_line(s["system_voice"])

    approaches = {}
    for ln in _body(s["approach_instructions"]):
        m = re.match(r'^- (\w+): "(.*)"$', ln)
        approaches[m.group(1)] = m.group(2)
    reg["approach_instructions"] = approaches

    length = {}
    buckets = []
    for ln in _body(s["length"]):
        if ln.startswith("  - "):
            buckets.append(QUOTED_RE.search(ln).group(1))
            continue
        m = re.match(r"^- (\w+):\s?(.*)$", ln)
        if m and m.group(2):
            length[m.group(1)] = m.group(2)
    length["buckets"] = buckets
    length["bucket_weights"] = [float(w) for w in length["bucket_weights"].split(",")]
    length["hard_max"] = int(length["hard_max"])
    reg["length"] = length

    reg["rules"] = [re.sub(r"^\d+\. ", "", ln) for ln in _body(s["rules"])]
    reg["banned_words"] = _body(s["banned_words"])[0].split(", ")

    patterns = _body(s["banned_patterns"])
    reg["banned_patterns"] = [ln[2:] for ln in patterns]
    reg["banned_phrases"] = QUOTED_RE.findall(patterns[0])
    reg["banned_endings"] = QUOTED_RE.findall(patterns[2])

    reg["examples"] = [QUOTED_RE.search(ln).group(1) for ln in _body(s["examples"])]
    return reg
