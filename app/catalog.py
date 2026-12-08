"""Инструмент: справочник продуктов МФО. Цены и лимиты даёт код, не модель.

Справочник читается на каждом обращении: подменили файл — агент это заметил.
"""

import os
from pathlib import Path

import yaml

from app import journal

DATA = Path(os.getenv("KZ_DATA_DIR", "data"))
TRIES = 3


def load(id: str) -> dict:
    """Продукты и правила МФО. Три попытки, потом честный отказ.

    {"ok": True, "products": [...], "rules": {...}} либо
    {"ok": False, "missing": "..."} — текст для поля missing в ответе.
    """
    last = ""
    for attempt in range(1, TRIES + 1):
        try:
            if os.getenv("TOOL_FAIL") == "1":
                raise RuntimeError("TOOL_FAIL=1: инструмент отвечает ошибкой")
            data = yaml.safe_load((DATA / "products.yaml").read_text(encoding="utf-8"))
            products, rules = data["products"], data["rules"]
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            journal.write(id, "load_context", last, attempt=attempt)
            continue
        journal.write(id, "load_context", "ok", attempt=attempt, products=len(products))
        return {"ok": True, "products": products, "rules": rules}
    return {"ok": False, "missing": f"справочник продуктов недоступен ({last})"}


if __name__ == "__main__":          # самопроверка: uv run python -m app.catalog
    print(load("probe"))