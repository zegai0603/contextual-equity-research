.PHONY: health-notifier install hooks ci ci-full ci-plan test test-all test-failed frontend-test lint typecheck build schema-check contracts contracts-generate source-identity verify api web dev rebuild repair dagster migrate up down status run-hourly run-daily docker-local-dry-run docker-local-clean docker-storage bootstrap paper-status paper-stop paper-resume paper-sync paper-cancel server-deploy server-env server-push server-push-install server-status server-stop server-check

install: hooks
	uv sync --all-groups
	cd apps/web && npm ci

# Local CI replaces GitHub Actions (scripts/local_ci.py): `make ci` checks what the branch changed
# since origin/main, `make ci-full` checks everything with the slow tests, `make ci-plan` prints
# what `make ci` would run. `make hooks` runs `make ci` before each push.
hooks:
	git config core.hooksPath .githooks

ci:
	python3 scripts/local_ci.py

ci-full:
	python3 scripts/local_ci.py --full

ci-plan:
	python3 scripts/local_ci.py --plan

# Half the cores by default (scripts/local_ci.py does the same); override with PYTEST_WORKERS.
PYTEST_WORKERS ?= 4
PYTEST = nice -n 10 uv run pytest -n $(PYTEST_WORKERS)

test:
	$(PYTEST) -m "not slow"

test-all:
	$(PYTEST)

# Rerun only the tests that failed last time.
test-failed:
	$(PYTEST) --lf

frontend-test: build
	cd apps/web && npm run test:components
	cd apps/web && npm run test:e2e

lint:
	uv run ruff check src tests scripts
	cd apps/web && npm run lint

typecheck:
	uv run mypy src/quant_research

build:
	cd apps/web && npm run build

schema-check:
	uv run alembic check

contracts:
	uv run python -m quant_research.api.openapi_contract --check apps/web/openapi.json
	cd apps/web && npm run api:types:check

contracts-generate:
	uv run python -m quant_research.api.openapi_contract --output apps/web/openapi.json
	cd apps/web && npm run api:types

source-identity:
	uv run python scripts/release_identity.py fingerprint

verify: contracts lint typecheck test-all frontend-test schema-check
	uv run dagster definitions validate -m quant_research.orchestration.definitions
	docker compose config --quiet

migrate:
	uv run alembic upgrade head

api:
	uv run uvicorn quant_research.api.main:app --reload --port 8000

web:
	cd apps/web && npm run dev

dagster:
	uv run dagster dev -m quant_research.orchestration.definitions

dev:
	docker compose up

up:
	docker compose up -d

# Start retained images; data recovery remains the separately named bootstrap target.
repair:
	docker compose up -d --no-build
	curl --fail --silent --show-error --retry 20 --retry-connrefused --retry-delay 3 --output /dev/null http://localhost:8000/startup
	$(MAKE) status

rebuild:
	@test -n "$(SERVICES)" || (echo 'Select affected services: make rebuild SERVICES="api dagster-code"' >&2; exit 2)
	uv run python scripts/deploy_services.py $(SERVICES)
	$(MAKE) docker-local-clean

down:
	docker compose down

# macOS: a notification whenever /health gains or clears an attention item (checked every 15 min).
health-notifier:
	uv run python scripts/health_notify.py --install

status:
	docker compose ps
	curl --fail --silent --show-error http://localhost:8000/health

run-hourly:
	docker compose exec -T dagster-code dagster job execute -m quant_research.orchestration.definitions -j hourly_ingestion_job

run-daily:
	docker compose exec -T dagster-code dagster job execute -m quant_research.orchestration.definitions -j daily_research_job

docker-local-dry-run:
	python3 scripts/cleanup_contextual_docker.py

docker-local-clean:
	python3 scripts/cleanup_contextual_docker.py --apply

docker-storage:
	docker system df

bootstrap: up run-hourly run-daily status

# Append-only paper kill switch; needs only the database (falls back to the worker container).
PAPER_CONTROL = python -m quant_research.paper_control

paper-status:
	docker compose exec -T api $(PAPER_CONTROL) status || docker compose exec -T dagster-code $(PAPER_CONTROL) status

paper-stop:
	docker compose exec -T api $(PAPER_CONTROL) disable --reason "$(or $(REASON),manual kill switch)" || docker compose exec -T dagster-code $(PAPER_CONTROL) disable --reason "$(or $(REASON),manual kill switch)"

paper-resume:
	@test -n "$(REASON)" || (echo 'make paper-resume REASON="why it is safe to resume"' >&2; exit 2)
	docker compose exec -T api $(PAPER_CONTROL) enable --reason "$(REASON)" --confirm "ENABLE PAPER EXECUTION"

paper-sync:
	docker compose exec -T dagster-code $(PAPER_CONTROL) portfolio-sync

paper-cancel:
	@test -n "$(ID)" -a -n "$(CONFIRM)" || (echo 'make paper-cancel ID=<execution id> CONFIRM="CANCEL <TICKER> PAPER"' >&2; exit 2)
	docker compose exec -T dagster-code $(PAPER_CONTROL) cancel "$(ID)" --confirm "$(CONFIRM)"

# Strategy server (docs/operations.md, "Strategy server"): the strategy layers run on a droplet.
# SERVER is an ~/.ssh/config host for the droplet's `contextual` user.
SERVER ?= contextual-server
SERVER_COMPOSE = docker compose -f docker-compose.yml -f deploy/strategy-server/compose.yml
SERVER_ENV_KEYS = SEC_USER_AGENT|ALPHA_VANTAGE_API_KEY|ALPACA_API_KEY|ALPACA_API_SECRET

# Ships committed code (without tests/, which no image copies), migrates, restarts the console
# and installs the crontab. Refused while the trading runs in deploy/strategy-server/crontab fire,
# because the tree is replaced in place and a cron run landing mid-copy would find no script.
# Ends with server-check.
# The build names every service the deploy runs that has its own `build:`: each keeps its own
# image, so one left out runs code from the day it was last built (a stale migrate reported
# success at an old head on 2026-12-14). The check after the migration stops the deploy when the
# database is not at the head the new api image carries.
server-deploy:
	@test -z "$$(git status --porcelain)" || (echo 'commit first: the server runs committed code only' >&2; exit 2)
	@now=$$(TZ=America/New_York date +%u%H%M); hm=$${now#?}; test "$$now" -ge 60000 -o "$$hm" -lt 0830 -o \( "$$hm" -ge 1300 -a \( "$$hm" -lt 1540 -o "$$hm" -ge 1605 \) \) || (echo 'refused on a weekday from 08:30 to 13:00 and 15:40 to 16:05 New York: the entry, stop, basket and month-end runs are firing' >&2; exit 2)
	git archive HEAD -- . ':!tests' | ssh $(SERVER) 'cd /opt/contextual && find . -mindepth 1 -maxdepth 1 ! -name .env -exec rm -rf {} + && tar -x'
	ssh $(SERVER) 'cd /opt/contextual && export SOURCE_REVISION=$(shell git rev-parse --short HEAD) && $(SERVER_COMPOSE) build postgres-access migrate postgres-access-finalize volume-permissions dagster-code api web && $(SERVER_COMPOSE) up -d postgres && $(SERVER_COMPOSE) run --rm postgres-access-finalize && { $(SERVER_COMPOSE) run --rm --no-deps -T api python -c "from quant_research.db.session import assert_database_schema_current as check; check()" || { echo "deploy stopped: the database schema is not at the head of the code just built (last line above); api and web were not restarted" >&2; exit 1; }; } && $(SERVER_COMPOSE) run --rm volume-permissions && $(SERVER_COMPOSE) up -d api web'
	ssh $(SERVER) crontab /opt/contextual/deploy/strategy-server/crontab
	@$(MAKE) --no-print-directory server-check || (echo 'the deploy is in place, but the live check failed: Alpaca refused a call the runner makes (FAILED lines above). Fix it before the next trading run and rerun make server-check' >&2; exit 1)

# Makes the strategy runner's real read-only Alpaca calls on the server, where the account keys
# are, with the runner's own configuration; no order is sent.
server-check:
	ssh $(SERVER) 'cd /opt/contextual && $(SERVER_COMPOSE) run --rm --no-deps -T dagster-code python -m quant_research.services.strategy_live_check'

# Copies the shared provider keys from this Mac's .env into the server's. The strategy
# account's Alpaca keys live only in the server's .env (removed from the Mac 2026-11-07),
# so they are not listed: a listed key missing here would be deleted there.
server-env:
	grep -E '^($(SERVER_ENV_KEYS))=' .env | ssh $(SERVER) 'cd /opt/contextual && umask 077 && grep -vE "^($(SERVER_ENV_KEYS))=" .env > .env.new; cat >> .env.new && mv .env.new .env'

server-push:
	python3 scripts/push_strategy_universe.py

server-push-install:
	python3 scripts/push_strategy_universe.py --install

server-status:
	ssh $(SERVER) 'cd /opt/contextual && tail -n 12 /opt/contextual-data/jobs.log; ls -l /opt/contextual-data/universe.json; $(SERVER_COMPOSE) run --rm --no-deps -T dagster-code python -m quant_research.cli strategy-layers'

# The server's kill switch: halts new strategy entries there; exits keep running.
server-stop:
	ssh $(SERVER) 'cd /opt/contextual && $(SERVER_COMPOSE) run --rm --no-deps -T dagster-code python -m quant_research.paper_control disable --reason "$(or $(REASON),manual kill switch)"'
