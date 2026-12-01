"""Fixture di test.

ATTENZIONE: le candele sintetiche e il FakeClient esistono SOLO nei test (per poter verificare
la logica in modo deterministico, senza rete). Il codice di produzione non genera mai dati di mercato.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from rsi_bot.config import Config
from rsi_bot.database import Database
from rsi_bot.exchange import Candle, ExchangeError
from rsi_bot.main import Engine
from rsi_bot.rsi import rsi_wilder

INTERVAL = 1_800_000
T0 = 1_700_000_000_000 - (1_700_000_000_000 % INTERVAL)


def make_candles(closes, t0=T0, interval=INTERVAL):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append(Candle(t0 + i * interval, o, max(o, c) + 0.05, min(o, c) - 0.05, c, 100.0))
        prev = c
    return out


def build_path(kind):
    """Costruisce un percorso di chiusure con un ciclo RSI completo e restituisce
    (closes, i_zone, i_back, i_exit): primo indice in zona estrema, primo rientro, primo livello 50."""
    closes = [100 + (0.3 if i % 2 else -0.3) for i in range(30)]

    def r():
        return rsi_wilder(closes, 14)[-1]

    if kind == "short":
        while r() <= 72:
            closes.append(closes[-1] + 1.0)
        i_zone = len(closes) - 1
        while r() >= 70:
            closes.append(closes[-1] - 0.3)
        i_back = len(closes) - 1
        while r() > 50:
            closes.append(closes[-1] - 1.0)
    else:
        while r() >= 28:
            closes.append(closes[-1] - 1.0)
        i_zone = len(closes) - 1
        while r() <= 30:
            closes.append(closes[-1] + 0.3)
        i_back = len(closes) - 1
        while r() < 50:
            closes.append(closes[-1] + 1.0)
    i_exit = len(closes) - 1
    rs = rsi_wilder(closes, 14)
    assert rs[i_zone] is not None and rs[i_back] > 50 if kind == "short" else rs[i_back] < 50
    return closes, i_zone, i_back, i_exit


class FakeClient:
    def __init__(self):
        self.candles = []
        self.fail = False

    def fetch_candles(self, count):
        if self.fail:
            raise ExchangeError("rete non disponibile (test)")
        return list(self.candles)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def after_close(self, candle, extra_s=2):
        self.now = (candle.t + INTERVAL) / 1000 + extra_s


@pytest.fixture
def cfg():
    return Config(data_dir="unused", sl_enabled=False, max_daily_loss_pct=0)


@pytest.fixture
def db():
    d = Database(":memory:")
    yield d
    d.close()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def engine(cfg, db, client, clock):
    e = Engine(cfg, db, client, clock=clock)
    e.set_enabled(True)
    return e


def feed(engine, client, clock, candles, start, end):
    """Simula il passare del tempo: a ogni passo l'ultima candela appena chiusa."""
    for k in range(start, end + 1):
        client.candles = candles[: k + 1]
        clock.after_close(candles[k])
        engine.tick()
