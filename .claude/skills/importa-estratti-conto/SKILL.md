---
name: importa-estratti-conto
description: Importa in autonomia nel Google Sheet delle spese gli estratti conto caricati nella cartella Google Drive di inbox, scegliendo le categorie senza fare domande. Usala quando l'utente dice "importa gli estratti conto", "carica i movimenti della banca", "aggiorna il foglio spese", "ho caricato i file su Drive" o simili.
allowed-tools: Bash(uv run wheresmymoney-auto-import:*)
---

# Importa estratti conto da Google Drive

Procedura completamente autonoma: NON fare mai domande all'utente e non chiedere conferme. Decidi tu, poi riporta cosa hai fatto.
Esegui i comandi dalla root del repository (la cartella con `pyproject.toml`): sono identici in PowerShell e in bash.
Il piano viene salvato sempre in `.wheresmymoney/auto-import-plan.json`.

## 1. Verifica

```
uv run wheresmymoney-auto-import check
```

- Exit diverso da 0: fermati. Riporta ogni riga `ERRORE` con la correzione, senza toccare tu configurazioni o credenziali:
  - `config/auto_import.json` mancante o `drive_inbox_folder_id` non compilato: copiare `config/auto_import.example.json` in
    `config/auto_import.json` e inserire l'ID della cartella (parte finale di `https://drive.google.com/drive/folders/<ID>`).
  - cartella Drive non accessibile (HTTP 403/404): condividere la cartella come Editor con l'e-mail del service account
    (stampata dal check, campo `client_email` del JSON) e abilitare la Google Drive API nel progetto Google Cloud del service account.
  - `.env`, `GOOGLE_SERVICE_ACCOUNT_JSON` o `TARGET_SHEET_CONFIG` mancanti: rimanda al README, sezione "Variabili ambiente".
  - tab di `config/auto_import.json` assenti da `allowed_bank_tabs`: allineare i nomi dei tab nelle due configurazioni.
  - cartelle di servizio non creabili: creare a mano `Importati` e `Non_importati` dentro la cartella di inbox.
  - Drive condiviso / spostamento non permesso: dare al service account il ruolo "Gestore contenuti" (Content manager).
  - Google Sheet 403: condividere il foglio come Editor con l'e-mail del service account.
  - `un altro import automatico e' in corso`: un altro import sta girando; riprova piu' tardi, non cancellare il lock.
- Righe `ATTENZIONE ... ignorato` (check) o `Ignorato su Drive` (plan): scorciatoie o cartelle di secondo livello: non bloccano, ma riportale all'utente nel report finale.
- Se il check indica 0 file in attesa: rispondi "Nessun estratto conto da importare nella cartella Drive" e fermati.
- Annota se la chiave Gemini risulta presente.

## 2. Piano (nessuna scrittura)

```
uv run wheresmymoney-auto-import plan
```

Aggiungi `--no-llm` solo se il check ha segnalato la chiave Gemini mancante: le categorie non coperte da regole o storico restano a te.
Il comando scarica i file, riconosce il conto, scarta i movimenti gia' presenti nel foglio e propone le categorie
(regole -> storico del foglio -> Gemini). Stampa il riepilogo per file e la tabella dei movimenti da rivedere.
Exit diverso da 0: fermati e riporta il messaggio `Import automatico fallito: ...`. Se il piano non contiene file, dillo e fermati.

## 3. Revisione categorie (sei il contabile di famiglia)

1. Usa SOLO le categorie dell'array `"categories"` del piano JSON (leggilo, non modificarlo mai a mano). Non inventarne.
2. Rivedi ogni riga della tabella stampata da `plan`, poi scorri anche le proposte automatiche per correggere quelle evidentemente sbagliate:
   ```
   uv run wheresmymoney-auto-import review --plan .wheresmymoney/auto-import-plan.json --all
   ```
   Formato riga (dopo una riga di intestazione): `id | tab | data valuta | importo | descrizione | proposta: categoria (fonte[, da rivedere | rivisto]) | storico: categoria×n, ...`.
   `storico` conta le righe del foglio con lo stesso esercente; se non ce ne sono compare `simili: categoria×n` (movimenti
   somiglianti) oppure `storico: -`. Fonti: `rule` regola deterministica, `history` storico concorde del foglio, `llm` Gemini,
   `llm_fallback` / `llm_retry_fallback` Gemini senza risposta valida o non raggiungibile, `pending` nessun LLM (categoria da scegliere).
   Per le descrizioni complete degli esempi storici leggi `similar_examples` nel piano JSON.
3. Per ogni movimento scegli la categoria usando, in quest'ordine:
   1. `storico`: movimenti passati uguali o simili sono scelte manuali della famiglia, la fonte piu' affidabile;
   2. descrizione: esercente, causale, beneficiario, localita';
   3. segno dell'importo: positivo = entrata (stipendio, rimborso, giroconto in entrata), negativo = uscita;
   4. contesto familiare: Lisa lavora in centro a Bergamo davanti al PAM e ci pranza spesso; Mattia lavora a Dalmine e pranza
      spesso dal kebabbaro, all'Anonimo o al Lavetti; spesa settimanale alla Conad di Curno o a Brembate Sopra; il cane Linus
      (veterinario, pet shop, toelettatura) va nella categoria `Linus` se esiste; giroconti tra i conti di famiglia vanno nella
      categoria dei trasferimenti se esiste.
   Lascia `Da Verificare` solo quando e' davvero impossibile dedurre la categoria: in quel caso non fare nulla su quel movimento.
4. Applica le scelte a blocchi (fino a ~40 coppie per comando). Racchiudi SEMPRE ogni coppia `ID=Categoria` tra doppi apici
   (le categorie qui sotto sono solo un esempio):
   ```
   uv run wheresmymoney-auto-import set-category --plan .wheresmymoney/auto-import-plan.json "1-3=Spesa" "1-7=Bar e ristoranti"
   ```
   Le maiuscole non contano. Se anche una sola coppia viene rifiutata (ID inesistente o categoria non presente nel foglio) il
   comando non applica NULLA: esce con 1 e `Import automatico fallito: Nessuna categoria aggiornata: ...` con i suggerimenti;
   correggi le coppie indicate e rilancia l'intero blocco. Non riscrivere le proposte gia' corrette.
   Alla fine `uv run wheresmymoney-auto-import review --plan .wheresmymoney/auto-import-plan.json` deve elencare solo i
   movimenti che lasci volutamente `Da Verificare` (oppure stampare `Nessun movimento da rivedere.`).
   Tieni traccia di ogni categoria cambiata rispetto alla proposta automatica.

## 4. Applica

```
uv run wheresmymoney-auto-import apply --plan .wheresmymoney/auto-import-plan.json
```

Appende solo righe nuove (i duplicati vengono ricontrollati sul foglio) e sposta i file in `Importati` o `Non_importati`.
- Exit 2: alcuni file sono in errore o non spostati e restano nella cartella di inbox. Se l'errore e' temporaneo (rete, HTTP 5xx,
  quota) oppure il messaggio chiede di rifare `plan` (file cambiato su Drive dopo il piano, file precedente non scritto), rifai una
  sola volta i passi 2-4 (il nuovo piano contiene solo i file rimasti; i duplicati vengono comunque saltati), poi riporta.
- Exit 1: fermati e riporta il messaggio.
- Non rieseguire `apply` su un piano gia' applicato con successo.

## 5. Report finale (italiano, conciso)

- Per ogni file: tab, righe aggiunte, duplicati saltati, cartella di destinazione (`Importati` / `Non_importati` con il motivo)
  oppure perche' e' rimasto nella cartella di inbox.
- Voci `Ignorato su Drive`: cosa sistemare (caricare il file vero al posto della scorciatoia, spostare i file fuori dalle sottocartelle annidate).
- File in `Non_importati` per conto non riconosciuto: suggerisci di aggiungere `content_markers` (es. ultime cifre dell'IBAN) o
  `filename_patterns` in `config/auto_import.json`, oppure di ricaricarlo in una sottocartella dell'inbox chiamata come il tab.
- Movimenti rimasti `Da Verificare`: tab, data, importo, descrizione.
- Categorie che hai cambiato rispetto alla proposta automatica: id, descrizione, da -> a.
- Regole deterministiche SUGGERITE (non applicarle) per esercenti ricorrenti, nel formato di `config/deterministic_rules.example.json`:
  `{"contains": "TESTO STABILE DELLA DESCRIZIONE", "category": "Categoria"}`.

## Regole ferree

- Mai fare domande o chiedere conferme all'utente.
- Mai modificare righe esistenti del foglio o i tab protetti: si scrive solo tramite `apply`.
- Mai eseguire il comando interattivo `wheresmymoney-import`.
- Mai spostare, rinominare o cancellare file su Drive a mano o con tool/connector Drive o Sheets: se ne occupa `apply`.
- Mai inventare categorie; mai modificare a mano il piano JSON (solo `set-category`).
- Mai leggere o stampare segreti (`.env`, JSON del service account, API key).
- Non modificare codice o file di configurazione durante la procedura.
