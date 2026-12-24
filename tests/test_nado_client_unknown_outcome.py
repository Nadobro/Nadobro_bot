"""Unknown-outcome contract at the REAL NadoClient + SDK boundary.

Findings: orders-http-timeout-marked-failed, unknownoutcomesiblings-04, infra-03.

A placement whose reply was lost (read timeout, reset, 5xx, unparseable body) may
be live on the venue. The client used to report it as a plain failure, so callers
re-sent it. It must say ``outcome_unknown`` and name the digest the order carries
if it landed. Only the HTTP transport is faked; signing and parsing are the SDK's.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
import requests
from eth_account import Account
from nado_protocol.engine_client import EngineClient
from requests.adapters import HTTPAdapter
from urllib3.exceptions import (
    ConnectTimeoutError, MaxRetryError, NameResolutionError, ProtocolError, SSLError as U3SSLError,
)

from src.nadobro.venue import nado_client as nc

PID = 2
# Not a repeated ASCII byte: pydantic v1 decodes such a sender to ``str`` and the
# SDK then fails to re-parse it. Real addresses are never valid UTF-8 like that.
MAIN = "0x" + "9f3c" * 10
CONTRACTS = SimpleNamespace(endpoint_addr="0x" + "22" * 20, chain_id="57073")


def _response(status: int, body: str, content_type: str = "application/json") -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = body.encode()
    r.headers["content-type"] = content_type
    r.url = "https://venue.test/execute"
    return r


class Venue:
    """Stands in for the HTTP transport; keeps every execute body it receives."""

    def __init__(self):
        self.reply = None
        self.executes: list[dict] = []

    def send(self, _adapter, request, **_kw):
        assert request.url.endswith("/execute"), request.url
        self.executes.append(json.loads(request.body))
        reply = self.reply
        if isinstance(reply, list):
            reply = reply.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


@pytest.fixture
def venue(monkeypatch):
    v = Venue()
    monkeypatch.setattr(HTTPAdapter, "send", lambda self, request, **kw: v.send(self, request, **kw))
    return v


@pytest.fixture
def client(monkeypatch, venue):
    monkeypatch.setattr(EngineClient, "get_contracts", lambda self: CONTRACTS)
    monkeypatch.setattr(nc, "_NETWORK_CONTRACTS", {})
    monkeypatch.setattr(nc, "_CONTRACTS_RETRY_AT", {})
    monkeypatch.setenv("NADO_BUILDER_ID", "1")
    monkeypatch.setenv("NADO_BUILDER_FEE_RATE", "10")
    key = ("mainnet", PID)
    for cache, value in (
        (nc._size_increment_cache, 0.001), (nc._size_increment_x18_cache, 10 ** 15),
        (nc._price_increment_cache, 1.0), (nc._price_increment_x18_cache, 10 ** 18),
        (nc._min_size_x18_cache, 0),
    ):
        monkeypatch.setitem(cache, key, value)
    c = nc.NadoClient(Account.create().key.hex(), "mainnet", main_address=MAIN)
    assert c.initialize()
    monkeypatch.setattr(c, "_gateway_allowed", lambda **_k: True)
    monkeypatch.setattr(c, "verify_linked_signer", lambda *_a, **_k: {"verified": True})
    return c


def _wire_digest(client, body: dict) -> str:
    """The digest of what was ACTUALLY put on the wire, computed independently."""
    from nado_protocol.utils.execute import OrderParams

    inner = body["place_order"]
    order = inner["order"]
    params = OrderParams(
        sender=order["sender"], priceX18=int(order["priceX18"]), amount=int(order["amount"]),
        expiration=int(order["expiration"]), nonce=int(order["nonce"]), appendix=int(order["appendix"]),
    )
    return client.client.context.engine_client.get_order_digest(params, inner["product_id"]).lower()


LOST = {
    "read-timeout": requests.exceptions.ReadTimeout("Read timed out. (read timeout=12)"),
    "reset": requests.exceptions.ConnectionError(
        ProtocolError("Connection aborted.", ConnectionResetError(54, "Connection reset by peer"))
    ),
    "tls-eof": requests.exceptions.SSLError(
        MaxRetryError(None, "/execute", U3SSLError("EOF occurred in violation of protocol"))
    ),
    "502-html": _response(502, "<html>Bad gateway</html>", "text/html"),
    "504-empty": _response(504, ""),
    "408": _response(408, "timeout", "text/plain"),
    "524-json": _response(524, '{"title":"Origin timeout","status":524,"error_code":524}'),
    "200-truncated": _response(200, '{"status":"succ'),
    "200-no-digest": _response(200, '{"status":"success","data":null}'),
}

REFUSED = {
    "connect-timeout": requests.exceptions.ConnectTimeout(
        MaxRetryError(None, "/execute", ConnectTimeoutError("connect timed out"))
    ),
    "dns": requests.exceptions.ConnectionError(
        MaxRetryError(None, "/execute", NameResolutionError("venue.test", None, OSError("no such host")))
    ),
    "tls-cert": requests.exceptions.SSLError(
        MaxRetryError(None, "/execute", U3SSLError("CERTIFICATE_VERIFY_FAILED"))
    ),
    "venue-rejection": _response(200, '{"status":"failure","error_code":2006,"error":"account health"}'),
    "rate-limited": _response(200, '{"status":"failure","error_code":1000,"error":"Too Many Requests"}'),
    "429": _response(429, "Too Many Requests", "text/plain"),
    "cloudflare-403": _response(403, "<!DOCTYPE html><title>Just a moment...</title>", "text/html"),
    "cloudflare-503": _response(503, "<!DOCTYPE html><title>Just a moment...</title>", "text/html"),
    "500-json-rejection": _response(500, '{"status":"failure","error_code":5000,"error":"Invalid value"}'),
}


@pytest.mark.parametrize("case", list(LOST))
def test_lost_reply_is_unknown_and_names_the_order(client, venue, case):
    venue.reply = LOST[case]
    res = client.place_limit_order(PID, 0.01, 60000.0, True, client_id=7)
    assert res["success"] is False
    assert res["outcome_unknown"] is True, res
    assert len(venue.executes) == 1, "an order that may be live must never be re-sent"
    assert res["digest"] == _wire_digest(client, venue.executes[0])
    assert "may" in res["error"] and "before" in res["error"], res["error"]
    nonce_ms = int(venue.executes[0]["place_order"]["order"]["nonce"]) >> 20
    assert res["accepts_until"] == pytest.approx(nonce_ms / 1000.0), "the venue's own acceptance deadline"


@pytest.mark.parametrize("case", list(REFUSED))
def test_a_definite_refusal_is_not_unknown(client, venue, case):
    venue.reply = REFUSED[case]
    res = client.place_limit_order(PID, 0.01, 60000.0, True)
    assert res["success"] is False
    assert not res.get("outcome_unknown"), res


def test_ip_query_only_stays_a_transient_refusal(client, venue, monkeypatch):
    from src.nadobro.venue import gateway_budget
    monkeypatch.setattr(gateway_budget, "record_ip_query_only", lambda *_a: None)
    venue.reply = _response(403, '{"reason":"ip_query_only","blocked":true}')
    res = client.place_limit_order(PID, 0.01, 60000.0, True)
    assert res["ip_query_only"] and res["rate_limited"] and not res.get("outcome_unknown")


def test_market_order_unknown_deadline_is_its_expiry(client, venue, monkeypatch):
    """An IOC expires 10s after signing, well before its nonce does."""
    monkeypatch.setattr(client, "get_market_price", lambda *_a, **_k: {"bid": 60000, "ask": 60001, "mid": 60000.5})
    venue.reply = LOST["read-timeout"]
    res = client.place_market_order(PID, 0.01, True)
    assert res["outcome_unknown"]
    order = venue.executes[0]["place_order"]["order"]
    assert res["accepts_until"] == pytest.approx(float(int(order["expiration"])))
    assert res["accepts_until"] < (int(order["nonce"]) >> 20) / 1000.0


def test_a_retry_whose_reply_is_lost_stops_the_size_ladder(client, venue):
    """The first attempt is refused for its size step; the retry's reply is lost.
    Trying the next candidate size would be a second live order."""
    venue.reply = [
        _response(200, '{"status":"failure","error_code":2000,"error":"Invalid order amount: not divisible by size_increment"}'),
        LOST["read-timeout"],
        _response(200, '{"status":"success","data":{"digest":"0x' + "ab" * 32 + '"}}'),
    ]
    assert client._is_size_increment_error("Invalid order amount: not divisible by size_increment")
    res = client.place_limit_order(PID, 1.234, 60000.0, True)
    assert res.get("outcome_unknown") is True, res
    assert len(venue.executes) == 2


def test_cancel_and_place_lost_reply_is_unknown(client, venue):
    venue.reply = LOST["read-timeout"]
    res = client.cancel_and_place(
        product_id=PID, cancel_digests=["0x" + "cd" * 32], size=0.01, price=60000.0, is_buy=True, client_id=3,
    )
    assert res["outcome_unknown"] is True, res
    assert len(venue.executes) == 1
    assert res["digest"] == _wire_digest(client, venue.executes[0]["cancel_and_place"])
    venue.reply = REFUSED["venue-rejection"]
    assert not client.cancel_and_place(
        product_id=PID, cancel_digests=["0x" + "cd" * 32], size=0.01, price=60000.0, is_buy=True,
    ).get("outcome_unknown")


@pytest.mark.parametrize("kind", ["entry", "stop"])
def test_trigger_lost_reply_is_unknown_and_names_the_trigger(client, venue, kind):
    def place():
        if kind == "entry":
            return asyncio.run(client.place_entry_trigger_order(
                product_id=PID, size=0.01, trigger_price=60000.0, direction_is_buy=True))
        return asyncio.run(client.place_reduce_only_stop(
            product_id=PID, close_size=0.01, stop_price=60000.0, position_is_long=True))

    venue.reply = LOST["read-timeout"]
    res = place()
    assert res["outcome_unknown"] is True, res
    assert len(venue.executes) == 1
    assert res["digest"] == _wire_digest(client, venue.executes[0])
    venue.reply = REFUSED["venue-rejection"]
    assert not place().get("outcome_unknown")
    # Our digest equals the one the venue echoes, and the 7-day life is unchanged.
    venue.reply = _response(200, '{"status":"success","data":{"digest":"0x' + "ab" * 32 + '"}}')
    ok = place()
    sent = venue.executes[-1]
    assert ok["success"] and ok["local_digest"] == _wire_digest(client, sent)
    import time
    assert int(sent["place_order"]["order"]["expiration"]) == pytest.approx(time.time() + 7 * 86400, abs=30)


@pytest.mark.parametrize("op", ["mint", "burn"])
def test_vault_lost_reply_is_unknown(client, venue, monkeypatch, op):
    engine = client.client.context.engine_client
    monkeypatch.setattr(engine, "tx_nonce", lambda _s: 1)
    call = client.mint_nlp if op == "mint" else client.burn_nlp
    venue.reply = LOST["read-timeout"]
    res = call(5.0)
    assert res["success"] is False and res["outcome_unknown"] is True
    venue.reply = REFUSED["venue-rejection"]
    assert not call(5.0).get("outcome_unknown")


def test_vault_nonce_read_timeout_is_a_definite_failure(client, monkeypatch):
    """The nonce is READ before anything is sent; losing that reply moved nothing."""
    sent = []

    def send(self, request, **_kw):
        sent.append(request.url)
        raise requests.exceptions.ReadTimeout("Read timed out.")

    monkeypatch.setattr(HTTPAdapter, "send", send)
    res = client.mint_nlp(5.0)
    assert sent and not any(u.endswith("/execute") for u in sent)
    assert res["success"] is False and not res.get("outcome_unknown")


@pytest.mark.parametrize("fault,unknown", [
    (TimeoutError("no reply"), True),
    (ConnectionError("ws v2 connection closed"), True),
    (ConnectionRefusedError("refused"), False),
])
def test_ws_v2_fault_then_rest_refusal(client, venue, monkeypatch, fault, unknown):
    """The socket may have delivered the order before it failed. The REST fallback
    re-sends the SAME signed order, so its refusal (a duplicate) proves nothing."""
    from src.nadobro.venue import nado_ws_actions

    def send(*_a, **_k):
        raise fault

    monkeypatch.setattr(nado_ws_actions, "v2_enabled", lambda: True)
    monkeypatch.setattr(nado_ws_actions, "send_execute_sync", send)
    venue.reply = REFUSED["venue-rejection"]
    res = client.place_limit_order(PID, 0.01, 60000.0, True)
    assert res["success"] is False and bool(res.get("outcome_unknown")) is unknown


# -- protective stops below the venue minimum (gridengine-8) -------------------
def _order_type_on_the_wire(body: dict) -> str:
    from nado_protocol.utils.order import order_execution_type

    return order_execution_type(int(body["place_order"]["order"]["appendix"])).name


@pytest.mark.parametrize("size,expected", [(0.00167, "IOC"), (0.01, "DEFAULT")])
def test_long_stop_under_the_minimum_is_sent_marketable(client, venue, monkeypatch, size, expected):
    """A $100 rung's stop is worth ~$99, so the resting-order minimum refused it on
    every tick and the long had no venue stop. Sized as asked: a stop never grows."""
    monkeypatch.setitem(nc._size_increment_cache, ("mainnet", PID), 0.00001)
    monkeypatch.setitem(nc._size_increment_x18_cache, ("mainnet", PID), 10 ** 13)
    monkeypatch.setitem(nc._min_size_x18_cache, ("mainnet", PID), 100 * 10 ** 18)
    venue.reply = _response(200, '{"status":"success","data":{"digest":"0x' + "ab" * 32 + '"}}')
    res = asyncio.run(client.place_reduce_only_stop(
        product_id=PID, close_size=size, stop_price=59500.0, position_is_long=True))
    assert res["success"] is True, res
    assert _order_type_on_the_wire(venue.executes[0]) == expected
    assert int(venue.executes[0]["place_order"]["order"]["amount"]) == -round(size * 1e5) * 10 ** 13


@pytest.mark.parametrize("kind", ["entry", "stop"])
def test_trigger_on_an_isolated_only_market_is_refused_clearly(client, venue, kind):
    """gridengine-11: the isolated flag was dropped and a CROSS order was signed."""
    if kind == "entry":
        res = asyncio.run(client.place_entry_trigger_order(
            product_id=PID, size=0.01, trigger_price=60000.0, direction_is_buy=True, isolated=True))
    else:
        res = asyncio.run(client.place_reduce_only_stop(
            product_id=PID, close_size=0.01, stop_price=60000.0, position_is_long=True, isolated=True))
    assert venue.executes == [], "a cross-margin order was sent for an isolated-only market"
    assert res["success"] is False and "isolated" in res["error"].lower()


# -- the event loop must not wait for the wallet budget (infra-09) -------------
@pytest.mark.parametrize("call", ["cancel", "cancel_trigger", "stop", "entry"])
def test_budget_waits_and_order_prep_run_off_the_loop(client, venue, monkeypatch, call):
    import threading

    blocking: dict[str, bool] = {}

    def record(name, result):
        def inner(*_a, **_k):
            blocking[name] = threading.current_thread() is threading.main_thread()
            return result
        return inner

    monkeypatch.setattr(client, "_gateway_allowed", record("budget", False))
    monkeypatch.setattr(client, "_warm_product_increment_cache", record("prep", None))
    ops = {
        "cancel": lambda: client.cancel_orders(product_id=PID, digests=["0x1"]),
        "cancel_trigger": lambda: client.cancel_trigger_orders(product_id=PID, digests=["0x1"]),
        "stop": lambda: client.place_reduce_only_stop(
            product_id=PID, close_size=0.01, stop_price=60000.0, position_is_long=True),
        "entry": lambda: client.place_entry_trigger_order(
            product_id=PID, size=0.01, trigger_price=60000.0, direction_is_buy=True),
    }
    res = asyncio.run(ops[call]())
    assert res["rate_limited"] is True
    assert "budget" in blocking and not any(blocking.values()), blocking
