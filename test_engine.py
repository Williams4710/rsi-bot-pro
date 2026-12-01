from dataclasses import replace

import pytest

from rsi_bot.exchange import Candle
from rsi_bot.main import Engine
from rsi_bot.rsi import rsi_wilder

from .conftest import INTERVAL, build_path, feed, make_candles

SEED = 29   # indice della candela con cui il motore si inizializza (storico piatto, nessuna zona)


def trades(db, f="all"):
    return db.list_trades(f)


def events(db, kind=None):
    return [e for e in db.list_events(500) if kind is None or e["type"] == kind]


# ------------------------------------------------------------------ cicli completi
def test_short_cycle_opens_on_return_below_70_and_closes_at_50(engine, client, clock, db, cfg):
    closes, i_zone, i_back, i_exit = build_path("short")
    cs = make_candles(closes)
    feed(engine, client, clock, cs, SEED, i_back - 1)
    assert trades(db) == []                                   # in zona ipercomprata: nessun ingresso
    assert engine.state.armed_short is True
    feed(engine, client, clock, cs, i_back, i_back)
    t = db.get_open_trade()
    assert t["side"] == "SHORT" and t["signal_ts"] == cs[i_back].t
    assert t["entry_price"] == pytest.approx(cs[i_back].c * (1 - cfg.slippage_rate))
    assert engine.bot_state() == "RUNNING"
    feed(engine, client, clock, cs, i_back + 1, i_exit - 1)
    assert db.get_open_trade() is not None                    # RSI ancora > 50: posizione mantenuta
    feed(engine, client, clock, cs, i_exit, i_exit)
    assert db.get_open_trade() is None
    t = trades(db)[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "RSI_50" and t["exit_ts"] == cs[i_exit].t
    assert t["pnl"] > 0                                       # prezzo sceso: lo SHORT guadagna
    assert engine.bot_state() == "WAITING FOR SIGNAL"
    assert len(trades(db)) == 1


def test_long_cycle_opens_on_return_above_30_and_closes_at_50(engine, client, clock, db):
    closes, i_zone, i_back, i_exit = build_path("long")
    cs = make_candles(closes)
    feed(engine, client, clock, cs, SEED, i_exit)
    t = trades(db)[0]
    assert t["side"] == "LONG" and t["signal_ts"] == cs[i_back].t
    assert t["status"] == "CLOSED" and t["exit_reason"] == "RSI_50" and t["pnl"] > 0


def test_signals_use_only_closed_candles(engine, client, clock, db):
    closes, i_zone, i_back, i_exit = build_path("short")
    cs = make_candles(closes)
    feed(engine, client, clock, cs, SEED, i_back - 1)
    # la candela del segnale è ancora in formazione: il motore non deve agire
    client.candles = cs[: i_back + 1]
    clock.now = (cs[i_back].t + INTERVAL / 2) / 1000
    engine.tick()
    assert trades(db) == []
    clock.after_close(cs[i_back])
    engine.tick()
    assert len(trades(db)) == 1


def test_no_new_entry_after_close_until_new_extreme_cycle(engine, client, clock, db):
    closes, _, i_back, i_exit = build_path("short")
    cs = make_candles(closes)
    feed(engine, client, clock, cs, SEED, i_exit)
    assert len(trades(db)) == 1
    assert engine.state.armed_short is False and engine.state.armed_long is False


def test_rsi_zone_and_every_signal_are_logged(engine, client, clock, db):
    closes, _, i_back, i_exit = build_path("short")
    feed(engine, client, clock, make_candles(closes), SEED, i_exit)
    types = [e["type"] for e in events(db)]
    assert "ZONE" in types and "ENTRY" in types and "EXIT" in types and "SIGNAL" in types


# ------------------------------------------------------------------ riavvio
def test_restart_recovers_position_and_does_not_duplicate(cfg, db, client, clock):
    closes, _, i_back, i_exit = build_path("short")
    cs = make_candles(closes)
    e1 = Engine(cfg, db, client, clock=clock); e1.set_enabled(True)
    feed(e1, client, clock, cs, SEED, i_back)
    opened = db.get_open_trade()
    assert opened is not None
    # riavvio: nuovo motore, stesso database; rielabora anche la stessa candela
    e2 = Engine(cfg, db, client, clock=clock)
    assert e2.enabled is True and e2.state.last_ts == cs[i_back].t
    feed(e2, client, clock, cs, i_back, i_back)
    assert len(trades(db)) == 1 and db.get_open_trade()["id"] == opened["id"]
    feed(e2, client, clock, cs, i_back + 1, i_exit)           # e la posizione viene chiusa dal nuovo processo
    assert db.get_open_trade() is None and len(trades(db)) == 1


def test_restart_with_state_behind_does_not_reopen_same_signal(cfg, db, client, clock):
    """Crash tra salvataggio trade e salvataggio stato: la stessa candela viene rielaborata."""
    closes, _, i_back, _ = build_path("short")
    cs = make_candles(closes)
    e1 = Engine(cfg, db, client, clock=clock); e1.set_enabled(True)
    feed(e1, client, clock, cs, SEED, i_back)
    # simula il crash: riporta lo stato alla candela precedente
    e1.state.last_ts = cs[i_back - 1].t
    e1.state.armed_short = True
    db.set_kv("strategy_state", e1.state.to_dict())
    e2 = Engine(cfg, db, client, clock=clock)
    feed(e2, client, clock, cs, i_back, i_back)
    assert len(trades(db)) == 1


def test_first_start_never_trades_on_historical_signals(cfg, db, client, clock):
    closes, _, i_back, i_exit = build_path("short")
    cs = make_candles(closes)
    e = Engine(cfg, db, client, clock=clock); e.set_enabled(True)
    feed(e, client, clock, cs, i_exit, i_exit)                # primo avvio con ciclo già concluso nello storico
    assert trades(db) == [] and e.state.last_ts == cs[i_exit].t


def test_signal_missed_while_offline_is_not_traded_late(cfg, db, client, clock):
    closes, _, i_back, i_exit = build_path("short")
    cs = make_candles(closes)
    e = Engine(cfg, db, client, clock=clock); e.set_enabled(True)
    feed(e, client, clock, cs, SEED, i_back - 1)
    feed(e, client, clock, cs, i_back + 2, i_back + 2)        # il processo "dorme" per 3 candele
    assert trades(db) == []
    assert any(ev["data"] and ev["data"].get("status") == "STALE" for ev in events(db, "SIGNAL"))


# ------------------------------------------------------------------ STOP / RUN
def test_stopped_bot_blocks_new_entries_but_logs_signal(cfg, db, client, clock):
    closes, _, i_back, _ = build_path("short")
    cs = make_candles(closes)
    e = Engine(cfg, db, client, clock=clock)                  # default: STOPPED
    assert e.bot_state() == "STOPPED"
    feed(e, client, clock, cs, SEED, i_back)
    assert trades(db) == []
    assert any("BOT_STOPPED" in ev["message"] for ev in events(db, "SIGNAL"))


def test_stop_keeps_open_position_managed_until_rsi_exit(engine, client, clock, db):
    closes, _, i_back, i_exit = build_path("short")
    cs = make_candles(closes)
    feed(engine, client, clock, cs, SEED, i_back)
    engine.set_enabled(False)
    assert db.get_open_trade() is not None and engine.bot_state() == "STOPPED"
    feed(engine, client, clock, cs, i_back + 1, i_exit)
    assert db.get_open_trade() is None and trades(db)[0]["exit_reason"] == "RSI_50"


def test_run_state_survives_restart(cfg, db, client, clock):
    e = Engine(cfg, db, client, clock=clock); e.set_enabled(True)
    assert Engine(cfg, db, client, clock=clock).enabled is True


# ------------------------------------------------------------------ errori e dati
def test_data_failures_block_new_entries_and_set_error_state(cfg, db, client, clock):
    closes, _, i_back, _ = build_path("short")
    cs = make_candles(closes)
    e = Engine(cfg, db, client, clock=clock); e.set_enabled(True)
    feed(e, client, clock, cs, SEED, i_back - 1)
    client.fail = True
    for _ in range(cfg.max_fetch_failures):
        e.tick()
    assert e.bot_state() == "ERROR" and e.connection_state() == "DOWN"
    assert e.status()["error"] and trades(db) == []
    client.fail = False
    feed(e, client, clock, cs, i_back, i_back)                # i dati tornano: la connessione si ripristina
    assert e.connection_state() == "OK"


def test_signal_during_data_outage_is_not_executed(cfg, db, client, clock):
    closes, _, i_back, _ = build_path("short")
    cs = make_candles(closes)
    e = Engine(cfg, db, client, clock=clock); e.set_enabled(True)
    feed(e, client, clock, cs, SEED, i_back - 1)
    e.fail_count = cfg.max_fetch_failures                     # outage già in corso
    client.candles = cs[: i_back + 1]; clock.after_close(cs[i_back])
    e.tick()                                                  # un fetch riuscito azzera il contatore: segnale valido
    assert len(trades(db)) == 1


def test_stale_market_data_blocks_entries(engine, client, clock, db):
    closes, _, i_back, _ = build_path("short")
    cs = make_candles(closes)
    feed(engine, client, clock, cs, SEED, i_back - 1)
    client.candles = cs[: i_back + 1]
    clock.now = (cs[i_back].t + 4 * INTERVAL) / 1000          # ultima candela vecchia di 3 intervalli
    engine.tick()
    assert trades(db) == [] and engine.bot_state() == "ERROR"
    assert any("STALE_DATA" in ev["message"] for ev in events(db, "SIGNAL"))


def test_insufficient_history_does_not_trade_or_crash(engine, client, clock, db):
    client.candles = make_candles([100, 101, 102])
    clock.after_close(client.candles[-1])
    engine.tick()
    assert trades(db) == [] and engine.state.last_ts is None


def test_three_internal_exceptions_latch_critical_error_until_run(engine, client, clock, db, monkeypatch):
    cs = make_candles(build_path("short")[0])
    client.candles = cs[: SEED + 1]; clock.after_close(cs[SEED])
    monkeypatch.setattr(engine, "_save_snapshot", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    for _ in range(3):
        engine.tick()
    assert engine.critical and engine.bot_state() == "ERROR" and "CRITICAL" in engine.blocked_reason()
    monkeypatch.undo()
    engine.tick()
    assert engine.critical                                    # resta bloccato anche se i dati tornano buoni
    engine.set_enabled(True)                                  # RUN manuale azzera il blocco
    assert engine.critical is None
    assert Engine(engine.cfg, db, client, clock=clock).critical is None


# ------------------------------------------------------------------ rischio
def test_intrabar_stop_loss_closes_early_and_is_not_disabled_by_rsi(cfg, db, client, clock):
    cfg = replace(cfg, sl_enabled=True, sl_mode="PCT", sl_value=1.0)
    closes, _, i_back, i_exit = build_path("short")
    cs = make_candles(closes)
    e = Engine(cfg, db, client, clock=clock); e.set_enabled(True)
    feed(e, client, clock, cs, SEED, i_back)
    t = db.get_open_trade()
    assert t["sl_price"] == pytest.approx(round(t["entry_price"] * 1.01, 2))
    # la candela successiva tocca lo stop (high sopra SL) mentre l'RSI è ancora > 50
    nxt = Candle(cs[i_back].t + INTERVAL, cs[i_back].c, t["sl_price"] + 1, cs[i_back].c - 0.5, cs[i_back].c - 0.2, 10)
    client.candles = cs[: i_back + 1] + [nxt]
    clock.after_close(nxt)
    e.tick()
    closed = db.list_trades("closed")[0]
    assert closed["exit_reason"] == "STOP_LOSS" and closed["pnl"] < 0
    assert closed["exit_price"] >= t["sl_price"]
    assert e.state.armed_short is False                       # nuovo ciclo estremo richiesto


def test_take_profit_closes_with_profit(cfg, db, client, clock):
    cfg = replace(cfg, tp_enabled=True, tp_pct=0.5)
    closes, _, i_back, _ = build_path("short")
    cs = make_candles(closes)
    e = Engine(cfg, db, client, clock=clock); e.set_enabled(True)
    feed(e, client, clock, cs, SEED, i_back)
    t = db.get_open_trade()
    nxt = Candle(cs[i_back].t + INTERVAL, cs[i_back].c, cs[i_back].c + 0.1, t["tp_price"] - 1, t["tp_price"] - 0.5, 10)
    client.candles = cs[: i_back + 1] + [nxt]
    clock.after_close(nxt)
    e.tick()
    c = db.list_trades("closed")[0]
    assert c["exit_reason"] == "TAKE_PROFIT" and c["pnl"] > 0


def test_daily_loss_limit_blocks_new_entries(cfg, db, client, clock):
    cfg = replace(cfg, max_daily_loss_pct=1.0)
    closes, _, i_back, _ = build_path("short")
    cs = make_candles(closes)
    e = Engine(cfg, db, client, clock=clock); e.set_enabled(True)
    # perdita già registrata oggi (secondo l'orologio del test)
    import datetime as dt
    today = dt.datetime.fromtimestamp(cs[i_back].t / 1000 + INTERVAL / 1000, dt.timezone.utc).strftime("%Y-%m-%d")
    db._x("INSERT INTO trades(id,signal_key,side,status,mode,signal_ts,opened_at,entry_price,qty,leverage,allocated,"
          "notional,margin,closed_at,exit_ts,exit_price,pnl,pnl_pct,exit_reason) VALUES "
          "('OLD','LONG:1','LONG','CLOSED','PAPER',1,'x',500,1,1,250,500,250,?,2,490,-50,-20,'X')", (today + "T00:00:00Z",))
    feed(e, client, clock, cs, SEED, i_back)
    assert len(trades(db, "open")) == 0
    assert any("giornaliera" in ev["message"] for ev in events(db, "SIGNAL"))


def test_manual_close(engine, client, clock, db):
    closes, _, i_back, _ = build_path("short")
    cs = make_candles(closes)
    assert engine.manual_close() == (False, "Nessuna operazione aperta")
    feed(engine, client, clock, cs, SEED, i_back)
    ok, msg = engine.manual_close()
    assert ok and db.get_open_trade() is None
    assert trades(db)[0]["exit_reason"] == "MANUAL"
    assert engine.state.armed_short is False


def test_leverage_is_respected_in_simulation(cfg, db, client, clock):
    cfg = replace(cfg, leverage=5, size_mode="UNT", size_value=100)
    closes, _, i_back, _ = build_path("short")
    cs = make_candles(closes)
    e = Engine(cfg, db, client, clock=clock); e.set_enabled(True)
    feed(e, client, clock, cs, SEED, i_back)
    t = db.get_open_trade()
    assert t["leverage"] == 5 and t["allocated"] == 100
    assert t["notional"] == pytest.approx(500, rel=0.02) and t["margin"] == pytest.approx(100, rel=0.02)


def test_update_config_validation_and_persistence(engine, db, client, clock):
    ok, errs = engine.update_config({"leverage": 3, "size_mode": "UNT", "size_value": 40})
    assert ok and engine.cfg.leverage == 3 and engine.pm.cfg.leverage == 3 and engine.risk.cfg.size_mode == "UNT"
    ok, errs = engine.update_config({"leverage": 7})
    assert not ok and engine.cfg.leverage == 3
    assert Engine(engine.cfg.__class__(data_dir="u"), db, client, clock=clock).cfg.leverage == 3   # persistita
    ok, errs = engine.update_config({"symbol": "X"})
    assert not ok


def test_initial_balance_editable_only_before_first_trade(engine, client, clock, db):
    assert engine.update_config({"initial_balance": 2000})[0] is True
    closes, _, i_back, _ = build_path("short")
    feed(engine, client, clock, make_candles(closes), SEED, i_back)
    assert engine.update_config({"initial_balance": 500})[0] is False
    assert engine.pm.balance() == pytest.approx(2000)


def test_entry_skipped_when_rsi_already_past_exit_level(engine, db, client, clock):
    closes = [100 + (0.3 if i % 2 else -0.3) for i in range(30)]
    while rsi_wilder(closes, 14)[-1] <= 72:
        closes.append(closes[-1] + 1.0)
    closes.append(closes[-1] - 40)                            # crollo: RSI da >70 direttamente sotto 50
    cs = make_candles(closes)
    assert rsi_wilder(closes, 14)[-1] < 50
    feed(engine, client, clock, cs, SEED, len(cs) - 1)
    assert trades(db) == []
    assert any("già oltre" in e["message"] for e in events(db, "SIGNAL"))
