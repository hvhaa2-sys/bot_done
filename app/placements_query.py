"""Справка по календарю. Узкий разбор исключает обещания брони и смешанные запросы."""
from __future__ import annotations

import logging
import re
import sqlite3
from collections import Counter
from datetime import date, datetime

from .core.assistant import ANSWER, ESCALATE, Reply
from .placements import Placements

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
MONTH = "(?:" + "|".join(MONTHS) + ")"
SPAN = re.compile(rf"(?<!\w)(?:с\s+)?(\d{{1,2}})(?:\s+({MONTH}))?\s*(?:по|[–—-])\s*"
                  rf"(\d{{1,2}})\s+({MONTH})(?:\s+(\d{{4}}))?\b")
NUMERIC = re.compile(r"(?<!\w)(?:с\s+)?(\d{1,2})\.(\d{1,2})\.(\d{4})\s*(?:по|–|—|-)\s*"
                     r"(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)")
SINGLE = re.compile(rf"(?<![\w.])(?:на\s+)?(\d{{1,2}})\s+({MONTH})(?:\s+(\d{{4}}))?\b")
ASK = re.compile(r"\b(?:свободен|свободна|свободно|свободны|занят|занята|занято|заняты|занятость|"
                 r"есть\s+(?:ли\s+)?(?:свободн\w*\s+)?мест[оа]\s+(?:для|под)\s+ролик\w*|"
                 r"сколько\s+(?:свободных\s+)?мест\s+(?:для|под)\s+ролик\w*)\b")
FILLER = {"здравствуйте", "добрый", "день", "подскажите", "пожалуйста", "ли", "в", "у", "нас", "вас",
          "на", "место", "места", "код", "по", "датам", "даты", "тц", "трц"}
PROMPT = "На какие даты проверить"


def dates(text: str, today: date):
    match = NUMERIC.search(text)
    if match:
        d1, m1, y1, d2, m2, y2 = map(int, match.groups())
    elif match := SPAN.search(text):
        start, month1, end, month2, year = match.groups()
        d1, d2 = int(start), int(end)
        m1, m2 = MONTHS.index(month1 or month2) + 1, MONTHS.index(month2) + 1
        y2 = int(year or today.year)
        if not year and m2 < today.month:
            y2 += 1
        y1 = y2 - int(m1 > m2)
    elif match := SINGLE.search(text):
        day, month, year = match.groups()
        m1 = m2 = MONTHS.index(month) + 1
        d1 = d2 = int(day)
        y1 = y2 = int(year) if year else today.year + int(m1 < today.month)
    else:
        return None
    return date(y1, m1, d1), date(y2, m2, d2), text[:match.start()] + " " + text[match.end():]


def place_words(text: str):
    text = re.sub(r"\bфуд[- ]?корт[ае]?\b", "фудкорт", text.casefold().replace("ё", "е"))
    text = re.sub(r"\b(?:видеоэкран|телевизор|экран)[ае]?\b", "экран", text)
    text = re.sub(r"\bатриум[ае]?\b", "атриум", text)
    text = re.sub(r"\bвеер(?:е|а)?(?:\s+молл[еа]?)?\b", "веер", text)
    text = re.sub(r"\bномер\s*(?=\d)", "", text)
    return Counter(w for w in re.findall(r"[\w-]+", text) if w not in FILLER)


def resolve(text: str, registry: Placements):
    # Должен совпасть весь запрос кроме вводных слов и дат. Лишняя зона,
    # второй ТЦ или просьба о другом действии исключают автоматический ответ.
    words = place_words(ASK.sub(" ", text))
    if not words:
        return None
    places = registry.places()
    matches = [p for p in places if words == place_words(p["code"]) or words == place_words(p["title"])]
    if not matches and "экран" in words:
        matches = [p for p in places if p["medium"] == "screen" and words == place_words("экран " + p["venue"])]
    return matches[0] if len(matches) == 1 else None


def calendar_reply(registry: Placements, question: str, history: list, now: datetime, assistant) -> Reply | None:
    today = now.date()
    text = question.casefold().replace("ё", "е")
    followup = bool(history and history[-1][1].startswith(PROMPT))
    if len(text) > 400 or not (ASK.search(text) or followup) or assistant.kb.matched_stop_topic(question):
        return None
    try:
        window = dates(text, today)
        if not ASK.search(text):
            if not (window and not window[2].strip(" ?.!") and followup):
                return None
            text = history[-1][0].casefold().replace("ё", "е")
            if assistant.kb.matched_stop_topic(text):
                return None
        elif window:
            text = window[2]
        if not ASK.search(text):
            return None
        place = resolve(text, registry)
        if place is None:
            return None
        code, title = place["code"], place["title"]
        if window is None:
            return Reply(ANSWER, f"{PROMPT} {title}? Напишите дату начала и окончания.", 1, "calendar_period")
        first, last, _ = window
        free, alternative = registry.period_options(code, first, last, today)
    except (ValueError, OverflowError):
        return Reply(ESCALATE, assistant.holding_message, 0, "calendar_dates")
    except sqlite3.Error:
        logging.getLogger(__name__).exception("Не удалось прочитать календарь мест")
        return Reply(ESCALATE, assistant.holding_message, 0, "calendar_unavailable")
    if free is None:
        return Reply(ESCALATE, assistant.holding_message, 0, "calendar_unverified")
    if place["medium"] == "screen":
        message = (f"свободных мест для роликов на весь период: {free}. Бронь подтверждает менеджер."
                   if free else "на часть или все запрошенные даты все места для роликов заняты.")
    else:
        message = ("по календарю место свободно. Бронь подтверждает менеджер." if free else
                   "часть или весь период уже занят.")
    if alternative:
        start, end = alternative
        dates_text = f"{start:%d.%m.%Y}" if start == end else f"{start:%d.%m.%Y} — {end:%d.%m.%Y}"
        message += f" Ближайшие свободные даты на тот же срок — {dates_text}. Бронь подтверждает менеджер."
    elif free == 0:
        message += " В сверенном периоде свободного окна на тот же срок пока нет."
    return Reply(ANSWER, f"{title}, {first:%d.%m.%Y} — {last:%d.%m.%Y}: {message} Сверено с календарём {now:%d.%m в %H:%M}.",
                 1, "placement_calendar", [f"Календарь мест · {code}"])
