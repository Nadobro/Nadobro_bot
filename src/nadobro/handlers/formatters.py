import re
import logging
from decimal import Decimal, InvalidOperation, ROUND_DOWN, localcontext
from typing import Optional
from src.nadobro.i18n import get_active_language, localize_text
from src.nadobro.handlers import ui as _ui
from src.nadobro.utils.visual import price_text

logger = logging.getLogger(__name__)


def _loc(text):
    return localize_text(text, get_active_language())


def _loc_md(text):
    return escape_md(_loc(text))


# ``escape_md`` / ``escape_md_code`` now live in ``handlers/ui.py``, the leaf
# that owns presentation primitives. Re-exported here so the 15 modules doing
# ``from ...formatters import escape_md`` keep working unchanged.
escape_md = _ui.escape_md
escape_md_code = _ui.escape_md_code


def format_ai_response(text: str) -> str:
    """Convert LLM markdown output to Telegram MarkdownV2.

    Preserves bold, bullet points, numbered lists, and emojis while
    escaping everything else for safe Telegram rendering.  Falls back
    to full ``escape_md`` on any error.
    """
    if not text:
        return ""
    try:
        return _md_to_tg_md2(text)
    except Exception:
        logger.warning("format_ai_response fallback to escape_md", exc_info=True)
        return escape_md(text)


# ── Telegram MarkdownV2 converter ────────────────────────────────────

# Characters that Telegram requires escaped outside of formatting spans.
_TG_SPECIAL = set(r'_[]()~`>#+-=|{}.!')

def _escape_tg(s: str) -> str:
    """Escape for MarkdownV2 but leave already-escaped chars alone."""
    out: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == '\\' and i + 1 < len(s):
            # already escaped – pass through
            out.append(ch)
            out.append(s[i + 1])
            i += 2
            continue
        if ch in _TG_SPECIAL:
            out.append('\\')
        out.append(ch)
        i += 1
    return "".join(out)


def _escape_tg_url(url: str) -> str:
    """Escape URL chars required inside Telegram MarkdownV2 link targets."""
    return (url or "").replace("\\", "\\\\").replace(")", "\\)")


def _escape_and_convert_inline(raw: str) -> str:
    """Process inline markdown on a RAW (unescaped) string.

    Finds links, **bold**, and `code` spans first, escapes everything else.
    This avoids the problem of escaping destroying markdown markers.
    """
    result: list[str] = []
    i = 0
    while i < len(raw):
        # Markdown link: [label](https://...)
        if raw[i] == '[':
            close_label = raw.find(']', i + 1)
            if close_label != -1 and close_label + 1 < len(raw) and raw[close_label + 1] == '(':
                close_url = raw.find(')', close_label + 2)
                if close_url != -1:
                    label = _escape_tg(raw[i + 1:close_label])
                    url = _escape_tg_url(raw[close_label + 2:close_url])
                    if label and url:
                        result.append(f'[{label}]({url})')
                        i = close_url + 1
                        continue
        # Bold: **...**
        if raw[i:i+2] == '**':
            end = raw.find('**', i + 2)
            if end != -1:
                inner = _escape_tg(raw[i+2:end])
                result.append(f'*{inner}*')
                i = end + 2
                continue
        # Inline code: `...`
        if raw[i] == '`':
            end = raw.find('`', i + 1)
            if end != -1:
                inner = raw[i+1:end]  # code content not escaped in TG
                result.append(f'`{inner}`')
                i = end + 1
                continue
        # Regular character — escape if special
        ch = raw[i]
        if ch == '\\' and i + 1 < len(raw):
            result.append(ch)
            result.append(raw[i + 1])
            i += 2
            continue
        if ch in _TG_SPECIAL:
            result.append('\\')
        result.append(ch)
        i += 1
    return "".join(result)


def _md_to_tg_md2(text: str) -> str:
    """Convert standard markdown produced by the LLM into Telegram MarkdownV2."""
    lines = text.split('\n')
    out: list[str] = []

    for raw_line in lines:
        line = raw_line.rstrip()

        # Empty line → preserve spacing
        if not line:
            out.append("")
            continue

        # Bullet point: - text  or • text
        bullet_match = re.match(r'^(\s*)([-•])\s+(.+)$', line)
        if bullet_match:
            indent = bullet_match.group(1)
            body = _escape_and_convert_inline(bullet_match.group(3))
            out.append(f'{indent}\\- {body}')
            continue

        # Numbered list: 1. text
        num_match = re.match(r'^(\s*)(\d+)\.\s+(.+)$', line)
        if num_match:
            indent = num_match.group(1)
            num = _escape_tg(num_match.group(2))
            body = _escape_and_convert_inline(num_match.group(3))
            out.append(f'{indent}{num}\\. {body}')
            continue

        # Section header: ### text or ## text — render as bold line
        header_match = re.match(r'^#{1,4}\s+(.+)$', line)
        if header_match:
            body = _escape_tg(header_match.group(1))
            out.append(f'*{body}*')
            continue

        # Regular line — process inline formatting on raw text
        out.append(_escape_and_convert_inline(line))

    return '\n'.join(out)


def fmt_bro_answer_card(
    answer: str,
    mode: str | None = None,
    *,
    sources: list[str] | None = None,
) -> str:
    """Render Trading Bro answers as a compact Telegram card."""
    mode_titles = {
        "strategy_design": "Strategy Builder",
        "educational_guide": "Trading Guide",
        "debugging": "Debug Desk",
        "market_analysis": "Market Read",
        "market_call": "Market Call",
        "product_support": "Nadobro Help",
        "casual": "Trading Bro",
        "morning_brief": "Morning Brief",
    }
    title = mode_titles.get(str(mode or ""), "Trading Bro")
    title_emoji = "📊" if mode == "morning_brief" else "🧠"
    body = format_ai_response((answer or "").strip())
    lines = [
        f"{title_emoji} *{escape_md(title)}*",
        md2_rule(),
        "",
    ]
    if body:
        lines.append(body)
    else:
        lines.append(escape_md("I couldn't generate an answer. Try again."))

    if sources:
        unique = []
        seen: set[str] = set()
        for src in sources:
            if not src:
                continue
            key = src.strip()
            if key.lower() in seen:
                continue
            seen.add(key.lower())
            unique.append(key)
            if len(unique) >= 6:
                break
        if unique:
            lines.append("")
            lines.append(f"_{escape_md('Sources: ' + ', '.join(unique))}_")
    return "\n".join(lines)


def _calc_position_pnl(position: dict, current_price: float) -> Optional[float]:
    """Unrealized PnL aligned with Nado: prefer exchange-reported uPnL, else v_quote settlement."""
    raw = position.get("unrealized_pnl")
    if raw is not None:
        try:
            return float(raw)
        except Exception:
            pass

    v_quote = position.get("v_quote_balance")
    signed_amount = position.get("signed_amount")
    if v_quote is not None and signed_amount is not None and current_price:
        try:
            return float(v_quote) + float(signed_amount) * float(current_price)
        except Exception:
            pass

    entry = float(position.get("price", 0) or 0)
    amount = abs(float(position.get("amount", 0) or 0))
    if not current_price or not entry or not amount:
        return None
    side = str(position.get("side", "LONG")).upper()
    if side == "LONG":
        return (float(current_price) - entry) * amount
    return (entry - float(current_price)) * amount


def fmt_price(price, product="BTC"):
    if price is None or price == 0:
        return "N/A"
    return price_text(price)


def alert_target_text(condition: str, target: float) -> str:
    """The level an alert fires at, the same on every screen that names it."""
    if condition.startswith("funding"):
        return f"{target:,.4f}%"
    if condition.startswith("pnl"):
        return f"${target:,.2f}"
    return f"${price_text(target, exact=True)}"


def humanize_exchange_error(error) -> str:
    """Turn raw JSON / engine errors into user-friendly text (Telegram-safe)."""
    if error is None:
        return ""
    s = str(error).strip()
    low = s.lower()
    if "2070" in s or "maximum open interest" in low:
        return (
            "This market has hit its maximum open interest on the exchange (error 2070). "
            "You cannot open new positions until capacity frees up; you can still close or reduce positions."
        )
    try:
        import json

        j = json.loads(s)
        if isinstance(j, dict):
            code = j.get("error_code")
            msg = str(j.get("error") or "")
            if code == 2070 or "maximum open interest" in msg.lower():
                return humanize_exchange_error(msg or s)
    except Exception:
        pass
    return s


def order_not_confirmed(result: dict) -> bool:
    """The exchange never answered (or a matching order is still waiting for its answer):
    the order may be live, so the reply must not say it failed."""
    return bool(result.get("outcome_unknown") or result.get("pending"))


def order_failure_text(result: dict, failed_header: str) -> str:
    error = humanize_exchange_error(result.get("error") or _loc("Unknown error"))
    header = f"⚠️ *{_loc_md('Order not confirmed')}*" if order_not_confirmed(result) else failed_header
    return f"{header}\n\n{escape_md(error)}"


def fmt_bracket_result(result: dict) -> str:
    """Format TP/SL placement on an existing position (natural-language commands)."""
    if result.get("success"):
        lines = [
            _loc("✅ *TP/SL updated*"),
            escape_md("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"),
            "",
            f"🪙 *{_loc_md('Product')}:* {escape_md(result.get('product', '?'))}",
            f"🌐 *{_loc_md('Network:')}* {escape_md(result.get('network', '?'))}",
        ]
        if result.get("tp_requested"):
            if result.get("tp_set"):
                lines.append(f"📈 *{_loc_md('Take Profit')}:* {escape_md(str(result.get('tp_price')))}")
            else:
                lines.append(
                    f"⚠️ *{_loc_md('Take Profit')}:* {escape_md(str(result.get('tp_error', _loc('Failed to place TP order.'))))}"
                )
        if result.get("sl_requested"):
            if result.get("sl_armed"):
                lines.append(f"🛡 *{_loc_md('Stop Loss')}:* {escape_md(str(result.get('sl_price')))}")
            else:
                lines.append(
                    f"⚠️ *{_loc_md('Stop Loss')}:* {escape_md(str(result.get('sl_error', _loc('Failed to arm SL rule.'))))}"
                )
        lines += [f"⚠️ {escape_md(str(w))}" for w in result.get("warnings") or []]
        return "\n".join(lines)
    return order_failure_text(result, f"❌ *{_loc('Trade Failed')}:* TP/SL")


def fmt_limit_close_result(result: dict) -> str:
    """Reduce-only limit order used to close or scale out of a position."""
    if result.get("success"):
        price_str = "$" + fmt_price(float(result.get("limit_price", 0)), result.get("product", "BTC"))
        lines = [
            _loc("✅ *Limit close placed*"),
            escape_md("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"),
            "",
            f"🪙 *{_loc_md('Product')}:* {escape_md(result.get('product', '?'))}",
            f"📏 *{_loc_md('Size')}:* {escape_md(str(result.get('size', '?')))}",
            f"💲 *{_loc_md('Limit')}:* {escape_md(price_str)}",
            f"📌 *{_loc_md('Side')}:* {escape_md(result.get('side', '?'))}",
            "",
            f"🌐 *{_loc_md('Network:')}* {escape_md(result.get('network', '?'))}",
        ]
        return "\n".join(lines)
    return order_failure_text(result, f"❌ *{_loc('Trade Failed')}:* limit close")


def fmt_alerts(alerts):
    if not alerts:
        return (
            _ui_header("Alerts", icon="🔔")
            + "\n"
            + md2_rule()
            + "\n\n"
            + _loc("No alerts set yet — you'll never miss a move once you add one\\.")
            + "\n\n"
            + _loc("Tap *Create Alert* to watch a price, funding, or PnL trigger\\.")
        )

    lines = [
        _ui_header("Alerts", icon="🔔"),
        md2_rule(),
        "",
        _ui_section("Snapshot", [f"└ 📌 *{_loc('Active alerts')}:* {escape_md(str(len(alerts)))}"]),
        "",
    ]

    for idx, a in enumerate(alerts, start=1):
        condition = str(a.get("condition") or "")
        mode_str = escape_md(str(a.get("network", "mainnet")).upper())
        if a.get("kind") == "vault_deposit":
            # Bug #2: the NLP vault deposit watch is a separate, read-only kind
            # of alert (no numeric target / id). Render it with its own line.
            lines.append(f"🔔 *{escape_md(a['product'])}* \\| {_loc('Deposit Capacity Open')}")
            lines.append(
                f"{_loc('Notifies when vault deposit space opens')} \\| "
                f"{_loc('Mode')}: *{mode_str}*"
            )
        else:
            target = float(a.get("target") or 0)
            target_str = alert_target_text(condition, target)
            lines.append(f"🔔 *{escape_md(a['product'])}* \\| {escape_md(condition.replace('_', ' ').title())}")
            lines.append(
                f"{_loc('Target')}: *{escape_md(target_str)}* \\| "
                f"{_loc('ID')}: *\\#{escape_md(str(a['id']))}* \\| "
                f"{_loc('Mode')}: *{mode_str}*"
            )
        if idx < len(alerts):
            lines.extend(["", _ui.subrule(), ""])

    return "\n".join(lines)


def fmt_alert_menu_intro() -> str:
    return (
        "🔔 *Alerts*\n"
        f"{md2_rule()}\n\n"
        "*What you can set*\n"
        "├ Price alerts\n"
        "├ Funding thresholds\n"
        "└ PnL triggers\n\n"
        "_Pick an action below\\._"
    )


def fmt_alert_product_prompt() -> str:
    return "\n\n".join(
        [
            _ui_header("Create Alert", icon="🔔"),
            md2_rule(),
            _ui_footer_hint("Choose the asset you want to monitor\\."),
        ]
    )


def fmt_alert_condition_prompt(product: str) -> str:
    return "\n\n".join(
        [
            f"🔔 *{escape_md(product)}\\-PERP Alert*",
            md2_rule(),
            _ui_footer_hint("Choose the trigger type below\\."),
        ]
    )


def fmt_alert_target_prompt(product: str, label: str, example: str) -> str:
    return "\n\n".join(
        [
            f"🔔 *{escape_md(product)}\\-PERP*",
            md2_rule(),
            _ui_section("Trigger", [f"└ {escape_md(label)}"]),
            "Enter the target value in chat\\.\n" + f"{example}",
        ]
    )


def fmt_points_dashboard(payload: dict) -> str:
    if not payload or not payload.get("ok"):
        err = (payload or {}).get("error") or "Points data unavailable."
        return f"🏆 *Nado Points*\n\n{escape_md(err)}"

    no_activity = bool(payload.get("no_activity"))
    points = float(payload.get("points") or 0.0)
    volume_usd = float(payload.get("volume_usd") or 0.0)
    cpp = float(payload.get("cost_per_point") or 0.0)
    total_costs = float(payload.get("total_costs") or 0.0)
    ppm = float(payload.get("ppm") or 0.0)
    window = payload.get("window_label") or "Last 7 Days"

    lines = [
        "🏆 *Your Nado Points Dashboard*",
        md2_rule(),
        _ui_section("Snapshot", [f"└ 📅 *Window:* {escape_md(window)}"]),
        "",
    ]
    if no_activity:
        lines.extend(
            [
                "No points activity found for this period\\.",
                "",
                "Tip: increase real trading activity and check again after the next weekly epoch\\.",
            ]
        )
        return "\n".join(lines)

    lines.extend(
        [
            f"⭐ *Points:* {escape_md(f'{points:,.2f}')}",
            f"💰 *Volume:* {escape_md(f'${volume_usd:,.2f}')}",
            f"🧾 *Cost / Point:* {escape_md(f'${cpp:,.4f}')}",
            f"💸 *{_loc_md('Est. Costs')}:* {escape_md(f'${total_costs:,.2f}')}",
            f"📊 *Points / $1M:* {escape_md(f'{ppm:,.2f}')}",
        ]
    )
    return "\n".join(lines)


def md2_rule(width: int | None = None) -> str:
    """Horizontal rule for Telegram MarkdownV2 (escaped, safe).

    Delegates to ``ui.rule``. Kept as a name because ~50 call sites use it;
    calling it with no width now yields the single house width, not the old 30.
    """
    return _ui.rule(width)

def _ui_header(title: str, subtitle: str | None = None, icon: str | None = None) -> str:
    lines = []
    if icon:
        lines.append(f"{icon} *{_loc(title)}*")
    else:
        lines.append(f"*{_loc(title)}*")
    if subtitle:
        lines.append(_loc(subtitle))
    return "\n".join(lines)


def _ui_section(title: str, lines: list[str] | None = None, icon: str | None = None) -> str:
    head = f"*{_loc(title)}*"
    if icon:
        head = f"{icon} {head}"
    body = [head]
    if lines:
        body.extend(lines)
    return "\n".join(body)


def _ui_footer_hint(text: str) -> str:
    return f"_{_loc(text)}_"


def fmt_home_header() -> str:
    """First lines of home / start dashboard (MarkdownV2)."""
    return "\n".join(
        [
            _loc("🎯 *Nadobro Command Center*"),
            _loc(
                "_Your trading bro's online\\. Let's get it\\._"
            ),
            "📌",
        ]
    )


def _fmt_home_toolkit_tree() -> str:
    """Module map: matches reply keyboard and home card inline actions (MarkdownV2)."""
    return "\n".join(
        [
            f"├ 💼 *Wallet Vault* · {escape_md('balances and signer')}",
            f"├ 🤖 *Trade Console* · {escape_md('place perp orders')}",
            f"├ 🧠 *Strategy Lab* · {escape_md('automation')}",
            f"├ 📁 *Portfolio Deck* · {escape_md('positions and PnL')}",
            f"├ 💰 *Nado Vault* · {escape_md('LP deposit and withdraw')}",
            f"├ 🏆 *Nado Points* · {escape_md('rewards and market radar')}",
            f"├ 🎁 *Referrals* · {escape_md('your code')}",
            f"├ 🔔 *Alerts* · {escape_md('price and funding triggers')}",
            f"├ ⚙️ *Settings* · {escape_md('leverage and slippage')}",
            f"└ 🌐 *Execution Mode* · {escape_md('mainnet or testnet')}",
        ]
    )


def fmt_referral_dashboard(payload: dict) -> str:
    code = payload.get("share_code") or {}
    public_code = str(code.get("public_code") or "")
    link = str(code.get("link") or "")
    redemption_count = int(code.get("redemption_count") or 0)
    total_referrals = int(payload.get("total_referrals") or 0)
    total_referred_volume = float(payload.get("total_referred_volume") or 0.0)
    total_referred_trades = int(payload.get("total_referred_trades") or 0)
    min_len = int(payload.get("min_code_len") or 3)
    max_len = int(payload.get("max_code_len") or 20)
    network = str(payload.get("network") or "mainnet").upper()

    lines = [
        _ui_header("Referral Deck", icon="🎁"),
        md2_rule(),
        "",
        "*Snapshot*",
        f"🌐 *Mode:* {escape_md(network)}",
        f"👥 *Direct Referrals:* {escape_md(str(total_referrals))}",
        f"💎 *Referred Volume:* {escape_md(f'${total_referred_volume:,.2f}')}",
        f"📈 *Referred Trades:* {escape_md(str(total_referred_trades))}",
    ]

    if public_code:
        lines.extend([
            "",
            "*Your Referral Code*",
            f"🔑 *Code:* `{escape_md(public_code)}`",
            f"🔗 *Link:* {escape_md(link)}",
            f"🎟 *Redemptions:* {escape_md(str(redemption_count))}",
            escape_md("Codes are permanent and unlimited - share freely."),
        ])
    else:
        lines.extend([
            "",
            "*Claim your code*",
            escape_md(
                f"You don't have a referral code yet. Pick a custom one "
                f"({min_len}-{max_len} chars, A-Z and 0-9) or auto-generate "
                "an 8-character code. Either way, the code is yours forever "
                "once claimed."
            ),
        ])

    referred_users = payload.get("referred_users") or []
    lines.extend(["", "*Direct Referrals*"])
    if not referred_users:
        lines.append(
            escape_md(
                "No referrals yet. Drop your code in the group chats and "
                "watch the volume roll in here."
            )
        )
    else:
        for row in referred_users[:5]:
            username = str(row.get("username") or "").strip()
            label = f"@{username}" if username else f"ID {row.get('referred_user_id')}"
            vol = float(row.get("referred_volume_usd") or 0.0)
            trades = int(row.get("referred_trade_count") or 0)
            lines.append(
                f"• *{escape_md(label)}* \\| {escape_md(f'${vol:,.2f}')} \\| "
                f"{escape_md(str(trades))} trades"
            )
        if len(referred_users) > 5:
            lines.append(f"• \\.\\.\\. and {escape_md(str(len(referred_users) - 5))} more")

    lines.extend([
        "",
        md2_rule(),
        "_Anyone can claim a code; each code is unique and tied to one Nadobro account\\._",
    ])
    return "\n".join(lines)
    return "\n\n".join(
        [
            fmt_home_header(),
            md2_rule(),
            status,
            "",
            nxt,
            md2_rule(),
            f"*{_loc('Your toolkit')}*",
            _fmt_home_toolkit_tree(),
            md2_rule(),
            "_Tap a button, or just type\\. I'll answer questions and place trades in plain English\\._",
        ]
    )


def fmt_strategy_hub_intro() -> str:
    return "\n\n".join(
        [
            _ui_header("Nadobro Strategy Lab", icon="🧠"),
            md2_rule(),
            _ui_section(
                "How it works",
                [
                    "├ Pick a strategy and I'll open its cockpit",
                    "├ Tune the parameters \\(safe defaults are already in\\)",
                    "└ Launch with a pre\\-trade readout so nothing's a surprise",
                ],
            ),
            _ui_footer_hint("Pick one below\\."),
        ]
    )


def fmt_managed_agent_enabled() -> str:
    return (
        "🧠 *Managed AI* is *ON*\n"
        f"{md2_rule()}\n\n"
        "Just talk to me normally\\.\n"
        "I send *analysis* to the brain and run any *strategy* through the usual safety checks first\\.\n\n"
        "_Check anytime with_ `/agent\\_status`\\."
    )


def fmt_managed_agent_disabled() -> str:
    return (
        "🧠 *Managed AI* is *OFF*\n"
        f"{md2_rule()}\n\n"
        "Back to standard Nadobro chat\\.\n\n"
        "_Turn it back on anytime:_ `/agent\\_on`"
    )


def fmt_managed_agent_globally_disabled() -> str:
    return (
        "🧠 *Managed AI mode*\n"
        f"{md2_rule()}\n\n"
        "⚠️ *Turned off by ops* right now\\.\n"
        "Try again a bit later\\."
    )


def fmt_managed_agent_status(effective_on: bool, global_enabled: bool, updated_at: str) -> str:
    eff = "ON ✅" if effective_on else "OFF"
    glob = "ENABLED ✅" if global_enabled else "DISABLED ⛔️"
    return (
        "🧠 *Managed AI Status*\n"
        f"{md2_rule()}\n\n"
        f"*Effective mode:* {escape_md(eff)}\n"
        f"*Global ops switch:* {escape_md(glob)}\n"
        f"*Last update:* {escape_md(updated_at)}"
    )


def _fmt_ink_amount(amount: Decimal) -> str:
    """Display an INK amount: thousands separators, up to 4 decimals
    (rounded DOWN — never overstate an allocation), trailing zeros trimmed.
    Dust below the 4-decimal cut renders at full precision instead of a
    misleading "0"."""
    if amount == 0:
        return "0"
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            q = amount.quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    except InvalidOperation:
        q = amount
    shown = q if q != 0 else amount
    text = format(shown, ",f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def fmt_ink_airdrop_card(address: str, amount: Decimal) -> str:
    """MarkdownV2 card for /airdrop. ``amount`` is whole INK; zero means the
    archive answered and the address has no allocation (the archive-down case
    never reaches here)."""
    short = f"{address[:6]}…{address[-4:]}" if len(address) >= 12 else address
    lines = [
        "🪂 *Ink Airdrop*",
        escape_md(f"Address: {short}"),
    ]
    if amount > 0:
        lines.append("Allocation: *" + escape_md(f"{_fmt_ink_amount(amount)} INK") + "*")
    else:
        # "yet", deliberately: the venue table only holds allocations recorded
        # so far. Nado points convert to INK at TGE, so an active trader can
        # legitimately read 0 here until Nado loads that distribution.
        lines.append(escape_md("No Ink airdrop allocation recorded for this address yet."))
        lines.append(escape_md(
            "Nado points convert to INK at TGE — distributions that haven't "
            "been loaded by Nado won't show here."
        ))
    return "\n".join(lines)


def _fmt_compact_usd(value: float | int | None) -> str:
    amount = float(value or 0.0)
    abs_amount = abs(amount)
    if abs_amount >= 1_000_000:
        return f"${amount / 1_000_000:.2f}M"
    if abs_amount >= 1_000:
        return f"${amount / 1_000:.2f}K"
    return f"${amount:,.2f}"


def _fmt_signed_usd(value: float | int | None) -> str:
    amount = float(value or 0.0)
    if amount > 0:
        return f"+{_fmt_compact_usd(amount)}"
    if amount < 0:
        return f"-{_fmt_compact_usd(abs(amount))}"
    return "$0.00"


def fmt_ops_overview(status: dict, ops: dict) -> str:
    runtime_diag = status.get("runtime_diagnostics") or {}
    queue_diag = runtime_diag.get("queue") or {}
    order_obs = status.get("order_observability") or {}

    strategy = str(status.get("strategy") or "none").upper()
    running = bool(status.get("running"))
    global_pause_active = bool(status.get("global_pause_active"))

    lines = [
        "🧪 *Ops Snapshot*",
        md2_rule(),
        f"{_loc('Strategy')}: *{escape_md(strategy)}* \\| {('PAUSED' if global_pause_active else ('ON' if running else 'OFF'))}",
    ]

    if global_pause_active:
        lines.append(f"⚠️ {_loc('Global trading pause is active. Strategy execution is suspended.')}")

    lines.extend(["", f"*{_loc('Queue & Workers')}*"])
    lines.append(
        f"{_loc('Queue')}: *{escape_md(str(int(queue_diag.get('strategy_qsize') or 0)))}*"
        f"/{escape_md(str(int(queue_diag.get('strategy_qmax') or 0)))} \\| "
        f"{_loc('coalesced')}: *{escape_md(str(int(runtime_diag.get('pending_coalesced_ticks') or 0)))}*"
    )

    if order_obs:
        lines.append(
            f"{_loc('Order Flow')}: {_loc('placed')} *{escape_md(str(int(order_obs.get('orders_placed') or 0)))}* · "
            f"{_loc('filled')} *{escape_md(str(int(order_obs.get('orders_filled') or 0)))}* · "
            f"{_loc('cancelled')} *{escape_md(str(int(order_obs.get('orders_cancelled') or 0)))}*"
        )
        lines.append(
            f"{_loc('Cycles')}: *{escape_md(str(int(order_obs.get('ok_cycles') or 0)))}* ok / "
            f"*{escape_md(str(int(order_obs.get('failed_cycles') or 0)))}* failed / "
            f"*{escape_md(str(int(order_obs.get('zero_order_cycles') or 0)))}* orderless"
        )
        last_reason = str(order_obs.get("last_reason") or "").strip()
        if last_reason:
            lines.append(f"{_loc('Last reason')}: {escape_md(last_reason[:160])}")

    queue_stats = queue_diag.get("stats") or {}
    rt_stats = (ops.get("runtime") or {}).get("stats") or {}
    cycle_timeouts = int(rt_stats.get("cycle_timeouts") or 0)
    if cycle_timeouts > 0:
        lines.append(
            f"{_loc('Cycle timeouts')}: *{escape_md(str(cycle_timeouts))}*"
        )
    strategy_workers_running = int(queue_diag.get("strategy_workers_running") or 0)
    strategy_workers_target = int(queue_diag.get("strategy_workers_target") or 0)
    alert_workers_running = int(queue_diag.get("alert_workers_running") or 0)
    alert_workers_target = int(queue_diag.get("alert_workers_target") or 0)
    lines.append(
        f"{_loc('Workers')}: strategy *{escape_md(str(strategy_workers_running))}/{escape_md(str(strategy_workers_target))}* \\| "
        f"alert *{escape_md(str(alert_workers_running))}/{escape_md(str(alert_workers_target))}*"
    )
    lines.append(
        f"{_loc('Queue traffic')}: enq *{escape_md(str(int(queue_stats.get('strategy_enqueued') or 0)))}* \\| "
        f"dedup *{escape_md(str(int(queue_stats.get('strategy_deduped') or 0)))}* \\| "
        f"drop *{escape_md(str(int(queue_stats.get('strategy_dropped') or 0)))}*"
    )

    if order_obs:
        lines.extend(["", f"*{_loc('Order Flow')}*"])
    if order_obs:
        cycles_ok = int(order_obs.get("ok_cycles") or 0)
        cycles_failed = int(order_obs.get("failed_cycles") or 0)
        cycles_zero = int(order_obs.get("zero_order_cycles") or 0)
        lines.append(
            f"{_loc('Orders')}: {_loc('placed')} *{escape_md(str(int(order_obs.get('orders_placed') or 0)))}* \\| "
            f"{_loc('filled')} *{escape_md(str(int(order_obs.get('orders_filled') or 0)))}* \\| "
            f"{_loc('cancelled')} *{escape_md(str(int(order_obs.get('orders_cancelled') or 0)))}*"
        )
        lines.append(
            f"{_loc('Cycles')}: *{escape_md(str(cycles_ok))}* ok \\| "
            f"*{escape_md(str(cycles_failed))}* failed \\| "
            f"*{escape_md(str(cycles_zero))}* orderless"
        )
        last_reason = str(order_obs.get("last_reason") or "").strip()
        if last_reason:
            lines.append(f"{_loc('Last reason')}: {escape_md(last_reason[:120])}")

    perf = ops.get("perf") or {}
    renv = ops.get("runtime_env") or {}
    snap = ops.get("account_snapshot") or {}
    if perf or renv or snap or cycle_timeouts > 0:
        lines.extend(["", "*Diagnostics*"])
    if perf:
        lines.append(
            f"{_loc('Performance')}: active *{escape_md(str(int(perf.get('active_timers') or 0)))}* \\| "
            f"totals *{escape_md(str(int(perf.get('total_records') or 0)))}*"
        )

    if renv:
        lines.append(
            f"{_loc('Runtime settings')}: mode *{escape_md(str(renv.get('NADO_RUNTIME_MODE')))}* \\| "
            f"workers *{escape_md(str(renv.get('NADO_STRATEGY_WORKERS')))}* \\| "
            f"cycle cap *{escape_md(str(renv.get('NADO_STRATEGY_CYCLE_TIMEOUT_SECONDS')))}s*"
        )

    egress_geo = str(ops.get("egress_geo") or "").strip()
    if egress_geo:
        lines.append(escape_md(egress_geo))

    if snap:
        if snap.get("success"):
            lines.append(
                f"{_loc('Account snapshot')}: pos *{escape_md(str(int(snap.get('positions_count') or 0)))}* \\| "
                f"orders *{escape_md(str(int(snap.get('open_orders_count') or 0)))}* \\| "
                f"src *{escape_md(str(snap.get('source') or ''))}*"
            )
        else:
            err = str(snap.get("error") or "").strip()[:120]
            lines.append(
                f"{_loc('Account snapshot')}: *{_loc('unavailable')}*"
                + (f": {escape_md(err)}" if err else "")
            )

    return "\n".join(lines)


# The settings a user can type, as (name shown, kind of value). ``*_off`` and
# ``*_auto`` say what a stored 0 means to the engine.
_STRATEGY_SETTINGS = {
    "notional_usd": ("Margin", "usd"),
    "cycle_notional_usd": ("Margin", "usd"),
    "session_margin_usd": ("Session margin", "usd"),
    "fixed_margin_usd": ("Size (per leg)", "usd"),
    "target_volume_usd": ("Target volume", "usd"),
    "session_notional_cap_usd": ("Session cap", "usd_off"),
    "inventory_soft_limit_usd": ("Inventory soft limit", "usd_auto"),
    "inventory_hard_limit_usd": ("Inventory hard limit", "usd_auto"),
    "expected_budget_usd": ("Expected budget", "usd_off"),
    "spread_bp": ("Spread", "spread"),
    "rgrid_spread_bp": ("Spread", "spread"),
    "dgrid_spread_bp": ("Spread", "spread"),
    "min_spread_bp": ("Minimum spread", "bp"),
    "max_spread_bp": ("Maximum spread", "bp"),
    "dgrid_min_spread_bp": ("Minimum spread", "bp"),
    "dgrid_max_spread_bp": ("Maximum spread", "bp"),
    "tp_pct": ("TP", "pct_off"),
    "sl_pct": ("SL", "pct_off"),
    "rgrid_take_profit_pct": ("TP", "pct_off"),
    "rgrid_stop_loss_pct": ("SL", "pct_off"),
    "rgrid_stop_pct": ("Stop distance", "pct_auto"),
    "rgrid_trail_pct": ("Trail distance", "pct_auto"),
    "grid_reset_threshold_pct": ("Soft reset", "pct"),
    "dgrid_trend_drift_pct": ("Trend drift", "pct_off"),
    "dgrid_trend_on_variance_ratio": ("Switch to RGRID", "ratio"),
    "dgrid_range_on_variance_ratio": ("Switch to GRID", "ratio"),
    "dgrid_flip_confirm_ticks": ("Confirm ticks", "count"),
    "interval_seconds": ("Interval", "interval"),
    "levels": ("Levels", "count"),
    "mm_leverage_override": ("Leverage", "x"),
    "mm_duration_minutes": ("Run duration", "minutes"),
    "twap_pause_move_bp": ("Fast-move pause", "move_off"),
    "dn_hold_seconds": ("Minimum hold", "hold"),
    "dn_cycles": ("Cycles", "count"),
}


def _strategy_setting_line(sid: str, conf: dict, field: str) -> str:
    """``Leverage: 20x`` for one stored setting, escaped, in the user's language."""
    # Lazy: strategy_handler imports this module. The cards own these two texts.
    from src.nadobro.handlers.strategy_handler import (
        _fmt_hold_duration, _fmt_run_duration, _interval_text, _ladder_spread_text,
    )

    label, kind = _STRATEGY_SETTINGS.get(field, (field.replace("_", " "), "number"))
    value = float(conf.get(field) or 0.0)
    kind, _, zero = kind.partition("_")
    if zero and value == 0:
        shown = _loc(zero)
    elif kind == "minutes" and value <= 0:
        shown = _loc("until stopped")
    elif kind == "spread":
        shown = _ladder_spread_text(sid, conf)
    elif kind == "interval":
        shown = _interval_text(sid, int(value))
    else:
        shown = {
            "usd": f"${value:,.2f}", "bp": f"{value:.1f} bp", "pct": f"{value:.2f}%",
            "move": f"{value / 100.0:.2f}%", "x": f"{value:g}x", "ratio": f"{value:.2f}",
            "count": f"{value:.0f}", "minutes": _fmt_run_duration(value),
            "hold": _fmt_hold_duration(int(value)),
        }.get(kind, f"{value:g}")
    return f"{_loc_md(label)}: {escape_md(shown)}"


def fmt_strategy_update(strategy: str, network: str, conf: dict, field: str | None = None) -> str:
    """Reply to a typed setting: the setting that changed, then the others that matter.

    ``field`` is the key the user just set. Each strategy lists the keys ITS engine
    reads: the Volume bot sizes from session_margin_usd and Delta Neutral from
    fixed_margin_usd, so printing notional_usd as their margin named a size that is
    never traded (ui-update-confirmation-wrong-field). R-Grid and D-Grid likewise
    keep their own spread and SL/TP keys.
    """
    from src.nadobro.strategy.strategy_registry import SETTINGS_STRATEGY_DEFAULTS, effective_sl_tp_pct

    sid = str(strategy or "").lower()
    sl_pct, tp_pct = effective_sl_tp_pct(sid, {**SETTINGS_STRATEGY_DEFAULTS.get(sid, {}), **conf})
    values = {
        "notional_usd": 100.0, "session_margin_usd": 100.0, "interval_seconds": 60,
        "dn_hold_seconds": 3600, "dn_cycles": 1,
        **SETTINGS_STRATEGY_DEFAULTS.get(sid, {}), **conf,
        "tp_pct": tp_pct, "sl_pct": sl_pct,
    }
    if sid == "dn" and not values.get("fixed_margin_usd"):
        values["fixed_margin_usd"] = values["notional_usd"]
    spread_key = {"rgrid": "rgrid_spread_bp", "dgrid": "dgrid_spread_bp"}.get(sid, "spread_bp")
    shown = {
        "vol": ["session_margin_usd", "target_volume_usd", "tp_pct", "sl_pct"],
        "dn": ["fixed_margin_usd", "dn_hold_seconds", "dn_cycles", "tp_pct", "sl_pct"],
    }.get(sid, ["notional_usd", spread_key, "interval_seconds", "tp_pct", "sl_pct"])
    lines = [_strategy_setting_line(sid, values, key) for key in shown]
    if field:
        changed = _strategy_setting_line(sid, values, field)
        lines = [f"*{changed}*"] + [line for line in lines if line != changed]
    return (
        f"✅ *{escape_md(strategy.upper())} {_loc_md('updated')}* \\({escape_md(network.upper())}\\)\n\n"
        + "\n".join(lines)
    )
