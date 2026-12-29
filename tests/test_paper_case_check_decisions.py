from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import cast

from quant_research.db.models import ResearchCase
from quant_research.domain.enums import CaseStatus
from quant_research.services.paper_case_checks import (
    case_resolution_decision,
    evaluate_falsifiers,
)


def _case(status: CaseStatus) -> ResearchCase:
    return cast(ResearchCase, SimpleNamespace(status=status))


def test_untested_is_maturity_not_a_manual_monitoring_gate() -> None:
    assert case_resolution_decision(_case(CaseStatus.UNTESTED)) == "keep"
    assert case_resolution_decision(_case(CaseStatus.WATCH)) == "keep"
    assert case_resolution_decision(_case(CaseStatus.REJECTED)) == "break"
    assert case_resolution_decision(_case(CaseStatus.EVIDENCE_GATHERING)) == "review"


def test_structured_price_falsifiers_are_evaluated_without_guessing_from_text() -> None:
    evaluated_at = datetime(2026, 8, 19, 8, 30, tzinfo=UTC)
    results = evaluate_falsifiers(
        [
            {
                "id": "downside_break",
                "statement": "Break below the approved downside value.",
                "source": "portfolio_snapshot",
                "metric": "paper_mark_price",
                "operator": "lte",
                "threshold": "7",
                "action": "break",
            },
            "Narrative falsifier remains intentionally unevaluated.",
        ],
        current_review_price=Decimal("8.50"),
        paper_mark=Decimal("6.99"),
        evaluated_at=evaluated_at,
    )

    assert results[0]["status"] == "triggered"
    assert results[0]["observed_value"] == "6.99"
    assert results[0]["evaluated_at"] == evaluated_at.isoformat()
    assert results[1]["status"] == "not_evaluated"


def test_structured_falsifier_actions_cover_keep_review_and_break() -> None:
    evaluated_at = datetime(2026, 8, 29, 8, 30, tzinfo=UTC)
    rules = [
        {
            "id": "price_break",
            "statement": "Break below downside.",
            "source": "portfolio_snapshot",
            "metric": "paper_mark_price",
            "operator": "lte",
            "threshold": "7",
            "action": "break",
        },
        {
            "id": "fundamental_review",
            "statement": "Review a newer fundamental snapshot.",
            "source": "research_lineage",
            "metric": "fundamental_snapshot_changed",
            "operator": "eq",
            "threshold": True,
            "action": "review",
        },
    ]

    keep = evaluate_falsifiers(
        rules,
        current_review_price=Decimal("9"),
        paper_mark=Decimal("9"),
        fundamental_snapshot_changed=False,
        evaluated_at=evaluated_at,
    )
    review = evaluate_falsifiers(
        rules,
        current_review_price=Decimal("9"),
        paper_mark=Decimal("9"),
        fundamental_snapshot_changed=True,
        evaluated_at=evaluated_at,
    )
    broken = evaluate_falsifiers(
        rules,
        current_review_price=Decimal("6"),
        paper_mark=Decimal("6"),
        fundamental_snapshot_changed=False,
        evaluated_at=evaluated_at,
    )

    assert [item["status"] for item in keep] == ["not_triggered", "not_triggered"]
    assert review[1]["status"] == "triggered" and review[1]["action"] == "review"
    assert broken[0]["status"] == "triggered" and broken[0]["action"] == "break"


def test_malformed_structured_falsifier_is_not_executable() -> None:
    result = evaluate_falsifiers(
        [{"id": "missing-contract", "metric": "paper_mark_price", "threshold": "7"}],
        current_review_price=Decimal("6"),
        paper_mark=Decimal("6"),
        evaluated_at=datetime(2026, 8, 29, 8, 30, tzinfo=UTC),
    )

    assert result[0]["status"] == "not_evaluated"


def test_price_falsifier_preserves_wealth_basis_after_split_and_cash_distribution() -> None:
    rule = {
        "id": "price_break",
        "statement": "Break below downside.",
        "source": "portfolio_snapshot",
        "metric": "paper_mark_price",
        "operator": "lte",
        "threshold": "7",
        "action": "break",
    }
    result = evaluate_falsifiers(
        [rule],
        current_review_price=None,
        paper_mark=Decimal("2.50"),
        evaluated_at=datetime(2026, 1, 20, 21, tzinfo=UTC),
        price_threshold_factors={"paper_mark_price": Decimal("2")},
        price_threshold_cash_offsets={"paper_mark_price": Decimal("1.25")},
    )[0]
    assert result["frozen_threshold"] == "7"
    assert result["threshold"] == "2.25"
    assert result["status"] == "not_triggered"
    assert rule["threshold"] == "7"


def test_unavailable_cash_valuation_preserves_nonprice_falsifiers() -> None:
    rules = [
        {
            "id": "price_break",
            "statement": "Break below downside.",
            "source": "portfolio_snapshot",
            "metric": "paper_mark_price",
            "operator": "lte",
            "threshold": "7",
            "action": "break",
        },
        {
            "id": "case_break",
            "statement": "Case was rejected.",
            "source": "research_lineage",
            "metric": "research_case_rejected",
            "operator": "eq",
            "threshold": True,
            "action": "break",
        },
    ]
    for offset in [None, Decimal("NaN"), Decimal("Infinity"), Decimal("-1"), Decimal("7")]:
        results = evaluate_falsifiers(
            rules,
            current_review_price=None,
            paper_mark=Decimal("1"),
            research_case_rejected=True,
            evaluated_at=datetime(2026, 1, 20, 21, tzinfo=UTC),
            price_threshold_cash_offsets={"paper_mark_price": offset},
        )
        assert results[0]["status"] == "unknown"
        assert results[1]["status"] == "triggered"
