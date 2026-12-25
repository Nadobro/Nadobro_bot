"""Translations of the screens, one module per group of screens. The English sentence is the key."""
from src.nadobro.screens.words import alerts, bots, common, daily, market_maker, portfolio, results, start, trade

WORDS: dict[str, dict[str, str]] = {
    key: entry
    for module in (common, start, daily, market_maker, trade, bots, portfolio, results, alerts)
    for key, entry in module.WORDS.items()
}
