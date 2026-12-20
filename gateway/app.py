"""Шлюз к моделям: единственное место, где лежит ключ провайдера.

Через шлюз ходит только Groq. Локальная ollama остаётся напрямую: ключа у неё
нет, денег она не стоит, и прятать там нечего.

Формат запросов и ответов — как у OpenAI, один в один. Поэтому агенту хватает
поменять адрес и ключ: клиентская библиотека та же.
"""

import asyncio
import json
import os
import time

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from gateway import wallet

UPSTREAM = os.getenv("GATEWAY_UPSTREAM", "https://api.groq.com/openai/v1").rstrip("/")
KEY_ENV = os.getenv("GATEWAY_UPSTREAM_KEY_ENV", "GROQ_API_KEY")
PORT = int(os.getenv("GATEWAY_PORT", "8088"))
TIMEOUT = float(os.getenv("GATEWAY_TIMEOUT", "60"))
LOG = wallet.ROOT / "state" / "gateway.jsonl"

# Две проверки до первого запроса, а не при нём: шлюз без ключа провайдера или
# нацеленный сам на себя бесполезен, и узнать об этом надо при старте.
if f":{PORT}" in UPSTREAM or "/v1" == UPSTREAM:
    raise RuntimeError(f"GATEWAY_UPSTREAM={UPSTREAM} указывает на сам шлюз: "
                       f"получился бы бесконечный круг")
if not os.getenv(KEY_ENV):
    raise RuntimeError(f"нет переменной {KEY_ENV}: шлюзу нечем ходить к провайдеру")

app = FastAPI(title="шлюз к моделям")
money = asyncio.Lock()


def note(**fields) -> None:
    """Журнал шлюза: по строке на каждое решение, включая отказы.

    Отказ тоже строка, а не тишина: иначе «вызова не было» и «шлюз молча упал»
    выглядели бы одинаково.
    """
    LOG.parent.mkdir(parents=True, exist_ok=True)
    fields["at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(fields, ensure_ascii=False) + "\n")


def refuse(status: int, kind: str, message: str) -> JSONResponse:
    """Отказ в формате ошибок OpenAI: клиентская библиотека разберёт его сама
    и покажет текст, а не «неизвестный ответ от сервера»."""
    return JSONResponse({"error": {"type": kind, "message": message}},
                        status_code=status)


@app.get("/health")
def health():
    """Жив ли шлюз и куда он ходит. Ключ провайдера тут не показывается."""
    return {"status": "ok", "upstream": UPSTREAM}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    key = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
    rules = wallet.rules()
    client = wallet.whose(key, rules) if key else None

    if not client:
        note(client=None, outcome="unknown_key")
        return refuse(401, "invalid_api_key", "ключ шлюза не опознан")

    # Стоп-кран проверяется раньше денег: выключенный ключ не должен работать
    # даже с полным бюджетом.
    if not rules["clients"][client].get("enabled", False):
        note(client=client, outcome="disabled")
        return refuse(403, "key_disabled",
                      f"ключ {client} выключен в config/budgets.yaml")

    rest = wallet.left(rules, client)
    if rest <= 0:
        done = wallet.spent(rules).get(client, 0.0)
        note(client=client, outcome="no_budget", spent=round(done, 8))
        return refuse(402, "budget_exhausted",
                      f"бюджет {client} исчерпан: потрачено {done:.6f} из "
                      f"{wallet.cap(rules, client):.6f} доллара")

    # Тело пересылается как есть: схема ответа, reasoning_effort, max_tokens —
    # это дело релиза, шлюз в него не лезет.
    body = await request.body()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as http:
            upstream = await http.post(
                f"{UPSTREAM}/chat/completions", content=body,
                headers={"authorization": f"Bearer {os.environ[KEY_ENV]}",
                         "content-type": "application/json"})
    except httpx.HTTPError as e:
        note(client=client, outcome="upstream_error", error=type(e).__name__)
        return refuse(502, "upstream_error",
                      f"провайдер недоступен: {type(e).__name__}")

    # Неуспех провайдера пересылается как есть и денег не стоит: платим за
    # ответы, а не за попытки.
    if upstream.status_code != 200:
        note(client=client, outcome="upstream_status", status=upstream.status_code)
        try:
            return JSONResponse(upstream.json(), status_code=upstream.status_code)
        except ValueError:
            return refuse(upstream.status_code, "upstream_status",
                          upstream.text[:500])

    answer = upstream.json()
    usage = answer.get("usage") or {}
    model = answer.get("model") or ""
    usd = wallet.cost(model, usage)

    # Замок на чтение-изменение-запись: сервис держит до четырёх обращений
    # разом, и без него одна трата потерялась бы.
    async with money:
        total = wallet.add(rules, client, usd)

    note(client=client, outcome="ok", model=model,
         input_tokens=usage.get("prompt_tokens"),
         output_tokens=usage.get("completion_tokens"),
         usd=round(usd, 8), spent=round(total, 8),
         tariff="есть" if wallet.priced(model) else "НЕИЗВЕСТЕН")
    return JSONResponse(answer)