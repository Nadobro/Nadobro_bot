"""2026-09-02: HL DROPS THE SOCKET (no error frame, no close frame, ~1s after
the subscribe) on a subscription naming a coin it does not list under that
exact spelling. Our stores are upper-cased ("KBONK") but HL lists "kBONK", so
the covered check passed and every (re)connect resubscribed a name HL rejects —
the ~65s reconnect loop in production. Reproduced from a clean IP.
"""
import asyncio
import json
import time
import unittest
from unittest import mock

from src.nadobro.market_data import hl_ws


class HlSubscribeSafetyTests(unittest.TestCase):
    def setUp(self):
        hl_ws.reset_state()
        self.addCleanup(hl_ws.reset_state)

    def test_subscriptions_go_out_with_hyperliquids_exact_spelling(self):
        ws = hl_ws.HyperliquidWs()
        ws.subscribe_coins(["KBONK", "BTC"])
        hl_ws._dispatch({"channel": "allMids", "data": {"mids": {"kBONK": "0.00002", "BTC": "60000"}}})
        self.assertEqual(ws.covered(), {"KBONK", "BTC"})       # our key stays upper-case
        sent = []

        async def _capture(payload):
            sent.append(payload)

        ws._send = _capture
        ws._ws = object()
        asyncio.run(ws._reconcile_subs())
        coins = {p["subscription"]["coin"] for p in sent}
        self.assertEqual(coins, {"kBONK", "BTC"})              # HL's spelling on the wire
        self.assertEqual(len(sent), 2 * len(hl_ws._COIN_STREAMS))

    def test_a_coin_that_drops_the_socket_twice_is_quarantined(self):
        ws = hl_ws.HyperliquidWs()
        ws.subscribe_coins(["BAD", "BTC"])
        hl_ws._dispatch({"channel": "allMids", "data": {"mids": {"BAD": "1", "BTC": "2"}}})
        with self.assertLogs("src.nadobro.market_data.hl_ws", level="WARNING"):
            for _ in range(2):
                ws._recent_subs.append(("BAD", time.monotonic()))
                ws._attribute_drop()
        self.assertIn("BAD", ws._quarantined)
        self.assertEqual(ws.covered(), {"BTC"})                # never subscribed again

    def test_one_strike_is_not_enough(self):
        # An innocent neighbour of the killer is a suspect once, not twice
        # (the subscribe order is shuffled per connect).
        ws = hl_ws.HyperliquidWs()
        ws.subscribe_coins(["ETH"])
        hl_ws._dispatch({"channel": "allMids", "data": {"mids": {"ETH": "1"}}})
        ws._recent_subs.append(("ETH", time.monotonic()))
        ws._attribute_drop()
        self.assertEqual(ws.covered(), {"ETH"})

    def test_only_recent_subscriptions_are_suspects(self):
        ws = hl_ws.HyperliquidWs()
        ws._recent_subs.append(("OLD", time.monotonic() - 100.0))
        ws._attribute_drop()
        ws._attribute_drop()
        self.assertNotIn("OLD", ws._quarantined)

    def test_reset_state_forgets_the_spelling_map(self):
        hl_ws._dispatch({"channel": "allMids", "data": {"mids": {"kPEPE": "1"}}})
        self.assertEqual(hl_ws._hl_symbol.get("KPEPE"), "kPEPE")
        hl_ws.reset_state()
        self.assertEqual(hl_ws._hl_symbol, {})

    # midhlsignalpath-ws-innocent-quarantine
    def _dropped(self, ws, coin):
        ws._recent_subs.append((coin, time.monotonic()))
        ws._attribute_drop()

    def _connect(self, ws, frames):
        """One connection that delivers ``frames`` and ends."""
        class Socket:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def send(self, _payload):
                pass

            async def __aiter__(self):
                while not ws._active:                 # the subscriptions are on their way
                    await asyncio.sleep(0)
                for age, frame in frames:
                    for coin in ws._subscribed_at:
                        ws._subscribed_at[coin] = time.monotonic() - age
                    yield json.dumps(frame)

        with mock.patch("websockets.connect", lambda *_a, **_k: Socket()):
            asyncio.run(ws._connect_once())

    def _listed(self, *coins):
        ws = hl_ws.HyperliquidWs()
        ws.subscribe_coins(coins)
        hl_ws._dispatch({"channel": "allMids", "data": {"mids": {c: "1" for c in coins}}})
        return ws

    def test_a_coin_that_works_is_not_quarantined_by_two_ordinary_drops(self):
        ws = self._listed("ETH")
        self._dropped(ws, "ETH")
        book = {"channel": "l2Book", "data": {"coin": "ETH", "levels": [[], []]}}
        self._connect(ws, [(30.0, book)])
        self._dropped(ws, "ETH")
        self.assertEqual(ws.covered(), {"ETH"})

    def test_a_frame_before_the_drop_does_not_clear_the_coin_that_causes_it(self):
        ws = self._listed("BAD")
        book = {"channel": "l2Book", "data": {"coin": "BAD", "levels": [[], []]}}
        for _ in range(2):
            self._connect(ws, [(0.1, book)])
            self._dropped(ws, "BAD")
        self.assertEqual(ws.covered(), set())

    def test_a_quarantine_ends_and_one_more_drop_renews_it(self):
        ws = self._listed("ETH")
        self._dropped(ws, "ETH")
        self._dropped(ws, "ETH")
        self.assertEqual(ws.covered(), set())
        later = time.monotonic() + hl_ws._QUARANTINE_S + 1
        with mock.patch.object(hl_ws.time, "monotonic", lambda: later):
            self.assertEqual(ws.covered(), {"ETH"})
            self._dropped(ws, "ETH")
            self.assertEqual(ws.covered(), set())


class HlCandleNameTests(unittest.TestCase):
    """midhlsignalpath-kcoin-candles: the REST request upper-cased the coin."""

    def setUp(self):
        hl_ws.reset_state()
        self.addCleanup(hl_ws.reset_state)

    def _asked_for(self, coin):
        from src.nadobro.market_data import hl_client

        asked = []

        def post(_url, json, timeout):
            asked.append(json["req"]["coin"])
            raise OSError("no network in tests")
        with mock.patch.object(hl_client.httpx, "post", post):
            hl_client.get_candles_sync(coin)
        return asked[0]

    def test_candles_are_asked_for_by_hyperliquids_name(self):
        for coin, wire in (("KBONK", "kBONK"), ("kpepe", "kPEPE"), ("btc", "BTC"), ("KAS", "KAS")):
            self.assertEqual(self._asked_for(coin), wire)

    def test_a_name_learned_from_the_feed_wins(self):
        hl_ws._dispatch({"channel": "allMids", "data": {"mids": {"kNEW": "1"}}})
        self.assertEqual(self._asked_for("KNEW"), "kNEW")
