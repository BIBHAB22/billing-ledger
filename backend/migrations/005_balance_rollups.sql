-- Balance on a past date at 10M entries (RESULTS.md, "bottleneck").
--
-- 1. The RLS policy adds "tenant_id = app_tenant()" to every query. tenant_id
--    was not in the balance index, so each matching entry cost a heap fetch
--    and the index-only scan never happened. It is now INCLUDEd.
-- 2. A tenant-wide account (REVENUE, CASH) has millions of entries; summing
--    them per request cannot meet 300 ms however good the index. Sealed
--    monthly sums make the work proportional to one month instead of all
--    history:
--      ledger_rollups       sum of amounts per account, per month recorded
--                           (transaction time) and month effective (valid
--                           time). Append-only, like the ledger it summarises.
--      ledger_rollup_months one row per (tenant, recorded month) that has been
--                           summed. Months are sealed in order, so "sealed
--                           through" is simply the newest row.
--    balance(on D, as known at T) = rollups recorded before B and effective
--    before the month of D, plus entries effective in D's month up to D, plus
--    entries effective earlier but recorded between B and T, where B is the
--    end of the sealed months (at most the start of T's month). See
--    services/ledger.balance. Correctness never depends on how current the
--    rollups are; only speed does.

CREATE INDEX ledger_entries_balance_v2
  ON ledger_entries (account_id, effective_date, recorded_at) INCLUDE (amount, tenant_id);
DROP INDEX ledger_entries_balance_idx;
CREATE INDEX ledger_entries_recorded_idx
  ON ledger_entries (account_id, recorded_at) INCLUDE (effective_date, amount, tenant_id);

CREATE TABLE ledger_rollups (
  tenant_id       uuid NOT NULL,
  account_id      bigint NOT NULL REFERENCES accounts(id),
  recorded_month  date NOT NULL,          -- month of recorded_at, UTC
  effective_month date NOT NULL,          -- month of effective_date
  amount          numeric(20,2) NOT NULL,
  entries         integer NOT NULL,
  PRIMARY KEY (account_id, recorded_month, effective_month)
);

CREATE TABLE ledger_rollup_months (
  tenant_id      uuid NOT NULL,
  recorded_month date NOT NULL CHECK (extract(day FROM recorded_month) = 1),
  entries        bigint NOT NULL,
  sealed_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, recorded_month)
);

CREATE TRIGGER ledger_rollups_append_only BEFORE UPDATE OR DELETE ON ledger_rollups
  FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER ledger_rollup_months_append_only BEFORE UPDATE OR DELETE ON ledger_rollup_months
  FOR EACH ROW EXECUTE FUNCTION forbid_change();

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['ledger_rollups', 'ledger_rollup_months'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %I
                     USING (tenant_id = app_tenant()) WITH CHECK (tenant_id = app_tenant())$p$, t);
  END LOOP;
END $$;

GRANT SELECT, INSERT ON ledger_rollups, ledger_rollup_months TO billing_app;
GRANT SELECT ON ledger_rollups, ledger_rollup_months TO billing_system;
