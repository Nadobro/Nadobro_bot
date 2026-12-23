import logging
import re
from typing import NotRequired, TypedDict

from src.nadobro.config import get_perp_products
from src.nadobro.strategy.bot_runtime import stop_all_automation_for_user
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
    strategy: NotRequired[str]      # open this strategy's start card
    product: NotRequired[str]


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


# Words people put in front of a request ("ok please start grid").
_REQUEST_LEAD = (
    r"(?:(?:hey|yo|ok|okay|bro|boss|please|pls|now|just|then|go ahead and|"
    r"can you|could you|would you|i want to|i wanna|i'd like to|let's|lets)[\s,]+)*"
)
_START_REQUEST = re.compile(
    rf"^\s*{_REQUEST_LEAD}(?:start|run|launch|activate|enable)\b.*"
    r"\b(?:r-?grid|d-?grid|grid|delta neutral|volume|vol|mid|bro|alpha)\b", re.DOTALL)
_ASKS_OR_REFUSES = re.compile(
    r"^\s*(?:what|why|how|when|where|who|which|if|is|are|was|did|does|do i|do you|should|"
    r"will|would it|explain|tell me)\b|\b(?:don'?t|dont|do not|never|not)\b")


def _is_strategy_start_request(text: str) -> bool:
    """A request to start a strategy, not a sentence that has both words in it.

    "Should I start grid on BTC?" and "don't start grid" used to count."""
    t = (text or "").lower().replace("\u2019", "'")
    return bool(_START_REQUEST.match(t)) and not _ASKS_OR_REFUSES.search(t) and not is_educational_request(t)


def _is_strategy_stop_request(text: str) -> bool:
    t = (text or "").lower().replace("\u2019", "'")
    if _ASKS_OR_REFUSES.search(t):
        return False        # "what does stop all do?" closed every position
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
        # Nothing starts from chat. A sentence cannot show the size, the stop or
        # (Volume) the fees the user would be agreeing to; the card's Start button does.
        response = (
            f"Here is the start card for {product}. Check the size, leverage and stop on it, "
            "then press Start. Nothing is running yet."
        )
        if strategy == "vol":
            response += " Volume Bot also shows its exact fee before you agree to it."
        typed = _extract_leverage(prompt_text)
        if typed > 0 and strategy != "vol":
            response += f" You asked for {typed:g}x: set it on the card if it shows something else."
        return {
            "handled": True,
            "response": response,
            "show_menu": False,
            "route": "strategy_start_card",
            "strategy": strategy,
            "product": product,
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
