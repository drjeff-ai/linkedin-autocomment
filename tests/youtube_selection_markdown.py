"""Parse the YouTube selection markdown into the values the code must hold.

Test-side only (DEC-005, DEC-061(6)). ``tests/fixtures/engagement/
youtube-selection.md`` is a byte copy of the strategist's
``content/engagement/youtube-selection.md``; ``test_youtube_selection_golden``
compares ``linkedin_automation/youtube_selection.py`` against what this reads.

The only transformation is layout: the outer quotes of a quoted value are
dropped, a triple-quoted block keeps its inner lines, and a bullet keeps its
text. Nothing is reworded.
"""

import re

HEADING_RE = re.compile(r"^## (\w+)")
QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _sections(text):
    out, name = {}, None
    for line in text.split("\n"):
        m = HEADING_RE.match(line)
        if m:
            name = m.group(1)
            out[name] = []
        elif line.startswith("# "):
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


def parse_youtube_selection(text):
    s = _sections(text)
    sel = {}
    sel["evaluator_system"] = _quoted_line(s["evaluator_system"])

    user = s["evaluator_user"]
    start = user.index('"""')
    end = user.index('"""', start + 1)
    sel["evaluator_user"] = "\n".join(user[start + 1:end])

    sel["evaluator_gate"] = [ln[2:] for ln in _body(s["evaluator_gate"])]

    brands = {}
    for ln in _body(s["brand_description"]):
        m = re.match(r'^- (\w+): "(.*)"$', ln)
        brands[m.group(1)] = m.group(2)
    sel["brand_description"] = brands

    examples, current, others = {}, None, []
    for ln in _body(s["style_examples"]):
        if ln.startswith("  - "):
            examples[current].append(QUOTED_RE.search(ln).group(1))
            continue
        m = re.match(r"^- (\w+):\s*$", ln)
        if m:
            current = m.group(1)
            examples[current] = []
        else:
            others.append(ln[2:])
    sel["style_examples"] = examples
    sel["style_examples_others"] = others

    sel["persona"] = "\n".join(_body(s["persona"]))
    sel["timing"] = "\n".join(_body(s["timing"]))
    return sel
