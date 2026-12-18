"""Что агент обязан вернуть и по каким правилам считается платёж.

Промпт здесь больше не живёт: он в prompts/ и прописан в файле релиза.
"""

# Поля, которые заполняет модель. monthly_payment и missing ей не отдаём:
# на замере модель выдала платёж в 1,4 раза меньше верного, а в missing написала
# рассуждение вместо списка. Эти два поля считает код.
RESULT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["decision", "product", "amount", "term_months", "reason"],
    "properties": {
        "decision": {"type": "string", "enum": ["approve", "decline", "need_docs"]},
        "product": {"type": "string", "enum": ["express", "standard", "auto", "none"]},
        "amount": {"type": "integer", "minimum": 0},
        "term_months": {"type": "integer", "minimum": 0},
        "reason": {"type": "string", "minLength": 10},
    },
}


def payment(amount: int, term_months: int, rate_month: float) -> int:
    """Аннуитетный платёж. Считает код: на замере модель ошиблась в 1,4 раза."""
    if term_months <= 0:
        return 0
    if rate_month <= 0:
        return round(amount / term_months)
    k = (1 + rate_month) ** term_months
    return round(amount * rate_month * k / (k - 1))