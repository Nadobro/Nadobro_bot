"""First message, connecting a Nado account, Home with nothing running, and Help.

New callbacks (<net> is "m" or "t", <tail> the last four characters of the address shown):

x:start:connect              Mark setup as done and open the step the user is at: connect1 without
                             a pending address, connect2 with one. Keeps a pending key.
x:start:address              connect1 again. Keeps the pending key, forgets the pending address.
x:start:later                Leave connecting, keep the key and the address. Shows home_unfinished,
                             home_idle for a connected user, or welcome if nothing was begun.
                             Edits the tapped message, so the key is no longer in it.
x:start:account:<net>:<tail> Ask Nado again if this wallet has an account: connect2 or no_account.
x:start:key:<net>:<tail>     Ask Nado if the key is registered for this wallet: save it, take the
                             key out of the chat and show home_idle(just_connected=...), or
                             connect_failed (answered=False when Nado did not answer).
x:start:net:<net>            Go to that network. With nothing connected and nothing running: switch
                             and show welcome. Otherwise open the switch review, never switch here.
x:home:more                  The More card (shared with daily.py).

wallet_in_use (portfolio.py) is shown when the wallet cannot be changed now.

For the two checks: if <net> or <tail> is not the pending one, check nothing and show the
step the user is at.

Callbacks used as they are today: nav:main, nav:refresh, nav:help, nav:trade, nav:strategy_hub,
portfolio:view, settings:language_menu. x:mm is the Market Maker start card (market_maker.py).
"""
from __future__ import annotations

import html
from typing import Optional

from src.nadobro.screens.kit import (
    BLUE, HOME, MARKET_MAKER, MORE, NADO, OTHER_BOTS, PORTFOLIO, Html, Screen, address as short, block, button,
    cents, is_real, keyboard, net, page, say, test_note, usd, word,
)

CONNECT = "x:start:connect"
CHANGE_ADDRESS = "x:start:address"
LATER = "x:start:later"

REFRESH = "nav:refresh"
HELP = "nav:help"
TRADE = "nav:trade"
LANGUAGE = "settings:language_menu"

# The invite link is the one today's wallet card uses.
NADO_MAINNET = NADO["mainnet"] + "?join=FzpOSwX"
NADO_TESTNET = NADO["testnet"]
NADO_FAUCET = NADO_TESTNET + "/portfolio/faucet"


def check_account(network: str, address: str) -> str:
    return f"x:start:account:{net(network)}:{address[-4:].lower()}"


def check_key(network: str, address: str) -> str:
    return f"x:start:key:{net(network)}:{address[-4:].lower()}"


def go_to(network: str) -> str:
    return f"x:start:net:{net(network)}"


def _open_nado(network: str, *, funds: bool = False, color: Optional[str] = None):
    test = NADO_FAUCET if funds else NADO_TESTNET
    return button("Open Nado", color=color, url=NADO_MAINNET if is_real(network) else test)


def _copyable(key: str) -> Html:
    # Not through say(): in Arabic it adds direction marks, and they would be copied too.
    return Html(f"<code>{html.escape(key, quote=False)}</code>")


def _top(first: str, network: str, *more: Optional[str]) -> Html:
    """The first line, the Testnet line directly under it, then what belongs to it."""
    return block(first, test_note(network), *more)


# ── first message ───────────────────────────────────────────────

def welcome(*, network: str) -> Screen:
    real = is_real(network)
    return Screen(
        _top(say("**Trade your Nado account from this chat**"), network,
             say("Nadobro can trade your money. It cannot withdraw it.")),
        keyboard(
            [button("Connect my Nado account", CONNECT, BLUE)],
            [button("Use test money", go_to("testnet")) if real else button("Use real money", go_to("mainnet")),
             button("Language", LANGUAGE)],
        ),
    )


# ── connecting ──────────────────────────────────────────────────

def _address_buttons(network: str):
    return keyboard([_open_nado(network, funds=True)], [button("Back", LATER)])


def connect1(*, network: str) -> Screen:
    """Step 1: the public address."""
    return Screen(
        _top(
            say("**Send the wallet address you use on Nado**"), network,
            say("It starts with 0x. Never send a password or a recovery phrase."),
            say("No account yet? Open Nado and add USDT0.") if is_real(network)
            else say("No account yet? Open Nado and take test USDT0 from the faucet."),
        ),
        _address_buttons(network),
    )


def address_not_valid(*, network: str, maybe_secret: bool = False) -> Screen:
    """What was sent is no address. It is never repeated here: it may be a secret.

    ``maybe_secret``: it has the shape of a private key (64 hex characters) or of a
    recovery phrase (12 to 24 words): ``kit.maybe_secret``."""
    if maybe_secret:
        text = block(_maybe_secret(network), say("Then send only the wallet address: 0x and 42 characters."))
    else:
        text = _top(say("**That is not a wallet address**"), network,
                    say("An address starts with 0x and has 42 characters. Send it again."))
    return Screen(text, _address_buttons(network))


def maybe_key_sent(*, network: str) -> Screen:
    """The same warning for a user who is connected, so no address is asked for."""
    return Screen(_maybe_secret(network), keyboard([button("Home", HOME)]))


def _maybe_secret(network: str) -> Html:
    return _top(say("**That may be a private key or a recovery phrase**"), network,
                say("🔴 Delete your message now. If it was one, move your money to a new wallet."))


def no_account(*, network: str, address: str) -> Screen:
    """The address is fine, but Nado has no account for it on this network."""
    return Screen(
        _top(
            say("**This wallet has no Nado account yet**"), network,
            say("🔴 Open Nado with {address} and add USDT0.", address=short(address)) if is_real(network)
            else say("🔴 Open Nado with {address} and take test USDT0 from the faucet.", address=short(address)),
        ),
        keyboard(
            [button("Check again", check_account(network, address), BLUE)],
            [_open_nado(network, funds=True), button("Change address", CHANGE_ADDRESS)],
        ),
    )


def connect2(*, network: str, address: str, key: str) -> Screen:
    """Step 2: the trading key. A tap on it copies it, and so does the button."""
    return Screen(
        page(
            _top(say("**Save this trading key on Nado**"), network),
            _copyable(key),
            block(
                say("1  Copy the key"),
                say("2  On Nado: Settings, 1-Click Trading, Advanced"),
                say("3  Paste it, switch it on, save"),
                say("4  Confirm in wallet {address}", address=short(address)),
            ),
            say("Keep the key private."),
        ),
        keyboard(
            [button("Copy key", copy=key), _open_nado(network)],
            [button("I have saved it", check_key(network, address), BLUE)],
            [button("Finish later", LATER)],
        ),
    )


def connect_failed(*, network: str, address: str, key: str, answered: bool = True) -> Screen:
    """The key was not found. ``answered=False``: Nado could not be asked, so nothing is known."""
    if answered:
        text = _top(say("**Nado does not show this key yet**"), network,
                    say("🔴 Press save on Nado and confirm in wallet {address}.", address=short(address)))
    else:
        text = _top(say("**Your key is not checked yet**"), network,
                    say("🟡 Nado did not answer about {address}. Check again in a minute.", address=short(address)))
    return Screen(
        text,
        keyboard(
            [button("Check again", check_key(network, address), BLUE)],
            [button("Copy key", copy=key), _open_nado(network)],
            [button("Change address", CHANGE_ADDRESS)],
        ),
    )


def checking(*, network: str, address: str) -> Screen:
    """While Nado is asked about the wallet or its key."""
    return Screen(
        _top(say("**Asking Nado about {address}**", address=short(address)), network),
        keyboard([button("Back", LATER)]),
    )


def key_expired(*, network: str) -> Screen:
    """The key that was waiting to be saved on Nado is gone. Typed text is read as an address."""
    return Screen(
        _top(say("**This trading key can no longer be used**"), network,
             say("🔴 An unused key lasts one hour. Send your wallet address again for a new one.")),
        _address_buttons(network),
    )


def key_removed() -> Screen:
    """In place of a message with the key that Telegram does not let the bot delete."""
    return Screen(say("**Your trading key was removed from this message**"))


def key_left_in_chat() -> Screen:
    return Screen(block(say("**Your trading key is still in an older message here**"),
                        say("🔴 Delete that message now.")),
                  keyboard([button("Home", HOME)]))


def other_account_stopped(*, network: str) -> Screen:
    """For the user who connected a wallet that another Telegram account was trading."""
    return Screen(_top(say("**Another Telegram account ran a bot on this wallet**"), network,
                       say("🔴 The bot was stopped. Its orders and its position were left open. "
                           "Check them on Nado now.")),
                  keyboard([_open_nado(network, color=BLUE), button("Home", HOME)]))


def replaced_by_another_account(*, network: str) -> Screen:
    """For the Telegram account that lost its key to another one."""
    return Screen(_top(say("**Another Telegram account replaced your trading key**"), network,
                       say("🔴 Nadobro can no longer trade that wallet from here. Any bot on it was stopped."),
                       say("Not you? Check 1-Click Trading in the Nado settings now.")),
                  keyboard([_open_nado(network, color=BLUE), button("Home", HOME)]))


# ── Home ────────────────────────────────────────────────────────

def home_idle(*, network: str, balance, positions: Optional[int], updated_at: Optional[float],
              just_connected: Optional[str] = None) -> Screen:
    """Home of a connected user with no bot running.

    ``balance``: the account in dollars. ``positions``: how many are open. ``just_connected``:
    the address, only on the first Home after connecting. ``updated_at`` is no longer shown."""
    if balance is None:
        account = say("**Your account is loading**")
    elif positions == 0:
        account = say("**{amount}** free", amount=usd(balance))
    else:  # with a position open, or while they are not read, not all of it is free
        account = say("**{amount}** in your account", amount=usd(balance))
    if positions is None:
        open_now = say("Your positions are loading. No bot running.")
    elif positions:
        open_now = say("Open positions: {count}. No bot running.", count=positions)
    else:
        open_now = say("No positions. No bot running.")

    empty = balance is not None and cents(balance) <= 0 and positions == 0
    if not empty:
        advice = None
    elif is_real(network):
        advice = say("Add USDT0 on Nado to trade.")
    else:
        advice = say("Take test USDT0 from the Nado faucet to trade.")

    refresh = button("Refresh", REFRESH)
    if just_connected:
        text = page(_top(say("**Connected: {address}**", address=short(just_connected)), network),
                    block(account, open_now, advice))
    else:
        text = _top(account, network, open_now, advice)
    return Screen(
        text,
        keyboard(
            [_open_nado(network, funds=True, color=BLUE), refresh] if empty else [],
            [button("Market Maker", MARKET_MAKER, None if empty else BLUE)],
            [button("Trade", TRADE), button("Portfolio", PORTFOLIO)],
            [button("Other bots", OTHER_BOTS), button("More", MORE)],
            [refresh] if not empty and (balance is None or positions is None) else [],
        ),
    )


def home_unfinished(*, network: str, address: Optional[str] = None) -> Screen:
    """Home while connecting is not finished. ``address``: the wallet, once it was sent."""
    return Screen(
        _top(
            say("**Your Nado account is not connected yet**"), network,
            say("One step left: save the trading key on Nado for {address}.", address=short(address)) if address
            else say("Two steps left: send your wallet address, then save a trading key on Nado."),
        ),
        keyboard(
            [button("Continue connecting", CONNECT, BLUE)],
            [button("Help", HELP), button("Language", LANGUAGE)],
        ),
    )


# ── Help ────────────────────────────────────────────────────────

def help_screen(*, connected: bool = True, support_url: Optional[str] = None) -> Screen:
    """How to type a trade, how to stop, and the four risk facts. ``support_url``: only if the owner has one."""
    # `/stop_all` is set as code on purpose: as plain text, one tap on it would send it.
    return Screen(
        page(
            block(
                say("**To trade, type a line like this**\n`long ETH $1000 10x sl 3920`"),
                say("$1000 is the position size. At 10x it uses $100 of margin."),
                say("sl is the stop loss price, tp the take profit price."),
            ),
            block(
                say("/stop stops your bot and asks first."),
                say("`/stop_all` stops every bot without asking and closes their positions at the market price."),
            ),
            block(
                say("Outside Testnet the money is real. You can lose it."),
                say("Nadobro can trade your money. It cannot withdraw it."),
                say("If Nadobro restarts, a bot stops and its position stays open."),
                say("The stop loss of a trade works only while Nadobro is online."),
            ),
        ),
        keyboard(
            [button("Trade", TRADE, BLUE) if connected else button("Connect my Nado account", CONNECT, BLUE)],
            [button("Contact support", url=support_url) if support_url else None],
            [button("Home", HOME)],
        ),
    )


def commands() -> list[tuple[str, str]]:
    """The command menu. The other commands still work, they are only not listed."""
    return [
        ("start", word("Home")),
        ("status", word("What your bot is doing now")),
        ("portfolio", word("Your positions, orders and results")),
        ("trade", word("Open a trade")),
        ("stop", word("Stop your bot, asks first")),
        ("stop_all", word("Stop every bot at once, without asking")),
        ("help", word("How to trade and how to stop")),
    ]
