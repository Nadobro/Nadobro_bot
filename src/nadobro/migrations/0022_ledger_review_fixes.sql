-- Ledger review fixes (2026-10). Mirrors db.py::init_db, which applies this on
-- boot; additive and idempotent, no row is rewritten or deleted.

-- fill_sync_queue: claim rotation key (never-tried rows first, then least
-- recently tried), so resting limit orders cannot starve newer fills.
ALTER TABLE fill_sync_queue ADD COLUMN IF NOT EXISTS last_attempt_at TIMESTAMPTZ;

-- Base size already credited to the user's volume and referrer. It used to be
-- read off the trade row's fill_size, which the venue sync writes as well.
ALTER TABLE fill_sync_queue ADD COLUMN IF NOT EXISTS credited_fill_size DOUBLE PRECISION;

-- Fill dedupe key: one match_orders transaction settles both sides under one
-- submission_idx, so a globally unique submission_idx dropped the second side's
-- fill. Every row the old index allowed satisfies the new one.
CREATE UNIQUE INDEX IF NOT EXISTS trades_mainnet_user_submission_idx
  ON trades_mainnet (user_id, submission_idx, COALESCE(order_digest, ''))
  WHERE submission_idx IS NOT NULL;
DROP INDEX IF EXISTS trades_mainnet_submission_idx;
CREATE UNIQUE INDEX IF NOT EXISTS trades_testnet_user_submission_idx
  ON trades_testnet (user_id, submission_idx, COALESCE(order_digest, ''))
  WHERE submission_idx IS NOT NULL;
DROP INDEX IF EXISTS trades_testnet_submission_idx;

-- When a venue position window's realized PnL happened, so a change to a
-- long-held position no longer moves all its past profit into "24h".
CREATE TABLE IF NOT EXISTS venue_pnl_bookings (
    venue_position_id BIGINT NOT NULL REFERENCES venue_positions(id) ON DELETE CASCADE,
    hour TIMESTAMPTZ NOT NULL,
    booked_at TIMESTAMPTZ NOT NULL,
    pnl NUMERIC(38,18) NOT NULL,
    PRIMARY KEY (venue_position_id, hour)
);

-- Wallet of each row (a user can link another wallet later). NULL = written
-- before the column existed; such rows stay visible.
ALTER TABLE trades_mainnet ADD COLUMN IF NOT EXISTS subaccount TEXT;
ALTER TABLE trades_testnet ADD COLUMN IF NOT EXISTS subaccount TEXT;
ALTER TABLE strategy_sessions ADD COLUMN IF NOT EXISTS subaccount TEXT;
ALTER TABLE positions ADD COLUMN IF NOT EXISTS subaccount TEXT;
