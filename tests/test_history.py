from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

import gspread
import pytest

from wheresmymoney import history as history_module
from wheresmymoney.auto_import_config import HistorySettings
from wheresmymoney.history import (
    HistoricalTransaction,
    HistoryIndex,
    HistoryMatch,
    count_overlap_by_tab,
    history_from_transactions,
    load_sheet_history,
    normalize_merchant_key,
    parse_history_rows,
    split_already_present,
)
from wheresmymoney.llm_categorizer import FALLBACK_CATEGORY, SimilarTransactionExample
from wheresmymoney.models import Transaction
from wheresmymoney.runtime_config import RuntimeConfig, RuntimeConfigError
from wheresmymoney.sheet_writer import SheetWriterError
from wheresmymoney.target_config import TargetSheetConfig

COLUMNS = ["Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"]


def _config(
    *,
    columns: list[str] | None = None,
    start_row: int = 3,
    tabs: list[str] | None = None,
) -> TargetSheetConfig:
    return TargetSheetConfig.from_dict(
        {
            "spreadsheet_id": "sheet-id",
            "categories_sheet_name": "Categorie",
            "allowed_bank_tabs": tabs or ["Mattia", "Lisa"],
            "protected_analysis_tabs": ["Andamento"],
            "transaction_start_row": start_row,
            "bank_tab_columns": columns or COLUMNS,
        }
    )


def _runtime(service_account: Path | None = None) -> RuntimeConfig:
    return RuntimeConfig(
        google_service_account_json=service_account,
        gemini_api_key=None,
        target_sheet_config_path=Path("config/target_sheet.example.json"),
    )


def _tx(
    description: str,
    amount: str = "-10.00",
    *,
    tab: str = "Mattia",
    value_date: str = "2026-11-05",
    category: str | None = None,
) -> Transaction:
    return Transaction(
        source_bank=tab,
        transaction_date=value_date,
        value_date=value_date,
        amount=amount,
        currency="EUR",
        original_description=description,
        assigned_category=category,
    )


def _row(
    description: str,
    category: str,
    *,
    tab: str = "Mattia",
    amount: str | None = "-10.00",
    value_date: date | None = date(2026, 1, 1),
) -> HistoricalTransaction:
    return HistoricalTransaction(
        tab=tab,
        value_date=value_date,
        amount=Decimal(amount) if amount is not None else None,
        description=description,
        category=category,
    )


def _settings(
    *,
    max_examples: int = 5,
    min_occurrences: int = 3,
    min_agreement: float = 0.8,
) -> HistorySettings:
    return HistorySettings(
        max_similar_examples=max_examples,
        auto_assign_min_occurrences=min_occurrences,
        auto_assign_min_agreement=min_agreement,
    )


# --- parse_history_rows ------------------------------------------------------


def test_parse_history_rows_direct_mode() -> None:
    values = [
        ["Riepilogo", ""],
        COLUMNS,
        ["05/11/2026", "-12,50 €", "EUR", "Spesa", "  POS ESSELUNGA BERGAMO  "],
        ["", "", "", "", ""],
        ["06/11/2026", "", "", "", ""],
        ["07/11/2026", "1.234,56", "EUR", "", "Stipendio novembre"],
        ["", "", "", "Casa"],
        ["non una data", "abc", "EUR", "Varie", "Movimento strano"],
    ]

    rows = parse_history_rows("Mattia", values, _config())

    assert rows == [
        HistoricalTransaction(
            tab="Mattia",
            value_date=date(2026, 11, 5),
            amount=Decimal("-12.50"),
            description="POS ESSELUNGA BERGAMO",
            category="Spesa",
        ),
        HistoricalTransaction(
            tab="Mattia",
            value_date=date(2026, 11, 7),
            amount=Decimal("1234.56"),
            description="Stipendio novembre",
            category="",
        ),
        HistoricalTransaction(
            tab="Mattia",
            value_date=None,
            amount=None,
            description="Movimento strano",
            category="Varie",
        ),
    ]


def test_parse_history_rows_with_month_formula_column() -> None:
    values = [
        ["Mese", *COLUMNS],
        ["11", "05/11/2026", "-3,20", "EUR", "Bar", "CAFFE CENTRALE"],
        ["11", "", "", "", "", ""],
        ["12", "01/12/2026", "-50", "EUR", "Auto", "Q8 DALMINE"],
    ]

    rows = parse_history_rows("Lisa", values, _config(start_row=2))

    assert [(row.value_date, row.amount, row.category, row.description) for row in rows] == [
        (date(2026, 11, 5), Decimal("-3.20"), "Bar", "CAFFE CENTRALE"),
        (date(2026, 12, 1), Decimal("-50.00"), "Auto", "Q8 DALMINE"),
    ]
    assert all(row.tab == "Lisa" for row in rows)


def test_parse_history_rows_missing_optional_columns_are_empty() -> None:
    columns = ["Data Valuta", "Importo", "Descrizione"]
    values = [columns, ["05/11/2026", "-1,00", "Edicola"]]

    rows = parse_history_rows("Mattia", values, _config(columns=columns, start_row=2))

    assert rows == [
        HistoricalTransaction(
            tab="Mattia",
            value_date=date(2026, 11, 5),
            amount=Decimal("-1.00"),
            description="Edicola",
            category="",
        )
    ]


def test_parse_history_rows_handles_short_rows() -> None:
    values = [COLUMNS, ["05/11/2026", "-1,00"]]

    rows = parse_history_rows("Mattia", values, _config(start_row=2))

    assert rows == [
        HistoricalTransaction(
            tab="Mattia",
            value_date=date(2026, 11, 5),
            amount=Decimal("-1.00"),
            description="",
            category="",
        )
    ]


def test_parse_history_rows_rejects_unexpected_header() -> None:
    values = [["Data", "Importo", "Note"], ["05/11/2026", "-1,00", "x"]]

    with pytest.raises(SheetWriterError, match="Unexpected worksheet header"):
        parse_history_rows("Mattia", values, _config(start_row=2))


def test_parse_history_rows_rejects_missing_header_row() -> None:
    with pytest.raises(SheetWriterError):
        parse_history_rows("Mattia", [], _config(start_row=2))


# --- load_sheet_history ------------------------------------------------------


@dataclass
class FakeWorksheet:
    values: list[list[str]]

    def get_all_values(self) -> list[list[str]]:
        return self.values


@dataclass
class FakeSpreadsheet:
    worksheets: dict[str, FakeWorksheet]
    requested: list[str] = field(default_factory=list)

    def worksheet(self, title: str) -> FakeWorksheet:
        self.requested.append(title)
        if title not in self.worksheets:
            raise gspread.WorksheetNotFound(title)
        return self.worksheets[title]


@dataclass
class FakeClient:
    spreadsheet: FakeSpreadsheet
    opened_keys: list[str] = field(default_factory=list)

    def open_by_key(self, key: str) -> FakeSpreadsheet:
        self.opened_keys.append(key)
        return self.spreadsheet


def _sheet(*rows: list[str]) -> FakeWorksheet:
    return FakeWorksheet([["Riepilogo"], COLUMNS, *rows])


def test_load_sheet_history_reads_allowed_tabs_and_tolerates_missing_ones(caplog) -> None:
    spreadsheet = FakeSpreadsheet(
        {"Mattia": _sheet(["05/11/2026", "-12,50", "EUR", "Spesa", "CONAD CURNO"])}
    )
    client = FakeClient(spreadsheet)

    with caplog.at_level(logging.WARNING, logger="wheresmymoney.history"):
        history = load_sheet_history(_runtime(), _config(), client=client)

    assert client.opened_keys == ["sheet-id"]
    assert spreadsheet.requested == ["Mattia", "Lisa"]
    assert list(history) == ["Mattia", "Lisa"]
    assert [row.description for row in history["Mattia"]] == ["CONAD CURNO"]
    assert history["Lisa"] == []
    assert "Lisa" in caplog.text


def test_load_sheet_history_reads_only_requested_tabs() -> None:
    spreadsheet = FakeSpreadsheet(
        {
            "Mattia": _sheet(["05/11/2026", "-1,00", "EUR", "Bar", "BAR"]),
            "Lisa": _sheet(["06/11/2026", "-2,00", "EUR", "Bar", "BAR"]),
        }
    )

    history = load_sheet_history(
        _runtime(), _config(), tabs=["Lisa"], client=FakeClient(spreadsheet)
    )

    assert list(history) == ["Lisa"]
    assert spreadsheet.requested == ["Lisa"]


def test_load_sheet_history_uses_service_account_when_no_client(monkeypatch) -> None:
    spreadsheet = FakeSpreadsheet({"Mattia": _sheet(), "Lisa": _sheet()})
    filenames: list[str] = []

    def fake_service_account(*, filename: str) -> FakeClient:
        filenames.append(filename)
        return FakeClient(spreadsheet)

    monkeypatch.setattr(history_module.gspread, "service_account", fake_service_account)

    history = load_sheet_history(_runtime(Path("secrets/sa.json")), _config())

    assert filenames == [str(Path("secrets/sa.json"))]
    assert history == {"Mattia": [], "Lisa": []}


def test_load_sheet_history_requires_service_account_without_client() -> None:
    with pytest.raises(RuntimeConfigError, match="GOOGLE_SERVICE_ACCOUNT_JSON"):
        load_sheet_history(_runtime(), _config())


def test_load_sheet_history_propagates_unexpected_header() -> None:
    spreadsheet = FakeSpreadsheet({"Mattia": FakeWorksheet([["x"], ["y"], ["z"]])})

    with pytest.raises(SheetWriterError):
        load_sheet_history(
            _runtime(), _config(), tabs=["Mattia"], client=FakeClient(spreadsheet)
        )


# --- normalize_merchant_key --------------------------------------------------


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        (
            "PAGAMENTO POS 12,50 EUR DEL 03/11/2026 ORE 12:31 CARTA N. ****1234 "
            "ESSELUNGA BERGAMO",
            "pos esselunga bergamo",
        ),
        ("Pagam. c/less Apple Pay 04/11 CONAD CURNO", "pos conad curno"),
        (
            "PAGOBANCOMAT 05/11/26 ORE 09.12 CARTA XXXX XXXX XXXX 9876 CONAD SUPERSTORE",
            "pos conad superstore",
        ),
        (
            "ADDEBITO DIRETTO SDD ENEL ENERGIA S.P.A. CODICE MANDATO IT12ABC0000123",
            "sdd enel energia",
        ),
        (
            "BONIFICO A FAVORE DI Mario Rossi CRO 1234567 causale: affitto",
            "bonifico mario rossi affitto",
        ),
        ("Caffè Città", "caffe citta"),
        ("PAYPAL *NETFLIX 35314369001", "paypal netflix"),
        ("RATA MUTUO N. 123456 NOVEMBRE 2026", "rata mutuo"),
        ("uno due tre quattro cinque sei sette otto", "uno due tre quattro cinque sei"),
        (
            "PAGAMENTO POS uno due tre quattro cinque sei sette",
            "pos uno due tre quattro cinque sei",
        ),
        ("POS 12/11/2026 ORE 12:00 CARTA ****1234", "pos"),
        ("12/11/2026 ORE 12:00 CARTA ****1234", ""),
        ("", ""),
        ("   ", ""),
        # Tipo di operazione come primo token.
        (
            "PRELIEVO BANCOMAT 05/10/2026 ORE 10:00 CARTA ****1234 BERGAMO",
            "prelievo bergamo",
        ),
        ("ATM withdrawal Bergamo", "prelievo atm bergamo"),
        ("BANCOMAT 05/10 BERGAMO", "prelievo bergamo"),
        ("PAGAMENTO BANCOMAT CONAD", "pos conad"),
        ("PAGAMENTO POS ATM MILANO", "pos atm milano"),
        ("GIROCONTO A CONTO DEPOSITO", "bonifico conto deposito"),
        # Esercenti brevi con cifre o "&".
        ("SDD A2A ENERGIA", "sdd a2a energia"),
        ("PAGAMENTO POS H&M BERGAMO", "pos hm bergamo"),
        ("PAGAMENTO POS C & A ORIO", "pos ca orio"),
        ("7ELEVEN 1234 X1", "7eleven x1"),
        ("NEGOZIO AB123 2026", "negozio"),
    ],
)
def test_normalize_merchant_key_examples(description: str, expected: str) -> None:
    assert normalize_merchant_key(description) == expected


def test_normalize_merchant_key_collapses_variable_pos_details() -> None:
    first = normalize_merchant_key(
        "PAGAMENTO POS 12,50 EUR DEL 03/11/2026 ORE 12:31 CARTA ****1234 LAVETTI DALMINE"
    )
    second = normalize_merchant_key(
        "Pagamento POS 8,00 EUR del 17/12/2026 ore 13:05 carta ****5678 Lavetti Dalmine"
    )

    assert first == second == "pos lavetti dalmine"


def test_normalize_merchant_key_separates_withdrawals_from_payments_in_same_city() -> None:
    withdrawal = normalize_merchant_key(
        "PRELIEVO BANCOMAT 05/10/2026 ORE 10:00 CARTA ****1234 BERGAMO"
    )
    fuel = normalize_merchant_key(
        "PAGAMENTO POS 45,00 EUR DEL 05/10/2026 ORE 10:00 CARTA ****1234 PRESSO Q8 BERGAMO"
    )
    clothes = normalize_merchant_key("PAGAMENTO POS H&M BERGAMO")
    shop = normalize_merchant_key("PAGAMENTO POS 12,00 EUR CARTA ****1234 BERGAMO")

    assert withdrawal == "prelievo bergamo"
    assert fuel == "pos q8 bergamo"
    assert clothes == "pos hm bergamo"
    assert shop == "pos bergamo"
    assert len({withdrawal, fuel, clothes, shop}) == 4


def test_normalize_merchant_key_keeps_transfer_reason_after_beneficiary() -> None:
    prefix = (
        "BONIFICO SEPA ISTANTANEO TRN 0306912345678901234567 BENEF. "
        "Lozza Lisa Ronzoni Mattia PER "
    )

    home = normalize_merchant_key(prefix + "spese casa")
    medical = normalize_merchant_key(prefix + "spese mediche")

    assert home == "bonifico lozza lisa ronzoni mattia spese casa"
    assert medical == "bonifico lozza lisa ronzoni mattia spese mediche"


def test_transaction_types_are_stop_words() -> None:
    # Il tipo non puo' comparire tra i token dell'esercente: merchant_tokens
    # puo' quindi togliere senza ambiguita' il primo token.
    assert history_module.TRANSACTION_TYPES <= history_module.MERCHANT_KEY_STOP_WORDS
    assert history_module.merchant_tokens("pos esselunga bergamo") == ("esselunga", "bergamo")
    assert history_module.merchant_tokens("prelievo") == ()
    assert history_module.merchant_tokens("esselunga") == ("esselunga",)
    assert history_module.merchant_tokens("") == ()


# --- HistoryIndex.confident_category -----------------------------------------


def test_confident_category_assigns_unanimous_merchant_on_same_tab() -> None:
    rows = [_row(f"POS {day}/11 ESSELUNGA BERGAMO", "Spesa") for day in (1, 2, 3)]
    index = HistoryIndex(rows, settings=_settings())

    match = index.confident_category(_tx("PAGAMENTO POS 22/11 ORE 18:00 ESSELUNGA BERGAMO"))

    assert match == HistoryMatch(
        category="Spesa",
        occurrences=3,
        agreement=1.0,
        merchant_key="pos esselunga bergamo",
        scope="tab",
    )


def test_confident_category_requires_min_occurrences() -> None:
    rows = [_row("ESSELUNGA", "Spesa"), _row("ESSELUNGA", "Spesa")]
    index = HistoryIndex(rows, settings=_settings())

    assert index.confident_category(_tx("ESSELUNGA")) is None


def test_confident_category_requires_min_agreement() -> None:
    below = [_row("AMAZON", "Casa")] * 3 + [_row("AMAZON", "Varie")]
    at_threshold = [_row("AMAZON", "Casa")] * 4 + [_row("AMAZON", "Varie")]

    assert HistoryIndex(below, settings=_settings()).confident_category(_tx("AMAZON")) is None
    match = HistoryIndex(at_threshold, settings=_settings()).confident_category(_tx("AMAZON"))
    assert match is not None
    assert (match.category, match.occurrences, match.agreement) == ("Casa", 5, 0.8)


def test_confident_category_tie_returns_none() -> None:
    rows = [_row("AMAZON", "Casa")] * 2 + [_row("AMAZON", "Varie")] * 2
    index = HistoryIndex(rows, settings=_settings(min_occurrences=2, min_agreement=0.5))

    assert index.confident_category(_tx("AMAZON")) is None


def test_confident_category_ignores_rows_with_opposite_sign() -> None:
    rows = [_row("SATISPAY MARIO ROSSI", "Rimborsi", amount="20.00")] * 3
    rows += [_row("SATISPAY MARIO ROSSI", "Regali", amount="-20.00")]
    index = HistoryIndex(rows, settings=_settings())

    assert index.confident_category(_tx("SATISPAY MARIO ROSSI", "-15.00")) is None
    match = index.confident_category(_tx("SATISPAY MARIO ROSSI", "15.00"))
    assert match is not None
    assert (match.category, match.occurrences) == ("Rimborsi", 3)


def test_confident_category_counts_rows_without_amount_for_any_sign() -> None:
    rows = [_row("SDD ENEL ENERGIA", "Bollette", amount=None)] * 2
    rows += [_row("ADDEBITO DIRETTO ENEL ENERGIA", "Bollette", amount="-80.00")]
    index = HistoryIndex(rows, settings=_settings())

    match = index.confident_category(_tx("ADDEBITO SDD ENEL ENERGIA", "-75.00"))

    assert match is not None
    assert (match.category, match.occurrences) == ("Bollette", 3)


def test_confident_category_prefers_same_tab_then_falls_back_to_all_tabs() -> None:
    rows = [_row("PAM BERGAMO", "Pranzi Lisa", tab="Lisa")] * 3
    rows += [_row("PAM BERGAMO", "Spesa", tab="Comune_bpm")] * 13
    index = HistoryIndex(rows, settings=_settings())

    same_tab = index.confident_category(_tx("PAM BERGAMO", tab="Lisa"))
    other_tab = index.confident_category(_tx("PAM BERGAMO", tab="Mattia"))

    assert same_tab is not None
    assert (same_tab.category, same_tab.scope, same_tab.occurrences) == (
        "Pranzi Lisa",
        "tab",
        3,
    )
    assert other_tab is not None
    assert (other_tab.category, other_tab.scope, other_tab.occurrences) == (
        "Spesa",
        "all",
        16,
    )
    assert other_tab.agreement == pytest.approx(13 / 16)


def test_confident_category_uses_all_tabs_when_tab_history_is_too_short() -> None:
    rows = [_row("KEBAB DALMINE", "Pranzi", tab="Mattia")]
    rows += [_row("KEBAB DALMINE", "Pranzi", tab="Comune_ca")] * 3
    index = HistoryIndex(rows, settings=_settings())

    match = index.confident_category(_tx("KEBAB DALMINE", tab="Mattia"))

    assert match is not None
    assert (match.scope, match.occurrences) == ("all", 4)


def test_confident_category_ignores_fallback_and_empty_categories() -> None:
    rows = [_row("ESSELUNGA", FALLBACK_CATEGORY)] * 5
    rows += [_row("ESSELUNGA", "")] * 5
    rows += [_row("ESSELUNGA", "da verificare")] * 5
    rows += [_row("ESSELUNGA", "Spesa")] * 3
    index = HistoryIndex(rows, settings=_settings())

    match = index.confident_category(_tx("ESSELUNGA"))

    assert match is not None
    assert (match.category, match.occurrences, match.agreement) == ("Spesa", 3, 1.0)


def test_confident_category_without_merchant_key_returns_none() -> None:
    rows = [_row("POS 01/11", "Spesa")] * 5
    rows += [_row("12/11 ORE 10:00", "Spesa")] * 5
    index = HistoryIndex(rows, settings=_settings())

    # "pos" e' una chiave con il solo tipo di operazione: nessun esercente.
    assert index.confident_category(_tx("POS 02/11 ORE 12:00")) is None
    assert index.confident_category(_tx("02/11 ORE 12:00")) is None
    assert index.confident_category(_tx("SCONOSCIUTO")) is None


def test_confident_category_does_not_give_withdrawal_category_to_card_payments() -> None:
    withdrawals = [
        _row(f"PRELIEVO BANCOMAT 0{day}/10/2026 ORE 10:00 CARTA ****1234 BERGAMO", "Contanti")
        for day in range(1, 5)
    ]
    index = HistoryIndex(withdrawals, settings=_settings())

    fuel = _tx("PAGAMENTO POS 45,00 EUR DEL 05/10/2026 CARTA ****1234 PRESSO Q8 BERGAMO")
    clothes = _tx("PAGAMENTO POS H&M BERGAMO")
    other_withdrawal = _tx("PRELIEVO BANCOMAT 09/11/2026 ORE 18:00 CARTA ****1234 BERGAMO")

    assert index.confident_category(fuel) is None
    assert index.confident_category(clothes) is None
    match = index.confident_category(other_withdrawal)
    assert match is not None
    assert (match.category, match.merchant_key) == ("Contanti", "prelievo bergamo")


def test_confident_category_ignores_keys_with_only_the_transaction_type() -> None:
    rows = [_row(f"PRELIEVO 0{day}/11 CARTA ****1234", "Contanti") for day in range(1, 6)]
    index = HistoryIndex(rows, settings=_settings())

    transaction = _tx("PRELIEVO 09/11 CARTA ****5678")

    assert normalize_merchant_key(transaction.original_description) == "prelievo"
    assert index.confident_category(transaction) is None
    # Restano disponibili come esempi per l'LLM.
    assert [example.assigned_category for example in index.similar_examples(transaction)] == [
        "Contanti"
    ]


# --- HistoryIndex.similar_examples -------------------------------------------


def test_similar_examples_puts_exact_merchant_before_similar_ones() -> None:
    rows = [
        _row("ESSELUNGA", "Spesa", tab="Mattia", value_date=date(2026, 3, 1)),
        _row("ESSELUNGA CURNO", "Spesa grossa", tab="Lisa", amount="5.00", value_date=date(2025, 1, 1)),
        _row("ESSELUNGA CURNO NORD", "Spesa", tab="Mattia", value_date=date(2026, 5, 1)),
        _row("CONAD CURNO", "Spesa", tab="Mattia", value_date=date(2026, 6, 1)),
    ]
    index = HistoryIndex(rows, settings=_settings())

    examples = index.similar_examples(_tx("POS ESSELUNGA CURNO", tab="Mattia"))

    # Stessi token dell'esercente (Jaccard 1: il tipo "pos" non conta, anche se di
    # altro tab e segno) > Jaccard 2/3 > Jaccard 1/2; "conad curno" condivide un
    # solo token su tre (1/3 < 0.34) ed e' scartato.
    assert [example.original_description for example in examples] == [
        "ESSELUNGA CURNO",
        "ESSELUNGA CURNO NORD",
        "ESSELUNGA",
    ]


def test_similar_examples_prefers_same_transaction_type_for_same_merchant() -> None:
    rows = [
        _row("BONIFICO A FAVORE DI MARIO ROSSI", "Regali", value_date=date(2026, 6, 1)),
        _row("SDD MARIO ROSSI", "Affitto", value_date=date(2025, 1, 1)),
    ]
    index = HistoryIndex(rows, settings=_settings())

    examples = index.similar_examples(_tx("ADDEBITO DIRETTO MARIO ROSSI"))

    # Chiave identica ("sdd mario rossi") prima dello stesso esercente con
    # un altro tipo di operazione, anche se piu' vecchia.
    assert [example.assigned_category for example in examples] == ["Affitto", "Regali"]


def test_similar_examples_returns_example_fields() -> None:
    rows = [
        _row("ESSELUNGA", "Spesa", tab="Lisa", amount="-42.10", value_date=date(2026, 2, 3)),
        _row("ESSELUNGA BERGAMO", "Spesa", tab="Lisa", amount=None, value_date=None),
    ]
    index = HistoryIndex(rows, settings=_settings())

    examples = index.similar_examples(_tx("ESSELUNGA"))

    assert examples == (
        SimilarTransactionExample(
            source_bank="Lisa",
            amount=Decimal("-42.10"),
            currency="EUR",
            original_description="ESSELUNGA",
            assigned_category="Spesa",
            value_date="03/02/2026",
        ),
        SimilarTransactionExample(
            source_bank="Lisa",
            amount=Decimal("0"),
            currency="EUR",
            original_description="ESSELUNGA BERGAMO",
            assigned_category="Spesa",
            value_date=None,
        ),
    )


def test_similar_examples_bonus_for_same_tab_and_sign() -> None:
    rows = [
        _row("BAR SPORT DALMINE", "Bar", tab="Lisa", amount="5.00", value_date=date(2026, 9, 1)),
        _row("BAR SPORT BERGAMO", "Bar", tab="Lisa", amount="-5.00", value_date=date(2026, 1, 1)),
        _row("BAR SPORT CURNO", "Bar", tab="Mattia", amount="-5.00", value_date=date(2025, 1, 1)),
    ]
    index = HistoryIndex(rows, settings=_settings())

    examples = index.similar_examples(_tx("BAR SPORT", "-3.00", tab="Mattia"))

    # Jaccard uguale (2/3): stesso tab e segno > solo segno > nessun bonus.
    assert [example.original_description for example in examples] == [
        "BAR SPORT CURNO",
        "BAR SPORT BERGAMO",
        "BAR SPORT DALMINE",
    ]


def test_similar_examples_breaks_score_ties_by_most_recent() -> None:
    rows = [
        _row("TRENORD MILANO", "Trasporti", value_date=date(2025, 1, 1)),
        _row("TRENORD BERGAMO", "Trasporti", value_date=date(2026, 6, 1)),
    ]
    index = HistoryIndex(rows, settings=_settings())

    examples = index.similar_examples(_tx("TRENORD"))

    assert [example.original_description for example in examples] == [
        "TRENORD BERGAMO",
        "TRENORD MILANO",
    ]


def test_similar_examples_dedupes_by_merchant_and_category_keeping_most_recent() -> None:
    rows = [
        _row("POS 01/02 AMAZON", "Casa", value_date=date(2026, 2, 1)),
        _row("POS 01/06 AMAZON", "Casa", value_date=date(2026, 6, 1)),
        _row("POS 01/04 AMAZON", "Casa", value_date=date(2026, 4, 1)),
        _row("POS 01/05 AMAZON", "Regali", value_date=date(2026, 5, 1)),
    ]
    index = HistoryIndex(rows, settings=_settings())

    examples = index.similar_examples(_tx("AMAZON"))

    assert [(example.assigned_category, example.value_date) for example in examples] == [
        ("Casa", "01/06/2026"),
        ("Regali", "01/05/2026"),
    ]


def test_similar_examples_dedupe_prefers_best_scoring_row_over_newer_one() -> None:
    rows = [
        _row("AMAZON", "Casa", tab="Mattia", value_date=date(2025, 1, 1)),
        _row("AMAZON", "Casa", tab="Lisa", value_date=date(2026, 1, 1)),
    ]
    index = HistoryIndex(rows, settings=_settings())

    examples = index.similar_examples(_tx("AMAZON", tab="Mattia"))

    assert [(example.source_bank, example.value_date) for example in examples] == [
        ("Mattia", "01/01/2025")
    ]


def test_similar_examples_drops_weak_matches_and_uncategorized_rows() -> None:
    rows = [
        _row("ESSELUNGA BERGAMO", "Spesa"),
        _row("CONAD BERGAMO", "Spesa"),
        _row("ESSELUNGA", ""),
        _row("ESSELUNGA", FALLBACK_CATEGORY),
        _row("FARMACIA COMUNALE", "Salute"),
    ]
    index = HistoryIndex(rows, settings=_settings())

    examples = index.similar_examples(_tx("ESSELUNGA BERGAMO"))

    # "conad bergamo" condivide un token su tre (Jaccard 1/3 < 0.34).
    assert [example.original_description for example in examples] == ["ESSELUNGA BERGAMO"]


def test_similar_examples_limit() -> None:
    rows = [_row(f"TRENORD LINEA {name}", "Trasporti") for name in ("ALFA", "BETA", "GAMMA")]
    index = HistoryIndex(rows, settings=_settings(max_examples=2))

    assert len(index.similar_examples(_tx("TRENORD LINEA"))) == 2
    assert len(index.similar_examples(_tx("TRENORD LINEA"), limit=3)) == 3
    assert len(index.similar_examples(_tx("TRENORD LINEA"), limit=1)) == 1
    assert index.similar_examples(_tx("TRENORD LINEA"), limit=0) == ()
    assert HistoryIndex(rows, settings=_settings(max_examples=0)).similar_examples(
        _tx("TRENORD LINEA")
    ) == ()


def test_similar_examples_without_key_or_matches_is_empty() -> None:
    index = HistoryIndex([_row("ESSELUNGA", "Spesa")], settings=_settings())

    assert index.similar_examples(_tx("POS 12/11 ORE 10:00")) == ()
    assert index.similar_examples(_tx("FERRAMENTA ROSSI")) == ()
    assert HistoryIndex([], settings=_settings()).similar_examples(_tx("ESSELUNGA")) == ()


def test_similar_examples_repeated_calls_are_stable() -> None:
    rows = [_row("BAR CENTRALE", "Bar"), _row("BAR CENTRALE CURNO", "Pranzi")]
    index = HistoryIndex(rows, settings=_settings())
    transaction = _tx("BAR CENTRALE")

    assert index.similar_examples(transaction) == index.similar_examples(transaction)
    assert index.similar_examples(transaction, limit=1) == index.similar_examples(transaction)[:1]


def test_similar_examples_scale_to_large_history() -> None:
    rows = [
        _row(
            f"POS {day % 28 + 1}/11 ORE 12:00 NEGOZIO{chr(97 + day % 26)}{chr(97 + day // 26 % 26)} BERGAMO",
            f"Cat{day % 7}",
            tab="Mattia" if day % 2 else "Lisa",
            value_date=date(2026, 1, 1),
        )
        for day in range(20_000)
    ]
    rows.append(_row("FARMACIA ZETA", "Salute", value_date=date(2026, 2, 1)))
    index = HistoryIndex(rows, settings=_settings())

    pharmacy = index.similar_examples(_tx("FARMACIA ZETA BERGAMO"))
    shop = index.similar_examples(_tx("POS NEGOZIOAB BERGAMO"))

    assert [example.original_description for example in pharmacy] == ["FARMACIA ZETA"]
    assert len(shop) == 5
    assert {normalize_merchant_key(example.original_description) for example in shop} == {
        "pos negozioab bergamo"
    }
    assert len({example.assigned_category for example in shop}) == 5


# --- HistoryIndex.category_counts --------------------------------------------


def test_category_counts_across_tabs_ignoring_fallback() -> None:
    rows = [
        _row("AMAZON", "Casa", tab="Mattia"),
        _row("AMAZON", "Casa", tab="Lisa", amount="10.00"),
        _row("AMAZON", "Regali", tab="Lisa"),
        _row("AMAZON", FALLBACK_CATEGORY),
        _row("AMAZON PRIME", "Abbonamenti"),
    ]
    index = HistoryIndex(rows, settings=_settings())

    assert index.category_counts(_tx("AMAZON")) == Counter({"Casa": 2, "Regali": 1})
    assert index.category_counts(_tx("POS AMAZON")) == Counter()
    assert index.category_counts(_tx("SCONOSCIUTO")) == Counter()


# --- overlap / split / history_from_transactions -----------------------------


def test_count_overlap_by_tab_uses_multiset_matching() -> None:
    transactions = [
        _tx("CONAD", "-10.00", value_date="2026-11-01"),
        _tx("CONAD", "-10.00", value_date="2026-11-01"),
        _tx("BAR", "-2.00", value_date="2026-11-02"),
    ]
    history_by_tab = {
        "Mattia": [
            _row("conad ", "Spesa", amount="-10.00", value_date=date(2026, 11, 1)),
            _row("BAR", "Bar", amount="-2.00", value_date=date(2026, 11, 2)),
        ],
        "Lisa": [
            _row("CONAD", "Spesa", amount="-10.00", value_date=date(2026, 11, 1)),
            _row("CONAD", "Spesa", amount="-10.00", value_date=date(2026, 11, 1)),
            _row("CONAD", "Spesa", amount="-10.00", value_date=date(2026, 11, 1)),
        ],
        "Comune_ca": [],
    }

    assert count_overlap_by_tab(transactions, history_by_tab) == {
        "Mattia": 2,
        "Lisa": 2,
        "Comune_ca": 0,
    }


def test_split_already_present_preserves_order_and_multiset() -> None:
    first = _tx("CONAD", "-10.00", value_date="2026-11-01")
    duplicate = _tx("CONAD", "-10.00", value_date="2026-11-01")
    other_amount = _tx("CONAD", "-11.00", value_date="2026-11-01")
    present = _tx("BAR  CENTRALE", "-2.00", value_date="2026-11-02")
    history_rows = [
        _row("CONAD", "Spesa", amount="-10.00", value_date=date(2026, 11, 1)),
        _row("bar centrale", "Bar", amount="-2.00", value_date=date(2026, 11, 2)),
    ]

    new, already_present = split_already_present(
        [first, other_amount, present, duplicate], history_rows
    )

    assert new == [other_amount, duplicate]
    assert new[1] is duplicate
    assert already_present == [first, present]
    assert already_present[0] is first


def test_split_already_present_without_history_keeps_everything_new() -> None:
    transactions = [_tx("CONAD"), _tx("CONAD")]

    assert split_already_present(transactions, []) == (transactions, [])


def test_history_from_transactions_round_trips_with_dedupe() -> None:
    categorized = _tx("  POS CONAD CURNO ", "-10.00", tab="Lisa", category="Spesa")
    uncategorized = _tx("BAR", "-2.00", tab="Lisa")

    rows = history_from_transactions([categorized, uncategorized], "Mattia")

    assert rows == [
        HistoricalTransaction(
            tab="Mattia",
            value_date=date(2026, 11, 5),
            amount=Decimal("-10.00"),
            description="POS CONAD CURNO",
            category="Spesa",
        ),
        HistoricalTransaction(
            tab="Mattia",
            value_date=date(2026, 11, 5),
            amount=Decimal("-2.00"),
            description="BAR",
            category="",
        ),
    ]
    new, already_present = split_already_present([categorized, uncategorized], rows)
    assert new == []
    assert already_present == [categorized, uncategorized]
