from __future__ import annotations

import gzip
import io
import json
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from quant_research import _decision_object_read as reader
from quant_research.config import Settings
from quant_research.storage import MemoryObjectStore, ObjectStore


def request_for(content=b"retained filing", **overrides):
    digest = sha256(content).hexdigest()
    return {
        "endpoint_url": "http://127.0.0.1:1",
        "aws_access_key_id": "test-access",
        "aws_secret_access_key": "test-secret",
        "region_name": "us-east-1",
        "bucket": "test-bucket",
        "key": f"sec_edgar/{digest[:2]}/{digest}-filing",
        "maximum_bytes": 1024,
        **overrides,
    }


class RecordingBody(io.BytesIO):
    def __init__(self, content):
        super().__init__(content)
        self.requested = []

    def read(self, size=-1):
        assert 0 < size <= 65_536
        self.requested.append(size)
        return super().read(size)


def test_restore_only_reproduces_existing_immutable_key():
    content = b"original source" * 100
    key = request_for(content)["key"]
    writes = []
    store = ObjectStore.__new__(ObjectStore)
    store.bucket = "isolated-test"
    store.compression_min_bytes = 1
    store.client = SimpleNamespace(put_object=lambda **kwargs: writes.append(kwargs))
    for invalid_key, invalid_content in (
        (key, b"different"),
        ("expired:" + key, content),
        ("arbitrary", content),
    ):
        with pytest.raises(ValueError, match="digest differs"):
            store.restore_immutable(invalid_key, invalid_content)
    assert not writes
    store.restore_immutable(key, content)
    assert len(writes) == 1 and writes[0]["Key"] == key
    assert gzip.decompress(writes[0]["Body"]) == content
    assert writes[0]["Metadata"]["sha256"] == sha256(content).hexdigest()


@pytest.mark.parametrize(
    ("case", "error", "reason"),
    [
        ("plain", None, None),
        ("gzip", None, None),
        ("concatenated_gzip", None, None),
        ("missing_length", ValueError, "invalid_content_length"),
        ("invalid_length", ValueError, "invalid_content_length"),
        ("declared_limit", OSError, "stored_byte_limit"),
        ("streamed_limit", OSError, "stored_byte_limit"),
        ("logical_limit", OSError, "logical_byte_limit"),
        ("truncated", ValueError, "truncated_content"),
        ("corrupt_gzip", ValueError, "corrupt_gzip"),
        ("truncated_gzip", ValueError, "corrupt_gzip"),
        ("wrong_metadata_hash", ValueError, "checksum_mismatch"),
        ("wrong_key_hash", ValueError, "checksum_mismatch"),
        ("unknown_encoding", ValueError, "unsupported_encoding"),
        ("invalid_metadata", ValueError, "invalid_metadata"),
    ],
)
def test_sdk_read_bounds_integrity_and_closure(monkeypatch, case, error, reason):
    logical = b"source" * 30
    request = request_for(logical, maximum_bytes=256)
    stored = logical
    metadata = {"sha256": sha256(logical).hexdigest()}
    if case in {"gzip", "logical_limit", "truncated_gzip", "corrupt_gzip"}:
        stored = gzip.compress(b"x" * 10_000 if case == "logical_limit" else logical)
        metadata["storage-encoding"] = "gzip"
    if case == "concatenated_gzip":
        stored = gzip.compress(logical[:90]) + gzip.compress(logical[90:])
        metadata["storage-encoding"] = "gzip"
    if case == "truncated_gzip":
        stored = stored[:-4]
    if case == "corrupt_gzip":
        stored = b"not gzip"
    if case == "streamed_limit":
        stored = b"x" * 1000
    if case == "wrong_key_hash":
        request["key"] = request_for(b"different")["key"]
    if case == "wrong_metadata_hash":
        metadata["sha256"] = "0" * 64
    if case == "unknown_encoding":
        metadata["storage-encoding"] = "other"
    body = RecordingBody(stored)
    response = {"Body": body, "ContentLength": len(stored), "Metadata": metadata}
    if case == "missing_length":
        response.pop("ContentLength")
    if case == "invalid_length":
        response["ContentLength"] = "180"
    if case == "declared_limit":
        response["ContentLength"] = 1000
    if case == "streamed_limit":
        response["ContentLength"] = 100
    if case == "truncated":
        response["ContentLength"] = len(stored) + 1
    if case == "invalid_metadata":
        response["Metadata"] = None
    calls = []
    closed = []
    events = []

    def client_factory(service, **kwargs):
        assert service == "s3"
        config = kwargs["config"]
        assert config.connect_timeout == 2 and config.read_timeout == 5
        assert config.retries == {"total_max_attempts": 1}

        def get_object(**selection):
            calls.append(selection)
            return response

        return SimpleNamespace(
            get_object=get_object,
            close=lambda: closed.append(True),
            meta=SimpleNamespace(
                events=SimpleNamespace(register=lambda name, callback: events.append(name))
            ),
        )

    monkeypatch.setattr(reader.boto3, "client", client_factory)
    if error:
        with pytest.raises(error, match=reason):
            reader._read(request)
    else:
        assert reader._read(request) == logical
    assert calls == [{"Bucket": "test-bucket", "Key": request["key"]}]
    assert events == ["before-send.s3"]
    assert body.closed and closed == [True]
    if case == "declared_limit":
        assert body.requested == []
    if case == "streamed_limit":
        assert sum(body.requested) == request["maximum_bytes"] + 1


@contextmanager
def source_server(
    content, *, status=200, encoding=None, trickle=False, declared_length=None, region_redirect=None
):
    seen = threading.Event()
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            seen.set()
            payload = content
            if region_redirect is not None and len(calls) == 1:
                payload = b"<Error><Code>PermanentRedirect</Code></Error>"
                self.send_response(301)
                if region_redirect:
                    self.send_header("x-amz-bucket-region", "us-west-2")
            else:
                self.send_response(status)
            length = len(payload) if declared_length is None else declared_length
            self.send_header("Content-Length", str(length))
            if encoding:
                self.send_header("x-amz-meta-storage-encoding", encoding)
            self.end_headers()
            try:
                if trickle:
                    for byte in payload:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.1)
                else:
                    self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_HEAD(self):
            calls.append("HEAD " + self.path)
            self.send_response(200)
            self.send_header("x-amz-bucket-region", "us-west-2")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen, calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


@pytest.mark.parametrize("compressed", [False, True])
def test_native_method_uses_one_real_sdk_get_and_preserves_logical_bytes(compressed):
    logical = b"original statement" * 20
    stored = gzip.compress(logical) if compressed else logical
    with source_server(stored, encoding="gzip" if compressed else None) as (endpoint, _, calls):
        store = ObjectStore(
            Settings(
                object_store_endpoint=endpoint,
                object_store_access_key="test-access",
                object_store_secret_key="test-secret",
                object_store_bucket="test-bucket",
            )
        )
        try:
            assert (
                store.get_immutable_for_decision(
                    request_for(logical)["key"], maximum_bytes=1024, timeout_seconds=5
                )
                == logical
            )
        finally:
            store.client.close()
        assert len(calls) == 1 and calls[0].endswith(request_for(logical)["key"])


@pytest.mark.parametrize(
    ("status", "code", "error", "reason"),
    [
        (404, "NoSuchKey", FileNotFoundError, "missing"),
        (403, "AccessDenied", PermissionError, "access_denied"),
        (503, "SlowDown", OSError, "transport"),
    ],
)
def test_sdk_failures_are_safe_and_never_retried(status, code, error, reason):
    body = f"<Error><Code>{code}</Code><Message>private-service-details</Message></Error>".encode()
    with source_server(body, status=status) as (endpoint, _, calls):
        with pytest.raises(error, match=f"^{reason}$"):
            reader.read_object(request_for(endpoint_url=endpoint), timeout_seconds=5)
        assert len(calls) == 1


@pytest.mark.parametrize("advertised_region", [False, True])
def test_sdk_region_redirect_cannot_send_an_extra_get_or_head(advertised_region):
    logical = b"retained source"
    with source_server(logical, region_redirect=advertised_region) as (endpoint, _, calls):
        request = request_for(logical, endpoint_url=endpoint)
        with pytest.raises(OSError, match="^transport$"):
            reader.read_object(request, timeout_seconds=5)
        assert calls == ["/test-bucket/" + request["key"]]


def test_total_deadline_stops_real_sdk_slow_trickle():
    content = b"x" * 100
    with source_server(content, trickle=True) as (endpoint, seen, calls):
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="^deadline$"):
            reader.read_object(request_for(content, endpoint_url=endpoint), timeout_seconds=2)
        assert seen.is_set() and len(calls) == 1
        assert time.monotonic() - started < 3.5


def test_sdk_truncated_body_is_strict_source_corruption():
    with source_server(b"short", declared_length=100) as (endpoint, _, calls):
        with pytest.raises(ValueError, match="^source_corruption$"):
            reader.read_object(request_for(endpoint_url=endpoint), timeout_seconds=5)
        assert len(calls) == 1


def test_deadline_kills_actual_helper_after_sdk_get_during_decode(monkeypatch, tmp_path):
    original = subprocess.Popen
    marker = tmp_path / "decode-started"
    children = []
    script = f"""
import pathlib,sys,time
from quant_research import _decision_object_read as r
factory = r.boto3.client
def stalled_decode(**kwargs):
    pathlib.Path({str(marker)!r}).write_text('started')
    time.sleep(10)
def client(*args, **kwargs):
    instance = factory(*args, **kwargs)
    get = instance.get_object
    def get_object(**selection):
        response = get(**selection)
        r.gzip.GzipFile = stalled_decode
        return response
    instance.get_object = get_object
    return instance
r.boto3.client = client
sys.exit(r.main())
"""

    def replacement(command, **kwargs):
        assert command == [sys.executable, "-m", "quant_research._decision_object_read"]
        child = original([sys.executable, "-c", script], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(reader.subprocess, "Popen", replacement)
    logical = b"retained source"
    with source_server(gzip.compress(logical), encoding="gzip") as (endpoint, _, calls):
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="^deadline$"):
            reader.read_object(request_for(logical, endpoint_url=endpoint), timeout_seconds=2)
        assert time.monotonic() - started < 3.5
        assert marker.read_text() == "started" and len(calls) == 1
        assert children[0].poll() is not None
        assert children[0].stdin.closed and children[0].stdout.closed


@pytest.mark.parametrize(
    ("action", "error", "reason"),
    [
        ("time.sleep(10)", TimeoutError, "deadline"),
        ("os.close(1); time.sleep(10)", TimeoutError, "deadline"),
        ("os.write(1, b'x' * 100_000); time.sleep(10)", OSError, "logical_byte_limit"),
        ("os.write(1, b'wrong')", ValueError, "checksum_mismatch"),
        ("sys.exit(99)", OSError, "child_failed"),
    ],
)
def test_parent_bounds_hostile_helper_output_wait_and_cleanup(monkeypatch, action, error, reason):
    original = subprocess.Popen
    children = []

    def replacement(command, **kwargs):
        assert command == [sys.executable, "-m", "quant_research._decision_object_read"]
        assert kwargs["stderr"] is subprocess.DEVNULL
        child = original(
            [sys.executable, "-c", "import os,sys,time; sys.stdin.buffer.read(); " + action],
            **kwargs,
        )
        children.append(child)
        return child

    monkeypatch.setattr(reader.subprocess, "Popen", replacement)
    started = time.monotonic()
    with pytest.raises(error, match=f"^{reason}$"):
        reader.read_object(request_for(), timeout_seconds=0.3)
    assert time.monotonic() - started < 1.5
    assert len(children) == 1 and children[0].poll() is not None
    assert children[0].stdin.closed and children[0].stdout.closed


def test_memory_decision_read_preserves_originals_and_distinguishes_missing_size_corruption():
    store = MemoryObjectStore()
    key = store.put_immutable("sec_edgar", "filing", b"original")
    assert store.get_immutable_for_decision(key, maximum_bytes=8, timeout_seconds=1) == b"original"
    with pytest.raises(OSError, match="logical_byte_limit"):
        store.get_immutable_for_decision(key, maximum_bytes=7, timeout_seconds=1)
    assert store.get_immutable(key) == b"original"
    store.objects[key] = b"tampered"
    with pytest.raises(ValueError, match="checksum_mismatch"):
        store.get_immutable_for_decision(key, maximum_bytes=8, timeout_seconds=1)
    del store.objects[key]
    with pytest.raises(FileNotFoundError, match="missing"):
        store.get_immutable_for_decision(key, maximum_bytes=8, timeout_seconds=1)


@pytest.mark.parametrize(
    ("maximum", "timeout"),
    [(0, 1), (True, 1), (100_000_001, 1), (100, 0), (100, 11), (100, float("nan"))],
)
def test_invalid_limits_do_not_start_a_child(monkeypatch, maximum, timeout):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid request started a process")

    monkeypatch.setattr(reader.subprocess, "Popen", forbidden)
    with pytest.raises(ValueError, match="invalid_limits"):
        reader.read_object(request_for(maximum_bytes=maximum), timeout_seconds=timeout)


def test_invalid_key_and_oversized_private_request_never_reach_sdk(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid request started a process")

    monkeypatch.setattr(reader.subprocess, "Popen", forbidden)
    with pytest.raises(ValueError, match="invalid_key"):
        reader.read_object(request_for(key="https://example.invalid/source"), timeout_seconds=1)
    with pytest.raises(ValueError, match="invalid_read_request"):
        reader.read_object(request_for(aws_secret_access_key="x" * 4096), timeout_seconds=1)


def test_child_rejects_unexpected_configuration_without_echoing_credentials():
    payload = request_for(unexpected="private-secret-value")
    result = subprocess.run(
        [sys.executable, "-m", "quant_research._decision_object_read"],
        input=json.dumps(payload).encode(),
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 7 and result.stdout == result.stderr == b""
