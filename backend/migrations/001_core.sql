-- Core schema. Every tenant-owned table carries tenant_id and is protected by
-- row-level security keyed on the transaction-local setting app.tenant_id.
-- The application connects as billing_app, which does not own the tables and
-- cannot bypass RLS, so a query that forgets "WHERE tenant_id = ..." still only
-- sees one tenant's rows.

CREATE OR REPLACE FUNCTION app_tenant() RETURNS uuid
LANGUAGE sql STABLE AS $$
  SELECT nullif(current_setting('app.tenant_id', true), '')::uuid
$$;

CREATE OR REPLACE FUNCTION forbid_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% is append-only: % rejected', TG_TABLE_NAME, TG_OP
    USING ERRCODE = 'insufficient_privilege';
END $$;

------------------------------------------------------------------------------
-- Tenants (client companies) and their API keys
------------------------------------------------------------------------------
CREATE TABLE tenants (
  id              uuid PRIMARY KEY,
  name            text NOT NULL,
  currency        char(3) NOT NULL DEFAULT 'USD',
  fy_start_month  smallint NOT NULL DEFAULT 4 CHECK (fy_start_month BETWEEN 1 AND 12),
  created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_keys (
  key_hash   bytea PRIMARY KEY,           -- sha256 of the key; the key itself is never stored
  tenant_id  uuid NOT NULL REFERENCES tenants(id),
  label      text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now()
);

------------------------------------------------------------------------------
-- Customers of a tenant. Personal data is encrypted with a per-customer key;
-- erasure deletes the key and the ciphertext ("crypto-shredding"). Ledger and
-- invoices only ever reference customer_id, which is a random UUID.
------------------------------------------------------------------------------
CREATE TABLE customers (
  id            uuid PRIMARY KEY,
  tenant_id     uuid NOT NULL REFERENCES tenants(id),
  external_ref  text NOT NULL,            -- tenant's own pseudonymous id, not PII
  pii_cipher    bytea,                    -- NULL after erasure
  erased_at     timestamptz,
  created_at    timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, external_ref)
);

CREATE TABLE customer_keys (
  customer_id uuid PRIMARY KEY REFERENCES customers(id) ON DELETE CASCADE,
  tenant_id   uuid NOT NULL,
  dek         bytea NOT NULL
);

------------------------------------------------------------------------------
-- Usage events. (tenant, event_id, revision) is the idempotency key:
--   same key again            -> duplicate, ignored
--   same event_id, higher rev -> correction, supersedes the lower revision
------------------------------------------------------------------------------
CREATE TABLE usage_events (
  tenant_id     uuid NOT NULL,
  event_id      text NOT NULL,
  revision      integer NOT NULL DEFAULT 0 CHECK (revision >= 0),
  customer_id   uuid NOT NULL,
  meter         text NOT NULL,
  quantity      numeric(20,6) NOT NULL CHECK (quantity >= 0),
  occurred_at   timestamptz NOT NULL,
  received_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
  payload_hash  bytea NOT NULL,
  PRIMARY KEY (tenant_id, event_id, revision)
);
CREATE INDEX usage_events_rating_idx
  ON usage_events (tenant_id, customer_id, meter, occurred_at);
CREATE INDEX usage_events_received_idx ON usage_events (tenant_id, received_at);

------------------------------------------------------------------------------
-- Prices. Bitemporal: effective_from is when the price applies (valid time),
-- recorded_at is when we learned it (transaction time). A retroactive change
-- is a new row with an earlier effective_from and a later recorded_at.
------------------------------------------------------------------------------
CREATE TABLE price_versions (
  id              uuid PRIMARY KEY,
  tenant_id       uuid NOT NULL,
  meter           text NOT NULL,
  effective_from  date NOT NULL,
  recorded_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
  tiers           jsonb NOT NULL,   -- [{"up_to": "1000" | null, "unit_price": "0.0100"}]
  note            text NOT NULL DEFAULT ''
);
CREATE INDEX price_versions_lookup ON price_versions (tenant_id, meter, effective_from, recorded_at);
CREATE TRIGGER price_versions_append_only BEFORE UPDATE OR DELETE ON price_versions
  FOR EACH ROW EXECUTE FUNCTION forbid_change();

------------------------------------------------------------------------------
-- Ledger: double-entry, append-only, hash-chained per tenant.
------------------------------------------------------------------------------
CREATE TABLE accounts (
  id          bigserial PRIMARY KEY,
  tenant_id   uuid NOT NULL,
  code        text NOT NULL,              -- AR, REVENUE, CASH, CUSTOMER_CREDIT, ADJUSTMENTS, SUSPENSE
  customer_id uuid,                       -- per-customer sub-ledger for AR / CUSTOMER_CREDIT
  UNIQUE NULLS NOT DISTINCT (tenant_id, code, customer_id)
);

CREATE TABLE ledger_heads (                -- one row per tenant; locked to append
  tenant_id  uuid PRIMARY KEY,
  seq        bigint NOT NULL,
  hash       bytea NOT NULL
);

CREATE TABLE ledger_transactions (
  tenant_id       uuid NOT NULL,
  seq             bigint NOT NULL,        -- gapless per tenant; a missing seq = deleted entry
  id              uuid NOT NULL UNIQUE,
  idempotency_key text NOT NULL,
  kind            text NOT NULL,          -- invoice, payment, adjustment, refund, ...
  effective_date  date NOT NULL,          -- valid time
  recorded_at     timestamptz NOT NULL,   -- transaction time
  ref_type        text,
  ref_id          text,
  memo            jsonb NOT NULL DEFAULT '{}',
  prev_hash       bytea NOT NULL,
  hash            bytea NOT NULL,
  PRIMARY KEY (tenant_id, seq),
  UNIQUE (tenant_id, idempotency_key)
);

CREATE TABLE ledger_entries (
  tenant_id      uuid NOT NULL,
  txn_seq        bigint NOT NULL,
  line_no        smallint NOT NULL,
  account_id     bigint NOT NULL REFERENCES accounts(id),
  amount         numeric(20,2) NOT NULL CHECK (amount <> 0),  -- debit > 0, credit < 0
  effective_date date NOT NULL,           -- copied from the transaction for index-only scans
  recorded_at    timestamptz NOT NULL,
  PRIMARY KEY (tenant_id, txn_seq, line_no),
  FOREIGN KEY (tenant_id, txn_seq) REFERENCES ledger_transactions (tenant_id, seq)
);
CREATE INDEX ledger_entries_balance_idx
  ON ledger_entries (account_id, effective_date, recorded_at) INCLUDE (amount);

CREATE TRIGGER ledger_transactions_append_only BEFORE UPDATE OR DELETE ON ledger_transactions
  FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE OR DELETE ON ledger_entries
  FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER ledger_transactions_no_truncate BEFORE TRUNCATE ON ledger_transactions
  FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();
CREATE TRIGGER ledger_entries_no_truncate BEFORE TRUNCATE ON ledger_entries
  FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();

-- Every transaction must balance and have at least two lines, checked at commit.
CREATE OR REPLACE FUNCTION check_txn_balanced() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE s numeric; n int;
BEGIN
  SELECT coalesce(sum(amount), 0), count(*) INTO s, n
    FROM ledger_entries WHERE tenant_id = NEW.tenant_id AND txn_seq = NEW.seq;
  IF n < 2 OR s <> 0 THEN
    RAISE EXCEPTION 'ledger transaction %/% unbalanced: % lines, sum %', NEW.tenant_id, NEW.seq, n, s
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER ledger_txn_balanced AFTER INSERT ON ledger_transactions
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_txn_balanced();

------------------------------------------------------------------------------
-- Billing periods and close runs
------------------------------------------------------------------------------
CREATE TABLE periods (
  tenant_id   uuid NOT NULL,
  month       date NOT NULL CHECK (extract(day FROM month) = 1),
  status      text NOT NULL DEFAULT 'open' CHECK (status IN ('open','closing','closed')),
  -- Usage received at or before the cutoff belongs to this period's close;
  -- anything later for this month is carried into the next open period.
  cutoff_at   timestamptz,
  closed_at   timestamptz,
  PRIMARY KEY (tenant_id, month)
);

CREATE TABLE close_runs (
  id            uuid PRIMARY KEY,
  tenant_id     uuid NOT NULL,
  month         date NOT NULL,
  status        text NOT NULL DEFAULT 'running' CHECK (status IN ('running','done','failed')),
  cutoff_at     timestamptz NOT NULL,
  customers_total int NOT NULL DEFAULT 0,
  customers_done  int NOT NULL DEFAULT 0,
  result_hash   bytea,                    -- hash over every invoice produced; recalc must match
  error         text,
  heartbeat_at  timestamptz NOT NULL DEFAULT now(),
  started_at    timestamptz NOT NULL DEFAULT now(),
  finished_at   timestamptz,
  UNIQUE (tenant_id, month)               -- a month is closed exactly once
);

------------------------------------------------------------------------------
-- Invoices. Numbers are gapless per (tenant, financial year): the counter row
-- is incremented in the same transaction that inserts the invoice, so a
-- rollback returns the number.
------------------------------------------------------------------------------
CREATE TABLE invoice_counters (
  tenant_id   uuid NOT NULL,
  fy          integer NOT NULL,
  last_number integer NOT NULL DEFAULT 0,
  PRIMARY KEY (tenant_id, fy)
);

CREATE TABLE invoices (
  id            uuid PRIMARY KEY,
  tenant_id     uuid NOT NULL,
  customer_id   uuid NOT NULL,
  fy            integer NOT NULL,
  number        integer NOT NULL,
  kind          text NOT NULL DEFAULT 'invoice' CHECK (kind IN ('invoice','adjustment')),
  period_month  date,
  adjusts_invoice_id uuid REFERENCES invoices(id),
  currency      char(3) NOT NULL,
  total         numeric(20,2) NOT NULL,
  issued_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
  request_key   text NOT NULL,           -- idempotency key of the request that created it
  close_run_id  uuid REFERENCES close_runs(id),
  UNIQUE (tenant_id, fy, number),
  UNIQUE (tenant_id, request_key)
);
CREATE UNIQUE INDEX invoices_one_per_close ON invoices (close_run_id, customer_id, kind)
  WHERE close_run_id IS NOT NULL;

CREATE TABLE invoice_lines (
  invoice_id      uuid NOT NULL REFERENCES invoices(id),
  line_no         smallint NOT NULL,
  tenant_id       uuid NOT NULL,
  description     text NOT NULL,
  meter           text,
  price_version_id uuid,
  tier_index      smallint,
  quantity        numeric(20,6) NOT NULL,
  unit_price      numeric(20,10) NOT NULL,
  exact_amount    numeric(40,16) NOT NULL,   -- before rounding
  amount          numeric(20,2) NOT NULL,    -- after largest-remainder allocation
  PRIMARY KEY (invoice_id, line_no)
);

-- Which usage events (and how much of each) went into which line: drill-down.
CREATE TABLE invoice_line_usage (
  invoice_id  uuid NOT NULL,
  line_no     smallint NOT NULL,
  tenant_id   uuid NOT NULL,
  event_id    text NOT NULL,
  revision    integer NOT NULL,
  quantity    numeric(20,6) NOT NULL,
  original_month date NOT NULL,             -- differs from period when carried over late
  FOREIGN KEY (invoice_id, line_no) REFERENCES invoice_lines(invoice_id, line_no)
);
CREATE INDEX invoice_line_usage_idx ON invoice_line_usage (invoice_id, line_no);
CREATE INDEX invoice_line_usage_event_idx ON invoice_line_usage (tenant_id, event_id);

CREATE TRIGGER invoices_append_only BEFORE UPDATE OR DELETE ON invoices
  FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER invoice_lines_append_only BEFORE UPDATE OR DELETE ON invoice_lines
  FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER invoice_line_usage_append_only BEFORE UPDATE OR DELETE ON invoice_line_usage
  FOR EACH ROW EXECUTE FUNCTION forbid_change();

------------------------------------------------------------------------------
-- Payments and the provider's notifications
------------------------------------------------------------------------------
CREATE TABLE payments (
  id                  uuid PRIMARY KEY,
  tenant_id           uuid NOT NULL,
  invoice_id          uuid NOT NULL REFERENCES invoices(id),
  amount              numeric(20,2) NOT NULL CHECK (amount > 0),
  currency            char(3) NOT NULL,
  idempotency_key     text NOT NULL,      -- sent to the provider; one key = one charge
  status              text NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending','submitted','unknown','succeeded','failed')),
  provider_charge_id  text,
  attempts            int NOT NULL DEFAULT 0,
  last_error          text,
  version             int NOT NULL DEFAULT 0,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, idempotency_key)
);

CREATE TABLE provider_notifications (
  provider_event_id text PRIMARY KEY,     -- dedupes notifications sent twice
  tenant_id         uuid NOT NULL,
  payment_id        uuid,
  charge_id         text,
  event_type        text NOT NULL,
  event_seq         bigint NOT NULL,      -- provider's per-charge sequence: orders out-of-order delivery
  payload           jsonb NOT NULL,
  received_at       timestamptz NOT NULL DEFAULT now(),
  applied           boolean NOT NULL DEFAULT false
);

------------------------------------------------------------------------------
-- Optimistic concurrency for records people edit in the UI.
------------------------------------------------------------------------------
CREATE TABLE customer_notes (
  customer_id uuid PRIMARY KEY,
  tenant_id   uuid NOT NULL,
  body        text NOT NULL DEFAULT '',
  version     int NOT NULL DEFAULT 0,
  updated_by  text NOT NULL DEFAULT '',
  updated_at  timestamptz NOT NULL DEFAULT now()
);

------------------------------------------------------------------------------
-- Job queue (Postgres SKIP LOCKED). Not tenant-isolated by RLS: only the
-- system role reads it; job handlers then run tenant work as billing_app.
------------------------------------------------------------------------------
CREATE TABLE jobs (
  id          bigserial PRIMARY KEY,
  tenant_id   uuid,
  kind        text NOT NULL,
  dedupe_key  text UNIQUE,
  payload     jsonb NOT NULL DEFAULT '{}',
  run_after   timestamptz NOT NULL DEFAULT now(),
  attempts    int NOT NULL DEFAULT 0,
  locked_by   text,
  locked_until timestamptz,
  done_at     timestamptz,
  last_error  text,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX jobs_ready_idx ON jobs (run_after) WHERE done_at IS NULL;

------------------------------------------------------------------------------
-- Row-level security on every tenant table
------------------------------------------------------------------------------
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['customers','customer_keys','usage_events','price_versions',
    'accounts','ledger_heads','ledger_transactions','ledger_entries','periods','close_runs',
    'invoice_counters','invoices','invoice_lines','invoice_line_usage','payments',
    'provider_notifications','customer_notes']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($p$CREATE POLICY tenant_isolation ON %I
                     USING (tenant_id = app_tenant()) WITH CHECK (tenant_id = app_tenant())$p$, t);
  END LOOP;
END $$;

ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenants FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON tenants USING (id = app_tenant());
