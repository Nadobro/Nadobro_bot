# Account loss limits

Two limits per user and network, both **off until an amount is set**.

| Limit | Measures | Ends |
|---|---|---|
| Daily loss (`$` or `%` of the day's opening value) | loss since 00:00 UTC | next 00:00 UTC |
| Total drop (`%`) | drop from the account's highest value since tracking began | `/limits reset` |

**What is measured.** The venue's `portfolio_value` for the whole account. Deposits,
withdrawals and transfers change neither figure: the daily result subtracts them and
the highest value is rescaled with them. What is left includes realized and
unrealized profit, fees and funding from every strategy, copy, Desk plan and manual
trade, so strategies that share an account share the limit.

**What a hit does.** Nothing in the bot opens or adds to a position: strategies run
reduce-only and take their resting entries off the book, copies stop mirroring opens,
Desk entries wait, manual opens and vault deposits are refused. Orders that reduce or
close always pass, and stops and take-profits keep running. A run that has lost its
controller is not rebuilt until the limit clears: its orders are cancelled, and a
hedge's legs or the volume bot's held spot are closed.

With action `close` the bot also stops the network's automation and closes every perp
position, retrying until it is flat (new trades stay blocked until then, also past
midnight). Spot tokens bought by hand or through Desk are not sold. With `pause`,
resting orders the user placed by hand stay on the book.

**Timing.** The account is read every `NADO_LOSS_LIMIT_POLL_SECONDS` (20). The first
reading past a limit blocks new orders; the hit is recorded, announced and acted on
once the loss is still there 40 s later, because a withdrawal shows in the account
value a moment before the archive lists it. A limit is therefore a trigger, not a
guaranteed maximum loss: a fast move can go past it. A withdrawal the archive takes
longer than 40 s to list would read as a loss. If the account cannot be read for
3 minutes, new orders are blocked until it can.

**Setting them.** `/limits daily 50`, `/limits daily 5%`, `/limits drop 10%`,
`/limits action pause|close`, `/limits daily off`, `/limits reset`. Deployment-wide
defaults for users with no setting of their own: `NADO_DAILY_LOSS_LIMIT_USD`,
`NADO_DAILY_LOSS_LIMIT_PCT`, `NADO_MAX_DRAWDOWN_PCT`, `NADO_LOSS_LIMIT_ACTION`.

**Code.** `trading/loss_limits.py` (arithmetic, state in `bot_state`),
`strategy/loss_limit_guard.py` (poller, close-out), `Controller.loss_halt`
(reduce-only contract), `EngineRuntime.tick` (feeds the risk gate).
