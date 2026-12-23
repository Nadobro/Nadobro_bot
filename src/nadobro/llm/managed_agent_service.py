import logging
import re
from typing import NotRequired, TypedDict

from src.nadobro.config import get_perp_products
from src.nadobro.strategy.bot_runtime import start_user_bot, stop_all_automation_for_user
from src.nadobro.llm.conversation_intent import classify_conversation_intent, is_educational_request
from src.nadobro.strategy.strategy_registry import infer_strategy_from_text
from src.nadobro.llm.trading_bro_service import answer_trading_bro_question
from src.nadobro.trading.trading_readiness import check_trading_readiness
from src.nadobro.users.user_service import get_user

logger = logging.getLogger(__name__)

DEFAULT_PRODUCT = "BTC"


class ManagedAgentResult(TypedDict):
    handled: bool
    response: str
    show_menu: bool
    route: str
    mode: NotRequired[str]


def _normalize_strategy_id(text: str) -> str | None:
    return infer_strategy_from_text(text)


def _extract_product(text: str, telegram_id: int) -> str:
    user = get_user(telegram_id)
    network = user.network_mode.value if user else "mainnet"
    products = tuple(get_perp_products(network=network) or ("BTC", "ETH", "SOL"))
    upper_text = (text or "").upper()
    for product in products:
        if re.search(rf"\b{re.escape(product.upper())}\b", upper_text):
            return product.upper()
    return products[0].upper() if products else DEFAULT_PRODUCT


def _extract_leverage(text: str) -> float:
    """The "Nx" the user typed, or 0.0 when they named none."""
    match = re.search(r"(\d+(?:\.\d+)?)\s*x\b", (text or "").lower())
    if not match:
        return 0.0
    try:
        return float(match.group(1))
    except ValueError:
        return 0.0


def _start_leverage(telegram_id: int, strategy: str, product: str, network: str, typed: float) -> float:
    """Leverage for a chat start: what the user typed, else the same default the
    start card shows (their saved choice, or 5x capped by the pair) — the chat
    path used to run every bot at 3x while the cards said 5x."""
    if typed > 0:
        return typed
    if strategy not in ("grid", "rgrid", "dgrid", "mid"):
        return 3.0
    try:
        from src.nadobro.config import get_product_max_leverage
        from src.nadobro.strategy.strategy_registry import resolve_mm_session_leverage
        from src.nadobro.users.settings_service import get_strategy_settings

        _net, conf = get_strategy_settings(telegram_id, strategy)
        return float(resolve_mm_session_leverage(
            conf, float(get_product_max_leverage(product, network=network) or 1.0)
        ))
    except Exception:  # noqa: BLE001  # policy: degrade-ok(conservative 3x when settings are unreadable)
        logger.warning("chat start: leverage default unresolved", exc_info=True)
        return 3.0


def _extract_direction(text: str) -> str:
    t = (text or "").lower()
    if " short" in f" {t}":
        return "short"
    return "long"


def _is_strategy_start_request(text: str) -> bool:
    t = (text or "").lower()
    if is_educational_request(t):
        return False
    trigger_words = ("start", "run", "launch", "activate", "enable")
    strategy_words = ("grid", "rgrid", "r-grid", "reverse grid", "dynamic grid", "dgrid", "d-grid", "delta neutral", "volume", "vol", "bro", "alpha")
    return any(w in t for w in trigger_words) and any(w in t for w in strategy_words)


def _is_strategy_stop_request(text: str) -> bool:
    t = (text or "").lower()
    return (
        "stop all" in t
        or "stop strategies" in t
        or "stop bots" in t
        or "disable strategies" in t
    )


def _is_casual_ping(text: str) -> bool:
    simple = (text or "").strip().lower().rstrip("!.?")
    return simple in {"gm", "gn", "hi", "hey", "hello", "yo", "thanks", "thank you", "bro"}


async def handle_managed_agent_turn(
    telegram_id: int,
    text: str,
    username: str | None = None,
) -> ManagedAgentResult:
    prompt_text = (text or "").strip()
    if not prompt_text:
        return {
            "handled": True,
            "response": "Hey bro, I'm here. Tell me what you want to check, build, or trade.",
            "show_menu": False,
            "route": "empty",
        }

    if _is_casual_ping(prompt_text):
        return {
            "handled": True,
            "response": "I'm here, bro. What are we checking: market, strategy, portfolio, or a build idea?",
            "show_menu": False,
            "route": "casual",
        }

    # Everything below reads the DB / product catalog or talks to the venue.
    # Lazy import: llm/ has no module-level edge to core/
    # (tests/lint/test_architecture_layers.py).
    from src.nadobro.core.async_utils import run_blocking

    conversation_intent = classify_conversation_intent(prompt_text)

    if _is_strategy_stop_request(prompt_text):
        ok, msg = await run_blocking(stop_all_automation_for_user, telegram_id)
        prefix = "Done boss." if ok else "Quick heads-up."
        return {
            "handled": True,
            "response": f"{prefix} {msg}",
            "show_menu": True,
            "route": "strategy_stop",
        }

    if _is_strategy_start_request(prompt_text):
        readiness = await run_blocking(
            check_trading_readiness, telegram_id, require_onboarding=False,
        )
        if not readiness.ok:
            route = "strategy_start_blocked_paused" if readiness.code == "trading_paused" else "strategy_start_blocked_wallet"
            response = (
                "Trading is paused right now by admin controls. I can keep scanning until it's back."
                if readiness.code == "trading_paused"
                else f"Need your wallet setup first, boss: {readiness.reason}"
            )
            return {
                "handled": True,
                "response": response,
                "show_menu": True,
                "route": route,
            }
        strategy = _normalize_strategy_id(prompt_text)
        if not strategy:
            return {
                "handled": True,
                "response": (
                    "I couldn't map that strategy request yet. "
 "Try: start grid BTC 3x, run dgrid BTC, run r-grid ETH 4x, start delta neutral BTC, "
                    "start volume bot SOL, or activate alpha agent."
                ),
                "show_menu": False,
                "route": "strategy_start_unmapped",
            }

        product = "MULTI" if strategy == "bro" else await run_blocking(
            _extract_product, prompt_text, telegram_id,
        )
        _user = await run_blocking(get_user, telegram_id)
        leverage = await run_blocking(
            _start_leverage,
            telegram_id, strategy, product,
            _user.network_mode.value if _user else "mainnet",
            _extract_leverage(prompt_text),
        )
        direction = _extract_direction(prompt_text)

        if strategy == "vol":
            # VOL-FEE-AGREEMENT (2026-07-31): the spot Volume Bot trades TAKER
            # on both legs, so a run carries a quantifiable fee the user must
            # see and accept BEFORE any order is placed (the estimate depends
            # on their margin + target, so it cannot be pre-agreed here).
            # This chat path has no way to render and capture that consent, so
            # it routes to the card that does rather than starting uninformed.
            return {
                "handled": True,
                "response": (
                    "Volume Bot charges a taker fee on every leg, so I need you to "
                    "see the estimate before it runs. Open Strategies → Volume Bot: "
                    "set your margin ($100-$500) and volume target, and the confirm "
                    "screen shows the exact fee before you agree to it."
                ),
                "show_menu": True,
                "route": "strategy_start_needs_fee_ack",
            }

        ok, msg = await run_blocking(
            start_user_bot,
            telegram_id,
            strategy=strategy,
            product=product,
            leverage=leverage,
            slippage_pct=1.0,
            direction=direction,
        )
        if ok:
            return {
                "handled": True,
                "response": f"Locked in, bro. Strategy is live. {msg}",
                "show_menu": True,
                "route": "strategy_start_ok",
            }
        return {
            "handled": True,
            "response": f"Couldn't launch that yet: {msg}",
            "show_menu": True,
            "route": "strategy_start_failed",
        }

    try:
        mode = "strategy_design" if conversation_intent.name == "learn" else None
        answer = await answer_trading_bro_question(
            prompt_text,
            telegram_id=telegram_id,
            user_name=username,
            mode=mode,
        )
        if answer and answer.strip():
            return {
                "handled": True,
                "response": answer.strip(),
                "show_menu": False,
                "route": "analysis",
                "mode": mode or conversation_intent.name,
            }
    except Exception as exc:
        logger.warning("Managed agent fallback failed for user %s: %s", telegram_id, exc)

    return {
        "handled": True,
        "response": "I hit a snag on that request, boss. Try again and I will reroute it clean.",
        "show_menu": False,
        "route": "error",
    }
