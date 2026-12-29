"""Paper operator commands: python -m quant_research.paper_control {status,disable,enable,...}.

The kill switch (status/disable/enable) and position reviews need only the database. Cancel
and portfolio-sync call Alpaca Paper, so they also need the Alpaca Paper credentials.

The kill switch runs in the API container, whose database role may only append control events.
Portfolio sync, cancel and review write research and execution state, so run them in dagster-code
(the worker role); `make paper-sync` and `make paper-cancel` do.

A review checks the paper portfolio snapshot, which must be under five minutes old. Run
portfolio-sync, read case_check from GET /paper-executions/{id}, then run review.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys
from typing import Any
from uuid import UUID

import httpx
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from quant_research.adapters.alpaca import (
    AlpacaPaperExecutionClient,
    AlpacaPaperPortfolioSource,
    AlpacaPortfolioError,
)
from quant_research.config import Settings, get_settings
from quant_research.db.session import SessionLocal
from quant_research.domain.execution_schemas import PaperPositionReviewInput
from quant_research.services.paper_execution import PaperExecutionError, PaperExecutionService
from quant_research.services.paper_position_reviews import PaperPositionReviewService
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_workflow import ResearchWorkflow


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="show the kill switch and blocking failures")
    disable = actions.add_parser("disable", help="lock new paper transmissions")
    disable.add_argument("--reason", default="manual kill switch")
    enable = actions.add_parser("enable", help="unlock new paper transmissions")
    enable.add_argument("--reason", default="manual kill switch")
    enable.add_argument("--confirm", default="", help='type exactly "ENABLE PAPER EXECUTION"')

    cancel = actions.add_parser("cancel", help="cancel one open paper order at Alpaca Paper")
    cancel.add_argument("execution_id", type=UUID)
    cancel.add_argument("--confirm", required=True, help='type exactly "CANCEL <TICKER> PAPER"')

    actions.add_parser(
        "portfolio-sync", help="record a fresh Alpaca Paper portfolio snapshot before a review"
    )

    review = actions.add_parser(
        "review", help="record a position review, adopting proposed exit controls"
    )
    review.add_argument("execution_id", type=UUID)
    review.add_argument("--outcome", required=True, choices=["keep", "watch", "break"])
    review.add_argument("--rationale", required=True)
    review.add_argument("--ticker", required=True, help="the held ticker, typed to confirm")
    review.add_argument(
        "--review-input-hash",
        required=True,
        help="case_check.review_input_hash from GET /paper-executions/{id}",
    )
    review.add_argument(
        "--next-evidence-deadline-at",
        help="ISO 8601 time by which new evidence must arrive",
    )
    review.add_argument(
        "--monitoring-controls-hash",
        help="case_check.monitoring_controls_proposal.hash, to adopt the proposed exit controls",
    )
    return parser


def _alpaca_credentials(settings: Settings) -> tuple[str, str]:
    # Refuse before anything is recorded: a cancel request must never be logged for a broker
    # call that cannot authenticate.
    if not settings.alpaca_api_key or not settings.alpaca_api_secret:
        raise PaperExecutionError("Alpaca Paper credentials are not configured")
    return settings.alpaca_api_key, settings.alpaca_api_secret


async def _cancel(
    session: Session, settings: Settings, execution_id: UUID, *, reviewer: str, confirmation: str
) -> dict[str, Any]:
    key, secret = _alpaca_credentials(settings)
    client = AlpacaPaperExecutionClient(key, secret)
    portfolio = AlpacaPaperPortfolioSource(key, secret)
    try:
        return await PaperExecutionService(session, settings, client, portfolio).cancel(
            execution_id, reviewer=reviewer, typed_confirmation=confirmation
        )
    finally:
        await client.close()
        await portfolio.client.close()


async def _sync_portfolio(session: Session, settings: Settings) -> dict[str, Any]:
    source = AlpacaPaperPortfolioSource(*_alpaca_credentials(settings))
    try:
        portfolio = await source.get_snapshot()
    finally:
        await source.client.close()
    snapshot = ResearchWorkflow(session).ingest_portfolio(portfolio)
    return {
        "id": str(snapshot.id),
        "as_of": snapshot.as_of,
        "nav": str(snapshot.nav),
        "cash": str(snapshot.cash),
        "positions": [item.model_dump(mode="json") for item in portfolio.positions],
    }


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    # A "cli:" reviewer can never match the "system" locks that recover automatically.
    reviewer = f"cli:{getpass.getuser()}"
    settings = get_settings()
    try:
        review = (
            PaperPositionReviewInput(
                outcome=args.outcome,
                rationale=args.rationale,
                typed_ticker=args.ticker,
                expected_review_input_hash=args.review_input_hash,
                next_evidence_deadline_at=args.next_evidence_deadline_at,
                expected_monitoring_controls_hash=args.monitoring_controls_hash,
            )
            if args.action == "review"
            else None
        )
    except ValidationError as error:
        print(error, file=sys.stderr)
        return 2
    with SessionLocal() as session:
        try:
            if args.action == "cancel":
                result = asyncio.run(
                    _cancel(
                        session,
                        settings,
                        args.execution_id,
                        reviewer=reviewer,
                        confirmation=args.confirm,
                    )
                )
            elif args.action == "portfolio-sync":
                result = asyncio.run(_sync_portfolio(session, settings))
            elif review is not None:
                result = PaperPositionReviewService(session).review(
                    args.execution_id, **review.model_dump(), reviewer=reviewer
                )
            else:
                # Control reads and writes never contact the broker, so no clients are needed.
                service = PaperExecutionService(session, settings, None, None)  # type: ignore[arg-type]
                result = (
                    service.control_state()
                    if args.action == "status"
                    else service.set_control(
                        action=args.action,
                        reason=args.reason,
                        reviewer=reviewer,
                        typed_confirmation="DISABLE PAPER EXECUTION"
                        if args.action == "disable"
                        else args.confirm,
                    )
                )
        except LookupError:
            print("paper execution not found", file=sys.stderr)
            return 1
        except (PaperExecutionError, AlpacaPortfolioError, ResearchReadinessError) as error:
            print(error, file=sys.stderr)
            return 1
        except httpx.HTTPError as error:
            print(f"Alpaca Paper request failed: {type(error).__name__}", file=sys.stderr)
            return 1
        except SQLAlchemyError as error:
            session.rollback()
            # A permission error usually means a write command ran in the API container.
            detail = getattr(error, "orig", None) or error
            print(f"database error: {type(error).__name__}: {detail}", file=sys.stderr)
            return 1
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
