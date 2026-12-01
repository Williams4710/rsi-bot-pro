"""Motore operativo di RSI BOT PRO + avvio (dashboard e bot nello stesso processo).

Ciclo (`Engine.tick`), ogni `poll_seconds`:
  1. scarica le candele reali da Kraken (fuori dal lock: la rete non blocca la dashboard)
  2. separa candele chiuse / in formazione, calcola l'RSI sulle sole chiuse
  3. salva lo SNAPSHOT (candele + RSI) che la dashboard legge: stessi dati del motore
  4. controlla Stop Loss / Take Profit / liquidazione sulle candele successive all'ingresso
  5. elabora le nuove candele chiuse: stato strategia, uscita RSI a 50, ingresso

STOP blocca solo le NUOVE aperture: la posizione aperta resta gestita (uscita RSI, SL, TP).
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import traceback
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Optional

from . import __version__
from .config import Config, EDITABLE, apply_updates, load_config
from .database import Database, utc_iso
from .exchange import Candle, ExchangeError, KrakenFuturesClient, count_gaps, split_closed
from .execution import Executor, make_executor
from .position_manager import ClosePending, PositionManager
from .risk_manager import RiskManager, RiskReject, atr_wilder
from .rsi import rsi_wilder
from .strategy import RsiStrategy, StrategyState

log = logging.getLogger("rsi_bot")


class Engine:
    def __init__(self, cfg: Config, db: Database, client, executor: Optional[Executor] = None,
                 clock=time.time):
        self.db = db
        self.client = client
        self.clock = clock
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.cfg = self._merge_saved_settings(cfg)
        self.executor = executor or make_executor(self.cfg)
        self.risk = RiskManager(self.cfg)
        self.strategy = RsiStrategy(self.cfg)
        self.pm = PositionManager(db, self.executor, self.risk, self.cfg)
        self.state = StrategyState.from_dict(db.get_kv("strategy_state"))
        self.enabled: bool = bool(db.get_kv("bot_enabled", False))      # default: STOPPED
        self.critical: Optional[str] = db.get_kv("critical")            # errore critico "latched"
        self.fail_count = 0
        self.last_error: Optional[str] = None
        self.last_ok_ms: Optional[int] = None
        self.last_update_ms: Optional[int] = None
        self.last_price: Optional[float] = None
        self.last_candle_ts: Optional[int] = None
        self.data_stale = False
        self.consec_exceptions = 0
        self._closed_in_tick = False
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ config
    def _merge_saved_settings(self, cfg: Config) -> Config:
        saved = self.db.get_settings()
        if not saved:
            return cfg
        new, errs = apply_updates(cfg, saved)
        if errs:
            log.warning("impostazioni salvate ignorate: %s", errs)
            return cfg
        return new

    def _propagate_cfg(self) -> None:
        for obj in (self.executor, self.risk, self.strategy, self.pm):
            obj.cfg = self.cfg

    def update_config(self, updates: dict[str, Any]) -> tuple[bool, dict[str, str]]:
        with self.lock:
            if "initial_balance" in updates and self.db.count_trades() > 0:
                try:
                    changed = float(updates["initial_balance"]) != self.cfg.initial_balance
                except (TypeError, ValueError):
                    changed = True
                if changed:
                    return False, {"initial_balance": "modificabile solo prima della prima operazione"}
            new, errs = apply_updates(self.cfg, updates, EDITABLE)
            if errs:
                return False, errs
            self.cfg = new
            self._propagate_cfg()
            self.db.set_settings({k: getattr(new, k) for k in updates})
            self.db.add_event("INFO", "Configurazione aggiornata", {k: getattr(new, k) for k in updates})
            return True, {}

    # --------------------------------------------------------------- controlli
    def set_enabled(self, enabled: bool) -> None:
        with self.lock:
            self.enabled = enabled
            self.db.set_kv("bot_enabled", enabled)
            if enabled and self.critical:
                self.db.add_event("INFO", f"Errore critico azzerato dall'utente: {self.critical}")
                self.critical = None
                self.db.del_kv("critical")
                self.consec_exceptions = 0
            self.db.add_event("INFO", "Bot AVVIATO (RUN)" if enabled else "Bot FERMATO (STOP): nuove aperture bloccate")

    def blocked_reason(self) -> Optional[str]:
        """Motivo per cui NON si possono aprire nuove posizioni (None = si può)."""
        if not self.enabled:
            return "BOT_STOPPED"
        if self.critical:
            return f"CRITICAL_ERROR: {self.critical}"
        if self.fail_count >= self.cfg.max_fetch_failures:
            return f"DATA_ERROR: {self.last_error}"
        if self.last_ok_ms is None:
            return "DATA_ERROR: nessun dato ricevuto"
        if self.data_stale:
            return "STALE_DATA: dati di mercato non aggiornati"
        return None

    def _error_text(self) -> Optional[str]:
        if self.critical:
            return f"Errore critico: {self.critical}"
        if self.fail_count >= self.cfg.max_fetch_failures:
            return f"Dati Kraken non disponibili: {self.last_error}"
        if self.data_stale:
            return "Dati di mercato non aggiornati"
        return None

    def bot_state(self) -> str:
        if self._error_text():
            return "ERROR"
        if not self.enabled:
            return "STOPPED"
        return "RUNNING" if self.db.get_open_trade() else "WAITING FOR SIGNAL"

    def connection_state(self) -> str:
        if self.last_ok_ms is None and self.fail_count == 0:
            return "UNKNOWN"
        if self.fail_count == 0:
            return "OK"
        return "DOWN" if self.fail_count >= self.cfg.max_fetch_failures else "DEGRADED"

    # -------------------------------------------------------------------- ciclo
    def tick(self) -> None:
        cfg = self.cfg
        now_ms = int(self.clock() * 1000)
        try:
            raw = self.client.fetch_candles(cfg.candles_count)
        except ExchangeError as e:
            with self.lock:
                self._on_fetch_failure(e)
            return
        with self.lock:
            try:
                self._process(raw, now_ms)
                self.consec_exceptions = 0
            except Exception as e:      # noqa: BLE001 - qualunque errore interno blocca le aperture dopo 3 volte
                self._on_unexpected(e)

    def _on_fetch_failure(self, e: Exception) -> None:
        self.fail_count += 1
        self.last_error = str(e)[:240]
        if self.fail_count == 1 or self.fail_count % 10 == 0:
            self.db.add_event("WARNING", f"Dati Kraken non disponibili ({self.fail_count}): {e}")
        if self.fail_count == self.cfg.max_fetch_failures:
            self.db.add_event("ERROR", "Troppi errori consecutivi sui dati: nuove aperture BLOCCATE finché i dati non tornano")

    def _on_unexpected(self, e: Exception) -> None:
        self.consec_exceptions += 1
        self.db.add_event("ERROR", f"Eccezione interna ({self.consec_exceptions}): {e!r}",
                          {"traceback": traceback.format_exc()[-1500:]})
        log.exception("errore nel ciclo")
        if self.consec_exceptions >= 3 and not self.critical:
            self.critical = f"3 eccezioni interne consecutive ({e!r})"
            self.db.set_kv("critical", self.critical)
            self.db.add_event("ERROR", f"ERRORE CRITICO: {self.critical}. Nuove aperture bloccate fino a RUN manuale.")

    def _process(self, raw: list[Candle], now_ms: int) -> None:
        cfg = self.cfg
        if self.fail_count:
            self.db.add_event("INFO", f"Connessione Kraken ripristinata dopo {self.fail_count} errori")
        self.fail_count = 0
        self.last_error = None
        self.last_ok_ms = now_ms
        self._closed_in_tick = False

        closed, forming = split_closed(raw, now_ms, cfg.interval_ms)
        if len(closed) < cfg.rsi_period + 2:
            self.last_error = "storico candele insufficiente per l'RSI"
            self.db.add_event("WARNING", self.last_error)
            return
        rsi = rsi_wilder([c.c for c in closed], cfg.rsi_period)
        last = closed[-1]
        self.last_price = (forming or last).c
        self.last_candle_ts = last.t
        self.last_update_ms = now_ms
        self.data_stale = now_ms - (last.t + cfg.interval_ms) > cfg.stale_candles_limit * cfg.interval_ms
        if self.data_stale and not getattr(self, "_stale_logged", False):
            self.db.add_event("WARNING", "Dati di mercato non aggiornati: nuove aperture bloccate")
        self._stale_logged = self.data_stale
        self._save_snapshot(closed, forming, rsi, now_ms)

        if self.state.last_ts is None:
            self._seed(closed, rsi)
            return

        self._check_intrabar(closed, forming, now_ms)
        self._process_new_candles(closed, rsi, now_ms)

    # ---------------------------------------------------------------- snapshot
    def _save_snapshot(self, closed: list[Candle], forming: Optional[Candle], rsi: list, now_ms: int) -> None:
        n = self.cfg.chart_candles
        cs, rs = closed[-n:], rsi[-n:]
        digest = hashlib.sha1(",".join(f"{c.t}:{c.c}" for c in cs).encode()).hexdigest()[:10]
        snap = {
            "symbol": self.cfg.symbol, "resolution": self.cfg.resolution, "rsi_period": self.cfg.rsi_period,
            "levels": {"overbought": self.cfg.overbought, "midline": self.cfg.midline, "oversold": self.cfg.oversold},
            "candles": [[c.t // 1000, c.o, c.h, c.l, c.c, c.v] for c in cs],
            "rsi": rs,
            "forming": [forming.t // 1000, forming.o, forming.h, forming.l, forming.c, forming.v] if forming else None,
            "data_hash": digest, "gaps": count_gaps(closed, self.cfg.interval_ms),
            "last_closed_ts": closed[-1].t // 1000, "updated_at": utc_iso(now_ms / 1000),
        }
        self.db.set_kv("snapshot", snap)

    # ------------------------------------------------------------------ avvio
    def _seed(self, closed: list[Candle], rsi: list) -> None:
        """Primo avvio assoluto: ricostruisce lo stato delle zone dallo storico SENZA aprire operazioni."""
        for c, r in zip(closed, rsi):
            if r is not None:
                self.strategy.advance(self.state, r)
        self.state.last_ts = closed[-1].t
        self.db.set_kv("strategy_state", self.state.to_dict())
        self.db.add_event("INFO", "Stato strategia inizializzato dallo storico (nessuna operazione aperta da dati passati)",
                          self.state.to_dict())

    # ------------------------------------------------------------ rischio SL/TP
    def _check_intrabar(self, closed: list[Candle], forming: Optional[Candle], now_ms: int) -> None:
        trade = self.db.get_open_trade()
        if trade is None:
            return
        first_after = trade["signal_ts"] + self.cfg.interval_ms
        cands = [c for c in closed if c.t >= first_after] + ([forming] if forming and forming.t >= first_after else [])
        d = self.risk.check_intrabar(trade, cands)
        if d is not None:
            rsi_now = self._rsi_at(closed, d.candle_ts)
            self._close(trade, d.reason, d.price, d.candle_ts, rsi_now, now_ms)

    def _rsi_at(self, closed: list[Candle], ts: int) -> Optional[float]:
        rs = rsi_wilder([c.c for c in closed], self.cfg.rsi_period)
        for c, r in zip(closed, rs):
            if c.t == ts:
                return r
        return None

    # ----------------------------------------------------- nuove candele chiuse
    def _process_new_candles(self, closed: list[Candle], rsi: list, now_ms: int) -> None:
        new_idx = [i for i, c in enumerate(closed) if c.t > self.state.last_ts]
        for i in new_idx:
            c, r = closed[i], rsi[i]
            is_latest = i == len(closed) - 1
            if r is None:
                self.state.last_ts = c.t
                continue
            side, zone_events = self.strategy.advance(self.state, r)
            for ev in zone_events:
                self.db.add_event("ZONE", f"{ev} (RSI {r:.2f})", {"candle_ts": c.t, "rsi": r})
            if is_latest:
                self._act(c, r, side, closed, now_ms)
            elif side:
                self.db.add_event("SIGNAL", f"Segnale {side} su candela vecchia IGNORATO (bot non attivo in quel momento)",
                                  {"side": side, "candle_ts": c.t, "rsi": r, "status": "STALE"})
            self.state.last_ts = c.t
            self.db.set_kv("strategy_state", self.state.to_dict())

    def _act(self, c: Candle, r: float, entry_side: Optional[str], closed: list[Candle], now_ms: int) -> None:
        trade = self.db.get_open_trade()
        if trade is not None and self.strategy.exit_signal(trade["side"], r):
            self.db.add_event("SIGNAL", f"Uscita {trade['side']}: RSI {r:.2f} a livello {self.cfg.midline:g}",
                              {"kind": "EXIT", "candle_ts": c.t, "rsi": r})
            self._close(trade, "RSI_50", c.c, c.t, r, now_ms)
        if not entry_side:
            return
        info = {"kind": "ENTRY", "side": entry_side, "candle_ts": c.t, "rsi": r}
        if self._closed_in_tick:
            self._skip(entry_side, info, "chiusura nella stessa elaborazione: attendere nuovo ciclo estremo")
        elif self.db.get_open_trade() is not None:
            self._skip(entry_side, info, "posizione già aperta")
        elif self.strategy.already_past_exit(entry_side, r):
            self._skip(entry_side, info, f"RSI {r:.2f} già oltre il livello di uscita {self.cfg.midline:g}")
        else:
            self._try_open(entry_side, c, r, closed, now_ms, info)

    def _skip(self, side: str, info: dict, why: str) -> None:
        self.db.add_event("SIGNAL", f"Segnale {side} NON eseguito: {why}", {**info, "status": "SKIPPED", "reason": why})

    def _try_open(self, side: str, c: Candle, r: float, closed: list[Candle], now_ms: int, info: dict) -> None:
        blocked = self.blocked_reason()
        if blocked:
            return self._skip(side, info, blocked)
        today = datetime.fromtimestamp(now_ms / 1000, timezone.utc).strftime("%Y-%m-%d")
        today_pnl, streak = self.pm.today_pnl_and_streak(today)
        why = self.risk.can_open(self.pm.balance(), today_pnl, streak)
        if why:
            return self._skip(side, info, f"RISK: {why}")
        atr = atr_wilder(closed, self.cfg.atr_period) if self.cfg.sl_enabled and self.cfg.sl_mode == "ATR" else None
        try:
            trade = self.pm.open_trade(side, c.t, c.c, r, atr, now_ms)
        except RiskReject as e:
            return self._skip(side, info, f"RISK: {e}")
        if trade is None:
            return self._skip(side, info, "segnale già gestito o posizione aperta (anti-duplicato)")
        self.db.add_event("ENTRY", f"{side} aperto {trade['id']} @ {trade['entry_price']:.2f} qty {trade['qty']}",
                          {**info, "trade_id": trade["id"], "status": "EXECUTED"})

    def _close(self, trade: dict, reason: str, ref_price: float, candle_ts: int,
               rsi_now: Optional[float], now_ms: int) -> Optional[dict]:
        try:
            closed = self.pm.close_trade(trade, reason, ref_price, candle_ts, rsi_now, now_ms)
        except ClosePending as e:
            self.db.add_event("ERROR", f"Chiusura NON confermata, posizione ancora aperta: {e}")
            return None
        self.state.reset_cycle()                      # dopo una chiusura serve un nuovo ciclo estremo
        self.db.set_kv("strategy_state", self.state.to_dict())
        self._closed_in_tick = True
        self.db.add_event("EXIT", f"{closed['side']} chiuso {closed['id']} @ {closed['exit_price']:.2f} "
                                  f"({reason}) PNL netto {closed['pnl']:.2f}",
                          {"trade_id": closed["id"], "reason": reason, "pnl": closed["pnl"]})
        return closed

    # ------------------------------------------------------------ chiusura manuale
    def manual_close(self) -> tuple[bool, str]:
        with self.lock:
            trade = self.db.get_open_trade()
            if trade is None:
                return False, "Nessuna operazione aperta"
            if self.last_price is None or self.last_candle_ts is None:
                return False, "Prezzo di mercato non disponibile: chiusura non eseguita"
            now_ms = int(self.clock() * 1000)
            ts = (now_ms // self.cfg.interval_ms) * self.cfg.interval_ms
            closed = self._close(trade, "MANUAL", self.last_price, ts, None, now_ms)
            if closed is None:
                return False, "Chiusura non confermata"
            return True, f"Chiusa {closed['id']} PNL netto {closed['pnl']:.2f}"

    # ------------------------------------------------------------------- stato
    def status(self) -> dict:
        with self.lock:
            price = self.last_price
            trade = self.db.get_open_trade()
            position = None
            if trade is not None:
                position = dict(trade)
                if price is not None:
                    pnl, pct = self.pm.unrealized(trade, price)
                    position.update(current_price=price, pnl=pnl, pnl_pct=pct)
            preview = None
            if price is not None:
                try:
                    s = self.risk.size_order(self.pm.balance(), price)
                    preview = {"allocated": s.allocated, "leverage": s.leverage, "notional": s.notional,
                               "margin": s.margin, "qty": s.qty, "price": price}
                except RiskReject as e:
                    preview = {"error": str(e)}
            snap = self.db.get_kv("snapshot") or {}
            rsi_vals = snap.get("rsi") or []
            rsi_now = rsi_vals[-1] if rsi_vals else None
            c = self.cfg
            return {
                "version": __version__, "mode": c.mode, "symbol": c.symbol, "resolution": c.resolution,
                "bot_state": self.bot_state(), "enabled": self.enabled, "error": self._error_text(),
                "blocked_reason": self.blocked_reason(),
                "connection": {"state": self.connection_state(), "failures": self.fail_count,
                               "last_error": self.last_error,
                               "last_ok": utc_iso(self.last_ok_ms / 1000) if self.last_ok_ms else None},
                "last_candle_ts": self.last_candle_ts // 1000 if self.last_candle_ts else None,
                "last_update": utc_iso(self.last_update_ms / 1000) if self.last_update_ms else None,
                "price": price, "rsi": rsi_now, "data_hash": snap.get("data_hash"),
                "strategy": self.state.to_dict(),
                "position": position, "stats": self.pm.stats(price), "preview": preview,
                "config": {k: getattr(c, k) for k in EDITABLE},
                "levels": {"overbought": c.overbought, "midline": c.midline, "oversold": c.oversold},
            }

    # ------------------------------------------------------------------- thread
    def run_forever(self) -> None:
        log.info("motore avviato: %s %s (PAPER)", self.cfg.symbol, self.cfg.resolution)
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:     # noqa: BLE001
                log.exception("errore imprevisto nel thread")
            self.stop_event.wait(self.cfg.poll_seconds)

    def start_thread(self) -> threading.Thread:
        if self._thread and self._thread.is_alive():
            return self._thread
        self._thread = threading.Thread(target=self.run_forever, name="rsi-engine", daemon=True)
        self._thread.start()
        return self._thread

    def shutdown(self) -> None:
        self.stop_event.set()


# ------------------------------------------------------------------- bootstrap
def build_engine(cfg: Optional[Config] = None) -> Engine:
    cfg = cfg or load_config()
    data_dir = os.environ.get("DATA_DIR")
    if data_dir:
        cfg = replace(cfg, data_dir=data_dir)
    db = Database(cfg.db_path)
    client = KrakenFuturesClient(cfg.base_url, cfg.symbol, cfg.resolution, cfg.interval_ms,
                                 timeout=cfg.http_timeout, retries=cfg.http_retries)
    return Engine(cfg, db, client)


def create_wsgi_app():
    """Per gunicorn: `gunicorn -w 1 --threads 4 "rsi_bot.main:create_wsgi_app()"` (UN solo worker)."""
    from .dashboard import create_app
    engine = build_engine()
    engine.start_thread()
    return create_app(engine, token=os.environ.get("DASHBOARD_TOKEN") or None)


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = create_wsgi_app()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    if not os.environ.get("DASHBOARD_TOKEN"):
        log.warning("DASHBOARD_TOKEN non impostato: i pulsanti RUN/STOP/CLOSE funzionano solo da localhost")
    app.run(host=host, port=port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
