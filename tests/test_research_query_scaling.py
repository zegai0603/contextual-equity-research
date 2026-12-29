from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime
from quant_research.db.models import (
    Candidate,
    Claim,
    Document,
    EventCluster,
    FeatureSnapshot,
    FundamentalSnapshot,
    MarketEvent,
    PriceBar,
    Security,
    Source,
)
from quant_research.domain.enums import (
    CandidateStatus,
    ClaimKind,
    DetectorMaturity,
    DetectorType,
    EventArchetype,
    EvidenceTier,
    OpportunityOrigin,
    SourceType,
)
from quant_research.domain.source_schemas import FeatureInput
from quant_research.processing.scoring import execution_quality_score
from quant_research.services import reverse_expectations_scan
from quant_research.services.market_features import refresh_all_candidate_market_features
from quant_research.services.reverse_expectations_inputs import (
    preload_reverse_expectations_inputs,
)
from quant_research.services.reverse_expectations_scan import run_reverse_expectations_scan
from quant_research.services.universe import capture_security_eligibility


def _count_selects(session: Session, operation: Callable[[], Any]) -> tuple[int, Any]:
    statements: list[str] = []
    bind = session.get_bind()

    def capture(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append(statement)

    sqlalchemy_event.listen(bind, "before_cursor_execute", capture)
    try:
        result = operation()
    finally:
        sqlalchemy_event.remove(bind, "before_cursor_execute", capture)
    return len(statements), result


def _add_security(
    session: Session, suffix: int, *, observed_at: datetime | None = None
) -> Security:
    observed_at = observed_at or datetime(2026, 8, 17, 20, tzinfo=UTC)
    security = Security(
        ticker=f"T{suffix:03d}",
        name=f"Scaling Security {suffix}",
        cik=f"{suffix:010d}",
        exchange="NASDAQ",
        sector="Technology",
        active_from=date(2020, 1, 1),
        market_cap=Decimal("1200000000"),
        market_cap_as_of=observed_at,
        market_cap_source="fixture_sec_shares_x_consolidated_close",
        avg_daily_dollar_volume=Decimal("10000000"),
        liquidity_as_of=observed_at,
        liquidity_feed="sip",
        liquidity_observation_count=20,
        eligibility_price=Decimal("10"),
        eligibility_price_as_of=observed_at,
        last_price=Decimal("10"),
        market_data_as_of=observed_at,
    )
    session.add(security)
    session.flush()
    capture_security_eligibility(session, security, captured_at=observed_at)
    return security


def test_reverse_scan_select_count_is_constant_as_universe_grows(session: Session) -> None:
    as_of = datetime(2026, 8, 18, 22, tzinfo=UTC)
    _add_security(session, 0, observed_at=as_of - timedelta(hours=1))
    session.commit()

    one_count, one_result = _count_selects(
        session, lambda: run_reverse_expectations_scan(session, as_of)
    )
    assert one_result == []

    for suffix in range(1, 7):
        _add_security(session, suffix, observed_at=as_of - timedelta(hours=1))
    session.commit()
    many_count, many_result = _count_selects(
        session, lambda: run_reverse_expectations_scan(session, as_of)
    )

    assert many_result == []
    assert many_count == one_count
    # Active research and completed negative diagnostics each use one bounded cohort read; the
    # discovery coverage proof adds three scan-wide reads (feed polls, filings, feed failures).
    assert many_count <= 13


def test_reverse_scan_preloads_inputs_in_bounded_batches(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    as_of = datetime(2026, 8, 18, 22, tzinfo=UTC)
    for suffix in range(1, 7):
        _add_security(session, suffix, observed_at=as_of - timedelta(hours=1))
    session.commit()
    observed_batch_sizes: list[int] = []
    original = reverse_expectations_scan.preload_reverse_expectations_inputs

    def recording_preload(*args: Any, **kwargs: Any) -> Any:
        observed_batch_sizes.append(len(args[1]))
        return original(*args, **kwargs)

    monkeypatch.setattr(reverse_expectations_scan, "REVERSE_SCAN_BATCH_SIZE", 2)
    monkeypatch.setattr(
        reverse_expectations_scan,
        "preload_reverse_expectations_inputs",
        recording_preload,
    )

    assert run_reverse_expectations_scan(session, as_of) == []
    assert observed_batch_sizes
    assert max(observed_batch_sizes) <= 2


def test_reverse_input_preload_fetches_manifest_documents_once_per_batch(
    session: Session,
) -> None:
    as_of = datetime(2026, 8, 18, 22, tzinfo=UTC)
    source = _add_source(session)
    targets: list[tuple[Security, datetime]] = []
    for suffix in range(1, 7):
        security = _add_security(session, suffix, observed_at=as_of - timedelta(hours=1))
        _event, _claim, document = _add_event_graph(
            session,
            source,
            security,
            suffix,
            as_of - timedelta(hours=2),
            with_claim=False,
        )
        session.add(
            FundamentalSnapshot(
                security_id=security.id,
                as_of=as_of - timedelta(hours=1),
                fiscal_period="latest_available",
                metrics={
                    "sec_filing_evidence_manifest": {
                        "documents": [{"document_id": str(document.id)}]
                    }
                },
                source_document_ids=[],
                calculation_version="fixture.v1",
            )
        )
        targets.append((security, as_of))
    session.commit()

    one_count, one = _count_selects(
        session,
        lambda: preload_reverse_expectations_inputs(
            session,
            targets[:1],
            maturity=DetectorMaturity.EXPERIMENTAL,
        ),
    )
    many_count, many = _count_selects(
        session,
        lambda: preload_reverse_expectations_inputs(
            session,
            targets,
            maturity=DetectorMaturity.EXPERIMENTAL,
        ),
    )

    assert len(one[0].filing_documents_by_id) == 1
    assert len(many[0].filing_documents_by_id) == 6
    assert many_count == one_count == 4


def test_reverse_input_preload_prefers_sip_when_price_timestamps_tie(
    session: Session,
) -> None:
    as_of = datetime(2026, 8, 18, 22, tzinfo=UTC)
    security = _add_security(session, 1, observed_at=as_of - timedelta(hours=1))
    databento = PriceBar(
        security_id=security.id,
        timestamp=as_of - timedelta(minutes=5),
        open=Decimal("9"),
        high=Decimal("9"),
        low=Decimal("9"),
        close=Decimal("9"),
        volume=1_000,
        feed="databento_equs_summary_1d",
        delay_seconds=0,
        created_at=as_of,
    )
    sip = PriceBar(
        security_id=security.id,
        timestamp=databento.timestamp,
        open=Decimal("10"),
        high=Decimal("10"),
        low=Decimal("10"),
        close=Decimal("10"),
        volume=1_000,
        feed="sip",
        delay_seconds=0,
        created_at=as_of,
    )
    session.add_all([databento, sip])
    session.commit()

    selected = preload_reverse_expectations_inputs(
        session,
        [(security, as_of)],
        maturity=DetectorMaturity.EXPERIMENTAL,
    )[0]

    assert selected.price is not None
    assert selected.price[0] == Decimal("10")
    assert aware_datetime(selected.price[1]) == aware_datetime(sip.timestamp)
    assert selected.price[2] == str(sip.id)


def _add_source(session: Session) -> Source:
    source = Source(
        name="scaling-source",
        source_type=SourceType.ISSUER_IR,
        evidence_tier=EvidenceTier.PRIMARY,
        retrieval_policy={},
        permitted_retention="metadata_and_source_copy",
    )
    session.add(source)
    session.flush()
    return source


def _add_event_graph(
    session: Session,
    source: Source,
    security: Security,
    suffix: int,
    published_at: datetime,
    *,
    with_claim: bool,
) -> tuple[MarketEvent, Claim | None, Document]:
    text = "The issuer disclosed a litigation recovery of USD 10 million."
    document = Document(
        source_id=source.id,
        provider_id=f"scaling-{suffix}",
        canonical_url=f"https://example.com/scaling-{suffix}",
        title=f"Scaling disclosure {suffix}",
        content_type="text/plain",
        object_key=f"scaling/{suffix}.txt",
        normalized_text=text,
        sha256=f"{suffix:064x}",
        simhash=suffix,
        market_session="after_hours",
        published_at=published_at,
        first_seen_at=published_at,
        retrieved_at=published_at,
        effective_at=published_at,
        provider_metadata={},
    )
    session.add(document)
    session.flush()
    cluster = EventCluster(
        canonical_document_id=document.id,
        cluster_key=f"scaling-cluster-{suffix}",
        headline=document.title,
    )
    session.add(cluster)
    session.flush()
    market_event = MarketEvent(
        event_cluster_id=cluster.id,
        security_id=security.id,
        archetype=EventArchetype.CORPORATE_ACTION,
        subtype="litigation_recovery",
        headline=document.title,
        summary=text,
        confidence=0.99,
        entity_confidence=0.99,
        financial_drivers=["contingent recovery"],
        published_at=published_at,
    )
    session.add(market_event)
    session.flush()
    claim = None
    if with_claim:
        claim = Claim(
            market_event_id=market_event.id,
            document_id=document.id,
            actor="Issuer",
            action="Litigation recovery of USD 10 million",
            kind=ClaimKind.FACT,
            metric="gross_recovery",
            value=Decimal("10"),
            unit="USD_million",
            period="current",
            conditions="Subject to final settlement",
            evidence_start=0,
            evidence_end=len(text),
            evidence_text=text,
            confidence=0.99,
        )
        session.add(claim)
        session.flush()
    return market_event, claim, document


def _eligible_security_fixture(
    session: Session,
    as_of: datetime,
) -> tuple[Security, Claim]:
    source = _add_source(session)
    security = session.query(Security).filter_by(ticker="TEST").one()
    security.market_cap_as_of = as_of - timedelta(hours=1)
    security.liquidity_as_of = as_of - timedelta(hours=1)
    security.eligibility_price_as_of = as_of - timedelta(hours=1)
    capture_security_eligibility(session, security, captured_at=as_of - timedelta(hours=1))
    _, claim, _ = _add_event_graph(
        session,
        source,
        security,
        1,
        as_of - timedelta(hours=6),
        with_claim=True,
    )
    session.commit()
    assert claim is not None
    return security, claim


def _add_market_candidate(
    session: Session, security: Security, market_event: MarketEvent, suffix: int
) -> Candidate:
    features = FeatureInput(
        event_materiality=10,
        novelty=8,
        fundamental_impact=10,
        expectations_gap=0,
        valuation_support=5,
        evidence_quality=10,
    )
    snapshot = FeatureSnapshot(
        market_event_id=market_event.id,
        security_id=security.id,
        as_of=market_event.published_at,
        features=features.model_dump(mode="json"),
        source_timestamps={"as_of": market_event.published_at.isoformat()},
        calculation_version=f"screen.v1.{suffix}",
    )
    session.add(snapshot)
    session.flush()
    candidate = Candidate(
        market_event_id=market_event.id,
        security_id=security.id,
        detector_type=DetectorType.EARNINGS_GUIDANCE,
        origin_type=OpportunityOrigin.MARKET_EVENT,
        as_of=market_event.published_at,
        feature_snapshot_id=snapshot.id,
        status=CandidateStatus.SCORED,
        gross_score=43,
        penalty_score=0,
        final_score=43,
        bucket="C - screen flag only",
        urgent=False,
        detector_status="experimental",
        score_components={"expectations_gap": 0},
        hard_gate_failures=[],
        why_surfaced="Fixture market event",
        first_rejection="Fixture downside",
        missing_evidence=[],
        research_priority={},
    )
    session.add(candidate)
    session.flush()
    return candidate


def test_market_refresh_batches_context_history_benchmarks_and_commit(session: Session) -> None:
    published_at = datetime(2026, 8, 18, 15, tzinfo=UTC)
    source = _add_source(session)
    security = session.query(Security).filter_by(ticker="TEST").one()
    market_event, _claim, _document = _add_event_graph(
        session,
        source,
        security,
        100,
        published_at,
        with_claim=False,
    )
    benchmark = Security(
        ticker="XLK",
        name="Technology benchmark",
        exchange="NYSE",
        sector="Technology",
        security_type="etf",
        active_from=date(2020, 1, 1),
    )
    session.add(benchmark)
    session.flush()
    for security_id, closes in (
        (security.id, (Decimal("10"), Decimal("8"), Decimal("9"))),
        (benchmark.id, (Decimal("100"), Decimal("99"), Decimal("101"))),
    ):
        for offset, close in zip((-1, 1, 2), closes, strict=True):
            session.add(
                PriceBar(
                    security_id=security_id,
                    timestamp=published_at + timedelta(hours=offset),
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    volume=1_000_000,
                    feed="sip",
                    delay_seconds=0,
                )
            )
    first_candidate = _add_market_candidate(session, security, market_event, 1)
    session.commit()

    commit_count = 0

    def after_commit(_session: Session) -> None:
        nonlocal commit_count
        commit_count += 1

    sqlalchemy_event.listen(session, "after_commit", after_commit)
    try:
        one_count, one_result = _count_selects(
            session, lambda: refresh_all_candidate_market_features(session)
        )
        assert one_result == 1
        assert commit_count == 1
        session.refresh(first_candidate)
        assert first_candidate.pre_event_price == Decimal("10")
        assert first_candidate.post_event_price == Decimal("8")
        assert first_candidate.current_review_price == Decimal("9")
        assert first_candidate.research_priority["market_reaction"][
            "sector_adjusted_return"
        ] == pytest.approx(-0.19)
        assert first_candidate.final_score == 62
        assert first_candidate.research_priority["research_priority_score"] == 62
        assert (
            execution_quality_score(first_candidate.final_score, first_candidate.score_components)
            == 43
        )

        for suffix in range(2, 7):
            _add_market_candidate(session, security, market_event, suffix)
        session.commit()
        commit_count = 0
        many_count, many_result = _count_selects(
            session, lambda: refresh_all_candidate_market_features(session)
        )
    finally:
        sqlalchemy_event.remove(session, "after_commit", after_commit)

    assert many_result == 6
    assert commit_count == 1
    assert many_count == one_count
    assert many_count <= 9


def test_market_refresh_does_not_use_zero_for_missing_benchmark_bracket(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    published_at = datetime(2026, 8, 18, 15, tzinfo=UTC)
    source = _add_source(session)
    security = session.query(Security).filter_by(ticker="TEST").one()
    market_event, _claim, _document = _add_event_graph(
        session,
        source,
        security,
        101,
        published_at,
        with_claim=False,
    )
    benchmark = Security(
        ticker="XLK",
        name="Technology benchmark",
        exchange="NYSE",
        sector="Technology",
        security_type="etf",
        active_from=date(2020, 1, 1),
    )
    session.add(benchmark)
    session.flush()
    for close, offset in ((Decimal("10"), -1), (Decimal("8"), 1)):
        session.add(
            PriceBar(
                security_id=security.id,
                timestamp=published_at + timedelta(hours=offset),
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1_000_000,
                feed="sip",
                delay_seconds=0,
            )
        )
    session.add(
        PriceBar(
            security_id=benchmark.id,
            timestamp=published_at - timedelta(hours=1),
            open=Decimal("100"),
            high=Decimal("100"),
            low=Decimal("100"),
            close=Decimal("100"),
            volume=1_000_000,
            feed="sip",
            delay_seconds=0,
        )
    )
    candidate = _add_market_candidate(session, security, market_event, 1)
    session.commit()

    assert refresh_all_candidate_market_features(session) == 1

    session.refresh(candidate)
    assert candidate.pre_event_price == Decimal("10")
    assert candidate.post_event_price == Decimal("8")
    assert candidate.current_review_price == Decimal("8")
    assert candidate.score_components == {"expectations_gap": 0}
    assert candidate.final_score == 43
    assert candidate.research_priority["market_reaction_refresh"]["status"] == (
        "unavailable_benchmark_bracket"
    )
    assert "benchmark XLK lacks an event bracket" in caplog.text
