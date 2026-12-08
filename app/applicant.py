"""Факты заявки, вытащенные кодом. Эти числа модель не придумывает."""

import re

# ИИН держим строкой: int съедает ведущие нули, а они часть номера.
IIN = r"\b(\d{12})\b"
AGE = r"(\d{2})\s*(?:год|лет)"
INCOME = r"доход\D{0,20}?(\d[\d\s]{4,})"
TERM = r"на\s+(\d{1,2})\s*(?:мес|month)"
# Сумма: сначала по слову-признаку, иначе — число прямо перед сроком.
AMOUNT = (r"(?:просит|сумм\w*|нужно|требует\w*|за[ёе]м|займ|кредит)\D{0,20}?(\d[\d\s]{4,})",
          r"(\d[\d\s]{4,})\s*(?:тенге|тг|₸)?\s*,?\s*на\s+\d{1,2}\s*мес")
NAMES = ("iin", "age", "income", "amount", "term")
HUMAN = {"iin": "ИИН", "age": "возраст", "income": "доход",
         "amount": "сумма займа", "term": "срок в месяцах"}


def _num(text: str, *pats: str) -> int | None:
    """Первое число по первому сработавшему шаблону. Пробелы внутри числа убираем."""
    for pat in pats:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return int(re.sub(r"\D", "", m.group(1)))
    return None


def parse(text: str) -> dict:
    """Что удалось прочитать в заявке. Неузнанное поле просто отсутствует."""
    facts = {}
    m = re.search(IIN, text)
    if m:
        facts["iin"] = m.group(1)
    for name, pats in (("age", (AGE,)), ("income", (INCOME,)),
                       ("amount", AMOUNT), ("term", (TERM,))):
        got = _num(text, *pats)
        if got is not None:
            facts[name] = got
    return facts


def missing_fields(facts: dict) -> list[str]:
    """Чего не хватает, человеческими словами."""
    return [HUMAN[n] for n in NAMES if n not in facts]


if __name__ == "__main__":          # самопроверка: uv run python -m app.applicant
    for t in ("Ерлан Тулегенов, ИИН 930715300417, 33 года, доход 320000 тенге "
              "в месяц, просит 800000 тенге на 12 месяцев.",
              "Мне 45 лет, доход 500000, под залог авто 3000000 на 24 месяца, "
              "ИИН 810101300111",
              "Здравствуйте, хочу кредит"):
        f = parse(t)
        print(f, "| нет:", missing_fields(f))