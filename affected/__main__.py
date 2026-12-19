"""Кого задел релиз: пользователи и id обращений из Langfuse.

Отвечает на вопрос дежурного после отката: «кому успели ответить новым
релизом». Журнал на диске тут не помощник — он лежит на поде, а поды
перезапускают; трассы переживают и перезапуск, и смену пода.
"""

import argparse
import sys

from langfuse import get_client

import release
from app.config import rollout


def pull(number: str, env: str, limit: int) -> list:
    """Все наблюдения этого релиза, страницами по курсору из meta."""
    lf = get_client()
    out, cursor = [], None
    while True:
        page = lf.api.observations.get_many(
            version=number, type="GENERATION", environment=env,
            limit=limit, fields="core,basic", cursor=cursor)
        out.extend(page.data)
        cursor = getattr(page.meta, "cursor", None)
        if not cursor or not page.data:
            return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="affected",
                                description="кого задел релиз")
    p.add_argument("number", nargs="?", default="",
                   help="номер релиза; пусто — candidate из rollout.yaml")
    p.add_argument("--env", default="default",
                   help="окружение трасс: default — обращения клиентов, "
                        "evals — прогоны проверок")
    p.add_argument("--limit", type=int, default=100, help="размер страницы")
    a = p.parse_args(argv)

    number = a.number or str(rollout().get("candidate") or "")
    if not number:
        print("номер релиза не задан и candidate пуст: некого искать")
        return 1
    # Проверяем номер до запроса: опечатка иначе выглядит как «никого не задело».
    try:
        release.load(number)
    except release.ReleaseError as e:
        print(e)
        return 1

    items = pull(number, a.env, a.limit)
    if not items:
        print(f"релиз {number}: обращений не найдено")
        return 0

    # Одно обращение — одна трасса, но вызовов модели в нём может быть
    # несколько: граф переспрашивает модель, когда validate отклонил черновик.
    seen: dict = {}
    for o in items:
        user = o.user_id or "<без пользователя>"
        seen.setdefault(user, set()).add(o.trace_id)

    total = sum(len(v) for v in seen.values())
    print(f"релиз {number}, окружение {a.env}: "
          f"обращений {total}, пользователей {len(seen)}, "
          f"вызовов модели {len(items)}")
    for user in sorted(seen):
        print(f"\n{user}")
        for tid in sorted(seen[user]):
            print(f"  {tid}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
