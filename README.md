# Local SEO Console · Cesena

Console Flask per simulare SERP Google geolocalizzate, monitorare il Local Pack nei quartieri di Cesena e generare report PDF brandizzati.

## Avvio rapido

```bash
cd /home/ubuntu/local-seo-console
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export SERPAPI_KEY="la-tua-chiave-serpapi"  # opzionale
python app.py
```

Apri `http://127.0.0.1:5000`.

Se `SERPAPI_KEY` non è valorizzata, l'app usa dati demo deterministici per consentire di provare tutti i flussi senza chiamate esterne. Il database SQLite viene creato automaticamente in `database.db` e contiene ricerche e risultati.

## Struttura

- `app.py`: backend Flask, API, normalizzazione SerpApi, SQLite e PDF ReportLab in memoria.
- `templates/index.html`: dashboard Tailwind responsive con tab Overview, Grid tracking, storico filtrabile e gestione errori.
- `static/images/logo.png`: percorso predisposto per il logo; se assente il PDF e l'header mostrano un fallback testuale.
- `requirements.txt`: dipendenze Python.
- `.github/workflows/ci.yml`: compilazione e smoke test a ogni push o pull request.
- `.githooks/post-commit`: hook opzionale per il push automatico verso `origin`.

## Endpoint

- `POST /api/search` — ricerca standard con `keyword`, `location`, `device`.
- `POST /api/grid-search` — scansione nei quattro punti GPS configurati di Cesena.
- `GET /api/history` — ultime 100 ricerche.
- `GET /api/generate-pdf/<search_id>` — download del report PDF.

## GitHub e aggiornamento automatico

La configurazione CI è già inclusa e verrà eseguita automaticamente da GitHub Actions quando il progetto sarà pubblicato.

Per abilitare localmente il push automatico dopo ogni commit, dopo aver configurato `origin` esegui:

```bash
./scripts/install-git-hooks.sh
git remote add origin https://github.com/<utente>/local-seo-console-cesena.git
git push -u origin main
```

Da quel momento ogni commit su un branch con upstream `origin` proverà a eseguire `git push origin <branch>`. L'hook non salva token nel progetto e salta il push se `origin` non è configurato o se HEAD è detached.

## Pubblicazione GitHub

Il repository GitHub non è stato creato in questa sessione perché il connettore GitHub non risulta abilitato. Per completare il riversamento serve abilitare il connettore GitHub della sessione; quindi sarà possibile creare il repository privato `local-seo-console-cesena`, collegare `origin`, effettuare il commit iniziale e il push senza usare credenziali grezze.
