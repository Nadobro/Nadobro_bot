"""What a price-trigger placement asked for, read back from the signed order."""
from __future__ import annotations


def trigger_call(params) -> dict:
    from nado_protocol.utils.order import order_builder_info, order_execution_type, order_reduce_only

    flags, trigger = int(params.order.appendix), params.trigger.price_trigger
    ((kind, price),) = trigger.price_requirement.dict().items()
    return {
        "product_id": params.product_id, "price_x18": params.order.priceX18, "amount_x18": params.order.amount,
        "trigger_type": kind, "trigger_price_x18": price, "dependency": trigger.dependency,
        "reduce_only": order_reduce_only(flags), "order_type": order_execution_type(flags),
        "builder": order_builder_info(flags),
    }
