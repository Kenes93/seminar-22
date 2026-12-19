"""Сервис МФО «Алтын Кредит»: приём заявок на микрокредит."""

import asyncio
import hashlib
import os
import time
from contextlib import asynccontextmanager, suppress


from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel

import release
from app import journal, policy, trace, worker
from app.config import bucket, providers, release as release_for, rollout
from app.graph import Deadline, Unavailable, build
from app.llm import Truncated

STATE = os.getenv("KZ_STATE_DIR", "state")
MAX_TEXT = 6000
DEADLINE = float(os.getenv("REQUEST_DEADLINE", "30"))
MAX_INFLIGHT = int(os.getenv("MAX_INFLIGHT", "4"))
IDEM_MAX = 200

RUNTIME: dict = {}
# Обращений в работе. Проверка и увеличение идут без await между ними,
# поэтому в asyncio это атомарно и блокировка не нужна.
ACTIVE: set[str] = set()


def idem_id(client: str, key: str) -> str:
    """Один и тот же ключ одного клиента — всегда один и тот же id обращения.

    Связь «ключ → обращение» негде потерять: она не хранится, а вычисляется.
    Поэтому идемпотентность переживает рестарт сервиса, а состояние лежит там
    же, где его ищет обработчик очереди, — в чекпоинтах LangGraph.
    """
    raw = f"{client}\x00{key}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Чекпоинты открываем один раз и держим, пока сервис работает."""
    os.makedirs(STATE, exist_ok=True)
    policy.clients()        # битая политика — сервис не стартует
    providers()             # нет ни одного провайдера — тоже
    policy.check_regions(providers())   # ярлык region: KZ должен совпадать с адресом
    plan = rollout()
    for number in (plan["stable"], plan.get("candidate")):
        if number:
            release.verify(str(number))   # плохой релиз — сервис не стартует
    async with AsyncSqliteSaver.from_conn_string(f"{STATE}/checkpoints.sqlite") as saver:
        RUNTIME["graph"] = build().compile(checkpointer=saver)
        queue = asyncio.create_task(
            worker.loop(RUNTIME["graph"], saver, ACTIVE, MAX_INFLIGHT))
        try:
            yield
        finally:
            # Остановить и дождаться: иначе соединение с sqlite закроется
            # под работающей задачей, и в логах будет мусор при каждом рестарте.
            queue.cancel()
            with suppress(asyncio.CancelledError):
                await queue
            # Фоновая отправка в Langfuse идёт пачками: без этого последние
            # трассы умрут вместе с процессом.
            trace.flush()
    RUNTIME.clear()


app = FastAPI(title="Алтын Кредит", lifespan=lifespan)


class Application(BaseModel):
    client: str
    text: str


@app.get("/health")
def health():
    """Жив ли процесс. Модель тут не проверяется: это разные вопросы."""
    return {"status": "ok", "inflight": len(ACTIVE), "limit": MAX_INFLIGHT}


@app.get("/route")
def route(user: str):
    """Какой релиз получит этот пользователь. Модель не вызывается.

    Нужен, чтобы проверять выкат и откат, не тратя лимит провайдера: тысяча
    пользователей — это тысяча дешёвых запросов к файлу, а не тысяча вызовов
    модели. Корзина в ответе показывает, почему человек попал именно сюда.
    """
    r = rollout()
    number = str(r.get("candidate") or "")
    rel = release_for(user)
    return {
        "user": user,
        "release": rel["id"],
        "candidate": number,
        "percent": int(r.get("percent") or 0),
        "bucket": bucket(user, number) if number else None,
    }


@app.get("/ready")
async def ready():
    """200, если отвечает хотя бы один провайдер в Казахстане, иначе 503."""
    alive = await worker.alive_kz()
    if not alive:
        return JSONResponse({"ready": False, "kz": []}, status_code=503)
    return {"ready": True, "kz": alive}


def reply(id: str, snap):
    """Снимок чекпоинта → ответ клиенту. Общее место для /result и повторов.

    Коды и поля статусов описаны здесь один раз. Иначе /check при повторе
    отвечал бы по своей копии правил, и «обращение заблокировано» в одном
    месте стало бы 451, а в другом — 200 с пустым результатом.
    """
    if snap.values.get("blocked"):
        return JSONResponse({"id": id, "status": "blocked",
                             "error": snap.values["blocked"]}, status_code=451)
    if snap.values.get("broken"):
        return JSONResponse({"id": id, "release": snap.values.get("release", ""),
                             "status": "failed", "error": snap.values["broken"]},
                            status_code=502)
    if snap.values.get("rejected"):
        return JSONResponse({"id": id, "status": "rejected",
                             "error": snap.values["rejected"]}, status_code=422)
    done = snap.values.get("result")
    if done:
        return {"id": id, "status": "done",
                "release": snap.values.get("release", ""), "result": done}
    if snap.next:
        # Прогон не завершён: LangGraph знает, с какого узла продолжать.
        # running было бы ложью: над обращением сейчас никто не работает.
        return JSONResponse({"id": id, "status": "queued", "next": list(snap.next)},
                            status_code=503, headers={"Retry-After": "30"})
    return {"id": id, "status": "running"}


@app.post("/check")
async def check(req: Application,
                key: str | None = Header(None, alias="Idempotency-Key")):
    """Синхронно: ждём агента, но не дольше REQUEST_DEADLINE."""
    if len(req.text) > MAX_TEXT:
        # Отсекаем на входе: до модели такой текст не доходит, id не выдаём.
        return JSONResponse({"error": f"текст длиннее {MAX_TEXT} символов"},
                            status_code=413)
    try:
        rules = policy.clients()
    except policy.PolicyError as e:
        # Политику сломали на ходу: обслуживать некого, но и врать нельзя.
        return JSONResponse({"error": str(e)}, status_code=503,
                            headers={"Retry-After": "60"})
    if req.client not in rules:
        # Запрет по умолчанию. id не выдаём и в журнал не пишем.
        return JSONResponse({"error": f"клиент {req.client} не указан в policy.yaml"},
                            status_code=403)
    rel = release_for(req.client)
    if key is None:
        id = trace.new_id()
    else:
        if not key.strip() or len(key) > IDEM_MAX:
            return JSONResponse(
                {"error": f"Idempotency-Key: ожидалась непустая строка "
                          f"до {IDEM_MAX} символов"}, status_code=400)
        id = trace.new_id(idem_id(req.client, key))
        if id in ACTIVE:
            # Этим обращением уже кто-то занят — другой запрос или обработчик
            # очереди. Второй ainvoke на тот же thread_id испортил бы состояние.
            return JSONResponse({"id": id, "status": "running",
                                 "error": "обращение с этим ключом обрабатывается"},
                                status_code=503, headers={"Retry-After": "5"})
        seen = await RUNTIME["graph"].aget_state({"configurable": {"thread_id": id}})
        if seen and seen.values:
            # Повтор. Отвечаем из чекпоинта: граф не запускаем, в журнал не пишем.
            bad = seen.values.get("blocked") or seen.values.get("rejected")
            done = seen.values.get("result")
            if done and not bad:
                return {"id": id, "release": seen.values.get("release", ""),
                        "result": done}
            return reply(id, seen)
    if len(ACTIVE) >= MAX_INFLIGHT:
        # Очередь к модели бессмысленна: таймаут считается с момента отправки,
        # включая ожидание. Отказываем сразу и без id — обращение не начато.
        return JSONResponse(
            {"error": f"сервис занят: {len(ACTIVE)} из {MAX_INFLIGHT} обращений "
                      f"в работе"}, status_code=503, headers={"Retry-After": "5"})
    cfg = {"configurable": {"thread_id": id}}
    # started — точка отсчёта дедлайна: он принадлежит запросу, не графу.
    # Релиз кладём в состояние: повтор из чекпоинта должен доводиться на том
    # же релизе, на котором начат, а не на том, что выкачен сейчас.
    start = {"id": id, "client": req.client, "text": req.text,
             "started": time.monotonic(), "rel": rel, "release": rel["id"]}
    ACTIVE.add(id)
    try:
        with trace.request(id, req.client, rel["id"]):
            out = await asyncio.wait_for(
                RUNTIME["graph"].ainvoke(start, cfg), timeout=DEADLINE)
    except Truncated as e:
        # Ответ не по схеме: обрезан или отклонён проверкой схемы у провайдера.
        # Это 502, а не 200 с обрезанным JSON: клиент не должен разбирать мусор.
        journal.write(id, "check", "truncated", release=rel["id"])
        return JSONResponse({"id": id, "release": rel["id"], "status": "failed",
                             "error": str(e)}, status_code=502)
    except (Unavailable, Deadline, asyncio.TimeoutError) as e:
        # Прогон остался незавершённым в чекпоинте: его продолжит обработчик.
        journal.write(id, "check", "queued", reason=type(e).__name__)
        return JSONResponse({"id": id, "status": "queued", "error": str(e)},
                            status_code=503, headers={"Retry-After": "30"})
    except asyncio.CancelledError:
        # Сервис останавливают: uvicorn исчерпал timeout-graceful-shutdown и
        # снял наш запрос. Состояние обращения уже в чекпоинте — его доведёт
        # обработчик после подъёма. Отмену сознательно не пробрасываем:
        # иначе клиент получит обрыв соединения вместо 503 с id, а квитанция
        # ему нужнее, чем формально правильное распространение отмены.
        journal.write(id, "check", "cancelled")
        return JSONResponse(
            {"id": id, "status": "queued",
             "error": "сервис останавливается, обращение сохранено"},
            status_code=503, headers={"Retry-After": "30"})
    finally:
        # Без этого id останется в ACTIVE на первой же ошибке, и сервис навсегда
        # останется «занят». Дальше идут только мгновенные проверки без await.
        # discard, а не remove: id мог уже убрать обработчик, и remove уронил бы
        # запрос с KeyError на пустом месте.
        ACTIVE.discard(id)
    if out.get("blocked"):
        return JSONResponse({"id": id, "status": "blocked", "error": out["blocked"]},
                            status_code=451)
    if out.get("broken"):
        # Ответ не по схеме: обрезан или отклонён проверкой схемы у провайдера.
        journal.write(id, "check", "broken", release=out.get("release", ""))
        return JSONResponse({"id": id, "release": out.get("release", ""),
                             "status": "failed", "error": out["broken"]},
                            status_code=502)
    if out.get("rejected"):
        # Провайдер отклонил запрос: повтор не поможет, очередь не нужна.
        journal.write(id, "check", "rejected")
        return JSONResponse({"id": id, "status": "rejected",
                             "error": out["rejected"]}, status_code=422)
    return {"id": id, "release": out.get("release", ""), "result": out["result"]}


@app.get("/result/{id}")
async def result(id: str):
    """Состояние берём из чекпоинта графа, а не из памяти процесса."""
    snap = await RUNTIME["graph"].aget_state({"configurable": {"thread_id": id}})
    if not snap or not snap.values:
        return JSONResponse({"id": id, "status": "unknown"}, status_code=404)
    return reply(id, snap)
