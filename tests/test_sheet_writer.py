from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pytest

from wheresmymoney import sheet_writer
from wheresmymoney.models import Transaction
from wheresmymoney.normalization import transaction_dedupe_signature
from wheresmymoney.runtime_config import RuntimeConfig
from wheresmymoney.sheet_writer import (
    SheetWriterError,
    append_transactions_to_sheet,
    append_transactions_via_gspread,
    build_append_rows,
    detect_checkpoint_resume_count,
    existing_transaction_signatures,
    find_next_transaction_row,
)
from wheresmymoney.target_config import TargetSheetConfig


@dataclass
class FakeSpreadsheet:
    batch_update_requests: list[dict] | None = None

    def __post_init__(self) -> None:
        if self.batch_update_requests is None:
            self.batch_update_requests = []

    def batch_update(self, body: dict) -> object:
        self.batch_update_requests.append(body)
        return {"replies": []}


@dataclass
class FakeWorksheet:
    title: str
    values: list[list[str]]
    id: int = 123
    spreadsheet: FakeSpreadsheet | None = None
    last_update_range: str | None = None
    last_update_values: list[list[str]] | None = None

    def __post_init__(self) -> None:
        if self.spreadsheet is None:
            self.spreadsheet = FakeSpreadsheet()

    def get_all_values(self) -> list[list[str]]:
        return self.values

    def update(
        self,
        range_name: str,
        values: list[list[str]],
        **kwargs: object,
    ) -> object:
        self.last_update_range = range_name
        self.last_update_values = values
        return {"updatedRange": range_name}


def _config() -> TargetSheetConfig:
    return TargetSheetConfig.from_dict(
        {
            "spreadsheet_id": "sheet-id",
            "categories_sheet_name": "Categorie",
            "allowed_bank_tabs": ["Comune_bpm"],
            "protected_analysis_tabs": ["Categorie", "Andamento"],
            "transaction_start_row": 16,
            "bank_tab_columns": [
                "Data Valuta",
                "Importo",
                "Divisa",
                "Cat",
                "Descrizione",
            ],
        }
    )


def _transaction() -> Transaction:
    return Transaction(
        source_bank="Comune_bpm",
        transaction_date="01/02/2026",
        value_date="01/02/2026",
        amount="-16,00",
        currency="EUR",
        original_description="pagamento con carta",
        assigned_category="Regali",
    )


def test_find_next_transaction_row_uses_existing_data_block() -> None:
    sheet_values = [
        [], [], [], [], [], [], [], [], [], [], [], [],
        ["12", "€ 0,00"],
        [],
        ["Mese", "Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"],
        ["2", "01/02/2026", "-16", "EUR", "Regali", "pagamento 1"],
        ["2", "01/02/2026", "-3,57", "EUR", "Regali", "pagamento 2"],
    ]

    assert (
        find_next_transaction_row(sheet_values, 16, "with_month_formula")
        == 18
    )


def test_build_append_rows_includes_month_formula_when_needed() -> None:
    rows = build_append_rows(
        [_transaction()],
        18,
        _config(),
        "with_month_formula",
    )

    assert rows == [[
        "=MONTH(B18)",
        "01/02/2026",
        "-16,00",
        "EUR",
        "Regali",
        "pagamento con carta",
    ]]


def test_append_transactions_to_sheet_updates_expected_range() -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=[
            [], [], [], [], [], [], [], [], [], [], [], [],
            ["12", "€ 0,00"],
            [],
            ["Mese", "Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"],
            ["2", "01/02/2026", "-16", "EUR", "Regali", "pagamento 1"],
        ],
    )

    result = append_transactions_to_sheet(
        worksheet,
        [_transaction()],
        _config(),
    )

    assert result.start_row == 17
    assert result.updated_range == "A17:F17"
    assert worksheet.last_update_values == [[
        "=MONTH(B17)",
        "01/02/2026",
        "-16,00",
        "EUR",
        "Regali",
        "pagamento con carta",
    ]]
    assert worksheet.spreadsheet is not None
    assert worksheet.spreadsheet.batch_update_requests == [
        {
            "requests": [
                {
                    "copyPaste": {
                        "source": {
                            "sheetId": 123,
                            "startRowIndex": 15,
                            "endRowIndex": 16,
                        },
                        "destination": {
                            "sheetId": 123,
                            "startRowIndex": 16,
                            "endRowIndex": 17,
                        },
                        "pasteType": "PASTE_FORMAT",
                        "pasteOrientation": "NORMAL",
                    }
                }
            ]
        }
    ]


def test_append_transactions_to_sheet_orders_oldest_first() -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=[
            [], [], [], [], [], [], [], [], [], [], [], [],
            ["12", "€ 0,00"],
            [],
            ["Mese", "Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"],
        ],
    )
    newer_transaction = Transaction(
        source_bank="Comune_bpm",
        transaction_date="04/02/2026",
        value_date="04/02/2026",
        amount="-20,00",
        currency="EUR",
        original_description="movimento piu recente",
        assigned_category="Regali",
    )
    older_transaction = Transaction(
        source_bank="Comune_bpm",
        transaction_date="01/02/2026",
        value_date="01/02/2026",
        amount="-10,00",
        currency="EUR",
        original_description="movimento piu vecchio",
        assigned_category="Regali",
    )

    append_transactions_to_sheet(
        worksheet,
        [newer_transaction, older_transaction],
        _config(),
    )

    assert worksheet.last_update_values == [
        [
            "=MONTH(B16)",
            "01/02/2026",
            "-10,00",
            "EUR",
            "Regali",
            "movimento piu vecchio",
        ],
        [
            "=MONTH(B17)",
            "04/02/2026",
            "-20,00",
            "EUR",
            "Regali",
            "movimento piu recente",
        ],
    ]


def test_append_transactions_to_sheet_copies_format_to_all_new_rows() -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=[
            [], [], [], [], [], [], [], [], [], [], [], [],
            ["12", "€ 0,00"],
            [],
            ["Mese", "Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"],
            ["2", "01/02/2026", "-16", "EUR", "Regali", "pagamento 1"],
        ],
    )

    append_transactions_to_sheet(
        worksheet,
        [
            Transaction(
                source_bank="Comune_bpm",
                transaction_date="02/02/2026",
                value_date="02/02/2026",
                amount="-10,00",
                currency="EUR",
                original_description="movimento 2",
                assigned_category="Regali",
            ),
            Transaction(
                source_bank="Comune_bpm",
                transaction_date="03/02/2026",
                value_date="03/02/2026",
                amount="-20,00",
                currency="EUR",
                original_description="movimento 3",
                assigned_category="Regali",
            ),
        ],
        _config(),
    )

    assert worksheet.spreadsheet is not None
    assert worksheet.spreadsheet.batch_update_requests == [
        {
            "requests": [
                {
                    "copyPaste": {
                        "source": {
                            "sheetId": 123,
                            "startRowIndex": 15,
                            "endRowIndex": 16,
                        },
                        "destination": {
                            "sheetId": 123,
                            "startRowIndex": 16,
                            "endRowIndex": 18,
                        },
                        "pasteType": "PASTE_FORMAT",
                        "pasteOrientation": "NORMAL",
                    }
                }
            ]
        }
    ]


def test_detect_checkpoint_resume_count_matches_partial_tail() -> None:
    transactions = [
        Transaction(
            source_bank="Comune_bpm",
            transaction_date="01/02/2026",
            value_date="01/02/2026",
            amount="-10,00",
            currency="EUR",
            original_description="movimento 1",
            assigned_category="Regali",
        ),
        Transaction(
            source_bank="Comune_bpm",
            transaction_date="02/02/2026",
            value_date="02/02/2026",
            amount="-20,00",
            currency="EUR",
            original_description="movimento 2",
            assigned_category="Regali",
        ),
        Transaction(
            source_bank="Comune_bpm",
            transaction_date="03/02/2026",
            value_date="03/02/2026",
            amount="-30,00",
            currency="EUR",
            original_description="movimento 3",
            assigned_category="Regali",
        ),
    ]
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=[
            [], [], [], [], [], [], [], [], [], [], [], [],
            ["12", "€ 0,00"],
            [],
            ["Mese", "Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"],
            ["1", "31/01/2026", "-5,00", "EUR", "Regali", "movimento precedente"],
            ["2", "01/02/2026", "-10,00", "EUR", "Regali", "movimento 1"],
            ["2", "02/02/2026", "-20,00", "EUR", "Regali", "movimento 2"],
        ],
    )

    sheet_values = worksheet.get_all_values()
    next_row = find_next_transaction_row(sheet_values, 16, "with_month_formula")

    assert (
        detect_checkpoint_resume_count(
            sheet_values,
            transactions,
            _config(),
            "with_month_formula",
            next_row,
        )
        == 2
    )


def test_append_transactions_to_sheet_resumes_after_partial_append() -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=[
            [], [], [], [], [], [], [], [], [], [], [], [],
            ["12", "€ 0,00"],
            [],
            ["Mese", "Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"],
            ["1", "31/01/2026", "-5,00", "EUR", "Regali", "movimento precedente"],
            ["2", "01/02/2026", "-10,00", "EUR", "Regali", "movimento 1"],
            ["2", "02/02/2026", "-20,00", "EUR", "Regali", "movimento 2"],
        ],
    )
    transactions = [
        Transaction(
            source_bank="Comune_bpm",
            transaction_date="01/02/2026",
            value_date="01/02/2026",
            amount="-10,00",
            currency="EUR",
            original_description="movimento 1",
            assigned_category="Regali",
        ),
        Transaction(
            source_bank="Comune_bpm",
            transaction_date="02/02/2026",
            value_date="02/02/2026",
            amount="-20,00",
            currency="EUR",
            original_description="movimento 2",
            assigned_category="Regali",
        ),
        Transaction(
            source_bank="Comune_bpm",
            transaction_date="03/02/2026",
            value_date="03/02/2026",
            amount="-30,00",
            currency="EUR",
            original_description="movimento 3",
            assigned_category="Regali",
        ),
    ]

    result = append_transactions_to_sheet(
        worksheet,
        transactions,
        _config(),
    )

    assert result.start_row == 19
    assert result.row_count == 1
    assert result.updated_range == "A19:F19"
    assert result.skipped_existing_count == 2
    assert worksheet.last_update_values == [[
        "=MONTH(B19)",
        "03/02/2026",
        "-30,00",
        "EUR",
        "Regali",
        "movimento 3",
    ]]


def test_append_transactions_to_sheet_rejects_protected_or_unknown_layout(
) -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=[
            [], [], [], [], [], [], [], [], [], [], [], [], [], [],
            ["Header sbagliato"],
        ],
    )

    with pytest.raises(SheetWriterError):
        append_transactions_to_sheet(worksheet, [_transaction()], _config())


MONTH_HEADER = ["Mese", "Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"]


def _config_with_columns(columns: list[str]) -> TargetSheetConfig:
    return TargetSheetConfig.from_dict(
        {
            "spreadsheet_id": "sheet-id",
            "categories_sheet_name": "Categorie",
            "allowed_bank_tabs": ["Comune_bpm"],
            "protected_analysis_tabs": ["Categorie", "Andamento"],
            "transaction_start_row": 16,
            "bank_tab_columns": columns,
        }
    )


def _sheet(header: list[str], *data_rows: list[str]) -> list[list[str]]:
    return [
        [], [], [], [], [], [], [], [], [], [], [], [],
        ["12", "€ 0,00"],
        [],
        header,
        *[list(row) for row in data_rows],
    ]


def _tx(
    value_date: str,
    amount: str,
    description: str,
    *,
    category: str | None = "Regali",
) -> Transaction:
    return Transaction(
        source_bank="Comune_bpm",
        transaction_date=value_date,
        value_date=value_date,
        amount=amount,
        currency="EUR",
        original_description=description,
        assigned_category=category,
    )


def test_skip_existing_drops_movements_overlapping_in_the_middle() -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["1", "31/01/2026", "-5,00", "EUR", "Regali", "movimento precedente"],
            ["2", "01/02/2026", "-10,00", "EUR", "Regali", "movimento 1"],
            ["2", "02/02/2026", "-20,00", "EUR", "Regali", "movimento 2"],
            ["2", "05/02/2026", "-50,00", "EUR", "Regali", "movimento 5"],
        ),
    )
    transactions = [
        _tx("04/02/2026", "-40,00", "movimento 4"),
        _tx("02/02/2026", "-20,00", "movimento 2"),
        _tx("15/01/2026", "-1,00", "movimento dimenticato"),
        _tx("01/02/2026", "-10,00", "movimento 1"),
        _tx("03/02/2026", "-30,00", "movimento 3"),
    ]

    result = append_transactions_to_sheet(
        worksheet,
        transactions,
        _config(),
        skip_existing=True,
    )

    assert result.start_row == 20
    assert result.row_count == 3
    assert result.updated_range == "A20:F22"
    assert result.skipped_existing_count == 2
    assert worksheet.last_update_values == [
        ["=MONTH(B20)", "15/01/2026", "-1,00", "EUR", "Regali", "movimento dimenticato"],
        ["=MONTH(B21)", "03/02/2026", "-30,00", "EUR", "Regali", "movimento 3"],
        ["=MONTH(B22)", "04/02/2026", "-40,00", "EUR", "Regali", "movimento 4"],
    ]


def test_default_mode_only_skips_the_checkpoint_tail() -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["2", "01/02/2026", "-10,00", "EUR", "Regali", "movimento 1"],
            ["2", "05/02/2026", "-50,00", "EUR", "Regali", "movimento 5"],
        ),
    )

    result = append_transactions_to_sheet(
        worksheet,
        [
            _tx("01/02/2026", "-10,00", "movimento 1"),
            _tx("03/02/2026", "-30,00", "movimento 3"),
        ],
        _config(),
    )

    assert result.row_count == 2
    assert result.skipped_existing_count == 0
    assert result.updated_range == "A18:F19"


def test_skip_existing_treats_identical_movements_as_a_multiset() -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["2", "03/02/2026", "-1,20", "EUR", "Bar", "CAFFE CENTRALE"],
        ),
    )
    transactions = [
        _tx("03/02/2026", "-1,20", "CAFFE CENTRALE", category="Bar"),
        _tx("03/02/2026", "-1,20", "CAFFE CENTRALE", category="Bar"),
    ]

    result = append_transactions_to_sheet(
        worksheet,
        transactions,
        _config(),
        skip_existing=True,
    )

    assert result.row_count == 1
    assert result.skipped_existing_count == 1
    assert result.updated_range == "A17:F17"
    assert worksheet.last_update_values == [
        ["=MONTH(B17)", "03/02/2026", "-1,20", "EUR", "Bar", "CAFFE CENTRALE"],
    ]


def test_skip_existing_matches_values_formatted_by_the_sheet() -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["2", "3/2/2026", "-12,50 €", "EUR", "Spesa", "  Conad   CURNO "],
            ["2", "04/02/2026", "€ -1.234,56", "EUR", "Casa", "Rata mutuo"],
            ["2", "05/02/2026", "1.850", "EUR", "Stipendio", "Stipendio febbraio"],
        ),
    )
    transactions = [
        _tx("03/02/2026", "-12,50", "conad curno"),
        _tx("04/02/2026", "-1234,56", "RATA MUTUO"),
        _tx("05/02/2026", "1850,00", "Stipendio febbraio"),
        _tx("05/02/2026", "-12,50", "conad curno"),
    ]

    result = append_transactions_to_sheet(
        worksheet,
        transactions,
        _config(),
        skip_existing=True,
    )

    assert result.skipped_existing_count == 3
    assert result.row_count == 1
    assert worksheet.last_update_values == [
        ["=MONTH(B19)", "05/02/2026", "-12,50", "EUR", "Regali", "conad curno"],
    ]


def test_skip_existing_reads_columns_by_name_in_direct_mode() -> None:
    columns = ["Descrizione", "Importo", "Data Valuta", "Cat", "Divisa"]
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            columns,
            ["movimento 1", "-10", "01/02/2026", "Regali", "EUR"],
        ),
    )

    result = append_transactions_to_sheet(
        worksheet,
        [
            _tx("01/02/2026", "-10,00", "movimento 1"),
            _tx("02/02/2026", "-20,00", "movimento 2"),
        ],
        _config_with_columns(columns),
        skip_existing=True,
    )

    assert result.skipped_existing_count == 1
    assert result.updated_range == "A17:E17"
    assert worksheet.last_update_values == [
        ["movimento 2", "-20,00", "02/02/2026", "Regali", "EUR"],
    ]


def test_skip_existing_does_not_write_when_everything_is_present() -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["2", "01/02/2026", "-10,00", "EUR", "Regali", "movimento 1"],
            ["2", "02/02/2026", "-20,00", "EUR", "Regali", "movimento 2"],
        ),
    )

    result = append_transactions_to_sheet(
        worksheet,
        [
            _tx("02/02/2026", "-20,00", "movimento 2"),
            _tx("01/02/2026", "-10,00", "movimento 1"),
        ],
        _config(),
        skip_existing=True,
    )

    assert result.start_row == 18
    assert result.row_count == 0
    assert result.updated_range == ""
    assert result.skipped_existing_count == 2
    assert worksheet.last_update_range is None
    assert worksheet.last_update_values is None
    assert worksheet.spreadsheet is not None
    assert worksheet.spreadsheet.batch_update_requests == []


def test_skip_existing_on_empty_block_appends_everything() -> None:
    worksheet = FakeWorksheet(title="Comune_bpm", values=_sheet(MONTH_HEADER))

    result = append_transactions_to_sheet(
        worksheet,
        [_tx("01/02/2026", "-10,00", "movimento 1")],
        _config(),
        skip_existing=True,
    )

    assert result.start_row == 16
    assert result.row_count == 1
    assert result.skipped_existing_count == 0


def test_skip_existing_requires_date_amount_and_description_columns() -> None:
    columns = ["Data Valuta", "Importo", "Divisa", "Cat"]
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(["Mese", *columns]),
    )

    with pytest.raises(SheetWriterError, match="Descrizione"):
        append_transactions_to_sheet(
            worksheet,
            [_tx("01/02/2026", "-10,00", "movimento 1")],
            _config_with_columns(columns),
            skip_existing=True,
        )
    assert worksheet.last_update_values is None


def test_existing_transaction_signatures_skips_blank_and_short_rows() -> None:
    sheet_values = _sheet(
        MONTH_HEADER,
        ["2", "01/02/2026", "-10,00", "EUR", "Regali", "Movimento 1"],
        ["3"],
        ["2", "01/02/2026", "-10", "EUR", "", "movimento   1"],
        ["2", "02/02/2026", "-20,00"],
    )
    next_row = find_next_transaction_row(sheet_values, 16, "with_month_formula")

    signatures = existing_transaction_signatures(
        sheet_values,
        _config(),
        "with_month_formula",
        next_row,
    )

    assert next_row == 20
    assert signatures == Counter(
        {
            ("2026-02-01", "-10.00", "movimento 1"): 2,
            ("2026-02-02", "-20.00", ""): 1,
        }
    )


def test_append_via_gspread_forwards_skip_existing(monkeypatch) -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["2", "01/02/2026", "-10,00", "EUR", "Regali", "movimento 1"],
        ),
    )
    opened: dict[str, str] = {}

    class FakeSpreadsheetHandle:
        def worksheet(self, title: str) -> FakeWorksheet:
            opened["worksheet"] = title
            return worksheet

    class FakeClient:
        def open_by_key(self, key: str) -> FakeSpreadsheetHandle:
            opened["key"] = key
            return FakeSpreadsheetHandle()

    def fake_service_account(*, filename: str) -> FakeClient:
        opened["filename"] = filename
        return FakeClient()

    monkeypatch.setattr(sheet_writer.gspread, "service_account", fake_service_account)
    runtime = RuntimeConfig(
        google_service_account_json=Path("config/service-account-google.json"),
        gemini_api_key=None,
        target_sheet_config_path=Path("config/target_sheet.json"),
    )

    result = append_transactions_via_gspread(
        runtime,
        _config(),
        "Comune_bpm",
        [_tx("01/02/2026", "-10,00", "movimento 1")],
        skip_existing=True,
    )

    assert opened == {
        "filename": str(Path("config/service-account-google.json")),
        "key": "sheet-id",
        "worksheet": "Comune_bpm",
    }
    assert result.row_count == 0
    assert result.skipped_existing_count == 1
    assert worksheet.last_update_values is None


@dataclass
class PersistingWorksheet(FakeWorksheet):
    """Worksheet finto che riscrive davvero le righe aggiornate nei valori."""

    def update(
        self,
        range_name: str,
        values: list[list[str]],
        **kwargs: object,
    ) -> object:
        start_row = int(range_name.split(":")[0].lstrip("ABCDEF"))
        for offset, row in enumerate(values):
            row_index = start_row - 1 + offset
            while len(self.values) <= row_index:
                self.values.append([])
            self.values[row_index] = list(row)
        return super().update(range_name, values, **kwargs)


def _data_rows(worksheet: FakeWorksheet) -> list[list[str]]:
    return [row for row in worksheet.values[15:] if any(row)]


def _signatures(*transactions: Transaction) -> Counter:
    return Counter(transaction_dedupe_signature(tx) for tx in transactions)


def test_expected_existing_writes_the_repeated_movement_the_plan_kept() -> None:
    # C0/C15: il foglio ha un caffe', il file due identici. Il piano ha gia'
    # tolto quello presente e passa solo il secondo: non va scartato di nuovo.
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["11", "03/11/2026", "-1,20", "EUR", "Bar", "BAR CENTRALE DALMINE"],
        ),
    )
    coffee = _tx("03/11/2026", "-1,20", "BAR CENTRALE DALMINE", category="Bar")

    result = append_transactions_to_sheet(
        worksheet,
        [coffee],
        _config(),
        skip_existing=True,
        expected_existing=_signatures(coffee),
    )

    assert result.row_count == 1
    assert result.skipped_existing_count == 0
    assert result.missing_expected_count == 0
    assert worksheet.last_update_values == [
        ["=MONTH(B17)", "03/11/2026", "-1,20", "EUR", "Bar", "BAR CENTRALE DALMINE"],
    ]


def test_expected_existing_still_drops_rows_beyond_the_expected_ones() -> None:
    # Riapplicare lo stesso piano dopo una scrittura riuscita (o righe
    # aggiunte da altri dopo il piano) non deve duplicare il movimento.
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["11", "03/11/2026", "-1,20", "EUR", "Bar", "BAR CENTRALE DALMINE"],
            ["11", "03/11/2026", "-1,20 €", "EUR", "Bar", "bar centrale  dalmine"],
        ),
    )
    coffee = _tx("03/11/2026", "-1,20", "BAR CENTRALE DALMINE", category="Bar")
    other = _tx("04/11/2026", "-3,00", "EDICOLA")

    result = append_transactions_to_sheet(
        worksheet,
        [coffee, other],
        _config(),
        skip_existing=True,
        expected_existing=_signatures(coffee),
    )

    assert result.row_count == 1
    assert result.skipped_existing_count == 1
    assert result.missing_expected_count == 0
    assert worksheet.last_update_values == [
        ["=MONTH(B18)", "04/11/2026", "-3,00", "EUR", "Regali", "EDICOLA"],
    ]


def test_expected_existing_keeps_both_copies_across_files_of_one_run() -> None:
    # C0: due file dello stesso tab nello stesso giro, f1=[x] e f2=[x, x, y],
    # foglio vuoto. Il piano di f2 conta una x come gia' presente (quella di
    # f1) e passa [x, y]: alla fine il foglio deve avere x, x, y.
    worksheet = PersistingWorksheet(title="Comune_bpm", values=_sheet(MONTH_HEADER))
    fee = _tx("31/10/2026", "-1,00", "COMMISSIONI BONIFICO", category="Banca")
    other = _tx("01/11/2026", "-5,00", "PEDAGGIO", category="Auto")

    first = append_transactions_to_sheet(
        worksheet,
        [fee],
        _config(),
        skip_existing=True,
        expected_existing=Counter(),
    )
    second = append_transactions_to_sheet(
        worksheet,
        [fee, other],
        _config(),
        skip_existing=True,
        expected_existing=_signatures(fee),
    )

    assert (first.row_count, first.skipped_existing_count) == (1, 0)
    assert (second.row_count, second.skipped_existing_count) == (2, 0)
    assert second.missing_expected_count == 0
    assert _data_rows(worksheet) == [
        ["=MONTH(B16)", "31/10/2026", "-1,00", "EUR", "Banca", "COMMISSIONI BONIFICO"],
        ["=MONTH(B17)", "31/10/2026", "-1,00", "EUR", "Banca", "COMMISSIONI BONIFICO"],
        ["=MONTH(B18)", "01/11/2026", "-5,00", "EUR", "Auto", "PEDAGGIO"],
    ]

    # Rifare lo stesso giro (piano ricalcolato: foglio 2x, file 2x) non scrive.
    rerun = append_transactions_to_sheet(
        worksheet,
        [fee, fee, other],
        _config(),
        skip_existing=True,
        expected_existing=Counter(),
    )
    assert rerun.row_count == 0
    assert rerun.skipped_existing_count == 3


def test_expected_existing_reports_rows_the_plan_assumed_but_are_missing() -> None:
    # Il file precedente dello stesso giro non e' stato scritto: il piano dava
    # per presente una x che sul foglio non c'e'. Il movimento pianificato
    # viene scritto, ma il chiamante lo deve sapere.
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["10", "30/10/2026", "-9,00", "EUR", "Spesa", "CONAD"],
        ),
    )
    fee = _tx("31/10/2026", "-1,00", "COMMISSIONI BONIFICO", category="Banca")
    conad = _tx("30/10/2026", "-9,00", "CONAD", category="Spesa")

    result = append_transactions_to_sheet(
        worksheet,
        [fee],
        _config(),
        skip_existing=True,
        expected_existing=_signatures(fee, fee, conad),
    )

    assert result.row_count == 1
    assert result.skipped_existing_count == 0
    assert result.missing_expected_count == 2


def test_expected_existing_reports_missing_rows_even_when_nothing_is_written() -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["2", "01/02/2026", "-10,00", "EUR", "Regali", "movimento 1"],
        ),
    )
    present = _tx("01/02/2026", "-10,00", "movimento 1")
    gone = _tx("02/02/2026", "-20,00", "movimento cancellato")

    result = append_transactions_to_sheet(
        worksheet,
        [present],
        _config(),
        skip_existing=True,
        expected_existing=_signatures(gone),
    )

    assert result.row_count == 0
    assert result.skipped_existing_count == 1
    assert result.missing_expected_count == 1
    assert worksheet.last_update_values is None


def test_expected_existing_requires_skip_existing() -> None:
    worksheet = FakeWorksheet(title="Comune_bpm", values=_sheet(MONTH_HEADER))
    movement = _tx("01/02/2026", "-10,00", "movimento 1")

    with pytest.raises(SheetWriterError, match="skip_existing"):
        append_transactions_to_sheet(
            worksheet,
            [movement],
            _config(),
            expected_existing=_signatures(movement),
        )
    assert worksheet.last_update_values is None


def test_expected_existing_rejects_malformed_signatures() -> None:
    worksheet = FakeWorksheet(title="Comune_bpm", values=_sheet(MONTH_HEADER))

    with pytest.raises(SheetWriterError, match="firma di deduplica"):
        append_transactions_to_sheet(
            worksheet,
            [_tx("01/02/2026", "-10,00", "movimento 1")],
            _config(),
            skip_existing=True,
            expected_existing={("2026-02-01", "-10.00"): 1},
        )
    assert worksheet.last_update_values is None


def test_append_via_gspread_forwards_expected_existing(monkeypatch) -> None:
    worksheet = FakeWorksheet(
        title="Comune_bpm",
        values=_sheet(
            MONTH_HEADER,
            ["2", "01/02/2026", "-10,00", "EUR", "Regali", "movimento 1"],
        ),
    )
    movement = _tx("01/02/2026", "-10,00", "movimento 1")

    class FakeSpreadsheetHandle:
        def worksheet(self, title: str) -> FakeWorksheet:
            return worksheet

    class FakeClient:
        def open_by_key(self, key: str) -> FakeSpreadsheetHandle:
            return FakeSpreadsheetHandle()

    monkeypatch.setattr(
        sheet_writer.gspread,
        "service_account",
        lambda *, filename: FakeClient(),
    )
    runtime = RuntimeConfig(
        google_service_account_json=Path("config/service-account-google.json"),
        gemini_api_key=None,
        target_sheet_config_path=Path("config/target_sheet.json"),
    )

    result = append_transactions_via_gspread(
        runtime,
        _config(),
        "Comune_bpm",
        [movement],
        skip_existing=True,
        expected_existing=_signatures(movement),
    )

    assert result.row_count == 1
    assert result.skipped_existing_count == 0
    assert result.missing_expected_count == 0
