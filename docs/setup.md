# Setup and reference

A production-shaped opportunity-discovery and autonomous Alpaca Paper lifecycle for liquid, long-only US public equities. It combines continuous disclosure processing with daily reverse-expectations and contingent-asset scans, then applies versioned evidence, valuation and portfolio-risk policies before paper entry and exit.

The application uses Alpaca Paper for authoritative balances, positions, and bounded limit-order execution. For a structured reverse-DCF candidate, the autonomous cycle deterministically converts the daily-queue packet into base/downside common-equity values, refreshes portfolio-relative risk, records a policy approval, and submits through the paper-only executor. A filled position receives a broker-resident GTC target sell limit; the recurring lifecycle reconciles it and handles downside, expiry, or thesis/valuation fallback exits. The policy may waive detector immaturity and four named research-completeness gaps with an explicit rationale; unresolved evidence gaps receive a 75% additional notional reduction. Stale data, missing or non-reconciling valuation inputs, invalid arithmetic, and reconciliation ambiguity remain hard blocks. The append-only emergency stop is always available. Live brokerage hosts and arbitrary orders are not supported.

## Implemented system

- Python 3.12 ingestion, extraction, validation, scoring, the post-earnings drift signal, and CLI
  tooling.
- Dagster hourly ingestion, one ordered after-close research job, and replayable assets.
- FastAPI API: paper control, entry queue, strategy scorecard, approved intents, paper orders,
  and a small `GET /health` summary; read-only apart from the stop switch
  (`POST /paper-execution/control`). Other operator actions go through the CLI below.
- Next.js 16 paper console (`/`, `/positions`, `/strategies`, `/system`, see `DESIGN.md`) with a
  same-origin proxy and standalone non-root container.
- PostgreSQL operational store and MinIO immutable objects.
- Enforced hot/cold lifecycle: monthly PostgreSQL price partitions, compressed content-addressed
  objects, version-capped cumulative API caches, verified archives, daily bounded cleanup, and
  visible storage budgets and growth.
- SEC current-filings, Alpha Vantage earnings calendar, Alpaca bars, authoritative Alpaca Paper portfolios and paper-only execution, and point-in-time CSV reference adapters.
- Exact and economic-event deduplication, syndication handling, two-source Tier-2 corroboration, contradiction blocking, exact evidence spans, and extraction model ledgers.
- Seven separately evaluated detectors: reverse expectations, contingent assets, earnings/guidance, restructuring, capital allocation, financing, and corporate action.
- Hard universe/evidence/entity/freshness/conflict gates followed by the disclosed 0–100 score and maximum five-name daily queue.
- SEC Companyfacts normalization, common-equity bridges, 252-day adjusted bars, event reactions, reverse DCFs, contingent-asset recovery cases, and moderate portfolio-relative sizing.
- Change-only SEC fundamental/static-capital versions; current equity value is derived from the
  latest claims and price bars rather than copied into another nightly history table.
- Append-only evidence, valuation, research, portfolio, risk, approval, invalidation, paper-control and paper-order event ledgers. The approved intent remains immutable and non-executable; the paper executor can only derive a bounded order from it.
- Every daily-queue entry receives a hash-sealed publication packet containing its conclusion,
  exact calculation/version, evidence, claims, source URLs, capture hashes and immutable object
  keys.
- Point-in-time leakage checks, chronological splits, sector-adjusted 20/60/120-day returns, MAE/MFE, precision-at-five, and simple baseline comparisons.

## Architecture

```mermaid
flowchart LR
    A["SEC filings"] --> B["Immutable capture in MinIO"]
    B --> C["Normalize + deduplicate + resolve entities"]
    C --> D["Atomic claims + evidence spans"]
    D --> E["Deterministic validation and corroboration"]
    E --> F["Market events"]
    G["Point-in-time reference + market data"] --> N["Reverse-expectations scan"]
    F --> N
    N --> H["Feature snapshot + transparent score"]
    H --> I["Top-five daily queue"]
    I --> J["Automated research + valuation packet"]
    Q["Alpaca Paper portfolio (read only)"] --> O["Portfolio-relative risk proposal"]
    J --> O
    O -->|"versioned policy pass"| P["Immutable approved intent"]
    O -->|"blocked / expired"| K["Append-only candidate transitions"]
    H --> L["Parquet event studies and walk-forward tests"]
    P --> R["Fresh account / quote / portfolio preflight"]
    R --> M["Paper entry + reconciliation + policy exits"]
```

## Quick start

```bash
cp .env.example .env
# Replace SEC_USER_AGENT with a real application name and contact email.
# Configure Alpaca Paper credentials for market data and portfolio synchronization.
make install
make bootstrap
curl http://localhost:8000/health
```

`make bootstrap` starts the stack, performs an initial disclosure poll, builds the liquid
point-in-time universe and history, refreshes SEC financials, runs discovery, and publishes the
first queue. The first run downloads roughly one trading year of bars and can take several
minutes; later runs are incremental and idempotent.

The daily `operational_retention` job (03:30 New York) purges old workflow rows, resolved dead
letters and finished Dagster runs. Object storage is not garbage-collected; check
`make docker-storage` monthly.

Open:

- Dashboard: `http://localhost:3001`
- API documentation: `http://localhost:8000/docs`
- Dagster: `http://localhost:3000`
- MinIO console: `http://localhost:9001`

For a lightweight native run:

```bash
uv sync --all-groups
uv run alembic upgrade head
uv run uvicorn quant_research.api.main:app --reload --port 8000
cd apps/web && npm ci && npm run dev
```

## Paper operator commands

The API and console are read-only apart from the stop switch. Operator actions run through
`python -m quant_research.paper_control`, which records the reviewer as `cli:<user>`. The kill
switch runs in the API container (falling back to `dagster-code`); portfolio sync, cancel and
review write research and execution state, so they run in `dagster-code` under the worker role:

```bash
make paper-status                                   # kill switch and blocking failures
make paper-stop REASON="why"                        # lock new paper transmissions
make paper-resume REASON="why it is safe to resume" # unlock (types the confirmation)
make paper-cancel ID=<execution id> CONFIRM="CANCEL <TICKER> PAPER"
make paper-sync                                     # fresh Alpaca Paper portfolio snapshot
docker compose exec -T dagster-code python -m quant_research.paper_control review <execution id> \
  --outcome keep|watch|break --rationale "..." --ticker <TICKER> \
  --review-input-hash <case_check.review_input_hash> \
  [--next-evidence-deadline-at <ISO time>] [--monitoring-controls-hash <proposal hash>]
```

A review needs a portfolio snapshot under five minutes old: run `make paper-sync`, read
`review_input_hash` and the monitoring-controls proposal hash from `GET /paper-executions/{id}`
(`case_check`), then run `review`. Locking never cancels resting orders; cancel them one at a
time with `paper-cancel`.

## Paper accounts and kill switches

Three Alpaca Paper accounts, each with its own kill switch, which reaches no other account:

- Research (the Mac): `make paper-stop REASON="..."`.
- Strategy (the server): `make server-stop REASON="..."` or the server console's Stop.
- IPO lock-up short (its own account): `uv run python -m trials.ipo_lockup_expiry_short.paper stop "<reason>"`, or `... paper cover-now` to also cover every short and sell every SPY leg.

Details, resume and release: [operations](operations.md).

## Universe and commands

The universe gate admits only active common stocks/ADRs with point-in-time market cap at least $500m, consolidated/SIP-equivalent 20-distinct-session average daily dollar volume at least $5m, and price at least $2, then excludes OTC/Pink securities and configured banks, insurers, financials, and biotechnology. Alpaca SIP daily bars supply the consolidated price/volume observations; Alpaca IEX remains available for non-eligibility market features. Feed, observation count, eligibility price, ADR ratio, and market-cap provenance are persisted. Missing, non-consolidated, or older-than-latest-completed-session eligibility inputs are labeled `eligibility_data_unavailable`; they fail closed but are not reported as true policy exclusions. Failed or partial refreshes preserve the last observations for audit without making them eligible. Security identity rows remain stable until CIK or exchange identity changes; timestamped bars and fundamentals carry the daily history.

```bash
# Load a timestamped vendor/manual reference export.
uv run python -m quant_research.cli load-universe config/universe.example.csv --as-of 2026-08-04
```

## Verification

```bash
uv run ruff check src tests
uv run mypy src/quant_research
uv run pytest
uv run dagster definitions validate -m quant_research.orchestration.definitions
cd apps/web && npm run lint && npm run build && npm audit --omit=dev
docker compose config --quiet
```

## Deliberate limits

- Detectors are labeled **experimental** until each has at least 50 labeled historical events; the repository supplies the evaluation harness, not fabricated labels or performance claims.
- SEC filings are the only live disclosure source; there is no live news or issuer-feed polling.
- Non-USD reporting currencies are blocked from reverse-DCF/common-equity math until a point-in-time FX adapter is added. The security remains discoverable through source events, but cannot reach that daily valuation scan through mixed currencies.
- Free data cannot guarantee institutional-grade consolidated real-time coverage. Every price records its feed and delay, and missing credentials visibly block the relevant job.
- Detector maturity is controlled by labeled research accuracy, not backtest returns. Below-gate detectors remain experimental and use half-size risk limits; the policy ledger records that waiver explicitly.
- Deterministic auto-preparation consumes source-backed reverse-enterprise-DCF packets and supported typed event contracts. Event and contingent-asset candidates remain blocked when their reproducible base/downside inputs are missing or outside automatic model coverage; the system does not invent valuation inputs.
- Autonomous execution is Alpaca Paper only. Every entry requires a fresh regular-session quote at or below the versioned ceiling; every exit is tied to a recorded target, authored price stop, maximum holding period, or thesis/valuation invalidation. Live Alpaca and IBKR execution remain prohibited.
- New automatic underwrites use `intrinsic-downside-source-monitoring.v1`: intrinsic downside remains a valuation and scenario-sizing input, without becoming a price-only stop. Historical frozen stops and explicit price stops retain their meaning. Case/event failures break the thesis; changed fundamentals and evidence deadlines require review. The scenario-loss budget is not a guaranteed maximum realized loss.
- Four weeks of reviewed shadow operation remains an operating acceptance step, not something a code build can simulate.

See [architecture and invariants](architecture.md),
[financial and valuation contracts](financial-valuation-contracts.md),
[operations](operations.md) and [current status and plan](status.md).
