SHELL := /bin/bash
COMPOSE ?= docker compose
SEED ?= 42
SIZE ?= small
RUN := $(COMPOSE) run --rm --no-deps -e OWNER_DATABASE_URL=postgresql://postgres:postgres@db:5432/billing migrate

.PHONY: up down seed load chaos verify test logs ps clean frontend

up: frontend ## Start the whole system from a clean checkout
	$(COMPOSE) up -d --build --wait
	@echo "UI: http://localhost:8080   API: http://localhost:8080/api"

frontend:
	@if [ ! -f frontend/dist/index.html ]; then \
	  docker run --rm -v "$$PWD/frontend:/w" -w /w node:22-alpine sh -c "npm ci && npm run build"; \
	fi

down:
	$(COMPOSE) down

clean: ## Remove containers and all data
	$(COMPOSE) down -v

seed: ## make seed SEED=42 SIZE=small|medium|large|<entries>
	$(RUN) python -m scripts.seed --seed $(SEED) --size $(SIZE)

load: ## Load test against every target
	$(RUN) python -m scripts.load --base-url http://lb/api

chaos: ## Kill processes at random during load, then check every rule
	python3 scripts/chaos.py --seed $(SEED)

verify: ## Ledger balances, hash chain intact, matches invoices and payments
	$(RUN) python -m scripts.verify

test: ## Unit, property and integration tests
	$(RUN) sh -c "python -m scripts.migrate && pytest -q"

logs:
	$(COMPOSE) logs -f --tail=100

ps:
	$(COMPOSE) ps
