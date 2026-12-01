"""Smoke test del collegamento REALE a Kraken Futures. Da eseguire sulla TUA macchina/server:

    python scripts/smoke_kraken.py

Non apre operazioni e non usa chiavi API. Verifica endpoint, formato, freschezza dei dati e
mostra gli ultimi RSI da confrontare a occhio con il grafico Kraken/TradingView (RSI 14, 30m).
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rsi_bot.config import load_config                                    # noqa: E402
from rsi_bot.exchange import ExchangeError, KrakenFuturesClient, count_gaps, split_closed  # noqa: E402
from rsi_bot.rsi import rsi_wilder                                        # noqa: E402


def main() -> int:
    cfg = load_config()
    cl = KrakenFuturesClient(cfg.base_url, cfg.symbol, cfg.resolution, cfg.interval_ms,
                             timeout=cfg.http_timeout, retries=cfg.http_retries)
    print(f"URL: {cl.url}")
    try:
        raw = cl.fetch_candles(cfg.candles_count)
    except ExchangeError as e:
        print(f"FAIL  fetch candele: {e}")
        return 1
    now_ms = int(time.time() * 1000)
    closed, forming = split_closed(raw, now_ms, cfg.interval_ms)
    ok = True

    def check(name, cond, detail=""):
        nonlocal ok
        ok &= bool(cond)
        print(f"{'PASS' if cond else 'FAIL'}  {name} {detail}")

    check("candele ricevute", len(raw) > 0, f"({len(raw)})")
    check("storico sufficiente per RSI stabile", len(closed) >= 200, f"({len(closed)} chiuse, richieste >=200)")
    age_min = (now_ms - (closed[-1].t + cfg.interval_ms)) / 60000 if closed else 9e9
    check("ultima candela chiusa recente", age_min < cfg.interval_s / 60 * cfg.stale_candles_limit, f"(chiusa {age_min:.1f} min fa)")
    check("candela in formazione presente", forming is not None)
    gaps = count_gaps(closed, cfg.interval_ms)
    print(f"INFO  buchi nello storico: {gaps}" + ("  (l'RSI può differire da TradingView se mancano candele)" if gaps else ""))
    rsi = rsi_wilder([c.c for c in closed], cfg.rsi_period)
    print("\nUltime 6 candele CHIUSE (UTC) — confrontale con il grafico Kraken/TradingView:")
    for c, r in list(zip(closed, rsi))[-6:]:
        t = time.strftime("%Y-%m-%d %H:%M", time.gmtime(c.t / 1000))
        print(f"  {t}  O {c.o:.2f}  H {c.h:.2f}  L {c.l:.2f}  C {c.c:.2f}  RSI{cfg.rsi_period} {r:.2f}")
    print("\nESITO:", "OK" if ok else "PROBLEMI RILEVATI")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
