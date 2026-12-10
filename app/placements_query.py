"""Справка по календарю. Узкий разбор исключает обещания брони и смешанные запросы."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from collections import Counter
from datetime import date, datetime
from typing import TYPE_CHECKING

from urllib.parse import urlencode, urlsplit

from .core.assistant import ANSWER, ESCALATE, Reply
from .core.client_intent import accepts_offer
from .core.text import stem
from .core.calendar_period import Period, dates
from .placements import Placements

if TYPE_CHECKING:
    from .registry_reader import RegistryReader

DAY_ONLY = re.compile(r"(?:а\s+)?(?:на\s+)?(\d{1,2})[-‑]?(?:е|ое|го)[ ?!.]*")
HOLIDAYS = re.compile(r"(?:а\s+)?на\s+(?:(?:новогодние|майские)\s+праздники|праздники|выходные)[?!. ]*")
TAKE_DAYS = re.compile(r"(?:хорошо[, ]+|да[, ]+)?бер[её]м\s+с\s+(\d{1,2})\s+по\s+(\d{1,2})[!. ]*")
PERIOD_TEXT = r"(\d{2}\.\d{2}\.\d{4}) — (\d{2}\.\d{2}\.\d{4})"
PREVIOUS = re.compile(r"^(.+?), " + PERIOD_TEXT + r":")
EDGE_PROMPT = re.compile(r"^(До какого|С какого) числа проверить (.+) (?:с|до) (\d{2}\.\d{2}\.\d{4})\?$")
PLACE_PROMPT = "Какое рекламное место проверить"
ASK = re.compile(r"\b(?:свободен|свободна|свободно|свободны|занят|занята|занято|заняты|занятость|"
                 r"(?:еще\s+)?можно\s+(?:ли\s+)?взять|"
                 r"есть\s+(?:ли\s+)?(?:свободн\w*\s+)?мест[оа]\s+(?:для|под)\s+ролик\w*|"
                 r"мест[оа]\s+(?:для|под)\s+ролик\w*[^.!?\n]{0,40}\bесть|"
                 r"сколько\s+(?:свободных\s+)?мест\s+(?:для|под)\s+ролик\w*)\b")
FILLER = {"а", "здравствуйте", "добрый", "день", "подскажите", "пожалуйста", "ли", "в", "у", "нас", "вас",
          "на", "место", "места", "код", "по", "датам", "даты", "тц", "трц",
          # «А сейчас?», «проверьте ещё раз», «ещё одно на эти же даты» (живые сценарии 29.11)
          "сейчас", "теперь", "еще", "раз", "снова", "заново", "проверьте", "проверить", "проверь", "одно", "эти", "те", "же",
          # Разговорные вставки: «ладно, у входа…», «ну а экран…», «хорошо, давайте…»
          "ладно", "ну", "ок", "окей", "хорошо", "давайте", "тогда", "так", "вот", "скажите",
          "ой", "можно", "вместо", "этого", "это", "лучше", "все-таки", "всетаки", "таки"}
# Перепроверка прошлого ответа календаря: тот же объект и период
RECHECK = re.compile(r"^\s*(?:а\s+)?(?:сейчас|теперь|ещ[её]\s+раз)\b|\bпровер\w*\s+(?:ещ[её]\s+раз|снова|заново)"
                     r"|\bна\s+(?:эти|те)\s+же\s+даты", re.I)
SAME_MEDIUM = {"второй", "ролик", "туда", "сюда", "влезет", "поместится", "войдет", "есть", "найдется"}
DAY_OF_MONTH = re.compile(r"\s*(?:до|по)?\s*(\d{1,2})(?:[-‑]?(?:е|ое|го))?\s*(?:числа)?[ ?!.]*", re.I)
LEAD = re.compile(r"Для оформления размещения «(.+?)» с (\d{2}\.\d{2}\.\d{4}) по (\d{2}\.\d{2}\.\d{4})")
PROMPT = "На какие даты проверить"
BOTH_PROMPT = "Какое рекламное место и на какие даты проверить"
MAX_LISTED = 6
SALES_DATES = "На какие даты проверить это размещение?"
BOOKING_OFFER = "Если даты подходят, напишите «берём» для оформления размещения."
POLITE = re.compile(r"^\s*(?:а\s+)?(?:вы\s+)?(?:можете|сможете|можно)\s+подсказать[, ]+", re.I)
SCREEN_REF = re.compile(r"^(?:этот |тот же |выбранный )?экран$")


def place_words(text: str):
    text = re.sub(r"\bфуд[- ]?корт[ае]?\b", "фудкорт", text.casefold().replace("ё", "е"))
    text = re.sub(r"\bмедиа[- ]?куб", "медиакуб", text)
    text = re.sub(r"\b(?:видеоэкран|телевизор|экран)[ае]?\b", "экран", text)
    text = re.sub(r"\bатриум[ае]?\b", "атриум", text)
    text = re.sub(r"\bсветов\w*\s+короб\w*", "лайтбокс", text)
    text = re.sub(r"\bкороб\w*", "лайтбокс", text)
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


def named_places(text, places):
    said = stems(text)
    options = [p for p in fitting(text, places) if stems(p["venue"]) and not stems(p["venue"]) - said]
    return closest(options, text)


def remembered(conversation, places):
    """Места календаря по ТЦ, формату и зоне, которые клиент назвал раньше.
    None — клиент ТЦ не называл, пустой список — такого места в календаре нет."""
    if conversation is None or conversation.multiple_venues or conversation.placements:
        return None
    if not conversation.venue and not conversation.format:
        return None
    venue = stems(conversation.venue)
    detail = stems(" ".join((conversation.format, conversation.place)))

    def fits(place):
        own = stems(place["venue"])
        return (not venue or (own and not own - venue)) and not detail - stems(place["title"])
    return [p for p in places if fits(p)]


def closest(options, text, conversation=None):
    """Из нескольких мест одного ТЦ — то, в названии которого меньше слов, которых клиент не называл.
    «Экран у центрального входа» — экран, а не медиа-куб, который тоже стоит у центрального входа.
    Только когда клиент назвал хотя бы два различающих слова: на «экран свободен?» показываем список."""
    said = set(stems(ASK.sub(" ", text)))
    if conversation is not None and conversation.format:
        said |= set(stems(conversation.format))
    venues = {p["venue"] for p in options}
    if len(options) < 2 or len(venues) != 1 or len(said - set(stems(options[0]["venue"]))) < 2:
        return options

    def extra(place):
        return len(set(stems(place["title"])) - said - set(stems(place["venue"])) - set(stems(place["code"])))
    ranked = sorted(options, key=extra)
    return [ranked[0]] if extra(ranked[0]) < extra(ranked[1]) else options


def choose_place(options, window) -> Reply:
    listed = ""
    if 0 < len(options) <= MAX_LISTED:
        listed = " В календаре: " + "; ".join(map(label, options)) + "."
    if window:
        first, last, _ = window
        span = (f"на {first:%d.%m.%Y} — {last:%d.%m.%Y}" if first and last else
                f"с {first:%d.%m.%Y}" if first else f"до {last:%d.%m.%Y}")
        return Reply(ANSWER, f"{PLACE_PROMPT} {span}?{listed} "
                     "Напишите код места или название ТЦ и носителя.", 1, "calendar_place")
    return Reply(ANSWER, f"{BOTH_PROMPT}?{listed} Напишите код места или название ТЦ и носителя, "
                 "дату начала и окончания.", 1, "calendar_place")


BOOKING = re.compile(r"\b(?:забронируйте|забронировать|хочу\s+забронировать|(?:поставить|поставьте)\s+(?:предварительную\s+)?бронь(?:\s+на)?|бронь\s+на|можно(?:\s+ли)?(?:\s+взять)?)\b")
BOOKING_LABEL = "Открыть бронь в реестре"


async def manager_booking_url(services, question, answer=""):
    base = os.environ.get("PLACEMENT_REGISTRY_URL", "")
    if not base or not services.calendar_reader or len(question) > 400:
        return ""
    target = urlsplit(base)
    if target.scheme != "https" or not target.hostname or target.query or target.fragment or target.username:
        return ""
    text = question.casefold().replace("ё", "е")
    answer = answer or ""
    known = PREVIOUS.match(answer) if "Сверено с календарём " in answer else LEAD.match(answer)
    if not (known or ASK.search(text) or BOOKING.search(text)):
        return ""
    try:
        today = services.local_now().date()
        if known:
            title, first_text, last_text = known.groups()
            first, last = (datetime.strptime(v, "%d.%m.%Y").date() for v in (first_text, last_text))
        else:
            window = dates(text, today)
            if not window:
                return ""
            first, last, rest = window
        if not first or not last or first < today or first > last or (last-first).days > 365:
            return ""
        places = await asyncio.to_thread(services.calendar_reader.places)
        if known:
            place = next((p for p in places if p["title"] == title), None)
        else:
            subject = BOOKING.sub(" ", ASK.sub(" ", rest))
            place = resolve(subject, places)
            if not place and len(candidates := named_places(subject, places)) == 1:
                place = candidates[0]
        if place:
            return base + "?" + urlencode(dict(view="client", code=place["code"], start=first, end=last))
    except (ValueError, OverflowError, sqlite3.Error):
        pass
    return ""


def calendar_reply(registry: Placements | RegistryReader, question: str, history: list, now: datetime, assistant,
                   conversation=None) -> Reply | None:
    today = now.date()
    text = question.casefold().replace("ё", "е")
    previous = history[-1][1] if history and not (conversation and conversation.last_answer_hidden) else ""
    sales_prompt = previous.endswith(SALES_DATES)
    period_prompt = previous.startswith(PROMPT + " ")
    place_prompt = previous.startswith(PLACE_PROMPT + " ")
    edge_prompt = EDGE_PROMPT.fullmatch(previous)
    both_prompt = previous.startswith(BOTH_PROMPT + "?")
    known = PREVIOUS.match(previous) if "Сверено с календарём " in previous else LEAD.match(previous)
    # «На эти же даты» и «а сейчас?» могут ссылаться на ответ календаря пару реплик назад
    recent = next((a for _, a in reversed(history[-3:]) if "Сверено с календарём " in a), "") if history else ""
    recent_known = PREVIOUS.match(recent) if recent else None
    try:
        named_dates = dates(text, today)
    except (ValueError, OverflowError):
        named_dates = None
    rechecking = bool(RECHECK.search(text) and recent_known) or bool(re.search(r"\bпровер\w*", text) and named_dates)
    same_days = TAKE_DAYS.fullmatch(text.strip())
    accepted = accepts_offer(text)
    if same_days and known and BOOKING_OFFER in previous:
        _, first, last = known.groups()
        accepted = (first[3:] == last[3:] and int(first[:2]) == int(same_days[1])
                    and int(last[:2]) == int(same_days[2]))
    if accepted:
        if known and BOOKING_OFFER in previous:
            title, first, last = known.groups()
            return Reply(ANSWER, f"Для оформления размещения «{title}» с {first} по {last} подключится менеджер. "
                         "Бронь требует его подтверждения.", 1, "lead")
        return Reply(ANSWER, "Спасибо! Менеджер проверит доступность и свяжется с вами для оформления. "
                     "Для брони нужно его подтверждение.", 1, "lead")
    holiday = known and HOLIDAYS.fullmatch(text.strip())
    intent = ASK.search(text) or holiday
    simple_request = re.match(r"можно(?:\s+ли)?\s+", text.strip())
    if len(text) > 400 or not (intent or simple_request or sales_prompt or period_prompt or edge_prompt or place_prompt
                               or both_prompt or known or rechecking):
        return None
    if assistant.kb.matched_stop_topic(question):
        return None
    try:
        window = dates(text, today)
        recheck = RECHECK.search(text) if recent_known else None
        if recheck and not intent and re.search(r"\b(?:сколько|стоит|стоимость|цена|цену|цене)\b", text):
            return None
        if recheck and window is None:
            known_first, known_last = (datetime.strptime(v, "%d.%m.%Y").date() for v in recent_known.groups()[1:])
            window = Period(known_first, known_last, text)
            known = known or recent_known
        if edge_prompt and window is None and (edge_day := DAY_OF_MONTH.fullmatch(text)):
            # «до 20-го» после «До какого числа проверить … с 05.12.2026?» — месяц берём из даты начала
            bound = datetime.strptime(edge_prompt[3], "%d.%m.%Y").date()
            number = int(edge_day[1])
            month, year = (bound.month, bound.year) if number >= bound.day else (
                (bound.month % 12) + 1, bound.year + (bound.month == 12))
            point = date(year, month, number)
            window = Period(bound, point, "") if edge_prompt[1] == "До какого" else Period(point, bound, "")
        if window and re.search(r"\bпровер\w*", text):
            recheck = recheck or re.search(r"\bпровер\w*", text)
        intent = intent or recheck
        day = DAY_ONLY.fullmatch(text.strip())
        if simple_request and not intent and window:
            without_intro = re.sub(r"^\s*можно(?:\s+ли)?\s+", "", window[2], count=1)
            if resolve(without_intro, registry.places()):
                intent = simple_request
                window = Period(window.first, window.last, without_intro)
        if not intent and not (window or day or place_prompt or both_prompt):
            return None
        remaining = window[2] if window else text
        remaining = POLITE.sub("", remaining)
        if day or holiday:
            remaining = ""
        if not intent and not (place_prompt or both_prompt) and place_words(remaining) not in (Counter(), Counter({"а": 1})):
            return None
        places = registry.places()
        place = resolve(remaining, places)
        # Используем только последнее показанное клиенту место и исходный период.
        # Даты предложенного свободного окна в конце ответа не меняют контекст.
        subject = " ".join(place_words(ASK.sub(" ", remaining)).elements())
        only_dates = subject in ("", "он", "оно", "этот вариант")
        if recent_known and RECHECK.search(text) and set(subject.split()) <= SAME_MEDIUM:
            only_dates = True
        screen_ref = bool(SCREEN_REF.fullmatch(subject))
        asked = intent or both_prompt or sales_prompt
        options = remembered(conversation, places) if not place and (only_dates or screen_ref) and asked else None
        if not place and (only_dates or screen_ref):
            if known:
                place = next((p for p in places if p["title"] == known[1]), None)
                if intent and options is not None and place not in options:
                    place = None
            elif edge_prompt and window:
                place = next((p for p in places if label(p) == edge_prompt[2]), None)
                bound = datetime.strptime(edge_prompt[3], "%d.%m.%Y").date()
                if edge_prompt[1] == "До какого" and window.last and window.first in (None, window.last):
                    window = Period(bound, window.last, "")
                elif edge_prompt[1] == "С какого" and window.first and window.last in (None, window.first):
                    window = Period(window.first, bound, "")
            elif period_prompt:
                title = previous[len(PROMPT)+1:].partition("?")[0]
                place = next((p for p in places if p["title"] == title), None)
        if place and screen_ref and place["medium"] != "screen":
            place = None
        if not place and screen_ref:
            screens = [p for p in places if p["medium"] == "screen"]
            options = screens if options is None else [p for p in options if p["medium"] == "screen"]
        if not place and options and len(options) == 1:
            place = options[0]
        if asked and subject in ("другой экран", "следующий экран", "новый экран"):
            screens = [p for p in places if p["medium"] == "screen"]
            if conversation and conversation.venue and not conversation.multiple_venues:
                screens = [p for p in screens if not stems(p["venue"]) - stems(conversation.venue)]
            return choose_place(screens, window)
        if not place and asked and not screen_ref and not only_dates:
            # «Медиа-куб в ВЕЕР свободен?» — ТЦ назван, подходит одно место: оно и есть
            named = named_places(remaining, places)
            if len(named) == 1:
                place = named[0]
        if (not place and asked and not screen_ref and not only_dates and conversation and conversation.venue
                and not conversation.multiple_venues):
            # «А экран на фуд-корте?» — новое место, но всё ещё в выбранном ТЦ. Сравнение двух размещений
            # в одном ТЦ («а ещё одно место для ролика…») ТЦ не меняет.
            listed = fitting(remaining, places)
            local = closest([p for p in listed if not stems(p["venue"]) - stems(conversation.venue)], remaining, conversation)
            if len(local) == 1:
                place = local[0]
            elif 1 < len(local) <= MAX_LISTED:
                # «Экран у центрального входа» в ВЕЕР — и экран, и медиа-куб: показываем оба, а не зовём менеджера
                return choose_place(local, window)
        if day and known:
            first_day, end_day = (datetime.strptime(v, "%d.%m.%Y").date() for v in known.groups()[1:])
            if (first_day.year, first_day.month) == (end_day.year, end_day.month):
                date_only = first_day.replace(day=int(day[1]))
                window = Period(date_only, date_only, "")
        if place_prompt and place and window is None and not day:
            window = dates(previous[len(PLACE_PROMPT):].partition("?")[0], today)
        if not place:
            if window:
                first, last, _ = window
                if asked and ((first and first < today) or (last and last < today) or (first and last and first > last)):
                    raise ValueError("Неверные даты")
            if (only_dates or screen_ref) and asked and not day:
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
        if first is None:
            return Reply(ANSWER, f"С какого числа проверить {label(place)} до {last:%d.%m.%Y}?", 1, "missing_period_start")
        if last is None:
            return Reply(ANSWER, f"До какого числа проверить {label(place)} с {first:%d.%m.%Y}?", 1, "missing_period_end")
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
    if free:
        message += " " + BOOKING_OFFER
    if alternative:
        start, end = alternative
        dates_text = f"{start:%d.%m.%Y}" if start == end else f"{start:%d.%m.%Y} — {end:%d.%m.%Y}"
        message += f" Ближайшие свободные даты на тот же срок — {dates_text}. Бронь подтверждает менеджер."
    elif free == 0:
        message += " В сверенном периоде свободного окна на тот же срок пока нет."
    return Reply(ANSWER, f"{title}, {first:%d.%m.%Y} — {last:%d.%m.%Y}: {message} Сверено с календарём {now:%d.%m в %H:%M}.",
                 1, "placement_calendar", [f"Календарь мест · {code}"])
