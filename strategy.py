"""Strategia RSI 14 — macchina a stati sulle sole candele CHIUSE.

SHORT: RSI > 70 (zona registrata) -> una candela chiude con RSI < 70 -> ingresso SHORT;
       uscita quando RSI <= 50.
LONG:  RSI < 30 (zona registrata) -> una candela chiude con RSI > 30 -> ingresso LONG;
       uscita quando RSI >= 50.

Ogni evento estremo produce AL MASSIMO un ingresso: il "armamento" viene consumato
quando il segnale scatta (anche se poi non viene eseguito) e azzerato a ogni chiusura,
così dopo una chiusura serve un nuovo ciclo estremo prima di riaprire.

Nessun altro indicatore partecipa ai segnali.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional

from .config import Config


@dataclass
class StrategyState:
    armed_short: bool = False   # RSI è stato > overbought e non è ancora rientrato
    armed_long: bool = False    # RSI è stato < oversold e non è ancora rientrato
    last_ts: Optional[int] = None  # open-time (ms) dell'ultima candela chiusa elaborata

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "StrategyState":
        if not d:
            return cls()
        return cls(
            armed_short=bool(d.get("armed_short", False)),
            armed_long=bool(d.get("armed_long", False)),
            last_ts=d.get("last_ts"),
        )

    def reset_cycle(self) -> None:
        """Dopo una chiusura: attendere un nuovo ciclo estremo."""
        self.armed_short = False
        self.armed_long = False


class RsiStrategy:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def advance(self, state: StrategyState, rsi: float) -> tuple[Optional[str], list[str]]:
        """Elabora UNA candela chiusa. Muta `state`.

        Restituisce (lato_di_ingresso | None, eventi_di_zona).
        Confronti stretti: "supera 70" = >70, "torna sotto 70" = <70 (a 70 esatto non succede nulla).
        """
        c = self.cfg
        side: Optional[str] = None
        events: list[str] = []

        if rsi > c.overbought:
            if not state.armed_short:
                events.append("ZONA_IPERCOMPRATA_REGISTRATA")
            state.armed_short = True
        elif state.armed_short and rsi < c.overbought:
            state.armed_short = False
            side = "SHORT"
            events.append("RSI_RIENTRATO_SOTTO_IPERCOMPRATO")

        if rsi < c.oversold:
            if not state.armed_long:
                events.append("ZONA_IPERVENDUTA_REGISTRATA")
            state.armed_long = True
        elif state.armed_long and rsi > c.oversold:
            state.armed_long = False
            side = "LONG"
            events.append("RSI_RIENTRATO_SOPRA_IPERVENDUTO")

        return side, events

    def exit_signal(self, side: str, rsi: float) -> bool:
        """Regola principale di uscita: RSI a 50."""
        if side == "SHORT":
            return rsi <= self.cfg.midline
        if side == "LONG":
            return rsi >= self.cfg.midline
        return False

    def already_past_exit(self, side: str, rsi: float) -> bool:
        """True se all'ingresso l'RSI avrebbe già soddisfatto la regola d'uscita
        (ingresso e uscita nella stessa candela = solo commissioni)."""
        return self.exit_signal(side, rsi)
