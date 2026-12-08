import hashlib
import sys
import urllib.request
from pathlib import Path

import yaml

MODELS = yaml.safe_load(Path("models.yaml").read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def progress(blocks, size, total):
    print(f"\r{min(100, blocks * size * 100 // total)}%", end="", flush=True)


args = [a for a in sys.argv[1:] if not a.startswith("--")]
verify_only = "--verify-only" in sys.argv

name = args[0] if args else "gemma-4-e2b"
m = MODELS[name]
path = Path("models") / m["file"]
url = f"https://huggingface.co/{m['repo']}/resolve/{m['revision']}/{m['file']}"
print(f"{name}: лицензия {m['license']}")
if not path.exists():
    if verify_only:
        # Проверка перед запуском не качает 3 ГБ и не пишет в смонтированный
        # только для чтения каталог: нет файла — это ошибка, а не повод скачать.
        sys.exit(f"{path}: файла нет, скачайте его: "
                 f"uv run python -m scripts.get_model {name}")
    path.parent.mkdir(exist_ok=True)
    part = path.with_suffix(".part")
    urllib.request.urlretrieve(url, part, progress)
    part.rename(path)
    print()
if sha256(path) != m["sha256"]:
    sys.exit(f"{path}: sha256 не совпадает с models.yaml")
print(f"{path}: sha256 совпадает")
