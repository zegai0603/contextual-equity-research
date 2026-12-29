"""A metadata check is bounded availability, never a source-byte authority."""

import subprocess
from types import SimpleNamespace

import pytest

from quant_research import _immutable_metadata_probe as probe

DIGEST = "a" * 64
KEY = f"sec_edgar/aa/{DIGEST}-filing"


@pytest.mark.parametrize(
    "mutation",
    [None, "digest", "key", "missing", "zero", "encoding", "logical", "raw_size", "gzip_size"],
)
def test_probe_requires_exact_content_address_and_consistent_size(monkeypatch, mutation):
    head = {"ContentLength": 100, "Metadata": {"sha256": DIGEST, "logical-bytes": "100"}}
    objects = {KEY: DIGEST}
    if mutation == "digest":
        head["Metadata"]["sha256"] = "b" * 64
    elif mutation == "key":
        objects = {"not-content-addressed": DIGEST}
    elif mutation == "missing":
        head["Metadata"].pop("sha256")
    elif mutation == "zero":
        head["ContentLength"] = 0
    elif mutation == "encoding":
        head["Metadata"]["storage-encoding"] = "unknown"
    elif mutation == "logical":
        head["Metadata"]["logical-bytes"] = "-1"
    elif mutation == "raw_size":
        head["ContentLength"] = 99
    elif mutation == "gzip_size":
        head["Metadata"]["storage-encoding"] = "gzip"
        head["ContentLength"] = 101
    client = SimpleNamespace(head_object=lambda **kw: head, close=lambda: None)
    monkeypatch.setattr(probe.boto3, "client", lambda *a, **kw: client)
    request = {
        k: "configured"
        for k in (
            "endpoint_url",
            "aws_access_key_id",
            "aws_secret_access_key",
            "region_name",
            "bucket",
        )
    }
    assert probe._probe(request | {"objects": objects}) is (mutation is None)


def test_single_deadline_covers_entire_inventory_and_failure_is_slow_miss(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(kwargs)
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(probe.subprocess, "run", run)
    assert not probe.probe_objects({"objects": {KEY: DIGEST}}, timeout_seconds=0.2)
    assert len(calls) == 1 and calls[0]["timeout"] == 0.2
    assert calls[0]["stdout"] == subprocess.DEVNULL and calls[0]["stderr"] == subprocess.DEVNULL
    assert not probe.probe_objects({}, timeout_seconds=21)
    assert len(calls) == 1
