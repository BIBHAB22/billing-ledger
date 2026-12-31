-- A line can bill usage from an earlier, already closed month (late events,
-- corrections, retroactive price changes). service_month links it back.
ALTER TABLE invoice_lines ADD COLUMN service_month date;
ALTER TABLE invoice_lines ADD COLUMN kind text NOT NULL DEFAULT 'usage'
  CHECK (kind IN ('usage', 'adjustment', 'manual'));
