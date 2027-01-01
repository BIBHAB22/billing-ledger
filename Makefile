SHELL := /bin/bash
COMPOSE ?= docker compose
SEED ?= 42
SIZE ?= small
RUN := $(COMPOSE) run --rm --no-deps migrate

.PHONY: env up down seed load chaos verify test logs ps clean frontend key

SECRETS := DB_OWNER_PASSWORD APP_DB_PASSWORD SYSTEM_DB_PASSWORD PROVIDER_WEBHOOK_SECRET

env: ## Make sure .env holds a random value for every secret (never committed)
	@umask 077; touch .env; for k in $(SECRETS); do \
	  grep -q "^$$k=" .env || { echo "$$k=$$(openssl rand -hex 24)" >> .env; echo "added $$k to .env"; }; \
	done

up: env frontend ## Start the whole system from a clean checkout
	$(COMPOSE) up -d --build --wait
	@echo "UI: http://localhost:$${LB_PORT:-8088}   API: http://localhost:$${LB_PORT:-8088}/api"

frontend:
	@if [ -f frontend/package.json ]; then \
	  docker run --rm -v "$$PWD/frontend:/w" -v billing-ledger-node-modules:/w/node_modules -w /w node:22-alpine \
	    sh -c "npm ci --no-audit --no-fund && npm run build"; \
	else \
	  mkdir -p frontend/dist && echo "<p>UI not built yet</p>" > frontend/dist/index.html; \
	fi

down:
	$(COMPOSE) down

clean: ## Remove containers and all data
	$(COMPOSE) down -v

seed: env ## make seed SEED=42 SIZE=small|medium|large|<entries>  (large = 10M ledger entries)
	$(RUN) python -m scripts.seed --seed $(SEED) --size $(SIZE)

load: env ## Load test against every target; raw output kept in results/raw/
	@mkdir -p results/raw
	set -o pipefail; $(RUN) python -m scripts.load --base-url http://lb/api --seed $(SEED) $(LOAD_ARGS) \
	  | tee results/raw/load-$$(date +%Y%m%d-%H%M%S).txt

chaos: env ## Crash processes at random during real work, then check every rule (CHAOS_ARGS="--duration 300")
	@mkdir -p results/raw
	set -o pipefail; python3 scripts/chaos.py --seed $(SEED) --compose "$(COMPOSE)" $(CHAOS_ARGS) \
	  | tee results/raw/chaos-$$(date +%Y%m%d-%H%M%S).txt

key: env ## make key [TENANT="Quarry Games"] [CREATE=1]: print a new API key (lists tenants without TENANT)
	@$(RUN) python -m scripts.apikey $(if $(TENANT),--tenant "$(TENANT)") $(if $(CREATE),--create) 2>&1 | grep -v "^ Container"

verify: env ## Ledger balances, hash chain intact, matches invoices and payments
	$(RUN) python -m scripts.verify

test: env ## Unit, property and integration tests
	$(RUN) sh -c "python -m scripts.migrate && pytest -q"

logs:
	$(COMPOSE) logs -f --tail=100

ps:
	$(COMPOSE) ps
