import json

import pytest
import requests

from rsi_bot.config import Config, ConfigError, apply_updates, load_config
from rsi_bot.exchange import ExchangeError, KrakenFuturesClient, count_gaps, parse_candles, split_closed

I = 1_800_000


def payload(*times, more=False):
    return {"candles": [{"time": t, "open": "100", "high": "101", "low": "99", "close": "100.5", "volume": 5}
                        for t in times], "more_candles": more}


class Resp:
    def __init__(self, status=200, data=None):
        self.status_code, self._d = status, data

    def json(self):
        if self._d is None:
            raise ValueError("no json")
        return self._d


class Session:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def client(session, now=I * 100 / 1000 * 1000 / 1000, retries=3):
    return KrakenFuturesClient("https://futures.kraken.com/", "PF_BNBUSD", "30m", I, retries=retries,
                               session=session, clock=lambda: 100 * I / 1000 + 10, sleep=lambda s: None)


# ---------------- parsing ----------------
def test_parse_documented_format_strings_and_ms():
    doc = {"candles": [{"time": 1620816960000, "high": "56475.0", "low": "55935.0", "open": "56294.0",
                        "close": "56250.0", "volume": 10824}], "more_candles": True}
    c = parse_candles(doc, 60_000)[0]
    assert (c.t, c.o, c.h, c.l, c.c, c.v) == (1620816960000, 56294.0, 56475.0, 55935.0, 56250.0, 10824.0)


@pytest.mark.parametrize("bad", [
    None, {}, {"candles": "x"},
    {"candles": [{"time": I, "open": "1", "high": "2", "low": "1"}]},                               # manca close
    {"candles": [{"time": I, "open": "a", "high": "2", "low": "1", "close": "1"}]},                  # non numerico
    {"candles": [{"time": I, "open": "1", "high": "0.5", "low": "1", "close": "1"}]},                # high < low
    {"candles": [{"time": I + 5, "open": "1", "high": "2", "low": "1", "close": "1"}]},              # non allineata
    {"candles": [{"time": I, "open": "0", "high": "2", "low": "0", "close": "1"}]},                  # prezzo 0
])
def test_parse_rejects_incomplete_or_inconsistent(bad):
    with pytest.raises(ExchangeError):
        parse_candles(bad, I)


def test_parse_rejects_unordered_or_duplicates():
    with pytest.raises(ExchangeError):
        parse_candles(payload(2 * I, I), I)
    with pytest.raises(ExchangeError):
        parse_candles(payload(I, I), I)


def test_split_closed_uses_only_closed_candles_and_finds_forming():
    cs = parse_candles(payload(10 * I, 11 * I, 12 * I), I)
    closed, forming = split_closed(cs, 12 * I + 5000, I)
    assert [c.t for c in closed] == [10 * I, 11 * I] and forming.t == 12 * I
    closed, forming = split_closed(cs, 13 * I, I)               # la 12 è appena chiusa
    assert [c.t for c in closed] == [10 * I, 11 * I, 12 * I] and forming is None


def test_gap_count():
    assert count_gaps(parse_candles(payload(10 * I, 11 * I, 13 * I), I), I) == 1


# ---------------- client ----------------
def test_client_fetch_ok_builds_correct_url_and_params():
    s = Session(Resp(200, payload(98 * I, 99 * I)))
    cs = client(s).fetch_candles(500)
    assert len(cs) == 2
    url, params = s.calls[0]
    assert url == "https://futures.kraken.com/api/charts/v1/trade/PF_BNBUSD/30m"
    assert params["to"] == 100 * I // 1000 + 10 and params["from"] < params["to"]


def test_client_retries_then_succeeds():
    s = Session(requests.ConnectionError("boom"), Resp(500), Resp(200, payload(99 * I)))
    assert len(client(s).fetch_candles(10)) == 1 and len(s.calls) == 3


def test_client_raises_after_retries_and_never_invents_data():
    s = Session(Resp(503), Resp(503), Resp(503))
    with pytest.raises(ExchangeError):
        client(s).fetch_candles(10)


def test_client_rejects_empty_non_json_and_truncated_responses():
    for resp in (Resp(200, {"candles": []}), Resp(200, None), Resp(200, payload(50 * I, 51 * I, more=True))):
        with pytest.raises(ExchangeError):
            client(Session(resp), retries=1).fetch_candles(10)


# ---------------- config ----------------
def test_defaults_match_spec():
    c = Config()
    assert (c.mode, c.rsi_period, c.overbought, c.oversold, c.midline) == ("PAPER", 14, 70, 30, 50)
    assert (c.size_mode, c.size_value, c.leverage, c.initial_balance, c.resolution) == ("PCR", 25, 1, 1000, "30m")


def test_live_mode_is_refused(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"mode": "LIVE"}))
    with pytest.raises(ConfigError):
        load_config(str(p), env={})


def test_env_and_file_overrides(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"leverage": 3, "size_value": 10}))
    c = load_config(str(p), env={"RSIBOT_LEVERAGE": "5", "RSIBOT_SL_ENABLED": "false"})
    assert c.leverage == 5 and c.size_value == 10 and c.sl_enabled is False


def test_unknown_config_field_is_rejected(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"api_key": "x"}))
    with pytest.raises(ConfigError):
        load_config(str(p), env={})


def test_apply_updates_validation():
    c = Config()
    new, errs = apply_updates(c, {"leverage": 5, "size_mode": "UNT", "size_value": 25})
    assert not errs and new.leverage == 5 and new.size_mode == "UNT"
    for bad in ({"leverage": 4}, {"size_value": 150}, {"mode": "LIVE"}, {"symbol": "X"}, {"size_mode": "BOH"},
                {"sl_value": 0}, {"fee_rate": 0.5}):
        same, errs = apply_updates(c, bad)
        assert errs and same is c
