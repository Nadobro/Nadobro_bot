"""A rebuilt Delta Neutral controller keeps the funding its run already received: the
first read after its own open used to replace the restored total."""
import asyncio
from decimal import Decimal

from tests.engine._mock_nado import MockNadoAdapter

from src.nadobro.engine.controllers.delta_neutral import DeltaNeutralController
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator


def test_funding_received_before_a_rebuild_is_kept():
    async def body():
        adapter = MockNadoAdapter(mid=Decimal(100))
        orch = ExecutorOrchestrator()
        c = DeltaNeutralController(
            user_id=1, orchestrator=orch, adapter=adapter, inventory=InventoryRepository(), controller_id="DN",
            configs={"trading_pair_long": "L", "trading_pair_short": "S", "leg_amount_quote": "50",
                     "hold_seconds": 3600, "restore_funding_usd": "1.50"})
        await orch.spawn_controller(c)
        await orch.tick_controller(c.id)
        assert c.funding_quote == Decimal("1.50")
        adapter.funding_quote = Decimal("0.25")         # since this controller's own open
        assert await c.refresh_funding() == Decimal("0.25")
        assert await c.refresh_funding() == 0
        assert c.funding_quote == Decimal("1.75")

    asyncio.run(body())
