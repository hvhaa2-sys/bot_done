"""Каталог рекламных мест с проверенными свободными днями."""
from __future__ import annotations

import calendar
from datetime import date
from html import escape
from itertools import groupby
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

from .placements import FORMATS, day_capacity, period_options_from
from .placements_dates import date_fields

MONTHS = ("январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
          "сентябрь", "октябрь", "ноябрь", "декабрь")
MONTH_IN = ("январе", "феврале", "марте", "апреле", "мае", "июне", "июле", "августе",
            "сентябре", "октябре", "ноябре", "декабре")
PHOTOS = {
    **{f"ДП-Ф{i}": f"depo-f{i}" for i in range(1, 5)},
    "ДП-Э1": "depo-d1", "ВР-Э2": "veer-v2", "ВР-Э5": "veer-v5",
    "БМ-Э1": "butovo-infodesk", "ГЛ-Э1": "globus-cube", "РП-Э2": "raduga-r2",
}


def photo_path(code):
    name = PHOTOS.get(code)
    return Path(__file__).with_name("placement_photos") / (name + ".jpg") if name else None


def href(**items):
    return escape("/placements?" + urlencode({k: v for k, v in items.items() if v}))


def catalog_filters(search):
    """Только параметры каталога. Адрес возврата всегда остаётся внутри реестра."""
    allowed = {"venue", "medium", "month", "start", "end", "free"}
    return {k: v for k, v in parse_qsl(search[:2048]) if k in allowed and v}


def month_windows(place, entries, first: date, today: date):
    last = calendar.monthrange(first.year, first.month)[1]
    if first.replace(day=last) < today:
        return "past", "Период прошёл", []
    start = max(first, today).day
    free, unknown = [], False
    for day in range(start, last + 1):
        stamp = first.replace(day=day).isoformat()
        capacity = day_capacity(place["checks"], stamp, today)
        if capacity is None:
            unknown = True
        elif sum(b["starts"] <= stamp <= b["ends"] for b in entries) < capacity:
            free.append(day)
    if not free:
        return ("unknown", "Нужна сверка", []) if unknown else ("busy", "Занято", [])
    windows = []
    for _, run in groupby(enumerate(free), key=lambda pair: pair[1] - pair[0]):
        days = [day for _, day in run]
        windows.append((first.replace(day=days[0]), first.replace(day=days[-1])))
    if len(free) == last:
        return "free", "Свободно", windows
    return "partial", "Есть свободные даты", windows


SHORT_MONTHS = ("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")


def reserve_link(code, a, b, search):
    return href(view="reserve", code=code, start=a.isoformat(), end=b.isoformat(), search=search) + "#booking"


def window_links(code, windows, search):
    links = []
    for a, b in windows:
        days = str(a.day) if a == b else f"{a.day}–{b.day}"
        label = f"{days} {SHORT_MONTHS[a.month-1]}"
        links.append(f'<a class="cat-window" href="{reserve_link(code, a, b, search)}" '
                     f'aria-label="Забронировать {label}, {escape(code)}">{label}</a>')
    shown = "".join(links[:3])
    if len(links) > 3:
        shown += (f'<details class="cat-overflow"><summary>Ещё периоды ({len(links)-3})</summary>'
                  f'<div class="cat-windows">{"".join(links[3:])}</div></details>')
    return f'<div class="cat-windows">{shown}</div>'


def month_picker(first, today, **filters):
    """Общий выбор периода для каталога и календаря конкретного носителя."""
    selected = first.isoformat()[:7]

    def arrow(offset, label, icon):
        year, index = divmod(first.year * 12 + first.month - 1 + offset, 12)
        if not 1 <= year <= 9999:
            return '<span class="mp-arrow" aria-hidden="true"></span>'
        url = href(**filters, month=f"{year:04}-{index + 1:02}")
        return f'<a class="mp-arrow" href="{url}" aria-label="{label}">{icon}</a>'

    fields = "".join(f'<input type="hidden" name="{key}" value="{escape(str(value))}">'
                     for key, value in filters.items() if value)
    months = "".join(
        f'<button type="submit" name="pick" value="{n}"'
        + (' aria-current="date"' if n == first.month else '') + f'>{name.capitalize()}</button>'
        for n, name in enumerate(MONTHS, 1))
    return f"""<div class="mp-bar" role="group" aria-label="Выбор месяца">
        {arrow(-1, "Предыдущий месяц", "‹")}
        <details class="mp-picker"><summary title="Выбрать месяц">{MONTHS[first.month-1].capitalize()} {first.year}</summary>
        <form action="/placements" method="get" class="mp-panel" data-selected="{selected}">{fields}
        <div class="mp-year"><button type="button" data-step="-1" aria-label="Предыдущий год">‹</button>
        <input type="number" name="year" aria-label="Год" min="1" max="9999" inputmode="numeric"
            value="{first.year}" required>
        <button type="button" data-step="1" aria-label="Следующий год">›</button></div>
        <div class="mp-months">{months}</div>
        <a class="mp-today" href="{href(**filters, month=today.isoformat()[:7])}">Текущий месяц</a>
        </form></details>{arrow(1, "Следующий месяц", "›")}</div>""" + MONTH_SCRIPT


MONTH_SCRIPT = """<script>
(() => {
  const picker = document.currentScript.previousElementSibling.querySelector('details');
  const form = picker.querySelector('form');
  const year = form.elements.year;
  const [selectedYear, selectedMonth] = form.dataset.selected.split('-').map(Number);
  function markSelection() {
    for (const button of form.querySelectorAll('[name=pick]')) {
      if (year.valueAsNumber === selectedYear && Number(button.value) === selectedMonth)
        button.setAttribute('aria-current', 'date');
      else button.removeAttribute('aria-current');
    }
  }
  year.addEventListener('input', markSelection);
  form.querySelectorAll('[data-step]').forEach(button => button.addEventListener('click', () => {
    year.stepUp(Number(button.dataset.step));
    markSelection();
  }));
  picker.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      picker.open = false;
      picker.querySelector('summary').focus();
    }
  });
  document.addEventListener('click', event => {
    if (picker.open && !picker.contains(event.target)) picker.open = false;
  });
})();
</script>"""


CATALOG_STYLE = """
.reg-editor{max-width:1100px}
.reg-editor :is(a,button,input,select,summary):focus-visible{outline:2px solid currentColor;outline-offset:3px}
.reg-editor h1{overflow-wrap:anywhere}.reg-editor .reg-record{overflow-wrap:anywhere}
.reg-editor .reg-form label{margin:0}.reg-editor .reg-form,.reg-editor .reg-form label{min-width:0}
@media(min-width:661px){
.reg-editor .reg-filters{grid-template-columns:repeat(2,minmax(0,1fr))}.reg-editor .cat-table th:nth-child(3){width:130px}
.reg-editor .reg-dates{gap:18px}.reg-editor .reg-dates label{min-width:170px}
}
.mp-bar{position:relative;display:flex;align-items:center;gap:4px;margin:12px 0}
.mp-bar .mp-arrow,.mp-picker>summary,.mp-panel button,.mp-panel input,.mp-panel .mp-today{
  display:inline-flex;align-items:center;justify-content:center;box-sizing:border-box;min-height:44px;margin:0;
  border:0;border-radius:5px;background:transparent;color:var(--text);font:inherit;text-decoration:none;cursor:pointer}
.mp-bar .mp-arrow,.mp-year button{min-width:44px;padding:0;font:500 24px/1 system-ui}
.mp-picker>summary{gap:10px;padding:0 8px;list-style:none;font-size:20px;font-weight:650}
.mp-picker>summary::-webkit-details-marker{display:none}
.mp-picker>summary::after{content:"";width:6px;height:6px;border-right:2px solid;border-bottom:2px solid;transform:rotate(45deg) translateY(-2px)}
.mp-picker[open]>summary::after{transform:rotate(225deg)}
.mp-panel{position:absolute;z-index:5;top:100%;left:0;width:min(100%,320px);margin:0;padding:8px;
  border:1px solid var(--line-strong);border-radius:8px;background:var(--card);box-shadow:0 6px 20px #0002}
.mp-year{display:grid;grid-template-columns:44px minmax(0,1fr) 44px;gap:4px;align-items:center}
.mp-panel input{width:100%;min-width:0;text-align:center;font-size:18px;font-weight:650;appearance:textfield;cursor:text}
.mp-panel input::-webkit-inner-spin-button,.mp-panel input::-webkit-outer-spin-button{-webkit-appearance:none}
.mp-months{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:2px;padding-block:6px;border-block:1px solid var(--line)}
.mp-months button{width:100%;padding:3px;font-size:15px}
.mp-panel .mp-today{padding:0 8px;font-size:14px;text-decoration:underline}
.mp-bar :is(a,summary,button):hover{background:var(--bg)}
.mp-months button[aria-current=date]{background:var(--text);color:var(--card);font-weight:650}
@media(min-width:960px){.reg-editor .reg-filters{grid-template-columns:1fr 1.1fr 1.35fr}}
@media(forced-colors:active){.cat-state::before{border:1px solid CanvasText}.reg-editor :focus-visible{outline-color:Highlight}}

.reg-tabs{display:flex;flex-direction:row;width:100%;padding:0;gap:24px;border-bottom:1px solid var(--line);margin:0 0 22px}
.reg-tabs a{display:inline-block;text-decoration:none;padding:8px 0;color:var(--muted)}
.reg-tabs a:hover{color:var(--text);background:transparent}.reg-tabs a[aria-current=page]{color:var(--text);font-weight:650;border-bottom:2px solid currentColor}
.cat-tools{display:flex;align-items:end;gap:12px;flex-wrap:wrap;margin-bottom:18px}
.cat-tools label{display:grid;gap:4px;margin:0;font-size:13px;color:var(--muted)}
.cat-tools select,.cat-tools input{border:1px solid var(--line-strong);background:var(--card);color:var(--text);padding:7px 9px;border-radius:5px;font:inherit}
.cat-tools button{margin:0}.cat-choice{display:flex;gap:6px;flex-wrap:wrap;margin:12px 0 16px}
.cat-choice a{display:inline-block;padding:5px 10px;border-radius:5px;border:1px solid var(--line);color:var(--text);text-decoration:none}
.cat-choice a[aria-current=true]{background:var(--text);color:var(--card);border-color:var(--text)}
.cat-table{width:100%;border-collapse:collapse;background:var(--card)}
.cat-table th,.cat-table td{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:middle}
.cat-table th{color:var(--muted);font-size:13px;font-weight:500}.cat-table td strong{display:block}
.cat-table small{display:block;color:var(--muted);margin-top:3px}
.cat-table img{width:102px;height:66px;border-radius:4px;display:block;object-fit:cover}
.cat-table a:has(img){display:inline-block;vertical-align:middle}
.cat-state{display:inline-flex;gap:6px;align-items:baseline;font-weight:600}
.cat-state::before{content:'';width:8px;height:8px;border-radius:50%;background:#8c9394;flex:none}
.cat-state.free::before,.cat-state.partial::before{background:#218256}.cat-state.busy::before{background:#ac553c}
.cat-link{display:inline-block;margin-top:4px}.cat-table caption{text-align:left}
@media(max-width:660px){
.reg-editor{padding:18px 12px 40px}.reg-editor .reg-head{align-items:start;gap:3px;margin-bottom:8px}
.reg-editor .reg-head p{font-size:13px}.reg-editor :is(select,input:not([type=hidden]),button){min-height:44px;font-size:16px}
.reg-editor :is(.reg-tabs a,.cat-choice a,.cat-link){display:inline-flex;align-items:center;min-height:44px}
.reg-editor summary{line-height:1.4;min-height:44px;padding-block:10px}.reg-editor .reg-tabs{margin-bottom:14px}
.reg-editor .reg-filters,.reg-editor .reg-dates{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.reg-editor .reg-filters label,.reg-editor .reg-dates label{margin:0;align-self:end}
.reg-editor .reg-dates input{min-width:0;width:100%}.reg-editor .reg-grid span{padding:4px 2px}
.cat-tools{display:grid;grid-template-columns:1fr 1fr;gap:9px}.cat-tools label{min-width:0}.cat-tools select,.cat-tools input{width:100%;min-width:0}
.cat-table,.cat-table tbody{display:block}.cat-table thead{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
.cat-table tr{padding:12px 0;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.35fr);align-items:center;gap:3px 12px;border-top:1px solid var(--line)}
.cat-table td{padding:0;border:0}.cat-table td:first-child,.cat-table td:nth-child(2){grid-column:1/-1}
.cat-table td:first-child{color:var(--muted);font-size:13px}.cat-table td:nth-child(2){margin-bottom:4px}
.cat-table td:nth-child(2) small{display:inline;margin-left:8px}.cat-table td:nth-child(2) strong{display:inline}
.cat-table,.cat-table tr{background:transparent}.cat-table img{width:100%;max-width:124px;height:75px}.cat-table a:has(img){width:100%}
}
@media(max-width:660px){.reg-editor select{height:44px}}
@media(max-width:520px){
.cat-tools,.reg-editor .reg-filters{grid-template-columns:minmax(0,1fr)}
.cat-tools label{grid-template-columns:105px minmax(0,1fr);align-items:center}
}
@media(max-width:359px){.cat-tools label{grid-template-columns:minmax(0,1fr)}}
@media(max-width:360px){.reg-editor .reg-dates{grid-template-columns:minmax(0,1fr)}}
"""


def catalog(places, bookings, first, today, venue, medium, free_only, options, *, start="", end="", selected=None, error=""):
    month = first.isoformat()[:7]
    venues = sorted({p["venue"] or "Без ТЦ" for p in places})
    filters = {"month": month, "venue": venue, "medium": medium}
    period_filters = {**filters, "start": start, "end": end}
    search = urlencode({k: v for k, v in {**period_filters, "free": int(free_only)}.items() if v})
    rows = []
    matched = unchecked = available = 0
    nearest = check_url = None
    for p in places:
        name = p["venue"] or "Без ТЦ"
        if (venue and venue != name) or (medium and medium != p["medium"]):
            continue
        matched += 1
        code = p["code"]
        detail = href(view="booking", code=code, month=month, search=search)
        windows = []
        dates = ""
        if selected:
            slots, alternative = period_options_from(p["checks"], bookings.get(code, ()), *selected, today)
            if slots is None:
                state, label = "unknown", "Нужна сверка"
            elif slots == 0:
                state, label = "busy", "Занято"
            else:
                state, label = "free", (f"Мест для роликов на весь период: {slots}" if p["medium"] == "screen" else "Свободно")
            detail = href(view="booking", code=code, month=month, start=start, end=end, search=search)
            action = "Сверить даты" if slots is None else "Открыть календарь"
            if slots is None:
                detail += "#capacity"
            if alternative or slots:
                a, b = alternative or selected
                detail = reserve_link(code, a, b, search)
                action = "Забронировать"
                if alternative:
                    action = f"Выбрать {a:%d.%m.%Y} — {b:%d.%m.%Y}"
                    dates = "Ближайшее свободное окно"
                    if nearest is None or a < nearest[0]:
                        nearest = (a, b, detail, p["title"])
            elif slots == 0:
                dates = "Проверенных дат на такой же срок пока нет"
        else:
            state, label, windows = month_windows(p, bookings.get(code, ()), first, today)
            action = "Открыть календарь"
        if state == "unknown":
            unchecked += 1
            check_url = href(view="booking", code=code, month=month, start=start, end=end, search=search) + "#capacity"
        bookable = state in ("free", "partial")
        available += int(bookable)
        if free_only and not bookable:
            continue
        title = p["title"].removeprefix(name + " · ")
        photo = '<small>Нет фото</small>'
        if code in PHOTOS:
            link = href(photo=code)
            photo = (f'<a href="{link}" target="_blank" rel="noopener"><img loading="lazy" width="102" height="66" '
                     f'src="{link}" alt="Фото: {escape(p["title"])}"></a>')
        controls = (window_links(code, windows, search) if windows else
                    f'<a class="cat-link" href="{detail}">{action}</a>')
        note = f"<small>{dates}</small>" if dates else ""
        calendar_url = href(view="booking", code=code, month=month, search=search)
        rows.append((not bookable, f"""<tr><td>{escape(name)}</td><td><strong><a class="place-title" href="{calendar_url}">{escape(title)}</a></strong><small>{escape(code)}</small></td>
            <td>{photo}</td><td><span class="cat-state {state}">{label}</span>{note}{controls}</td></tr>"""))
    free_label = "Свободные на весь период" if selected else f"Свободные в {MONTH_IN[first.month-1]}"
    reset = f'<a class="cat-link" href="{href(**filters)}">Сбросить даты</a>' if start or end else ""
    period_title = f'<p class="range-caption"><strong>С {selected[0]:%d.%m.%Y} по {selected[1]:%d.%m.%Y}</strong></p>' if selected else ""
    table = ('<table class="cat-table"><thead><tr><th scope="col">Торговый центр</th><th scope="col">Наименование рекламы</th>'
             '<th scope="col">Фото места</th><th scope="col">Доступность</th></tr></thead><tbody>' + "".join(row for _, row in sorted(rows, key=lambda item: item[0])) + "</tbody></table>"
             if rows else "<p>Для выбранных условий мест нет.</p>")
    if free_only and matched and not rows and (selected or first.replace(day=calendar.monthrange(first.year, first.month)[1]) >= today):
        if unchecked:
            title = "Даты требуют сверки" if unchecked == matched else "Свободных мест пока не подтверждено"
            note = f"<p>Требуют сверки: {unchecked} из {matched}.</p>"
        else:
            title = "Нет места на весь период" if selected else "В этом месяце свободных дат нет"
            note = ""
        next_action = ""
        if nearest:
            a, b, url, place_title = nearest
            next_action = (f'<p>Ближайшее свободное окно · {escape(place_title)}<br>'
                           f'<a class="cat-link" href="{url}">Выбрать {a:%d.%m.%Y} — {b:%d.%m.%Y}</a></p>')
        more = (f'<a class="cat-link" href="{check_url}">Сверить даты места</a>' if matched == unchecked == 1
                else f'<a class="cat-link" href="{href(**period_filters)}">Показать все подходящие места</a>')
        table = f'<section class="cat-empty"><h2>{title}</h2>{note}{next_action}{more}</section>'
    if error:
        table = f'<p role="alert" class="reg-message">{escape(error)}</p>'
    return f"""<form class="cat-tools" action="/placements" method="get">
        <details class="cat-refine"><summary>{escape(venue or "Все ТЦ")} · {escape(FORMATS.get(medium, "Все форматы"))}</summary><div>
        <label>Торговый центр<select name="venue" onchange="this.form.requestSubmit()">{options([("", "Все ТЦ"), *((v,v) for v in venues)], venue)}</select></label>
        <label>Формат рекламы<select name="medium" onchange="this.form.requestSubmit()">{options([("", "Все форматы"), *FORMATS.items()], medium)}</select></label></div></details>
        <input type="hidden" name="month" value="{month}">
        {'<input type="hidden" name="free" value="1">' if free_only else ''}
        {date_fields(start, end, minimum=today)}
        <button class="range-submit">Подобрать по датам</button>{reset}</form>
        {'' if start or end else month_picker(first, today, venue=venue, medium=medium, free=int(free_only))}
        {period_title}<div class="cat-choice"><a href="{href(**period_filters)}" aria-current="{str(not free_only).lower()}">Все места <span class="cat-total">{matched}</span></a>
        <a href="{href(**period_filters, free=1)}" aria-current="{str(free_only).lower()}">{free_label} <span class="cat-total">{available}</span></a></div>{table}"""
