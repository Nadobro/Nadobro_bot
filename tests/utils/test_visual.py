from decimal import Decimal

from src.nadobro.utils.visual import (
    divider,
    header,
    kv,
    money,
    pct,
    position_badges,
    signed,
)


def test_basic_style_helpers():
    assert divider() == "──────────────────"
    # Portfolio views are sent with parse_mode=HTML; header/bold must emit
    # HTML tags (the old Markdown ``*...*`` rendered as literal asterisks).
    assert header("🚀", "Open Positions") == "<b>🚀 Open Positions</b>"
    assert kv("Value", "$1.00") == "Value $1.00"


def test_html_helpers_escape_dynamic_values():
    from src.nadobro.utils.visual import b, esc, pnl_dot
    from decimal import Decimal

    assert esc("<BTC&Co>") == "&lt;BTC&amp;Co&gt;"
    assert b("BTC-PERP") == "<b>BTC-PERP</b>"
    assert b("<x>") == "<b>&lt;x&gt;</b>"
    assert pnl_dot(Decimal("0.01")) == "🟢"
    assert pnl_dot(Decimal("-0.01")) == "🔴"


def test_number_formatting_helpers():
    assert signed(Decimal("1234.555")) == "+1,234.56"
    assert signed(Decimal("-12.3")) == "-12.30"
    assert pct(Decimal("1.234")) == "+1.23%"
    assert money(Decimal("1000")) == "$1,000.00"
    assert money(Decimal("1.23456"), ccy="BTC", decimals=4) == "1.2346 BTC"


def test_position_badges():
    assert position_badges(True, True) == "🔒 ISO 📈 LONG"
    assert position_badges(False, False) == "⚖️ CROSS 📉 SHORT"
