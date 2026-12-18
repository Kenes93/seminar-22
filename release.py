"""Релиз под номером: всё, что влияет на ответ модели, и проверка этого до выпуска.

Модуль намеренно не импортирует app: его запускает GitHub Actions, где нет ни
.env, ни ключей, ни локальной модели. Только стандартная библиотека и pyyaml.
"""

import argparse
import hashlib
import sys
from datetime import date, datetime
from pathlib import Path

import yaml

# Пути в релизе записаны от корня репозитория, а не от текущей папки: иначе
# запуск из другого каталога и запуск в Actions ведут себя по-разному.
ROOT = Path(__file__).resolve().parent
RELEASES = ROOT / "releases"

MIN_DAYS = 30          # ближе этого срока к retire_by пора выпускать на новой модели
REQUIRED = ("id", "model", "prompt", "prompt_sha256", "params")


class ReleaseError(Exception):
    """Релиз не читается. Не стектрейс, а понятная строка в логе проверки."""

def digest(path: Path) -> str:
    """sha256 от байтов файла. Именно от байтов: прочитанный и «причёсанный»
    текст даст другой хеш, и проверка будет зелёной локально, красной в CI."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def as_date(value) -> date:
    """retire_by. PyYAML отдаёт date сам, но в кавычках придёт строка."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as e:
        raise ReleaseError(f"retire_by: это не дата ({value!r})") from e

def load(number: str) -> dict:
    """Релиз по номеру. Нужен не только проверке: с шага 5 его зовёт app."""
    path = RELEASES / f"{number}.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ReleaseError(f"релиза {number!r} нет: {path.name}") from e
    except yaml.YAMLError as e:
        raise ReleaseError(f"{path.name}: битый YAML ({type(e).__name__})") from e
    if not isinstance(data, dict):
        raise ReleaseError(
            f"{path.name}: ожидался набор полей, пришло {type(data).__name__}")
    return data


def hashed(r: dict) -> list[tuple[str, str]]:
    """Пары «путь — записанный хеш». Справочник необязателен: его может не быть."""
    pairs = [(r.get("prompt"), r.get("prompt_sha256"))]
    if r.get("catalog"):
        pairs.append((r["catalog"], r.get("catalog_sha256")))
    return [(p, h) for p, h in pairs if p]

def problems(r: dict, number: str) -> list[str]:
    """Все претензии к одному релизу списком. Пустой список — релиз в порядке."""
    missing = [f"нет поля {k}" for k in REQUIRED if k not in r]
    if missing:
        return missing          # дальше проверять нечего: не на чем

    bad = []
    if str(r["id"]) != number:
        bad.append(f"id внутри файла {str(r['id'])!r}, а файл называется {number!r}")

    if "latest" in str(r["model"]).lower():
        bad.append(f"модель {r['model']!r}: под именем с latest провайдер "
                   "подменит модель в любой день")

    for rel, want in hashed(r):
        path = ROOT / rel
        if not path.exists():
            bad.append(f"{rel}: файла нет")
            continue
        got = digest(path)
        if got != str(want):
            bad.append(f"{rel}: файл правили без нового релиза — sha256 "
                       f"{got[:12]}…, в релизе записан {str(want)[:12]}…")

    if "retire_by" not in r:
        bad.append("нет retire_by: не видно, когда пересматривать выбор модели")
    else:
        try:
            left = (as_date(r["retire_by"]) - date.today()).days
        except ReleaseError as e:
            bad.append(str(e))
        else:
            if left < 0:
                bad.append(f"модель снята {-left} дней назад ({as_date(r['retire_by'])})")
            elif left <= MIN_DAYS:
                bad.append(f"до retire_by {left} дней: пора делать релиз на новой модели")
    return bad


def verify(number: str) -> dict:
    """Релиз для работы: загрузить и проверить. Непригодный — исключение.

    Та же проверка, что в CI, но результат нужен не кодом выхода, а
    исключением: сервис обязан не стартовать, а не напечатать строку.
    """
    r = load(number)
    bad = problems(r, number)
    if bad:
        raise ReleaseError(f"релиз {number}: " + "; ".join(bad))
    return r


def check() -> int:
    """Проверить каждый файл в releases/. Код выхода: 0 — всё в порядке, 1 — нет."""
    if not RELEASES.is_dir():
        print(f"нет папки {RELEASES.name}/: релизов не найдено")
        return 1
    files = sorted(RELEASES.glob("*.yaml"))
    if not files:
        print(f"в {RELEASES.name}/ ни одного файла: нечего выпускать")
        return 1

    broken = 0
    for path in files:
        number = path.stem
        try:
            bad = problems(load(number), number)
        except ReleaseError as e:
            bad = [str(e)]
        if bad:
            broken += 1
            print(f"[x] {path.name}")
            for line in bad:
                print(f"    {line}")
        else:
            print(f"[v] {path.name}")

    print(f"релизов: {len(files)}, с ошибками: {broken}")
    return 1 if broken else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="release",
                                description="проверка релизов без вызова модели")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="проверить все файлы в releases/")
    args = p.parse_args(argv)
    return check() if args.cmd == "check" else 2


if __name__ == "__main__":
    sys.exit(main())