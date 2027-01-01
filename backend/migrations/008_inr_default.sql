-- The brief names no currency; this project bills in Indian rupees by
-- default. Each tenant still has its own currency, and existing tenants keep
-- theirs: their invoices were issued in it and cannot change.
ALTER TABLE tenants ALTER COLUMN currency SET DEFAULT 'INR';
