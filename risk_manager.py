"""Gestione del rischio, separata dalla logica RSI.

- dimensionamento (PCR / UNT) e leva
- Stop Loss (% o ATR) e Take Profit opzionale
- liquidazione simulata (perdita >= margine)
- controllo perdite (perdita giornaliera massima, perdite consecutive)

L'ATR è usato SOLO per calcolare la distanza dello Stop Loss, mai per generare segnali.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Sequence

from .config import Config
from .exchange import Candle


class RiskReject(Exception):
    """Ordine rifiutato dal risk manager (motivo nel messaggio)."""


@dataclass(frozen=True)
class OrderSize:
    allocated: float   # capitale allocato richiesto (PCR: % del saldo, UNT: importo fisso)
    leverage: int
    notional: float    # esposizione nozionale effettiva = qty * prezzo
    margin: float      # margine utilizzato = nozionale / leva
    qty: float         # quantità in BNB (arrotondata per difetto al lotto)


@dataclass(frozen=True)
class ExitDecision:
    reason: str        # STOP_LOSS | TAKE_PROFIT | LIQUIDATION
    price: float
    candle_ts: int


def floor_to_step(x: float, step: float) -> float:
    return round(math.floor(x / step + 1e-9) * step, 8)


def round_to_tick(x: float, tick: float) -> float:
    return round(round(x / tick) * tick, 8)


def atr_wilder(candles: Sequence[Candle], period: int = 14) -> Optional[float]:
    """Average True Range di Wilder sull'ultima candela, None se lo storico non basta."""
    if len(candles) < period + 1:
        return None
    trs = []
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        trs.append(max(c.h - c.l, abs(c.h - p.c), abs(c.l - p.c)))
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


class RiskManager:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    # ---- dimensionamento -------------------------------------------------
    def size_order(self, balance: float, price: float) -> OrderSize:
        c = self.cfg
        if balance <= 0:
            raise RiskReject("saldo non positivo")
        if price <= 0:
            raise RiskReject("prezzo non valido")
        allocated = balance * c.size_value / 100.0 if c.size_mode == "PCR" else c.size_value
        if allocated > balance + 1e-9:
            raise RiskReject(f"capitale richiesto ({allocated:.2f}) superiore al saldo ({balance:.2f})")
        notional_target = allocated * c.leverage
        qty = floor_to_step(notional_target / price, c.qty_step)
        if qty < c.qty_step:
            raise RiskReject("ordine sotto il lotto minimo")
        notional = qty * price
        return OrderSize(allocated, c.leverage, notional, notional / c.leverage, qty)

    # ---- stop / take profit / liquidazione -------------------------------
    def stop_prices(self, side: str, entry: float, atr: Optional[float]) -> tuple[Optional[float], Optional[float]]:
        c = self.cfg
        sign = 1 if side == "LONG" else -1
        sl = tp = None
        if c.sl_enabled:
            if c.sl_mode == "PCT":
                dist = entry * c.sl_value / 100.0
            else:
                if atr is None:
                    raise RiskReject("ATR non disponibile per lo Stop Loss")
                dist = atr * c.sl_value
            sl = entry - sign * dist
            if sl <= 0:
                raise RiskReject("Stop Loss non valido (prezzo <= 0)")
            sl = round_to_tick(sl, c.price_tick)
        if c.tp_enabled:
            tp = round_to_tick(entry + sign * entry * c.tp_pct / 100.0, c.price_tick)
        return sl, tp

    @staticmethod
    def liquidation_price(side: str, entry: float, qty: float, margin: float) -> float:
        """Prezzo a cui la perdita eguaglia il margine (SIMULAZIONE: nessun margine di mantenimento Kraken)."""
        dist = margin / qty
        return max(entry - dist, 0.0) if side == "LONG" else entry + dist

    def check_intrabar(self, trade: dict, candles: Sequence[Candle]) -> Optional[ExitDecision]:
        """Scorre le candele successive all'ingresso. Ipotesi prudente: se nella stessa candela
        sono toccati sia un livello avverso sia il Take Profit, vince quello avverso."""
        side = trade["side"]
        sl, tp, liq = trade.get("sl_price"), trade.get("tp_price"), trade.get("liq_price")
        for c in candles:
            if side == "LONG":
                adverse = [(p, r) for p, r in ((sl, "STOP_LOSS"), (liq, "LIQUIDATION")) if p is not None and c.l <= p]
                if adverse:
                    price, reason = max(adverse, key=lambda x: x[0])
                    return ExitDecision(reason, min(price, c.o), c.t)   # gap: fill al peggio tra livello e apertura
                if tp is not None and c.h >= tp:
                    return ExitDecision("TAKE_PROFIT", tp, c.t)
            else:
                adverse = [(p, r) for p, r in ((sl, "STOP_LOSS"), (liq, "LIQUIDATION")) if p is not None and c.h >= p]
                if adverse:
                    price, reason = min(adverse, key=lambda x: x[0])
                    return ExitDecision(reason, max(price, c.o), c.t)
                if tp is not None and c.l <= tp:
                    return ExitDecision("TAKE_PROFIT", tp, c.t)
        return None

    # ---- controllo perdite ----------------------------------------------
    def can_open(self, balance: float, today_pnl: float, consecutive_losses: int) -> Optional[str]:
        """None se si può aprire, altrimenti il motivo del blocco."""
        c = self.cfg
        if c.max_daily_loss_pct > 0:
            start_balance = balance - today_pnl
            if start_balance > 0 and today_pnl <= -start_balance * c.max_daily_loss_pct / 100.0:
                return f"perdita giornaliera massima raggiunta ({c.max_daily_loss_pct:g}%)"
        if c.max_consecutive_losses > 0 and consecutive_losses >= c.max_consecutive_losses:
            return f"{consecutive_losses} perdite consecutive (limite {c.max_consecutive_losses})"
        return None
