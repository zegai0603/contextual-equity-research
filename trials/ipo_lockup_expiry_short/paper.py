"""Paper short orders for the IPO lock-up short, on its own Alpaca paper account.

The owner's word on 2026-12-20: "ya proceed to add on new paper". The trial failed its gate on
the trade count, so this is not a pass. The forward shadow (``shadow.py``) stays the scored trial;
nothing here changes its rule or its verdict, and paper results change no verdict.

What paper adds: the broker accepts or refuses each short, and the fills are the broker's
simulated fills rather than a cost model. What it cannot show: paper fills are simulated; no
borrow fee is charged on easy-to-borrow names; hard-to-borrow names are skipped, never located.

The signals are the shadow's (``window``, ``liquidity``, ``ipo_bars``). The account holds cash and
pairs only, with no SPY of its own: each slot sells the stock short and buys SPY for the same
dollars, so the account's profit is what the rule added over SPY and gross exposure stays at or
under 100% of equity. At most 10 slots of 5% of equity (open shorts plus entries pending); several
signals on one day are taken highest 60-bar median dollar volume first, as in ``run.py``.

Times, New York, from Alpaca's "Orders at Alpaca" page (Time in Force): an ``opg`` order sent
after 9:28 and before 19:00 is rejected; a ``cls`` order sent after 15:50 and before 19:00 is
rejected. So:

* Entry, as the card has it: a sell-short limit at 0.97 x the close before entry, good for that
  session only, in whole shares: ``opg`` before 9:28, ``day`` during the entry session (recorded
  late); after it the entry is missed and never sent. The SPY buy is a market order sent once the
  broker took the short; a SPY leg that is missing while the short has a fill (a timeout, say) is
  sent on a later pass, sized from the short's filled shares. No new short when the open shorts'
  value plus the new slot would exceed half the equity.
* Cover, on the event day: buy back the short and sell that slot's SPY with market ``cls``
  orders before 15:50, market ``day`` orders from 15:50 to the close. A cover not done that day
  goes out on the next pass: ``opg`` before 9:28, ``day`` in session. Early closes are not modelled.
* Outside those windows a pass sends nothing and waits.

Stop: the file ``artifacts/shadows/ipo-lockup/STOP`` holds the reason. It is read before the
signals, and a pass whose signals cannot be worked out runs on the last saved ones, so the stop
never waits on SEC or market data. While it exists no entry leg is sent and every unfilled entry
order is cancelled; covers still go. A ``cover-now`` line in it buys back every short position and
sells the whole SPY position at the market on each pass, sized from the positions. Releasing is
deleting the file by hand.

Orders are named ``lockup-{symbol}-{entry:%Y%m%d}-{short|spy|cover|spyout}`` and looked up before
they are sent, so a pass can run any number of times; a cover or SPY sale that ended unfilled is
sent again under the same name plus ``-MMDD``. A cover is sized from the broker's short position
(a split changes it), never more than that position. No state is kept but the log and the
day's signals (``signals.json``), which are worked out once a New York day.

Run from the repository root:
    uv run python -m trials.ipo_lockup_expiry_short.paper            # one pass (run)
    uv run python -m trials.ipo_lockup_expiry_short.paper status     # stop, equity, positions
    uv run python -m trials.ipo_lockup_expiry_short.paper stop "<reason>"
    uv run python -m trials.ipo_lockup_expiry_short.paper cover-now
    uv run python -m trials.ipo_lockup_expiry_short.paper install    # a pass every 30 minutes
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import floor
from typing import Any, Protocol

import httpx

from quant_research.adapters.alpaca import AlpacaPaperExecutionClient
from quant_research.clock import utc_now
from quant_research.config import Settings, get_settings
from quant_research.services.market_calendar import (
    NEW_YORK,
    is_us_equity_session,
    us_equity_session_close,
    us_equity_session_open,
)
from quant_research.services.month_end_shadow import BarSource
from quant_research.services.paper_execution_ledger import alpaca_target_price
from trials.ipo_lockup_expiry_short.shadow import (
    ROOT,
    START,
    easy,
    install,
    ipo_bars,
    liquidity,
    listed_assets,
    market_source,
    prospectuses,
    window,
)

SLOTS, SLOT_FRAC, HALF = 10, 0.05, 0.5
LIMIT = Decimal("0.97")  # the entry limit, a fraction of the close before entry
OPG_UNTIL, CLS_UNTIL = time(9, 28), time(15, 50)
DEAD = ("canceled", "expired", "rejected")
# shortcut: a slot is followed for 10 days after its event day (a cover or SPY sale that died
# is retried in that time); an open short is followed for as long as it is open
FOLLOW_DAYS = 10
OUT = ROOT / "artifacts/shadows/ipo-lockup"
STOP, LOG, SIGNALS = OUT / "STOP", OUT / "paper.jsonl", OUT / "signals.json"
COVER_NOW = "cover-now"


class Broker(Protocol):
    async def get_account(self) -> dict[str, Any]: ...

    async def get_positions(self) -> list[dict[str, Any]]: ...

    async def get_asset(self, symbol: str) -> dict[str, Any]: ...

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None: ...

    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    async def cancel_order(self, broker_order_id: str) -> bool: ...


async def signals(
    filings: list[tuple[str, date]], assets: list[dict[str, Any]], market: BarSource, today: date
) -> list[dict[str, Any]]:
    """The shadow's signals with entry from START to ``today``, priced at the close before entry."""
    matched, spy = await ipo_bars(filings, assets, market, today)
    out = []
    for symbol, stock in matched.items():
        entry, cover = window(stock[0][0])
        dollars = liquidity(stock, entry)
        if START <= entry <= today and dollars is not None:
            close = [bar[2] for bar in stock if bar[0] < entry][-1]
            spy_close = spy[max(day for day in spy if day < entry)][2]
            out.append(
                {
                    "symbol": symbol,
                    "entry": entry,
                    "cover": cover,
                    "dollars": dollars,
                    "close": close,
                    "spy_close": spy_close,
                }
            )
    return out


def _id(signal: dict[str, Any], leg: str) -> str:
    return f"lockup-{signal['symbol']}-{signal['entry']:%Y%m%d}-{leg}"


def _filled(orders: list[dict[str, Any]]) -> float:
    return sum(float(order.get("filled_qty") or 0) for order in orders)


def _pending(orders: list[dict[str, Any]]) -> bool:
    return any(order["status"] not in (*DEAD, "filled") for order in orders)


async def _attempts(broker: Broker, signal: dict[str, Any], leg: str, today: date) -> list[Any]:
    """The leg's orders: the first and its daily retries from entry through ``today``."""
    first = await broker.get_order_by_client_id(_id(signal, leg))
    if first is None:  # a retry is only ever sent after a first order
        return []
    out, day = [first], signal["entry"]
    while day <= today:
        if is_us_equity_session(day):
            retry = await broker.get_order_by_client_id(f"{_id(signal, leg)}-{day:%m%d}")
            out += [retry] if retry else []
        day += timedelta(days=1)
    return out


async def _send(
    broker: Broker, events: list[dict[str, Any]], order: dict[str, Any], **note: Any
) -> dict[str, Any] | None:
    """The order as the broker has it, sent once; None when the broker refused it."""
    existing = await broker.get_order_by_client_id(order["client_order_id"])
    if existing:
        return existing
    try:
        placed = await broker.submit_order(order)
    except httpx.HTTPStatusError as error:
        events.append(
            {
                "event": "refused_by_broker",
                "order": order["client_order_id"],
                "text": error.response.text,
            }
        )
        return None
    except httpx.TransportError as error:  # the next pass finds the order by name if it went
        events.append(
            {"event": "send_failed", "order": order["client_order_id"], "text": repr(error)}
        )
        return None
    events.append(
        {
            "event": "sent",
            "order": order["client_order_id"],
            "side": order["side"],
            "qty": order["qty"],
            "time_in_force": order["time_in_force"],
            "status": placed["status"],
            **note,
        }
    )
    return placed


def _order(
    client_order_id: str, symbol: str, side: str, qty: float, tif: str, limit: Decimal | None = None
) -> dict[str, Any]:
    order = {
        "symbol": symbol,
        "qty": str(int(qty)),
        "side": side,
        "type": "market" if limit is None else "limit",
        "time_in_force": tif,
        "client_order_id": client_order_id,
    }
    return order if limit is None else order | {"limit_price": str(limit)}


async def paper(
    signals: list[dict[str, Any]], broker: Broker, now: datetime, stop: str | None = None
) -> dict[str, Any]:
    """One pass. ``stop`` is the STOP file's text, None without one."""
    today, clock = now.astimezone(NEW_YORK).date(), now.astimezone(NEW_YORK).time()
    opened, closed = us_equity_session_open(today), us_equity_session_close(today)
    in_session = opened is not None and closed is not None and opened <= now < closed
    market = "day" if in_session else "opg" if opened is not None and clock < OPG_UNTIL else None
    cover_all = stop is not None and COVER_NOW in stop.splitlines()
    events: list[dict[str, Any]] = []
    # the account holds nothing but this rule's pairs
    positions = await broker.get_positions()
    shorts = {p["symbol"]: -float(p["qty"]) for p in positions if float(p["qty"]) < 0}
    short_value = sum(
        abs(float(p.get("market_value") or 0)) for p in positions if p["symbol"] in shorts
    )
    spy_held = sum(float(p["qty"]) for p in positions if p["symbol"] == "SPY")
    unknown = sorted(set(shorts) - {s["symbol"] for s in signals})
    slots, waiting, busy = len(unknown), [], set()  # busy: symbols with an exit order working
    candidates = []
    for signal in sorted(signals, key=lambda s: (-s["dollars"], s["symbol"])):
        followed = signal["cover"] + timedelta(days=FOLLOW_DAYS) >= today
        if not (followed or signal["symbol"] in shorts):
            continue
        symbol, entry = signal["symbol"], signal["entry"]
        short = await broker.get_order_by_client_id(_id(signal, "short"))
        if short is None:
            if entry == today:
                candidates.append(signal)
            elif today <= signal["cover"]:
                events.append({"event": "missed_entry", "symbol": symbol, "entry": str(entry)})
            continue
        spy = await broker.get_order_by_client_id(_id(signal, "spy"))
        if stop is not None:  # a stop cancels every entry leg not yet filled
            for order in (short, spy):
                if order and _pending([order]) and float(order.get("filled_qty") or 0) == 0:
                    await broker.cancel_order(order["id"])
                    events.append({"event": "cancelled_by_stop", "order": order["client_order_id"]})
        covers = await _attempts(broker, signal, "cover", today)
        open_qty = _filled([short]) - _filled(covers)
        if _pending([short]) or open_qty > 0:  # a part-filled short that died is still open
            slots += 1
        closing = cover_all or today >= signal["cover"]
        # the SPY leg goes once the broker took the short: on the entry day, or later once it has
        # a fill (an earlier send failed), sized from the filled shares when there are any
        took = short["status"] not in DEAD and entry == today
        if spy is None and stop is None and not closing and (took or _filled([short]) > 0):
            if market is None:
                waiting.append(f"SPY for {symbol}")
            else:
                shares = _filled([short]) or float(short["qty"])
                qty = floor(shares * signal["close"] / signal["spy_close"])
                if qty > 0:
                    await _send(
                        broker, events, _order(_id(signal, "spy"), "SPY", "buy", qty, market)
                    )
            continue
        spy_outs = await _attempts(broker, signal, "spyout", today)
        if cover_all:  # covered below from the positions; an exit order already working waits
            busy |= {symbol} if _pending(covers) else set()
            busy |= {"SPY"} if _pending(spy_outs) else set()
            continue
        if today == signal["cover"] and not cover_all and opened is not None and clock < CLS_UNTIL:
            exit_tif: str | None = "cls"
        else:
            exit_tif = market
        retry = f"-{today:%m%d}"
        # sized from the position (a split changes it), never more than the position
        if closing and open_qty > 0 and shorts.get(symbol, 0) > 0 and not _pending(covers):
            if exit_tif is None:
                waiting.append(symbol)
            else:
                name = _id(signal, "cover") + (retry if covers else "")
                await _send(broker, events, _order(name, symbol, "buy", shorts[symbol], exit_tif))
        dead_short = short["status"] in DEAD and _filled([short]) == 0
        if closing or dead_short:
            spy_left = _filled([spy] if spy else []) - _filled(spy_outs)
            tif = exit_tif if closing else market
            if spy_left > 0 and not _pending(spy_outs):
                if tif is None:
                    waiting.append(f"SPY for {symbol}")
                else:
                    name = _id(signal, "spyout") + (retry if spy_outs else "")
                    await _send(broker, events, _order(name, "SPY", "sell", spy_left, tif))
    # cover-now: every short and the whole SPY position, one order name per symbol a day
    exits = [(s, "buy", q) for s, q in sorted(shorts.items())] + [("SPY", "sell", spy_held)]
    for symbol, side, qty in exits if cover_all else ():
        if qty <= 0:
            continue
        if market is None or symbol in busy:
            waiting.append(symbol)
        else:
            name = f"lockup-{symbol}-{'cover' if side == 'buy' else 'sell'}-{today:%Y%m%d}"
            await _send(broker, events, _order(name, symbol, side, qty, market))
    if candidates and stop is not None:
        events += [
            {"event": "blocked_by_stop", "symbol": s["symbol"], "entry": str(s["entry"])}
            for s in candidates
        ]
        candidates = []
    equity = float((await broker.get_account())["equity"]) if candidates else 0.0
    for signal in candidates:
        symbol, entry = signal["symbol"], str(signal["entry"])
        if market is None:
            if closed is not None and now >= closed:
                events.append({"event": "missed_entry", "symbol": symbol, "entry": entry})
            else:
                waiting.append(symbol)
            continue
        asset = await broker.get_asset(symbol)
        if not asset.get("shortable") or not easy(asset):
            events.append(
                {
                    "event": "refused_by_flag",
                    "symbol": symbol,
                    "entry": entry,
                    "shortable": asset.get("shortable"),
                    "borrow_status": asset.get("borrow_status", asset.get("easy_to_borrow")),
                }
            )
            continue
        if slots >= SLOTS:
            events.append({"event": "no_free_slot", "symbol": symbol, "entry": entry})
            continue
        qty = floor(SLOT_FRAC * equity / signal["close"])
        if qty < 1:
            events.append({"event": "too_small", "symbol": symbol, "entry": entry})
            continue
        if short_value + qty * signal["close"] > HALF * equity:
            events.append({"event": "half_account", "symbol": symbol, "entry": entry})
            continue
        limit = alpaca_target_price(LIMIT * Decimal(str(signal["close"])))
        late = market == "day"
        short = await _send(
            broker,
            events,
            _order(_id(signal, "short"), symbol, "sell", qty, market, limit),
            late=late,
        )
        if short is None or short["status"] in DEAD:
            continue
        slots += 1
        short_value += qty * signal["close"]
        spy_qty = floor(qty * signal["close"] / signal["spy_close"])
        if spy_qty > 0:
            await _send(broker, events, _order(_id(signal, "spy"), "SPY", "buy", spy_qty, market))
    return {
        "at": now.isoformat(),
        "stop": stop,
        "slots_used": slots,
        "unknown_shorts": unknown,
        "waiting": waiting,
        "events": events,
    }


def keys(settings: Settings) -> tuple[str, str]:
    """The lock-up account's keys; refused when missing or shared with any other account."""
    key, secret = settings.alpaca_lockup_api_key, settings.alpaca_lockup_api_secret
    if not key or not secret:
        raise ValueError("ALPACA_LOCKUP_API_KEY and ALPACA_LOCKUP_API_SECRET are not set")
    others = {
        settings.alpaca_api_key,
        settings.alpaca_api_secret,
        settings.alpaca_data_api_key,
        settings.alpaca_data_api_secret,
        settings.alpaca_overlay_api_key,
        settings.alpaca_overlay_api_secret,
    }
    if key in others or secret in others:
        raise ValueError("the lock-up account's keys belong to another account")
    return key, secret


def log(report: dict[str, Any]) -> None:
    """Append the pass's events not already in the log, if any; an unreadable line is skipped."""
    text = LOG.read_text() if LOG.exists() else ""
    seen = set()
    for line in text.splitlines():
        try:
            seen |= {json.dumps(e, sort_keys=True) for e in json.loads(line)["events"]}
        except (ValueError, KeyError, TypeError):  # a line cut short by a crash
            continue
    new = [e for e in report["events"] if json.dumps(e, sort_keys=True) not in seen]
    if new:
        OUT.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as out:
            cut = text and not text.endswith("\n")  # start a fresh line after a cut one
            out.write(("\n" if cut else "") + json.dumps(report | {"events": new}) + "\n")


async def day_signals(settings: Settings, market: Any, today: date) -> list[dict[str, Any]]:
    """The signals, worked out once a New York day and kept in a file.

    They depend only on bars before ``today`` and on older filings, and each SEC quarterly index
    is about 40 MB, far too much for every pass.
    """
    day, saved = _saved()
    if day == str(today):
        return saved
    filings = await prospectuses(settings, today)
    found = await signals(filings, await listed_assets(market), market, today)
    OUT.mkdir(parents=True, exist_ok=True)
    temp = SIGNALS.with_suffix(".tmp")
    temp.write_text(json.dumps({"day": str(today), "signals": found}, default=str))
    os.replace(temp, SIGNALS)
    return found


def _saved() -> tuple[str | None, list[dict[str, Any]]]:
    """The saved signals and their day; none when the file is missing or unreadable."""
    try:
        saved = json.loads(SIGNALS.read_text())
        return saved["day"], [
            s | {"entry": date.fromisoformat(s["entry"]), "cover": date.fromisoformat(s["cover"])}
            for s in saved["signals"]
        ]
    except (OSError, ValueError, KeyError, TypeError):
        return None, []


async def run() -> dict[str, Any]:
    settings = get_settings()
    key, secret = keys(settings)
    market = market_source(settings)  # market data stays on the research keys, as the shadow's
    broker = AlpacaPaperExecutionClient(key, secret)
    now = utc_now()
    today = now.astimezone(NEW_YORK).date()
    stop = STOP.read_text() if STOP.exists() else None  # before any data: the stop never waits
    try:
        failed = None
        try:
            found = await day_signals(settings, market, today)
        except Exception as error:  # SEC or market data down: the stop and covers still run
            day, found = _saved()
            failed = {
                "event": "signals_failed",
                "day": str(today),
                "used": day,
                "text": repr(error),
            }
        report = await paper(found, broker, now, stop)
        report["events"] = ([failed] if failed else []) + report["events"]
    finally:
        await market.client.close()
        await broker.close()
    log(report)
    return report


async def status() -> dict[str, Any]:
    broker = AlpacaPaperExecutionClient(*keys(get_settings()))
    try:
        account = await broker.get_account()
        positions = await broker.get_positions()
    finally:
        await broker.close()
    return {
        "stop": STOP.read_text() if STOP.exists() else None,
        "equity": account.get("equity"),
        "positions": {p["symbol"]: p["qty"] for p in positions},
    }


def main(argv: list[str]) -> None:
    command = argv[0] if argv else "run"
    if command == "install":
        install(
            "trials.ipo_lockup_expiry_short.paper", "run", "dev.contextual.ipo-lockup-paper", 1800
        )
        return
    if command == "stop":
        if len(argv) < 2:
            sys.exit('usage: stop "<reason>"')
        OUT.mkdir(parents=True, exist_ok=True)
        with STOP.open("a") as out:  # appended: an earlier cover-now line must stay
            out.write(" ".join(argv[1:]) + "\n")
        command = "run"  # the pass cancels unfilled entry orders
    elif command == COVER_NOW:
        OUT.mkdir(parents=True, exist_ok=True)
        text = STOP.read_text() if STOP.exists() else ""
        if COVER_NOW not in text.splitlines():
            STOP.write_text(text + COVER_NOW + "\n")
        command = "run"
    if command == "run":
        print(json.dumps(asyncio.run(run()), indent=2, default=str))
    elif command == "status":
        print(json.dumps(asyncio.run(status()), indent=2))
    else:
        sys.exit(f"unknown command: {command}")


if __name__ == "__main__":
    main(sys.argv[1:])
