import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.db.models import Security, SecurityEligibilitySnapshot
from quant_research.domain.source_schemas import SecurityInput
from quant_research.services.market_calendar import (
    is_us_equity_session,
    latest_completed_us_equity_session,
)

EXCLUDED_SECTORS = {"financials", "banks", "insurance", "biotechnology"}
ELIGIBLE_TYPES = {"common_stock", "adr"}
CONSOLIDATED_LIQUIDITY_FEEDS = {"sip", "databento_equs_summary_1d"}
MINIMUM_MARKET_CAP = Decimal("500000000")
MINIMUM_AVERAGE_DAILY_DOLLAR_VOLUME = Decimal("5000000")
MINIMUM_PRICE = Decimal("2")
MINIMUM_LIQUIDITY_OBSERVATIONS = 20
MAX_ELIGIBILITY_COMPLETED_SESSION_LAG = 0


class EligibilityStatus(StrEnum):
    ELIGIBLE = "eligible"
    POLICY_INELIGIBLE = "policy_ineligible"
    DATA_UNAVAILABLE = "eligibility_data_unavailable"


@dataclass(frozen=True)
class EligibilityAssessment:
    status: EligibilityStatus
    policy_failures: tuple[str, ...]
    data_failures: tuple[str, ...]

    @property
    def eligible(self) -> bool:
        return self.status == EligibilityStatus.ELIGIBLE

    def as_payload(self) -> dict[str, object]:
        return {
            "status": self.status.value,
            "policy_failures": list(self.policy_failures),
            "data_failures": list(self.data_failures),
        }


@dataclass(frozen=True)
class EligibilityUniverseSummary:
    assessed: int
    eligible: int
    policy_ineligible: int
    data_unavailable: int
    stale_provenance: int
    stale_market_cap_provenance: int
    stale_liquidity_provenance: int
    stale_price_provenance: int

    @property
    def broad_stale_provenance(self) -> bool:
        return self.assessed > 0 and self.stale_provenance * 2 >= self.assessed

    @property
    def status(self) -> str:
        return (
            "degraded_zero_eligible"
            if self.eligible == 0
            else "degraded_broad_stale_provenance"
            if self.broad_stale_provenance
            else "ok_with_explicit_unavailability"
            if self.data_unavailable
            else "ok"
        )

    def as_payload(self) -> dict[str, object]:
        return {
            "status": self.status,
            "assessed": self.assessed,
            "eligible": self.eligible,
            "policy_ineligible": self.policy_ineligible,
            "data_unavailable": self.data_unavailable,
            "stale_provenance": self.stale_provenance,
            "stale_market_cap_provenance": self.stale_market_cap_provenance,
            "stale_liquidity_provenance": self.stale_liquidity_provenance,
            "stale_price_provenance": self.stale_price_provenance,
            "broad_stale_threshold": "50%",
        }


def assess_security_eligibility(
    security: Security | SecurityEligibilitySnapshot,
    *,
    now: datetime | None = None,
    max_completed_session_lag: int = MAX_ELIGIBILITY_COMPLETED_SESSION_LAG,
) -> EligibilityAssessment:
    """Classify policy failures separately from missing or unsuitable source data."""

    policy_failures: list[str] = []
    data_failures: list[str] = []
    if security.security_type.lower() not in ELIGIBLE_TYPES:
        policy_failures.append("unsupported_security_type")
    elif security.security_type.lower() == "adr":
        if security.adr_ratio is None or security.adr_ratio <= 0:
            data_failures.append("missing_adr_ratio")
        if security.adr_ratio_as_of is None or not security.adr_ratio_source:
            data_failures.append("missing_adr_ratio_provenance")
    if security.sector is None:
        data_failures.append("missing_sector_classification")
    elif security.sector.lower() in EXCLUDED_SECTORS:
        policy_failures.append("excluded_sector")
    if security.exchange.upper() in {"OTC", "PINK"}:
        policy_failures.append("excluded_exchange")

    if security.market_cap is None:
        data_failures.append("missing_market_cap")
    elif security.market_cap < MINIMUM_MARKET_CAP:
        policy_failures.append("market_cap_below_500m")
    market_cap_provenance_current = True
    if security.market_cap_as_of is None or not security.market_cap_source:
        data_failures.append("missing_market_cap_provenance")
        market_cap_provenance_current = False
    elif "consolidated" not in security.market_cap_source:
        data_failures.append("non_consolidated_market_cap_price")
        market_cap_provenance_current = False
    elif (
        _completed_session_lag(
            security.market_cap_as_of,
            now=now,
            stop_after=max_completed_session_lag,
        )
        > max_completed_session_lag
    ):
        data_failures.append("stale_market_cap_price_provenance")
        market_cap_provenance_current = False
    if not market_cap_provenance_current and "market_cap_below_500m" in policy_failures:
        policy_failures.remove("market_cap_below_500m")

    if security.avg_daily_dollar_volume is None:
        data_failures.append("missing_average_daily_dollar_volume")
    elif security.avg_daily_dollar_volume < MINIMUM_AVERAGE_DAILY_DOLLAR_VOLUME:
        policy_failures.append("average_daily_dollar_volume_below_5m")
    liquidity_provenance_current = True
    if security.liquidity_feed not in CONSOLIDATED_LIQUIDITY_FEEDS:
        data_failures.append("non_consolidated_or_missing_liquidity_feed")
        liquidity_provenance_current = False
    if security.liquidity_as_of is None:
        data_failures.append("missing_liquidity_as_of")
        liquidity_provenance_current = False
    elif (
        _completed_session_lag(
            security.liquidity_as_of,
            now=now,
            stop_after=max_completed_session_lag,
        )
        > max_completed_session_lag
    ):
        data_failures.append("stale_liquidity_provenance")
        liquidity_provenance_current = False
    if (
        security.liquidity_observation_count is None
        or security.liquidity_observation_count < MINIMUM_LIQUIDITY_OBSERVATIONS
    ):
        data_failures.append("insufficient_liquidity_observations")
        liquidity_provenance_current = False
    if (
        not liquidity_provenance_current
        and "average_daily_dollar_volume_below_5m" in policy_failures
    ):
        policy_failures.remove("average_daily_dollar_volume_below_5m")

    if security.eligibility_price is None:
        data_failures.append("missing_last_price")
    elif security.eligibility_price < MINIMUM_PRICE:
        policy_failures.append("price_below_2")
    price_provenance_current = True
    if security.eligibility_price_as_of is None:
        data_failures.append("missing_eligibility_price_as_of")
        price_provenance_current = False
    elif (
        _completed_session_lag(
            security.eligibility_price_as_of,
            now=now,
            stop_after=max_completed_session_lag,
        )
        > max_completed_session_lag
    ):
        data_failures.append("stale_eligibility_price_provenance")
        price_provenance_current = False
    if not price_provenance_current and "price_below_2" in policy_failures:
        policy_failures.remove("price_below_2")

    status = (
        EligibilityStatus.POLICY_INELIGIBLE
        if policy_failures
        else EligibilityStatus.DATA_UNAVAILABLE
        if data_failures
        else EligibilityStatus.ELIGIBLE
    )
    return EligibilityAssessment(
        status=status,
        policy_failures=tuple(policy_failures),
        data_failures=tuple(data_failures),
    )


def summarize_security_eligibility(
    securities: Sequence[Security | SecurityEligibilitySnapshot],
    *,
    now: datetime | None = None,
) -> EligibilityUniverseSummary:
    """Summarize the canonical eligibility contract without weakening per-name gates."""

    assessments = [assess_security_eligibility(security, now=now) for security in securities]
    stale_market_cap = sum(
        "stale_market_cap_price_provenance" in assessment.data_failures
        for assessment in assessments
    )
    stale_liquidity = sum(
        "stale_liquidity_provenance" in assessment.data_failures for assessment in assessments
    )
    stale_price = sum(
        "stale_eligibility_price_provenance" in assessment.data_failures
        for assessment in assessments
    )
    return EligibilityUniverseSummary(
        assessed=len(assessments),
        eligible=sum(assessment.status == EligibilityStatus.ELIGIBLE for assessment in assessments),
        policy_ineligible=sum(
            assessment.status == EligibilityStatus.POLICY_INELIGIBLE for assessment in assessments
        ),
        data_unavailable=sum(
            assessment.status == EligibilityStatus.DATA_UNAVAILABLE for assessment in assessments
        ),
        stale_provenance=sum(
            any(
                failure
                in {
                    "stale_market_cap_price_provenance",
                    "stale_liquidity_provenance",
                    "stale_eligibility_price_provenance",
                }
                for failure in assessment.data_failures
            )
            for assessment in assessments
        ),
        stale_market_cap_provenance=stale_market_cap,
        stale_liquidity_provenance=stale_liquidity,
        stale_price_provenance=stale_price,
    )


def _completed_session_lag(
    observed_at: datetime,
    *,
    now: datetime | None,
    stop_after: int | None = None,
) -> int:
    """Count completed US equity sessions strictly after an eligibility observation."""

    observed = observed_at if observed_at.tzinfo else observed_at.replace(tzinfo=UTC)
    completed = latest_completed_us_equity_session(now)
    if observed.date() > completed:
        return (stop_after if stop_after is not None else 0) + 1
    lag = 0
    candidate = observed.date() + timedelta(days=1)
    while candidate <= completed:
        if is_us_equity_session(candidate):
            lag += 1
            if stop_after is not None and lag > stop_after:
                return lag
        candidate += timedelta(days=1)
    return lag


def infer_security_type(name: str) -> str:
    normalized = f" {name.casefold()} "
    if re.search(r"\bpreferred (?:stock|shares)\b", normalized):
        return "other"
    if re.search(r"\bequity unit\b", normalized) or any(
        term in normalized for term in (" warrant", " warrants", " units ")
    ):
        return "other"
    if any(term in normalized for term in (" acquisition corp", " acquisition co", " spac ")):
        return "spac"
    if (
        re.search(r"\betns?\b|\bexchange[ -]traded notes?\b", normalized)
        or any(
            term in normalized
            for term in (
                " etf ",
                " exchange traded fund",
                " index fund",
                " trust, series",
            )
        )
        or normalized.strip().endswith(" fund")
    ):
        return "etf"
    if "american depositary" in normalized or "depositary shares" in normalized:
        return "adr"
    return "common_stock"


def sector_from_sic(sic: str | int | None, description: str | None = None) -> str | None:
    """Map SEC SIC data to broad risk sectors; prioritize explicit exclusions."""

    try:
        code = int(sic) if sic is not None else 0
    except (TypeError, ValueError):
        code = 0
    label = (description or "").casefold()
    if 6000 <= code <= 6799 or any(
        term in label for term in ("bank", "insurance", "credit institution", "broker")
    ):
        return "Financials"
    if 2833 <= code <= 2836 or "biological products" in label:
        return "Biotechnology"
    if 100 <= code <= 999 or 2000 <= code <= 2199:
        return "Consumer Staples"
    if 1300 <= code <= 1399 or 2900 <= code <= 2999:
        return "Energy"
    if 1000 <= code <= 1499:
        return "Materials"
    if 3570 <= code <= 3579 or 3670 <= code <= 3679 or 7370 <= code <= 7379:
        return "Technology"
    if 2830 <= code <= 2899 or 8000 <= code <= 8099:
        return "Health Care"
    if 4800 <= code <= 4899:
        return "Communication Services"
    if 4900 <= code <= 4999:
        return "Utilities"
    if 5000 <= code <= 5999 or 7000 <= code <= 7299:
        return "Consumer Discretionary"
    if 1500 <= code <= 3999 or 4000 <= code <= 4799:
        return "Industrials"
    if code:
        return "Other"
    return None


def active_security_inputs(session: Session, as_of: date) -> list[SecurityInput]:
    """Rehydrate the last valid identity universe for a non-destructive source fallback."""

    return [
        SecurityInput(
            ticker=item.ticker,
            name=item.name,
            cik=item.cik,
            exchange=item.exchange,
            sector=item.sector,
            security_type=item.security_type,
            adr_ratio=item.adr_ratio,
            adr_ratio_as_of=item.adr_ratio_as_of,
            adr_ratio_source=item.adr_ratio_source,
            active_from=as_of,
            market_cap=item.market_cap,
            market_cap_as_of=item.market_cap_as_of,
            market_cap_source=item.market_cap_source,
            avg_daily_dollar_volume=item.avg_daily_dollar_volume,
            liquidity_as_of=item.liquidity_as_of,
            liquidity_feed=item.liquidity_feed,
            liquidity_observation_count=item.liquidity_observation_count,
            eligibility_price=item.eligibility_price,
            eligibility_price_as_of=item.eligibility_price_as_of,
            last_price=item.last_price,
            market_data_as_of=item.market_data_as_of,
        )
        for item in session.scalars(
            select(Security).where(Security.active_to.is_(None)).order_by(Security.ticker)
        )
    ]


def reference_inputs_or_fallback(
    fetched: object,
    cached: list[SecurityInput],
    *,
    minimum_coverage: int = 1_000,
) -> tuple[list[SecurityInput], str | None]:
    if isinstance(fetched, list) and len(fetched) >= minimum_coverage:
        return fetched, None
    error = (
        type(fetched).__name__
        if isinstance(fetched, BaseException)
        else f"coverage_unexpectedly_small:{len(fetched) if hasattr(fetched, '__len__') else 0}"
    )
    if len(cached) < minimum_coverage:
        raise RuntimeError(
            "SEC reference refresh failed and the cached active universe is too small: "
            f"cached={len(cached)}, error={error}"
        )
    return cached, error


def capture_security_eligibility(
    session: Session,
    security: Security,
    *,
    captured_at: datetime,
    reuse_identical: bool = False,
) -> SecurityEligibilitySnapshot:
    """Append the complete eligibility state at its earliest truthful cutoff."""

    cutoff = captured_at if captured_at.tzinfo else captured_at.replace(tzinfo=UTC)
    provenance = (
        security.adr_ratio_as_of,
        security.market_cap_as_of,
        security.liquidity_as_of,
        security.eligibility_price_as_of,
    )
    cutoff = max(
        (
            cutoff,
            *(
                value if value.tzinfo else value.replace(tzinfo=UTC)
                for value in provenance
                if value
            ),
        )
    )
    snapshot = SecurityEligibilitySnapshot(
        security_id=security.id,
        captured_at=cutoff,
        exchange=security.exchange,
        sector=security.sector,
        security_type=security.security_type,
        adr_ratio=security.adr_ratio,
        adr_ratio_as_of=security.adr_ratio_as_of,
        adr_ratio_source=security.adr_ratio_source,
        market_cap=security.market_cap,
        market_cap_as_of=security.market_cap_as_of,
        market_cap_source=security.market_cap_source,
        avg_daily_dollar_volume=security.avg_daily_dollar_volume,
        liquidity_as_of=security.liquidity_as_of,
        liquidity_feed=security.liquidity_feed,
        liquidity_observation_count=security.liquidity_observation_count,
        eligibility_price=security.eligibility_price,
        eligibility_price_as_of=security.eligibility_price_as_of,
    )
    if reuse_identical:
        session.flush()
        prior = session.scalar(
            select(SecurityEligibilitySnapshot)
            .where(
                SecurityEligibilitySnapshot.security_id == security.id,
                SecurityEligibilitySnapshot.captured_at <= cutoff,
                SecurityEligibilitySnapshot.created_at <= cutoff,
            )
            .order_by(
                SecurityEligibilitySnapshot.captured_at.desc(),
                SecurityEligibilitySnapshot.created_at.desc(),
                SecurityEligibilitySnapshot.id.desc(),
            )
            .limit(1)
        )
        fields = set(SecurityEligibilitySnapshot.__table__.columns.keys()) - {
            "id",
            "captured_at",
            "created_at",
        }
        if prior is not None:
            for field in fields:
                previous, current = getattr(prior, field), getattr(snapshot, field)
                if isinstance(previous, datetime) and isinstance(current, datetime):
                    previous = previous if previous.tzinfo else previous.replace(tzinfo=UTC)
                    current = current if current.tzinfo else current.replace(tzinfo=UTC)
                if previous != current:
                    break
            else:
                return prior
    session.add(snapshot)
    return snapshot


def eligibility_snapshots_at(
    session: Session,
    security_ids: list[object],
    *,
    as_of: datetime,
) -> dict[object, SecurityEligibilitySnapshot]:
    """Load the latest captured eligibility state per security in one query."""

    if not security_ids:
        return {}
    ranked = (
        select(
            SecurityEligibilitySnapshot.id.label("snapshot_id"),
            func.row_number()
            .over(
                partition_by=SecurityEligibilitySnapshot.security_id,
                order_by=(
                    SecurityEligibilitySnapshot.captured_at.desc(),
                    SecurityEligibilitySnapshot.created_at.desc(),
                    SecurityEligibilitySnapshot.id.desc(),
                ),
            )
            .label("snapshot_rank"),
        )
        .where(
            SecurityEligibilitySnapshot.security_id.in_(security_ids),
            SecurityEligibilitySnapshot.captured_at <= as_of,
        )
        .subquery()
    )
    snapshots = session.scalars(
        select(SecurityEligibilitySnapshot)
        .join(ranked, ranked.c.snapshot_id == SecurityEligibilitySnapshot.id)
        .where(ranked.c.snapshot_rank == 1)
    )
    return {snapshot.security_id: snapshot for snapshot in snapshots}


def refresh_point_in_time_universe(
    session: Session,
    securities: list[SecurityInput],
    as_of: date,
    *,
    captured_at: datetime,
    close_missing: bool = False,
) -> int:
    """Insert identity changes while keeping a stable security id across ordinary refreshes.

    Prices and fundamentals already have their own timestamped tables. Creating a new
    security row every day fragments those histories and breaks candidate continuity.
    """

    inserted = 0
    incoming_tickers = {item.ticker for item in securities}
    active_by_ticker: dict[str, Security] = {}
    for current in session.scalars(select(Security).where(Security.active_to.is_(None))):
        if current.ticker in active_by_ticker:
            raise RuntimeError(f"multiple active security rows for ticker: {current.ticker}")
        active_by_ticker[current.ticker] = current
    refreshed: list[Security] = []
    for item in securities:
        prior = active_by_ticker.get(item.ticker)
        if prior and (prior.cik, prior.exchange) == (item.cik, item.exchange):
            prior.name = item.name
            prior.sector = item.sector or prior.sector
            prior.security_type = item.security_type or prior.security_type
            prior.adr_ratio = item.adr_ratio or prior.adr_ratio
            prior.adr_ratio_as_of = item.adr_ratio_as_of or prior.adr_ratio_as_of
            prior.adr_ratio_source = item.adr_ratio_source or prior.adr_ratio_source
            prior.market_cap = item.market_cap
            prior.market_cap_as_of = item.market_cap_as_of
            prior.market_cap_source = item.market_cap_source
            prior.avg_daily_dollar_volume = item.avg_daily_dollar_volume
            prior.liquidity_as_of = item.liquidity_as_of
            prior.liquidity_feed = item.liquidity_feed
            prior.liquidity_observation_count = item.liquidity_observation_count
            prior.eligibility_price = item.eligibility_price
            prior.eligibility_price_as_of = item.eligibility_price_as_of
            prior.last_price = item.last_price
            prior.market_data_as_of = item.market_data_as_of
            refreshed.append(prior)
            continue
        if prior:
            prior.active_to = as_of - timedelta(days=1)
        current = Security(
            ticker=item.ticker,
            name=item.name,
            cik=item.cik,
            exchange=item.exchange,
            sector=item.sector,
            security_type=item.security_type,
            adr_ratio=item.adr_ratio,
            adr_ratio_as_of=item.adr_ratio_as_of,
            adr_ratio_source=item.adr_ratio_source,
            active_from=as_of,
            active_to=item.active_to,
            market_cap=item.market_cap,
            market_cap_as_of=item.market_cap_as_of,
            market_cap_source=item.market_cap_source,
            avg_daily_dollar_volume=item.avg_daily_dollar_volume,
            liquidity_as_of=item.liquidity_as_of,
            liquidity_feed=item.liquidity_feed,
            liquidity_observation_count=item.liquidity_observation_count,
            eligibility_price=item.eligibility_price,
            eligibility_price_as_of=item.eligibility_price_as_of,
            last_price=item.last_price,
            market_data_as_of=item.market_data_as_of,
        )
        session.add(current)
        active_by_ticker[item.ticker] = current
        refreshed.append(current)
        inserted += 1
    if close_missing:
        for ticker, missing in active_by_ticker.items():
            if ticker in incoming_tickers:
                continue
            missing.active_to = as_of - timedelta(days=1)
    session.flush()
    for security in refreshed:
        capture_security_eligibility(session, security, captured_at=captured_at)
    session.commit()
    return inserted
