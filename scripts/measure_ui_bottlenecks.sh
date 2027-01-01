#!/bin/bash
# Re-measures the two bottlenecks in RESULTS.md ("Other bottlenecks found while
# building the interface"). Needs `make up` and the large seed; Northwind only.
# Usage: scripts/measure_ui_bottlenecks.sh <file holding a Northwind API key> > results/ui-bottlenecks.txt
set -u
K=$(cat "$1"); PORT=$(grep -s "^LB_PORT=" .env | cut -d= -f2); B=http://localhost:${PORT:-8088}/api; T=$(docker compose exec -T db psql -U postgres -d billing -Atc "SELECT id FROM tenants WHERE name = 'Northwind Analytics'")
echo "# UI bottlenecks: raw measurements"
echo "# taken $(date -u '+%Y-%m-%dT%H:%M:%SZ') on $(git rev-parse --short HEAD) (branch $(git branch --show-current)), through nginx on :8088"
echo "# tenant: Northwind Analytics ($T)"
docker compose exec -T db psql -U postgres -d billing -Atc "SELECT 'ledger_transactions: ' || count(*) || ', invoices: ' || (SELECT count(*) FROM invoices WHERE tenant_id='$T') || ', payments: ' || (SELECT count(*) FROM payments WHERE tenant_id='$T') FROM ledger_transactions WHERE tenant_id='$T'"
echo; echo "## 1. Reconciliation: the two queries, as billing_app under row-level security"
for label in "BEFORE (commit 17716b8^): scan by kind" "AFTER (17716b8, current): lookup by idempotency key"; do
  if [[ $label == BEFORE* ]]; then Q="SELECT ref_id FROM ledger_transactions WHERE kind = 'payment'";
  else Q="SELECT ref_id FROM ledger_transactions WHERE tenant_id = '$T' AND idempotency_key = ANY(ARRAY(SELECT 'payment:' || id FROM payments))"; fi
  echo; echo "### $label"; echo "$Q"
  for i in 1 2 3; do
    docker compose exec -T db psql -U postgres -d billing -qAt <<SQL | grep -E "Execution Time|Seq Scan|Index|Buffers" | head -4
BEGIN; SET LOCAL ROLE billing_app; SELECT set_config('app.tenant_id', '$T', true);
EXPLAIN (ANALYZE, BUFFERS) $Q;
ROLLBACK;
SQL
    echo "  --"
  done
done
echo; echo "## 2. GET /v1/reconciliation through the API (current code), 5 runs"
for i in 1 2 3 4 5; do curl -s -o /dev/null -w "  run $i: HTTP %{http_code} in %{time_total}s\n" -H "Authorization: Bearer $K" "$B/v1/reconciliation"; done
echo; echo "## 3. GET /v1/invoices?page=N&page_size=50 through the API, 5 runs each"
LAST=$(curl -s -H "Authorization: Bearer $K" "$B/v1/invoices?page=1&page_size=50" | python3 -c "import sys,json;d=json.load(sys.stdin);print(d['pages'])")
echo "  pages: $LAST"
for P in 1 14000 $LAST; do
  for i in 1 2 3 4 5; do curl -s -o /dev/null -w "  page $P run $i: HTTP %{http_code} in %{time_total}s\n" -H "Authorization: Bearer $K" "$B/v1/invoices?page=$P&page_size=50"; done
done
