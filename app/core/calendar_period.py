"""Границы запрошенного периода и остаток фразы для поиска места."""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import NamedTuple


class Period(NamedTuple):
    first: date | None
    last: date | None
    rest: str

    @property
    def missing(self) -> str:
        if self.first is None:
            return "missing_period_start"
        return "missing_period_end" if self.last is None else ""


MONTH_NAMES = (
    ("января", "янв"), ("февраля", "февр", "фев"), ("марта", "мар"), ("апреля", "апр"),
    ("мая", "май"), ("июня", "июн"), ("июля", "июл"), ("августа", "авг"), ("сентября", "сент", "сен"),
    ("октября", "окт"), ("ноября", "нояб", "ноя"), ("декабря", "дек"),
)
MONTH_NUMBERS = {name: number for number, names in enumerate(MONTH_NAMES, 1) for name in names}
MONTH = "(?:" + "|".join(names[0] for names in MONTH_NAMES) + "|(?:" + "|".join(
    short for _, *short_names in MONTH_NAMES for short in short_names) + r")\.?)"
DAY = rf"(\d{{1,2}})(?:\.(\d{{1,2}})(?:\.(\d{{4}}))?|\s+({MONTH})(?:\s+(\d{{4}}))?)"
RANGE = re.compile(rf"(?<![\w.])(?:(?:с|со|от|на)\s+)?(\d{{1,2}})(?:\.(\d{{1,2}})(?:\.(\d{{4}}))?|"
                   rf"\s+({MONTH})(?:\s+(\d{{4}}))?)?\s*(?:по|до|[–—-])\s*{DAY}(?!\w|\.\d)")
SINGLE = re.compile(rf"(?<![\w.])(?:(с|со|от|по|до|на)\s+)?{DAY}(?!\w|\.\d)")
DURATION = re.compile(r"\bна\s+(?:(\d+|две|одну)\s+)?(день|дней|дня|недел[юиь]|месяц?)\b")


def _parts(fields):
    day, numeric_month, numeric_year, month, year = fields
    month_number = MONTH_NUMBERS[month.rstrip(".")] if month else int(numeric_month or 0)
    return int(day), month_number, int(numeric_year or year or 0)


def dates(text: str, today: date) -> Period | None:
    text = text.casefold()
    if match := RANGE.search(text):
        d1, m1, y1 = _parts(match.groups()[:5])
        d2, m2, y2 = _parts(match.groups()[5:])
        m1 = m1 or m2
        y2 = y2 or (y1 + (m2 < m1) if y1 else today.year + (m2 < today.month))
        first, last = date(y1 or y2 - (m1 > m2), m1, d1), date(y2, m2, d2)
    elif match := SINGLE.search(text):
        edge = match[1]
        d, m, y = _parts(match.groups()[1:])
        point = date(y or today.year + (m < today.month), m, d)
        first = None if edge in ("до", "по") else point
        last = None if edge in ("с", "со", "от") else point
    else:
        return None
    # «До 29 декабря включительно» — та же конечная дата.
    after = re.sub(r"^\s+включительно\b", "", text[match.end():], count=1)
    rest = text[:match.start()] + " " + after
    if first and not last and (duration := DURATION.search(rest)):
        number, unit = duration.groups()
        if not unit.startswith("меся"):
            count = int(number) if number and number.isdigit() else 2 if number == "две" else 1
            if count < 1:
                raise ValueError("Пустой период")
            last = first + timedelta(days=count * (7 if unit.startswith("недел") else 1) - 1)
        rest = rest[:duration.start()] + " " + rest[duration.end():]
    return Period(first, last, rest)
