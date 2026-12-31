-- billing_app: what the API and tenant-scoped work run as. Subject to RLS.
-- It can never UPDATE or DELETE ledger or invoice rows (the triggers also
-- stop the owner), and only updates the mutable bookkeeping tables.
GRANT USAGE ON SCHEMA public TO billing_app, billing_system;
GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA public TO billing_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO billing_app, billing_system;
GRANT UPDATE ON ledger_heads, periods, close_runs, invoice_counters, payments,
  provider_notifications, customers, customer_notes TO billing_app;
GRANT DELETE ON customer_keys TO billing_app;
REVOKE SELECT ON jobs FROM billing_app;          -- enqueue only; jobs span tenants

-- billing_system: job dispatch, scheduling and verification across tenants.
GRANT SELECT ON ALL TABLES IN SCHEMA public TO billing_system;
GRANT INSERT, UPDATE, DELETE ON jobs TO billing_system;
GRANT INSERT, UPDATE ON periods TO billing_system;
