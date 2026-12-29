from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    CapitalStructureSnapshot,
    EvidenceItem,
    FundamentalSnapshot,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
    ResearchApproval,
    ResearchCase,
    ResearchSnapshot,
    Security,
)
from quant_research.domain.enums import CandidateStatus, DetectorMaturity
from quant_research.domain.falsifiers import automatic_monitoring_policy, executable_falsifiers
from quant_research.domain.research_schemas import EvidenceItemInput
from quant_research.payload_hash import hash_payload as _hash_payload
from quant_research.services.evaluation import resolved_core_evidence_gaps
from quant_research.services.fundamentals import capital_debt_assumption, current_capital_bridge
from quant_research.services.market_calendar import market_data_is_current
from quant_research.services.paper_case_checks import is_terminally_settled
from quant_research.services.price_basis import current_open_position_quantity
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_intents import (
    invalidate_trade_intents,
    lock_candidate,
    observe_held_security_change,
)
from quant_research.services.research_policy import decision_sensitivity_contract
from quant_research.services.research_valuation import (
    build_research_packet,
    create_valuation_run,
    prepare_valuation_contract,
)
from quant_research.services.review import ReviewService
from quant_research.services.sec_obligation_resolution import (
    claims_evidence_matches_inputs,
    verified_claims_adjustment,
)


def production_research_readiness(
    *,
    priority: dict[str, Any],
    assumptions: dict[str, Any],
    reliable_core_evidence: bool,
    has_market_event: bool,
    unresolved_core_gaps: list[str],
    maturity: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Pure readiness boundary shared by production and historical reconstruction."""

    falsifiers = [
        item.model_dump(mode="json")
        for item in executable_falsifiers(assumptions.get("falsifiers"))
    ]
    readiness: list[str] = []
    try:
        automatic_monitoring_policy(assumptions)
    except ValueError:
        readiness.append("invalid_automatic_monitoring_policy")
    if len(falsifiers) < 2:
        readiness.append("missing_two_executable_falsifiers")
    if not assumptions.get("catalyst_or_evidence_window"):
        readiness.append("missing_catalyst_or_next_evidence_window")
    for field in ("variant_wedge", "market_implied_assumption", "economic_mechanism"):
        if not priority.get(field):
            readiness.append(f"missing_{field}")
    if not reliable_core_evidence and not has_market_event:
        readiness.append("missing_source_linked_core_evidence")
    readiness.extend(f"unresolved_core_evidence:{gap}" for gap in unresolved_core_gaps)
    if maturity != DetectorMaturity.MATURE.value:
        readiness.append("experimental_detector_below_historical_gate")
    return falsifiers, readiness


class ResearchSnapshotService:
    def __init__(self, session: Session, *, object_store: Any = None) -> None:
        self.session = session
        self.object_store = object_store

    def create_research_snapshot(
        self,
        candidate_id: UUID,
        assumptions: dict[str, Any] | None = None,
        *,
        held_review_entry_id: UUID | None = None,
    ) -> ResearchSnapshot:
        candidate = lock_candidate(self.session, candidate_id)
        if held_review_entry_id is not None:
            self._validate_held_review(candidate, held_review_entry_id)
        security = self._security(candidate)
        decision_as_of = utc_now()
        capital_structure = self.session.scalar(
            select(CapitalStructureSnapshot)
            .where(
                CapitalStructureSnapshot.security_id == security.id,
                CapitalStructureSnapshot.as_of <= decision_as_of,
            )
            .order_by(CapitalStructureSnapshot.as_of.desc())
            .limit(1)
        )
        fundamental_snapshot = self.session.scalar(
            select(FundamentalSnapshot)
            .where(
                FundamentalSnapshot.security_id == security.id,
                FundamentalSnapshot.as_of <= decision_as_of,
            )
            .order_by(FundamentalSnapshot.as_of.desc())
            .limit(1)
        )
        assumptions = dict(assumptions or {})
        evidence_deadline = assumptions.get("evidence_deadline_at") or candidate.expires_at
        assumptions["evidence_deadline_at"] = (
            aware_datetime(evidence_deadline).isoformat()
            if isinstance(evidence_deadline, datetime)
            else str(evidence_deadline)
            if evidence_deadline
            else None
        )
        evidence = list(
            self.session.scalars(
                select(EvidenceItem)
                .where(EvidenceItem.candidate_id == candidate.id)
                .order_by(EvidenceItem.created_at)
            )
        )
        evidence = [
            item
            for item in evidence
            if item.evidence_type != "common_equity_bridge"
            or claims_evidence_matches_inputs(item, fundamental_snapshot, capital_structure)
        ]
        priority = candidate.research_priority or {}
        current_price = security.last_price
        readiness: list[str] = []
        if current_price is None:
            readiness.append("missing_current_review_price")
        market_data_as_of = security.market_data_as_of
        if not market_data_is_current(market_data_as_of):
            readiness.append("stale_current_review_price")
        if not security.avg_daily_dollar_volume:
            readiness.append("missing_current_liquidity")
        narrative_falsifiers = list(priority.get("falsifiers", []))
        reliable_core_evidence = [
            item
            for item in evidence
            if item.role.value == "core"
            and item.status == "active"
            and item.confidence >= 0.70
            and (item.source_url or item.document_id is not None or item.claim_id is not None)
        ]
        resolved_core_gaps = resolved_core_evidence_gaps(evidence)
        priority_missing_core = priority.get("missing_core_evidence", [])
        unresolved_core_gaps = (
            [str(gap) for gap in priority_missing_core if str(gap) not in resolved_core_gaps]
            if isinstance(priority_missing_core, list)
            else []
        )
        maturity = candidate.detector_status
        falsifiers, policy_readiness = production_research_readiness(
            priority=priority,
            assumptions=assumptions,
            reliable_core_evidence=bool(reliable_core_evidence),
            has_market_event=candidate.market_event_id is not None,
            unresolved_core_gaps=unresolved_core_gaps,
            maturity=maturity,
        )
        readiness.extend(policy_readiness)
        if capital_structure is None:
            readiness.append("missing_current_common_equity_bridge")
        elif utc_now() - aware_datetime(capital_structure.as_of) > timedelta(days=140):
            readiness.append("stale_capital_structure_snapshot")
        current_capital = (
            current_capital_bridge(
                capital_structure,
                security,
                fundamental_snapshot,
                require_cash=not bool(
                    isinstance(assumptions.get("valuation_contract"), dict)
                    and isinstance(assumptions["valuation_contract"].get("scenario"), dict)
                    and assumptions["valuation_contract"]["scenario"].get(
                        "parent_earnings_capitalization"
                    )
                ),
            )
            if capital_structure is not None
            else None
        )
        if capital_structure is not None and current_capital is None:
            readiness.append("missing_current_market_price_or_compatible_capital_inputs")

        valuation_contract, base_value, downside_value = prepare_valuation_contract(
            assumptions,
            current_price=current_price,
            capital_structure=capital_structure,
            current_capital=current_capital,
            readiness=readiness,
            fundamental_snapshot=fundamental_snapshot,
            session=self.session,
            object_store=self.object_store,
            verified_additional_claims=verified_claims_adjustment(
                self.session,
                candidate,
                assumptions,
                capital_structure,
                fundamental_snapshot=fundamental_snapshot,
                object_store=self.object_store,
            ),
        )
        valuation_role = assumptions.get("valuation_role")
        if valuation_role not in {"screen_diagnostic", "underwritten_target"}:
            readiness.append("missing_valuation_role")
        elif valuation_role == "screen_diagnostic":
            readiness.append("screen_diagnostic_not_underwritten_target")
        decision_sensitivity, sensitivity_failures = decision_sensitivity_contract(
            assumptions,
            unresolved_gaps=unresolved_core_gaps,
            current_price=current_price,
        )
        readiness.extend(sensitivity_failures)

        research_input_hash = _hash_payload(
            {
                "candidate_id": str(candidate.id),
                "priority": priority,
                "assumptions": assumptions,
                "falsifiers": falsifiers,
                "evidence": [
                    {
                        "id": str(item.id),
                        "status": item.status,
                        "role": item.role.value,
                        "statement": item.statement,
                        "source_url": item.source_url,
                        "document_id": str(item.document_id) if item.document_id else None,
                        "claim_id": str(item.claim_id) if item.claim_id else None,
                        "evidence_text": item.evidence_text,
                        "confidence": item.confidence,
                        "provenance": item.provenance,
                    }
                    for item in evidence
                ],
                "security": {
                    "price": str(current_price) if current_price is not None else None,
                    "market_data_as_of": (
                        market_data_as_of.isoformat() if market_data_as_of else None
                    ),
                    "average_daily_dollar_volume": (
                        str(security.avg_daily_dollar_volume)
                        if security.avg_daily_dollar_volume is not None
                        else None
                    ),
                },
                "capital_structure": (
                    {
                        "id": str(capital_structure.id),
                        "as_of": capital_structure.as_of.isoformat(),
                        "current_shares": str(capital_structure.current_shares),
                        "cash": str(capital_structure.cash),
                        "debt": str(capital_structure.debt),
                        "calculation_version": capital_structure.calculation_version,
                        "source_document_ids": capital_structure.source_document_ids,
                        "debt_assumption": (
                            capital_debt_assumption(fundamental_snapshot)
                            if fundamental_snapshot is not None
                            else None
                        ),
                        "other_senior_claims": str(capital_structure.other_senior_claims),
                    }
                    if capital_structure is not None
                    else None
                ),
                "fundamental_snapshot": (
                    {
                        "id": str(fundamental_snapshot.id),
                        "as_of": fundamental_snapshot.as_of.isoformat(),
                        "calculation_version": fundamental_snapshot.calculation_version,
                        "source_document_ids": fundamental_snapshot.source_document_ids,
                    }
                    if fundamental_snapshot is not None
                    else None
                ),
                "readiness": sorted(set(readiness)),
                "decision_sensitivity": decision_sensitivity,
            }
        )
        latest_snapshot = self.session.scalar(
            select(ResearchSnapshot)
            .where(ResearchSnapshot.candidate_id == candidate.id)
            .order_by(ResearchSnapshot.version.desc())
        )
        if (
            latest_snapshot is not None
            and latest_snapshot.payload.get("input_hash") == research_input_hash
        ):
            target_status = (
                CandidateStatus.VALUATION_READY
                if latest_snapshot.valuation_run_id
                else CandidateStatus.EVIDENCE_GATHERING
            )
            if (
                held_review_entry_id is None
                and candidate.status
                in {
                    CandidateStatus.DAILY_QUEUE,
                    CandidateStatus.EVIDENCE_GATHERING,
                }
                and candidate.status != target_status
            ):
                ReviewService(self.session).transition_candidate(
                    candidate,
                    target_status,
                    reason="research_snapshot_reused",
                    actor="research-workflow",
                    workflow_name="create_research_snapshot",
                    workflow_run_id=research_input_hash,
                    effective_at=latest_snapshot.as_of,
                )
            self.session.commit()
            return latest_snapshot

        valuation = create_valuation_run(
            self.session,
            candidate,
            valuation_contract,
            current_price=current_price,
            base_value=base_value,
            downside_value=downside_value,
            assumptions=assumptions,
        )

        version = (
            self.session.scalar(
                select(func.max(ResearchSnapshot.version)).where(
                    ResearchSnapshot.candidate_id == candidate.id
                )
            )
            or 0
        ) + 1
        packet = build_research_packet(
            candidate,
            security,
            evidence,
            priority=priority,
            assumptions=assumptions,
            falsifiers=falsifiers,
            input_hash=research_input_hash,
            valuation=valuation,
            valuation_contract=valuation_contract,
            capital_structure=capital_structure,
            current_capital=current_capital,
            decision_sensitivity=decision_sensitivity,
            valuation_role=str(valuation_role) if valuation_role else None,
            fundamental_snapshot=fundamental_snapshot,
        )
        packet["narrative_falsifiers"] = narrative_falsifiers
        packet["input_lineage"] = {
            "schema_version": "research-input-lineage.v1",
            "fundamental_snapshot_id": (
                str(fundamental_snapshot.id) if fundamental_snapshot is not None else None
            ),
            "fundamental_snapshot_as_of": (
                aware_datetime(fundamental_snapshot.as_of).isoformat()
                if fundamental_snapshot is not None
                else None
            ),
            "capital_structure_snapshot_id": (
                str(capital_structure.id) if capital_structure is not None else None
            ),
            "capital_structure_snapshot_as_of": (
                aware_datetime(capital_structure.as_of).isoformat()
                if capital_structure is not None
                else None
            ),
            "market_data_as_of": (
                aware_datetime(market_data_as_of).isoformat() if market_data_as_of else None
            ),
        }
        snapshot = ResearchSnapshot(
            candidate_id=candidate.id,
            version=version,
            as_of=utc_now(),
            valuation_run_id=valuation.id if valuation else None,
            payload=packet,
            evidence_hash=_hash_payload(packet),
            readiness_failures=readiness,
        )
        self.session.add(snapshot)
        self.session.flush()
        observe_held_security_change(
            self.session,
            security_id=security.id,
            trigger="new_same_security_research",
            observed={
                "security_id": str(security.id),
                "candidate_id": str(candidate.id),
                "research_snapshot_id": str(snapshot.id),
                "research_snapshot_version": snapshot.version,
                "research_as_of": aware_datetime(snapshot.as_of).isoformat(),
                "research_evidence_hash": snapshot.evidence_hash,
                "valuation_run_id": (
                    str(snapshot.valuation_run_id) if snapshot.valuation_run_id else None
                ),
            },
            decision="review",
            event_at=snapshot.as_of,
        )
        if held_review_entry_id is None:
            invalidate_trade_intents(
                self.session,
                candidate_id=candidate.id,
                reason="research_snapshot_changed",
                observed_hash=snapshot.evidence_hash,
                details={"research_snapshot_id": str(snapshot.id), "version": snapshot.version},
            )
            ReviewService(self.session).materialize_case(candidate, snapshot)
            ReviewService(self.session).transition_candidate(
                candidate,
                CandidateStatus.VALUATION_READY
                if valuation
                else CandidateStatus.EVIDENCE_GATHERING,
                reason="research_snapshot_created",
                actor="research-workflow",
                workflow_name="create_research_snapshot",
                workflow_run_id=snapshot.evidence_hash,
                effective_at=snapshot.as_of,
            )
        elif (
            self.session.scalar(
                select(ResearchCase.id).where(ResearchCase.candidate_id == candidate.id)
            )
            is None
            and self.session.scalar(
                select(ResearchApproval.id).where(ResearchApproval.candidate_id == candidate.id)
            )
            is None
        ):
            # Do not rewrite a case or reconstruct absent approval-era history.
            ReviewService(self.session).materialize_case(candidate, snapshot)
        self.session.commit()
        self.session.refresh(snapshot)
        return snapshot

    def _validate_held_review(self, candidate: Candidate, entry_id: UUID) -> None:
        entry = self.session.get(PaperExecutionRecord, entry_id)
        intent = (
            self.session.get(ApprovedTradeIntentRecord, entry.trade_intent_id) if entry else None
        )
        if (
            entry is None
            or entry.environment != "paper"
            or entry.side != "buy"
            or entry.filled_quantity <= 0
            or intent is None
            or intent.security_id != candidate.security_id
            or is_terminally_settled(self.session, entry)
        ):
            raise ResearchReadinessError("held review requires a matching open filled paper entry")
        portfolio = self.session.scalar(
            select(PortfolioSnapshot)
            .where(PortfolioSnapshot.source_metadata["source"].as_string() == "alpaca_paper")
            .order_by(PortfolioSnapshot.as_of.desc(), PortfolioSnapshot.id.desc())
        )
        now = utc_now()
        if (
            portfolio is None
            or portfolio.source_metadata.get("environment") != "paper"
            or portfolio.source_metadata.get("authoritative") is not True
            or not -timedelta(minutes=1)
            <= now - aware_datetime(portfolio.as_of)
            <= timedelta(minutes=5)
        ):
            raise ResearchReadinessError(
                "held review requires a fresh authoritative paper portfolio"
            )
        position = self.session.scalar(
            select(PortfolioPosition).where(
                PortfolioPosition.portfolio_snapshot_id == portfolio.id,
                PortfolioPosition.security_id == candidate.security_id,
            )
        )
        sells = list(
            self.session.scalars(
                select(PaperExecutionRecord).where(
                    PaperExecutionRecord.trade_intent_id == intent.id,
                    PaperExecutionRecord.side == "sell",
                )
            )
        )
        quantity = current_open_position_quantity(
            self.session, intent, entry, sells, basis_cutoff=now
        )
        if position is None or quantity is None or quantity <= 0 or position.quantity != quantity:
            raise ResearchReadinessError("held review requires a reconciled open paper quantity")

    def add_evidence(
        self, candidate_id: UUID, item: EvidenceItemInput
    ) -> tuple[EvidenceItem, ResearchSnapshot]:
        candidate = lock_candidate(self.session, candidate_id)
        existing = list(
            self.session.scalars(
                select(EvidenceItem)
                .where(EvidenceItem.candidate_id == candidate.id)
                .order_by(EvidenceItem.created_at.desc())
            )
        )
        evidence = next(
            (
                prior
                for prior in existing
                if prior.status == "active"
                and prior.role == item.role
                and prior.evidence_type == item.evidence_type
                and prior.statement == item.statement
                and prior.source_url == item.source_url
                and prior.evidence_text == item.evidence_text
                and prior.confidence == item.confidence
                and prior.provenance == item.provenance
            ),
            None,
        )
        if evidence is None:
            evidence = EvidenceItem(
                candidate_id=candidate.id,
                role=item.role,
                evidence_type=item.evidence_type,
                statement=item.statement,
                source_url=item.source_url,
                evidence_text=item.evidence_text,
                confidence=item.confidence,
                provenance=item.provenance,
            )
            self.session.add(evidence)
            self.session.flush()
        try:
            snapshot = self.create_research_snapshot(candidate.id, item.assumptions)
        except BaseException:
            self.session.rollback()
            raise
        return evidence, snapshot

    def _security(self, candidate: Candidate) -> Security:
        security_id = candidate.security_id
        if security_id is None and candidate.market_event is not None:
            security_id = candidate.market_event.security_id
        security = self.session.get(Security, security_id) if security_id else None
        if security is None:
            raise ResearchReadinessError("candidate has no resolved security")
        return security
