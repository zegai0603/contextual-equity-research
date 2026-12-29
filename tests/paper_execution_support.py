from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    Candidate,
    Security,
)
from quant_research.domain.enums import (
    CandidateStatus,
    DecisionType,
    DetectorMaturity,
    DetectorType,
    EvidenceRole,
    OpportunityOrigin,
)
from quant_research.domain.research_schemas import (
    PortfolioPositionInput,
    PortfolioSnapshotInput,
    ResearchDecisionRequest,
)
from quant_research.domain.source_schemas import DetectorFinding, EvidenceFinding
from quant_research.processing.companyfacts.facts import (
    financial_component_source_metrics,
    financial_source_metric,
)
from quant_research.processing.reverse_expectations import reverse_expectations_finding
from quant_research.services.autonomous_policy_contract import POLICY_REVIEWER
from quant_research.services.paper_execution import PaperExecutionService
from tests.trade_ready_support import _capital_structure, _valuation_assumptions, _workflow


class FakePortfolioSource:
    def __init__(self) -> None:
        self.cash = Decimal("100000")
        self.positions: dict[str, Decimal] = {}
        self.raise_error = False

    async def get_snapshot(self) -> PortfolioSnapshotInput:
        if self.raise_error:
            raise ConnectionError("simulated Alpaca portfolio outage")
        return PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100000"),
            cash=self.cash,
            positions=tuple(
                PortfolioPositionInput(
                    ticker=ticker,
                    quantity=quantity,
                    market_value=quantity * Decimal("8.75"),
                )
                for ticker, quantity in self.positions.items()
            ),
            source_metadata={
                "source": "alpaca_paper",
                "environment": "paper",
                "authoritative": True,
            },
        )


class FakeExecutionClient:
    def __init__(self) -> None:
        self.price = Decimal("8.75")
        self.prices: dict[str, Decimal] = {}
        self.quote_time = datetime.now(UTC)
        self.book_bid: Decimal | None = None
        self.book_ask: Decimal | None = None
        self.book_time: datetime | None = None
        self.book_read_count = 0
        self.market_open = True
        self.submit_count = 0
        self.raise_timeout = False
        self.timeout_after_accept = False
        self.crash_before_submit = False
        self.reject_subpenny = False
        self.force_http_status: int | None = None
        self.accept_before_http_error = False
        self.cancel_count = 0
        self.order_read_count = 0
        self.order_list_count = 0
        self.cancel_missing = False
        self.order_read_error: Exception | None = None
        self.order_listing_error: Exception | None = None
        self.orders: dict[str, dict[str, Any]] = {}

    async def get_account(self) -> dict[str, Any]:
        return {
            "id": "paper-account-123456",
            "status": "ACTIVE",
            "currency": "USD",
            "cash": "100000",
            "account_blocked": False,
            "trading_blocked": False,
        }

    async def get_asset(self, symbol: str) -> dict[str, Any]:
        return {"symbol": symbol, "status": "active", "tradable": True, "class": "us_equity"}

    async def get_clock(self) -> dict[str, Any]:
        return {"is_open": self.market_open}

    async def get_latest_trade(self, symbol: str) -> dict[str, Any]:
        return {
            "trade": {
                "p": str(self.prices.get(symbol, self.price)),
                "t": self.quote_time.isoformat(),
            }
        }

    async def get_latest_quote(self, symbol: str) -> dict[str, Any]:
        """IEX book; by default one cent either side of the trade, stamped with it."""

        self.book_read_count += 1
        price = self.prices.get(symbol, self.price)
        return {
            "symbol": symbol,
            "quote": {
                "bp": str(self.book_bid if self.book_bid is not None else price - Decimal("0.01")),
                "ap": str(self.book_ask if self.book_ask is not None else price + Decimal("0.01")),
                "t": (self.book_time or self.quote_time).isoformat(),
            },
        }

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        self.order_read_count += 1
        if self.order_read_error is not None:
            raise self.order_read_error
        return self.orders.get(client_order_id)

    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.submit_count += 1
        limit_price = Decimal(str(payload["limit_price"]))
        maximum_decimals = 2 if limit_price >= 1 else 4
        has_excess_precision = limit_price.as_tuple().exponent < -maximum_decimals
        rejection_status = self.force_http_status
        if self.reject_subpenny and has_excess_precision:
            rejection_status = 422
        if rejection_status is not None:
            request = httpx.Request("POST", "https://paper-api.alpaca.markets/v2/orders")
            if self.accept_before_http_error:
                self.orders[str(payload["client_order_id"])] = {
                    "id": f"paper-order-{self.submit_count}",
                    **payload,
                    "status": "accepted",
                    "filled_qty": "0",
                    "submitted_at": datetime.now(UTC).isoformat(),
                }
            response = httpx.Response(
                rejection_status,
                request=request,
                json={
                    "code": rejection_status * 10000,
                    "message": "simulated broker HTTP status",
                },
            )
            raise httpx.HTTPStatusError(
                "simulated broker HTTP status", request=request, response=response
            )
        if self.crash_before_submit:
            raise SystemExit("simulated process crash")
        if self.raise_timeout:
            raise httpx.ReadTimeout("unknown submission outcome")
        order = {
            "id": f"paper-order-{self.submit_count}",
            **payload,
            "status": "accepted",
            "filled_qty": "0",
            "submitted_at": datetime.now(UTC).isoformat(),
        }
        self.orders[str(payload["client_order_id"])] = order
        if self.timeout_after_accept:
            raise httpx.ReadTimeout("response lost after broker acceptance")
        return order

    async def cancel_order(self, broker_order_id: str) -> bool:
        self.cancel_count += 1
        for order in self.orders.values():
            if order["id"] == broker_order_id:
                if self.cancel_missing:
                    self.orders.clear()
                    return False
                order["status"] = "canceled"
                order["updated_at"] = datetime.now(UTC).isoformat()
                return True
        return False

    async def list_contextual_orders(self, after: datetime) -> list[dict[str, Any]]:
        self.order_list_count += 1
        if self.order_listing_error is not None:
            raise self.order_listing_error
        return list(self.orders.values())


def _settings(*, autonomous: bool = False) -> Settings:
    return Settings(
        _env_file=None,
        paper_execution_enabled=True,
        autonomous_paper_enabled=autonomous,
        alpaca_api_key="paper-key",
        alpaca_api_secret="paper-secret",
    )


def _approved_intent(
    session: Session,
    portfolio: PortfolioSnapshotInput,
    *,
    policy: bool = False,
    evidence_deadline_at: datetime | None = None,
    falsifiers: tuple[str | dict[str, Any], ...] | None = None,
):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(
        DetectorFinding(
            detector_type=DetectorType.REVERSE_EXPECTATIONS,
            security_id=security.id,
            as_of=utc_now(),
            origin_type=OpportunityOrigin.UNIVERSE_SCAN,
            variant_wedge="Price implies decline despite stable owner cash flow.",
            market_implied_assumption="Five-year decline exceeds ten percent.",
            economic_mechanism="Owner cash flow accrues to common equity.",
            preliminary_valuation={"method": "reverse_dcf"},
            downside_mechanism="Cash flow declines faster than expected.",
            falsifiers=falsifiers or ("Owner cash flow below 80.", "Equity-funded refinancing."),
            evidence=(
                EvidenceFinding(
                    role=EvidenceRole.CORE,
                    evidence_type="sec_filing",
                    statement="Owner cash flow was 100 after capex.",
                    source_url="https://www.sec.gov/example",
                    evidence_text="Operating cash was 120 and capex was 20.",
                    confidence=0.99,
                    provenance={
                        "supports_case_pillars": [
                            "variant_wedge",
                            "market_implied_assumption",
                            "economic_mechanism",
                        ]
                    },
                ),
            ),
            maturity_status=DetectorMaturity.MATURE,
            research_priority_score=82,
            calculation_version="fixture.v1",
        )
    )
    if evidence_deadline_at is not None:
        candidate.expires_at = evidence_deadline_at
        session.commit()
    assumptions = _valuation_assumptions(security)
    if falsifiers is not None:
        assumptions["falsifiers"] = list(falsifiers)
    workflow.create_research_snapshot(candidate.id, assumptions)
    workflow.ingest_portfolio(portfolio)
    workflow.create_risk_proposal(candidate.id)
    _, intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="Version-locked evidence supports a bounded paper test.",
            reviewer=POLICY_REVIEWER if policy else "tester",
            typed_ticker="TEST",
        ),
        policy=policy,
    )
    assert intent is not None
    return intent


def _daily_queue_candidate(session: Session, ticker: str = "TEST") -> Candidate:
    security = session.scalar(select(Security).where(Security.ticker == ticker))
    assert security is not None and security.last_price is not None
    shares = Decimal("100000000")
    _capital_structure(session, security)
    cash = Decimal("100000000")
    debt = Decimal("200000000")
    market_cap = security.last_price * shares
    enterprise_value = market_cap + debt - cash
    capex_payload = security._fixture_cash_metrics["capital_expenditure_ltm"]
    capex = financial_source_metric(capex_payload)
    finding = reverse_expectations_finding(
        security_id=security.id,
        as_of=datetime.now(UTC),
        reference_price=security.last_price,
        selected_shares=shares,
        market_cap=market_cap,
        enterprise_value=enterprise_value,
        cash=cash,
        debt=debt,
        other_senior_claims=Decimal("0"),
        # Preserve the synthetic 160m owner-cash forecast with sourced capex deducted once.
        operating_cash_flow=Decimal("160000000") + capex.value,
        capital_expenditure=capex.value,
        capital_expenditure_source=capex,
        capital_expenditure_source_metrics=financial_component_source_metrics(
            capex_payload, utc_now()
        ),
        evidence=(
            EvidenceFinding(
                role=EvidenceRole.CORE,
                evidence_type="sec_filing",
                statement="The synthetic cash forecast deducts source-linked capital expenditure.",
                source_url="https://www.sec.gov/example",
                evidence_text="Synthetic owner cash is 160 after sourced capital expenditure.",
                confidence=0.99,
                provenance={
                    "supports_case_pillars": [
                        "variant_wedge",
                        "market_implied_assumption",
                        "economic_mechanism",
                    ]
                },
            ),
        ),
        missing_core_evidence=(),
        maturity=DetectorMaturity.EXPERIMENTAL,
    )
    assumptions = _valuation_assumptions(security)
    valuation = finding.preliminary_valuation
    bridges = valuation["cash_flow_bridges"]
    forecast = json.loads(
        assumptions["valuation_contract"]["scenario"]["source_assumption_snapshot"][
            "cash_flow_bridges"
        ]
    )[0]
    starting = bridges[0]["starting_metric"]
    delta = Decimal(starting["value"]) - Decimal(forecast["starting_metric"]["value"])
    for metric in forecast["source_metrics"]:
        if metric["metric_id"] == "fixture:forecast-cash-delta":
            metric["value"] = str(delta)
    forecast["adjustments"][0]["amount"] = str(delta)
    starting.update(
        metric_name="assumed_operating_cash_forecast",
        status="assumed",
        period_type="forecast",
        fiscal_period="fixture_forecast",
        gaap_status="non_gaap",
        source_metric_ids=forecast["output_metric"]["source_metric_ids"],
        assumption_label="Synthetic operating cash forecast before sourced capex",
    )
    forecast["output_metric"] = starting
    for bridge in bridges:
        for metric in bridge["source_metrics"]:
            if metric["metric_id"] == starting["metric_id"]:
                metric.update(starting)
    valuation["cash_flow_bridges"] = [*bridges, forecast]
    valuation["valuation_contract"]["source_assumption_snapshot"]["cash_flow_bridges"] = json.dumps(
        valuation["cash_flow_bridges"]
    )
    valuation["valuation_contract"]["source_assumption_snapshot"][
        "current_capital_reconciliation"
    ] = json.dumps(security._fixture_cash_metrics["current_capital_reconciliation"], sort_keys=True)
    # Production reverse findings carry the authenticated treasury assessment (reverse scan).
    valuation["valuation_contract"]["source_assumption_snapshot"]["treasury_income_assessment"] = (
        json.dumps(security._fixture_treasury_assessment, sort_keys=True)
    )
    candidate = _workflow(session).record_finding(finding)
    candidate.research_priority = dict(candidate.research_priority or {}) | {
        "underwritten_target_assumptions": assumptions
    }
    candidate.status = CandidateStatus.DAILY_QUEUE
    session.commit()
    return candidate


def _add_test_security(session: Session, ticker: str) -> Security:
    security = Security(
        ticker=ticker,
        name=f"{ticker} Systems",
        cik=f"{abs(hash(ticker)) % 10_000_000_000:010d}",
        exchange="NASDAQ",
        sector="Technology",
        active_from=datetime.now(UTC).date(),
        market_cap=Decimal("1200000000"),
        avg_daily_dollar_volume=Decimal("10000000"),
        last_price=Decimal("8.50"),
        market_data_as_of=datetime.now(UTC),
    )
    session.add(security)
    session.commit()
    return security


async def _crashed_pending_execution(
    session: Session,
) -> tuple[FakePortfolioSource, FakeExecutionClient, PaperExecutionService, Any]:
    portfolio_source = FakePortfolioSource()
    intent = _approved_intent(session, await portfolio_source.get_snapshot(), policy=True)
    client = FakeExecutionClient()
    service = PaperExecutionService(session, _settings(), client, portfolio_source)
    service.set_control(
        action="enable",
        reason="Enable bounded paper verification",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )
    client.crash_before_submit = True
    with pytest.raises(SystemExit):
        await service.submit_policy_entry(intent.id)
    client.crash_before_submit = False
    return portfolio_source, client, service, intent
