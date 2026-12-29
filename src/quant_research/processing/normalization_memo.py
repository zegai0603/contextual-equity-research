"""Normalize each raw document once inside a bounded scope, such as one issuer's refresh.

``normalize.py`` is hash-pinned as the normalization contract, so reuse lives beside it. Inside
``normalization_memo()`` an equal RawDocument with the same normalizer and dependency objects
returns the result already produced; outside a scope every call normalizes afresh.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from quant_research.domain.source_schemas import NormalizedDocument, RawDocument
from quant_research.processing import normalize

# Disk-backed filing maps deserialize a new RawDocument per read, so keys use content, not id().
_MEMO: ContextVar[dict[tuple[Any, ...], tuple[Any, ...]] | None] = ContextVar(
    "normalization_memo", default=None
)
# shortcut: entries keep their raw bytes alive; skip memoizing past this total, raise if
# one issuer's working set routinely exceeds it.
MEMO_MAXIMUM_RAW_BYTES = 200_000_000


@contextmanager
def normalization_memo() -> Iterator[None]:
    token = _MEMO.set({})
    try:
        yield
    finally:
        _MEMO.reset(token)


def normalize_once(
    raw: RawDocument,
    *,
    normalizer: Callable[..., NormalizedDocument] | None = None,
    **dependencies: Any,
) -> NormalizedDocument:
    """``normalizer`` lets a caller keep its own module-level normalizer (and its test seam)."""
    normalizer = normalizer or normalize.normalize_document
    memo = _MEMO.get()
    if memo is None:
        return normalizer(raw, **dependencies)
    pdf, image = dependencies.get("pdf_font_dependency"), dependencies.get("image_dependency")
    key = (
        id(normalizer),
        raw.provider_id,
        hash(raw.raw_bytes),
        id(pdf),
        id(image),
        dependencies.get("timeout_seconds"),
    )
    entry = memo.get(key)
    if entry is not None and entry[:4] == (raw, pdf, image, normalizer):
        normalized: NormalizedDocument = entry[4]
        if normalized.raw is entry[0] and normalized.raw is not raw:
            # The normalizer returned its input; a fresh call would return the caller's.
            return normalized.model_copy(update={"raw": raw})
        # Otherwise the raw is the normalizer's own copy, carrying the dependency receipts it
        # added to provider_metadata (PDF decoding, image interpretation); keep it.
        return normalized
    normalized = normalizer(raw, **dependencies)
    held = sum(len(row[0].raw_bytes) for row in memo.values())
    if held + len(raw.raw_bytes) <= MEMO_MAXIMUM_RAW_BYTES:
        memo[key] = (raw, pdf, image, normalizer, normalized)
    return normalized
