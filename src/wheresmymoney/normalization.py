"""Helpers condivisi per confrontare movimenti letti dal foglio e dai file banca.

Il foglio restituisce valori formattati (es. ``"-12,50 €"``, ``"05/11/2026"``),
mentre i parser producono ``Transaction`` tipizzate. Queste funzioni portano
entrambi in una forma canonica per deduplica e confronto con lo storico.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from wheresmymoney.models import Transaction

_DATE_FORMATS = ("%d/%m/%Y", "%Y-%m-%d", "%d/%m/%y", "%d-%m-%Y", "%d.%m.%Y")
_AMOUNT_NOISE = re.compile(r"[€\s  ']|EUR", re.IGNORECASE)


def parse_sheet_date(value: object) -> date | None:
    """Interpreta una data letta dal foglio; ``None`` se non riconoscibile."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_sheet_amount(value: object) -> Decimal | None:
    """Interpreta un importo formattato (virgola o punto decimale, simbolo €)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value.quantize(Decimal("0.01"))
    if isinstance(value, (int, float)):
        return Decimal(str(value)).quantize(Decimal("0.01"))

    text = _AMOUNT_NOISE.sub("", str(value))
    if not text:
        return None

    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1]
    text = text.replace("−", "-")  # segno meno tipografico
    if text.endswith("-"):
        negative = True
        text = text[:-1]
    if text.startswith("-"):
        negative = not negative
        text = text[1:]
    elif text.startswith("+"):
        text = text[1:]

    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    elif text.count(".") > 1:
        text = text.replace(".", "")

    try:
        amount = Decimal(text).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
    return -amount if negative else amount


def normalize_description(value: object) -> str:
    """Spazi compattati e casefold: due descrizioni uguali a meno di spazi coincidono."""
    if value is None:
        return ""
    return " ".join(str(value).split()).casefold()


def dedupe_signature(
    value_date: date | None,
    amount: Decimal | None,
    description: object,
) -> tuple[str, str, str]:
    """Firma usata per riconoscere un movimento gia' presente sul foglio."""
    return (
        value_date.isoformat() if value_date is not None else "",
        format(amount.quantize(Decimal("0.01")), "f") if amount is not None else "",
        normalize_description(description),
    )


def transaction_dedupe_signature(transaction: Transaction) -> tuple[str, str, str]:
    return dedupe_signature(
        transaction.value_date,
        transaction.amount,
        transaction.original_description,
    )
