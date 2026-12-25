"""More and the pages behind it: wallet, disconnect, language, price limit, result cards and
the network switch. ``router.ACCOUNT`` lists the buttons that lead here.

``opens`` sends the buttons and menu words of the older messages to these pages. None of
them acts by itself any more: an old "switch" or "unlink" button opens the review.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from src.nadobro.core.async_utils import fire_and_forget, run_blocking, run_blocking_db, run_blocking_sdk_capped
from src.nadobro.handlers.account import run_holds
from src.nadobro.handlers.network_guard import network_of, network_unknown_message, network_unknown_query
from src.nadobro.handlers.state_reset import clear_state_after_network_switch
from src.nadobro.handlers.taps import endings, show
from src.nadobro.handlers.taps.router import NETWORK, Tap
from src.nadobro.i18n import _ACTIVE_LANG, LANGUAGE_LABELS, get_active_language
from src.nadobro.notify.alert_service import get_user_alerts
from src.nadobro.screens import portfolio as pf
from src.nadobro.screens.kit import HOME, MORE, button, keyboard
from src.nadobro.screens.start import LATER
from src.nadobro.strategy import network_switch
from src.nadobro.strategy.bot_runtime import get_user_bot_state
from src.nadobro.strategy.strategy_registry import normalize_strategy_id
from src.nadobro.trading import copy_service, desk_store, stop_loss_service
from src.nadobro.trading.live_session import get_live_session_snapshot
from src.nadobro.trading.session_resolver import resolve_current_strategy_session
from src.nadobro.users.settings_service import (
    every_result_card, get_user_settings, set_every_result_card, update_user_settings,
)
from src.nadobro.users.user_service import (
    get_user, remove_user_private_key, update_user_language, wallet_change_refusal,
)
from src.nadobro.users.wallet_handover import read_signer_registration
from src.nadobro.venue.nado_sync import get_cached_snapshot

logger = logging.getLogger(__name__)

# How long a tap waits for Nado before the page is shown without the answer.
WALLET_WAIT_SECONDS = 1.0
WALLET_CHECK_SECONDS = 10.0
# Older than this, a stored position or balance is not shown as a fact.
FRESH_SECONDS = 120.0
DONE_KEY = "x_done"  # user_data: (message, button) of the last switch or disconnect that went through
PLANS_KEY = "x_switch_plans"  # user_data: how many plans the user agreed to cancel with a switch


# ── small pieces ────────────────────────────────────────────────

async def no_network(t: Tap) -> None:
    """The user's network could not be read, so nothing is done."""
    home = keyboard([button("Home", HOME)])
    if t.query is not None:
        await network_unknown_query(t.query, kind="account", telegram_id=t.telegram_id, reply_markup=home)
    else:
        await network_unknown_message(t.message, kind="account", telegram_id=t.telegram_id, reply_markup=home)


async def _home(t: Tap) -> None:
    from src.nadobro.handlers.taps import daily

    await daily.home(t)


def _button_of(t: Tap) -> tuple:
    return getattr(t.message, "message_id", None), t.args


def _bot_name(strategy: str) -> str:
    return {"vol": "Volume", "dn": "Delta Neutral"}.get(normalize_strategy_id(strategy), "Market Maker")


def _market(product) -> str:
    return str(product or "").upper().removesuffix("-PERP")


def linked_address(user) -> str:
    """The wallet a working key is stored for, or ''."""
    if user is None or not user.main_address or not user.linked_signer_address or not user.encrypted_linked_signer_pk:
        return ""
    return user.main_address


# ── More and its settings ───────────────────────────────────────

async def more(t: Tap) -> None:
    def read():
        user = get_user(t.telegram_id)
        network = network_of(user)
        if network is None:
            return None
        try:
            alerts = len(get_user_alerts(t.telegram_id, network))
        except Exception:  # policy: degrade-ok(the page says the count is loading)
            logger.warning("alerts unreadable user=%s", t.telegram_id, exc_info=True)
            alerts = None
        _, settings = get_user_settings(t.telegram_id)
        return network, linked_address(user), settings.get("slippage"), alerts, every_result_card(t.telegram_id)

    known = await run_blocking_db(read)
    if known is None:
        return await no_network(t)
    network, address, limit, alerts, every = known
    await t.show(pf.more(network=network, address=address or None, price_limit=limit, alerts=alerts,
                         language=get_active_language(), every_card=every))


async def language(t: Tap, code: str | None = None) -> None:
    if code in LANGUAGE_LABELS:
        await run_blocking_db(update_user_language, t.telegram_id, code)
        _ACTIVE_LANG.set(code)
    linked = linked_address(await run_blocking_db(get_user, t.telegram_id))
    await t.show(pf.language(current=get_active_language(), back=MORE if linked else LATER))


async def price_limit(t: Tap, value: str | None = None) -> None:
    chosen = next((v for v in pf.PRICE_LIMITS if value and _number(value) == v), None)
    if chosen is None:
        _, settings = await run_blocking_db(get_user_settings, t.telegram_id)
    else:
        _, settings = await run_blocking_db(
            update_user_settings, t.telegram_id, lambda s: s.update({"slippage": float(chosen)}))
    await t.show(pf.price_limit(current=settings.get("slippage")))


def _number(value: str) -> float | None:
    try:
        return float(value)
    except ValueError:
        return None


async def cards(t: Tap) -> None:
    choice = t.args[1] if len(t.args) > 1 else ""
    if choice in ("all", "ask"):
        await run_blocking_db(set_every_result_card, t.telegram_id, choice == "all")
    await t.show(pf.result_cards(every_card=await run_blocking_db(every_result_card, t.telegram_id)))


# ── wallet ──────────────────────────────────────────────────────

def _fresh_account(telegram_id: int, network: str) -> dict:
    """The last sync of the account, or {} when it is old, failed or incomplete."""
    snapshot = get_cached_snapshot(telegram_id, network) or {}
    if snapshot.get("positions_unknown") or snapshot.get("stale") or _old(snapshot.get("monotonic_ts")):
        return {}
    return snapshot


def _old(ts) -> bool:
    return time.time() - float(ts or 0) > FRESH_SECONDS


def _free_to_use(telegram_id: int, network: str):
    """What Nado lets the user open new trades with. None: not known."""
    snapshot = _fresh_account(telegram_id, network)
    return (snapshot.get("summary") or {}).get("funds_available")


async def wallet(t: Tap) -> None:
    from src.nadobro.handlers.callbacks import interaction_seq
    from src.nadobro.handlers.taps import start
    from src.nadobro.venue.nado_sync import sync_user

    user = await run_blocking_db(get_user, t.telegram_id)
    network, address = network_of(user), linked_address(user)
    if network is None:
        return await no_network(t)
    if not address:
        return await start.connect(t)

    async def read():
        key_ok, _ = await asyncio.gather(
            run_blocking_sdk_capped(read_signer_registration, t.telegram_id, address, user.linked_signer_address,
                                    network, timeout_seconds=WALLET_CHECK_SECONDS, default=None),
            sync_user(t.telegram_id, network=network, reason="ui", max_age_ms=2000), return_exceptions=True)
        return pf.wallet(network=network, address=address, free=_free_to_use(t.telegram_id, network),
                         key_ok=key_ok if isinstance(key_ok, bool) else None)

    answer = fire_and_forget(read(), name="wallet-page")
    done, _ = await asyncio.wait({answer}, timeout=WALLET_WAIT_SECONDS)
    if done:
        await t.show(answer.result())
        return
    shown = await t.show(pf.wallet(network=network, address=address, key_ok=None,
                                   free=_free_to_use(t.telegram_id, network))) or t.message
    chat = getattr(shown, "chat_id", None) or t.telegram_id
    seen = interaction_seq(chat)

    async def fill_in():
        screen = await answer
        if interaction_seq(chat) == seen:  # the user is still on this page
            await show.redraw(shown, screen)

    fire_and_forget(fill_in(), name="wallet-page-fill")


async def disconnect(t: Tap) -> None:
    """x:pf:disconnect:<n>:<tail>:<stop losses> removes the key. Anything else opens the review."""
    confirmed = len(t.args) == 4
    if confirmed and t.context.user_data.get(DONE_KEY) == _button_of(t):
        return
    user = await run_blocking_db(get_user, t.telegram_id)
    network, address = network_of(user), linked_address(user)
    if network is None:
        return await no_network(t)
    if not address:
        return await more(t)
    bot, where, refusal, stops = await run_blocking_db(_what_needs_the_key, t.telegram_id)
    if (confirmed and NETWORK.get(t.args[1]) == network and address.lower().endswith(t.args[2].lower())
            and not bot and not refusal and t.args[3] == pf.stops_code(stops)):
        return await _remove_key(t, network, address)

    t.context.user_data.pop(DONE_KEY, None)
    if bot:
        screen = pf.disconnect(network=where, address=address, stop_markets=[], bot=bot)
    elif refusal:
        screen = pf.wallet_in_use(network=network, reason=refusal, again="wallet:revoke_steps")
    else:
        screen = pf.disconnect(network=network, address=address, stop_markets=stops)
    await t.show(screen)


def _what_needs_the_key(telegram_id: int):
    for network in network_switch.NETWORKS:
        state = get_user_bot_state(telegram_id, network)
        if state.get("running"):
            return _bot_name(state.get("strategy")), network, None, None
    refusal = wallet_change_refusal(telegram_id)
    try:
        stops = [_market(rule.get("product")) for network in network_switch.NETWORKS
                 for rule in stop_loss_service.list_active_stop_loss_rules(telegram_id, network) or []]
    except Exception:  # policy: degrade-ok(the review then names no market, and says they all end)
        logger.warning("stop losses unreadable user=%s", telegram_id, exc_info=True)
        stops = None
    return "", "", refusal, stops


async def _remove_key(t: Tap, network: str, address: str) -> None:
    shown = await t.show(pf.disconnecting(network=network, address=address)) or t.message
    removed, message = await run_blocking(remove_user_private_key, t.telegram_id, network)
    if not removed:
        await show.redraw(shown, pf.wallet_in_use(network=network, reason=message, again="wallet:revoke_steps"))
        return
    t.context.user_data[DONE_KEY] = _button_of(t)
    # The second line names what may still be open on that wallet.
    await show.redraw(shown, pf.disconnected(network=network, address=address, still_live=message.partition("\n")[2]))


# ── network ─────────────────────────────────────────────────────

def _holding(telegram_id: int, network: str, state: dict, markets):
    """What the run holds, and whether the user holds something of their own on that market.
    From our own records, so a tap never waits for Nado. ``markets``: the open positions of a
    fresh sync, or None. (None, None): not known."""
    strategy = normalize_strategy_id(state.get("strategy"))
    if strategy in ("dn", "vol"):  # the record has one of the two sides, or none of the spot coins
        return None, None
    try:
        session = resolve_current_strategy_session(telegram_id, network, strategy, state=state)
        if not session:
            return None, None
        live = get_live_session_snapshot(telegram_id, network, session, state=state, client=None)
    except Exception:  # policy: degrade-ok(the review says that the size is not known)
        logger.warning("run position unreadable user=%s", telegram_id, exc_info=True)
        return None, None
    if live.get("position_unknown") or live.get("position_known") is False:
        return None, None
    own, market = bool(live.get("foreign_size")), _market(state.get("product"))
    if not live.get("has_position"):
        # No stored position reads as flat too, so only a fresh sync can say "nothing".
        return ([], own) if markets is not None and (own or market not in markets) else (None, None)
    if _old(live.get("position_synced_ts")):
        return None, None
    return [pf.Holding(market, live["position_size"], live.get("position_value") or None)], own


def _leaving(telegram_id: int, network: str) -> dict:
    """Everything the switch review lists. A failed read raises: it is never "nothing runs"."""
    state = get_user_bot_state(telegram_id, network)
    snapshot = _fresh_account(telegram_id, network)
    markets = [_market(p.get("symbol") or p.get("product_name"))
               for p in snapshot.get("positions") or []] if snapshot else None
    bots, bot_market, own_there = [], "", False
    if state.get("running"):
        holding, own_there = _holding(telegram_id, network, state, markets)
        bot_market = _market(state.get("product"))
        bots.append(pf.Bot(_bot_name(state.get("strategy")), holding=holding,
                           run=f"{state.get('strategy_session_id')} {state.get('product')}"))
    positions = None
    if markets is not None and own_there is not None:
        positions = list(dict.fromkeys(m for m in markets if m and (m != bot_market or own_there)))
    return {
        "bots": bots,
        "plans": len(desk_store.list_active_plans(telegram_id, network) or []),
        "positions": positions,
        "stop_markets": list(dict.fromkeys(
            _market(r.get("product")) for r in stop_loss_service.list_active_stop_loss_rules(telegram_id, network) or [])),
        "copying": any(not c.get("stop_requested") for c in copy_service.get_user_copies(telegram_id, network) or []),
    }


async def nothing_runs(telegram_id: int, network: str) -> bool:
    leaving = await run_blocking_db(_leaving, telegram_id, network)
    return not leaving["bots"] and not leaving["plans"]


async def network_review(t: Tap, target: str | None = None) -> None:
    network = await t.network()
    if network is None:
        return await no_network(t)
    if target == network:
        return await more(t)
    t.context.user_data.pop(DONE_KEY, None)
    await t.show(pf.network(network=network, **await run_blocking_db(_leaving, t.telegram_id, network)))


async def switch(t: Tap) -> None:
    """x:pf:switch:<n>:<what the review listed> and x:pf:switchretry:<n>."""
    action, tag, *listed = (*t.args, "")
    if t.context.user_data.get(DONE_KEY) == _button_of(t):
        return
    network = await t.network()
    if network is None:
        return await no_network(t)
    if NETWORK.get(tag) != network:  # an old review: the user has left that network
        return await _home(t)
    now = await run_blocking_db(_leaving, t.telegram_id, network)
    # A refused stop leaves no bot running, so one that runs at a retry was started since.
    # Plans stay when a bot fails to stop: the user agreed to as many as the review counted.
    agreed = (not now["bots"] and now["plans"] <= t.context.user_data.get(PLANS_KEY, 0) if action == "switchretry"
              else listed[0] == pf.run_code(now["bots"], now["plans"]))
    if not agreed:
        await t.show(pf.network(network=network, **now))
        return
    t.context.user_data[PLANS_KEY] = now["plans"]
    running = await run_blocking_db(_running, t.telegram_id, network)
    shown = await t.show(pf.network_working(network=network)) or t.message
    target = "testnet" if network == "mainnet" else "mainnet"
    try:
        result = await run_blocking(network_switch.switch_network, t.telegram_id, target)
    except Exception:  # policy: degrade-ok(the switch only changes the network as its last step)
        logger.exception("network switch failed user=%s", t.telegram_id)
        network_now = await t.network()
        if network_now is None:
            await show.redraw(shown, pf.switch_unknown(network=network))
            return
        if network_now != target:
            await show.redraw(shown, pf.network_refused(network=network))
            return
        result = network_switch.NetworkSwitchResult(True, network, target)
    if not result.switched:
        failed = [i for i in result.items if i.kind == network_switch.STRATEGY
                  and i.outcome == network_switch.FAILED and i.label]
        await show.redraw(shown, pf.network_refused(
            network=network, bot=_bot_name(failed[0].label) if failed else "",
            stopped=result.error == network_switch.ERR_FLIP_FAILED))
        return
    t.context.user_data[DONE_KEY] = _button_of(t)
    await clear_state_after_network_switch(t.context, t.telegram_id)
    left_open = [i for i in result.items if i.warning == network_switch.POSITION_MAY_BE_OPEN]
    if left_open:
        await show.redraw(shown, pf.position_may_be_open(left=network, markets=[_market(i.product) for i in left_open]))
    else:
        await _home(t)
        if running:
            fire_and_forget(_result_of_run(t, network, *running), name=f"switch-result-{t.telegram_id}")


def _running(telegram_id: int, network: str) -> Optional[tuple[int, bool]]:
    """The run a switch stops, and whether it holds anything. None: no run, or not readable."""
    try:
        state = get_user_bot_state(telegram_id, network)
        run = int(state.get("strategy_session_id") or 0) if state.get("running") else 0
        return (run, bool(run_holds(run, network, telegram_id))) if run else None
    except Exception:  # policy: degrade-ok(only the result message needs it; the switch goes on)
        logger.warning("run before the switch unreadable user=%s", telegram_id, exc_info=True)
        return None


async def _result_of_run(t: Tap, network: str, run: int, held: bool) -> None:
    """How the run that the switch has stopped ended, with its PnL card, as after every other stop."""
    try:
        await endings.deliver(t.query.message if t.query is not None else t.message,
                              *await endings.conclude(t.telegram_id, network, run, done=True, held=held))
    except Exception:  # policy: degrade-ok(the switch is done; the run is in the history)
        logger.warning("result of run %s not sent user=%s", run, t.telegram_id, exc_info=True)


# ── buttons of older messages ───────────────────────────────────

async def opens(t: Tap, data: str) -> bool:
    """Draw the page an older button, menu word or typed "open my wallet" asks for.
    False: it belongs to another area."""
    from src.nadobro.handlers.taps import start

    if data.startswith(("nav:wallet:", "nav:settings:")):
        data = data.removeprefix("nav:")
    area, action, value = (*data.split(":"), "", "")[:3]
    if data == "nav:help":
        await start.help_page(t)
    elif data in ("nav:quick_start", "onboarding:resume"):
        await _home(t)
    elif data in ("home:mode", "nav:mode"):
        await network_review(t)
    elif area == "mode":
        await network_review(t, action)
    elif area == "onb":
        if action == "lang":
            await start.first_language(t, value)
        else:
            await start.connect(t, accept=True)
    elif area == "wallet":
        if action == "network":
            await network_review(t, value)
        elif action in ("revoke_steps", "revoke_confirm", "remove_active"):
            await disconnect(t)
        else:
            await wallet(t)
    elif area == "settings":
        # The default leverage and the risk profile have no page any more: the trade screen
        # asks for the leverage of each trade.
        if action in ("slippage_menu", "slippage"):
            await price_limit(t, value)
        elif action in ("language_menu", "language"):
            await language(t, value)
        else:
            await more(t)
    else:
        return False
    return True
