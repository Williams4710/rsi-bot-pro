import numpy as np
import pandas as pd
import pytest

from rsi_bot.rsi import rsi_wilder

# Esempio di riferimento (StockCharts "RSI" / Wilder, periodo 14)
CLOSES = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03,
          45.61, 46.28, 46.28, 46.00, 46.03, 46.41, 46.22, 45.64, 46.21, 46.25, 45.71, 46.45,
          45.78, 45.35, 44.03, 44.18, 44.22, 44.57, 43.42, 42.66, 43.13]
EXPECTED = [70.53, 66.32, 66.55, 69.41, 66.36, 57.97, 62.93, 63.26, 56.06, 62.38,
            54.71, 50.42, 39.99, 41.46, 41.87, 45.46, 37.30, 33.08, 37.77]


def test_first_value_matches_hand_calculation():
    # media guadagni = 0.238571..., media perdite = 0.1 -> RS = 2.385714 -> RSI = 70.4641
    out = rsi_wilder(CLOSES, 14)
    assert all(v is None for v in out[:14])
    assert out[14] == pytest.approx(70.46413502, abs=1e-6)


def test_matches_published_wilder_example_within_rounding():
    # La tabella pubblicata arrotonda i passaggi intermedi: scarto atteso < 0.1
    out = rsi_wilder(CLOSES, 14)
    got = out[14:]
    assert len(got) == len(EXPECTED)
    assert got == pytest.approx(EXPECTED, abs=0.1)


def test_length_and_insufficient_history():
    assert rsi_wilder([1, 2, 3], 14) == [None, None, None]
    assert len(rsi_wilder(list(range(1, 40)), 14)) == 39


def test_extremes_and_flat():
    assert rsi_wilder(list(range(1, 30)), 14)[-1] == 100.0
    assert rsi_wilder(list(range(30, 1, -1)), 14)[-1] == 0.0
    assert rsi_wilder([5.0] * 30, 14)[-1] == 50.0


def test_bounds_random_walk():
    rng = np.random.default_rng(1)
    closes = (100 + rng.normal(0, 1, 2000).cumsum()).tolist()
    vals = [v for v in rsi_wilder(closes, 14) if v is not None]
    assert all(0 <= v <= 100 for v in vals)


def test_converges_to_pandas_rma_implementation():
    rng = np.random.default_rng(7)
    closes = pd.Series(100 + rng.normal(0, 1, 800).cumsum())
    d = closes.diff()
    up = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    ref = 100 - 100 / (1 + up / dn)
    mine = rsi_wilder(closes.tolist(), 14)
    assert mine[-1] == pytest.approx(ref.iloc[-1], abs=1e-4)
    assert mine[-50] == pytest.approx(ref.iloc[-50], abs=1e-3)
