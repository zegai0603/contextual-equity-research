import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf.errors import LimitReachedError, PdfReadError

from quant_research.processing import pdf_fallback


@pytest.fixture
def child(monkeypatch):
    state = SimpleNamespace(
        output=json.dumps(["source page", ""]).encode(), code=0, error=None, calls=[]
    )

    def run(command, **kwargs):
        state.calls.append((command, kwargs))
        assert command[:5] == ["prlimit", "--as=536870912", "--cpu=25", "--fsize=10000000", "--"]
        assert Path(command[-3]).read_bytes() == b"%PDF-source"
        assert Path(command[-2]).read_bytes() == b"%PDF-font"
        assert json.loads(Path(command[-1]).read_text()) == {"pages": 2}
        if state.error:
            raise state.error
        kwargs["stdout"].write(state.output)
        return SimpleNamespace(returncode=state.code)

    monkeypatch.setattr(pdf_fallback.subprocess, "run", run)
    return state


def extract(**kwargs):
    return pdf_fallback.bounded_type3_pages(b"%PDF-source", b"%PDF-font", {"pages": 2}, **kwargs)


def test_same_parser_limits_and_caller_deadline_with_cleanup(child):
    assert extract(timeout_seconds=12) == ["source page", ""]
    assert child.calls[0][1]["timeout"] == 12
    assert child.calls[0][1]["env"]["OPENBLAS_NUM_THREADS"] == "1"
    assert not any(Path(path).exists() for path in child.calls[0][0][-3:])


@pytest.mark.parametrize(
    "output",
    [
        b"{}",
        b"[]",
        b"null",
        b"false",
        b"[1, 2]",
        b'["partial"]',
        b"bad",
        b' {"failure":"type3_unresolved_printable_glyph"}',
    ],
)
def test_invalid_or_partial_child_text_is_not_coverage(child, output):
    child.output = output
    with pytest.raises(PdfReadError):
        extract()


@pytest.mark.parametrize("code", [1, 2, -9, -24, -25])
def test_child_failure_refuses_partial_output(child, code):
    child.code = code
    with pytest.raises((PdfReadError, LimitReachedError)):
        extract()


@pytest.mark.parametrize("error", [FileNotFoundError(), subprocess.TimeoutExpired("decoder", 1)])
def test_unavailable_or_deadline_is_transient_and_cleans_sources(child, error):
    child.error = error
    with pytest.raises(LimitReachedError, match="unavailable_or_deadline"):
        extract()
    assert not any(Path(path).exists() for path in child.calls[0][0][-3:])


def test_shared_parser_lock_prevents_overlapping_heavy_children(child, monkeypatch):
    def busy(*args):
        raise BlockingIOError()

    monkeypatch.setattr(pdf_fallback.fcntl, "flock", busy)
    with pytest.raises(LimitReachedError, match="busy"):
        extract()
    assert not child.calls


@pytest.mark.parametrize("seconds", [0, -1, 31, float("nan"), float("inf")])
def test_invalid_deadline_cannot_launch(child, seconds):
    with pytest.raises(LimitReachedError, match="deadline"):
        extract(timeout_seconds=seconds)
    assert not child.calls


def test_version_binding(child, monkeypatch):
    monkeypatch.setattr(pdf_fallback, "version", lambda _: "other")
    with pytest.raises(LimitReachedError, match="version_mismatch"):
        extract()
    assert not child.calls


def test_input_budget_applies_to_each_original(child):
    class Oversized(bytes):
        def __len__(self):
            return 100_000_001

    with pytest.raises(LimitReachedError, match="input_limit"):
        pdf_fallback.bounded_type3_pages(b"%PDF-source", Oversized(b"font"), {"pages": 2})
    assert not child.calls


def test_output_budget_is_finite(child, monkeypatch):
    monkeypatch.setattr(pdf_fallback, "MAXIMUM_OUTPUT_BYTES", 1)

    # Use an actual completed child result, while the small synthetic file exceeds budget.
    def run(command, **kwargs):
        kwargs["stdout"].write(b"[]")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pdf_fallback.subprocess, "run", run)
    with pytest.raises(LimitReachedError, match="output_limit"):
        extract()
