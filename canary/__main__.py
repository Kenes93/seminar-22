"""Сравнить новый релиз с основным по правилу stop и, если надо, откатить.

Ошибка — вызов, который закончился не ответом по схеме: 502, отказ
провайдера, таймаут. В трассе у такого вызова level: ERROR, поэтому доля
ошибок считается по трассам, а не по журналу: журнал живёт на поде.
"""

import argparse
import re
import sys
from datetime import datetime, timedelta, timezone

from langfuse import get_client

from app.config import rollout

ROLLOUT = "config/rollout.yaml"


def pull(number: str, env: str, since: datetime) -> list:
    """Вызовы модели этого релиза с момента since, страницами по курсору."""
    lf = get_client()
    out, cursor = [], None
    while True:
        page = lf.api.observations.get_many(
            version=number, type="GENERATION", environment=env,
            from_start_time=since, limit=100, fields="core,basic",
            cursor=cursor)
        out.extend(page.data)
        cursor = getattr(page.meta, "cursor", None)
        if not cursor or not page.data:
            return out


def failed(o) -> bool:
    """Вызов считается ошибкой, если в трассе он помечен уровнем ERROR."""
    level = getattr(o, "level", None)
    return str(getattr(level, "value", level) or "").upper() == "ERROR"


def rate(items: list) -> tuple[int, float]:
    """Сколько вызовов и какая доля из них закончилась ошибкой."""
    if not items:
        return 0, 0.0
    return len(items), sum(1 for o in items if failed(o)) / len(items)


def rollback() -> None:
    """percent: 0 правкой файла. Остальные строки не трогаем: номер релиза
    нужен, чтобы было видно, что именно откатили."""
    from release import ROOT
    path = ROOT / "config" / "rollout.yaml"
    text = path.read_text(encoding="utf-8")
    fixed, n = re.subn(r"^percent:\s*\d+", "percent: 0", text,
                       count=1, flags=re.MULTILINE)
    if not n:
        raise SystemExit(f"{ROLLOUT}: строка percent не найдена, откат вручную")
    path.write_text(fixed, encoding="utf-8")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="canary",
                                description="сравнить новый релиз с основным")
    p.add_argument("--hours", type=float, default=1.0,
                   help="за сколько последних часов смотреть")
    p.add_argument("--env", default="default", help="окружение трасс")
    p.add_argument("--apply", action="store_true",
                   help="при вердикте «стоп» самому поставить percent: 0")
    a = p.parse_args(argv)

    r = rollout()
    number = str(r.get("candidate") or "")
    stable = str(r["stable"])
    percent = int(r.get("percent") or 0)
    if not number or percent == 0:
        print("выката нет: candidate пуст или percent 0 — сравнивать не с чем")
        return 0

    stop = r.get("stop") or {}
    need = int(stop.get("min_requests", 20))
    max_rate = float(stop.get("max_error_rate", 0.10))
    max_worse = float(stop.get("max_worse_than_stable", 0.05))

    since = datetime.now(timezone.utc) - timedelta(hours=a.hours)
    new_n, new_rate = rate(pull(number, a.env, since))
    old_n, old_rate = rate(pull(stable, a.env, since))

    print(f"за последние {a.hours:g} ч, окружение {a.env}")
    print(f"  новый   {number:<14} вызовов {new_n:>4}  ошибок {new_rate:.0%}")
    print(f"  основной {stable:<13} вызовов {old_n:>4}  ошибок {old_rate:.0%}")
    print(f"  правило: не меньше {need} вызовов, ошибок не выше {max_rate:.0%}, "
          f"хуже основного не больше чем на {max_worse:.0%}")

    # Порядок важен: сначала хватает ли данных, иначе первый же неудачный
    # вызов на трёх обращениях даёт 33% и ложный откат.
    if new_n < need:
        print(f"\nждём данных: у нового релиза {new_n} вызовов из {need}")
        return 0

    why = []
    if new_rate > max_rate:
        why.append(f"доля ошибок {new_rate:.0%} выше порога {max_rate:.0%}")
    if new_rate - old_rate > max_worse:
        why.append(f"хуже основного на {new_rate - old_rate:.0%} "
                   f"при допустимых {max_worse:.0%}")
    if not why:
        print("\nпродолжаем: новый релиз в пределах правила")
        return 0

    print("\nстоп: " + "; ".join(why))
    if not a.apply:
        print(f"откат не сделан: запусти с --apply или поставь percent: 0 "
              f"в {ROLLOUT} вручную")
        return 1
    rollback()
    print(f"откат сделан: в {ROLLOUT} стоит percent: 0. "
          f"Перезапуск не нужен, файл читается на каждом обращении")
    return 1


if __name__ == "__main__":
    sys.exit(main())
