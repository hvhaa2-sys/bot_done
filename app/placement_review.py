"""Сверка рекламных мест с исходным реестром и журнал изменений брони."""
import calendar
import json
import secrets
from datetime import date, datetime, timedelta, timezone
from html import escape as e
from zoneinfo import ZoneInfo

from .placements import STATES, day_capacity
from .placements_catalog import href


def inventory(folder):
    path = folder / "inventory.json"
    return json.loads(path.read_text()) if path.is_file() else {}


def sold(row, first):
    return row.get("status") == "Продано" and (not row.get("until") or row["until"] >= first.isoformat())


def short_date(value):
    return date.fromisoformat(value).strftime("%d.%m.%Y")


def fields(**items):
    return "".join(f'<input type="hidden" name="{e(k)}" value="{e(str(v))}">' for k, v in items.items())


def history_body(rows):
    body = ['<details class="card" id="history" open><summary>История брони</summary>']
    if not rows or rows[-1]["revision"] != 1:
        body.append('<p class="muted">Бронь появилась до начала журнала. Более ранние изменения не записаны.</p>')
    for r in rows:
        stamp = datetime.fromisoformat(r["changed_at"]).replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Asia/Yekaterinburg"))
        span = f'{short_date(r["starts"])} — {short_date(r["ends"])}'
        moved = r["old_start"] and (r["old_start"], r["old_end"]) != (r["starts"], r["ends"])
        if moved:
            span = f'{short_date(r["old_start"])} — {short_date(r["old_end"])} → {span}'
        action = ("Создание" if not r["old_kind"] else "Отмена" if r["kind"] == "cancelled" and r["old_kind"] != r["kind"]
                  else "Перенос" if moved else "Изменение")
        status = STATES[r["kind"]]
        if r["old_kind"] and r["old_kind"] != r["kind"]:
            status = f'{STATES[r["old_kind"]]} → {status}'
        body.append(f'<p><strong>{action} · {e(r["actor"])}</strong><br>{span} · {e(status)}'
                    f'<br><small>{stamp:%d.%m.%Y %H:%M} Екб</small></p>')
    return "".join(body) + "</details>"


def page(registry, source, first, today, venue, code, error="", draft=None):
    draft = draft or {}
    month = first.isoformat()[:7]
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    places, _ = registry.month_inventory(first)
    choices = sorted({p["venue"] for p in places if p["code"] in source})
    venue = venue or (source.get(code) or {}).get("venue") or ("ВЕЕР Молл" if "ВЕЕР Молл" in choices else next(iter(choices), ""))
    options = "".join(f'<option {"selected" if v == venue else ""}>{e(v)}</option>' for v in choices)
    visible = [p for p in places if p["code"] in source and p["venue"] == venue]
    skipped, imports = registry.paper_progress(month)
    def state(p):
        checks = p["checks"]
        days = [day_capacity(checks, (first + timedelta(days=i)).isoformat(), today) is not None for i in range(max(0, (today-first).days), last.day)]
        if days and all(days):
            return "Месяц сверен" if first >= today else "Остаток месяца сверен"
        if any(days):
            return "Часть месяца сверена"
        return "Пропущено" if p["code"] in skipped else "Нет сверки"
    states = {p["code"]: state(p) for p in visible}
    visible.sort(key=lambda p: (p["code"] in skipped, states[p["code"]] in ("Месяц сверен", "Остаток месяца сверен"),
                                not sold(source[p["code"]], first), p["title"]))
    chosen = next((p for p in visible if p["code"] == code), None) if code else next(iter(visible), None)
    body = [f'<p><a class="cat-link" href="{href(month=month)}">← Реестр мест</a></p><h1>Сверка с листком</h1>',
            f'<form class="reg-filters review-filters" method="get" action="/placements">{fields(view="review")}'
            f'<label>Торговый центр<select name="venue">{options}</select></label>'
            f'<label>Месяц<input required type="month" name="month" value="{month}"></label><button>Показать</button></form>']
    if error:
        body.append(f'<p role="status" class="reg-message">{e(error)}</p>')
    if not chosen:
        return "".join(body) + "<p>Для этого выбора исходных строк нет.</p>"
    code = chosen["code"]
    src = source[code]
    common = fields(code=code, month=month, venue=venue)
    body += [f'<section class="card" id="review-place"><h2>{e(chosen["title"])}</h2>'
             f'<p>{states[code]}</p><p>В исходном файле · {e(src["status"] or "нет статуса")}'
             + (f' до {short_date(src["until"])}' if src["until"] else "") + "</p>"]
    entry = imports.get(code)
    if entry:
        link = href(code=code, month=entry["starts"][:7], edit=entry["id"])
        body.append(f'<p><a href="{link}">Посмотреть или исправить даты брони</a> · {STATES[entry["kind"]]}</p>')
    if not entry or not sold(src, first):
        finish = draft.get("end", src["until"] if sold(src, first) else "") or ""
        body.append(f'<details id="paper-book" {"open" if draft.get("action") == "book" else ""}><summary>Внести бронь с листка</summary>'
                    f'<form class="reg-form" method="post" action="/placements/review">{common}{fields(action="book", request_key=draft.get("request_key") or secrets.token_urlsafe(24))}'
                    f'<label>Кампания<input name="reference" required maxlength="100" value="{e(draft.get("reference",""))}"></label>'
                    f'<label>Начало по листку<input type="date" name="start" required value="{e(draft.get("start",""))}"></label>'
                    f'<label>Окончание включительно<input type="date" name="end" required value="{e(finish)}"></label>'
                    '<label>Статус<select name="kind">'
                    + "".join(f'<option value="{k}" {"selected" if k == draft.get("kind", "booked" if sold(src, first) else "hold") else ""}>{STATES[k]}</option>' for k in ("hold","booked"))
                    + '</select></label><button>Внести бронь</button></form></details>')
    recent = registry.entries(code)
    matches = [r for r in recent if r["starts"] <= last.isoformat() and r["ends"] >= first.isoformat()]
    for r in matches:
        link = href(code=code, month=month, edit=r["id"])
        body.append(f'<p><a href="{link}">{e(r["reference"])}</a> · {short_date(r["starts"])} — {short_date(r["ends"])} · {STATES[r["kind"]]}</p>')
    if not matches:
        body.append('<p class="muted">На этот месяц в календаре записей пока нет.</p>')
    for c in chosen["checks"]:
        if c["starts"] <= last.isoformat() and c["ends"] >= first.isoformat():
            body.append(f'<p>Сверка {short_date(c["starts"])} — {short_date(c["ends"])} · {e(c["checked_by"] or "")}, {short_date(c["checked_on"])}</p>')
    cap = '<label>Всего мест для роликов, включая занятые<input type="number" name="capacity" min="1" required></label>' if chosen["medium"] == "screen" else ""
    source_check = ('<label class="review-check"><input type="checkbox" required name="source_reviewed" value="1"> '
                    'Пометка «Продано» проверена: запись уже внесена или пометка устарела</label>'
                    if sold(src, first) and not entry else "")
    body.append(f'<details id="review-dates" {"open" if draft.get("action") == "verify" else ""}><summary>Сверить период</summary>'
                f'<form class="reg-form" method="post" action="/placements/review">{common}{fields(action="verify")}'
                '<label>С какого числа сверено<input type="date" required name="start"'
                f' value="{e(draft.get("start","") if draft.get("action")=="verify" else "")}" min="{first}" max="{last}"></label>'
                '<label>По какое число включительно<input type="date" required name="end"'
                f' value="{e(draft.get("end","") if draft.get("action")=="verify" else "")}" min="{first}" max="{last}"></label>{cap}{source_check}'
                '<label class="review-check"><input type="checkbox" required name="confirmed" value="1"> Все размещения за эти даты сверены с листком и внесены</label>'
                '<button>Подтвердить период</button></form></details>')
    if code in skipped:
        action, label = "resume", "Вернуть к сверке"
    else:
        action, label = "skip", "Пропустить пока"
    body.append(f'<form method="post" action="/placements/review">{common}{fields(action=action)}<button class="light review-skip">{label}</button></form></section>')
    body.append('<h2>Места торгового центра</h2><div class="card">')
    for p in visible:
        pc = p["code"]
        title = p["title"].removeprefix(venue+" · ")
        url = href(view="review",venue=venue,month=month,code=pc)
        body.append(f'<div class="reg-record"><a href="{url}#review-place">{e(title)}</a> <small>{states[pc]}'
                    + (" · В файле продано" if sold(source[pc], first) else "") + '</small></div>')
    return "".join(body)+"</div>"
