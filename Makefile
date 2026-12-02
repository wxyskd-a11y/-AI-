COMPOSE ?= docker compose

.PHONY: up down test lint
up:
	$(COMPOSE) up --build --detach --wait --wait-timeout 300

down:
	$(COMPOSE) down

test:
	$(COMPOSE) run --rm --no-deps --build drama-api python -m pytest

lint:
	$(COMPOSE) run --rm --no-deps --build drama-api python -m ruff check .
	$(COMPOSE) run --rm --no-deps drama-api python -m ruff format --check .
