"""Dashboard web (Flask). Legge SOLO dallo stato del motore e dal database:
i grafici usano lo snapshot (candele + RSI) scritto dal motore, quindi gli stessi dati dei segnali.

Sicurezza: le azioni (RUN / STOP / CLOSE / config) richiedono l'header X-Dashboard-Token uguale a
DASHBOARD_TOKEN. Senza token configurato sono accettate solo da localhost.
"""
from __future__ import annotations

import hmac
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

from .database import FILTERS, utc_iso

STATIC_DIR = Path(__file__).parent / "static"


def create_app(engine, token: str | None = None) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["JSON_SORT_KEYS"] = False

    def authorized() -> bool:
        if token:
            return hmac.compare_digest(request.headers.get("X-Dashboard-Token", ""), token)
        return request.remote_addr in ("127.0.0.1", "::1")

    def deny():
        return jsonify(ok=False, error="non autorizzato: token dashboard mancante o errato"), 401

    @app.get("/")
    def index():
        resp = send_from_directory(STATIC_DIR, "index.html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/api/health")
    def health():
        st = engine.status()
        ok = st["error"] is None
        return jsonify(ok=ok, state=st["bot_state"], connection=st["connection"]["state"],
                       last_update=st["last_update"], error=st["error"]), (200 if ok else 503)

    @app.get("/api/status")
    def status():
        return jsonify(engine.status())

    @app.get("/api/chart")
    def chart():
        snap = engine.db.get_kv("snapshot")
        if not snap:
            return jsonify(ready=False)
        markers = []
        for t in engine.db.list_trades("all"):
            markers.append({"id": t["id"], "side": t["side"], "status": t["status"],
                            "entry_time": t["signal_ts"] // 1000, "entry_price": t["entry_price"],
                            "exit_time": t["exit_ts"] // 1000 if t["exit_ts"] else None,
                            "exit_price": t["exit_price"], "exit_reason": t["exit_reason"],
                            "sl_price": t["sl_price"], "tp_price": t["tp_price"], "pnl": t["pnl"]})
        return jsonify(ready=True, trades=markers, **snap)

    @app.get("/api/trades")
    def trades():
        flt = request.args.get("filter", "all")
        if flt not in FILTERS:
            return jsonify(ok=False, error=f"filtro non valido: {flt}"), 400
        return jsonify(ok=True, trades=engine.db.list_trades(flt))

    @app.get("/api/events")
    def events():
        return jsonify(events=engine.db.list_events(int(request.args.get("limit", 60))))

    @app.get("/api/config")
    def get_config():
        return jsonify(engine.status()["config"])

    @app.post("/api/config")
    def set_config():
        if not authorized():
            return deny()
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not body:
            return jsonify(ok=False, error="corpo JSON mancante"), 400
        ok, errs = engine.update_config(body)
        return (jsonify(ok=True, config=engine.status()["config"]) if ok
                else (jsonify(ok=False, errors=errs), 400))

    @app.post("/api/run")
    def run():
        if not authorized():
            return deny()
        engine.set_enabled(True)
        return jsonify(ok=True, state=engine.status()["bot_state"])

    @app.post("/api/stop")
    def stop():
        if not authorized():
            return deny()
        engine.set_enabled(False)
        return jsonify(ok=True, state=engine.status()["bot_state"])

    @app.post("/api/close")
    def close_position():
        if not authorized():
            return deny()
        ok, msg = engine.manual_close()
        return jsonify(ok=ok, message=msg), (200 if ok else 409)

    return app
