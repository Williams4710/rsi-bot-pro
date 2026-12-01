from rsi_bot.config import Config
from rsi_bot.strategy import RsiStrategy, StrategyState


def run(seq):
    s, st = RsiStrategy(Config()), StrategyState()
    return [s.advance(st, r)[0] for r in seq], st


def test_short_signal_only_when_rsi_returns_below_70():
    sig, _ = run([55, 68, 72, 75, 71, 69, 60])
    assert sig == [None, None, None, None, None, "SHORT", None]


def test_long_signal_only_when_rsi_returns_above_30():
    sig, _ = run([45, 32, 28, 25, 29, 31, 40])
    assert sig == [None, None, None, None, None, "LONG", None]


def test_no_multiple_entries_while_rsi_stays_in_extreme_zone():
    sig, _ = run([72, 74, 76, 78, 80])
    assert sig == [None] * 5


def test_one_entry_per_extreme_event_even_if_rsi_oscillates_around_70():
    # sale, rientra (SHORT), risale sopra 70 senza nuovo ciclo completo? Sì: nuova zona => nuovo ciclo
    sig, st = run([72, 69, 68, 67, 66])
    assert sig.count("SHORT") == 1
    assert st.armed_short is False


def test_exact_70_and_30_do_not_trigger_anything():
    sig, st = run([72, 70.0, 70.0, 30.0 + 40])
    assert sig == [None, None, None, None]
    assert st.armed_short is True            # ancora armato: 70 esatto non è "sotto 70"
    sig, st = run([28, 30.0, 30.0])
    assert sig == [None, None, None] and st.armed_long is True


def test_exit_levels_use_rsi_50():
    s = RsiStrategy(Config())
    assert s.exit_signal("SHORT", 50.0) and s.exit_signal("SHORT", 49.9) and not s.exit_signal("SHORT", 50.1)
    assert s.exit_signal("LONG", 50.0) and s.exit_signal("LONG", 51) and not s.exit_signal("LONG", 49.9)


def test_reset_cycle_requires_a_new_extreme_before_reentry():
    s, st = RsiStrategy(Config()), StrategyState()
    s.advance(st, 75)
    st.reset_cycle()                         # dopo una chiusura
    assert s.advance(st, 69)[0] is None      # niente ingresso: serve un nuovo ciclo estremo
    s.advance(st, 71)
    assert s.advance(st, 69)[0] == "SHORT"


def test_state_roundtrip():
    st = StrategyState(True, False, 123)
    assert StrategyState.from_dict(st.to_dict()) == st
    assert StrategyState.from_dict(None) == StrategyState()


def test_zone_events_are_reported_once():
    s, st = RsiStrategy(Config()), StrategyState()
    assert s.advance(st, 72)[1] == ["ZONA_IPERCOMPRATA_REGISTRATA"]
    assert s.advance(st, 75)[1] == []
