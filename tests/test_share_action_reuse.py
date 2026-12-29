"""Source-cache mechanics on private SQLite; no native/provider or approval actions."""

import copy
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import DateTime, create_engine, delete, event, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.types import TypeDecorator

from quant_research.adapters.http import ProviderHostResolutionError
from quant_research.db.models import (
    FundamentalSnapshot,
    PriceBar,
    Security,
    SecurityEligibilitySnapshot,
)
from quant_research.db.session import Base
from quant_research.orchestration import fundamental_assets as assets
from quant_research.processing.share_basis import reconcile_share_basis
from quant_research.services.fundamentals import (
    build_capital_structure,
    fundamental_decision_metrics,
    persist_fundamentals,
)
from quant_research.services.price_basis import (
    cash_action_currency,
)
from quant_research.services.universe import capture_security_eligibility
from quant_research.storage import MemoryObjectStore
from tests.test_fundamental_manifest_recovery import refresh as refresh

FIXTURES = Path(__file__).parent / "fixtures/share_action_reuse"
OBSERVED = datetime(2026, 10, 11, 0, 24, 47, 764058, tzinfo=UTC)
CUTOFF = datetime(2026, 10, 11, 8, tzinfo=UTC)
PRICE_AT = datetime(2026, 10, 9, 4, tzinfo=UTC)
START = date(2024, 10, 11)
END = date(2026, 10, 11)


class _SQLiteUTC(TypeDecorator):
    """Model PostgreSQL's aware UTC result representation in a private SQLite database."""

    impl = DateTime
    cache_ok = True

    def process_result_value(self, value, dialect):
        return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


@pytest.fixture
def database(monkeypatch):
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, DateTime):
                monkeypatch.setattr(column, "type", _SQLiteUTC(timezone=True))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False, autoflush=False) as session:
        yield session
    engine.dispose()


class _CountingStore(MemoryObjectStore):
    def __init__(self):
        super().__init__()
        self.reads = []
        self.failure = None

    def get_immutable_for_decision(self, key, **kwargs):
        self.reads.append((key, kwargs))
        if self.failure:
            raise self.failure
        return super().get_immutable_for_decision(key, **kwargs)


def _seed(session, *, rows=None, observed=OBSERVED, cutoff=CUTOFF):
    store = _CountingStore()
    payload = json.loads((FIXTURES / "ledger.json").read_bytes())
    if rows is not None:
        payload["actions"] = rows
    reference = store.put_immutable(
        "alpaca_corporate_actions", f"{START}:{END}", json.dumps(payload).encode()
    )
    receipt = json.loads((FIXTURES / "receipt.json").read_text())
    coverage = receipt["coverage"] | {
        "source_reference": reference,
        "observed_at": observed.isoformat(),
    }
    coverage["actions"] = (
        [item | {"source_reference": f"{reference}#{item['id']}"} for item in coverage["actions"]]
        if rows is None
        else []
    )
    security = Security(
        ticker="ZIM",
        name="ZIM fixture",
        cik="0001654126",
        exchange="NYSE",
        sector="Industrials",
        security_type="common_stock",
        active_from=date(2020, 1, 1),
        eligibility_price=Decimal("10"),
        eligibility_price_as_of=PRICE_AT,
        last_price=Decimal("10"),
        market_data_as_of=PRICE_AT,
        liquidity_feed="sip",
        avg_daily_dollar_volume=Decimal("10000000"),
        liquidity_as_of=PRICE_AT,
        liquidity_observation_count=20,
    )
    session.add(security)
    session.flush()
    prior = capture_security_eligibility(
        session, security, captured_at=observed - timedelta(minutes=10)
    )
    prior.created_at = observed - timedelta(minutes=9)
    bar = PriceBar(
        security_id=security.id,
        timestamp=PRICE_AT,
        open=Decimal(10),
        high=Decimal(10),
        low=Decimal(10),
        close=Decimal(10),
        volume=1000000,
        feed="sip",
        delay_seconds=0,
        created_at=observed - timedelta(minutes=15),
    )
    snapshot = FundamentalSnapshot(
        security_id=security.id,
        as_of=observed + timedelta(seconds=6),
        created_at=observed + timedelta(seconds=7),
        fiscal_period="Q2",
        metrics={"share_actions_coverage": coverage},
        calculation_version="fixture",
        source_document_ids=[reference],
    )
    session.add_all([bar, snapshot])
    session.commit()
    return SimpleNamespace(
        session=session,
        store=store,
        security=security,
        prior=prior,
        bar=bar,
        snapshot=snapshot,
        coverage=coverage,
        payload=payload,
        cutoff=cutoff,
    )


def _reuse(state, **kwargs):
    return assets.retained_share_action_coverage(
        state.session,
        state.store,
        [state.security],
        start=START,
        end=END,
        as_of=kwargs.pop("as_of", state.cutoff),
        **kwargs,
    )


def _commit_corrupted_copy(session, state):
    """Hostile private copies only; keep production append-only ORM guards enabled."""
    for item in list(session.dirty | session.deleted):
        if not isinstance(item, (FundamentalSnapshot, SecurityEligibilitySnapshot)):
            continue
        deleted = item in session.deleted
        identity = item.id
        values = {
            column.key: getattr(item, column.key)
            for column in item.__table__.columns
            if column.key != "id"
        }
        model = type(item)
        session.expunge(item)
        statement = (
            delete(model).where(model.id == identity)
            if deleted
            else update(model).where(model.id == identity).values(**values)
        )
        session.execute(statement.execution_options(synchronize_session=False))
    session.commit()
    state.snapshot = session.get(FundamentalSnapshot, state.snapshot.id)
    state.prior = session.get(SecurityEligibilitySnapshot, state.prior.id)


def test_original_rows_and_exact_clocks_reproduce_through_real_reader(database):
    state = _seed(database)
    coverage, by_symbol = _reuse(state)
    assert len(state.store.reads) == 1
    assert state.store.reads[0][1] == {"maximum_bytes": 100_000_000, "timeout_seconds": 10.0}
    assert coverage["observed_at"] == state.coverage["observed_at"]
    assert by_symbol["ZIM"] == state.coverage["actions"]
    assert coverage["action_original_retrieval_ids"] == sorted(x["id"] for x in by_symbol["ZIM"])
    assert all(cash_action_currency(x, cutoff=state.cutoff) is None for x in by_symbol["ZIM"])
    stock = next(x for x in state.payload["actions"] if x["action_type"] == "stock_mergers")
    assert stock["action_id"] in {x["id"] for x in by_symbol[stock["target_symbol"]]}


@pytest.mark.parametrize(
    "change",
    [
        "future_observed",
        "naive_observed",
        "wrong_day",
        "wrong_window",
        "incomplete",
        "unknown_basis",
        "bad_reference",
        "future_created",
        "wrong_contract",
        "numeric_complete",
    ],
)
def test_invalid_receipt_never_reads_body(database, change):
    state = _seed(database)
    coverage = copy.deepcopy(state.coverage)
    changes = {
        "future_observed": ("observed_at", "2026-10-11T09:00:00Z"),
        "naive_observed": ("observed_at", "2026-10-11T00:24:00"),
        "wrong_day": ("observed_at", "2026-10-10T23:00:00Z"),
        "wrong_window": ("start", "2024-10-10"),
        "incomplete": ("complete", False),
        "unknown_basis": ("availability_basis", "guessed"),
        "bad_reference": ("source_reference", "invalid"),
        "wrong_contract": ("contract", "unknown"),
        "numeric_complete": ("complete", 1),
    }
    if change == "future_created":
        state.snapshot.created_at = CUTOFF + timedelta(seconds=1)
    else:
        key, value = changes[change]
        coverage[key] = value
        state.snapshot.metrics = {"share_actions_coverage": coverage}
    _commit_corrupted_copy(database, state)
    assert _reuse(state) is None
    assert state.store.reads == []


@pytest.mark.parametrize(
    "change",
    [
        "late_created",
        "missing_price",
        "changed_price",
        "changed_feed",
        "canonical_value",
        "canonical_feed",
        "canonical_missing",
        "newer_bar",
        "new_issuer",
        "naive_created",
    ],
)
def test_known_by_and_real_canonical_price_context_must_match(database, change):
    state = _seed(database)
    if change == "late_created":
        state.prior.created_at = CUTOFF - timedelta(minutes=1)
    elif change == "missing_price":
        state.prior.eligibility_price = None
    elif change == "changed_price":
        state.security.eligibility_price = Decimal(11)
    elif change == "changed_feed":
        state.security.liquidity_feed = "databento_equs_summary"
    elif change == "canonical_value":
        state.bar.close = Decimal(11)
    elif change == "canonical_feed":
        state.bar.feed = "databento_equs_summary"
    elif change == "canonical_missing":
        database.delete(state.bar)
    elif change == "newer_bar":
        state.bar.timestamp = OBSERVED + timedelta(seconds=1)
    elif change == "new_issuer":
        database.delete(state.prior)
    _commit_corrupted_copy(database, state)
    if change == "naive_created":
        state.prior.created_at = OBSERVED.replace(tzinfo=None)
    assert _reuse(state) is None
    assert state.store.reads == []


@pytest.mark.parametrize(
    "cutoff",
    [
        OBSERVED - timedelta(seconds=1),
        CUTOFF + timedelta(days=1),
        datetime(2026, 10, 12, 14, tzinfo=UTC),
        datetime(2026, 10, 12, 20, 10, tzinfo=UTC),
    ],
)
def test_historical_new_day_and_market_session_contexts_miss(database, cutoff):
    assert _reuse(_seed(database), as_of=cutoff) is None


@pytest.mark.parametrize(
    ("observed_hour", "cutoff_hour", "cutoff_minute", "reusable"),
    [
        (0, 15, 0, False),
        (15, 15, 30, False),
        (0, 20, 10, False),
        (0, 20, 30, False),
        (20, 21, 30, True),
    ],
)
def test_same_utc_day_session_and_intraday_boundaries_use_actual_calendar(
    database, observed_hour, cutoff_hour, cutoff_minute, reusable
):
    # Explicit synthetic clock/window variants isolate calendar branches; they
    # never claim the authentic Sunday receipt was observed on this Friday.
    state = _seed(database)
    observed = datetime(2026, 10, 9, observed_hour, 30, tzinfo=UTC)
    cutoff = datetime(2026, 10, 9, cutoff_hour, cutoff_minute, tzinfo=UTC)
    end = observed.date()
    start = end - timedelta(days=730)
    payload = state.payload | {"start": start.isoformat(), "end": end.isoformat()}
    reference = state.store.put_immutable(
        "alpaca_corporate_actions", f"{start}:{end}", json.dumps(payload).encode()
    )
    coverage = state.coverage | {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "source_reference": reference,
        "observed_at": observed.isoformat(),
        "action_retrieved_at_basis": "original_receipt_or_complete_ledger_observation_upper_bound",
        "action_original_retrieval_ids": [],
        "actions": [
            row
            | {"source_reference": f"{reference}#{row['id']}", "retrieved_at": observed.isoformat()}
            for row in state.coverage["actions"]
        ],
    }
    state.snapshot.metrics = {"share_actions_coverage": coverage}
    state.snapshot.as_of = observed + timedelta(seconds=6)
    state.snapshot.created_at = observed + timedelta(seconds=7)
    state.prior.captured_at = observed - timedelta(minutes=10)
    state.prior.created_at = observed - timedelta(minutes=9)
    price_at = datetime(2026, 10, 9 if observed_hour == 20 else 8, 4, tzinfo=UTC)
    state.prior.eligibility_price_as_of = price_at
    state.security.eligibility_price_as_of = price_at
    state.security.market_data_as_of = price_at
    state.bar.timestamp = price_at
    # Captured after the 16:20 New York refresh, so the daily bar is a completed observation.
    state.bar.created_at = observed - timedelta(minutes=5)
    _commit_corrupted_copy(database, state)
    result = assets.retained_share_action_coverage(
        database, state.store, [state.security], start=start, end=end, as_of=cutoff
    )
    assert (result is not None) == reusable
    assert len(state.store.reads) == int(reusable)


@pytest.mark.parametrize(
    "change",
    [
        "hash",
        "json",
        "unknown_field",
        "duplicate",
        "outside_process",
        "amount",
        "wrong_type",
        "missing_date",
        "unknown_clock_basis",
        "orphan_original_ids",
        "changed_bound",
        "unbound_exact_id",
    ],
)
def test_whole_original_source_must_validate_before_any_result(database, change):
    state = _seed(database)
    payload = copy.deepcopy(state.payload)
    coverage = copy.deepcopy(state.coverage)
    if change == "hash":
        state.store.objects[coverage["source_reference"]] = b"corrupt"
    else:
        if change == "json":
            raw = b"[]"
        else:
            row = payload["actions"][0]
            if change == "unknown_field":
                row["extra"] = 1
            elif change == "duplicate":
                payload["actions"].append(copy.deepcopy(row))
            elif change == "outside_process":
                row["process_date"] = "2026-10-12"
            elif change == "amount":
                row["cash"] = "NaN"
            elif change == "wrong_type":
                row["cash"] = 1
            elif change == "missing_date":
                row["effective_date"] = None
            elif change == "unknown_clock_basis":
                coverage["action_retrieved_at_basis"] = "exact_reused"
            elif change == "orphan_original_ids":
                coverage["action_original_retrieval_ids"] = []
            elif change == "changed_bound":
                coverage["action_retrieved_at_basis"] = (
                    "original_receipt_or_complete_ledger_observation_upper_bound"
                )
                coverage["action_original_retrieval_ids"] = []
            elif change == "unbound_exact_id":
                coverage["action_retrieved_at_basis"] = (
                    "original_receipt_or_complete_ledger_observation_upper_bound"
                )
                coverage["action_original_retrieval_ids"] = ["invented"]
            raw = json.dumps(payload).encode()
        reference = state.store.put_immutable("alpaca_corporate_actions", f"{START}:{END}", raw)
        coverage["source_reference"] = reference
        coverage["actions"] = [
            x | {"source_reference": f"{reference}#{x['id']}"} for x in coverage["actions"]
        ]
        state.snapshot.metrics = {"share_actions_coverage": coverage}
        _commit_corrupted_copy(database, state)
    assert _reuse(state) is None
    assert len(state.store.reads) == 1


@pytest.mark.parametrize(
    "error", [FileNotFoundError("missing"), OSError("logical_byte_limit"), TimeoutError("deadline")]
)
def test_bounded_source_errors_are_cache_misses(database, error):
    state = _seed(database)
    state.store.failure = error
    assert _reuse(state) is None


def test_unrelated_store_error_is_not_hidden(database):
    state = _seed(database)
    state.store.failure = RuntimeError("unexpected defect")
    with pytest.raises(RuntimeError, match="unexpected defect"):
        _reuse(state)


def test_receipt_boolean_query_is_portable_and_malformed_values_miss(database):
    state = _seed(database)
    statements = []
    event.listen(
        database, "do_orm_execute", lambda execution: statements.append(execution.statement)
    )
    assert _reuse(state) is not None
    postgres_sql = str(statements[0].compile(dialect=postgresql.dialect()))
    assert "AS BOOLEAN" not in postgres_sql
    assert "AS VARCHAR" in postgres_sql
    state.snapshot.metrics = {"share_actions_coverage": state.coverage | {"complete": "malformed"}}
    _commit_corrupted_copy(database, state)
    state.store.reads.clear()
    assert _reuse(state) is None
    assert state.store.reads == []


def test_complete_empty_source_is_distinct_from_missing(database):
    state = _seed(database, rows=[])
    coverage, by_symbol = _reuse(state)
    assert coverage["complete"] is True and by_symbol == {}
    state.store.objects.clear()
    assert _reuse(state) is None


def test_repeated_reuse_retains_original_and_upper_bound_clock_classification(database):
    state = _seed(database)
    first, actions = _reuse(state)
    first = first | {"actions": actions["ZIM"]}
    state.snapshot.metrics = {"share_actions_coverage": first}
    _commit_corrupted_copy(database, state)
    second, again = _reuse(state)
    assert second["observed_at"] == first["observed_at"]
    assert second["action_original_retrieval_ids"] == first["action_original_retrieval_ids"]
    assert again == actions
    other = next(symbol for symbol in actions if symbol != "ZIM")
    state.snapshot.metrics = {
        "share_actions_coverage": second
        | {"actions": actions[other], "action_original_retrieval_ids": []}
    }
    _commit_corrupted_copy(database, state)
    third, final = _reuse(state)
    assert third["action_original_retrieval_ids"] == []
    assert all(
        x["retrieved_at"] == state.coverage["observed_at"]
        for group in final.values()
        for x in group
    )


@pytest.mark.parametrize("has_actions", [True, False])
def test_latest_other_issuer_receipt_reuses_global_body_without_promoting_clocks(
    database, has_actions
):
    state = _seed(database)
    coverage, actions = _reuse(state)
    other = next(symbol for symbol in actions if symbol != "ZIM")
    sibling = Security(ticker=other, name="Source-role fixture", exchange="NYSE", active_from=END)
    database.add(sibling)
    database.flush()
    database.add(
        FundamentalSnapshot(
            security_id=sibling.id,
            as_of=OBSERVED + timedelta(minutes=1),
            created_at=OBSERVED + timedelta(minutes=1, seconds=1),
            fiscal_period="Q2",
            calculation_version="fixture",
            metrics={
                "share_actions_coverage": coverage
                | {"actions": actions[other] if has_actions else []}
            },
            source_document_ids=[coverage["source_reference"]],
        )
    )
    database.commit()
    next_coverage, next_actions = _reuse(state)
    assert len(state.store.reads) == 2
    assert next_coverage["observed_at"] == coverage["observed_at"]
    assert next_coverage["action_original_retrieval_ids"] == []
    assert all(
        row["retrieved_at"] == coverage["observed_at"]
        for group in next_actions.values()
        for row in group
    )
    assert fundamental_decision_metrics(
        {"share_actions_coverage": coverage | {"actions": actions["ZIM"]}}
    ) == fundamental_decision_metrics(
        {"share_actions_coverage": next_coverage | {"actions": next_actions["ZIM"]}}
    )


def test_reused_source_persists_real_share_capital_basis_and_is_economically_idempotent(database):
    from tests.test_share_basis import _companyfacts

    state = _seed(database, rows=[])
    coverage, actions = _reuse(state)
    first = persist_fundamentals(
        database,
        state.security,
        _companyfacts(),
        CUTOFF,
        share_actions_coverage=coverage | {"actions": actions.get("ZIM", [])},
    )
    database.commit()
    assert first.metrics["share_basis"]["status"] == "ok"
    assert first.metrics["share_basis"]["shares"] == "100000000"
    assert first.metrics["share_actions_coverage"]["observed_at"] == OBSERVED.isoformat()
    second = persist_fundamentals(
        database,
        state.security,
        _companyfacts(),
        CUTOFF + timedelta(minutes=1),
        share_actions_coverage=coverage | {"actions": []},
    )
    assert second.id == first.id
    # Missing current capital source remains missing; cache reuse cannot manufacture it.
    assert build_capital_structure(database, state.security, first, CUTOFF) is None
    database.expire(first)
    assert first.metrics["share_actions_coverage"]["action_original_retrieval_ids"] == []
    before = OBSERVED - timedelta(seconds=1)
    assert (
        reconcile_share_basis(
            first.metrics["current_shares"],
            first.metrics["share_actions_coverage"],
            price_as_of=PRICE_AT,
            as_of=before,
        )["status"]
        == "unavailable"
    )


def test_reused_split_and_cash_source_fields_reach_strict_existing_readers(database):
    state = _seed(database)
    _, actions = _reuse(state)
    source = next(row for row in state.payload["actions"] if row["action_type"] == "forward_splits")
    row = next(
        row for row in actions[source["initiating_symbol"]] if row["id"] == source["action_id"]
    )
    fact = {
        "value": "100",
        "unit": "shares",
        "end": START.isoformat(),
        "filed": "2024-10-12",
        "accession": "fixture",
    }
    coverage = state.coverage | {"actions": [row]}
    basis = reconcile_share_basis(fact, coverage, price_as_of=PRICE_AT, as_of=CUTOFF)
    assert basis["status"] == "ok"
    assert Decimal(basis["shares"]) == Decimal(100) * Decimal(source["new_rate"]) / Decimal(
        source["old_rate"]
    )
    assert row["retrieved_at"] == state.coverage["observed_at"]
    unknown_currency = actions["ZIM"][0]
    assert cash_action_currency(unknown_currency, cutoff=CUTOFF) is None


def test_pass_deadline_prevents_source_read(database):
    from time import monotonic

    state = _seed(database)
    assert _reuse(state, deadline=monotonic() - 1) is None
    assert state.store.reads == []


def test_canonical_query_omits_irrelevant_older_history(database, monkeypatch):
    state = _seed(database)
    lookup = assets._canonical_prices_for_ids
    bounds = []

    def bounded(*args, **kwargs):
        bounds.append(kwargs["minimum_timestamp"])
        return lookup(*args, **kwargs)

    monkeypatch.setattr(assets, "_canonical_prices_for_ids", bounded)
    assert _reuse(state) is not None
    assert bounds == [PRICE_AT]


@pytest.mark.parametrize("path", ["hit", "force", "corrupt_newest", "provider_failure"])
def test_real_asset_reuse_and_actual_acquisition_fallback(database, monkeypatch, path):
    # The existing asset harness isolates SEC financial mechanisms only; reuse, SQL,
    # canonical source lookup, action reads, checkpoint and caller ordering are real.
    security = _seed(database).security
    # The harness locates TEST; retain the authentic action symbol separately.
    security.ticker = "TEST"
    database.commit()
    monkeypatch.setattr(assets, "SessionLocal", lambda: None)
    # Invoke the existing fixture body with this dedicated UTC database.
    from tests.test_fundamental_manifest_recovery import refresh as refresh_fixture

    harness = refresh_fixture.__wrapped__(database, monkeypatch)
    harness.security.eligibility_price_as_of = PRICE_AT
    state = SimpleNamespace(session=database, security=security, cutoff=CUTOFF)
    state.store = _CountingStore()
    snapshot = database.scalar(select(FundamentalSnapshot))
    state.store.objects[snapshot.metrics["share_actions_coverage"]["source_reference"]] = (
        json.dumps(json.loads((FIXTURES / "ledger.json").read_text())).encode()
    )
    monkeypatch.setattr(assets, "ensure_infrastructure", lambda: state.store)

    class ClockMeta(type):
        def __instancecheck__(cls, value):
            return isinstance(value, datetime)

    class Clock(datetime, metaclass=ClockMeta):
        @classmethod
        def now(cls, tz=None):
            return CUTOFF

    monkeypatch.setattr(assets, "datetime", Clock)
    if path == "corrupt_newest":
        newer = FundamentalSnapshot(
            security_id=security.id,
            as_of=CUTOFF - timedelta(minutes=2),
            created_at=CUTOFF - timedelta(minutes=1),
            fiscal_period="Q3",
            calculation_version="fixture",
            metrics={
                "share_actions_coverage": snapshot.metrics["share_actions_coverage"]
                | {"source_reference": "invalid"}
            },
            source_document_ids=[],
        )
        database.add(newer)
        database.commit()

    async def unavailable(*args, **kwargs):
        raise ProviderHostResolutionError("retained provider failure")

    if path == "provider_failure":
        state.store.objects.clear()
        monkeypatch.setattr(assets, "fetch_share_action_coverage", unavailable)
        with pytest.raises(ProviderHostResolutionError):
            harness.run(bounded=True)
        assert harness.facts_calls == 0
    else:
        harness.run(force=path == "force", bounded=True)
        assert harness.action_coverage_calls == (0 if path == "hit" else 1)
        assert harness.facts_calls == 1 and harness.persisted_tickers == ["TEST"]
        assert len(state.store.reads) == (1 if path == "hit" else 0)
