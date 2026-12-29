from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.config import Settings
from quant_research.db.models import (
    FundamentalSnapshot,
    ImmutableRecordError,
    PaperExecutionEvent,
    PaperExecutionRecord,
    PaperPathKillEvent,
    PriceBar,
    Security,
)
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.services.market_calendar import is_us_equity_session
from quant_research.services.paper_strategy import (
    PaperStrategyScorecardService,
    RealizedLot,
    path_scorecard,
    tripped_paths,
)
from quant_research.services.research_intents import observe_held_security_change
from tests.paper_execution_support import _approved_intent


def _execution(
    *,
    intent_id: object,
    client_id: str,
    broker_id: str,
    side: str,
    attempt: int,
    quantity: str,
    price: str,
    event_at: datetime,
    reason: str,
) -> PaperExecutionRecord:
    decimal_quantity = Decimal(quantity)
    decimal_price = Decimal(price)
    return PaperExecutionRecord(
        trade_intent_id=intent_id,
        client_order_id=client_id,
        broker_order_id=broker_id,
        environment="paper",
        symbol="TEST",
        side=side,
        submission_mode="autonomous_policy",
        policy_reason=reason,
        attempt_number=attempt,
        baseline_quantity=Decimal("0"),
        quantity=decimal_quantity,
        limit_price=decimal_price,
        worst_case_notional=decimal_quantity * decimal_price,
        filled_quantity=decimal_quantity,
        filled_avg_price=decimal_price,
        request_hash=f"hash-{client_id}",
        status="filled",
        submitted_at=event_at,
        first_filled_at=event_at,
        last_reconciled_at=event_at,
        last_broker_event_at=event_at,
    )


@pytest.mark.usefixtures("session")
def test_partial_exit_scorecard_uses_actual_lots_and_modeled_costs(
    session: Session,
) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        ),
        policy=True,
    )
    entry_at = datetime.now(UTC) - timedelta(days=30)
    session.add_all(
        [
            _execution(
                intent_id=intent.id,
                client_id="entry",
                broker_id="broker-entry",
                side="buy",
                attempt=1,
                quantity="10",
                price="10",
                event_at=entry_at,
                reason="entry_policy_passed",
            ),
            _execution(
                intent_id=intent.id,
                client_id="exit-win",
                broker_id="broker-exit-win",
                side="sell",
                attempt=1,
                quantity="4",
                price="11",
                event_at=entry_at + timedelta(days=5),
                reason="base_value_target_reached",
            ),
            _execution(
                intent_id=intent.id,
                client_id="exit-loss",
                broker_id="broker-exit-loss",
                side="sell",
                attempt=2,
                quantity="6",
                price="9",
                event_at=entry_at + timedelta(days=10),
                reason="downside_threshold_reached",
            ),
        ]
    )
    session.commit()

    scorecard = PaperStrategyScorecardService(
        session, Settings(_env_file=None, backtest_round_trip_cost_bps=20)
    ).scorecard()

    assert scorecard["realized_exit_lots"] == 2
    assert Decimal(scorecard["gross_realized_pnl"]) == Decimal("-2")
    assert Decimal(scorecard["modeled_net_realized_pnl"]) == Decimal("-2.2")
    assert Decimal(scorecard["capital_days"]) == Decimal("800")
    assert Decimal(scorecard["net_pnl_per_1000_capital_days"]) == Decimal("-2.75")
    assert scorecard["median_holding_days"] == 7.5
    assert scorecard["win_rate"] == 0.5
    assert scorecard["downside_exit_rate"] == 0.5
    assert Decimal(scorecard["cumulative_realized_pnl_drawdown"]) == Decimal("6.12")
    assert scorecard["research_maturity"] == "experimental"
    assert scorecard["outcome_maturity"] == "developing"
    assert scorecard["sample_sufficient"] is False
    assert scorecard["observed_entry_lots"] == 1
    [path] = scorecard["paths"]
    assert path["path"] == "reverse_expectations"
    assert path["realized_exit_lots"] == 2
    assert path["benchmarked_exit_lots"] == 0
    assert Decimal(path["modeled_net_realized_pnl"]) == Decimal("-2.2")
    assert Decimal(path["capital_base"]) == Decimal("100")
    assert Decimal(path["drawdown_to_capital"]) == Decimal("0.0612")
    assert path["profit_gate"]["status"] == "insufficient_sample"
    assert path["kill_rule"]["status"] == "clear"
    assert scorecard["mae_mfe_status"] == "unavailable"
    assert [window["days"] for window in scorecard["evidence_windows"]] == [20, 60, 120]

    # Lots entered before the research account's metrics start leave the scorecard only.
    later = Settings(
        _env_file=None, research_account_metrics_start=date.today() + timedelta(days=1)
    )
    service = PaperStrategyScorecardService(session, later)
    counted = service.scorecard()
    assert (counted["realized_exit_lots"], counted["observed_entry_lots"]) == (0, 0)
    assert len(service.realized_lots()) == 2


def _append_snapshot(
    session: Session, metrics: dict[object, object], *, fiscal_period: str
) -> None:
    prior = session.scalar(select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc()))
    assert prior is not None
    session.add(
        FundamentalSnapshot(
            security_id=prior.security_id,
            as_of=datetime.now(UTC),
            period_end=prior.period_end,
            fiscal_period=fiscal_period,
            metrics=metrics,
            source_document_ids=prior.source_document_ids,
            calculation_version=prior.calculation_version,
        )
    )
    session.commit()


def _set_split_coverage(session: Session, *, split_at: datetime) -> None:
    snapshot = session.scalar(
        select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc())
    )
    assert snapshot is not None
    metrics = dict(snapshot.metrics)
    coverage = dict(metrics["share_actions_coverage"])
    coverage["actions"] = [
        {
            "id": "fixture-two-for-one",
            "type": "forward_splits",
            "effective_date": split_at.date().isoformat(),
            "process_date": split_at.date().isoformat(),
            "new_rate": "2",
            "old_rate": "1",
            "source_reference": "fixture:two-for-one",
            "retrieved_at": split_at.isoformat(),
        }
    ]
    metrics["share_actions_coverage"] = coverage
    _append_snapshot(session, metrics, fiscal_period="fixture-split-coverage")


@pytest.mark.usefixtures("session")
def test_split_adjusted_scorecard_preserves_realized_notional(
    session: Session,
) -> None:
    now = datetime.now(UTC)
    entry_at = now - timedelta(days=20)
    split_at = now - timedelta(days=10)
    sell_at = now - timedelta(days=5)
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=now,
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        ),
        policy=True,
    )
    _set_split_coverage(session, split_at=split_at)
    session.add_all(
        [
            _execution(
                intent_id=intent.id,
                client_id="split-entry",
                broker_id="broker-split-entry",
                side="buy",
                attempt=1,
                quantity="10",
                price="100",
                event_at=entry_at,
                reason="entry_policy_passed",
            ),
            _execution(
                intent_id=intent.id,
                client_id="split-exit",
                broker_id="broker-split-exit",
                side="sell",
                attempt=1,
                quantity="20",
                price="50",
                event_at=sell_at,
                reason="base_value_target_reached",
            ),
        ]
    )
    session.commit()

    scorecard = PaperStrategyScorecardService(
        session, Settings(_env_file=None, backtest_round_trip_cost_bps=0)
    ).scorecard()

    assert Decimal(scorecard["gross_realized_pnl"]) == Decimal("0")
    assert Decimal(scorecard["modeled_net_realized_pnl"]) == Decimal("0")
    assert Decimal(scorecard["capital_days"]) == Decimal("15000")
    assert scorecard["open_entry_lots"] == 0
    assert scorecard["realized_pnl_coverage_status"] == "complete"
    assert scorecard["price_basis_exclusions"] == []


@pytest.mark.usefixtures("session")
def test_split_adjusted_observer_keeps_partially_exited_position_under_review(
    session: Session,
) -> None:
    now = datetime.now(UTC)
    entry_at = now - timedelta(days=20)
    split_at = now - timedelta(days=10)
    sell_at = now - timedelta(days=5)
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=now,
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        ),
        policy=True,
    )
    _set_split_coverage(session, split_at=split_at)
    session.add_all(
        [
            _execution(
                intent_id=intent.id,
                client_id="observer-entry",
                broker_id="broker-observer-entry",
                side="buy",
                attempt=1,
                quantity="10",
                price="100",
                event_at=entry_at,
                reason="entry_policy_passed",
            ),
            _execution(
                intent_id=intent.id,
                client_id="observer-exit",
                broker_id="broker-observer-exit",
                side="sell",
                attempt=1,
                quantity="10",
                price="50",
                event_at=sell_at,
                reason="base_value_target_reached",
            ),
        ]
    )
    session.commit()

    assert (
        observe_held_security_change(
            session,
            security_id=intent.security_id,
            trigger="new_material_filing_or_event",
            observed={"source": "fixture"},
            event_at=datetime.now(UTC),
        )
        == 1
    )
    observation = session.scalar(
        select(PaperExecutionEvent).where(
            PaperExecutionEvent.event_type == "case_check_observation"
        )
    )
    assert observation is not None
    assert observation.payload["observed"] == {"source": "fixture"}


@pytest.mark.usefixtures("session")
def test_scorecard_marks_unproven_share_action_basis_unavailable(
    session: Session,
) -> None:
    now = datetime.now(UTC)
    entry_at = now - timedelta(days=10)
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=now,
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        ),
        policy=True,
    )
    snapshot = session.scalar(
        select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc())
    )
    assert snapshot is not None
    metrics = dict(snapshot.metrics)
    metrics["share_actions_coverage"] = {"complete": False}
    _append_snapshot(session, metrics, fiscal_period="fixture-missing-coverage")
    session.add_all(
        [
            _execution(
                intent_id=intent.id,
                client_id="unknown-entry",
                broker_id="broker-unknown-entry",
                side="buy",
                attempt=1,
                quantity="10",
                price="100",
                event_at=entry_at,
                reason="entry_policy_passed",
            ),
            _execution(
                intent_id=intent.id,
                client_id="unknown-exit",
                broker_id="broker-unknown-exit",
                side="sell",
                attempt=1,
                quantity="10",
                price="100",
                event_at=now - timedelta(days=5),
                reason="base_value_target_reached",
            ),
        ]
    )
    session.commit()

    scorecard = PaperStrategyScorecardService(
        session, Settings(_env_file=None, backtest_round_trip_cost_bps=0)
    ).scorecard()

    assert scorecard["realized_pnl_coverage_status"] == "unavailable"
    assert scorecard["gross_realized_pnl"] is None
    assert scorecard["modeled_net_realized_pnl"] is None
    assert scorecard["price_basis_excluded_entry_lots"] == 1
    assert scorecard["price_basis_excluded_exit_lots"] == 1
    exclusions = scorecard["price_basis_exclusions"]
    assert len(exclusions) == 1
    assert exclusions[0]["reason"].startswith("share_basis:")
    assert scorecard["sample_sufficient"] is False
    assert (
        observe_held_security_change(
            session,
            security_id=intent.security_id,
            trigger="new_material_filing_or_event",
            observed={"source": "fixture"},
            event_at=datetime.now(UTC),
        )
        == 1
    )
    observation = session.scalar(
        select(PaperExecutionEvent).where(
            PaperExecutionEvent.event_type == "case_check_observation"
        )
    )
    assert observation is not None
    assert observation.payload["observed"]["position_quantity_coverage"] == {
        "status": "unavailable",
        "reason": "share_action_basis_unproven",
    }


@pytest.mark.usefixtures("session")
def test_terminal_settlement_closes_remaining_lot_without_creating_realized_sale(
    session: Session,
) -> None:
    now = datetime.now(UTC)
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=now,
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        ),
        policy=True,
    )
    entry = _execution(
        intent_id=intent.id,
        client_id="terminal-entry",
        broker_id="broker-terminal-entry",
        side="buy",
        attempt=1,
        quantity="10",
        price="100",
        event_at=now - timedelta(days=10),
        reason="entry_policy_passed",
    )
    session.add(entry)
    session.flush()
    session.add(
        PaperExecutionEvent(
            execution_id=entry.id,
            event_hash="terminal-settlement-fixture",
            event_type="isolated_historical_terminal_settlement",
            broker_status="filled",
            event_at=now,
            payload={"source_state": "closed_settled", "decision": "settled"},
        )
    )
    session.commit()

    scorecard = PaperStrategyScorecardService(
        session, Settings(_env_file=None, backtest_round_trip_cost_bps=0)
    ).scorecard()

    assert scorecard["open_entry_lots"] == 0
    assert scorecard["realized_exit_lots"] == 0
    assert scorecard["gross_realized_pnl"] == "0"
    assert scorecard["price_basis_excluded_entry_lots"] == 1
    assert scorecard["price_basis_excluded_exit_lots"] == 0
    assert scorecard["price_basis_exclusions"] == [
        {
            "entry_execution_id": str(entry.id),
            "reason": "terminal_settlement_accounting",
        }
    ]
    assert scorecard["realized_pnl_coverage_status"] == "partial"
    assert scorecard["sample_sufficient"] is False


@pytest.mark.usefixtures("session")
def test_terminal_settlement_excludes_preceding_broker_sale_from_comprehensive_pnl(
    session: Session,
) -> None:
    now = datetime.now(UTC)
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=now,
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        ),
        policy=True,
    )
    entry = _execution(
        intent_id=intent.id,
        client_id="terminal-prior-entry",
        broker_id="broker-terminal-prior-entry",
        side="buy",
        attempt=1,
        quantity="10",
        price="100",
        event_at=now - timedelta(days=10),
        reason="entry_policy_passed",
    )
    prior_sell = _execution(
        intent_id=intent.id,
        client_id="terminal-prior-sell",
        broker_id="broker-terminal-prior-sell",
        side="sell",
        attempt=1,
        quantity="2",
        price="110",
        event_at=now - timedelta(days=5),
        reason="base_value_target_reached",
    )
    session.add_all([entry, prior_sell])
    session.flush()
    session.add(
        PaperExecutionEvent(
            execution_id=entry.id,
            event_hash="terminal-prior-settlement-fixture",
            event_type="isolated_historical_terminal_settlement",
            broker_status="filled",
            event_at=now,
            payload={"source_state": "closed_settled", "decision": "settled"},
        )
    )
    session.commit()

    scorecard = PaperStrategyScorecardService(
        session, Settings(_env_file=None, backtest_round_trip_cost_bps=0)
    ).scorecard()

    assert scorecard["realized_exit_lots"] == 0
    assert scorecard["gross_realized_pnl"] is None
    assert scorecard["modeled_net_realized_pnl"] is None
    assert scorecard["realized_pnl_coverage_status"] == "unavailable"
    assert scorecard["price_basis_excluded_entry_lots"] == 1
    assert scorecard["price_basis_excluded_exit_lots"] == 1
    assert scorecard["price_basis_exclusions"] == [
        {
            "entry_execution_id": str(entry.id),
            "reason": "terminal_settlement_accounting",
        }
    ]
    assert scorecard["sample_sufficient"] is False


@pytest.mark.parametrize(
    ("sold_quantity", "covers_fills"), [("0", True), ("8", True), ("20", True), ("20", False)]
)
def test_realized_accounting_survives_date_rollover_with_fill_coverage(
    session: Session, monkeypatch: pytest.MonkeyPatch, sold_quantity: str, covers_fills: bool
) -> None:
    now = datetime.now(UTC)
    entry_at = now - timedelta(days=20)
    sell_at = now - timedelta(days=5)
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=now,
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        ),
        policy=True,
    )
    _set_split_coverage(session, split_at=now - timedelta(days=10))
    snapshot = session.scalar(
        select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc())
    )
    assert snapshot is not None
    metrics = dict(snapshot.metrics)
    coverage = dict(metrics["share_actions_coverage"])
    coverage["end"] = (now - timedelta(days=1 if covers_fills else 6)).date().isoformat()
    metrics["share_actions_coverage"] = coverage
    _append_snapshot(session, metrics, fiscal_period="bounded-fill-coverage")
    session.add(
        _execution(
            intent_id=intent.id,
            client_id="rollover-entry",
            broker_id="rollover-entry",
            side="buy",
            attempt=1,
            quantity="10",
            price="100",
            event_at=entry_at,
            reason="entry_policy_passed",
        )
    )
    if sold_quantity != "0":
        session.add(
            _execution(
                intent_id=intent.id,
                client_id="rollover-exit",
                broker_id="rollover-exit",
                side="sell",
                attempt=1,
                quantity=sold_quantity,
                price="55",
                event_at=sell_at,
                reason="base_value_target_reached",
            )
        )
    session.commit()
    results = []
    for elapsed in (1, 30):
        monkeypatch.setattr(
            "quant_research.services.paper_strategy.utc_now",
            lambda elapsed=elapsed: now + timedelta(days=elapsed),
        )
        results.append(PaperStrategyScorecardService(session, Settings(_env_file=None)).scorecard())
    for scorecard in results:
        if covers_fills:
            assert scorecard["realized_pnl_coverage_status"] == "complete"
            assert scorecard["open_entry_lots"] == int(sold_quantity != "20")
            assert scorecard["realized_exit_lots"] == int(sold_quantity != "0")
            assert Decimal(scorecard["gross_realized_pnl"]) == Decimal(sold_quantity) * 5
        else:
            assert scorecard["realized_pnl_coverage_status"] == "unavailable"
            assert scorecard["gross_realized_pnl"] is None
            assert scorecard["price_basis_excluded_exit_lots"] == 1
    assert results[0]["modeled_net_realized_pnl"] == results[1]["modeled_net_realized_pnl"]


def _scored_lots(
    nets: list[str], benchmark_returns: list[str | None]
) -> tuple[list[tuple[RealizedLot, Decimal | None]], list[tuple[datetime, Decimal]]]:
    """Back-to-back 100 USD lots, one per day, so the path's capital base is 100."""

    start = datetime(2026, 1, 5, 15, tzinfo=UTC)
    lots: list[tuple[RealizedLot, Decimal | None]] = []
    exposure: list[tuple[datetime, Decimal]] = []
    for index, (net, benchmark) in enumerate(zip(nets, benchmark_returns, strict=True)):
        entered = start + timedelta(days=index)
        exited = entered + timedelta(hours=12)
        lot = RealizedLot(
            path="earnings_guidance",
            security_id=uuid4(),
            entered_at=entered,
            exited_at=exited,
            invested=Decimal("100"),
            gross=Decimal(net),
            net=Decimal(net),
            downside_exit=False,
        )
        lots.append((lot, Decimal(benchmark) if benchmark is not None else None))
        exposure += [(entered, Decimal("100")), (exited, Decimal("-100"))]
    return lots, exposure


def test_kill_rule_trips_on_cumulative_excess_and_never_resets() -> None:
    lots, exposure = _scored_lots(["-0.3"] * 20 + ["2"] * 10, ["0"] * 30)

    path = path_scorecard("earnings_guidance", lots, exposure, Settings(_env_file=None))

    assert path["kill_rule"]["status"] == "tripped"
    assert path["kill_rule"]["reason"] == "cumulative_net_excess_below_floor"
    assert path["kill_rule"]["tripped_at"] == lots[19][0].exited_at
    # Later winners lift cumulative excess above the floor; the trip still stands.
    assert Decimal(path["net_excess_pnl"]) == Decimal("14.0")
    assert Decimal(path["capital_base"]) == Decimal("100")


def test_kill_rule_waits_for_minimum_lots_and_trips_on_drawdown() -> None:
    settings = Settings(_env_file=None)
    # Each lot loses 2 USD but beats a falling benchmark, so only drawdown can trip.
    early, early_exposure = _scored_lots(["-2"] * 19, ["-0.03"] * 19)
    lots, exposure = _scored_lots(["-2"] * 20, ["-0.03"] * 20)

    assert path_scorecard("x", early, early_exposure, settings)["kill_rule"]["status"] == "clear"
    path = path_scorecard("x", lots, exposure, settings)
    assert path["kill_rule"]["reason"] == "drawdown_above_limit"
    assert Decimal(path["net_excess_pnl"]) == Decimal("20.00")


@pytest.mark.parametrize(
    ("nets", "benchmarks", "status"),
    [
        (["1", "2"] * 20, ["0"] * 40, "passing"),
        (["1", "-1"] * 20, ["0"] * 40, "failing"),
        (["1", "2"] * 20, ["0"] * 39 + [None], "benchmark_incomplete"),
        (["1", "2"] * 19, ["0"] * 38, "insufficient_sample"),
    ],
)
def test_profit_gate_needs_sample_benchmarks_and_positive_lower_bound(
    nets: list[str], benchmarks: list[str | None], status: str
) -> None:
    lots, exposure = _scored_lots(nets, benchmarks)

    path = path_scorecard("x", lots, exposure, Settings(_env_file=None))

    assert path["profit_gate"]["status"] == status


@pytest.mark.usefixtures("session")
def test_scorecard_measures_each_lot_against_its_sector_benchmark(session: Session) -> None:
    intent = _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper", "authoritative": True},
        ),
        policy=True,
    )
    entry_at = datetime.now(UTC) - timedelta(days=30)
    session.add_all(
        [
            _execution(
                intent_id=intent.id,
                client_id="entry",
                broker_id="broker-entry",
                side="buy",
                attempt=1,
                quantity="10",
                price="10",
                event_at=entry_at,
                reason="entry_policy_passed",
            ),
            _execution(
                intent_id=intent.id,
                client_id="exit",
                broker_id="broker-exit",
                side="sell",
                attempt=1,
                quantity="10",
                price="11",
                event_at=entry_at + timedelta(days=10),
                reason="base_value_target_reached",
            ),
        ]
    )
    # TEST is a Technology name, so its benchmark is XLK: 100 through entry, 105 after.
    benchmark = Security(
        ticker="XLK",
        name="Technology Select Sector",
        exchange="NYSEARCA",
        active_from=date(2020, 1, 1),
    )
    session.add(benchmark)
    session.flush()
    day = (entry_at - timedelta(days=10)).date()
    while day <= (entry_at + timedelta(days=12)).date():
        if is_us_equity_session(day):
            close = Decimal("100") if day <= entry_at.date() else Decimal("105")
            observed = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=21)
            session.add(
                PriceBar(
                    security_id=benchmark.id,
                    timestamp=observed,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    volume=1_000,
                    feed="sip",
                    delay_seconds=0,
                    created_at=observed + timedelta(hours=6),
                )
            )
        day += timedelta(days=1)
    session.commit()

    scorecard = PaperStrategyScorecardService(
        session, Settings(_env_file=None, backtest_round_trip_cost_bps=20)
    ).scorecard()

    [path] = scorecard["paths"]
    assert path["benchmarked_exit_lots"] == 1
    # Net 10 - 0.2 cost, less 5% of 100 invested that the benchmark earned.
    assert Decimal(path["net_excess_pnl"]) == Decimal("4.8")
    assert path["mean_net_excess_return"] == pytest.approx(0.048)


def test_recorded_kill_trip_is_append_only_and_outlives_a_recovered_replay(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PaperStrategyScorecardService(session, Settings(_env_file=None))
    accounting = service._lot_accounting()
    accounting.exposure = {"earnings_guidance": [], "unattributed": []}
    monkeypatch.setattr(service, "_lot_accounting", lambda: accounting)
    replay = {"tripped": True}
    evaluated: list[set[str]] = []

    def path_scorecards(_: object, paths: set[str]) -> list[dict[str, object]]:
        evaluated.append(paths)
        reason = "drawdown_above_limit" if replay["tripped"] else None
        return [
            {
                "path": path,
                "kill_rule": {
                    "status": "tripped" if reason else "clear",
                    "reason": reason,
                    "tripped_at": datetime(2026, 10, 1, 15, tzinfo=UTC) if reason else None,
                },
            }
            for path in sorted(paths)
        ]

    monkeypatch.setattr(service, "_path_scorecards", path_scorecards)

    assert service.record_path_kill_trips() == ["earnings_guidance"]
    assert service.record_path_kill_trips() == []
    replay["tripped"] = False
    assert service.record_path_kill_trips() == []
    # Legacy lots without a detector never block detector-less candidates.
    assert tripped_paths(session) == {"earnings_guidance"}
    # Only unrecorded, attributed paths are replayed.
    assert evaluated == [{"earnings_guidance"}, set(), set()]
    event = session.scalar(select(PaperPathKillEvent))
    assert event is not None and event.reason == "drawdown_above_limit"
    event.reason = "edited"
    with pytest.raises(ImmutableRecordError):
        session.commit()
