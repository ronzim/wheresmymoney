from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from wheresmymoney.models import Transaction
from wheresmymoney.normalization import (
    dedupe_signature,
    normalize_description,
    parse_sheet_amount,
    parse_sheet_date,
    transaction_dedupe_signature,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("05/11/2026", date(2026, 11, 5)),
        ("5/1/2026", date(2026, 1, 5)),
        (" 05/11/2026 ", date(2026, 11, 5)),
        ("2026-11-05", date(2026, 11, 5)),
        ("05/11/26", date(2026, 11, 5)),
        ("05-11-2026", date(2026, 11, 5)),
        ("05.11.2026", date(2026, 11, 5)),
        (date(2026, 11, 5), date(2026, 11, 5)),
        (datetime(2026, 11, 5, 13, 45), date(2026, 11, 5)),
    ],
)
def test_parse_sheet_date_accepts_supported_formats(
    value: object,
    expected: date,
) -> None:
    assert parse_sheet_date(value) == expected


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "31/02/2026", "novembre 2026", "2026/11/05", 46000],
)
def test_parse_sheet_date_returns_none_when_unrecognized(value: object) -> None:
    assert parse_sheet_date(value) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("-12,50 €", "-12.50"),
        ("€ -1.234,56", "-1234.56"),
        ("1,234.56", "1234.56"),
        ("-16", "-16.00"),
        ("-3,57", "-3.57"),
        ("12,5", "12.50"),
        ("1.5", "1.50"),
        ("(3,00)", "-3.00"),
        ("5,00-", "-5.00"),
        ("−7,10", "-7.10"),
        ("+5", "5.00"),
        ("12,50 EUR", "12.50"),
        ("eur 12,50", "12.50"),
        ("1 234,56", "1234.56"),
        ("1 234,56 €", "1234.56"),
        ("1'234.56", "1234.56"),
        ("1.234", "1234.00"),
        ("1,234", "1234.00"),
        ("1.234.567", "1234567.00"),
        ("1,234,567", "1234567.00"),
        ("1.234.567,89", "1234567.89"),
        ("0,125", "0.12"),
        ("1,", "1.00"),
        (",5", "0.50"),
        ("-0,00", "0.00"),
        (3, "3.00"),
        (-2.5, "-2.50"),
        (Decimal("7.005"), "7.00"),
    ],
)
def test_parse_sheet_amount_accepts_sheet_and_bank_formats(
    value: object,
    expected: str,
) -> None:
    assert parse_sheet_amount(value) == Decimal(expected)


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        "",
        " € ",
        "-",
        "()",
        "abc",
        "12,50abc",
        "1.2.3",
        "1,2.3,4",
        "1e3",
        "1_000",
        "NaN",
        "Infinity",
        float("nan"),
        float("inf"),
        Decimal("NaN"),
        Decimal("-Infinity"),
    ],
)
def test_parse_sheet_amount_returns_none_when_not_a_finite_amount(
    value: object,
) -> None:
    assert parse_sheet_amount(value) is None


def test_parse_sheet_amount_is_quantized_to_cents() -> None:
    amount = parse_sheet_amount("-16")

    assert amount is not None
    assert amount.as_tuple().exponent == -2


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("  Conad   CURNO \n", "conad curno"),
        ("PAGAMENTO\tPOS", "pagamento pos"),
        ("Straße", "strasse"),
        ("caffè bar", "caffè bar"),
        ("", ""),
        (None, ""),
        (12, "12"),
    ],
)
def test_normalize_description_collapses_whitespace_and_case(
    value: object,
    expected: str,
) -> None:
    assert normalize_description(value) == expected


def test_dedupe_signature_builds_canonical_tuple() -> None:
    assert dedupe_signature(
        date(2026, 2, 3),
        Decimal("-12.5"),
        "  Conad  CURNO ",
    ) == ("2026-02-03", "-12.50", "conad curno")


def test_dedupe_signature_uses_empty_strings_for_missing_values() -> None:
    assert dedupe_signature(None, None, None) == ("", "", "")


def test_dedupe_signature_treats_negative_zero_as_zero() -> None:
    assert dedupe_signature(None, Decimal("-0.00"), "x") == dedupe_signature(
        None,
        Decimal("0"),
        "x",
    )


def test_sheet_row_and_transaction_produce_the_same_signature() -> None:
    transaction = Transaction(
        source_bank="Comune_bpm",
        transaction_date="02/02/2026",
        value_date="03/02/2026",
        amount="-1234,56",
        currency="EUR",
        original_description="Rata  Mutuo",
        cleaned_description="Mutuo casa",
        assigned_category="Casa",
    )

    from_sheet = dedupe_signature(
        parse_sheet_date("3/2/2026"),
        parse_sheet_amount("€ -1.234,56"),
        "RATA MUTUO",
    )

    assert transaction_dedupe_signature(transaction) == from_sheet
    assert from_sheet == ("2026-02-03", "-1234.56", "rata mutuo")


def test_transaction_signature_uses_value_date_and_original_description() -> None:
    transaction = Transaction(
        source_bank="Comune_bpm",
        transaction_date="01/02/2026",
        value_date="04/02/2026",
        amount="10",
        currency="EUR",
        original_description="Bonifico da Mario",
        cleaned_description="Rimborso cena",
    )

    assert transaction_dedupe_signature(transaction) == (
        "2026-02-04",
        "10.00",
        "bonifico da mario",
    )
