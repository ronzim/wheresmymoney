from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

import gspread

from wheresmymoney.models import Transaction
from wheresmymoney.normalization import (
    dedupe_signature,
    parse_sheet_amount,
    parse_sheet_date,
    transaction_dedupe_signature,
)
from wheresmymoney.runtime_config import RuntimeConfig, RuntimeConfigError
from wheresmymoney.target_config import TargetSheetConfig

DEDUPE_COLUMNS = ("Data Valuta", "Importo", "Descrizione")

DedupeSignature = tuple[str, str, str]


class SheetWriterError(ValueError):
    pass


@dataclass(frozen=True)
class AppendResult:
    worksheet_title: str
    start_row: int
    row_count: int
    updated_range: str
    skipped_existing_count: int = 0
    # Righe che il piano dava per gia' presenti (``expected_existing``) ma che
    # sul foglio non ci sono: un file precedente non e' stato scritto o qualcuno
    # ha cancellato righe dopo il piano.
    missing_expected_count: int = 0


class WorksheetLike(Protocol):
    title: str
    id: int
    spreadsheet: object

    def get_all_values(self) -> list[list[str]]:
        ...

    def update(
        self,
        range_name: str,
        values: list[list[str]],
        **kwargs: object,
    ) -> object:
        ...


def append_transactions_to_sheet(
    worksheet: WorksheetLike,
    transactions: list[Transaction] | tuple[Transaction, ...],
    target_config: TargetSheetConfig,
    *,
    skip_existing: bool = False,
    expected_existing: Mapping[DedupeSignature, int] | None = None,
) -> AppendResult:
    """Accoda i movimenti in fondo al blocco dati del tab, ordinati per data.

    Con ``skip_existing=False`` salta solo la coda gia' scritta da un import
    interrotto (``detect_checkpoint_resume_count``). Con ``skip_existing=True``
    scarta ogni movimento gia' presente in qualunque punto del tab, confrontando
    data valuta, importo e descrizione come multiinsieme: due movimenti identici
    nel file e uno sul foglio producono una sola riga nuova.

    ``expected_existing`` (solo con ``skip_existing=True``) dice, per firma di
    deduplica, quante righe il chiamante ha gia' dato per presenti e quindi
    tolto da ``transactions`` (per esempio il piano dell'import automatico:
    righe gia' sul foglio piu' quelle dei file precedenti dello stesso giro).
    Quelle righe del foglio sono gia' state "usate" e non devono scartare una
    seconda volta i movimenti passati: per ogni firma scartano un movimento solo
    le righe in piu' rispetto all'atteso, ``max(0, foglio - atteso)``. Cosi'
    un file con due movimenti identici e uno gia' sul foglio scrive davvero il
    secondo. Le righe attese ma assenti dal foglio sono contate in
    ``AppendResult.missing_expected_count``: i movimenti vengono scritti lo
    stesso, ma il chiamante deve sapere che il piano non corrisponde piu' al
    foglio.
    """
    if not transactions:
        raise SheetWriterError("No transactions to append")
    if expected_existing is not None and not skip_existing:
        raise SheetWriterError(
            "expected_existing si puo' usare solo con skip_existing=True"
        )

    target_config.ensure_writable_tab(worksheet.title)
    sheet_values = worksheet.get_all_values()
    header_row_index = target_config.transaction_start_row - 1
    header = _get_header_row(sheet_values, header_row_index)

    write_mode = _resolve_write_mode(header, target_config.bank_tab_columns)
    next_row = find_next_transaction_row(
        sheet_values,
        target_config.transaction_start_row,
        write_mode,
    )
    ordered_transactions = _sort_transactions_for_append(transactions)
    missing_expected_count = 0
    if skip_existing:
        existing_signatures = existing_transaction_signatures(
            sheet_values,
            target_config,
            write_mode,
            next_row,
        )
        if expected_existing is not None:
            expected_signatures = _expected_signature_counts(expected_existing)
            # Counter "-" tiene solo i conteggi positivi: max(0, a - b).
            missing_expected_count = sum(
                (expected_signatures - existing_signatures).values()
            )
            existing_signatures = existing_signatures - expected_signatures
        pending_transactions = _drop_existing_transactions(
            ordered_transactions,
            existing_signatures,
        )
        skipped_existing_count = len(ordered_transactions) - len(
            pending_transactions
        )
    else:
        skipped_existing_count = detect_checkpoint_resume_count(
            sheet_values,
            ordered_transactions,
            target_config,
            write_mode,
            next_row,
        )
        pending_transactions = ordered_transactions[skipped_existing_count:]

    if not pending_transactions:
        return AppendResult(
            worksheet_title=worksheet.title,
            start_row=next_row,
            row_count=0,
            updated_range="",
            skipped_existing_count=skipped_existing_count,
            missing_expected_count=missing_expected_count,
        )

    payload = build_append_rows(
        pending_transactions,
        next_row,
        target_config,
        write_mode,
    )
    updated_range = build_update_range(next_row, len(payload), write_mode)

    _copy_row_format_to_append_range(
        worksheet,
        template_row=next_row - 1,
        destination_start_row=next_row,
        row_count=len(payload),
    )

    worksheet.update(
        range_name=updated_range,
        values=payload,
        value_input_option="USER_ENTERED",
    )

    return AppendResult(
        worksheet_title=worksheet.title,
        start_row=next_row,
        row_count=len(payload),
        updated_range=updated_range,
        skipped_existing_count=skipped_existing_count,
        missing_expected_count=missing_expected_count,
    )


def append_transactions_via_gspread(
    runtime_config: RuntimeConfig,
    target_config: TargetSheetConfig,
    worksheet_title: str,
    transactions: list[Transaction] | tuple[Transaction, ...],
    *,
    skip_existing: bool = False,
    expected_existing: Mapping[DedupeSignature, int] | None = None,
) -> AppendResult:
    if runtime_config.google_service_account_json is None:
        raise RuntimeConfigError(
            "GOOGLE_SERVICE_ACCOUNT_JSON is required to append transactions"
        )

    client = gspread.service_account(
        filename=str(runtime_config.google_service_account_json)
    )
    worksheet = client.open_by_key(
        target_config.spreadsheet_id
    ).worksheet(worksheet_title)
    return append_transactions_to_sheet(
        worksheet,
        transactions,
        target_config,
        skip_existing=skip_existing,
        expected_existing=expected_existing,
    )


def find_next_transaction_row(
    sheet_values: list[list[str]],
    transaction_start_row: int,
    write_mode: str,
) -> int:
    first_data_column = 1 if write_mode == "with_month_formula" else 0
    last_non_empty_row = transaction_start_row - 1

    for row_index in range(transaction_start_row, len(sheet_values) + 1):
        row = sheet_values[row_index - 1]
        relevant_cells = row[first_data_column:]
        if any(
            cell.strip() for cell in relevant_cells if isinstance(cell, str)
        ):
            last_non_empty_row = row_index

    return last_non_empty_row + 1


def build_append_rows(
    transactions: list[Transaction] | tuple[Transaction, ...],
    start_row: int,
    target_config: TargetSheetConfig,
    write_mode: str,
) -> list[list[str]]:
    payload: list[list[str]] = []
    amount_index = _find_amount_column_index(target_config.bank_tab_columns)

    for offset, transaction in enumerate(transactions):
        row_number = start_row + offset
        transaction_cells = transaction.to_sheet_row(
            target_config.bank_tab_columns
        )
        transaction_cells[amount_index] = _format_amount_for_sheet(
            transaction_cells[amount_index]
        )
        if write_mode == "with_month_formula":
            payload.append([f"=MONTH(B{row_number})", *transaction_cells])
        else:
            payload.append(transaction_cells)

    return payload


def build_update_range(start_row: int, row_count: int, write_mode: str) -> str:
    end_row = start_row + row_count - 1
    if write_mode == "with_month_formula":
        return f"A{start_row}:F{end_row}"
    return f"A{start_row}:E{end_row}"


def detect_checkpoint_resume_count(
    sheet_values: list[list[str]],
    transactions: list[Transaction] | tuple[Transaction, ...],
    target_config: TargetSheetConfig,
    write_mode: str,
    next_row: int,
) -> int:
    if not transactions:
        return 0

    existing_signatures = _existing_row_signatures(
        sheet_values,
        target_config.transaction_start_row,
        next_row,
        write_mode,
        len(target_config.bank_tab_columns),
    )
    candidate_signatures = [
        _transaction_signature(transaction, target_config)
        for transaction in transactions
    ]

    max_overlap = min(len(existing_signatures), len(candidate_signatures))
    for overlap in range(max_overlap, 0, -1):
        if existing_signatures[-overlap:] == candidate_signatures[:overlap]:
            return overlap

    return 0


def existing_transaction_signatures(
    sheet_values: list[list[str]],
    target_config: TargetSheetConfig,
    write_mode: str,
    next_row: int,
) -> Counter[tuple[str, str, str]]:
    """Multiinsieme delle firme di deduplica delle righe dati gia' sul foglio.

    Legge "Data Valuta", "Importo" e "Descrizione" dalle righe
    ``transaction_start_row .. next_row - 1`` secondo la posizione in
    ``bank_tab_columns`` (spostata di una colonna se c'e' la colonna "Mese").
    Le righe vuote nel blocco vengono ignorate.
    """
    column_indexes = _dedupe_column_indexes(target_config.bank_tab_columns)
    offset = 1 if write_mode == "with_month_formula" else 0
    date_index, amount_index, description_index = (
        offset + index for index in column_indexes
    )

    signatures: Counter[tuple[str, str, str]] = Counter()
    last_row = min(next_row - 1, len(sheet_values))
    for row_index in range(target_config.transaction_start_row, last_row + 1):
        row = sheet_values[row_index - 1]
        raw_date = _cell_text(row, date_index)
        raw_amount = _cell_text(row, amount_index)
        description = _cell_text(row, description_index)
        if not (raw_date or raw_amount or description):
            continue
        signatures[
            dedupe_signature(
                parse_sheet_date(raw_date),
                parse_sheet_amount(raw_amount),
                description,
            )
        ] += 1
    return signatures


def _copy_row_format_to_append_range(
    worksheet: WorksheetLike,
    *,
    template_row: int,
    destination_start_row: int,
    row_count: int,
) -> None:
    if template_row < 1 or row_count < 1:
        return

    spreadsheet = getattr(worksheet, "spreadsheet", None)
    sheet_id = getattr(worksheet, "id", None)
    if spreadsheet is None or sheet_id is None:
        return

    batch_update = getattr(spreadsheet, "batch_update", None)
    if not callable(batch_update):
        return

    batch_update(
        {
            "requests": [
                {
                    "copyPaste": {
                        "source": {
                            "sheetId": sheet_id,
                            "startRowIndex": template_row - 1,
                            "endRowIndex": template_row,
                        },
                        "destination": {
                            "sheetId": sheet_id,
                            "startRowIndex": destination_start_row - 1,
                            "endRowIndex": (
                                destination_start_row - 1 + row_count
                            ),
                        },
                        "pasteType": "PASTE_FORMAT",
                        "pasteOrientation": "NORMAL",
                    }
                }
            ]
        }
    )


def _sort_transactions_for_append(
    transactions: list[Transaction] | tuple[Transaction, ...],
) -> list[Transaction]:
    return sorted(
        transactions,
        key=lambda transaction: (
            transaction.value_date,
            transaction.transaction_date,
        ),
    )


def _expected_signature_counts(
    expected_existing: Mapping[DedupeSignature, int],
) -> Counter[DedupeSignature]:
    counts: Counter[DedupeSignature] = Counter()
    for signature, count in expected_existing.items():
        key = tuple(signature)
        if len(key) != len(DEDUPE_COLUMNS):
            raise SheetWriterError(
                "expected_existing: firma di deduplica non valida "
                f"{signature!r} (attese data, importo e descrizione)"
            )
        if count > 0:
            counts[key] += int(count)
    return counts


def _drop_existing_transactions(
    transactions: list[Transaction],
    existing_signatures: Counter[tuple[str, str, str]],
) -> list[Transaction]:
    remaining = Counter(existing_signatures)
    pending: list[Transaction] = []
    for transaction in transactions:
        signature = transaction_dedupe_signature(transaction)
        if remaining[signature] > 0:
            remaining[signature] -= 1
            continue
        pending.append(transaction)
    return pending


def _dedupe_column_indexes(
    configured_columns: tuple[str, ...],
) -> tuple[int, int, int]:
    columns = list(configured_columns)
    missing = [column for column in DEDUPE_COLUMNS if column not in columns]
    if missing:
        raise SheetWriterError(
            "Per saltare i movimenti gia' presenti bank_tab_columns deve "
            f"includere le colonne {', '.join(DEDUPE_COLUMNS)}; "
            f"mancano: {', '.join(missing)}"
        )
    date_index, amount_index, description_index = (
        columns.index(column) for column in DEDUPE_COLUMNS
    )
    return date_index, amount_index, description_index


def _cell_text(row: list[str], index: int) -> str:
    if index >= len(row) or not isinstance(row[index], str):
        return ""
    return row[index].strip()


def _existing_row_signatures(
    sheet_values: list[list[str]],
    transaction_start_row: int,
    next_row: int,
    write_mode: str,
    column_count: int,
) -> list[tuple[str, ...]]:
    signatures: list[tuple[str, ...]] = []
    for row_index in range(transaction_start_row, next_row):
        row = sheet_values[row_index - 1]
        signature = _sheet_row_signature(row, write_mode, column_count)
        if any(cell for cell in signature):
            signatures.append(signature)
    return signatures


def _get_header_row(
    sheet_values: list[list[str]],
    header_row_index: int,
) -> list[str]:
    if header_row_index < 1 or header_row_index > len(sheet_values):
        raise SheetWriterError(
            "Header row is outside the current sheet bounds"
        )
    return sheet_values[header_row_index - 1]


def _resolve_write_mode(
    header_row: list[str],
    configured_columns: tuple[str, ...],
) -> str:
    normalized_header = [
        cell.strip() for cell in header_row if isinstance(cell, str)
    ]
    configured = list(configured_columns)

    if normalized_header[: len(configured)] == configured:
        return "direct"

    if normalized_header[: len(configured) + 1] == ["Mese", *configured]:
        return "with_month_formula"

    raise SheetWriterError(
        "Unexpected worksheet header for writer mapping: "
        f"{normalized_header}"
    )


def _find_amount_column_index(configured_columns: tuple[str, ...]) -> int:
    try:
        return list(configured_columns).index("Importo")
    except ValueError as exc:
        raise SheetWriterError(
            "The target sheet config must include the 'Importo' column"
        ) from exc


def _format_amount_for_sheet(value: str) -> str:
    return value.replace(".", ",")


def _transaction_signature(
    transaction: Transaction,
    target_config: TargetSheetConfig,
) -> tuple[str, ...]:
    transaction_cells = transaction.to_sheet_row(target_config.bank_tab_columns)
    amount_index = _find_amount_column_index(target_config.bank_tab_columns)
    transaction_cells[amount_index] = _format_amount_for_sheet(
        transaction_cells[amount_index]
    )
    return tuple(transaction_cells)


def _sheet_row_signature(
    row: list[str],
    write_mode: str,
    column_count: int,
) -> tuple[str, ...]:
    start_index = 1 if write_mode == "with_month_formula" else 0
    cells = list(row[start_index : start_index + column_count])
    if len(cells) < column_count:
        cells.extend([""] * (column_count - len(cells)))
    return tuple(cell.strip() if isinstance(cell, str) else "" for cell in cells)


# Alias pubblici riusati da storico e import automatico.
get_header_row = _get_header_row
resolve_write_mode = _resolve_write_mode
