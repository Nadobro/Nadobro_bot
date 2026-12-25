"""Portfolio, orders, history, close all, More and its pages, and the network switch.

New callbacks. ``n`` is the network of the card, "m" or "t": when it is not the network the
user is on now, nothing is sent. ``code`` stands for what the card listed (``open_code``,
``run_code`` or ``order_code`` over a fresh read): when it differs, draw the review again. Code "unknown" means the card had
no list and said so: act on whatever is open or running.

  x:pf:page:<window>:<page>    portfolio with the next positions
  x:pf:closeall:<n>:<code>     stop bots, copies and plans first, then close every perp position
  x:pf:closecheck:<n>          read again what the last close all left, send nothing
  x:pf:cancelall:<n>:<code>    cancel the user's own open orders, never the orders of a bot
  x:pf:switch:<n>:<code>       stop what runs on n, then change to the other network
  x:pf:switchretry:<n>         repeat an unconfirmed switch away from n; a bot started since
                               then gets the review instead
  x:pf:cards                   the page "result cards"
  x:pf:cards:all, :ask         save the choice, draw the page again
  x:pf:disconnect:<n>:<tail>:<code>  remove the key, only if the linked address still ends in tail
                               and ``stops_code`` of the stop losses that end is the same

Shared, in kit.py: x:tr:pos:<n>:<market> (that position), x:mm (the Market Maker start card) and
x:home:more (the More page).

Existing callbacks that now draw these screens: portfolio:view|refresh|orders|history,
portfolio:performance (the Bots half of History), portfolio:close_all_confirm,
portfolio:cancel_all_confirm, settings:view (More as well), settings:slippage_menu,
settings:language_menu, home:mode (the switch review), wallet:view, wallet:revoke_steps.
"""
from __future__ import annotations

import hashlib
import html
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Sequence, Union

from src.nadobro import i18n
from src.nadobro.screens import kit
from src.nadobro.screens.kit import (
    BLUE, HISTORY, HOME, MORE, OPEN_BOT, ORDERS, PORTFOLIO, RED, Html, Screen, block, button, keyboard, level, net,
    open_nado, page as text_page, pick, position_action, quote, rows, say, sentences, word,
)

Number = Union[int, float, Decimal]

POSITIONS_SHOWN = 8
ORDERS_SHOWN = 6
REVIEW_SHOWN = 12
NAMES_SHOWN = 4  # more markets than this are counted, not listed, inside a sentence
PRICE_LIMITS = (0.5, 1, 2, 3, 5)

TRADE, WALLET = "nav:trade", "wallet:view"
CARDS = "x:pf:cards"


# ── what the screens are given ──────────────────────────────────

@dataclass(frozen=True)
class Position:
    """One of the user's own positions. ``result`` is before fees, ``after_fees`` what closing
    now would leave. ``stop`` None means no stop loss, unless ``stop_known`` is False."""
    market: str
    side: str  # "long" or "short"
    result: Optional[Number] = None
    after_fees: Optional[Number] = None
    stop: Optional[Number] = None
    stop_known: bool = True
    size: Optional[Number] = None


@dataclass(frozen=True)
class Holding:
    market: str
    size: Optional[Number] = None
    value: Optional[Number] = None


@dataclass(frozen=True)
class Bot:
    """A running bot, or copy trading. ``holding``: None is unknown, () is nothing.
    ``run`` tells two runs with the same name apart."""
    name: str
    result: Optional[Number] = None
    holding: Optional[Sequence[Holding]] = None
    run: str = ""


@dataclass(frozen=True)
class Order:
    """``kind``: "limit", "trigger" (sent when the price is reached), "stop" or "target"."""
    market: str
    buy: bool
    size: Optional[Number]
    price: Optional[Number]
    digest: str = ""
    kind: str = "limit"


@dataclass(frozen=True)
class Closed:
    """A line of History. ``card`` is the id its PnL card is opened with, None without one."""
    name: str  # the market of a trade, or "BTC Grid" for a bot run
    result: Optional[Number]
    seconds: Optional[Number] = None
    side: str = ""
    card: Optional[int] = None
    liquidated: bool = False


@dataclass(frozen=True)
class Part:
    """One thing that close all works on: a position (``market``, ``side``) or a ``bot``."""
    state: str  # "working", "done" or "unconfirmed"
    market: str = ""
    side: str = ""
    bot: str = ""
    result: Optional[Number] = None


# ── callbacks ───────────────────────────────────────────────────

def _other(network: str) -> str:
    return "testnet" if kit.is_real(network) else "mainnet"


def _on(action: str, network: str) -> str:
    """An existing callback with the network tag today's handlers check."""
    return f"{action}:{kit.network_name(network).lower()}"


def _code(parts: Sequence[str]) -> str:
    return hashlib.sha1("\n".join(sorted(parts)).encode()).hexdigest()[:8]


def open_code(positions: Optional[Sequence[Position]], bots: Optional[Sequence[Bot]], plans: int = 0) -> str:
    """What the close all review listed. Results are left out: they move all the time."""
    if positions is None or bots is None:
        return "unknown"
    return _code([f"p {p.market} {p.side} {kit.plain(p.size)}" for p in positions]
                 + [f"b {b.name}" for b in bots] + [f"plans {plans}"])


def run_code(bots: Optional[Sequence[Bot]], plans: int = 0) -> str:
    """What the switch review said will stop."""
    return "unknown" if bots is None else _code([f"b {b.name} {b.run}" for b in bots] + [f"plans {plans}"])


def stops_code(markets: Optional[Sequence[str]]) -> str:
    """The stop losses that the disconnect review said will end."""
    return "unknown" if markets is None else _code(sorted(set(markets)))


def order_code(orders: Sequence[Order]) -> str:
    return _code([o.digest or f"{o.market} {o.buy} {kit.plain(o.size)} {kit.plain(o.price)}" for o in orders])


def _cancel_action(order: Order, network: str) -> str:
    return _on(f"portfolio:cancel_order:d:{kit.short_digest(order.digest)}", network)


# ── small pieces ────────────────────────────────────────────────

def _bot(name: str) -> str:
    return {"Volume": word("Volume"), "Copy trading": word("Copy trading"),
            "Your plan": word("Your plan")}.get(name, name)


def _named(market: str, side: str) -> Union[Html, str]:
    if side == "long":
        return say("{market_name} long", market_name=market)
    if side == "short":
        return say("{market_name} short", market_name=market)
    return market


def _and(names: Sequence[str]) -> Union[Html, str]:
    if len(names) < 2:
        return "".join(names)
    return say("{names} and {last_name}", names=", ".join(names[:-1]), last_name=names[-1])


def _waiting(since: Optional[float]) -> Optional[Html]:
    return None if since is None else say(
        "🟡 Waiting for Nado. These figures are from {moment}.", moment=kit.clock(since))


def _pages(older: Optional[str], newer: Optional[str]) -> list:
    return [button("Newer", newer) if newer else None, button("Older", older) if older else None]


# ── portfolio ───────────────────────────────────────────────────

def _position_line(p: Position) -> Html:
    name, result = _named(p.market, p.side), kit.signed(p.result)
    if not p.stop_known:
        return say("{trade}  **{result}**, stop loss not checked", trade=name, result=result)
    if p.stop is None:
        return say("{trade}  **{result}**, no stop loss", trade=name, result=result)
    return say("{trade}  **{result}**, stop loss {stop}", trade=name, result=result, stop=level(p.stop))


def _closed_title(window: str) -> Html:
    return {
        "24h": say("**Closed in the last 24 hours**"),
        "7d": say("**Closed in the last 7 days**"),
        "30d": say("**Closed in the last 30 days**"),
        "all": say("**Everything closed so far**"),
    }[window]


def _closed_line(result: Optional[Number], fees: Optional[Number], count: Optional[int]) -> Html:
    if count == 0:
        return say("**nothing**")
    if result is None or fees is None:
        return say("**{closed_result}** after fees", closed_result=kit.signed(result))
    return say("**{closed_result}** after {closed_fees} in fees",
               closed_result=kit.signed(result), closed_fees=kit.worth(fees))


def portfolio(*, network: str, total: Optional[Number], free: Optional[Number],
              positions: Optional[Sequence[Position]], bots: Optional[Sequence[Bot]],
              closed_result: Optional[Number], closed_fees: Optional[Number],
              closed_count: Optional[int] = None, window: str = "24h", page: int = 0,
              open_orders: Optional[int] = None, updated: Optional[float] = None,
              stale_since: Optional[float] = None) -> Screen:
    name = kit.network_name(network)
    shown = list(positions or ())
    last_page = max(0, (len(shown) - 1) // POSITIONS_SHOWN)
    page = max(0, min(page, last_page))
    start = page * POSITIONS_SHOWN
    visible = shown[start:start + POSITIONS_SHOWN]

    title = (say("**{account_total}** in your account · {network}", account_total=kit.usd(total), network=name)
             if total is not None else
             say("Your account  **{account_total}** · {network}", account_total=kit.usd(total), network=name))
    free_line = (say("{free_part} of it free to use", free_part=kit.usd(free))
                 if total is not None and free is not None else
                 say("Free to use  **{amount}**", amount=kit.usd(free)))

    unknown = positions is None or bots is None
    if unknown or shown or bots:
        lines = [say("{bot_name}  **{result}** after fees", bot_name=_bot(b.name), result=kit.signed(b.result))
                 for b in bots or ()]
        lines += [_position_line(p) for p in visible]
        if bots is None:
            lines.append(say("Bots  **{state}**", state=kit.loading()))
        if positions is None:
            lines.append(say("Positions  **{state}**", state=kit.loading()))
        if last_page:
            lines.append(say("Positions not shown here  **{count}**", count=len(shown) - len(visible)))
        now = block(say("**Open now**, positions before fees"), quote(*lines))
    else:
        now = say("No position is open and no bot is running.")
        if open_orders:
            now = block(now, say("Open orders  **{count}**", count=open_orders))

    windows = [pick("24h", "portfolio:view:24h", chosen=window == "24h"),
               pick("7d", "portfolio:view:7d", chosen=window == "7d"),
               pick("30d", "portfolio:view:30d", chosen=window == "30d"),
               button("All", "portfolio:view:all", chosen=window == "all")]
    of_positions = [
        pick(p.market if p.result is None else f"{p.market} {kit.signed(p.result)}",
               position_action(network, p.market)) for p in visible]
    turn = [
        button("Previous positions", f"x:pf:page:{window}:{page - 1}") if page else None,
        button("More positions", f"x:pf:page:{window}:{page + 1}") if page < last_page else None]
    return Screen(
        text_page(
            block(title, free_line, _waiting(stale_since)),
            now,
            block(_closed_title(window), quote(_closed_line(closed_result, closed_fees, closed_count))),
            None if stale_since is not None or (positions is None and bots is None) else kit.updated(updated),
        ),
        keyboard(
            windows,
            *rows(of_positions, 2),
            turn,
            [] if unknown or shown or bots else [button("Trade", TRADE, BLUE)],
            [button("History", HISTORY), button("Orders", ORDERS)],
            # Kept while the figures are unknown: closing must stay possible.
            [button("Close all positions", _on("portfolio:close_all_confirm", network), RED)]
            if unknown or shown or bots else [],
            [button("Refresh", f"x:pf:page:{window}:{page}" if page else f"portfolio:refresh:{window}"),
             button("Home", HOME)],
        ),
    )


def no_account(*, network: str) -> Screen:
    return Screen(say("**No Nado account is connected** · {network}", network=kit.network_name(network)),
                  keyboard([button("Connect my Nado account", WALLET, BLUE)], [button("Home", HOME)]))


# ── open orders ─────────────────────────────────────────────────

def _order_line(number: int, o: Order) -> Html:
    v = {"number": number, "order_price": level(o.price)}
    if o.kind == "stop":
        return say("{number}  {asset} stop loss at **{order_price}**", asset=o.market, **v)
    if o.kind == "target":
        return say("{number}  {asset} take profit at **{order_price}**", asset=o.market, **v)
    v["order_size"] = kit.coins(o.size, o.market) if o.size is not None else o.market
    if o.kind == "trigger":
        return (say("{number}  Buys **{order_size}** if the price reaches **{order_price}**", **v) if o.buy else
                say("{number}  Sells **{order_size}** if the price reaches **{order_price}**", **v))
    return (say("{number}  Buy **{order_size}** at **{order_price}**", **v) if o.buy else
            say("{number}  Sell **{order_size}** at **{order_price}**", **v))


def orders(*, network: str, orders: Optional[Sequence[Order]], page: int = 0,
           others: Sequence[tuple[str, int]] = (), cancel_unconfirmed: bool = False,
           updated: Optional[float] = None) -> Screen:
    """The user's own orders. ``others``: (name, orders) of a running bot, copy or plan. Those are
    only counted: cancelled one by one, the bot would place them again."""
    name = kit.network_name(network)
    found = list(orders or ())
    last_page = max(0, (len(found) - 1) // ORDERS_SHOWN)
    page = max(0, min(page, last_page))
    start = page * ORDERS_SHOWN
    visible = list(enumerate(found, start=1))[start:start + ORDERS_SHOWN]
    if orders is None:
        title = say("**Your open orders: {count}** · {network}", count=kit.loading(), network=name)
    elif found:
        title = say("**Your open orders: {count}** · {network}", count=len(found), network=name)
    else:
        title = say("**You have no open orders** · {network}", network=name)
    return Screen(
        text_page(
            block(title, say("🔴 Needs you. Nado did not confirm the cancel, so the order may still be open.")
                  if cancel_unconfirmed else None),
            quote(*(_order_line(n, o) for n, o in visible)) if visible else None,
            say("An order you place at your own price waits here until the market reaches it.")
            if orders is not None and not found else None,
            block(*(say("{bot_name} has its own orders: {count}. They are cancelled when you stop it.",
                        bot_name=_bot(owner), count=count) for owner, count in others)) if others else None,
            None if orders is None else kit.updated(updated),
        ),
        keyboard(
            *rows([button("Cancel {number}  {asset}", _cancel_action(o, network), number=n, asset=o.market)
                    for n, o in visible if o.digest], 2),
            _pages(f"portfolio:orders:{page + 1}" if page < last_page else None,
                   f"portfolio:orders:{page - 1}" if page else None),
            [button("Cancel all orders", _on("portfolio:cancel_all_confirm", network), RED)] if len(found) > 1 else [],
            [button("Trade", TRADE, BLUE)] if orders is not None and not found else [],
            [button("Refresh", f"portfolio:orders:{page}"), button("Back", PORTFOLIO)],
        ),
    )


def cancel_all(*, network: str, orders: Sequence[Order], others: Sequence[str] = (),
               updated: Optional[float] = None) -> Screen:
    if not orders:  # the last one filled or was cancelled since the button was drawn
        return Screen(say("**You have no open orders** · {network}", network=kit.network_name(network)),
                      keyboard([button("Trade", TRADE, BLUE)], [button("Back", PORTFOLIO)]))
    stops = sum(o.kind == "stop" for o in orders)
    return Screen(
        text_page(
            say("**Cancel all your open orders?** · {network}", network=kit.network_name(network)),
            quote(say("Orders  **{count}**", count=len(orders)),
                  say("Stop losses among them  **{count}**", count=stops) if stops else None),
            say("Your positions stay open, without those stop losses.") if stops else say("Your positions stay open."),
            block(*(say("{bot_name} keeps its own orders.", bot_name=_bot(b)) for b in others)) if others else None,
            kit.updated(updated),
        ),
        keyboard([button("Cancel them all", f"x:pf:cancelall:{net(network)}:{order_code(orders)}", RED)],
                 [button("Keep them", ORDERS)]),
    )


def cancelling(*, network: str) -> Screen:
    return Screen(block(say("**Cancelling your orders** · {network}", network=kit.network_name(network)),
                        say("🟡 In progress")), keyboard([button("Home", HOME)]))


# ── history ─────────────────────────────────────────────────────

def no_card(*, network: str) -> Screen:
    return Screen(say("**This result card is not available** · {network}", network=kit.network_name(network)),
                  keyboard([button("History", HISTORY), button("Home", HOME)]))


def _history_line(number: int, item: Closed, bots: bool) -> Html:
    v = {"number": number, "trade": _named(item.name, item.side), "result": kit.signed(item.result)}
    if item.liquidated:
        return say("{number}  {trade}  **{result}**, liquidated", **v)
    if item.seconds is None:
        return say("{number}  {trade}  **{result}**", **v)
    v["time"] = kit.lasted(item.seconds)
    return say("{number}  {trade}  **{result}**, ran {time}", **v) if bots else say(
        "{number}  {trade}  **{result}**, held {time}", **v)


def _history_title(result, page: int, name: str, empty: bool) -> Html:
    v = {"result": kit.signed(result), "network": name}
    if page:
        return (say("**This page: {result}** · {network}", **v) if result is None else
                say("**{result} on this page** · {network}", **v))
    if empty:
        return say("**Nothing closed in the last 24 hours** · {network}", network=name)
    return (say("**Last 24 hours: {result}** · {network}", **v) if result is None else
            say("**{result} in the last 24 hours** · {network}", **v))


def history(*, network: str, items: Optional[Sequence[Closed]], result: Optional[Number], page: int = 0,
            has_older: bool = False, bots: bool = False) -> Screen:
    """``page`` 0 holds the last 24 hours and ``result`` is their total. Later pages hold what
    was closed before that, and ``result`` is the total of the page. ``bots``: finished runs."""
    name = kit.network_name(network)
    here = "portfolio:performance" if bots else HISTORY
    items_shown = list(items or ())
    first = None
    if items is None:
        text = text_page(say("**Your history is loading** · {network}", network=name))
        first = button("Refresh", f"{here}:{page}")
    elif not items_shown and not page and not has_older:
        if bots:
            text = text_page(say("**No bot run has finished yet** · {network}", network=name),
                             say("A run appears here when its bot has stopped, with the result after fees."))
            first = pick("Market Maker", kit.MARKET_MAKER, BLUE)
        else:
            text = text_page(say("**You have not closed a trade yet** · {network}", network=name),
                             say("A trade appears here when it is closed, with the result after fees."))
            first = button("Trade", TRADE, BLUE)
    else:
        text = text_page(
            block(_history_title(result, page, name, not items_shown),
                  None if not items_shown else say("After fees. Tap one to see its card.")
                  if any(i.card is not None for i in items_shown) else say("After fees.")),
            quote(*(_history_line(n, i, bots) for n, i in enumerate(items_shown, 1))) if items_shown else None)
    card = "portfolio:share_pnl:{}" if bots else "portfolio:share_pnl:vp:{}"
    return Screen(text, keyboard(
        [button("Trades", HISTORY, chosen=not bots), button("Bots", "portfolio:performance", chosen=bots)],
        *rows([pick(f"{n}  {i.name}", card.format(i.card)) for n, i in enumerate(items_shown, 1)
                if i.card is not None], 3),
        [first],
        _pages(f"{here}:{page + 1}" if has_older else None, f"{here}:{page - 1}" if page else None),
        [button("Back", PORTFOLIO)],
    ))


# ── close all ───────────────────────────────────────────────────

def close_all(*, network: str, positions: Optional[Sequence[Position]], bots: Optional[Sequence[Bot]],
              plans: int = 0, complete: bool = True, updated: Optional[float] = None,
              stale_since: Optional[float] = None) -> Screen:
    """``complete`` False: Nado did not answer, so ``positions`` are the last known ones."""
    name = kit.network_name(network)
    unknown = positions is None or bots is None or not complete
    if not unknown and not positions and not bots and not plans:
        return Screen(
            say("**There is nothing to close** · {network}", network=name),
            keyboard([button("Orders", ORDERS), button("Portfolio", PORTFOLIO)], [button("Home", HOME)]))
    lines = []
    for b in bots or ():
        v = {"bot_name": _bot(b.name), "result": kit.signed(b.result)}
        lines.append(say("{bot_name}  stops, result **{result}**", **v) if b.result is None else
                     say("{bot_name}  stops at about **{result}**", **v))
    for p in list(positions or ())[:REVIEW_SHOWN]:
        v = {"trade": _named(p.market, p.side), "result": kit.signed(p.after_fees)}
        lines.append(say("{trade}  result **{result}**", **v) if p.after_fees is None else
                     say("{trade}  about **{result}**", **v))
    hidden = len(positions or ()) - REVIEW_SHOWN
    if hidden > 0:
        lines.append(say("Also closes, not listed here  **{count}**", count=hidden))
    if plans:
        lines.append(say("Cancels plans  **{count}**", count=plans))
    lines.append(say("Also cancels  all open orders"))
    code = "unknown" if unknown else open_code(positions, bots, plans)
    return Screen(
        text_page(
            block(say("**Close all your positions?** · {network}", network=name), _waiting(stale_since)),
            quote(*lines),
            say("Nado is not answering, so this list may not be complete. Every bot is stopped and every "
                "position is closed, also those not listed.") if unknown else None,
            say("It closes at the market price. Coins you hold on spot are not sold."),
            None if unknown or stale_since is not None else kit.updated(updated),
        ),
        keyboard([button("Close all now", f"x:pf:closeall:{net(network)}:{code}", RED)],
                 [button("Keep them", PORTFOLIO)]),
    )


def _part_name(part: Part) -> Union[Html, str]:
    return _bot(part.bot) if part.bot else _named(part.market, part.side)


def _part_line(part: Part) -> Html:
    v = {"part": _part_name(part)}
    if part.state == "unconfirmed":
        return say("{part}  **not confirmed**", **v)
    if part.state != "done":
        return say("{part}  stopping", **v) if part.bot else say("{part}  closing", **v)
    if part.result is None:
        return say("{part}  **stopped**", **v) if part.bot else say("{part}  **closed**", **v)
    v["result"] = kit.signed(part.result)
    return (say("{part}  **stopped**, {result} after fees", **v) if part.bot else
            say("{part}  **closed**, {result} after fees", **v))


def close_all_working(*, network: str, parts: Sequence[Part]) -> Screen:
    return Screen(
        text_page(
            block(say("**Closing all your positions** · {network}", network=kit.network_name(network)),
                  say("🟡 In progress, {done} of {total} done",
                      done=sum(p.state == "done" for p in parts), total=len(parts)) if parts else
                  say("🟡 In progress")),
            quote(*map(_part_line, parts)) if parts else None,
            say("Orders are cancelled first, then the positions are closed. The result comes to this chat "
                "when Nado confirms. You can leave now."),
        ),
        keyboard([button("Home", HOME)]),
    )


def close_all_result(*, network: str, parts: Sequence[Part], orders_cancelled: bool) -> Screen:
    """Anything that is not "done" counts as not confirmed."""
    name = kit.network_name(network)
    parts = [p if p.state == "done" else Part("unconfirmed", p.market, p.side, p.bot) for p in parts]
    open_parts = [p for p in parts if p.state != "done"]
    order_line = (say("All open orders  **cancelled**") if orders_cancelled else
                  say("All open orders  **not confirmed**"))
    facts = quote(*map(_part_line, parts), order_line)
    if not open_parts and orders_cancelled:
        results = [p.result for p in parts]
        known = bool(results) and all(r is not None for r in results)
        title = (say("**{result} after fees**, all closed · {network}",
                     result=kit.signed(sum(Decimal(str(r)) for r in results)), network=name) if known else
                 say("**All your positions are closed** · {network}", network=name))
        return Screen(text_page(title, facts),
                      keyboard([button("History", HISTORY), button("Trade", TRADE)], [button("Home", HOME)]))
    if not open_parts:
        title = say("**Your positions are closed, but orders may still be open** · {network}", network=name)
    elif len(open_parts) == 1:
        one = open_parts[0]
        title = (say("**{bot_name} may still have a position open** · {network}", bot_name=_bot(one.bot), network=name)
                 if one.bot else
                 say("**{trade} may still be open** · {network}", trade=_part_name(one), network=name))
    else:
        title = say("**Some positions may still be open** · {network}", network=name)
    return Screen(
        text_page(
            block(title, say("🔴 Needs you")),
            facts,
            say("Nado did not confirm in time. Check again only reads. It sends no order."),
        ),
        keyboard(
            [button("Check again", f"x:pf:closecheck:{net(network)}", BLUE)],
            [button("Close all positions", _on("portfolio:close_all_confirm", network), RED)] if open_parts else
            [button("Orders", ORDERS)],
            [open_nado(network), button("Home", HOME)],
        ),
    )


# ── More ────────────────────────────────────────────────────────

def more(*, network: str, address: Optional[str], price_limit: Optional[Number], alerts: Optional[int],
         language: str, every_card: bool = True) -> Screen:
    name = kit.network_name(network)
    title = (say("**{wallet} is connected** · {network}", wallet=kit.address(address), network=name) if address else
             say("**No Nado account is connected** · {network}", network=name))
    return Screen(
        text_page(
            title,
            say("Price limit: a new trade is not sent if the price moves more than {limit} from the one you saw.",
                limit=kit.percent(price_limit)) if price_limit is not None else None,
        ),
        keyboard(
            [] if address else [button("Connect my Nado account", WALLET, BLUE)],
            [button("Wallet", WALLET) if address else None,
             button("Alerts: {count}", "alert:menu", count=kit.loading() if alerts is None else alerts)],
            [button("Vault", "vault:home"), button("Invite friends", "refer:view")],
            [button("Network: {network}", "home:mode", network=name),
             button("Language: {language}", "settings:language_menu",
                    language=i18n.LANGUAGE_LABELS.get(language, language))],
            [button("Result cards: All", CARDS) if every_card else button("Result cards: Ask", CARDS),
             button("Price limit: {limit}", "settings:slippage_menu", limit=kit.percent(price_limit))],
            [button("Help", "nav:help"), button("Home", HOME)],
        ),
    )


def wallet(*, network: str, address: str, free: Optional[Number], key_ok: Optional[bool]) -> Screen:
    """``key_ok``: whether Nado lists Nadobro's key for this account, None while unknown."""
    name = kit.network_name(network)
    refused = key_ok is False
    title = (block(say("**Nado does not accept this trading key** · {network}", network=name),
                   say("🔴 Needs you")) if refused else
             say("**{wallet} is connected** · {network}", wallet=kit.address(address), network=name))
    key_line = (say("Trading key  **loading**") if key_ok is None else
                say("Trading key  **accepted by Nado**") if key_ok else say("Trading key  **not accepted**"))
    return Screen(
        text_page(
            title,
            quote(say("Account  `{wallet}`", wallet=address), key_line,
                  say("Free to use  **{amount}**", amount=kit.usd(free))),
            say("Nadobro cannot send orders for this account now. Disconnect, then connect again to get a new key.")
            if refused else
            say("With this key Nadobro can trade your account, not withdraw from it.") if key_ok else None,
        ),
        keyboard(
            [button("Check again", WALLET, BLUE if refused else None)] if not key_ok else [],
            [button("Copy address", copy=address), open_nado(network)],
            [button("Disconnect", "wallet:revoke_steps", RED)],
            [button("Back", MORE)],
        ),
    )


def disconnect(*, network: str, address: str, stop_markets: Optional[Sequence[str]], bot: str = "") -> Screen:
    """``stop_markets``: where Nadobro watches a stop loss, on either network. ``bot``: what
    still runs, because the key cannot be removed under it."""
    name = kit.network_name(network)
    if bot:
        return Screen(
            text_page(say("**{bot_name} is still running** · {network}", bot_name=_bot(bot), network=name),
                      say("It needs the trading key. Stop it first, then disconnect.")),
            keyboard([button("Open bot", OPEN_BOT, BLUE)], [button("Back", WALLET)]))
    if stop_markets is None:
        stops = say("Nadobro no longer watches your stop losses.")
    elif stop_markets:
        stops = say("Nadobro no longer watches these stop losses: {markets}.",
                    markets=", ".join(dict.fromkeys(stop_markets)))
    else:
        stops = None
    return Screen(
        text_page(
            say("**Disconnect {wallet}?** · {network}", wallet=kit.address(address), network=name),
            quote(say("Removes  Nadobro's trading key, for Mainnet and Testnet"),
                  say("Stays open  every position and order on Nado")),
            stops,
        ),
        keyboard([button("Disconnect now",
                         f"x:pf:disconnect:{net(network)}:{address[-6:]}:{stops_code(stop_markets)}", RED)],
                 [button("Stay connected", WALLET)]),
    )


def wallet_in_use(*, network: str, reason: str, again: str) -> Screen:
    """The wallet cannot be connected or disconnected now. ``reason`` comes from the service that
    refused, already in the user's language. ``again``: the button that tries once more."""
    return Screen(
        text_page(block(say("**Your wallet was not changed** · {network}", network=kit.network_name(network)),
                        say("🔴 Needs you")), Html(html.escape(reason, quote=False))),
        keyboard([button("Try again", again, BLUE)], [button("Home", HOME)]),
    )


def disconnecting(*, network: str, address: str) -> Screen:
    return Screen(
        block(say("**Disconnecting {wallet}** · {network}", wallet=kit.address(address),
                  network=kit.network_name(network)), say("🟡 In progress")),
        keyboard([button("Home", HOME)]),
    )


def disconnected(*, network: str, address: str, still_live: str = "") -> Screen:
    """``still_live``: what the service says may still be open on that wallet, already in the
    user's language."""
    return Screen(
        text_page(
            say("**{wallet} is disconnected** · {network}", wallet=kit.address(address),
                network=kit.network_name(network)),
            Html(html.escape(still_live, quote=False)),
            say("Nadobro has deleted its trading key. To switch it off on Nado too, open Settings, "
                "1-Click Trading."),
        ),
        keyboard([button("Connect my Nado account", WALLET, BLUE)], [open_nado(network), button("Home", HOME)]),
    )


def language(*, current: str, back: str = MORE) -> Screen:
    picks = [pick(label, f"settings:language:{code}", chosen=code == current)
             for code, label in i18n.LANGUAGE_LABELS.items()]
    return Screen(
        text_page(say("**Nadobro writes to you in {language}**",
                      language=i18n.LANGUAGE_LABELS.get(current, current)),
                  say("Names like Market Maker and the words in result cards stay in English.")),
        keyboard(*rows(picks, 2), [button("Back", back)]),
    )


def price_limit(*, current: Optional[Number]) -> Screen:
    if current is None:
        title, example = say("**Price limit: {limit}**", limit=kit.loading()), None
    else:
        limit = Decimal(str(current)) / 100
        title = say("**A new trade may open up to {limit} from the price you saw**", limit=kit.percent(current))
        example = quote(
            say("You saw  **{seen}**", seen=kit.dollars(1000)),
            say("You buy at  **{most}** at most", most=kit.dollars(1000 * (1 + limit))),
            say("You sell at  **{least}** or more", least=kit.dollars(1000 * (1 - limit))))
    return Screen(
        text_page(title, example, say("If the price has moved further, the trade is not sent. "
                                      "A small limit refuses more trades when the market is fast.")),
        keyboard(
            [pick(kit.percent(v), f"settings:slippage:{v}",
                    chosen=current is not None and Decimal(str(current)) == Decimal(str(v))) for v in PRICE_LIMITS],
            [button("Back", MORE)]),
    )


def result_cards(*, every_card: bool) -> Screen:
    return Screen(
        text_page(
            say("**You get a card for every result**") if every_card else
            say("**You get a card only when you ask**"),
            quote(say("**Every result**  each closed trade and each finished bot run, win or loss"),
                  say("**Only when I ask**  results come as text. You open a card from History")),
        ),
        keyboard([button("Every result", f"{CARDS}:all", chosen=every_card),
                  button("Only when I ask", f"{CARDS}:ask", chosen=not every_card)],
                 [button("Back", MORE)]),
    )


# ── network ─────────────────────────────────────────────────────

def _stay_open(markets: Sequence[str], name: str) -> Optional[Html]:
    if not markets:
        return None
    if len(markets) > NAMES_SHOWN:
        return say("Your positions that stay open on {network}: {count}.", network=name, count=len(markets))
    if len(markets) == 1:
        return say("Your {markets} position stays open on {network}.", markets=markets[0], network=name)
    return say("Your {markets} positions stay open on {network}.", markets=_and(markets), network=name)


def _keep_stops(markets: Sequence[str]) -> Optional[Html]:
    if not markets:
        return None
    if len(markets) > NAMES_SHOWN:
        return say("Your stop losses that keep working there: {count}.", count=len(markets))
    if len(markets) == 1:
        return say("Your {markets} stop loss keeps working there.", markets=markets[0])
    return say("Your {markets} stop losses keep working there.", markets=_and(markets))


def _holding_lines(bot: Bot) -> list[Html]:
    if bot.holding is None:
        return [say("Closes  its position, size **{size}**", size=kit.loading())]
    lines = []
    for h in bot.holding:
        size = kit.coins(h.size, h.market) if h.size is not None else h.market
        lines.append(say("Closes  **{held}**", held=size) if h.value is None else
                     say("Closes  **{held}**, about {held_value}", held=size, held_value=kit.worth(h.value)))
    return lines or [say("Closes  **nothing**, it holds no position")]


def network(*, network: str, bots: Optional[Sequence[Bot]], positions: Optional[Sequence[str]],
            stop_markets: Optional[Sequence[str]], plans: int = 0, copying: bool = False) -> Screen:
    """The review of leaving ``network``. ``positions`` and ``stop_markets`` are the user's own
    markets on it. Copy trading is not stopped by a switch, so it is said when it runs."""
    name, target = kit.network_name(network), kit.network_name(_other(network))
    stops = bots is None or bool(bots) or bool(plans)
    lines = []
    for b in bots or ():
        lines += [say("Stops  **{bot_name}**", bot_name=_bot(b.name)), *_holding_lines(b)]
    if bots is None:
        lines.append(say("Stops  every bot that runs, and closes what it holds"))
    if plans:
        lines.append(say("Cancels plans  **{count}**", count=plans))
    if positions is None or stop_markets is None:
        stay = [say("Your own positions and stop losses on {network} stay as they are.", network=name)]
    else:
        stay = [_stay_open(positions, name), _keep_stops(stop_markets)]
    if copying:
        stay.append(say("Copy trading keeps running on {network} and can open trades there.", network=name))
    if bots is None or bots:
        stay.append(say("The bot stays off when you switch back."))
    action = f"x:pf:switch:{net(network)}:{run_code(bots, plans)}"
    return Screen(
        text_page(
            block(say("**Switch to test money?**"), say("From Mainnet, real money, to Testnet"))
            if kit.is_real(network) else
            block(say("**Switch to real money?**"), say("From Testnet, test money, to Mainnet")),
            quote(*lines) if stops else say("No bot is running, so nothing is stopped or closed."),
            sentences(*stay),
        ),
        keyboard([button("Stop and switch", action, RED) if stops else
                  button("Switch to {network}", action, BLUE, network=target)],
                 [button("Stay on {network}", MORE, network=name)]),
    )


def network_working(*, network: str) -> Screen:
    """Right after the tap, while things are stopped on the network being left."""
    return Screen(
        text_page(
            block(say("**Switching to {network}**", network=kit.network_name(_other(network))),
                  say("🟡 In progress")),
            say("What runs on {network} is stopped first. The network changes only when Nado confirms.",
                network=kit.network_name(network)),
        ),
        keyboard([button("Home", HOME)]),
    )


def network_refused(*, network: str, bot: str = "", stopped: bool = False) -> Screen:
    """Still on ``network``: a stop was not confirmed. ``stopped``: everything did stop, but the
    change itself failed. ``bot`` is left empty when it was not a bot that failed."""
    if stopped:
        why = say("Everything has stopped, but the network could not be changed.")
    elif bot:
        why = say("Nado did not confirm that {bot_name} has stopped, so the network was not changed.",
                  bot_name=_bot(bot))
    else:
        why = say("Nado did not confirm that every order is cancelled, so the network was not changed.")
    return Screen(
        text_page(block(say("**Still on {network}**", network=kit.network_name(network)), say("🔴 Needs you")), why),
        keyboard([button("Try again", f"x:pf:switchretry:{net(network)}", BLUE)],
                 [button("Open bot", OPEN_BOT) if bot and not stopped else button("Orders", ORDERS),
                  button("Home", HOME)]),
    )


def switch_unknown(*, network: str) -> Screen:
    """The switch away from ``network`` broke off, and the network cannot be read now."""
    return Screen(
        text_page(
            block(say("**Your network is not known right now**"), say("🔴 Needs you")),
            say("The switch from {network} did not finish cleanly, so a bot may have stopped. Check your network "
                "before you trade.", network=kit.network_name(network)),
        ),
        keyboard([button("Check again", HOME, BLUE)]),
    )


def position_may_be_open(*, left: str, markets: Sequence[str]) -> Screen:
    """The network has changed, and a position on ``left`` was not closed with its bot or plan."""
    name, now = kit.network_name(left), kit.network_name(_other(left))
    names = list(dict.fromkeys(m for m in markets if m))
    return Screen(
        text_page(
            block(say("**You are on {network} now**", network=now), say("🔴 Needs you")),
            say("A position in {markets} may still be open on {network}. Switch back to close it.",
                markets=_and(names), network=name) if names else
            say("A position may still be open on {network}. Switch back to close it.", network=name),
        ),
        keyboard([button("Home", HOME, BLUE)], [button("Network: {network}", "home:mode", network=now)]),
    )
