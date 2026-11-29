# Wheresmymoney - comandi di ingestion estratti conto ==>
# Uso: just <recipe> [args]
# Tutti i comandi girano tramite `uv run` nell'ambiente del progetto.

set shell := ["powershell.exe", "-NoLogo", "-Command"]

default:
    @just --list

# Esegue la suite di test locale
test:
    uv run pytest

# Valida la configurazione del foglio target per un tab bancario
# Uso: just validate-config tab=Comune_ca
validate-config tab="Comune_bpm":
    uv run wheresmymoney-validate-config config/target_sheet.example.json --tab {{tab}}

# Verifica il solo accesso a config, Google Sheets e Gemini
smoke-config:
    uv run wheresmymoney-smoke-test --config-only

# Verifica completa con accesso reale a Google Sheets e Gemini
smoke:
    uv run wheresmymoney-smoke-test

# Stampa le categorie lette dal foglio Categorie
categories:
    uv run wheresmymoney-list-categories

# Generic: parse + categorizzazione + review SENZA scrittura
# Uso: just dry-import <file> <bank>
dry-import file bank:
    uv run wheresmymoney-import "{{file}}" --bank "{{bank}}" --dry-run

# Generic: pipeline completa CON append su Google Sheets
# Uso: just import <file> <bank>
import file bank:
    uv run wheresmymoney-import "{{file}}" --bank "{{bank}}"

# Convenience - conto Mattia
dry-mattia file="real-data/movimentiContoMattia.xlsx":
    @just --justfile {{justfile()}} dry-import "{{file}}" Mattia

# Convenience - conto Mattia (scrittura reale)
mattia file="real-data/movimentiContoMattia.xlsx":
    @just --justfile {{justfile()}} import "{{file}}" Mattia

# Convenience - conto Lisa
dry-lisa file="real-data/ListaMovimentiLisa.xlsx":
    @just --justfile {{justfile()}} dry-import "{{file}}" Lisa

# Convenience - conto Lisa (scrittura reale)
lisa file="real-data/ListaMovimentiLisa.xlsx":
    @just --justfile {{justfile()}} import "{{file}}" Lisa

# Convenience - conto Comune BPM
dry-bpm file="real-data/movimentiContoComuneBPM.xlsx":
    @just --justfile {{justfile()}} dry-import "{{file}}" Comune_bpm

# Convenience - conto Comune BPM (scrittura reale)
bpm file="real-data/movimentiContoComuneBPM.xlsx":
    @just --justfile {{justfile()}} import "{{file}}" Comune_bpm

# Convenience - conto Comune CAI (sovrascrivi `file` se cambia nome/timestamp)
dry-cai file="real-data/Lista Movimenti_CAI_20260805155317.xlsx":
    @just --justfile {{justfile()}} dry-import "{{file}}" Comune_ca

# Convenience - conto Comune CAI (scrittura reale)
cai file="real-data/Lista Movimenti_CAI_20260805155317.xlsx":
    @just --justfile {{justfile()}} import "{{file}}" Comune_ca

# --- Import automatico da Google Drive -------------------------------------
# Piano salvato da `auto-plan` e usato da `auto-review` / `auto-apply`.
auto_plan := ".wheresmymoney/auto-import-plan.json"

# Verifica config, accesso alla cartella Drive, categorie e chiave Gemini
auto-check:
    uv run wheresmymoney-auto-import check

# Costruisce il piano dai file nella cartella Drive SENZA scrittura
# Uso: just auto-plan  |  just auto-plan --no-llm
auto-plan *args:
    uv run wheresmymoney-auto-import plan --out "{{auto_plan}}" {{args}}

# Mostra i movimenti da rivedere nel piano salvato
# Uso: just auto-review  |  just auto-review --all
auto-review *args:
    uv run wheresmymoney-auto-import review --plan "{{auto_plan}}" {{args}}

# Applica il piano salvato: append su Google Sheets e spostamento dei file su Drive
auto-apply:
    uv run wheresmymoney-auto-import apply --plan "{{auto_plan}}"

# Piano + applicazione in un colpo solo, senza review (adatto a uno scheduler)
auto-import:
    uv run wheresmymoney-auto-import run

# Come auto-import ma SENZA scrittura e senza spostare file
auto-dry:
    uv run wheresmymoney-auto-import run --dry-run
