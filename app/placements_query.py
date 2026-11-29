"""Справка по календарю. Узкий разбор исключает обещания брони и смешанные запросы."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from collections import Counter
from datetime import date, datetime

from urllib.parse import urlencode, urlsplit

from .core.assistant import ANSWER, ESCALATE, Reply
from .core.text import stem
from .placements import Placements

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
MONTH = "(?:" + "|".join(MONTHS) + ")"
SPAN = re.compile(rf"(?<!\w)(?:с\s+)?(\d{{1,2}})(?:\s+({MONTH}))?\s*(?:по|[–—-])\s*"
                  rf"(\d{{1,2}})\s+({MONTH})(?:\s+(\d{{4}}))?\b")
NUMERIC = re.compile(r"(?<!\w)(?:с\s+)?(\d{1,2})\.(\d{1,2})\.(\d{4})\s*(?:по|–|—|-)\s*"
                     r"(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)")
SINGLE = re.compile(rf"(?<![\w.])(?:на\s+)?(\d{{1,2}})\s+({MONTH})(?:\s+(\d{{4}}))?\b")
SHORT_SPAN = re.compile(r"(?<![\w.])(?:с\s+)?(\d{1,2})\s*[–—-]\s*(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?(?![\d.])")
DAY_ONLY = re.compile(r"(?:а\s+)?(?:на\s+)?(\d{1,2})[-‑]?(?:е|ое|го)[ ?!.]*")
PERIOD_TEXT = r"(\d{2}\.\d{2}\.\d{4}) — (\d{2}\.\d{2}\.\d{4})"
PREVIOUS = re.compile(r"^(.+?), " + PERIOD_TEXT + r":")
PLACE_PROMPT = "Какое рекламное место проверить"
ASK = re.compile(r"\b(?:свободен|свободна|свободно|свободны|занят|занята|занято|заняты|занятость|"
                 r"(?:еще\s+)?можно\s+(?:ли\s+)?взять|"
                 r"есть\s+(?:ли\s+)?(?:свободн\w*\s+)?мест[оа]\s+(?:для|под)\s+ролик\w*|"
                 r"сколько\s+(?:свободных\s+)?мест\s+(?:для|под)\s+ролик\w*)\b")
FILLER = {"а", "здравствуйте", "добрый", "день", "подскажите", "пожалуйста", "ли", "в", "у", "нас", "вас",
          "на", "место", "места", "код", "по", "датам", "даты", "тц", "трц"}
PROMPT = "На какие даты проверить"
BOTH_PROMPT = "Какое рекламное место и на какие даты проверить"
MAX_LISTED = 6


def dates(text: str, today: date):
    match = NUMERIC.search(text)
    if match:
        d1, m1, y1, d2, m2, y2 = map(int, match.groups())
    elif match := SHORT_SPAN.search(text):
        start, end, month, year = match.groups()
        d1, d2, m1 = int(start), int(end), int(month)
        m2 = m1
        y1 = y2 = int(year) if year else today.year + int(m1 < today.month)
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
    text = re.sub(r"\bсветов\w*\s+короб\w*", "лайтбокс", text)
    text = re.sub(r"\bвеер(?:е|а)?(?:\s+молл[еа]?)?\b", "веер", text)
    text = re.sub(r"\bномер\s*(?=\d)", "", text)
    return Counter(w for w in re.findall(r"[\w-]+", text) if w not in FILLER)


def resolve(text, places):
    # Должен совпасть весь запрос кроме вводных слов и дат. Лишняя зона,
    # второй ТЦ или просьба о другом действии исключают автоматический ответ.
    words = place_words(ASK.sub(" ", text))
    if not words:
        return None
    def names(place):
        title = place["title"]
        short = title.removesuffix(" · " + place["code"])
        return (place_words(place["code"]), place_words(title), place_words(short))

    matches = [p for p in places if words in names(p)]
    if not matches and "экран" in words:
        matches = [p for p in places if p["medium"] == "screen" and words == place_words("экран " + p["venue"])]
    return matches[0] if len(matches) == 1 else None


def label(place) -> str:
    title = place["title"].removesuffix(" · " + place["code"])
    return f"{title} ({place['code']})"


def stems(text) -> Counter:
    # «экраны», «лайтбоксы» и «экран» в названии места — одно слово
    return Counter(stem(w) for w in place_words(text).elements())


def fitting(text, places):
    """Места, в названии которых есть все слова клиента: «экран в ВЕЕРе» → оба экрана ВЕЕР."""
    words = stems(ASK.sub(" ", text))
    if not words:
        return []
    return [p for p in places if any(not words - stems(name) for name in
                                     (p["code"], p["title"], p["venue"] + " экран" * (p["medium"] == "screen")))]


def remembered(conversation, places):
    """Места календаря по ТЦ, формату и зоне, которые клиент назвал раньше.
    None — клиент ТЦ не называл, пустой список — такого места в календаре нет."""
    if conversation is None or not conversation.venue or conversation.multiple_venues:
        return None
    venue = stems(conversation.venue)
    detail = stems(" ".join((conversation.format, conversation.place)))

    def fits(place):
        own = stems(place["venue"])
        return bool(own) and not own - venue and not detail - stems(place["title"])
    return [p for p in places if fits(p)]


def choose_place(options, window) -> Reply:
    listed = ""
    if 0 < len(options) <= MAX_LISTED:
        listed = " В календаре: " + "; ".join(map(label, options)) + "."
    if window:
        first, last, _ = window
        return Reply(ANSWER, f"{PLACE_PROMPT} на {first:%d.%m.%Y} — {last:%d.%m.%Y}?{listed} "
                     "Напишите код места или название ТЦ и носителя.", 1, "calendar_place")
    return Reply(ANSWER, f"{BOTH_PROMPT}?{listed} Напишите код места или название ТЦ и носителя, "
                 "дату начала и окончания.", 1, "calendar_place")


BOOKING = re.compile(r"\b(?:забронируйте|забронировать|хочу\s+забронировать|поставьте\s+бронь\s+на|можно(?:\s+ли)?(?:\s+взять)?)\b")
BOOKING_LABEL = "Открыть бронь в реестре"


async def manager_booking_url(services, question):
    base = os.environ.get("PLACEMENT_REGISTRY_URL", "")
    if not base or not services.calendar_reader or len(question) > 400:
        return ""
    target = urlsplit(base)
    if target.scheme != "https" or not target.hostname or target.query or target.fragment or target.username:
        return ""
    text = question.casefold().replace("ё", "е")
    if not (ASK.search(text) or BOOKING.search(text)):
        return ""
    try:
        today = services.local_now().date()
        window = dates(text, today)
        if not window:
            return ""
        first, last, rest = window
        if first < today or first > last or (last-first).days > 365:
            return ""
        place = resolve(BOOKING.sub(" ", ASK.sub(" ", rest)), await asyncio.to_thread(services.calendar_reader.places))
        if place:
            return base + "?" + urlencode(dict(view="client", code=place["code"], start=first, end=last))
    except (ValueError, OverflowError, sqlite3.Error):
        pass
    return ""


def calendar_reply(registry: Placements, question: str, history: list, now: datetime, assistant,
                   conversation=None) -> Reply | None:
    today = now.date()
    text = question.casefold().replace("ё", "е")
    previous = history[-1][1] if history else ""
    period_prompt = previous.startswith(PROMPT + " ")
    place_prompt = previous.startswith(PLACE_PROMPT + " на ")
    both_prompt = previous.startswith(BOTH_PROMPT + "?")
    known = PREVIOUS.match(previous) if "Сверено с календарём " in previous else None
    intent = ASK.search(text)
    simple_request = re.match(r"можно(?:\s+ли)?\s+", text.strip())
    if len(text) > 400 or not (intent or simple_request or period_prompt or place_prompt or both_prompt or known):
        return None
    if assistant.kb.matched_stop_topic(question):
        return None
    try:
        window = dates(text, today)
        day = DAY_ONLY.fullmatch(text.strip())
        if simple_request and not intent and window:
            without_intro = re.sub(r"^\s*можно(?:\s+ли)?\s+", "", window[2], count=1)
            if resolve(without_intro, registry.places()):
                intent = simple_request
                window = window[0], window[1], without_intro
        if not intent and not (window or day or place_prompt or both_prompt):
            return None
        remaining = window[2] if window else text
        if day:
            remaining = ""
        if not intent and not (place_prompt or both_prompt) and place_words(remaining) not in (Counter(), Counter({"а": 1})):
            return None
        places = registry.places()
        place = resolve(remaining, places)
        # Используем только последнее показанное клиенту место и исходный период.
        # Даты предложенного свободного окна в конце ответа не меняют контекст.
        only_dates = not place_words(ASK.sub(" ", remaining).strip()) or remaining.strip(" !?.") == "а"
        if not place and only_dates:
            if known:
                place = next((p for p in places if p["title"] == known[1]), None)
            elif period_prompt:
                title = previous[len(PROMPT)+1:].partition("?")[0]
                place = next((p for p in places if p["title"] == title), None)
        asked = intent or both_prompt
        # «А свободно?» после разговора об одном месте: ТЦ и носитель клиент уже назвал.
        options = remembered(conversation, places) if not place and only_dates and asked else None
        if options and len(options) == 1:
            place = options[0]
        if day and known:
            first_day, end_day = (datetime.strptime(v, "%d.%m.%Y").date() for v in known.groups()[1:])
            if (first_day.year, first_day.month) == (end_day.year, end_day.month):
                date_only = first_day.replace(day=int(day[1]))
                window = date_only, date_only, ""
        if place_prompt and place and window is None and not day:
            requested = re.search(PERIOD_TEXT, previous)
            if requested:
                first, last = (datetime.strptime(v, "%d.%m.%Y").date() for v in requested.groups())
                window = first, last, ""
        if not place:
            if window:
                first, last, _ = window
                if asked and (first > last or first < today):
                    raise ValueError("Неверные даты")
            if only_dates and asked and not day:
                if options == []:
                    return Reply(ESCALATE, assistant.holding_message, 0, "calendar_unlisted")
                return choose_place(options or [], window)
            if asked and not only_dates and (listed := fitting(remaining, places)) and len(listed) <= MAX_LISTED:
                return choose_place(listed, window)
            if intent and ("можно" in intent[0] or window):
                return Reply(ESCALATE, assistant.holding_message, 0, "calendar_ambiguous")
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
