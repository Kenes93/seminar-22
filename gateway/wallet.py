"""Бухгалтерия шлюза: чей ключ, сколько можно, сколько стоил вызов.

Ни FastAPI, ни сети здесь нет: остаток и цену можно посчитать и проверить,
не поднимая шлюз. Маршрут живёт отдельно, в gateway/app.py.
"""

import hashlib
import hmac
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
BUDGETS = ROOT / "config" / "budgets.yaml"
PRICES = ROOT / "config" / "prices.yaml"


def rules() -> dict:
    """Файл бюджетов целиком. Читается на каждом запросе, а не при старте:
    иначе стоп-кран требовал бы перезапуска шлюза, то есть переставал быть
    стоп-краном."""
    data = yaml.safe_load(BUDGETS.read_text(encoding="utf-8")) or {}
    if not data.get("clients"):
        raise RuntimeError("config/budgets.yaml: ни одного клиента")
    return data


def whose(key: str, data: dict) -> str | None:
    """Чей это ключ, или None. Сравниваются хеши: самого ключа в репозитории
    нет. compare_digest, а не ==, чтобы по времени ответа нельзя было
    подбирать хеш посимвольно."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    for name, client in data["clients"].items():
        if hmac.compare_digest(str(client.get("key_sha256", "")), digest):
            return name
    return None


def ledger(data: dict) -> Path:
    """Путь к файлу трат. Лежит в state/, а это .gitignore: траты — состояние,
    а не конфиг."""
    return ROOT / str(data.get("spend_file", "state/spend.json"))


def spent(data: dict) -> dict:
    """Сколько уже потрачено, по клиентам. Файла нет — ещё ничего."""
    path = ledger(data)
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def add(data: dict, client: str, usd: float) -> float:
    """Записать трату, вернуть новый итог.

    Пишем во временный файл и подменяем: падение посреди записи иначе оставило
    бы обрезанный JSON, и при следующем старте счётчик обнулился бы — то есть
    бюджет чинился бы падением шлюза.
    """
    path = ledger(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    totals = spent(data)
    totals[client] = round(totals.get(client, 0.0) + usd, 10)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(totals, indent=2), encoding="utf-8")
    tmp.replace(path)
    return totals[client]


def cap(data: dict, client: str) -> float:
    """Потолок с учётом запаса: цену вызова знаешь только после вызова, и без
    запаса последний вызов всегда перескакивал бы бюджет."""
    budget = float(data["clients"][client].get("budget_usd", 0))
    return budget * (1 - float(data.get("reserve", 0)))


def left(data: dict, client: str) -> float:
    """Сколько ещё можно потратить."""
    return cap(data, client) - spent(data).get(client, 0.0)


def cost(model: str, usage: dict) -> float:
    """Цена вызова по config/prices.yaml, в долларах.

    Модель берётся из ответа провайдера, а не из запроса: провайдер может
    подменить. Нет строки с тарифом — ноль, и шлюз пометит это в журнале.
    """
    prices = yaml.safe_load(PRICES.read_text(encoding="utf-8")) or {}
    p = prices.get(model)
    if not p:
        return 0.0
    got_in = int(usage.get("prompt_tokens", 0))
    got_out = int(usage.get("completion_tokens", 0))
    return got_in / 1e6 * float(p["input"]) + got_out / 1e6 * float(p["output"])

def priced(model: str) -> bool:
    """Есть ли тариф на эту модель. Отличает «бесплатно» от «не знаем цену»:
    во втором случае бюджет не расходуется и никогда не кончится."""
    prices = yaml.safe_load(PRICES.read_text(encoding="utf-8")) or {}
    return model in prices