# Local SEO Console · Cesena

Console Flask per simulare SERP Google geolocalizzate, monitorare il Local Pack nei quartieri di Cesena e generare report PDF brandizzati.

Repository: <https://github.com/kw-research-wma/local-seo-console>

## Avvio rapido

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export SERPAPI_KEY="la-tua-chiave-serpapi"  # opzionale: senza chiave l'app usa dati demo
export DATABASE_URL="postgresql://user:password@host:5432/postgres?sslmode=require"  # opzionale
python app.py
```

Apri `http://127.0.0.1:5000`.

## Database

L'app sceglie il database in automatico:

| Condizione | Database | Note |
|---|---|---|
| `DATABASE_URL` impostata (o `POSTGRES_URL` / `POSTGRES_PRISMA_URL`) | PostgreSQL via `psycopg[binary]` | Supporta URL Supabase pooler (`postgres://`, parametri `pgbouncer` vengono ignorati). |
| Nessuna delle precedenti | SQLite | Percorso `DATABASE_PATH` o, se assente, `/tmp/database.db` (mai un file nel repository). |

Il filesystem su Vercel è effimero: senza `DATABASE_URL` il database SQLite in `/tmp` viene ricreato a ogni istanza fredda. Per dati persistenti configura `DATABASE_URL` (Supabase o qualsiasi PostgreSQL).

Se il database non è raggiungibile, l'import di `app.py` **non fallisce**: l'errore viene loggato (con password mascherata) e la connessione viene ritentata alla prima richiesta e poi al massimo ogni `DB_RETRY_INTERVAL` secondi (default `10`). Nel frattempo le API rispondono `503` con JSON leggibile e la dashboard mostra una pagina di errore.

Variabili di ambiente:

- `DATABASE_URL` — stringa di connessione PostgreSQL (consigliata su Vercel).
- `DATABASE_PATH` — percorso SQLite alternativo (default `/tmp/database.db`).
- `DB_RETRY_INTERVAL` — secondi tra due tentativi di riconnessione (default `10`).
- `SERPAPI_KEY` — chiave SerpApi; senza chiave si usa la modalità demo.

## Deploy su Vercel

Il progetto include `vercel.json` con la sola chiave `functions` (nessun `builds`): il runtime Python zero-config di Vercel rileva `app.py` e la variabile WSGI `app` (nessun handler manuale), mentre il timeout della funzione è impostato a 60 secondi per la scansione Grid (quattro chiamate SerpApi).

Configurazione necessaria: impostare `DATABASE_URL` (e facoltativamente `SERPAPI_KEY`) nelle Environment Variables del progetto Vercel e fare redeploy.

Diagnostica: `GET /api/health` restituisce `200` con `{"ok": true, "database": "...", "driver": "psycopg" | "sqlite3"}` oppure `503` con il dettaglio dell'errore.

Check produzione (richiede l'URL reale del progetto `.vercel.app`; il dominio custom è incluso per default):

```bash
python scripts/check-health.py --vercel-url https://<progetto-reale>.vercel.app
```

Lo script richiede per ogni endpoint `HTTP 200`, `ok: true` e `driver: psycopg`. Se l'alias `.vercel.app` non è noto o restituisce `DEPLOYMENT_NOT_FOUND`, va sostituito con l'alias mostrato in Vercel; `https://kwresearch.webmediagency.it/api/health` resta il controllo canonico del dominio custom.

## Struttura

- `app.py`: backend Flask, adapter database SQLite/PostgreSQL, API, normalizzazione SerpApi e PDF ReportLab in memoria.
- `templates/index.html`: dashboard Tailwind responsive con tab Overview, Grid tracking e storico filtrabile.
- `templates/error.html`: pagina 503 quando il database non è raggiungibile.
- `static/images/logo.png`: logo aziendale; se assente PDF e header usano un fallback testuale.
- `tests/`: smoke test (SQLite e PostgreSQL) e test di resilienza al cold start.
- `.github/workflows/ci.yml`: compilazione e test su SQLite, PostgreSQL reale e database non raggiungibile.
- `.githooks/post-commit`: hook per il push automatico verso `origin`.

## Endpoint

- `POST /api/search` — ricerca standard con `keyword`, `location`, `device`.
- `POST /api/grid-search` — scansione nei quattro punti GPS di Cesena.
- `GET /api/history` — ultime 100 ricerche.
- `GET /api/generate-pdf/<search_id>` — report PDF.
- `GET /api/health` — stato del database.

## Test

```bash
# SQLite (/tmp/database.db, nessun file nel repository)
python -m unittest discover -s tests -p 'test_smoke.py' -v

# PostgreSQL
DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/seo_test python -m unittest discover -s tests -p 'test_smoke.py' -v

# Import sicuro quando il database non risponde
python -m unittest discover -s tests -p 'test_cold_start.py' -v
```

## Aggiornamento automatico

Ogni push su `main` esegue la GitHub Action `CI`. Per il push automatico dopo ogni commit in un clone cloud/locale:

```bash
./scripts/install-git-hooks.sh   # imposta core.hooksPath=.githooks
```

Da quel momento `.githooks/post-commit` esegue `git push origin <branch>` (salta il push se `origin` manca o se HEAD è detached).
