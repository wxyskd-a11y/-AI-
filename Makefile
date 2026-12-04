COMPOSE ?= docker compose

.PHONY: up down test lint fixtures smoke smoke-live smoke-m2 smoke-m3 smoke-m4 smoke-m5 smoke-m6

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

# Real local Postgres and MinIO with offline fixture text and mock voices.
smoke-m2:
	$(COMPOSE) exec -T -e RUN_M2_SMOKE=1 drama-api python scripts/smoke_m2.py

# Real local Postgres and MinIO with fan-mode fixture text, ref upload, and mock images.
smoke-m3:
	$(COMPOSE) exec -T -e RUN_M3_SMOKE=1 drama-api python scripts/smoke_m3.py

# Real FFmpeg/MinIO and Postgres with offline text and mock media.
smoke-m4:
	$(COMPOSE) exec -T -e RUN_M4_SMOKE=1 drama-api python scripts/smoke_m4.py

# Real Postgres, FFmpeg and MinIO with mock key-shot clips.
smoke-m5:
	$(COMPOSE) exec -T -e RUN_M5_SMOKE=1 drama-api python scripts/smoke_m5.py

# Real Postgres, MinIO and FFmpeg M6 three-stage hard-rule review + manual approval.
smoke-m6:
	$(COMPOSE) exec -T -e RUN_M6_SMOKE=1 drama-api python scripts/smoke_m6.py

# Same flow against the real DeepSeek endpoint. Costs money; needs a key.
smoke-live:
	$(COMPOSE) run --rm --build -e RUN_LIVE=1 drama-api python scripts/smoke_m1.py --pg
