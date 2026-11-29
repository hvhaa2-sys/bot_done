"""Общий календарь менеджеров и публичный учебный стенд."""
from __future__ import annotations

import calendar
import secrets
from datetime import date, timedelta
from html import escape as e
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from . import placement_materials, placement_review, placements_dates, placements_report
from .placements import FORMATS, FRESH_DAYS, STATES, RevisionConflict, UnverifiedMove, UnverifiedSale, day_capacity, period, sale_details
from .placements_catalog import CATALOG_STYLE, catalog, catalog_filters, href, month_picker, photo_path

from .placements_dates import date_fields

ROOT = "/placements"
COOKIE = "placement_key"
GUEST = "guest"
WRITES = {ROOT + path for path in ("/save", "/verify", "/logout", "/preview", "/review")}

STYLE = """
@view-transition {navigation:none}
.reg-surface .review-filters {align-items:end}
.reg-surface .reg-form .review-check {display:flex;align-items:center;gap:10px}
.reg-surface .reg-form .review-check input {width:20px;height:20px;min-height:20px;flex:none}
.reg-surface .review-skip {margin-top:12px}
.reg-form input[type=date],.reg-head input[type=month] {font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:4px;padding:8px}
.reg-head,.reg-legend,.reg-dates,.reg-grid {display:flex;gap:12px;align-items:end;flex-wrap:wrap}
.reg-head {justify-content:space-between;margin-bottom:20px}
.reg-head h1,.reg-head p {margin:0}
.reg-form label,.reg-head label {display:grid;gap:4px;font-size:14px}
.reg-form {display:grid;gap:12px}.reg-form input,.reg-form select {max-width:100%}
.reg-grid {display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:3px;margin:12px 0}
.reg-grid span {padding:5px 8px;background:#f0f1ee;min-height:32px;color:#28322d}
.reg-grid .free,.reg-legend .free {background:#d6eadd;color:#16472c}
.reg-grid .hold,.reg-legend .hold {background:#faeac2;color:#674813}
.reg-grid .booked,.reg-legend .booked {background:#e5d9e4;color:#553954}
.reg-grid b {font-size:12px;color:var(--muted);font-weight:500}.reg-grid i {visibility:hidden}
.reg-legend {font-size:13px;gap:6px}.reg-legend span {padding:3px 7px;background:#f0f1ee;color:#28322d;border-radius:3px}
.reg-record {display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;border-top:1px solid var(--line);padding:8px 0}
.reg-record small {color:var(--muted)}.reg-editor {max-width:850px;margin:auto;padding:24px 16px}
.reg-message {border-left:3px solid var(--accent);padding:6px 12px;margin:10px 0}.reg-head button{margin:0}
.reg-filters {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(180px,100%),1fr));gap:10px;margin-bottom:14px}
.reg-filters label {display:grid;gap:4px;min-width:0;font-size:14px}.reg-filters select,.reg-filters input{width:100%;min-width:0}
.reg-grid .partial,.reg-legend .partial {background:#faeac2;color:#674813}.reg-grid small {display:block;font-size:12px}
.reg-grid small {overflow-wrap:anywhere}.reg-grid span {min-width:0}
@media(max-width:520px){.reg-grid span{padding:4px}.reg-filters{grid-template-columns:minmax(0,1fr)}}
""" + CATALOG_STYLE + placements_report.STYLE + placements_dates.STYLE + (Path(__file__).with_name("static") / "placement-registry.css").read_text(encoding="utf-8")


def back(code="", month="", **filters):
    query = urlencode({k: v for k, v in {"code": code, "month": month, **filters}.items() if v})
    return RedirectResponse(ROOT + ("?" + query if query else ""), status_code=303)


def month_start(raw: str, today: date):
    try:
        return date.fromisoformat(raw + "-01")
    except ValueError:
        return today.replace(day=1)


def draw_month(first, place, entries, today):
    screen = place["medium"] == "screen"
    cells = [f"<b>{day}</b>" for day in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")]
    cells.extend(["<i></i>"] * first.weekday())
    active = [r for r in entries if r["kind"] != "cancelled"]
    for n in range(1, calendar.monthrange(first.year, first.month)[1] + 1):
        day = first.replace(day=n).isoformat()
        bookings = [r for r in active if r["starts"] <= day <= r["ends"]]
        capacity = day_capacity(place["checks"], day, today)
        verified = capacity is not None
        count = ""
        if screen:
            state, label = "", "Нет данных о свободных местах"
            if verified:
                free = max(0, capacity - len(bookings))
                state = ("partial" if bookings else "free") if free else "booked"
                label = f"Свободных мест для роликов: {free} из {capacity}"
                count = f"<small>{free}/{capacity}</small>"
        else:
            state = bookings[0]["kind"] if bookings else ("free" if verified else "")
            label = {"": "Нет сверки", "free": "Свободно", **STATES}[state]
        cells.append(f'<span class="{state}" aria-label="{day}, {label}" title="{label}">{n}{count}</span>')
    legend = (("", "Нет данных"), ("free", "Все свободны"), ("partial", "Есть места"), ("booked", "Всё занято")) if screen else (
        ("", "Нет сверки"), ("free", "Свободно"), ("hold", "Бронь"), ("booked", "Размещение"))
    return '<div class="reg-grid">' + "".join(cells) + '</div><div class="reg-legend">' + "".join(
        f'<span class="{key}">{label}</span>' for key, label in legend) + '</div>'


def hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{e(str(value))}">'


def options(items, selected):
    return "".join(f'<option value="{e(value)}" {"selected" if value == selected else ""}>{e(label)}</option>'
                   for value, label in items)


def csv_download(rows, filename, venue=""):
    localized = quote(f"{filename}{' — ' + venue[:80] if venue else ''}.csv", safe="")
    return Response(placements_report.csv_bytes(rows), media_type="text/csv; charset=utf-8",
                    headers={"Cache-Control": "private, no-store", "Content-Disposition":
                             f"""attachment; filename="{filename}.csv"; filename*=UTF-8''{localized}"""})


def booking_receipt(entry, place):
    a, b = (date.fromisoformat(entry[k]) for k in ("starts", "ends"))
    source = " · С бумажного листка" if entry["source"] == "paper" else ""
    return (f'<section class="reg-receipt" role="status"><strong>Запись сохранена</strong>'
            f'<p>{e(place["title"])}</p><p>{e(entry["reference"])} · {e(place["code"])} · {a:%d.%m.%Y} — {b:%d.%m.%Y}</p>'
            f'{STATES[entry["kind"]]}{source}</section>')


def edit_fields(entry, reporting):
    fields = {k: entry[k] for k in ("reference", "starts", "ends", "kind")}
    if reporting:
        fields.update(seller=entry["seller"] or "", price=placements_report.rubles(entry["sale_kopecks"]))
    return fields


def review_edits(entry, draft, initial, reporting):
    """Переносим введённые изменения поверх текущих данных только для явного повторного сохранения."""
    current = edit_fields(entry, reporting)
    values = dict(current, revision=entry["revision"])
    for group in (("reference",), ("starts", "ends"), ("kind",), ("seller",), ("price",)):
        if not all(k in current and k in draft for k in group):
            continue
        if all(k in initial for k in group):
            changed = any(draft[k] != initial[k] for k in group)
        else:
            # У уже открытых форм прежнего выпуска нет исходных значений.
            changed = group == ("price",)
        if changed:
            values.update({k: draft[k] for k in group})
    a, b = (placements_report.date_ru(entry[k]) for k in ("starts", "ends"))
    details = f'{e(entry["reference"])} · {a} — {b} · {STATES[entry["kind"]]}'
    if reporting:
        price = placements_report.rubles(entry["sale_kopecks"], display=True)
        details += f' · Продавец: {e(entry["seller"] or "не указан")} · Цена: {price}'
    note = f'<aside class="reg-message"><strong>В реестре сейчас</strong><p>{details}</p>Проверьте форму ниже.</aside>'
    return values, note


def booking_location(places, code):
    by_venue = {}
    for place in places:
        by_venue.setdefault(place["venue"] or "Без ТЦ", []).append((place["code"], place["title"]))
    groups = "".join(f'<optgroup label="{e(venue)}">{options(items, code)}</optgroup>'
                     for venue, items in by_venue.items())
    return (f'<fieldset class="booking-location"><legend>Где бронируем</legend><div>'
            '<label hidden>Торговый центр<select data-booking-venue></select></label>'
            f'<label>Баннер или экран<select name="code" required>{groups}</select></label></div></fieldset>'
            + """<script>(() => {
              const field = document.currentScript.previousElementSibling;
              const venue = field.querySelector('[data-booking-venue]');
              const place = field.querySelector('select[name=code]');
              const groups = Array.from(place.querySelectorAll('optgroup'));
              const initial = place.selectedOptions[0];
              for (const group of groups) venue.add(new Option(group.label, group.label));
              venue.value = initial.parentElement.label;
              function showPlaces(selected) {
                const group = groups[venue.selectedIndex];
                const prompt = new Option('Выберите баннер или экран', '');
                prompt.disabled = true;
                const prefix = group.label + ' · ';
                const choices = Array.from(group.children, option => {
                  const title = option.textContent;
                  return new Option(title.startsWith(prefix) ? title.slice(prefix.length) : title, option.value);
                });
                place.replaceChildren(prompt, ...choices);
                place.value = selected;
              }
              showPlaces(initial.value);
              venue.addEventListener('change', () => showPlaces(''));
              venue.parentElement.hidden = false;
            })()</script>""")


def booking_form(place, search, values, *, reporting, places=(), edit=0, checked=False, quick=False, initial=None, reviewing=False,
                 confirming_hold=False):
    code = place["code"]
    location = hidden("code", code)
    if edit:
        location += f'<p class="booking-fixed-place"><strong>Рекламное место</strong><br>{e(place["title"])} · {e(code)}</p>'
    elif places:
        location = booking_location(places, code)
    request_key = values.get("request_key") or secrets.token_urlsafe(24)
    selected_kind = values.get("kind", "hold")
    choice = "".join(f'<option value="{key}" {"selected" if key == selected_kind else ""}>{name}</option>'
                     for key, name in STATES.items() if edit or key != "cancelled")
    financial = ""
    if reporting:
        seller = e(values.get("seller") or "")
        price = e(values["price"]) if "price" in values else placements_report.rubles(values.get("sale_kopecks"))
        financial = (f'<label>Менеджер продажи<input name="seller" maxlength="64" value="{seller}"></label>'
                     f'<label>Стоимость продажи за весь период, ₽<input name="price" inputmode="decimal" '
                     f'maxlength="32" placeholder="25 000,50" value="{price}"></label>')
    if quick and financial:
        financial = f'<details class="reserve-sale"><summary>Данные продажи</summary>{financial}</details>'
    paper = ""
    if (not edit and quick != "client") or confirming_hold:
        paper = (f'<label class="paper-transfer{" on-confirmation" if edit else ""}">'
                 f'<input type="checkbox" name="transfer" value="1"{" checked" if values.get("transfer") else ""}>'
                 'Переношу запись с бумажного листка</label>')
    original = "".join(hidden("initial_" + k, v) for k, v in (initial or {}).items())
    button = "Подтвердить изменения" if reviewing else "Сохранить бронь" if quick else "Сохранить"
    return f'''<form class="reg-form" method="post" action="{ROOT}/save">{original}{location}{hidden("search", search) if search else ""}{hidden("view", "client" if quick == "client" else "reserve") if quick else ""}
                {hidden('request_key', request_key) if not edit else ''}{hidden("from_picker", 1) if checked or quick or values.get("from_picker") else ""}{hidden('entry_id', edit)}{hidden('revision', values.get('revision', 0))}
                <label>Кампания<input required maxlength="100" name="reference" value="{e(values.get('reference', ''))}"></label>
                {date_fields(values.get('starts', ''), values.get('ends', ''))}
                <label>Статус<select name="kind">{choice}</select></label>{financial}{paper}<div><button>{button}</button></div></form>'''


def install(app, services, admin_page, stylesheet):
    registry = services.placements

    demo = services.settings.placements_public_demo
    if demo and (services.settings.llm_provider != "mock" or services.settings.telegram_bot_token
                 or services.settings.max_bot_token):
        raise ValueError("Открытый учебный календарь требует mock и отключённых каналов.")

    def editor(key):
        return "Гость" if demo and key == GUEST else registry.editor(key)

    def is_admin(req):
        if COOKIE in req.cookies:
            return False  # После личного входа реестр использует выбранный профиль.
        token = req.cookies.get("admin_token", "")
        return bool(token) and secrets.compare_digest(token.encode(), services.settings.admin_token.encode())

    def access(req):
        admin = is_admin(req)
        key = req.cookies.get(COOKIE, "")
        person = registry.identity(key) if key and key != GUEST else None
        guest = demo and key == GUEST and not admin
        actor = "Гость" if guest else person["name"] if person else None
        return admin, admin or bool(person and person["role"] == "admin"), "Администратор" if admin else actor, guest

    def sheet(body, status=200):
        return HTMLResponse(f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport"
            content="width=device-width,initial-scale=1"><title>Календарь мест</title><style>{stylesheet}{STYLE}</style>
            <main class="reg-editor reg-surface">{body}</main></html>''', status_code=status, headers={"Cache-Control": "no-store"})

    def login_form(error="", *, status=None, admin_only=False, **destination):
        fields = "".join(hidden(k, v) for k, v in destination.items() if v)
        action = ROOT + "/login"
        if (demo and destination.get("view") != "mine") or admin_only:
            guest = ""
            if demo:
                # С гостевым входом из отчёта открываем каталог того же месяца.
                guest_fields = hidden("month", destination.get("month", "")) if admin_only else fields
                guest = f'<form method="post" action="{action}">{guest_fields}{hidden("mode", "guest")}<button>Войти как гость</button></form>'
            return sheet(f'''<section class="reg-access"><h1>Реестр рекламных мест</h1>{guest}
                <details {"open" if error or admin_only else ""}><summary>Войти как администратор</summary>
                <form class="reg-form" method="post" action="{action}">{fields}{hidden("mode","admin")}
                <label>Личный код администратора<input type="password" name="key" autocomplete="current-password" required></label>
                <div><button>Войти</button></div></form></details><p role="status">{e(error)}</p></section>''',
                status if status is not None else (200 if demo else 401))
        return sheet(f'''<h1>Календарь мест</h1><form class="reg-form" method="post" action="{action}">
            {fields}<label>Личный код менеджера<input type="password" autocomplete="current-password" name="key" required>
            </label><div><button>Войти</button></div>{e(error)}</form>''', status or 401)

    def render(admin, body, status=200):
        if not admin:
            return sheet(body, status)
        response = admin_page("Календарь мест", f'<style>{STYLE}</style><div class="reg-surface">{body}</div>', ROOT)
        response.status_code = status
        response.headers["Cache-Control"] = "no-store"
        return response

    def show(req, code="", month="", edit=0, message="", status=200, access_key="", preview=None, venue="", medium=None,
             view="", free=False, basis="start", metric="", download="", draft=None, start="", end="", group="mall", member="", search="", saved=0, conflict=False, needs_check=False, initial=None):
        admin, reporting, actor, guest = access(req)
        origin = catalog_filters(search)
        search = urlencode(origin)
        personal = view == "mine"
        is_report = view in ("report", "mine")
        basis = "confirmed" if basis == "confirmed" else "start"
        if personal and reporting:
            return back(month=month, view="report")
        if personal and (not actor or guest):
            return login_form("Для личной статистики войдите с кодом менеджера.", status=403 if guest else 401,
                              view="mine", month=month, download=download)
        if not actor or (view == "report" and not reporting):
            denied = is_report and bool(actor)
            return login_form("Отчёт доступен администратору." if denied else "", admin_only=is_report,
                              status=(403 if denied else 401) if is_report else None, code=code, month=month, search=search,
                              venue=venue, medium=medium, view=view, free="1" if free else "", basis=basis if is_report else "",
                              metric=metric if is_report else "", download=download if is_report else "", start=start, end=end, group=group if is_report else "", member=member if is_report else "")
        materials = services.settings.db_path.parent / "placement_materials"
        if view == "review":
            if guest or demo:
                return Response(status_code=403)
            today = services.local_now().date()
            first = month_start(month, today + timedelta(days=7))
            source = placement_review.inventory(materials)
            return render(admin, placement_review.page(registry, source, first, today, venue, code, message, draft), status)
        if view == "materials":
            if guest or demo:
                return Response(status_code=403)
            files = placement_materials.file_list(materials, reporting)
            if "file" in req.query_params:
                return placement_materials.download(materials, req.query_params["file"], files)
            return render(admin, placement_materials.library(files))
        overview = view not in ("booking", "reserve", "client") and not code
        today = services.local_now().date()
        # В последнюю неделю месяца первым открываем план на следующий месяц.
        default = today + timedelta(days=7) if overview and not is_report else today
        selected, date_error = None, ""
        if not is_report and (start or end):
            try:
                selected = period(start, end)
                if selected[0] < today:
                    raise ValueError("Для подбора выберите сегодняшние или будущие даты.")
                start, end = (d.isoformat() for d in selected)
                month = start[:7]
            except ValueError as exc:
                selected, date_error = None, str(exc)
        first = month_start(month, default)
        month = first.isoformat()[:7]
        if personal:
            if download not in ("", "csv"):
                return Response("Неизвестный формат отчёта.", status_code=400)
            rows = registry.sales_lines(first, False, "", "all", owner=actor)
            if download:
                return csv_download(rows, f"my-sales-{month}")
        elif is_report and (metric or download):
            if (metric and metric not in placements_report.METRICS) or download not in ("", "csv"):
                return Response("Неизвестный вариант отчёта.", status_code=400)
            rows = registry.sales_lines(first, basis == "confirmed", venue, "sold" if metric == "deals" else metric or "all")
            if metric == "deals" and member and download:
                rows = placements_report.group_rows(rows, group, member)
            if download:
                filename = f"sales-{month}-{basis}-{metric or 'all'}"
                return csv_download(rows, filename, venue)
        title = {"mine": "Моя статистика", "report": "Отчёт по продажам"}.get(view, "Реестр рекламных мест" if overview else "Бронирование")
        body = f'<div class="reg-head"><h1>{title}</h1>'
        if not admin:
            label = "Администратор" if reporting else actor
            body += f'<div class="reg-account"><span>{e(label)}</span><form method="post" action="{ROOT}/logout"><button class="light">Выйти</button></form></div>'
        if demo:
            body += '<p class="muted">Учебный календарь · брони видны всем по ссылке</p>'
        body += "</div>"
        if not demo and (materials / "index.json").is_file():
            body += '<p><a href="/placements?view=materials">Материалы по рекламе</a></p>'
            if view in ("booking", "reserve") or code:
                body += placement_materials.source_note(materials, code)
        if date_error and not overview:
            message = date_error
        if message:
            body += f'<p role="status" class="reg-message">{e(message)}</p>'
        if needs_check and draft and draft["ends"] >= today.isoformat():
            url = href(view="booking", code=code, start=max(today.isoformat(), draft["starts"]), end=draft["ends"], search=search)
            body += (f'<p><a class="cat-link" href="{url}#capacity" target="_blank" rel="noopener">'
                     'Сверить новые даты в отдельной вкладке</a></p>')
        if access_key:
            body += f'<p>Личный код для входа в календарь <code>{e(access_key)}</code></p>'
        if not is_report:
            places, bookings = registry.month_inventory(first, search_start=selected[0] if selected else None) if overview else (registry.places(), {})
            target = next((p for p in places if p["code"] == code), None)
            venues = sorted({p["venue"] or "Без ТЦ" for p in places})
            if not overview and not venue:
                venue = (target["venue"] or "Без ТЦ") if target else ("ДЕПО" if "ДЕПО" in venues else next(iter(venues), ""))
            if target and medium is None:
                medium = target["medium"]
            visible_places = [p for p in places if (p["venue"] or "Без ТЦ") == venue and (not medium or p["medium"] == medium)]
            place = target if target in visible_places else next(iter(visible_places), None)
            if code and target is None:
                place = None
        if view in ("reserve", "client"):
            back_url = href(**origin) if origin else href(month=month)
            body += f'<nav class="reserve-nav"><a href="{back_url}" >К результатам подбора</a></nav>'
            if not target:
                return render(admin, body + "<p>Место не найдено.</p>", 404)
            calendar_url = href(view="booking", code=code, month=month, search=search)
            body += (f'<section id="booking" class="reserve-panel"><p class="reserve-meta">'
                     f'{e(target["venue"] or "Без ТЦ")} · {e(code)}</p><h2>'
                     f'{e(target["title"].removeprefix(target["venue"] + " · "))}</h2>')
            if saved:
                entry = next((r for r in registry.entries(code) if r["id"] == saved), None)
                if not entry:
                    return render(admin, body + "<p>Запись не найдена.</p></section>", 404)
                body += booking_receipt(entry, target)
            else:
                if draft is None and selected:
                    slots = registry.free_slots(code, *selected, today)
                    if not slots:
                        warning = str(UnverifiedSale(*selected)) if slots is None else "Доступность изменилась. Выберите другие даты."
                        body += f'<p role="status" class="reg-message">{e(warning)}</p>'
                values = draft if draft is not None else {"starts":start, "ends":end}
                body += booking_form(target, search, values, reporting=reporting, quick="client" if view == "client" else True)
            body += f'<a class="cat-link" href="{calendar_url}">Календарь места</a></section>'
            return render(admin, body + placements_dates.period_dialog(first, today), status)
        sections = [
            ("К результатам подбора" if origin and not overview else "Реестр мест",
             href(**origin) if origin else href(month=month), overview and not is_report),
            ("Бронирование", href(view="booking", month=month, venue=venue, medium=medium), not overview and not is_report),
        ]
        if not demo and (materials / "inventory.json").is_file():
            sections.append(("Сверка с листком", href(view="review", month=month, venue=venue), False))
        if reporting:
            sections.append(("Отчёт", href(view="report", month=month), is_report))
        elif not guest:
            sections.append(("Моя статистика", href(view="mine", month=month), personal))
        body += '<nav class="reg-tabs" aria-label="Разделы реестра">' + "".join(
            f'<a href="{url}" {"aria-current=page" if active else ""}>{label}</a>' for label, url, active in sections) + '</nav>'
        if personal:
            return render(admin, body + placements_report.personal_body(rows, first, today))
        if is_report:
            if metric == "deals":
                return render(admin, body + placements_report.deals_body(rows, first, today, basis, venue, group, member))
            if metric:
                return render(admin, body + placements_report.ledger_body(rows, first, today, basis, venue, metric))
            return render(admin, body + placements_report.report_body(registry, first, today, basis))
        if not overview and place:
            entries = registry.entries(place["code"])
            saved_entry = next((r for r in entries if r["id"] == saved), None)
            if saved_entry:
                body += booking_receipt(saved_entry, place)
        if overview:
            body += catalog(places, bookings, first, today, venue, medium or "", free, options,
                            start=start, end=end, selected=selected, error=date_error)
        elif places:
            change = "this.form.elements.code.disabled=true;this.form.requestSubmit()"
            body += f'''<form class="card" method="get" action="{ROOT}">{hidden("view", "booking")}<div class="reg-filters">
                <label>Торговый центр<select name="venue" onchange="this.form.elements.medium.value='';{change}">
                {options([(v, v) for v in venues], venue)}</select></label>
                <label>Формат рекламы<select name="medium" onchange="{change}">
                {options([("", "Все форматы"), *FORMATS.items()], medium or "")}</select></label>
                <label>Рекламное место<select name="code" onchange="this.form.requestSubmit()" {"disabled" if not visible_places else ""}>
                {options([(p["code"], p["title"].removeprefix(venue + " · ")) for p in visible_places],
                         place["code"] if place else "")}</select></label>
                {hidden("month", month)}{hidden("search", search) if search else ""}</div>
                <noscript><button class="light">Показать</button></noscript></form>'''
        if not overview:
            body += month_picker(first, today, view="booking", code=place["code"] if place else code,
                                 venue=venue, medium=medium, search=search)
        if not overview and place:
            code = place["code"]
            screen = place["medium"] == "screen"
            month_end = first.replace(day=calendar.monthrange(first.year, first.month)[1]).isoformat()
            checks = [c for c in place["checks"] if c["starts"] <= month_end and c["ends"] >= first.isoformat()]
            screen_capacity = checks[0]["capacity"] if checks and all(c["capacity"] == checks[0]["capacity"] for c in checks) else None
            subtitle = "Свободно / всего мест для роликов" if screen else ""
            body += f'''<div class="card"><h2>{e(place["title"])}</h2>{subtitle}
                {draw_month(first, place, entries, today)}<p class="muted">Код {e(code)} · '''
            if checks:
                body += "<br>".join(
                    f'Сверено {c["checked_on"]} · {e(c["checked_by"] or "")} · период {c["starts"]} — {c["ends"]}'
                    for c in checks)
            else:
                body += "Записи с бумаги ещё не сверены"
            body += '</p></div>'
            fields = hidden("code", code) + (hidden("search", search) if search else "")
            entry = next((r for r in entries if r["id"] == edit), None)
            values = dict(entry) if entry else {"starts": start, "ends": end}
            if draft:
                values.update(draft)
            if edit and not entry:
                return render(admin, body + "<p>Запись не найдена.</p>", 404)
            note = ""
            if conflict:
                values, note = review_edits(entry, draft, initial or {}, reporting)
            baseline = edit_fields(entry, reporting) if entry else None
            if entry and draft and not conflict and initial:
                baseline = initial
            form = booking_form(place, search, values, reporting=reporting, places=places, edit=edit, checked=selected,
                                initial=baseline, reviewing=conflict, confirming_hold=entry is not None and entry["kind"] == "hold")
            body += f'''<details id="booking" class="card" open><summary>{'Изменить запись' if entry else 'Добавить размещение'}</summary>
                {note}{form}</details>'''
            if entry and not guest:
                body += placement_review.history_body(registry.history(edit))
            body += f'<div class="card"><h2>Записи за месяц</h2><p class="muted">{e(place["title"])}</p>'
            visible = [r for r in entries if r["starts"][:7] <= month <= r["ends"][:7]]
            for r in visible:
                link = ROOT + "?" + urlencode({"code": code, "month": month, "edit": r["id"], **({"search": search} if search else {})})
                source = " · С бумажного листка" if r["source"] == "paper" else ""
                body += (f'<div class="reg-record"><a href="{e(link)}">{e(r["reference"])}</a> '
                         f'{r["starts"]} — {r["ends"]} · {STATES[r["kind"]]}{source} <small>{e(r["actor"])}</small></div>')
            body += ("" if visible else "<p>Записей за этот месяц пока нет.</p>") + "</div>"
            sample = next((r for r in visible if r["kind"] != "cancelled"), None)
            start = sample["starts"] if sample else max(first, today).isoformat()
            end = sample["ends"] if sample else start
            result = ""
            if preview:
                start, end, question, reply = preview
                label = "Ответ бота" if reply.is_answer else "Вопрос перейдёт менеджеру"
                result = f'<div role="status"><p>{e(question)}</p><strong>{label}</strong><p>{e(reply.text)}</p></div>'
            body += f'''<details id="preview" class="card" {"open" if preview else ""}><summary>Проверить ответ бота</summary>
                <form class="reg-form" method="post" action="{ROOT}/preview#preview">{fields}
                {date_fields(start, end)}<div><button>Спросить про эти даты</button></div></form>{result}</details>'''
            capacity = ""
            if screen:
                capacity = f'''<label>Всего мест для роликов, включая занятые
                    <input name="capacity" type="number" min="1" step="1" required value="{screen_capacity or ''}"></label>
                    <small>Одна кампания в календаре занимает одно место в рекламном блоке.</small>'''
            body += f'''<details id="capacity" class="card" {"open" if selected or (screen and not screen_capacity) else ""}><summary>Сверить с листком</summary>
                <p>Сначала внесите все размещения и брони. Выберите период, за который проверены все записи.
                Повторите сверку через {FRESH_DAYS} дней.</p><form class="reg-form" method="post"
                action="{ROOT}/verify">{fields}{capacity}{date_fields(*selected) if selected else date_fields()}<div><button>Подтвердить сверку</button></div></form></details>'''
        elif not overview and not places:
            body += "<p>Мест пока нет. Первые места добавляет администратор.</p>"
        elif not overview:
            body += f'<p>Для выбранных условий мест нет. <a href="{ROOT}">Сбросить фильтры</a></p>'
        if admin:
            body += f'''<details class="card" {'' if places else 'open'}><summary>Места и доступ</summary>
                <form method="post" action="{ROOT}/seed"><p><button class="light">Добавить баннеры и экраны для пилота</button></p></form>
                <form method="post" action="{ROOT}/add" class="reg-form"><label>Торговый центр нового места
                <input required maxlength="80" name="venue" list="registry-venues"></label>
                <datalist id="registry-venues">{options([(v,v) for v in venues], "")}</datalist>
                <label>Формат нового места<select name="medium">{options(FORMATS.items(), "static")}</select></label>
                <label>Название места<input required maxlength="120" name="title" placeholder="Например, экран в атриуме"></label>
                <label>Код для запросов боту<input required maxlength="24" name="code" placeholder="ДП-Ф5"></label>
                <div><button class="light">Добавить место</button></div></form>
                <hr><form class="reg-form" method="post" action="{ROOT}/issue"><label>Имя менеджера
                <input required maxlength="64" name="name"></label><label>Доступ<select name="role"><option value="manager">Менеджер</option><option value="admin">Администратор реестра с отчётами</option></select></label><div><button>Выдать личный код</button></div>
                <small>Повторная выдача по тому же имени отключает предыдущий код.</small></form></details>'''
        return render(admin, body + placements_dates.period_dialog(first, today), status)

    @app.get(ROOT)
    async def view(request: Request, code: str = "", month: str = "", edit: int = 0, venue: str = "",
                   medium: str | None = None, view: str = "", free: bool = False, photo: str = "",
                   year: int | None = None, pick: int | None = None, basis: str = "",
                   metric: str = "", download: str = "", start: str = "", end: str = "", group: str = "mall", member: str = "", search: str = "", saved: int = 0):
        if pick is not None or year is not None:
            if not (year and 1 <= year <= 9999 and pick and 1 <= pick <= 12):
                return Response("Укажите год и месяц.", status_code=400, media_type="text/plain")
            return back(code, date(year, pick, 1).isoformat()[:7], view=view, venue=venue, medium=medium, search=search,
                        free="1" if free else "", basis=basis if view == "report" else "",
                        metric=metric if view == "report" else "", group=group if view == "report" else "", member=member if view == "report" else "")
        if photo:
            if not is_admin(request) and not editor(request.cookies.get(COOKIE, "")):
                return Response(status_code=401)
            path = photo_path(photo)
            if not path or not registry.has_place(photo):
                return Response(status_code=404)
            return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
        return show(request, code, month, edit, venue=venue, medium=medium, view=view, free=free, basis=basis,
                    metric=metric, download=download, start=start, end=end, group=group, member=member, search=search, saved=saved)

    @app.post(ROOT + "/login")
    async def login(request: Request, key: str = Form(""), code: str = Form(""), month: str = Form(""),
                    venue: str = Form(""), medium: str = Form(""), view: str = Form(""), free: bool = Form(False),
                    mode: str = Form("manager"), basis: str = Form(""), metric: str = Form(""), download: str = Form(""),
                    start: str = Form(""), end: str = Form(""), group: str = Form(""), member: str = Form(""), search: str = Form("")):
        destination = dict(search=urlencode(catalog_filters(search)), code=code, month=month, venue=venue, medium=medium, view=view, free="1" if free else "",
                           basis=basis if view == "report" else "", metric=metric if view == "report" else "",
                           download=download if view in ("report", "mine") else "", start=start, end=end, group=group if view == "report" else "", member=member if view == "report" else "")
        if mode == "guest" and demo:
            credential = GUEST
            if view == "report":
                destination = dict(month=month)
        else:
            credential = key.strip()
            person = registry.identity(credential)
            if not person or (mode == "admin" and person["role"] != "admin"):
                return login_form("Код не подошёл.", admin_only=mode == "admin", status=401, **destination)
            if mode == "admin" and not (view or code):
                destination["view"] = "report"
        response = back(**destination)
        response.set_cookie(COOKIE, credential, path=ROOT, httponly=True, secure=request.url.scheme == "https",
                            samesite="strict")
        return response

    @app.post(ROOT + "/logout")
    async def logout(request: Request):
        response = back()
        if COOKIE in request.cookies and request.cookies.get("admin_token"):
            # Выход из личного кабинета на общем устройстве не открывает админку реестра.
            response.set_cookie(COOKIE, "", path=ROOT, httponly=True, secure=request.url.scheme == "https", samesite="strict")
        else:
            response.delete_cookie(COOKIE, path=ROOT)
        return response

    @app.post(ROOT + "/seed")
    async def seed(request: Request):
        if not is_admin(request):
            return login_form()
        registry.seed()
        return back()

    @app.post(ROOT + "/add")
    async def add(request: Request, title: str = Form(), code: str = Form(), venue: str = Form(""),
                  medium: str = Form("static")):
        if not is_admin(request):
            return login_form()
        try:
            registry.add(code, title, venue, medium)
        except ValueError as exc:
            return show(request, message=str(exc), status=400)
        return back(code.strip().upper())

    @app.post(ROOT + "/issue")
    async def issue(request: Request, name: str = Form(), role: str = Form("manager")):
        if not is_admin(request):
            return login_form()
        try:
            key = registry.issue(name, role)
        except ValueError as exc:
            return show(request, message=str(exc), status=400)
        return show(request, message=f"Код для {name.strip()} готов.", access_key=key)

    @app.post(ROOT + "/review")
    async def review(request: Request, action: str = Form(), code: str = Form(), venue: str = Form(), month: str = Form()):
        _, _, actor, guest = access(request)
        if not actor or guest or demo:
            return Response(status_code=403 if actor else 401)
        source = placement_review.inventory(services.settings.db_path.parent / "placement_materials")
        row = source.get(code)
        if not row or row["venue"] != venue or not registry.has_place(code):
            return Response("Исходное место не найдено.", status_code=404)
        form = dict(await request.form())
        today = services.local_now().date()
        try:
            first = date.fromisoformat(month + "-01")
            if first.isoformat()[:7] != month:
                raise ValueError("Выберите месяц сверки.")
            if action in ("skip", "resume"):
                registry.skip_review(code, month, action == "skip")
                return back(code if action == "resume" else "", month, view="review", venue=venue)
            start, end = period(form.get("start", ""), form.get("end", ""))
            if start.isoformat()[:7] > month or end.isoformat()[:7] < month:
                raise ValueError("Даты должны пересекаться с выбранным месяцем.")
            if action == "book":
                if not form.get("request_key") or form.get("kind") not in ("hold", "booked"):
                    raise ValueError("Откройте форму заново и выберите статус.")
                registry.save(code, start.isoformat(), end.isoformat(), form["kind"], form.get("reference", ""), actor,
                              today=today, transfer=True, request_key=form["request_key"],
                              paper_gid=row["gid"] if placement_review.sold(row, first) else "")
            elif action == "verify":
                if start < first or end.month != first.month or end.year != first.year or form.get("confirmed") != "1":
                    raise ValueError("Выберите период внутри месяца и подтвердите сверку с листком.")
                if (placement_review.sold(row, first) and code not in registry.paper_progress(month)[1]
                        and form.get("source_reviewed") != "1"):
                    raise ValueError("Проверьте пометку «Продано» в исходном файле.")
                capacity = str(form.get("capacity", ""))
                registry.verify(code, start.isoformat(), end.isoformat(), actor, today,
                                int(capacity) if capacity.isdecimal() else None)
            else:
                raise ValueError("Неизвестное действие.")
        except ValueError as exc:
            return show(request, code, month, view="review", venue=venue, draft=form, message=str(exc), status=400)
        return back(code, month, view="review", venue=venue)

    @app.post(ROOT + "/preview")
    async def preview(request: Request, code: str = Form(), start: str = Form(), end: str = Form(), search: str = Form("")):
        if not is_admin(request) and not editor(request.cookies.get(COOKIE, "")):
            return login_form()
        if not registry.has_place(code):
            return show(request, message="Место не найдено.", status=404)
        try:
            first, last = period(start, end)
        except ValueError as exc:
            return show(request, code, message=str(exc), status=400, search=search)
        question = f"Свободно ли место {code} с {first:%d.%m.%Y} по {last:%d.%m.%Y}?"
        reply = await services.answer(question)
        return show(request, code, start[:7], preview=(start, end, question, reply), search=search)

    @app.post(ROOT + "/save")
    async def save(request: Request, code: str = Form(), start: str = Form(), end: str = Form(), kind: str = Form(),
                   reference: str = Form(), entry_id: int = Form(0), revision: int = Form(0)):
        _, reporting, actor, guest = access(request)
        if not actor:
            return login_form()
        form = await request.form()
        search = urlencode(catalog_filters(str(form.get("search", ""))))
        sale = None
        view = form["view"] if form.get("view") in ("reserve", "client") and not entry_id else ""
        from_picker = view in ("reserve", "client") or form.get("from_picker") == "1"
        transfer = view != "client" and form.get("transfer") == "1"
        request_key = str(form.get("request_key", ""))
        draft = dict(reference=reference, kind=kind, starts=start, ends=end, revision=revision,
                     request_key=request_key, from_picker=from_picker, transfer=transfer)
        editable = ("reference", "starts", "ends", "kind") + (("seller", "price") if reporting else ())
        initial = {k: str(form["initial_" + k]) for k in editable if "initial_" + k in form}
        if "seller" in form or "price" in form:
            if not reporting:
                return Response("Стоимость доступна администратору.", status_code=403)
            if "seller" not in form or "price" not in form:
                return Response("Передайте имя и стоимость вместе.", status_code=400)
            draft.update(seller=str(form["seller"]), price=str(form["price"]))
            try:
                sale = sale_details(draft["seller"], draft["price"])
            except ValueError as exc:
                return show(request, code, start[:7], entry_id, message=str(exc), status=400, draft=draft, search=search, view=view, initial=initial)
        try:
            saved = registry.save(code, start, end, kind, reference, actor, entry_id, revision,
                          today=services.local_now().date(), sale=sale, guest=guest, request_key=request_key,
                          legacy_form=not request_key, from_picker=from_picker, transfer=transfer)
        except PermissionError as exc:
            return show(request, code, start[:7], entry_id, message=str(exc), status=403, search=search)
        except ValueError as exc:
            return show(request, code, start[:7], entry_id, message=str(exc), status=409, draft=draft, search=search, view=view,
                        initial=initial, conflict=isinstance(exc, RevisionConflict), needs_check=isinstance(exc, (UnverifiedMove, UnverifiedSale)))
        return back(code, start[:7], saved=saved, search=search, view=view)

    @app.post(ROOT + "/verify")
    async def verify(request: Request, code: str = Form(), start: str = Form(), end: str = Form(),
                     capacity: int | None = Form(None), search: str = Form("")):
        actor = "Администратор" if is_admin(request) else editor(request.cookies.get(COOKIE, ""))
        if not actor:
            return login_form()
        try:
            registry.verify(code, start, end, actor, services.local_now().date(), capacity)
        except ValueError as exc:
            return show(request, code, message=str(exc), status=400, search=search)
        return back(code, start[:7], search=urlencode(catalog_filters(search)))

    return editor
