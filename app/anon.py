"""Обезличивание заявки перед отправкой за границу.

Presidio знает PERSON и PHONE_NUMBER, но не знает ИИН: свой распознаватель
берёт его из app/iin.py. Метки нумерованные (<PERSON_1>, <KZ_IIN_1>), иначе
два имени в одном тексте обратно уже не разложить.
"""

import functools
import os
import re
import threading

from presidio_analyzer import (AnalyzerEngine, EntityRecognizer,
                               RecognizerRegistry, RecognizerResult)
from presidio_analyzer.nlp_engine import NlpEngineProvider
from presidio_analyzer.predefined_recognizers import PhoneRecognizer

from app import iin

LANG = "ru"
MODEL = os.getenv("ANON_MODEL", "ru_core_news_sm")
ENTITIES = ("KZ_IIN", "PERSON", "PHONE_NUMBER")
MIN_SCORE = float(os.getenv("ANON_MIN_SCORE", "0.35"))

# Замер (5 форматов × 3 прогона, gpt-oss-20b): метку модель портит одним
# способом — снимает обрамление. Поэтому в шаблоне скобки, регистр и
# разделитель необязательны, а ядро PERSON_1 обязательно.
WRAP_OPEN = r"(?:[<\[{(@*«\"']+\s*)?"
WRAP_SHUT = r"(?:\s*[>\]})@*»\"']+)?"
RESIDUE = re.compile(
    WRAP_OPEN + r"(?:" + "|".join(t.replace("_", "[_ -]?") for t in ENTITIES)
    + r")[_ -]*\d*" + WRAP_SHUT + r"|[Пп]ерсон\w*\s+\d+", re.IGNORECASE)
NEUTRAL = "данные заявителя"


class AnonError(Exception):
    """Обезличить не удалось. За границу не уходит ничего."""


class IinRecognizer(EntityRecognizer):
    """ИИН: 12 цифр с контрольной цифрой. Presidio такого не знает."""

    def __init__(self):
        super().__init__(supported_entities=["KZ_IIN"],
                         supported_language=LANG, name="kz_iin")

    def load(self) -> None:
        """Грузить нечего: распознаватель считает контрольную цифру."""

    def analyze(self, text, entities, nlp_artifacts=None):
        if "KZ_IIN" not in entities:
            return []
        return [RecognizerResult("KZ_IIN", start, end, score)
                for start, end, _, score in iin.find(text)]


_engine = None
_lock = threading.Lock()


def engine() -> AnalyzerEngine:
    """Движок грузится один раз и только когда реально понадобился.

    spaCy-модель занимает секунды и сотни мегабайт: клиентам без
    anonymized она не нужна вовсе.
    """
    global _engine
    with _lock:
        if _engine is None:
            try:
                nlp = NlpEngineProvider(nlp_configuration={
                    "nlp_engine_name": "spacy",
                    "models": [{"lang_code": LANG, "model_name": MODEL}],
                }).create_engine()
                registry = RecognizerRegistry(supported_languages=[LANG])
                registry.load_predefined_recognizers(languages=[LANG],
                                                     nlp_engine=nlp)
                registry.add_recognizer(IinRecognizer())
                registry.add_recognizer(PhoneRecognizer(
                    supported_language=LANG, supported_regions=("KZ", "RU")))
                _engine = AnalyzerEngine(nlp_engine=nlp, registry=registry,
                                         supported_languages=[LANG])
            except (Exception, SystemExit) as e:
                # spaCy при отсутствии модели не бросает исключение, а зовёт
                # sys.exit: except Exception его не ловит, и процесс умирает.
                raise AnonError(
                    f"движок не поднялся ({type(e).__name__}: {e})") from e
    return _engine


def pick(found) -> list:
    """Непересекающиеся находки: при наложении берём уверенную.

    Presidio возвращает перекрывающиеся сущности: одно и то же слово
    бывает и PERSON, и названием организации.
    """
    out = []
    for r in sorted(found, key=lambda r: (-r.score, r.start)):
        if r.score < MIN_SCORE:
            continue
        if any(r.start < k.end and k.start < r.end for k in out):
            continue
        out.append(r)
    return out


def mask(text: str) -> tuple[str, dict[str, str]]:
    """Текст с метками и карта «метка → настоящее значение».

    Нумеруем по порядку в тексте, а заменяем с конца: первая же замена
    сдвинула бы позиции всех следующих.
    """
    try:
        found = engine().analyze(text=text, language=LANG,
                                 entities=list(ENTITIES))
    except AnonError:
        raise
    except Exception as e:
        raise AnonError(f"разбор не удался ({type(e).__name__}: {e})") from e
    spans, counts, labels = sorted(pick(found), key=lambda r: r.start), {}, []
    for r in spans:
        counts[r.entity_type] = counts.get(r.entity_type, 0) + 1
        labels.append(f"<{r.entity_type}_{counts[r.entity_type]}>")
    out, table = text, {}
    for r, label in sorted(zip(spans, labels), key=lambda p: p[0].start,
                           reverse=True):
        table[label] = text[r.start:r.end]
        out = out[:r.start] + label + out[r.end:]
    return out, table


def leaked(text: str) -> list[str]:
    """Что осталось в обезличенном тексте: страховка от пустой работы движка."""
    return [number for _, _, number, _ in iin.find(text)]


def apply(text: str) -> tuple[str, dict[str, str]]:
    """Обезличить и убедиться, что обезличилось. Иначе AnonError."""
    out, table = mask(text)
    rest = leaked(out)
    if rest:
        raise AnonError(f"в обезличенном тексте остались номера: "
                        f"{len(rest)} шт.")
    return out, table


@functools.lru_cache(maxsize=256)
def pattern(label: str) -> re.Pattern:
    """Шаблон метки, терпимый к тому, как её переписала модель.

    Ядро (PERSON_1) обязательно, обрамление и регистр — нет. (?!\\d) нужен,
    чтобы PERSON_1 не съел начало PERSON_11.
    """
    kind, _, number = label.strip("<>").rpartition("_")
    kind_re = re.escape(kind).replace("_", "[_ -]?")
    return re.compile(WRAP_OPEN + kind_re + r"[_ -]*" + re.escape(number)
                      + r"(?!\d)" + WRAP_SHUT, re.IGNORECASE)


def unmask(value, table: dict[str, str]):
    """Метки обратно в настоящие значения. Применяется к ответу модели."""
    if not table:
        return value
    if isinstance(value, str):
        for label, real in table.items():
            # Функция, а не строка: re.sub трактует \ и \1 в замене как ссылки.
            value = pattern(label).sub(lambda m, r=real: r, value)
        return value
    if isinstance(value, dict):
        return {k: unmask(v, table) for k, v in value.items()}
    if isinstance(value, list):
        return [unmask(v, table) for v in value]
    return value


def residue(text: str) -> list[str]:
    """Следы меток, которые подставить обратно не удалось."""
    return [m.strip() for m in RESIDUE.findall(text or "")]


def scrub(text: str) -> str:
    """Остатки меток — на нейтральное слово: клиент не должен видеть мусор."""
    return RESIDUE.sub(NEUTRAL, text or "")


if __name__ == "__main__":      # самопроверка: uv run python -m app.anon
    TEXT = ("Заявка: Ерлан Тулегенов, ИИН 930715300417, телефон "
            "+7 701 234 56 78, доход 320000 тенге, просит 800000 на 12 "
            "месяцев. Поручитель — Айгуль Сапарова, ИИН 930715300412.")
    safe, found = apply(TEXT)
    print(safe)
    print("метки:", ", ".join(found))
    print("обратно:", unmask(safe, found) == TEXT)

    print("--- испорченные моделью метки ---")
    table = {"<PERSON_1>": "Ерлан Тулегенов", "<KZ_IIN_1>": "930715300417"}
    for broken in ("<PERSON_1>", "PERSON_1", "person_1", "<PERSON 1>",
                   "**<PERSON_1>**", "[PERSON_1]", "@PERSON_1@",
                   "< PERSON_1 >", "PERSON-1"):
        got = unmask(f"Заявка {broken} одобрена.", table)
        print(f"  {broken:16} → {got}")
    print("--- остатки ---")
    for text in ("Заявка Персона 1 одобрена.", "Клиент PERSON_7 подтвердил.",
                 "Заявка Ерлана Тулегенова одобрена, ИИН 930715300417."):
        print(f"  {text[:45]:45} → {residue(text) or 'чисто'}")
    print("--- чистка остатков (пробелы вокруг должны остаться) ---")
    for text in ("Заявка Персона 1 одобрена.", "Клиент PERSON_7 подтвердил.",
                 "Телефон <PHONE_NUMBER_3> не отвечает."):
        print(f"  {scrub(text)}")
