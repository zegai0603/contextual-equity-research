from __future__ import annotations

import asyncio
import gzip

import httpx
import pytest
import respx

from quant_research.adapters.http import (
    ProviderHostResolutionError,
    ProviderSafetyError,
    PublicOnlyAsyncHTTPTransport,
    PublicOnlyNetworkBackend,
    RateLimitedHttpClient,
)


class _RecordingNetworkBackend:
    def __init__(self) -> None:
        self.connected_hosts: list[str] = []
        self.stream = object()

    async def connect_tcp(self, host: str, port: int, **kwargs: object) -> object:
        del port, kwargs
        self.connected_hosts.append(host)
        return self.stream

    async def connect_unix_socket(self, path: str, **kwargs: object) -> object:
        del path, kwargs
        raise AssertionError("Unix socket must not be used")

    async def sleep(self, seconds: float) -> None:
        del seconds


class _RecordingStream:
    def __init__(self) -> None:
        self.response = bytearray(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        self.server_hostname: bytes | str | None = None

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        del timeout
        result = bytes(self.response[:max_bytes])
        del self.response[:max_bytes]
        return result

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        del buffer, timeout

    async def aclose(self) -> None:
        return None

    async def start_tls(
        self,
        ssl_context: object,
        server_hostname: bytes | str | None = None,
        timeout: float | None = None,
    ) -> _RecordingStream:
        del ssl_context, timeout
        self.server_hostname = server_hostname
        return self

    def get_extra_info(self, info: str) -> object:
        del info
        return None


async def test_http_client_rejects_private_and_reserved_destinations() -> None:
    client = RateLimitedHttpClient(
        1,
        allowed_origins={"https://127.0.0.1"},
        max_response_bytes=100,
        retry_attempts=1,
    )
    try:
        with pytest.raises(ProviderSafetyError, match="non-public address"):
            await client.get("https://127.0.0.1/private")
    finally:
        await client.close()


@respx.mock
async def test_http_client_rejects_oversized_decoded_response() -> None:
    respx.get("https://provider.example/data").mock(
        return_value=httpx.Response(200, content=b"x" * 101)
    )
    client = RateLimitedHttpClient(
        1,
        allowed_origins={"https://provider.example"},
        max_response_bytes=100,
        retry_attempts=1,
    )
    try:
        with pytest.raises(ProviderSafetyError, match="byte budget"):
            await client.get("https://provider.example/data")
    finally:
        await client.close()


@respx.mock
async def test_http_client_returns_decoded_body_without_double_decompression() -> None:
    body = b'{"status":"ok"}'
    respx.get("https://provider.example/data").mock(
        return_value=httpx.Response(
            200,
            content=gzip.compress(body),
            headers={"content-encoding": "gzip"},
        )
    )
    client = RateLimitedHttpClient(
        1,
        allowed_origins={"https://provider.example"},
        max_response_bytes=100,
        retry_attempts=1,
    )
    try:
        response = await client.get("https://provider.example/data")
        assert response.json() == {"status": "ok"}
        assert "content-encoding" not in response.headers
    finally:
        await client.close()


async def test_http_client_rejects_non_https_or_unallowlisted_origins() -> None:
    client = RateLimitedHttpClient(
        1,
        allowed_origins={"https://provider.example"},
        max_response_bytes=100,
        retry_attempts=1,
    )
    try:
        with pytest.raises(ProviderSafetyError, match="must use HTTPS"):
            await client.get("http://provider.example/data")
        with pytest.raises(ProviderSafetyError, match="not allowlisted"):
            await client.get("https://other.example/data")
    finally:
        await client.close()


async def test_http_client_retries_transient_dns_without_relaxing_destination_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    calls = 0

    async def resolve(
        host: str, port: int, *, type: int = 0, proto: int = 0
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        del host, port, type, proto
        nonlocal calls
        calls += 1
        if calls < 3:
            raise OSError("temporary resolver failure")
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(loop, "getaddrinfo", resolve)
    recording = _RecordingNetworkBackend()
    backend = PublicOnlyNetworkBackend(
        dns_retry_attempts=3,
        network_backend=recording,  # type: ignore[arg-type]
    )
    stream = await backend.connect_tcp("provider.example", 443)

    assert stream is recording.stream
    assert calls == 3
    assert recording.connected_hosts == ["93.184.216.34"]


async def test_http_client_exhausts_bounded_dns_retries_with_sanitized_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    calls = 0

    async def fail_resolution(
        host: str, port: int, *, type: int = 0, proto: int = 0
    ) -> list[object]:
        del host, port, type, proto
        nonlocal calls
        calls += 1
        raise OSError("resolver internals must not escape")

    monkeypatch.setattr(loop, "getaddrinfo", fail_resolution)
    recording = _RecordingNetworkBackend()
    backend = PublicOnlyNetworkBackend(
        dns_retry_attempts=3,
        network_backend=recording,  # type: ignore[arg-type]
    )
    with pytest.raises(
        ProviderHostResolutionError, match="provider host could not be resolved"
    ) as raised:
        await backend.connect_tcp("provider.example", 443)

    assert calls == 3
    assert recording.connected_hosts == []
    assert "resolver internals" not in str(raised.value)


async def test_http_client_does_not_retry_resolved_private_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    calls = 0

    async def resolve_private(
        host: str, port: int, *, type: int = 0, proto: int = 0
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        del host, port, type, proto
        nonlocal calls
        calls += 1
        return [(2, 1, 6, "", ("10.0.0.1", 443))]

    monkeypatch.setattr(loop, "getaddrinfo", resolve_private)
    recording = _RecordingNetworkBackend()
    backend = PublicOnlyNetworkBackend(
        dns_retry_attempts=3,
        network_backend=recording,  # type: ignore[arg-type]
    )
    with pytest.raises(ProviderSafetyError, match="non-public address"):
        await backend.connect_tcp("provider.example", 443)

    assert calls == 1
    assert recording.connected_hosts == []


async def test_transport_connects_to_validated_ip_but_keeps_hostname_for_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()

    async def resolve_public(
        host: str, port: int, *, type: int = 0, proto: int = 0
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        del host, port, type, proto
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    stream = _RecordingStream()
    recording = _RecordingNetworkBackend()
    recording.stream = stream
    monkeypatch.setattr(loop, "getaddrinfo", resolve_public)
    backend = PublicOnlyNetworkBackend(
        dns_retry_attempts=1,
        network_backend=recording,  # type: ignore[arg-type]
    )
    async with httpx.AsyncClient(
        transport=PublicOnlyAsyncHTTPTransport(backend), trust_env=False
    ) as client:
        response = await client.get("https://provider.example/data")

    assert response.text == "ok"
    assert recording.connected_hosts == ["93.184.216.34"]
    assert stream.server_hostname == "provider.example"


@respx.mock
async def test_rate_limit_queue_does_not_consume_request_deadline() -> None:
    route = respx.get("https://provider.example/data").respond(200, content=b"ok")
    client = RateLimitedHttpClient(
        50,
        allowed_origins={"https://provider.example"},
        max_response_bytes=100,
        retry_attempts=1,
        total_deadline_seconds=0.05,
    )
    try:
        responses = await asyncio.gather(
            *(client.get("https://provider.example/data") for _ in range(8)),
            return_exceptions=True,
        )
        assert all(isinstance(response, httpx.Response) for response in responses), responses
        assert route.call_count == 8
    finally:
        await client.close()


@respx.mock
async def test_request_deadline_still_bounds_network_and_aggregate_retries(monkeypatch) -> None:
    calls = 0

    async def slow(request):
        nonlocal calls
        calls += 1
        # Each attempt fits the budget alone but two do not. The 150 ms margins keep the
        # retry starting inside the budget even under parallel CI load.
        await asyncio.sleep(0.3)
        if calls == 1:
            return httpx.Response(503)
        return httpx.Response(200)

    async def immediate_retry(operation, *, attempts):
        # Remove backoff to prove the network attempts share the original budget.
        try:
            return await operation()
        except httpx.HTTPStatusError:
            assert attempts == 2
            return await operation()

    monkeypatch.setattr("quant_research.adapters.http.retry_http_request", immediate_retry)
    respx.get("https://provider.example/data").mock(side_effect=slow)
    client = RateLimitedHttpClient(
        1000,
        allowed_origins={"https://provider.example"},
        max_response_bytes=100,
        retry_attempts=2,
        total_deadline_seconds=0.45,
    )
    try:
        with pytest.raises(TimeoutError):
            await client.get("https://provider.example/data")
        assert calls == 2
    finally:
        await client.close()


@respx.mock
async def test_cancellation_while_waiting_for_rate_slot_propagates() -> None:
    route = respx.get("https://provider.example/data").respond(200)
    client = RateLimitedHttpClient(
        1, allowed_origins={"https://provider.example"}, max_response_bytes=100
    )
    try:
        await client._lock.acquire()
        queued = asyncio.create_task(client.get("https://provider.example/data"))
        await asyncio.sleep(0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        client._lock.release()
        assert route.call_count == 0
        assert (await client.get("https://provider.example/data")).status_code == 200
    finally:
        await client.close()


@pytest.mark.parametrize("budget", [0, -1])
async def test_request_byte_override_must_be_positive(budget) -> None:
    client = RateLimitedHttpClient(
        1000, allowed_origins={"https://provider.example"}, max_response_bytes=100
    )
    try:
        with pytest.raises(ValueError, match="positive"):
            await client.get("https://provider.example/data", max_response_bytes=budget)
    finally:
        await client.close()


@respx.mock
async def test_concurrent_byte_override_preserves_default_and_decoded_bound() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def expanded(request):
        started.set()
        await release.wait()
        return httpx.Response(200, content=b"x" * 150)

    respx.get("https://provider.example/expanded").mock(side_effect=expanded)
    respx.get("https://provider.example/default").respond(200, content=b"x" * 150)
    compressed = gzip.compress(b"x" * 201)
    respx.get("https://provider.example/compressed").respond(
        200,
        headers={"content-encoding": "gzip", "content-length": str(len(compressed))},
        stream=httpx.ByteStream(compressed),
    )
    client = RateLimitedHttpClient(
        1000,
        allowed_origins={"https://provider.example"},
        max_response_bytes=100,
        retry_attempts=1,
    )
    task = asyncio.create_task(
        client.get("https://provider.example/expanded", max_response_bytes=200)
    )
    try:
        await started.wait()
        with pytest.raises(ProviderSafetyError, match="100-byte budget"):
            await client.get("https://provider.example/default")
        release.set()
        assert (await task).content == b"x" * 150
        with pytest.raises(ProviderSafetyError, match="200-byte budget while streaming"):
            await client.get("https://provider.example/compressed", max_response_bytes=200)
        with pytest.raises(ProviderSafetyError, match="100-byte budget"):
            await client.get("https://provider.example/default")
    finally:
        release.set()
        await task
        await client.close()


@respx.mock
async def test_byte_override_preserves_destination_and_declared_size_guards() -> None:
    respx.get("https://provider.example/redirect").respond(
        302, headers={"location": "https://127.0.0.1/private"}
    )
    respx.get("https://provider.example/large").respond(
        200, headers={"content-length": "201"}, content=b"small"
    )
    client = RateLimitedHttpClient(
        1000,
        allowed_origins={"https://provider.example"},
        max_response_bytes=100,
        retry_attempts=1,
    )
    try:
        for url, message in (
            ("http://provider.example/data", "must use HTTPS"),
            ("https://other.example/data", "not allowlisted"),
            ("https://provider.example/redirect", "redirects are disabled"),
            ("https://provider.example/large", "200-byte budget"),
        ):
            with pytest.raises(ProviderSafetyError, match=message):
                await client.get(url, max_response_bytes=200)
    finally:
        await client.close()
