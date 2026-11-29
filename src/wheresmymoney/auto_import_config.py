"""Configurazione dell'import automatico da cartella Google Drive."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from wheresmymoney.target_config import TargetSheetConfig


DEFAULT_AUTO_IMPORT_CONFIG_PATH = "config/auto_import.json"
AUTO_IMPORT_CONFIG_ENV = "AUTO_IMPORT_CONFIG"
KNOWN_PARSERS = (
    "structured_xlsx",
    "split_amount_xlsx",
    "signed_amount_xlsx",
    "html_xls",
)
_PLACEHOLDER_PREFIXES = ("INSERISCI", "YOUR_", "<")


class AutoImportConfigError(ValueError):
    pass


@dataclass(frozen=True)
class BankProfile:
    """Come riconoscere i file di un conto e in quale tab scriverli.

    - ``filename_patterns``: regex case-insensitive cercate nel nome file
    - ``content_markers``: testi (es. IBAN, numero conto, intestatario) cercati
      nel contenuto del file, ignorando maiuscole e spazi
    - ``parsers``: formati ammessi per questo conto (vuoto = qualsiasi)
    """

    tab: str
    filename_patterns: tuple[str, ...] = ()
    content_markers: tuple[str, ...] = ()
    parsers: tuple[str, ...] = ()


@dataclass(frozen=True)
class HistorySettings:
    """Come usare le righe gia' categorizzate del foglio.

    - ``max_similar_examples``: esempi storici simili passati all'LLM / alla review
    - ``auto_assign_min_occurrences`` e ``auto_assign_min_agreement``: se lo stesso
      esercente compare almeno N volte nello storico con la stessa categoria in
      almeno questa quota dei casi, la categoria viene assegnata senza LLM
    """

    max_similar_examples: int = 5
    auto_assign_min_occurrences: int = 3
    auto_assign_min_agreement: float = 0.8


@dataclass(frozen=True)
class AutoImportConfig:
    drive_inbox_folder_id: str
    banks: tuple[BankProfile, ...]
    processed_folder_name: str = "Importati"
    rejected_folder_name: str = "Non_importati"
    history: HistorySettings = field(default_factory=HistorySettings)

    @classmethod
    def from_file(cls, file_path: str | Path) -> "AutoImportConfig":
        path = Path(file_path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise AutoImportConfigError(
                f"File di configurazione import automatico non trovato: {path}. "
                "Copia config/auto_import.example.json in config/auto_import.json e compilalo."
            ) from exc
        except json.JSONDecodeError as exc:
            raise AutoImportConfigError(f"JSON non valido in {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise AutoImportConfigError(f"{path} deve contenere un oggetto JSON")
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict) -> "AutoImportConfig":
        folder_id = _require_string(raw.get("drive_inbox_folder_id"), "drive_inbox_folder_id")
        if folder_id.upper().startswith(_PLACEHOLDER_PREFIXES):
            raise AutoImportConfigError(
                "drive_inbox_folder_id non e' stato compilato: inserisci l'ID della cartella "
                "Drive (la parte finale dell'URL https://drive.google.com/drive/folders/<ID>)"
            )

        raw_banks = raw.get("banks")
        if not isinstance(raw_banks, list) or not raw_banks:
            raise AutoImportConfigError("banks deve essere una lista non vuota")
        banks = tuple(_parse_bank(item, index) for index, item in enumerate(raw_banks))

        raw_history = raw.get("history", {})
        if not isinstance(raw_history, dict):
            raise AutoImportConfigError("history deve essere un oggetto")
        history = HistorySettings(
            max_similar_examples=_require_int(
                raw_history.get("max_similar_examples", HistorySettings.max_similar_examples),
                "history.max_similar_examples",
                minimum=0,
            ),
            auto_assign_min_occurrences=_require_int(
                raw_history.get(
                    "auto_assign_min_occurrences",
                    HistorySettings.auto_assign_min_occurrences,
                ),
                "history.auto_assign_min_occurrences",
                minimum=1,
            ),
            auto_assign_min_agreement=_require_ratio(
                raw_history.get(
                    "auto_assign_min_agreement",
                    HistorySettings.auto_assign_min_agreement,
                ),
                "history.auto_assign_min_agreement",
            ),
        )

        config = cls(
            drive_inbox_folder_id=folder_id,
            banks=banks,
            processed_folder_name=_require_string(
                raw.get("processed_folder_name", "Importati"), "processed_folder_name"
            ),
            rejected_folder_name=_require_string(
                raw.get("rejected_folder_name", "Non_importati"), "rejected_folder_name"
            ),
            history=history,
        )
        config.validate()
        return config

    def validate(self) -> None:
        tabs = [bank.tab for bank in self.banks]
        duplicated = sorted({tab for tab in tabs if tabs.count(tab) > 1})
        if duplicated:
            raise AutoImportConfigError(
                "banks contiene tab duplicati: " + ", ".join(duplicated)
            )
        if self.processed_folder_name.casefold() == self.rejected_folder_name.casefold():
            raise AutoImportConfigError(
                "processed_folder_name e rejected_folder_name devono essere diversi"
            )
        reserved = {
            self.processed_folder_name.casefold(),
            self.rejected_folder_name.casefold(),
        }
        clashing = [tab for tab in tabs if tab.casefold() in reserved]
        if clashing:
            raise AutoImportConfigError(
                "Un tab non puo' chiamarsi come le cartelle di servizio: "
                + ", ".join(clashing)
            )

    def validate_against(self, target_config: TargetSheetConfig) -> None:
        unknown = [
            bank.tab for bank in self.banks if bank.tab not in target_config.allowed_bank_tabs
        ]
        if unknown:
            raise AutoImportConfigError(
                "Tab in config import automatico non presenti in allowed_bank_tabs: "
                + ", ".join(unknown)
            )

    def profile_for_tab(self, tab: str) -> BankProfile | None:
        for bank in self.banks:
            if bank.tab == tab:
                return bank
        return None


def resolve_auto_import_config_path(explicit: str | Path | None = None) -> Path:
    """Path esplicito > variabile ``AUTO_IMPORT_CONFIG`` > ``config/auto_import.json``."""
    if explicit:
        return Path(explicit)
    env_value = os.getenv(AUTO_IMPORT_CONFIG_ENV)
    if env_value and env_value.strip():
        return Path(env_value.strip())
    return Path(DEFAULT_AUTO_IMPORT_CONFIG_PATH)


def _parse_bank(raw: object, index: int) -> BankProfile:
    label = f"banks[{index}]"
    if not isinstance(raw, dict):
        raise AutoImportConfigError(f"{label} deve essere un oggetto")
    tab = _require_string(raw.get("tab"), f"{label}.tab")
    patterns = _string_list(raw.get("filename_patterns", []), f"{label}.filename_patterns")
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise AutoImportConfigError(
                f"{label}.filename_patterns contiene una regex non valida: {pattern!r} ({exc})"
            ) from exc
    markers = _string_list(raw.get("content_markers", []), f"{label}.content_markers")
    parsers = _string_list(raw.get("parsers", []), f"{label}.parsers")
    unknown_parsers = [name for name in parsers if name not in KNOWN_PARSERS]
    if unknown_parsers:
        raise AutoImportConfigError(
            f"{label}.parsers contiene formati sconosciuti: {', '.join(unknown_parsers)}. "
            f"Valori ammessi: {', '.join(KNOWN_PARSERS)}"
        )
    return BankProfile(
        tab=tab,
        filename_patterns=patterns,
        content_markers=markers,
        parsers=parsers,
    )


def _require_string(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AutoImportConfigError(f"{field_name} deve essere una stringa non vuota")
    return value.strip()


def _string_list(value: object, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise AutoImportConfigError(f"{field_name} deve essere una lista di stringhe")
    return tuple(_require_string(item, field_name) for item in value)


def _require_int(value: object, field_name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise AutoImportConfigError(f"{field_name} deve essere un intero >= {minimum}")
    return value


def _require_ratio(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AutoImportConfigError(f"{field_name} deve essere un numero tra 0 e 1")
    ratio = float(value)
    if not 0 < ratio <= 1:
        raise AutoImportConfigError(f"{field_name} deve essere un numero tra 0 (escluso) e 1")
    return ratio
