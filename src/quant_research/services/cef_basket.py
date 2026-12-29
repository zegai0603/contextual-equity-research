"""The closed-end fund year-end basket: one paper trade a year, at ZK's word (2026-12-15).

The rule is the one trial ``cef-year-end-basket`` passed on 2026-12-07 (status doc, Evidence), and
nothing here may drift from it:

* Signal, at the close of the 6th-last December session: among the 271 funds of the trial's price
  file, those with a close of $3 or more, a 20-session median dollar volume of $500,000 or more and
  a close within the year's first 5 sessions, ranked by price return since that first close
  (split-adjusted, no dividends: a tax loss is a price loss).
* Buy the 15 lowest on the 5th-last December session, $1,000 each in whole shares, at the market.
  The trial filled at the open plus 0.3% to 0.7%, standing in for the 10:45 pass; this sends at
  10:45 New York or later, and never after 12:45 because that session closes at 13:00.
* Sell everything at the market from 10:45 on the 10th January session. A missed sale goes out on
  the next run, one order a fund a day.

It trades the research paper account (``ALPACA_API_KEY``), the only account with idle cash when it
was built: the mix account's cash belongs to its two layers. It reads no database, so the research
account's paper stop does not reach it; ``cef-basket --sell-now`` is its stop. Every fund of the
list held in that account counts as the basket's.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from math import floor
from statistics import median
from typing import Any, Literal, Protocol

import httpx

from quant_research.adapters.alpaca import AlpacaMarketDataSource, AlpacaPaperExecutionClient
from quant_research.clock import utc_now
from quant_research.config import Settings
from quant_research.domain.source_schemas import MarketBar
from quant_research.services.market_calendar import (
    NEW_YORK,
    is_us_equity_session,
    latest_completed_us_equity_session,
    previous_us_equity_session,
    us_equity_session_close,
    us_equity_session_open,
)
from quant_research.services.overlay_layer import OverlayBroker

# The funds of artifacts/alpha-2026-11-14/structural/cef/px.parquet, listed in 2026.
UNIVERSE = frozenset(
    """
    ACP ACV AEF AFB AGD AIO AOD ASG ASGI AVK AWF BBN BCV BCX BDJ BGB BGH BGR BGT BGX BGY BHK BHV
    BIT BKT BLW BME BMN BOE BRW BSL BST BTO BTT BTZ BUI BWG CAF CCD CEE CEV CGO CHI CHW CHY CII
    CIK CLM CPZ CRF CSQ DBL DHF DHY DMA DMB DMO DNP DPG DSL DSM DSU DTF EAD ECF EDD EDF EEA EFR
    EFT EHI EIM EMD EMF EMO EOD EOI EOS EOT ERC ERH ETB ETG ETJ ETO ETV ETW ETX ETY EVF EVG EVN
    EVT EVV EXG FFA FINS FLC FMN FMY FOF FRA FT FTF GAB GAM GCV GDL GDO GDV GGN GGT GGZ GHY GLO
    GLQ GLU GLV GNT GOF GUT HEQ HIO HPF HQH HQL HTD HYI HYT IAF IDE IFN IGD IGI IGR IIF IIM IQI
    ISD JCE JFR JGH JHI JHS JLS JMM JQC JRI JRS KIO KTF KYN LEO LGI MCN MFM MGF MHD MHF MIN MIY
    MMD MMT MMU MPA MQY MSD MUA MUC MUJ MXE MYI MYN NAC NAD NAN NAZ NBB NBH NCA NCV NCZ NDMO NEA
    NFJ NHS NIE NIM NKX NMAI NMCO NMI NML NMS NMT NMZ NNY NPCT NPV NRK NRO NUV NUW NVG NXP NZF
    OIA OPP PAI PCF PCM PCN PCQ PDI PDO PDT PEO PFL PFN PGP PGZ PHK PIM PML PMM PMO PNI PPT PTY
    QQQX RA RCS RFI RFM RGT RIV RMI RMM RQI RSF RVT SBI SCD SDHY SOR SPXX SRV STK SWZ TDF TEI THQ
    THW USA UTF UTG VBF VCV VGI VGM VKI VKQ VLT VMO VPV VTN VVR WEA WIA WIW ZTR
    """.split()  # noqa: SIM905  (271 symbols read better as text)
)
FUNDS = 15
LOT = 1_000.0
MIN_PRICE = 3.0
MIN_DOLLAR_VOLUME = 500_000.0
TRADE_FROM = time(10, 45)
BUY_UNTIL = time(12, 45)


class SplitAdjustedBars(Protocol):
    async def get_bars(
        self,
        symbols: list[str],
        start: datetime,
        end: datetime,
        timeframe: str = "1Day",
        *,
        adjustment: Literal["raw", "split", "dividend", "all"] = "all",
    ) -> list[MarketBar]: ...


def _sessions(year: int, month: int) -> list[date]:
    day, out = date(year, month, 1), []
    while day.month == month:
        if is_us_equity_session(day):
            out.append(day)
        day += timedelta(days=1)
    return out


def turn_days(year: int) -> tuple[date, date, date]:
    """Signal, buy and sell day of the turn bought in December of ``year``."""

    december = _sessions(year, 12)
    return december[-6], december[-5], _sessions(year + 1, 1)[9]


def ranked(bars: Sequence[MarketBar], signal_day: date) -> list[tuple[str, float]]:
    """Eligible funds and their price return this year at ``signal_day``'s close, lowest first."""

    year_start = _sessions(signal_day.year, 1)[4]
    recent = signal_day
    for _ in range(19):
        recent = previous_us_equity_session(recent)
    history: dict[str, dict[date, MarketBar]] = defaultdict(dict)
    for bar in bars:
        day = bar.timestamp.astimezone(NEW_YORK).date()
        if day <= signal_day:
            history[bar.ticker][day] = bar
    out = []
    for symbol, days in history.items():
        first, last = days[min(days)], days.get(signal_day)
        turnover = [float(b.close) * b.volume for day, b in days.items() if day >= recent]
        if (
            last is not None
            and min(days) <= year_start
            and float(last.close) >= MIN_PRICE
            and len(turnover) >= 10
            and median(turnover) >= MIN_DOLLAR_VOLUME
        ):
            out.append((symbol, float(last.close) / float(first.close) - 1))
    return sorted(out, key=lambda item: (item[1], item[0]))


async def _ranked(market: SplitAdjustedBars, signal_day: date) -> list[tuple[str, float]]:
    bars = await market.get_bars(
        sorted(UNIVERSE),
        datetime(signal_day.year, 1, 1, tzinfo=UTC),
        datetime.combine(signal_day + timedelta(days=1), time(), tzinfo=UTC),
        adjustment="split",
    )
    return ranked(bars, signal_day)


def _order(turn: int, side: str, symbol: str, quantity: int | str, tag: str = "") -> dict[str, Any]:
    return {
        "symbol": symbol,
        "qty": str(quantity),
        "side": side,
        "type": "market",
        "time_in_force": "day",
        "client_order_id": f"cef-{turn}-{side}-{symbol}{tag}",
    }


async def _submit(broker: OverlayBroker, order: dict[str, Any]) -> dict[str, Any] | None:
    """The order as the broker has it, sent once; None when it was refused or ended unfilled."""

    existing = await broker.get_order_by_client_id(order["client_order_id"])
    if existing:
        # A dead order must not count as a fund bought: the next-ranked fund takes its place.
        return None if existing["status"] in ("canceled", "expired", "rejected") else existing
    try:
        return await broker.submit_order(order)
    except httpx.HTTPStatusError:
        return None


async def cef_basket(
    market: SplitAdjustedBars,
    broker: OverlayBroker | None,
    now: datetime,
    *,
    sell_now: bool = False,
) -> dict[str, Any]:
    """One pass. Without a broker it only reports the ranking at the last completed close."""

    today = now.astimezone(NEW_YORK).date()
    turn = today.year if today.month == 12 else today.year - 1
    signal_day, buy_day, sell_day = turn_days(turn)
    report: dict[str, Any] = {
        "turn": turn,
        "signal_day": signal_day.isoformat(),
        "buy_day": buy_day.isoformat(),
        "sell_day": sell_day.isoformat(),
    }
    if broker is None:
        as_of = latest_completed_us_equity_session(now)
        picks = (await _ranked(market, as_of))[:FUNDS]
        return report | {"status": "preview", "as_of": as_of.isoformat(), "lowest": picks}
    held = {
        position["symbol"]: position["qty"]
        for position in await broker.get_positions()
        if position["symbol"] in UNIVERSE and float(position["qty"]) > 0
    }
    report["held"] = held
    opened, closed = us_equity_session_open(today), us_equity_session_close(today)
    clock = now.astimezone(NEW_YORK).time()
    in_session = opened is not None and closed is not None and opened <= now < closed
    if sell_now or today >= sell_day:
        if not held:
            return report | {"status": "nothing_held"}
        if not in_session or not (sell_now or clock >= TRADE_FROM):
            return report | {"status": "waiting_to_sell"}
        orders = {
            symbol: await _submit(broker, _order(turn, "sell", symbol, qty, f"-{today:%m%d}"))
            for symbol, qty in held.items()
        }
        return report | {
            "status": "sold",
            "orders": {s: o and o["status"] for s, o in orders.items()},
        }
    if today != buy_day or not in_session or not TRADE_FROM <= clock < BUY_UNTIL:
        return report | {"status": "waiting"}
    bought: dict[str, Any] = dict.fromkeys(held, "held")
    skipped: dict[str, str] = {}
    candidates = [symbol for symbol, _ in await _ranked(market, signal_day)][: 3 * FUNDS]
    # The trial bought only funds that opened that day, and the broker's own latest trade is one
    # exchange's (IEX), where a thin fund may not have traded. A day bar is the whole market's.
    opened_today = {
        bar.ticker: float(bar.close)
        for bar in await market.get_bars(
            candidates, datetime.combine(today, time(), tzinfo=NEW_YORK), now, adjustment="raw"
        )
        if bar.timestamp.astimezone(NEW_YORK).date() == today
    }
    for symbol in candidates:
        if len(bought) >= FUNDS:
            break
        if symbol in bought:
            continue
        if symbol not in opened_today:
            skipped[symbol] = "no_trade_today"
            continue
        order = await _submit(
            broker, _order(turn, "buy", symbol, floor(LOT / opened_today[symbol]))
        )
        if order is None:
            skipped[symbol] = "refused"
            continue
        bought[symbol] = order["status"]
    return report | {"status": "bought", "orders": bought, "skipped": skipped}


async def run_cef_basket(
    settings: Settings, *, sell_now: bool = False, preview: bool = False
) -> dict[str, Any]:
    if not settings.alpaca_api_key or not settings.alpaca_api_secret:
        raise ValueError("the closed-end fund basket needs Alpaca credentials")
    key, secret = settings.alpaca_api_key, settings.alpaca_api_secret
    market = AlpacaMarketDataSource(key, secret, feed="sip")
    broker = None if preview else AlpacaPaperExecutionClient(key, secret)
    try:
        return await cef_basket(market, broker, utc_now(), sell_now=sell_now)
    finally:
        await market.client.close()
        if broker is not None:
            await broker.close()
