-- A resumed close used to re-plan every customer from the first one to rebuild
-- the run's result hash, so a crash at customer N cost N customers of work
-- before progress moved again (make chaos: a close stalled for 114 s).
-- Each customer's digest is now stored in the same transaction as its invoice
-- and the progress counter, so a resumed close starts at customers_done + 1
-- and builds the result hash from these rows. recalculate() still re-derives
-- every digest from the frozen inputs and compares, so a wrong row is caught.
CREATE TABLE close_run_items (
  run_id      uuid NOT NULL REFERENCES close_runs(id),
  customer_id uuid NOT NULL,
  tenant_id   uuid NOT NULL,
  digest      jsonb NOT NULL,
  PRIMARY KEY (run_id, customer_id)
);

CREATE TRIGGER close_run_items_append_only BEFORE UPDATE OR DELETE ON close_run_items
  FOR EACH ROW EXECUTE FUNCTION forbid_change();

ALTER TABLE close_run_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE close_run_items FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON close_run_items
  USING (tenant_id = app_tenant()) WITH CHECK (tenant_id = app_tenant());

GRANT SELECT, INSERT ON close_run_items TO billing_app;
GRANT SELECT ON close_run_items TO billing_system;
