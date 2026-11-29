"""Календарь статичных мест и видеорекламы в общей SQLite проекта."""
from __future__ import annotations

import calendar
import hashlib
import json
import re
import secrets
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import date, timedelta
from pathlib import Path

# Пилотные места из data/kb/prices.csv, строки 60–63. Реальные периоды вносит менеджер.
PILOT = [(f"ДП-Ф{i}", f"ДЕПО · фуд-корт · баннер № {i}") for i in range(1, 5)]
# Физические экраны, а не отдельная запись для каждого тарифа одного экрана.
SCREENS = [
    ("ДП-Э1", "ДЕПО", "экран на фуд-корте"),
    ("ВР-Э2", "ВЕЕР Молл", "экран в атриуме"),
    ("ВР-Э5", "ВЕЕР Молл", "экран на фуд-корте"),
    ("БМ-Э1", "Бутово Молл", "экран infodesk"),
    ("ГЛ-Э1", "Глобус", "медиакуб у эскалаторов"),
    ("РП-Э2", "Радуга Парк", "экран R2 у О’КЕЙ"),
]
FORMATS = {"static": "Статичное размещение", "screen": "Видеореклама на экранах"}
FRESH_DAYS = 7
SCHEMA = """
CREATE TABLE IF NOT EXISTS placement_places (
    code TEXT PRIMARY KEY, title TEXT NOT NULL UNIQUE,
    checked_from TEXT, checked_to TEXT, checked_on TEXT, checked_by TEXT
);
CREATE TABLE IF NOT EXISTS placement_bookings (
    id INTEGER PRIMARY KEY, code TEXT NOT NULL REFERENCES placement_places(code),
    starts TEXT NOT NULL, ends TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('hold','booked','cancelled')),
    reference TEXT NOT NULL, actor TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
    CHECK (starts <= ends)
);
CREATE INDEX IF NOT EXISTS placements_on_date ON placement_bookings(code, starts, ends);
CREATE TABLE IF NOT EXISTS placement_editors (name TEXT PRIMARY KEY, digest TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS placement_history (
    booking_id INTEGER NOT NULL REFERENCES placement_bookings(id), revision INTEGER NOT NULL,
    changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, actor TEXT NOT NULL,
    old_start TEXT, old_end TEXT, old_kind TEXT, starts TEXT NOT NULL, ends TEXT NOT NULL, kind TEXT NOT NULL,
    PRIMARY KEY(booking_id,revision));
CREATE TABLE IF NOT EXISTS placement_paper_entries (
    code TEXT NOT NULL REFERENCES placement_places(code), gid TEXT NOT NULL,
    booking_id INTEGER NOT NULL UNIQUE REFERENCES placement_bookings(id), PRIMARY KEY(code,gid));
CREATE TABLE IF NOT EXISTS placement_review_skips (
    code TEXT NOT NULL REFERENCES placement_places(code), month TEXT NOT NULL, PRIMARY KEY(code,month));
"""
STATES = {"hold": "Предварительная бронь", "booked": "Размещение", "cancelled": "Отменено"}


class RevisionConflict(ValueError):
    """Запись успели изменить после открытия формы."""


class UnverifiedMove(ValueError):
    """На новый период нет действующей сверки."""


class UnverifiedSale(ValueError):
    def __init__(self, first: date, last: date):
        fmt = "%d.%m.%Y" if first.year != last.year else "%d.%m"
        super().__init__(f"Даты {first:{fmt}}–{last:{fmt}} не сверены. "
                         "Сверьте место с листком или отметьте, что переносите запись с листка.")


def sale_details(seller: str, price: str) -> tuple[str | None, int | None]:
    seller = " ".join(seller.split())
    if len(seller) > 64:
        raise ValueError("Имя менеджера должно быть не длиннее 64 символов.")
    price = price.strip()
    if not price:
        return seller or None, None
    match = re.fullmatch(r"([0-9]{1,17}|[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3}){1,5})(?:[,.]([0-9]{1,2}))?", price)
    if not match:
        raise ValueError("Укажите стоимость в рублях, например 25 000,50.")
    amount = int("".join(match[1].split())) * 100 + int((match[2] or "").ljust(2, "0"))
    if amount > 2**63 - 1:
        raise ValueError("Сумма слишком велика.")
    return seller or None, amount


def fresh(check, today: date) -> bool:
    return (today - timedelta(days=FRESH_DAYS-1)).isoformat() <= check["checked_on"] <= today.isoformat()


def day_capacity(checks, day: str, today: date):
    if day >= today.isoformat():
        for check in checks:
            if check["starts"] <= day <= check["ends"] and fresh(check, today):
                return check["capacity"]
    return None


def checked_places(db, order):
    checks = defaultdict(list)
    for row in db.execute("SELECT * FROM placement_checks ORDER BY code, starts"):
        checks[row["code"]].append(row)
    places = [dict(row) for row in db.execute("SELECT * FROM placement_places")]
    for place in places:
        place["checks"] = checks[place["code"]]
    return sorted(places, key=lambda place: tuple(place[k] for k in order))


def occupancy(db, code: str, start: str, end: str, *, exclude: int = 0):
    """Интервалы с постоянной загрузкой. Правая граница в порядковых днях не включается."""
    rows = db.execute("""SELECT starts,ends FROM placement_bookings WHERE code=? AND kind!='cancelled'
                      AND starts<=? AND ends>=? AND id!=?""", (code, end, start, exclude))
    return occupancy_intervals(rows, start, end)


def occupancy_intervals(rows, start, end):
    left = date.fromisoformat(start).toordinal()
    right = date.fromisoformat(end).toordinal() + 1
    events = Counter({left: 0, right: 0})
    for row in rows:
        first, last = row["starts"], row["ends"]
        if last < start or first > end:
            continue
        events[date.fromisoformat(max(first, start)).toordinal()] += 1
        events[date.fromisoformat(min(last, end)).toordinal() + 1] -= 1
    active = 0
    for boundary, delta in sorted(events.items()):
        if left < boundary:
            yield left, boundary, active
        active += delta
        left = boundary


def period_options_from(checks, rows, first, last, today):
    """Остаток на запрошенные даты и ближайшее окно той же длины по одному снимку."""
    start = first.isoformat()
    checks = [c for c in checks if c["ends"] >= start and c["capacity"] is not None and fresh(c, today)]
    if not checks or first < today or first > last:
        return None, None
    # Полуоткрытые интервалы позволяют перейти через границу месяца и не перескочить дырку в сверке.
    left, right = first.toordinal(), last.toordinal() + 1
    covered, minimum, candidate = left, None, None
    previous_end = None
    intervals = iter(occupancy_intervals(rows, start, checks[-1]["ends"]))
    span = next(intervals, None)
    for check in checks:
        lo = date.fromisoformat(check["starts"]).toordinal()
        hi = date.fromisoformat(check["ends"]).toordinal() + 1
        while span and span[1] <= lo:
            span = next(intervals, None)
        while span and span[0] < hi:
            a, b, used = max(span[0], lo), min(span[1], hi), span[2]
            free = check["capacity"] - used
            if a <= covered < right:
                covered = b
                minimum = free if minimum is None else min(minimum, free)
            if covered >= right and minimum and minimum > 0:
                return minimum, None
            if a != previous_end or free <= 0:
                candidate = None
            previous_end = b
            if free > 0 and candidate is None:
                candidate = max(a, left + 1)
            if candidate is not None and b - candidate >= right - left:
                window = (date.fromordinal(candidate), date.fromordinal(candidate + right-left-1))
                return (0 if covered >= right else None), window
            if span[1] > hi:
                break
            span = next(intervals, None)
    return (minimum if covered >= right else None), None


def peak_bookings(db, code: str, start: str, end: str, *, exclude: int = 0) -> int:
    return max((count for _, _, count in occupancy(db, code, start, end, exclude=exclude)), default=0)


def period(start: str, end: str) -> tuple[date, date]:
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        raise ValueError("Укажите обе даты.") from None
    if last < first:
        raise ValueError("Окончание должно быть не раньше начала.")
    return first, last


def report_period(first: date, by_confirmation: bool):
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    field = "confirmed_on" if by_confirmation else "starts"
    status = "kind='booked'" if by_confirmation else "kind IN ('booked','hold')"
    # Поле и условие выбираются из констант выше, обе даты передаются параметрами.
    return (f"SELECT * FROM placement_bookings WHERE {status} AND {field} BETWEEN ? AND ?",  # nosec B608
            (first.isoformat(), last.isoformat()))


class Placements:
    def __init__(self, path: Path):
        self.path = path
        with self.connection() as db:
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            columns = {r["name"] for r in db.execute("PRAGMA table_info(placement_places)")}
            if "venue" not in columns:
                db.execute("ALTER TABLE placement_places ADD COLUMN venue TEXT NOT NULL DEFAULT ''")
                db.execute("""UPDATE placement_places SET venue=trim(substr(title,1,instr(title,' · ')-1))
                              WHERE instr(title,' · ')>0""")
            if "medium" not in columns:
                db.execute("ALTER TABLE placement_places ADD COLUMN medium TEXT NOT NULL DEFAULT 'static'")
            if "capacity" not in columns:
                db.execute("ALTER TABLE placement_places ADD COLUMN capacity INTEGER CHECK(capacity>0)")

            if "role" not in {r["name"] for r in db.execute("PRAGMA table_info(placement_editors)")}:
                db.execute("ALTER TABLE placement_editors ADD COLUMN role TEXT NOT NULL DEFAULT 'manager'")
            bookings = {r["name"] for r in db.execute("PRAGMA table_info(placement_bookings)")}
            if "source" not in bookings:
                # У ранее созданных записей происхождение неизвестно.
                db.execute("ALTER TABLE placement_bookings ADD COLUMN source TEXT CHECK(source IN ('registry','paper'))")
            if "confirmed_on" not in bookings:
                db.execute("ALTER TABLE placement_bookings ADD COLUMN confirmed_on TEXT")
            if "seller" not in bookings:
                db.execute("ALTER TABLE placement_bookings ADD COLUMN seller TEXT")
            if "sale_kopecks" not in bookings:
                db.execute("ALTER TABLE placement_bookings ADD COLUMN sale_kopecks INTEGER CHECK(sale_kopecks>=0)")

            if "request_key" not in bookings:
                db.execute("ALTER TABLE placement_bookings ADD COLUMN request_key TEXT")
                db.execute("ALTER TABLE placement_bookings ADD COLUMN request_digest TEXT")
                db.execute("ALTER TABLE placement_bookings ADD COLUMN created_by TEXT")
                db.execute("CREATE UNIQUE INDEX placement_create_once ON placement_bookings(created_by,request_key)"
                           " WHERE request_key IS NOT NULL")
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='placement_checks'").fetchone():
                db.execute("""CREATE TABLE placement_checks (
                              code TEXT NOT NULL REFERENCES placement_places(code), starts TEXT NOT NULL,
                              ends TEXT NOT NULL, checked_on TEXT NOT NULL, checked_by TEXT, capacity INTEGER,
                              PRIMARY KEY(code,starts), CHECK(starts<=ends), CHECK(capacity>0))""")
                db.execute("""INSERT INTO placement_checks SELECT code,checked_from,checked_to,checked_on,
                              checked_by,CASE WHEN medium='screen' THEN capacity ELSE 1 END FROM placement_places
                              WHERE checked_on IS NOT NULL AND checked_from IS NOT NULL AND checked_to>=checked_from""")

    @contextmanager
    def connection(self, *, write: bool = False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                if write:
                    # Два менеджера одновременно: второй проверяет уже зафиксированное состояние.
                    db.execute("BEGIN IMMEDIATE")
                yield db

    def places(self):
        with self.connection() as db:
            db.execute("BEGIN")
            return checked_places(db, ("title",))

    def has_place(self, code):
        with self.connection() as db:
            return db.execute("SELECT 1 FROM placement_places WHERE code=?", (code,)).fetchone() is not None

    def month_inventory(self, first: date, *, search_start: date | None = None):
        start = (search_start or first).isoformat()
        end = first.replace(day=calendar.monthrange(first.year, first.month)[1]).isoformat()
        with self.connection() as db:
            db.execute("BEGIN")
            places = checked_places(db, ("venue", "title"))
            if search_start:
                # Для ближайшего окна нужны брони и за границей выбранного месяца.
                end = max((c["ends"] for p in places for c in p["checks"]), default=start)
            entries = defaultdict(list)
            for row in db.execute("""SELECT code,starts,ends FROM placement_bookings
                                  WHERE kind!='cancelled' AND starts<=? AND ends>=?""",
                                  (end, start)):
                entries[row["code"]].append(row)
        return places, entries

    def seed(self):
        with self.connection(write=True) as db:
            db.executemany("INSERT OR IGNORE INTO placement_places(code,title,venue) VALUES (?,?,'ДЕПО')", PILOT)
            db.executemany("INSERT OR IGNORE INTO placement_places(code,title,venue,medium) VALUES (?,?,?,'screen')",
                           [(code, f"{venue} · {label}", venue) for code, venue, label in SCREENS])

    def add(self, code: str, title: str, venue: str = "", medium: str = "static"):
        code, title = code.strip().upper(), title.strip()
        venue = venue.strip()
        if not venue and " · " in title:
            venue = title.split(" · ", 1)[0].strip()
        if venue and not title.startswith(venue + " · ") and title:
            title = f"{venue} · {title}"
        if medium not in FORMATS or len(venue) > 80:
            raise ValueError("Проверьте торговый центр и формат рекламы.")
        if not re.fullmatch(r"[А-ЯЁA-Z0-9]+(?:-[А-ЯЁA-Z0-9]+)+", code) or len(code) > 24 or not 3 <= len(title) <= 120:
            raise ValueError("Укажите название и короткий код с дефисом, например ДП-Ф5.")
        with self.connection(write=True) as db:
            try:
                db.execute("INSERT INTO placement_places(code,title,venue,medium) VALUES (?,?,?,?)",
                           (code, title, venue, medium))
            except sqlite3.IntegrityError:
                raise ValueError("Такое место или код уже есть.") from None

    def verify(self, code: str, start: str, end: str, actor: str, today: date, capacity: int | None = None):
        first, last = period(start, end)
        with self.connection(write=True) as db:
            place = db.execute("SELECT medium FROM placement_places WHERE code=?", (code,)).fetchone()
            if not place:
                raise ValueError("Место не найдено.")
            if place["medium"] == "static":
                capacity = 1
            if capacity is None or not 1 <= capacity <= 2**63-1:
                raise ValueError("Укажите целое положительное число мест для роликов.")
            start, end = first.isoformat(), last.isoformat()
            peak = peak_bookings(db, code, start, end)
            if peak > capacity:
                raise ValueError(f"В календаре уже есть {peak} одновременных размещений.")
            overlaps = db.execute("SELECT * FROM placement_checks WHERE code=? AND starts<=? AND ends>=?",
                                  (code, end, start)).fetchall()
            db.execute("DELETE FROM placement_checks WHERE code=? AND starts<=? AND ends>=?", (code, end, start))
            segments = [(code, start, end, today.isoformat(), actor, capacity)]
            for row in overlaps:
                original = (row["checked_on"], row["checked_by"], row["capacity"])
                if row["starts"] < start:
                    segments.append((code, row["starts"], (first - timedelta(days=1)).isoformat(), *original))
                if row["ends"] > end:
                    segments.append((code, (last + timedelta(days=1)).isoformat(), row["ends"], *original))
            db.executemany("INSERT INTO placement_checks(code,starts,ends,checked_on,checked_by,capacity)"
                           " VALUES (?,?,?,?,?,?)", segments)
            # Старые выпуски при откате смогут показать последнюю сверку.
            db.execute("""UPDATE placement_places SET checked_from=?,checked_to=?,checked_by=?,checked_on=?,
                          capacity=CASE WHEN medium='screen' THEN ? ELSE capacity END WHERE code=?""",
                       (start, end, actor, today.isoformat(), capacity, code))

    def entries(self, code: str):
        with self.connection() as db:
            return db.execute("SELECT * FROM placement_bookings WHERE code=? ORDER BY starts, id", (code,)).fetchall()

    def save(self, code: str, start: str, end: str, kind: str, reference: str, actor: str,
             entry_id: int = 0, revision: int = 0, *, today: date | None = None,
             sale: tuple[str | None, int | None] | None = None, guest: bool = False,
             request_key: str = "", legacy_form: bool = False, from_picker: bool = False, transfer: bool = False, paper_gid: str = ""):
        first, last = period(start, end)
        start, end = first.isoformat(), last.isoformat()
        if kind not in STATES or (kind == "cancelled" and not entry_id):
            raise ValueError("Выберите статус размещения.")
        reference = reference.strip()
        if not reference or len(reference) > 100:
            raise ValueError("Укажите короткое название кампании.")
        with self.connection(write=True) as db:
            place = db.execute("SELECT medium,capacity FROM placement_places WHERE code=?", (code,)).fetchone()
            if not place:
                raise ValueError("Место не найдено.")
            digest = None
            if request_key and not entry_id:
                if not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", request_key):
                    raise ValueError("Обновите форму бронирования.")
                payload = [code, start, end, kind, reference, sale]
                if transfer:
                    payload.append("paper")  # Сохраняем совместимость с ключами обычных записей из старых форм.
                if paper_gid:
                    payload.append(paper_gid)
                digest = hashlib.sha256(json.dumps(payload).encode()).hexdigest()
                previous = db.execute("SELECT id,request_digest FROM placement_bookings WHERE created_by=? AND request_key=?",
                                      (actor, request_key)).fetchone()
                if previous:
                    if previous["request_digest"] != digest:
                        raise ValueError("Эта форма уже сохранена. Для новой брони откройте новую форму.")
                    return previous["id"]
            if paper_gid:
                if not transfer or entry_id:
                    raise ValueError("Исходную строку можно перенести только новой записью.")
                existing = db.execute("SELECT booking_id FROM placement_paper_entries WHERE code=? AND gid=?",
                                      (code, paper_gid)).fetchone()
                if existing:
                    raise ValueError("Эту строку уже перенесли. Откройте существующую бронь.")
            elif legacy_form and not entry_id and place["medium"] == "screen":
                if db.execute("""SELECT 1 FROM placement_bookings WHERE code=? AND starts=? AND ends=?
                                 AND kind=? AND reference=? AND actor=?""",
                              (code, start, end, kind, reference, actor)).fetchone():
                    raise ValueError("Такая запись уже есть. Проверьте календарь.")
            current = None
            now = today or date.today()
            if entry_id:
                current = db.execute("SELECT * FROM placement_bookings WHERE id=? AND code=?", (entry_id, code)).fetchone()
                if current is None:
                    raise ValueError("Запись не найдена. Вернитесь в календарь.")
                if guest and (current["seller"] or current["sale_kopecks"] is not None):
                    raise PermissionError("Эту запись может изменить только сотрудник.")
                if current["revision"] != revision:
                    raise RevisionConflict("Запись уже изменилась. Сверьте изменения перед сохранением.")
                dates_changed = (start, end) != (current["starts"], current["ends"])
                if kind != "cancelled" and (dates_changed or current["kind"] == "cancelled"):
                    if first < now and (current["kind"] == "cancelled" or start < current["starts"]
                                        or min(last, now - timedelta(days=1)).isoformat() > current["ends"]):
                        raise ValueError("Новые дни размещения должны начинаться сегодня или позже.")
                    if last >= now:
                        slots, _ = self._period_options(db, code, max(first, now), last, now, exclude=entry_id)
                        if slots is None:
                            raise UnverifiedMove("Новый период не подтверждён сверкой. Исходная запись сохранена.")
                        if slots <= 0:
                            raise ValueError("На новые даты нет свободного места. Исходная запись сохранена.")
            confirming_hold = current is not None and current["kind"] == "hold" and kind == "booked"
            if (not entry_id or confirming_hold) and not transfer:
                if last < now:
                    raise ValueError("Это прошедший период. Для записи с листка отметьте «Переношу запись с бумажного листка».")
                slots, _ = self._period_options(db, code, max(first, now), last, now, exclude=entry_id)
                if slots is None:
                    raise UnverifiedSale(first, last)
                if slots <= 0 and from_picker:
                    raise ValueError("Свободное место на весь период уже не подтверждено. Повторите подбор по датам.")
            if kind != "cancelled":
                if place["medium"] == "static":
                    if peak_bookings(db, code, start, end, exclude=entry_id):
                        raise ValueError("Часть периода уже занята. Выберите другие даты.")
                else:
                    checks = db.execute("SELECT * FROM placement_checks WHERE code=? AND starts<=? AND ends>=?",
                                        (code, end, start)).fetchall()
                    for check in checks:
                        peak = peak_bookings(db, code, max(start, check["starts"]), min(end, check["ends"]), exclude=entry_id)
                        if check["capacity"] is not None and peak >= check["capacity"]:
                            raise ValueError("На часть этих дат все места для роликов заняты.")
            confirmed = now.isoformat() if kind == "booked" else None
            if entry_id:
                db.execute("""UPDATE placement_bookings SET starts=?, ends=?, kind=?, reference=?, actor=?,
                           confirmed_on=CASE WHEN kind='booked' AND ?='booked' THEN confirmed_on ELSE ? END,
                           source=CASE WHEN ? THEN 'paper' ELSE source END,
                           revision=revision+1 WHERE id=?""",
                           (start, end, kind, reference, actor, kind, confirmed, confirming_hold and transfer, entry_id))
            else:
                entry_id = db.execute("""INSERT INTO placement_bookings(code,starts,ends,kind,reference,actor,confirmed_on,
                                      created_by,request_key,request_digest,source) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                                      (code, start, end, kind, reference, actor, confirmed, actor, request_key or None,
                                       digest, "paper" if transfer else "registry")).lastrowid
            # При подтверждении предлагаем автора брони, если он зарегистрирован как менеджер.
            # В старых записях без автора последний редактор может быть другим человеком.
            promoting = kind == "booked" and (current is None or current["kind"] != "booked")
            if promoting and not guest and (sale is None or not sale[0]):
                creator = current["created_by"] if current else actor
                manager = db.execute("SELECT name FROM placement_editors WHERE name=? AND role='manager'",
                                     (creator,)).fetchone()
                if manager and not (current and current["seller"]):
                    amount = sale[1] if sale else current["sale_kopecks"] if current else None
                    sale = (manager["name"], amount)
            if sale is not None:
                db.execute("UPDATE placement_bookings SET seller=?,sale_kopecks=? WHERE id=?", (*sale, entry_id))

            if paper_gid:
                db.execute("INSERT INTO placement_paper_entries VALUES (?,?,?)", (code, paper_gid, entry_id))
            db.execute("""INSERT INTO placement_history
                          (booking_id,revision,actor,old_start,old_end,old_kind,starts,ends,kind)
                          VALUES(?,?,?,?,?,?,?,?,?)""",
                       (entry_id, current["revision"]+1 if current else 1, actor,
                        current["starts"] if current else None, current["ends"] if current else None,
                        current["kind"] if current else None, start, end, kind))
            return entry_id

    def history(self, booking_id):
        with self.connection() as db:
            return db.execute("SELECT * FROM placement_history WHERE booking_id=? ORDER BY revision DESC",
                              (booking_id,)).fetchall()

    def paper_progress(self, month):
        with self.connection() as db:
            skipped = {r[0] for r in db.execute("SELECT code FROM placement_review_skips WHERE month=?", (month,))}
            imported = {r["code"]: r for r in db.execute("""SELECT p.code,p.gid,b.id,b.starts,b.ends,b.kind
                        FROM placement_paper_entries p JOIN placement_bookings b ON b.id=p.booking_id""")}
            return skipped, imported

    def skip_review(self, code, month, skip):
        with self.connection(write=True) as db:
            if skip:
                db.execute("INSERT OR IGNORE INTO placement_review_skips VALUES (?,?)", (code, month))
            else:
                db.execute("DELETE FROM placement_review_skips WHERE code=? AND month=?", (code, month))

    def period_options(self, code: str, first: date, last: date, today: date):
        with self.connection() as db:
            db.execute("BEGIN")
            return self._period_options(db, code, first, last, today)

    @staticmethod
    def _period_options(db, code, first, last, today, *, exclude=0):
        start = first.isoformat()
        if first > last or first < today:
            return None, None
        checks = db.execute("SELECT * FROM placement_checks WHERE code=? AND ends>=? ORDER BY starts",
                            (code, start)).fetchall()
        if not checks:
            return None, None
        rows = db.execute("""SELECT starts,ends FROM placement_bookings WHERE code=? AND kind!='cancelled'
                             AND starts<=? AND ends>=? AND id!=?""", (code, checks[-1]["ends"], start, exclude))
        return period_options_from(checks, rows, first, last, today)

    def free_slots(self, code: str, first: date, last: date, today: date) -> int | None:
        return self.period_options(code, first, last, today)[0]

    def availability(self, code: str, first: date, last: date, today: date) -> str:
        free = self.free_slots(code, first, last, today)
        if free is None:
            return "unknown"
        return "free" if free else "blocked"

    def sales_report(self, first: date, by_confirmation: bool):
        period_sql, dates = report_period(first, by_confirmation)
        with self.connection() as db:
            db.execute("BEGIN")
            # В подзапросе только SQL из report_period, даты передаются отдельно.
            rows = db.execute(f"""SELECT p.venue,p.medium,p.code,p.title,
                         COUNT(CASE WHEN b.kind='booked' THEN 1 END) AS sold,
                         COUNT(CASE WHEN b.kind='booked' AND b.sale_kopecks IS NULL THEN 1 END) AS unpriced,
                         COUNT(CASE WHEN b.kind='hold' THEN 1 END) AS holds
                      FROM placement_places p LEFT JOIN ({period_sql}) b ON b.code=p.code
                      GROUP BY p.code ORDER BY p.venue,p.title""", dates).fetchall()  # nosec B608
            undated = db.execute("""SELECT COUNT(*) FROM placement_bookings
                                WHERE kind='booked' AND confirmed_on IS NULL""").fetchone()[0] if by_confirmation else 0
        return rows, undated

    def sales_lines(self, first: date, by_confirmation: bool, venue: str, metric: str, *, owner: str | None = None):
        period_sql, dates = report_period(first, by_confirmation)
        conditions, params = [], list(dates)
        if owner is not None:
            # Бронь до назначения продавца относится к её автору. Последний редактор владельца не меняет.
            conditions.append("COALESCE(NULLIF(b.seller,''), CASE WHEN b.kind='hold' THEN b.created_by END)=?")
            params.append(owner)
        if venue:
            conditions.append("COALESCE(NULLIF(p.venue, ''), 'Без ТЦ')=?")
            params.append(venue)
        if metric in ("static", "screen"):
            conditions.append("p.medium=?")
            params.append(metric)
        if metric != "all":
            if metric not in ("static", "screen", "sold", "holds", "unpriced"):
                raise ValueError("Неизвестная колонка отчёта.")
            conditions.append("b.kind=?")
            params.append("hold" if metric == "holds" else "booked")
        if metric == "unpriced":
            conditions.append("b.sale_kopecks IS NULL")
        where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
        with self.connection() as db:
            # В where только фиксированные условия выше, все значения передаются через params.
            return db.execute(f"""SELECT p.venue,p.medium,p.code,p.title,b.id,b.reference,b.kind,
                                  b.starts,b.ends,b.confirmed_on,b.actor,b.seller,b.sale_kopecks,b.source
                           FROM ({period_sql}) b JOIN placement_places p ON p.code=b.code{where}
                           ORDER BY p.venue,p.title,b.starts,b.id""", params).fetchall()  # nosec B608

    def issue(self, name: str, role: str = "manager") -> str:
        if role not in ("manager", "admin"):
            raise ValueError("Выберите роль в реестре.")
        name = name.strip()
        if not name or len(name) > 64:
            raise ValueError("Укажите имя менеджера, до 64 символов.")
        key = secrets.token_urlsafe(28)
        with self.connection(write=True) as db:
            db.execute("""INSERT INTO placement_editors(name,digest,role) VALUES (?,?,?)
                          ON CONFLICT(name) DO UPDATE SET digest=excluded.digest, role=excluded.role""",
                       (name, hashlib.sha256(key.encode()).hexdigest(), role))
        return key

    def identity(self, key: str):
        if not key or len(key) > 128:
            return None
        with self.connection() as db:
            return db.execute("SELECT name,role FROM placement_editors WHERE digest=?",
                             (hashlib.sha256(key.encode()).hexdigest(),)).fetchone()

    def editor(self, key: str) -> str | None:
        row = self.identity(key)
        return row["name"] if row else None
