COMPOSE ?= docker compose

.PHONY: up down test lint fixtures smoke smoke-live

up:
	$(COMPOSE) up --build --detach --wait --wait-timeout 300

down:
	$(COMPOSE) down

test:
	$(COMPOSE) run --rm --no-deps --build drama-api python -m pytest

lint:
	$(COMPOSE) run --rm --no-deps --build drama-api python -m ruff check .
	$(COMPOSE) run --rm --no-deps drama-api python -m ruff format --check .

# Regenerate the recorded DeepSeek responses used by the offline test suite.
fixtures:
	$(COMPOSE) run --rm --no-deps --build drama-api python tests/fixtures/build_deepseek_fixtures.py

# Replay the fixtures end to end into Postgres. No network, no API key.
smoke:
	$(COMPOSE) run --rm --build drama-api python scripts/smoke_m1.py --pg

# Same flow against the real DeepSeek endpoint. Costs money; needs a key.
smoke-live:
	$(COMPOSE) run --rm --build -e RUN_LIVE=1 drama-api python scripts/smoke_m1.py --pg
