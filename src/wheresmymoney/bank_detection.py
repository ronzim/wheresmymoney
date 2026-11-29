"""Riconoscimento del conto (tab del Google Sheet) a cui appartiene un estratto conto.

L'import automatico riceve file "anonimi" dalla cartella Drive: questo modulo decide
in quale tab scriverli usando, in ordine, la sottocartella in cui l'utente ha messo il
file, i formati ammessi da ciascun conto, i marcatori nel contenuto (es. IBAN), i
pattern sul nome file e la sovrapposizione con i movimenti gia' presenti nel foglio.

Il riconoscimento e' deterministico e non chiede mai nulla: se gli indizi non bastano
solleva ``BankDetectionError`` con un messaggio che spiega come configurare il conto.
"""

from __future__ import annotations

import codecs
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from openpyxl import load_workbook

from wheresmymoney.auto_import_config import DEFAULT_AUTO_IMPORT_CONFIG_PATH, BankProfile


LOGGER = logging.getLogger(__name__)

DEFAULT_MAX_CELLS = 20000

_WHITESPACE = re.compile(r"\s+")
_TAB_NAME_SEPARATORS = re.compile(r"[\s_\-.]+")
_OLE2_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_HTML_SKIPPED_TAGS = frozenset({"script", "style"})


class BankDetectionError(ValueError):
    pass


@dataclass(frozen=True)
class BankDetectionResult:
    tab: str
    reason: str


def extract_statement_text(path: Path, *, max_cells: int = DEFAULT_MAX_CELLS) -> str:
    """Testo grezzo del file, usato per cercare i ``content_markers`` dei conti.

    - ``.xlsx``: titoli dei fogli e valori di tutte le celle di tutti i fogli,
      separati da spazio (al massimo ``max_cells`` valori non vuoti)
    - ``.xls``: gli export delle banche sono tabelle HTML; i tag vengono rimossi,
      le entita' decodificate e gli spazi compattati (al massimo ``max_cells``
      blocchi di testo). Un vero ``.xls`` binario restituisce ``""``.
    - qualsiasi altro formato, o file illeggibile: ``""``

    Non solleva mai eccezioni: il testo e' solo un indizio per il riconoscimento.
    """
    file_path = Path(path)
    if max_cells <= 0:
        return ""

    suffix = file_path.suffix.lower()
    try:
        if suffix == ".xlsx":
            return _extract_xlsx_text(file_path, max_cells=max_cells)
        if suffix == ".xls":
            return _extract_html_text(file_path.read_bytes(), max_cells=max_cells)
    except Exception as exc:  # il testo e' solo un indizio: mai bloccante
        LOGGER.debug(
            "Statement text extraction failed",
            extra={"file_name": file_path.name, "error": type(exc).__name__},
        )
    return ""


def detect_bank_tab(
    *,
    file_name: str,
    parser_name: str,
    statement_text: str,
    profiles: Sequence[BankProfile],
    folder_hint: str | None = None,
    overlap_counts: Mapping[str, int] | None = None,
) -> BankDetectionResult:
    """Sceglie il tab di destinazione di un estratto conto.

    Algoritmo (deterministico):

    1. ``folder_hint`` (nome della sottocartella dell'inbox che contiene il file)
       uguale a un tab, ignorando maiuscole (e, se non ambiguo, spazi/``_``/``-``/``.``)
       -> quel tab, anche se il suo elenco ``parsers`` non contiene il formato.
    2. Candidati = conti il cui ``parsers`` e' vuoto o contiene ``parser_name``.
       Nessun candidato -> ``BankDetectionError``.
    3. Fasi in ordine, ciascuna limitata ai candidati correnti:

       a. marcatori nel contenuto: un conto corrisponde se uno dei suoi
          ``content_markers`` (senza spazi, case-insensitive) compare nel testo del
          file (anch'esso senza spazi);
       b. nome file: un conto corrisponde se uno dei suoi ``filename_patterns``
          trova un match (``re.search``, case-insensitive) nel nome del file;
       c. sovrapposizione: conti con ``overlap_counts[tab] > 0``; restano solo
          quelli con il conteggio massimo.

       Per ogni fase: un solo conto -> e' lui; piu' conti -> diventano i nuovi
       candidati e si passa alla fase successiva; nessuno -> candidati invariati.
    4. Dopo le fasi, se resta un solo candidato ed e' stato scelto per esclusione
       (il filtro sui formati ha scartato altri conti) oppure dichiara esplicitamente
       i propri ``parsers`` -> e' lui. Altrimenti ``BankDetectionError`` con i
       candidati rimasti e i suggerimenti per configurare il riconoscimento.

    Nota: le fasi 3a-3c restituiscono subito un conto quando ne trovano uno solo,
    quindi al punto 4 un candidato unico puo' derivare solo dal filtro sui formati.
    """
    if not profiles:
        raise BankDetectionError(
            "Nessun conto configurato per l'import automatico: aggiungi almeno un "
            f"elemento in 'banks' in {DEFAULT_AUTO_IMPORT_CONFIG_PATH}"
        )

    hint = (folder_hint or "").strip()
    hint_profile = _profile_for_folder_hint(hint, profiles)
    if hint_profile is not None:
        return BankDetectionResult(tab=hint_profile.tab, reason=f"sottocartella '{hint}'")

    candidates = [
        profile
        for profile in profiles
        if not profile.parsers or parser_name in profile.parsers
    ]
    if not candidates:
        raise BankDetectionError(
            f"Nessun conto configurato accetta il formato '{parser_name}' del file "
            f"'{file_name}'. Aggiungi '{parser_name}' a 'parsers' del conto giusto (o "
            f"lascia 'parsers' vuoto) in {DEFAULT_AUTO_IMPORT_CONFIG_PATH}, oppure metti "
            "il file in una sottocartella chiamata come il tab."
        )
    narrowed_by_parser = len(candidates) < len(profiles)

    stages: tuple[tuple[str, Callable[[Sequence[BankProfile]], dict[str, str]]], ...] = (
        (
            "marcatore nel contenuto",
            lambda current: _match_content_markers(current, statement_text),
        ),
        (
            "nome file",
            lambda current: _match_filename_patterns(current, file_name),
        ),
        (
            "movimenti gia' presenti nel foglio",
            lambda current: _match_overlap(current, overlap_counts),
        ),
    )

    narrowing_notes: list[str] = []
    for stage_label, matcher in stages:
        matches = matcher(candidates)
        if len(matches) == 1:
            ((tab, evidence),) = matches.items()
            reason = evidence
            if narrowing_notes:
                reason += " (dopo aver ristretto i candidati per " + "; ".join(
                    narrowing_notes
                ) + ")"
            return BankDetectionResult(tab=tab, reason=reason)
        if len(matches) > 1:
            candidates = [profile for profile in candidates if profile.tab in matches]
            narrowing_notes.append(f"{stage_label}: {', '.join(matches)}")

    if len(candidates) == 1:
        (profile,) = candidates
        if narrowed_by_parser or profile.parsers:
            return BankDetectionResult(
                tab=profile.tab,
                reason=f"unico conto compatibile con il formato {parser_name}",
            )

    raise BankDetectionError(
        _ambiguous_message(
            file_name=file_name,
            parser_name=parser_name,
            candidates=candidates,
            folder_hint=hint,
        )
    )


def _profile_for_folder_hint(
    hint: str,
    profiles: Sequence[BankProfile],
) -> BankProfile | None:
    if not hint:
        return None

    exact = [profile for profile in profiles if profile.tab == hint]
    if len(exact) == 1:
        return exact[0]

    folded = [profile for profile in profiles if profile.tab.casefold() == hint.casefold()]
    if len(folded) == 1:
        return folded[0]
    if folded:
        return None

    compact_hint = _compact_tab_name(hint)
    loose = [profile for profile in profiles if _compact_tab_name(profile.tab) == compact_hint]
    if len(loose) == 1:
        return loose[0]
    return None


def _match_content_markers(
    candidates: Sequence[BankProfile],
    statement_text: str,
) -> dict[str, str]:
    compact_text = _compact(statement_text)
    if not compact_text:
        return {}

    matches: dict[str, str] = {}
    for profile in candidates:
        for marker in profile.content_markers:
            compact_marker = _compact(marker)
            if compact_marker and compact_marker in compact_text:
                matches[profile.tab] = f"il contenuto del file contiene '{marker}'"
                break
    return matches


def _match_filename_patterns(
    candidates: Sequence[BankProfile],
    file_name: str,
) -> dict[str, str]:
    matches: dict[str, str] = {}
    for profile in candidates:
        for pattern in profile.filename_patterns:
            try:
                found = re.search(pattern, file_name, re.IGNORECASE)
            except re.error as exc:
                raise BankDetectionError(
                    f"filename_patterns del conto '{profile.tab}' contiene una regex "
                    f"non valida: {pattern!r} ({exc})"
                ) from exc
            if found:
                matches[profile.tab] = (
                    f"il nome file '{file_name}' corrisponde al pattern '{pattern}'"
                )
                break
    return matches


def _match_overlap(
    candidates: Sequence[BankProfile],
    overlap_counts: Mapping[str, int] | None,
) -> dict[str, str]:
    if not overlap_counts:
        return {}

    counts = {
        profile.tab: overlap_counts.get(profile.tab, 0)
        for profile in candidates
        if overlap_counts.get(profile.tab, 0) > 0
    }
    if not counts:
        return {}

    best = max(counts.values())
    return {
        tab: f"{count} movimenti del file sono gia' presenti nel tab '{tab}'"
        for tab, count in counts.items()
        if count == best
    }


def _ambiguous_message(
    *,
    file_name: str,
    parser_name: str,
    candidates: Sequence[BankProfile],
    folder_hint: str,
) -> str:
    tabs = [profile.tab for profile in candidates]
    lines = [
        f"Impossibile riconoscere il conto del file '{file_name}' (formato "
        f"{parser_name}): conti candidati {', '.join(tabs)}."
    ]
    if folder_hint:
        lines.append(
            f"La sottocartella '{folder_hint}' non corrisponde a nessun tab configurato."
        )
    lines.append(
        f"Aggiungi in {DEFAULT_AUTO_IMPORT_CONFIG_PATH} dei content_markers (es. ultime "
        "cifre dell'IBAN o numero conto) o dei filename_patterns per il conto giusto, "
        f"oppure metti il file in una sottocartella chiamata come il tab (es. '{tabs[0]}')."
    )
    return " ".join(lines)


def _compact(value: str) -> str:
    return _WHITESPACE.sub("", value).casefold()


def _compact_tab_name(value: str) -> str:
    return _TAB_NAME_SEPARATORS.sub("", value).casefold()


def _extract_xlsx_text(path: Path, *, max_cells: int) -> str:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        chunks: list[str] = []
        cell_count = 0
        for worksheet in workbook.worksheets:
            # I titoli dei fogli (es. nome del conto) sono indizi utili e non
            # contano nel limite di celle.
            title = str(worksheet.title).strip()
            if title:
                chunks.append(title)
            # Alcune banche esportano xlsx con una dimensione del foglio troncata:
            # in read-only openpyxl leggerebbe solo le prime righe.
            reset_dimensions = getattr(worksheet, "reset_dimensions", None)
            if reset_dimensions is not None:
                reset_dimensions()
            for row in worksheet.iter_rows(values_only=True):
                for value in row:
                    if value is None:
                        continue
                    text = str(value).strip()
                    if not text:
                        continue
                    chunks.append(text)
                    cell_count += 1
                    if cell_count >= max_cells:
                        return " ".join(chunks)
        return " ".join(chunks)
    finally:
        workbook.close()


def _extract_html_text(payload: bytes, *, max_cells: int) -> str:
    if payload.startswith(_OLE2_SIGNATURE):
        return ""

    parser = _TextCollector(max_chunks=max_cells)
    try:
        parser.feed(_decode_text(payload))
        parser.close()
    except _EnoughText:
        pass
    return " ".join(parser.chunks)


def _decode_text(payload: bytes) -> str:
    if payload.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return payload.decode("utf-16", errors="replace")
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        return payload.decode("latin-1")


class _EnoughText(Exception):
    pass


class _TextCollector(HTMLParser):
    def __init__(self, *, max_chunks: int) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self._max_chunks = max_chunks
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HTML_SKIPPED_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in _HTML_SKIPPED_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        text = _WHITESPACE.sub(" ", data).strip()
        if not text:
            return
        self.chunks.append(text)
        if len(self.chunks) >= self._max_chunks:
            raise _EnoughText
