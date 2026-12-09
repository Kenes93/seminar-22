"""Распознавание ИИН: 12 цифр, последняя — контрольная.

Отдельный модуль, потому что это чистая арифметика: проверяется без
Presidio, без spaCy и без сети. Presidio подключит его как свой
распознаватель приёмом 3.
"""

import re

# Ровно 12 цифр, не часть более длинного числа.
IIN_RE = re.compile(r"(?<!\d)(\d{12})(?!\d)")

WEIGHTS_1 = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
WEIGHTS_2 = (3, 4, 5, 6, 7, 8, 9, 10, 11, 1, 2)

STRONG = 1.0    # контрольная цифра сошлась
WEAK = 0.4      # просто 12 цифр подряд


def control_digit(digits: str) -> int | None:
    """Контрольная цифра по первым 11, или None — такого ИИН не бывает."""
    d = [int(c) for c in digits[:11]]
    rest = sum(a * w for a, w in zip(d, WEIGHTS_1)) % 11
    if rest == 10:
        # Десятки как цифры не существует: пересчитываем другими весами.
        rest = sum(a * w for a, w in zip(d, WEIGHTS_2)) % 11
        if rest == 10:
            return None
    return rest


def valid(iin: str) -> bool:
    """Двенадцать цифр, и контрольная сошлась."""
    if len(iin) != 12 or not iin.isdigit():
        return False
    expected = control_digit(iin)
    return expected is not None and expected == int(iin[11])


def find(text: str) -> list[tuple[int, int, str, float]]:
    """Все 12-значные числа: (начало, конец, номер, уверенность).

    Невалидные возвращаются тоже, но со слабой уверенностью. Пропустить
    выдуманный ИИН хуже, чем лишний раз закрыть номер договора: решение
    по заявке зависит от дохода и срока, а не от номера.
    """
    found = []
    for m in IIN_RE.finditer(text):
        number = m.group(1)
        found.append((m.start(1), m.end(1),
                      number, STRONG if valid(number) else WEAK))
    return found