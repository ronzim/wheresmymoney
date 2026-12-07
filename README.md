# Wheresmymoney

Tool CLI per importare estratti conto bancari, categorizzarli con regole + LLM, farli rivedere manualmente e appenderli in modo append-only su Google Sheets.

## Import automatico da Google Drive (skill)

Il modo piu' semplice di usare il tool: carichi gli export delle banche in una cartella Google Drive e chiedi a Claude Code di importarli. Nessuna domanda e nessuna review da terminale.

### Come funziona

1. carica i file cosi' come scaricati dalla banca (`.xlsx`, `.xls` o anche un Google Sheet) nella cartella Drive di inbox
2. apri Claude Code nella cartella del progetto e chiedi: **"importa gli estratti conto"**
3. la skill `importa-estratti-conto` (`.claude/skills/importa-estratti-conto/SKILL.md`) in autonomia:
   - verifica configurazione e accessi (`check`)
   - costruisce un piano senza scrivere nulla (`plan`): scarica i file, riconosce il conto di ogni file, scarta i movimenti gia' presenti nel foglio e propone le categorie
   - rivede le categorie incerte come farebbe il contabile di famiglia, partendo dalle scelte gia' fatte nel foglio (`review` + `set-category`)
   - appende le righe nuove e sposta i file su Drive (`apply`)
   - riporta per ogni file righe aggiunte, duplicati saltati, movimenti rimasti `Da Verificare` e regole deterministiche suggerite (che non applica da sola)

### Setup una tantum

1. copia la configurazione di esempio (il file reale e' escluso da git):

   ```bash
   cp config/auto_import.example.json config/auto_import.json
   # PowerShell: Copy-Item config/auto_import.example.json config/auto_import.json
   ```

2. crea su Drive la cartella di inbox e copia il suo ID (la parte finale dell'URL `https://drive.google.com/drive/folders/<ID>`) in `drive_inbox_folder_id`
3. condividi la cartella come **Editor** con l'e-mail del Service Account, cioe' il campo `client_email` del file JSON indicato da `GOOGLE_SERVICE_ACCOUNT_JSON` (lo stesso account che scrive sul foglio). Se la cartella e' in un **Drive condiviso** serve il ruolo **Gestore contenuti** (Content manager): con Collaboratore il Service Account non puo' spostare i file
   - crea a mano dentro l'inbox le sottocartelle `Importati` e `Non_importati`: i Service Account recenti non possono possedere file su Drive e quindi potrebbero non riuscire a crearle da soli (`check` prova a crearle e, se non ci riesce, te lo dice)
4. abilita la **Google Drive API** nel progetto Google Cloud del Service Account (Console Google Cloud -> API e servizi -> Libreria -> Google Drive API -> Abilita)
5. in `banks` verifica che ogni `tab` sia presente in `allowed_bank_tabs` della configurazione del foglio e adatta i criteri di riconoscimento (vedi sotto)
6. controlla che sia tutto a posto:

   ```bash
   uv run wheresmymoney-auto-import check
   ```

Opzionale: imposta `AUTO_IMPORT_CONFIG` nel `.env` per usare un altro file di configurazione (default `config/auto_import.json`). `GEMINI_API_KEY` e' facoltativa: senza Gemini le categorie non coperte da regole o storico vengono scelte da Claude durante la skill.

Campi di `config/auto_import.json`:

- `drive_inbox_folder_id`: ID della cartella di inbox
- `processed_folder_name` / `rejected_folder_name`: sottocartelle di servizio (default `Importati` / `Non_importati`); meglio crearle a mano, altrimenti `check` prova a crearle
- `banks`: un oggetto per tab bancario con
  - `tab`: nome del tab di destinazione
  - `filename_patterns`: regex case-insensitive cercate nel nome del file
  - `content_markers`: testi cercati nelle celle del file ignorando maiuscole e spazi, es. le ultime cifre dell'IBAN o l'intestatario. Le descrizioni dei movimenti sono escluse, cosi' un bonifico "A FAVORE DI <intestatario di un altro conto>" non sposta il file nel tab sbagliato
  - `parsers`: formati ammessi (`structured_xlsx`, `split_amount_xlsx`, `signed_amount_xlsx`, `html_xls`); vuoto = tutti
- `history`: `max_similar_examples` (esempi storici mostrati a Gemini e alla review), `auto_assign_min_occurrences` e `auto_assign_min_agreement` (quando lo storico basta da solo per assegnare la categoria)

### Riconoscimento del conto

Per ogni file il tab di destinazione viene scelto in modo deterministico, in quest'ordine:

1. **sottocartella**: un file dentro una sottocartella dell'inbox chiamata come un tab (es. `Comune_bpm/`) va sempre in quel tab
2. restano candidati solo i conti che ammettono il formato del file (`parsers`)
3. **`content_markers`** trovati nel contenuto del file
4. **`filename_patterns`** sul nome del file
5. **sovrapposizione** con i movimenti gia' presenti nel foglio: conta solo se e' forte (almeno 2 movimenti e almeno meta' del file in comune con un tab, e almeno il doppio del secondo tab). Una riga coincidente per caso (es. l'imposta di bollo) non basta

Se la scelta fatta ai punti 3-4 e' contraddetta da una sovrapposizione forte con un altro tab, il file non viene importato. Se il conto resta ambiguo il file finisce in `Non_importati` con il motivo: aggiungi un `content_markers` o un `filename_patterns`, oppure ricarica il file in una sottocartella chiamata come il tab.

### Categorie

1. regole deterministiche (`deterministic_rules_path`)
2. storico del foglio: se lo stesso esercente compare almeno `auto_assign_min_occurrences` volte con la stessa categoria in almeno `auto_assign_min_agreement` dei casi, la categoria viene assegnata direttamente
3. Gemini, che riceve anche i movimenti storici piu' simili come esempi
4. Claude, dentro la skill: rivede i movimenti incerti (fallback, Gemini in disaccordo con lo storico, nessun LLM disponibile) e corregge le proposte sbagliate, scegliendo solo tra le categorie del foglio `Categorie`

### Garanzie

- **nessun duplicato**: ogni movimento viene confrontato con le righe gia' presenti nel tab (data valuta, importo e descrizione originale normalizzata), sia quando si costruisce il piano sia subito prima dell'append. Il confronto conta le occorrenze: con due movimenti identici nel file e uno gia' nel foglio ne viene aggiunto solo uno. Ricaricare lo stesso file o export sovrapposti e' quindi sicuro
- append-only come l'import interattivo: nessuna riga esistente viene modificata e i tab protetti non vengono mai toccati
- a import riuscito il file viene spostato in `Importati` (anche se tutti i suoi movimenti erano gia' nel foglio); file illeggibili o di un conto non riconosciuto vanno in `Non_importati`
- i file con errori temporanei (rete, Google Sheets, Drive) restano nell'inbox e vengono ripresi al giro successivo
- prima di toccare un file `apply` ricontrolla che su Drive sia ancora quello del piano: se nel frattempo e' stato modificato, spostato o cestinato non fa nulla e chiede di rifare `plan`
- un solo import automatico alla volta: `plan`, `set-category`, `apply` e `run` usano il lock `.wheresmymoney/auto-import.lock` (un lock piu' vecchio di 2 ore viene ignorato)
- scorciatoie Drive e cartelle di secondo livello nell'inbox non vengono lette: `check` e `plan` le elencano come "Ignorato su Drive" 

### Comandi

```bash
uv run wheresmymoney-auto-import [--env-file F] [--config F] [--log-level L] <comando> [opzioni]
```

| Comando | Cosa fa |
| --- | --- |
| `check` | verifica `.env`, configurazioni, accesso alla cartella Drive (nome, e-mail del Service Account, file in attesa), categorie e presenza della chiave Gemini |
| `plan [--out PATH] [--no-llm] [--llm-attempts N] [--json]` | costruisce e salva il piano (default `.wheresmymoney/auto-import-plan.json`) senza scrivere sul foglio; stampa riepilogo e movimenti da rivedere |
| `review [--plan PATH] [--all]` | stampa i movimenti da rivedere (con `--all` tutti quelli non coperti da regole) |
| `set-category [--plan PATH] ID=CATEGORIA ...` | cambia categorie nel piano, es. `"1-3=Spesa" "2-5=Linus"` (virgolette se la categoria contiene spazi); se una coppia non e' valida non applica nulla |
| `apply [--plan PATH] [--dry-run] [--json]` | appende le righe nuove (ricontrollando i duplicati sul foglio) e sposta i file su Drive |
| `run [--out PATH] [--dry-run] [--no-llm] [--llm-attempts N] [--json]` | `plan` + `apply` in un colpo solo, senza revisione; salva il piano in `.wheresmymoney/auto-import-run-plan.json` (separato da quello della skill) |

`--plan` e `--out` hanno come default `.wheresmymoney/auto-import-plan.json` (per `run`: `.wheresmymoney/auto-import-run-plan.json`). Le opzioni globali si possono scrivere anche dopo il comando (es. `plan --env-file .env`); `--log-level` vale `WARNING` di default, perche' l'avanzamento e' gia' stampato in italiano. Con `--json` lo stdout contiene solo JSON e l'avanzamento va su stderr.

Exit code: `0` tutto ok, `1` errore di configurazione o di accesso (messaggio `Import automatico fallito: ...`), `2` alcuni file sono rimasti in errore nell'inbox (`apply` / `run`), `130` interrotto.

Scorciatoie nel `Justfile`: `just auto-check`, `just auto-plan`, `just auto-review`, `just auto-apply`, `just auto-import` (= `run`), `just auto-dry` (= `run --dry-run`).

### Esecuzione pianificata (facoltativa)

Per importare senza aprire Claude Code puoi pianificare `run`; in questo caso nessuno rivede le categorie incerte, che restano come proposte da Gemini o `Da Verificare`:

- Windows, Utilita' di pianificazione: programma `uv`, argomenti `run --directory C:\percorso\wheresmymoney wheresmymoney-auto-import run`
- Linux/macOS, cron: `0 7 * * * cd /percorso/wheresmymoney && /home/<utente>/.local/bin/uv run wheresmymoney-auto-import run >> /home/<utente>/wheresmymoney-auto-import.log 2>&1`. Cron usa un `PATH` minimo: scrivi il percorso assoluto di `uv` (lo trovi con `command -v uv`) e controlla il log dopo la prima esecuzione

Prova prima con `run --dry-run` per vedere cosa verrebbe importato.

## Utilizzo

### Obiettivo del tool

Il flusso operativo e' questo:

1. leggere un file bancario grezzo
2. normalizzare i movimenti in un modello unico
3. caricare le categorie valide dal Google Sheet
4. applicare regole deterministiche
5. classificare il resto con Gemini
6. far revisionare tutto da terminale
7. appendere solo nuove righe nel tab bancario corretto

Il tool non modifica righe esistenti e non scrive mai nei tab di analisi.

### Quick start

Dopo aver configurato l'ambiente:

```bash
uv run wheresmymoney-import test-data/ListaMovimenti.xlsx --bank Comune_bpm --dry-run
```

Questo comando esegue l'intera pipeline senza scrivere sul foglio.

Per una scrittura reale, basta togliere `--dry-run`:

```bash
uv run wheresmymoney-import test-data/ListaMovimenti.xlsx --bank Comune_bpm
```

### Comando principale

```bash
uv run wheresmymoney-import <file_path> --bank <tab_bancario> [--dry-run] [--llm-attempts N]
```

Parametri principali:

- `file_path`: file bancario da importare
- `--bank`: nome del tab bancario di destinazione, che identifica anche la sorgente logica
- `--dry-run`: esegue parse, categorizzazione e review senza append finale
- `--llm-attempts`: numero massimo di retry per singola transazione in caso di errore esterno LLM

### Esempi pratici

Validare solo la configurazione del foglio:

```bash
uv run wheresmymoney-validate-config config/target_sheet.example.json --tab Comune_bpm
```

Verificare accesso a config, Google Sheets e Gemini:

```bash
uv run wheresmymoney-smoke-test --config-only
uv run wheresmymoney-smoke-test
```

Stampare le categorie lette dal foglio:

```bash
uv run wheresmymoney-list-categories
```

Import reale con review interattiva:

```bash
uv run wheresmymoney-import test-data/movimentiConto-1.xls --bank Comune_bpm
```

### Review CLI

Durante la review il tool:

- mostra ogni transazione con data, importo, descrizione originale, descrizione pulita e categoria proposta
- usa una selezione interattiva nel terminale con frecce e invio quando l'ambiente e' TTY compatibile
- permette di tenere la categoria corrente o sostituirla scegliendola da una lista navigabile
- permette di azzerare la categoria manualmente con il tasto `0` (nessuna categoria)
- mostra un riepilogo finale completo prima della conferma
- permette di riaprire una transazione dal riepilogo finale scegliendola da un menu finale
- permette di confermare o annullare l'append finale

Se il terminale non supporta la UI interattiva oppure la libreria non e' disponibile, il tool mantiene automaticamente il fallback testuale gia' esistente.

### Garanzie operative

- la descrizione scritta su Google Sheets e' sempre quella originale del file banca
- la colonna `Mese` non viene presa dai dati sorgente
- se il tab usa `Mese` come formula in colonna A, il writer scrive `=MONTH(Bn)` nelle nuove righe
- i tab protetti come `Categorie` e `Andamento` non sono scrivibili
- le transazioni non coperte da regole vengono inviate a Gemini in batch, per ridurre numero di chiamate, latenza e costo
- il prompt LLM include anche un contesto stabile sulle abitudini familiari (lavoro, pranzi ricorrenti, supermercati abituali, cane Linus) per migliorare la classificazione delle spese ricorrenti
- in caso di errore LLM persistente, la transazione degrada in modo sicuro a `Da Verificare`
- dopo la classificazione automatica e dopo ogni transazione revisionata, il tool salva un checkpoint locale per poter riprendere la review senza rifare parse, regole e chiamate LLM
- il checkpoint locale viene eliminato solo dopo un append riuscito su Google Sheets

### Formati bancari attualmente coperti

- `.xlsx` con header strutturato `Data Op.`, `Data Val.`, `Descrizione`, `Importo`, `Div.`
- `.xlsx` con colonne separate `Addebiti (euro)` e `Accrediti (euro)`
- `.xlsx`/`.xls` con header `Data Contabile`, `Data Valuta`, `Importo (euro)`, `Descrizione operazioni` (importo con segno, divise `EUR`, date anche come seriali Excel)
- `.xls` che contiene una tabella HTML con `Data Contabile`, `Data Valuta`, `Importo`, `Divisa`, `Causale / Descrizione`

## Ambiente Di Sviluppo

### Requisiti

- Python 3.10+
- `uv`
- un file JSON di Service Account Google condiviso come Editor sul foglio target
- una Gemini API key valida

### Setup iniziale

```bash
uv venv
source .venv/bin/activate # (linux)
.venv\Scripts\activate # (windows)
uv sync
cp .env.example .env
```

### Variabili ambiente

Il file `.env.example` contiene:

```dotenv
GOOGLE_SERVICE_ACCOUNT_JSON=/absolute/path/to/service-account.json
GEMINI_API_KEY=your_gemini_api_key
TARGET_SHEET_CONFIG=config/target_sheet.example.json
GEMINI_MODEL=gemini-2.5-flash
GEMINI_BATCH_SIZE=20
WHERESMYMONEY_CHECKPOINT_DIR=.wheresmymoney-checkpoints
# AUTO_IMPORT_CONFIG=config/auto_import.json
```

Significato:

1. `GOOGLE_SERVICE_ACCOUNT_JSON`
   Path locale al file JSON del Service Account Google.

2. `GEMINI_API_KEY`
   API key Gemini generata da Google AI Studio.

3. `TARGET_SHEET_CONFIG`
   Path alla configurazione JSON del foglio target.

4. `GEMINI_MODEL`
   Modello Gemini usato dalla pipeline. Quello verificato in questo progetto e' `gemini-2.5-flash`.

5. `GEMINI_BATCH_SIZE`
   Numero di transazioni inviate a Gemini per singola chiamata. Deve essere un intero positivo. Se non lo imposti, il default e' `20`.

6. `WHERESMYMONEY_CHECKPOINT_DIR`
   Directory locale dove il tool salva i checkpoint della review per poter riprendere senza rifare la classificazione. Se non la imposti, il default e' `.wheresmymoney-checkpoints`.

7. `AUTO_IMPORT_CONFIG`
   Facoltativa. Path della configurazione dell'import automatico da Google Drive. Se non la imposti, il default e' `config/auto_import.json`.

Per impostarle, aggiungi o modifica queste righe nel file `.env`:

```dotenv
GEMINI_BATCH_SIZE=20
WHERESMYMONEY_CHECKPOINT_DIR=.wheresmymoney-checkpoints
```

Valori piu' alti di `GEMINI_BATCH_SIZE` riducono il numero di chiamate ma aumentano la dimensione del prompt. Valori piu' bassi riducono il payload per richiesta ma aumentano il numero di chiamate.

Se interrompi il processo durante la review, al prossimo avvio dello stesso import il tool riparte automaticamente dall'ultima transazione gia' revisionata trovando il checkpoint in questa directory.

### Configurazione del foglio target

La configurazione principale vive in `config/target_sheet.example.json` e definisce:

- `spreadsheet_id`
- `categories_sheet_name`
- `allowed_bank_tabs`
- `protected_analysis_tabs`
- `transaction_start_row`
- `bank_tab_columns`
- `deterministic_rules_path`

Vincoli validati:

- il foglio categorie non puo' coincidere con un tab bancario
- un tab non puo' essere insieme consentito e protetto
- i tab protetti non sono scrivibili
- il tab scelto deve comparire tra i tab bancari autorizzati
- la riga iniziale delle transazioni deve essere positiva
- l'ordine colonne di output deve essere esplicito

### Configurazione delle regole deterministiche

Le regole deterministiche sono configurate tramite il campo `deterministic_rules_path` dentro `config/target_sheet.example.json`.

Il file di esempio attuale e' `config/deterministic_rules.example.json`.

Formato supportato:

```json
{
  "rules": [
    {
      "contains": "MUTUO",
      "category": "Mutuo"
    },
    {
      "contains": "SUPERMERCATO",
      "category": "Spesa"
    }
  ]
}
```

Significato dei campi:

1. `rules`
   Lista ordinata di regole.

2. `contains`
   Sottostringa cercata nella `original_description` della transazione.

3. `category`
   Categoria da assegnare se la regola matcha.

Comportamento del motore:

- il match e' case-insensitive
- il primo match vince
- se nessuna regola matcha, la transazione passa al classificatore LLM
- la categoria deve esistere nel catalogo reale letto dal foglio `Categorie`
- condizioni duplicate fanno fallire il caricamento della configurazione

Indicazioni pratiche:

- usa regole solo per pattern molto stabili e ricorrenti
- preferisci descrizioni abbastanza specifiche da evitare falsi positivi
- tieni le regole piu' specifiche prima di quelle piu' generiche
- dopo ogni modifica, verifica il comportamento con un import in `--dry-run`

### Dipendenze principali

Il progetto usa:

- `gspread`
- `google-genai`
- `openpyxl`
- `pandas`
- `python-dotenv`
- `pytest`

### Test

Test unitari principali:

```bash
uv run pytest
```

Test live di integrazione Google Sheets:

```bash
WHERESMYMONEY_RUN_LIVE_TESTS=1 uv run pytest tests/test_google_sheet_integration.py
```

Questo test fa un append reale sul foglio di test e verifica subito dopo la riga scritta.

### Note per lo sviluppo

- i comandi consigliati sono quelli via `uv run`
- restano disponibili anche alcuni wrapper in `scripts/`, ma sono solo compatibilita' temporanea
- il progetto e' pensato per essere usato prima in `--dry-run`, poi in append reale

## Recap Implementazione

### Punto 1

Configurazione centralizzata del foglio target e validator locale.

File principali:

- `config/target_sheet.example.json`
- `src/wheresmymoney/target_config.py`
- `scripts/validate_target_config.py`

### Punto 2

Bootstrap del progetto Python, configurazione runtime e smoke test.

File principali:

- `pyproject.toml`
- `.env.example`
- `src/wheresmymoney/runtime_config.py`
- `src/wheresmymoney/cli_smoke_test.py`

### Punto 3

Modello dati canonico `Transaction` con validazione di date, importi, valuta e export verso Sheets.

File principali:

- `src/wheresmymoney/models.py`
- `tests/test_models.py`

### Punto 4

Parser per i formati bancari reali attualmente supportati.

File principali:

- `src/wheresmymoney/parsers.py`
- `tests/test_parsers.py`

### Punto 5

Lettura e validazione dinamica delle categorie dal foglio `Categorie`.

File principali:

- `src/wheresmymoney/categories.py`
- `tests/test_categories.py`

### Punto 6

Layer di regole deterministiche prima dell'LLM.

File principali:

- `src/wheresmymoney/deterministic_rules.py`
- `tests/test_deterministic_rules.py`

### Punto 7

Classificatore LLM con output JSON strutturato, batching delle richieste e fallback locale sicuro.

File principali:

- `src/wheresmymoney/llm_categorizer.py`
- `tests/test_llm_categorizer.py`

### Punto 8

Review CLI interattiva con riepilogo finale e riapertura per indice.

File principali:

- `src/wheresmymoney/review_cli.py`
- `tests/test_review_cli.py`

### Punto 9

Writer append-only verso Google Sheets con preservazione della logica `Mese`.

File principali:

- `src/wheresmymoney/sheet_writer.py`
- `tests/test_sheet_writer.py`

### Punto 10

Pipeline end-to-end con logging, error handling e comando unico CLI.

File principali:

- `src/wheresmymoney/cli_import.py`
- `tests/test_cli_import.py`

### Punto 11

Copertura test con integrazione live controllata su Google Sheets.

File principali:

- `tests/test_google_sheet_integration.py`

### Punto 12

Import automatico non interattivo da una cartella Google Drive, con riconoscimento del conto, deduplica, categorie da regole + storico + Gemini e skill Claude Code per la revisione.

File principali:

- `config/auto_import.example.json`
- `src/wheresmymoney/auto_import_config.py`
- `src/wheresmymoney/drive_inbox.py`
- `src/wheresmymoney/bank_detection.py`
- `src/wheresmymoney/history.py`
- `src/wheresmymoney/normalization.py`
- `src/wheresmymoney/auto_import.py`
- `src/wheresmymoney/cli_auto_import.py`
- `.claude/skills/importa-estratti-conto/SKILL.md`

### Stato attuale

Il MVP CLI append-only e' implementato, testato localmente e verificato anche con test live sul foglio Google di prova.
