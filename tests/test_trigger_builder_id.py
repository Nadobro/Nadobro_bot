"""Every price trigger carries Nadobro's builder id and fee rate, like every other order.

The real client and the real SDK up to the HTTP transport: what is checked is what goes
over the wire."""
from __future__ import annotations

import asyncio

import pytest

from nado_protocol.trigger_client.types.models import Dependency
from nado_protocol.utils.order import (
    order_builder_fee_rate, order_builder_id, order_execution_type, order_is_trigger_order, order_reduce_only,
)
from tests.test_nado_client_unknown_outcome import PID, _response, _wire_digest, client, venue  # noqa: F401

OK = '{"status":"success","data":{"digest":"0x' + "ab" * 32 + '"}}'
REFUSED = '{"status":"failure","error_code":%s,"error":"%s"}'


def _entry(client, *, direction_is_buy=True, **kw):  # noqa: F811
    return asyncio.run(client.place_entry_trigger_order(
        product_id=PID, size=0.01, trigger_price=60000.0, direction_is_buy=direction_is_buy, **kw))


def _stop(client, *, long=True):  # noqa: F811
    return asyncio.run(client.place_reduce_only_stop(
        product_id=PID, close_size=0.01, stop_price=60000.0, position_is_long=long))


def _flags(body):
    a = int(body["place_order"]["order"]["appendix"])
    assert order_is_trigger_order(a)
    return order_builder_id(a) or 0, order_builder_fee_rate(a) or 0, order_reduce_only(a), int(order_execution_type(a))


def test_every_trigger_is_signed_with_the_builder_id_of_the_other_orders(client, venue):  # noqa: F811
    venue.reply = [_response(200, OK) for _ in range(5)]
    for res in (_entry(client), _entry(client, order_type="default"), _stop(client), _stop(client, long=False)):
        assert res["success"], res
    assert [_flags(b) for b in venue.executes] == [
        (1, 10, False, 1), (1, 10, False, 0), (1, 10, True, 0), (1, 10, True, 0)]
    assert client.place_order(PID, 0.01, 60000.0, is_buy=True)["success"]
    plain = int(venue.executes[-1]["place_order"]["order"]["appendix"])
    assert (order_builder_id(plain), order_builder_fee_rate(plain)) == (1, 10)


@pytest.mark.parametrize("place,side", [
    (_entry, "above"), (_stop, "below"), (lambda c: _stop(c, long=False), "above")])
def test_only_the_builder_bits_differ_from_the_sdks_own_call(client, venue, place, side):  # noqa: F811
    """The order, its price requirement, expiry and nonce are what the SDK's
    ``place_price_trigger_order`` puts on the wire."""
    from nado_protocol.utils.expiration import OrderType

    venue.reply = [_response(200, OK) for _ in range(2)]
    assert place(client)["success"]
    ours = venue.executes[0]["place_order"]
    order = ours["order"]
    client.client.context.trigger_client.place_price_trigger_order(
        product_id=PID, price_x18=order["priceX18"], amount_x18=order["amount"], sender=order["sender"],
        trigger_price_x18=str(60000 * 10 ** 18), trigger_type=f"mid_price_{side}",
        nonce=int(order["nonce"]), expiration=int(order["expiration"]),
        reduce_only=place is not _entry, order_type=OrderType.IOC if place is _entry else OrderType.DEFAULT)
    theirs = venue.executes[1]["place_order"]
    assert int(order.pop("appendix")) == int(theirs["order"].pop("appendix")) | 1 << 48 | 10 << 38
    assert ours.pop("signature") != theirs.pop("signature")
    assert ours == theirs


def test_a_rung_can_still_wait_for_another(client, venue):  # noqa: F811
    venue.reply = _response(200, OK)
    assert _entry(client, dependency=Dependency(digest="0x" + "cd" * 32, on_partial_fill=False))["success"]
    assert venue.executes[0]["place_order"]["trigger"]["price_trigger"]["dependency"] == {
        "digest": "0x" + "cd" * 32, "on_partial_fill": False}


def test_testnet_has_no_builder_registry(client, venue, monkeypatch):  # noqa: F811
    monkeypatch.setattr(client, "network", "testnet")
    venue.reply = [_response(200, OK) for _ in range(2)]
    assert _entry(client)["success"] and _stop(client)["success"]
    assert [_flags(b)[:2] for b in venue.executes] == [(0, 0), (0, 0)]


@pytest.mark.parametrize("env", [{}, {"NADO_BUILDER_ID": "x"}, {"NADO_BUILDER_ID": "1", "NADO_BUILDER_FEE_RATE": "11"}])
def test_a_stop_is_placed_without_a_builder_setting_and_an_entry_is_not(client, venue, monkeypatch, env):  # noqa: F811
    for key in ("NADO_BUILDER_ID", "NADO_BUILDER_FEE_RATE"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    venue.reply = _response(200, OK)
    refused = _entry(client)
    assert not refused["success"] and "Builder routing misconfigured" in refused["error"] and not venue.executes
    assert _stop(client)["success"]
    assert _flags(venue.executes[0]) == (0, 0, True, 0)


@pytest.mark.parametrize("code,text", [(2118, "Invalid builder"), (9999, "unknown Builder")])
def test_a_stop_the_venue_refuses_for_its_builder_is_sent_without_one(client, venue, code, text):  # noqa: F811
    venue.reply = [_response(200, REFUSED % (code, text)), _response(200, OK)]
    res = _stop(client)
    assert res["success"], res
    assert [_flags(b) for b in venue.executes] == [(1, 10, True, 0), (0, 0, True, 0)]
    assert res["local_digest"] == _wire_digest(client, venue.executes[1])
    venue.reply = _response(200, REFUSED % (code, text))
    venue.executes.clear()
    assert not _entry(client)["success"] and len(venue.executes) == 1


def test_a_stop_refused_for_another_reason_is_sent_once(client, venue):  # noqa: F811
    venue.reply = _response(200, REFUSED % (2006, "account health"))
    assert not _stop(client)["success"] and len(venue.executes) == 1


def test_a_stop_whose_reply_is_lost_is_never_sent_again(client, venue):  # noqa: F811
    from tests.test_nado_client_unknown_outcome import LOST

    venue.reply = LOST["read-timeout"]
    res = _stop(client)
    assert res["outcome_unknown"] and len(venue.executes) == 1
    assert res["digest"] == _wire_digest(client, venue.executes[0])


def test_the_second_request_of_a_refused_stop_is_paid_for(client, venue, monkeypatch):  # noqa: F811
    budget = [True, True, True, False]
    spent = []
    monkeypatch.setattr(client, "_gateway_allowed", lambda **kw: spent.append(kw["weight"]) or budget.pop(0))
    refusal = _response(200, REFUSED % (2118, "Invalid builder"))
    venue.reply = [refusal, _response(200, OK), refusal]
    assert _stop(client)["success"]
    assert spent == [5, 5] and len(venue.executes) == 2
    res = _stop(client)                                    # no budget left: the caller tries again
    assert not res["success"] and res["rate_limited"] and len(venue.executes) == 3


@pytest.mark.parametrize("place,buys,low_bits", [
    (_entry, True, 0x1201), (lambda c: _entry(c, order_type="default"), True, 0x1001),
    (lambda c: _entry(c, direction_is_buy=False), False, 0x1201),
    (_stop, False, 0x1801), (lambda c: _stop(c, long=False), True, 0x1801)])
def test_the_flags_the_digest_and_the_signature_belong_to_one_order(client, venue, place, buys, low_bits):  # noqa: F811
    """Flags bit by bit: version 1, order type (IOC = 1 << 9), reduce-only 1 << 11, price
    trigger 1 << 12, fee rate 10 << 38, builder 1 << 48. The signature is the bot's key over
    the digest the caller tracks."""
    from eth_account import Account

    venue.reply = _response(200, OK)
    res = place(client)
    order = venue.executes[0]["place_order"]["order"]
    assert int(order["appendix"]) == 1 << 48 | 10 << 38 | low_bits
    assert (int(order["amount"]) > 0) is buys
    assert res["local_digest"] == _wire_digest(client, venue.executes[0])
    signer = Account._recover_hash(
        bytes.fromhex(res["local_digest"][2:]), signature=venue.executes[0]["place_order"]["signature"])
    assert signer == client.client.context.trigger_client.linked_signer.address


def test_a_trigger_costs_what_it_did(client, venue, monkeypatch):  # noqa: F811
    spent = []
    monkeypatch.setattr(client, "_gateway_allowed", lambda **kw: spent.append((kw["weight"], kw["kind"])) or True)
    venue.reply = [_response(200, OK) for _ in range(2)]
    assert _entry(client)["success"] and _stop(client)["success"]
    assert spent == [(5, "execute")] * 2
