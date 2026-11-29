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
_PLAIN_NUMBER = re.compile(r"\d+(?:\.\d*)?|\.\d+")
_THOUSANDS_GROUPED = {
    ".": re.compile(r"[1-9]\d{0,2}(?:\.\d{3})+"),
    ",": re.compile(r"[1-9]\d{0,2}(?:,\d{3})+"),
}
_CENT = Decimal("0.01")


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
    """Interpreta un importo formattato (virgola o punto decimale, simbolo €).

    Con un solo tipo di separatore, gruppi da tre cifre (``"1.234"``,
    ``"1,234,567"``) sono letti come separatori delle migliaia: un importo in
    euro non ha mai tre decimali e il foglio in locale italiano non mostra zeri
    decimali finali. Valori non numerici o non finiti restituiscono ``None``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return _quantize_amount(value)
    if isinstance(value, (int, float)):
        return _quantize_amount(Decimal(str(value)))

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

    canonical = _canonical_number_text(text)
    if canonical is None or not _PLAIN_NUMBER.fullmatch(canonical):
        return None

    amount = _quantize_amount(Decimal(canonical))
    if amount is None:
        return None
    return -amount if negative else amount


def _canonical_number_text(text: str) -> str | None:
    """Riduce separatori decimali/migliaia a un numero con il punto decimale."""
    has_comma = "," in text
    has_dot = "." in text
    if has_comma and has_dot:
        decimal_separator = "," if text.rfind(",") > text.rfind(".") else "."
        thousands_separator = "." if decimal_separator == "," else ","
        text = text.replace(thousands_separator, "")
        if text.count(decimal_separator) != 1:
            return None
        return text.replace(decimal_separator, ".")

    separator = "," if has_comma else "." if has_dot else None
    if separator is None:
        return text
    if _THOUSANDS_GROUPED[separator].fullmatch(text):
        return text.replace(separator, "")
    if text.count(separator) == 1:
        return text.replace(separator, ".")
    return None


def _quantize_amount(amount: Decimal) -> Decimal | None:
    if not amount.is_finite():
        return None
    try:
        return amount.quantize(_CENT)
    except InvalidOperation:
        return None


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
        _amount_signature(amount),
        normalize_description(description),
    )


def _amount_signature(amount: Decimal | None) -> str:
    if amount is None:
        return ""
    quantized = amount.quantize(_CENT)
    if quantized.is_zero():
        quantized = abs(quantized)  # "-0.00" e "0.00" sono lo stesso importo
    return format(quantized, "f")


def transaction_dedupe_signature(transaction: Transaction) -> tuple[str, str, str]:
    return dedupe_signature(
        transaction.value_date,
        transaction.amount,
        transaction.original_description,
    )
