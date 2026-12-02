"""Отправить обращение в ваш сервис и показать ответ целиком.

    uv run python -m scripts.send <client> <файл.txt> [--n 20] [--key K] [--times 20]

<файл.txt>  текст обращения (UTF-8), уходит в поле "text"
--n N       N одинаковых обращений одновременно (К15, нагрузка)
--key K     заголовок Idempotency-Key (К18)
--times K   склеить текст K раз (К14: слишком длинный текст)
--url URL   адрес сервиса, по умолчанию http://localhost:8000

Это инструмент проверки, а не часть сервиса: тело запроса — {"client": ..., "text": ...}.
"""

import argparse
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("client")
p.add_argument("file")
p.add_argument("--n", type=int, default=1)
p.add_argument("--key")
p.add_argument("--times", type=int, default=1)
p.add_argument("--url", default="http://localhost:8000")
a = p.parse_args()

text = Path(a.file).read_text(encoding="utf-8") * a.times
data = json.dumps({"client": a.client, "text": text}, ensure_ascii=False).encode("utf-8")
lock = threading.Lock()


def send(i: int) -> None:
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if a.key:
        headers["Idempotency-Key"] = a.key
    req = urllib.request.Request(a.url + "/check", data, headers)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            status, body, retry = r.status, r.read().decode("utf-8"), None
    except urllib.error.HTTPError as e:
        status, body, retry = e.code, e.read().decode("utf-8"), e.headers.get("Retry-After")
    except OSError as e:
        status, body, retry = "нет ответа", repr(e), None
    head = f"[{i}] HTTP {status} за {time.perf_counter() - t0:.1f} с"
    if retry:
        head += f", Retry-After: {retry}"
    try:
        body = json.dumps(json.loads(body), ensure_ascii=False, indent=2)
    except ValueError:
        pass
    with lock:
        print(head)
        print(body if a.n == 1 else body[:200])


threads = [threading.Thread(target=send, args=(i,)) for i in range(1, a.n + 1)]
for t in threads:
    t.start()
for t in threads:
    t.join()
