"""Bound a whole inventory's read-only availability check in one child process."""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import closing
from typing import Any

import boto3
from botocore.config import Config

from quant_research.storage import _object_digest


def probe_objects(request: dict[str, Any], *, timeout_seconds: float) -> bool:
    if not 0 < timeout_seconds <= 20:
        return False
    payload = json.dumps(request).encode()
    if len(payload) > 1_000_000:
        return False
    try:
        result = subprocess.run(
            [sys.executable, "-m", "quant_research._immutable_metadata_probe"],
            input=payload,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _probe(request: dict[str, Any]) -> bool:
    objects = request["objects"]
    if not isinstance(objects, dict) or not 0 < len(objects) <= 2_000:
        return False
    fields = ("endpoint_url", "aws_access_key_id", "aws_secret_access_key", "region_name")
    with closing(
        boto3.client(
            "s3",
            **{field: request[field] for field in fields},
            config=Config(connect_timeout=1, read_timeout=2, retries={"total_max_attempts": 1}),
        )
    ) as client:
        for key, digest in objects.items():
            if _object_digest(key) != digest:
                return False
            head = client.head_object(Bucket=request["bucket"], Key=key)
            metadata = head.get("Metadata", {})
            size = head.get("ContentLength")
            logical = metadata.get("logical-bytes", "")
            encoding = metadata.get("storage-encoding")
            if (
                metadata.get("sha256") != digest
                or type(size) is not int
                or size <= 0
                or not isinstance(logical, str)
                or not logical.isdigit()
                or int(logical) <= 0
                or encoding not in (None, "gzip")
                or (encoding is None and size != int(logical))
                or (encoding == "gzip" and size > int(logical))
            ):
                return False
    return True


if __name__ == "__main__":
    try:
        payload = sys.stdin.buffer.read(1_000_001)
        success = len(payload) <= 1_000_000 and _probe(json.loads(payload))
    except Exception:
        success = False
    sys.exit(0 if success else 1)
