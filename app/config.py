"""Чтение конфигов с диска. Отдельный модуль, чтобы граф не импортировал сервис."""

import hashlib
import os
from pathlib import Path

import yaml
from release import ROOT as REPO
from release import load as load_release

CONFIG = Path(os.getenv("KZ_CONFIG_DIR", "config"))


def providers() -> dict:
    """Провайдеры читаются при каждом обращении: правка без пересборки."""
    data = yaml.safe_load((CONFIG / "providers.yaml").read_text(encoding="utf-8"))
    if not data or not data.get("providers"):
        raise RuntimeError("config/providers.yaml: нет ни одного провайдера")
    return data["providers"]


def rollout() -> dict:
    """Что сейчас выкатывается. Читается при каждом обращении: откат — правка файла."""
    data = yaml.safe_load((CONFIG / "rollout.yaml").read_text(encoding="utf-8"))
    if not data or not data.get("stable"):
        raise RuntimeError("config/rollout.yaml: не указан stable")
    return data


def bucket(user: str, number: str) -> int:
    """Корзина пользователя от 0 до 99 для этого релиза.

    sha256, а не встроенный hash(): тот солится при каждом запуске, и после
    перезапуска сервиса человек уехал бы на другой релиз. Номер релиза внутри
    хэша нужен, чтобы каждый новый выкат первыми получали разные люди, а не
    одни и те же подопытные.
    """
    h = hashlib.sha256(f"{user}{number}".encode("utf-8")).hexdigest()
    return int(h, 16) % 100


def release(user: str = "") -> dict:
    """Релиз для этого пользователя: новый, если он попал в выкат, иначе основной.

    Сравнение строгое, bucket < percent. При percent: 0 в выкат не попадает
    никто, и откат — это правка одной цифры в файле, без перезапуска.
    """
    r = rollout()
    number = str(r.get("candidate") or "")
    percent = int(r.get("percent") or 0)
    if number and bucket(user, number) < percent:
        return load_release(number)
    return load_release(str(r["stable"]))


def prompt_of(r: dict) -> str:
    """Промпт читается с диска по пути из релиза, а не держится в памяти:
    подмена файла ловится на живом сервисе, а не только в CI."""
    return (REPO / r["prompt"]).read_text(encoding="utf-8")
