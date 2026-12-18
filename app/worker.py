"""Фоновый обработчик: доводит отложенные обращения до результата.

Источник правды — чекпоинты LangGraph, а не свой реестр: чекпоинт пишет сам
граф на каждом узле, и «не успеть» он не может, в отличие от нашей записи.
"""

import asyncio
import os
import time

import httpx

from app import journal, policy
from app.config import providers

POLL = float(os.getenv("QUEUE_POLL", "5"))
PROBE = float(os.getenv("QUEUE_PROBE_TIMEOUT", "3"))


async def alive_kz() -> list[str]:
    """Провайдеры в Казахстане, которые сейчас отвечают.

    Одна реализация на два места: /ready и обработчик очереди обязаны
    понимать «модель доступна» одинаково, иначе сервис сам себе противоречит.
    """
    alive, trusted = [], policy.kz_hosts()
    for name, p in providers().items():
        if policy.up(p.get("region")) != "KZ" or policy.kz_mismatch(p, trusted):
            continue
        try:
            async with httpx.AsyncClient(timeout=PROBE) as client:
                r = await client.get(f"{p['base_url']}/models")
            if r.status_code == 200:
                alive.append(name)
        except Exception:
            pass
    return alive


async def pending(graph, saver, limit: int = 200) -> list[str]:
    """Обращения, которые ждут продолжения: следующий узел есть, результата нет."""
    ids: list[str] = []
    # Сначала исчерпываем alist и только потом спрашиваем состояние:
    # alist держит блокировку чекпоинтера на всё время генерации, и
    # aget_state внутри этого цикла ждал бы блокировку, которую мы сами
    # же удерживаем — вместе с ним встают все /check и /result.
    async for t in saver.alist(None, limit=limit):
        id = t.config["configurable"]["thread_id"]
        if id not in ids:
            ids.append(id)
    out = []
    for id in ids:
        snap = await graph.aget_state({"configurable": {"thread_id": id}})
        if snap.values.get("result") or not snap.next:
            continue            # завершено: доводить нечего
        if snap.values.get("blocked") or snap.values.get("rejected"):
            continue            # политика или отказ провайдера: повтор не лечит
        out.append(id)
    return out


async def resume(graph, id: str) -> str:
    """Продолжить одно обращение с того узла, где оно встало."""
    cfg = {"configurable": {"thread_id": id}}
    # Дедлайн отсчитываем заново: monotonic считается от старта процесса,
    # и значение из чекпоинта после перезапуска уже ничего не означает.
    await graph.aupdate_state(cfg, {"started": time.monotonic()})
    try:
        out = await graph.ainvoke(None, cfg)
    except asyncio.CancelledError:
        # Сервис останавливают посреди доведения. Обращение остаётся в
        # чекпоинте незавершённым, и его подхватит обработчик после подъёма.
        # Отмену здесь пробрасываем, в отличие от /check: это внутренний код,
        # а не граница запроса — отвечать некому, и цикл обязан умереть сразу.
        journal.write(id, "worker", "cancelled")
        raise
    except Exception as e:
        # Модель могла отвалиться опять — это нормальный исход, не авария.
        journal.write(id, "worker", type(e).__name__, error=str(e)[:200])
        return type(e).__name__
    if out.get("broken"):
        # Окончательный исход: обращение завершено, повторять нечего.
        journal.write(id, "worker", "broken", error=out["broken"][:200])
        return "broken"
    if out.get("result"):
        journal.write(id, "worker", "done", decision=out["result"].get("decision"))
        return "done"
    journal.write(id, "worker", "still_queued")
    return "queued"


async def loop(graph, saver, active: set[str], limit: int) -> None:
    """Пока сервис жив: вернулась модель — доводим отложенные до результата."""
    while True:
        await asyncio.sleep(POLL)
        try:
            if not await alive_kz():
                continue          # модели нет: не жжём попытки и не мусорим в журнал
            free = limit - len(active)
            if free <= 0:
                continue          # лимит занят онлайн-обращениями, подождём
            for id in (await pending(graph, saver))[:free]:
                if id in active:
                    continue      # этим уже занят /check
                active.add(id)
                try:
                    await resume(graph, id)
                finally:
                    active.discard(id)
        except asyncio.CancelledError:
            raise                 # сервис останавливают: уходим немедленно
        except Exception as e:    # одна ошибка не должна убить обработчик навсегда
            journal.write("worker", "worker", type(e).__name__, error=str(e)[:200])
