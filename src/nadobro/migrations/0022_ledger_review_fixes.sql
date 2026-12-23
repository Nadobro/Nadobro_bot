-- Ledger review fixes (2026-10). Mirrors db.py::init_db, which applies this on
-- boot; additive and idempotent, no row is rewritten or deleted.

-- fill_sync_queue: claim rotation key (never-tried rows first, then least
-- recently tried), so resting limit orders cannot starve newer fills.
ALTER TABLE fill_sync_queue ADD COLUMN IF NOT EXISTS last_attempt_at TIMESTAMPTZ;
