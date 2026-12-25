from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton
from src.nadobro.config import DUAL_MODE_CARD_FLOW, get_perp_products

def _perp_products(network: str = "mainnet", client=None):
    return get_perp_products(network=network, client=client)

HOME_MODULE_EMOJIS = {
    "trade": "🤖",
    "portfolio": "📁",
    "home": "🏠",
    "wallet": "💼",
    "points": "🏆",
    "strategies": "🧠",
    "alerts": "🔔",
    "settings": "⚙️",
    "mode": "🌐",
}

HOME_BTN_TRADE = f"{HOME_MODULE_EMOJIS['trade']} Trade Console"
HOME_BTN_PORTFOLIO = f"{HOME_MODULE_EMOJIS['portfolio']} Portfolio Deck"
HOME_BTN_HOME = f"{HOME_MODULE_EMOJIS['home']} Home"
HOME_BTN_WALLET = f"{HOME_MODULE_EMOJIS['wallet']} Wallet Vault"
HOME_BTN_POINTS = f"{HOME_MODULE_EMOJIS['points']} Nado Points"
HOME_BTN_REFER = "🎁 Referrals"
HOME_BTN_STRATEGIES = f"{HOME_MODULE_EMOJIS['strategies']} Strategy Lab"
HOME_BTN_ALERTS = f"{HOME_MODULE_EMOJIS['alerts']} Alerts"
HOME_BTN_SETTINGS = f"{HOME_MODULE_EMOJIS['settings']} Settings"
HOME_BTN_MODE = f"{HOME_MODULE_EMOJIS['mode']} Execution Mode"


REPLY_BUTTON_MAP = {
    HOME_BTN_HOME: "nav:main",
    HOME_BTN_TRADE: "nav:trade",
    HOME_BTN_PORTFOLIO: "portfolio:view",
    HOME_BTN_WALLET: "wallet:view",
    HOME_BTN_POINTS: "points:view",
    HOME_BTN_REFER: "refer:view",
    HOME_BTN_STRATEGIES: "nav:strategy_hub",
    HOME_BTN_ALERTS: "alert:menu",
    HOME_BTN_SETTINGS: "settings:view",
    HOME_BTN_MODE: "nav:mode",
    "🟢 Long": "trade_flow:direction:long",
    "🔴 Short": "trade_flow:direction:short",
    "◀ Home": "trade_flow:home",
    "📈 Market": "trade_flow:order_type:market",
    "📉 Limit": "trade_flow:order_type:limit",
    "◀ Back": "trade_flow:back",
    "✏️ Custom": "trade_flow:size:custom",
    "📐 Set TP/SL": "trade_flow:tpsl:set",
    "⏭ Skip": "trade_flow:tpsl:skip",
    "✅ Done": "trade_flow:tpsl:done",
    "✅ Confirm Trade": "trade_flow:confirm",
    "❌ Cancel": "trade_flow:cancel",
}

# Backward-compatible aliases for older keyboards/client emoji fallbacks.
REPLY_BUTTON_MAP.update({
    "📋 Positions": "pos:view",
    "📁 Portfolio": "portfolio:view",
    "Portfolio": "portfolio:view",
    "👛 Wallet": "wallet:view",
    "Trade": "nav:trade",
    "Home": "nav:main",
    "Positions": "pos:view",
    "Wallet": "wallet:view",
    "Points": "points:view",
    "🎁 Refer Friends": "refer:view",
    "Refer Friends": "refer:view",
    "🎁 Referrals": "refer:view",
    "Referrals": "refer:view",
    "🔔 Alert Engine": "alert:menu",
    "Alert Engine": "alert:menu",
    "⚙️ Control Panel": "settings:view",
    "Control Panel": "settings:view",
    "📡 Market Radar": "points:view",
    "Market Radar": "points:view",
    "Strategies": "nav:strategy_hub",
    "Alerts": "alert:menu",
    "Settings": "settings:view",
    "Mode": "nav:mode",
})

# --- New onboarding (language + ToS) ---
def persistent_menu_kb():
    if DUAL_MODE_CARD_FLOW:
        return ReplyKeyboardMarkup(
            [[KeyboardButton(HOME_BTN_HOME)]],
            resize_keyboard=True,
            is_persistent=True,
        )
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(HOME_BTN_TRADE), KeyboardButton(HOME_BTN_PORTFOLIO)],
            [KeyboardButton(HOME_BTN_WALLET), KeyboardButton(HOME_BTN_POINTS)],
            [KeyboardButton(HOME_BTN_STRATEGIES), KeyboardButton(HOME_BTN_REFER)],
            [KeyboardButton(HOME_BTN_ALERTS), KeyboardButton(HOME_BTN_SETTINGS)],
            [KeyboardButton(HOME_BTN_MODE)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def resources_kb() -> InlineKeyboardMarkup:
    # Official NadoBro links — the canonical set (see resources_handler card).
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🤖 Bot", url="https://t.me/Nadbro_bot")],
        [InlineKeyboardButton("𝕏  Twitter", url="https://x.com/Nadobro_")],
        [InlineKeyboardButton("📖 Docs", url="https://nadobro.gitbook.io/docs")],
        [InlineKeyboardButton("💬 Community", url="https://t.me/nadobro1")],
        [InlineKeyboardButton("◀ Back", callback_data="nav:main")],
    ])


def bro_answer_kb(mode: str | None = None):
    rows = []
    if mode in {"strategy_design", "educational_guide"}:
        rows.append([
            InlineKeyboardButton("🧠 Strategy Lab", callback_data="nav:strategy_hub"),
            InlineKeyboardButton("🤖 Trade Console", callback_data="card:trade:start"),
        ])
    elif mode in {"market_analysis", "market_call"}:
        rows.append([
            InlineKeyboardButton("🏆 Market Radar", callback_data="points:view"),
            InlineKeyboardButton("📁 Portfolio", callback_data="portfolio:view"),
        ])
    elif mode == "debugging":
        rows.append([
            InlineKeyboardButton("📁 Portfolio", callback_data="portfolio:view"),
            InlineKeyboardButton("⚙️ Settings", callback_data="settings:view"),
        ])
    else:
        rows.append([
            InlineKeyboardButton("🧠 Strategy Lab", callback_data="nav:strategy_hub"),
            InlineKeyboardButton("📁 Portfolio", callback_data="portfolio:view"),
        ])
    rows.append([InlineKeyboardButton("🏠 Home", callback_data="nav:main")])
    return InlineKeyboardMarkup(rows)


def status_kb(is_running: bool = False, strategy_label: str | None = None):
    """Inline actions for /status with strategy-aware stop control."""
    rows = [[InlineKeyboardButton("📊 Refresh status", callback_data="status:refresh")]]
    if is_running:
        stop_label = "🛑 Stop Strategy"
        if strategy_label:
            stop_label = f"🛑 Stop {str(strategy_label).upper()}"
        rows.append([InlineKeyboardButton(stop_label[:32], callback_data="status:stop")])
    rows.append([InlineKeyboardButton("🏠 Home", callback_data="nav:main")])
    return InlineKeyboardMarkup(rows)


def referral_kb(has_code: bool = False, **_compat):
    """Inline keyboard for the Referral Deck.

    ``has_code`` controls whether the user already owns a code (renders a
    refresh-only keyboard) or still needs to claim one (renders the
    Claim/Auto-Generate choice). ``**_compat`` swallows legacy kwargs (e.g.
    ``can_generate``) so older call sites do not break during rollout.
    """
    rows = []
    if not has_code:
        rows.append([
            InlineKeyboardButton("🎟 Claim Custom Code", callback_data="refer:claim"),
            InlineKeyboardButton("🎲 Auto-Generate", callback_data="refer:autogen"),
        ])
    rows.append([
        InlineKeyboardButton("🔗 Refresh referrals", callback_data="refer:view"),
        InlineKeyboardButton("🏠 Home", callback_data="nav:main"),
    ])
    return InlineKeyboardMarkup(rows)


def alerts_kb():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔔 Create Alert", callback_data="alert:set"),
            InlineKeyboardButton("📋 Active Alerts", callback_data="alert:view"),
        ],
        [
            InlineKeyboardButton("◀ Back", callback_data="nav:main"),
        ],
    ])


def alert_product_kb(network: str = "mainnet"):
    rows = []
    row = []
    for name in _perp_products(network=network):
        row.append(InlineKeyboardButton(name, callback_data=f"alert:product:{name}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        InlineKeyboardButton("◀ Back", callback_data="alert:menu"),
        InlineKeyboardButton("🏠 Home", callback_data="nav:main"),
    ])
    return InlineKeyboardMarkup(rows)


def alert_condition_kb(product):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📈 Price Above", callback_data=f"alert:cond:{product}:above"),
            InlineKeyboardButton("📉 Price Below", callback_data=f"alert:cond:{product}:below"),
        ],
        [
            InlineKeyboardButton("💹 Funding Above", callback_data=f"alert:cond:{product}:funding_above"),
            InlineKeyboardButton("💸 Funding Below", callback_data=f"alert:cond:{product}:funding_below"),
        ],
        [
            InlineKeyboardButton("🟢 PnL Above", callback_data=f"alert:cond:{product}:pnl_above"),
            InlineKeyboardButton("🔴 PnL Below", callback_data=f"alert:cond:{product}:pnl_below"),
        ],
        [
            InlineKeyboardButton("◀ Back", callback_data="alert:set"),
            InlineKeyboardButton("🏠 Home", callback_data="nav:main"),
        ],
    ])


def alert_delete_kb(alerts):
    from src.nadobro.handlers.formatters import alert_target_text

    rows = []
    for a in alerts:
        if a.get("kind") == "vault_deposit":
            # Bug #2: vault deposit watch is toggled off via the vault screen,
            # not the numeric alert:del path (its id is non-numeric).
            rows.append([InlineKeyboardButton(
                f"🔕 Stop {a['product']} deposit alert",
                callback_data="vault:watch:off",
            )])
            continue
        rows.append([InlineKeyboardButton(
            f"🗑 #{a['id']} {a['product']} {a['condition']} {alert_target_text(str(a['condition']), float(a['target'] or 0))}",
            callback_data=f"alert:del:{a['id']}",
        )])
    rows.append([
        InlineKeyboardButton("◀ Back", callback_data="alert:menu"),
        InlineKeyboardButton("🏠 Home", callback_data="nav:main"),
    ])
    return InlineKeyboardMarkup(rows)


def bro_action_kb(is_running: bool = False):
    rows = [
        [InlineKeyboardButton("▶ Start Alpha Agent", callback_data="strategy:start:bro:MULTI")],
        [
            InlineKeyboardButton("⚙️ Advanced", callback_data="bro:config"),
            InlineKeyboardButton("📋 Game Plan", callback_data="bro:gameplan"),
        ],
    ]
    if is_running:
        rows.insert(0, [
            InlineKeyboardButton("📊 Strategy snapshot", callback_data="strategy:status"),
            InlineKeyboardButton("🛑 Stop BRO", callback_data="strategy:stop"),
        ])
    rows.append([
        InlineKeyboardButton("◀ Back", callback_data="nav:strategy_hub"),
        InlineKeyboardButton("🏠 Home", callback_data="nav:main"),
    ])
    return InlineKeyboardMarkup(rows)


def bro_config_menu_kb():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("😎 Preset", callback_data="bro:config_section:preset"),
            InlineKeyboardButton("🛡 Risk", callback_data="bro:config_section:risk"),
        ],
        [
            InlineKeyboardButton("📊 Exits", callback_data="bro:config_section:exits"),
        ],
        [
            InlineKeyboardButton("◀ Back", callback_data="strategy:preview:bro"),
            InlineKeyboardButton("🏠 Home", callback_data="nav:main"),
        ],
    ])


def bro_config_section_kb(section: str):
    if section == "preset":
        rows = [
            [
                InlineKeyboardButton("😎 Chill", callback_data="bro:profile:chill"),
                InlineKeyboardButton("🤙 Normal", callback_data="bro:profile:normal"),
                InlineKeyboardButton("🔥 Degen", callback_data="bro:profile:degen"),
            ],
        ]
    elif section == "risk":
        rows = [
            [
                InlineKeyboardButton("Conservative", callback_data="bro:risk:conservative"),
                InlineKeyboardButton("Balanced", callback_data="bro:risk:balanced"),
                InlineKeyboardButton("Aggressive", callback_data="bro:risk:aggressive"),
            ],
            [
                InlineKeyboardButton("💰 Budget", callback_data="bro:set:budget_usd"),
                InlineKeyboardButton("🎯 Confidence", callback_data="bro:set:min_confidence"),
            ],
            [
                InlineKeyboardButton("📐 Max Leverage", callback_data="bro:set:leverage_cap"),
                InlineKeyboardButton("🔢 Max Positions", callback_data="bro:set:max_positions"),
            ],
            [
                InlineKeyboardButton("⚡ Risk Style", callback_data="bro:config_section:risk_style"),
            ],
        ]
    elif section == "risk_style":
        rows = [
            [
                InlineKeyboardButton("Conservative", callback_data="bro:set_text:risk_level:conservative"),
                InlineKeyboardButton("Balanced", callback_data="bro:set_text:risk_level:balanced"),
            ],
            [
                InlineKeyboardButton("Aggressive", callback_data="bro:set_text:risk_level:aggressive"),
            ],
        ]
    else:
        rows = [
            [
                InlineKeyboardButton("📊 TP / SL", callback_data="bro:set:tp_sl"),
            ],
        ]

    rows.append([InlineKeyboardButton("◀ Back", callback_data="bro:config")])
    return InlineKeyboardMarkup(rows)


def back_kb(target="main"):
    label = "🏠 Home" if target == "main" else "◀ Back"
    callback_data = target if ":" in str(target) else f"nav:{target}"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=callback_data)],
    ])


def copy_admin_menu_kb(traders: list, lang: str = "en"):
    from src.nadobro.i18n import localize_label
    rows = []
    for t in traders:
        label = t.get("label", t["wallet"][:10])
        rows.append([
            InlineKeyboardButton(f"{localize_label('❌ Remove', lang)} {label}", callback_data=f"copy:admin:remove:{t['id']}"),
        ])
    rows.append([InlineKeyboardButton(localize_label("➕ Add Trader", lang), callback_data="copy:admin:add")])
    rows.append([InlineKeyboardButton(localize_label("◀ Back", lang), callback_data="copy:hub")])
    return InlineKeyboardMarkup(rows)
