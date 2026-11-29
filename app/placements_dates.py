"""Выбор периода для каталога, брони, сверки и предпросмотра."""
from html import escape
from pathlib import Path

STATIC = Path(__file__).with_name("static")
STYLE = (STATIC / "placement-range.css").read_text(encoding="utf-8")
SCRIPT = (STATIC / "placement-range.js").read_text(encoding="utf-8")


def date_fields(start="", end="", *, minimum=None):
    validation = f' min="{minimum.isoformat()}"' if minimum else " required"
    return f'''<div class="range-field" data-range>
    <div class="reg-dates range-native">
    <label>Начало<input type="date" name="start" value="{escape(str(start))}"{validation}></label>
    <label>Окончание включительно<input type="date" name="end" value="{escape(str(end))}"{validation}></label></div>
    <button type="button" class="range-trigger" aria-haspopup="dialog" hidden>Выбрать даты</button></div>'''


def period_dialog(first, today):
    return f'''<dialog class="range-dialog" aria-labelledby="range-title" data-month="{first.isoformat()}" data-today="{today.isoformat()}">
    <div class="range-head"><h2 id="range-title">Период размещения</h2>
    <button type="button" data-close aria-label="Закрыть календарь">×</button></div>
    <p class="range-hint" aria-live="polite"></p>
    <div class="range-nav"><button type="button" data-prev aria-label="Месяцем раньше">‹</button>
    <select aria-label="Месяц календаря" data-month-select></select>
    <select aria-label="Год календаря" data-year-select></select>
    <button type="button" data-next aria-label="Месяцем позже">›</button></div>
    <div class="range-week" aria-hidden="true"><span>Пн</span><span>Вт</span><span>Ср</span><span>Чт</span><span>Пт</span><span>Сб</span><span>Вс</span></div>
    <div class="range-days" role="group" aria-label="Дни месяца"></div>
    <div class="range-shortcuts" aria-label="Быстрый выбор">
    <button type="button" data-length="7">7 дней</button><button type="button" data-length="14">14 дней</button>
    <button type="button" data-whole>Весь месяц</button></div></dialog><script>{SCRIPT}</script>'''
