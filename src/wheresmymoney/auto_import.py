"""Import automatico degli estratti conto caricati nella cartella Google Drive.

Il lavoro e' diviso in due fasi, cosi' che la revisione delle categorie (Claude
dentro la skill, o una persona) possa stare in mezzo senza domande interattive:

1. ``build_import_plan`` scarica i file dell'inbox, riconosce formato e conto,
   scarta i movimenti gia' presenti nel foglio (anche tra file dello stesso giro)
   e propone le categorie con regole deterministiche -> storico del foglio ->
   Gemini. Non scrive nulla: il risultato e' un ``ImportPlan`` salvabile in JSON.
2. ``apply_import_plan`` verifica che ogni file su Drive sia ancora quello del
   piano, appende i movimenti ricontrollando i duplicati sul foglio (una sola
   volta: le righe che il piano ha gia' dato per presenti non scartano di nuovo
   gli altri movimenti) e sposta i file su Drive in ``Importati`` /
   ``Non_importati``.

Tra le due fasi ``set_categories`` corregge le categorie direttamente nel piano.
Gli errori sono isolati per file: un file illeggibile o un errore di rete non
bloccano gli altri.
"""

from __future__ import annotations

import dataclasses
import difflib
import functools
import json
import logging
import os
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import gspread
import requests
from google.auth.exceptions import GoogleAuthError

from wheresmymoney.auto_import_config import AutoImportConfig
from wheresmymoney.bank_detection import (
    BankDetectionError,
    detect_bank_tab,
    extract_statement_cells,
)
from wheresmymoney.categories import CategoryCatalog
from wheresmymoney.cli_import import _categorize_with_retry
from wheresmymoney.deterministic_rules import DeterministicRule, apply_deterministic_rules
from wheresmymoney.drive_inbox import (
    GOOGLE_APPS_MIME_PREFIX,
    GOOGLE_SHEET_MIME,
    DriveFile,
    DriveFileState,
    DriveInbox,
    DriveInboxError,
)
from wheresmymoney.history import (
    HistoricalTransaction,
    HistoryIndex,
    count_overlap_by_tab,
    history_from_transactions,
    split_already_present,
)
from wheresmymoney.llm_categorizer import (
    FALLBACK_CATEGORY,
    LLMCategorization,
    LLMCategorizationBatch,
    SimilarTransactionExample,
    categorize_transactions_with_llm,
)
from wheresmymoney.models import Transaction, TransactionError
from wheresmymoney.normalization import transaction_dedupe_signature
from wheresmymoney.parsers import ParsedStatement, ParserError, detect_parser, parse_statement
from wheresmymoney.runtime_config import RuntimeConfig, RuntimeConfigError
from wheresmymoney.sheet_writer import (
    AppendResult,
    DedupeSignature,
    SheetWriterError,
    append_transactions_via_gspread,
)
from wheresmymoney.target_config import TargetSheetConfig, TargetSheetConfigError


LOGGER = logging.getLogger(__name__)

PLAN_VERSION = 1
DEFAULT_PLAN_PATH = ".wheresmymoney/auto-import-plan.json"
# ``run`` (pensato per gli scheduler) ha un suo piano: non sovrascrive mai quello della skill.
DEFAULT_RUN_PLAN_PATH = ".wheresmymoney/auto-import-run-plan.json"

RULE_SOURCE = "rule"
HISTORY_SOURCE = "history"
LLM_SOURCE = "llm"
LLM_FALLBACK_SOURCE = "llm_fallback"
LLM_RETRY_FALLBACK_SOURCE = "llm_retry_fallback"
# Nessun LLM disponibile: categoria lasciata a FALLBACK_CATEGORY per la revisione.
PENDING_SOURCE = "pending"
NEEDS_REVIEW_SOURCES = frozenset({LLM_FALLBACK_SOURCE, LLM_RETRY_FALLBACK_SOURCE, PENDING_SOURCE})
SOURCE_LABELS = {
    RULE_SOURCE: "regole",
    HISTORY_SOURCE: "storico",
    LLM_SOURCE: "Gemini",
    LLM_FALLBACK_SOURCE: "Gemini senza risposta valida",
    LLM_RETRY_FALLBACK_SOURCE: "Gemini non disponibile",
    PENDING_SOURCE: "senza LLM",
    "manual": "manuale",
}

STATUS_READY = "ready"
STATUS_NOTHING_NEW = "nothing_new"
STATUS_REJECTED = "rejected"
STATUS_ERROR = "error"
PLAN_FILE_STATUSES = (STATUS_READY, STATUS_NOTHING_NEW, STATUS_REJECTED, STATUS_ERROR)

OUTCOME_IMPORTED = "imported"
OUTCOME_NOTHING_NEW = STATUS_NOTHING_NEW
OUTCOME_REJECTED = STATUS_REJECTED
OUTCOME_ERROR = STATUS_ERROR
OUTCOME_DRY_RUN = "dry_run"

# source_bank provvisorio dei movimenti finche' il conto del file non e' riconosciuto.
UNASSIGNED_SOURCE_BANK = "pending"
REVIEW_DESCRIPTION_MAX_CHARS = 90

# Errori attesi durante l'append: il file resta nell'inbox e verra' ripreso.
APPEND_ERRORS: tuple[type[BaseException], ...] = (
    SheetWriterError,
    TargetSheetConfigError,
    TransactionError,
    RuntimeConfigError,
    gspread.exceptions.GSpreadException,
    requests.exceptions.RequestException,
    GoogleAuthError,
    OSError,
)
_DRIVE_ERRORS: tuple[type[BaseException], ...] = (DriveInboxError, OSError)

# gspread trasforma l'HTTP 403 di open_by_key in un ``PermissionError`` senza messaggio.
SHEET_PERMISSION_HINT = (
    "accesso negato al Google Sheet (HTTP 403): condividi il foglio come Editor con l'e-mail "
    "del service account (campo client_email del JSON) e verifica che la Google Sheets API "
    "sia abilitata nel progetto Google Cloud"
)
FAILED_EARLIER_FILE_MESSAGE = (
    "file non spostato: un file precedente dello stesso conto non e' stato scritto e questo "
    "file contava sui suoi movimenti; verra' ricontrollato al prossimo giro"
)


class AutoImportError(ValueError):
    pass


@dataclass(frozen=True)
class PlannedTransaction:
    """Movimento nuovo da scrivere, con la categoria proposta e il suo perche'.

    ``id`` e' stabile nel piano (``"<n. file>-<n. movimento>"``, es. ``"1-7"``) ed e'
    quello da usare con ``set_categories``. ``history_counts`` riporta quante righe
    dello storico con la stessa chiave esercente hanno ciascuna categoria.
    """

    id: str
    transaction: Transaction
    source: str
    needs_review: bool
    note: str | None = None
    similar_examples: tuple[SimilarTransactionExample, ...] = ()
    reviewed: bool = False
    history_counts: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class PlannedFile:
    """Esito della preparazione di un file dell'inbox.

    ``status``: ``"ready"`` (movimenti nuovi da scrivere), ``"nothing_new"`` (tutti
    gia' sul foglio), ``"rejected"`` (inutilizzabile: andra' in ``Non_importati``),
    ``"error"`` (problema temporaneo: il file resta nell'inbox).
    """

    file: DriveFile
    status: str
    tab: str | None = None
    parser_name: str | None = None
    detection_reason: str | None = None
    parsed_count: int = 0
    already_present_count: int = 0
    transactions: tuple[PlannedTransaction, ...] = ()
    error: str | None = None
    # Firme di deduplica (data valuta, importo, descrizione normalizzata) dei movimenti
    # che il piano ha dato per gia' presenti (righe del foglio o di file precedenti dello
    # stesso giro), con le ripetizioni. ``apply`` le passa al writer come
    # ``expected_existing``: quelle righe del foglio sono gia' state "usate" dal piano e
    # non devono scartare una seconda volta i movimenti nuovi.
    already_present_signatures: tuple[DedupeSignature, ...] = ()


@dataclass(frozen=True)
class ImportPlan:
    version: int
    created_at: str
    spreadsheet_id: str
    categories: tuple[str, ...]
    files: tuple[PlannedFile, ...]
    llm_used: bool
    # Voci della cartella Drive non lette (scorciatoie, cartelle di secondo livello):
    # ``(percorso, motivo)``, da segnalare all'utente.
    ignored_items: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class FileOutcome:
    file_name: str
    tab: str | None
    status: str
    appended_count: int = 0
    skipped_existing_count: int = 0
    moved_to: str | None = None
    message: str | None = None
    # Il file andava spostato su Drive ma lo spostamento e' fallito: resta nell'inbox.
    move_failed: bool = False


@dataclass(frozen=True)
class AutoImportReport:
    outcomes: tuple[FileOutcome, ...]

    @property
    def has_errors(self) -> bool:
        """File in errore oppure file che non e' stato possibile spostare su Drive."""
        return any(
            outcome.status == OUTCOME_ERROR or outcome.move_failed for outcome in self.outcomes
        )

    def to_dict(self) -> dict[str, Any]:
        statuses = Counter(outcome.status for outcome in self.outcomes)
        return {
            "has_errors": self.has_errors,
            "totals": {
                "files": len(self.outcomes),
                "imported": statuses[OUTCOME_IMPORTED],
                "nothing_new": statuses[OUTCOME_NOTHING_NEW],
                "rejected": statuses[OUTCOME_REJECTED],
                "error": statuses[OUTCOME_ERROR],
                "dry_run": statuses[OUTCOME_DRY_RUN],
                "move_failed": sum(outcome.move_failed for outcome in self.outcomes),
                "appended_rows": sum(outcome.appended_count for outcome in self.outcomes),
                "skipped_existing": sum(
                    outcome.skipped_existing_count for outcome in self.outcomes
                ),
            },
            "outcomes": [dataclasses.asdict(outcome) for outcome in self.outcomes],
        }


# --------------------------------------------------------------------------- piano


@dataclass(frozen=True)
class _PreparedFile:
    """File scaricato, letto, assegnato a un tab e con almeno un movimento nuovo."""

    index: int
    file: DriveFile
    tab: str
    parser_name: str
    detection_reason: str
    parsed_count: int
    already_present_count: int
    already_present_signatures: tuple[DedupeSignature, ...]
    new_transactions: tuple[Transaction, ...]


@dataclass
class _Draft:
    """Categoria in costruzione per un movimento (mutabile solo dentro il planner)."""

    transaction: Transaction
    source: str
    note: str | None = None


def build_import_plan(
    *,
    runtime_config: RuntimeConfig,
    target_config: TargetSheetConfig,
    auto_config: AutoImportConfig,
    drive: DriveInbox,
    category_catalog: CategoryCatalog,
    rules: Sequence[DeterministicRule],
    history_by_tab: Mapping[str, Sequence[HistoricalTransaction]],
    work_dir: Path,
    use_llm: bool = True,
    llm_attempts: int = 2,
    categorize_func: Callable[..., LLMCategorizationBatch] = categorize_transactions_with_llm,
    parse_statement_func: Callable[[str | Path, str], ParsedStatement] = parse_statement,
    detect_parser_func: Callable[[str | Path], str] = detect_parser,
    extract_cells_func: Callable[[Path], Sequence[str]] = extract_statement_cells,
    now: datetime | None = None,
    output_func: Callable[[str], None] = print,
) -> ImportPlan:
    """Prepara l'import di tutti i file dell'inbox senza scrivere nulla.

    Per ogni file (errori isolati per file):

    1. download (errore -> ``"error"``, il file resta nell'inbox);
    2. riconoscimento del formato e parsing (errore -> ``"rejected"``);
    3. riconoscimento del conto con ``detect_bank_tab``: i ``content_markers`` sono
       cercati cella per cella escludendo le descrizioni dei movimenti, e la
       sovrapposizione con i movimenti gia' presenti in ciascun tab conta solo se
       forte (errore o indizi contraddittori -> ``"rejected"``);
    4. scarto dei movimenti gia' presenti nel tab (multiinsieme, firme salvate in
       ``already_present_signatures``); i movimenti nuovi entrano nello storico in
       memoria, cosi' due file sovrapposti dello stesso giro non vengono pianificati
       due volte (nessun nuovo -> ``"nothing_new"``);
    5. categorie: regole deterministiche, poi storico concorde del foglio, poi
       Gemini (una sola chiamata, a blocchi, per tutti i file) con gli esempi
       storici simili; senza LLM la categoria resta ``FALLBACK_CATEGORY``
       (fonte ``"pending"``) per la revisione.

    Le voci della cartella Drive non lette (``drive.ignored_items``: scorciatoie,
    cartelle di secondo livello) vengono stampate e salvate in ``ignored_items``.

    L'elenco dei file su Drive e' l'unica operazione che, se fallisce, interrompe
    tutto (``DriveInboxError``).
    """
    created_at = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    llm_enabled = use_llm and bool(runtime_config.gemini_api_key)
    files = drive.list_statement_files()
    ignored_items = ignored_drive_items(drive)
    if not files:
        output_func("Nessun file in attesa nella cartella Drive.")
        _print_ignored_items(ignored_items, output_func)
        return ImportPlan(
            version=PLAN_VERSION,
            created_at=created_at,
            spreadsheet_id=target_config.spreadsheet_id,
            categories=tuple(category_catalog.categories),
            files=(),
            llm_used=llm_enabled,
            ignored_items=ignored_items,
        )

    output_func(f"File in attesa nella cartella Drive: {len(files)}")
    _print_ignored_items(ignored_items, output_func)
    history_index = HistoryIndex(
        (row for rows in history_by_tab.values() for row in rows),
        settings=auto_config.history,
    )
    known_history: dict[str, list[HistoricalTransaction]] = {
        tab: list(rows) for tab, rows in history_by_tab.items()
    }
    rejected_folder = getattr(drive, "rejected_folder_name", auto_config.rejected_folder_name)

    entries: list[PlannedFile | _PreparedFile] = []
    for file_index, drive_file in enumerate(files, start=1):
        entry = _prepare_file(
            file_index,
            drive_file,
            auto_config=auto_config,
            target_config=target_config,
            drive=drive,
            work_dir=work_dir,
            known_history=known_history,
            parse_statement_func=parse_statement_func,
            detect_parser_func=detect_parser_func,
            extract_cells_func=extract_cells_func,
        )
        if isinstance(entry, _PreparedFile):
            known_history.setdefault(entry.tab, []).extend(
                history_from_transactions(entry.new_transactions, entry.tab)
            )
        output_func(
            _preparation_line(
                f"[{file_index}/{len(files)}] {display_file_name(drive_file)}",
                entry,
                rejected_folder,
            )
        )
        entries.append(entry)

    prepared = [entry for entry in entries if isinstance(entry, _PreparedFile)]
    drafts_by_file = _categorize_drafts(
        prepared,
        rules=rules,
        history_index=history_index,
        category_catalog=category_catalog,
        runtime_config=runtime_config,
        llm_enabled=llm_enabled,
        llm_attempts=llm_attempts,
        categorize_func=categorize_func,
        output_func=output_func,
    )

    planned_files: list[PlannedFile] = []
    for entry in entries:
        if isinstance(entry, _PreparedFile):
            entry_drafts = drafts_by_file[entry.index]
            planned_files.append(_planned_file(entry, entry_drafts, history_index, auto_config))
        else:
            planned_files.append(entry)

    plan = ImportPlan(
        version=PLAN_VERSION,
        created_at=created_at,
        spreadsheet_id=target_config.spreadsheet_id,
        categories=tuple(category_catalog.categories),
        files=tuple(planned_files),
        llm_used=llm_enabled,
        ignored_items=ignored_items,
    )
    if prepared:
        output_func(_categorization_line(plan))
    return plan


def ignored_drive_items(drive: object) -> tuple[tuple[str, str], ...]:
    """``(percorso, motivo)`` delle voci che l'ultimo elenco Drive non ha letto.

    Letto con ``getattr``: un ``DriveInbox`` senza ``ignored_items`` non ne ha.
    """
    items: list[tuple[str, str]] = []
    for item in getattr(drive, "ignored_items", None) or ():
        try:
            path, reason = item
        except (TypeError, ValueError):
            continue
        items.append((str(path), str(reason)))
    return tuple(items)


def _print_ignored_items(
    ignored_items: Sequence[tuple[str, str]],
    output_func: Callable[[str], None],
) -> None:
    for path, reason in ignored_items:
        output_func(f"Ignorato su Drive: {path}: {reason}")


def _prepare_file(
    file_index: int,
    drive_file: DriveFile,
    *,
    auto_config: AutoImportConfig,
    target_config: TargetSheetConfig,
    drive: DriveInbox,
    work_dir: Path,
    known_history: Mapping[str, Sequence[HistoricalTransaction]],
    parse_statement_func: Callable[[str | Path, str], ParsedStatement],
    detect_parser_func: Callable[[str | Path], str],
    extract_cells_func: Callable[[Path], Sequence[str]],
) -> PlannedFile | _PreparedFile:
    mime_type = drive_file.mime_type or ""
    if mime_type.startswith(GOOGLE_APPS_MIME_PREFIX) and mime_type != GOOGLE_SHEET_MIME:
        return PlannedFile(
            file=drive_file,
            status=STATUS_REJECTED,
            error=(
                f"file Google di tipo {mime_type}, non un estratto conto: carica l'export "
                "della banca (.xlsx/.xls) o un Google Sheet"
            ),
        )

    try:
        local_path = Path(drive.download(drive_file, work_dir))
    except _DRIVE_ERRORS as exc:
        return PlannedFile(
            file=drive_file,
            status=STATUS_ERROR,
            error=f"download da Drive non riuscito: {_describe_error(exc)}",
        )

    try:
        parser_name = detect_parser_func(local_path)
        parsed = parse_statement_func(local_path, UNASSIGNED_SOURCE_BANK)
    except (ParserError, TransactionError) as exc:
        return PlannedFile(
            file=drive_file,
            status=STATUS_REJECTED,
            error=f"formato non supportato o file non valido: {_describe_error(exc)}",
        )
    except OSError as exc:
        return PlannedFile(
            file=drive_file,
            status=STATUS_ERROR,
            error=f"lettura del file scaricato non riuscita: {_describe_error(exc)}",
        )
    except Exception as exc:  # file corrotto: openpyxl/zipfile sollevano errori di ogni tipo
        LOGGER.debug(
            "Unexpected error while parsing statement",
            exc_info=True,
            extra={"drive_file_id": drive_file.id, "file_name": drive_file.name},
        )
        return PlannedFile(
            file=drive_file,
            status=STATUS_REJECTED,
            error=f"file illeggibile ({type(exc).__name__}: {exc})",
        )

    transactions = tuple(parsed.transactions)
    if not transactions:
        return PlannedFile(
            file=drive_file,
            status=STATUS_REJECTED,
            parser_name=parser_name,
            error="nessun movimento trovato nel file",
        )

    try:
        detection = detect_bank_tab(
            file_name=drive_file.name,
            parser_name=parser_name,
            profiles=auto_config.banks,
            folder_hint=drive_file.folder_hint,
            overlap_counts=count_overlap_by_tab(transactions, known_history),
            # I marcatori si cercano cella per cella e mai nelle descrizioni dei
            # movimenti (un bonifico "A FAVORE DI <intestatario di un altro conto>").
            statement_cells=extract_cells_func(local_path),
            excluded_texts=[transaction.original_description for transaction in transactions],
            transaction_count=len(transactions),
        )
        target_config.ensure_writable_tab(detection.tab)
    except (BankDetectionError, TargetSheetConfigError) as exc:
        return PlannedFile(
            file=drive_file,
            status=STATUS_REJECTED,
            parser_name=parser_name,
            parsed_count=len(transactions),
            error=str(exc),
        )

    tab = detection.tab
    assigned = [replace(transaction, source_bank=tab) for transaction in transactions]
    new_transactions, already_present = split_already_present(
        assigned,
        known_history.get(tab, ()),
    )
    already_present_signatures = tuple(
        transaction_dedupe_signature(transaction) for transaction in already_present
    )
    if not new_transactions:
        return PlannedFile(
            file=drive_file,
            status=STATUS_NOTHING_NEW,
            tab=tab,
            parser_name=parser_name,
            detection_reason=detection.reason,
            parsed_count=len(assigned),
            already_present_count=len(already_present),
            already_present_signatures=already_present_signatures,
        )
    return _PreparedFile(
        index=file_index,
        file=drive_file,
        tab=tab,
        parser_name=parser_name,
        detection_reason=detection.reason,
        parsed_count=len(assigned),
        already_present_count=len(already_present),
        already_present_signatures=already_present_signatures,
        new_transactions=tuple(new_transactions),
    )


def _categorize_drafts(
    prepared: Sequence[_PreparedFile],
    *,
    rules: Sequence[DeterministicRule],
    history_index: HistoryIndex,
    category_catalog: CategoryCatalog,
    runtime_config: RuntimeConfig,
    llm_enabled: bool,
    llm_attempts: int,
    categorize_func: Callable[..., LLMCategorizationBatch],
    output_func: Callable[[str], None],
) -> dict[int, list[_Draft]]:
    known_categories = frozenset(category_catalog.categories)
    drafts_by_file: dict[int, list[_Draft]] = {}
    llm_drafts: list[_Draft] = []

    for entry in prepared:
        drafts: list[_Draft] = []
        for transaction in entry.new_transactions:
            draft = _rule_draft(transaction, rules) or _history_draft(
                transaction,
                history_index,
                known_categories,
            )
            if draft is None:
                if llm_enabled:
                    draft = _Draft(transaction=transaction, source=LLM_SOURCE)
                    llm_drafts.append(draft)
                else:
                    draft = _Draft(
                        transaction=_with_fallback_category(transaction),
                        source=PENDING_SOURCE,
                        note="nessun LLM: categoria da scegliere in revisione",
                    )
            drafts.append(draft)
        drafts_by_file[entry.index] = drafts

    if llm_drafts:
        output_func(f"Categorizzazione con Gemini di {len(llm_drafts)} movimenti...")
        batch = _categorize_with_retry(
            tuple(draft.transaction for draft in llm_drafts),
            category_catalog,
            runtime_config,
            functools.partial(
                categorize_func,
                similar_examples_provider=history_index.similar_examples,
            ),
            llm_attempts,
        )
        results = tuple(batch.classified)
        if len(results) != len(llm_drafts):
            LOGGER.warning(
                "LLM returned an unexpected number of classifications",
                extra={"expected": len(llm_drafts), "received": len(results)},
            )
        # I risultati arrivano nello stesso ordine dell'input: si abbinano per
        # posizione, non per uguaglianza (nel file possono esserci movimenti identici).
        for position, draft in enumerate(llm_drafts):
            result = results[position] if position < len(results) else None
            _apply_llm_result(draft, result, known_categories)

    return drafts_by_file


def _rule_draft(
    transaction: Transaction,
    rules: Sequence[DeterministicRule],
) -> _Draft | None:
    if not rules:
        return None
    batch = apply_deterministic_rules((transaction,), rules)
    if not batch.classified:
        return None
    application = batch.classified[0]
    rule = application.matched_rule
    return _Draft(
        transaction=replace(
            transaction, assigned_category=application.transaction.assigned_category
        ),
        source=RULE_SOURCE,
        note=f"regola: {rule.contains}" if rule is not None else "regola",
    )


def _history_draft(
    transaction: Transaction,
    history_index: HistoryIndex,
    known_categories: frozenset[str],
) -> _Draft | None:
    match = history_index.confident_category(transaction)
    if match is None or match.category not in known_categories:
        # Una categoria dello storico che non esiste piu' nel foglio non va riproposta.
        return None
    return _Draft(
        transaction=replace(transaction, assigned_category=match.category),
        source=HISTORY_SOURCE,
        note=(f"storico: {match.occurrences} movimenti, {match.agreement:.0%} '{match.category}'"),
    )


def _apply_llm_result(
    draft: _Draft,
    result: LLMCategorization | None,
    known_categories: frozenset[str],
) -> None:
    original = draft.transaction
    if result is None:
        source, category, cleaned = LLM_FALLBACK_SOURCE, FALLBACK_CATEGORY, None
    else:
        source = result.classification_source or LLM_SOURCE
        category = (result.transaction.assigned_category or "").strip()
        cleaned = result.transaction.cleaned_description
        if source == LLM_SOURCE and category not in known_categories:
            source, category = LLM_FALLBACK_SOURCE, FALLBACK_CATEGORY
        category = category or FALLBACK_CATEGORY

    draft.transaction = replace(
        original,
        assigned_category=category,
        cleaned_description=cleaned or original.original_description.strip(),
    )
    draft.source = source
    if source == LLM_SOURCE:
        draft.note = f"llm: {cleaned}" if cleaned else "llm"
    elif source == LLM_RETRY_FALLBACK_SOURCE:
        draft.note = "llm non raggiungibile: categoria da scegliere in revisione"
    else:
        draft.note = "llm senza risposta valida: categoria da scegliere in revisione"


def _planned_file(
    entry: _PreparedFile,
    drafts: Sequence[_Draft],
    history_index: HistoryIndex,
    auto_config: AutoImportConfig,
) -> PlannedFile:
    planned: list[PlannedTransaction] = []
    for tx_index, draft in enumerate(drafts, start=1):
        if draft.source == RULE_SOURCE:
            examples: tuple[SimilarTransactionExample, ...] = ()
            counts: tuple[tuple[str, int], ...] = ()
        else:
            examples = history_index.similar_examples(
                draft.transaction,
                auto_config.history.max_similar_examples,
            )
            counts = _sorted_counts(history_index.category_counts(draft.transaction))
        planned.append(
            PlannedTransaction(
                id=f"{entry.index}-{tx_index}",
                transaction=draft.transaction,
                source=draft.source,
                needs_review=compute_needs_review(
                    draft.source,
                    draft.transaction.assigned_category,
                    examples,
                ),
                note=draft.note,
                similar_examples=examples,
                history_counts=counts,
            )
        )
    return PlannedFile(
        file=entry.file,
        status=STATUS_READY,
        tab=entry.tab,
        parser_name=entry.parser_name,
        detection_reason=entry.detection_reason,
        parsed_count=entry.parsed_count,
        already_present_count=entry.already_present_count,
        transactions=tuple(planned),
        already_present_signatures=entry.already_present_signatures,
    )


def compute_needs_review(
    source: str,
    category: str | None,
    similar_examples: Sequence[SimilarTransactionExample],
) -> bool:
    """Un movimento va rivisto se la proposta e' un ripiego o contraddice lo storico.

    - fonti di ripiego (``NEEDS_REVIEW_SOURCES``) o categoria ``FALLBACK_CATEGORY``
      / vuota;
    - proposta di Gemini diversa dalla categoria dell'esempio storico piu' simile.
    """
    if source in NEEDS_REVIEW_SOURCES or not category or category == FALLBACK_CATEGORY:
        return True
    return bool(
        source == LLM_SOURCE
        and similar_examples
        and similar_examples[0].assigned_category != category
    )


def _with_fallback_category(transaction: Transaction) -> Transaction:
    return replace(
        transaction,
        assigned_category=FALLBACK_CATEGORY,
        cleaned_description=transaction.original_description.strip(),
    )


def _sorted_counts(counts: Mapping[str, int]) -> tuple[tuple[str, int], ...]:
    return tuple(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def _preparation_line(
    prefix: str,
    entry: PlannedFile | _PreparedFile,
    rejected_folder: str,
) -> str:
    if isinstance(entry, _PreparedFile):
        return (
            f"{prefix} -> {entry.tab} ({entry.detection_reason}), formato {entry.parser_name}: "
            f"{entry.parsed_count} movimenti, {entry.already_present_count} gia' presenti, "
            f"{len(entry.new_transactions)} nuovi"
        )
    if entry.status == STATUS_NOTHING_NEW:
        return (
            f"{prefix} -> {entry.tab} ({entry.detection_reason}): nessun movimento nuovo "
            f"({entry.already_present_count} gia' presenti)"
        )
    if entry.status == STATUS_REJECTED:
        return f"{prefix}: non importabile, andra' in '{rejected_folder}': {entry.error}"
    return f"{prefix}: errore, il file resta nella cartella Drive: {entry.error}"


def _categorization_line(plan: ImportPlan) -> str:
    transactions = [planned for _, planned in iter_planned_transactions(plan)]
    sources = Counter(planned.source for planned in transactions)
    needs_review = sum(planned.needs_review for planned in transactions)
    parts = ", ".join(
        f"{count} {SOURCE_LABELS.get(source, source)}"
        for source, count in _ordered_sources(sources)
    )
    return f"Categorie proposte: {parts}; da rivedere: {needs_review}."


def _ordered_sources(sources: Mapping[str, int]) -> list[tuple[str, int]]:
    order = list(SOURCE_LABELS)
    return sorted(
        ((source, count) for source, count in sources.items() if count),
        key=lambda item: (order.index(item[0]) if item[0] in order else len(order), item[0]),
    )


# --------------------------------------------------------------------- applicazione


def apply_import_plan(
    plan: ImportPlan,
    *,
    runtime_config: RuntimeConfig,
    target_config: TargetSheetConfig,
    drive: DriveInbox,
    category_catalog: CategoryCatalog,
    append_func: Callable[..., AppendResult] = append_transactions_via_gspread,
    dry_run: bool = False,
    output_func: Callable[[str], None] = print,
) -> AutoImportReport:
    """Scrive sul foglio i file pronti del piano e sposta i file su Drive.

    - Prima di toccare un file ``ready`` / ``nothing_new`` / ``rejected`` ne rilegge lo
      stato su Drive (``drive.get_file_state``): se e' stato cestinato, spostato o
      modificato dopo il piano non fa nulla e l'esito e' ``"error"`` (va rifatto il
      piano). Lo stesso se la verifica non riesce.
    - ``ready``: append con ``skip_existing=True`` e ``expected_existing`` = le firme
      che il piano ha dato per gia' presenti, cosi' il confronto con il foglio avviene
      una sola volta: scrive ``file - foglio`` movimenti per firma (al massimo quelli
      pianificati) e scarta quelli scritti nel frattempo da altri. Poi sposta il file
      in ``Importati``. Un errore di scrittura lascia il file nell'inbox (``"error"``).
      Se il piano dava per presenti righe che sul foglio non ci sono
      (``missing_expected_count``) le righe nuove vengono scritte ma il file resta
      nell'inbox (``"error"``): il prossimo piano lo completera'.
    - Un file non scritto (errore, file cambiato, righe attese mancanti) mette il suo
      tab tra quelli "falliti": i file successivi dello stesso tab con movimenti gia'
      presenti potrebbero contare sui suoi movimenti, quindi non vengono spostati
      (``"error"``; i ``ready`` scrivono comunque le proprie righe nuove).
    - ``nothing_new`` -> ``Importati``; ``rejected`` -> ``Non_importati``;
      ``error`` -> resta nell'inbox.
    - Uno spostamento fallito non cambia lo stato (le righe sono scritte) ma imposta
      ``move_failed``: ``report.has_errors`` diventa vero.
    - ``dry_run``: nessuna lettura dello stato, nessuna scrittura, nessuno spostamento.

    Categorie non presenti nel foglio diventano ``FALLBACK_CATEGORY`` (con avviso).
    """
    if plan.spreadsheet_id != target_config.spreadsheet_id:
        raise AutoImportError(
            f"Il piano e' stato creato per il foglio {plan.spreadsheet_id}, ma la "
            f"configurazione punta al foglio {target_config.spreadsheet_id}: rigenera il "
            "piano con il comando 'plan'"
        )
    if not plan.files:
        output_func("Il piano non contiene file da importare.")

    folders = (
        getattr(drive, "processed_folder_name", "Importati"),
        getattr(drive, "rejected_folder_name", "Non_importati"),
    )
    known_categories = frozenset(category_catalog.categories)
    outcomes: list[FileOutcome] = []
    failed_tabs: set[str] = set()
    for planned_file in plan.files:
        outcome = _apply_planned_file(
            planned_file,
            runtime_config=runtime_config,
            target_config=target_config,
            drive=drive,
            known_categories=known_categories,
            append_func=append_func,
            dry_run=dry_run,
            folders=folders,
            failed_tabs=frozenset(failed_tabs),
            output_func=output_func,
        )
        if (
            not dry_run
            and planned_file.status == STATUS_READY
            and planned_file.tab
            and outcome.status == OUTCOME_ERROR
        ):
            # I movimenti nuovi di questo file erano nello storico in memoria del piano:
            # i file successivi dello stesso tab possono averli dati per presenti.
            failed_tabs.add(planned_file.tab)
        output_func(format_outcome_line(outcome))
        outcomes.append(outcome)
    return AutoImportReport(outcomes=tuple(outcomes))


def _apply_planned_file(
    planned_file: PlannedFile,
    *,
    runtime_config: RuntimeConfig,
    target_config: TargetSheetConfig,
    drive: DriveInbox,
    known_categories: frozenset[str],
    append_func: Callable[..., AppendResult],
    dry_run: bool,
    folders: tuple[str, str],
    failed_tabs: frozenset[str] = frozenset(),
    output_func: Callable[[str], None],
) -> FileOutcome:
    processed_folder, rejected_folder = folders
    name = display_file_name(planned_file.file)
    status = planned_file.status
    depends_on_failed_file = (
        planned_file.tab in failed_tabs and planned_file.already_present_count > 0
    )

    if status == STATUS_ERROR:
        return FileOutcome(
            file_name=name,
            tab=planned_file.tab,
            status=OUTCOME_ERROR,
            message=planned_file.error or "errore durante la preparazione del piano",
        )
    if status == STATUS_REJECTED:
        stale = None if dry_run else _stale_reason(planned_file.file, drive)
        if stale is not None:
            return _error_outcome(planned_file, stale)
        return _moved_outcome(
            planned_file,
            OUTCOME_REJECTED,
            drive.move_to_rejected,
            rejected_folder,
            dry_run=dry_run,
            message=planned_file.error,
        )
    if status == STATUS_NOTHING_NEW or not planned_file.transactions:
        if not dry_run:
            if depends_on_failed_file:
                return _error_outcome(
                    planned_file,
                    FAILED_EARLIER_FILE_MESSAGE,
                    skipped_existing_count=planned_file.already_present_count,
                )
            stale = _stale_reason(planned_file.file, drive)
            if stale is not None:
                return _error_outcome(planned_file, stale)
        return _moved_outcome(
            planned_file,
            OUTCOME_NOTHING_NEW,
            drive.move_to_processed,
            processed_folder,
            dry_run=dry_run,
            skipped_existing_count=planned_file.already_present_count,
        )
    if status != STATUS_READY or not planned_file.tab:
        return FileOutcome(
            file_name=name,
            tab=planned_file.tab,
            status=OUTCOME_ERROR,
            message=f"voce del piano non valida (stato '{status}', tab '{planned_file.tab}')",
        )

    tab = planned_file.tab
    transactions = _transactions_to_write(planned_file, known_categories, output_func)
    if dry_run:
        return FileOutcome(
            file_name=name,
            tab=tab,
            status=OUTCOME_DRY_RUN,
            skipped_existing_count=planned_file.already_present_count,
            message=(
                f"{len(transactions)} movimenti da aggiungere, nessuna scrittura e file "
                "non spostato"
            ),
        )

    stale = _stale_reason(planned_file.file, drive)
    if stale is not None:
        return _error_outcome(planned_file, stale)

    try:
        result = append_func(
            runtime_config,
            target_config,
            tab,
            transactions,
            skip_existing=True,
            expected_existing=Counter(planned_file.already_present_signatures),
        )
    except APPEND_ERRORS as exc:
        LOGGER.warning(
            "Append failed, file left in the Drive inbox",
            extra={"file_name": name, "tab": tab, "error": type(exc).__name__},
        )
        return FileOutcome(
            file_name=name,
            tab=tab,
            status=OUTCOME_ERROR,
            skipped_existing_count=planned_file.already_present_count,
            message=f"scrittura sul foglio non riuscita: {_describe_error(exc)}",
        )

    notes: list[str] = []
    if result.skipped_existing_count:
        notes.append(
            f"{result.skipped_existing_count} movimenti risultavano gia' sul foglio al "
            "momento della scrittura"
        )
    skipped_existing_count = planned_file.already_present_count + result.skipped_existing_count
    missing_expected = getattr(result, "missing_expected_count", 0)
    if missing_expected or depends_on_failed_file:
        if missing_expected:
            notes.append(
                f"il piano dava {missing_expected} movimenti come gia' presenti sul foglio, "
                "ma non ci sono (un file precedente non e' stato scritto o sono state "
                "cancellate righe dopo il piano): file non spostato, rifai 'plan' per "
                "completarlo"
            )
        else:
            notes.append(FAILED_EARLIER_FILE_MESSAGE)
        return FileOutcome(
            file_name=name,
            tab=tab,
            status=OUTCOME_ERROR,
            appended_count=result.row_count,
            skipped_existing_count=skipped_existing_count,
            message="; ".join(notes),
        )

    moved_to, move_error = _try_move(drive.move_to_processed, planned_file.file, processed_folder)
    if move_error:
        notes.append(move_error)
    return FileOutcome(
        file_name=name,
        tab=tab,
        status=OUTCOME_IMPORTED,
        appended_count=result.row_count,
        skipped_existing_count=skipped_existing_count,
        moved_to=moved_to,
        message="; ".join(notes) or None,
        move_failed=move_error is not None,
    )


def _stale_reason(drive_file: DriveFile, drive: DriveInbox) -> str | None:
    """Perche' il file su Drive non e' piu' quello del piano (``None`` se lo e').

    Confronta cestino, cartella, data di modifica e checksum (questi ultimi solo se
    il piano li ha). Se la verifica non riesce il file non va toccato.
    """
    try:
        state: DriveFileState = drive.get_file_state(drive_file)
    except _DRIVE_ERRORS as exc:
        LOGGER.warning(
            "Drive file state check failed, file left untouched",
            extra={"drive_file_id": drive_file.id, "error": type(exc).__name__},
        )
        return (
            "verifica del file su Drive non riuscita, nessuna modifica fatta: "
            f"{_describe_error(exc)}"
        )
    if state.trashed:
        change = "il file e' stato spostato nel cestino"
    elif drive_file.parent_id and drive_file.parent_id not in state.parents:
        change = "il file e' stato spostato in un'altra cartella"
    elif drive_file.modified_time and state.modified_time != drive_file.modified_time:
        change = "il file e' stato modificato"
    elif drive_file.md5_checksum and state.md5_checksum != drive_file.md5_checksum:
        change = "il contenuto del file e' cambiato"
    else:
        return None
    return (
        f"{change} su Drive dopo il piano: nessuna modifica fatta, rifai 'plan' per "
        "rileggerlo"
    )


def _error_outcome(
    planned_file: PlannedFile,
    message: str,
    *,
    skipped_existing_count: int = 0,
) -> FileOutcome:
    return FileOutcome(
        file_name=display_file_name(planned_file.file),
        tab=planned_file.tab,
        status=OUTCOME_ERROR,
        skipped_existing_count=skipped_existing_count,
        message=message,
    )


def _transactions_to_write(
    planned_file: PlannedFile,
    known_categories: frozenset[str],
    output_func: Callable[[str], None],
) -> list[Transaction]:
    transactions: list[Transaction] = []
    for planned in planned_file.transactions:
        transaction = planned.transaction
        category = transaction.assigned_category or ""
        if category and category != FALLBACK_CATEGORY and category not in known_categories:
            output_func(
                f"Attenzione: categoria '{category}' del movimento {planned.id} non presente "
                f"nel foglio, scritto come '{FALLBACK_CATEGORY}'."
            )
            transaction = replace(transaction, assigned_category=FALLBACK_CATEGORY)
        if transaction.source_bank != planned_file.tab:
            transaction = replace(transaction, source_bank=planned_file.tab)
        transactions.append(transaction)
    return transactions


def _moved_outcome(
    planned_file: PlannedFile,
    status: str,
    move: Callable[[DriveFile], None],
    folder_name: str,
    *,
    dry_run: bool,
    message: str | None = None,
    skipped_existing_count: int = 0,
) -> FileOutcome:
    notes = [message] if message else []
    moved_to: str | None = None
    move_error: str | None = None
    if dry_run:
        notes.append(f"dry-run: file non spostato in '{folder_name}'")
    else:
        moved_to, move_error = _try_move(move, planned_file.file, folder_name)
        if move_error:
            notes.append(move_error)
    return FileOutcome(
        file_name=display_file_name(planned_file.file),
        tab=planned_file.tab,
        status=status,
        skipped_existing_count=skipped_existing_count,
        moved_to=moved_to,
        message="; ".join(notes) or None,
        move_failed=move_error is not None,
    )


def _try_move(
    move: Callable[[DriveFile], None],
    drive_file: DriveFile,
    folder_name: str,
) -> tuple[str | None, str | None]:
    try:
        move(drive_file)
    except _DRIVE_ERRORS as exc:
        LOGGER.warning(
            "Drive move failed",
            extra={"drive_file_id": drive_file.id, "target_folder": folder_name},
        )
        return None, f"file non spostato in '{folder_name}': {_describe_error(exc)}"
    return folder_name, None


def format_outcome_line(outcome: FileOutcome) -> str:
    """Una riga in italiano con l'esito di un file."""
    tab = f" -> {outcome.tab}" if outcome.tab else ""
    moved = f"; file spostato in '{outcome.moved_to}'" if outcome.moved_to else ""
    extra = f"; {outcome.message}" if outcome.message else ""
    if outcome.status == OUTCOME_IMPORTED:
        return (
            f"{outcome.file_name}{tab}: {outcome.appended_count} righe aggiunte, "
            f"{outcome.skipped_existing_count} duplicati saltati{moved}{extra}"
        )
    if outcome.status == OUTCOME_NOTHING_NEW:
        return (
            f"{outcome.file_name}{tab}: nessun movimento nuovo, "
            f"{outcome.skipped_existing_count} gia' presenti{moved}{extra}"
        )
    if outcome.status == OUTCOME_REJECTED:
        return f"{outcome.file_name}: non importato{moved}{extra}"
    if outcome.status == OUTCOME_DRY_RUN:
        return (
            f"{outcome.file_name}{tab}: dry-run, {outcome.skipped_existing_count} gia' "
            f"presenti{extra}"
        )
    written = (
        f"; {outcome.appended_count} righe aggiunte comunque" if outcome.appended_count else ""
    )
    return f"{outcome.file_name}{tab}: ERRORE, il file resta nella cartella Drive{written}{extra}"


def summarize_report(report: AutoImportReport) -> str:
    totals = report.to_dict()["totals"]
    lines = [
        f"Totale: {totals['appended_rows']} righe aggiunte da {totals['imported']} file, "
        f"{totals['skipped_existing']} duplicati saltati, {totals['nothing_new']} file senza "
        f"movimenti nuovi, {totals['rejected']} non importati, {totals['error']} in errore."
    ]
    if totals["dry_run"]:
        lines.append(f"Dry-run: {totals['dry_run']} file non scritti e nessun file spostato.")
    if totals["error"]:
        lines.append(
            "I file in errore restano nella cartella Drive e verranno ripresi al prossimo import."
        )
    if totals["move_failed"]:
        lines.append(
            f"{totals['move_failed']} file non spostati su Drive (vedi i messaggi sopra): "
            "restano nella cartella di inbox e verranno riletti al prossimo import, senza "
            "duplicare i movimenti gia' scritti."
        )
    return "\n".join(lines)


# ------------------------------------------------------------------- revisione


def iter_planned_transactions(
    plan: ImportPlan,
) -> Iterable[tuple[PlannedFile, PlannedTransaction]]:
    for planned_file in plan.files:
        for planned in planned_file.transactions:
            yield planned_file, planned


def set_categories(
    plan: ImportPlan,
    assignments: Mapping[str, str],
    *,
    catalog_categories: Sequence[str] | None = None,
) -> ImportPlan:
    """Assegna le categorie scelte in revisione (``id -> categoria``).

    La categoria deve essere tra quelle del piano (o di ``catalog_categories``);
    maiuscole/minuscole diverse sono accettate se il nome resta univoco. ``""``
    svuota la categoria. Ogni movimento aggiornato diventa ``reviewed=True`` e
    ``needs_review=False``; la fonte resta quella della proposta automatica.
    Tutte le assegnazioni vengono validate prima di applicarne una: in caso di
    errore il piano non cambia e ``AutoImportError`` elenca ogni problema.
    """
    allowed = tuple(catalog_categories) if catalog_categories is not None else plan.categories
    known_ids = {planned.id for _, planned in iter_planned_transactions(plan)}
    resolved: dict[str, str] = {}
    errors: list[str] = []
    for raw_id, raw_category in assignments.items():
        tx_id = str(raw_id).strip()
        if tx_id not in known_ids:
            errors.append(f"ID '{tx_id}' non presente nel piano")
            continue
        category, error = _resolve_category(raw_category, allowed)
        if error is not None:
            errors.append(f"{tx_id}: {error}")
            continue
        resolved[tx_id] = category
    if errors:
        raise AutoImportError(
            "Nessuna categoria aggiornata:\n" + "\n".join(f"- {error}" for error in errors)
        )
    if not resolved:
        return plan

    files: list[PlannedFile] = []
    for planned_file in plan.files:
        if not any(planned.id in resolved for planned in planned_file.transactions):
            files.append(planned_file)
            continue
        files.append(
            replace(
                planned_file,
                transactions=tuple(
                    _reviewed(planned, resolved[planned.id]) if planned.id in resolved else planned
                    for planned in planned_file.transactions
                ),
            )
        )
    return replace(plan, files=tuple(files))


def _resolve_category(raw_category: object, allowed: Sequence[str]) -> tuple[str, str | None]:
    category = str(raw_category or "").strip()
    if not category or category in allowed:
        return category, None
    folded = [candidate for candidate in allowed if candidate.casefold() == category.casefold()]
    if len(folded) == 1:
        return folded[0], None

    by_folded = {candidate.casefold(): candidate for candidate in allowed}
    suggestions = [
        by_folded[match]
        for match in difflib.get_close_matches(
            category.casefold(), list(by_folded), n=5, cutoff=0.5
        )
    ]
    hint = (
        f" Forse intendevi: {', '.join(suggestions)}."
        if suggestions
        else " Usa una delle categorie elencate in 'categories' nel piano."
    )
    return "", f"categoria '{category}' non presente nel foglio.{hint}"


def _reviewed(planned: PlannedTransaction, category: str) -> PlannedTransaction:
    return replace(
        planned,
        transaction=replace(planned.transaction, assigned_category=category or None),
        reviewed=True,
        needs_review=False,
    )


def review_items(
    plan: ImportPlan,
    *,
    include_all: bool = False,
) -> list[tuple[PlannedFile, PlannedTransaction]]:
    """Movimenti da rivedere (``needs_review``); con ``include_all`` anche tutte le
    proposte non coperte da una regola deterministica."""
    return [
        (planned_file, planned)
        for planned_file, planned in iter_planned_transactions(plan)
        if planned.needs_review or (include_all and planned.source != RULE_SOURCE)
    ]


def format_review_table(items: Sequence[tuple[PlannedFile, PlannedTransaction]]) -> str:
    """Una riga per movimento:
    ``id | tab | data | importo | descrizione | proposta: categoria (fonte) | storico: cat×n``.
    """
    if not items:
        return "Nessun movimento da rivedere."
    lines = ["id | tab | data valuta | importo | descrizione | proposta | storico"]
    for planned_file, planned in items:
        transaction = planned.transaction
        flags = [planned.source]
        if planned.reviewed:
            flags.append("rivisto")
        elif planned.needs_review:
            flags.append("da rivedere")
        lines.append(
            " | ".join(
                (
                    planned.id,
                    planned_file.tab or transaction.source_bank,
                    transaction.value_date.strftime("%d/%m/%Y"),
                    _format_amount(transaction.amount),
                    _shorten(transaction.original_description, REVIEW_DESCRIPTION_MAX_CHARS),
                    f"proposta: {transaction.assigned_category or '(vuota)'} ({', '.join(flags)})",
                    _history_summary(planned),
                )
            )
        )
    return "\n".join(lines)


def _history_summary(planned: PlannedTransaction) -> str:
    if planned.history_counts:
        return "storico: " + ", ".join(
            f"{category}×{count}" for category, count in planned.history_counts
        )
    if planned.similar_examples:
        similar = Counter(example.assigned_category for example in planned.similar_examples)
        return "simili: " + ", ".join(
            f"{category}×{count}" for category, count in _sorted_counts(similar)
        )
    return "storico: -"


def summarize_plan(plan: ImportPlan) -> str:
    """Riepilogo in italiano: un blocco per file, totali per fonte, da rivedere."""
    statuses = Counter(planned_file.status for planned_file in plan.files)
    lines = [
        f"Piano del {plan.created_at} per il foglio {plan.spreadsheet_id} "
        f"(LLM {'attivo' if plan.llm_used else 'non attivo'})",
        f"File: {len(plan.files)} -> {statuses[STATUS_READY]} pronti, "
        f"{statuses[STATUS_NOTHING_NEW]} senza movimenti nuovi, "
        f"{statuses[STATUS_REJECTED]} non importabili, {statuses[STATUS_ERROR]} in errore",
    ]
    for index, planned_file in enumerate(plan.files, start=1):
        lines.append(f"- [{index}] {_file_summary(planned_file)}")
    if plan.ignored_items:
        lines.append(
            f"Ignorati su Drive (non letti, da sistemare a mano): {len(plan.ignored_items)}"
        )
        lines.extend(f"- {path}: {reason}" for path, reason in plan.ignored_items)

    transactions = [planned for _, planned in iter_planned_transactions(plan)]
    sources = Counter(planned.source for planned in transactions)
    by_source = ", ".join(
        f"{SOURCE_LABELS.get(source, source)} {count}"
        for source, count in _ordered_sources(sources)
    )
    lines.append(f"Movimenti nuovi: {len(transactions)}" + (f" ({by_source})" if by_source else ""))
    lines.append(f"Da rivedere: {sum(planned.needs_review for planned in transactions)}")
    return "\n".join(lines)


def _file_summary(planned_file: PlannedFile) -> str:
    name = display_file_name(planned_file.file)
    if planned_file.status == STATUS_READY:
        return (
            f"{name}: pronto -> {planned_file.tab} ({planned_file.detection_reason}), formato "
            f"{planned_file.parser_name}: {planned_file.parsed_count} letti, "
            f"{planned_file.already_present_count} gia' presenti, "
            f"{len(planned_file.transactions)} nuovi"
        )
    if planned_file.status == STATUS_NOTHING_NEW:
        return (
            f"{name}: nessun movimento nuovo -> {planned_file.tab} "
            f"({planned_file.detection_reason}): {planned_file.parsed_count} letti, tutti gia' "
            "presenti"
        )
    if planned_file.status == STATUS_REJECTED:
        return f"{name}: non importabile: {planned_file.error}"
    return f"{name}: errore, resta nella cartella Drive: {planned_file.error}"


def plan_summary_dict(plan: ImportPlan) -> dict[str, Any]:
    """Riepilogo del piano in forma JSON-serializzabile (per ``--json``)."""
    transactions = [planned for _, planned in iter_planned_transactions(plan)]
    statuses = Counter(planned_file.status for planned_file in plan.files)
    return {
        "created_at": plan.created_at,
        "spreadsheet_id": plan.spreadsheet_id,
        "llm_used": plan.llm_used,
        "files": [
            {
                "index": index,
                "name": planned_file.file.name,
                "folder_hint": planned_file.file.folder_hint,
                "status": planned_file.status,
                "tab": planned_file.tab,
                "parser_name": planned_file.parser_name,
                "detection_reason": planned_file.detection_reason,
                "parsed_count": planned_file.parsed_count,
                "already_present_count": planned_file.already_present_count,
                "new_count": len(planned_file.transactions),
                "needs_review_count": sum(
                    planned.needs_review for planned in planned_file.transactions
                ),
                "error": planned_file.error,
            }
            for index, planned_file in enumerate(plan.files, start=1)
        ],
        "ignored_items": _ignored_items_to_list(plan.ignored_items),
        "totals": {
            "files": len(plan.files),
            **{status: statuses[status] for status in PLAN_FILE_STATUSES},
            "new_transactions": len(transactions),
            "needs_review": sum(planned.needs_review for planned in transactions),
            "by_source": dict(Counter(planned.source for planned in transactions)),
        },
    }


def display_file_name(drive_file: DriveFile) -> str:
    """Nome del file come lo vede l'utente su Drive (con la sottocartella, se c'e')."""
    if drive_file.folder_hint:
        return f"{drive_file.folder_hint}/{drive_file.name}"
    return drive_file.name


def _format_amount(amount: Decimal) -> str:
    return f"{amount:+.2f}".replace(".", ",")


def _shorten(text: str, max_chars: int) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 3].rstrip() + "..."


def _describe_error(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    if not text and is_sheet_permission_error(exc):
        return SHEET_PERMISSION_HINT
    return text or type(exc).__name__


def is_sheet_permission_error(exc: BaseException) -> bool:
    """``PermissionError`` senza messaggio di gspread (HTTP 403 sul Google Sheet)."""
    if not isinstance(exc, PermissionError) or str(exc).strip():
        return False
    cause = exc.__cause__
    return cause is None or isinstance(cause, gspread.exceptions.APIError)


# -------------------------------------------------------------- serializzazione


def plan_to_dict(plan: ImportPlan) -> dict[str, Any]:
    return {
        "version": plan.version,
        "created_at": plan.created_at,
        "spreadsheet_id": plan.spreadsheet_id,
        "llm_used": plan.llm_used,
        "categories": list(plan.categories),
        "files": [_planned_file_to_dict(planned_file) for planned_file in plan.files],
        "ignored_items": _ignored_items_to_list(plan.ignored_items),
    }


def _ignored_items_to_list(items: Sequence[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"path": path, "reason": reason} for path, reason in items]


def _planned_file_to_dict(planned_file: PlannedFile) -> dict[str, Any]:
    drive_file = planned_file.file
    return {
        "file": {
            "id": drive_file.id,
            "name": drive_file.name,
            "mime_type": drive_file.mime_type,
            "parent_id": drive_file.parent_id,
            "folder_hint": drive_file.folder_hint,
            "modified_time": drive_file.modified_time,
            "md5_checksum": drive_file.md5_checksum,
        },
        "status": planned_file.status,
        "tab": planned_file.tab,
        "parser_name": planned_file.parser_name,
        "detection_reason": planned_file.detection_reason,
        "parsed_count": planned_file.parsed_count,
        "already_present_count": planned_file.already_present_count,
        "already_present_signatures": [
            list(signature) for signature in planned_file.already_present_signatures
        ],
        "error": planned_file.error,
        "transactions": [
            _planned_transaction_to_dict(planned) for planned in planned_file.transactions
        ],
    }


def _planned_transaction_to_dict(planned: PlannedTransaction) -> dict[str, Any]:
    transaction = planned.transaction
    payload: dict[str, Any] = {
        "id": planned.id,
        "transaction_date": transaction.transaction_date.isoformat(),
        "value_date": transaction.value_date.isoformat(),
        "amount": format(transaction.amount, "f"),
        "currency": transaction.currency,
        "original_description": transaction.original_description,
        "cleaned_description": transaction.cleaned_description,
        "category": transaction.assigned_category,
        "source": planned.source,
        "needs_review": planned.needs_review,
        "reviewed": planned.reviewed,
        "note": planned.note,
        "history_counts": {category: count for category, count in planned.history_counts},
        "similar_examples": [
            {
                "tab": example.source_bank,
                "value_date": example.value_date,
                "amount": format(example.amount, "f"),
                "currency": example.currency,
                "description": example.original_description,
                "category": example.assigned_category,
            }
            for example in planned.similar_examples
        ],
    }
    if transaction.raw_row_id is not None:
        payload["raw_row_id"] = transaction.raw_row_id
    return payload


def plan_from_dict(raw: object) -> ImportPlan:
    """Ricostruisce un piano da JSON; ``AutoImportError`` se e' malformato."""
    data = _as_mapping(raw, "piano")
    version = data.get("version")
    if version != PLAN_VERSION:
        raise AutoImportError(
            f"Versione del piano non supportata: {version!r} (attesa {PLAN_VERSION}). "
            "Rigenera il piano con il comando 'plan'."
        )
    categories = tuple(
        _as_str(item, f"categories[{index}]")
        for index, item in enumerate(_as_list(_required(data, "categories", "piano"), "categories"))
    )
    files = tuple(
        _planned_file_from_dict(item, f"files[{index}]")
        for index, item in enumerate(_as_list(_required(data, "files", "piano"), "files"))
    )
    seen_ids: set[str] = set()
    for planned_file in files:
        for planned in planned_file.transactions:
            if planned.id in seen_ids:
                raise AutoImportError(f"Piano non valido: id '{planned.id}' duplicato")
            seen_ids.add(planned.id)
    ignored_items = tuple(
        _ignored_item_from_dict(item, f"ignored_items[{index}]")
        for index, item in enumerate(_as_list(data.get("ignored_items", []), "ignored_items"))
    )
    return ImportPlan(
        version=PLAN_VERSION,
        created_at=_as_str(_required(data, "created_at", "piano"), "created_at"),
        spreadsheet_id=_as_str(_required(data, "spreadsheet_id", "piano"), "spreadsheet_id"),
        categories=categories,
        files=files,
        llm_used=_as_bool(data.get("llm_used", False), "llm_used"),
        ignored_items=ignored_items,
    )


def _ignored_item_from_dict(raw: object, where: str) -> tuple[str, str]:
    data = _as_mapping(raw, where)
    return (
        _as_str(_required(data, "path", where), f"{where}.path"),
        _as_str(data.get("reason", ""), f"{where}.reason", allow_empty=True),
    )


def _planned_file_from_dict(raw: object, where: str) -> PlannedFile:
    data = _as_mapping(raw, where)
    file_data = _as_mapping(_required(data, "file", where), f"{where}.file")
    drive_file = DriveFile(
        id=_as_str(_required(file_data, "id", f"{where}.file"), f"{where}.file.id"),
        name=_as_str(_required(file_data, "name", f"{where}.file"), f"{where}.file.name"),
        mime_type=_as_str(
            file_data.get("mime_type", ""), f"{where}.file.mime_type", allow_empty=True
        ),
        parent_id=_as_str(
            file_data.get("parent_id", ""), f"{where}.file.parent_id", allow_empty=True
        ),
        folder_hint=_as_optional_str(file_data.get("folder_hint"), f"{where}.file.folder_hint"),
        modified_time=_as_optional_str(
            file_data.get("modified_time"), f"{where}.file.modified_time"
        ),
        md5_checksum=_as_optional_str(
            file_data.get("md5_checksum"), f"{where}.file.md5_checksum"
        ),
    )
    status = _as_str(_required(data, "status", where), f"{where}.status")
    if status not in PLAN_FILE_STATUSES:
        raise AutoImportError(
            f"Piano non valido: {where}.status '{status}' non ammesso "
            f"({', '.join(PLAN_FILE_STATUSES)})"
        )
    tab = _as_optional_str(data.get("tab"), f"{where}.tab")
    raw_transactions = _as_list(data.get("transactions", []), f"{where}.transactions")
    if raw_transactions and not tab:
        raise AutoImportError(f"Piano non valido: {where} ha movimenti ma nessun tab")
    transactions = tuple(
        _planned_transaction_from_dict(item, f"{where}.transactions[{index}]", tab or "")
        for index, item in enumerate(raw_transactions)
    )
    return PlannedFile(
        file=drive_file,
        status=status,
        tab=tab,
        parser_name=_as_optional_str(data.get("parser_name"), f"{where}.parser_name"),
        detection_reason=_as_optional_str(
            data.get("detection_reason"), f"{where}.detection_reason"
        ),
        parsed_count=_as_int(data.get("parsed_count", 0), f"{where}.parsed_count"),
        already_present_count=_as_int(
            data.get("already_present_count", 0), f"{where}.already_present_count"
        ),
        transactions=transactions,
        error=_as_optional_str(data.get("error"), f"{where}.error"),
        already_present_signatures=tuple(
            _signature_from_dict(item, f"{where}.already_present_signatures[{index}]")
            for index, item in enumerate(
                _as_list(
                    data.get("already_present_signatures", []),
                    f"{where}.already_present_signatures",
                )
            )
        ),
    )


def _signature_from_dict(raw: object, where: str) -> DedupeSignature:
    if (
        not isinstance(raw, list)
        or len(raw) != 3
        or not all(isinstance(part, str) for part in raw)
    ):
        raise AutoImportError(
            f"Piano non valido: {where} deve essere [data valuta, importo, descrizione]"
        )
    return (raw[0], raw[1], raw[2])


def _planned_transaction_from_dict(raw: object, where: str, tab: str) -> PlannedTransaction:
    data = _as_mapping(raw, where)
    try:
        transaction = Transaction(
            source_bank=tab,
            transaction_date=_as_date(
                _required(data, "transaction_date", where), f"{where}.transaction_date"
            ),
            value_date=_as_date(_required(data, "value_date", where), f"{where}.value_date"),
            amount=_as_decimal(_required(data, "amount", where), f"{where}.amount"),
            currency=_as_str(_required(data, "currency", where), f"{where}.currency"),
            original_description=_as_str(
                _required(data, "original_description", where), f"{where}.original_description"
            ),
            cleaned_description=_as_optional_str(
                data.get("cleaned_description"), f"{where}.cleaned_description"
            ),
            assigned_category=_as_optional_str(data.get("category"), f"{where}.category"),
            raw_row_id=_as_optional_str(data.get("raw_row_id"), f"{where}.raw_row_id"),
        )
    except TransactionError as exc:
        raise AutoImportError(f"Piano non valido: {where}: {exc}") from exc

    examples = tuple(
        _similar_example_from_dict(item, f"{where}.similar_examples[{index}]")
        for index, item in enumerate(
            _as_list(data.get("similar_examples", []), f"{where}.similar_examples")
        )
    )
    raw_counts = _as_mapping(data.get("history_counts", {}), f"{where}.history_counts")
    counts = tuple(
        (str(category), _as_int(count, f"{where}.history_counts.{category}"))
        for category, count in raw_counts.items()
    )
    return PlannedTransaction(
        id=_as_str(_required(data, "id", where), f"{where}.id"),
        transaction=transaction,
        source=_as_str(_required(data, "source", where), f"{where}.source"),
        needs_review=_as_bool(_required(data, "needs_review", where), f"{where}.needs_review"),
        note=_as_optional_str(data.get("note"), f"{where}.note"),
        similar_examples=examples,
        reviewed=_as_bool(data.get("reviewed", False), f"{where}.reviewed"),
        history_counts=counts,
    )


def _similar_example_from_dict(raw: object, where: str) -> SimilarTransactionExample:
    data = _as_mapping(raw, where)
    return SimilarTransactionExample(
        source_bank=_as_str(_required(data, "tab", where), f"{where}.tab"),
        amount=_as_decimal(_required(data, "amount", where), f"{where}.amount"),
        currency=_as_str(data.get("currency", "EUR"), f"{where}.currency"),
        original_description=_as_str(_required(data, "description", where), f"{where}.description"),
        assigned_category=_as_str(_required(data, "category", where), f"{where}.category"),
        value_date=_as_optional_str(data.get("value_date"), f"{where}.value_date"),
    )


def save_plan(plan: ImportPlan, path: str | Path) -> Path:
    """Salva il piano in JSON (UTF-8, leggibile); la scrittura e' atomica."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(plan_to_dict(plan), ensure_ascii=False, indent=2) + "\n"
    temporary = target.with_name(f"{target.name}.tmp")
    temporary.write_text(payload, encoding="utf-8")
    os.replace(temporary, target)
    return target


def load_plan(path: str | Path) -> ImportPlan:
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AutoImportError(
            f"Piano non trovato: {source}. Crealo con 'wheresmymoney-auto-import plan'."
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise AutoImportError(f"Il piano {source} non e' un JSON valido: {exc}") from exc
    return plan_from_dict(raw)


def _required(data: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in data:
        raise AutoImportError(f"Piano non valido: manca '{key}' in {where}")
    return data[key]


def _as_mapping(value: object, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise AutoImportError(f"Piano non valido: {where} deve essere un oggetto JSON")
    return value


def _as_list(value: object, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise AutoImportError(f"Piano non valido: {where} deve essere una lista")
    return value


def _as_str(value: object, where: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise AutoImportError(f"Piano non valido: {where} deve essere una stringa non vuota")
    return value


def _as_optional_str(value: object, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AutoImportError(f"Piano non valido: {where} deve essere una stringa o null")
    return value


def _as_bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise AutoImportError(f"Piano non valido: {where} deve essere true o false")
    return value


def _as_int(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AutoImportError(f"Piano non valido: {where} deve essere un intero >= 0")
    return value


def _as_decimal(value: object, where: str) -> Decimal:
    text = _as_str(value, where)
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise AutoImportError(f"Piano non valido: {where} non e' un importo ('{text}')") from exc
    if not amount.is_finite():
        raise AutoImportError(f"Piano non valido: {where} non e' un importo ('{text}')")
    return amount


def _as_date(value: object, where: str) -> date:
    text = _as_str(value, where)
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise AutoImportError(
            f"Piano non valido: {where} deve essere una data AAAA-MM-GG ('{text}')"
        ) from exc
