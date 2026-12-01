import pytest

from rsi_bot.config import Config
from rsi_bot.database import Database
from rsi_bot.execution import Fill, PaperExecutor, LiveTradingDisabled, make_executor
from rsi_bot.position_manager import ClosePending, PositionManager, compute_pnl
from rsi_bot.risk_manager import RiskManager

NOW = 1_700_000_000_000


def pm_for(db, **kw):
    cfg = Config(sl_enabled=False, **kw)
    return PositionManager(db, PaperExecutor(cfg), RiskManager(cfg), cfg), cfg


def test_compute_pnl_net_of_fees():
    net, pct = compute_pnl("LONG", 600, 612, 1, 0.3, 0.3, 600)
    assert net == pytest.approx(11.4) and pct == pytest.approx(1.9)
    net, _ = compute_pnl("SHORT", 600, 612, 1, 0.3, 0.3, 600)
    assert net == pytest.approx(-12.6)


def test_open_and_close_roundtrip_with_slippage_and_fees(db):
    pm, cfg = pm_for(db, fee_rate=0.001, slippage_rate=0.001, size_value=50)
    t = pm.open_trade("LONG", 111, 500.0, 28.0, None, NOW)
    assert t["entry_price"] == pytest.approx(500.5)         # slippage sfavorevole
    assert t["fee_entry"] == pytest.approx(500.5 * t["qty"] * 0.001)
    assert db.get_open_trade()["id"] == t["id"]
    closed = pm.close_trade(t, "RSI_50", 520.0, 222, 51.0, NOW)
    assert closed["status"] == "CLOSED" and closed["exit_price"] == pytest.approx(519.48)
    expected = (519.48 - 500.5) * t["qty"] - t["fee_entry"] - closed["fee_exit"]
    assert closed["pnl"] == pytest.approx(expected)
    assert pm.balance() == pytest.approx(1000 + expected)


def test_duplicate_signal_and_second_open_position_rejected(db):
    pm, _ = pm_for(db)
    assert pm.open_trade("SHORT", 5, 500.0, 69, None, NOW) is not None
    assert pm.open_trade("SHORT", 5, 500.0, 69, None, NOW) is None     # stesso segnale
    assert pm.open_trade("LONG", 6, 500.0, 31, None, NOW) is None      # altra posizione già aperta


def test_database_enforces_single_open_position_even_bypassing_manager(db):
    pm, _ = pm_for(db)
    t = pm.open_trade("SHORT", 5, 500.0, 69, None, NOW)
    other = dict(t, id="X", signal_key="SHORT:999")
    assert db.insert_open_trade(other) is False


def test_same_signal_key_cannot_reopen_after_close(db):
    pm, _ = pm_for(db)
    t = pm.open_trade("SHORT", 5, 500.0, 69, None, NOW)
    pm.close_trade(t, "MANUAL", 500.0, 6, None, NOW)
    assert pm.open_trade("SHORT", 5, 500.0, 69, None, NOW) is None


def test_position_stays_open_if_close_not_confirmed(db):
    pm, cfg = pm_for(db)
    t = pm.open_trade("LONG", 1, 500.0, 29, None, NOW)

    class Unconfirmed(PaperExecutor):
        def close_position(self, side, qty, ref_price, ts_ms):
            return Fill("PENDING-1", ref_price, qty, 0.0, ts_ms, False)

    pm.executor = Unconfirmed(cfg)
    with pytest.raises(ClosePending):
        pm.close_trade(t, "MANUAL", 500.0, 2, None, NOW)
    assert db.get_open_trade() is not None and db.get_open_trade()["status"] == "OPEN"


def test_history_persists_after_restart(tmp_path):
    path = str(tmp_path / "x.db")
    d1 = Database(path)
    pm, _ = pm_for(d1)
    t = pm.open_trade("LONG", 1, 500.0, 29, None, NOW)
    d1.close()
    d2 = Database(path)
    assert d2.get_open_trade()["id"] == t["id"]                         # posizione recuperata
    pm2, _ = pm_for(d2)
    pm2.close_trade(d2.get_open_trade(), "RSI_50", 510.0, 2, 51, NOW)
    d2.close()
    d3 = Database(path)
    assert len(d3.list_trades("closed")) == 1 and d3.get_open_trade() is None


def test_filters(db):
    pm, _ = pm_for(db)
    t1 = pm.open_trade("LONG", 1, 500.0, 29, None, NOW); pm.close_trade(t1, "X", 520.0, 2, 51, NOW)   # vincente
    t2 = pm.open_trade("SHORT", 3, 500.0, 71, None, NOW); pm.close_trade(t2, "X", 520.0, 4, 49, NOW)  # perdente
    t3 = pm.open_trade("LONG", 5, 500.0, 29, None, NOW)
    n = lambda f: len(db.list_trades(f))
    assert (n("all"), n("open"), n("closed"), n("long"), n("short"), n("win"), n("loss")) == (3, 1, 2, 2, 1, 1, 1)
    with pytest.raises(ValueError):
        db.list_trades("boh")


def test_stats_profit_factor_winrate_drawdown(db):
    pm, cfg = pm_for(db, fee_rate=0, slippage_rate=0, size_value=100)   # 1000 USD, qty = 1000/prezzo
    for k, exit_px in enumerate([550, 450, 450, 600]):                  # +10%, -10%, -10%, +20% (su LONG da 500)
        t = pm.open_trade("LONG", 10 + k, 500.0, 29, None, NOW)
        pm.close_trade(t, "X", exit_px, 20 + k, 51, NOW)
    s = pm.stats()
    assert s["trades_closed"] == 4 and s["wins"] == 2 and s["losses"] == 2
    assert s["win_rate"] == pytest.approx(50)
    # saldo: 1000 -> 1100 -> 990 -> 891 -> 1069.2 ; profitti 100+178.2... verifichiamo coerenza interna
    assert s["net_pnl"] == pytest.approx(s["total_profit"] + s["total_loss"])
    assert s["profit_factor"] == pytest.approx(s["total_profit"] / -s["total_loss"])
    assert s["max_drawdown"] == pytest.approx(1100 - 891)
    assert s["max_drawdown_pct"] == pytest.approx((1100 - 891) / 1100 * 100)
    assert s["balance"] == pytest.approx(1000 + s["net_pnl"])


def test_unrealized_separate_from_realized(db):
    pm, _ = pm_for(db, fee_rate=0, slippage_rate=0)
    pm.open_trade("LONG", 1, 500.0, 29, None, NOW)
    s = pm.stats(price=510.0)
    assert s["net_pnl"] == 0 and s["unrealized_pnl"] > 0
    assert s["equity"] == pytest.approx(s["balance"] + s["unrealized_pnl"])
    assert s["trades_total"] == 1 and s["trades_closed"] == 0


def test_live_mode_is_not_available():
    from dataclasses import replace
    from rsi_bot.execution import LiveExecutor
    with pytest.raises(LiveTradingDisabled):
        make_executor(replace(Config(), mode="LIVE"))
    with pytest.raises(LiveTradingDisabled):
        LiveExecutor()
    assert make_executor(Config()).mode == "PAPER"
