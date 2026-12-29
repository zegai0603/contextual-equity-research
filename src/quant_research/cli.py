from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path

from quant_research.adapters.reference_csv import CsvReferenceDataSource
from quant_research.backtesting.earnings_drift import eligible_drift_universe
from quant_research.config import get_settings
from quant_research.db.session import SessionLocal, assert_database_schema_current
from quant_research.services.bitcoin_shadow import run_bitcoin_shadow
from quant_research.services.cef_basket import run_cef_basket
from quant_research.services.fundamentals import (
    liquid_fundamental_securities,
    reconcile_stale_capital_structures,
)
from quant_research.services.funnel_watch import funnel_report
from quant_research.services.market_calendar import latest_completed_us_equity_session
from quant_research.services.month_end_shadow import run_month_end_shadow
from quant_research.services.strategy_layers import strategy_layer_report
from quant_research.services.universe import refresh_point_in_time_universe


async def load_universe(path: Path, as_of: date) -> int:
    assert_database_schema_current()
    securities = await CsvReferenceDataSource(path).get_universe(as_of)
    with SessionLocal() as session:
        return refresh_point_in_time_universe(
            session,
            securities,
            as_of,
            captured_at=datetime.now(UTC),
        )


def reconcile_capital_structures(*, dry_run: bool) -> dict[str, object]:
    assert_database_schema_current()
    with SessionLocal() as session:
        result = reconcile_stale_capital_structures(
            session,
            liquid_fundamental_securities(session),
            as_of=datetime.now(UTC),
            dry_run=dry_run,
        )
        if dry_run:
            session.rollback()
        else:
            session.commit()
        return result


def main() -> None:
    policy_settings = get_settings()
    parser = argparse.ArgumentParser()
    subcommands = parser.add_subparsers(dest="command", required=True)
    universe = subcommands.add_parser("load-universe")
    universe.add_argument("path", type=Path)
    universe.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    subcommands.add_parser("strategy-layers", help="Print each strategy layer's paper scorecard")
    subcommands.add_parser(
        "month-end-shadow", help="Report the month-end forward trial (read-only, no orders)"
    )
    subcommands.add_parser(
        "bitcoin-shadow", help="Report the bitcoin trend forward trial (read-only, no orders)"
    )
    basket = subcommands.add_parser(
        "cef-basket",
        help="Closed-end fund year-end basket on the research paper account: buys on the "
        "5th-last December session, sells on the 10th January session, else does nothing",
    )
    basket.add_argument("--preview", action="store_true", help="Rank the funds; no orders")
    basket.add_argument("--sell-now", action="store_true", help="Sell the basket today")
    subcommands.add_parser(
        "strategy-universe", help="Print today's eligible drift list for the strategy server"
    )
    subcommands.add_parser(
        "funnel", help="Print each pipeline stage's output per close-to-close cycle"
    )
    capital = subcommands.add_parser(
        "reconcile-capital-structures",
        help="Rebuild capital rows whose latest fundamentals ledger no capital row carries",
    )
    capital.add_argument("--dry-run", action="store_true", help="Count stale rows only")
    args = parser.parse_args()
    if args.command == "load-universe":
        inserted = asyncio.run(load_universe(args.path, args.as_of))
        print(f"loaded {inserted} point-in-time security rows")
    elif args.command == "reconcile-capital-structures":
        print(json.dumps(reconcile_capital_structures(dry_run=args.dry_run), indent=2))
    elif args.command == "funnel":
        with SessionLocal() as session:
            print(json.dumps(funnel_report(session), indent=2))
    elif args.command == "strategy-universe":
        now = datetime.now(UTC)
        with SessionLocal() as session:
            securities = eligible_drift_universe(session, now)
        # Empty unless the last completed session's eligibility refresh ran; the push skips it.
        print(
            json.dumps(
                {
                    "as_of": latest_completed_us_equity_session(now).isoformat(),
                    "securities": [[s.ticker, s.cik, s.benchmark] for s in securities],
                }
            )
        )
    elif args.command == "month-end-shadow":
        print(json.dumps(asyncio.run(run_month_end_shadow(policy_settings)), indent=2))
    elif args.command == "bitcoin-shadow":
        print(json.dumps(asyncio.run(run_bitcoin_shadow(policy_settings)), indent=2))
    elif args.command == "cef-basket":
        report = asyncio.run(
            run_cef_basket(policy_settings, sell_now=args.sell_now, preview=args.preview)
        )
        print(json.dumps(report, indent=2))
    elif args.command == "strategy-layers":
        with SessionLocal() as session:
            print(
                json.dumps(strategy_layer_report(session, policy_settings), indent=2, default=str)
            )


if __name__ == "__main__":
    main()
