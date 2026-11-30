from __future__ import annotations

from collections import Counter

import json
import zipfile
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
import requests

from wheresmymoney.auto_import import (
    FALLBACK_CATEGORY,
    PENDING_SOURCE,
    UNASSIGNED_SOURCE_BANK,
    AutoImportError,
    AutoImportReport,
    FileOutcome,
    ImportPlan,
    PlannedFile,
    PlannedTransaction,
    apply_import_plan,
    build_import_plan,
    compute_needs_review,
    format_review_table,
    load_plan,
    plan_from_dict,
    plan_summary_dict,
    plan_to_dict,
    review_items,
    save_plan,
    set_categories,
    summarize_plan,
)
from wheresmymoney.auto_import_config import AutoImportConfig
from wheresmymoney.categories import CategoryCatalog
from wheresmymoney.deterministic_rules import DeterministicRule
from wheresmymoney.drive_inbox import XLSX_MIME, DriveFile, DriveFileState, DriveInboxError
from wheresmymoney.history import HistoricalTransaction, parse_history_rows
from wheresmymoney.llm_categorizer import (
    LLMCategorization,
    LLMCategorizationBatch,
    SimilarTransactionExample,
)
from wheresmymoney.models import Transaction
from wheresmymoney.normalization import parse_sheet_amount
from wheresmymoney.parsers import ParsedStatement, ParserError
from wheresmymoney.runtime_config import RuntimeConfig
from wheresmymoney.sheet_writer import AppendResult, SheetWriterError, append_transactions_to_sheet
from wheresmymoney.target_config import TargetSheetConfig

TABS = ["Mattia", "Lisa", "Comune_bpm"]
CATALOG = CategoryCatalog(
    categories=("Spesa", "Ristoranti", "Stipendio", "Linus", "Casa", "Bar e caffe")
)


# --- fixture e fake -----------------------------------------------------------


def _target(spreadsheet_id: str = "sheet-id") -> TargetSheetConfig:
    return TargetSheetConfig.from_dict(
        {
            "spreadsheet_id": spreadsheet_id,
            "categories_sheet_name": "Categorie",
            "allowed_bank_tabs": TABS,
            "protected_analysis_tabs": ["Andamento"],
            "transaction_start_row": 3,
            "bank_tab_columns": ["Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"],
        }
    )


def _auto_config() -> AutoImportConfig:
    return AutoImportConfig.from_dict(
        {
            "drive_inbox_folder_id": "inbox-id",
            "banks": [
                {"tab": "Mattia", "filename_patterns": ["mattia"]},
                {"tab": "Lisa", "filename_patterns": ["lisa"]},
                {"tab": "Comune_bpm", "filename_patterns": ["comune.?bpm"]},
            ],
        }
    )


def _runtime(gemini_api_key: str | None = "test-key") -> RuntimeConfig:
    return RuntimeConfig(
        google_service_account_json=Path("service-account.json"),
        gemini_api_key=gemini_api_key,
        target_sheet_config_path=Path("config/target_sheet.json"),
    )


def _tx(description: str, amount: str, day: str = "03/11/2026") -> Transaction:
    return Transaction(
        source_bank=UNASSIGNED_SOURCE_BANK,
        transaction_date=day,
        value_date=day,
        amount=amount,
        currency="EUR",
        original_description=description,
    )


def _history(
    tab: str,
    description: str,
    amount: str,
    category: str,
    day: date = date(2026, 10, 1),
) -> HistoricalTransaction:
    return HistoricalTransaction(
        tab=tab,
        value_date=day,
        amount=parse_sheet_amount(amount),
        description=description,
        category=category,
    )


def _present(tab: str, transaction: Transaction, category: str = "Spesa") -> HistoricalTransaction:
    """Riga di storico identica (data valuta, importo, descrizione) al movimento."""
    return HistoricalTransaction(
        tab=tab,
        value_date=transaction.value_date,
        amount=transaction.amount,
        description=transaction.original_description,
        category=category,
    )


def _file(
    file_id: str,
    name: str,
    *,
    folder_hint: str | None = None,
    mime_type: str = XLSX_MIME,
) -> DriveFile:
    return DriveFile(
        id=file_id,
        name=name,
        mime_type=mime_type,
        parent_id="inbox-id" if folder_hint is None else f"folder-{folder_hint}",
        folder_hint=folder_hint,
        modified_time="2026-11-28T10:00:00.000Z",
    )


class FakeDrive:
    processed_folder_name = "Importati"
    rejected_folder_name = "Non_importati"

    def __init__(
        self,
        files: list[DriveFile],
        *,
        download_errors: dict[str, Exception] | None = None,
        move_errors: dict[str, Exception] | None = None,
    ) -> None:
        self.files = files
        self.download_errors = download_errors or {}
        self.move_errors = move_errors or {}
        self.downloaded: list[str] = []
        self.processed: list[str] = []
        self.rejected: list[str] = []
        # Stato attuale su Drive per id; di default quello visto al momento del piano.
        self.states: dict[str, DriveFileState] = {}
        self.state_errors: dict[str, Exception] = {}

    def list_statement_files(self) -> list[DriveFile]:
        return list(self.files)

    def get_file_state(self, file: DriveFile) -> DriveFileState:
        if file.id in self.state_errors:
            raise self.state_errors[file.id]
        return self.states.get(
            file.id,
            DriveFileState(
                parents=(file.parent_id,),
                modified_time=file.modified_time,
                md5_checksum=file.md5_checksum,
                trashed=False,
            ),
        )

    def download(self, file: DriveFile, destination_dir: Path) -> Path:
        if file.id in self.download_errors:
            raise self.download_errors[file.id]
        target = Path(destination_dir) / file.id / file.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"contenuto finto")
        self.downloaded.append(file.id)
        return target

    def move_to_processed(self, file: DriveFile) -> None:
        if file.id in self.move_errors:
            raise self.move_errors[file.id]
        self.processed.append(file.id)

    def move_to_rejected(self, file: DriveFile) -> None:
        if file.id in self.move_errors:
            raise self.move_errors[file.id]
        self.rejected.append(file.id)


@dataclass
class FakeStatements:
    """Parser finti indicizzati per id Drive (la cartella in cui FakeDrive scarica)."""

    statements: dict[str, tuple[str, tuple[Transaction, ...]]]
    texts: dict[str, str] = field(default_factory=dict)
    errors: dict[str, Exception] = field(default_factory=dict)
    parsed_banks: list[str] = field(default_factory=list)

    def detect(self, path: str | Path) -> str:
        file_id = Path(path).parent.name
        if file_id in self.errors:
            raise self.errors[file_id]
        return self.statements[file_id][0]

    def parse(self, path: str | Path, source_bank: str) -> ParsedStatement:
        self.parsed_banks.append(source_bank)
        parser_name, transactions = self.statements[Path(path).parent.name]
        return ParsedStatement(
            source_bank=source_bank,
            transactions=tuple(replace(tx, source_bank=source_bank) for tx in transactions),
            parser_name=parser_name,
        )

    def extract(self, path: Path) -> list[str]:
        text = self.texts.get(Path(path).parent.name, "")
        return [text] if text else []


class FakeCategorizer:
    """LLM finto: categoria per descrizione; senza voce -> ``llm_fallback``."""

    def __init__(self, categories: dict[str, str] | None = None, *, failures: int = 0) -> None:
        self.categories = categories or {}
        self.failures = failures
        self.calls: list[tuple[Transaction, ...]] = []
        self.providers: list[object] = []

    def __call__(self, transactions, catalog, runtime, *, similar_examples_provider=None):
        self.calls.append(tuple(transactions))
        self.providers.append(similar_examples_provider)
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("Gemini non raggiungibile")
        classified = []
        for transaction in transactions:
            category = self.categories.get(transaction.original_description)
            if category is None:
                classified.append(
                    LLMCategorization(
                        transaction=replace(
                            transaction,
                            assigned_category=FALLBACK_CATEGORY,
                            cleaned_description=transaction.original_description,
                        ),
                        classification_source="llm_fallback",
                        raw_response="{}",
                    )
                )
            else:
                classified.append(
                    LLMCategorization(
                        transaction=replace(
                            transaction,
                            assigned_category=category,
                            cleaned_description=f"pulito {transaction.original_description.lower()}",
                        ),
                        classification_source="llm",
                        raw_response="{}",
                    )
                )
        return LLMCategorizationBatch(classified=tuple(classified))


def _empty_history() -> dict[str, list[HistoricalTransaction]]:
    return {tab: [] for tab in TABS}


def _build(
    tmp_path: Path,
    drive: FakeDrive,
    statements: FakeStatements,
    *,
    history: dict[str, list[HistoricalTransaction]] | None = None,
    rules: tuple[DeterministicRule, ...] = (),
    categorizer: FakeCategorizer | None = None,
    use_llm: bool = True,
    runtime: RuntimeConfig | None = None,
    llm_attempts: int = 2,
    outputs: list[str] | None = None,
) -> ImportPlan:
    return build_import_plan(
        runtime_config=runtime or _runtime(),
        target_config=_target(),
        auto_config=_auto_config(),
        drive=drive,
        category_catalog=CATALOG,
        rules=rules,
        history_by_tab=_empty_history() if history is None else history,
        work_dir=tmp_path / "work",
        use_llm=use_llm,
        llm_attempts=llm_attempts,
        categorize_func=categorizer or FakeCategorizer(),
        parse_statement_func=statements.parse,
        detect_parser_func=statements.detect,
        extract_cells_func=statements.extract,
        now=datetime(2026, 11, 29, 18, 0, 0),
        output_func=outputs.append if outputs is not None else (lambda _message: None),
    )


def _by_id(plan: ImportPlan) -> dict[str, PlannedTransaction]:
    return {
        planned.id: planned for planned_file in plan.files for planned in planned_file.transactions
    }


# --- build_import_plan ----------------------------------------------------------


def test_build_plan_multi_file_happy_path(tmp_path: Path) -> None:
    salary = _tx("STIPENDIO NOVEMBRE", "2000,00")
    esselunga = _tx("PAGAMENTO POS ESSELUNGA BERGAMO CARTA 1234", "-45,10")
    kebab = _tx("KEBAB DALMINE", "-8,50")
    old_transfer = _tx("BONIFICO A MARIO ROSSI", "-100,00", day="01/11/2026")
    pam = _tx("PAM CENTRO BERGAMO", "-7,20")
    vet = _tx("CLINICA VETERINARIA", "-60,00")
    drive = FakeDrive(
        [
            _file("f-mattia", "movimentiContoMattia.xlsx"),
            _file("f-lisa", "export.xlsx", folder_hint="Lisa"),
        ]
    )
    statements = FakeStatements(
        {
            "f-mattia": ("structured_xlsx", (salary, esselunga, kebab, old_transfer)),
            "f-lisa": ("signed_amount_xlsx", (pam, vet)),
        }
    )
    history = _empty_history()
    history["Mattia"] = [
        _history("Mattia", "PAGAMENTO POS ESSELUNGA BERGAMO CARTA 9999", "-30,00", "Spesa"),
        _history("Mattia", "PAGAMENTO POS ESSELUNGA BERGAMO CARTA 1111", "-12,00", "Spesa"),
        _history("Mattia", "PAGAMENTO POS ESSELUNGA BERGAMO CARTA 2222", "-80,00", "Spesa"),
        _present("Mattia", old_transfer, category="Casa"),
    ]
    categorizer = FakeCategorizer(
        {"KEBAB DALMINE": "Ristoranti", "PAM CENTRO BERGAMO": "Ristoranti"}
    )
    outputs: list[str] = []

    plan = _build(
        tmp_path,
        drive,
        statements,
        history=history,
        rules=(DeterministicRule(contains="STIPENDIO", category="Stipendio"),),
        categorizer=categorizer,
        outputs=outputs,
    )

    assert plan.version == 1
    assert plan.created_at == "2026-11-29T18:00:00"
    assert plan.spreadsheet_id == "sheet-id"
    assert plan.categories == CATALOG.categories
    assert plan.llm_used is True
    mattia, lisa = plan.files
    assert (mattia.status, mattia.tab, mattia.parser_name) == ("ready", "Mattia", "structured_xlsx")
    assert "pattern 'mattia'" in mattia.detection_reason
    assert (mattia.parsed_count, mattia.already_present_count) == (4, 1)
    assert (lisa.status, lisa.tab, lisa.detection_reason) == (
        "ready",
        "Lisa",
        "sottocartella 'Lisa'",
    )
    assert statements.parsed_banks == [UNASSIGNED_SOURCE_BANK, UNASSIGNED_SOURCE_BANK]

    planned = _by_id(plan)
    assert list(planned) == ["1-1", "1-2", "1-3", "2-1", "2-2"]
    assert {p.transaction.source_bank for p in mattia.transactions} == {"Mattia"}
    assert {p.transaction.source_bank for p in lisa.transactions} == {"Lisa"}

    rule_item = planned["1-1"]
    assert (rule_item.source, rule_item.transaction.assigned_category) == ("rule", "Stipendio")
    assert rule_item.note == "regola: STIPENDIO"
    assert rule_item.similar_examples == ()
    assert rule_item.needs_review is False

    history_item = planned["1-2"]
    assert (history_item.source, history_item.transaction.assigned_category) == ("history", "Spesa")
    assert history_item.note == "storico: 3 movimenti, 100% 'Spesa'"
    assert history_item.similar_examples[0].assigned_category == "Spesa"
    assert history_item.history_counts == (("Spesa", 3),)
    assert history_item.needs_review is False

    llm_item = planned["1-3"]
    assert (llm_item.source, llm_item.transaction.assigned_category) == ("llm", "Ristoranti")
    assert llm_item.transaction.cleaned_description == "pulito kebab dalmine"
    assert llm_item.note == "llm: pulito kebab dalmine"
    assert llm_item.needs_review is False

    assert planned["2-1"].source == "llm"
    fallback_item = planned["2-2"]
    assert (fallback_item.source, fallback_item.transaction.assigned_category) == (
        "llm_fallback",
        FALLBACK_CATEGORY,
    )
    assert fallback_item.needs_review is True

    # Una sola chiamata LLM per tutti i file, nell'ordine dei file, con esempi storici.
    assert len(categorizer.calls) == 1
    assert [tx.original_description for tx in categorizer.calls[0]] == [
        "KEBAB DALMINE",
        "PAM CENTRO BERGAMO",
        "CLINICA VETERINARIA",
    ]
    assert [tx.source_bank for tx in categorizer.calls[0]] == ["Mattia", "Lisa", "Lisa"]
    assert callable(categorizer.providers[0])

    assert outputs[0] == "File in attesa nella cartella Drive: 2"
    assert any(
        line.startswith("[1/2] movimentiContoMattia.xlsx -> Mattia")
        and "4 movimenti, 1 gia' presenti, 3 nuovi" in line
        for line in outputs
    )
    assert any(line.startswith("[2/2] Lisa/export.xlsx -> Lisa") for line in outputs)
    assert outputs[-1].startswith("Categorie proposte:")
    assert "da rivedere: 1" in outputs[-1]


def test_build_plan_with_empty_inbox_returns_empty_plan(tmp_path: Path) -> None:
    outputs: list[str] = []

    plan = _build(tmp_path, FakeDrive([]), FakeStatements({}), outputs=outputs)

    assert plan.files == ()
    assert outputs == ["Nessun file in attesa nella cartella Drive."]


def test_build_plan_rejects_unusable_files_without_stopping(tmp_path: Path) -> None:
    good = _tx("SPESA CONAD CURNO", "-23,00")
    drive = FakeDrive(
        [
            _file("f-unknown", "estratto.xlsx"),
            _file("f-pdf", "foto.pdf", mime_type="application/pdf"),
            _file("f-doc", "Note spese", mime_type="application/vnd.google-apps.document"),
            _file("f-broken", "rotto_lisa.xlsx"),
            _file("f-empty", "vuoto_lisa.xlsx"),
            _file("f-good", "comune_bpm.xlsx"),
        ]
    )
    statements = FakeStatements(
        {
            "f-unknown": ("structured_xlsx", (good,)),
            "f-empty": ("structured_xlsx", ()),
            "f-good": ("structured_xlsx", (good,)),
        },
        errors={
            "f-pdf": ParserError("Unsupported file extension: .pdf"),
            "f-broken": zipfile.BadZipFile("File is not a zip file"),
        },
    )

    plan = _build(tmp_path, drive, statements, use_llm=False)

    statuses = {planned_file.file.id: planned_file for planned_file in plan.files}
    unknown = statuses["f-unknown"]
    assert unknown.status == "rejected"
    assert unknown.parser_name == "structured_xlsx"
    assert unknown.parsed_count == 1
    assert "Impossibile riconoscere il conto" in unknown.error
    assert "Mattia, Lisa, Comune_bpm" in unknown.error
    assert statuses["f-pdf"].status == "rejected"
    assert "Unsupported file extension" in statuses["f-pdf"].error
    assert statuses["f-doc"].status == "rejected"
    assert "application/vnd.google-apps.document" in statuses["f-doc"].error
    assert statuses["f-broken"].status == "rejected"
    assert "BadZipFile" in statuses["f-broken"].error
    assert statuses["f-empty"].status == "rejected"
    assert statuses["f-empty"].error == "nessun movimento trovato nel file"
    assert statuses["f-good"].status == "ready"
    assert "f-doc" not in drive.downloaded


def test_build_plan_download_error_is_transient(tmp_path: Path) -> None:
    drive = FakeDrive(
        [_file("f-down", "mattia.xlsx"), _file("f-ok", "lisa.xlsx")],
        download_errors={
            "f-down": DriveInboxError("Download di 'mattia.xlsx': HTTP 503: Backend Error")
        },
    )
    statements = FakeStatements({"f-ok": ("structured_xlsx", (_tx("CONAD", "-5,00"),))})

    plan = _build(tmp_path, drive, statements, use_llm=False)

    down, ok = plan.files
    assert down.status == "error"
    assert "HTTP 503" in down.error
    assert down.tab is None
    assert ok.status == "ready"


def test_build_plan_nothing_new_when_every_movement_is_already_in_the_sheet(tmp_path: Path) -> None:
    first = _tx("CONAD CURNO", "-40,00")
    second = _tx("STIPENDIO", "1500,00")
    history = _empty_history()
    history["Lisa"] = [_present("Lisa", first), _present("Lisa", second, "Stipendio")]
    categorizer = FakeCategorizer()

    plan = _build(
        tmp_path,
        FakeDrive([_file("f1", "lisa.xlsx")]),
        FakeStatements({"f1": ("structured_xlsx", (first, second))}),
        history=history,
        categorizer=categorizer,
    )

    (planned_file,) = plan.files
    assert planned_file.status == "nothing_new"
    assert planned_file.tab == "Lisa"
    assert (planned_file.parsed_count, planned_file.already_present_count) == (2, 2)
    assert planned_file.transactions == ()
    assert categorizer.calls == []


def test_build_plan_dedupes_against_history_and_across_files_of_the_same_run(
    tmp_path: Path,
) -> None:
    coffee = _tx("BAR SPORT CAFFE", "-1,20")
    october = _tx("AFFITTO OTTOBRE", "-700,00", day="01/10/2026")
    shared = _tx("CONAD CURNO", "-55,00", day="30/10/2026")
    november = _tx("AFFITTO NOVEMBRE", "-700,00", day="01/11/2026")
    unknown_bank_extra = _tx("FARMACIA", "-9,90", day="02/11/2026")
    history = _empty_history()
    history["Lisa"] = [_present("Lisa", coffee, "Bar e caffe")]
    drive = FakeDrive(
        [
            _file("f-oct", "lisa_ottobre.xlsx"),
            _file("f-nov", "lisa_novembre.xlsx"),
            _file("f-anon", "export.xlsx"),
        ]
    )
    statements = FakeStatements(
        {
            # Due caffe' identici nel file e uno gia' sul foglio: uno solo e' nuovo.
            "f-oct": ("structured_xlsx", (coffee, coffee, october, shared)),
            # Export sovrapposto al precedente: "shared" e' gia' pianificato.
            "f-nov": ("structured_xlsx", (shared, november)),
            # Nessun indizio dal nome: riconosciuto dalla sovrapposizione forte (2 su 3)
            # con i movimenti dei file precedenti.
            "f-anon": ("structured_xlsx", (shared, november, unknown_bank_extra)),
        }
    )

    plan = _build(tmp_path, drive, statements, history=history, use_llm=False)

    oct_file, nov_file, anon_file = plan.files
    assert [p.transaction.original_description for p in oct_file.transactions] == [
        "BAR SPORT CAFFE",
        "AFFITTO OTTOBRE",
        "CONAD CURNO",
    ]
    assert oct_file.already_present_count == 1
    assert [p.transaction.original_description for p in nov_file.transactions] == [
        "AFFITTO NOVEMBRE"
    ]
    assert nov_file.already_present_count == 1
    assert anon_file.tab == "Lisa"
    assert "gia' presenti nel tab 'Lisa'" in anon_file.detection_reason
    assert [p.transaction.original_description for p in anon_file.transactions] == ["FARMACIA"]
    assert anon_file.already_present_count == 2


def test_categorization_precedence_rule_then_history_then_llm(tmp_path: Path) -> None:
    rule_and_history = _tx("ESSELUNGA STIPENDIO BUONI", "-10,00")
    stale_history = _tx("NEGOZIO VECCHIO", "-15,00")
    tied_history = _tx("AMAZON MARKETPLACE", "-20,00")
    history = _empty_history()
    history["Mattia"] = [
        *[_history("Mattia", "ESSELUNGA STIPENDIO BUONI", "-5,00", "Spesa") for _ in range(3)],
        *[_history("Mattia", "NEGOZIO VECCHIO", "-5,00", "Categoria dismessa") for _ in range(3)],
        _history("Mattia", "AMAZON MARKETPLACE", "-5,00", "Casa"),
        _history("Mattia", "AMAZON MARKETPLACE", "-6,00", "Casa"),
        _history("Mattia", "AMAZON MARKETPLACE", "-7,00", "Spesa"),
        _history("Mattia", "AMAZON MARKETPLACE", "-8,00", "Spesa"),
    ]
    categorizer = FakeCategorizer({"NEGOZIO VECCHIO": "Casa", "AMAZON MARKETPLACE": "Casa"})

    plan = _build(
        tmp_path,
        FakeDrive([_file("f1", "mattia.xlsx")]),
        FakeStatements(
            {"f1": ("structured_xlsx", (rule_and_history, stale_history, tied_history))}
        ),
        history=history,
        rules=(DeterministicRule(contains="stipendio", category="Stipendio"),),
        categorizer=categorizer,
    )

    planned = _by_id(plan)
    assert (planned["1-1"].source, planned["1-1"].transaction.assigned_category) == (
        "rule",
        "Stipendio",
    )
    assert planned["1-2"].source == "llm"
    assert planned["1-3"].source == "llm"
    assert [tx.original_description for tx in categorizer.calls[0]] == [
        "NEGOZIO VECCHIO",
        "AMAZON MARKETPLACE",
    ]
    assert planned["1-3"].history_counts == (("Casa", 2), ("Spesa", 2))


@pytest.mark.parametrize(
    ("use_llm", "gemini_api_key"),
    [(False, "test-key"), (True, None)],
)
def test_without_llm_categories_are_left_pending_for_review(
    tmp_path: Path,
    use_llm: bool,
    gemini_api_key: str | None,
) -> None:
    categorizer = FakeCategorizer({"KEBAB DALMINE": "Ristoranti"})

    plan = _build(
        tmp_path,
        FakeDrive([_file("f1", "mattia.xlsx")]),
        FakeStatements({"f1": ("structured_xlsx", (_tx("KEBAB DALMINE", "-8,50"),))}),
        categorizer=categorizer,
        use_llm=use_llm,
        runtime=_runtime(gemini_api_key),
    )

    (planned,) = plan.files[0].transactions
    assert planned.source == PENDING_SOURCE
    assert planned.transaction.assigned_category == FALLBACK_CATEGORY
    assert planned.transaction.cleaned_description == "KEBAB DALMINE"
    assert planned.needs_review is True
    assert plan.llm_used is False
    assert categorizer.calls == []


def test_llm_disagreeing_with_history_needs_review(tmp_path: Path) -> None:
    pizza = _tx("PIZZERIA DA MARIO BERGAMO", "-30,00")
    trattoria = _tx("TRATTORIA DA GINO", "-42,00")
    history = _empty_history()
    history["Mattia"] = [
        _history("Mattia", "PIZZERIA DA MARIO", "-25,00", "Ristoranti"),
        _history("Mattia", "TRATTORIA DA GINO", "-40,00", "Ristoranti"),
    ]
    categorizer = FakeCategorizer(
        {pizza.original_description: "Spesa", trattoria.original_description: "Ristoranti"}
    )

    plan = _build(
        tmp_path,
        FakeDrive([_file("f1", "mattia.xlsx")]),
        FakeStatements({"f1": ("structured_xlsx", (pizza, trattoria))}),
        history=history,
        categorizer=categorizer,
    )

    planned = _by_id(plan)
    assert planned["1-1"].similar_examples[0].assigned_category == "Ristoranti"
    assert planned["1-1"].transaction.assigned_category == "Spesa"
    assert planned["1-1"].needs_review is True
    assert planned["1-2"].needs_review is False


def test_llm_total_failure_falls_back_after_retries(tmp_path: Path) -> None:
    categorizer = FakeCategorizer({"KEBAB DALMINE": "Ristoranti"}, failures=5)

    plan = _build(
        tmp_path,
        FakeDrive([_file("f1", "mattia.xlsx")]),
        FakeStatements({"f1": ("structured_xlsx", (_tx("KEBAB DALMINE", "-8,50"),))}),
        categorizer=categorizer,
        llm_attempts=2,
    )

    (planned,) = plan.files[0].transactions
    assert len(categorizer.calls) == 2
    assert planned.source == "llm_retry_fallback"
    assert planned.transaction.assigned_category == FALLBACK_CATEGORY
    assert planned.needs_review is True
    assert "non raggiungibile" in planned.note


def test_llm_category_outside_the_catalog_becomes_fallback(tmp_path: Path) -> None:
    categorizer = FakeCategorizer({"KEBAB DALMINE": "Categoria inventata"})

    plan = _build(
        tmp_path,
        FakeDrive([_file("f1", "mattia.xlsx")]),
        FakeStatements({"f1": ("structured_xlsx", (_tx("KEBAB DALMINE", "-8,50"),))}),
        categorizer=categorizer,
    )

    (planned,) = plan.files[0].transactions
    assert planned.source == "llm_fallback"
    assert planned.transaction.assigned_category == FALLBACK_CATEGORY
    assert planned.needs_review is True


def test_llm_results_are_matched_by_position_with_identical_movements(tmp_path: Path) -> None:
    duplicate = _tx("PRELIEVO BANCOMAT", "-50,00")

    class PositionalCategorizer(FakeCategorizer):
        def __call__(self, transactions, catalog, runtime, *, similar_examples_provider=None):
            categories = iter(["Casa", "Spesa"])
            return LLMCategorizationBatch(
                classified=tuple(
                    LLMCategorization(
                        transaction=replace(tx, assigned_category=next(categories)),
                        classification_source="llm",
                        raw_response="{}",
                    )
                    for tx in transactions
                )
            )

    plan = _build(
        tmp_path,
        FakeDrive([_file("f1", "mattia.xlsx")]),
        FakeStatements({"f1": ("structured_xlsx", (duplicate, duplicate))}),
        categorizer=PositionalCategorizer(),
    )

    assert [p.transaction.assigned_category for p in plan.files[0].transactions] == [
        "Casa",
        "Spesa",
    ]


def test_compute_needs_review_rules() -> None:
    example = SimilarTransactionExample(
        source_bank="Mattia",
        amount=Decimal("-5.00"),
        currency="EUR",
        original_description="CONAD",
        assigned_category="Spesa",
    )
    assert compute_needs_review("rule", "Spesa", ()) is False
    assert compute_needs_review("history", "Spesa", (example,)) is False
    assert compute_needs_review("llm", "Spesa", (example,)) is False
    assert compute_needs_review("llm", "Casa", (example,)) is True
    assert compute_needs_review("llm", "Casa", ()) is False
    assert compute_needs_review("llm_fallback", FALLBACK_CATEGORY, ()) is True
    assert compute_needs_review("pending", FALLBACK_CATEGORY, ()) is True
    assert compute_needs_review("rule", FALLBACK_CATEGORY, ()) is True
    assert compute_needs_review("llm", None, ()) is True


# --- piano JSON -------------------------------------------------------------------


def _rich_plan(tmp_path: Path) -> ImportPlan:
    coffee = _tx("BAR SPORT CAFFE", "-1,20")
    history = _empty_history()
    history["Mattia"] = [
        _history("Mattia", "BAR SPORT CAFFE", "-1,10", "Bar e caffe", day=date(2026, 9, 3)),
    ]
    drive = FakeDrive(
        [
            _file("f-mattia", "mattia.xlsx", folder_hint="Mattia"),
            _file("f-bad", "foto.pdf", mime_type="application/pdf"),
            _file("f-down", "lisa.xlsx"),
        ],
        download_errors={"f-down": DriveInboxError("HTTP 503")},
    )
    statements = FakeStatements(
        {
            "f-mattia": (
                "structured_xlsx",
                (coffee, coffee, _tx("STIPENDIO", "1800,00"), _tx("KEBAB DALMINE", "-8,50")),
            )
        },
        errors={"f-bad": ParserError("Unsupported file extension: .pdf")},
    )
    return _build(
        tmp_path,
        drive,
        statements,
        history=history,
        rules=(DeterministicRule(contains="STIPENDIO", category="Stipendio"),),
        categorizer=FakeCategorizer(
            {"BAR SPORT CAFFE": "Bar e caffe", "KEBAB DALMINE": "Ristoranti"}
        ),
    )


def test_plan_json_round_trip_keeps_duplicates_and_similar_examples(tmp_path: Path) -> None:
    plan = _rich_plan(tmp_path)
    path = tmp_path / "out" / "plan.json"

    assert save_plan(plan, path) == path
    restored = load_plan(path)

    assert restored == plan
    assert [p.transaction.original_description for p in restored.files[0].transactions].count(
        "BAR SPORT CAFFE"
    ) == 2
    assert restored.files[0].transactions[0].similar_examples[0].value_date == "03/09/2026"
    assert not path.with_name("plan.json.tmp").exists()

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert set(raw) == {
        "version",
        "created_at",
        "spreadsheet_id",
        "llm_used",
        "categories",
        "files",
        "ignored_items",
    }
    file_payload = raw["files"][0]
    assert set(file_payload["file"]) == {
        "id",
        "name",
        "mime_type",
        "parent_id",
        "folder_hint",
        "modified_time",
        "md5_checksum",
    }
    assert {
        "status",
        "tab",
        "parser_name",
        "detection_reason",
        "parsed_count",
        "already_present_count",
        "already_present_signatures",
        "error",
        "transactions",
    } <= set(file_payload)
    tx_payload = file_payload["transactions"][0]
    assert {
        "id",
        "transaction_date",
        "value_date",
        "amount",
        "currency",
        "original_description",
        "cleaned_description",
        "category",
        "source",
        "needs_review",
        "reviewed",
        "note",
        "similar_examples",
    } <= set(tx_payload)
    assert tx_payload["value_date"] == "2026-11-03"
    assert tx_payload["amount"] == "-1.20"
    assert set(tx_payload["similar_examples"][0]) >= {
        "tab",
        "value_date",
        "amount",
        "description",
        "category",
    }
    assert [f["status"] for f in raw["files"]] == ["ready", "rejected", "error"]


def test_plan_json_preserves_non_ascii_text(tmp_path: Path) -> None:
    plan = _build(
        tmp_path,
        FakeDrive([_file("f1", "mattia.xlsx")]),
        FakeStatements({"f1": ("structured_xlsx", (_tx("CAFFÈ PERÙ €", "-2,00"),))}),
        use_llm=False,
    )
    path = save_plan(plan, tmp_path / "plan.json")

    assert "CAFFÈ PERÙ €" in path.read_text(encoding="utf-8")
    assert load_plan(path) == plan


def _mutated(plan: ImportPlan, mutate) -> dict:
    raw = plan_to_dict(plan)
    mutate(raw)
    return raw


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda raw: raw.update(version=2), "Versione del piano non supportata"),
        (lambda raw: raw.pop("files"), "manca 'files'"),
        (
            lambda raw: raw["files"][0]["transactions"][0].update(amount="dodici"),
            "non e' un importo",
        ),
        (
            lambda raw: raw["files"][0]["transactions"][0].update(value_date="03/11/2026"),
            "AAAA-MM-GG",
        ),
        (lambda raw: raw["files"][0]["transactions"][1].update(id="1-1"), "duplicato"),
        (lambda raw: raw["files"][0].update(status="boh"), "non ammesso"),
        (lambda raw: raw["files"][0].update(tab=None), "nessun tab"),
        (lambda raw: raw["files"][0]["transactions"][0].update(needs_review="si"), "true o false"),
        (
            lambda raw: raw["files"][0]["transactions"][0].pop("original_description"),
            "original_description",
        ),
    ],
)
def test_plan_from_dict_rejects_malformed_plans(tmp_path: Path, mutate, message: str) -> None:
    raw = _mutated(_rich_plan(tmp_path), mutate)

    with pytest.raises(AutoImportError, match=message):
        plan_from_dict(raw)


def test_load_plan_reports_missing_and_invalid_files(tmp_path: Path) -> None:
    with pytest.raises(AutoImportError, match="Piano non trovato"):
        load_plan(tmp_path / "manca.json")

    broken = tmp_path / "broken.json"
    broken.write_text("{non json", encoding="utf-8")
    with pytest.raises(AutoImportError, match="non e' un JSON valido"):
        load_plan(broken)

    with pytest.raises(AutoImportError, match="oggetto JSON"):
        plan_from_dict(["non", "un", "piano"])


# --- revisione ------------------------------------------------------------------


def test_set_categories_updates_reviewed_items_only(tmp_path: Path) -> None:
    plan = _rich_plan(tmp_path)
    before = _by_id(plan)
    assert before["1-4"].source == "llm"

    updated = set_categories(plan, {"1-4": "spesa", " 1-2 ": "Bar e caffe", "1-1": ""})

    after = _by_id(updated)
    assert after["1-4"].transaction.assigned_category == "Spesa"
    assert (after["1-4"].reviewed, after["1-4"].needs_review, after["1-4"].source) == (
        True,
        False,
        "llm",
    )
    assert after["1-2"].transaction.assigned_category == "Bar e caffe"
    assert after["1-1"].transaction.assigned_category is None
    assert after["1-3"] == before["1-3"]
    assert updated.files[1:] == plan.files[1:]
    # Il piano originale non cambia.
    assert _by_id(plan)["1-4"].transaction.assigned_category == "Ristoranti"


def test_set_categories_rejects_unknown_ids_and_categories_atomically(tmp_path: Path) -> None:
    plan = _rich_plan(tmp_path)

    with pytest.raises(AutoImportError) as excinfo:
        set_categories(plan, {"1-4": "Spesa", "9-9": "Spesa", "1-2": "Ristorante"})

    message = str(excinfo.value)
    assert "ID '9-9' non presente nel piano" in message
    assert "categoria 'Ristorante' non presente nel foglio" in message
    assert "Forse intendevi: Ristoranti" in message


def test_set_categories_accepts_an_explicit_catalog() -> None:
    planned = PlannedTransaction(
        id="1-1",
        transaction=replace(_tx("CONAD", "-5,00"), source_bank="Mattia", assigned_category="Spesa"),
        source="llm",
        needs_review=True,
    )
    plan = ImportPlan(
        version=1,
        created_at="2026-11-29T18:00:00",
        spreadsheet_id="sheet-id",
        categories=("Spesa",),
        files=(
            PlannedFile(
                file=_file("f1", "mattia.xlsx"),
                status="ready",
                tab="Mattia",
                transactions=(planned,),
            ),
        ),
        llm_used=True,
    )

    updated = set_categories(plan, {"1-1": "Nuova"}, catalog_categories=("Spesa", "Nuova"))

    assert _by_id(updated)["1-1"].transaction.assigned_category == "Nuova"
    assert set_categories(plan, {}) is plan


def test_review_items_and_table(tmp_path: Path) -> None:
    long_description = "PAGAMENTO POS " + "NEGOZIO MOLTO LUNGO " * 8
    history = _empty_history()
    history["Mattia"] = [
        _history("Mattia", "CONAD CURNO 1234", "-10,00", "Spesa"),
        _history("Mattia", "CONAD CURNO", "-11,00", "Spesa"),
        _history("Mattia", "CONAD CURNO CARTA 99", "-12,00", "Casa"),
    ]
    plan = _build(
        tmp_path,
        FakeDrive([_file("f1", "mattia.xlsx")]),
        FakeStatements(
            {
                "f1": (
                    "structured_xlsx",
                    (
                        _tx("STIPENDIO", "1800,00"),
                        _tx("CONAD CURNO", "-23,40"),
                        _tx(long_description, "-5,00"),
                        _tx("KEBAB DALMINE", "-8,50"),
                    ),
                )
            }
        ),
        history=history,
        rules=(DeterministicRule(contains="STIPENDIO", category="Stipendio"),),
        categorizer=FakeCategorizer({"CONAD CURNO": "Spesa", "KEBAB DALMINE": "Ristoranti"}),
    )

    assert [planned.id for _, planned in review_items(plan)] == ["1-3"]
    assert [planned.id for _, planned in review_items(plan, include_all=True)] == [
        "1-2",
        "1-3",
        "1-4",
    ]

    table = format_review_table(review_items(plan, include_all=True)).splitlines()
    assert table[0] == "id | tab | data valuta | importo | descrizione | proposta | storico"
    assert table[1] == (
        "1-2 | Mattia | 03/11/2026 | -23,40 | CONAD CURNO | proposta: Spesa (llm) | "
        "storico: Spesa×2, Casa×1"
    )
    long_row = table[2].split(" | ")
    assert long_row[0] == "1-3"
    assert len(long_row[4]) == 90 and long_row[4].endswith("...")
    assert long_row[5] == f"proposta: {FALLBACK_CATEGORY} (llm_fallback, da rivedere)"
    assert table[3].endswith("storico: -")

    reviewed = set_categories(plan, {"1-3": "Casa"})
    assert review_items(reviewed) == []
    assert "(llm_fallback, rivisto)" in format_review_table(
        review_items(reviewed, include_all=True)
    )
    assert format_review_table([]) == "Nessun movimento da rivedere."


def test_summarize_plan_and_summary_dict(tmp_path: Path) -> None:
    plan = _rich_plan(tmp_path)

    summary = summarize_plan(plan)

    assert "Piano del 2026-11-29T18:00:00 per il foglio sheet-id (LLM attivo)" in summary
    assert "File: 3 -> 1 pronti, 0 senza movimenti nuovi, 1 non importabili, 1 in errore" in summary
    assert "- [1] Mattia/mattia.xlsx: pronto -> Mattia (sottocartella 'Mattia')" in summary
    assert "- [2] foto.pdf: non importabile: formato non supportato" in summary
    assert "- [3] lisa.xlsx: errore, resta nella cartella Drive" in summary
    assert "Movimenti nuovi: 4 (regole 1, Gemini 3)" in summary
    assert "Da rivedere: 0" in summary

    data = plan_summary_dict(plan)
    assert data["totals"]["files"] == 3
    assert data["totals"]["ready"] == 1
    assert data["totals"]["new_transactions"] == 4
    assert data["totals"]["by_source"] == {"llm": 3, "rule": 1}
    assert data["files"][0]["new_count"] == 4
    json.dumps(data)


# --- apply_import_plan ----------------------------------------------------------------


class FakeAppend:
    def __init__(
        self,
        *,
        errors: dict[str, Exception] | None = None,
        skipped_on_sheet: int = 0,
    ) -> None:
        self.errors = errors or {}
        self.skipped_on_sheet = skipped_on_sheet
        self.calls: list[tuple[str, tuple[Transaction, ...], dict]] = []

    def __call__(self, runtime_config, target_config, worksheet_title, transactions, **kwargs):
        self.calls.append((worksheet_title, tuple(transactions), kwargs))
        if worksheet_title in self.errors:
            raise self.errors[worksheet_title]
        written = len(transactions) - self.skipped_on_sheet
        return AppendResult(
            worksheet_title=worksheet_title,
            start_row=10,
            row_count=written,
            updated_range=f"A10:E{9 + written}" if written else "",
            skipped_existing_count=self.skipped_on_sheet,
        )


def _apply_plan() -> ImportPlan:
    def planned(tx_id: str, description: str, category: str, tab: str) -> PlannedTransaction:
        return PlannedTransaction(
            id=tx_id,
            transaction=replace(
                _tx(description, "-10,00"), source_bank=tab, assigned_category=category
            ),
            source="llm",
            needs_review=False,
        )

    return ImportPlan(
        version=1,
        created_at="2026-11-29T18:00:00",
        spreadsheet_id="sheet-id",
        categories=CATALOG.categories,
        files=(
            PlannedFile(
                file=_file("f-ready", "mattia.xlsx"),
                status="ready",
                tab="Mattia",
                parser_name="structured_xlsx",
                detection_reason="pattern",
                parsed_count=5,
                already_present_count=2,
                transactions=(
                    planned("1-1", "CONAD", "Spesa", "Mattia"),
                    planned("1-2", "NEGOZIO", "Categoria rimossa", "Mattia"),
                    planned("1-3", "BOH", FALLBACK_CATEGORY, "Mattia"),
                ),
            ),
            PlannedFile(
                file=_file("f-lisa", "lisa.xlsx"),
                status="ready",
                tab="Lisa",
                parsed_count=1,
                transactions=(planned("2-1", "PAM", "Ristoranti", "Lisa"),),
            ),
            PlannedFile(
                file=_file("f-old", "comune_bpm.xlsx"),
                status="nothing_new",
                tab="Comune_bpm",
                parsed_count=4,
                already_present_count=4,
            ),
            PlannedFile(
                file=_file("f-bad", "foto.pdf"),
                status="rejected",
                error="formato non supportato",
            ),
            PlannedFile(
                file=_file("f-down", "altro.xlsx"),
                status="error",
                error="download da Drive non riuscito: HTTP 503",
            ),
        ),
        llm_used=True,
    )


def _apply(
    plan: ImportPlan, drive: FakeDrive, append: FakeAppend, *, dry_run: bool = False, outputs=None
):
    return apply_import_plan(
        plan,
        runtime_config=_runtime(),
        target_config=_target(),
        drive=drive,
        category_catalog=CATALOG,
        append_func=append,
        dry_run=dry_run,
        output_func=outputs.append if outputs is not None else (lambda _message: None),
    )


def _drive_for(plan: ImportPlan, **kwargs) -> FakeDrive:
    return FakeDrive([planned_file.file for planned_file in plan.files], **kwargs)


def test_apply_plan_appends_moves_files_and_reports() -> None:
    plan = _apply_plan()
    drive = _drive_for(plan)
    append = FakeAppend(skipped_on_sheet=1)
    outputs: list[str] = []

    report = _apply(plan, drive, append, outputs=outputs)

    assert [call[0] for call in append.calls] == ["Mattia", "Lisa"]
    tab, transactions, kwargs = append.calls[0]
    assert kwargs == {"skip_existing": True, "expected_existing": Counter()}
    assert [tx.assigned_category for tx in transactions] == [
        "Spesa",
        FALLBACK_CATEGORY,
        FALLBACK_CATEGORY,
    ]
    assert {tx.source_bank for tx in transactions} == {"Mattia"}
    assert any("Categoria rimossa" in line and "1-2" in line for line in outputs)

    assert drive.processed == ["f-ready", "f-lisa", "f-old"]
    assert drive.rejected == ["f-bad"]
    assert [outcome.status for outcome in report.outcomes] == [
        "imported",
        "imported",
        "nothing_new",
        "rejected",
        "error",
    ]
    imported = report.outcomes[0]
    assert imported == FileOutcome(
        file_name="mattia.xlsx",
        tab="Mattia",
        status="imported",
        appended_count=2,
        skipped_existing_count=3,
        moved_to="Importati",
        message="1 movimenti risultavano gia' sul foglio al momento della scrittura",
    )
    assert report.outcomes[2].moved_to == "Importati"
    assert report.outcomes[2].skipped_existing_count == 4
    assert report.outcomes[3].moved_to == "Non_importati"
    assert report.outcomes[3].message == "formato non supportato"
    assert report.outcomes[4].moved_to is None
    assert "HTTP 503" in report.outcomes[4].message
    assert report.has_errors is True
    assert any(
        line.startswith("mattia.xlsx -> Mattia: 2 righe aggiunte, 3 duplicati saltati")
        for line in outputs
    )
    assert any(
        line.startswith("altro.xlsx: ERRORE, il file resta nella cartella Drive")
        for line in outputs
    )

    data = report.to_dict()
    assert data["has_errors"] is True
    assert data["totals"]["appended_rows"] == 2
    assert data["totals"]["imported"] == 2
    assert data["outcomes"][0]["file_name"] == "mattia.xlsx"
    json.dumps(data)


def test_apply_dry_run_touches_nothing() -> None:
    plan = _apply_plan()
    drive = _drive_for(plan)
    append = FakeAppend()

    report = _apply(plan, drive, append, dry_run=True)

    assert append.calls == []
    assert drive.processed == [] and drive.rejected == []
    assert [outcome.status for outcome in report.outcomes] == [
        "dry_run",
        "dry_run",
        "nothing_new",
        "rejected",
        "error",
    ]
    assert report.outcomes[0].message.startswith("3 movimenti da aggiungere")
    assert all(outcome.moved_to is None for outcome in report.outcomes)
    assert "dry-run: file non spostato in 'Non_importati'" in report.outcomes[3].message


@pytest.mark.parametrize(
    "error",
    [
        SheetWriterError("Unexpected worksheet header"),
        requests.exceptions.ConnectionError("rete assente"),
    ],
)
def test_apply_append_error_leaves_the_file_in_the_inbox(error: Exception) -> None:
    plan = _apply_plan()
    drive = _drive_for(plan)
    append = FakeAppend(errors={"Mattia": error})

    report = _apply(plan, drive, append)

    mattia, lisa = report.outcomes[:2]
    assert mattia.status == "error"
    assert mattia.moved_to is None
    assert "scrittura sul foglio non riuscita" in mattia.message
    assert "f-ready" not in drive.processed
    assert lisa.status == "imported"
    assert "f-lisa" in drive.processed
    assert report.has_errors is True


def test_apply_move_failure_after_append_keeps_imported_status() -> None:
    plan = _apply_plan()
    drive = _drive_for(
        plan, move_errors={"f-ready": DriveInboxError("HTTP 403: insufficient permissions")}
    )

    report = _apply(plan, drive, FakeAppend())

    outcome = report.outcomes[0]
    assert outcome.status == "imported"
    assert outcome.appended_count == 3
    assert outcome.moved_to is None
    assert "file non spostato in 'Importati': HTTP 403" in outcome.message


def test_apply_rejects_a_plan_for_another_spreadsheet() -> None:
    plan = replace(_apply_plan(), spreadsheet_id="altro-foglio")

    with pytest.raises(AutoImportError, match="altro-foglio"):
        _apply(plan, _drive_for(plan), FakeAppend())


def test_apply_treats_ready_file_without_transactions_as_nothing_new() -> None:
    planned_file = PlannedFile(file=_file("f1", "mattia.xlsx"), status="ready", tab="Mattia")
    plan = replace(_apply_plan(), files=(planned_file,))
    drive = _drive_for(plan)
    append = FakeAppend()

    report = _apply(plan, drive, append)

    assert append.calls == []
    assert report.outcomes[0].status == "nothing_new"
    assert drive.processed == ["f1"]
    assert report.has_errors is False


def test_report_without_errors() -> None:
    report = AutoImportReport(
        outcomes=(
            FileOutcome(file_name="a.xlsx", tab="Mattia", status="imported", appended_count=3),
        )
    )

    assert report.has_errors is False
    assert report.to_dict()["totals"]["appended_rows"] == 3


# --- regressioni dalla review: piano -> apply su un foglio che conserva le righe --------


class PersistingWorksheet:
    """Worksheet finto per il writer reale: ``update`` scrive davvero le righe."""

    def __init__(self, title: str, rows: list[list[str]] | None = None) -> None:
        self.title = title
        self.id = 1
        self.spreadsheet = None
        self.values = [
            ["Riepilogo"],
            ["Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"],
            *(rows or []),
        ]

    def get_all_values(self) -> list[list[str]]:
        return [list(row) for row in self.values]

    def update(self, range_name: str, values: list[list[str]], **kwargs: object) -> object:
        start_row = int(range_name[1:].split(":")[0])
        while len(self.values) < start_row - 1 + len(values):
            self.values.append([])
        for offset, row in enumerate(values):
            self.values[start_row - 1 + offset] = list(row)
        return {"updatedRange": range_name}

    def descriptions(self) -> list[str]:
        return [row[4] for row in self.values[2:] if len(row) > 4 and row[4]]


class RealAppend:
    """``append_func`` che usa il writer vero su ``PersistingWorksheet``."""

    def __init__(self, worksheets: dict[str, PersistingWorksheet]) -> None:
        self.worksheets = worksheets
        self.fail_tabs: set[str] = set()

    def __call__(self, runtime_config, target_config, tab, transactions, **kwargs):
        if tab in self.fail_tabs:
            raise SheetWriterError("errore di scrittura simulato")
        return append_transactions_to_sheet(
            self.worksheets[tab], transactions, target_config, **kwargs
        )


def _sheet_history(worksheets: dict[str, PersistingWorksheet]) -> dict:
    history = _empty_history()
    for tab, worksheet in worksheets.items():
        history[tab] = parse_history_rows(tab, worksheet.get_all_values(), _target())
    return history


def test_repeated_movement_with_one_copy_on_sheet_is_written_once_more(tmp_path: Path) -> None:
    # C0/C15: due commissioni identiche nel file, una gia' sul foglio -> se ne aggiunge una.
    fee = _tx("COMMISSIONI BONIFICO", "-1,00", day="31/10/2026")
    sheet = {"Mattia": PersistingWorksheet("Mattia", [["31/10/2026", "-1,00", "EUR", "Casa", "COMMISSIONI BONIFICO"]])}
    drive = FakeDrive([_file("f1", "mattia.xlsx")])
    plan = _build(
        tmp_path,
        drive,
        FakeStatements({"f1": ("structured_xlsx", (fee, fee))}),
        history=_sheet_history(sheet),
        use_llm=False,
    )
    assert plan.files[0].already_present_count == 1

    report = _apply(plan, drive, RealAppend(sheet))

    assert sheet["Mattia"].descriptions() == ["COMMISSIONI BONIFICO", "COMMISSIONI BONIFICO"]
    assert report.outcomes[0].appended_count == 1
    assert report.outcomes[0].status == "imported"
    assert not report.has_errors

    # Riapplicare lo stesso piano non aggiunge nulla.
    _apply(plan, FakeDrive([_file("f1", "mattia.xlsx")]), RealAppend(sheet))
    assert len(sheet["Mattia"].descriptions()) == 2


def test_two_overlapping_files_in_one_run_keep_every_repeated_movement(tmp_path: Path) -> None:
    # C0/C15, variante tra file: f1=[x], f2=[x, x, y] con foglio vuoto -> x, x, y.
    x = _tx("BAR CENTRALE DALMINE", "-1,20", day="03/11/2026")
    y = _tx("KEBAB DALMINE", "-8,50", day="04/11/2026")
    sheet = {"Mattia": PersistingWorksheet("Mattia")}
    drive = FakeDrive([_file("f1", "mattia_1.xlsx"), _file("f2", "mattia_2.xlsx")])
    plan = _build(
        tmp_path,
        drive,
        FakeStatements({"f1": ("structured_xlsx", (x,)), "f2": ("structured_xlsx", (x, x, y))}),
        history=_sheet_history(sheet),
        use_llm=False,
    )

    report = _apply(plan, drive, RealAppend(sheet))

    assert sorted(sheet["Mattia"].descriptions()) == [
        "BAR CENTRALE DALMINE",
        "BAR CENTRALE DALMINE",
        "KEBAB DALMINE",
    ]
    assert not report.has_errors
    assert drive.processed == ["f1", "f2"]


def test_later_file_relying_on_a_failed_file_is_not_moved(tmp_path: Path) -> None:
    # C2: f1 e f2 contengono gli stessi movimenti; f1 non viene scritto -> f2 non va archiviato.
    a = _tx("AFFITTO NOVEMBRE", "-700,00", day="01/11/2026")
    b = _tx("CONAD CURNO", "-55,00", day="02/11/2026")
    sheet = {"Mattia": PersistingWorksheet("Mattia")}
    drive = FakeDrive([_file("f1", "mattia_ott_nov.xlsx"), _file("f2", "mattia_nov.xlsx")])
    plan = _build(
        tmp_path,
        drive,
        FakeStatements({"f1": ("structured_xlsx", (a, b)), "f2": ("structured_xlsx", (a, b))}),
        history=_sheet_history(sheet),
        use_llm=False,
    )
    assert [f.status for f in plan.files] == ["ready", "nothing_new"]
    append = RealAppend(sheet)
    append.fail_tabs.add("Mattia")

    report = _apply(plan, drive, append)

    assert [o.status for o in report.outcomes] == ["error", "error"]
    assert drive.processed == []
    assert report.has_errors


def test_file_changed_on_drive_after_plan_is_left_untouched(tmp_path: Path) -> None:
    # C7/C16: file modificato (o spostato) dopo il piano -> nessuna scrittura, nessuno spostamento.
    sheet = {"Mattia": PersistingWorksheet("Mattia")}
    drive = FakeDrive([_file("f1", "mattia.xlsx")])
    plan = _build(
        tmp_path,
        drive,
        FakeStatements({"f1": ("structured_xlsx", (_tx("KEBAB DALMINE", "-8,50"),))}),
        history=_sheet_history(sheet),
        use_llm=False,
    )
    drive.states["f1"] = DriveFileState(
        parents=("inbox-id",),
        modified_time="2026-11-29T08:00:00.000Z",
        md5_checksum=None,
        trashed=False,
    )

    report = _apply(plan, drive, RealAppend(sheet))

    assert sheet["Mattia"].descriptions() == []
    assert drive.processed == []
    assert report.outcomes[0].status == "error"
    assert "rifai 'plan'" in report.outcomes[0].message


def test_single_coincidental_overlap_does_not_choose_the_tab(tmp_path: Path) -> None:
    # C1/C12/C14: una sola riga uguale (es. imposta di bollo) non basta a scegliere il conto.
    bollo = _tx("IMPOSTA DI BOLLO E/C", "-8,55", day="31/12/2026")
    drive = FakeDrive([_file("f1", "mattia.xlsx"), _file("f2", "movimenti.xlsx")])
    plan = _build(
        tmp_path,
        drive,
        FakeStatements(
            {
                "f1": ("structured_xlsx", (bollo, _tx("KEBAB DALMINE", "-8,50"))),
                "f2": (
                    "structured_xlsx",
                    (bollo, _tx("PAM CENTRO BERGAMO", "-7,20"), _tx("FARMACIA", "-9,90")),
                ),
            }
        ),
        history=_empty_history(),
        use_llm=False,
    )

    assert plan.files[0].tab == "Mattia"
    assert (plan.files[1].status, plan.files[1].tab) == ("rejected", None)
