"""What must still finish after SIGTERM, inside one time budget.

The platform kills the process ``kill_timeout`` (fly.toml) after SIGTERM. A stop that
already started must close and tell its user, and an order already sent must land and
be linked to its session. These waits share one deadline and run side by side: one
after the other, a hung stop used up the time of the orders in flight.
"""
from __future__ import annotations

import asyncio
import time

# Leaves the rest of the 60s for the feeds and Telegram to close.
SHUTDOWN_BUDGET_SECONDS = 45.0


async def finish_open_work(budget: float = SHUTDOWN_BUDGET_SECONDS) -> None:
    """Take no new work, cancel the workers, and wait for started stops, for a stop-loss
    rule that is closing a position, and for orders in flight."""
    from src.nadobro.engine.adapter.nado import drain_placements
    from src.nadobro.strategy import run_endings
    from src.nadobro.strategy.bot_runtime import drain_session_stops
    from src.nadobro.runtime.scheduler import drain_stop_loss_scan
    from src.nadobro.trading.execution_queue import close_queues, stop_workers

    deadline = time.monotonic() + budget

    def left() -> float:
        return max(0.0, deadline - time.monotonic())

    close_queues()
    # The workers go first, so no cycle opens anything new. Stops are tasks of their
    # own: cancelling the cycle that started one does not touch it.
    await asyncio.gather(stop_workers(budget), drain_session_stops(budget), drain_stop_loss_scan(budget))
    # A worker that was ending can have started a stop, and a stop places its close.
    await drain_session_stops(left())
    await drain_placements(left())
    # Whoever still waits for the result of a finished run gets the short notice.
    await run_endings.finish(min(8.0, max(2.0, left())))
