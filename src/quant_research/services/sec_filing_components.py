"""Authenticate separately retained SEC exhibit originals against their filing index."""

from base64 import b64decode
from datetime import UTC, datetime
from hashlib import sha256
from time import monotonic
from typing import Any

from botocore.exceptions import ClientError

from quant_research.adapters.sec import SecIssuerFiling, sec_filing_component_inventory
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.payload_hash import hash_payload
from quant_research.services.pipeline_documents import has_current_normalization_proof


def component_body_proof(body: bytes, row: dict[str, Any], content_type: str) -> dict[str, Any]:
    """Bind delivered bytes to index size; permit only the existing SEC terminal script."""
    from quant_research.services.sec_filing_evidence import _TERMINAL_DELIVERY_SCRIPT

    media = content_type.split(";", 1)[0].strip().lower()
    filename = row["filename"].lower()
    if not (
        (filename.endswith(".pdf") and media == "application/pdf" and body.startswith(b"%PDF-"))
        or (filename.endswith((".htm", ".html")) and media == "text/html")
        or (filename.endswith(".txt") and media == "text/plain")
        or (filename.endswith(".xml") and media in {"text/xml", "application/xml"})
    ):
        raise ValueError("SEC component representation is unsupported or differs")
    declared = row["declared_bytes"]
    script = None
    if len(body) != declared and media == "text/html":
        scripts = list(_TERMINAL_DELIVERY_SCRIPT.finditer(body))
        if len(scripts) == 1 and len(body) - len(scripts[0][0]) == declared:
            script = sha256(scripts[0][0]).hexdigest()
    if len(body) != declared and script is None:
        raise ValueError("SEC component original length differs from index")
    return {"raw_bytes": len(body), "index_bytes": declared, "delivery_script_sha256": script}


def component_source_documents(
    metrics: dict[str, Any], documents: dict[str, Any], cutoff: datetime
) -> list[Any]:
    """Require every selected original; an empty claims result never proves coverage."""
    from quant_research.services.sec_filing_evidence import document_identity_sha256

    manifest = metrics.get("sec_filing_evidence_manifest", {})
    supplement = metrics.get("supplementary_source_documents", {})
    if not isinstance(manifest, dict) or not isinstance(supplement, dict):
        raise ValueError("SEC component manifest shape differs")
    accessions = manifest.get("component_accessions", [])
    entries = supplement.get("documents", [])
    parents = manifest.get("documents", [])
    if (
        not isinstance(entries, list)
        or any(not isinstance(entry, dict) for entry in entries)
        or not isinstance(parents, list)
        or any(not isinstance(entry, dict) for entry in parents)
        or not isinstance(accessions, list)
        or any(not isinstance(value, str) for value in accessions)
    ):
        raise ValueError("SEC component entries or accessions differ")
    sources: list[Any] = [
        documents[str(entry["document_id"])]
        for entry in entries
        if str(entry.get("document_id")) in documents
    ]
    components = [source for source in sources if "sec_component" in source.provider_metadata]
    if not accessions and not components:
        return []
    if (
        not isinstance(accessions, list)
        or not accessions
        or len(set(accessions)) != len(accessions)
        or len({str(source.id) for source in components}) != len(components)
    ):
        raise ValueError("SEC component inventory is absent or repeated")
    issuer = manifest["issuer_cik"]
    expected_ids: set[str] = set()
    result: list[Any] = []

    def known(source: Any, provider_id: str, url: str, form: str, filing: SecIssuerFiling) -> None:
        metadata = source.provider_metadata
        stamps = [getattr(source, key) for key in ("published_at", "first_seen_at", "retrieved_at")]
        stamps = [value.replace(tzinfo=UTC) if value.tzinfo is None else value for value in stamps]
        effective = source.effective_at
        effective = effective.replace(tzinfo=UTC) if effective.tzinfo is None else effective
        selected = [entry for entry in entries if str(entry.get("document_id")) == str(source.id)]
        if (
            len(selected) != 1
            or selected[0].get("raw_sha256") != source.sha256
            or selected[0].get("provider_id") != provider_id
            or selected[0].get("canonical_url") != url
            or selected[0].get("form") != form
            or selected[0].get("issuer_cik") != issuer
            or selected[0].get("component_proof_sha256")
            != hash_payload(metadata.get("sec_component"))
            or selected[0].get("document_identity_sha256") != document_identity_sha256(source)
            or any(
                datetime.fromisoformat(selected[0][key]) != stamp
                for key, stamp in zip(
                    ("published_at", "first_seen_at", "retrieved_at"), stamps, strict=True
                )
            )
            or source.source.name != "sec_edgar"
            or source.source.source_type != SourceType.SEC
            or source.source.evidence_tier != EvidenceTier.PRIMARY
            or source.provider_id != provider_id
            or source.canonical_url != url
            or metadata.get("authenticated_origin") != "https://www.sec.gov"
            or metadata.get("issuer_cik") != issuer
            or metadata.get("form") != form
            or metadata.get("accession") != filing.accession
            or not effective == filing.accepted_at <= stamps[0] == filing.available_at
            or not stamps[0] <= stamps[1] <= stamps[2] <= cutoff
            or not source.normalized_text.strip()
            or not has_current_normalization_proof(source, source.sha256, source.content_type)
        ):
            raise ValueError("SEC component source identity, normalization or clocks differ")
        if "_contextual_pdf_decoding" in metadata:
            from quant_research.services.issuer_financial_sources import (
                authenticated_font_documents,
            )

            authenticated_font_documents(source, documents, cutoff)
        expected_ids.add(str(source.id))

    for accession in accessions:
        selected_parents = [entry for entry in parents if entry.get("accession") == accession]
        if len(selected_parents) != 1 or selected_parents[0].get("status") != "persisted":
            raise ValueError("SEC component parent is unavailable")
        parent = selected_parents[0]
        filing = SecIssuerFiling(
            accession,
            parent["form"],
            datetime.fromisoformat(parent["accepted_at"]),
            parent["primary_document"],
            public_available_at=datetime.fromisoformat(
                parent.get("public_available_at", parent["accepted_at"])
            ),
        )
        indexes = [
            source for source in components if source.provider_id == accession + ":component-index"
        ]
        if len(indexes) != 1:
            raise ValueError("SEC component index is missing or ambiguous")
        index = indexes[0]
        base = (
            f"https://www.sec.gov/Archives/edgar/data/{int(issuer)}/{accession.replace('-', '')}/"
        )
        known(
            index,
            accession + ":component-index",
            base + accession + "-index.htm",
            "COMPONENT-INDEX",
            filing,
        )
        proof = index.provider_metadata["sec_component"]
        if not isinstance(proof, dict):
            raise ValueError("SEC component index proof shape differs")
        encoded = proof.get("raw_index_base64")
        if not isinstance(encoded, str) or len(encoded) > 1_333_336:
            raise ValueError("SEC component index proof exceeds its budget")
        raw = b64decode(encoded, validate=True)
        if sha256(raw).hexdigest() != index.sha256:
            raise ValueError("SEC component index original differs")
        inventory = sec_filing_component_inventory(raw, cik=issuer, filing=filing)
        identity = {
            "contract": "sec-indexed-components.v1",
            "accession": accession,
            "issuer_cik": issuer,
            "parent_form": filing.form,
            "primary_document": filing.primary_document,
            "index_sha256": index.sha256,
        }
        if proof != identity | {
            "kind": "index",
            "inventory": inventory,
            "raw_index_base64": encoded,
            "graphics_scope": "index-declared GRAPHIC originals unacquired and unparsed",
        }:
            raise ValueError("SEC component index inventory differs")
        total = sum(int(str(row["declared_bytes"])) for row in inventory if row["sequence"] == 1)
        for row in inventory:
            if row["sequence"] == 1 or row["form"] == "GRAPHIC":
                continue
            provider_id = accession + ":component:" + str(row["filename"])
            selected = [source for source in components if source.provider_id == provider_id]
            if len(selected) != 1:
                raise ValueError("SEC component original is missing or repeated")
            source = selected[0]
            known(source, provider_id, str(row["url"]), str(row["form"]), filing)
            component = source.provider_metadata["sec_component"]
            if not isinstance(component, dict) or not isinstance(component.get("body"), dict):
                raise ValueError("SEC component body proof shape differs")
            body = component["body"]
            size, declared = body.get("raw_bytes"), int(str(row["declared_bytes"]))
            script = body.get("delivery_script_sha256")
            if (
                not isinstance(size, int)
                or not 0 < size <= 100_000_000
                or body.get("index_bytes") != declared
                or (
                    size != declared
                    and not (
                        isinstance(script, str)
                        and len(script) == 64
                        and source.content_type.split(";", 1)[0] == "text/html"
                        and declared < size <= declared + 2048
                    )
                )
                or (size == declared and script is not None)
                or source.provider_metadata["sec_component"]
                != identity
                | {
                    "kind": "document",
                    "row": row,
                    "body": body,
                }
            ):
                raise ValueError("SEC component row differs from the authentic index")
            total += size
            if total > 200_000_000:
                raise ValueError("SEC component delivered aggregate exceeds its budget")
            result.append(source)
    if expected_ids != {str(source.id) for source in components}:
        raise ValueError("SEC component inventory contains an unbound original")
    return result


def retained_component_filings(
    session: Any,
    store: Any,
    cik: str,
    filing: SecIssuerFiling,
    destination: Any,
    *,
    deadline: float | None = None,
) -> bool:
    """Reuse a fully authenticated component set, preserving its original observation clocks."""
    from sqlalchemy import select

    from quant_research.db.models import Document
    from quant_research.domain.source_schemas import RawDocument
    from quant_research.services.sec_filing_evidence import document_identity_sha256

    deadline = min(deadline or float("inf"), monotonic() + 60)
    index = session.scalar(
        select(Document)
        .where(Document.provider_id == filing.accession + ":component-index")
        .order_by(Document.retrieved_at.desc())
        .limit(1)
    )
    if index is None:
        return False
    try:
        inventory = index.provider_metadata["sec_component"]["inventory"]
        ids = [
            filing.accession + ":component:" + str(row["filename"])
            for row in inventory
            if row["sequence"] != 1 and row["form"] != "GRAPHIC"
        ]
        sources = [
            index,
            *(
                source
                for source in session.scalars(select(Document).where(Document.provider_id.in_(ids)))
                if has_current_normalization_proof(source, source.sha256, source.content_type)
            ),
        ]
        entries = [
            {
                "document_id": str(source.id),
                "provider_id": source.provider_id,
                "raw_sha256": source.sha256,
                "canonical_url": source.canonical_url,
                "form": source.provider_metadata.get("form"),
                "issuer_cik": cik.zfill(10),
                "component_proof_sha256": hash_payload(source.provider_metadata["sec_component"]),
                "document_identity_sha256": document_identity_sha256(source),
                **{
                    key: (
                        getattr(source, key).replace(tzinfo=UTC)
                        if getattr(source, key).tzinfo is None
                        else getattr(source, key)
                    ).isoformat()
                    for key in ("published_at", "first_seen_at", "retrieved_at")
                },
            }
            for source in sources
        ]
        metrics = {
            "sec_filing_evidence_manifest": {
                "issuer_cik": cik.zfill(10),
                "component_accessions": [filing.accession],
                "documents": [
                    {
                        "accession": filing.accession,
                        "status": "persisted",
                        "form": filing.form,
                        "primary_document": filing.primary_document,
                        "accepted_at": filing.accepted_at.isoformat(),
                        "public_available_at": filing.available_at.isoformat(),
                    }
                ],
            },
            "supplementary_source_documents": {"documents": entries},
        }
        component_source_documents(
            metrics, {str(source.id): source for source in sources}, datetime.now(UTC)
        )
        total = int(next(row["declared_bytes"] for row in inventory if row["sequence"] == 1))
        for source in sources:
            remaining = deadline - monotonic()
            if remaining <= 0 or total >= 200_000_000:
                return False
            body = store.get_immutable_for_decision(
                source.object_key,
                maximum_bytes=min(100_000_000, 200_000_000 - total),
                timeout_seconds=min(10, remaining),
            )
            if sha256(body).hexdigest() != source.sha256:
                return False
            proof = source.provider_metadata["sec_component"]
            if proof["kind"] == "document":
                total += len(body)
                if component_body_proof(body, proof["row"], source.content_type) != proof["body"]:
                    return False
            raw = RawDocument(
                provider_id=source.provider_id,
                source_name="sec_edgar",
                source_type=SourceType.SEC,
                evidence_tier=EvidenceTier.PRIMARY,
                canonical_url=source.canonical_url,
                title=source.title,
                content_type=source.content_type,
                raw_bytes=body,
                provider_metadata=source.provider_metadata,
                **{
                    key: (
                        getattr(source, key).replace(tzinfo=UTC)
                        if getattr(source, key).tzinfo is None
                        else getattr(source, key)
                    )
                    for key in ("published_at", "effective_at", "first_seen_at", "retrieved_at")
                },
            )
            destination[raw.provider_id] = raw
        return True
    except (KeyError, TypeError, ValueError, OSError):
        return False
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
            return False
        raise
