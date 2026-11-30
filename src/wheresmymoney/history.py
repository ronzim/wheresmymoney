"""Storico dei movimenti gia' presenti sul foglio di destinazione.

Nell'import automatico lo storico serve a tre cose:

- riconoscere i movimenti gia' scritti, confrontando data valuta, importo e
  descrizione come multiinsieme (``split_already_present``,
  ``count_overlap_by_tab``);
- assegnare la categoria senza LLM quando lo stesso esercente e' stato
  categorizzato quasi sempre allo stesso modo
  (``HistoryIndex.confident_category``);
- fornire all'LLM e alla review esempi simili gia' categorizzati
  (``HistoryIndex.similar_examples``).

Il confronto tra descrizioni passa dalla "chiave esercente"
(``normalize_merchant_key``): il tipo di operazione (prelievo, POS, SDD,
bonifico) seguito dalla descrizione bancaria senza numeri di carta, date, orari,
importi e parole di servizio, cosi' che due pagamenti allo stesso negozio in
giorni diversi producano la stessa chiave, ma un prelievo e un pagamento POS
nella stessa citta' no.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import gspread

from wheresmymoney.auto_import_config import HistorySettings
from wheresmymoney.llm_categorizer import FALLBACK_CATEGORY, SimilarTransactionExample
from wheresmymoney.models import Transaction
from wheresmymoney.normalization import (
    dedupe_signature,
    parse_sheet_amount,
    parse_sheet_date,
    transaction_dedupe_signature,
)
from wheresmymoney.runtime_config import RuntimeConfig, RuntimeConfigError
from wheresmymoney.sheet_writer import get_header_row, resolve_write_mode
from wheresmymoney.target_config import TargetSheetConfig

LOGGER = logging.getLogger(__name__)

MERCHANT_KEY_MAX_TOKENS = 6
# Somiglianza di Jaccard minima tra chiavi esercente per proporre un esempio:
# 0.34 esclude le coppie che condividono un solo token su tre distinti
# (es. "esselunga bergamo" / "conad bergamo").
MIN_SIMILARITY = 0.34
SAME_TAB_BONUS = 0.1
SAME_SIGN_BONUS = 0.05
# Punteggio base di una chiave identica: supera qualunque Jaccard (max 1.0)
# piu' i bonus, quindi lo stesso esercente viene sempre prima dei simili.
EXACT_KEY_SCORE = 2.0

# Parole di servizio delle descrizioni bancarie, gia' nella forma prodotta dalla
# tokenizzazione (minuscole, senza accenti). I token di un solo carattere
# (es. da "c/less", "s.p.a.", "n.") sono scartati a parte. Non vanno aggiunti
# nomi di esercenti o parole che distinguono una spesa dall'altra: per questo
# "atm" non c'e' (e' anche ATM, i trasporti di Milano). Le parole che indicano
# il tipo di operazione ci sono: il tipo e' gia' il primo token della chiave.
MERCHANT_KEY_STOP_WORDS = frozenset(
    """
    pagamento pagam pag pos carta card contactless less nfc apple google samsung pay
    pagobancomat bancomat prelievo prelievi prelevamento withdrawal
    acquisto acq presso esercente transazione
    visa mastercard maestro vpay circuito
    ore del dei data valuta val op operazione aut autorizzazione
    addebito accredito sdd sepa direct debit diretto diretta mandato core b2b
    creditor scad scadenza imp importo
    bonifico bonifici bonif bon sct giroconto girofondo istantaneo favore
    ordinante beneficiario benef disposizione
    nr num rif cro trn id it eur euro cod codice causale descrizione
    srl spa snc sas
    il lo la le gli un una di da in con su per tra fra
    al allo alla ai agli alle dal dallo dalla dai dagli dalle
    nel nello nella nei negli nelle sul sullo sulla sui sugli sulle
    della dello delle degli
    gennaio febbraio marzo aprile maggio giugno luglio agosto settembre
    ottobre novembre dicembre gen feb apr giu lug ago ott nov dic
    """.split()
)

# Tipo di operazione, primo token della chiave esercente: un prelievo e un
# pagamento POS nella stessa citta' non devono mai avere la stessa chiave. Le
# regole sono provate in ordine sulla descrizione tokenizzata (minuscole, senza
# accenti, punteggiatura -> spazio); vince la prima che trova un match. Ogni
# tipo e' anche una parola di servizio, quindi non puo' comparire tra i token
# dell'esercente.
TRANSACTION_TYPE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "prelievo",
        re.compile(
            r"\b(?:prelievo|prelievi|prelevamento|withdrawal)\b"
            r"|\bprel (?:atm|bancomat|carta|contanti)\b"
        ),
    ),
    ("sdd", re.compile(r"\bsdd\b|\baddebito diretto\b|\bdirect debit\b")),
    ("bonifico", re.compile(r"\b(?:bonifico|bonifici|bonif|sct|giroconto|girofondo)\b")),
    (
        "pos",
        re.compile(
            r"\b(?:pos|pagobancomat|contactless|nfc)\b|\bc less\b"
            r"|\b(?:apple|google|samsung) pay\b"
            r"|\b(?:pagamento|pagam|pag|acquisto|acq)(?: \w+){0,3} (?:carta|bancomat)\b"
        ),
    ),
    # "bancomat" senza un pagamento (gestito sopra) indica un prelievo. "atm" da
    # solo no: e' anche un esercente (ATM, trasporti di Milano).
    ("prelievo", re.compile(r"\bbancomat\b")),
)
TRANSACTION_TYPES = frozenset(transaction_type for transaction_type, _ in TRANSACTION_TYPE_RULES)
# Un token dell'esercente puo' contenere al massimo queste cifre, e almeno una
# lettera (es. "q8", "a2a", "7eleven"): numeri, carte, riferimenti e IBAN no.
MERCHANT_TOKEN_MAX_DIGITS = 2

_HISTORY_COLUMNS = ("Data Valuta", "Importo", "Cat", "Descrizione")
_NON_ALPHANUMERIC = re.compile(r"[\W_]+")
_MASKED_DIGITS = re.compile(r"x{3,}")
# "h&m" -> "hm", "c & a" -> "ca": la "&" tra lettere fa parte del nome.
_LETTER_AMPERSAND = re.compile(r"(?<=[^\W\d_])&(?=[^\W\d_])")
_SPACED_LETTER_AMPERSAND = re.compile(r"\b([^\W\d_]) & ([^\W\d_])\b")
_AGREEMENT_TOLERANCE = 1e-9


@dataclass(frozen=True)
class HistoricalTransaction:
    """Riga dati di un tab banca; ``description`` e' il testo del foglio, ripulito
    solo dagli spazi esterni; ``category`` e' ``""`` se la cella e' vuota."""

    tab: str
    value_date: date | None
    amount: Decimal | None
    description: str
    category: str


@dataclass(frozen=True)
class HistoryMatch:
    """Categoria decisa dallo storico: ``occurrences`` righe categorizzate con la
    stessa chiave esercente (e segno compatibile), di cui la quota ``agreement``
    con ``category``; ``scope`` e' ``"tab"`` se deciso sul solo tab del
    movimento, ``"all"`` se su tutti i tab."""

    category: str
    occurrences: int
    agreement: float
    merchant_key: str
    scope: str


def parse_history_rows(
    tab: str,
    sheet_values: list[list[str]],
    target_config: TargetSheetConfig,
) -> list[HistoricalTransaction]:
    """Legge le righe dati di un tab banca come restituite da ``get_all_values``.

    L'intestazione e' alla riga ``transaction_start_row - 1`` e decide se c'e'
    la colonna "Mese" in testa (colonne configurate spostate di una). Le colonne
    assenti da ``bank_tab_columns`` sono lette come vuote; le righe senza
    descrizione e senza importo sono ignorate. Un'intestazione inattesa solleva
    ``SheetWriterError``, come per la scrittura.
    """
    header = get_header_row(sheet_values, target_config.transaction_start_row - 1)
    write_mode = resolve_write_mode(header, target_config.bank_tab_columns)
    offset = 1 if write_mode == "with_month_formula" else 0
    configured = list(target_config.bank_tab_columns)
    date_index, amount_index, category_index, description_index = (
        offset + configured.index(column) if column in configured else None
        for column in _HISTORY_COLUMNS
    )

    rows: list[HistoricalTransaction] = []
    for row in sheet_values[target_config.transaction_start_row - 1 :]:
        description = _cell_text(row, description_index)
        raw_amount = _cell_text(row, amount_index)
        if not description and not raw_amount:
            continue
        rows.append(
            HistoricalTransaction(
                tab=tab,
                value_date=parse_sheet_date(_cell_text(row, date_index)),
                amount=parse_sheet_amount(raw_amount),
                description=description,
                category=_cell_text(row, category_index),
            )
        )
    return rows


def load_sheet_history(
    runtime_config: RuntimeConfig,
    target_config: TargetSheetConfig,
    *,
    tabs: Iterable[str] | None = None,
    client: object | None = None,
) -> dict[str, list[HistoricalTransaction]]:
    """Legge lo storico dei tab banca (di default tutti gli ``allowed_bank_tabs``).

    Un tab che non esiste nel foglio produce uno storico vuoto e un warning.
    """
    if client is None:
        if runtime_config.google_service_account_json is None:
            raise RuntimeConfigError(
                "GOOGLE_SERVICE_ACCOUNT_JSON e' obbligatorio per leggere lo storico del foglio"
            )
        client = gspread.service_account(
            filename=str(runtime_config.google_service_account_json)
        )

    spreadsheet = client.open_by_key(target_config.spreadsheet_id)
    selected_tabs = target_config.allowed_bank_tabs if tabs is None else tuple(tabs)
    history: dict[str, list[HistoricalTransaction]] = {}
    for tab in selected_tabs:
        try:
            worksheet = spreadsheet.worksheet(tab)
        except gspread.WorksheetNotFound:
            LOGGER.warning(
                "Tab '%s' non trovato nel foglio: storico vuoto",
                tab,
                extra={"tab": tab},
            )
            history[tab] = []
            continue
        history[tab] = parse_history_rows(tab, worksheet.get_all_values(), target_config)
        LOGGER.info(
            "Storico tab '%s': %s righe",
            tab,
            len(history[tab]),
            extra={"tab": tab, "row_count": len(history[tab])},
        )
    return history


def normalize_merchant_key(description: str) -> str:
    """Riduce una descrizione bancaria al tipo di operazione e all'esercente.

    Minuscole e senza accenti; la ``&`` tra lettere e' tolta ("h&m" -> "hm"), il
    resto della punteggiatura separa i token. Il primo token e' il tipo di
    operazione, se riconosciuto (``TRANSACTION_TYPE_RULES``: "prelievo", "pos",
    "sdd", "bonifico"). Seguono i token dell'esercente: sono scartati i numeri e
    i token con piu' di ``MERCHANT_TOKEN_MAX_DIGITS`` cifre (carte, date, orari,
    importi, riferimenti), le carte mascherate ("xxxx"), i token di un carattere
    e le parole di servizio in ``MERCHANT_KEY_STOP_WORDS``; restano al massimo i
    primi ``MERCHANT_KEY_MAX_TOKENS``. ``""`` significa "nessuna chiave"; una
    chiave con il solo tipo (es. ``"prelievo"``) non identifica un esercente.

    Esempio: ``"PAGAMENTO POS 12,50 EUR DEL 03/11/2026 ORE 12:31 CARTA
    ****1234 ESSELUNGA BERGAMO"`` -> ``"pos esselunga bergamo"``.
    """
    if not description:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(description).casefold())
    without_accents = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    joined = _LETTER_AMPERSAND.sub(
        "", _SPACED_LETTER_AMPERSAND.sub(r"\1\2", without_accents)
    )
    raw_tokens = _NON_ALPHANUMERIC.sub(" ", joined).split()

    tokens: list[str] = []
    transaction_type = _transaction_type(" ".join(raw_tokens))
    if transaction_type:
        tokens.append(transaction_type)
    merchant_count = 0
    for token in raw_tokens:
        if not _is_merchant_token(token):
            continue
        tokens.append(token)
        merchant_count += 1
        if merchant_count == MERCHANT_KEY_MAX_TOKENS:
            break
    return " ".join(tokens)


def merchant_tokens(merchant_key: str) -> tuple[str, ...]:
    """Token dell'esercente di una chiave, senza il tipo di operazione iniziale."""
    tokens = merchant_key.split()
    if tokens and tokens[0] in TRANSACTION_TYPES:
        return tuple(tokens[1:])
    return tuple(tokens)


def _transaction_type(tokenized_description: str) -> str:
    for transaction_type, pattern in TRANSACTION_TYPE_RULES:
        if pattern.search(tokenized_description):
            return transaction_type
    return ""


def _is_merchant_token(token: str) -> bool:
    if (
        len(token) < 2
        or token in MERCHANT_KEY_STOP_WORDS
        or _MASKED_DIGITS.fullmatch(token)
    ):
        return False
    digits = sum(character.isdigit() for character in token)
    return digits < len(token) and digits <= MERCHANT_TOKEN_MAX_DIGITS


class HistoryIndex:
    """Indice dello storico categorizzato, per chiave esercente e per token.

    Sono indicizzate solo le righe con una chiave esercente non vuota e una
    categoria: le righe senza categoria sono sempre ignorate, cosi' come quelle
    in ``ignored_categories`` (di default "Da Verificare"), confrontate senza
    distinguere maiuscole. Le chiavi distinte sono indicizzate per token
    dell'esercente (senza il tipo di operazione), cosi' la ricerca di esempi
    simili confronta solo le chiavi che condividono almeno un token con il
    movimento, invece di scorrere tutto lo storico.
    """

    def __init__(
        self,
        history: Iterable[HistoricalTransaction],
        *,
        settings: HistorySettings,
        ignored_categories: Collection[str] = (FALLBACK_CATEGORY, ""),
    ) -> None:
        self._settings = settings
        ignored = {category.strip().casefold() for category in ignored_categories}

        self._key_ids: dict[str, int] = {}
        self._key_sizes: list[int] = []
        self._postings: dict[str, list[int]] = {}
        # Per chiave: righe per (tab, segno, categoria) e la riga piu' recente
        # di ogni gruppo (categoria, tab, segno), l'unica utile come esempio.
        self._counts_by_key: list[Counter[tuple[str, int | None, str]]] = []
        self._latest_by_key: list[
            dict[tuple[str, str, int | None], HistoricalTransaction]
        ] = []
        self._similar_keys_cache: dict[str, tuple[tuple[int, float], ...]] = {}

        for row in history:
            category = row.category.strip()
            if not category or category.casefold() in ignored:
                continue
            key = normalize_merchant_key(row.description)
            if not key:
                continue
            key_id = self._register_key(key)
            sign = _amount_sign(row.amount)
            self._counts_by_key[key_id][(row.tab, sign, category)] += 1
            group = (category, row.tab, sign)
            latest = self._latest_by_key[key_id].get(group)
            # A parita' di data vince la riga successiva nel foglio.
            if latest is None or _recency(row) >= _recency(latest):
                self._latest_by_key[key_id][group] = row

    def confident_category(self, transaction: Transaction) -> HistoryMatch | None:
        """Categoria da assegnare senza LLM, se lo storico e' abbastanza concorde.

        Conta le righe con la stessa chiave esercente e lo stesso segno
        dell'importo (righe senza importo incluse). Prima sullo stesso tab del
        movimento (``scope="tab"``), poi su tutti i tab (``scope="all"``):
        servono almeno ``auto_assign_min_occurrences`` righe e la categoria
        prevalente deve coprirne almeno ``auto_assign_min_agreement``. Con un
        pareggio in testa non c'e' una categoria prevalente. Una chiave senza
        token dell'esercente (es. solo ``"prelievo"`` o ``"pos"``) non decide mai.
        """
        key = normalize_merchant_key(transaction.original_description)
        if not merchant_tokens(key):
            return None
        key_id = self._key_ids.get(key)
        if key_id is None:
            return None

        sign = _amount_sign(transaction.amount)
        same_tab: Counter[str] = Counter()
        all_tabs: Counter[str] = Counter()
        for (tab, row_sign, category), count in self._counts_by_key[key_id].items():
            if row_sign is not None and row_sign != sign:
                continue
            all_tabs[category] += count
            if tab == transaction.source_bank:
                same_tab[category] += count

        return self._decide(same_tab, key, "tab") or self._decide(all_tabs, key, "all")

    def similar_examples(
        self,
        transaction: Transaction,
        limit: int | None = None,
    ) -> tuple[SimilarTransactionExample, ...]:
        """Esempi categorizzati piu' simili al movimento, dal piu' pertinente.

        Punteggio: somiglianza di Jaccard tra i token dell'esercente delle
        chiavi, tipo di operazione escluso (``EXACT_KEY_SCORE`` se la chiave,
        tipo compreso, e' identica), +``SAME_TAB_BONUS`` se
        la riga e' dello stesso tab, +``SAME_SIGN_BONUS`` se l'importo ha lo
        stesso segno. Le chiavi con Jaccard sotto ``MIN_SIMILARITY`` sono
        scartate. Per ogni coppia (chiave, categoria) resta una sola riga: quella
        col punteggio piu' alto e, a parita', la piu' recente. Ordine: punteggio
        decrescente, poi data valuta piu' recente.
        """
        effective_limit = self._settings.max_similar_examples if limit is None else limit
        if effective_limit <= 0:
            return ()
        key = normalize_merchant_key(transaction.original_description)
        if not key:
            return ()

        exact_key_id = self._key_ids.get(key)
        sign = _amount_sign(transaction.amount)
        best: dict[tuple[int, str], tuple[float, int, HistoricalTransaction]] = {}
        for key_id, similarity in self._similar_keys(key):
            base_score = EXACT_KEY_SCORE if key_id == exact_key_id else similarity
            for (category, tab, row_sign), row in self._latest_by_key[key_id].items():
                score = base_score
                if tab == transaction.source_bank:
                    score += SAME_TAB_BONUS
                if row_sign is not None and row_sign == sign:
                    score += SAME_SIGN_BONUS
                candidate = (round(score, 9), _recency(row), row)
                current = best.get((key_id, category))
                if current is None or candidate[:2] > current[:2]:
                    best[(key_id, category)] = candidate

        ranked = sorted(
            best.items(),
            key=lambda item: (
                -item[1][0],
                -item[1][1],
                item[1][2].tab,
                item[1][2].description,
                item[0][1],
            ),
        )
        return tuple(
            _to_similar_example(row, category)
            for (_, category), (_, _, row) in ranked[:effective_limit]
        )

    def category_counts(self, transaction: Transaction) -> Counter[str]:
        """Categorie delle righe con la stessa chiave esercente, su tutti i tab."""
        key = normalize_merchant_key(transaction.original_description)
        key_id = self._key_ids.get(key) if key else None
        counts: Counter[str] = Counter()
        if key_id is None:
            return counts
        for (_, _, category), count in self._counts_by_key[key_id].items():
            counts[category] += count
        return counts

    def _register_key(self, key: str) -> int:
        key_id = self._key_ids.get(key)
        if key_id is not None:
            return key_id
        key_id = len(self._key_sizes)
        self._key_ids[key] = key_id
        tokens = frozenset(merchant_tokens(key))
        self._key_sizes.append(len(tokens))
        for token in tokens:
            self._postings.setdefault(token, []).append(key_id)
        self._counts_by_key.append(Counter())
        self._latest_by_key.append({})
        return key_id

    def _similar_keys(self, key: str) -> tuple[tuple[int, float], ...]:
        """Chiavi indicizzate con Jaccard >= ``MIN_SIMILARITY`` sui token
        dell'esercente (memoizzate). Una chiave senza token dell'esercente trova
        solo se stessa."""
        cached = self._similar_keys_cache.get(key)
        if cached is not None:
            return cached

        tokens = frozenset(merchant_tokens(key))
        if not tokens:
            exact_key_id = self._key_ids.get(key)
            result = ((exact_key_id, 1.0),) if exact_key_id is not None else ()
            self._similar_keys_cache[key] = result
            return result

        shared_counts: Counter[int] = Counter()
        for token in tokens:
            shared_counts.update(self._postings.get(token, ()))

        similar: list[tuple[int, float]] = []
        for key_id, shared in shared_counts.items():
            similarity = shared / (len(tokens) + self._key_sizes[key_id] - shared)
            if similarity >= MIN_SIMILARITY:
                similar.append((key_id, similarity))
        result = tuple(similar)
        self._similar_keys_cache[key] = result
        return result

    def _decide(
        self,
        counts: Counter[str],
        merchant_key: str,
        scope: str,
    ) -> HistoryMatch | None:
        occurrences = sum(counts.values())
        if not counts or occurrences < self._settings.auto_assign_min_occurrences:
            return None
        ranked = counts.most_common(2)
        if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
            return None
        category, top_count = ranked[0]
        agreement = top_count / occurrences
        if agreement + _AGREEMENT_TOLERANCE < self._settings.auto_assign_min_agreement:
            return None
        return HistoryMatch(
            category=category,
            occurrences=occurrences,
            agreement=agreement,
            merchant_key=merchant_key,
            scope=scope,
        )


def count_overlap_by_tab(
    transactions: Sequence[Transaction],
    history_by_tab: Mapping[str, Sequence[HistoricalTransaction]],
) -> dict[str, int]:
    """Per ogni tab, quanti movimenti del file sono gia' presenti (multiinsieme)."""
    signatures = [transaction_dedupe_signature(transaction) for transaction in transactions]
    overlap: dict[str, int] = {}
    for tab, rows in history_by_tab.items():
        remaining = _history_signatures(rows)
        count = 0
        for signature in signatures:
            if remaining[signature] > 0:
                remaining[signature] -= 1
                count += 1
        overlap[tab] = count
    return overlap


def split_already_present(
    transactions: Sequence[Transaction],
    history_rows: Sequence[HistoricalTransaction],
) -> tuple[list[Transaction], list[Transaction]]:
    """Separa i movimenti nuovi da quelli gia' sul foglio, nell'ordine d'ingresso.

    Il confronto e' un multiinsieme: due movimenti identici nel file e uno solo
    nello storico producono un movimento nuovo e uno gia' presente.
    """
    remaining = _history_signatures(history_rows)
    new_transactions: list[Transaction] = []
    already_present: list[Transaction] = []
    for transaction in transactions:
        signature = transaction_dedupe_signature(transaction)
        if remaining[signature] > 0:
            remaining[signature] -= 1
            already_present.append(transaction)
        else:
            new_transactions.append(transaction)
    return new_transactions, already_present


def history_from_transactions(
    transactions: Iterable[Transaction],
    tab: str,
) -> list[HistoricalTransaction]:
    """Righe di storico equivalenti a movimenti appena pianificati per ``tab``."""
    return [
        HistoricalTransaction(
            tab=tab,
            value_date=transaction.value_date,
            amount=transaction.amount,
            description=transaction.original_description.strip(),
            category=transaction.assigned_category or "",
        )
        for transaction in transactions
    ]


def _history_signatures(
    rows: Iterable[HistoricalTransaction],
) -> Counter[tuple[str, str, str]]:
    return Counter(
        dedupe_signature(row.value_date, row.amount, row.description) for row in rows
    )


def _cell_text(row: list[str], index: int | None) -> str:
    if index is None or index >= len(row) or row[index] is None:
        return ""
    return str(row[index]).strip()


def _amount_sign(amount: Decimal | None) -> int | None:
    if amount is None:
        return None
    if amount > 0:
        return 1
    if amount < 0:
        return -1
    return 0


def _recency(row: HistoricalTransaction) -> int:
    return row.value_date.toordinal() if row.value_date is not None else 0


def _to_similar_example(
    row: HistoricalTransaction,
    category: str,
) -> SimilarTransactionExample:
    return SimilarTransactionExample(
        source_bank=row.tab,
        amount=row.amount if row.amount is not None else Decimal("0"),
        currency="EUR",
        original_description=row.description,
        assigned_category=category,
        value_date=(
            row.value_date.strftime("%d/%m/%Y") if row.value_date is not None else None
        ),
    )
