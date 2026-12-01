import pytest

from rsi_bot.config import Config
from rsi_bot.exchange import Candle
from rsi_bot.risk_manager import RiskManager, RiskReject, atr_wilder


def rm(**kw):
    return RiskManager(Config(**kw))


def test_pcr_example_from_spec():
    s = rm(size_mode="PCR", size_value=25, leverage=1).size_order(1000, 500)
    assert s.allocated == pytest.approx(250)
    assert s.notional == pytest.approx(250, rel=0.01)
    assert s.margin == pytest.approx(250, rel=0.01)


def test_unt_is_fixed_amount_not_percentage():
    s = rm(size_mode="UNT", size_value=25, leverage=1).size_order(1000, 500)
    assert s.allocated == pytest.approx(25)
    assert s.notional == pytest.approx(25, rel=0.05)


def test_leverage_multiplies_exposure_not_allocated_capital():
    s = rm(size_mode="PCR", size_value=25, leverage=5).size_order(1000, 600)
    assert s.allocated == pytest.approx(250)
    assert s.notional == pytest.approx(1250, rel=0.01)
    assert s.margin == pytest.approx(s.notional / 5)
    assert s.margin == pytest.approx(250, rel=0.01)
    assert s.qty == pytest.approx(2.08)


def test_quantity_floored_to_lot_step():
    s = rm(size_mode="UNT", size_value=100, leverage=1).size_order(1000, 333.33)
    assert s.qty == pytest.approx(0.3)     # 0.30000... arrotondato per difetto al lotto 0.01


def test_rejections():
    with pytest.raises(RiskReject):
        rm(size_mode="UNT", size_value=2000).size_order(1000, 500)      # più del saldo
    with pytest.raises(RiskReject):
        rm(size_mode="UNT", size_value=1).size_order(1000, 5000)        # sotto il lotto minimo
    with pytest.raises(RiskReject):
        rm().size_order(0, 500)


def test_stop_loss_percentage_and_take_profit():
    r = rm(sl_enabled=True, sl_mode="PCT", sl_value=2, tp_enabled=True, tp_pct=4)
    assert r.stop_prices("LONG", 600, None) == (588.0, 624.0)
    assert r.stop_prices("SHORT", 600, None) == (612.0, 576.0)


def test_stop_loss_disabled_and_tp_optional():
    assert rm(sl_enabled=False, tp_enabled=False).stop_prices("LONG", 600, None) == (None, None)


def test_stop_loss_atr_mode():
    r = rm(sl_enabled=True, sl_mode="ATR", sl_value=2)
    assert r.stop_prices("LONG", 600, 5.0)[0] == 590.0
    assert r.stop_prices("SHORT", 600, 5.0)[0] == 610.0
    with pytest.raises(RiskReject):
        r.stop_prices("LONG", 600, None)


def test_atr_wilder_known_values():
    cs = [Candle(i, 10, 11, 9, 10, 1) for i in range(20)]
    assert atr_wilder(cs, 14) == pytest.approx(2.0)
    assert atr_wilder(cs[:5], 14) is None


def trade(side="LONG", sl=None, tp=None, liq=None):
    return {"side": side, "sl_price": sl, "tp_price": tp, "liq_price": liq}


def c(t, o, h, l, cl=None):
    return Candle(t, o, h, l, cl or o, 1)


def test_intrabar_stop_loss_long_and_short():
    r = rm()
    d = r.check_intrabar(trade("LONG", sl=95), [c(1, 100, 101, 99), c(2, 99, 100, 94)])
    assert (d.reason, d.price, d.candle_ts) == ("STOP_LOSS", 95, 2)
    d = r.check_intrabar(trade("SHORT", sl=105), [c(1, 100, 106, 99)])
    assert (d.reason, d.price) == ("STOP_LOSS", 105)


def test_intrabar_take_profit_and_prudent_priority_when_both_hit():
    r = rm()
    assert r.check_intrabar(trade("LONG", sl=95, tp=110), [c(1, 100, 111, 99)]).reason == "TAKE_PROFIT"
    assert r.check_intrabar(trade("LONG", sl=95, tp=110), [c(1, 100, 111, 94)]).reason == "STOP_LOSS"


def test_intrabar_gap_fills_at_open_not_at_stop():
    d = rm().check_intrabar(trade("LONG", sl=95), [c(1, 90, 92, 89)])
    assert d.price == 90


def test_intrabar_no_trigger_returns_none():
    assert rm().check_intrabar(trade("LONG", sl=95, tp=110), [c(1, 100, 105, 97)]) is None


def test_liquidation_price_and_priority_over_wider_stop():
    liq = RiskManager.liquidation_price("LONG", 600, 10, 600)   # 10x: margine 600 su nozionale 6000
    assert liq == pytest.approx(540)
    d = rm().check_intrabar(trade("LONG", sl=480, liq=liq), [c(1, 600, 601, 530)])
    assert d.reason == "LIQUIDATION"
    assert RiskManager.liquidation_price("SHORT", 600, 10, 600) == pytest.approx(660)


def test_loss_controls():
    r = rm(max_daily_loss_pct=10, max_consecutive_losses=3)
    assert r.can_open(950, -50, 0) is None                     # -5% < 10%
    assert "giornaliera" in r.can_open(890, -110, 0)           # saldo iniziale giorno 1000, -11%
    assert "consecutive" in r.can_open(1000, 0, 3)
    assert rm(max_daily_loss_pct=0, max_consecutive_losses=0).can_open(1, -999, 99) is None
