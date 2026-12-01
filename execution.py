"""Esecuzione ordini.

PaperExecutor: simula i fill sui prezzi reali con slippage e commissioni configurabili.
LiveExecutor: NON IMPLEMENTATO di proposito. L'interfaccia è pronta, ma la modalità LIVE
non si attiva da nessuna parte in questa versione.

Un Fill ha `confirmed`: il position manager dichiara una posizione chiusa SOLO se il fill
di chiusura è confermato dall'esecutore.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Protocol

from .config import Config


@dataclass(frozen=True)
class Fill:
    order_id: str
    price: float
    qty: float
    fee: float
    ts_ms: int
    confirmed: bool


class Executor(Protocol):
    def open_position(self, side: str, qty: float, ref_price: float, ts_ms: int, leverage: int) -> Fill: ...
    def close_position(self, side: str, qty: float, ref_price: float, ts_ms: int) -> Fill: ...
    def order_status(self, order_id: str) -> str: ...


class PaperExecutor:
    mode = "PAPER"

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _fill(self, price: float, qty: float, ts_ms: int, tag: str) -> Fill:
        fee = price * qty * self.cfg.fee_rate
        return Fill(f"PAPER-{tag}-{uuid.uuid4().hex[:10]}", price, qty, fee, ts_ms, True)

    def open_position(self, side: str, qty: float, ref_price: float, ts_ms: int, leverage: int) -> Fill:
        s = self.cfg.slippage_rate
        price = ref_price * (1 + s) if side == "LONG" else ref_price * (1 - s)
        return self._fill(price, qty, ts_ms, "OPEN")

    def close_position(self, side: str, qty: float, ref_price: float, ts_ms: int) -> Fill:
        s = self.cfg.slippage_rate
        price = ref_price * (1 - s) if side == "LONG" else ref_price * (1 + s)
        return self._fill(price, qty, ts_ms, "CLOSE")

    def order_status(self, order_id: str) -> str:
        return "FILLED" if order_id.startswith("PAPER-") else "UNKNOWN"


class LiveTradingDisabled(RuntimeError):
    pass


class LiveExecutor:
    """Segnaposto per la futura modalità LIVE (Kraken Futures, endpoint privati firmati).

    Requisiti per implementarlo in futuro: leggere KRAKEN_API_KEY/KRAKEN_API_SECRET dall'ambiente,
    impostare la leva sul conto/strumento, inviare ordini con id cliente idempotente (cliOrdId),
    verificare lo stato con order_status e restituire Fill(confirmed=False) finché l'ordine
    non risulta eseguito.
    """
    mode = "LIVE"

    def __init__(self, *_a, **_k):
        raise LiveTradingDisabled("La modalità LIVE non è implementata né abilitata in questa versione.")


def make_executor(cfg: Config) -> Executor:
    if cfg.mode == "PAPER":
        return PaperExecutor(cfg)
    raise LiveTradingDisabled("Solo PAPER è consentito.")
