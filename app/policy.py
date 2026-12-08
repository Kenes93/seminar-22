"""Политика клиентов: кому какие провайдеры разрешены. По умолчанию — запрет."""

import os
from pathlib import Path
from urllib.parse import urlparse

import yaml

CONFIG = Path(os.getenv("KZ_CONFIG_DIR", "config"))
REQUIRED = ("regions", "commercial")


class PolicyError(Exception):
    """Политика непригодна: сервис не должен стартовать."""


class UnknownClient(Exception):
    """Клиента нет в политике. Запрет по умолчанию, это 403."""

# Трейсинг LangChain/LangSmith отправляет состояние графа на свой сервер (США)
# в обход providers.yaml, policy.yaml и нашего журнала. Проверено: в перехват
# попали текст заявки с ИИН и справочник продуктов, в журнале — ни строки.
TRACING = ("LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING", "LANGCHAIN_TRACING",
           "LANGCHAIN_API_KEY", "LANGSMITH_API_KEY")
OFF = ("", "0", "false", "no")


def no_tracing() -> None:
    """Трейсинг включён — сервис не стартует: он вывозит данные мимо политики."""
    on = [v for v in TRACING if os.getenv(v, "").strip().lower() not in OFF]
    if on:
        raise PolicyError(
            "трейсинг отправляет состояние графа на внешний сервер мимо "
            f"policy.yaml и мимо журнала; снимите переменные: {', '.join(on)}")


# region в providers.yaml — объявленный ярлык: провайдер мог написать region: KZ
# с адресом за границей, и политика его пропускала. Теперь ярлык сверяется с хостом.
LOOPBACK = ("localhost", "127.0.0.1", "::1")


def up(value) -> str:
    """Регион к одному виду: kz, ' KZ ' и KZ — это один регион."""
    return str(value or "").strip().upper()


def kz_hosts() -> tuple[str, ...]:
    """Хосты, которым разрешено объявлять region: KZ. Список — в политике."""
    path = CONFIG / "policy.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        raise PolicyError(f"{path}: не читается ({type(e).__name__}: {e})") from e
    extra = data.get("kz_hosts") or []
    if not isinstance(extra, list):
        raise PolicyError(f"{path}: kz_hosts: ожидался список хостов, "
                          f"а не {type(extra).__name__}")
    return LOOPBACK + tuple(str(h).strip().lower() for h in extra)


def kz_mismatch(p: dict, trusted: tuple[str, ...]) -> str:
    """Пусто — адрес подтверждает Казахстан; иначе текст расхождения."""
    if up(p.get("region")) != "KZ":
        return ""
    host = (urlparse(str(p.get("base_url", ""))).hostname or "").lower()
    if host in trusted:
        return ""
    return (f"объявлен region KZ, а хост {host or '—'} не в доверенных "
            f"({', '.join(trusted)})")


def check_regions(provs: dict) -> None:
    """Ярлык KZ не подтверждён адресом — сервис не стартует: конфиг противоречив."""
    trusted = kz_hosts()
    for name, p in provs.items():
        bad = kz_mismatch(p, trusted)
        if bad:
            raise PolicyError(
                f"провайдер {name}: {bad}; исправьте region в providers.yaml "
                f"или внесите хост в kz_hosts в policy.yaml")


def noncommercial(license: str) -> bool:
    """Лицензия без права коммерческого использования."""
    return "-nc" in (license or "").lower()


def clients() -> dict:
    """Политика с диска. Читается при каждом обращении: правка без пересборки."""
    path = CONFIG / "policy.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as e:
        raise PolicyError(f"{path}: не читается ({type(e).__name__}: {e})") from e
    rules = (data or {}).get("clients")
    if not rules:
        raise PolicyError(f"{path}: нет ни одного клиента в блоке clients")
    for name, rule in rules.items():
        if not isinstance(rule, dict):
            raise PolicyError(f"{path}: клиент {name}: ожидался блок с полями "
                              f"{', '.join(REQUIRED)}")
        absent = [k for k in REQUIRED if k not in rule]
        if absent:
            raise PolicyError(f"{path}: клиент {name}: нет полей "
                              f"{', '.join(absent)} (есть: {', '.join(rule) or '—'})")
        if not rule["regions"]:
            raise PolicyError(f"{path}: клиент {name}: regions пустой")
    return rules


def allowed(client: str, provs: dict, rules: dict) -> tuple[list[str], str]:
    """Разрешённые провайдеры в порядке конфига и причина отказа остальным."""
    rule = rules.get(client)
    if rule is None:
        raise UnknownClient(f"клиент {client} не указан в policy.yaml")
    ok, why = [], []
    trusted = kz_hosts()
    regions = [up(r) for r in rule["regions"]]
    for name, p in provs.items():
        bad = kz_mismatch(p, trusted)
        if bad:
            why.append(f"{name}: {bad}")
            continue
        if up(p.get("region")) not in regions:
            why.append(f"{name}: регион {p.get('region')} не разрешён клиенту "
                       f"{client} (разрешены {', '.join(rule['regions'])})")
            continue
        if rule["commercial"] and noncommercial(p.get("license", "")):
            why.append(f"{name}: лицензия {p.get('license')} запрещает "
                       f"коммерческое использование")
            continue
        ok.append(name)
    return ok, "; ".join(why)


if __name__ == "__main__":          # самопроверка: uv run python -m app.policy
    from app.config import providers

    provs, rules = providers(), clients()
    for name in rules:
        print(name, "→", allowed(name, provs, rules))
    try:
        allowed("нет-такого", provs, rules)
    except UnknownClient as e:
        print("неизвестный клиент →", e)