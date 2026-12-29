from __future__ import annotations

from hashlib import sha256

from simhash import Simhash

from quant_research.domain.source_schemas import NormalizedDocument


def unsigned_simhash(value: int) -> int:
    return value if value >= 0 else value + 2**64


def simhash_distance(left: int, right: int) -> int:
    return int(Simhash(unsigned_simhash(left)).distance(Simhash(unsigned_simhash(right))))


def event_cluster_key(document: NormalizedDocument, ticker: str, archetype: str) -> str:
    date_key = document.raw.effective_at.date().isoformat()
    payload = f"{ticker}|{archetype}|{date_key}|{document.simhash}".encode()
    return sha256(payload).hexdigest()
