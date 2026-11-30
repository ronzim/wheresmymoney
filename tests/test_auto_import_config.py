from __future__ import annotations

import json
from pathlib import Path

import pytest

from wheresmymoney.auto_import_config import (
    AUTO_IMPORT_CONFIG_ENV,
    DEFAULT_AUTO_IMPORT_CONFIG_PATH,
    KNOWN_PARSERS,
    AutoImportConfig,
    AutoImportConfigError,
    BankProfile,
    HistorySettings,
    resolve_auto_import_config_path,
)
from wheresmymoney.target_config import TargetSheetConfig


EXAMPLE_CONFIG = Path(__file__).resolve().parents[1] / "config" / "auto_import.example.json"


def _valid_raw() -> dict:
    return {
        "drive_inbox_folder_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz",
        "processed_folder_name": "Importati",
        "rejected_folder_name": "Non_importati",
        "banks": [
            {
                "tab": "Mattia",
                "filename_patterns": ["mattia", r"movimentiConto-\d+"],
                "content_markers": ["IT60 X054 2811"],
                "parsers": ["html_xls", "signed_amount_xlsx"],
            },
            {"tab": "Comune_ca", "filename_patterns": ["_cai_"]},
        ],
        "history": {
            "max_similar_examples": 8,
            "auto_assign_min_occurrences": 2,
            "auto_assign_min_agreement": 0.75,
        },
    }


def _target_config(allowed_bank_tabs: list[str]) -> TargetSheetConfig:
    return TargetSheetConfig.from_dict(
        {
            "spreadsheet_id": "sheet-123",
            "categories_sheet_name": "Categorie",
            "allowed_bank_tabs": allowed_bank_tabs,
            "protected_analysis_tabs": ["Analisi"],
            "transaction_start_row": 2,
            "bank_tab_columns": ["Data Valuta", "Importo", "Divisa", "Cat", "Descrizione"],
        }
    )


def test_from_dict_parses_valid_config() -> None:
    config = AutoImportConfig.from_dict(_valid_raw())

    assert config.drive_inbox_folder_id == "1AbCdEfGhIjKlMnOpQrStUvWxYz"
    assert config.processed_folder_name == "Importati"
    assert config.rejected_folder_name == "Non_importati"
    assert config.banks == (
        BankProfile(
            tab="Mattia",
            filename_patterns=("mattia", r"movimentiConto-\d+"),
            content_markers=("IT60 X054 2811",),
            parsers=("html_xls", "signed_amount_xlsx"),
        ),
        BankProfile(tab="Comune_ca", filename_patterns=("_cai_",)),
    )
    assert config.history == HistorySettings(
        max_similar_examples=8,
        auto_assign_min_occurrences=2,
        auto_assign_min_agreement=0.75,
    )


def test_from_dict_applies_defaults_for_optional_fields() -> None:
    config = AutoImportConfig.from_dict(
        {"drive_inbox_folder_id": "folder-id", "banks": [{"tab": "Lisa"}]}
    )

    assert config.processed_folder_name == "Importati"
    assert config.rejected_folder_name == "Non_importati"
    assert config.banks == (BankProfile(tab="Lisa"),)
    assert config.history == HistorySettings()


def test_from_file_reads_json(tmp_path: Path) -> None:
    path = tmp_path / "auto_import.json"
    path.write_text(json.dumps(_valid_raw()), encoding="utf-8")

    config = AutoImportConfig.from_file(path)

    assert [bank.tab for bank in config.banks] == ["Mattia", "Comune_ca"]


def test_example_config_is_valid_once_folder_id_is_filled() -> None:
    raw = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))

    with pytest.raises(AutoImportConfigError, match="drive_inbox_folder_id non e' stato compilato"):
        AutoImportConfig.from_dict(raw)

    raw["drive_inbox_folder_id"] = "1AbCdEfGhIjKlMnOpQrStUvWxYz"
    config = AutoImportConfig.from_dict(raw)

    assert [bank.tab for bank in config.banks] == ["Mattia", "Lisa", "Comune_bpm", "Comune_ca"]
    assert config.history == HistorySettings()
    config.validate_against(_target_config(["Mattia", "Lisa", "Comune_bpm", "Comune_ca"]))


@pytest.mark.parametrize(
    "folder_id",
    ["INSERISCI_ID_CARTELLA_DRIVE", "inserisci qui", "YOUR_FOLDER_ID", "<folder-id>"],
)
def test_placeholder_folder_id_is_rejected(folder_id: str) -> None:
    raw = _valid_raw()
    raw["drive_inbox_folder_id"] = folder_id

    with pytest.raises(AutoImportConfigError, match="drive_inbox_folder_id"):
        AutoImportConfig.from_dict(raw)


@pytest.mark.parametrize("folder_id", [None, "", "   ", 123])
def test_missing_folder_id_is_rejected(folder_id: object) -> None:
    raw = _valid_raw()
    raw["drive_inbox_folder_id"] = folder_id

    with pytest.raises(AutoImportConfigError, match="drive_inbox_folder_id deve essere"):
        AutoImportConfig.from_dict(raw)


def test_invalid_filename_regex_is_rejected() -> None:
    raw = _valid_raw()
    raw["banks"][1]["filename_patterns"] = ["comune(ca"]

    with pytest.raises(AutoImportConfigError) as error:
        AutoImportConfig.from_dict(raw)

    assert "banks[1].filename_patterns" in str(error.value)
    assert "regex non valida" in str(error.value)


def test_unknown_parser_is_rejected() -> None:
    raw = _valid_raw()
    raw["banks"][0]["parsers"] = ["html_xls", "csv_magico"]

    with pytest.raises(AutoImportConfigError) as error:
        AutoImportConfig.from_dict(raw)

    message = str(error.value)
    assert "csv_magico" in message
    assert all(name in message for name in KNOWN_PARSERS)


def test_duplicated_tabs_are_rejected() -> None:
    raw = _valid_raw()
    raw["banks"].append({"tab": "Mattia", "filename_patterns": ["altro"]})

    with pytest.raises(AutoImportConfigError, match="tab duplicati: Mattia"):
        AutoImportConfig.from_dict(raw)


def test_tab_named_like_service_folder_is_rejected() -> None:
    raw = _valid_raw()
    raw["banks"].append({"tab": "importati"})

    with pytest.raises(AutoImportConfigError, match="cartelle di servizio: importati"):
        AutoImportConfig.from_dict(raw)


def test_processed_and_rejected_folders_must_differ() -> None:
    raw = _valid_raw()
    raw["rejected_folder_name"] = "IMPORTATI"

    with pytest.raises(AutoImportConfigError, match="devono essere diversi"):
        AutoImportConfig.from_dict(raw)


@pytest.mark.parametrize(
    ("banks", "expected"),
    [
        ([], "banks deve essere una lista non vuota"),
        ("Mattia", "banks deve essere una lista non vuota"),
        (["Mattia"], r"banks\[0\] deve essere un oggetto"),
        ([{"tab": ""}], r"banks\[0\].tab"),
        ([{"tab": "Mattia", "filename_patterns": "mattia"}], r"banks\[0\].filename_patterns"),
        ([{"tab": "Mattia", "content_markers": [""]}], r"banks\[0\].content_markers"),
    ],
)
def test_malformed_banks_are_rejected(banks: object, expected: str) -> None:
    raw = _valid_raw()
    raw["banks"] = banks

    with pytest.raises(AutoImportConfigError, match=expected):
        AutoImportConfig.from_dict(raw)


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ([], "history deve essere un oggetto"),
        ({"max_similar_examples": -1}, "history.max_similar_examples"),
        ({"max_similar_examples": True}, "history.max_similar_examples"),
        ({"auto_assign_min_occurrences": 0}, "history.auto_assign_min_occurrences"),
        ({"auto_assign_min_occurrences": 2.5}, "history.auto_assign_min_occurrences"),
        ({"auto_assign_min_agreement": 0}, "history.auto_assign_min_agreement"),
        ({"auto_assign_min_agreement": 1.5}, "history.auto_assign_min_agreement"),
        ({"auto_assign_min_agreement": "0.8"}, "history.auto_assign_min_agreement"),
    ],
)
def test_invalid_history_settings_are_rejected(history: object, expected: str) -> None:
    raw = _valid_raw()
    raw["history"] = history

    with pytest.raises(AutoImportConfigError, match=expected):
        AutoImportConfig.from_dict(raw)


def test_history_allows_zero_examples_and_full_agreement() -> None:
    raw = _valid_raw()
    raw["history"] = {"max_similar_examples": 0, "auto_assign_min_agreement": 1}

    config = AutoImportConfig.from_dict(raw)

    assert config.history.max_similar_examples == 0
    assert config.history.auto_assign_min_agreement == 1.0
    assert config.history.auto_assign_min_occurrences == 3


def test_from_file_missing_file_points_to_example(tmp_path: Path) -> None:
    with pytest.raises(AutoImportConfigError) as error:
        AutoImportConfig.from_file(tmp_path / "auto_import.json")

    assert "config/auto_import.example.json" in str(error.value)


def test_from_file_rejects_invalid_json_and_non_objects(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    listing = tmp_path / "list.json"
    listing.write_text("[]", encoding="utf-8")

    with pytest.raises(AutoImportConfigError, match="JSON non valido"):
        AutoImportConfig.from_file(broken)
    with pytest.raises(AutoImportConfigError, match="oggetto JSON"):
        AutoImportConfig.from_file(listing)


def test_validate_against_rejects_tabs_not_allowed_in_target() -> None:
    config = AutoImportConfig.from_dict(_valid_raw())

    with pytest.raises(AutoImportConfigError, match="non presenti in allowed_bank_tabs: Comune_ca"):
        config.validate_against(_target_config(["Mattia", "Lisa"]))

    config.validate_against(_target_config(["Mattia", "Lisa", "Comune_ca"]))


def test_profile_for_tab() -> None:
    config = AutoImportConfig.from_dict(_valid_raw())

    assert config.profile_for_tab("Comune_ca") == BankProfile(
        tab="Comune_ca", filename_patterns=("_cai_",)
    )
    assert config.profile_for_tab("Sconosciuto") is None


def test_resolve_path_prefers_explicit_then_env_then_default(monkeypatch) -> None:
    monkeypatch.delenv(AUTO_IMPORT_CONFIG_ENV, raising=False)
    assert resolve_auto_import_config_path() == Path(DEFAULT_AUTO_IMPORT_CONFIG_PATH)
    assert DEFAULT_AUTO_IMPORT_CONFIG_PATH == "config/auto_import.json"

    monkeypatch.setenv(AUTO_IMPORT_CONFIG_ENV, "  /etc/wheresmymoney/auto.json  ")
    assert resolve_auto_import_config_path() == Path("/etc/wheresmymoney/auto.json")
    assert resolve_auto_import_config_path(None) == Path("/etc/wheresmymoney/auto.json")

    assert resolve_auto_import_config_path("custom/auto.json") == Path("custom/auto.json")
    assert resolve_auto_import_config_path(Path("altro.json")) == Path("altro.json")


def test_resolve_path_ignores_blank_env(monkeypatch) -> None:
    monkeypatch.setenv(AUTO_IMPORT_CONFIG_ENV, "   ")

    assert resolve_auto_import_config_path() == Path(DEFAULT_AUTO_IMPORT_CONFIG_PATH)
