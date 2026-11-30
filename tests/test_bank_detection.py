from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook

from wheresmymoney.auto_import_config import BankProfile
from wheresmymoney.bank_detection import (
    MIN_OVERLAP_ROWS,
    BankDetectionError,
    BankDetectionResult,
    detect_bank_tab,
    extract_statement_cells,
    extract_statement_text,
    overlap_threshold,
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
        transaction_count=20,
    )

    assert result.tab == "Lisa"
    assert "12 movimenti su 20" in result.reason


def test_overlap_tie_raises_listing_candidates_and_overlap_counts() -> None:
    with pytest.raises(BankDetectionError) as error:
        detect_bank_tab(
            file_name="ListaMovimenti.xlsx",
            parser_name="split_amount_xlsx",
            statement_text="",
            profiles=PROFILES,
            overlap_counts={"Lisa": 4, "Comune_bpm": 4},
            transaction_count=6,
        )

    message = str(error.value)
    # Una sovrapposizione contesa non restringe i candidati: non e' un indizio.
    assert "conti candidati Mattia, Lisa, Comune_bpm, Comune_ca." in message
    assert "gia' presenti nel foglio su 6: Lisa 4, Comune_bpm 4" in message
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
        overlap_counts={"Comune_ca": 3},
        transaction_count=4,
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


# --- extract_statement_cells (C10) ------------------------------------------


def test_extract_xlsx_cells_keeps_cells_separate(tmp_path: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Movimenti"
    worksheet.append(["Intestatario", "RONZONI MATTIA"])
    worksheet.append(["01/10/2026", "PAGAMENTO CARTA ****1234", "56,00", None, -12.5])
    path = tmp_path / "statement.xlsx"
    workbook.save(path)

    assert extract_statement_cells(path) == [
        "Movimenti",
        "Intestatario",
        "RONZONI MATTIA",
        "01/10/2026",
        "PAGAMENTO CARTA ****1234",
        "56,00",
        "-12.5",
    ]
    assert extract_statement_cells(path, max_cells=2) == [
        "Movimenti",
        "Intestatario",
        "RONZONI MATTIA",
    ]
    assert extract_statement_cells(path, max_cells=0) == []


def test_extract_html_cells_one_item_per_cell(tmp_path: Path) -> None:
    path = tmp_path / "movimentiConto.xls"
    path.write_text(
        """<html><head><title>Movimenti</title><script>var x = "NO";</script></head>
<body>
  <p>IBAN IT60&nbsp;X054 2811</p>
  <table>
    <tr><td>Intestatario</td><td><b>RONZONI</b> MATTIA</td></tr>
    <tr><td>esterna <table><tr><td>annidata</td></tr></table> fine</td></tr>
    <tr><td>non chiusa<td>seconda</tr>
  </table>
  <table id="CCMO"><tr><td>CARTA ****1234</td><td>56,00</td></tr></table>
</body></html>""",
        encoding="utf-8",
    )

    assert extract_statement_cells(path) == [
        "Movimenti",
        "IBAN IT60 X054 2811",
        "Intestatario",
        "RONZONI MATTIA",
        "annidata",
        "esterna fine",
        "non chiusa",
        "seconda",
        "CARTA ****1234",
        "56,00",
    ]
    assert extract_statement_text(path).startswith("Movimenti IBAN IT60 X054 2811 Intestatario")


def test_extract_statement_cells_never_raises(tmp_path: Path) -> None:
    broken = tmp_path / "corrotto.xlsx"
    broken.write_bytes(b"non e' uno zip")
    binary = tmp_path / "vecchio.xls"
    binary.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)

    assert extract_statement_cells(broken) == []
    assert extract_statement_cells(binary) == []
    assert extract_statement_cells(tmp_path / "manca.xls") == []
    assert extract_statement_cells(tmp_path / "estratto.pdf") == []


# --- marcatori cercati per cella, senza le descrizioni dei movimenti (C10) -----


MARKER_PROFILES = (
    BankProfile(tab="Mattia", filename_patterns=("mattia",), content_markers=("RONZONI MATTIA",)),
    BankProfile(tab="Lisa", filename_patterns=("lisa",), content_markers=("LOZZA LISA",)),
)


def test_counterparty_name_in_transfer_description_does_not_match_marker() -> None:
    transfer = "BONIFICO A FAVORE DI LOZZA LISA causale regalo"
    cells = ["Movimenti", "Data", "Descrizione", "01/10/2026", transfer, "-50,00"]

    result = detect_bank_tab(
        file_name="movimentiContoMattia.xlsx",
        parser_name="structured_xlsx",
        profiles=MARKER_PROFILES,
        statement_cells=cells,
        excluded_texts=["  bonifico a favore di  LOZZA LISA causale regalo "],
    )

    assert result == BankDetectionResult(
        tab="Mattia",
        reason="il nome file 'movimentiContoMattia.xlsx' corrisponde al pattern 'mattia'",
    )
    # Senza escludere le descrizioni la cella del bonifico conterrebbe il marcatore.
    unsafe = detect_bank_tab(
        file_name="movimentiContoMattia.xlsx",
        parser_name="structured_xlsx",
        profiles=MARKER_PROFILES,
        statement_cells=cells,
    )
    assert unsafe.tab == "Lisa"


def test_header_marker_still_matches_when_descriptions_mention_other_holder() -> None:
    transfer = "BONIFICO DA RONZONI MATTIA PER spese"
    cells = ["Intestatario", "LOZZA LISA", transfer, "20,00"]

    result = detect_bank_tab(
        file_name="ListaMovimenti.xlsx",
        parser_name="structured_xlsx",
        profiles=MARKER_PROFILES,
        statement_cells=cells,
        excluded_texts=[transfer],
    )

    assert result == BankDetectionResult(
        tab="Lisa", reason="il contenuto del file contiene 'LOZZA LISA'"
    )


def test_counterparty_iban_in_description_does_not_match_full_iban_marker() -> None:
    profiles = (
        BankProfile(tab="Mattia", content_markers=("IT60 X054 2811 1010 0000 0123 456",)),
        BankProfile(tab="Lisa", content_markers=("IT99 Z000 0000 0000 0000 0000 001",)),
    )
    description = "BONIFICO SEPA A FAVORE DI LISA IBAN IT99Z0000000000000000000001"

    result = detect_bank_tab(
        file_name="export.xlsx",
        parser_name="structured_xlsx",
        profiles=profiles,
        statement_cells=["IBAN", "IT60X0542811101000000123456", description],
        excluded_texts=[description],
    )

    assert result.tab == "Mattia"


def test_digit_marker_is_not_matched_across_adjacent_cells() -> None:
    profiles = (
        BankProfile(tab="Mattia", filename_patterns=("mattia",)),
        BankProfile(tab="Lisa", content_markers=("3456",)),
    )
    cells = ["CARTA ****1234", "56,00"]

    result = detect_bank_tab(
        file_name="movimentiContoMattia.xlsx",
        parser_name="structured_xlsx",
        profiles=profiles,
        statement_cells=cells,
    )

    assert result.tab == "Mattia"
    # Il vecchio testo unito ("...123456,00") produceva il falso positivo.
    legacy = detect_bank_tab(
        file_name="movimentiContoMattia.xlsx",
        parser_name="structured_xlsx",
        profiles=profiles,
        statement_text=" ".join(cells),
    )
    assert legacy.tab == "Lisa"


@pytest.mark.parametrize("amount_cell", ["-3456.0", "3456,78", "1.234.567,00", "123456,00 €"])
def test_digit_marker_is_not_matched_inside_amount_cells(amount_cell: str) -> None:
    profiles = (
        BankProfile(tab="Mattia", filename_patterns=("mattia",)),
        BankProfile(tab="Lisa", content_markers=("3456",)),
    )

    result = detect_bank_tab(
        file_name="movimenti_mattia.xlsx",
        parser_name="structured_xlsx",
        profiles=profiles,
        statement_cells=["Importo", amount_cell],
    )

    assert result.tab == "Mattia"


@pytest.mark.parametrize("cell", ["IT60X0542811101000000123456", "Conto n. 000000123456", "123456"])
def test_digit_marker_matches_account_numbers(cell: str) -> None:
    profiles = (
        BankProfile(tab="Mattia", filename_patterns=("mattia",)),
        BankProfile(tab="Lisa", content_markers=("3456",)),
    )

    result = detect_bank_tab(
        file_name="movimenti_mattia.xlsx",
        parser_name="structured_xlsx",
        profiles=profiles,
        statement_cells=[cell],
    )

    assert result.tab == "Lisa"


def test_marker_detection_with_cells_extracted_from_real_file(tmp_path: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["Intestatario", "RONZONI MATTIA"])
    worksheet.append(["Data Op.", "Data Val.", "Causale", "Descrizione", "Importo", "Div."])
    transfer = "BONIFICO A FAVORE DI LOZZA LISA causale regalo"
    worksheet.append(["01/10/2026", "01/10/2026", "BONIFICO", transfer, -50, "EUR"])
    path = tmp_path / "ListaMovimenti.xlsx"
    workbook.save(path)

    result = detect_bank_tab(
        file_name=path.name,
        parser_name="structured_xlsx",
        profiles=MARKER_PROFILES,
        statement_cells=extract_statement_cells(path),
        excluded_texts=[transfer],
    )

    assert result.tab == "Mattia"
    assert "RONZONI MATTIA" in result.reason


# --- sovrapposizione: solo indizi forti (C1, C12, C14) -----------------------


GENERIC_PROFILES = (
    BankProfile(tab="Mattia", filename_patterns=("mattia",)),
    BankProfile(tab="Lisa", filename_patterns=("lisa",)),
    BankProfile(tab="Comune_bpm", filename_patterns=(r"comune.?bpm",)),
)


def test_overlap_threshold() -> None:
    assert MIN_OVERLAP_ROWS == 2
    assert overlap_threshold(None) == 2
    assert overlap_threshold(0) == 2
    assert overlap_threshold(3) == 2
    assert overlap_threshold(5) == 3
    assert overlap_threshold(30) == 15


@pytest.mark.parametrize(
    ("overlap_counts", "transaction_count"),
    [
        # Un solo canone/bollo identico su 30 movimenti (C1, C12).
        ({"Mattia": 0, "Lisa": 0, "Comune_bpm": 1}, 30),
        # Una riga in comune su 3 (C14).
        ({"Mattia": 1, "Lisa": 0}, 3),
        # Senza numero di movimenti serve comunque piu' di una riga.
        ({"Lisa": 1}, None),
        # Sotto la meta' del file.
        ({"Lisa": 4}, 10),
        # Non abbastanza davanti al secondo.
        ({"Lisa": 8, "Mattia": 5}, 10),
    ],
)
def test_weak_overlap_never_decides_the_tab(
    overlap_counts: dict[str, int],
    transaction_count: int | None,
) -> None:
    with pytest.raises(BankDetectionError) as error:
        detect_bank_tab(
            file_name="ListaMovimenti.xlsx",
            parser_name="structured_xlsx",
            statement_text="",
            profiles=GENERIC_PROFILES,
            overlap_counts=overlap_counts,
            transaction_count=transaction_count,
        )

    message = str(error.value)
    assert "conti candidati Mattia, Lisa, Comune_bpm." in message
    assert "non bastano per decidere" in message


@pytest.mark.parametrize(
    ("overlap_counts", "transaction_count"),
    [
        ({"Lisa": 8}, 10),
        ({"Lisa": 5}, 10),
        ({"Lisa": 8, "Mattia": 4}, 10),
        ({"Lisa": 2}, None),
        ({"Lisa": 2}, 3),
    ],
)
def test_strong_overlap_decides_the_tab(
    overlap_counts: dict[str, int],
    transaction_count: int | None,
) -> None:
    result = detect_bank_tab(
        file_name="ListaMovimenti.xlsx",
        parser_name="structured_xlsx",
        statement_text="",
        profiles=GENERIC_PROFILES,
        overlap_counts=overlap_counts,
        transaction_count=transaction_count,
    )

    assert result.tab == "Lisa"
    assert "gia' presenti nel tab 'Lisa'" in result.reason


# --- ogni scelta e' confrontata con la sovrapposizione (C11) -----------------


def test_filename_match_contradicted_by_overlap_in_another_tab_is_rejected() -> None:
    with pytest.raises(BankDetectionError) as error:
        detect_bank_tab(
            file_name="movimentiContoMattia.xlsx",
            parser_name="structured_xlsx",
            statement_text="",
            profiles=GENERIC_PROFILES,
            overlap_counts={"Comune_bpm": 40, "Mattia": 0},
            transaction_count=45,
        )

    message = str(error.value)
    assert "sembra del tab 'Mattia'" in message
    assert "40 movimenti su 45 del file sono gia' nel tab 'Comune_bpm'" in message
    assert "contro 0 nel tab 'Mattia'" in message
    assert "sottocartella 'Mattia'" in message


def test_marker_match_contradicted_by_overlap_in_another_tab_is_rejected() -> None:
    with pytest.raises(BankDetectionError, match="gia' nel tab 'Lisa'"):
        detect_bank_tab(
            file_name="export.xlsx",
            parser_name="structured_xlsx",
            profiles=MARKER_PROFILES,
            statement_cells=["Intestatario", "RONZONI MATTIA"],
            overlap_counts={"Lisa": 40},
            transaction_count=45,
        )


def test_choice_with_more_overlap_than_others_is_kept() -> None:
    result = detect_bank_tab(
        file_name="export.xlsx",
        parser_name="structured_xlsx",
        profiles=MARKER_PROFILES,
        statement_cells=["Intestatario", "RONZONI MATTIA"],
        overlap_counts={"Mattia": 10, "Lisa": 1},
        transaction_count=12,
    )

    assert result.tab == "Mattia"


def test_choice_survives_a_coincidental_row_in_another_tab() -> None:
    result = detect_bank_tab(
        file_name="movimenti_mattia.xlsx",
        parser_name="structured_xlsx",
        statement_text="",
        profiles=GENERIC_PROFILES,
        overlap_counts={"Comune_bpm": 1, "Mattia": 0},
        transaction_count=30,
    )

    assert result.tab == "Mattia"


def test_overlap_above_threshold_but_more_in_another_tab_is_rejected() -> None:
    # Il tab scelto ha indizi, ma un altro tab ne ha di piu' e oltre la soglia.
    expected = "20 movimenti su 30 del file sono gia' nel tab 'Lisa'"
    with pytest.raises(BankDetectionError, match=expected):
        detect_bank_tab(
            file_name="movimenti_mattia.xlsx",
            parser_name="structured_xlsx",
            statement_text="",
            profiles=GENERIC_PROFILES,
            overlap_counts={"Mattia": 0, "Lisa": 20, "Comune_bpm": 15},
            transaction_count=30,
        )


def test_single_compatible_profile_contradicted_by_overlap_is_rejected() -> None:
    profiles = (
        BankProfile(tab="Mattia", parsers=("html_xls",)),
        BankProfile(tab="Lisa", parsers=("structured_xlsx",)),
    )

    with pytest.raises(BankDetectionError, match="sembra del tab 'Mattia'"):
        detect_bank_tab(
            file_name="movimentiConto-1.xls",
            parser_name="html_xls",
            statement_text="",
            profiles=profiles,
            overlap_counts={"Lisa": 9},
            transaction_count=10,
        )


def test_overlap_decision_is_checked_against_profiles_outside_candidates() -> None:
    profiles = (
        BankProfile(tab="Comune_bpm", filename_patterns=("comune",)),
        BankProfile(tab="Comune_ca", filename_patterns=("comune",)),
        BankProfile(tab="Mattia", filename_patterns=("mattia",)),
    )

    expected = "9 movimenti su 10 del file sono gia' nel tab 'Mattia'"
    with pytest.raises(BankDetectionError, match=expected):
        detect_bank_tab(
            file_name="conto_comune.xlsx",
            parser_name="structured_xlsx",
            statement_text="",
            profiles=profiles,
            overlap_counts={"Comune_ca": 6, "Mattia": 9},
            transaction_count=10,
        )


def test_folder_hint_is_not_checked_against_overlap() -> None:
    result = detect_bank_tab(
        file_name="movimenti.xlsx",
        parser_name="structured_xlsx",
        statement_text="",
        profiles=GENERIC_PROFILES,
        folder_hint="Mattia",
        overlap_counts={"Lisa": 30},
        transaction_count=30,
    )

    assert result == BankDetectionResult(tab="Mattia", reason="sottocartella 'Mattia'")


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
