from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook

from wheresmymoney.auto_import_config import BankProfile
from wheresmymoney.bank_detection import (
    BankDetectionError,
    BankDetectionResult,
    detect_bank_tab,
    extract_statement_text,
)


PROFILES = (
    BankProfile(tab="Mattia", filename_patterns=("mattia",)),
    BankProfile(tab="Lisa", filename_patterns=("lisa",)),
    BankProfile(tab="Comune_bpm", filename_patterns=(r"comune.?bpm",)),
    BankProfile(tab="Comune_ca", filename_patterns=("_cai_", r"comune.?ca")),
)


# --- extract_statement_text -------------------------------------------------


def test_extract_xlsx_text_reads_all_worksheets_and_skips_empty_cells(
    tmp_path: Path,
) -> None:
    workbook = Workbook()
    first = workbook.active
    first.title = "Lista Movimenti"
    first.append(["Intestatario", "LOZZA LISA"])
    first.append(["IBAN", "IT60 X054 2811 1010 0000 0123 456"])
    first.append([None, "", "   ", -12.5])
    second = workbook.create_sheet("Riepilogo")
    second.append(["Saldo finale", 1234])
    path = tmp_path / "statement.xlsx"
    workbook.save(path)

    text = extract_statement_text(path)

    assert text == (
        "Lista Movimenti Intestatario LOZZA LISA IBAN IT60 X054 2811 1010 0000 0123 456 "
        "-12.5 Riepilogo Saldo finale 1234"
    )


def test_extract_xlsx_text_ignores_truncated_dimension_ref(tmp_path: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    for index in range(1, 21):
        worksheet.append([f"riga {index}"])
    worksheet.append(["IBAN IT60X0542811101000000123456"])
    path = tmp_path / "truncated.xlsx"
    workbook.save(path)
    _rewrite_sheet_dimension_ref(path, "A1:A3")

    text = extract_statement_text(path)

    assert "riga 20" in text
    assert text.endswith("IBAN IT60X0542811101000000123456")


def test_extract_xlsx_text_respects_max_cells(tmp_path: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Foglio"
    worksheet.append(["a", "b", "c"])
    worksheet.append(["d", "e"])
    workbook.create_sheet("Altro").append(["f"])
    path = tmp_path / "many.xlsx"
    workbook.save(path)

    assert extract_statement_text(path, max_cells=4) == "Foglio a b c d"
    assert extract_statement_text(path, max_cells=0) == ""


def test_extract_xls_html_text_strips_tags_and_unescapes_entities(tmp_path: Path) -> None:
    path = tmp_path / "movimentiConto.xls"
    path.write_text(
        """<html>
<head><title>Movimenti</title>
<style>td { color: red; }</style>
<script>var iban = "NON CONTARE";</script>
</head>
<body>
  <table><tr><td>Conto&nbsp;n.</td><td>000012345678</td></tr></table>
  <table id="CCMO">
    <tr><th>Data Contabile</th><th>Causale / Descrizione</th></tr>
    <tr><td>01/12/2025</td><td>Caff&egrave;   del
        bar &amp; pasticceria</td></tr>
  </table>
</body></html>""",
        encoding="utf-8",
    )

    text = extract_statement_text(path)

    assert text == (
        "Movimenti Conto n. 000012345678 Data Contabile Causale / Descrizione "
        "01/12/2025 Caffè del bar & pasticceria"
    )
    assert "NON CONTARE" not in text
    assert "color" not in text


def test_extract_xls_html_text_respects_max_cells(tmp_path: Path) -> None:
    path = tmp_path / "movimenti.xls"
    path.write_text(
        "<table>" + "".join(f"<tr><td>cella {i}</td></tr>" for i in range(10)) + "</table>",
        encoding="utf-8",
    )

    assert extract_statement_text(path, max_cells=3) == "cella 0 cella 1 cella 2"


def test_extract_xls_html_text_handles_latin1_encoding(tmp_path: Path) -> None:
    path = tmp_path / "movimenti.xls"
    path.write_bytes("<td>Società Rossi</td>".encode("latin-1"))

    assert extract_statement_text(path) == "Società Rossi"


def test_extract_xls_binary_workbook_returns_empty_text(tmp_path: Path) -> None:
    path = tmp_path / "vecchio.xls"
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)

    assert extract_statement_text(path) == ""


@pytest.mark.parametrize(
    ("file_name", "payload"),
    [
        ("corrotto.xlsx", b"questo non e' uno zip"),
        ("movimenti.csv", b"data;importo\n01/01/2026;-3,00\n"),
        ("estratto.pdf", b"%PDF-1.4"),
    ],
)
def test_extract_statement_text_never_raises_on_unreadable_or_unsupported_files(
    tmp_path: Path,
    file_name: str,
    payload: bytes,
) -> None:
    path = tmp_path / file_name
    path.write_bytes(payload)

    assert extract_statement_text(path) == ""


def test_extract_statement_text_missing_file_returns_empty_text(tmp_path: Path) -> None:
    assert extract_statement_text(tmp_path / "manca.xlsx") == ""
    assert extract_statement_text(tmp_path / "manca.xls") == ""


# --- detect_bank_tab: sottocartella -----------------------------------------


def test_folder_hint_wins_over_every_other_signal() -> None:
    profiles = (
        BankProfile(tab="Mattia", content_markers=("IT60X054",), parsers=("html_xls",)),
        BankProfile(tab="Lisa", parsers=("split_amount_xlsx",)),
    )

    result = detect_bank_tab(
        file_name="movimenti_mattia.xls",
        parser_name="html_xls",
        statement_text="IBAN IT60X054",
        profiles=profiles,
        folder_hint="lisa",
        overlap_counts={"Mattia": 10},
    )

    assert result == BankDetectionResult(tab="Lisa", reason="sottocartella 'lisa'")


def test_folder_hint_tolerates_spaces_and_underscores() -> None:
    result = detect_bank_tab(
        file_name="export.xlsx",
        parser_name="structured_xlsx",
        statement_text="",
        profiles=PROFILES,
        folder_hint=" Comune BPM ",
    )

    assert result.tab == "Comune_bpm"
    assert result.reason == "sottocartella 'Comune BPM'"


def test_unknown_folder_hint_is_ignored_and_mentioned_in_error() -> None:
    result = detect_bank_tab(
        file_name="Lista Movimenti_CAI_20260102.xlsx",
        parser_name="structured_xlsx",
        statement_text="",
        profiles=PROFILES,
        folder_hint="Varie",
    )
    assert result.tab == "Comune_ca"

    with pytest.raises(BankDetectionError) as error:
        detect_bank_tab(
            file_name="export.xlsx",
            parser_name="structured_xlsx",
            statement_text="",
            profiles=PROFILES,
            folder_hint="Varie",
        )
    assert "sottocartella 'Varie' non corrisponde" in str(error.value)


# --- detect_bank_tab: formati -----------------------------------------------


def test_no_profile_accepts_parser_raises() -> None:
    profiles = (
        BankProfile(tab="Mattia", parsers=("html_xls",)),
        BankProfile(tab="Lisa", parsers=("split_amount_xlsx",)),
    )

    with pytest.raises(BankDetectionError, match="Nessun conto configurato accetta il formato"):
        detect_bank_tab(
            file_name="movimenti_mattia.xlsx",
            parser_name="structured_xlsx",
            statement_text="",
            profiles=profiles,
        )


def test_no_profiles_raises() -> None:
    with pytest.raises(BankDetectionError, match="Nessun conto configurato"):
        detect_bank_tab(
            file_name="export.xlsx",
            parser_name="structured_xlsx",
            statement_text="",
            profiles=(),
        )


def test_single_profile_listing_parser_explicitly_is_selected() -> None:
    profiles = (
        BankProfile(tab="Mattia", parsers=("html_xls",)),
        BankProfile(tab="Lisa", parsers=("split_amount_xlsx",)),
    )

    result = detect_bank_tab(
        file_name="movimentiConto-1.xls",
        parser_name="html_xls",
        statement_text="",
        profiles=profiles,
    )

    assert result == BankDetectionResult(
        tab="Mattia", reason="unico conto compatibile con il formato html_xls"
    )


def test_parser_filter_leaving_one_open_profile_selects_it() -> None:
    profiles = (
        BankProfile(tab="Mattia", parsers=("html_xls",)),
        BankProfile(tab="Comune_bpm"),
    )

    result = detect_bank_tab(
        file_name="export.xlsx",
        parser_name="signed_amount_xlsx",
        statement_text="",
        profiles=profiles,
    )

    assert result.tab == "Comune_bpm"
    assert "unico conto compatibile" in result.reason


def test_single_open_profile_without_evidence_is_not_guessed() -> None:
    with pytest.raises(BankDetectionError) as error:
        detect_bank_tab(
            file_name="export.xlsx",
            parser_name="structured_xlsx",
            statement_text="",
            profiles=(BankProfile(tab="Mattia"),),
        )

    assert "conti candidati Mattia" in str(error.value)


# --- detect_bank_tab: marcatori, nome file, sovrapposizione -----------------


def test_content_marker_matches_ignoring_spaces_and_case() -> None:
    profiles = (
        BankProfile(tab="Mattia", content_markers=("it60 x054 2811 1010",)),
        BankProfile(tab="Lisa", content_markers=("IT99Z0000",)),
    )

    result = detect_bank_tab(
        file_name="movimenti.xls",
        parser_name="html_xls",
        statement_text="Conto IBAN: IT60X0542811 1010000000123456",
        profiles=profiles,
    )

    assert result.tab == "Mattia"
    assert "it60 x054 2811 1010" in result.reason


def test_content_markers_are_checked_before_filename_patterns() -> None:
    profiles = (
        BankProfile(tab="Mattia", filename_patterns=("mattia",)),
        BankProfile(tab="Lisa", content_markers=("LOZZA LISA",)),
    )

    result = detect_bank_tab(
        file_name="movimenti_mattia.xlsx",
        parser_name="split_amount_xlsx",
        statement_text="Intestatario: Lozza Lisa",
        profiles=profiles,
    )

    assert result.tab == "Lisa"


def test_content_markers_only_consider_parser_compatible_profiles() -> None:
    profiles = (
        BankProfile(tab="Mattia", content_markers=("RONZONI",), parsers=("html_xls",)),
        BankProfile(tab="Comune_ca", content_markers=("RONZONI",), parsers=("structured_xlsx",)),
    )

    result = detect_bank_tab(
        file_name="Lista Movimenti.xlsx",
        parser_name="structured_xlsx",
        statement_text="LOZZA LISA RONZONI MATTIA",
        profiles=profiles,
    )

    assert result.tab == "Comune_ca"
    assert "contenuto" in result.reason


def test_ambiguous_markers_are_resolved_by_filename() -> None:
    profiles = (
        BankProfile(tab="Comune_bpm", filename_patterns=(r"comune.?bpm",), content_markers=("RONZONI",)),
        BankProfile(tab="Comune_ca", filename_patterns=("_cai_",), content_markers=("RONZONI",)),
        BankProfile(tab="Lisa", filename_patterns=("_cai_",)),
    )

    result = detect_bank_tab(
        file_name="Lista Movimenti_CAI_20260102160759.xlsx",
        parser_name="structured_xlsx",
        statement_text="00760 LOZZA LISA RONZONI MATTIA",
        profiles=profiles,
    )

    assert result.tab == "Comune_ca"
    assert "_cai_" in result.reason
    assert "marcatore nel contenuto: Comune_bpm, Comune_ca" in result.reason


def test_filename_pattern_is_a_case_insensitive_regex_search() -> None:
    result = detect_bank_tab(
        file_name="Estratto COMUNE-BPM novembre.xlsx",
        parser_name="split_amount_xlsx",
        statement_text="",
        profiles=PROFILES,
    )

    assert result == BankDetectionResult(
        tab="Comune_bpm",
        reason=(
            "il nome file 'Estratto COMUNE-BPM novembre.xlsx' corrisponde al "
            "pattern 'comune.?bpm'"
        ),
    )


def test_invalid_filename_regex_raises_detection_error() -> None:
    profiles = (BankProfile(tab="Mattia", filename_patterns=("[mattia",)),)

    with pytest.raises(BankDetectionError, match="regex non valida"):
        detect_bank_tab(
            file_name="mattia.xls",
            parser_name="html_xls",
            statement_text="",
            profiles=profiles,
        )


def test_overlap_with_existing_movements_picks_tab_with_most_matches() -> None:
    result = detect_bank_tab(
        file_name="ListaMovimenti.xlsx",
        parser_name="split_amount_xlsx",
        statement_text="",
        profiles=PROFILES,
        overlap_counts={"Mattia": 0, "Lisa": 12, "Comune_bpm": 3, "Sconosciuto": 50},
    )

    assert result.tab == "Lisa"
    assert "12 movimenti" in result.reason


def test_overlap_tie_raises_listing_remaining_candidates() -> None:
    with pytest.raises(BankDetectionError) as error:
        detect_bank_tab(
            file_name="ListaMovimenti.xlsx",
            parser_name="split_amount_xlsx",
            statement_text="",
            profiles=PROFILES,
            overlap_counts={"Lisa": 4, "Comune_bpm": 4},
        )

    message = str(error.value)
    assert "conti candidati Lisa, Comune_bpm." in message
    assert "content_markers" in message
    assert "filename_patterns" in message
    assert "sottocartella chiamata come il tab" in message


def test_ambiguous_filename_is_resolved_by_overlap() -> None:
    profiles = (
        BankProfile(tab="Comune_bpm", filename_patterns=("comune",)),
        BankProfile(tab="Comune_ca", filename_patterns=("comune",)),
    )

    result = detect_bank_tab(
        file_name="conto_comune.xlsx",
        parser_name="structured_xlsx",
        statement_text="",
        profiles=profiles,
        overlap_counts={"Comune_ca": 2},
    )

    assert result.tab == "Comune_ca"
    assert "nome file: Comune_bpm, Comune_ca" in result.reason


def test_no_evidence_with_many_open_profiles_raises() -> None:
    with pytest.raises(BankDetectionError) as error:
        detect_bank_tab(
            file_name="ListaMovimenti.xlsx",
            parser_name="split_amount_xlsx",
            statement_text="nessun indizio",
            profiles=PROFILES,
            overlap_counts=None,
        )

    assert "conti candidati Mattia, Lisa, Comune_bpm, Comune_ca." in str(error.value)


def test_detection_with_text_extracted_from_real_files(tmp_path: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["Conto corrente", "IT 12 A 03069 11111 000000999999"])
    worksheet.append(["Data Op.", "Data Val.", "Causale", "Descrizione", "Importo", "Div."])
    xlsx_path = tmp_path / "Lista Movimenti.xlsx"
    workbook.save(xlsx_path)
    html_path = tmp_path / "movimentiConto-1.xls"
    html_path.write_text(
        "<html><body><p>IBAN IT34&nbsp;B0558401600000000088888</p>"
        '<table id="CCMO"><tr><td>Data Contabile</td></tr></table></body></html>',
        encoding="utf-8",
    )
    profiles = (
        BankProfile(tab="Mattia", content_markers=("88888",)),
        BankProfile(tab="Comune_ca", content_markers=("000000999999",)),
    )

    xlsx_result = detect_bank_tab(
        file_name=xlsx_path.name,
        parser_name="structured_xlsx",
        statement_text=extract_statement_text(xlsx_path),
        profiles=profiles,
    )
    html_result = detect_bank_tab(
        file_name=html_path.name,
        parser_name="html_xls",
        statement_text=extract_statement_text(html_path),
        profiles=profiles,
    )

    assert xlsx_result.tab == "Comune_ca"
    assert html_result.tab == "Mattia"


def _rewrite_sheet_dimension_ref(workbook_path: Path, ref: str) -> None:
    entries: dict[str, bytes] = {}
    with ZipFile(workbook_path, "r") as archive:
        for member in archive.infolist():
            entries[member.filename] = archive.read(member.filename)

    sheet_xml_path = "xl/worksheets/sheet1.xml"
    root = ET.fromstring(entries[sheet_xml_path])
    namespace = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    dimension = root.find("main:dimension", namespace)
    if dimension is None:
        raise AssertionError("Worksheet dimension tag is missing")
    dimension.set("ref", ref)
    entries[sheet_xml_path] = ET.tostring(root, encoding="utf-8", xml_declaration=True)

    with ZipFile(workbook_path, "w", compression=ZIP_DEFLATED) as archive:
        for member_name, payload in entries.items():
            archive.writestr(member_name, payload)
