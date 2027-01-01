-- Invoices accepted while the database was down (services/spool.py).
-- One row per spooled request once it has been drained: the invoice it became,
-- or why it was rejected. Written in the same transaction as the invoice, so
-- a crash between issuing and deleting the spool file cannot issue it twice
-- (the invoice's request key catches the replay, and this row already exists).
CREATE TABLE invoice_spool_results (
  tenant_id    uuid NOT NULL,
  ref          text NOT NULL,              -- provisional reference given to the client
  request_key  text NOT NULL,
  status       text NOT NULL CHECK (status IN ('issued', 'rejected')),
  invoice_id   uuid REFERENCES invoices(id),
  detail       text NOT NULL DEFAULT '',
  accepted_at  timestamptz NOT NULL,       -- when the API accepted it into the spool
  drained_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, ref)
);

CREATE TRIGGER invoice_spool_results_append_only BEFORE UPDATE OR DELETE ON invoice_spool_results
  FOR EACH ROW EXECUTE FUNCTION forbid_change();

ALTER TABLE invoice_spool_results ENABLE ROW LEVEL SECURITY;
ALTER TABLE invoice_spool_results FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON invoice_spool_results
  USING (tenant_id = app_tenant()) WITH CHECK (tenant_id = app_tenant());

GRANT SELECT, INSERT ON invoice_spool_results TO billing_app;
GRANT SELECT ON invoice_spool_results TO billing_system;
