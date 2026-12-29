import asyncio
from collections.abc import Awaitable, Callable, Mapping
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential


class ProviderSafetyError(httpx.HTTPError):
    """Raised when a provider request violates a local destination or size budget."""


class ProviderHostResolutionError(ProviderSafetyError):
    """Raised after bounded retries cannot resolve an allowlisted provider host."""


class ProviderResponseTooLargeError(ProviderSafetyError):
    """Raised when a provider response exceeds its configured byte budget."""


class PublicOnlyNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolve, validate, and connect to the same public provider address."""

    def __init__(
        self,
        *,
        dns_retry_attempts: int,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._dns_retry_attempts = dns_retry_attempts
        self._network_backend = network_backend or httpcore.AnyIOBackend()

    async def _public_addresses(self, host: str, port: int) -> tuple[str, ...]:
        try:
            literal = ip_address(host)
        except ValueError:
            records: list[Any] = []
            try:
                async for attempt in AsyncRetrying(
                    stop=stop_after_attempt(self._dns_retry_attempts),
                    wait=wait_exponential(multiplier=0.25, min=0.25, max=10),
                    retry=retry_if_exception(lambda error: isinstance(error, OSError)),
                    reraise=True,
                ):
                    with attempt:
                        records = await asyncio.get_running_loop().getaddrinfo(
                            host, port, type=0, proto=0
                        )
            except OSError as error:
                raise ProviderHostResolutionError("provider host could not be resolved") from error
            addresses = tuple(sorted({str(item[4][0]) for item in records}))
            try:
                unsafe = not addresses or any(
                    not ip_address(address).is_global for address in addresses
                )
            except ValueError:
                unsafe = True
            if unsafe:
                raise ProviderSafetyError(
                    "provider host resolved to a non-public address"
                ) from None
            return addresses
        if not literal.is_global:
            raise ProviderSafetyError("provider host is a non-public address")
        return (str(literal),)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await self._public_addresses(host, port)
        last_error: BaseException | None = None
        for address in addresses:
            try:
                return await self._network_backend.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                last_error = error
        if last_error is not None:
            raise last_error
        raise ProviderHostResolutionError("provider host has no connectable public address")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        del path, timeout, socket_options
        raise ProviderSafetyError("provider Unix-socket connections are disabled")

    async def sleep(self, seconds: float) -> None:
        await self._network_backend.sleep(seconds)


class PublicOnlyAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """HTTPX transport whose socket backend connects only to its validated IP."""

    def __init__(self, network_backend: PublicOnlyNetworkBackend) -> None:
        super().__init__(retries=0)
        self._pool = httpcore.AsyncConnectionPool(
            network_backend=network_backend,
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
        )


def _normalized_https_origin(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("provider origins must be exact HTTPS origins")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("provider origins cannot contain credentials, query, or fragment")
    if parsed.path not in {"", "/"}:
        raise ValueError("provider origins cannot contain a path")
    port = parsed.port
    if port not in {None, 443}:
        raise ValueError("provider origins must use the default HTTPS port")
    return f"https://{parsed.hostname.lower()}"


def https_origin(value: str) -> str:
    """Return a normalized HTTPS origin for a full provider URL."""

    parsed = urlsplit(value)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ProviderSafetyError("provider URL must use HTTPS")
    if parsed.username or parsed.password or parsed.port not in {None, 443}:
        raise ProviderSafetyError("provider URL contains a disallowed authority")
    return f"https://{parsed.hostname.lower()}"


def is_retryable_http_error(error: BaseException) -> bool:
    if isinstance(error, httpx.TransportError):
        return True
    return isinstance(error, httpx.HTTPStatusError) and (
        error.response.status_code in {408, 429} or error.response.status_code >= 500
    )


async def retry_http_request[T](operation: Callable[[], Awaitable[T]], *, attempts: int) -> T:
    """Retry idempotent HTTP reads after transient transport or server failures."""

    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(attempts),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=8),
        retry=retry_if_exception(is_retryable_http_error),
        reraise=True,
    ):
        with attempt:
            return await operation()
    raise RuntimeError("retry loop ended without a response")


class RateLimitedHttpClient:
    def __init__(
        self,
        requests_per_second: float,
        headers: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        retry_attempts: int = 4,
        *,
        allowed_origins: set[str] | frozenset[str],
        max_response_bytes: int,
        total_deadline_seconds: float = 120.0,
        # About 35 s of resolution retries: long enough to survive wake-from-sleep.
        dns_retry_attempts: int = 9,
    ) -> None:
        if requests_per_second <= 0:
            raise ValueError("requests_per_second must be positive")
        if max_response_bytes <= 0 or total_deadline_seconds <= 0 or dns_retry_attempts <= 0:
            raise ValueError("provider byte and deadline budgets must be positive")
        self._interval = 1.0 / requests_per_second
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._retry_attempts = retry_attempts
        self._allowed_origins = frozenset(
            _normalized_https_origin(origin) for origin in allowed_origins
        )
        if not self._allowed_origins:
            raise ValueError("at least one provider origin must be allowlisted")
        self._max_response_bytes = max_response_bytes
        self._total_deadline_seconds = total_deadline_seconds
        self._network_backend = PublicOnlyNetworkBackend(dns_retry_attempts=dns_retry_attempts)
        self._client = httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
            transport=PublicOnlyAsyncHTTPTransport(self._network_backend),
            trust_env=False,
        )

    async def get(
        self, url: str, *, max_response_bytes: int | None = None, **kwargs: Any
    ) -> httpx.Response:
        byte_budget = self._max_response_bytes if max_response_bytes is None else max_response_bytes
        if byte_budget <= 0:
            raise ValueError("provider byte budget must be positive")
        origin = https_origin(url)
        if origin not in self._allowed_origins:
            raise ProviderSafetyError("provider URL origin is not allowlisted")
        async with asyncio.timeout(None) as deadline:
            return await retry_http_request(
                lambda: self._get_once(url, deadline, byte_budget, **kwargs),
                attempts=self._retry_attempts,
            )

    async def _get_once(
        self, url: str, deadline: asyncio.Timeout, byte_budget: int, **kwargs: Any
    ) -> httpx.Response:
        loop = asyncio.get_running_loop()
        expires_at = deadline.when()
        remaining = self._total_deadline_seconds if expires_at is None else expires_at - loop.time()
        if remaining <= 0:
            raise TimeoutError("provider request deadline exhausted")
        # Local admission is not provider latency. Preserve the one per-call budget
        # across network attempts and retry backoff, excluding only this queue wait.
        deadline.reschedule(None)
        async with self._lock:
            now = loop.time()
            delay = self._interval - (now - self._last_request)
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_request = loop.time()
        deadline.reschedule(loop.time() + remaining)
        # Only request starts are rate-limited. Holding the lock through network
        # latency accidentally serializes independent SEC requests to ~1/second.
        async with self._client.stream("GET", url, **kwargs) as streamed:
            if 300 <= streamed.status_code < 400:
                raise ProviderSafetyError("provider redirects are disabled")
            streamed.raise_for_status()
            declared_length = streamed.headers.get("content-length")
            if declared_length is not None:
                try:
                    if int(declared_length) > byte_budget:
                        raise ProviderResponseTooLargeError(
                            "provider response declares "
                            f"{int(declared_length)} bytes, exceeding the "
                            f"{byte_budget}-byte budget"
                        )
                except ValueError:
                    raise ProviderSafetyError(
                        "provider returned an invalid Content-Length"
                    ) from None
            body = bytearray()
            async for chunk in streamed.aiter_bytes():
                body.extend(chunk)
                if len(body) > byte_budget:
                    raise ProviderResponseTooLargeError(
                        f"provider response exceeded the {byte_budget}-byte budget while streaming"
                    )
            # ``aiter_bytes`` returns decoded bytes. Do not preserve transport
            # encoding/length headers on the in-memory response or consumers will
            # attempt to decode the already-decoded body a second time.
            decoded_headers = httpx.Headers(streamed.headers)
            decoded_headers.pop("content-encoding", None)
            decoded_headers.pop("content-length", None)
            response = httpx.Response(
                status_code=streamed.status_code,
                headers=decoded_headers,
                content=bytes(body),
                request=streamed.request,
                extensions=streamed.extensions,
            )
        response.raise_for_status()
        return response

    async def close(self) -> None:
        await self._client.aclose()
