import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from dagster import AssetExecutionContext, Failure, asset
from quant_research.adapters.alpaca import (
    CONSOLIDATED_LIQUIDITY_FEEDS,
    SUPPORTED_MARKET_DATA_FEEDS,
    AlpacaAssetReference,
    AlpacaMarketDataSource,
)
from quant_research.adapters.nasdaq import NasdaqDirectory, NasdaqDirectorySource
from quant_research.adapters.sec import SecTickerReferenceSource
from quant_research.config import get_settings
from quant_research.db.models import DeadLetter, Security
from quant_research.db.session import SessionLocal, engine
from quant_research.domain.source_schemas import MarketBar, SecurityInput
from quant_research.orchestration.support import (
    daily_research_result,
    ensure_source,
    retry_attempts,
)
from quant_research.services.fundamentals import (
    refresh_universe_liquidity_from_market_bars,
)
from quant_research.services.market_data import (
    persist_price_bars,
    reconcile_security_prices_from_bars,
)
from quant_research.services.market_features import (
    BENCHMARK_TICKERS,
    refresh_all_candidate_market_features,
)
from quant_research.services.operations import (
    run_id_from_context,
    run_transaction_with_retry,
    tracked_workflow,
    workflow_singleton,
)
from quant_research.services.source_registry import load_source_registry
from quant_research.services.universe import (
    ELIGIBLE_TYPES,
    EligibilityStatus,
    active_security_inputs,
    assess_security_eligibility,
    infer_security_type,
    reference_inputs_or_fallback,
    refresh_point_in_time_universe,
    summarize_security_eligibility,
)


def eligibility_security_map(securities: list[Security]) -> dict[str, Security]:
    """Return only securities eligible for consolidated liquidity assessment."""

    return {
        security.ticker: security
        for security in securities
        if security.security_type.lower() in ELIGIBLE_TYPES
        and security.exchange.upper() not in {"OTC", "PINK"}
    }


def primary_market_security_map(
    securities: list[Security],
    *,
    feed: str,
) -> dict[str, Security]:
    """Scope consolidated SIP to eligible securities plus non-tradable benchmarks."""

    if feed in CONSOLIDATED_LIQUIDITY_FEEDS:
        return {
            security.ticker: security
            for security in securities
            if security.ticker in BENCHMARK_TICKERS
            or (
                security.security_type.lower() in ELIGIBLE_TYPES
                and security.exchange.upper() not in {"OTC", "PINK"}
            )
        }
    return {security.ticker: security for security in securities}


def benchmark_reference_input(
    asset: AlpacaAssetReference,
    prior: Security | SecurityInput | None,
    *,
    as_of: datetime,
) -> SecurityInput:
    """Represent a benchmark as reference-only and preserve its existing price history link."""

    return SecurityInput(
        ticker=asset.symbol,
        name=asset.name,
        cik=prior.cik if prior else None,
        exchange=prior.exchange if prior else asset.exchange,
        security_type="etf",
        active_from=prior.active_from if prior else as_of.date(),
        last_price=prior.last_price if prior else None,
        market_data_as_of=prior.market_data_as_of if prior else None,
    )


def _tradable_assets_or_error(
    result: object,
) -> tuple[dict[str, AlpacaAssetReference], str | None]:
    if isinstance(result, BaseException):
        return {}, f"{type(result).__name__}: {result}"[:300]
    if not isinstance(result, dict) or len(result) < 1_000:
        count = len(result) if hasattr(result, "__len__") else 0
        return {}, f"coverage_unexpectedly_small:{count}"
    return result, None


def _retain_benchmark_references(
    enriched: dict[str, SecurityInput],
    tradable: dict[str, AlpacaAssetReference],
    cached: dict[str, SecurityInput],
    *,
    as_of: datetime,
) -> tuple[list[str], list[str], int]:
    """Keep cached benchmark identities active when the provider omits them."""

    for ticker in sorted(BENCHMARK_TICKERS):
        if asset := tradable.get(ticker):
            enriched[ticker] = benchmark_reference_input(
                asset,
                cached.get(ticker),
                as_of=as_of,
            )
        elif prior := cached.get(ticker):
            enriched[ticker] = prior.model_copy(update={"security_type": "etf"})
    provider_missing = sorted(BENCHMARK_TICKERS - set(tradable))
    persisted_missing = sorted(BENCHMARK_TICKERS - set(enriched))
    cached_count = len(set(provider_missing).intersection(enriched))
    return provider_missing, persisted_missing, cached_count


@dataclass(frozen=True)
class _MarketBarFetch:
    inserted: int = 0
    observations: int = 0
    latest_observation: datetime | None = None
    observed_tickers: frozenset[str] = frozenset()
    eligibility_refreshes: int = 0


async def _fetch_market_bar_scope(
    adapter: AlpacaMarketDataSource,
    securities: dict[str, Security],
    start: datetime,
    end: datetime,
    persist_page: Callable[[list[MarketBar], dict[str, Security]], tuple[int, int]],
) -> _MarketBarFetch:
    inserted = 0
    observations = 0
    latest_observation: datetime | None = None
    observed_tickers: set[str] = set()
    eligibility_refreshes = 0
    async for page in adapter.iter_bar_batches(list(securities), start, end):
        observations += len(page)
        observed_tickers.update(bar.ticker for bar in page)
        if page:
            page_latest = max(bar.timestamp for bar in page)
            latest_observation = (
                page_latest if latest_observation is None else max(latest_observation, page_latest)
            )
        page_inserted, page_refreshes = persist_page(page, securities)
        inserted += page_inserted
        eligibility_refreshes += page_refreshes
    return _MarketBarFetch(
        inserted=inserted,
        observations=observations,
        latest_observation=latest_observation,
        observed_tickers=frozenset(observed_tickers),
        eligibility_refreshes=eligibility_refreshes,
    )


async def _fetch_primary_and_benchmark_bars(
    adapter: AlpacaMarketDataSource,
    primary: dict[str, Security],
    benchmarks: dict[str, Security],
    start: datetime,
    end: datetime,
    persist_page: Callable[[list[MarketBar], dict[str, Security]], tuple[int, int]],
) -> tuple[_MarketBarFetch, _MarketBarFetch, Exception | None]:
    """Keep optional benchmark failures from failing investable price ingestion."""

    try:
        primary_result = await _fetch_market_bar_scope(adapter, primary, start, end, persist_page)
        try:
            benchmark_result = await _fetch_market_bar_scope(
                adapter, benchmarks, start, end, persist_page
            )
            benchmark_error = None
        except Exception as error:
            benchmark_result = _MarketBarFetch()
            benchmark_error = error
        return primary_result, benchmark_result, benchmark_error
    finally:
        await adapter.client.close()


def market_price_postcondition(
    session: Session,
    securities_by_ticker: dict[str, Security],
    *,
    minimum_timestamp: datetime | None,
) -> dict[str, object]:
    """Reconcile canonical prices against the latest primary-feed session."""

    if minimum_timestamp is None:
        return {
            "status": "unassessable_no_primary_observations",
            "freshness_floor": None,
            "targeted": len(securities_by_ticker),
            "current": 0,
            "updated": 0,
            "initialized": 0,
            "regressions_repaired": 0,
            "equal_timestamp_corrected": 0,
            "preserved_newer": 0,
            "unavailable_count": len(securities_by_ticker),
            "unavailable_ticker_samples": sorted(securities_by_ticker)[:25],
        }
    reconciliation = reconcile_security_prices_from_bars(
        session,
        securities_by_ticker,
        minimum_timestamp=minimum_timestamp,
    )
    metrics = reconciliation.as_metrics()
    metrics.update(
        {
            "status": (
                "repaired_regressions_with_price_unavailable_symbols"
                if reconciliation.regressions_repaired and reconciliation.unavailable_tickers
                else "repaired_regressions"
                if reconciliation.regressions_repaired
                else "ok_with_price_unavailable_symbols"
                if reconciliation.unavailable_tickers
                else "ok"
            ),
            "freshness_floor": minimum_timestamp.isoformat(),
        }
    )
    return metrics


@asset(
    group_name="market_data",
    deps=["daily_reference_refresh"],
    description="Refresh active-security daily bars from Alpaca.",
)
def after_close_market_refresh(context: AssetExecutionContext) -> dict[str, Any]:
    """Reject duplicate refreshes before they can write bars or unlock downstream assets."""

    with workflow_singleton(engine, "after_close_market_refresh") as acquired:
        if not acquired:
            raise Failure(
                description=(
                    "A market refresh is already active; this duplicate run was coalesced "
                    "before downstream research could use incomplete market state."
                ),
                metadata={"workflow": "after_close_market_refresh", "coalesced": True},
                allow_retries=False,
            )
        return _run_after_close_market_refresh(context)


@tracked_workflow("after_close_market_refresh")
def _run_after_close_market_refresh(context: AssetExecutionContext) -> dict[str, Any]:
    settings = get_settings()
    keys = settings.market_data_keys
    if keys is None:
        return daily_research_result(
            context, {"bars": 0, "status": "blocked_missing_alpaca_credentials"}
        )
    registry = load_source_registry(settings.sources_config_path)
    market_config = registry.get("alpaca_basic")
    feed = str((market_config.configuration if market_config else {}).get("feed") or "").lower()
    if feed not in SUPPORTED_MARKET_DATA_FEEDS:
        raise RuntimeError("market-data refresh requires an explicitly supported feed")
    adapter = AlpacaMarketDataSource(
        *keys,
        feed=feed,
        retry_attempts=retry_attempts(market_config),
    )
    with SessionLocal() as session:
        source = ensure_source(session, market_config) if market_config else None
        session.commit()
        securities = list(session.scalars(select(Security).where(Security.active_to.is_(None))))
        if not securities:
            return daily_research_result(context, {"bars": 0, "status": "blocked_empty_universe"})
        by_ticker = {security.ticker: security for security in securities}
        eligibility_by_ticker = eligibility_security_map(securities)
        requested_by_ticker = primary_market_security_map(securities, feed=adapter.feed)
        benchmark_by_ticker = {
            ticker: security
            for ticker, security in requested_by_ticker.items()
            if ticker in BENCHMARK_TICKERS
        }
        primary_by_ticker = {
            ticker: security
            for ticker, security in requested_by_ticker.items()
            if ticker not in BENCHMARK_TICKERS
        }
        end = datetime.now(UTC)
        primary_request_end = adapter.entitled_request_end(end, observed_at=end)

        def persist_page(
            page: list[MarketBar], securities_by_ticker: dict[str, Security]
        ) -> tuple[int, int]:
            def persist() -> tuple[int, int]:
                persisted = persist_price_bars(session, page, securities_by_ticker, observed_at=end)
                refreshed = (
                    refresh_universe_liquidity_from_market_bars(
                        session,
                        eligibility_by_ticker,
                        page,
                        feed=adapter.feed,
                        observed_at=end,
                    )
                    if adapter.feed in CONSOLIDATED_LIQUIDITY_FEEDS
                    else 0
                )
                return persisted, refreshed

            return run_transaction_with_retry(session, persist)

        try:
            primary_fetch, benchmark_fetch, benchmark_error = asyncio.run(
                _fetch_primary_and_benchmark_bars(
                    adapter,
                    primary_by_ticker,
                    benchmark_by_ticker,
                    primary_request_end - timedelta(days=370),
                    primary_request_end,
                    persist_page,
                )
            )
        except Exception as error:
            session.rollback()
            if source is not None:
                source.last_error = str(error)
                session.add(
                    DeadLetter(
                        job_name="after_close_market_refresh",
                        source_id=source.id,
                        exception_type=type(error).__name__,
                        exception_message=str(error),
                    )
                )
                session.commit()
            raise
        if benchmark_error is not None:
            session.rollback()
            if source is not None:
                session.add(
                    DeadLetter(
                        job_name="after_close_benchmark_refresh",
                        source_id=source.id,
                        exception_type=type(benchmark_error).__name__,
                        exception_message=str(benchmark_error),
                    )
                )
                session.commit()
        inserted = primary_fetch.inserted + benchmark_fetch.inserted
        observations = primary_fetch.observations + benchmark_fetch.observations
        latest_market_timestamp = primary_fetch.latest_observation
        primary_symbols_observed = len(primary_fetch.observed_tickers)
        primary_eligibility_symbols_observed = len(
            primary_fetch.observed_tickers.intersection(eligibility_by_ticker)
        )
        primary_eligibility_refreshes = primary_fetch.eligibility_refreshes
        benchmark_symbols_observed = set(benchmark_fetch.observed_tickers)
        benchmark_symbols_referenced = set(by_ticker).intersection(BENCHMARK_TICKERS)
        benchmark_reference_missing = sorted(BENCHMARK_TICKERS - benchmark_symbols_referenced)
        benchmark_observation_missing = sorted(
            benchmark_symbols_referenced - benchmark_symbols_observed
        )
        benchmark_status = (
            "degraded_benchmark_price_ingestion_failed"
            if benchmark_error is not None
            else "degraded_benchmark_references_unavailable"
            if benchmark_reference_missing
            else "degraded_benchmark_prices_unavailable"
            if benchmark_observation_missing
            else "ok"
        )
        eligibility_status = (
            "ok_primary_sip"
            if adapter.feed in CONSOLIDATED_LIQUIDITY_FEEDS and primary_symbols_observed > 0
            else "eligibility_data_unavailable"
        )
        price_postcondition = market_price_postcondition(
            session,
            eligibility_by_ticker,
            minimum_timestamp=latest_market_timestamp,
        )
        eligibility_summary = summarize_security_eligibility(
            list(eligibility_by_ticker.values()),
            now=datetime.now(UTC),
        )
        refreshed_candidates = refresh_all_candidate_market_features(
            session,
            workflow_run_id=run_id_from_context(context),
        )
        if source is not None:
            source.last_success_at = datetime.now(UTC)
            source.last_error = None
            session.execute(
                update(DeadLetter)
                .where(
                    DeadLetter.source_id == source.id,
                    DeadLetter.job_name == "after_close_market_refresh",
                    DeadLetter.resolved_at.is_(None),
                )
                .values(resolved_at=datetime.now(UTC))
            )
            if benchmark_error is None:
                session.execute(
                    update(DeadLetter)
                    .where(
                        DeadLetter.source_id == source.id,
                        DeadLetter.job_name == "after_close_benchmark_refresh",
                        DeadLetter.resolved_at.is_(None),
                    )
                    .values(resolved_at=datetime.now(UTC))
                )
        session.commit()
        context.add_output_metadata(
            {
                "bars_inserted": inserted,
                "observations_received": observations,
                "feed": adapter.feed,
                "primary_request_end": primary_request_end.isoformat(),
                "primary_feed_delay_seconds": adapter.delay_seconds,
                "primary_symbols_requested": len(primary_by_ticker),
                "primary_symbols_excluded": (
                    len(by_ticker) - len(primary_by_ticker) - len(benchmark_by_ticker)
                ),
                "primary_symbols_observed": primary_symbols_observed,
                "primary_eligibility_symbols_observed": (primary_eligibility_symbols_observed),
                "primary_eligibility_refreshes": primary_eligibility_refreshes,
                "benchmark_status": benchmark_status,
                "benchmark_symbols_required": len(BENCHMARK_TICKERS),
                "benchmark_symbols_requested": len(benchmark_by_ticker),
                "benchmark_symbols_referenced": len(benchmark_symbols_referenced),
                "benchmark_symbols_observed": len(benchmark_symbols_observed),
                "benchmark_ingestion_error": (
                    f"{type(benchmark_error).__name__}: {benchmark_error}"[:300]
                    if benchmark_error is not None
                    else None
                ),
                "benchmark_reference_missing_samples": benchmark_reference_missing[:25],
                "benchmark_observation_missing_samples": benchmark_observation_missing[:25],
                "feed_scope": (
                    "consolidated"
                    if adapter.feed in CONSOLIDATED_LIQUIDITY_FEEDS
                    else "partial_not_eligibility_qualified"
                ),
                "eligibility_status": eligibility_status,
                "eligibility_requested_symbols": len(eligibility_by_ticker),
                "eligibility_excluded_symbols": len(by_ticker) - len(eligibility_by_ticker),
                "canonical_price_postcondition": price_postcondition,
                "eligibility_before_market_cap_refresh": eligibility_summary.as_payload(),
                "candidate_feature_refreshes": refreshed_candidates,
            }
        )
        return daily_research_result(
            context,
            {
                "bars": inserted,
                "observations_received": observations,
                # Eligibility is not judged here: market caps are repriced at the new close
                # only in daily_fundamental_refresh, which reports the final eligibility.
                "status": (
                    benchmark_status
                    if benchmark_status != "ok"
                    else "degraded_eligibility_data_unavailable"
                    if not eligibility_status.startswith("ok")
                    else str(price_postcondition["status"])
                ),
                "rescored": refreshed_candidates,
                "eligibility_status": eligibility_status,
                "primary_feed": adapter.feed,
                "primary_request_end": primary_request_end.isoformat(),
                "primary_feed_delay_seconds": adapter.delay_seconds,
                "primary_symbols_requested": len(primary_by_ticker),
                "primary_symbols_excluded": (
                    len(by_ticker) - len(primary_by_ticker) - len(benchmark_by_ticker)
                ),
                "primary_symbols_observed": primary_symbols_observed,
                "primary_eligibility_symbols_observed": (primary_eligibility_symbols_observed),
                "primary_eligibility_refreshes": primary_eligibility_refreshes,
                "benchmark_status": benchmark_status,
                "benchmark_symbols_required": len(BENCHMARK_TICKERS),
                "benchmark_symbols_requested": len(benchmark_by_ticker),
                "benchmark_symbols_referenced": len(benchmark_symbols_referenced),
                "benchmark_symbols_observed": len(benchmark_symbols_observed),
                "benchmark_ingestion_error": (
                    f"{type(benchmark_error).__name__}: {benchmark_error}"[:300]
                    if benchmark_error is not None
                    else None
                ),
                "benchmark_reference_missing_samples": benchmark_reference_missing[:25],
                "benchmark_observation_missing_samples": benchmark_observation_missing[:25],
                "eligibility_requested_symbols": len(eligibility_by_ticker),
                "eligibility_excluded_symbols": len(by_ticker) - len(eligibility_by_ticker),
                "canonical_price_postcondition": price_postcondition,
                "eligibility_before_market_cap_refresh": eligibility_summary.as_payload(),
            },
        )


@asset(
    group_name="reference",
    description="Refresh stable SEC identities and Alpaca tradability before market data.",
)
@tracked_workflow("daily_reference_refresh")
def daily_reference_refresh(context: AssetExecutionContext) -> dict[str, Any]:
    settings = get_settings()
    if not settings.sec_user_agent:
        return daily_research_result(
            context,
            {"status": "blocked_missing_sec_user_agent", "securities": 0, "facts": 0},
        )
    keys = settings.market_data_keys
    if keys is None:
        return daily_research_result(
            context,
            {"status": "blocked_missing_alpaca_credentials", "securities": 0, "facts": 0},
        )
    registry = load_source_registry(settings.sources_config_path)
    sec_config = registry.get("sec_edgar")
    alpaca_config = registry.get("alpaca_basic")
    reference = SecTickerReferenceSource(
        settings.sec_user_agent,
        settings.sec_requests_per_second,
        retry_attempts=retry_attempts(sec_config),
    )
    alpaca = AlpacaMarketDataSource(
        *keys,
        retry_attempts=retry_attempts(alpaca_config),
    )

    directory_source = NasdaqDirectorySource()

    async def fetch_reference() -> tuple[Any, Any, Any]:
        try:
            results = await asyncio.gather(
                reference.get_universe(datetime.now(UTC).date()),
                alpaca.get_tradable_asset_references(),
                directory_source.get_directory(),
                return_exceptions=True,
            )
            return results[0], results[1], results[2]
        finally:
            await reference.client.close()
            await alpaca.client.close()
            await directory_source.client.close()

    identities_result, tradable_result, directory_result = asyncio.run(fetch_reference())
    directory = directory_result if isinstance(directory_result, NasdaqDirectory) else None
    directory_changes: list[dict[str, Any]] = []
    exclusion_changes: list[dict[str, Any]] = []
    tradable, tradable_reference_error = _tradable_assets_or_error(tradable_result)
    today = datetime.now(UTC).date()
    with SessionLocal() as session:
        cached_inputs = active_security_inputs(session, today)
        cached_by_ticker = {item.ticker: item for item in cached_inputs}
        identities, reference_error = (
            (
                cached_inputs,
                type(identities_result).__name__
                if isinstance(identities_result, BaseException)
                else None,
            )
            if tradable_reference_error is not None
            else reference_inputs_or_fallback(identities_result, cached_inputs)
        )
        enriched: dict[str, SecurityInput] = {}
        if tradable_reference_error is not None:
            enriched = dict(cached_by_ticker)
        else:
            for item in identities:
                if item.ticker not in tradable or item.exchange not in {
                    "NASDAQ",
                    "NYSE",
                    "NYSE AMERICAN",
                    "AMEX",
                }:
                    continue
                prior = cached_by_ticker.get(item.ticker)
                asset = tradable[item.ticker]
                inferred_type = infer_security_type(f"{item.name} {asset.name}")
                directory_row = (
                    directory.etf_row(item.ticker, asset.exchange) if directory else None
                )
                security_type = (
                    prior.security_type
                    if prior and prior.security_type not in ELIGIBLE_TYPES
                    else "etf"
                    if directory_row
                    else inferred_type
                    if inferred_type not in ELIGIBLE_TYPES
                    else prior.security_type
                    if prior and prior.security_type == "adr"
                    else inferred_type
                )
                if security_type not in ELIGIBLE_TYPES and (
                    prior is None or security_type != prior.security_type
                ):
                    exclusion_changes.append(
                        {
                            "symbol": item.ticker,
                            "asset_id": asset.asset_id,
                            "asset_name": asset.name,
                            "asset_exchange": asset.exchange,
                            "previous_type": prior.security_type if prior else None,
                            "security_type": security_type,
                        }
                    )
                    if directory_row:
                        directory_changes.append(dict(directory_row))
                enriched[item.ticker] = item.model_copy(
                    update={
                        "sector": prior.sector if prior else None,
                        "security_type": security_type,
                        "adr_ratio": prior.adr_ratio if prior else None,
                        "adr_ratio_as_of": prior.adr_ratio_as_of if prior else None,
                        "adr_ratio_source": prior.adr_ratio_source if prior else None,
                        "market_cap": prior.market_cap if prior else None,
                        "market_cap_as_of": prior.market_cap_as_of if prior else None,
                        "market_cap_source": prior.market_cap_source if prior else None,
                        "avg_daily_dollar_volume": (
                            prior.avg_daily_dollar_volume if prior else None
                        ),
                        "liquidity_as_of": prior.liquidity_as_of if prior else None,
                        "liquidity_feed": prior.liquidity_feed if prior else None,
                        "liquidity_observation_count": (
                            prior.liquidity_observation_count if prior else None
                        ),
                        "eligibility_price": prior.eligibility_price if prior else None,
                        "eligibility_price_as_of": (
                            prior.eligibility_price_as_of if prior else None
                        ),
                        "last_price": prior.last_price if prior else None,
                        "market_data_as_of": prior.market_data_as_of if prior else None,
                    }
                )
        observed_at = datetime.now(UTC)
        (
            benchmark_provider_missing,
            benchmark_reference_missing,
            benchmark_symbols_cached,
        ) = _retain_benchmark_references(
            enriched,
            tradable,
            cached_by_ticker,
            as_of=observed_at,
        )
        inserted = refresh_point_in_time_universe(
            session,
            list(enriched.values()),
            today,
            captured_at=observed_at,
            close_missing=reference_error is None and tradable_reference_error is None,
        )
        active_count = (
            session.scalar(
                select(func.count()).select_from(Security).where(Security.active_to.is_(None))
            )
            or 0
        )
        assessments = [
            assess_security_eligibility(security)
            for security in session.scalars(select(Security).where(Security.active_to.is_(None)))
        ]
        eligibility_counts = {
            status.value: sum(assessment.status == status for assessment in assessments)
            for status in EligibilityStatus
        }
        result: dict[str, Any] = daily_research_result(
            context,
            {
                "status": (
                    "degraded_cached_alpaca_reference"
                    if tradable_reference_error is not None
                    else "degraded_cached_sec_reference"
                    if reference_error is not None
                    else "degraded_benchmark_references_unavailable"
                    if benchmark_reference_missing
                    else "degraded_cached_benchmark_references"
                    if benchmark_provider_missing
                    else "ok"
                ),
                "benchmark_reference_status": (
                    "degraded_benchmark_references_unavailable"
                    if benchmark_reference_missing
                    else "degraded_cached_benchmark_references"
                    if benchmark_provider_missing
                    else "ok"
                ),
                "benchmark_symbols_required": len(BENCHMARK_TICKERS),
                "benchmark_symbols_referenced": (
                    len(BENCHMARK_TICKERS) - len(benchmark_reference_missing)
                ),
                "benchmark_symbols_cached": benchmark_symbols_cached,
                "benchmark_reference_missing_samples": benchmark_provider_missing[:25],
                "reference_mode": (
                    "cached_active_universe"
                    if tradable_reference_error is not None or reference_error is not None
                    else "fresh_sec"
                ),
                "reference_error": reference_error,
                "tradable_reference_error": tradable_reference_error,
                "explicit_instrument_exclusion_changes": exclusion_changes,
                "exchange_directory": {
                    "status": "ok" if directory else "unavailable",
                    "error": None if directory else str(directory_result)[:300],
                    "source": directory.receipt if directory else None,
                    "changed_rows": directory_changes,
                },
                "identity_changes": inserted,
                "active_securities": active_count,
                "eligibility_counts": eligibility_counts,
            },
        )
        context.add_output_metadata(result)
        return result
