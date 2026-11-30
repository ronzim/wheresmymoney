from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from openpyxl import Workbook

from wheresmymoney import auto_import, cli_auto_import
from wheresmymoney.auto_import import load_plan, save_plan
from wheresmymoney.auto_import_config import AutoImportConfig, AutoImportConfigError
from wheresmymoney.categories import CategoryCatalog
from wheresmymoney.cli_auto_import import (
    AutoImportContext,
    load_context,
    main,
    parse_assignments,
    run_check,
)
from wheresmymoney.deterministic_rules import DeterministicRule
from wheresmymoney.drive_inbox import (
    XLSX_MIME,
    DriveFile,
    DriveFileState,
    DriveFolderInfo,
    DriveInboxError,
)
from wheresmymoney.history import parse_history_rows
from wheresmymoney.llm_categorizer import LLMCategorization, LLMCategorizationBatch
from wheresmymoney.parsers import STRUCTURED_XLSX_HEADERS
from wheresmymoney.runtime_config import RuntimeConfig, RuntimeConfigError
from wheresmymoney.sheet_writer import SheetWriterError, append_transactions_to_sheet
from wheresmymoney.target_config import TargetSheetConfig

COLUMNS = ["Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"]
LISA_IBAN = "IT60 X054 2811 1010 0000 0123 456"
CATALOG = CategoryCatalog(categories=("Spesa", "Ristoranti", "Stipendio", "Bar e caffe", "Linus"))
TARGET_RAW = {
    "spreadsheet_id": "sheet-id",
    "categories_sheet_name": "Categorie",
    "allowed_bank_tabs": ["Mattia", "Lisa"],
    "protected_analysis_tabs": ["Andamento"],
    "transaction_start_row": 3,
    "bank_tab_columns": COLUMNS,
}
AUTO_RAW = {
    "drive_inbox_folder_id": "inbox-folder-id",
    "banks": [
        {"tab": "Mattia", "filename_patterns": ["mattia"]},
        {"tab": "Lisa", "content_markers": [LISA_IBAN.replace(" ", "")]},
    ],
}


# --- fake ---------------------------------------------------------------------------


class FakeDrive:
    processed_folder_name = "Importati"
    rejected_folder_name = "Non_importati"

    def __init__(
        self, sources: dict[str, tuple[DriveFile, Path]], *, list_error: Exception | None = None
    ):
        self.sources = sources
        self.list_error = list_error
        self.processed: list[str] = []
        self.rejected: list[str] = []
        self.folder_info = DriveFolderInfo(
            id="inbox-folder-id",
            name="Estratti conto",
            can_add_children=True,
            service_account_email="importer@progetto.iam.gserviceaccount.com",
        )
        self.access_error: Exception | None = None

    def check_access(self) -> DriveFolderInfo:
        if self.access_error is not None:
            raise self.access_error
        return self.folder_info

    def list_statement_files(self) -> list[DriveFile]:
        if self.list_error is not None:
            raise self.list_error
        return [drive_file for drive_file, _ in self.sources.values()]

    def download(self, file: DriveFile, destination_dir: Path) -> Path:
        _, source = self.sources[file.id]
        target = Path(destination_dir) / file.id / file.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
        return target

    def get_file_state(self, file: DriveFile) -> DriveFileState:
        return DriveFileState(
            parents=(file.parent_id,),
            modified_time=file.modified_time,
            md5_checksum=file.md5_checksum,
            trashed=False,
        )

    def move_to_processed(self, file: DriveFile) -> None:
        self.processed.append(file.id)

    def move_to_rejected(self, file: DriveFile) -> None:
        self.rejected.append(file.id)


@dataclass
class FakeWorksheet:
    title: str
    values: list[list[str]]
    id: int = 1
    spreadsheet: object | None = None
    updates: list[str] = field(default_factory=list)

    def get_all_values(self) -> list[list[str]]:
        return [list(row) for row in self.values]

    def update(self, range_name: str, values: list[list[str]], **kwargs: object) -> object:
        start_row = int(re.match(r"A(\d+):", range_name).group(1))
        while len(self.values) < start_row - 1 + len(values):
            self.values.append([])
        for offset, row in enumerate(values):
            self.values[start_row - 1 + offset] = list(row)
        self.updates.append(range_name)
        return {"updatedRange": range_name}


class FakeSheet:
    def __init__(self, target: TargetSheetConfig, rows_by_tab: dict[str, list[list[str]]]):
        self.target = target
        self.worksheets = {
            tab: FakeWorksheet(tab, [["Riepilogo"], list(COLUMNS), *rows])
            for tab, rows in rows_by_tab.items()
        }
        self.fail_tabs: set[str] = set()

    def history(self) -> dict:
        return {
            tab: parse_history_rows(tab, worksheet.get_all_values(), self.target)
            for tab, worksheet in self.worksheets.items()
        }

    def append(
        self,
        runtime_config,
        target_config,
        worksheet_title,
        transactions,
        *,
        skip_existing=False,
        expected_existing=None,
    ):
        if worksheet_title in self.fail_tabs:
            raise SheetWriterError("Unexpected worksheet header for writer mapping")
        return append_transactions_to_sheet(
            self.worksheets[worksheet_title],
            transactions,
            target_config,
            skip_existing=skip_existing,
            expected_existing=expected_existing,
        )

    def data_rows(self, tab: str) -> list[list[str]]:
        return self.worksheets[tab].values[2:]


def _write_statement(
    path: Path, rows: list[tuple[str, ...]], *, iban: str = "IT00 X000 0000"
) -> Path:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Movimenti"
    worksheet.append(["Conto corrente", iban])
    worksheet.append(list(STRUCTURED_XLSX_HEADERS))
    for row in rows:
        worksheet.append(list(row))
    workbook.save(path)
    return path


def _statement_row(day: str, description: str, amount: str) -> tuple[str, ...]:
    return (day, day, "POS", description, amount, "EUR")


def _drive_file(file_id: str, name: str, *, folder_hint: str | None = None) -> DriveFile:
    return DriveFile(
        id=file_id,
        name=name,
        mime_type=XLSX_MIME,
        parent_id="inbox-folder-id",
        folder_hint=folder_hint,
        modified_time="2026-11-28T09:00:00.000Z",
    )


def _runtime(gemini_api_key: str | None = None) -> RuntimeConfig:
    return RuntimeConfig(
        google_service_account_json=Path("service-account.json"),
        gemini_api_key=gemini_api_key,
        target_sheet_config_path=Path("config/target_sheet.json"),
    )


@dataclass
class Scenario:
    context: AutoImportContext
    drive: FakeDrive
    sheet: FakeSheet
    load_calls: list[tuple] = field(default_factory=list)


def _scenario(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, gemini_api_key: str | None = None
) -> Scenario:
    target = TargetSheetConfig.from_dict(TARGET_RAW)
    sheet = FakeSheet(
        target,
        {
            "Mattia": [
                ["01/11/2026", "-12,50", "EUR", "Spesa", "PAGAMENTO POS CONAD CURNO"],
                ["05/10/2026", "-30,00", "EUR", "Spesa", "ESSELUNGA BERGAMO"],
                ["12/10/2026", "-41,00", "EUR", "Spesa", "ESSELUNGA BERGAMO"],
                ["19/10/2026", "-25,00", "EUR", "Spesa", "ESSELUNGA BERGAMO"],
            ],
            "Lisa": [],
        },
    )
    sources_dir = tmp_path / "drive"
    sources_dir.mkdir()
    mattia = _write_statement(
        sources_dir / "export.xlsx",
        [
            _statement_row("01/11/2026", "PAGAMENTO POS CONAD CURNO", "-12,50"),
            _statement_row("03/11/2026", "KEBAB DALMINE", "-8,50"),
            _statement_row("04/11/2026", "ESSELUNGA BERGAMO", "-33,00"),
            _statement_row("27/11/2026", "STIPENDIO NOVEMBRE", "2000,00"),
        ],
    )
    lisa = _write_statement(
        sources_dir / "estratto_conto.xlsx",
        [_statement_row("05/11/2026", "PAM CENTRO BERGAMO", "-7,20")],
        iban=LISA_IBAN,
    )
    notes = sources_dir / "note.txt"
    notes.write_text("non e' un estratto conto", encoding="utf-8")
    drive = FakeDrive(
        {
            "f-mattia": (_drive_file("f-mattia", "export.xlsx", folder_hint="Mattia"), mattia),
            "f-lisa": (_drive_file("f-lisa", "estratto_conto.xlsx"), lisa),
            "f-notes": (replace(_drive_file("f-notes", "note.txt"), mime_type="text/plain"), notes),
        }
    )
    context = AutoImportContext(
        runtime_config=_runtime(gemini_api_key),
        target_config=target,
        auto_config=AutoImportConfig.from_dict(AUTO_RAW),
        drive=drive,
        category_catalog=CATALOG,
        rules=(DeterministicRule(contains="STIPENDIO", category="Stipendio"),),
        history_by_tab=sheet.history(),
    )
    scenario = Scenario(context=context, drive=drive, sheet=sheet)

    def fake_load_context(env_file, config_path, *, include_history=True):
        scenario.load_calls.append((env_file, config_path, include_history))
        return context

    monkeypatch.setattr(cli_auto_import, "load_context", fake_load_context)
    monkeypatch.setattr(
        cli_auto_import,
        "apply_import_plan",
        functools.partial(auto_import.apply_import_plan, append_func=sheet.append),
    )
    return scenario


# --- comandi -----------------------------------------------------------------------


def test_cli_plan_review_set_category_apply_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenario = _scenario(tmp_path, monkeypatch)
    plan_path = tmp_path / "piani" / "plan.json"

    assert main(["plan", "--out", str(plan_path)]) == 0
    output = capsys.readouterr().out
    assert "GEMINI_API_KEY assente" in output
    assert "[1/3] Mattia/export.xlsx -> Mattia (sottocartella 'Mattia')" in output
    assert "il contenuto del file contiene" in output
    assert "[3/3] note.txt: non importabile, andra' in 'Non_importati'" in output
    assert f"Piano salvato in {plan_path}" in output
    assert (
        "1-1 | Mattia | 03/11/2026 | -8,50 | KEBAB DALMINE | proposta: Da Verificare (pending, da rivedere)"
        in output
    )
    assert "2-1 | Lisa | 05/11/2026 | -7,20 | PAM CENTRO BERGAMO" in output
    assert scenario.load_calls == [(None, None, True)]

    plan = load_plan(plan_path)
    sources = {
        planned.id: planned.source
        for planned_file in plan.files
        for planned in planned_file.transactions
    }
    assert sources == {"1-1": "pending", "1-2": "history", "1-3": "rule", "2-1": "pending"}
    assert [planned_file.status for planned_file in plan.files] == ["ready", "ready", "rejected"]
    assert plan.files[0].already_present_count == 1

    assert main(["review", "--plan", str(plan_path), "--all"]) == 0
    review_all = capsys.readouterr().out
    assert (
        "1-2 | Mattia | 04/11/2026 | -33,00 | ESSELUNGA BERGAMO | proposta: Spesa (history) | storico: Spesa×3"
        in review_all
    )
    assert "1-3 |" not in review_all

    assert (
        main(["set-category", "--plan", str(plan_path), "1-1=Ristoranti", '2-1="bar e caffe"']) == 0
    )
    set_output = capsys.readouterr().out
    assert "1-1 -> Ristoranti" in set_output
    assert "2-1 -> Bar e caffe" in set_output

    assert main(["review", "--plan", str(plan_path)]) == 0
    assert capsys.readouterr().out.strip() == "Nessun movimento da rivedere."

    assert main(["apply", "--plan", str(plan_path)]) == 0
    apply_output = capsys.readouterr().out
    assert (
        "Mattia/export.xlsx -> Mattia: 3 righe aggiunte, 1 duplicati saltati; file spostato in 'Importati'"
        in apply_output
    )
    assert "note.txt: non importato; file spostato in 'Non_importati'" in apply_output
    assert "Totale: 4 righe aggiunte da 2 file" in apply_output
    assert scenario.load_calls[-1] == (None, None, False)
    assert scenario.drive.processed == ["f-mattia", "f-lisa"]
    assert scenario.drive.rejected == ["f-notes"]
    assert scenario.sheet.data_rows("Mattia")[-3:] == [
        ["03/11/2026", "-8,50", "EUR", "Ristoranti", "KEBAB DALMINE"],
        ["04/11/2026", "-33,00", "EUR", "Spesa", "ESSELUNGA BERGAMO"],
        ["27/11/2026", "2000,00", "EUR", "Stipendio", "STIPENDIO NOVEMBRE"],
    ]
    assert scenario.sheet.data_rows("Lisa") == [
        ["05/11/2026", "-7,20", "EUR", "Bar e caffe", "PAM CENTRO BERGAMO"]
    ]

    # Riapplicare lo stesso piano non duplica nulla: i duplicati sono ricontrollati sul foglio.
    assert main(["apply", "--plan", str(plan_path)]) == 0
    again = capsys.readouterr().out
    assert "Mattia/export.xlsx -> Mattia: 0 righe aggiunte, 4 duplicati saltati" in again
    assert len(scenario.sheet.data_rows("Mattia")) == 7


def test_cli_plan_uses_llm_when_the_key_is_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _scenario(tmp_path, monkeypatch, gemini_api_key="test-key")
    calls: list[tuple[str, ...]] = []

    def categorize(transactions, catalog, runtime, *, similar_examples_provider=None):
        calls.append(tuple(tx.original_description for tx in transactions))
        return LLMCategorizationBatch(
            classified=tuple(
                LLMCategorization(
                    transaction=replace(
                        tx, assigned_category="Ristoranti", cleaned_description="Pranzo"
                    ),
                    classification_source="llm",
                    raw_response="{}",
                )
                for tx in transactions
            )
        )

    monkeypatch.setattr(
        cli_auto_import,
        "build_import_plan",
        functools.partial(auto_import.build_import_plan, categorize_func=categorize),
    )
    plan_path = tmp_path / "plan.json"

    assert main(["plan", "--out", str(plan_path), "--llm-attempts", "1"]) == 0

    output = capsys.readouterr().out
    assert "GEMINI_API_KEY assente" not in output
    assert "Categorizzazione con Gemini di 2 movimenti" in output
    assert calls == [("KEBAB DALMINE", "PAM CENTRO BERGAMO")]
    assert "Nessun movimento da rivedere." in output
    assert load_plan(plan_path).llm_used is True

    assert main(["plan", "--out", str(plan_path), "--no-llm"]) == 0
    assert "Senza LLM" in capsys.readouterr().out
    assert len(calls) == 1


def test_cli_plan_json_keeps_stdout_machine_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _scenario(tmp_path, monkeypatch)
    plan_path = tmp_path / "plan.json"

    assert main(["plan", "--json", "--out", str(plan_path)]) == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["plan_path"] == str(plan_path)
    assert payload["totals"]["files"] == 3
    assert payload["totals"]["needs_review"] == 2
    assert [entry["status"] for entry in payload["files"]] == ["ready", "ready", "rejected"]
    assert "File in attesa nella cartella Drive: 3" in captured.err


def test_cli_apply_returns_2_and_json_report_when_a_file_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenario = _scenario(tmp_path, monkeypatch)
    plan_path = tmp_path / "plan.json"
    assert main(["plan", "--out", str(plan_path)]) == 0
    capsys.readouterr()
    scenario.sheet.fail_tabs.add("Mattia")

    assert main(["apply", "--plan", str(plan_path), "--json"]) == 2

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["has_errors"] is True
    statuses = {outcome["file_name"]: outcome["status"] for outcome in report["outcomes"]}
    assert statuses == {
        "Mattia/export.xlsx": "error",
        "estratto_conto.xlsx": "imported",
        "note.txt": "rejected",
    }
    assert "ERRORE, il file resta nella cartella Drive" in captured.err
    assert "f-mattia" not in scenario.drive.processed
    assert scenario.drive.processed == ["f-lisa"]


def test_cli_run_dry_run_saves_the_plan_and_touches_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenario = _scenario(tmp_path, monkeypatch)
    plan_path = tmp_path / "run-plan.json"
    rows_before = len(scenario.sheet.data_rows("Mattia"))

    assert main(["run", "--dry-run", "--no-llm", "--out", str(plan_path)]) == 0

    output = capsys.readouterr().out
    assert plan_path.exists()
    assert (
        "Mattia/export.xlsx -> Mattia: dry-run, 1 gia' presenti; 3 movimenti da aggiungere"
        in output
    )
    assert "Dry-run: 2 file non scritti e nessun file spostato." in output
    assert scenario.drive.processed == [] and scenario.drive.rejected == []
    assert len(scenario.sheet.data_rows("Mattia")) == rows_before


def test_cli_run_writes_and_reports_in_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenario = _scenario(tmp_path, monkeypatch)
    plan_path = tmp_path / "run-plan.json"

    assert main(["run", "--json", "--out", str(plan_path)]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["plan_path"] == str(plan_path)
    assert payload["plan"]["totals"]["new_transactions"] == 4
    assert payload["report"]["totals"]["appended_rows"] == 4
    assert scenario.drive.rejected == ["f-notes"]
    assert scenario.sheet.data_rows("Lisa")[0][3] == "Da Verificare"


def test_cli_set_category_errors_leave_the_plan_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _scenario(tmp_path, monkeypatch)
    plan_path = tmp_path / "plan.json"
    assert main(["plan", "--out", str(plan_path)]) == 0
    capsys.readouterr()
    before = plan_path.read_text(encoding="utf-8")

    assert main(["set-category", "--plan", str(plan_path), "1-1=Ristoranti", "2-1=Ristorante"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("Import automatico fallito: Nessuna categoria aggiornata:")
    assert "Forse intendevi: Ristoranti" in error
    assert "\n- 2-1: categoria 'Ristorante' non presente nel foglio." in error
    assert plan_path.read_text(encoding="utf-8") == before

    assert main(["set-category", "--plan", str(plan_path), "1-1Ristoranti"]) == 1
    assert "non e' nel formato ID=CATEGORIA" in capsys.readouterr().err

    assert main(["review", "--plan", str(tmp_path / "manca.json")]) == 1
    assert "Piano non trovato" in capsys.readouterr().err


def test_cli_known_errors_exit_1_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def failing_load_context(env_file, config_path, *, include_history=True):
        raise AutoImportConfigError("drive_inbox_folder_id non e' stato compilato")

    monkeypatch.setattr(cli_auto_import, "load_context", failing_load_context)

    assert main(["plan"]) == 1
    assert capsys.readouterr().err == (
        "Import automatico fallito: drive_inbox_folder_id non e' stato compilato\n"
    )


def test_cli_drive_listing_error_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenario = _scenario(tmp_path, monkeypatch)
    scenario.drive.list_error = DriveInboxError(
        "Elenco dei file nella cartella Drive: HTTP 404: File not found"
    )

    assert main(["run", "--out", str(tmp_path / "plan.json")]) == 1
    assert (
        "Import automatico fallito: Elenco dei file nella cartella Drive: HTTP 404"
        in capsys.readouterr().err
    )


def test_cli_global_options_are_accepted_after_the_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenario = _scenario(tmp_path, monkeypatch)

    assert (
        main(
            [
                "--env-file",
                "a.env",
                "plan",
                "--config",
                "auto.json",
                "--out",
                str(tmp_path / "p.json"),
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "plan",
                "--env-file",
                "b.env",
                "--log-level",
                "ERROR",
                "--out",
                str(tmp_path / "p.json"),
            ]
        )
        == 0
    )

    assert scenario.load_calls == [("a.env", "auto.json", True), ("b.env", None, True)]
    capsys.readouterr()


@pytest.mark.parametrize("command", ["check", "plan", "review", "set-category", "apply", "run"])
def test_cli_help_for_every_command(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([command, "--help"])

    assert excinfo.value.code == 0
    assert "usage: wheresmymoney-auto-import" in capsys.readouterr().out


def test_cli_requires_a_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([])

    assert excinfo.value.code == 2
    capsys.readouterr()


def test_parse_assignments() -> None:
    assert parse_assignments(
        ["1-3=Spesa", "1-7=Bar e ristoranti", '2-1="Casa = mutuo"', "2-2="]
    ) == {
        "1-3": "Spesa",
        "1-7": "Bar e ristoranti",
        "2-1": "Casa = mutuo",
        "2-2": "",
    }
    assert parse_assignments(["1-1=Spesa", "1-1=Spesa"]) == {"1-1": "Spesa"}

    with pytest.raises(Exception, match="non e' nel formato ID=CATEGORIA"):
        parse_assignments(["Spesa"])
    with pytest.raises(Exception, match="compare piu' volte"):
        parse_assignments(["1-1=Spesa", "1-1=Casa"])


# --- load_context e check ------------------------------------------------------------


@pytest.fixture
def config_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    service_account = tmp_path / "service-account.json"
    service_account.write_text("{}", encoding="utf-8")
    target = tmp_path / "target_sheet.json"
    target.write_text(json.dumps(TARGET_RAW), encoding="utf-8")
    auto = tmp_path / "auto_import.json"
    auto.write_text(json.dumps(AUTO_RAW), encoding="utf-8")
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", str(service_account))
    monkeypatch.setenv("TARGET_SHEET_CONFIG", str(target))
    monkeypatch.setenv("AUTO_IMPORT_CONFIG", str(auto))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return {"service_account": service_account, "target": target, "auto": auto, "env": env_file}


def test_load_context_builds_every_dependency(config_files: dict[str, Path]) -> None:
    drive_calls: list[tuple] = []
    history_calls: list[str] = []
    drive = FakeDrive({})

    def drive_factory(service_account_json, folder_id, **kwargs):
        drive_calls.append((service_account_json, folder_id, kwargs))
        return drive

    def load_history(runtime_config, target_config):
        history_calls.append(target_config.spreadsheet_id)
        return {"Mattia": []}

    context = load_context(
        config_files["env"],
        None,
        drive_factory=drive_factory,
        load_categories_func=lambda runtime, target: CATALOG,
        load_history_func=load_history,
        load_rules_func=lambda path, catalog: (DeterministicRule(contains="X", category="Spesa"),),
    )

    assert context.drive is drive
    assert drive_calls == [
        (
            config_files["service_account"],
            "inbox-folder-id",
            {"processed_folder_name": "Importati", "rejected_folder_name": "Non_importati"},
        )
    ]
    assert context.runtime_config.gemini_api_key is None
    assert context.target_config.spreadsheet_id == "sheet-id"
    assert [bank.tab for bank in context.auto_config.banks] == ["Mattia", "Lisa"]
    assert context.category_catalog is CATALOG
    assert context.rules == ()  # nessun deterministic_rules_path configurato
    assert context.history_by_tab == {"Mattia": []}
    assert history_calls == ["sheet-id"]

    light = load_context(
        config_files["env"],
        None,
        include_history=False,
        drive_factory=drive_factory,
        load_categories_func=lambda runtime, target: CATALOG,
        load_history_func=load_history,
    )
    assert light.history_by_tab == {} and light.rules == ()
    assert history_calls == ["sheet-id"]


def test_load_context_requires_the_service_account(
    config_files: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_JSON")

    with pytest.raises(RuntimeConfigError, match="GOOGLE_SERVICE_ACCOUNT_JSON"):
        load_context(config_files["env"], None, drive_factory=lambda *a, **k: FakeDrive({}))


def test_load_context_rejects_tabs_missing_from_the_target(
    config_files: dict[str, Path],
    tmp_path: Path,
) -> None:
    other = tmp_path / "other_auto.json"
    other.write_text(
        json.dumps({**AUTO_RAW, "banks": [{"tab": "Sconosciuto"}]}),
        encoding="utf-8",
    )

    with pytest.raises(AutoImportConfigError, match="Sconosciuto"):
        load_context(config_files["env"], other, drive_factory=lambda *a, **k: FakeDrive({}))


def _check(
    config_files: dict[str, Path], drive: FakeDrive, *, config_path=None
) -> tuple[int, list[str]]:
    lines: list[str] = []
    exit_code = run_check(
        config_files["env"],
        config_path,
        drive_factory=lambda *args, **kwargs: drive,
        load_categories_func=lambda runtime, target: CATALOG,
        output_func=lines.append,
    )
    return exit_code, lines


def test_check_reports_ok_lines(config_files: dict[str, Path], tmp_path: Path) -> None:
    statement = tmp_path / "x.xlsx"
    statement.write_bytes(b"")
    drive = FakeDrive(
        {
            "f1": (_drive_file("f1", "export.xlsx", folder_hint="Mattia"), statement),
            "f2": (_drive_file("f2", "lisa.xlsx"), statement),
        }
    )

    exit_code, lines = _check(config_files, drive)

    assert exit_code == 0
    text = "\n".join(lines)
    assert "ERRORE" not in text
    assert (
        "OK         cartella Google Drive 'Estratti conto' accessibile da "
        "importer@progetto.iam.gserviceaccount.com"
    ) in lines
    assert "OK         file in attesa nella cartella Drive: 2" in lines
    assert "           - Mattia/export.xlsx" in lines
    assert "OK         categorie lette dal tab 'Categorie': 5" in lines
    assert any(line.startswith("ATTENZIONE chiave Gemini assente") for line in lines)
    assert lines[-1] == "Verifica completata: tutto pronto per l'import automatico."


def test_check_reports_drive_errors_with_the_hint(config_files: dict[str, Path]) -> None:
    drive = FakeDrive({})
    drive.access_error = DriveInboxError(
        "Cartella Drive inbox-folder-id non accessibile (HTTP 404: File not found). "
        "Condividi la cartella con importer@progetto.iam.gserviceaccount.com come Editor"
    )

    exit_code, lines = _check(config_files, drive)

    assert exit_code == 1
    assert any(
        line.startswith("ERRORE     Google Drive: Cartella Drive inbox-folder-id") for line in lines
    )
    assert lines[-1] == "Verifica fallita: 1 problemi da correggere."


def test_check_flags_read_only_drive_folders(config_files: dict[str, Path]) -> None:
    drive = FakeDrive({})
    drive.folder_info = replace(drive.folder_info, can_add_children=False)

    exit_code, lines = _check(config_files, drive)

    assert exit_code == 1
    assert any("puo' solo leggere la cartella 'Estratti conto'" in line for line in lines)


def test_check_reports_missing_auto_import_config(
    config_files: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "segreto-da-non-stampare")

    exit_code, lines = _check(config_files, FakeDrive({}), config_path=tmp_path / "manca.json")

    assert exit_code == 1
    assert any(
        line.startswith("ERRORE     import automatico") and "non trovato" in line for line in lines
    )
    assert any(
        line.startswith("ATTENZIONE accesso alla cartella Google Drive non verificato")
        for line in lines
    )
    assert "OK         chiave Gemini presente (modello gemini-2.5-flash)" in lines
    assert "segreto-da-non-stampare" not in "\n".join(lines)


def test_check_command_uses_run_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(
        cli_auto_import,
        "run_check",
        lambda env_file, config_path: calls.append((env_file, config_path)) or 1,
    )

    assert main(["check", "--env-file", "x.env"]) == 1
    assert calls == [("x.env", None)]


def test_saved_plan_from_another_spreadsheet_is_refused_by_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _scenario(tmp_path, monkeypatch)
    plan_path = tmp_path / "plan.json"
    assert main(["plan", "--out", str(plan_path)]) == 0
    save_plan(replace(load_plan(plan_path), spreadsheet_id="altro"), plan_path)
    capsys.readouterr()

    assert main(["apply", "--plan", str(plan_path)]) == 1
    assert "creato per il foglio altro" in capsys.readouterr().err


# --- regressioni dalla review ------------------------------------------------------


def test_lock_blocks_a_second_import_while_the_first_is_running(tmp_path: Path) -> None:
    # C3: un import pianificato e la skill non possono scrivere insieme.
    lock_path = tmp_path / "auto-import.lock"
    with cli_auto_import.auto_import_lock("apply", lock_path):
        with pytest.raises(cli_auto_import.AutoImportLockedError, match="in corso"):
            with cli_auto_import.auto_import_lock("run", lock_path):
                pass
    assert not lock_path.exists()
    with cli_auto_import.auto_import_lock("run", lock_path):
        assert lock_path.exists()


def test_run_uses_its_own_plan_path() -> None:
    # C3: 'run' non sovrascrive il piano preparato dalla skill.
    assert auto_import.DEFAULT_RUN_PLAN_PATH != auto_import.DEFAULT_PLAN_PATH


def test_bare_sheet_permission_error_gets_a_sharing_hint() -> None:
    # C18: gspread solleva PermissionError() senza messaggio su HTTP 403.
    message = cli_auto_import.describe_error(PermissionError())
    assert "condividi il foglio" in message
    assert "client_email" in message
