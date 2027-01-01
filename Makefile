SHELL := /bin/bash
COMPOSE ?= docker compose
SEED ?= 42
SIZE ?= small
RUN := $(COMPOSE) run --rm --no-deps migrate

.PHONY: env up down seed load chaos verify test logs ps clean frontend key \
        dev-venv dev-db dev-api dev-worker dev-provider dev-ui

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

# --- Running the pieces yourself, outside Docker, one per terminal -----------
# Only PostgreSQL stays in Docker. DB_HOST/DB_PORT given here win over .env.
# Ports are unusual on purpose (8000 and 5173 are often taken); override with
# make dev-api DEV_API_PORT=9000 (and the same value for dev-ui / dev-provider).
DEV_API_PORT ?= 8010
DEV_UI_PORT ?= 5180
DEV_PROVIDER_PORT ?= 8110
DEV := DB_HOST=localhost DB_PORT=$${DB_HOST_PORT:-15432} PROVIDER_URL=http://localhost:$(DEV_PROVIDER_PORT)

dev-venv: ## Python 3.12 virtualenv with the backend's packages
	python3.12 -m venv backend/.venv && backend/.venv/bin/pip install -q -r backend/requirements-dev.txt

dev-db: env ## Start only PostgreSQL (Docker) and apply migrations
	$(COMPOSE) up -d --wait db
	cd backend && $(DEV) .venv/bin/python -m scripts.migrate

dev-api: ## API with auto-reload on http://localhost:8010 (docs at /docs)
	cd backend && $(DEV) .venv/bin/uvicorn app.main:app --reload --port $(DEV_API_PORT)

dev-worker: ## A background worker: closes, payments, anchors, spool
	cd backend && $(DEV) WORKER_ID=local .venv/bin/python -m app.worker

dev-provider: ## The simulated payment provider on :8110 (only needed for payments)
	cd backend && set -a && . ../.env && set +a && PROVIDER_DB=./provider-dev.sqlite3 \
	  WEBHOOK_URL=http://localhost:$(DEV_API_PORT)/webhooks/provider \
	  .venv/bin/uvicorn provider.app:app --port $(DEV_PROVIDER_PORT)

dev-ui: ## React dev server with hot reload on http://localhost:5180, talking to dev-api
	cd frontend && npm install --no-audit --no-fund && \
	  API_TARGET=http://localhost:$(DEV_API_PORT) npx vite --port $(DEV_UI_PORT) --strictPort
