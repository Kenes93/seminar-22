"""Трассы в Langfuse: что уехало за границу и во что это обошлось.

Текст заявки сюда не передаётся. В трассе только то, чего требует приёмка:
номер релиза, пользователь, модель из ответа провайдера, токены, цена и
finish_reason. Запрет app.policy.no_tracing закрывает канал LangSmith;
Langfuse — такой же канал вывоза за границу, поэтому содержимое обращения в
него не кладётся даже тогда, когда политика разрешает клиенту сырой текст.

Без ключей LANGFUSE_* обёртки пустые: сервис работает ровно как раньше, и
локальный прогон на ollama не требует аккаунта.
"""

import os
from contextlib import contextmanager
from pathlib import Path

import yaml
from langfuse import Langfuse, get_client, propagate_attributes

CONFIG = Path(os.getenv("KZ_CONFIG_DIR", "config"))


def on() -> bool:
    """Трассы включены только при обоих ключах: одного Langfuse не хватит."""
    return bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))


def content() -> bool:
    """Писать ли в трассу заявку и ответ.

    Только в прогонах проверок: там заявки выдуманы, настоящих ИИН и
    доходов в них нет. В боевых обращениях содержимое не уезжает за
    границу ни при каких настройках — см. app.policy.no_tracing.
    """
    return os.getenv("LANGFUSE_TRACING_ENVIRONMENT", "") == "evals"


def new_id(seed: str | None = None) -> str:
    """Id обращения он же id трассы: по id из ответа трасса находится в Langfuse.

    Считается всегда, даже без ключей: это чистая функция от seed, клиент ей не
    нужен. seed задан — id детерминированный, и повтор по тому же ключу
    идемпотентности попадает в ту же трассу.
    """
    return Langfuse.create_trace_id(seed=seed) if seed else Langfuse.create_trace_id()


def prices() -> dict:
    """Тарифы с диска. Нет файла — цену в трассу не пишем, но не падаем:
    неизвестная цена хуже отсутствующей только в отчёте, а не в работе."""
    path = CONFIG / "prices.yaml"
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def cost(model: str, used_in: int, used_out: int) -> dict:
    """Во что обошёлся вызов, в долларах. Цена задана за миллион токенов."""
    p = prices().get(model) or prices().get(str(model).split(":")[0])
    if not p:
        return {}
    return {"input": used_in * float(p["input"]) / 1_000_000,
            "output": used_out * float(p["output"]) / 1_000_000}


class Off:
    """Пустышка с теми же методами: код вызова не знает, включены трассы или нет."""

    def update(self, **kw) -> None:
        return None


@contextmanager
def request(id: str, client: str, release: str):
    """Трасса обращения целиком. id трассы — наш id, его же получает клиент.

    user_id и version задаются на всю трассу: по ним в Langfuse отбираются
    обращения одного пользователя и одного релиза, на чём и держится задание 3.
    """
    if not on():
        yield None
        return
    lf = get_client()
    with lf.start_as_current_observation(
            trace_context={"trace_id": id}, as_type="span", name="check"):
        with propagate_attributes(user_id=client, version=release):
            yield lf


@contextmanager
def generation(name: str, model: str):
    """Один вызов модели. model здесь — из конфига, в update придёт из ответа."""
    if not on():
        yield Off()
        return
    with get_client().start_as_current_observation(
            as_type="generation", name=name, model=model) as gen:
        yield gen


def flush() -> None:
    """Дослать накопленное. Нужно при остановке сервиса и в разовых прогонах:
    иначе процесс завершится раньше, чем фоновая отправка успеет уйти."""
    if on():
        get_client().flush()
