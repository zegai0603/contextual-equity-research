from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    CapitalStructureSnapshot,
    FundamentalSnapshot,
    PaperExecutionEvent,
    PaperExecutionRecord,
    ResearchCase,
    ValuationRun,
)
from quant_research.domain.enums import CaseStatus
from quant_research.domain.falsifiers import executable_falsifiers, intrinsic_value_monitoring
from quant_research.payload_hash import hash_payload
from quant_research.services.candidate_timing_contract import holding_period_reached
from quant_research.services.market_calendar import market_data_is_current
from quant_research.services.paper_case_check_context import (
    PaperCaseCheckContext,
    build_execution_case_check,
    load_paper_case_check_context,
)
from quant_research.services.paper_case_checks import (
    POSITION_REVIEW_EVENT_TYPE,
    is_terminally_settled,
)
from quant_research.services.paper_execution import PaperExecutionError
from quant_research.services.paper_execution_read_model import PaperExecutionReadModel
from quant_research.services.paper_monitoring_controls import effective_monitoring_controls
from quant_research.services.price_basis import current_open_position_quantity
from quant_research.services.research_intents import (
    approved_position_review_waivers,
    authenticated_exit_policy,
)


def _decimal(value: object) -> Decimal | None:
    try:
        return Decimal(str(value)) if value is not None else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _review_event_hash(
    *,
    entry_id: UUID,
    outcome: str,
    reviewer: str,
    rationale: str,
    review_input_hash: str,
    deadline: datetime | None,
    monitoring_controls_hash: str | None,
) -> str:
    return hash_payload(
        {
            "entry_execution_id": str(entry_id),
            "outcome": outcome,
            "reviewer": reviewer,
            "rationale": rationale.strip(),
            "review_input_hash": review_input_hash,
            "monitoring_controls_hash": monitoring_controls_hash,
            "next_evidence_deadline_at": (
                aware_datetime(deadline).isoformat() if deadline is not None else None
            ),
        }
    )


class PaperPositionReviewService:
    """Persist authenticated, prospective reviews without touching broker state."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def _automatic_terms(
        self,
        entry: PaperExecutionRecord,
        context: PaperCaseCheckContext,
        research_snapshot_id: UUID,
    ) -> tuple[str, datetime]:
        now = aware_datetime(utc_now())
        intent = context.intents.get(entry.trade_intent_id)
        latest = context.latest_same_security.get(intent.security_id) if intent else None
        if latest is None or latest[1].id != research_snapshot_id:
            raise PaperExecutionError("automatic review requires the latest prepared research")
        candidate, research = latest
        if candidate.security_id is None:
            raise PaperExecutionError("automatic review security is unavailable")
        if aware_datetime(research.as_of) > now or not market_data_is_current(research.as_of, now):
            raise PaperExecutionError("automatic review research is stale or future-dated")
        if any(
            invalidation.reason == "new_material_filing_or_event"
            and aware_datetime(invalidation.created_at) > aware_datetime(research.as_of)
            for invalidation in context.invalidations.get(entry.id, [])
        ):
            raise PaperExecutionError("automatic review research predates a material invalidation")
        observation = context.observations.get(entry.id)
        if (
            observation is not None
            and aware_datetime(observation.event_at) > aware_datetime(research.as_of)
            and observation.payload.get("trigger")
            not in {"evidence_window_overdue", "approval_contract_unassessable"}
        ):
            raise PaperExecutionError("automatic review research predates a monitoring observation")
        waived_gates = {
            waiver["gate"] for waiver in approved_position_review_waivers(entry, intent)
        }
        if any(gate not in waived_gates for gate in research.readiness_failures) or (
            research.payload.get("valuation_role") != "underwritten_target"
        ):
            raise PaperExecutionError("automatic review requires complete underwritten research")
        valuation = (
            self.session.get(ValuationRun, research.valuation_run_id)
            if research.valuation_run_id
            else None
        )
        if (
            valuation is None
            or not valuation.valid
            or valuation.candidate_id != candidate.id
            or aware_datetime(valuation.as_of) > aware_datetime(research.as_of)
        ):
            raise PaperExecutionError("automatic review requires a valid current valuation")
        lineage = research.payload.get("input_lineage") or {}
        for model, prefix in (
            (FundamentalSnapshot, "fundamental_snapshot"),
            (CapitalStructureSnapshot, "capital_structure_snapshot"),
        ):
            source = self.session.execute(
                select(model.id, model.as_of)
                .where(model.security_id == candidate.security_id)
                .order_by(model.as_of.desc(), model.id.desc())
                .limit(1)
            ).first()
            if (
                source is None
                or str(source.id) != lineage.get(f"{prefix}_id")
                or aware_datetime(source.as_of) > aware_datetime(research.as_of)
            ):
                raise PaperExecutionError(
                    "automatic review source lineage changed or is unavailable"
                )
        security = context.securities.get(candidate.security_id)
        try:
            market_as_of = aware_datetime(
                datetime.fromisoformat(str(lineage.get("market_data_as_of")))
            )
            deadline = aware_datetime(
                datetime.fromisoformat(
                    str(research.payload.get("assumptions", {}).get("evidence_deadline_at"))
                )
            )
        except (ValueError, TypeError):
            raise PaperExecutionError(
                "automatic review requires dated market and deadline evidence"
            ) from None
        if (
            security is None
            or security.market_data_as_of is None
            or market_as_of != aware_datetime(security.market_data_as_of)
            or market_as_of > aware_datetime(research.as_of)
            or not market_data_is_current(market_as_of, now)
        ):
            raise PaperExecutionError("automatic review market lineage changed or is stale")
        case = self.session.scalar(
            select(ResearchCase).where(ResearchCase.candidate_id == candidate.id)
        )
        if case is None or case.status not in {
            CaseStatus.UNTESTED,
            CaseStatus.ACCEPTED,
            CaseStatus.WATCH,
        }:
            raise PaperExecutionError("automatic review requires an eligible current research case")
        maximum_days = (
            (
                intent.risk_constraints.get("strategy", {})
                .get("exit", {})
                .get("maximum_holding_days")
            )
            if intent
            else None
        )
        if entry.first_filled_at is None or maximum_days is None:
            raise PaperExecutionError("maximum holding boundary is unavailable")
        deadline = min(
            deadline, aware_datetime(entry.first_filled_at) + timedelta(days=int(maximum_days))
        )
        if deadline <= now:
            raise PaperExecutionError("automatic review evidence deadline has expired")
        return "watch" if case.status == CaseStatus.WATCH else "keep", deadline

    def review_automatically(
        self, execution_id: UUID, *, research_snapshot_id: UUID
    ) -> dict[str, Any]:
        """Apply the authorized paper policy to an exact prepared research snapshot."""
        entry = self.session.scalar(
            select(PaperExecutionRecord)
            .where(PaperExecutionRecord.id == execution_id)
            .with_for_update()
        )
        if entry is None:
            raise LookupError("paper execution not found")
        context = load_paper_case_check_context(self.session, [entry])
        outcome, deadline = self._automatic_terms(entry, context, research_snapshot_id)
        check = build_execution_case_check(entry, context)
        if check is None or not check.get("review_input_hash"):
            raise PaperExecutionError("paper position review inputs are unavailable")
        proposal = (
            check.get("monitoring_controls_proposal")
            if not check.get("monitoring_controls")
            else None
        )
        return self.review(
            execution_id,
            outcome=outcome,
            rationale="Current research passed the autonomous paper position review policy.",
            typed_ticker=entry.symbol,
            expected_review_input_hash=check["review_input_hash"],
            next_evidence_deadline_at=deadline,
            reviewer="autonomous-paper-position-review.v1",
            expected_monitoring_controls_hash=proposal["hash"] if proposal else None,
            _policy_research_snapshot_id=research_snapshot_id,
        )

    def review(
        self,
        execution_id: UUID,
        *,
        outcome: str,
        rationale: str,
        typed_ticker: str,
        expected_review_input_hash: str,
        next_evidence_deadline_at: datetime | None,
        reviewer: str,
        expected_monitoring_controls_hash: str | None = None,
        _policy_research_snapshot_id: UUID | None = None,
    ) -> dict[str, Any]:
        entry = self.session.scalar(
            select(PaperExecutionRecord)
            .where(PaperExecutionRecord.id == execution_id)
            .with_for_update()
        )
        if entry is None:
            raise LookupError("paper execution not found")
        if entry.environment != "paper" or entry.side != "buy" or entry.filled_quantity <= 0:
            raise PaperExecutionError("only a filled paper entry can be reviewed")
        if is_terminally_settled(self.session, entry):
            raise PaperExecutionError("paper position is closed by a terminal settlement")
        if typed_ticker.strip().upper() != entry.symbol.upper():
            raise PaperExecutionError("typed ticker does not match the held position")
        sells = list(
            self.session.scalars(
                select(PaperExecutionRecord).where(
                    PaperExecutionRecord.trade_intent_id == entry.trade_intent_id,
                    PaperExecutionRecord.side == "sell",
                )
            )
        )

        event_hash = _review_event_hash(
            entry_id=entry.id,
            outcome=outcome,
            reviewer=reviewer,
            rationale=rationale,
            review_input_hash=expected_review_input_hash,
            deadline=next_evidence_deadline_at,
            monitoring_controls_hash=expected_monitoring_controls_hash,
        )
        existing = self.session.scalar(
            select(PaperExecutionEvent).where(
                PaperExecutionEvent.execution_id == entry.id,
                PaperExecutionEvent.event_hash == event_hash,
            )
        )
        if existing is not None:
            return PaperExecutionReadModel(self.session).execution_payload(entry)

        context = load_paper_case_check_context(self.session, [entry])
        case_check = build_execution_case_check(entry, context)
        if case_check is None:
            raise PaperExecutionError("paper position review inputs are unavailable")
        current_hash = str(case_check.get("review_input_hash") or "")
        if current_hash != expected_review_input_hash:
            raise PaperExecutionError("review inputs changed; refresh before submitting")

        now = aware_datetime(utc_now())
        if _policy_research_snapshot_id is not None:
            policy_outcome, policy_deadline = self._automatic_terms(
                entry, context, _policy_research_snapshot_id
            )
            if outcome != policy_outcome or next_evidence_deadline_at != policy_deadline:
                raise PaperExecutionError("automatic review policy inputs changed")
        portfolio = context.portfolio
        if (
            portfolio is None
            or portfolio.source_metadata.get("source") != "alpaca_paper"
            or portfolio.source_metadata.get("environment") != "paper"
            or portfolio.source_metadata.get("authoritative") is not True
            or now - aware_datetime(portfolio.as_of) > timedelta(minutes=5)
            or aware_datetime(portfolio.as_of) - now > timedelta(minutes=1)
        ):
            raise PaperExecutionError("a fresh authoritative paper portfolio is required")
        intent = context.intents.get(entry.trade_intent_id)
        prior_review = context.reviews.get(entry.id)
        try:
            exit_policy = authenticated_exit_policy(intent) if intent is not None else {}
        except ValueError as error:
            raise PaperExecutionError(str(error)) from error
        raw_controls, monitoring_controls = effective_monitoring_controls(
            intent, prior_review.payload if prior_review is not None else None
        )
        if expected_monitoring_controls_hash is not None:
            proposal = case_check.get("monitoring_controls_proposal")
            if outcome == "break":
                raise PaperExecutionError("break must not adopt monitoring controls")
            if not proposal or proposal.get("hash") != expected_monitoring_controls_hash:
                raise PaperExecutionError("monitoring controls proposal changed or is unavailable")
            if case_check.get("recommended_monitoring_decision") == "break":
                raise PaperExecutionError("a triggered break cannot be overridden")
            monitoring_controls = proposal
            raw_controls = proposal["falsifiers"]
            prospective_review = PaperExecutionEvent(
                id=uuid4(),
                execution_id=entry.id,
                created_at=now,
                event_at=now,
                payload={"monitoring_controls": proposal},
            )
            prospective_check = build_execution_case_check(
                entry,
                replace(context, reviews={**context.reviews, entry.id: prospective_review}),
            )
            if prospective_check is None:
                raise PaperExecutionError("prospective monitoring inputs are unavailable")
            case_check = prospective_check
        security = context.securities.get(intent.security_id) if intent is not None else None
        position = context.positions.get(intent.security_id) if intent is not None else None
        expected_open_quantity = (
            current_open_position_quantity(self.session, intent, entry, sells, basis_cutoff=now)
            if intent is not None
            else None
        )
        if expected_open_quantity is None:
            raise PaperExecutionError("approved price basis is unavailable")
        if expected_open_quantity <= 0:
            raise PaperExecutionError("paper position is already closed")
        if position is None or position.quantity != expected_open_quantity:
            raise PaperExecutionError("paper position must be reconciled before review")
        if security is None or not market_data_is_current(security.market_data_as_of, now):
            raise PaperExecutionError("current market data is required")
        mark = _decimal(case_check.get("paper_mark_price"))
        base = _decimal(case_check.get("base_value_per_share"))
        downside = _decimal(case_check.get("downside_value_per_share"))
        maximum_holding_days = case_check.get("maximum_holding_days")
        if outcome in {"keep", "watch"}:
            if not executable_falsifiers(raw_controls):
                raise PaperExecutionError(
                    "keep/watch requires executable monitoring controls; "
                    "explicitly adopt the proposal"
                )
            if next_evidence_deadline_at is None:
                raise PaperExecutionError("keep/watch requires a future evidence deadline")
            deadline = aware_datetime(next_evidence_deadline_at)
            if deadline <= now:
                raise PaperExecutionError("next evidence deadline must be in the future")
            if entry.first_filled_at is None or maximum_holding_days is None:
                raise PaperExecutionError("maximum holding boundary is unavailable")
            maximum_deadline = aware_datetime(entry.first_filled_at) + timedelta(
                days=int(maximum_holding_days)
            )
            if deadline > maximum_deadline:
                raise PaperExecutionError(
                    "next evidence deadline cannot extend the maximum holding period"
                )
            if holding_period_reached(
                now=now,
                entered_at=entry.first_filled_at,
                maximum_holding_days=int(maximum_holding_days),
            ):
                raise PaperExecutionError("maximum holding period requires exit")
            if mark is None:
                raise PaperExecutionError("current paper position mark is unavailable")
            if base is not None and mark >= base:
                raise PaperExecutionError("base-value target requires the existing exit workflow")
            if (
                not intrinsic_value_monitoring(exit_policy)
                and downside is not None
                and mark <= downside
            ):
                raise PaperExecutionError("downside threshold requires the existing exit workflow")
            if case_check.get("recommended_monitoring_decision") == "break":
                raise PaperExecutionError("a triggered break cannot be overridden")
            eligibility_failures = set(case_check.get("review_eligibility_failures") or [])
            eligibility_failures.discard("evidence_deadline_at")
            if (
                outcome == "keep" or _policy_research_snapshot_id is not None
            ) and eligibility_failures:
                raise PaperExecutionError(
                    "automatic keep/watch requires complete evidence; resolve the listed gaps"
                    if _policy_research_snapshot_id is not None
                    else (
                        "keep requires complete current evidence; "
                        "use watch or resolve the listed gaps"
                    )
                )
        elif next_evidence_deadline_at is not None:
            raise PaperExecutionError("break must not set a new evidence deadline")

        if _policy_research_snapshot_id is not None and prior_review is not None:
            prior = prior_review.payload
            prior_research_id = prior.get("policy_research_snapshot_id") or (
                (prior.get("prospective_baseline") or {}).get("same_security_research") or {}
            ).get("research_snapshot_id")
            latest = context.latest_same_security.get(intent.security_id) if intent else None
            same_research = (
                prior_research_id == str(_policy_research_snapshot_id)
                if prior_research_id
                else latest is None
                or aware_datetime(latest[1].as_of) <= aware_datetime(prior_review.created_at)
            )
            if same_research and prior.get("outcome") in {"keep", "watch"}:
                try:
                    prior_deadline = aware_datetime(
                        datetime.fromisoformat(str(prior.get("next_evidence_deadline_at")))
                    )
                except (ValueError, TypeError):
                    raise PaperExecutionError(
                        "prior position review deadline is unavailable"
                    ) from None
                if prior_deadline <= now:
                    raise PaperExecutionError(
                        "expired position review requires new qualified evidence"
                    )
                return PaperExecutionReadModel(self.session).execution_payload(entry)

        payload = {
            "schema_version": "position-review.v1",
            "environment": "paper",
            "entry_execution_id": str(entry.id),
            "trade_intent_id": str(entry.trade_intent_id),
            "symbol": entry.symbol.upper(),
            "open_quantity": str(expected_open_quantity),
            "outcome": outcome,
            "reviewer": reviewer,
            "reviewer_mode": (
                "autonomous_policy"
                if _policy_research_snapshot_id is not None
                else "authenticated_reviewer"
            ),
            **(
                {"policy_research_snapshot_id": str(_policy_research_snapshot_id)}
                if _policy_research_snapshot_id is not None
                else {}
            ),
            "rationale": rationale.strip(),
            "review_input_hash": current_hash,
            "review_evidence_hash": case_check.get("review_evidence_hash"),
            "prior_position_review_id": str(prior_review.id) if prior_review is not None else None,
            "next_evidence_deadline_at": (
                aware_datetime(next_evidence_deadline_at).isoformat()
                if next_evidence_deadline_at is not None
                else None
            ),
            "acknowledged_observation_id": (case_check.get("monitoring_observation") or {}).get(
                "event_id"
            ),
            "original_lineage_status": (case_check.get("lineage") or {}).get("status"),
            "original_entry_validated": (
                (case_check.get("lineage") or {}).get("status") == "frozen"
            ),
            "monitoring_controls": monitoring_controls,
            "prospective_baseline": {
                "same_security_research": case_check.get("same_security_research"),
                "case_id": case_check.get("case_id"),
                "case_status": case_check.get("case_status"),
                "case_readiness": case_check.get("case_readiness"),
                "paper_mark": case_check.get("paper_mark"),
                "current_review": case_check.get("current_review"),
                "falsifiers": case_check.get("falsifiers"),
                "review_eligibility_failures": case_check.get("review_eligibility_failures"),
                "approved_review_waivers": case_check.get("approved_review_waivers"),
            },
        }
        self.session.add(
            PaperExecutionEvent(
                execution_id=entry.id,
                event_hash=event_hash,
                event_type=POSITION_REVIEW_EVENT_TYPE,
                broker_status=entry.status,
                event_at=now,
                payload=payload,
            )
        )
        self.session.flush()
        self.session.commit()
        return PaperExecutionReadModel(self.session).execution_payload(entry)
