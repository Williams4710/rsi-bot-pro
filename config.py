"""Configurazione di RSI BOT PRO.

Ordine di precedenza (dal più basso al più alto):
  1. valori predefiniti in `Config`
  2. file JSON (config.json, oppure percorso in RSIBOT_CONFIG)
  3. variabili d'ambiente RSIBOT_<NOME_CAMPO> (es. RSIBOT_LEVERAGE=3)
  4. impostazioni salvate dalla dashboard nel database (solo i campi EDITABLE)

Il bot parte SEMPRE in PAPER TRADING: `mode` diverso da PAPER viene rifiutato.
Le chiavi API non sono mai nel codice né nel repository: si leggono solo da
variabili d'ambiente (KRAKEN_API_KEY / KRAKEN_API_SECRET) e solo in modalità LIVE,
che in questa versione non è implementata.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

RESOLUTION_SECONDS = {
    "1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
    "4h": 14400, "12h": 43200, "1d": 86400, "1w": 604800,
}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    # --- mercato / dati ---
    symbol: str = "PF_BNBUSD"            # perpetual lineare BNB/USD su Kraken Futures
    resolution: str = "30m"
    base_url: str = "https://futures.kraken.com"
    candles_count: int = 500             # storico richiesto (serve per far convergere l'RSI di Wilder)
    chart_candles: int = 300             # candele inviate alla dashboard
    poll_seconds: int = 15
    http_timeout: float = 10.0
    http_retries: int = 3

    # --- strategia (solo RSI) ---
    rsi_period: int = 14
    overbought: float = 70.0
    oversold: float = 30.0
    midline: float = 50.0

    # --- dimensione operazioni ---
    size_mode: str = "PCR"               # PCR = % del saldo | UNT = importo fisso in USD
    size_value: float = 25.0
    leverage: int = 1                    # 1, 2, 3, 5, 10

    # --- rischio (separato dalla logica RSI) ---
    sl_enabled: bool = True
    sl_mode: str = "PCT"                 # PCT = % sul prezzo | ATR = multiplo di ATR
    sl_value: float = 2.0
    atr_period: int = 14
    tp_enabled: bool = False
    tp_pct: float = 4.0
    max_daily_loss_pct: float = 10.0     # 0 = disattivato
    max_consecutive_losses: int = 0      # 0 = disattivato

    # --- paper trading ---
    mode: str = "PAPER"
    initial_balance: float = 1000.0
    fee_rate: float = 0.0005             # per lato, sul nozionale (ASSUNZIONE: verifica la tabella commissioni Kraken)
    slippage_rate: float = 0.0002        # per lato
    qty_step: float = 0.01               # lotto minimo PF_BNBUSD
    price_tick: float = 0.01

    # --- robustezza ---
    max_fetch_failures: int = 5
    stale_candles_limit: float = 2.5     # dati più vecchi di N candele => blocco nuove aperture

    # --- percorsi ---
    data_dir: str = "data"

    @property
    def interval_s(self) -> int:
        return RESOLUTION_SECONDS[self.resolution]

    @property
    def interval_ms(self) -> int:
        return self.interval_s * 1000

    @property
    def db_path(self) -> str:
        return str(Path(self.data_dir) / "rsi_bot.db")


# Campi modificabili dalla dashboard (a bot acceso). Valgono per le NUOVE operazioni.
EDITABLE = (
    "size_mode", "size_value", "leverage", "sl_enabled", "sl_mode", "sl_value",
    "tp_enabled", "tp_pct", "max_daily_loss_pct", "max_consecutive_losses",
    "fee_rate", "slippage_rate", "initial_balance",
)
LEVERAGES = (1, 2, 3, 5, 10)


def _to_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("1", "true", "yes", "on", "si", "sì"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    raise ValueError(f"valore booleano non valido: {v!r}")


def _coerce(name: str, value: Any, current: Any) -> Any:
    if isinstance(current, bool):
        return _to_bool(value)
    if isinstance(current, int):
        f = float(value)
        if f != int(f):
            raise ValueError("serve un numero intero")
        return int(f)
    if isinstance(current, float):
        return float(value)
    return str(value)


def validate(cfg: Config) -> None:
    """Solleva ConfigError se la configurazione non è coerente."""
    errs = []
    if cfg.mode != "PAPER":
        errs.append("mode deve essere PAPER: la modalità LIVE non è abilitata in questa versione")
    if cfg.resolution not in RESOLUTION_SECONDS:
        errs.append(f"resolution non valida: {cfg.resolution}")
    if cfg.size_mode not in ("PCR", "UNT"):
        errs.append("size_mode deve essere PCR o UNT")
    if cfg.size_value <= 0:
        errs.append("size_value deve essere > 0")
    if cfg.size_mode == "PCR" and cfg.size_value > 100:
        errs.append("in modalità PCR size_value non può superare 100")
    if cfg.leverage not in LEVERAGES:
        errs.append(f"leverage deve essere uno tra {LEVERAGES}")
    if cfg.sl_mode not in ("PCT", "ATR"):
        errs.append("sl_mode deve essere PCT o ATR")
    if cfg.sl_value <= 0:
        errs.append("sl_value deve essere > 0")
    if cfg.sl_mode == "PCT" and cfg.sl_value >= 100:
        errs.append("sl_value in % deve essere < 100")
    if cfg.tp_pct <= 0:
        errs.append("tp_pct deve essere > 0")
    if not (0 <= cfg.fee_rate <= 0.01):
        errs.append("fee_rate deve essere tra 0 e 0.01 (1%)")
    if not (0 <= cfg.slippage_rate <= 0.05):
        errs.append("slippage_rate deve essere tra 0 e 0.05")
    if not (0 <= cfg.max_daily_loss_pct <= 100):
        errs.append("max_daily_loss_pct deve essere tra 0 e 100")
    if cfg.max_consecutive_losses < 0:
        errs.append("max_consecutive_losses deve essere >= 0")
    if cfg.initial_balance <= 0:
        errs.append("initial_balance deve essere > 0")
    if not (0 < cfg.oversold < cfg.midline < cfg.overbought < 100):
        errs.append("livelli RSI incoerenti (0 < oversold < midline < overbought < 100)")
    if cfg.rsi_period < 2:
        errs.append("rsi_period deve essere >= 2")
    if cfg.qty_step <= 0 or cfg.price_tick <= 0:
        errs.append("qty_step e price_tick devono essere > 0")
    if errs:
        raise ConfigError("; ".join(errs))


def apply_updates(cfg: Config, updates: dict[str, Any], allowed: tuple[str, ...] = EDITABLE) -> tuple[Config, dict[str, str]]:
    """Applica `updates` a `cfg`. Restituisce (nuova_config, errori_per_campo).

    Se ci sono errori la configurazione restituita è quella invariata.
    """
    errors: dict[str, str] = {}
    clean: dict[str, Any] = {}
    names = {f.name for f in fields(Config)}
    for key, raw in updates.items():
        if key not in names or key not in allowed:
            errors[key] = "campo non modificabile"
            continue
        try:
            clean[key] = _coerce(key, raw, getattr(cfg, key))
        except (TypeError, ValueError) as e:
            errors[key] = str(e)
    if errors:
        return cfg, errors
    new = replace(cfg, **clean)
    try:
        validate(new)
    except ConfigError as e:
        return cfg, {"_": str(e)}
    return new, {}


def load_config(path: str | None = None, env: dict[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    data: dict[str, Any] = {}
    cfg_path = path or env.get("RSIBOT_CONFIG") or "config.json"
    p = Path(cfg_path)
    if p.is_file():
        try:
            data.update(json.loads(p.read_text(encoding="utf-8")))
        except json.JSONDecodeError as e:
            raise ConfigError(f"{cfg_path} non è un JSON valido: {e}") from e
    base = Config()
    names = {f.name: getattr(base, f.name) for f in fields(Config)}
    for k in list(data):
        if k not in names:
            raise ConfigError(f"campo sconosciuto in {cfg_path}: {k}")
    for k, current in names.items():
        ev = env.get(f"RSIBOT_{k.upper()}")
        if ev is not None and ev != "":
            data[k] = ev
    try:
        coerced = {k: _coerce(k, v, names[k]) for k, v in data.items()}
    except (TypeError, ValueError) as e:
        raise ConfigError(f"valore di configurazione non valido: {e}") from e
    cfg = replace(base, **coerced)
    validate(cfg)
    return cfg
