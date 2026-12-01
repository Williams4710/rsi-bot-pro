# RSI BOT PRO — Kraken

Bot di trading automatico che usa **solo l'RSI 14** (candele chiuse, 30 minuti) su **Kraken Futures** (`PF_BNBUSD`), con dashboard web, persistenza SQLite e **paper trading obbligatorio**. Repository indipendente: nessuna dipendenza da altri progetti o indicatori.

> ⚠️ Solo **PAPER TRADING**. La modalità LIVE è volutamente **non implementata** (`LiveExecutor` lancia un errore). Nessuna chiave API serve né viene letta.

## Strategia

| | Segnale | Ingresso | Uscita |
|---|---|---|---|
| SHORT | RSI > 70 (zona registrata) | candela chiusa con RSI < 70 | RSI ≤ 50 |
| LONG | RSI < 30 (zona registrata) | candela chiusa con RSI > 30 | RSI ≥ 50 |

- Una sola posizione alla volta; un evento estremo produce al massimo un ingresso.
- Dopo ogni chiusura (RSI, SL, TP, manuale) serve un **nuovo ciclo estremo** prima di riaprire.
- RSI di Wilder (RMA), come TradingView. `rsi.py` è l'unica implementazione: la dashboard mostra lo snapshot calcolato dal motore.
- Stop Loss (% o ATR) e Take Profit (opzionale) sono nel `risk_manager`, separati dalla logica RSI; l'ATR serve **solo** a dimensionare lo stop.

## Avvio rapido (locale)

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/smoke_kraken.py      # 1) verifica il collegamento reale a Kraken (vedi sotto)
python -m rsi_bot.main              # 2) avvia bot + dashboard su http://127.0.0.1:8000
```

Il bot parte **STOPPED**: apri la dashboard e premi **RUN** (lo stato è persistente, sopravvive ai riavvii). Per usare un file di configurazione copia `config.example.json` in `config.json`.

### Configurazione

Precedenza: default → `config.json` → variabili `RSIBOT_<CAMPO>` → impostazioni salvate dalla dashboard.

| Campo | Default | Note |
|---|---|---|
| `symbol` / `resolution` | `PF_BNBUSD` / `30m` | verifica che lo strumento sia disponibile per te |
| `initial_balance` | 1000 | modificabile solo prima della prima operazione |
| `size_mode` / `size_value` | `PCR` / 25 | PCR = % del saldo, UNT = importo fisso in USD |
| `leverage` | 1 | 1, 2, 3, 5, 10 |
| `sl_enabled`, `sl_mode`, `sl_value` | on, `PCT`, 2.0 | `ATR` = multiplo dell'ATR 14 |
| `tp_enabled`, `tp_pct` | off, 4.0 | |
| `fee_rate`, `slippage_rate` | 0.0005, 0.0002 | per lato. **Assunzione**: controlla le commissioni reali Kraken |
| `max_daily_loss_pct`, `max_consecutive_losses` | 10, 0 | 0 = disattivato |

Capitale allocato ≠ esposizione: `nozionale = allocato × leva`, `margine = nozionale / leva`, `quantità = nozionale / prezzo` (arrotondata al lotto 0.01).

### Variabili d'ambiente

| Variabile | Uso |
|---|---|
| `DASHBOARD_TOKEN` | **obbligatoria in produzione**: protegge RUN/STOP/CLOSE/config (header `X-Dashboard-Token`). Senza token le azioni funzionano solo da localhost |
| `DATA_DIR` | cartella del database SQLite (default `data/`) |
| `HOST`, `PORT` | default `127.0.0.1`, `8000` |

## Deploy cloud (processo persistente)

GitHub Actions **non** è un server: qui serve solo per test (`ci.yml`) e controlli (`healthcheck.yml`). Il bot e la dashboard devono girare su un servizio che resta acceso, con **volume persistente** per `/data`.

```bash
docker build -t rsi-bot-pro .
docker run -d --restart unless-stopped -p 8000:8000 -v rsi-data:/data \
  -e DASHBOARD_TOKEN='scegli-un-token-lungo' rsi-bot-pro
```

Qualunque piattaforma che esegue un container o un processo Python va bene (VPS con `docker compose up -d`, Fly.io, Railway, Render, …): imposta `DASHBOARD_TOKEN`, monta un disco persistente su `/data`, **un solo worker** (il motore è un thread del worker). Metti HTTPS davanti (la piattaforma lo fa di solito) e apri l'URL dallo smartphone. Imposta la variabile di repository `DASHBOARD_URL` per attivare il controllo periodico `/api/health`.

Nota: i perpetual Kraken Futures non sono offerti in alcune giurisdizioni (es. USA): controlla anche la regione del server.

### Pubblicare su GitHub

```bash
git remote add origin git@github.com:<utente>/rsi-bot-pro.git
git push -u origin main
```

## Architettura

```
rsi_bot/
  main.py              motore (ciclo, riavvio, errori) + avvio
  strategy.py          macchina a stati RSI
  rsi.py               RSI 14 di Wilder
  exchange.py          candele reali Kraken Futures (validazione, retry)
  execution.py         PaperExecutor (+ LiveExecutor disabilitato)
  risk_manager.py      dimensionamento, SL/TP/ATR, liquidazione simulata, limiti di perdita
  position_manager.py  apertura/chiusura, PNL netto, statistiche
  database.py          SQLite (indici univoci anti-duplicato)
  dashboard.py + static/index.html
  config.py
tests/                 105 test
scripts/smoke_kraken.py
```

Robustezza: indice univoco su `signal_key` (lato + candela) e indice parziale “una sola riga OPEN”; stato strategia salvato a ogni candela; al riavvio la posizione si recupera dal database; una posizione è `CLOSED` solo con un fill di chiusura confermato; dati assenti/incoerenti/vecchi, 5 fallimenti consecutivi o 3 eccezioni interne **bloccano le nuove aperture** (le uscite restano attive).

## Scelte di progetto da conoscere

1. **STOP** blocca solo le *nuove* aperture; la posizione aperta resta visibile e continua a essere gestita (uscita RSI, SL, TP).
2. **Primo avvio**: lo stato delle zone si ricostruisce dallo storico *senza* aprire operazioni da dati passati.
3. **Segnali scaduti**: se il processo era spento quando è scattato un segnale, non viene eseguito in ritardo (viene registrato come `STALE`).
4. Se alla candela del segnale l'RSI ha già superato il livello d'uscita (es. 75 → 45), l'ingresso è **saltato** (entrerebbe e uscirebbe subito pagando solo commissioni). Regola aggiunta da me: non era nella specifica.
5. Prezzo di riferimento di ingresso/uscita RSI = chiusura della candela del segnale ± slippage. SL/TP/liquidazione si controllano sui massimi/minimi delle candele successive; se SL e TP cadono nella stessa candela vince lo SL (ipotesi prudente); in caso di gap il fill è all'apertura.
6. PNL % = PNL netto / margine impegnato. La liquidazione è una **semplificazione** (perdita ≥ margine), senza margine di mantenimento Kraken.

## Stato di verifica

**VERIFICATO** (105 test automatici, Python 3.13 in sandbox, tutti passati; i test sono stati anche “messi alla prova” introducendo 10 bug a mano, tutti intercettati):

- RSI: valore calcolato a mano, tabella pubblicata di Wilder (entro l'arrotondamento), confronto con implementazione indipendente pandas
- Strategia LONG/SHORT, un solo ingresso per evento, nuovo ciclo dopo la chiusura, solo candele chiuse
- Dimensionamento PCR/UNT/leva, SL % e ATR, TP, liquidazione simulata, limiti di perdita, PNL netto di commissioni e slippage
- Database: persistenza dopo riavvio, anti-duplicato, filtri; riavvio senza duplicare né perdere la posizione; risultati identici con riavvii ogni 7 e 40 candele
- STOP, RUN persistente, chiusura manuale, errori dati → stato ERROR e blocco aperture, errore critico
- Dashboard: API, coerenza esatta tra RSI/candele del grafico e quelli del motore, token, filtri; sintassi JS valida
- Simulazione paper su 1500 candele **sintetiche** (34 operazioni, invarianti rispettate). Non indica nulla sulla redditività
- Avvio reale senza rete verso Kraken: stato ERROR, nessun dato inventato

**NON VERIFICATO** (non eseguibile dalla sandbox, che non raggiunge Kraken):

- Collegamento **reale** a Kraken: endpoint, formato e comportamento di `from`/`to`/`more_candles` sono implementati dalla documentazione ma mai provati. Esegui `python scripts/smoke_kraken.py` e confronta gli RSI con il grafico
- Disponibilità di `PF_BNBUSD` per il tuo account/regione e commissioni reali
- Rendering dei grafici nel browser (Lightweight Charts 4.2.0 da CDN), tema e layout su smartphone: il codice è scritto ma non è stato aperto in un browser
- `docker build`, gunicorn, deploy cloud, workflow GitHub Actions (mai eseguiti); Python 3.12 (provato su 3.13)
- Modalità LIVE: non implementata di proposito
