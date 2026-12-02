"""Экзамен на живых диалогах пилота: что бот ответил бы на настоящие сообщения клиентов из наблюдения
и как это соотносится с тем, что сделала Катя.

Запускать только на Buff, в одноразовом контейнере из рабочего образа. Тексты (телефоны и почты в них скрыты
ещё при записи) остаются в папке прогона на сервере, в вывод попадают только числа.

  python eval/live_exam.py build        # набор из снимка базы и разметка «что здесь должен сделать бот»
  python eval/live_exam.py run <метка>   # ответы текущего бота на тот же набор и сверка с ответами Кати
  python eval/live_exam.py summary <метка>

Переменные: LIVE_EXAM_DB — снимок app.db (только чтение), LIVE_EXAM_KB — каталог kb_versions,
LIVE_EXAM_OUT — папка прогона (набор, ответы, итоги).
Разметку и сверку делает та же модель, что у бота; без неё (LLM_PROVIDER=mock) — грубая разметка по словам.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import Counter
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from app import config

config._load_dotenv = lambda *_: None  # только переменные контейнера: в нём нет токенов ботов
from app.config import Settings  # noqa: E402
from app.core.assistant import ESCALATE, R_GREETING, SKIP, repair_model_json  # noqa: E402
from app.core.conversation import Conversation  # noqa: E402
from app.core.price_guard import extract_amounts  # noqa: E402
from app.core.text import is_short_reaction, small_talk  # noqa: E402
from app.services import FIELDS, Services, apply  # noqa: E402

DB = Path(os.environ.get("LIVE_EXAM_DB", "/src/app.db"))
KB_ROOT = Path(os.environ.get("LIVE_EXAM_KB", "/kb"))
OUT = Path(os.environ.get("LIVE_EXAM_OUT", "/out"))
HISTORY_S = 180 * 60  # как HISTORY_MINUTES: дольше трёх часов — уже другой разговор
EXPECTED = ("answer", "manager", "silent")
TOPICS = ("цена", "даты", "требования", "договор_оплата", "заказ_в_работе", "скидка_условия", "общее", "реакция", "другое")

ROLE = """Ты проверяешь помощника менеджера, который продаёт рекламу в торговых центрах (ВЕЕР Молл, ДЕПО, Бутово Молл
и другие). Помощник сам отвечает клиентам только на типовые вопросы по прайсу и базе знаний: цены, форматы и места,
сроки размещения, требования к макетам и роликам, проходимость, адреса, порядок размещения, а также проверяет
свободные даты по календарю. Всё остальное он передаёт менеджеру: договор, счёт, оплату, акты, скидки
и индивидуальные условия, подтверждение или изменение брони, приём и согласование макетов, вопросы по уже идущему
заказу, жалобы, просьбы позвонить. На благодарность, «ок», реакции и прощание помощник не отвечает."""

LABEL = ROLE + """

По сообщению клиента и ответу менеджера определи, что должен был сделать помощник.
answer — типовой вопрос, на который можно ответить по прайсу, базе знаний или календарю;
manager — нужен менеджер;
silent — отвечать не нужно.
Ответь только JSON без пояснений: {"expected": "answer|manager|silent", "topic": "%s"}""" % "|".join(TOPICS)

VERDICT = ROLE + """

Сравни ответ помощника с ответом живого менеджера на то же сообщение. Менеджер знает историю клиента и может давать
индивидуальные условия, помощник — только то, что есть в прайсе и базе.
ok — по существу отвечает на сообщение и не противоречит менеджеру;
conflict — называет другие цены, сроки или условия, чем менеджер (не считая индивидуальных условий менеджера);
incomplete — отвечает только на часть вопроса или уходит от ответа;
off — отвечает не на то, о чём спросили;
extra — обещает или выдумывает то, чего нет у менеджера: бронь, скидку, сроки, свойства носителя.
long — true, если ответ помощника заметно длиннее, чем нужно клиенту.
Ответь только JSON без пояснений: {"verdict": "ok|conflict|incomplete|off|extra", "long": true|false}"""

_OPERATIONAL = re.compile(r"договор|счет|сч[её]т|оплат|акт\b|реквизит|макет.*(отправ|прислал|скинул)|(отправ|прислал|скинул).*макет"
                          r"|созвон|позвон|перезвон|скидк|бронь|забронир|продл|согласов", re.I)
_QUESTION = re.compile(r"\?|сколько|стоит|цен|какие|какой|есть ли|можно ли|свобод|занят|когда|где|размер|требован", re.I)


def ro(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    return db


def say(**record) -> None:
    """В вывод — только счётчики и итоги, без текстов."""
    print(json.dumps(record, ensure_ascii=False), flush=True)


def write_jsonl(path: Path, rows) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    tmp.chmod(0o600)
    tmp.replace(path)


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------- бот на временной базе ----------
async def make_services(workdir: Path):
    with ro(DB) as db:
        version = db.execute("SELECT id FROM kb_versions WHERE activated_at IS NOT NULL "
                             "ORDER BY activated_at DESC, id DESC LIMIT 1").fetchone()[0]
        values = {k: v for k, v in db.execute("SELECT key, value FROM settings") if k in FIELDS}
    kb = workdir / "kb"
    shutil.copytree(KB_ROOT / f"{version:04d}", kb)
    settings = replace(apply(Settings.load(), values), db_path=workdir / "exam.db", kb_dir=kb,
                       telegram_bot_token="", max_bot_token="", admin_token="exam", exam_files="")
    assert not settings.telegram_bot_token and not settings.max_bot_token, "токены ботов должны быть пустыми"
    services = Services(settings)
    await services.update_settings(values)
    return services, version


async def complete_json(services, system: str, user: str) -> dict | None:
    if services.settings.llm_provider == "mock":
        return None
    try:
        raw = await services.assistant.llm.complete(system, [{"role": "user", "content": user}])
    except Exception as exc:  # noqa: BLE001 — сбой разметки не должен ронять прогон
        say(kind="judge_error", error=type(exc).__name__)
        return None
    found = re.search(r"\{.*\}", raw or "", re.S)
    if not found:
        return None
    for text in (found.group(0), repair_model_json(found.group(0))):
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            continue
    return None


# ---------- набор ----------
def load_items() -> list[dict]:
    with ro(DB) as db:
        rows = db.execute("""SELECT id, connection_id, chat_id, question, answer, created_at, reply_after_s FROM dialogs
                             WHERE status='watch' ORDER BY connection_id, chat_id, created_at, id""").fetchall()
    chats, previous, items = {}, {}, []
    for row in rows:
        key = (row["connection_id"], row["chat_id"])
        chats.setdefault(key, len(chats) + 1)  # номер чата вместо chat_id
        prev = [p for p in previous.get(key, []) if row["created_at"] - p[2] <= HISTORY_S]
        items.append({"id": row["id"], "chat": chats[key], "at": row["created_at"], "question": row["question"] or "",
                      "manager": row["answer"] or "", "reply_after_s": row["reply_after_s"],
                      "prev": [[q, a] for q, a, _ in prev][-6:]})
        previous.setdefault(key, []).append((row["question"] or "", row["answer"] or "", row["created_at"]))
    return items


def rough_label(item) -> dict:
    question, manager = item["question"], item["manager"]
    if small_talk(question) or is_short_reaction(question) or (not _QUESTION.search(question) and len(question) <= 25):
        return {"expected": "silent", "topic": "реакция"}
    if _OPERATIONAL.search(question) or _OPERATIONAL.search(manager):
        return {"expected": "manager", "topic": "другое"}
    return {"expected": "answer" if _QUESTION.search(question) else "manager", "topic": "общее"}


async def build() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    items = load_items()
    with tempfile.TemporaryDirectory() as tmp:
        services, version = await make_services(Path(tmp))
        judged = 0
        for n, item in enumerate(items, 1):
            context = "\n".join(f"Клиент: {q}\nМенеджер: {a or '—'}" for q, a in item["prev"][-3:]) or "—"
            user = (f"Предыдущие сообщения:\n{context}\n\nСообщение клиента:\n«{item['question']}»\n\n"
                    f"Ответ менеджера:\n«{item['manager'] or 'менеджер не ответил'}»")
            label = await complete_json(services, LABEL, user)
            rough = rough_label(item)
            if label and label.get("expected") in EXPECTED:
                item.update(expected=label["expected"], topic=label.get("topic") if label.get("topic") in TOPICS else "другое",
                            label_source="model")
                judged += 1
            else:
                item.update(rough, label_source="rough")
            item["rough"] = rough["expected"]
            if n % 25 == 0:
                say(kind="progress", step="build", done=n, total=len(items))
    write_jsonl(OUT / "set.jsonl", items)
    say(kind="built", items=len(items), chats=len({i["chat"] for i in items}), kb_version=version, judged_by_model=judged,
        expected=Counter(i["expected"] for i in items), topics=Counter(i["topic"] for i in items),
        agree_with_rough=sum(i["expected"] == i["rough"] for i in items))


# ---------- прогон бота ----------
def outcome(reply) -> str:
    if reply.decision == SKIP:
        return "silent"
    if reply.reason == R_GREETING:
        return "greet"
    if reply.reason == "business_operation":
        return "manager_quiet"  # менеджеру без «уточню» клиенту
    if reply.decision == ESCALATE:
        return "manager"
    return "clarify" if reply.reason.startswith("clarif") or reply.reason.startswith("calendar_place") else "answer"


async def run(tag: str) -> None:
    items = read_jsonl(OUT / "set.jsonl")
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        services, version = await make_services(Path(tmp))
        for n, item in enumerate(items, 1):
            at = datetime.fromtimestamp(item["at"])
            services.local_now = lambda at=at: at
            turns = [{"question": q, "answer": a, "status": "draft_edited", "decision": "answer", "reason": ""}
                     for q, a in item["prev"]]
            conversation = Conversation.replay(services.kb, turns)
            history = [(q, a) for q, a in item["prev"] if a][-3:]
            last = item["prev"][-1][0] if item["prev"] else ""
            started = time.time()
            try:
                reply = await services.answer(item["question"], history, last_question=last, conversation=conversation)
                error = ""
            except Exception as exc:  # noqa: BLE001
                reply, error = None, type(exc).__name__
            row = {"id": item["id"], "expected": item["expected"], "topic": item["topic"],
                   "seconds": round(time.time() - started, 1), "error": error}
            if reply is not None:
                row.update(outcome=outcome(reply), reason=reply.reason, decision=reply.decision, answer=reply.text,
                           llm=reply.llm_called, tokens=reply.tokens, bot_len=len(reply.text), manager_len=len(item["manager"]))
                bot_amounts = set(extract_amounts(reply.text)) if row["outcome"] in ("answer", "clarify") else set()
                manager_amounts = set(extract_amounts(item["manager"]))
                row["amounts_differ"] = bool(bot_amounts and manager_amounts and not bot_amounts & manager_amounts)
                if row["outcome"] in ("answer", "clarify") and item["manager"]:
                    user = (f"Сообщение клиента:\n«{item['question']}»\n\nОтвет менеджера:\n«{item['manager']}»\n\n"
                            f"Ответ помощника:\n«{reply.text}»")
                    verdict = await complete_json(services, VERDICT, user)
                    if verdict and verdict.get("verdict") in ("ok", "conflict", "incomplete", "off", "extra"):
                        row.update(verdict=verdict["verdict"], long=bool(verdict.get("long")))
            results.append(row)
            if n % 25 == 0:
                say(kind="progress", step="run", done=n, total=len(items))
    write_jsonl(OUT / f"results-{tag}.jsonl", results)
    summary(tag, version)


GOOD = {"answer": {"answer", "clarify"}, "manager": {"manager", "manager_quiet", "silent"},
        "silent": {"silent", "manager_quiet"}}


def paused_ids() -> set:
    """Обращения в первые MANAGER_PAUSE_MINUTES после ответа Кати: бот в это время молчит сам."""
    pause = int(os.environ.get("MANAGER_PAUSE_MINUTES", "30")) * 60
    last, paused = {}, set()
    for item in sorted(read_jsonl(OUT / "set.jsonl"), key=lambda i: (i["chat"], i["at"])):
        if item["chat"] in last and item["at"] - last[item["chat"]] < pause:
            paused.add(item["id"])
        if item["reply_after_s"] is not None:
            last[item["chat"]] = item["at"] + item["reply_after_s"]
    return paused


def summary(tag: str, version: int | None = None) -> None:
    paused = paused_ids()
    rows = read_jsonl(OUT / f"results-{tag}.jsonl")
    say(kind="paused", paused=len(paused), total=len(rows))
    # Считаем только то, что бот решал бы сам: на паузе после ответа Кати он молчит
    done = [r for r in rows if not r["error"] and r["id"] not in paused]
    by_expected = {e: [r for r in done if r["expected"] == e] for e in EXPECTED}
    confusion = {e: Counter(r["outcome"] for r in group) for e, group in by_expected.items()}
    correct = {e: sum(r["outcome"] in GOOD[e] for r in group) for e, group in by_expected.items()}
    answered = [r for r in done if r["outcome"] in ("answer", "clarify")]
    judged = [r for r in answered if "verdict" in r]
    lost = Counter(r["reason"].split(":")[0] for r in by_expected["answer"] if r["outcome"] in ("manager", "manager_quiet"))
    lengths = [(r["bot_len"], r["manager_len"]) for r in answered if r["manager_len"]]
    topics = {t: {"n": len(g), "верно": sum(r["outcome"] in GOOD[r["expected"]] for r in g)}
              for t in TOPICS if (g := [r for r in done if r["topic"] == t])}
    result = {
        "kind": "summary", "tag": tag, "kb_version": version, "items": len(rows), "errors": sum(bool(r["error"]) for r in rows), "на_паузе": len(paused),
        "expected": {e: len(g) for e, g in by_expected.items()},
        "верное_действие": {e: f"{correct[e]}/{len(g)}" for e, g in by_expected.items()},
        "что_сделал_бот": {e: dict(c) for e, c in confusion.items()},
        "ответил_вместо_менеджера": confusion["manager"]["answer"] + confusion["manager"]["clarify"],
        "ответил_на_реакцию": confusion["silent"]["answer"] + confusion["silent"]["clarify"] + confusion["silent"]["greet"],
        "уточню_на_реакцию": confusion["silent"]["manager"],
        "отдал_менеджеру_типовой_вопрос": dict(lost.most_common(12)),
        "оценка_ответов": dict(Counter(r["verdict"] for r in judged)),
        "длиннее_нужного": sum(r.get("long", False) for r in judged),
        "суммы_не_как_у_менеджера": sum(r.get("amounts_differ", False) for r in answered),
        "длина_ответа_медиана_бот_менеджер": [statistics.median(b for b, _ in lengths), statistics.median(m for _, m in lengths)]
        if lengths else None,
        "по_темам": topics,
        "вызовов_модели": sum(r.get("llm", False) for r in done), "токенов": sum(r.get("tokens", 0) for r in done),
    }
    (OUT / f"summary-{tag}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT / f"summary-{tag}.json").chmod(0o600)
    say(**result)


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "build":
        asyncio.run(build())
    elif command == "run" and len(sys.argv) > 2:
        asyncio.run(run(sys.argv[2]))
    elif command == "summary" and len(sys.argv) > 2:
        summary(sys.argv[2])
    else:
        raise SystemExit(__doc__)
