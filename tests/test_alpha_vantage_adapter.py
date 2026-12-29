from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import respx
from httpx import RemoteProtocolError, Response

import quant_research.adapters.http as http_module
from quant_research.adapters.alpha_vantage import (
    AlphaVantageEarningsCalendarSource,
    AlphaVantageError,
)
from quant_research.adapters.http import ProviderHostResolutionError
from quant_research.db.models import DeadLetter, Source
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.orchestration.source_assets import (
    _alpha_budget_state,
    _reconcile_alpha_request_budget,
    _reserve_alpha_request_budget,
)

CALENDAR_CSV = (
    b"symbol,name,reportDate,fiscalDateEnding,estimate,currency\n"
    b"AAPL,Apple,2026-10-30,2026-09-30,1.5,USD\n"
)


@pytest.fixture(autouse=True)
def _fake_rate_limit_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the client's rate-limit sleeps without waiting for them."""

    real_get_running_loop = asyncio.get_running_loop
    delays: list[float] = []
    fake_time: float | None = None

    def get_running_loop() -> SimpleNamespace:
        loop = real_get_running_loop()

        def time() -> float:
            nonlocal fake_time
            if fake_time is None:
                fake_time = loop.time()
            return fake_time

        return SimpleNamespace(time=time, getaddrinfo=loop.getaddrinfo)

    async def sleep(seconds: float) -> None:
        nonlocal fake_time
        delays.append(seconds)
        assert fake_time is not None
        fake_time += seconds

    monkeypatch.setattr(
        http_module,
        "asyncio",
        SimpleNamespace(
            Lock=asyncio.Lock,
            timeout=asyncio.timeout,
            get_running_loop=get_running_loop,
            sleep=sleep,
        ),
    )
    return delays


@respx.mock
async def test_alpha_vantage_client_enforces_provider_rate_floor(
    _fake_rate_limit_clock: list[float],
) -> None:
    respx.get("https://www.alphavantage.co/query").mock(
        return_value=Response(200, content=CALENDAR_CSV)
    )
    source = AlphaVantageEarningsCalendarSource("key")
    try:
        assert source.client._interval == pytest.approx(12.5)
        assert await source.fetch("3month") == CALENDAR_CSV
        assert await source.fetch("3month") == CALENDAR_CSV
    finally:
        await source.client.close()
    assert _fake_rate_limit_clock == [pytest.approx(12.5)]


async def test_alpha_vantage_reports_sanitized_dns_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = AlphaVantageEarningsCalendarSource("secret-key")

    async def fail_request(url: str, **kwargs: object) -> None:
        del url, kwargs
        raise ProviderHostResolutionError("provider host could not be resolved")

    monkeypatch.setattr(source.client, "get", fail_request)
    try:
        with pytest.raises(AlphaVantageError) as raised:
            await source.fetch("3month")
    finally:
        await source.client.close()

    assert str(raised.value) == (
        "provider_dns: provider host could not be resolved after bounded retries"
    )
    assert "secret-key" not in str(raised.value)


@respx.mock
async def test_alpha_vantage_redacts_provider_envelopes_from_operational_errors(
    session,
) -> None:
    sentinel = "validator-secret-sentinel"
    respx.get("https://www.alphavantage.co/query").mock(
        return_value=Response(
            200,
            json={"Information": f"invalid apikey {sentinel}"},
        )
    )
    adapter = AlphaVantageEarningsCalendarSource(sentinel)
    try:
        with pytest.raises(AlphaVantageError, match="provider_information") as raised:
            await adapter.fetch("3month")
    finally:
        await adapter.client.close()

    message = str(raised.value)
    source = Source(
        name="alpha_vantage_news",
        source_type=SourceType.NEWS,
        evidence_tier=EvidenceTier.REPUTABLE_NEWS,
        last_error=message,
    )
    session.add(source)
    session.flush()
    dead_letter = DeadLetter(
        job_name="earnings_calendar_capture",
        source_id=source.id,
        exception_type=type(raised.value).__name__,
        exception_message=message,
    )
    session.add(dead_letter)
    session.commit()

    assert message == "provider_information: provider rejected the API key"
    assert sentinel not in source.last_error
    assert sentinel not in dead_letter.exception_message


@pytest.mark.parametrize(
    ("envelope", "detail"),
    [
        ("invalid API key secret", "provider rejected the API key"),
        ("API key is invalid: secret", "provider rejected the API key"),
        ("API rate limit reached: secret", "provider rate limit reached"),
        ("Please check API call frequency: secret", "provider rate limit reached"),
        ("This is a premium endpoint: secret", "provider requires premium endpoint access"),
        ("unknown denial secret", "provider returned an error envelope"),
        (None, "provider returned an error envelope"),
    ],
)
def test_alpha_provider_errors_keep_actionable_fixed_descriptions(envelope, detail) -> None:
    with pytest.raises(AlphaVantageError) as raised:
        AlphaVantageEarningsCalendarSource._json_object(
            json.dumps({"Information": envelope}).encode()
        )
    assert str(raised.value) == f"provider_information: {detail}"


@respx.mock
async def test_alpha_vantage_redacts_api_key_from_http_errors() -> None:
    route = respx.get("https://www.alphavantage.co/query").mock(
        return_value=Response(429, json={"Information": "API rate limit reached"})
    )
    source = AlphaVantageEarningsCalendarSource("super-secret-key")
    try:
        with pytest.raises(AlphaVantageError) as raised:
            await source.fetch("3month")
    finally:
        await source.client.close()

    # Transparent retries would spend quota the persisted budget cannot observe.
    assert len(route.calls) == 1
    assert raised.value.code == "http_status"
    assert str(raised.value) == "http_status: provider returned HTTP 429"
    assert "super-secret-key" not in str(raised.value)


@respx.mock
async def test_alpha_vantage_classifies_remote_protocol_failures() -> None:
    respx.get("https://www.alphavantage.co/query").mock(
        side_effect=RemoteProtocolError("peer disconnected with secret detail")
    )
    source = AlphaVantageEarningsCalendarSource("super-secret-key")
    try:
        with pytest.raises(AlphaVantageError) as raised:
            await source.fetch("3month")
    finally:
        await source.client.close()

    assert raised.value.code == "provider_protocol"
    assert str(raised.value) == ("provider_protocol: provider closed or corrupted the response")
    assert "secret detail" not in str(raised.value)


def test_alpha_vantage_budget_initializes_with_known_calls_and_reconciles(session) -> None:
    source = Source(
        name="alpha_vantage_news",
        source_type=SourceType.NEWS,
        evidence_tier=EvidenceTier.REPUTABLE_NEWS,
        retrieval_policy={"signal_use": "metadata_only"},
    )
    session.add(source)
    session.flush()
    now = datetime(2026, 8, 20, 16, tzinfo=UTC)

    allowance = _reserve_alpha_request_budget(source, now=now)
    used, reserved, assumed = _alpha_budget_state(source, now=now)

    assert allowance == 17
    assert (used, reserved, assumed) == (3, 17, 3)
    _reconcile_alpha_request_budget(source, now=now, request_count=11)
    assert _alpha_budget_state(source, now=now) == (14, 0, 3)


def test_alpha_vantage_budget_resets_on_new_utc_day(session) -> None:
    source = Source(
        name="alpha_vantage_news",
        source_type=SourceType.NEWS,
        evidence_tier=EvidenceTier.REPUTABLE_NEWS,
        retrieval_policy={
            "coverage": {
                "alpha_vantage_news_request_budget": {
                    "utc_day": "2026-08-20",
                    "used": 20,
                    "reserved": 0,
                    "initialized_assumed_requests": 3,
                }
            }
        },
    )
    session.add(source)
    session.flush()

    allowance = _reserve_alpha_request_budget(source, now=datetime(2026, 8, 21, 0, 1, tzinfo=UTC))

    assert allowance == 20
    assert _alpha_budget_state(source, now=datetime(2026, 8, 21, 0, 1, tzinfo=UTC)) == (0, 20, 0)


def test_alpha_vantage_stranded_reservation_blocks_same_day_without_reopening(session) -> None:
    policy_source = Source(
        name="alpha_vantage_news",
        source_type=SourceType.NEWS,
        evidence_tier=EvidenceTier.REPUTABLE_NEWS,
        retrieval_policy={},
    )
    session.add(policy_source)
    session.flush()
    now = datetime(2026, 8, 20, 16, tzinfo=UTC)
    assert _reserve_alpha_request_budget(policy_source, now=now) == 17
    assert _alpha_budget_state(policy_source, now=now) == (3, 17, 3)

    # Neither a successful zero-call path nor an error before a call may claim
    # ownership and release a prior process's reservation.
    _reconcile_alpha_request_budget(policy_source, now=now + timedelta(hours=1), request_count=0)
    _reconcile_alpha_request_budget(policy_source, now=now + timedelta(hours=2), request_count=0)
    assert _alpha_budget_state(policy_source, now=now + timedelta(hours=2)) == (3, 17, 3)
    assert _reserve_alpha_request_budget(policy_source, now=now + timedelta(hours=2)) == 0

    next_day = datetime(2026, 8, 21, 0, 1, tzinfo=UTC)
    assert _reserve_alpha_request_budget(policy_source, now=next_day) == 20
    assert _alpha_budget_state(policy_source, now=next_day) == (0, 20, 0)


@respx.mock
async def test_alpha_vantage_error_attempt_is_available_for_budget_reconciliation(
    session,
) -> None:
    route = respx.get("https://www.alphavantage.co/query").mock(
        return_value=Response(500, json={"Information": "temporary"})
    )
    policy_source = Source(
        name="alpha_vantage_news",
        source_type=SourceType.NEWS,
        evidence_tier=EvidenceTier.REPUTABLE_NEWS,
        retrieval_policy={},
    )
    session.add(policy_source)
    session.flush()
    now = datetime.now(UTC)
    assert _reserve_alpha_request_budget(policy_source, now=now) == 17
    source = AlphaVantageEarningsCalendarSource("key")
    try:
        with pytest.raises(AlphaVantageError) as raised:
            await source.fetch("3month")
    finally:
        await source.client.close()

    assert len(route.calls) == 1
    assert raised.value.request_state == "response_received"
    _reconcile_alpha_request_budget(policy_source, now=now, request_count=1)
    assert _alpha_budget_state(policy_source, now=now) == (4, 0, 3)
