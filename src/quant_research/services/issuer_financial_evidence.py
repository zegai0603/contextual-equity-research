"""Immutable external originals backing IFRS reports and listed-equity FX."""

import json
from datetime import date, datetime
from hashlib import sha256
from time import monotonic
from typing import Any

from quant_research.adapters.issuer_financials import (
    issuer_release_attachment,
    issuer_report_identity,
)
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.financials import EquityCurrencyTranslation
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.ifrs_parent_earnings import equity_currency_translation
from quant_research.processing.normalize import normalize_document
from quant_research.services.research_errors import ResearchReadinessError


def _authenticated_external_originals(
    fundamentals: Any,
    documents_by_id: dict[str, Any],
    cutoff: datetime,
    object_store: Any,
    *,
    source_names: set[str],
    expected_count: int,
) -> list[RawDocument]:
    from quant_research.clock import aware_datetime

    registry = fundamentals.metrics.get("supplementary_source_documents")
    if (
        not isinstance(registry, dict)
        or registry.get("contract") != "supplementary-financial-sources.v1"
        or not isinstance(registry.get("documents"), list)
    ):
        raise ValueError("external financial source registry missing")
    entries = registry["documents"]
    if any(not isinstance(entry, dict) for entry in entries):
        raise ValueError("external financial source inventory malformed")
    external = [entry for entry in entries if entry.get("source_name") in source_names]
    if (
        len(external) != expected_count
        or len({entry.get("document_id") for entry in external}) != expected_count
    ):
        raise ValueError("external financial source set is incomplete or ambiguous")
    if object_store is None:
        from quant_research.config import get_settings
        from quant_research.storage import ObjectStore

        object_store = ObjectStore(get_settings())
    read = getattr(object_store, "get_immutable_for_decision", None)
    if read is None:
        raise ResearchReadinessError("issuer_financial_original_unavailable:capability")
    remaining = 20.0
    originals = []
    observed_cutoff = min(cutoff, aware_datetime(fundamentals.as_of))
    for entry in external:
        document = documents_by_id.get(str(entry.get("document_id")))
        if document is None:
            raise ValueError("external financial original document missing")
        clocks = {
            key: aware_datetime(getattr(document, key))
            for key in ("published_at", "effective_at", "first_seen_at", "retrieved_at")
        }
        if (
            document.source.name != entry.get("source_name")
            or document.source.source_type.value != entry.get("source_type")
            or document.provider_id != entry.get("provider_id")
            or document.sha256 != entry.get("raw_sha256")
            or document.source.evidence_tier != EvidenceTier.PRIMARY
            or str(document.canonical_url) != entry.get("canonical_url")
            or any(datetime.fromisoformat(entry[key]) != value for key, value in clocks.items())
            or not clocks["effective_at"]
            <= clocks["published_at"]
            <= clocks["first_seen_at"]
            <= clocks["retrieved_at"]
            <= observed_cutoff
        ):
            raise ValueError("external financial source identity or clocks differ")
        started = monotonic()
        try:
            if remaining <= 0:
                raise TimeoutError("deadline")
            body = read(
                document.object_key, maximum_bytes=8_000_000, timeout_seconds=min(10, remaining)
            )
        except OSError as error:
            raise ResearchReadinessError(
                "issuer_financial_original_unavailable:" + type(error).__name__
            ) from error
        finally:
            remaining -= monotonic() - started
        if not isinstance(body, bytes) or sha256(body).hexdigest() != document.sha256:
            raise ValueError("external financial original checksum differs")
        raw = RawDocument(
            provider_id=document.provider_id,
            source_name=document.source.name,
            source_type=document.source.source_type,
            evidence_tier=document.source.evidence_tier,
            canonical_url=document.canonical_url,
            title=document.title,
            raw_bytes=body,
            content_type=document.content_type,
            **clocks,
            provider_metadata=dict(document.provider_metadata)
            | {"supplementary_document_id": str(document.id)},
        )
        normalized = normalize_document(raw)
        if (
            normalized.text != document.normalized_text
            or sha256(normalized.text.encode()).hexdigest() != document.normalized_text_sha256
        ):
            raise ValueError("external financial original normalization differs")
        originals.append(raw)
    return originals


def authenticated_issuer_financial_sources(
    fundamentals: Any,
    documents_by_id: dict[str, Any],
    issuer_cik: str,
    cutoff: datetime,
    *,
    object_store: Any,
    anchor_original: RawDocument | None = None,
) -> tuple[list[RawDocument], EquityCurrencyTranslation]:
    """Reproduce release→PDF and SEC anchor links, plus the exact frozen ECB original."""
    from quant_research.clock import aware_datetime
    from quant_research.services.sec_evidence_resolution import (
        authenticated_financial_source_documents,
    )

    issuer = issuer_cik.zfill(10)
    originals = _authenticated_external_originals(
        fundamentals,
        documents_by_id,
        cutoff,
        object_store,
        source_names={"issuer_ir", "ecb_fx"},
        expected_count=3,
    )
    reports = [raw for raw in originals if raw.content_type == "application/pdf"]
    releases = [
        raw
        for raw in originals
        if raw.provider_metadata.get("financial_source_role") == "issuer_release"
    ]
    rates = [raw for raw in originals if raw.source_name == "ecb_fx"]
    if len(reports) != 1 or len(releases) != 1 or len(rates) != 1:
        raise ValueError("external financial source roles are ambiguous")
    report, release, fx = reports[0], releases[0], rates[0]
    metadata = report.provider_metadata
    end = date.fromisoformat(metadata["report_period_end"])
    linked = metadata.get("linked_release")
    if (
        not isinstance(linked, dict)
        or linked.get("provider_id") != release.provider_id
        or linked.get("url") != str(release.canonical_url)
        or linked.get("raw_sha256") != sha256(release.raw_bytes).hexdigest()
        or linked.get("published_at") != release.published_at.isoformat()
        or metadata.get("issuer_cik") != issuer
        or release.provider_metadata.get("issuer_cik") != issuer
        or release.provider_metadata.get("report_period_end") != end.isoformat()
        or report.source_name != "issuer_ir"
        or report.source_type != SourceType.ISSUER_IR
        or metadata.get("financial_source_role") != "issuer_report"
        or metadata.get("sec_anchor_accession")
        != release.provider_metadata.get("sec_anchor_accession")
        or metadata.get("sec_anchor_sha256") != release.provider_metadata.get("sec_anchor_sha256")
        or report.published_at != release.published_at
        or issuer_release_attachment(release, issuer, end) != str(report.canonical_url)
    ):
        raise ValueError("issuer release attachment relationship differs")
    manifest = fundamentals.metrics.get("sec_filing_evidence_manifest", {})
    anchors = [
        entry
        for entry in manifest.get("documents", [])
        if entry.get("accession") == metadata.get("sec_anchor_accession")
        and entry.get("sha256") == metadata.get("sec_anchor_sha256")
    ]
    if len(anchors) != 1 or manifest.get("complete") is not True:
        raise ValueError("issuer report SEC anchor scope is incomplete")
    anchor = anchors[0]
    document = documents_by_id.get(str(anchor.get("document_id")))
    if document is None:
        raise ValueError("issuer report SEC anchor document missing")
    raw_anchor = (
        anchor_original
        or authenticated_financial_source_documents(
            fundamentals,
            documents_by_id,
            [
                {
                    "contract": "sec-primary-financial-presentation.v1",
                    "accession": anchor["accession"],
                    "raw_sha256": anchor["sha256"],
                    "source_url": str(document.canonical_url),
                    "accepted_at": aware_datetime(document.published_at).isoformat(),
                }
            ],
            issuer,
            cutoff,
            object_store,
        )[0]
    )
    if (
        raw_anchor.provider_id != anchor["accession"]
        or sha256(raw_anchor.raw_bytes).hexdigest() != anchor["sha256"]
        or str(raw_anchor.canonical_url) != str(document.canonical_url)
        or raw_anchor.published_at != aware_datetime(document.published_at)
        or issuer_report_identity(raw_anchor) != (issuer, end)
    ):
        raise ValueError("issuer report period does not reproduce its SEC anchor")
    translation = equity_currency_translation(fx, cutoff)
    supplied = fundamentals.metrics.get("equity_currency_translation")
    if supplied != translation.model_dump(mode="json"):
        raise ValueError("equity currency translation does not reproduce")
    return originals, translation


def authenticated_ifrs_parent_metrics(
    fundamentals: Any,
    documents_by_id: dict[str, Any],
    issuer_cik: str,
    cutoff: datetime,
    *,
    object_store: Any = None,
) -> dict[str, Any]:
    """Reproduce foreign parent, denominator and FX authority from exactly selected originals."""
    import re

    from quant_research.clock import aware_datetime
    from quant_research.processing.ifrs_parent_earnings import (
        IFRS_PARENT_CONTRACT,
        ifrs_parent_metrics,
    )
    from quant_research.services.sec_evidence_resolution import (
        authenticated_financial_source_documents,
    )
    from quant_research.services.sec_filing_evidence import (
        issuer_filing_manifest_hash,
        manifest_entry_authentication_failure,
    )

    metrics = fundamentals.metrics
    coverage = metrics.get("parent_common_earnings")
    if not isinstance(coverage, dict) or coverage.get("status") != "supported":
        raise ValueError("foreign parent earnings coverage missing")
    proof = json.loads(coverage["model"]["source_proof"]["location"])
    issuer = issuer_cik.zfill(10)
    if proof.get("contract") != IFRS_PARENT_CONTRACT or proof.get("issuer_cik") != issuer:
        raise ValueError("foreign parent model issuer or contract differs")
    annuals = [p for p in proof["source_documents"] if p.get("form") == "20-F"]
    if len(annuals) != 1:
        raise ValueError("foreign parent annual source is ambiguous")
    report_entries = [
        e
        for e in metrics["supplementary_source_documents"]["documents"]
        if e.get("source_name") == "issuer_ir"
        and (d := documents_by_id.get(str(e.get("document_id")))) is not None
        and d.content_type == "application/pdf"
    ]
    if len(report_entries) != 1:
        raise ValueError("foreign report original is missing or ambiguous")
    report_document = documents_by_id[str(report_entries[0]["document_id"])]
    anchor_accession = report_document.provider_metadata["sec_anchor_accession"]
    anchors = [
        e
        for e in metrics["sec_filing_evidence_manifest"]["documents"]
        if e.get("accession") == anchor_accession
    ]
    if len(anchors) != 1 or str(anchors[0].get("document_id")) not in documents_by_id:
        raise ValueError("foreign report SEC anchor is missing or ambiguous")
    anchor_document = documents_by_id[str(anchors[0]["document_id"])]
    required = annuals + [
        {
            "contract": "sec-primary-financial-presentation.v1",
            "accession": anchor_accession,
            "raw_sha256": anchor_document.sha256,
            "source_url": str(anchor_document.canonical_url),
            "accepted_at": aware_datetime(anchor_document.published_at).isoformat(),
        }
    ]
    original = authenticated_financial_source_documents(
        fundamentals,
        documents_by_id,
        required,
        issuer,
        cutoff,
        object_store,
    )
    external, _ = authenticated_issuer_financial_sources(
        fundamentals,
        documents_by_id,
        issuer,
        cutoff,
        object_store=object_store,
        anchor_original=original[1],
    )
    manifest = metrics.get("sec_filing_evidence_manifest", {})
    annual_at = original[0].published_at
    if (
        manifest.get("complete") is not True
        or manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
        or datetime.fromisoformat(manifest["window_start"]) > annual_at
        or manifest.get("issuer_cik") != issuer
        or manifest.get("issuer_security_id") != str(fundamentals.security_id)
        or datetime.fromisoformat(manifest["cutoff"]) > cutoff
    ):
        raise ValueError("ADS entitlement amendment coverage is incomplete")
    for entry in manifest["documents"]:
        document = documents_by_id.get(str(entry.get("document_id")))
        accepted = datetime.fromisoformat(entry["accepted_at"])
        public = datetime.fromisoformat(entry.get("public_available_at", entry["accepted_at"]))
        if (
            document is None
            or manifest_entry_authentication_failure(
                entry,
                document,
                accession=entry["accession"],
                form=entry["form"],
                primary_document=entry["primary_document"],
                issuer_cik=issuer,
                accepted_at=accepted,
                public_available_at=public,
                manifest_cutoff=cutoff,
                source_documents=documents_by_id,
                decision_cutoff=min(cutoff, aware_datetime(fundamentals.as_of)),
            )
            is not None
        ):
            raise ValueError("ADS entitlement amendment source differs")
        if public > annual_at and re.search(
            r"\b(?:depositary|ADS|ADR|share class).{0,120}\b(?:ratio|entitlement|rights)"
            r".{0,120}\b(?:chang|amend|modif)\w*|"
            r"\b(?:chang|amend|modif)\w*.{0,120}\b(?:ADS|ADR|depositary|share class)"
            r".{0,120}\b(?:ratio|entitlement|rights)\b",
            document.normalized_text,
            re.I,
        ):
            raise ValueError("ADS entitlement change requires reconciliation")
        if public > annual_at:
            assertions = re.findall(
                r"\b(?:Each\s+)?(?:American depositary shares?|ADSs?|ADRs?)\s*,?\s*"
                r"(?:each\s+)?represent(?:s|ing)?\s+[^.;\n]{1,100}",
                document.normalized_text,
                re.I,
            )
            if any(
                re.fullmatch(
                    r"(?:Each\s+)?(?:American depositary shares?|ADSs?|ADRs?)\s*,?\s*"
                    r"(?:each\s+)?represent(?:s|ing)?\s+(?:one|1)\s+(?:ordinary\s+)?shares?",
                    assertion.strip(),
                    re.I,
                )
                is None
                for assertion in assertions
            ):
                raise ValueError("later ADS entitlement is different or unrecognized")
    reproduced = ifrs_parent_metrics(issuer, aware_datetime(fundamentals.as_of), original, external)
    if reproduced is None or any(metrics.get(key) != value for key, value in reproduced.items()):
        raise ValueError("foreign parent, native balance, ADS or FX source does not reproduce")
    return reproduced


def authenticated_sec_native_parent_metrics(
    fundamentals: Any,
    documents_by_id: dict[str, Any],
    issuer_cik: str,
    cutoff: datetime,
    *,
    object_store: Any = None,
) -> dict[str, Any]:
    """Replay the linked SEC ledger even when the selected financial method is held."""
    import re

    from quant_research.clock import aware_datetime
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.processing.sec_native_parent import CONTRACT, sec_native_parent_metrics
    from quant_research.services.sec_evidence_resolution import (
        authenticated_financial_source_documents,
    )
    from quant_research.services.sec_filing_evidence import (
        issuer_filing_manifest_hash,
        manifest_entry_authentication_failure,
    )

    metrics = fundamentals.metrics
    supplied = metrics.get("sec_native_parent_sources")
    issuer = issuer_cik.zfill(10)
    if (
        not isinstance(supplied, dict)
        or supplied.get("contract") != CONTRACT
        or supplied.get("issuer_cik") != issuer
        or fundamentals.calculation_version != COMPANYFACTS_CALCULATION_VERSION
    ):
        raise ValueError("SEC-native financial producer or source contract differs")
    required = supplied.get("source_documents")
    if not isinstance(required, list) or not 3 <= len(required) <= 4:
        raise ValueError("SEC-native source inventory differs")
    originals = authenticated_financial_source_documents(
        fundamentals, documents_by_id, required, issuer, cutoff, object_store
    )
    external = _authenticated_external_originals(
        fundamentals,
        documents_by_id,
        cutoff,
        object_store,
        source_names={"ecb_fx"},
        expected_count=1 if metrics.get("equity_currency_translation") else 0,
    )
    annuals = [
        raw
        for raw in originals
        if raw.provider_metadata.get("form") in {"20-F", "40-F"}
        and raw.provider_metadata.get("complete_submission") is not True
    ]
    if len(annuals) != 1:
        raise ValueError("SEC-native annual authority is ambiguous")
    annual = annuals[0]
    manifest = metrics.get("sec_filing_evidence_manifest", {})
    if (
        manifest.get("complete") is not True
        or manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
        or manifest.get("issuer_cik") != issuer
        or manifest.get("issuer_security_id") != str(fundamentals.security_id)
        or manifest.get("latest_periodic_accession") != annual.provider_id
        or datetime.fromisoformat(manifest["window_start"]) > annual.published_at
        or datetime.fromisoformat(manifest["cutoff"]) > cutoff
    ):
        raise ValueError("SEC-native current annual/filing coverage differs")
    listing = supplied.get("listing", {})
    ratio = listing.get("ordinary_per_ads")
    ratio_words = {"1": "one", "2": "two", "5": "five", "10": "ten"}
    for entry in manifest["documents"]:
        document = documents_by_id.get(str(entry.get("document_id")))
        accepted = datetime.fromisoformat(entry["accepted_at"])
        public = datetime.fromisoformat(entry.get("public_available_at", entry["accepted_at"]))
        if (
            document is None
            or manifest_entry_authentication_failure(
                entry,
                document,
                accession=entry["accession"],
                form=entry["form"],
                primary_document=entry["primary_document"],
                issuer_cik=issuer,
                accepted_at=accepted,
                public_available_at=public,
                manifest_cutoff=cutoff,
                source_documents=documents_by_id,
                decision_cutoff=min(cutoff, aware_datetime(fundamentals.as_of)),
            )
            is not None
        ):
            raise ValueError("SEC-native current source metadata differs")
        if public <= annual.published_at:
            continue
        if re.search(
            r"\b(?:chang|amend|modif)\w*.{0,120}\b(?:ADS|ADR|depositary|share class)"
            r".{0,120}\b(?:rights|ratio|entitlement)\b|\b(?:ADS|ADR|depositary|share class)"
            r".{0,120}\b(?:rights|ratio|entitlement).{0,120}\b(?:chang|amend|modif)\w*",
            document.normalized_text,
            re.I,
        ):
            raise ValueError("subsequent listing rights require reconciliation")
        assertions = re.findall(
            r"\b(?:Each\s+)?American depositary shares?\s*,?\s*(?:each\s+)?"
            r"represent(?:s|ing)?\s+[^.;\n]{1,100}",
            document.normalized_text,
            re.I,
        )
        for assertion in assertions:
            if (
                ratio is None
                or re.fullmatch(
                    r"(?:Each\s+)?American depositary shares?\s*,?\s*(?:each\s+)?"
                    r"represent(?:s|ing)?\s+(?:"
                    + re.escape(ratio)
                    + "|"
                    + re.escape(ratio_words.get(ratio, ratio))
                    + r")\s+ordinary shares?",
                    assertion.strip(),
                    re.I,
                )
                is None
            ):
                raise ValueError("subsequent ADS entitlement differs")
    primary = [
        raw for raw in originals if raw.provider_metadata.get("complete_submission") is not True
    ]
    supplements = [
        raw for raw in originals if raw.provider_metadata.get("complete_submission") is True
    ] + external
    reproduced = sec_native_parent_metrics(
        issuer, aware_datetime(fundamentals.as_of), primary, supplements
    )
    if reproduced is None or any(metrics.get(key) != value for key, value in reproduced.items()):
        raise ValueError("SEC-native financial/listing/currency ledger does not reproduce")
    # Reproduction is frozen at the financial source cutoff; current admission still checks FX age.
    if external:
        equity_currency_translation(external[0], cutoff, source_currency=supplied["currency"])
    return reproduced
