"""Test completo in PAPER TRADING su una serie SINTETICA lunga (non dati Kraken).

Verifica le invarianti del sistema su molti cicli RSI e che un'esecuzione con riavvii ripetuti
produca ESATTAMENTE le stesse operazioni di un'esecuzione continua.
"""
from dataclasses import replace

import numpy as np
import pytest

from rsi_bot.config import Config
from rsi_bot.database import Database
from rsi_bot.exchange import Candle
from rsi_bot.main import Engine
from rsi_bot.rsi import rsi_wilder

from .conftest import INTERVAL, T0, Clock, FakeClient


def synthetic_candles(n=1500, seed=11):
    rng = np.random.default_rng(seed)
    closes = 500 * np.exp(np.cumsum(rng.normal(0, 0.012, n)))
    out, prev = [], 500.0
    for i, c in enumerate(closes):
        o = prev
        up, dn = abs(rng.normal(0, 0.004)), abs(rng.normal(0, 0.004))
        out.append(Candle(T0 + i * INTERVAL, o, max(o, c) * (1 + up), min(o, c) * (1 - dn), float(c), 100.0))
        prev = float(c)
    return out


def sim_cfg():
    return Config(data_dir="unused", sl_enabled=True, sl_mode="PCT", sl_value=3.0, tp_enabled=False,
                  leverage=3, size_mode="PCR", size_value=25, max_daily_loss_pct=0)


def run(candles, restart_every=None, check_invariants=False):
    db, client, clock = Database(":memory:"), FakeClient(), Clock()
    eng = Engine(sim_cfg(), db, client, clock=clock)
    eng.set_enabled(True)
    for k in range(60, len(candles)):
        if restart_every and (k % restart_every == 0):
            eng = Engine(sim_cfg(), db, client, clock=clock)          # riavvio: stesso database
        client.candles = candles[: k + 1]
        clock.after_close(candles[k])
        eng.tick()
        if check_invariants:
            n_open = db._q("SELECT COUNT(*) AS n FROM trades WHERE status='OPEN'")[0]["n"]
            assert n_open <= 1
    return db, eng


def signature(db):
    return [(t["side"], t["signal_ts"], round(t["entry_price"], 8), t["exit_ts"], t["exit_reason"],
             round(t["pnl"], 8) if t["pnl"] is not None else None)
            for t in sorted(db.list_trades("all"), key=lambda t: (t["signal_ts"], t["side"]))]


@pytest.fixture(scope="module")
def candles():
    return synthetic_candles()


@pytest.fixture(scope="module")
def result(candles):
    return run(candles, check_invariants=True)


def test_enough_activity_to_be_meaningful(result):
    db, _ = result
    ts = db.list_trades("all")
    assert len(ts) >= 8
    assert {t["side"] for t in ts} == {"LONG", "SHORT"}
    reasons = {t["exit_reason"] for t in ts if t["status"] == "CLOSED"}
    assert "RSI_50" in reasons and "STOP_LOSS" in reasons


def test_entries_follow_the_rsi_rules(result, candles):
    db, _ = result
    rsi = rsi_wilder([c.c for c in candles], 14)
    idx = {c.t: i for i, c in enumerate(candles)}
    for t in db.list_trades("all"):
        i = idx[t["signal_ts"]]
        if t["side"] == "SHORT":
            assert rsi[i] < 70 and rsi[i - 1] >= 70 or any(rsi[j] > 70 for j in range(max(0, i - 40), i))
            assert rsi[i] > 50
        else:
            assert rsi[i] > 30 and rsi[i - 1] <= 30 or any(rsi[j] < 30 for j in range(max(0, i - 40), i))
            assert rsi[i] < 50


def test_every_rsi_exit_happened_at_the_50_level(result, candles):
    db, _ = result
    rsi = rsi_wilder([c.c for c in candles], 14)
    idx = {c.t: i for i, c in enumerate(candles)}
    n = 0
    for t in db.list_trades("closed"):
        if t["exit_reason"] == "RSI_50":
            r = rsi[idx[t["exit_ts"]]]
            assert (r <= 50) if t["side"] == "SHORT" else (r >= 50)
            n += 1
    assert n >= 3


def test_one_position_at_a_time_and_non_overlapping(result):
    db, _ = result
    closed = sorted(db.list_trades("closed"), key=lambda t: t["signal_ts"])
    for a, b in zip(closed, closed[1:]):
        assert a["exit_ts"] <= b["signal_ts"]        # la successiva non si apre prima della chiusura


def test_after_a_close_a_new_extreme_cycle_is_required(result, candles):
    db, _ = result
    rsi = rsi_wilder([c.c for c in candles], 14)
    idx = {c.t: i for i, c in enumerate(candles)}
    closed = sorted(db.list_trades("closed"), key=lambda t: t["signal_ts"])
    for a, b in zip(closed, closed[1:]):
        lo, hi = idx[a["exit_ts"]], idx[b["signal_ts"]]
        # Tra la chiusura e il nuovo ingresso l'RSI deve aver (ri)toccato la zona estrema. La finestra include
        # la candela di uscita: dopo uno Stop Loss intrabar la sua chiusura può già aprire un nuovo ciclo.
        window = [v for v in rsi[lo:hi] if v is not None]
        need = (lambda v: v > 70) if b["side"] == "SHORT" else (lambda v: v < 30)
        assert any(need(v) for v in window), (a["id"], b["id"])


def test_accounting_is_consistent(result):
    db, eng = result
    s = eng.pm.stats(eng.last_price)
    closed = db.list_trades("closed")
    assert s["balance"] == pytest.approx(1000 + sum(t["pnl"] for t in closed))
    assert s["net_pnl"] == pytest.approx(s["total_profit"] + s["total_loss"])
    assert s["wins"] + s["losses"] <= s["trades_closed"]
    assert s["trades_total"] == len(db.list_trades("all"))
    ids = [t["id"] for t in db.list_trades("all")]
    assert len(ids) == len(set(ids))
    for t in closed:
        g = (t["exit_price"] - t["entry_price"]) * t["qty"] * (1 if t["side"] == "LONG" else -1)
        assert t["pnl"] == pytest.approx(g - t["fee_entry"] - t["fee_exit"])
        assert t["margin"] == pytest.approx(t["notional"] / t["leverage"])
        assert t["leverage"] == 3


def test_restarts_every_n_candles_do_not_change_results(candles, result):
    base, _ = result
    for every in (7, 40):
        db, _ = run(candles, restart_every=every)
        assert signature(db) == signature(base), f"risultati diversi con riavvii ogni {every} candele"
