"""Один вызов модели: без своих повторов, с таймаутом и записью в журнал.

Клиент openai по умолчанию повторяет запросы сам, и эти попытки в журнал не
попадают. max_retries=0 — повторы делает граф, и каждая видна в журнале.
"""

import json
import os

from openai import (APIConnectionError, APITimeoutError, InternalServerError,
                    AsyncOpenAI, RateLimitError)

from app import journal, trace
from app.config import prompt_of
from app.schema import RESULT_SCHEMA

TIMEOUT = float(os.getenv("LLM_TIMEOUT", "10"))
RETRY_PAUSE = float(os.getenv("LLM_RETRY_PAUSE", "1"))

# Временные: модель или сеть сейчас не могут, через секунду смогут.
TRANSIENT = (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError)
INSTANT = (APIConnectionError, APITimeoutError)


class Truncated(Exception):
    """Ответ не по схеме: обрезан по max_tokens или отклонён самим провайдером.

    Повтор бессмысленен в обоих случаях, резерв тоже: это 502.
    """


def by_schema(e: Exception) -> bool:
    """Groq со строгой схемой отвечает 400 json_validate_failed, а не обрезкой.
    По типу это обычный BadRequestError, узнать можно только по коду."""
    return "json_validate_failed" in str(e)


def transient(e: Exception) -> bool:
    """Повтор может помочь. Проверяем и тип, и код: 5xx от прокси приходит
    общим APIStatusError, по типу его не узнать."""
    if isinstance(e, TRANSIENT):
        return True
    code = getattr(e, "status_code", None)
    return isinstance(code, int) and (code == 429 or 500 <= code < 600)


def retry_delay(e: Exception) -> float:
    """Сколько ждать перед повтором. Обрыв и таймаут — ноль: ошибка пришла
    мгновенно, пауза только съест дедлайн. 429 и 5xx — пауза, иначе повтор
    вернёт тот же ответ. Чужой Retry-After ограничиваем своим потолком."""
    if isinstance(e, INSTANT):
        return 0.0
    headers = getattr(getattr(e, "response", None), "headers", None) or {}
    try:
        return min(float(headers.get("retry-after", RETRY_PAUSE)), RETRY_PAUSE * 3)
    except (TypeError, ValueError):
        return RETRY_PAUSE


def tuning(name: str, p: dict, rel: dict) -> tuple[str, str, dict]:
    """Что берём из релиза, а что из providers.yaml.

    Релиз описывает один маршрут — тот, чьё имя стоит в поле provider.
    Модели у провайдеров разные (altyn-gemma против openai/gpt-oss-20b),
    поэтому на остальных маршрутах модель и reasoning_effort остаются из
    providers.yaml. Промпт, temperature и max_tokens общие: это то, что
    влияет на ответ одинаково везде.
    """
    params = dict(rel.get("params") or {})
    if name == rel.get("provider"):
        return rel["model"], str(params.pop("reasoning_effort", "none")), params
    params.pop("reasoning_effort", None)
    return p["model"], str(p.get("reasoning_effort", "none")), params


def body(messages, answer: str | None) -> dict:
    """Заявка и ответ для трассы — или пусто, если писать их нельзя."""
    if not trace.content():
        return {}
    out = {"input": messages}
    if answer is not None:
        out["output"] = answer
    return out


def used(r) -> dict:
    """Токены из ответа провайдера. Имена полей — те, что ждёт Langfuse."""
    u = getattr(r, "usage", None)
    if u is None:
        return {}
    return {"input_tokens": u.prompt_tokens,
            "output_tokens": u.completion_tokens,
            "total_tokens": u.total_tokens}


async def ask(id: str, name: str, p: dict, rel: dict, prompt: str, attempt: int,
              timeout: float | None = None, shot: int = 1) -> dict:
    """Спросить одного провайдера. Отдаёт разобранный JSON ответа модели.

    timeout — остаток дедлайна запроса, если он меньше LLM_TIMEOUT: попытка
    должна завершиться сама и записать исход, а не быть оборванной снаружи.
    shot — номер попытки к этому провайдеру внутри одного прохода графа.
    rel — релиз: из него промпт и параметры, из него же номер для журнала.
    """
    model, effort, params = tuning(name, p, rel)
    client = AsyncOpenAI(
        base_url=p["base_url"],
        api_key=os.getenv(p["key_env"], "") or "none",
        timeout=timeout or TIMEOUT,
        max_retries=0,
    )
    with trace.generation("llm", model) as gen:
        return await shoot(client, gen, id, name, p, rel, prompt, model,
                           effort, params, attempt, shot, timeout)


async def shoot(client, gen, id, name, p, rel, prompt, model, effort,
                params, attempt, shot, timeout) -> dict:
    """Сам запрос внутри наблюдения. Вынесен, чтобы не держать весь вызов
    в одном блоке with: так видно, что в трассу пишется на каждом исходе."""
    messages = [{"role": "system", "content": prompt_of(rel)},
                {"role": "user", "content": prompt}]
    try:
        r = await client.chat.completions.create(
            model=model,
            max_tokens=int(params.get("max_tokens", 500)),
            temperature=float(params.get("temperature", 0)),
            reasoning_effort=effort,
            response_format={"type": "json_schema", "json_schema": {
                "name": "decision", "strict": True, "schema": RESULT_SCHEMA}},
            messages=messages,
        )
    except Exception as e:
        gen.update(level="ERROR", status_message=f"{type(e).__name__}: {e}"[:500],
                   metadata={"provider": name, "region": p["region"],
                             "attempt": attempt, "shot": shot,
                             "transient": transient(e)},
                   **body(messages, None))
        journal.write(id, "llm", type(e).__name__, provider=name,
                      region=p["region"], release=rel.get("id"), model=model,
                      attempt=attempt, shot=shot,
                      transient=transient(e), timeout=round(timeout or TIMEOUT, 2))
        if by_schema(e):
            # Схему нарушил сам ответ, а не запрос: повтор и резерв не помогут.
            raise Truncated("модель не дала ответ по схеме: "
                            "json_validate_failed") from e
        raise
    choice = r.choices[0]
    spent = used(r)
    if choice.finish_reason == "length":
        gen.update(model=r.model, usage_details=spent,
                   cost_details=trace.cost(r.model,
                                           spent.get("input_tokens", 0),
                                           spent.get("output_tokens", 0)),
                   level="ERROR",
                   status_message="ответ обрезан по max_tokens",
                   metadata={"finish_reason": choice.finish_reason,
                             "provider": name, "region": p["region"],
                             "max_tokens": params.get("max_tokens")},
                   **body(messages, choice.message.content))
        journal.write(id, "llm", "truncated", provider=name,
                      region=p["region"], release=rel.get("id"), model=model,
                      attempt=attempt, shot=shot)
        raise Truncated("ответ модели обрезан по max_tokens")
    # model берём из ответа провайдера, а не из конфига: так видна подмена.
    gen.update(model=r.model, usage_details=spent,
               cost_details=trace.cost(r.model,
                                       spent.get("input_tokens", 0),
                                       spent.get("output_tokens", 0)),
               metadata={"finish_reason": choice.finish_reason,
                         "provider": name, "region": p["region"],
                         "attempt": attempt, "shot": shot},
               **body(messages, choice.message.content))
    journal.write(id, "llm", "ok", provider=name, region=p["region"],
                  release=rel.get("id"), model=r.model, attempt=attempt,
                  shot=shot, tokens=r.usage.total_tokens)
    return json.loads(choice.message.content)


if __name__ == "__main__":          # самопроверка: uv run python -m app.llm
    import asyncio

    from app.config import providers, release

    prompt = ("Заявка: Ерлан Тулегенов, ИИН 930715300417, доход 320000 тенге, "
              "просит 800000 тенге на 12 месяцев.\n"
              "Справочник: standard — минимальный доход 250000, лимит 1500000, "
              "ставка 0.028 в месяц, сроки 6/12/24.")
    rel = release()
    print("релиз:", rel["id"])
    print(asyncio.run(ask("probe", "local", providers()["local"], rel, prompt, 1)))
    trace.flush()
