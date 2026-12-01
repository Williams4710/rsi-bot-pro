"""RSI di Wilder (RMA), identico al calcolo standard di TradingView.

Questa è l'UNICA funzione RSI del progetto: la usano sia il motore operativo sia
(tramite lo snapshot salvato dal motore) la dashboard.
"""
from __future__ import annotations

from typing import Optional, Sequence


def _rsi_from_avgs(avg_gain: float, avg_loss: float) -> float:
    if avg_loss == 0:
        return 50.0 if avg_gain == 0 else 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def rsi_wilder(closes: Sequence[float], period: int = 14) -> list[Optional[float]]:
    """RSI per ogni chiusura. I primi `period` valori sono None (storico insufficiente).

    Il primo valore (indice `period`) usa la media semplice di guadagni/perdite dei primi
    `period` movimenti; i successivi usano lo smoothing di Wilder: (prev*(n-1)+x)/n.
    """
    if period < 1:
        raise ValueError("period deve essere >= 1")
    n = len(closes)
    out: list[Optional[float]] = [None] * n
    if n <= period:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += d if d > 0 else 0.0
        losses += -d if d < 0 else 0.0
    avg_g = gains / period
    avg_l = losses / period
    out[period] = _rsi_from_avgs(avg_g, avg_l)
    for i in range(period + 1, n):
        d = closes[i] - closes[i - 1]
        g = d if d > 0 else 0.0
        l = -d if d < 0 else 0.0
        avg_g = (avg_g * (period - 1) + g) / period
        avg_l = (avg_l * (period - 1) + l) / period
        out[i] = _rsi_from_avgs(avg_g, avg_l)
    return out
