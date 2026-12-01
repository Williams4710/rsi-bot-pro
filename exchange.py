"""Collegamento a Kraken Futures — SOLO dati pubblici (candele OHLCV reali).

Endpoint (documentazione Kraken):
    GET {base_url}/api/charts/v1/trade/{symbol}/{resolution}?from=<s>&to=<s>
    -> {"candles": [{"time": ms, "open": "..", "high": "..", "low": "..", "close": "..", "volume": n}],
        "more_candles": bool}

Nessun dato viene inventato: se la risposta è assente, incompleta o incoerente si solleva
ExchangeError e il motore blocca le nuove operazioni.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional

import requests


class ExchangeError(Exception):
    pass


@dataclass(frozen=True)
class Candle:
    t: int      # open-time in millisecondi (UTC)
    o: float
    h: float
    l: float
    c: float
    v: float


def parse_candles(payload: Any, interval_ms: int) -> list[Candle]:
    """Valida e converte la risposta dell'API. Solleva ExchangeError se incoerente."""
    if not isinstance(payload, dict) or "candles" not in payload:
        raise ExchangeError("risposta senza campo 'candles'")
    raw = payload["candles"]
    if not isinstance(raw, list):
        raise ExchangeError("campo 'candles' non è una lista")
    out: list[Candle] = []
    prev_t: Optional[int] = None
    for i, item in enumerate(raw):
        try:
            t = int(item["time"])
            o, h, l, c = (float(item[k]) for k in ("open", "high", "low", "close"))
            v = float(item.get("volume", 0) or 0)
        except (KeyError, TypeError, ValueError) as e:
            raise ExchangeError(f"candela {i} incompleta o non numerica: {e}") from e
        if min(o, h, l, c) <= 0:
            raise ExchangeError(f"candela {i} con prezzi non positivi")
        if h < max(o, c, l) - 1e-9 or l > min(o, c, h) + 1e-9:
            raise ExchangeError(f"candela {i} con high/low incoerenti")
        if t % interval_ms != 0:
            raise ExchangeError(f"candela {i} non allineata alla griglia temporale ({t})")
        if prev_t is not None and t <= prev_t:
            raise ExchangeError("candele non in ordine crescente o duplicate")
        prev_t = t
        out.append(Candle(t, o, h, l, c, v))
    return out


def split_closed(candles: list[Candle], now_ms: int, interval_ms: int) -> tuple[list[Candle], Optional[Candle]]:
    """Separa le candele chiuse (open + intervallo <= ora) dall'eventuale candela in formazione."""
    closed = [c for c in candles if c.t + interval_ms <= now_ms]
    forming = next((c for c in candles if c.t + interval_ms > now_ms and c.t <= now_ms), None)
    return closed, forming


def count_gaps(candles: list[Candle], interval_ms: int) -> int:
    return sum(1 for a, b in zip(candles, candles[1:]) if b.t - a.t != interval_ms)


class KrakenFuturesClient:
    def __init__(self, base_url: str, symbol: str, resolution: str, interval_ms: int,
                 timeout: float = 10.0, retries: int = 3,
                 session: Optional[requests.Session] = None,
                 clock=time.time, sleep=time.sleep):
        self.base_url = base_url.rstrip("/")
        self.symbol = symbol
        self.resolution = resolution
        self.interval_ms = interval_ms
        self.timeout = timeout
        self.retries = max(1, retries)
        self.session = session or requests.Session()
        self.clock = clock
        self.sleep = sleep

    @property
    def url(self) -> str:
        return f"{self.base_url}/api/charts/v1/trade/{self.symbol}/{self.resolution}"

    def fetch_candles(self, count: int) -> list[Candle]:
        now_s = int(self.clock())
        params = {"from": now_s - (count + 2) * (self.interval_ms // 1000), "to": now_s}
        last_err: Exception | None = None
        for attempt in range(self.retries):
            try:
                r = self.session.get(self.url, params=params, timeout=self.timeout)
                if r.status_code != 200:
                    raise ExchangeError(f"HTTP {r.status_code} da {self.url}")
                candles = parse_candles(r.json(), self.interval_ms)
                if not candles:
                    raise ExchangeError("nessuna candela restituita")
                # Se l'API tronca la finestra non possiamo sapere quale lato: rifiutiamo invece di indovinare.
                payload = r.json()
                if payload.get("more_candles") and candles[-1].t + 2 * self.interval_ms < now_s * 1000:
                    raise ExchangeError("risposta troncata: le candele più recenti mancano (more_candles=true)")
                return candles
            except ExchangeError as e:
                last_err = e
            except (requests.RequestException, ValueError) as e:
                last_err = ExchangeError(f"errore di rete/JSON: {e}")
            if attempt < self.retries - 1:
                self.sleep(min(0.5 * 2 ** attempt, 4.0))
        raise ExchangeError(str(last_err))
