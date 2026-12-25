"""The owner's example for every strategy on one ledger: $200 for the run, SL 5% ends it at
-$10 and TP 50% at +$100, fees and funding counted.

The real start, job, snapshot, rail, stop, close and message; the sessions, the fills (by
the real venue sync) and the funding are in Postgres. Fakes: the venue, the order-placing
engine cycle, and the two-leg and the spot close, which only note that they were asked.
The copy bot has no session rail: tests/trading/test_sltp_rule_copy.py."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from _life_rig import KEY, NET, UID, rig  # noqa: F401 - rig is a fixture
from src.nadobro.models import database as _db
from src.nadobro.trading import live_session as _ls

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs the local test Postgres")

PERP, SPOT = 2, 3
ENTRY, CLOSE = 100_000.0, 0.00043
FEE, FUNDING = 1.20, 0.50
PERPS = ("grid", "rgrid", "dgrid", "mid")
BOTS = (*PERPS, "vol", "dn")
SIZE = {**dict.fromkeys(PERPS, 0.08), "vol": 0.002, "dn": 0.002}
_REAL = {name: getattr(_db, name) for name in (
    "get_strategy_session_by_id", "get_active_strategy_session_for_strategy", "insert_strategy_session",
    "update_strategy_session", "get_running_strategy_sessions", "rollup_engine_session_pnl_funding",
    "rollup_session_from_trades")}
_REAL_LS = {name: getattr(_ls, name) for name in ("_load_foreign_fills", "_load_own_base")}


class Bot:
    def __init__(self, rig, strategy):  # noqa: F811
        from src.nadobro.db import execute

        self.rig, self.strategy, self.execute, self.seq = rig, strategy, execute, 0
        self.asked, self.balance, self.price = [], 0.0, {PERP: ENTRY, SPOT: ENTRY}

    def start(self, sl=5.0, tp=50.0):
        s = self.strategy
        self.rig.settings = {
            "notional_usd": 200.0, "cycle_notional_usd": 200.0, "session_margin_usd": 200.0,
            "fixed_margin_usd": 200.0, "sl_pct": sl, "tp_pct": tp, "rgrid_stop_loss_pct": sl,
            "rgrid_take_profit_pct": tp, "interval_seconds": 0,
            "auto_close_on_maintenance": 0}
        ok, msg = self.rig.br.start_user_bot(UID, s, "BTC", leverage=1 if s in ("vol", "dn") else 40, slippage_pct=1.0)
        assert ok, msg
        self.sid = self.rig.state()["strategy_session_id"]
        self.execute("UPDATE strategy_sessions SET started_at = now() - interval '5 hours' WHERE id = %s", (self.sid,))
        size = SIZE[s]
        if s in PERPS:
            self.fill(PERP, size, FEE)
        else:
            self.fill(SPOT, size, FEE)
            if s == "dn":
                self.fill(PERP, -size, 0.0)
        if s != "vol":
            self.funding(FUNDING)

    def _x18(self, value):
        return str(round(value * 1e9) * 10 ** 9)

    def fill(self, pid, base, fee, price=ENTRY, *, tagged=True, minutes=200):
        from src.nadobro.venue import nado_sync

        self.seq += 1
        digest = f"0xallbots{self.seq}"
        if tagged:
            tag = {"source": "strategy", "strategy_session_id": self.sid, "product_id": pid}
            self.execute("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES (%s, 'filled', %s::jsonb, %s)",
                         (f"t:{digest}", json.dumps(tag), digest))
        if pid == PERP:
            self.rig.venue.pos[PERP] = round(self.rig.venue.pos.get(PERP, 0.0) + base, 9)
            self.balance -= base * price + fee
        nado_sync._write_matches(UID, NET, [{
            "submission_idx": str(42_000_000 + self.seq), "product_id": pid, "product_name": "BTC-PERP" if pid == PERP else "KBTC",
            "digest": digest, "base_filled": self._x18(base), "quote_filled": self._x18(-base * price - fee),
            "fee": self._x18(fee), "isolated": False, "builder_id": 77 if tagged else 0,
            "order": {"digest": digest, "appendix": str((77 << 48 if tagged else 0) | 1)},
            "timestamp": int((datetime.now(timezone.utc) - timedelta(minutes=minutes)).timestamp())}])

    def funding(self, amount, minutes=60):
        from src.nadobro.venue import nado_sync

        self.balance -= amount
        nado_sync._write_funding(UID, NET, [{
            "type": "funding", "product_id": PERP, "amount": self._x18(amount),
            "balance_amount": self._x18(self.rig.venue.pos[PERP]), "rate_x18": "0", "oracle_price_x18": "0",
            "timestamp": int((datetime.now(timezone.utc) - timedelta(minutes=minutes)).timestamp())}])

    def at(self, result):
        """The price at which ending the run now leaves exactly ``result``."""
        size, costs = SIZE[self.strategy], FEE + (0.0 if self.strategy == "vol" else FUNDING)
        fixed = size * ENTRY * CLOSE if self.strategy == "dn" else 0.0     # the perp leg stays put
        price = (result + costs + fixed + size * ENTRY) / (size * (1 - CLOSE))
        self.price[PERP if self.strategy in PERPS else SPOT] = price

    def look(self, how="cycle"):
        """One job of the scheduler; what ended the run, or None."""
        state = self.rig.state()
        self.rig.kv[KEY] = json.dumps({**state, "last_run_ts": 0})
        self.rig.paused = how == "pause"
        if how == "rebuilt":
            self.rig.mp.setattr(self.rig.er, "RUNTIME", self.rig.er.EngineRuntime())
        asyncio.run(self.rig.job(strategy=self.strategy, **({"safety_only": True} if how == "safety" else {})))
        row = _REAL["get_strategy_session_by_id"](self.sid)
        assert self.rig.state()["running"] is (row["status"] == "running")
        return row.get("stop_reason") if row["status"] != "running" else None

    def positions(self, **_k):
        size = self.rig.venue.pos.get(PERP, 0.0)
        return [] if not size else [{
            "product_id": PERP, "product_name": "BTC-PERP", "amount": abs(size), "signed_amount": size,
            "side": "LONG" if size > 0 else "SHORT", "price": abs(self.balance / size), "v_quote_balance": self.balance}]


@pytest.fixture
def bots(rig):  # noqa: F811
    from src.nadobro.db import execute
    from src.nadobro.strategy import strategy_lifecycle

    def wipe():
        for table in ("trades_mainnet", "positions", "funding_payments_mainnet", "strategy_sessions"):
            execute(f"DELETE FROM {table} WHERE user_id = %s", (UID,))
        execute("DELETE FROM order_intents WHERE order_digest LIKE '0xallbots%%'")

    p, made = rig.mp.setattr, []
    for module in (rig.mdb, rig.br):
        for name, real in _REAL.items():
            if hasattr(module, name):
                p(module, name, real)
    for name, real in _REAL_LS.items():
        p(rig.ls, name, real)
    p(rig.ls, "get_live_session_snapshot", rig.real_snapshot)
    pair = {"product": "BTC", "spot_product_id": SPOT, "perp_product_id": PERP, "spot_symbol": "KBTC", "entry_allowed": True}
    p("src.nadobro.venue.product_catalog.get_dn_pair", lambda *_a, **_k: dict(pair))
    p(rig.br, "get_dn_pair", lambda *_a, **_k: dict(pair))
    p("src.nadobro.trading.copy_service.copied_products", lambda *_a: set())
    p("src.nadobro.quant.user_analytics.our_builder_id", lambda *_a: 77)
    p("src.nadobro.config.get_spot_product_id", lambda *_a, **_k: SPOT)
    p("src.nadobro.config.get_spot_metadata", lambda *_a, **_k: {})
    p(rig.br, "get_spot_product_id", lambda *_a, **_k: SPOT)
    p(rig.br, "list_volume_spot_product_names", lambda **_k: ["KBTC"])

    async def _cycle(*_a, **_k):
        return {"success": True, "action": "engine_ticked"}

    p(rig.er, "run_engine_cycle", _cycle)
    p(rig.er, "engine_v2_enabled", lambda: True)
    p(rig.venue, "get_product_min_notional_usd", lambda *_a: 20.0, raising=False)
    rig.mp.delenv("NADO_SLTP_CLOSE_FEE_BP", raising=False)

    def make(strategy):
        bot = Bot(rig, strategy)
        made.append(bot)
        p(rig.venue, "get_market_price", lambda pid, **_k: {
            "mid": bot.price[pid], "bid": bot.price[pid], "ask": bot.price[pid]})
        p(rig.venue, "get_all_positions", bot.positions)
        if strategy == "vol":
            p(rig.br, "cleanup_strategy_positions", lambda *_a: bot.asked.append("spot") or {"success": True})
        p(strategy_lifecycle, "_record_unseen_fills", lambda *_a, **_k: True)
        p(strategy_lifecycle, "close_delta_neutral_legs", lambda *_a, **_k: bot.asked.append("both") or {"success": True})
        return bot

    wipe()
    execute("INSERT INTO users (telegram_id) VALUES (%s) ON CONFLICT DO NOTHING", (UID,))
    yield make
    wipe()
    execute("DELETE FROM users WHERE telegram_id = %s", (UID,))


@pytest.mark.parametrize("how", ("cycle", "safety", "pause", "rebuilt"))
@pytest.mark.parametrize("strategy", BOTS)
@pytest.mark.parametrize("runs, ends, reason", ((-9.99, -10.0, "sl_hit"), (99.99, 100.0, "tp_hit")))
def test_the_owners_example(bots, strategy, how, runs, ends, reason):
    bot = bots(strategy)
    bot.start()
    bot.at(runs)
    assert bot.look(how) is None
    bot.at(ends)
    assert bot.look(how) == reason
    assert "$-10.00 / -5.00%" in bot.rig.notes[-1] or "$100.00 / 50.00%" in bot.rig.notes[-1]
    if strategy in PERPS:
        assert bot.rig.venue.closes == [(PERP, 0.08, True)]
    else:
        assert bot.asked == ["both" if strategy == "dn" else "spot"]


@pytest.mark.parametrize("strategy", BOTS)
def test_the_numbers_are_followed_while_it_runs_and_the_margin_is_not(bots, strategy):
    bot = bots(strategy)
    bot.start()
    bot.at(-12.0)
    bot.rig.settings.update(sl_pct=7.0, rgrid_stop_loss_pct=7.0, notional_usd=50.0, cycle_notional_usd=50.0,
                            session_margin_usd=50.0, fixed_margin_usd=50.0)
    assert bot.look() is None                           # 7% of the $200 it started with: $14
    bot.at(-9.0)
    bot.rig.settings.update(sl_pct=4.0, rgrid_stop_loss_pct=4.0)
    assert bot.look() == "sl_hit"
    assert "$-9.00 / -4.50%" in bot.rig.notes[-1]


@pytest.mark.parametrize("own", (0.5, -0.5))
@pytest.mark.parametrize("strategy", BOTS)
def test_what_the_user_trades_on_the_nado_site_meanwhile_is_not_the_runs(bots, strategy, own):
    """-$250 or more on their own order, then its funding. The totals kept for History and
    the performance page are the run's too."""
    bot = bots(strategy)
    bot.start()
    market = SPOT if strategy == "vol" else PERP
    if market == SPOT and own < 0:
        pytest.skip("coins cannot be sold short")
    before = _REAL["get_strategy_session_by_id"](bot.sid)
    bot.fill(market, own, 5.0, ENTRY + (500 if own > 0 else -500), tagged=False, minutes=100)
    if market == PERP:
        held = bot.rig.venue.pos[PERP]
        bot.funding(held * 10.0, minutes=30)            # $10 per coin: the run owes its own part
    bot.at(-5.0)
    assert bot.look() is None and bot.look("safety") is None
    after = _REAL["get_strategy_session_by_id"](bot.sid)
    share = 0.0 if strategy == "vol" else SIZE[strategy] * 10.0 * (-1 if strategy == "dn" else 1)
    assert after["total_funding_paid"] == pytest.approx(before["total_funding_paid"] + share)
    for key in ("total_fees_paid", "realized_pnl", "total_volume_usd"):
        assert after[key] == pytest.approx(before[key]), key
    bot.at(-10.0 + share)
    assert bot.look() == "sl_hit"
    if strategy in PERPS:                               # and theirs stays as it is
        assert [size for _pid, size, _r in bot.rig.venue.closes] == (pytest.approx([0.08]) if own > 0 else [])
