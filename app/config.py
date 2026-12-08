"""Чтение конфигов с диска. Отдельный модуль, чтобы граф не импортировал сервис."""

import os
from pathlib import Path

import yaml

CONFIG = Path(os.getenv("KZ_CONFIG_DIR", "config"))


def providers() -> dict:
    """Провайдеры читаются при каждом обращении: правка без пересборки."""
    data = yaml.safe_load((CONFIG / "providers.yaml").read_text(encoding="utf-8"))
    if not data or not data.get("providers"):
        raise RuntimeError("config/providers.yaml: нет ни одного провайдера")
    return data["providers"]