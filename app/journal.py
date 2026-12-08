"""Журнал: строка JSON на каждый узел графа и на каждую попытку внутри узла."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

STATE = Path(os.getenv("KZ_STATE_DIR", "state"))


def write(id: str, node: str, outcome: str, **extra) -> None:
    """Дописать строку. Открываем и закрываем файл на каждую запись:
    так строка попадает на диск сразу, даже если процесс следом убьют."""
    STATE.mkdir(parents=True, exist_ok=True)
    row = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "id": id, "node": node, "outcome": outcome, **extra}
    with (STATE / "journal.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")