"""Retained original RUSH sources; no native/provider reads or financial approval."""

import gzip
import json
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.companyfacts.parent_earnings import (
    _primary_earnings_income_table,
    _primary_parent_common_earnings,
    primary_common_eps_attribution,
    primary_earnings_gain_key,
    primary_earnings_source_rows,
)
from quant_research.services import sec_evidence_resolution as evidence
from quant_research.services.sec_evidence_resolution import authenticated_parent_earnings_model
from tests import test_parent_earnings_source as sources


@lru_cache
def packet():
    directory = Path(__file__).parent / "fixtures/rush_parent_earnings"
    meta = json.loads((directory / "sources.json").read_text())
    content = gzip.decompress((directory / "companyfacts.json.gz").read_bytes())
    assert sha256(content).hexdigest() == meta["companyfacts_sha256"]
    facts = json.loads(content)
    raws = []
    for row in meta["rows"]:
        body = gzip.decompress((directory / row["file"]).read_bytes())
        assert sha256(body).hexdigest() == row["sha256"]
        raws.append(
            RawDocument.model_validate(
                {k: v for k, v in row.items() if k in RawDocument.model_fields}
                | {"raw_bytes": body}
            )
        )
    cutoff = datetime.fromisoformat(meta["cutoff"])
    return facts, raws, cutoff, meta


@lru_cache
def normalized():
    facts, raws, cutoff, _ = packet()
    return normalize_companyfacts(facts, cutoff, primary_documents=raws)


def scope(monkeypatch):
    facts, raws, cutoff, meta = packet()
    monkeypatch.setattr(
        sources,
        "_packet",
        lambda: (
            {"facts": facts, "share_actions_coverage": meta["share_actions_coverage"]},
            raws,
            cutoff,
            normalized(),
        ),
    )
    return sources.source_scope()


def test_original_source_producer_and_authenticated_readback(monkeypatch):
    security, fundamental, documents, cutoff = scope(monkeypatch)
    coverage = fundamental.metrics["parent_common_earnings"]
    assert coverage["status"] == "supported"
    from quant_research.domain.financials import ParentEarningsCapitalization

    model = ParentEarningsCapitalization.model_validate(coverage["model"])
    with pytest.raises(ValueError, match="authenticated current source") as blocked:
        authenticated_parent_earnings_model(
            fundamental,
            documents,
            security.cik,
            cutoff,
            object_store=sources.original_source_store(documents),
        )
    assert str(blocked.value.__cause__) == "current capital share source structure differs"
    assert fundamental.metrics.get("current_shares") is None

    assert model.earnings_bridge.starting_metric.value == Decimal("265232000")
    assert model.earnings_bridge.output_metric.value == Decimal("265232000")
    assert model.earnings_bridge.adjustments == ()
    proof = json.loads(model.source_proof.location)
    assert [p["common_value"] for p in proof["periods"]] == ["263778000", "134214000", "132760000"]
    assert all(
        p["common_eps_attribution"]["contract"] == "primary-common-eps-attribution.v1"
        for p in proof["periods"]
    )
    assert [len(p["gain_rows"]) for p in proof["periods"]] == [2, 2, 2]
    assert (
        proof["periods"][0]["common_eps_attribution"]["common_row"]["concept"]
        == "IncomeLossFromContinuingOperations"
    )


def test_original_period_rows_and_receipt_reproduce():
    facts, raws, cutoff, _ = packet()
    result = _primary_parent_common_earnings(facts, cutoff, raws)
    proof = json.loads(result["model"]["source_proof"]["location"])
    by_accession = {r.provider_id: r for r in raws}
    for period in proof["periods"]:
        raw = by_accession[period["primary_proof"]["accession"]]
        soup = BeautifulSoup(raw.raw_bytes, "lxml")
        replay = primary_earnings_source_rows(soup, period, "0001012019")
        assert replay["common_eps_attribution"] == period["common_eps_attribution"]
        assert replay["income_rows"] == period["income_rows"]
        assert replay["tables"] == period["normalization_tables"]
        for row in period["gain_rows"]:
            inventory = (
                replay["cash_rows"]
                if row["incidence"] == "cash_reconciliation"
                else replay["income_rows"]
            )
            assert any(all(original[k] == row[k] for k in original) for original in inventory)
    series = {}
    for index, period in enumerate(proof["periods"]):
        for row in period["gain_rows"]:
            key = primary_earnings_gain_key(row, period)
            series[key] = series.get(key, Decimal(0)) + (-1 if index == 2 else 1) * Decimal(
                row["earnings_gain"]
            )
    assert series == {
        "GainLossOnDispositionOfAssets1:income_statement": Decimal("-69000"),
        "GainLossOnSaleOfPropertyPlantEquipment:cash_reconciliation": Decimal("-69000"),
    }


@pytest.mark.parametrize("damage", [None, "receipt_omitted", "gain_namespace"])
def test_reader_earnings_checks_with_capital_dependency_isolated(monkeypatch, damage):
    """Unit isolation only: this neither supplies nor authenticates RUSH capital."""
    security, fundamental, documents, cutoff = scope(monkeypatch)
    # The unmocked test above preserves the actual native denominator refusal.
    capital_sources = Mock(return_value={})
    capital_inventory = Mock(return_value=None)
    capital_authentication = Mock(return_value=None)
    monkeypatch.setattr(evidence, "authenticated_current_capital_documents", capital_sources)
    monkeypatch.setattr(evidence, "_current_capital_inventory", capital_inventory)
    monkeypatch.setattr(evidence, "_authenticate_current_capital", capital_authentication)
    model = fundamental.metrics["parent_common_earnings"]["model"]
    proof = json.loads(model["source_proof"]["location"])
    if damage == "receipt_omitted":
        proof["periods"][0].pop("common_eps_attribution")
    elif damage == "gain_namespace":
        proof["periods"][0]["gain_rows"][0]["namespace_uri"] = "urn:invalid"
    model["source_proof"]["location"] = json.dumps(proof, sort_keys=True)

    def read():
        return authenticated_parent_earnings_model(
            fundamental,
            documents,
            security.cik,
            cutoff,
            object_store=sources.original_source_store(documents),
        )

    if damage is None:
        reproduced = read()
        assert reproduced.earnings_bridge.output_metric.value == Decimal("265232000")
        assert reproduced.earnings_bridge.adjustments == ()
        capital_sources.assert_called_once()
        assert capital_inventory.call_count == 2
        capital_authentication.assert_called_once()
    else:
        with pytest.raises(ValueError, match="authenticated current source") as rejected:
            read()
        assert str(rejected.value.__cause__) == (
            "original common EPS attribution differs"
            if damage == "receipt_omitted"
            else "original earnings fact identity differs"
        )
        capital_authentication.assert_not_called()


@pytest.mark.parametrize(
    "damage",
    [
        "duplicate_primary",
        "nci",
        "nci_display_sign",
        "parent_display_sign",
        "numerator_display_sign",
        "common_caption",
        "numerator",
        "eps",
        "shares",
        "unit",
        "eps_unit_tree",
        "namespace",
        "hidden",
        "sibling",
        "context",
        "preferred",
        "positive_overlap",
    ],
)
def test_original_mutations_do_not_gain_parent_authority(damage):
    facts, raws, cutoff, _ = packet()
    annual = raws[0]
    soup = BeautifulSoup(annual.raw_bytes, "lxml")
    context = "d_2025-01-01_2025-12-31"
    table = _primary_earnings_income_table(soup, {context: ("", "0001012019", True)})
    tag = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:IncomeLossFromContinuingOperations", "contextref": context},
    )
    if damage == "duplicate_primary":
        table.insert_after(deepcopy(table))
    elif damage.endswith("_display_sign"):
        target = tag
        if damage != "numerator_display_sign":
            target = table.find(
                "ix:nonfraction",
                attrs={
                    "name": "us-gaap:"
                    + (
                        "NetIncomeLossAttributableToNoncontrollingInterest"
                        if damage == "nci_display_sign"
                        else "NetIncomeLoss"
                    ),
                    "contextref": context,
                },
            )
        target.insert_before("(")
        target.insert_after(")")
    elif damage == "nci":
        table.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:NetIncomeLossAttributableToNoncontrollingInterest",
                "contextref": context,
            },
        ).string = "2,261"
    elif damage == "common_caption":
        tag.find_parent("tr").find("td").string = "Net income available to other investors"
    elif damage == "numerator":
        tag.string = "263,779"
    elif damage == "eps":
        soup.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:IncomeLossFromContinuingOperationsPerBasicShare",
                "contextref": context,
            },
        ).string = "9.99"
    elif damage == "shares":
        soup.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:WeightedAverageNumberOfSharesOutstandingBasic",
                "contextref": context,
            },
        ).string = "1"
    elif damage == "unit":
        tag["unitref"] = "Share"
    elif damage == "eps_unit_tree":
        eps = soup.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:IncomeLossFromContinuingOperationsPerBasicShare",
                "contextref": context,
            },
        )
        unit = soup.find("xbrli:unit", attrs={"id": eps["unitref"]})
        unit.find("xbrli:unitnumerator").append(
            unit.find("xbrli:unitdenominator").find("xbrli:measure").extract()
        )
    elif damage == "namespace":
        tag["xmlns:us-gaap"] = "urn:invalid"
    elif damage == "hidden":
        tag.find_parent("tr")["style"] = "display:none"
    elif damage == "sibling":
        tag.insert_after(" 999")
    elif damage == "context":
        soup.find("xbrli:context", attrs={"id": context}).find("xbrli:identifier")["scheme"] = (
            "urn:invalid"
        )
    elif damage == "preferred":
        tag["name"] = "us-gaap:PreferredStockDividendsAndOtherAdjustments"
    else:
        for name in ["GainLossOnDispositionOfAssets1", "GainLossOnSaleOfPropertyPlantEquipment"]:
            soup.find(
                "ix:nonfraction", attrs={"name": "us-gaap:" + name, "contextref": context}
            ).string = "1,000"
    changed = [annual.model_copy(update={"raw_bytes": str(soup).encode()}), raws[1]]
    result = _primary_parent_common_earnings(facts, cutoff, changed)
    assert result["status"] == "unsupported"


def test_explicit_common_tag_keeps_existing_route():
    _, raws, _, _ = packet()
    soup = BeautifulSoup(raws[0].raw_bytes, "lxml")
    context = "d_2025-01-01_2025-12-31"
    table = _primary_earnings_income_table(soup, {context: ("", "0001012019", True)})
    tag = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:IncomeLossFromContinuingOperations", "contextref": context},
    )
    tag["name"] = "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic"
    assert (
        primary_common_eps_attribution(
            soup, table, {"start": "2025-01-01", "end": "2025-12-31"}, "0001012019"
        )
        is None
    )
