"""Допустимость строки прайса по сроку и бюджету до генерации ответа."""
from __future__ import annotations

import re
from datetime import date

from .price_guard import extract_amounts

_MONTHS = ("январ", "феврал", "март", "апрел", r"ма(?:й|я|е|ю|ем|йск\w*)\b", "июн", "июл", "август",
           "сентябр", "октябр", "ноябр", "декабр")


def months(text: str) -> set[int]:
    found = sorted((m.start(), m.end(), i) for i, name in enumerate(_MONTHS, 1)
                   for m in re.finditer(r"\b" + name + r"\w*", text, re.I))
    out = {i for _, _, i in found}
    for (_, end, first), (start, _, last) in zip(found, found[1:]):
        if re.fullmatch(r"\s*(?:[-–—]|по|до)\s*", text[end:start], re.I):
            out.update(range(first, last + 1) if first <= last else (*range(first, 13), *range(1, last + 1)))
    return out


def price_years(text: str, today: date) -> set[int]:
    """Ближайшие месяцы из запроса, включая переход года и явно указанный год тарифа."""
    points = [(m.start(), m.end(), month, int(m[1]) if m[1] else None)
              for month, name in enumerate(_MONTHS, 1)
              for m in re.finditer(r"\b" + name + r"\w*\b(?:\s+(20\d{2})\b)?", text, re.I)]
    numeric = r"(?<![\d.])(?:0?[1-9]|[12]\d|3[01])\.(0?[1-9]|1[0-2])\b(?:\.(20\d{2})\b)?"
    points.extend((m.start(), m.end(), int(m[1]), int(m[2]) if m[2] else None) for m in re.finditer(numeric, text))
    points.sort()
    join = r"\s*(?:года\s+|г\.\s*)?(?:[-–—]|и|по|до)\s*"
    years = set()
    previous_year = today.year
    for i, (start, end, month, year) in enumerate(points):
        if year is None and i + 1 < len(points):
            next_start, _, next_month, next_year = points[i + 1]
            if next_year and re.fullmatch(join, text[end:next_start], re.I):
                year = next_year - (month > next_month)
        if year is None:
            if i and re.fullmatch(join, text[points[i - 1][1]:start], re.I):
                year = previous_year + (month < points[i - 1][2])
            else:
                year = today.year + (month < today.month)
        years.add(year)
        previous_year = year
    return years


def option_cost(row, query: str) -> int | None:
    """Цена за период строки, без пересчёта для клиента. Неизвестная наценка — не подходящий вариант."""
    from .answer_grounding import periods

    duration_query = re.sub(r"\b(?:в|за)\s+(?:(?:один|1)\s+)?месяц\b", " ", query, flags=re.I)
    requested = periods(duration_query)
    term = requested[-1][0] if requested else ("month", 1)
    quoted = periods(row.period)
    if quoted and term[0] != quoted[0][0][0]:
        return None
    if quoted and term[1] < quoted[0][0][1]:
        return None
    minimum = [p for part in row.parts()["term"] for p, _, _ in periods(part)]
    if any(unit != term[0] or count > term[1] for unit, count in minimum):
        return None
    wanted = months(query)
    cost = row.price_rub
    for part in row.parts()["season"]:
        affected = months(part)
        if wanted and affected and not wanted & affected:
            continue
        values = extract_amounts(part)
        if not values:
            return None
        cost = max(cost, *values)
    return cost


def fits_budget(row, query: str, budget: int, *, placement: int | None = None,
                preparation: int | None = None) -> bool:
    from .answer_grounding import periods

    cost = option_cost(row, query)
    if cost is None:
        return False
    requested, billing = periods(query), periods(row.period)
    # Бюджет на несколько периодов — общий; явно ежемесячный предел сравниваем с месячной ценой.
    factor = 1
    if requested and billing and not re.search(r"(?:в|за)\s+(?:один\s+|1\s+)?месяц|ежемесяч", query, re.I):
        units, count = requested[-1][0]
        bill_units, bill_count = billing[0][0]
        if units == bill_units:
            factor = (count + bill_count - 1) // bill_count
    spend, extras = cost * factor, row.extras_total()
    return (spend + extras <= budget and (placement is None or spend <= placement)
            and (preparation is None or extras <= preparation))
