"""Alerts: the list, setting one, and the message when one is reached. Figures in, a Screen out.

An alert watches one coin for one thing: its price, its funding (the 24h rate, in percent) or the
PnL of the user's position, above or below a level. It is sent once and then it is gone.

``n`` is the network of the page, "m" or "t". The alerts of the two networks are numbered apart,
so a tap on another network than ``n`` removes and sets nothing: it shows the list of the network
the user is on now.

  x:alerts:list                     the list (``kit.ALERTS``, also on More). Changes nothing.
  x:alerts:new:<n>                  pick a coin. A coin name typed here is taken.
  x:alerts:coin:<n>:<coin>          pick what to watch.
  x:alerts:kind:<n>:<coin>:<kind>   asks for the level, which is typed.
  x:alerts:del:<n>:<id>             remove alert <id> of <n>, then the list.

Used as it is today: vault:watch:off (the NLP Vault deposit watch, which is listed here).
"""
from __future__ import annotations

import html
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional, Sequence

from src.nadobro.screens import kit
from src.nadobro.screens.kit import BLUE, MORE, Html, Screen, block, button, keyboard, page, say
from src.nadobro.utils.visual import price_text

LIST = kit.ALERTS
VAULT_OFF = "vault:watch:off"
KINDS = ("above", "below", "funding_above", "funding_below", "pnl_above", "pnl_below")
# Why an alert was not set.
PASSED, DUPLICATE, LIMIT, NO_POSITION, NOT_SAVED = "passed", "duplicate", "limit", "no_position", "not_saved"


@dataclass(frozen=True)
class PriceAlert:
    """One alert. ``value``: a price, a funding rate in percent per 24h, or dollars of PnL."""

    coin: str
    kind: str
    value: float
    id: int = 0


# ── callbacks ───────────────────────────────────────────────────

def new(network: str) -> str:
    return f"x:alerts:new:{kit.net(network)}"


def pick_coin(network: str, coin: str) -> str:
    return f"x:alerts:coin:{kit.net(network)}:{coin}"


def pick_kind(network: str, coin: str, kind: str) -> str:
    return f"x:alerts:kind:{kit.net(network)}:{coin}:{kind}"


def remove(network: str, alert_id: int) -> str:
    return f"x:alerts:del:{kit.net(network)}:{int(alert_id)}"


# ── figures ─────────────────────────────────────────────────────

def _funding(kind: str) -> bool:
    return kind.startswith("funding")


def _pnl(kind: str) -> bool:
    return kind.startswith("pnl")


def _rate(value) -> str:
    """A funding rate: four decimals, and more when the rate has them."""
    d = kit._dec(value).quantize(Decimal("1e-6"), rounding=ROUND_HALF_UP)
    whole, _, rest = f"{abs(d):f}".partition(".")
    return f"{kit.MINUS if d < 0 else ''}{whole}.{rest.rstrip('0').ljust(4, '0')}%"


def level(kind: str, value) -> str:
    """The level somebody chose, to the digit they typed: a $0.02153 coin is not a $0.0215 coin."""
    if _funding(kind):
        return _rate(value)
    if _pnl(kind):
        return kit.dollars(value)
    return f"${price_text(value, exact=True)}".removesuffix(".00")


def _now(kind: str, value) -> str:
    if value is None:
        return kit.loading()
    return _rate(value) if _funding(kind) else kit.signed(value) if _pnl(kind) else kit.price(value)


def _line(alert: PriceAlert) -> Html:
    key = {
        "above": "{coin} above  {value}", "below": "{coin} below  {value}",
        "funding_above": "{coin} funding above  {value}", "funding_below": "{coin} funding below  {value}",
        "pnl_above": "{coin} PnL above  {value}", "pnl_below": "{coin} PnL below  {value}",
    }[alert.kind]
    return say(key, coin=alert.coin, value=level(alert.kind, alert.value))


def _label(line: Html) -> str:
    """A line of the page as the words of a button."""
    return html.unescape(str(line)).replace("\u2068", "").replace("\u2069", "").replace("  ", " ")


def _head(title: str, network: str, *under: Optional[str]) -> Html:
    return block(title, kit.test_note(network), *under)


def _example(kind: str, now) -> Optional[str]:
    """A level this alert could have: one that the market has not passed."""
    above = kind.endswith("above")
    if _funding(kind):
        return "0.01" if above else "-0.01"
    if _pnl(kind):
        return "50" if above else "-50"
    if now is None:
        return None
    d = kit._dec(now) * (Decimal("1.05") if above else Decimal("0.95"))
    if d <= 0:
        return None
    return kit.plain(d.quantize(Decimal(1).scaleb(d.adjusted() - 1), rounding=ROUND_HALF_UP))


def _ask(kind: str, now) -> Html:
    example = _example(kind, now)
    if _funding(kind):
        return say("Type the 24h rate in percent, like {example}.", example=example)
    if _pnl(kind):
        return say("Type an amount in dollars, like {example}.", example=example)
    return say("Type a price, like {example}.", example=example) if example else say("Type a price.")


# ── the list ────────────────────────────────────────────────────

def alerts(items: Sequence[PriceAlert], *, network: str, vault_watch: bool = False) -> Screen:
    """Every active alert of ``network``. ``vault_watch``: the NLP Vault deposit watch is on."""
    count = len(items) + (1 if vault_watch else 0)
    title = (say("**No alerts**") if not count else say("**1 alert**") if count == 1 else
             say("**{count} alerts**", count=count))
    lines = [_line(a) for a in items]
    return Screen(
        page(_head(title, network),
             block(*lines, say("NLP Vault  when deposits open") if vault_watch else None),
             say("Funding is the 24h rate.") if any(_funding(a.kind) for a in items) else None),
        keyboard(
            *([button("Remove {alert}", remove(network, a.id), alert=_label(line))] for a, line in zip(items, lines)),
            [button("Remove NLP Vault alert", VAULT_OFF)] if vault_watch else [],
            [button("New alert", new(network), None if count else BLUE), button("Back", MORE)],
        ),
    )


def not_read(*, network: str) -> Screen:
    """The saved alerts could not be read. They are still watched."""
    return Screen(_head(say("**Your alerts could not be read**"), network),
                  keyboard([button("Try again", LIST), button("Back", MORE)]))


# ── setting one ─────────────────────────────────────────────────

def coin_page(*, network: str, coins: Sequence[str], missing: Optional[str] = None) -> Screen:
    """``coins``: the ones worth a button; any other is typed. ``missing``: a typed name Nado does not have."""
    return Screen(
        page(_head(say("**Which coin?**"), network,
                   None if missing is None else say("Nado has no market called {name}.", name=missing)),
             say("Tap a coin, or type its name.")),
        keyboard(*kit.rows([kit.pick(c, pick_coin(network, c)) for c in coins], 3),
                 [button("Back", LIST)]),
    )


def kind_page(coin: str, *, network: str, price) -> Screen:
    """What to watch. ``price``: the coin's price now, None while it is not known."""
    def choice(label: str, kind: str):
        return button(label, pick_kind(network, coin, kind))

    return Screen(
        page(_head(say("**Which {coin} alert?**", coin=coin), network),
             say("Now  {value}", value=kit.price(price))),
        keyboard(
            [choice("Price above", "above"), choice("Price below", "below")],
            [choice("Funding above", "funding_above"), choice("Funding below", "funding_below")],
            [choice("PnL above", "pnl_above"), choice("PnL below", "pnl_below")],
            [button("Back", new(network))],
        ),
    )


_QUESTION = {
    "above": "**Alert when {coin} is above which price?**",
    "below": "**Alert when {coin} is below which price?**",
    "funding_above": "**Alert when {coin} funding is above which rate?**",
    "funding_below": "**Alert when {coin} funding is below which rate?**",
    "pnl_above": "**Alert when your {coin} PnL is above how much?**",
    "pnl_below": "**Alert when your {coin} PnL is below how much?**",
}


def value_page(coin: str, kind: str, *, network: str, now, not_a_number: bool = False) -> Screen:
    """Asks for the level, which is typed. ``now``: the price, rate or PnL at this moment, None
    while it is not known. ``not_a_number``: what was typed last could not be read."""
    return Screen(
        page(_head(say(_QUESTION[kind], coin=coin), network,
                   say("That is not a number.") if not_a_number else None),
             block(say("Now  {value}", value=_now(kind, now)), _ask(kind, now))),
        keyboard([button("Back", pick_coin(network, coin))]),
    )


def alert_set(alert: PriceAlert, *, network: str, now) -> Screen:
    """The alert exists. ``now``: what it is judged on at this moment."""
    return Screen(
        page(_head(say("**Alert set**"), network),
             block(_line(alert), say("Now  {value}", value=_now(alert.kind, now)))),
        keyboard([button("Remove", remove(network, alert.id)), button("Alerts", LIST)]),
    )


_ALREADY = {
    "above": "**{coin} is already above {value}**",
    "below": "**{coin} is already below {value}**",
    "funding_above": "**{coin} 24h funding is already above {value}**",
    "funding_below": "**{coin} 24h funding is already below {value}**",
    "pnl_above": "**Your {coin} PnL is already above {value}**",
    "pnl_below": "**Your {coin} PnL is already below {value}**",
}


def refused(reason: str, alert: PriceAlert, *, network: str, now=None, most: int = 20) -> Screen:
    """Nothing was set, and why. ``now``: the figure the level was compared with."""
    back = button("Back", pick_coin(network, alert.coin))
    nothing = say("Nothing was set.")
    if reason == PASSED:
        # The page still takes a level: the next number typed is tried.
        return Screen(
            page(_head(say(_ALREADY[alert.kind], coin=alert.coin, value=level(alert.kind, alert.value)), network,
                       nothing),
                 block(say("Now  {value}", value=_now(alert.kind, now)), _ask(alert.kind, now))),
            keyboard([back]),
        )
    if reason == DUPLICATE:
        return Screen(
            page(_head(say("**You already have this alert**"), network, nothing), _line(alert)),
            keyboard([button("Alerts", LIST), back]),
        )
    if reason == LIMIT:
        return Screen(
            _head(say("**You already have {count} alerts**", count=most), network,
                  kit.sentences(nothing, say("Remove one first."))),
            keyboard([button("Alerts", LIST)]),
        )
    if reason == NO_POSITION:
        return Screen(
            _head(say("**You have no open {coin} position**", coin=alert.coin), network, nothing),
            keyboard([back]),
        )
    return Screen(
        _head(say("**The alert could not be saved**"), network, nothing),
        keyboard([button("Alerts", LIST), back]),
    )


# ── reached ─────────────────────────────────────────────────────

_REACHED = {
    "above": "**{coin} is above {value}**",
    "below": "**{coin} is below {value}**",
    "funding_above": "**{coin} 24h funding is above {value}**",
    "funding_below": "**{coin} 24h funding is below {value}**",
    "pnl_above": "**Your {coin} PnL is above {value}**",
    "pnl_below": "**Your {coin} PnL is below {value}**",
}


def reached(alert: PriceAlert, *, network: str, now) -> Screen:
    """The message that is sent when the level is reached. It has no buttons: the alert is used up."""
    return Screen(_head(say(_REACHED[alert.kind], coin=alert.coin, value=level(alert.kind, alert.value)), network,
                        say("Now  {value}", value=_now(alert.kind, now))))
