"""``query_collateral_flows``: money the owner moved, told apart from trading."""
from __future__ import annotations

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.venue import nado_archive as archive  # noqa: E402

PARENT = "0x" + "a" * 64
CHILD = "0x" + "b" * 64
OTHER = "0x" + "c" * 64
X18 = 10 ** 18


def _event(idx, etype, before, after, *, product_id=0, price=1, subaccount=PARENT, **extra):
    return {
        "submission_idx": str(idx), "event_type": etype, "product_id": product_id, "subaccount": subaccount,
        "pre_balance": {"spot": {"balance": {"amount": str(int(before * X18))}}},
        "post_balance": {"spot": {"balance": {"amount": str(int(after * X18))}}},
        "product": {"spot": {"oracle_price_x18": str(int(price * X18))}}, **extra,
    }


def _serve(monkeypatch, events, txs=()):
    sent = {}

    def post(_url, payload, **_kw):
        sent.update(payload)
        return {"events": list(events), "txs": list(txs)}

    monkeypatch.setattr(archive, "_post", post)
    return sent


def test_deposits_and_withdrawals_are_signed_usd_oldest_first(monkeypatch):
    _serve(monkeypatch, [
        _event(9, "withdraw_collateral", 1500, 1100),
        _event(5, "deposit_collateral", 1000, 1500),
        _event(7, "deposit_collateral", 0, 2, product_id=3, price=100),
    ])
    rows = archive.query_collateral_flows("mainnet", PARENT)
    assert [(r["idx"], r["usd"]) for r in rows] == [(5, 500.0), (7, 200.0), (9, -400.0)]


def test_a_transfer_to_its_own_isolated_margin_is_not_a_flow_but_one_to_someone_else_is(monkeypatch):
    _serve(
        monkeypatch,
        [_event(5, "transfer_quote", 1000, 800), _event(6, "transfer_quote", 800, 700)],
        [
            {"submission_idx": "5", "tx": {"transfer_quote": {"sender": PARENT, "recipient": CHILD}}},
            {"submission_idx": "6", "tx": {"transfer_quote": {"sender": PARENT, "recipient": OTHER}}},
        ],
    )
    rows = archive.query_collateral_flows("mainnet", PARENT, own_subaccounts={CHILD})
    assert [(r["idx"], r["usd"]) for r in rows] == [(6, -100.0)]


@pytest.mark.parametrize("answer", [None, [], {"events": "nope"}, {"events": [{"event_type": "deposit_collateral"}]}])
def test_unreadable_is_an_error_never_no_money_moved(monkeypatch, answer):
    monkeypatch.setattr(archive, "_post", lambda *_a, **_k: answer)
    with pytest.raises(archive.ArchiveReadUnavailable):
        archive.query_collateral_flows("mainnet", PARENT)


def test_no_events_is_a_real_answer(monkeypatch):
    _serve(monkeypatch, [])
    assert archive.query_collateral_flows("mainnet", PARENT) == []
