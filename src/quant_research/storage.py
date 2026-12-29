from __future__ import annotations

import gzip
import math
import re
from hashlib import sha256
from typing import cast

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from quant_research.config import Settings

_CONTENT_KEY = re.compile(r"[a-z_]+/(?:(?P<shard>[a-f0-9]{2})/)?(?P<digest>[a-f0-9]{64})-[^\s#]+")


def _object_digest(key: str) -> str | None:
    match = _CONTENT_KEY.fullmatch(key)
    if match and match["shard"] in (None, match["digest"][:2]):
        return match["digest"]
    return None


def _decision_read_limits(key: str, maximum_bytes: int, timeout_seconds: float) -> str:
    digest = _object_digest(key) if isinstance(key, str) else None
    if digest is None:
        raise ValueError("invalid_key")
    if (
        type(maximum_bytes) is not int
        or not 0 < maximum_bytes <= 100_000_000
        or isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or not 0 < timeout_seconds <= 10
    ):
        raise ValueError("invalid_limits")
    return digest


class ObjectStore:
    """Content-addressed storage with transparent, deterministic compression."""

    def __init__(self, settings: Settings) -> None:
        self.bucket = settings.object_store_bucket
        self.compression_min_bytes = settings.object_compression_min_bytes
        self._endpoint = settings.object_store_endpoint
        self._access_key = settings.object_store_access_key
        self._secret_key = settings.object_store_secret_key
        self._region = settings.object_store_region
        self.client = boto3.client(
            "s3",
            endpoint_url=self._endpoint,
            aws_access_key_id=self._access_key,
            aws_secret_access_key=self._secret_key,
            region_name=self._region,
        )

    def ensure_bucket(self) -> None:
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError:
            self.client.create_bucket(Bucket=self.bucket)

    def bucket_exists(self) -> bool:
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError:
            return False
        return True

    def probe_bucket(self, *, timeout_seconds: float = 0.5) -> str | None:
        """Perform a bounded, read-only bucket probe and return a safe failure code."""

        probe = boto3.client(
            "s3",
            endpoint_url=self._endpoint,
            aws_access_key_id=self._access_key,
            aws_secret_access_key=self._secret_key,
            region_name=self._region,
            config=Config(
                connect_timeout=timeout_seconds,
                read_timeout=timeout_seconds,
                retries={"max_attempts": 0},
            ),
        )
        try:
            probe.head_bucket(Bucket=self.bucket)
        except ClientError as error:
            code = str(error.response.get("Error", {}).get("Code", "client_error"))
            return f"object_store_bucket_unavailable:{code}"
        except BotoCoreError:
            return "object_store_unreachable"
        return None

    def put_immutable(self, source_name: str, provider_id: str, content: bytes) -> str:
        digest = sha256(content).hexdigest()
        safe_provider = provider_id.replace("/", "_")[-120:]
        key = f"{source_name}/{digest[:2]}/{digest}-{safe_provider}"
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError:
            stored, metadata = self._encode(content, digest, safe_provider)
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=stored,
                Metadata=metadata,
            )
        return key

    def get_immutable(self, key: str) -> bytes:
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        metadata = response.get("Metadata", {})
        content = cast(bytes, response["Body"].read())
        if metadata.get("storage-encoding") == "gzip":
            content = gzip.decompress(content)
        expected = metadata.get("sha256")
        if expected and sha256(content).hexdigest() != expected:
            raise ValueError(f"object checksum mismatch: {key}")
        return content

    def restore_immutable(self, key: str, content: bytes) -> None:
        """Repair missing/corrupt bytes only when they reproduce the existing content key."""
        digest = _object_digest(key)
        if digest is None or sha256(content).hexdigest() != digest:
            raise ValueError("immutable restoration digest differs")
        stored, metadata = self._encode(content, digest, self._provider_id(key))
        self.client.put_object(Bucket=self.bucket, Key=key, Body=stored, Metadata=metadata)

    def get_immutable_for_decision(
        self, key: str, *, maximum_bytes: int, timeout_seconds: float
    ) -> bytes:
        from quant_research._decision_object_read import read_object

        return read_object(
            {
                "endpoint_url": self._endpoint,
                "aws_access_key_id": self._access_key,
                "aws_secret_access_key": self._secret_key,
                "region_name": self._region,
                "bucket": self.bucket,
                "key": key,
                "maximum_bytes": maximum_bytes,
            },
            timeout_seconds=timeout_seconds,
        )

    def probe_immutable_objects(
        self, objects: dict[str, str], *, timeout_seconds: float = 20
    ) -> bool:
        """Check availability/metadata only; financial decisions still read original bytes."""
        from quant_research._immutable_metadata_probe import probe_objects

        return probe_objects(
            {
                "endpoint_url": self._endpoint,
                "aws_access_key_id": self._access_key,
                "aws_secret_access_key": self._secret_key,
                "region_name": self._region,
                "bucket": self.bucket,
                "objects": objects,
            },
            timeout_seconds=timeout_seconds,
        )

    def _encode(
        self, content: bytes, digest: str, safe_provider: str
    ) -> tuple[bytes, dict[str, str]]:
        stored = content
        metadata = {
            "sha256": digest,
            "provider-id": safe_provider,
            "logical-bytes": str(len(content)),
        }
        if len(content) >= self.compression_min_bytes:
            compressed = gzip.compress(content, compresslevel=6, mtime=0)
            if len(compressed) < len(content):
                stored = compressed
                metadata["storage-encoding"] = "gzip"
        return stored, metadata

    @staticmethod
    def _provider_id(key: str) -> str:
        return key.rsplit("/", 1)[-1].split("-", 1)[-1]


class MemoryObjectStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def ensure_bucket(self) -> None:
        return None

    def bucket_exists(self) -> bool:
        return True

    def probe_bucket(self, *, timeout_seconds: float = 0.5) -> str | None:
        del timeout_seconds
        return None

    def put_immutable(self, source_name: str, provider_id: str, content: bytes) -> str:
        digest = sha256(content).hexdigest()
        key = f"{source_name}/{digest}-{provider_id.replace('/', '_')[-120:]}"
        self.objects.setdefault(key, content)
        return key

    def get_immutable(self, key: str) -> bytes:
        return self.objects[key]

    def restore_immutable(self, key: str, content: bytes) -> None:
        if _object_digest(key) != sha256(content).hexdigest():
            raise ValueError("immutable restoration digest differs")
        self.objects[key] = content

    def get_immutable_for_decision(
        self, key: str, *, maximum_bytes: int, timeout_seconds: float
    ) -> bytes:
        digest = _decision_read_limits(key, maximum_bytes, timeout_seconds)
        try:
            content = self.objects[key]
        except KeyError:
            raise FileNotFoundError("missing") from None
        if len(content) > maximum_bytes:
            raise OSError("logical_byte_limit")
        if sha256(content).hexdigest() != digest:
            raise ValueError("checksum_mismatch")
        return content

    def probe_immutable_objects(
        self, objects: dict[str, str], *, timeout_seconds: float = 20
    ) -> bool:
        return (
            0 < timeout_seconds <= 20
            and bool(objects)
            and all(
                key in self.objects and bool(self.objects[key]) and _object_digest(key) == digest
                for key, digest in objects.items()
            )
        )
