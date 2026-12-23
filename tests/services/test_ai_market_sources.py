"""aiqa-04/05/13/14/17: what the CMC, news, X and freshness sources tell users."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from src.nadobro.connectors import source_registry
from src.nadobro.connectors.news import _rss, cryptopanic
from src.nadobro.llm import knowledge_service as ks
from src.nadobro.market_data import cmc_client, market_snapshot, x_api_client


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(source_registry, "GLOBAL_SOURCE_REGISTRY", source_registry.SourceRegistry())
    monkeypatch.setattr(cmc_client, "_cache", {})


# ── aiqa-04 ─────────────────────────────────────────────────────────────────

def _pollute():
    from src.nadobro.llm.provider_runtime import record_provider_degraded

    source_registry.record_source("coinmarketcap", ttl_seconds=120, detail="CMC quotes: BTC")
    source_registry.record_source("x", ttl_seconds=120, detail="X recent search: is my wallet drained")
    record_provider_degraded(
        "nanogpt", "chat failed model=some/model status=402: Insufficient balance", allowed_use="llm")
    source_registry.record_source("dmind", ttl_seconds=60, allowed_use="finance_llm", detail="DMind some-model")


def test_footer_names_providers_only():
    _pollute()
    assert source_registry.freshness_footer(limit=5) == (
        "Data freshness: X: fresh, 0s old | CoinMarketCap: fresh, 0s old")


def test_footer_is_empty_when_only_failures_were_recorded():
    source_registry.record_source("x", ttl_seconds=30, confidence=0.0, detail="X API error 500")
    assert source_registry.freshness_footer() == ""


@pytest.mark.parametrize("stream", [True, False])
def test_price_answer_carries_no_other_requests_records(monkeypatch, stream):
    _pollute()
    monkeypatch.setattr(ks, "_get_xai_client", lambda: object())
    monkeypatch.setattr(ks, "_get_openai_client", lambda: None)
    monkeypatch.setattr(ks, "_direct_price_answer", lambda *_a: "[MARKET STAT] BTC $1")

    async def _run():
        if not stream:
            return await ks.answer_nado_question("price of BTC")
        return "".join([chunk async for chunk in ks.stream_nado_answer("price of BTC")])

    assert asyncio.run(_run()) == "[MARKET STAT] BTC $1"


# ── aiqa-05 ─────────────────────────────────────────────────────────────────

def _coin(name, price, *, symbol="PEPE", rank=None, active=1, cap=0.0, change=1.0):
    return {"id": hash(name), "name": name, "symbol": symbol, "cmc_rank": rank, "is_active": active,
            "quote": {"USD": {"price": price, "market_cap": cap, "percent_change_24h": change}}}


def _cmc(monkeypatch, **by_symbol):
    asked = []

    def _get(_path, params=None, **_k):
        asked.append(params)
        return by_symbol if "symbol" in params else {"1": _coin("Bitcoin", 100_000.0, symbol="BTC", rank=1)}

    monkeypatch.setattr(cmc_client, "_cmc_get", _get)
    return asked


@pytest.mark.parametrize("clone", [
    _coin("Pepe Clone", 42.0),
    _coin("Pepe Clone", 42.0, rank=9000),
    _coin("Pepe Clone", 42.0, rank=1, active=0),
])
def test_shared_ticker_resolves_to_the_top_ranked_active_coin(monkeypatch, clone):
    real = _coin("Pepe", 0.0000121, rank=30, cap=5e9)
    for coins in ([real, clone], [clone, real]):
        monkeypatch.setattr(cmc_client, "_cache", {})
        _cmc(monkeypatch, PEPE=coins)
        quotes = cmc_client.get_crypto_quotes(["pepe", "BTC"])
        assert quotes["PEPE"]["name"] == "Pepe"
        assert quotes["BTC"]["price"] == 100_000.0


def test_unranked_coins_fall_back_to_market_cap(monkeypatch):
    _cmc(monkeypatch, PEPE=[_coin("Big", 1.0, cap=9e6), _coin("Small", 2.0, cap=1e3)])
    assert cmc_client.get_crypto_quotes(["PEPE"])["PEPE"]["name"] == "Big"


def test_ticker_unknown_to_cmc_has_no_quote(monkeypatch):
    _cmc(monkeypatch, PEPE=[])
    assert cmc_client.get_crypto_quotes(["PEPE"]) == {}


def test_stock_and_commodity_tickers_never_become_a_token_price(monkeypatch):
    asked = _cmc(monkeypatch, AAPL=[_coin("Apple Meme", 0.002, symbol="AAPL")])
    assert cmc_client.get_crypto_quotes(["AAPL", "WTI"]) == {}
    assert asked == []


def test_small_prices_are_not_rounded_to_zero():
    assert cmc_client.format_price(0.0000121) == "$0.00001210"
    assert cmc_client.format_price(0.5) == "$0.5000"
    assert cmc_client.format_price(81267.55) == "$81,267.55"
    assert cmc_client.format_price(0) == "$0.00"


def test_price_brief_ignores_a_namesake_token(monkeypatch):
    from src.nadobro import config
    from src.nadobro.venue import nado_archive, nado_client

    class _Venue:
        mid = 200.0

        def get_product_market_stats(self, _pid):
            return {"mid": self.mid}

        def get_candlesticks(self, *_a, **_k):
            return []

    monkeypatch.setattr(config, "get_product_id", lambda *a, **k: 9)
    monkeypatch.setattr(nado_client, "get_or_create_readonly_client", lambda *a, **k: _Venue())
    monkeypatch.setattr(nado_archive, "get_pair_24h_volume_usd", lambda *a, **k: None)
    monkeypatch.setattr(ks, "_is_cmc_available", lambda: True)
    monkeypatch.setattr(ks, "_fetch_fear_greed_index", lambda: "")
    _cmc(monkeypatch, ORNG=[_coin("Orange Meme", 0.002, symbol="ORNG", change=900.0)])
    assert "Price: $200.00 (n/a 24h)" in ks._execute_price_brief("ORNG", requested_fields={"price"})[0]
    _Venue.mid = None
    assert "Could not fetch" in ks._execute_price_brief("ORNG", requested_fields={"price"})[0]


# ── aiqa-13 ─────────────────────────────────────────────────────────────────

def _snapshot_row(symbol, mid):
    return market_snapshot._build_row_from_stats(symbol, {"mid": mid})


def test_snapshot_change_comes_from_cmc_for_the_same_asset_only(monkeypatch):
    monkeypatch.setattr(ks, "_is_cmc_available", lambda: True)
    _cmc(monkeypatch, ORNG=[_coin("Orange Meme", 0.002, symbol="ORNG", change=900.0)])
    btc, orng = _snapshot_row("BTC", 101_000.0), _snapshot_row("ORNG", 200.0)
    market_snapshot._augment_with_cmc([btc, orng])
    assert btc.change_24h_pct == 1.0
    assert orng.change_24h_pct is None


# ── aiqa-14 ─────────────────────────────────────────────────────────────────

class _Resp:
    status_code = 200
    text = "{}"

    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


@pytest.mark.parametrize("raw, expected", [
    ("2026-12-23T08:00:00Z", datetime(2026, 12, 23, 8, tzinfo=timezone.utc).timestamp()),
    ("2026-12-23T08:00:00+02:00", datetime(2026, 12, 23, 6, tzinfo=timezone.utc).timestamp()),
    ("yesterday", None),
    (None, None),
])
def test_cryptopanic_timestamps_parse(monkeypatch, raw, expected):
    monkeypatch.setenv("CRYPTOPANIC_API_KEY", "test-key")
    post = {"title": "t", "url": "https://c.p/1", "published_at": raw}
    monkeypatch.setattr(cryptopanic.requests, "get", lambda *a, **k: _Resp({"results": [post]}))
    assert cryptopanic.fetch()[0].published_at == expected


def test_atom_feed_timestamps_keep_their_offset():
    expected = datetime(2026, 12, 23, 6, tzinfo=timezone.utc).timestamp()
    assert _rss._parse_pubdate("2026-12-23T08:00:00+02:00") == expected
    assert _rss._parse_pubdate("Wed, 23 Dec 2026 06:00:00 GMT") == expected
    assert _rss._parse_pubdate("soon") is None


# ── aiqa-17 ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("hours, sends_start", [(168, False), (336, False), (24, True)])
def test_full_window_x_search_sends_no_start_time(monkeypatch, hours, sends_start):
    sent = {}
    monkeypatch.setenv("X_API_BEARER_TOKEN", "test-token")
    monkeypatch.setattr(x_api_client, "_credits_backoff_should_skip_request", lambda: False)
    monkeypatch.setattr(x_api_client, "_tweet_cache", {})
    monkeypatch.setattr(
        x_api_client.requests, "get", lambda *a, **k: sent.update(k["params"]) or _Resp({"data": []}))
    x_api_client.search_recent_tweets("from:nadoHQ", hours_back=hours)
    assert sent["query"] == "from:nadoHQ"
    assert ("start_time" in sent) is sends_start
