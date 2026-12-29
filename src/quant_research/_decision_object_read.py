"""Bounded retained-object reads for financial decisions, isolated from ingestion."""

from __future__ import annotations

import gzip
import io
import json
import os
import selectors
import subprocess
import sys
import time
import zlib
from contextlib import closing
from hashlib import sha256
from http.client import IncompleteRead
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    IncompleteReadError,
    ReadTimeoutError,
    ResponseStreamingError,
)

from quant_research.storage import _decision_read_limits

_ERRORS: dict[int, tuple[type[Exception], str]] = {
    2: (FileNotFoundError, "missing"),
    3: (PermissionError, "access_denied"),
    4: (TimeoutError, "deadline"),
    5: (OSError, "stored_byte_limit"),
    6: (OSError, "logical_byte_limit"),
    7: (ValueError, "source_corruption"),
    8: (OSError, "transport"),
}


def read_object(request: dict[str, Any], *, timeout_seconds: float) -> bytes:
    """The parent bounds time and IPC even if the native client or decode stalls."""
    deadline = time.monotonic() + timeout_seconds
    limit = request["maximum_bytes"]
    digest = _decision_read_limits(request["key"], limit, timeout_seconds)
    payload = json.dumps(request).encode()
    if len(payload) > 4096:
        raise ValueError("invalid_read_request")
    process = subprocess.Popen(
        [sys.executable, "-m", "quant_research._decision_object_read"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    assert process.stdin is not None and process.stdout is not None
    content = bytearray()
    try:
        # The fixed, small request fits an empty pipe; credentials never enter argv.
        process.stdin.write(payload)
        process.stdin.close()
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError("deadline")
                chunk = os.read(process.stdout.fileno(), min(65_536, limit + 1 - len(content)))
                if not chunk:
                    break
                content.extend(chunk)
                if len(content) > limit:
                    raise OSError("logical_byte_limit")
        try:
            status = process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise TimeoutError("deadline") from None
        if status:
            exception, reason = _ERRORS.get(status, (OSError, "child_failed"))
            raise exception(reason)
        if sha256(content).hexdigest() != digest:
            raise ValueError("checksum_mismatch")
        return bytes(content)
    finally:
        process.stdin.close()
        process.stdout.close()
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            raise OSError("cleanup_timeout") from None


def _read(request: dict[str, Any]) -> bytes:
    limit = request["maximum_bytes"]
    digest = _decision_read_limits(request["key"], limit, 10)
    fields = ("endpoint_url", "aws_access_key_id", "aws_secret_access_key", "region_name")
    if set(request) != {*fields, "bucket", "key", "maximum_bytes"} or any(
        not isinstance(request.get(field), str) or not request[field]
        for field in (*fields, "bucket")
    ):
        raise ValueError("invalid_read_request")
    with closing(
        boto3.client(
            "s3",
            **{field: request[field] for field in fields},
            config=Config(
                connect_timeout=2,
                read_timeout=5,
                retries={"total_max_attempts": 1},
            ),
        )
    ) as client:
        sent = False

        def single_request(**_: Any) -> None:
            nonlocal sent
            if sent:
                raise OSError("transport")
            sent = True

        # Region redirects can issue GET/HEAD outside the SDK retry allowance.
        client.meta.events.register("before-send.s3", single_request)
        response = client.get_object(Bucket=request["bucket"], Key=request["key"])
        with closing(response["Body"]) as body:
            length = response.get("ContentLength")
            if type(length) is not int or length < 0:
                raise ValueError("invalid_content_length")
            if length > limit:
                raise OSError("stored_byte_limit")
            stored = bytearray()
            while chunk := body.read(min(65_536, limit + 1 - len(stored))):
                stored.extend(chunk)
                if len(stored) > limit:
                    raise OSError("stored_byte_limit")
            if len(stored) != length:
                raise ValueError("truncated_content")
        metadata = response.get("Metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("invalid_metadata")
        encoding = metadata.get("storage-encoding")
        if encoding == "gzip":
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(stored)) as compressed:
                    content = compressed.read(limit + 1)
            except (OSError, EOFError, zlib.error):
                raise ValueError("corrupt_gzip") from None
        elif encoding is None:
            content = bytes(stored)
        else:
            raise ValueError("unsupported_encoding")
        if len(content) > limit:
            raise OSError("logical_byte_limit")
        actual = sha256(content).hexdigest()
        if actual != digest or metadata.get("sha256", actual) != actual:
            raise ValueError("checksum_mismatch")
        return content


def main() -> int:
    try:
        payload = sys.stdin.buffer.read(4097)
        if len(payload) > 4096:
            return 7
        content = _read(json.loads(payload))
        sys.stdout.buffer.write(content)
        return 0
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in {"NoSuchKey", "NoSuchBucket", "NotFound", "404"} or status == 404:
            return 2
        if code in {"AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch"} or status == 403:
            return 3
        return 8
    except (ConnectTimeoutError, ReadTimeoutError):
        return 4
    except ResponseStreamingError as error:
        cause = error.kwargs.get("error")
        return (
            7 if any(isinstance(arg, IncompleteRead) for arg in getattr(cause, "args", ())) else 8
        )
    except (ValueError, KeyError, TypeError, IncompleteReadError):
        return 7
    except BotoCoreError:
        return 8
    except OSError as error:
        return {"stored_byte_limit": 5, "logical_byte_limit": 6}.get(str(error), 8)


if __name__ == "__main__":
    sys.exit(main())
