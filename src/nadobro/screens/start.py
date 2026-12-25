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
    BLUE, HOME, MARKET_MAKER, MORE, NADO, OTHER_BOTS, PORTFOLIO, Html, Screen, address as short, button, cents,
    is_real, keyboard, net, network_name, page, quote, say, updated, usd, word,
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


# ── first message ───────────────────────────────────────────────

def welcome(*, network: str) -> Screen:
    real = is_real(network)
    return Screen(
        page(
            say("`long ETH $200 5x` is a whole order here: a $200 ETH position, shown to you before it is sent. "
                "Or run a bot: you choose the amount and the stop loss."),
            quote(
                say("Your money stays **on Nado**. Nadobro can trade it, not withdraw it"),
                say("This is **Mainnet**, real money. You can lose it") if real
                else say("This is **Testnet**. The money is not real"),
            ),
        ),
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
        page(
            say("**Send the wallet address you use on Nado**\nStep 1 of 2 · {network}", network=network_name(network)),
            say("Paste it here. It starts with 0x and is public. Never send anyone a password or a recovery "
                "phrase, not even here."),
            say("No Nado account yet? Open Nado, connect a wallet and add USDT0, the dollar coin Nado uses.")
            if is_real(network) else
            say("No Nado account on Testnet yet? Open Nado, connect a wallet and take test USDT0 from the faucet."),
        ),
        _address_buttons(network),
    )


def address_not_valid(*, network: str, maybe_secret: bool = False) -> Screen:
    """What was sent is no address. It is never repeated here: it may be a secret.

    ``maybe_secret``: it has the shape of a private key (64 hex characters) or of a
    recovery phrase (12 to 24 words): ``kit.maybe_secret``."""
    if maybe_secret:
        text = page(
            *_maybe_secret(network),
            say("Then send only the wallet address. It starts with 0x and has 42 characters."),
        )
    else:
        text = page(
            say("**That is not a wallet address**\nStep 1 of 2 · {network}", network=network_name(network)),
            say("An address starts with 0x and has 42 characters. Copy it from your wallet and send it again."),
        )
    return Screen(text, _address_buttons(network))


def maybe_key_sent(*, network: str) -> Screen:
    """The same warning for a user who is connected, so no address is asked for."""
    return Screen(page(*_maybe_secret(network)), keyboard([button("Home", HOME)]))


def _maybe_secret(network: str) -> tuple:
    return (
        say("**That may be a private key or a recovery phrase**\n🔴 Needs you · {network}",
            network=network_name(network)),
        say("Delete your message from this chat now. If it was one of these, move your money to a new wallet: "
            "whoever has it can take everything."),
    )


def no_account(*, network: str, address: str) -> Screen:
    """The address is fine, but Nado has no account for it on this network."""
    return Screen(
        page(
            say("**This wallet has no Nado account yet**\n🔴 Needs you · {network}", network=network_name(network)),
            say("Open Nado with {address} and add USDT0. If you use another wallet on Nado, change the address.",
                address=short(address))
            if is_real(network) else
            say("Open Nado with {address} and take test USDT0 from the faucet. Testnet and Mainnet accounts are "
                "separate.", address=short(address)),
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
            say("**Save this trading key on Nado**\nStep 2 of 2 · {address} · {network}",
                address=short(address), network=network_name(network)),
            _copyable(key),
            quote(
                say("1  Copy the key"),
                say("2  On Nado: Settings, 1-Click Trading, Advanced"),
                say("3  Paste it, switch it on, save"),
                say("4  Confirm in your wallet"),
            ),
            say("Keep it private. Anyone who has it can trade your account, but not withdraw. "
                "It leaves this chat when you are connected."),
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
        text = page(
            say("**Nado does not show this key yet**\n🔴 Needs you · {network}", network=network_name(network)),
            say("Check two things for {address}: that you pressed save on Nado, and that you confirmed in your "
                "wallet. Your key is still the same.", address=short(address)),
        )
    else:
        text = page(
            say("**Your key is not checked yet**\n🟡 Waiting for Nado · {network}", network=network_name(network)),
            say("Nado did not answer, so {address} is not connected. Your key is still the same. "
                "Check again in a minute.", address=short(address)),
        )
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
        page(say("**Asking Nado about {address}** · {network}\n🟡 In progress",
                 address=short(address), network=network_name(network))),
        keyboard([button("Back", LATER)]),
    )


def key_expired(*, network: str) -> Screen:
    """The key that was waiting to be saved on Nado is gone. Typed text is read as an address."""
    return Screen(
        page(
            say("**This trading key can no longer be used**\n🔴 Needs you · {network}", network=network_name(network)),
            say("An unused key is kept for one hour. Send your wallet address again to get a new key, then save the "
                "new one on Nado."),
        ),
        _address_buttons(network),
    )


def key_removed() -> Screen:
    """In place of a message with the key that Telegram does not let the bot delete."""
    return Screen(say("This message showed your trading key. The key is no longer in it."))


def key_left_in_chat() -> Screen:
    return Screen(say("Your trading key is still visible in an older message here. Delete that message now."),
                  keyboard([button("Home", HOME)]))


def other_account_stopped(*, network: str) -> Screen:
    """For the user who connected a wallet that another Telegram account was trading."""
    return Screen(say("Another Telegram account was running a bot on this wallet. The bot was stopped, but it could "
                      "not cancel its orders or close its position. Check your orders and positions on Nado now."),
                  keyboard([_open_nado(network, color=BLUE), button("Home", HOME)]))


def replaced_by_another_account(*, network: str) -> Screen:
    """For the Telegram account that lost its key to another one."""
    return Screen(say("The trading key this account used on Nado {network} was replaced from another Telegram "
                      "account. Nadobro can no longer trade that wallet from here, and any bot that ran on it was "
                      "stopped. If this was not you, check 1-Click Trading in the Nado settings now.",
                      network=network_name(network)),
                  keyboard([_open_nado(network, color=BLUE), button("Home", HOME)]))


# ── Home ────────────────────────────────────────────────────────

def home_idle(*, network: str, balance, positions: Optional[int], updated_at: Optional[float],
              just_connected: Optional[str] = None) -> Screen:
    """Home of a connected user with no bot running.

    ``balance``: the account in dollars. ``positions``: how many are open. ``just_connected``:
    the address, only on the first Home after connecting."""
    name = network_name(network)
    if balance is None:
        account = say("**Your account is loading** · {network}", network=name)
    else:
        account = say("**{amount}** in your account · {network}", amount=usd(balance), network=name)
    if positions is None:
        open_now = say("Your positions are loading. No bot running.")
    elif positions:
        open_now = say("Open positions: **{count}**. No bot running.", count=positions)
    else:
        open_now = say("No positions open. No bot running.")

    empty = balance is not None and cents(balance) <= 0 and positions == 0
    if not empty:
        advice = say("Type an order, like `long ETH $200 5x`. Or open Market Maker, a bot that places buy and sell "
                     "orders for you. You see its stop loss before it starts.")
    elif is_real(network):
        advice = say("You need money on Nado to trade. Open Nado and add USDT0, the dollar coin it uses.")
    else:
        advice = say("You need test money to trade. Open Nado and take test USDT0 from the faucet.")

    refresh = button("Refresh", REFRESH)
    return Screen(
        page(
            say("**Connected: {address}**", address=short(just_connected)) if just_connected else None,
            account,
            open_now,
            advice,
            updated(updated_at),
        ),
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
        page(
            say("**Your Nado account is not connected yet** · {network}", network=network_name(network)),
            say("One step is left: save the trading key on Nado for {address}.", address=short(address)) if address
            else say("Two steps are left: send your wallet address, then save a trading key on Nado."),
        ),
        keyboard(
            [button("Continue connecting", CONNECT, BLUE)],
            [button("Help", HELP), button("Language", LANGUAGE)],
        ),
    )


# ── Help ────────────────────────────────────────────────────────

def help_screen(*, connected: bool = True, support_url: Optional[str] = None) -> Screen:
    """How to type a trade and how to stop. ``support_url``: only if the owner has one."""
    # `/stop_all` is set as code on purpose: as plain text, one tap on it would send it.
    return Screen(
        page(
            say("**To trade, type a line like this**\n`long ETH $1000 10x sl 3920`"),
            quote(
                say("$1000 is the position size, not the margin. At 10x it uses $100 of margin"),
                say("sl is the stop loss price, tp the take profit price"),
                say("Write short instead of long if you expect the price to fall"),
            ),
            say("You see the trade and confirm it before it is sent."),
            say("**To stop your bots**"),
            quote(
                say("/stop asks first and shows what will be closed"),
                say("`/stop_all` stops every bot at once, without asking, and closes their positions at the market "
                    "price"),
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
