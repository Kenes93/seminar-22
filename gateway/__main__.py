"""Запуск шлюза: uv run python -m gateway"""

import sys

import uvicorn

from gateway.app import PORT

if __name__ == "__main__":
    # Только на петле, не на 0.0.0.0: внутри лежит настоящий ключ провайдера,
    # и выставлять его в сеть незачем.
    sys.exit(uvicorn.run("gateway.app:app", host="127.0.0.1", port=PORT))