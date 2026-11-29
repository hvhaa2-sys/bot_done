"""Отчёт администратора реестра по подтверждённым рекламным размещениям."""
import csv
import io
from collections import Counter, defaultdict
from html import escape

from .placements import FORMATS, STATES
from .placements_catalog import href, month_picker


METRICS = {"all": "Все записи", "sold": "Продано", "holds": "В брони", "unpriced": "Продажи без цены", "deals": "Продажи в рублях",
           "static": "Продано · статика", "screen": "Продано · видео"}


STYLE = """
.rep-actions{display:flex;gap:16px;align-items:center;flex-wrap:wrap;margin:12px 0}
.rep-table a{display:inline-block;min-width:2em;color:inherit;text-decoration:underline;text-underline-offset:3px}
.rep-lines{list-style:none;padding:0}.rep-lines li{padding:10px 0;border-top:1px solid var(--line);overflow-wrap:anywhere}
.rep-lines p{margin:3px 0}.rep-lines small{color:var(--muted)}

.rep-mode{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px}
.rep-mode a{padding:8px 12px;border:1px solid var(--line);border-radius:5px;color:var(--text);text-decoration:none}
.rep-mode [aria-current=page]{background:var(--text);color:var(--card)}
.rep-total{display:flex;align-items:baseline;gap:10px;margin:18px 0 8px}.rep-total strong{font-size:32px}
.rep-table{width:100%;font-variant-numeric:tabular-nums}.rep-table :is(td,th){text-align:right;padding:9px 7px}
.rep-table :is(td,th):first-child{text-align:left}.rep-table tfoot{font-weight:700}
.rep-details{margin-top:18px}.rep-details summary{cursor:pointer;font-weight:600}.rep-details li{margin:6px 0}
.reg-access{max-width:400px;margin:8vh auto}.reg-access form{margin:12px 0}.reg-access details summary{cursor:pointer}
.reg-access .reg-form input{width:100%}.reg-account{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.reg-account form{margin:0}.reg-tabs{flex-wrap:wrap}
.deals{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
.deals :is(td,th){padding:10px 6px;text-align:left;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
.deals th{font-size:13px}.deals .amount{text-align:right}.deals a{color:inherit;text-underline-offset:3px}
.deal-groups{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(260px,100%),1fr));gap:10px 28px}
.deal-groups dl{margin:0}.deal-groups dl>div{display:flex;justify-content:space-between;gap:8px;padding:6px 0;border-bottom:1px solid var(--line)}
.deal-groups dt{overflow-wrap:anywhere}.deal-groups dd{margin:0;text-align:right}
@media(max-width:650px){.deals thead{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
.deals,.deals tbody,.deals tr{display:block}.deals tr{padding:8px 0;border-bottom:1px solid var(--line)}
.deals td,.deals td.amount{display:grid;grid-template-columns:6em minmax(0,1fr);gap:8px;text-align:left;border:0;padding:3px 0}
.deals td::before{content:attr(data-label);color:var(--muted);font-size:13px}}
@media(max-width:520px){.reg-tabs{gap:12px}.rep-table{font-size:14px}.rep-table :is(td,th){padding:8px 3px}
.rep-table th{font-size:12px}.rep-mode a,.rep-actions a,.rep-lines a{min-height:44px;display:inline-flex;align-items:center}
.rep-table td:has(a){padding-block:0}.rep-table td a{min-height:44px;min-width:36px;display:inline-flex;align-items:center;justify-content:end}
.rep-table th[scope=row]{overflow-wrap:anywhere}}
"""


STYLE += """
.rev-chart{max-width:760px;margin:20px 0}.rev-chart h3{margin:0}.rev-chart .cat-choice{margin:8px 0}
.rev-bar{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 12px;align-content:center;
 min-height:48px;padding:6px 8px;border-bottom:1px solid var(--line);color:var(--text);text-decoration:none}
.rev-bar span{overflow-wrap:anywhere}.rev-bar strong{text-align:right}.rev-bar i{grid-column:1/-1;height:6px;
 background:var(--ok,#226044);border-radius:2px}.rev-bar[aria-current=true],.rev-bar:hover{background:var(--bg)}
@media(max-width:520px){.rev-bar strong small{display:block}.rev-chart .cat-choice a{min-height:44px}}
"""


def report_body(registry, first, today, basis):
    confirmed = basis == "confirmed"
    rows, undated = registry.sales_report(first, confirmed)
    by_venue = defaultdict(Counter)
    totals = Counter()
    details = []
    for row in rows:
        venue = row["venue"] or "Без ТЦ"
        counts = by_venue[venue]
        counts[row["medium"]] += row["sold"]
        counts["sold"] += row["sold"]
        counts["holds"] += row["holds"]
        if row["sold"] or row["holds"]:
            name = row["title"].removeprefix(venue + " · ")
            places = f'{escape(venue)} · {escape(name)}'
            text = f'Продано {row["sold"]}' + ("" if confirmed else f' · В брони {row["holds"]}')
            details.append(f'<li>{places} — {text}</li>')
    for counts in by_venue.values():
        totals.update(counts)

    def cells(counts, venue=""):
        items = []
        for metric in (("static", "screen", "sold") if confirmed else ("static", "screen", "sold", "holds")):
            value = str(counts[metric])
            if counts[metric]:
                link = href(view="report", basis=basis, month=month, venue=venue, metric=metric)
                label = escape(f"{venue or 'Все ТЦ'}, {METRICS[metric]}, {value}")
                value = f'<a href="{link}" aria-label="{label}">{value}</a>'
            items.append(f"<td>{value}</td>")
        return "".join(items)

    month = first.isoformat()[:7]
    note = ("Учитываются действующие подтверждения, сделанные в выбранном месяце."
            if confirmed else "Размещение учитывается один раз, в месяце начала рекламы.")
    body = month_picker(first, today, view="report", basis=basis) + basis_picker(month, basis)
    deals = href(view="report", month=month, basis=basis, metric="deals")
    actions = f'<a href="{deals}">Продажи в рублях</a>'
    unpriced = sum(row["unpriced"] for row in rows)
    if unpriced:
        url = href(view="report", month=month, basis=basis, metric="unpriced")
        actions += f'<a href="{url}">Продажи без цены ({unpriced})</a>'
    body += f'<div class="rep-actions">{actions}</div>'
    body += (f'<div class="rep-total"><strong>{totals["sold"]}</strong> продано размещений</div>'
             f'<p>{note} Продажа — одна запись со статусом «Размещение».</p>')
    if undated:
        body += f'<p>Без даты подтверждения в реестре: {undated}. Они доступны в отчёте по началу размещения.</p>'
    head = "<th>ТЦ</th><th>Статика</th><th>Видео</th><th>Продано</th>" + ("" if confirmed else "<th>В брони</th>")
    lines = "".join(f'<tr><th scope="row">{escape(venue)}</th>{cells(counts, venue)}</tr>' for venue, counts in by_venue.items())
    body += (f'<table class="rep-table" aria-label="Продажи по ТЦ"><thead><tr>{head}</tr></thead>'
             f'<tbody>{lines}</tbody><tfoot><tr><th scope="row">Итого</th>{cells(totals)}</tr></tfoot></table>')
    download = href(view="report", month=month, basis=basis, download="csv")
    body += f'<div class="rep-actions"><a href="{download}">Скачать все записи (CSV)</a></div>'
    if details:
        body += '<details class="rep-details"><summary>По рекламным местам</summary><ul>' + "".join(details) + '</ul></details>'
    return body


def ledger_body(rows, first, today, basis, venue, metric):
    month = first.isoformat()[:7]
    filters = dict(view="report", basis=basis, venue=venue, metric=metric)
    back = href(view="report", month=month, basis=basis)
    download = href(**filters, month=month, download="csv")
    body = (f'<a href="{back}">← К сводке по ТЦ</a>' + month_picker(first, today, **filters)
            + f'<h2>{escape(venue or "Все ТЦ")} · {METRICS[metric]}</h2>'
            + f'<p>{"По дате подтверждения" if basis == "confirmed" else "По началу размещения"} · Записей: {len(rows)}</p>'
            + f'<div class="rep-actions"><a href="{download}">Скачать эти записи (CSV)</a></div>')
    if not rows:
        return body + '<p>За этот месяц подходящих записей нет.</p>'
    items = []
    for row in rows:
        edit = href(view="booking", code=row["code"], month=row["starts"][:7], edit=row["id"]) + "#booking"
        start, end = (date_ru(row[field]) for field in ("starts", "ends"))
        items.append(f'<li><a href="{edit}">{escape(row["reference"])}</a> · {STATES[row["kind"]]}'
                     f'<p>{escape(row["title"])} · {escape(row["code"])}</p>'
                     f'<small>{start} — {end}</small></li>')
    return body + '<ul class="rep-lines">' + "".join(items) + '</ul>'


def date_ru(iso):
    year, month, day = iso.split("-")
    return f"{day}.{month}.{year}"


def basis_picker(month, basis, **filters):
    modes = "".join(f'<a href="{href(view="report", month=month, basis=key, **filters)}"'
                    + (' aria-current="page"' if key == basis else '') + f'>{label}</a>'
                    for key, label in (("start", "По началу размещения"), ("confirmed", "По дате подтверждения")))
    return f'<div class="rep-mode">{modes}</div>'


def rubles(kopecks, *, display=False):
    if kopecks is None:
        return "Не указана" if display else ""
    whole, fraction = divmod(kopecks, 100)
    if display:
        number = format(whole, ",").replace(",", "\u00a0")
        return (f"{number},{fraction:02}" if fraction else number) + "\u00a0₽"
    return f"{whole},{fraction:02}"


def deal_total(amounts):
    known = [value for value in amounts if value is not None]
    missing = len(amounts) - len(known)
    total = rubles(sum(known), display=True) if known else "Нет сумм"
    return total + (f' <small>(без цены: {missing})</small>' if missing else "")


def group_name(row, group):
    return (row["seller"] or "Не указан") if group == "seller" else (row["venue"] or "Без ТЦ")


def group_rows(rows, group, member):
    return [row for row in rows if group_name(row, group) == member]


def revenue_chart(rows, filters, month, group, member):
    groups = defaultdict(list)
    for row in rows:
        groups[group_name(row, group)].append(row["sale_kopecks"])
    totals = {name: sum(v for v in values if v is not None) for name, values in groups.items()}
    maximum = max(totals.values(), default=0)
    modes = "".join(f'<a href="{href(**filters, month=month, group=key)}" '
                    f'aria-current="{str(key == group).lower()}">{title}</a>'
                    for key, title in (("mall", "По ТЦ"), ("seller", "По менеджерам")))
    bars = []
    for name in sorted(groups, key=lambda name: (-totals[name], name)):
        width = round(100 * totals[name] / maximum, 2) if maximum else 0
        url = href(**filters, month=month, group=group, member=name)
        bars.append(f'<a class="rev-bar" href="{url}#deal-list" aria-current="{str(name == member).lower()}">'
                    f'<span>{escape(name)}</span><strong>{deal_total(groups[name])}</strong>'
                    f'<i aria-hidden="true" style="width:{width}%"></i></a>')
    return (f'<section class="rev-chart"><h3>Сумма продаж</h3><div class="cat-choice">{modes}</div>'
            + "".join(bars) + '</section>')


def deals_body(rows, first, today, basis, venue, group="mall", member=""):
    group = "seller" if group == "seller" else "mall"
    month = first.isoformat()[:7]
    filters = dict(view="report", basis=basis, venue=venue, metric="deals")
    back = href(view="report", month=month, basis=basis)
    selected = dict(group=group, member=member)
    download = href(**filters, **selected, month=month, download="csv")
    body = (f'<a href="{back}">← К сводке по ТЦ</a>' + month_picker(first, today, **filters, **selected)
            + basis_picker(month, basis, venue=venue, metric="deals", **selected) + '<h2>Продажи в рублях</h2>')
    if not rows:
        return body + '<p>За этот месяц подтверждённых продаж пока нет.</p>'
    body += revenue_chart(rows, filters, month, group, member)
    if member:
        rows = group_rows(rows, group, member)
        reset = href(**filters, month=month, group=group)
        body += f'<h3 id="deal-list">Сделки · {escape(member)}</h3><a href="{reset}">Все сделки</a>'
    else:
        body += '<h3 id="deal-list">Все сделки</h3>'
    body += f'<div class="rep-actions"><a href="{download}">Скачать продажи (CSV)</a></div>'
    labels = ("Менеджер", "ТРЦ", "Кампания и позиция", "Стоимость", "Период")
    body += '<table class="deals" aria-label="Сделки"><thead><tr>' + "".join(
        f'<th scope="col">{label}</th>' for label in labels) + '</tr></thead><tbody>'
    amounts = []
    for row in rows:
        mall, seller = row["venue"] or "Без ТЦ", row["seller"] or "Не указан"
        amount = row["sale_kopecks"]
        amounts.append(amount)
        link = href(view="booking", code=row["code"], month=row["starts"][:7], edit=row["id"]) + "#booking"
        title = escape(row["title"].removeprefix(mall + " · "))
        cells = (escape(seller), escape(mall), f'<a href="{link}">{escape(row["reference"])}</a><br>{title}', rubles(amount, display=True),
                 f'{date_ru(row["starts"])} — {date_ru(row["ends"])}')
        body += '<tr>' + "".join(f'<td data-label="{label}" class="{css}">{value}</td>'
                                 for label, css, value in zip(labels, ("", "", "", "amount", ""), cells)) + '</tr>'
    return body + f'</tbody></table><p><strong>Итого по указанным ценам — {deal_total(amounts)}</strong></p>'


def personal_body(rows, first, today):
    month = first.isoformat()[:7]
    body = month_picker(first, today, view="mine")
    if not rows:
        return body + "<p>За этот месяц у вас пока нет продаж и броней.</p>"
    sold = [r["sale_kopecks"] for r in rows if r["kind"] == "booked"]
    total = deal_total(sold) if sold else rubles(0, display=True)
    body += (f'<p>По месяцу начала размещения</p><div class="rep-total"><strong>{total}</strong></div>'
             f'<p>Подтверждённые продажи · {len(sold)}<br>Предварительные брони · {len(rows)-len(sold)}</p>'
             f'<div class="rep-actions"><a href="{href(view="mine", month=month, download="csv")}">Скачать мои записи (CSV)</a></div>')
    labels = ("ТЦ и место", "Кампания", "Период", "Статус", "Стоимость")
    body += '<table class="deals" aria-label="Мои записи"><thead><tr>' + "".join(
        f'<th scope="col">{label}</th>' for label in labels) + "</tr></thead><tbody>"
    for row in rows:
        url = href(view="booking", code=row["code"], month=month, edit=row["id"]) + "#booking"
        cells = (escape(row["title"]), f'<a href="{url}">{escape(row["reference"])}</a>',
                 f'{date_ru(row["starts"])} — {date_ru(row["ends"])}', STATES[row["kind"]],
                 rubles(row["sale_kopecks"], display=True))
        body += "<tr>" + "".join(f'<td data-label="{label}">{value}</td>' for label, value in zip(labels, cells)) + "</tr>"
    return body + "</tbody></table>"


def csv_bytes(rows):
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=";")
    writer.writerow(("ID записи", "ТЦ", "Носитель", "Код места", "Формат", "Кампания",
                     "Статус", "Начало", "Окончание включительно", "Дата подтверждения", "Кто внёс последнее изменение",
                     "Менеджер продажи", "Стоимость продажи, ₽", "Источник"))
    def text_cell(value):
        if isinstance(value, str) and (value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n"))):
            return "'" + value
        return value

    for row in rows:
        venue = row["venue"] or "Без ТЦ"
        values = (row["id"], venue, row["title"].removeprefix(venue + " · "), row["code"], FORMATS[row["medium"]],
                  row["reference"], STATES[row["kind"]], date_ru(row["starts"]), date_ru(row["ends"]),
                  date_ru(row["confirmed_on"]) if row["confirmed_on"] else "", row["actor"],
                  row["seller"], rubles(row["sale_kopecks"]),
                  {"paper": "С бумажного листка", "registry": "Реестр"}.get(row["source"], ""))
        # Названия кампаний и площадок — текст, даже если их ввели со знаком формулы.
        writer.writerow([text_cell(value) for value in values])
    return output.getvalue().encode("utf-8-sig")
