"""Position manager: apre/chiude operazioni, calcola PNL netto, statistiche e recupero dopo riavvio.

Una posizione è CLOSED nel database solo dopo un fill di chiusura CONFERMATO dall'esecutore.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from .config import Config
from .database import Database, utc_iso
from .execution import Executor
from .risk_manager import OrderSize, RiskManager, RiskReject


class ClosePending(Exception):
    """Il fill di chiusura non è (ancora) confermato: la posizione resta OPEN."""


def compute_pnl(side: str, entry: float, exit_: float, qty: float,
                fee_entry: float, fee_exit: float, margin: float) -> tuple[float, float]:
    """PNL netto (dopo commissioni di entrata e uscita) e PNL % sul margine impegnato."""
    gross = (exit_ - entry) * qty if side == "LONG" else (entry - exit_) * qty
    net = gross - fee_entry - fee_exit
    pct = net / margin * 100.0 if margin else 0.0
    return net, pct


def new_trade_id() -> str:
    return datetime.now(timezone.utc).strftime("T%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]


class PositionManager:
    def __init__(self, db: Database, executor: Executor, risk: RiskManager, cfg: Config):
        self.db = db
        self.executor = executor
        self.risk = risk
        self.cfg = cfg

    # ---- saldo -----------------------------------------------------------
    def balance(self) -> float:
        """Saldo realizzato = saldo iniziale + PNL netto delle operazioni chiuse."""
        return self.cfg.initial_balance + sum(t["pnl"] for t in self.db.closed_trades_chrono())

    # ---- apertura --------------------------------------------------------
    def open_trade(self, side: str, signal_ts: int, ref_price: float, rsi: Optional[float],
                   atr: Optional[float], now_ms: int) -> Optional[dict]:
        """Apre un'operazione. Restituisce None se duplicata/posizione già aperta.
        Solleva RiskReject se il risk manager rifiuta l'ordine."""
        signal_key = f"{side}:{signal_ts}"
        if self.db.get_open_trade() is not None or self.db.trade_exists(signal_key):
            return None
        size: OrderSize = self.risk.size_order(self.balance(), ref_price)
        fill = self.executor.open_position(side, size.qty, ref_price, now_ms, size.leverage)
        if not fill.confirmed:
            raise RiskReject("fill di apertura non confermato")
        sl, tp = self.risk.stop_prices(side, fill.price, atr)
        notional = fill.price * size.qty
        margin = notional / size.leverage
        trade = {
            "id": new_trade_id(), "signal_key": signal_key, "side": side, "status": "OPEN",
            "mode": self.cfg.mode, "signal_ts": signal_ts, "opened_at": utc_iso(),
            "entry_price": fill.price, "qty": size.qty, "leverage": size.leverage,
            "allocated": size.allocated, "notional": notional, "margin": margin,
            "size_mode": self.cfg.size_mode, "size_value": self.cfg.size_value,
            "sl_price": sl, "tp_price": tp,
            "liq_price": self.risk.liquidation_price(side, fill.price, size.qty, margin),
            "fee_entry": fill.fee, "entry_order_id": fill.order_id, "rsi_entry": rsi,
        }
        if not self.db.insert_open_trade(trade):
            return None    # segnale duplicato o posizione aperta nel frattempo
        return trade

    # ---- chiusura --------------------------------------------------------
    def close_trade(self, trade: dict, reason: str, ref_price: float, candle_ts: int,
                    rsi: Optional[float], now_ms: int) -> dict:
        fill = self.executor.close_position(trade["side"], trade["qty"], ref_price, now_ms)
        if not fill.confirmed:
            raise ClosePending(f"chiusura {trade['id']} non confermata (ordine {fill.order_id})")
        pnl, pct = compute_pnl(trade["side"], trade["entry_price"], fill.price, trade["qty"],
                               trade["fee_entry"], fill.fee, trade["margin"])
        fields = {
            "closed_at": utc_iso(), "exit_ts": candle_ts, "exit_price": fill.price, "fee_exit": fill.fee,
            "exit_order_id": fill.order_id, "rsi_exit": rsi, "pnl": pnl, "pnl_pct": pct, "exit_reason": reason,
        }
        if not self.db.close_trade(trade["id"], fields):
            raise ClosePending(f"{trade['id']} risulta già chiusa")
        return self.db.get_trade(trade["id"])

    # ---- PNL non realizzato ---------------------------------------------
    def unrealized(self, trade: dict, price: float) -> tuple[float, float]:
        """PNL netto stimato se si chiudesse a `price` (include commissione d'uscita stimata)."""
        est_fee_exit = price * trade["qty"] * self.cfg.fee_rate
        return compute_pnl(trade["side"], trade["entry_price"], price, trade["qty"],
                           trade["fee_entry"], est_fee_exit, trade["margin"])

    # ---- statistiche -----------------------------------------------------
    def stats(self, price: Optional[float] = None) -> dict:
        closed = self.db.closed_trades_chrono()
        open_t = self.db.get_open_trade()
        wins = [t["pnl"] for t in closed if t["pnl"] > 0]
        losses = [t["pnl"] for t in closed if t["pnl"] < 0]
        gross_profit, gross_loss = sum(wins), -sum(losses)
        realized = sum(t["pnl"] for t in closed)
        init = self.cfg.initial_balance
        bal = init
        peak, max_dd_abs, max_dd_pct = init, 0.0, 0.0
        for t in closed:
            bal += t["pnl"]
            peak = max(peak, bal)
            dd = peak - bal
            if dd > max_dd_abs:
                max_dd_abs = dd
                max_dd_pct = dd / peak * 100.0 if peak else 0.0
        unreal = 0.0
        if open_t is not None and price is not None:
            unreal = self.unrealized(open_t, price)[0]
        n_closed = len(closed)
        return {
            "initial_balance": init,
            "balance": init + realized,                 # realizzato
            "equity": init + realized + unreal,         # realizzato + non realizzato
            "total_profit": gross_profit,
            "total_loss": -gross_loss,
            "net_pnl": realized,
            "net_pnl_pct": realized / init * 100.0 if init else 0.0,
            "unrealized_pnl": unreal,
            "trades_total": n_closed + (1 if open_t else 0),
            "trades_closed": n_closed,
            "trades_open": 1 if open_t else 0,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": len(wins) / n_closed * 100.0 if n_closed else None,
            "profit_factor": gross_profit / gross_loss if gross_loss > 0 else None,
            "max_drawdown": max_dd_abs,
            "max_drawdown_pct": max_dd_pct,
        }

    def today_pnl_and_streak(self, today_utc: str) -> tuple[float, int]:
        closed = self.db.closed_trades_chrono()
        today = sum(t["pnl"] for t in closed if (t["closed_at"] or "").startswith(today_utc))
        streak = 0
        for t in reversed(closed):
            if t["pnl"] < 0:
                streak += 1
            else:
                break
        return today, streak
