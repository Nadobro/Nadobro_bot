"""How a finished run is reported: facts from the runtime, screens from the handlers.

The runtime may not import ``handlers/``, so the bot registers the function that draws an ending
when it starts (``set_sender``). The notice of the caller is sent instead when nothing is
registered, when drawing fails or takes too long, and when the process shuts down meanwhile.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

# Closing fills can take a minute to arrive; a user waits no longer than this for any answer.
_MAX_SECONDS = 150.0
# A restart ends every run at once, and each result reads Nado.
_RESTARTS_AT_ONCE = 3
RESTARTED = "redeploy_stand_down"

# strategy_sessions.stop_reason, or the reason of a pending cleanup -> the ending that
# screens/results.py has words for. Every reason the code can write belongs here.
ENDINGS = {
    "user_stop": "user", "user_stop_all": "user",
    "sl_hit": "stop_loss", "session_loss_limit": "stop_loss",
    "tp_hit": "take_profit", "take_profit": "take_profit",
    "liq_guard": "near_liquidation", "overlay_drawdown": "safety_limit",
    "duration_reached": "time_limit", "cycles_complete": "time_limit",
    "target_volume_hit": "target", "target_reached": "target",
    "max_cycles": "rounds", "round_trip_complete": "rounds",
    "buy_spawn_failed": "order_failed", "sell_spawn_failed": "order_failed", "no_fill": "no_fill",
    "sell_nothing_to_close": "nothing_to_sell",
    "invalid_buy_price": "no_price", "invalid_sell_price": "no_price",
    "hedge_broken": "uneven", "funding_flip": "funding",
    "network_switch": "network", "mode_switch": "network", RESTARTED: "restart",
    "wallet_changed": "wallet", "maintenance_pause": "paused", "stale_session": "record_closed",
    "superseded_by_new_strategy": "replaced", "eager_start_failed": "not_started",
    "stopped_early": "early", "unsold_inventory": "early", "completed": "early", "user_deleted": "early",
    "stopped_during_cycle": "early", "bro_autoloop_retired": "early", "vol_perp_retired": "early",
}
# The bot closed to limit the damage: no picture unless the user taps for it.
QUIET = frozenset({"liquidated", "near_liquidation", "safety_limit"})


def ending_of(reason: object) -> Optional[str]:
    """None for a reason without wording. Some carry the error after a colon."""
    return ENDINGS.get(str(reason or "").partition(":")[0].strip())


@dataclass(frozen=True)
class RunEnding:
    """A run that ended without its user. Amounts are in dollars, None is unknown."""

    user_id: int
    network: str
    run: int                              # strategy_sessions id; 0 when there is none
    reason: str
    closed: bool                          # its position is closed and its orders are cancelled, confirmed
    result: Optional[float] = None        # what the stop was judged on, after fees
    stop_loss: Optional[float] = None     # the user's limits, as amounts of this run's margin
    take_profit: Optional[float] = None
    held: Optional[bool] = None           # it had a position when it stopped
    left_open: float = 0.0                # the user's own position on this market, left as it is
    orders_left: int = 0                  # the user's own orders there, left as they are
    stop_kept: Optional[bool] = None      # its stop order is still on Nado (after a restart)


class StopAnswer(tuple):
    """``(ok, text)`` of a stop, with what is known beside it: True is confirmed, None is not."""

    closed: Optional[bool]
    cancelled: Optional[bool]
    size_left: Optional[float]            # what the run still holds: 0 once the close is confirmed, else unknown
    left_open: float                      # the user's own position on this market, left as it is
    orders_left: int                      # the user's own orders there, left as they are
    run: int                              # the run that was stopped; 0: none
    other_run: bool                       # another run than the one asked for is on: nothing was done

    def __new__(cls, ok: bool, text: str, *, closed: Optional[bool] = None, cancelled: Optional[bool] = None,
                size_left: Optional[float] = None, left_open: float = 0.0, orders_left: int = 0, run: int = 0,
                other_run: bool = False):
        self = super().__new__(cls, (ok, text))
        self.closed, self.cancelled, self.size_left = closed, cancelled, size_left
        self.left_open, self.orders_left, self.run, self.other_run = left_open, orders_left, run, other_run
        return self


_send: Optional[Callable[[RunEnding], Awaitable[bool]]] = None
_telling: set[asyncio.Task] = set()
_restarts: Optional[tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]] = None


def set_sender(send: Optional[Callable[[RunEnding], Awaitable[bool]]]) -> None:
    """``send`` returns False when it sent nothing."""
    global _send
    _send = send


async def tell(ending: RunEnding, notice: Callable[[], Awaitable[None]]) -> None:
    """Report ``ending``. Does not wait for the closing fills: that goes on behind the caller."""
    if _send is None or not ending.run:
        await notice()
        return
    task = asyncio.create_task(_tell(ending, notice))
    _telling.add(task)                    # the loop itself only keeps a weak reference
    task.add_done_callback(_telling.discard)


async def _tell(ending: RunEnding, notice: Callable[[], Awaitable[None]]) -> None:
    sent = False
    try:
        if ending.reason == RESTARTED:
            async with _restart_slots():
                sent = await asyncio.wait_for(_sender()(ending), _MAX_SECONDS)
        else:
            sent = await asyncio.wait_for(_sender()(ending), _MAX_SECONDS)
    except asyncio.CancelledError:        # shutdown: say it now, in short
        logger.info("result of run %s not ready before the shutdown", ending.run)
    except Exception:  # noqa: BLE001 - the notice below says it instead
        logger.warning("result of run %s user=%s not sent", ending.run, ending.user_id, exc_info=True)
    if not sent:
        try:
            await notice()
        except Exception:  # noqa: BLE001 - nothing is left to try
            logger.error("user=%s was not told about run %s", ending.user_id, ending.run, exc_info=True)


def _sender() -> Callable[[RunEnding], Awaitable[bool]]:
    if _send is None:
        raise RuntimeError("no sender is registered")
    return _send


def _restart_slots() -> asyncio.Semaphore:
    global _restarts
    loop = asyncio.get_running_loop()
    if _restarts is None or _restarts[0] is not loop:
        _restarts = (loop, asyncio.Semaphore(_RESTARTS_AT_ONCE))
    return _restarts[1]


async def finish(timeout: float) -> None:
    """Shutdown: whoever still waits for a result gets the short notice."""
    waiting = set(_telling)
    for task in waiting:
        task.cancel()
    if waiting:
        await asyncio.wait(waiting, timeout=max(0.1, timeout))
