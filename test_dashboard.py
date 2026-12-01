import pytest

from rsi_bot.dashboard import create_app
from rsi_bot.rsi import rsi_wilder

from .conftest import build_path, feed, make_candles

SEED = 29
REMOTE = {"REMOTE_ADDR": "10.1.2.3"}


@pytest.fixture
def running(engine, client, clock):
    closes, _, i_back, i_exit = build_path("short")
    cs = make_candles(closes)
    feed(engine, client, clock, cs, SEED, i_back)
    return engine, client, clock, cs, i_back, i_exit


def test_chart_uses_exactly_the_same_rsi_as_the_engine(running):
    engine, client, clock, cs, i_back, _ = running
    app = create_app(engine)
    d = app.test_client().get("/api/chart").get_json()
    closes = [c[4] for c in d["candles"]]
    assert d["rsi"] == rsi_wilder(closes, 14)
    # i valori usati dal motore per decidere (ultima candela chiusa) coincidono con quelli mostrati
    full = rsi_wilder([c.c for c in cs[: i_back + 1]], 14)
    assert d["rsi"][-1] == full[-1]
    assert d["last_closed_ts"] == cs[i_back].t // 1000
    assert d["data_hash"] == engine.status()["data_hash"]
    assert d["levels"] == {"overbought": 70.0, "midline": 50.0, "oversold": 30.0}


def test_chart_contains_only_closed_candles_plus_separate_forming_candle(engine, client, clock):
    cs = make_candles(build_path("short")[0])
    client.candles = cs[: SEED + 1]
    clock.now = (cs[SEED].t + 1000) / 1000                    # l'ultima candela è in formazione
    engine.tick()
    d = create_app(engine).test_client().get("/api/chart").get_json()
    assert d["forming"][0] == cs[SEED].t // 1000
    assert d["candles"][-1][0] == cs[SEED - 1].t // 1000
    assert len(d["rsi"]) == len(d["candles"])


def test_chart_not_ready_before_first_data(engine):
    assert create_app(engine).test_client().get("/api/chart").get_json() == {"ready": False}


def test_status_payload_has_all_required_fields(running):
    engine, *_ = running
    s = create_app(engine).test_client().get("/api/status").get_json()
    for k in ("bot_state", "mode", "connection", "last_candle_ts", "last_update", "position", "stats", "preview", "config"):
        assert k in s
    for k in ("initial_balance", "balance", "total_profit", "total_loss", "net_pnl", "net_pnl_pct", "unrealized_pnl",
              "trades_total", "wins", "losses", "win_rate", "profit_factor", "max_drawdown"):
        assert k in s["stats"]
    p = s["position"]
    for k in ("side", "entry_price", "current_price", "qty", "allocated", "leverage", "margin", "pnl", "pnl_pct",
              "sl_price", "tp_price", "opened_at"):
        assert k in p
    for k in ("allocated", "leverage", "notional", "margin", "qty"):
        assert k in s["preview"]
    assert s["mode"] == "PAPER" and s["bot_state"] == "RUNNING"


def test_no_position_payload(engine):
    assert create_app(engine).test_client().get("/api/status").get_json()["position"] is None


def test_trades_filters_endpoint(running):
    engine, client, clock, cs, i_back, i_exit = running
    c = create_app(engine).test_client()
    assert len(c.get("/api/trades?filter=open").get_json()["trades"]) == 1
    assert len(c.get("/api/trades?filter=short").get_json()["trades"]) == 1
    assert len(c.get("/api/trades?filter=long").get_json()["trades"]) == 0
    assert c.get("/api/trades?filter=nope").status_code == 400
    feed(engine, client, clock, cs, i_back + 1, i_exit)
    assert len(c.get("/api/trades?filter=win").get_json()["trades"]) == 1
    assert len(c.get("/api/trades?filter=closed").get_json()["trades"]) == 1


def test_controls_require_token_when_configured(engine):
    c = create_app(engine, token="s3cret").test_client()
    assert c.post("/api/stop", environ_overrides=REMOTE).status_code == 401
    assert c.post("/api/stop", headers={"X-Dashboard-Token": "wrong"}, environ_overrides=REMOTE).status_code == 401
    assert engine.enabled is True
    assert c.post("/api/stop", headers={"X-Dashboard-Token": "s3cret"}, environ_overrides=REMOTE).status_code == 200
    assert engine.enabled is False
    assert c.post("/api/run", headers={"X-Dashboard-Token": "s3cret"}, environ_overrides=REMOTE).get_json()["ok"]
    assert engine.enabled is True


def test_controls_without_token_only_from_localhost(engine):
    c = create_app(engine).test_client()
    assert c.post("/api/stop", environ_overrides=REMOTE).status_code == 401
    assert c.post("/api/stop").status_code == 200            # test client = 127.0.0.1


def test_close_endpoint_and_config_endpoint(running):
    engine, *_ = running
    c = create_app(engine, token="t").test_client()
    h = {"X-Dashboard-Token": "t"}
    r = c.post("/api/config", json={"leverage": 2, "size_mode": "UNT", "size_value": 30}, headers=h, environ_overrides=REMOTE)
    assert r.status_code == 200 and r.get_json()["config"]["leverage"] == 2
    bad = c.post("/api/config", json={"leverage": 4}, headers=h, environ_overrides=REMOTE)
    assert bad.status_code == 400 and bad.get_json()["errors"]
    assert c.post("/api/config", json={"mode": "LIVE"}, headers=h, environ_overrides=REMOTE).status_code == 400
    r = c.post("/api/close", headers=h, environ_overrides=REMOTE)
    assert r.status_code == 200 and engine.db.get_open_trade() is None
    assert c.post("/api/close", headers=h, environ_overrides=REMOTE).status_code == 409


def test_health_endpoint_reflects_data_errors(engine, client, clock):
    c = create_app(engine).test_client()
    cs = make_candles(build_path("short")[0])
    feed(engine, client, clock, cs, SEED, SEED)
    assert c.get("/api/health").status_code == 200
    client.fail = True
    for _ in range(engine.cfg.max_fetch_failures):
        engine.tick()
    r = c.get("/api/health")
    assert r.status_code == 503 and r.get_json()["ok"] is False


def test_index_served_and_contains_required_sections(engine):
    html = create_app(engine).test_client().get("/").get_data(as_text=True)
    for needle in ("NESSUNA OPERAZIONE APERTA", "RUN", "STOP", "CLOSE POSITION", "Storico operazioni", "PCR", "UNT",
                   "lightweight-charts", "Profit factor", "Drawdown"):
        assert needle in html
