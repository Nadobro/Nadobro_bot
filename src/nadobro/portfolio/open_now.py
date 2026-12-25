"""What is open on one network now, sorted by owner: the user's own positions, what runs by
itself (bot, copies, typed plans), and whose every open order is.

Nado nets everything of an account into one position per market, so the user's own part is
what the bot and the copies do not explain. ``None`` always means "could not be read", never
"nothing". Blocking (database only, no venue call): run it on the DB pool."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Optional

from src.nadobro.db import query_all
from src.nadobro.portfolio import ledger

logger = logging.getLogger(__name__)

MARKET_MAKER = ("grid", "mid", "rgrid", "dgrid")
COPY = "Copy trading"
PLAN = "Your plan"
_X18 = Decimal(10 ** 18)


@dataclass(frozen=True)
class Holding:
    """One of the user's own positions. ``fees`` is what opening and closing it costs."""
    product_id: int
    market: str
    side: str
    size: Decimal
    result: Optional[Decimal] = None
    fees: Optional[Decimal] = None
    stop: Optional[float] = None
    stop_known: bool = True


@dataclass(frozen=True)
class Runner:
    """The running bot, or all copies together."""
    name: str
    result: Optional[Decimal] = None
    run: str = ""        # tells two runs of the same bot apart


@dataclass(frozen=True)
class OpenOrder:
    product_id: int
    market: str
    buy: bool
    size: Decimal
    price: Optional[Decimal]
    digest: str
    kind: str = "limit"
    is_trigger: bool = False
    sender: str = ""  # the isolated account it was placed from
    owner: str = ""  # "" is the user


@dataclass(frozen=True)
class OpenNow:
    network: str
    positions: Optional[list[Holding]] = None
    runners: Optional[list[Runner]] = None
    copies: list[int] = field(default_factory=list)  # the copies that run or still hold something
    plans: Optional[list[dict]] = None
    orders: Optional[list[OpenOrder]] = None
    orders_complete: bool = False  # the order book was read in full in this snapshot


def coin_of(name: Any) -> str:
    return str(name or "").upper().replace(":PERP-USDC", "").replace("-PERP", "")


def bot_name(strategy: str) -> str:
    return {"dn": "Delta Neutral", "vol": "Volume"}.get(strategy, "Market Maker")


def _try(what: str, user_id: int, read, *args):
    try:
        return read(*args)
    except Exception:  # noqa: BLE001 - unread is shown as unknown
        logger.warning("open now: %s not read user=%s", what, user_id, exc_info=True)
        return None


# ── what runs by itself ─────────────────────────────────────────

def _run_state(user_id: int, network: str) -> dict:
    from src.nadobro.strategy.bot_runtime import get_user_bot_state

    state = get_user_bot_state(user_id, network) or {}
    return state if state.get("running") else {}


def _run_result(user_id: int, network: str, strategy: str, state: dict) -> Optional[Decimal]:
    from src.nadobro.trading.live_session import get_live_session_snapshot
    from src.nadobro.trading.session_resolver import resolve_current_strategy_session

    session = resolve_current_strategy_session(user_id, network, strategy, state=state)
    if not session:
        return None
    live = get_live_session_snapshot(user_id, network, session, state=state)
    held = strategy == "vol" or not (live.get("position_unknown") or live.get("position_known") is False)
    if live.get("result_unknown") or not held or live.get("session_pnl_net") is None:
        return None
    return Decimal(str(live["session_pnl_net"]))


def _copies(user_id: int, network: str) -> list[dict]:
    from src.nadobro.trading.copy_service import get_user_copies

    # A paused copy without a position does nothing.
    return [c for c in get_user_copies(user_id, network) if c["open_positions"] or not c["paused"]]


def _plans(user_id: int, network: str) -> list[dict]:
    from src.nadobro.trading.desk_store import list_active_plans

    return list(list_active_plans(user_id, network))


def _strategy(state: dict) -> str:
    from src.nadobro.strategy.strategy_registry import normalize_strategy_id

    return normalize_strategy_id(state.get("strategy"))


# ── the user's own positions ────────────────────────────────────

def _positions(user_id: int, network: str, snapshot: dict, shared: bool, plans: Optional[list[dict]]) -> list[Holding]:
    from src.nadobro.quant.sltp_overshoot import close_fee_rate
    from src.nadobro.trading.live_session import _same_base, others_base

    legs: dict[tuple[int, str], list[dict]] = {}
    for row in snapshot["positions"]:
        if Decimal(row["amount"]):
            legs.setdefault((int(row["product_id"]), "long" if row["is_long"] else "short"), []).append(row)
    if not legs:
        return []
    rules = _try("stop losses", user_id, _stop_rules, user_id, network)
    opened = _try("open fees", user_id, ledger.open_fees, user_id, network) or {}
    planned = {coin_of(getattr(p.get("plan"), "product", None)) for p in plans or ()}
    rate = Decimal(str(close_fee_rate()))
    found = []
    for (pid, side), rows in legs.items():
        size = sum(abs(Decimal(r["amount"])) for r in rows)
        market = coin_of(rows[0].get("symbol"))
        result = fees = None
        others = others_base(user_id, network, pid) if shared else 0.0
        if others:
            net = float(sum(Decimal(r["amount"]) for (p, _s), rs in legs.items() if p == pid for r in rs))
            mine = net - others
            if _same_base(net, others) or mine * net <= 0 or (net > 0) != (side == "long"):
                continue  # all of it belongs to the bot or the copies
            size = Decimal(str(mine)).copy_abs().normalize()
        elif all(r.get("est_pnl") is not None for r in rows):
            result = sum(Decimal(r["est_pnl"]) for r in rows)
            worth = [abs(Decimal(r["notional_value"] or 0)) for r in rows]
            if opened.get(pid) is not None and all(worth):  # a position worth 0 was not valued
                fees = opened[pid] + rate * sum(worth)
        stop = next((r.get("stop_price") for r in rules or ()
                     if coin_of(r.get("product")) == market and str(r.get("side")).lower() == side), None)
        found.append(Holding(pid, market, side, size, result, fees, stop,
                             # A typed plan may carry its own stop loss, which is not in the rules.
                             stop_known=stop is not None or (rules is not None and plans is not None
                                                             and market not in planned)))
    return sorted(found, key=lambda h: h.market)


def _stop_rules(user_id: int, network: str) -> list[dict]:
    from src.nadobro.trading.stop_loss_service import list_active_stop_loss_rules

    return list_active_stop_loss_rules(user_id, network)


def _with_stops_on_nado(positions: list[Holding], orders: Optional[list[OpenOrder]], read: bool) -> list[Holding]:
    """A stop loss can also wait at Nado itself. ``read`` False: those orders are not known, so
    "no stop loss" cannot be said. Neither can it when one is not the user's, or too small."""
    def with_stop(h: Holding) -> Holding:
        stops = [o for o in orders or () if o.kind == "stop" and o.product_id == h.product_id]
        mine = [o for o in stops if not o.owner and o.price is not None]
        if sum(o.size for o in mine) >= h.size:
            first = max if h.side == "long" else min
            return replace(h, stop=float(first(o.price for o in mine)), stop_known=True)
        return h if read and not stops else replace(h, stop_known=False)

    return [h if h.stop is not None else with_stop(h) for h in positions]


# ── open orders ─────────────────────────────────────────────────

def _condition(trigger: Any) -> tuple[str, Any]:
    """("mid_price_above", price) for example. ("", None) for an order that waits for a time."""
    need = ((trigger or {}).get("price_trigger") or {}).get("price_requirement") or {}
    return next(((name, price) for name, price in need.items() if price is not None), ("", None))


def _parse(row: dict, network: str) -> Optional[dict]:
    """The fields both kinds of rows share. The trigger service nests its order twice."""
    from src.nadobro.config import get_product_name

    if not row.get("is_trigger"):
        amount = Decimal(str(row.get("amount") or 0))
        price = row.get("price")
        out = {"pid": row.get("product_id"), "digest": row.get("digest"), "amount": amount,
               "price": None if price is None else Decimal(str(price)), "sender": str(row.get("subaccount") or ""),
               "when": ""}
    else:
        outer = row.get("order") if isinstance(row.get("order"), dict) else {}
        order = outer.get("order") if isinstance(outer.get("order"), dict) else {}
        when, price = _condition(outer.get("trigger"))
        price = order.get("priceX18") if price is None else price
        out = {"pid": outer.get("product_id"), "digest": outer.get("digest"), "sender": "", "when": when,
               "amount": Decimal(str(order.get("amount") or 0)) / _X18,
               "price": None if price is None else Decimal(str(price)) / _X18}
    if out["pid"] is None or not out["digest"]:
        return None
    out["pid"], out["digest"] = int(out["pid"]), str(out["digest"]).lower()
    out["trigger"] = bool(row.get("is_trigger"))
    out["market"] = coin_of(row.get("product_name") or get_product_name(out["pid"], network=network))
    return out


def _tags(network: str, digests: list[str]) -> dict[str, dict]:
    """digest -> {source, session} for every order Nadobro placed."""
    rows = query_all(
        "SELECT lower(order_digest) AS digest, value->>'source' AS source, "
        "value->>'strategy_session_id' AS session FROM order_intents "
        "WHERE lower(order_digest) = ANY(%s) AND (intent_id LIKE %s OR intent_id LIKE %s)",
        (digests, f"engine:{network}:%", f"close:{network}:%"))
    return {r["digest"]: r for r in rows or []}


def _run_marks(user_id: int, network: str, state: dict) -> tuple[set[str], set[str], Optional[set[int]]]:
    """(session ids, digests, products) that belong to the running bot. Products None: any."""
    from src.nadobro.models.database import get_running_strategy_sessions
    from src.nadobro.strategy.pending_cleanup import product_ids_for

    sessions = {str(s["id"]) for s in get_running_strategy_sessions(user_id, network) if s.get("strategy") != "copy"}
    if state.get("strategy_session_id"):
        sessions.add(str(state["strategy_session_id"]))
    kept = list(state.get("grid_trigger_digests") or []) + [state.get("grid_stop_digest")]
    kept += list((state.get("_venue_stop") or {}).get("digests") or [])
    pids = product_ids_for(_strategy(state), str(state.get("product") or ""), network)
    return sessions, {str(d).lower() for d in kept if d}, None if pids is None else set(pids)


def _orders(user_id: int, network: str, snapshot: dict, state: dict, copies: list, plans: list) -> list[OpenOrder]:
    from src.nadobro.trading.order_intents import take_profit_digests

    parsed = [p for p in (_parse(r, network) for r in snapshot["open_orders"]) if p]
    if not parsed:
        return []
    digests = [p["digest"] for p in parsed]
    tags = _tags(network, digests)
    targets = take_profit_digests(network, digests)
    sessions, marked, products = _run_marks(user_id, network, state) if state else (set(), set(), set())
    net: dict[int, Decimal] = {}
    for row in snapshot.get("positions") or []:
        net[int(row["product_id"])] = net.get(int(row["product_id"]), Decimal(0)) + Decimal(row["amount"])

    def owner(p: dict) -> str:
        tag = tags.get(p["digest"]) or {}
        if state:
            name = bot_name(_strategy(state))
            if p["digest"] in marked or str(tag.get("session")) in sessions:
                return name
            # An order nobody tagged on the market of the bot may be one it has just placed.
            if not tag and (products is None or p["pid"] in products):
                return name
        if copies and tag.get("source") == "copy":
            return COPY
        return PLAN if plans and tag.get("source") == "desk" else ""

    def kind(p: dict) -> str:
        if p["digest"] in targets:
            return "target"
        if not p["trigger"]:
            return "limit"
        held = net.get(p["pid"], Decimal(0))
        if not p["when"] or held * p["amount"] >= 0 or abs(p["amount"]) > abs(held):
            return "trigger"
        return "target" if ("above" in p["when"]) == (held > 0) else "stop"

    return [OpenOrder(p["pid"], p["market"], p["amount"] > 0, abs(p["amount"]), p["price"], p["digest"],
                      kind(p), p["trigger"], p["sender"], owner(p)) for p in parsed]


# ── all of it ───────────────────────────────────────────────────

def read(user_id: int, network: str, snapshot: Optional[dict]) -> OpenNow:
    """``snapshot`` is the one of ``nado_sync`` for the same network, None when there is none."""
    snapshot = snapshot or {}
    state = _try("bot", user_id, _run_state, user_id, network)
    copies = _try("copies", user_id, _copies, user_id, network)
    plans = _try("plans", user_id, _plans, user_id, network)
    runners = None
    if state is not None and copies is not None:
        runners = []
        if state:
            sid = _strategy(state)
            runners.append(Runner(bot_name(sid), _try("bot result", user_id, _run_result, user_id, network, sid, state),
                                  f"{state.get('strategy_session_id')} {state.get('product')}"))
        if copies:
            runners.append(Runner(COPY, sum((Decimal(str(c["net_pnl"])) for c in copies), Decimal(0))))
    known = snapshot.get("positions") is not None and not (
        snapshot.get("positions_unknown") and not snapshot["positions"])
    positions = _try("positions", user_id, _positions, user_id, network, snapshot,
                     runners is None or bool(runners), plans) if known else None
    orders = None
    unread = bool(snapshot.get("open_orders_unknown") or snapshot.get("trigger_orders_unknown"))
    if (snapshot.get("open_orders") is not None and not (unread and not snapshot["open_orders"])
            and runners is not None and plans is not None):
        orders = _try("orders", user_id, _orders, user_id, network, snapshot, state, copies, plans)
    if positions:
        positions = _with_stops_on_nado(positions, orders, orders is not None and not (
            snapshot.get("trigger_orders_unknown") or snapshot.get("stale")))
    return OpenNow(network, positions, runners, [int(c["mirror_id"]) for c in copies or ()], plans, orders,
                   orders_complete=orders is not None and not unread and not snapshot.get("stale"))
