"""Чтение конфигов с диска. Отдельный модуль, чтобы граф не импортировал сервис."""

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


def release(user: str = "") -> dict:
    """Релиз для этого пользователя. Пока всем один: выкат появится в задании 3."""
    return load_release(str(rollout()["stable"]))


def prompt_of(r: dict) -> str:
    """Промпт читается с диска по пути из релиза, а не держится в памяти:
    подмена файла ловится на живом сервисе, а не только в CI."""
    return (REPO / r["prompt"]).read_text(encoding="utf-8")
