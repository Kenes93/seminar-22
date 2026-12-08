"""Один вызов модели: без своих повторов, с таймаутом и записью в журнал.

Клиент openai по умолчанию повторяет запросы сам, и эти попытки в журнал не
попадают. max_retries=0 — повторы делает граф, и каждая видна в журнале.
"""

import json
import os

from openai import (APIConnectionError, APITimeoutError, InternalServerError,
                    AsyncOpenAI, RateLimitError)

from app import journal
from app.schema import RESULT_SCHEMA, SYSTEM

TIMEOUT = float(os.getenv("LLM_TIMEOUT", "10"))
MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "500"))
RETRY_PAUSE = float(os.getenv("LLM_RETRY_PAUSE", "1"))

# Временные: модель или сеть сейчас не могут, через секунду смогут.
TRANSIENT = (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError)
INSTANT = (APIConnectionError, APITimeoutError)


class Truncated(Exception):
    """Ответ обрезан по max_tokens: повторять бессмысленно, это 502."""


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
    


async def ask(id: str, name: str, p: dict, prompt: str, attempt: int,
              timeout: float | None = None, shot: int = 1) -> dict:
    """Спросить одного провайдера. Отдаёт разобранный JSON ответа модели.

    timeout — остаток дедлайна запроса, если он меньше LLM_TIMEOUT: попытка
    должна завершиться сама и записать исход, а не быть оборванной снаружи.
    shot — номер попытки к этому провайдеру внутри одного прохода графа.
    """
    client = AsyncOpenAI(
        base_url=p["base_url"],
        api_key=os.getenv(p["key_env"], "") or "none",
        timeout=timeout or TIMEOUT,
        max_retries=0,
    )
    try:
        r = await client.chat.completions.create(
            model=p["model"],
            max_tokens=MAX_TOKENS,
            reasoning_effort=p.get("reasoning_effort", "none"),
            response_format={"type": "json_schema", "json_schema": {
                "name": "decision", "strict": True, "schema": RESULT_SCHEMA}},
            messages=[{"role": "system", "content": SYSTEM},
                      {"role": "user", "content": prompt}],
        )
    except Exception as e:
        journal.write(id, "llm", type(e).__name__, provider=name,
                      region=p["region"], attempt=attempt, shot=shot,
                      transient=transient(e), timeout=round(timeout or TIMEOUT, 2))
        raise
    choice = r.choices[0]
    if choice.finish_reason == "length":
        journal.write(id, "llm", "truncated", provider=name,
                      region=p["region"], attempt=attempt, shot=shot)
        raise Truncated("ответ обрезан по max_tokens")
    journal.write(id, "llm", "ok", provider=name, region=p["region"],
                  attempt=attempt, shot=shot, tokens=r.usage.total_tokens)
    return json.loads(choice.message.content)


if __name__ == "__main__":          # самопроверка: uv run python -m app.llm
    import asyncio

    from app.config import providers

    prompt = ("Заявка: Ерлан Тулегенов, ИИН 930715300417, доход 320000 тенге, "
              "просит 800000 тенге на 12 месяцев.\n"
              "Справочник: standard — минимальный доход 250000, лимит 1500000, "
              "ставка 0.028 в месяц, сроки 6/12/24.")
    print(asyncio.run(ask("probe", "local", providers()["local"], prompt, 1)))
