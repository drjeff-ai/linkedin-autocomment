"""The content team's bold posting line in youtube.md (R15, D-048, DEC-099).

``**Posts Thursday, December 17, 2026, as the second video that day, ...** If it
misses Thursday, post it Friday, December 18 at the latest.``

:func:`parse_posting_line` is pure and never guesses: a ``Posts`` or ``Post by``
line it cannot read with certainty is reported as unreadable, with the sentence.
"""

import re
from datetime import date

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December")
_MONTH = "|".join(MONTHS)
DATE_RE = re.compile(r"\b(%s),\s+(%s)\s+(\d{1,2})\b(?:,\s+(\d{4}))?"
                     % ("|".join(WEEKDAYS), _MONTH))
#: Any "<Month> <D>", to catch a date written without its weekday.
MONTH_DAY_RE = re.compile(r"\b(?:%s)\s+\d{1,2}\b" % _MONTH)
FIRST_H2_RE = re.compile(r"^##(?!#)", re.MULTILINE)
BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
POSTING_RE = re.compile(r"(Posts|Post by)\b")
MISS_RE = re.compile(r"If it misses\b.*?(?:\.(?=\s|$)|$)")
#: The only sentences whose dates are fallbacks. Any other wording with a date
#: in it ("do not post it on ...") is unreadable.
_DAY = r"(?:%s),\s+(?:%s)\s+\d{1,2}(?:,\s+\d{4})?" % ("|".join(WEEKDAYS), _MONTH)
FALLBACK_RE = re.compile(
    r"If it misses[^,;:]*, (?:post it (?:as the second video on )?%(d)s(?: or %(d)s)?"
    r"(?: at the latest)?|%(d)s at the latest)\.?" % {"d": _DAY})
EXTRA_PHRASE = "as the second video that day"

MODE_NORMAL = "normal"
MODE_EXTRA = "extra"


def _find_line(text):
    """``(bold span, the rest of its paragraph)``, whitespace collapsed, for the
    first posting line above the first ``##``; or None."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    end = FIRST_H2_RE.search(text)
    head = text[:end.start()] if end else text
    for para in re.split(r"\n[ \t]*\n", head):
        for m in BOLD_RE.finditer(para):
            bold = " ".join(m.group(1).split())
            if POSTING_RE.match(bold):
                return bold, " ".join(para[m.end():].split())
    return None


def _dates(sentence):
    """The date matches in ``sentence``, or None when a date in it has no weekday."""
    found = list(DATE_RE.finditer(sentence))
    return found if len(found) == len(MONTH_DAY_RE.findall(sentence)) else None


def _resolve(match, years):
    """The first of ``years`` (or the written year) that gives a real date on the
    written weekday, else None."""
    weekday, month, number, year = match.groups()
    for y in ([int(year)] if year else years):
        try:
            day = date(y, MONTHS.index(month) + 1, int(number))
        except ValueError:
            continue
        if WEEKDAYS[day.weekday()] == weekday:
            return day
    return None


def is_trend_item(item_id):
    """True for a trend video (DEC-101): a hyphen-separated segment of the item
    id is ``trend``, case ignored."""
    return "trend" in item_id.lower().split("-")


def parse_posting_line(header_text, today):
    """None (no posting line), ``{"mode", "dates": [ISO, ...], "deadline",
    "source"}``, or ``{"unreadable": sentence}``. ``dates`` is the posting day,
    then its fallbacks in order. A date with no year is the one nearest
    ``today`` (the posting day) or the next one on or after it (a fallback)."""
    line = _find_line(header_text)
    if line is None:
        return None
    bold, rest = line
    found = _dates(bold)
    if not found or len(found) != 1:
        return {"unreadable": bold}
    # One weekday and date repeat no sooner than five years apart, so at most
    # one of these matches.
    primary = _resolve(found[0], (today.year - 1, today.year, today.year + 1))
    if primary is None:
        return {"unreadable": bold}
    deadline = bold.startswith("Post by")
    dates = [primary]
    miss = None if deadline else MISS_RE.search(rest)
    if miss:
        sentence = miss.group(0)
        later = _dates(sentence)
        unreadable = {"unreadable": "%s %s" % (bold, sentence)}
        if later is None or (later and not FALLBACK_RE.fullmatch(sentence)):
            return unreadable
        for m in later:
            day = _resolve(m, (primary.year,))
            if day is not None and day < primary and not m.group(4):
                day = None
            if day is None and not m.group(4):
                day = _resolve(m, (primary.year + 1,))
            if day is None:
                return unreadable
            dates.append(day)
    return {"mode": MODE_EXTRA if EXTRA_PHRASE in bold else MODE_NORMAL,
            "dates": [d.isoformat() for d in dates], "deadline": deadline,
            "source": bold}
