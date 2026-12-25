"""The design the owner approved on 2026-12-24, screen by screen. Change it only with their approval."""
ROWS = [
("Every result arrives as a card", [
 ("r_bot", "You stop the bot", """**+$1.37 after $0.69 in fees** · BTC Grid
⚪ Market Maker stopped by you

Its orders are cancelled and its position is closed. Your ETH and SOL positions are still open.""",
  ["Trades|Set up again", "Home"], "bot_win"),
 ("r_sl", "The bot hits its stop loss", """**−$5.08 after $0.51 in fees** · BTC Grid
⚪ Market Maker stopped, stop loss reached

Your stop loss was −$5.00. The position closed at the market price, $0.08 further down.

Its orders are cancelled. It stays off until you start it.""",
  ["See the trades", "Set up again|Home"], "bot_sl"),
 ("r_trade", "You close a trade", """**+$9.14 after $0.86 in fees** · ETH long closed

Your ETH stop loss is cancelled too.""",
  ["History|Trade", "Home"], "trade_win"),
 ("r_copy", "A copied trade closes", """**+$6.10 after $0.29 in fees** · SOL copy closed

0x4b1d…77e0 closed SOL, so yours closed too. Still copying.""",
  ["Copy trading|History", "Home"], "copy"),
 ("r_volume", "Volume reaches its target", """**$10,080 traded for $3.12** · BTC spot
⚪ Volume finished, target reached

Everything it bought is sold.""",
  ["Trades|Set up again", "Home"], "volume"),
 ("r_history", "A trade opened from History", """**−$2.41 after $0.42 in fees** · BTC short
Opened 08:53, closed 09:41""",
  ["Newer|Older", "Close this card"], "trade_short"),
 ("r_test", "The same card on Testnet", """**+$9.14 after $0.86 in fees** · ETH long closed
Testnet, not real money

Your ETH stop loss is cancelled too.""",
  ["History|Trade", "Home"], "testnet"),
]),
("First ten minutes", [
 ("welcome", "First message", """`long ETH $200 5x` is a whole order here: a $200 ETH position, shown to you before it is sent. Or run a bot: you choose the amount and the stop loss.

|Your money stays **on Nado**. Nadobro can trade it, not withdraw it
|This is **Mainnet**, real money. You can lose it""",
  ["Connect my Nado account {blue}", "Use test money|Language"], "welcome"),
 ("connect1", "Connect, step 1", """**Send the wallet address you use on Nado**
Step 1 of 2 · Mainnet

Paste it here. It starts with 0x and is public. Never send anyone a password or a recovery phrase, not even here.

No Nado account yet? Open Nado, connect a wallet and add USDT0, the dollar coin Nado uses.""",
  ["Open Nado", "Back"]),
 ("connect2", "Connect, step 2", """**Save this trading key on Nado**
Step 2 of 2 · 0x7a3f…91c2 · Mainnet

`9c2e47b1…(full key here)…d08841af`

|1  Copy the key
|2  On Nado: Settings, 1-Click Trading, Advanced
|3  Paste it, switch it on, save
|4  Confirm in your wallet

Keep it private. Anyone who has it can trade your account, but not withdraw. It leaves this chat when you are connected.""",
  ["Copy key|Open Nado", "I have saved it {blue}", "Finish later"]),
 ("connect_failed", "Key not found", """**Nado does not show this key yet**
🔴 Needs you · Mainnet

Check two things for 0x7a3f…91c2: that you pressed save on Nado, and that you confirmed in your wallet. Your key is still the same.""",
  ["Check again {blue}", "Copy key|Open Nado", "Change address"]),
 ("home_idle", "Home, nothing running", """**$1,240.50** in your account · Mainnet

No positions open. No bot running.

Type an order, like `long ETH $200 5x`. Or open Market Maker, a bot that places buy and sell orders for you. You see its stop loss before it starts.

_Updated 11:05_""",
  ["Market Maker {blue}", "Trade|Portfolio", "Other bots|More"]),
]),
("Every day", [
 ("home_running", "Home, bot running", """**$1,247.32** in your account · Mainnet

🟢 **Market Maker running** · BTC Grid
|**+$1.42** after fees
|Stop loss −$5.00, about **$6.42** away

**Your positions**, before fees
|ETH long  **+$10.00**
|SOL short  **−$4.00**, no stop loss

_Updated 14:32_""",
  ["Open bot {blue}|Stop bot {red}", "ETH +$10.00|SOL: set stop loss", "Trade|Portfolio", "Other bots|More", "Refresh"]),
 ("running", "The bot, running", """**+$1.42 after fees** · BTC Grid
🟢 Running for 3h 12m · Mainnet

−$5.00 ──────────┼──●
Stop loss −$5.00, about **$6.42** away.

|Holding  **0.0012 BTC** long, $120.00
|Open orders  **4**
|Volume  **$2,560**, fees $0.64

_Updated 14:32_""",
  ["Stop loss: 5%|Trades", "Stop bot {red}", "Refresh|Home"]),
 ("waiting", "The bot, waiting", """**No trend, so no orders yet**
BTC Reverse Grid
🟡 Waiting for 24m · Mainnet

|**$0.00** after fees, stop loss −$5.00
|Holding  **nothing**

Reverse Grid places orders only when BTC moves clearly in one direction. Until then it waits, and nothing needs fixing.

_Updated 14:32_""",
  ["Stop loss: 5%|Trades", "Stop bot {red}", "Refresh|Home"]),
 ("stop", "Stop, one check", """**Stop Market Maker?** · Mainnet

|Cancels  all its BTC orders
|Closes  **0.0012 BTC**, about $120.00
|You end at  about **+$1.37** after fees

It closes at the market price, so the last cents can move. Your ETH and SOL positions stay open.

_Updated 14:32_""",
  ["Stop and close {red}", "Keep running"]),
 ("stopping", "Right after the tap", """**Closing 0.0012 BTC** · Mainnet
🟡 Market Maker stopping

Its orders are cancelled first, then the position is closed. Your result comes to this chat when Nado confirms. You can leave now.""",
  ["Home"]),
]),
("Market Maker, five choices", [
 ("mm", "Start here", """**$500 in orders, stop loss −$5.00**
Market Maker · Grid · Mainnet

Buys below the price and sells above it. Grid suits a price that moves sideways. It loses when the price runs one way.

|Needs  **$132** free: $100 margin, $32 kept aside
|Free to use  **$1,240.50**

_BTC $100,000 · updated 11:12_""",
  ["Market: BTC|Mode: Grid", "Margin: $100|Leverage: 5x", "Stop loss: 5%|Advanced", "Review {blue}", "Home"]),
 ("mode", "Mode", """**What is BTC doing?**
Mode · Market Maker · Mainnet

|**Grid**  moving sideways
|**Mid**  hardly moving. Trades the most
|**Reverse Grid**  running one way. Waits until it does
|**Dynamic Grid**  not sure. Switches between the two grids

Margin, leverage and stop loss stay as you set them.""",
  ["✓ Grid|Mid", "Reverse Grid|Dynamic Grid", "Back"]),
 ("margin", "Margin", """**How much of your $1,240.50 may the bot use?**
Margin · Market Maker · Mainnet

|$100 at 5x  up to **$500** in orders
|Stop loss at 5%  **−$5.00**

Tap an amount, or type one from $40 to $939.""",
  ["$50|✓ $100", "$250|$500", "Back"]),
 ("advanced", "Advanced", """**You can skip this page** · Mainnet
Advanced · Market Maker, Grid

|Order gap  **automatic**, 0.068% or wider
|Take profit  **off**
|Time limit  **off**
|Holds at most  about **$150**""",
  ["Order gap: Auto", "Take profit: Off|Time limit: Off", "Back"]),
 ("review", "Review and start", """**Start a Grid on BTC?** · Mainnet
Real money

|Margin  **$100** at 5x, up to $500 in orders
|Stop loss  **−$5.00** after fees
|Take profit  **off**
|Fees  **0.02% to 0.04%** of each trade, Nadobro's 0.01% included

At the stop loss it cancels its orders and closes at the market price. In a fast market you can lose more than $5.00.

If Nadobro restarts, the bot stops and its position stays open. You get a message.

_Updated 11:20_""",
  ["Start with real money {green}", "Change"]),
 ("refusal", "Too little balance", """**Not enough free for this setup** · Mainnet
Market Maker · BTC Grid

|Needs  **$132** free: $100 margin, $32 kept aside
|Free to use  **$60.00**

It fits with $45 margin: up to $225 in orders, stop loss −$2.25.""",
  ["Use $45 margin {blue}", "Add funds on Nado", "Back"]),
]),
("Trading by hand", [
 ("ticket", "Trade ticket", """**ETH $4,000.00** · Mainnet

Long earns when ETH rises. Short earns when it falls.

|Position  **$300** (0.075 ETH)
|Stop loss  **$3,733**, about −$20.26 after fees
|Take profit  **off**
|Free to use  **$1,217.92**

_Updated 14:19_""",
  ["✓ Long|Short", "Market: ETH|Price: now", "Margin: $100|Leverage: 3x", "Stop loss: 20%|Take profit: Off", "Review {blue}", "Home"]),
 ("confirm", "Trade review, 10x chosen", """**Buy 0.25 ETH?** · Mainnet
Real money · ETH long at 10x

|Position  **$1,000**, margin $100
|Price  about **$4,000.00**
|You pay at most  **$4,040.00** per ETH
|Stop loss  **$3,920**, about −$20.85 after fees
|Fee  about **$0.43**, Nadobro's $0.10 included

Nadobro watches the stop loss, so it works only while Nadobro is online.

_Updated 14:20_""",
  ["Open ETH long {green}", "Change|Cancel"]),
 ("n_open", "The order fills", """**Bought 0.25 ETH at $4,000.00** · Mainnet

Your stop loss is set at **$3,920**, about −$20.85 after fees.""",
  ["View position {blue}", "Home"]),
 ("n_fill", "An order fills without a stop loss", """**Bought 0.25 ETH at $4,000.00** · Mainnet

Your ETH long is **$1,000** and has **no stop loss**.""",
  ["Set a stop loss {blue}", "View position"]),
 ("position", "One position", """**ETH long, +$10.00** · Mainnet
Close now and you keep about **+$9.14** after fees.

|**$4,040.00**  price now
|**$4,000.00**  you bought 0.25 ETH
|**$3,920.00**  stop loss, about −$20.85

No take profit set.

_Updated 14:32_""",
  ["Stop loss|Take profit", "Close half {red}|Close all {red}", "Refresh|Portfolio|Home"]),
 ("sl", "Set a stop loss", """**Where should ETH close?** · Mainnet
Stop loss · ETH long, now $4,040.00

|At  **$3,920**
|You lose  about **$20.85** after fees

Tap one, or type a price like 3900 or a percent like 15%. Percent means how much of your $100 margin you can lose, before fees.""",
  ["10%|✓ 20%", "At entry price|No stop loss", "Save $3,920 {blue}", "Back"]),
 ("close", "Close, one check", """**Close your ETH long?** · Mainnet

|Closes  **0.25 ETH**, about $1,010.00
|You end at  about **+$9.14** after fees
|Also cancels  its stop loss and all ETH orders

It closes at the market price.

_Updated 14:32_""",
  ["Close now {red}", "Keep it"]),
]),
("Other bots", [
 ("bots", "Other bots", """**What do you want it to do?** · Mainnet

|**Volume**  trades back and forth to build volume. You pay for it in fees
|**Delta Neutral**  buys a coin and shorts the same amount, to earn funding
|**Copy trading**  repeats another trader's moves

One bot at a time. Copy trading can run beside it.""",
  ["Volume|Delta Neutral", "Copy trading", "Home"]),
 ("volume", "Volume", """**$10,000 of volume for $1.80 to $7.20**
Volume · BTC spot · Mainnet

Slow waits for a better price and costs less. Fast trades at once.

|Stop loss  **−$10.00**
|Free to use  **$1,240.50**""",
  ["Market: BTC|Speed: Slow", "Per order: $120|Target: $10,000", "Stop loss: $10", "Review {blue}", "Home"]),
 ("consent", "Volume, the costs", """**Pay about $1.80 to $7.20 for this?**
Real money · Mainnet

|Volume  **$10,000** on BTC spot
|If orders wait to fill  about **$1.80**
|If they trade at once  about **$7.20**
|Nadobro's part  **$1.00**, already included
|Stop loss  **−$10.00**

These costs include fees and the price gap. The gap moves, so the real cost can be higher.

_Updated 11:20_""",
  ["Agree and start {green}", "Change"]),
 ("dn", "Delta Neutral", """**About +$0.35 after 24h, if funding stays the same**
Delta Neutral · ETH · Mainnet

Buys ETH and shorts the same amount, so a price move mostly cancels out. What is left is funding, a payment between traders.

|Funding in 24h  about **+$1.50** at today's rate
|Fees and price gap  about **−$1.15**

No stop loss. It closes both sides after 24h, or earlier if funding turns against you. If Nadobro restarts, both sides stay open.""",
  ["Market: ETH|Per side: $500", "Time limit: 24h|Repeat: Off", "Review {blue}", "Home"]),
 ("copy_who", "Choose a trader", """**Whose trades do you want to copy?**
Copy trading · Mainnet

Pick one from the list, or send a trader's Nado wallet address. It starts with 0x. You set your limits next.""",
  ["Top traders {blue}", "Back"]),
 ("copy", "Copy a trader", """**Copy 0x4b1d…77e0?** · Mainnet
Real money

|Total  up to **$500**
|Per trade  up to **$50** margin, 10x at most
|Stop loss  **−$100.00**

It opens and closes trades without asking you.

If Nadobro restarts, copying pauses. Open copies stay open, and only your stop loss or take profit closes them until you resume. You get a message.""",
  ["Total: $500|Per trade: $50", "Leverage: 10x|Stop loss: $100", "Start with real money {green}", "Back"]),
 ("copy_running", "Copying", """**+$12.80 after fees** · Copy trading
🟢 Running for 2d 4h · Mainnet

−$100.00 ──────────┼─●
Stop loss −$100.00, about **$112.80** away.

|Trader  0x4b1d…77e0
|Open positions  **1**

_Updated 08:30_""",
  ["Trades|Settings", "Stop copying {red}", "Refresh|Home"]),
]),
("Portfolio", [
 ("portfolio", "Portfolio", """**$1,247.32** in your account · Mainnet
$1,023.32 of it free to use

**Open now**, positions before fees
|Market Maker  **+$1.42** after fees
|ETH long  **+$10.00**, stop loss $3,920
|SOL short  **−$4.00**, no stop loss

**Closed in the last 24 hours**
|**+$16.19** after $2.11 in fees

_Updated 14:32_""",
  ["✓ 24h|7d|30d|All", "ETH +$10.00|SOL −$4.00", "History|Orders", "Close all positions {red}", "Refresh|Home"]),
 ("history", "History", """**+$16.19 in the last 24 hours** · Mainnet
After fees. Tap one to see its card.

|1  ETH long  **+$12.50**, held 6h 30m
|2  BTC short  **−$2.41**, held 48m
|3  SOL long  **+$6.10**, held 2h 5m""",
  ["✓ Trades|Bots", "1  ETH|2  BTC|3  SOL", "Older", "Back"]),
 ("close_all", "Close all positions", """**Close all your positions?** · Mainnet

|Market Maker  stops at about **+$1.37**
|ETH long  about **+$9.14**
|SOL short  about **−$4.35**
|Also cancels  all open orders

It closes at the market price. Coins you hold on spot are not sold.

_Updated 14:32_""",
  ["Close all now {red}", "Keep them"]),
 ("more", "More", """**0x7a3f…91c2 is connected** · Mainnet

Price limit: a new trade is not sent if the price moves more than 1% from the one you saw.""",
  ["Wallet|Alerts: 2", "Vault|Invite friends", "Network: Mainnet|Language: English", "Result cards: All|Price limit: 1%", "Help|Home"]),
 ("network", "Switch network", """**Switch to test money?**
From Mainnet, real money, to Testnet

|Stops  **Market Maker**
|Closes  **0.0012 BTC**, about $120.00

Your ETH and SOL positions stay open on Mainnet. Your ETH stop loss keeps working there. The bot stays off when you switch back.""",
  ["Stop and switch {red}", "Stay on Mainnet"]),
]),
("When something goes wrong", [
 ("n_restart", "After a restart", """**No bot is watching your BTC** · Mainnet
🔴 Needs you · Market Maker has stopped

|Still open  **0.0012 BTC** long, $120.00
|Stop loss  **none**
|Bot orders  cancelled

Nadobro restarted, and a restart never starts a bot for you. To run a bot on BTC again, close this first.""",
  ["Set a stop loss {blue}|Close position {red}", "View position|Home"]),
 ("stop_open", "A stop Nado did not confirm", """**0.0012 BTC may still be open** · Mainnet
🔴 Needs you · Market Maker has stopped

|Position closed  **not confirmed**
|Orders cancelled  **yes**

Nado did not answer in time. Checking again is safe: it only reads.""",
  ["Check again {blue}", "Close position {red}|Open Nado", "Home"]),
 ("order_unknown", "An order Nado did not confirm", """**Your ETH order may have opened**
🔴 Needs you · Mainnet

|Asked for  **0.25 ETH** long
|Stop loss  **not set yet**

Nado did not answer. Do not send it again before you check.""",
  ["Check again {blue}", "Portfolio|Open Nado"]),
 ("price_moved", "The price moved", """**ETH moved, so nothing was bought**
Mainnet

|You pay at most  **$4,040.00**
|ETH now  **$4,065.00**""",
  ["Review at the new price {blue}", "Cancel"]),
 ("shared", "The bot is on that market", """**Market Maker is trading BTC** · Mainnet

Nado keeps one BTC position per account. Your trade would change what the bot holds, so it was not sent.""",
  ["Choose another market {blue}", "Open bot|Back"]),
 ("slow", "Nado is not answering", """**+$1.42 after fees** · BTC Grid
🟡 Waiting for Nado · Mainnet
Market Maker is on. These figures are from 14:28.

−$5.00 ──────────┼──●
Stop loss −$5.00. The bot may not be able to close until Nado answers.

|Holding  **0.0012 BTC** long, $120.00
|Open orders  **4**""",
  ["Stop loss: 5%|Trades", "Stop bot {red}", "Refresh|Home"]),
]),
]

APPROVED = {sid: (text, buttons) for _, screens in ROWS for sid, _, text, buttons, *_ in screens}
