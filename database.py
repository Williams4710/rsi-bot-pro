"""Persistenza SQLite (migrabile a PostgreSQL: SQL standard, nessuna funzione specifica tranne
l'indice univoco parziale, supportato anche da PostgreSQL).

Garanzie anti-duplicato a livello di database:
  - trades.signal_key UNIQUE  -> lo stesso segnale (lato + candela) non può aprire due operazioni
  - indice univoco parziale   -> al massimo UNA operazione con status = 'OPEN'
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY,
    signal_key TEXT NOT NULL UNIQUE,
    side TEXT NOT NULL CHECK (side IN ('LONG','SHORT')),
    status TEXT NOT NULL CHECK (status IN ('OPEN','CLOSED')),
    mode TEXT NOT NULL,
    signal_ts INTEGER NOT NULL,
    opened_at TEXT NOT NULL,
    entry_price REAL NOT NULL,
    qty REAL NOT NULL,
    leverage INTEGER NOT NULL,
    allocated REAL NOT NULL,
    notional REAL NOT NULL,
    margin REAL NOT NULL,
    size_mode TEXT,
    size_value REAL,
    sl_price REAL,
    tp_price REAL,
    liq_price REAL,
    fee_entry REAL NOT NULL DEFAULT 0,
    entry_order_id TEXT,
    rsi_entry REAL,
    closed_at TEXT,
    exit_ts INTEGER,
    exit_price REAL,
    fee_exit REAL,
    exit_order_id TEXT,
    rsi_exit REAL,
    pnl REAL,
    pnl_pct REAL,
    exit_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_trade ON trades(status) WHERE status = 'OPEN';
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    type TEXT NOT NULL,
    message TEXT NOT NULL,
    data TEXT
);
"""

FILTERS = {
    "all": "1=1",
    "open": "status = 'OPEN'",
    "closed": "status = 'CLOSED'",
    "long": "side = 'LONG'",
    "short": "side = 'SHORT'",
    "win": "status = 'CLOSED' AND pnl > 0",
    "loss": "status = 'CLOSED' AND pnl < 0",
}


def utc_iso(ts: Optional[float] = None) -> str:
    dt = datetime.now(timezone.utc) if ts is None else datetime.fromtimestamp(ts, timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Database:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _q(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _x(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    # ---- key/value di stato ---------------------------------------------
    def get_kv(self, key: str, default: Any = None) -> Any:
        rows = self._q("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set_kv(self, key: str, value: Any) -> None:
        self._x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))

    def del_kv(self, key: str) -> None:
        self._x("DELETE FROM kv WHERE key=?", (key,))

    # ---- impostazioni modificate dalla dashboard --------------------------
    def get_settings(self) -> dict[str, Any]:
        return {r["key"]: json.loads(r["value"]) for r in self._q("SELECT key,value FROM settings")}

    def set_settings(self, values: dict[str, Any]) -> None:
        with self._lock:
            for k, v in values.items():
                self._conn.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, json.dumps(v)))

    # ---- operazioni -----------------------------------------------------
    def insert_open_trade(self, t: dict) -> bool:
        """Inserisce un'operazione OPEN. False se segnale duplicato o posizione già aperta."""
        cols = ",".join(t.keys())
        ph = ",".join("?" for _ in t)
        try:
            self._x(f"INSERT INTO trades({cols}) VALUES({ph})", tuple(t.values()))
            return True
        except sqlite3.IntegrityError:
            return False

    def close_trade(self, trade_id: str, fields: dict) -> bool:
        sets = ",".join(f"{k}=?" for k in fields)
        cur = self._x(f"UPDATE trades SET {sets}, status='CLOSED' WHERE id=? AND status='OPEN'",
                      tuple(fields.values()) + (trade_id,))
        return cur.rowcount == 1

    def get_open_trade(self) -> Optional[dict]:
        rows = self._q("SELECT * FROM trades WHERE status='OPEN' LIMIT 1")
        return dict(rows[0]) if rows else None

    def trade_exists(self, signal_key: str) -> bool:
        return bool(self._q("SELECT 1 FROM trades WHERE signal_key=?", (signal_key,)))

    def get_trade(self, trade_id: str) -> Optional[dict]:
        rows = self._q("SELECT * FROM trades WHERE id=?", (trade_id,))
        return dict(rows[0]) if rows else None

    def list_trades(self, flt: str = "all", limit: Optional[int] = None) -> list[dict]:
        where = FILTERS.get(flt)
        if where is None:
            raise ValueError(f"filtro sconosciuto: {flt}")
        sql = f"SELECT * FROM trades WHERE {where} ORDER BY signal_ts DESC, rowid DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [dict(r) for r in self._q(sql)]

    def closed_trades_chrono(self) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM trades WHERE status='CLOSED' ORDER BY exit_ts, rowid")]

    def count_trades(self) -> int:
        return self._q("SELECT COUNT(*) AS n FROM trades")[0]["n"]

    # ---- eventi / segnali -----------------------------------------------
    def add_event(self, type_: str, message: str, data: Optional[dict] = None) -> None:
        self._x("INSERT INTO events(ts,type,message,data) VALUES(?,?,?,?)",
                (utc_iso(), type_, message, json.dumps(data) if data is not None else None))

    def list_events(self, limit: int = 100) -> list[dict]:
        out = []
        for r in self._q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (int(limit),)):
            d = dict(r)
            d["data"] = json.loads(d["data"]) if d["data"] else None
            out.append(d)
        return out
