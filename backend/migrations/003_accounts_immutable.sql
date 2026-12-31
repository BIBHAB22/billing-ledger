-- Account rows give entries their meaning; remapping one would silently change
-- history, so they are append-only too.
CREATE TRIGGER accounts_append_only BEFORE UPDATE OR DELETE ON accounts
  FOR EACH ROW EXECUTE FUNCTION forbid_change();
