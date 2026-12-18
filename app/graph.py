"""Граф заявки: load_context → policy → llm → validate → answer.

Это workflow, а не агент: инструменты вызывает код, модель только отвечает.
Маленькая модель вызывает инструменты ненадёжно, и проверять такое нечем.
"""

import asyncio
import json
import os
import time
from typing import TypedDict

from langgraph.graph import END, StateGraph
from openai import BadRequestError

from app import applicant, catalog, journal
from app.config import providers, release
from app.llm import TIMEOUT as LLM_TIMEOUT
from app.llm import Truncated, ask, retry_delay, transient
from app.policy import UnknownClient, allowed, clients, no_tracing
from app.schema import payment

MAX_VALIDATE = 3
STEP_DELAY = float(os.getenv("STEP_DELAY", "0"))
LLM_RETRIES = int(os.getenv("LLM_RETRIES", "1"))
REQUEST_DEADLINE = float(os.getenv("REQUEST_DEADLINE", "30"))
MIN_SHOT = 0.5          # меньше — модель не ответит, а строка в журнале появится


class Unavailable(Exception):
    """Ни один разрешённый провайдер не ответил по временной причине.

    Исключение, а не состояние: LangGraph должен считать прогон
    незавершённым, иначе фоновому обработчику нечего продолжать.
    """


class Deadline(Exception):
    """Время обращения вышло до ответа модели. Продолжит обработчик."""


class State(TypedDict, total=False):
    id: str
    client: str
    text: str
    started: float
    facts: dict
    products: list[dict]
    rules: dict
    missing: list[str]
    candidates: dict[str, str]
    anon_text: str
    anon_map: dict
    anon_error: str
    blocked: str
    rejected: str
    broken: str
    draft: dict
    rel: dict
    release: str
    bad: list[str]
    tries: int
    result: dict


def remaining(s: State) -> float:
    """Остаток дедлайна запроса. Нет started (самопроверка) — считаем, что весь."""
    started = s.get("started")
    if not started:
        return REQUEST_DEADLINE
    return REQUEST_DEADLINE - (time.monotonic() - started)


async def pause():
    """STEP_DELAY: пауза перед узлом, чтобы успеть уронить модель на нужном шаге."""
    if STEP_DELAY:
        await asyncio.sleep(STEP_DELAY)


def build_prompt(s: State, text: str) -> str:
    """Справочник уходит модели текстом: сама она его не запрашивает.

    Текст передаётся отдельно: за границу уходит обезличенный вариант.
    """
    lines = [f"Заявка клиента {s['client']}:", text, ""]
    if s.get("products"):
        lines.append("Справочник продуктов МФО:")
        for p in s["products"]:
            lines.append(
                f"- {p['code']} ({p['name']}): минимальный доход {p['min_income']}, "
                f"лимит {p['max_amount']}, ставка {p['rate_month']} в месяц, "
                f"сроки {p['terms_months']}")
        r = s.get("rules", {})
        lines.append(f"Правила: платёж не больше {r.get('max_payment_share')} дохода, "
                     f"возраст от {r.get('min_age')} до {r.get('max_age')}.")
    else:
        lines.append("Справочник продуктов недоступен.")
    if s.get("bad"):
        lines.append("Предыдущий ответ отклонён: " + "; ".join(s["bad"]) + ". Исправь.")
    return "\n".join(lines)


def fits(s: State) -> list | None:
    """Продукты, которые проходят по фактам заявки. Считает код, не модель.

    None — фактов мало, судить решение модели нельзя.
    [] — фактов хватает, но не проходит ни один продукт.
    """
    f = s.get("facts") or {}
    if any(k not in f for k in ("income", "amount", "term", "age")):
        return None
    r = s.get("rules") or {}
    ok = []
    for p in s.get("products", []):
        if f["income"] < p["min_income"] or f["amount"] > p["max_amount"]:
            continue
        if f["term"] not in p["terms_months"]:
            continue
        if not r.get("min_age", 0) <= f["age"] <= r.get("max_age", 200):
            continue
        pay = payment(f["amount"], f["term"], p["rate_month"])
        if pay > r.get("max_payment_share", 1) * f["income"]:
            continue
        ok.append((p, pay))
    return ok


def business_errors(d: dict, s: State) -> list[str]:
    """Правила, которые модель нарушает чаще всего. Схему проверил сервер модели."""
    errs = []
    products = {p["code"]: p for p in s.get("products", [])}
    if d.get("decision") == "approve":
        p = products.get(d.get("product"))
        if not p:
            errs.append(f"продукта «{d.get('product')}» нет в справочнике")
        else:
            if d.get("amount", 0) > p["max_amount"]:
                errs.append(f"сумма {d['amount']} выше лимита {p['max_amount']}")
            if d.get("term_months") not in p["terms_months"]:
                errs.append(f"срок {d.get('term_months')} не из {p['terms_months']}")
    # Арифметику считает код: модель делила сумму займа на доход вместо платежа.
    good = fits(s)
    if good:
        p, pay = good[0]
        if d.get("decision") != "approve":
            errs.append(f"продукт {p['code']} проходит по заявке: платёж {pay} "
                        f"при доходе {s['facts']['income']}; одобряй его или "
                        f"назови конкретную причину отказа")
    elif good == [] and d.get("decision") == "approve":
        errs.append("по фактам заявки ни один продукт справочника не проходит")
    reason = d.get("reason", "")
    if len(reason) < 10:
        errs.append("причина пустая")
    if len(reason) > 400:
        errs.append(f"причина {len(reason)} символов: клиенту нужен короткий "
                    f"ответ, а не рассуждение")
    if "$" in reason:
        errs.append("в причине остались служебные символы разметки")
    table = s.get("anon_map") or {}
    if table:
        from app import anon
        left = anon.residue(anon.unmask(reason, table))
        if left:
            errs.append(f"метки переписаны и не раскрылись: {left[:2]}; "
                        f"вставляй их в текст ровно как в заявке")
    return errs


async def load_context(s: State) -> dict:
    await pause()
    facts = applicant.parse(s["text"])
    got = catalog.load(s["id"])
    if not got["ok"]:
        return {"facts": facts, "products": [], "rules": {},
                "missing": [got["missing"]]}
    return {"facts": facts, "products": got["products"],
            "rules": got["rules"], "missing": []}


async def policy(s: State) -> dict:
    """Кому можно отдать данные этого клиента. Запрет по умолчанию."""
    await pause()
    try:
        cand, why = allowed(s["client"], providers(), clients())
    except UnknownClient as e:
        cand, why = {}, str(e)
    journal.write(s["id"], "policy", "ok" if cand else "blocked",
                  client=s["client"], candidates=cand, rejected=why)
    if not cand:
        return {"candidates": {}, "blocked": why}
    return {"candidates": cand, "blocked": ""}


async def anonymize(s: State) -> dict:
    """Обезличить текст, если клиенту разрешена обезличенная заграница.

    Движок и spaCy-модель грузятся здесь, а не при старте сервиса:
    клиентам без anonymized они не нужны. Любая ошибка — состояние,
    а не исключение: обращение должно дойти до KZ-провайдера, просто
    без заграницы в резерве.
    """
    await pause()
    if "anonymized" not in (s.get("candidates") or {}).values():
        return {}
    try:
        from app import anon          # импорт здесь: нет Presidio — нет заграницы
        text, table = anon.apply(s["text"])
    except (Exception, SystemExit) as e:   # sys.exit внутри spaCy — тоже отказ
        journal.write(s["id"], "anonymize", type(e).__name__,
                      error=str(e)[:200])
        return {"anon_error": f"{type(e).__name__}: {e}"}
    journal.write(s["id"], "anonymize", "ok", labels=sorted(table))
    return {"anon_text": text, "anon_map": table, "anon_error": ""}


async def llm(s: State) -> dict:
    """Провайдеры по порядку, у каждого 1 + LLM_RETRIES попыток.

    Повторяем только временные ошибки: неверный ключ и отклонённый запрос
    повтор не лечит. Ошибка провайдера возвращается состоянием, а не
    исключением: клиенту нужен id, и /result потом должен объяснить, что стало.
    """
    await pause()
    attempt = s.get("tries", 0) + 1
    # Релиз кладёт в состояние сервис. Своё чтение — для прогонов без него
    # (самопроверка графа) и для старых чекпоинтов, созданных до релизов.
    rel = s.get("rel") or release(s.get("client", ""))
    why, last, need = "", None, []
    for name in s["candidates"]:
        provs = providers()
        try:
            ok, why = allowed(s["client"], provs, clients())
        except UnknownClient as e:
            return {"blocked": str(e)}
        if name not in ok:
            journal.write(s["id"], "policy", "blocked", client=s["client"],
                          provider=name, attempt=attempt, rejected=why)
            continue
        body = s["text"]
        if ok[name] != "raw":
            body = s.get("anon_text") or ""
            if not body:
                why_anon = s.get("anon_error") or "анонимизатор не готов"
                need.append(f"{name}: разрешён только обезличенный текст, "
                            f"{why_anon}")
                journal.write(s["id"], "llm", "need_anonymizer",
                              provider=name, attempt=attempt,
                              mode=ok[name], error=why_anon[:200])
                continue
            journal.write(s["id"], "llm", "sent_abroad", provider=name,
                          region=provs[name].get("region"), attempt=attempt,
                          text=body)
        for shot in range(1, 2 + LLM_RETRIES):
            left = remaining(s)
            if left < MIN_SHOT:
                journal.write(s["id"], "llm", "no_time", provider=name,
                              attempt=attempt, shot=shot, left=round(left, 2))
                raise Deadline("дедлайн запроса истёк до ответа модели")
            try:
                draft = await ask(s["id"], name, provs[name], rel,
                                  build_prompt(s, body), attempt,
                                  min(LLM_TIMEOUT, left), shot)
            except Truncated as e:
                # Ответ не по схеме. Ни повтор, ни резервный провайдер не
                # помогут: дело не в сети, а в самом ответе. Возвращаем
                # состоянием, а не исключением, иначе обращение остаётся в
                # чекпоинте незавершённым и обработчик очереди повторяет его
                # бесконечно, каждый раз с тем же исходом.
                return {"broken": str(e), "release": rel["id"]}
            except Exception as e:
                last = e
                if not transient(e) or shot > LLM_RETRIES:
                    break         # повтор не поможет или попытки кончились
                delay = min(retry_delay(e), max(remaining(s) - MIN_SHOT, 0))
                if delay:
                    await asyncio.sleep(delay)
                continue
            return {"draft": draft, "release": rel["id"]}
    if last is None:
        if need:
            return {"blocked": "; ".join(need)}
        return {"blocked": "перед попыткой политика не разрешила ни одного "
                           f"провайдера: {why}"}
    if isinstance(last, BadRequestError):
        # Провайдер отклонил сам запрос: повтор и резерв не помогут, это 422.
        return {"rejected": f"{type(last).__name__}: {last}"}
    raise Unavailable(f"{type(last).__name__}: {last}") from last


async def validate(s: State) -> dict:
    """Не прошло бизнес-правило — отправляем модель на повтор, не больше трёх раз."""
    await pause()
    bad = business_errors(s.get("draft") or {}, s)
    tries = s.get("tries", 0) + 1
    journal.write(s["id"], "validate", "ok" if not bad else "; ".join(bad),
                  attempt=tries)
    return {"tries": tries, "bad": bad}


async def answer(s: State) -> dict:
    """Код дописывает то, что модели не доверяем: платёж и missing."""
    await pause()
    d = dict(s.get("draft") or {})
    table = s.get("anon_map") or {}
    left = []
    if table:
        from app import anon
        d = anon.unmask(d, table)
        left = anon.residue(d.get("reason", ""))
        if left:
            # Повторы не помогли: клиенту нельзя отдать текст с мусором.
            d["reason"] = anon.scrub(d["reason"])
            journal.write(s["id"], "answer", "residue", found=left[:3])
    missing = list(s.get("missing") or [])
    if left:
        missing.append("часть обезличенных данных не удалось вернуть в текст")
    if not s.get("products"):
        # Справочника нет — ни продукт, ни ставку называть нельзя.
        d["product"], d["decision"] = "none", "need_docs"
    if s.get("bad"):
        missing.append("правила не выполнены: " + "; ".join(s["bad"]))
        d["decision"] = "need_docs"
    found = next((p for p in s.get("products", [])
                  if p["code"] == d.get("product")), None)
    d["monthly_payment"] = (
        payment(d.get("amount", 0), d.get("term_months", 0), found["rate_month"])
        if found and d.get("decision") == "approve" else 0)
    d["missing"] = missing
    journal.write(s["id"], "answer", "ok", decision=d.get("decision"))
    return {"result": d}


def after_policy(s: State) -> str:
    """Политика никого не разрешила — обращение дальше не идёт."""
    return END if s.get("blocked") else "anonymize"


def after_validate(s: State) -> str:
    if s.get("bad") and s.get("tries", 0) < MAX_VALIDATE:
        return "llm"
    return "answer"


def after_llm(s: State) -> str:
    """Нет черновика — проверять нечего: политика или отказ провайдера."""
    if s.get("blocked") or s.get("rejected") or s.get("broken"):
        return END
    return "validate"


def build() -> StateGraph:
    no_tracing()
    g = StateGraph(State)
    for name, fn in (("load_context", load_context), ("policy", policy),
                     ("anonymize", anonymize), ("llm", llm),
                     ("validate", validate), ("answer", answer)):
        g.add_node(name, fn)
    g.set_entry_point("load_context")
    g.add_edge("load_context", "policy")
    g.add_conditional_edges("policy", after_policy,
                            {"anonymize": "anonymize", END: END})
    g.add_edge("anonymize", "llm")
    g.add_conditional_edges("llm", after_llm,
                            {"validate": "validate", END: END})
    g.add_conditional_edges("validate", after_validate,
                            {"llm": "llm", "answer": "answer"})
    g.add_edge("answer", END)
    return g


if __name__ == "__main__":          # самопроверка: uv run python -m app.graph
    import uuid

    graph = build().compile()
    start = {"id": uuid.uuid4().hex[:6], "client": "mfo-almaty",
     "text": "Ерлан Тулегенов, ИИН 930715300417, 33 года, доход 320000 тенге "
             "в месяц, просит 800000 тенге на 12 месяцев."}
    print("id:", start["id"])
    out = asyncio.run(graph.ainvoke(start))
    print(json.dumps(out["result"], ensure_ascii=False, indent=2))
