"""Comando non interattivo ``wheresmymoney-auto-import``.

Importa gli estratti conto caricati nella cartella Google Drive di inbox senza fare
domande: ``check`` verifica configurazione e accessi, ``plan`` prepara un piano
JSON (nessuna scrittura), ``review`` / ``set-category`` servono alla revisione
delle categorie, ``apply`` scrive il piano sul foglio e sposta i file su Drive,
``run`` fa ``plan`` + ``apply`` in un colpo solo (per gli scheduler) e salva il
suo piano in un file diverso da quello di ``plan``.

``run``, ``apply``, ``plan`` e ``set-category`` prendono un lock esclusivo
(``.wheresmymoney/auto-import.lock``): un import pianificato e la skill non possono
scrivere sul foglio o sul piano nello stesso momento.

Exit code: 0 ok, 1 errore di configurazione/accesso (o un altro import in corso),
2 alcuni file in errore o non spostati (restano nell'inbox), 130 interrotto.
"""

from __future__ import annotations

import argparse
import contextlib
import gc
import json
import logging
import os
import socket
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import gspread
from google.auth.exceptions import GoogleAuthError

from wheresmymoney.auto_import import (
    DEFAULT_PLAN_PATH,
    DEFAULT_RUN_PLAN_PATH,
    SHEET_PERMISSION_HINT,
    AutoImportError,
    ImportPlan,
    apply_import_plan,
    build_import_plan,
    display_file_name,
    format_review_table,
    ignored_drive_items,
    is_sheet_permission_error,
    iter_planned_transactions,
    load_plan,
    plan_summary_dict,
    review_items,
    save_plan,
    set_categories,
    summarize_plan,
    summarize_report,
)
from wheresmymoney.auto_import_config import (
    AutoImportConfig,
    AutoImportConfigError,
    resolve_auto_import_config_path,
)
from wheresmymoney.categories import CategoryCatalog, CategoryError, load_categories
from wheresmymoney.cli_import import _load_rules
from wheresmymoney.deterministic_rules import (
    DeterministicRule,
    DeterministicRuleError,
    load_deterministic_rules,
)
from wheresmymoney.drive_inbox import DriveInbox, DriveInboxError, GoogleDriveInbox
from wheresmymoney.history import HistoricalTransaction, load_sheet_history
from wheresmymoney.runtime_config import RuntimeConfig, RuntimeConfigError
from wheresmymoney.sheet_writer import SheetWriterError
from wheresmymoney.target_config import TargetSheetConfig, TargetSheetConfigError


LOGGER = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_FILES_WITH_ERRORS = 2
EXIT_INTERRUPTED = 130

# Errori "attesi" (configurazione, accessi, rete): messaggio senza traceback ed exit 1.
KNOWN_ERRORS: tuple[type[BaseException], ...] = (
    RuntimeConfigError,
    TargetSheetConfigError,
    AutoImportConfigError,
    AutoImportError,
    CategoryError,
    DriveInboxError,
    SheetWriterError,
    gspread.exceptions.GSpreadException,
    GoogleAuthError,
    OSError,  # include FileNotFoundError e gli errori di rete di requests
)
_NOISY_LOGGERS = ("httpx", "httpcore", "urllib3", "google", "google_genai", "gspread")

# Lock condiviso da tutti i comandi che scrivono (foglio, Drive o piano). Relativo alla
# cartella corrente, come i piani: la skill e lo scheduler partono dalla root del repo.
DEFAULT_LOCK_PATH = ".wheresmymoney/auto-import.lock"
# Un lock piu' vecchio di cosi' e' di un processo morto senza ripulire: viene sostituito.
LOCK_STALE_AFTER_SECONDS = 2 * 60 * 60


class AutoImportLockedError(AutoImportError):
    """Un altro import automatico tiene il lock."""


@dataclass(frozen=True)
class AutoImportContext:
    runtime_config: RuntimeConfig
    target_config: TargetSheetConfig
    auto_config: AutoImportConfig
    drive: DriveInbox
    category_catalog: CategoryCatalog
    rules: tuple[DeterministicRule, ...]
    history_by_tab: dict[str, list[HistoricalTransaction]]


def load_context(
    env_file: str | Path | None,
    config_path: str | Path | None,
    *,
    include_history: bool = True,
    drive_factory: Callable[..., DriveInbox] = GoogleDriveInbox.from_service_account,
    load_categories_func: Callable[
        [RuntimeConfig, TargetSheetConfig], CategoryCatalog
    ] = load_categories,
    load_history_func: Callable[..., dict[str, list[HistoricalTransaction]]] = load_sheet_history,
    load_rules_func: Callable[[str | Path, CategoryCatalog], tuple] = load_deterministic_rules,
) -> AutoImportContext:
    """Carica configurazioni, client Drive, categorie e (se richiesto) regole e storico.

    ``GEMINI_API_KEY`` e' facoltativa (senza, niente LLM); il JSON del service account
    e' obbligatorio perche' serve sia per Google Sheets sia per Google Drive.
    ``include_history=False`` (usato da ``apply``) evita di leggere regole e storico.
    """
    runtime_config = RuntimeConfig.from_env(env_file, allow_missing_secrets=True)
    service_account_json = _require_service_account(runtime_config)
    target_config = TargetSheetConfig.from_file(runtime_config.target_sheet_config_path)
    # Il path va risolto dopo from_env: AUTO_IMPORT_CONFIG puo' arrivare dal .env.
    auto_config = AutoImportConfig.from_file(resolve_auto_import_config_path(config_path))
    auto_config.validate_against(target_config)
    drive = drive_factory(
        service_account_json,
        auto_config.drive_inbox_folder_id,
        processed_folder_name=auto_config.processed_folder_name,
        rejected_folder_name=auto_config.rejected_folder_name,
    )
    category_catalog = load_categories_func(runtime_config, target_config)
    rules: tuple[DeterministicRule, ...] = ()
    history_by_tab: dict[str, list[HistoricalTransaction]] = {}
    if include_history:
        rules = tuple(_load_rules(target_config, runtime_config, category_catalog, load_rules_func))
        history_by_tab = load_history_func(runtime_config, target_config)
    return AutoImportContext(
        runtime_config=runtime_config,
        target_config=target_config,
        auto_config=auto_config,
        drive=drive,
        category_catalog=category_catalog,
        rules=rules,
        history_by_tab=history_by_tab,
    )


def run_check(
    env_file: str | Path | None,
    config_path: str | Path | None,
    *,
    drive_factory: Callable[..., DriveInbox] = GoogleDriveInbox.from_service_account,
    load_categories_func: Callable[
        [RuntimeConfig, TargetSheetConfig], CategoryCatalog
    ] = load_categories,
    load_rules_func: Callable[[str | Path, CategoryCatalog], tuple] = load_deterministic_rules,
    output_func: Callable[[str], None] = print,
) -> int:
    """Verifica preliminare: stampa una riga ``OK`` / ``ERRORE`` / ``ATTENZIONE`` per
    ogni controllo e restituisce 0 se non ci sono errori, altrimenti 1.

    Nessuna chiamata a Gemini; Sheets viene solo letto. Su Drive l'unica scrittura
    possibile e' la creazione delle cartelle di servizio (``Importati`` /
    ``Non_importati``) se mancano: se Drive non lo permette il check lo segnala.
    """
    errors = 0

    def ok(message: str) -> None:
        output_func(f"OK         {message}")

    def error(message: str) -> None:
        nonlocal errors
        errors += 1
        output_func(f"ERRORE     {message}")

    def warning(message: str) -> None:
        output_func(f"ATTENZIONE {message}")

    runtime_config: RuntimeConfig | None = None
    try:
        runtime_config = RuntimeConfig.from_env(env_file, allow_missing_secrets=True)
    except RuntimeConfigError as exc:
        error(f"variabili ambiente (.env): {exc}")
    else:
        if runtime_config.google_service_account_json is None:
            error(
                "GOOGLE_SERVICE_ACCOUNT_JSON non impostata: serve il path del file JSON del "
                "service account Google (usato per Sheets e Drive)"
            )
        else:
            ok(f"service account: {runtime_config.google_service_account_json}")

    service_account_json = (
        runtime_config.google_service_account_json if runtime_config is not None else None
    )

    target_config: TargetSheetConfig | None = None
    if runtime_config is not None:
        try:
            target_config = TargetSheetConfig.from_file(runtime_config.target_sheet_config_path)
        except TargetSheetConfigError as exc:
            error(f"configurazione del foglio {runtime_config.target_sheet_config_path}: {exc}")
        else:
            ok(
                f"configurazione del foglio {runtime_config.target_sheet_config_path}: foglio "
                f"{target_config.spreadsheet_id}, tab {', '.join(target_config.allowed_bank_tabs)}"
            )

    auto_config: AutoImportConfig | None = None
    auto_config_path = resolve_auto_import_config_path(config_path)
    try:
        auto_config = AutoImportConfig.from_file(auto_config_path)
        if target_config is not None:
            auto_config.validate_against(target_config)
    except AutoImportConfigError as exc:
        auto_config = None
        error(f"import automatico ({auto_config_path}): {exc}")
    else:
        ok(
            f"configurazione import automatico {auto_config_path}: conti "
            f"{', '.join(bank.tab for bank in auto_config.banks)}"
        )

    if service_account_json is not None and auto_config is not None:
        _check_drive(
            service_account_json,
            auto_config,
            drive_factory=drive_factory,
            ok=ok,
            error=error,
            warning=warning,
            output_func=output_func,
        )
    else:
        warning("accesso alla cartella Google Drive non verificato: configurazione incompleta")

    catalog: CategoryCatalog | None = None
    if (
        runtime_config is not None
        and service_account_json is not None
        and target_config is not None
    ):
        try:
            catalog = load_categories_func(runtime_config, target_config)
        except (CategoryError, RuntimeConfigError, *_GOOGLE_ERRORS) as exc:
            error(
                f"categorie dal tab '{target_config.categories_sheet_name}': {describe_error(exc)}"
            )
        else:
            ok(
                f"categorie lette dal tab '{target_config.categories_sheet_name}': "
                f"{len(catalog.categories)}"
            )
    else:
        warning("categorie del foglio non verificate: configurazione incompleta")

    if catalog is not None and runtime_config is not None and target_config is not None:
        if not target_config.deterministic_rules_path:
            warning("nessun file di regole deterministiche configurato (deterministic_rules_path)")
        else:
            try:
                rules = _load_rules(target_config, runtime_config, catalog, load_rules_func)
            except DeterministicRuleError as exc:
                error(f"regole deterministiche: {exc}")
            else:
                ok(f"regole deterministiche: {len(rules)}")

    if runtime_config is not None:
        if runtime_config.gemini_api_key:
            ok(f"chiave Gemini presente (modello {runtime_config.gemini_model})")
        else:
            warning(
                "chiave Gemini assente (GEMINI_API_KEY): usa 'plan --no-llm'; le categorie non "
                "coperte da regole o storico restano 'Da Verificare' da rivedere"
            )

    if errors:
        output_func(f"Verifica fallita: {errors} problemi da correggere.")
        return EXIT_FAILURE
    output_func("Verifica completata: tutto pronto per l'import automatico.")
    return EXIT_OK


_GOOGLE_ERRORS: tuple[type[BaseException], ...] = (
    gspread.exceptions.GSpreadException,
    GoogleAuthError,
    OSError,
)


def _check_drive(
    service_account_json: Path,
    auto_config: AutoImportConfig,
    *,
    drive_factory: Callable[..., DriveInbox],
    ok: Callable[[str], None],
    error: Callable[[str], None],
    warning: Callable[[str], None],
    output_func: Callable[[str], None],
) -> None:
    """Controlla cartella, permessi, cartelle di servizio e file in attesa su Drive.

    Gli errori sono riportati con ``error``; le voci della cartella che l'import non
    legge (scorciatoie, cartelle di secondo livello) con ``warning``.
    """
    processed = auto_config.processed_folder_name
    rejected = auto_config.rejected_folder_name
    drive_errors = (DriveInboxError, GoogleAuthError, OSError)
    try:
        drive = drive_factory(
            service_account_json,
            auto_config.drive_inbox_folder_id,
            processed_folder_name=processed,
            rejected_folder_name=rejected,
        )
        check_access = getattr(drive, "check_access", None)
        folder = check_access() if callable(check_access) else None
    except drive_errors as exc:
        error(f"Google Drive: {describe_error(exc)}")
        return

    if folder is not None:
        account = folder.service_account_email or "service account"
        ok(f"cartella Google Drive '{folder.name}' accessibile da {account}")
        if getattr(folder, "in_shared_drive", False):
            role_hint = (
                "nel Drive condiviso dagli il ruolo 'Gestore contenuti' (Content manager): "
                "con 'Collaboratore' (Contributor) i file non si possono spostare"
            )
        else:
            role_hint = "condividila come Editor"
        if not folder.can_add_children:
            error(
                f"{account} puo' solo leggere la cartella '{folder.name}': {role_hint}, serve "
                f"per spostare i file in '{processed}' e '{rejected}'"
            )
        elif not getattr(folder, "can_move_children", True):
            error(
                f"{account} puo' aggiungere file nella cartella '{folder.name}' ma non "
                f"spostarli in '{processed}' e '{rejected}': {role_hint}"
            )

    ensure_service_folders = getattr(drive, "ensure_service_folders", None)
    if callable(ensure_service_folders):
        try:
            service_folders = ensure_service_folders()
        except drive_errors as exc:
            error(f"cartelle di servizio su Drive: {describe_error(exc)}")
        else:
            names = " e ".join(f"'{name}'" for name in service_folders) or f"'{processed}'"
            ok(f"cartelle di servizio presenti nella cartella Drive: {names}")

    try:
        files = drive.list_statement_files()
    except drive_errors as exc:
        error(f"Google Drive: {describe_error(exc)}")
        return
    ok(f"file in attesa nella cartella Drive: {len(files)}")
    for drive_file in files:
        output_func(f"           - {display_file_name(drive_file)}")
    for path, reason in ignored_drive_items(drive):
        warning(f"ignorato nella cartella Drive (non verra' importato): {path}: {reason}")


# ----------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wheresmymoney-auto-import",
        description=(
            "Importa senza domande gli estratti conto caricati nella cartella Google Drive "
            "di inbox: riconosce il conto, scarta i movimenti gia' presenti, propone le "
            "categorie e appende su Google Sheets."
        ),
        epilog=(
            "Exit code: 0 ok, 1 errore di configurazione o di accesso (o un altro import "
            "automatico in corso), 2 alcuni file in errore o non spostati (restano nella "
            "cartella Drive)."
        ),
    )
    _add_global_options(parser, suppress_defaults=False)
    # Le opzioni globali sono accettate anche dopo il comando (es. "plan --env-file .env").
    global_options = argparse.ArgumentParser(add_help=False)
    _add_global_options(global_options, suppress_defaults=True)
    subparsers = parser.add_subparsers(dest="command", metavar="<comando>", required=True)

    check = subparsers.add_parser(
        "check",
        parents=[global_options],
        help="verifica configurazione, accesso a Drive e Sheets, chiave Gemini",
        description=(
            "Verifica .env, configurazioni, accesso alla cartella Drive (nome, e-mail del "
            "service account, permesso di spostare i file, cartelle di servizio, file in "
            "attesa e voci ignorate), categorie e regole del foglio e presenza della chiave "
            "Gemini (senza chiamarla). Exit 0 se tutto ok, altrimenti 1."
        ),
    )
    check.set_defaults(handler=_command_check)

    plan = subparsers.add_parser(
        "plan",
        parents=[global_options],
        help="prepara il piano di import (nessuna scrittura)",
        description=(
            "Scarica i file della cartella Drive, riconosce il conto, scarta i movimenti gia' "
            "presenti, propone le categorie e salva il piano JSON senza scrivere sul foglio."
        ),
    )
    _add_out_option(plan)
    _add_llm_options(plan)
    _add_json_option(plan, "stampa il riepilogo del piano in JSON")
    plan.set_defaults(handler=_command_plan)

    review = subparsers.add_parser(
        "review",
        parents=[global_options],
        help="mostra i movimenti da rivedere nel piano",
        description="Stampa una riga per ogni movimento da rivedere nel piano salvato.",
    )
    _add_plan_option(review)
    review.add_argument(
        "--all",
        action="store_true",
        help="mostra tutte le proposte non coperte da regole deterministiche",
    )
    review.set_defaults(handler=_command_review)

    set_category = subparsers.add_parser(
        "set-category",
        parents=[global_options],
        help="cambia le categorie di alcuni movimenti del piano",
        description=(
            "Aggiorna il piano salvato assegnando le categorie indicate (solo categorie del "
            "foglio; 'ID=' senza categoria la svuota). Racchiudi tra virgolette le coppie "
            'con spazi, es. "1-7=Bar e ristoranti".'
        ),
    )
    _add_plan_option(set_category)
    set_category.add_argument(
        "assignments",
        nargs="+",
        metavar="ID=CATEGORIA",
        help="es. 1-3=Spesa",
    )
    set_category.set_defaults(handler=_command_set_category)

    apply = subparsers.add_parser(
        "apply",
        parents=[global_options],
        help="scrive il piano sul foglio e sposta i file su Drive",
        description=(
            "Verifica che i file su Drive siano ancora quelli del piano, appende i movimenti "
            "(ricontrollando i duplicati sul foglio) e sposta i file in Importati / "
            "Non_importati. Exit 2 se alcuni file restano in errore o non vengono spostati "
            "(per un file cambiato dopo il piano: rifai 'plan')."
        ),
    )
    _add_plan_option(apply)
    _add_dry_run_option(apply)
    _add_json_option(apply, "stampa l'esito in JSON")
    apply.set_defaults(handler=_command_apply)

    run = subparsers.add_parser(
        "run",
        parents=[global_options],
        help="plan + apply in un colpo solo, senza revisione (per scheduler)",
        description=(
            "Prepara il piano, lo salva (default: "
            f"{DEFAULT_RUN_PLAN_PATH}, separato da quello di 'plan') e lo applica subito "
            "senza revisione delle categorie. Exit 2 se alcuni file restano in errore o non "
            "vengono spostati."
        ),
    )
    _add_out_option(run, default=DEFAULT_RUN_PLAN_PATH)
    _add_dry_run_option(run)
    _add_llm_options(run)
    _add_json_option(run, "stampa riepilogo ed esito in JSON")
    run.set_defaults(handler=_command_run)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _tolerate_unencodable_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    try:
        return args.handler(args)
    except DeterministicRuleError as exc:
        print(_format_rule_error(exc), file=sys.stderr)
        return EXIT_FAILURE
    except KNOWN_ERRORS as exc:
        print(f"Import automatico fallito: {describe_error(exc)}", file=sys.stderr)
        return EXIT_FAILURE
    except KeyboardInterrupt:
        print(
            "Import automatico interrotto: i file non ancora spostati restano nella cartella Drive.",
            file=sys.stderr,
        )
        return EXIT_INTERRUPTED


def parse_assignments(raw_assignments: Sequence[str]) -> dict[str, str]:
    """``["1-3=Spesa", "1-7=Bar e ristoranti"]`` -> ``{"1-3": "Spesa", ...}``.

    Divide sul PRIMO ``=``; virgolette rimaste attorno alla categoria vengono tolte.
    """
    assignments: dict[str, str] = {}
    errors: list[str] = []
    for raw in raw_assignments:
        tx_id, separator, category = raw.partition("=")
        tx_id = tx_id.strip()
        category = _strip_matching_quotes(category.strip())
        if not separator or not tx_id:
            errors.append(f"'{raw}' non e' nel formato ID=CATEGORIA")
            continue
        if tx_id in assignments and assignments[tx_id] != category:
            errors.append(
                f"'{tx_id}' compare piu' volte con categorie diverse "
                f"('{assignments[tx_id]}', '{category}')"
            )
            continue
        assignments[tx_id] = category
    if errors:
        raise AutoImportError(
            "Assegnazioni non valide:\n" + "\n".join(f"- {error}" for error in errors)
        )
    return assignments


def describe_error(exc: BaseException) -> str:
    """Messaggio leggibile dell'eccezione; mantiene gli a capo degli elenchi di errori."""
    text = "\n".join(" ".join(line.split()) for line in str(exc).splitlines() if line.strip())
    if isinstance(exc, gspread.exceptions.SpreadsheetNotFound):
        return (
            f"{text or 'foglio non trovato'}: controlla spreadsheet_id e che il foglio sia "
            "condiviso con il service account"
        )
    if isinstance(exc, gspread.exceptions.WorksheetNotFound):
        return f"tab non trovato nel foglio: {text or type(exc).__name__}"
    if not text and is_sheet_permission_error(exc):
        return SHEET_PERMISSION_HINT
    return text or type(exc).__name__


def _command_check(args: argparse.Namespace) -> int:
    return run_check(args.env_file, args.config)


def _command_plan(args: argparse.Namespace) -> int:
    output = _progress_output(args.json)
    with auto_import_lock("plan"):
        context = load_context(args.env_file, args.config)
        plan = _build_plan(context, args, output)
        plan_path = save_plan(plan, args.out)
    if args.json:
        _print_json({"plan_path": str(plan_path), **plan_summary_dict(plan)})
        return EXIT_OK

    print(summarize_plan(plan))
    print(f"Piano salvato in {plan_path}")
    if plan.files:
        print(format_review_table(review_items(plan)))
    return EXIT_OK


def _command_review(args: argparse.Namespace) -> int:
    plan = load_plan(args.plan)
    print(format_review_table(review_items(plan, include_all=args.all)))
    return EXIT_OK


def _command_set_category(args: argparse.Namespace) -> int:
    assignments = parse_assignments(args.assignments)
    with auto_import_lock("set-category"):
        plan = load_plan(args.plan)
        updated = set_categories(plan, assignments)
        save_plan(updated, args.plan)
    categories = {
        planned.id: planned.transaction.assigned_category
        for _, planned in iter_planned_transactions(updated)
    }
    for tx_id in assignments:
        print(f"{tx_id} -> {categories.get(tx_id) or '(vuota)'}")
    print(f"Aggiornati {len(assignments)} movimenti in {args.plan}")
    return EXIT_OK


def _command_apply(args: argparse.Namespace) -> int:
    with auto_import_lock("apply"):
        plan = load_plan(args.plan)
        context = load_context(args.env_file, args.config, include_history=False)
        report = apply_import_plan(
            plan,
            runtime_config=context.runtime_config,
            target_config=context.target_config,
            drive=context.drive,
            category_catalog=context.category_catalog,
            dry_run=args.dry_run,
            output_func=_progress_output(args.json),
        )
    if args.json:
        _print_json(report.to_dict())
    else:
        print(summarize_report(report))
    return EXIT_FILES_WITH_ERRORS if report.has_errors else EXIT_OK


def _command_run(args: argparse.Namespace) -> int:
    output = _progress_output(args.json)
    with auto_import_lock("run"):
        context = load_context(args.env_file, args.config)
        plan = _build_plan(context, args, output)
        plan_path = save_plan(plan, args.out)
        if not args.json:
            print(summarize_plan(plan))
            print(f"Piano salvato in {plan_path}")
        report = apply_import_plan(
            plan,
            runtime_config=context.runtime_config,
            target_config=context.target_config,
            drive=context.drive,
            category_catalog=context.category_catalog,
            dry_run=args.dry_run,
            output_func=output,
        )
    if args.json:
        _print_json(
            {
                "plan_path": str(plan_path),
                "plan": plan_summary_dict(plan),
                "report": report.to_dict(),
            }
        )
    else:
        print(summarize_report(report))
    return EXIT_FILES_WITH_ERRORS if report.has_errors else EXIT_OK


# ----------------------------------------------------------------------- lock


@contextlib.contextmanager
def auto_import_lock(command: str, path: str | Path | None = None) -> Iterator[Path]:
    """Lock esclusivo tra processi (``os.open`` con ``O_CREAT | O_EXCL``, va anche su
    Windows) per tutta la durata del blocco ``with``.

    Se il lock e' gia' preso solleva ``AutoImportLockedError`` (exit 1), senza toccare
    foglio, Drive o piano. Un lock piu' vecchio di ``LOCK_STALE_AFTER_SECONDS`` (o, su
    Linux/macOS, di un processo che non esiste piu' su questa macchina) e' considerato
    abbandonato e viene sostituito. All'uscita il file viene cancellato solo se e'
    ancora il nostro.
    """
    lock_path = Path(path if path is not None else DEFAULT_LOCK_PATH)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    payload = {
        "command": command,
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "token": token,
    }
    _create_lock_file(lock_path, payload)
    try:
        yield lock_path
    finally:
        if _read_lock(lock_path).get("token") == token:
            with contextlib.suppress(OSError):
                os.remove(lock_path)


def _create_lock_file(lock_path: Path, payload: dict[str, Any]) -> None:
    for _attempt in range(2):
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            holder = _read_lock(lock_path)
            if not _lock_is_stale(lock_path, holder):
                raise AutoImportLockedError(_lock_busy_message(lock_path, holder)) from None
            LOGGER.warning(
                "Replacing stale auto-import lock",
                extra={"lock_path": str(lock_path), "holder": holder},
            )
            with contextlib.suppress(FileNotFoundError):
                os.remove(lock_path)
            continue
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        return
    raise AutoImportLockedError(_lock_busy_message(lock_path, _read_lock(lock_path)))


def _read_lock(lock_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _lock_is_stale(lock_path: Path, holder: dict[str, Any]) -> bool:
    created_at: datetime | None = None
    raw_created = holder.get("created_at")
    if isinstance(raw_created, str):
        with contextlib.suppress(ValueError):
            created_at = datetime.fromisoformat(raw_created)
    if created_at is None or created_at.tzinfo is None:
        # Lock illeggibile (es. processo morto mentre lo scriveva): conta l'eta' del file.
        try:
            created_at = datetime.fromtimestamp(lock_path.stat().st_mtime).astimezone()
        except FileNotFoundError:
            return True  # rilasciato nel frattempo: si riprova a crearlo
        except OSError:
            return False
    age = (datetime.now().astimezone() - created_at).total_seconds()
    if age > LOCK_STALE_AFTER_SECONDS:
        return True
    return _lock_holder_is_gone(holder)


def _lock_holder_is_gone(holder: dict[str, Any]) -> bool:
    """Vero solo se il processo del lock sicuramente non esiste piu' (Linux/macOS)."""
    pid = holder.get("pid")
    if (
        os.name != "posix"  # su Windows os.kill(pid, 0) non e' un controllo innocuo
        or holder.get("host") != socket.gethostname()
        or not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or pid == os.getpid()
    ):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _lock_busy_message(lock_path: Path, holder: dict[str, Any]) -> str:
    details = []
    if holder.get("command"):
        details.append(f"comando '{holder['command']}'")
    if holder.get("pid"):
        details.append(f"PID {holder['pid']}")
    if holder.get("created_at"):
        details.append(f"dal {holder['created_at']}")
    detail = f": {', '.join(details)}" if details else ""
    hours = LOCK_STALE_AFTER_SECONDS // 3600
    return (
        f"un altro import automatico e' in corso (lock {lock_path}{detail}). Riprova quando "
        "ha finito; se sei sicuro che non ci sia nessun import in corso cancella il file "
        f"di lock (dopo {hours} ore viene comunque ignorato)"
    )


def _build_plan(
    context: AutoImportContext,
    args: argparse.Namespace,
    output: Callable[[str], None],
) -> ImportPlan:
    use_llm = not args.no_llm
    if use_llm and not context.runtime_config.gemini_api_key:
        output("GEMINI_API_KEY assente: categorizzazione con Gemini disattivata.")
        use_llm = False
    if not use_llm:
        output(
            "Senza LLM i movimenti non coperti da regole o storico restano "
            "'Da Verificare' e vanno rivisti (review / set-category)."
        )
    # ignore_cleanup_errors: su Windows openpyxl puo' tenere aperto il file scaricato.
    with tempfile.TemporaryDirectory(
        prefix="wheresmymoney-",
        ignore_cleanup_errors=True,
    ) as work_dir:
        try:
            return build_import_plan(
                runtime_config=context.runtime_config,
                target_config=context.target_config,
                auto_config=context.auto_config,
                drive=context.drive,
                category_catalog=context.category_catalog,
                rules=context.rules,
                history_by_tab=context.history_by_tab,
                work_dir=Path(work_dir),
                use_llm=use_llm,
                llm_attempts=args.llm_attempts,
                output_func=output,
            )
        finally:
            gc.collect()  # chiude i workbook openpyxl ancora aperti prima della pulizia


def _add_global_options(parser: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    def default(value: Any) -> Any:
        return argparse.SUPPRESS if suppress_defaults else value

    parser.add_argument(
        "--env-file",
        default=default(None),
        help="file dotenv da caricare (default: .env nella cartella corrente)",
    )
    parser.add_argument(
        "--config",
        default=default(None),
        help=(
            "configurazione dell'import automatico (default: variabile AUTO_IMPORT_CONFIG "
            "oppure config/auto_import.json)"
        ),
    )
    parser.add_argument(
        "--log-level",
        default=default("WARNING"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="livello dei log tecnici su stderr (default: WARNING)",
    )


def _add_out_option(
    parser: argparse.ArgumentParser,
    *,
    default: str = DEFAULT_PLAN_PATH,
) -> None:
    parser.add_argument(
        "--out",
        default=default,
        help=f"dove salvare il piano (default: {default})",
    )


def _add_plan_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--plan",
        default=DEFAULT_PLAN_PATH,
        help=f"piano salvato da 'plan' (default: {DEFAULT_PLAN_PATH})",
    )


def _add_llm_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="non usare Gemini: le categorie non coperte da regole o storico restano da rivedere",
    )
    parser.add_argument(
        "--llm-attempts",
        type=_positive_int,
        default=2,
        help="tentativi massimi verso Gemini in caso di errore (default: 2)",
    )


def _add_dry_run_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="non scrive sul foglio e non sposta file su Drive",
    )


def _add_json_option(parser: argparse.ArgumentParser, help_text: str) -> None:
    parser.add_argument("--json", action="store_true", help=help_text)


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"'{value}' non e' un intero") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("deve essere un intero >= 1")
    return parsed


def _require_service_account(runtime_config: RuntimeConfig) -> Path:
    if runtime_config.google_service_account_json is None:
        raise RuntimeConfigError(
            "Variabile ambiente obbligatoria mancante: GOOGLE_SERVICE_ACCOUNT_JSON (path del "
            "file JSON del service account Google, usato per Sheets e Drive)"
        )
    return runtime_config.google_service_account_json


def _progress_output(json_mode: bool) -> Callable[[str], None]:
    """Con ``--json`` lo stdout contiene solo il JSON: l'avanzamento va su stderr."""
    if json_mode:
        return lambda message: print(message, file=sys.stderr)
    return print


def _print_json(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _format_rule_error(exc: DeterministicRuleError) -> str:
    message = f"Import automatico fallito: {exc}"
    if not exc.available_categories:
        return message
    categories = "\n".join(
        f"- {category}" for category in sorted(exc.available_categories, key=str.casefold)
    )
    return f"{message}\nCategorie disponibili nel foglio:\n{categories}"


def _strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1].strip()
    return value


def _configure_logging(level_name: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level_name),
        format="%(levelname)s %(message)s",
    )
    level = getattr(logging, level_name)
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(max(level, logging.WARNING))


def _tolerate_unencodable_output() -> None:
    """Evita UnicodeEncodeError su console/redirect non UTF-8 (es. Task Scheduler)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(TypeError, ValueError, OSError):
                reconfigure(errors="replace")


if __name__ == "__main__":
    raise SystemExit(main())
