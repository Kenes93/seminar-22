FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b
COPY --from=ghcr.io/astral-sh/uv:0.12.14 /uv /bin/uv
WORKDIR /srv

# Зависимости — отдельным слоем, до исходников: правка кода не должна
# пересобирать окружение (К26). --no-install-project: сам проект здесь не
# ставим, его исходников в образе ещё нет. Без флага шаг упадёт, как только
# в pyproject.toml появится раздел [build-system].
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

# Файлы сразу принадлежат непривилегированному пользователю.
COPY --chown=1000:1000 . .

# Работаем не от root: дыра в нашем коде не должна давать root в контейнере,
# тем более с смонтированными с хоста ./state и ./config. Пользователь задан
# числами, без useradd: образу не нужны ни имя, ни домашний каталог, а uid
# должен совпадать с хозяином смонтированного ./state.
USER 1000:1000

# Ждём завершения текущих обращений дольше, чем живёт обращение:
# REQUEST_DEADLINE (30) < timeout-graceful-shutdown (35) < stop_grace_period (45).
CMD [".venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--timeout-graceful-shutdown", "35"]