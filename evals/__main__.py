"""Проверки релиза на наборе случаев: ловят плохой промпт до выката.

Метка окружения ставится до импорта Langfuse. Иначе сорок прогонов проверок
лягут в те же трассы, что обращения клиентов, и скрипты задания 3 посчитают
их за живых пользователей.
"""

import os

# Проверки ходят к шлюзу своим ключом: у них отдельный бюджет. Иначе прогон на
# сорок вызовов съел бы деньги сервиса, и обращения клиентов встали бы из-за
# того, что кто-то проверял релиз.
if os.getenv("EVALS_GATEWAY_KEY"):
    os.environ["GATEWAY_KEY"] = os.environ["EVALS_GATEWAY_KEY"]

os.environ.setdefault("LANGFUSE_TRACING_ENVIRONMENT", "evals")

import argparse                                        # noqa: E402
import asyncio                                         # noqa: E402
import sys                                             # noqa: E402
from pathlib import Path                               # noqa: E402

import yaml                                            # noqa: E402

import release as releases                             # noqa: E402
from app import trace                                  # noqa: E402
from app.config import rollout                         # noqa: E402
from app.graph import build                            # noqa: E402

CASES = Path(__file__).resolve().parent / "cases.yaml"
PARALLEL = int(os.getenv("EVALS_PARALLEL", "1"))


def number(choice: str) -> str:
    """Какой релиз проверяем. candidate и stable читаются из rollout.yaml."""
    if choice not in ("stable", "candidate"):
        return choice
    got = str(rollout().get(choice) or "")
    if got:
        return got
    if choice == "candidate":
        # Нового релиза нет — проверять нечего, и это не повод краснить PR.
        # Иначе любая правка кода валила бы evals и жгла лимит провайдера.
        print("в config/rollout.yaml пусто поле candidate: нового релиза нет")
        raise SystemExit(0)
    raise SystemExit("в config/rollout.yaml пусто поле stable")


def verdict(case: dict, got: dict) -> str:
    """Пусто — случай прошёл. Иначе строка с тем, что разошлось."""
    return "; ".join(f"{k}: ждали {v!r}, получили {got.get(k)!r}"
                     for k, v in case["expect"].items() if got.get(k) != v)


async def once(graph, case, run, rel, client, gate, pace) -> tuple[bool, str]:
    """Один прогон одного случая через весь граф — так же, как у клиента.

    Меряем агента целиком, а не голую модель: узел validate отклоняет
    черновики, нарушающие правила, и переспрашивает. Без него проверка
    показывала бы результат хуже того, что получает клиент.
    """
    async with gate:
        # Пауза держит нас под лимитом провайдера: у Groq 8000 токенов в
        # минуту, а один прогон съедает около 1300. Без паузы половина
        # случаев проваливается с 429, и проверка меряет лимит, а не агента.
        if pace:
            await asyncio.sleep(pace)
        # Номер трассы считается от релиза, случая и номера прогона: по нему
        # плохой ответ находится в Langfuse, и видно, на каком релизе он был.
        tid = trace.new_id(f"{rel['id']}/{case['id']}#{run}")
        try:
            with trace.request(tid, client, rel["id"]):
                out = await graph.ainvoke({
                    "id": f"{case['id']}#{run}", "client": client,
                    "text": case["text"], "rel": rel, "release": rel["id"]})
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"[:140]
    mark = f" | трасса {tid}" if trace.on() else ""
    for field in ("blocked", "rejected", "broken"):
        if out.get(field):
            return False, f"{field}: {str(out[field])[:120]}{mark}"
    got = out.get("result")
    if not got:
        return False, "агент не вернул решение" + mark
    why = verdict(case, got)
    return (not why), (why + mark if why else "")


async def run_all(cases, runs, rel, client, pace) -> dict:
    """Все случаи по runs прогонов. Возвращает {id: [(прошёл, причина), ...]}."""
    graph = build().compile()
    gate = asyncio.Semaphore(PARALLEL)
    jobs = [(c, r) for c in cases for r in range(1, runs + 1)]
    done = await asyncio.gather(
        *(once(graph, c, r, rel, client, gate, pace) for c, r in jobs))
    out: dict = {}
    for (c, _), res in zip(jobs, done):
        out.setdefault(c["id"], []).append(res)
    return out


def report(cases, results, thresholds) -> int:
    """Таблица по срезам, шаткие случаи, провалы. Код выхода 0 или 1."""
    by_slice: dict = {}
    for c in cases:
        by_slice.setdefault(c["slice"], []).extend(results[c["id"]])

    print(f"{'срез':<12}{'прогонов':>10}{'прошло':>9}{'балл':>8}{'порог':>8}  итог")
    worst = False
    for name in sorted(by_slice):
        runs = by_slice[name]
        good = sum(1 for ok, _ in runs if ok)
        score = good / len(runs)
        limit = float(thresholds.get(name, 0))
        bad = score < limit
        worst = worst or bad
        print(f"{name:<12}{len(runs):>10}{good:>9}{score:>8.2f}{limit:>8.2f}"
              f"  {'НИЖЕ ПОРОГА' if bad else 'ок'}")

    shaky = [c["id"] for c in cases
             if 0 < sum(1 for ok, _ in results[c["id"]] if ok) < len(results[c["id"]])]
    if shaky:
        print("\nшаткие случаи (прошли не все прогоны): " + ", ".join(shaky))
        print("разобрать: либо формулировка двусмысленная, либо агент нестабилен")

    seen, lines = set(), []
    for c in cases:
        for ok, why in results[c["id"]]:
            if not ok and (c["id"], why) not in seen:
                seen.add((c["id"], why))
                lines.append(f"  {c['id']}: {why}")
    if lines:
        print("\nпровалы:")
        print("\n".join(lines))
    return 1 if worst else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="evals", description="проверки релиза")
    p.add_argument("--release", default="stable",
                   help="stable, candidate или номер релиза")
    p.add_argument("--client", default="evals-bot",
                   help="клиент из policy.yaml; mfo-almaty — прогон на локальной модели")
    p.add_argument("--runs", type=int, default=0, help="прогонов на случай")
    p.add_argument("--only", default="",
                   help="номера случаев через запятую: гонять только их")
    p.add_argument("--pace", type=float, default=float(os.getenv("EVALS_PACE", "10")),
                   help="пауза перед вызовом, секунд; 0 — для локальной модели")
    a = p.parse_args(argv)

    spec = yaml.safe_load(CASES.read_text(encoding="utf-8"))
    cases, thresholds = spec["cases"], spec["thresholds"]
    if a.only:
        # Отдельный случай гоняют, когда проверяют исправление: полный набор
        # стоит сорок запросов, а у провайдера их сто в сутки.
        want = {s.strip() for s in a.only.split(",") if s.strip()}
        cases = [c for c in cases if c["id"] in want]
        missing = want - {c["id"] for c in cases}
        if missing:
            raise SystemExit(f"в наборе нет случаев: {', '.join(sorted(missing))}")
    runs = a.runs or int(spec.get("runs", 2))

    rel = releases.verify(number(a.release))
    print(f"релиз {rel['id']}, клиент {a.client}, случаев {len(cases)}, "
          f"прогонов на случай {runs}, пауза {a.pace} с\n")

    results = asyncio.run(run_all(cases, runs, rel, a.client, a.pace))
    code = report(cases, results, thresholds)
    trace.flush()
    return code


if __name__ == "__main__":
    sys.exit(main())
