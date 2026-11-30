"""Riconoscimento del conto (tab del Google Sheet) a cui appartiene un estratto conto.

L'import automatico riceve file "anonimi" dalla cartella Drive: questo modulo decide
in quale tab scriverli usando, in ordine, la sottocartella in cui l'utente ha messo il
file, i formati ammessi da ciascun conto, i marcatori nel contenuto (es. IBAN), i
pattern sul nome file e la sovrapposizione con i movimenti gia' presenti nel foglio.

Il riconoscimento e' deterministico e non chiede mai nulla: se gli indizi non bastano,
o si contraddicono, solleva ``BankDetectionError`` con un messaggio che spiega come
configurare il conto.
"""

from __future__ import annotations

import codecs
import logging
import math
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from openpyxl import load_workbook

from wheresmymoney.auto_import_config import DEFAULT_AUTO_IMPORT_CONFIG_PATH, BankProfile
from wheresmymoney.normalization import normalize_description


LOGGER = logging.getLogger(__name__)

DEFAULT_MAX_CELLS = 20000

# La sovrapposizione con il foglio decide il tab solo con indizi forti: almeno
# MIN_OVERLAP_ROWS movimenti e almeno MIN_OVERLAP_SHARE dei movimenti del file
# gia' presenti nel tab, e almeno il doppio del secondo tab. Una o due righe
# identiche per coincidenza (es. la stessa imposta di bollo su due conti della
# stessa banca) non bastano.
MIN_OVERLAP_ROWS = 2
MIN_OVERLAP_SHARE = 0.5
OVERLAP_LEAD_FACTOR = 2

_WHITESPACE = re.compile(r"\s+")
_TAB_NAME_SEPARATORS = re.compile(r"[\s_\-.]+")
_OLE2_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_HTML_SKIPPED_TAGS = frozenset({"script", "style"})
_HTML_CELL_TAGS = frozenset({"td", "th"})
# Cella (gia' senza spazi e in minuscolo) che contiene solo un importo con
# decimali, es. "-3456.0", "56,00", "1.234,56€": un marcatore di sole cifre
# (es. finale dell'IBAN) non va cercato negli importi.
_AMOUNT_LIKE_CELL = re.compile(r"[+\-−]?\(?\d[\d.,']*[.,]\d{1,2}\)?-?(?:€|eur)?")


class BankDetectionError(ValueError):
    pass


@dataclass(frozen=True)
class BankDetectionResult:
    tab: str
    reason: str


def extract_statement_cells(path: Path, *, max_cells: int = DEFAULT_MAX_CELLS) -> list[str]:
    """Testi delle singole celle del file, usati per cercare i ``content_markers``.

    - ``.xlsx``: per ogni foglio il titolo (non conta nel limite) e poi il valore
      di ogni cella non vuota, ripulito dagli spazi esterni (al massimo
      ``max_cells`` celle)
    - ``.xls``: gli export delle banche sono tabelle HTML; ogni cella ``td``/``th``
      e' un elemento (testo delle celle annidate escluso), cosi' come ogni blocco
      di testo visibile fuori dalle celle. Entita' decodificate e spazi compattati,
      al massimo ``max_cells`` elementi. Un vero ``.xls`` binario restituisce ``[]``.
    - qualsiasi altro formato, o file illeggibile: ``[]``

    Le celle restano separate: un marcatore va cercato in una singola cella, mai
    nel testo ottenuto unendo celle vicine. Non solleva mai eccezioni: il testo e'
    solo un indizio per il riconoscimento.
    """
    file_path = Path(path)
    if max_cells <= 0:
        return []

    suffix = file_path.suffix.lower()
    try:
        if suffix == ".xlsx":
            return _extract_xlsx_cells(file_path, max_cells=max_cells)
        if suffix == ".xls":
            return _extract_html_cells(file_path.read_bytes(), max_cells=max_cells)
    except Exception as exc:  # il testo e' solo un indizio: mai bloccante
        LOGGER.debug(
            "Statement text extraction failed",
            extra={"file_name": file_path.name, "error": type(exc).__name__},
        )
    return []


def extract_statement_text(path: Path, *, max_cells: int = DEFAULT_MAX_CELLS) -> str:
    """Le celle di ``extract_statement_cells`` unite da uno spazio.

    Mantenuta per compatibilita': per cercare i marcatori usare le celle
    (``detect_bank_tab(statement_cells=...)``), non questo testo.
    """
    return " ".join(extract_statement_cells(path, max_cells=max_cells))


def detect_bank_tab(
    *,
    file_name: str,
    parser_name: str,
    profiles: Sequence[BankProfile],
    statement_text: str = "",
    folder_hint: str | None = None,
    overlap_counts: Mapping[str, int] | None = None,
    statement_cells: Sequence[str] | None = None,
    excluded_texts: Collection[str] = (),
    transaction_count: int | None = None,
) -> BankDetectionResult:
    """Sceglie il tab di destinazione di un estratto conto.

    Algoritmo (deterministico):

    1. ``folder_hint`` (nome della sottocartella dell'inbox che contiene il file)
       uguale a un tab, ignorando maiuscole (e, se non ambiguo, spazi/``_``/``-``/``.``)
       -> quel tab, anche se il suo elenco ``parsers`` non contiene il formato.
       E' l'unica scelta che non viene confrontata con la sovrapposizione.
    2. Candidati = conti il cui ``parsers`` e' vuoto o contiene ``parser_name``.
       Nessun candidato -> ``BankDetectionError``.
    3. Fasi in ordine, ciascuna limitata ai candidati correnti:

       a. marcatori nel contenuto: un conto corrisponde se uno dei suoi
          ``content_markers`` (senza spazi, case-insensitive) compare dentro una
          singola cella di ``statement_cells`` (anch'essa senza spazi), mai nel
          testo di piu' celle unite. Le celle uguali (a meno di spazi e
          maiuscole) a uno degli ``excluded_texts`` sono ignorate: il chiamante
          passa le descrizioni dei movimenti, cosi' un nome o un IBAN nella
          causale di un bonifico non conta. Un marcatore di sole cifre non e'
          cercato nelle celle che contengono solo un importo. Senza
          ``statement_cells`` (vecchi chiamanti) il marcatore e' cercato in
          ``statement_text``;
       b. nome file: un conto corrisponde se uno dei suoi ``filename_patterns``
          trova un match (``re.search``, case-insensitive) nel nome del file;
       c. sovrapposizione: decide solo con indizi forti. Il conto con il
          conteggio ``overlap_counts[tab]`` piu' alto corrisponde se ha almeno
          ``max(MIN_OVERLAP_ROWS, ceil(MIN_OVERLAP_SHARE * transaction_count))``
          movimenti (``MIN_OVERLAP_ROWS`` se ``transaction_count`` e' ``None``) e
          almeno il doppio del secondo candidato; altrimenti la fase non trova
          nulla.

       Per ogni fase: un solo conto -> e' lui; piu' conti -> diventano i nuovi
       candidati e si passa alla fase successiva; nessuno -> candidati invariati.
    4. Dopo le fasi, se resta un solo candidato ed e' stato scelto per esclusione
       (il filtro sui formati ha scartato altri conti) oppure dichiara esplicitamente
       i propri ``parsers`` -> e' lui. Altrimenti ``BankDetectionError`` con i
       candidati rimasti e i suggerimenti per configurare il riconoscimento.
    5. Ogni scelta dei punti 3 e 4 e' confrontata con la sovrapposizione su tutti
       i conti configurati: se un altro tab contiene almeno la soglia del punto
       3c di movimenti del file, e piu' movimenti del tab scelto, gli indizi si
       contraddicono -> ``BankDetectionError`` (il file non viene importato).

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

    if statement_cells is not None:
        marker_cells = _marker_cells(statement_cells, excluded_texts)

        def match_markers(current: Sequence[BankProfile]) -> dict[str, str]:
            return _match_content_markers_in_cells(current, marker_cells)

    else:

        def match_markers(current: Sequence[BankProfile]) -> dict[str, str]:
            return _match_content_markers(current, statement_text)

    stages: tuple[tuple[str, Callable[[Sequence[BankProfile]], dict[str, str]]], ...] = (
        ("marcatore nel contenuto", match_markers),
        (
            "nome file",
            lambda current: _match_filename_patterns(current, file_name),
        ),
        (
            "movimenti gia' presenti nel foglio",
            lambda current: _match_overlap(current, overlap_counts, transaction_count),
        ),
    )

    def checked(result: BankDetectionResult) -> BankDetectionResult:
        _reject_if_overlap_contradicts(
            result,
            file_name=file_name,
            profiles=profiles,
            overlap_counts=overlap_counts,
            transaction_count=transaction_count,
        )
        return result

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
            return checked(BankDetectionResult(tab=tab, reason=reason))
        if len(matches) > 1:
            candidates = [profile for profile in candidates if profile.tab in matches]
            narrowing_notes.append(f"{stage_label}: {', '.join(matches)}")

    if len(candidates) == 1:
        (profile,) = candidates
        if narrowed_by_parser or profile.parsers:
            return checked(
                BankDetectionResult(
                    tab=profile.tab,
                    reason=f"unico conto compatibile con il formato {parser_name}",
                )
            )

    raise BankDetectionError(
        _ambiguous_message(
            file_name=file_name,
            parser_name=parser_name,
            candidates=candidates,
            folder_hint=hint,
            profiles=profiles,
            overlap_counts=overlap_counts,
            transaction_count=transaction_count,
        )
    )


def overlap_threshold(transaction_count: int | None) -> int:
    """Movimenti gia' presenti in un tab necessari perche' la sovrapposizione conti."""
    if transaction_count is None or transaction_count <= 0:
        return MIN_OVERLAP_ROWS
    return max(MIN_OVERLAP_ROWS, math.ceil(MIN_OVERLAP_SHARE * transaction_count))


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


def _marker_cells(
    statement_cells: Sequence[str],
    excluded_texts: Collection[str],
) -> tuple[str, ...]:
    """Celle senza spazi e in minuscolo, escluse quelle uguali a un testo escluso."""
    excluded = {normalize_description(text) for text in excluded_texts}
    excluded.discard("")
    cells: list[str] = []
    for cell in statement_cells:
        if not cell or normalize_description(cell) in excluded:
            continue
        compact_cell = _compact(cell)
        if compact_cell:
            cells.append(compact_cell)
    return tuple(cells)


def _match_content_markers_in_cells(
    candidates: Sequence[BankProfile],
    compact_cells: Sequence[str],
) -> dict[str, str]:
    if not compact_cells:
        return {}

    matches: dict[str, str] = {}
    for profile in candidates:
        for marker in profile.content_markers:
            compact_marker = _compact(marker)
            if compact_marker and _marker_in_cells(compact_marker, compact_cells):
                matches[profile.tab] = f"il contenuto del file contiene '{marker}'"
                break
    return matches


def _marker_in_cells(compact_marker: str, compact_cells: Sequence[str]) -> bool:
    digits_only = compact_marker.isdigit()
    return any(
        compact_marker in cell
        and not (digits_only and _AMOUNT_LIKE_CELL.fullmatch(cell))
        for cell in compact_cells
    )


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
    transaction_count: int | None,
) -> dict[str, str]:
    """Il candidato con indizi forti di sovrapposizione, o nessuno.

    Restituisce al massimo un conto: quello con piu' movimenti gia' presenti,
    se raggiunge ``overlap_threshold`` e ha almeno ``OVERLAP_LEAD_FACTOR`` volte
    i movimenti del secondo candidato. Con indizi deboli o contesi restituisce
    ``{}`` e i candidati restano invariati (di solito -> file rifiutato).
    """
    if not overlap_counts or not candidates:
        return {}

    # A parita' di conteggio vale l'ordine della configurazione (sorted e' stabile).
    ranked = sorted(
        ((max(overlap_counts.get(profile.tab, 0), 0), profile.tab) for profile in candidates),
        key=lambda item: -item[0],
    )
    best, best_tab = ranked[0]
    runner_up = ranked[1][0] if len(ranked) > 1 else 0
    if best < overlap_threshold(transaction_count) or best < OVERLAP_LEAD_FACTOR * runner_up:
        return {}
    return {best_tab: _overlap_evidence(best, best_tab, transaction_count)}


def _overlap_evidence(count: int, tab: str, transaction_count: int | None) -> str:
    out_of = f" su {transaction_count}" if transaction_count else ""
    return f"{count} movimenti{out_of} del file sono gia' presenti nel tab '{tab}'"


def _reject_if_overlap_contradicts(
    result: BankDetectionResult,
    *,
    file_name: str,
    profiles: Sequence[BankProfile],
    overlap_counts: Mapping[str, int] | None,
    transaction_count: int | None,
) -> None:
    """Solleva ``BankDetectionError`` se la sovrapposizione indica un altro tab.

    Contraddizione = un altro conto configurato (anche se escluso dalle fasi
    precedenti) ha almeno ``overlap_threshold`` movimenti del file e piu'
    movimenti del tab scelto. Una o due righe in comune per coincidenza non
    bastano, perche' la soglia e' almeno meta' del file.
    """
    if not overlap_counts:
        return
    threshold = overlap_threshold(transaction_count)
    chosen_count = max(overlap_counts.get(result.tab, 0), 0)
    contradicting = [
        (overlap_counts.get(profile.tab, 0), profile.tab)
        for profile in profiles
        if profile.tab != result.tab
        and overlap_counts.get(profile.tab, 0) >= threshold
        and overlap_counts.get(profile.tab, 0) > chosen_count
    ]
    if not contradicting:
        return
    other_count, other_tab = max(contradicting, key=lambda item: item[0])
    out_of = f" su {transaction_count}" if transaction_count else ""
    raise BankDetectionError(
        f"Indizi contraddittori per il file '{file_name}': sembra del tab "
        f"'{result.tab}' ({result.reason}), ma {other_count} movimenti{out_of} del file "
        f"sono gia' nel tab '{other_tab}' (contro {chosen_count} nel tab "
        f"'{result.tab}'). Il file non viene importato: controlla il tab "
        f"'{other_tab}' e, se il file e' davvero di '{result.tab}', ricaricalo nella "
        f"sottocartella '{result.tab}' dell'inbox (la sottocartella ha la precedenza); "
        f"altrimenti correggi content_markers/filename_patterns in "
        f"{DEFAULT_AUTO_IMPORT_CONFIG_PATH}."
    )


def _ambiguous_message(
    *,
    file_name: str,
    parser_name: str,
    candidates: Sequence[BankProfile],
    folder_hint: str,
    profiles: Sequence[BankProfile],
    overlap_counts: Mapping[str, int] | None,
    transaction_count: int | None,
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
    overlapping = [
        f"{profile.tab} {overlap_counts[profile.tab]}"
        for profile in profiles
        if overlap_counts and overlap_counts.get(profile.tab, 0) > 0
    ]
    if overlapping:
        out_of = f" su {transaction_count}" if transaction_count else ""
        lines.append(
            f"Movimenti del file gia' presenti nel foglio{out_of}: {', '.join(overlapping)}; "
            "non bastano per decidere (servono almeno "
            f"{overlap_threshold(transaction_count)} movimenti in un tab e almeno il "
            "doppio di ogni altro tab)."
        )
    lines.append(
        f"Aggiungi in {DEFAULT_AUTO_IMPORT_CONFIG_PATH} dei content_markers (es. IBAN "
        "completo o numero conto, come compare nell'intestazione del file) o dei "
        "filename_patterns per il conto giusto, oppure metti il file in una "
        f"sottocartella chiamata come il tab (es. '{tabs[0]}')."
    )
    return " ".join(lines)


def _compact(value: str) -> str:
    return _WHITESPACE.sub("", value).casefold()


def _compact_tab_name(value: str) -> str:
    return _TAB_NAME_SEPARATORS.sub("", value).casefold()


def _extract_xlsx_cells(path: Path, *, max_cells: int) -> list[str]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        cells: list[str] = []
        cell_count = 0
        for worksheet in workbook.worksheets:
            # I titoli dei fogli (es. nome del conto) sono indizi utili e non
            # contano nel limite di celle.
            title = str(worksheet.title).strip()
            if title:
                cells.append(title)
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
                    cells.append(text)
                    cell_count += 1
                    if cell_count >= max_cells:
                        return cells
        return cells
    finally:
        workbook.close()


def _extract_html_cells(payload: bytes, *, max_cells: int) -> list[str]:
    if payload.startswith(_OLE2_SIGNATURE):
        return []

    parser = _CellCollector(max_cells=max_cells)
    try:
        parser.feed(_decode_text(payload))
        parser.close()
    except _EnoughText:
        pass
    return parser.cells


def _decode_text(payload: bytes) -> str:
    if payload.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return payload.decode("utf-16", errors="replace")
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        return payload.decode("latin-1")


class _EnoughText(Exception):
    pass


class _CellCollector(HTMLParser):
    """Testo di ogni cella ``td``/``th`` e dei blocchi visibili fuori dalle celle.

    Il testo di una cella e' la concatenazione dei suoi frammenti (come fa il
    parser HTML degli estratti conto), cosi' una cella descrizione coincide con
    la descrizione del movimento. Le celle annidate (tabelle dentro una cella)
    sono elementi separati; le celle non chiuse esplicitamente (HTML permissivo)
    sono chiuse dalla cella o riga successiva o dalla fine della tabella.
    """

    def __init__(self, *, max_cells: int) -> None:
        super().__init__(convert_charrefs=True)
        self.cells: list[str] = []
        self._max_cells = max_cells
        self._skip_depth = 0
        self._table_depth = 0
        # Celle aperte: (profondita' della tabella, frammenti di testo).
        self._open_cells: list[tuple[int, list[str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HTML_SKIPPED_TAGS:
            self._skip_depth += 1
        elif tag == "table":
            self._table_depth += 1
        elif tag == "tr":
            self._close_cells(min_depth=self._table_depth)
        elif tag in _HTML_CELL_TAGS:
            self._close_cells(min_depth=self._table_depth)
            self._open_cells.append((self._table_depth, []))

    def handle_endtag(self, tag: str) -> None:
        if tag in _HTML_SKIPPED_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif tag in _HTML_CELL_TAGS or tag == "tr":
            self._close_cells(min_depth=self._table_depth)
        elif tag == "table":
            self._close_cells(min_depth=self._table_depth)
            if self._table_depth > 0:
                self._table_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._open_cells:
            self._open_cells[-1][1].append(data)
        else:
            self._emit(data)

    def close(self) -> None:
        super().close()
        self._close_cells(min_depth=0)

    def _close_cells(self, *, min_depth: int) -> None:
        while self._open_cells and self._open_cells[-1][0] >= min_depth:
            _, parts = self._open_cells.pop()
            self._emit("".join(parts))

    def _emit(self, text: str) -> None:
        cleaned = _WHITESPACE.sub(" ", text).strip()
        if not cleaned:
            return
        self.cells.append(cleaned)
        if len(self.cells) >= self._max_cells:
            raise _EnoughText
