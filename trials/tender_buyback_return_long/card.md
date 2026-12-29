# tender_buyback_return_long

Trial card, written 2026-12-26 before any run. Ledger name `tender-buyback-return-long`, protocol `recent` (tune on 2016-01 to 2019-12, judge 2020-01 to 2025-12 read once, benchmark SPY), `max_variants=2`. A long rule. Backtest only: nothing is sent to any account by this trial. A pass may lead to a paper-order proposal for the owner to decide. 2026 is never read.

**Said plainly, here and in the verdict:**

- It uses the same event list as the failed card 18 (`tender-expiry-short`, failed 2026-12-23). The orchestrator ruled it a separate trial on 2026-12-26: the other side (long), at a later window that does not overlap (card 18 held sessions 1 to 6 after the expiry; this holds from session 11).
- The entry session was found on the 2016-19 path table of those events (a grid of entry sessions 1 to 21 by four holds) before the regulation was read. The regulation explains a window that the data had already shown.
- 2017 carries the tuning mean.
- Card 18 found the first leg (the fall after the expiry) at about half its tuning size in 2020-25.
- Card 18 already read 2020-25 for these same events: a short entered at session 1 after the expiry and held five sessions, and their average path through the close of session 11. Sessions 12 on are unread.
- The researcher puts a pass at about 15%. Nothing in this card's counts raises that, and one thing lowers it: the look's best trade was made while the mechanism was not at work (Herbalife, under "What stands against the idea").

It runs because the owner's standing instruction is to test an idea that has a mechanism, a rule fixable beforehand, data on disk and unread judging years, and to let the gate decide. Nothing below may be changed after a result is seen, and nothing may be bent to rescue it.

**The tuning years can only reject this idea, not support it.** They hold 27 signals, and the researcher has seen them at both holds.

Why the recent protocol: the only price file with delisted names starts in 2016 and the offer list covers filings of 2016-25. Older data is not on disk for either.

## Question

SEC Rule 13e-4(f)(6) bars a company and its affiliates from buying the company's own shares, other than through its tender offer, "until the expiration of at least ten business days after the date of termination" of the offer. For those days the stock has lost what is usually its largest regular buyer, and shares tendered and not taken come back to holders who meant to sell. On the eleventh business day the company may buy again. The date is set by a regulation and says nothing about the company. Does buying a liquid common stock at the open of the first session on or after the eleventh business day after the expiry date printed in its company's own tender offer document, paid for by selling SPY of equal size, and selling it at the close ten sessions later, earn more than SPY alone and more than the same purchase of random liquid common stocks of the same prior 10-session return and volatility on the same days, after trading costs, on a $15,000 account?

Fixed by the data, not by choice:

- **Only offers whose document mentions odd lots.** The list was built for another project and holds no others.
- **The expiry date is the one in the original document.** For an extended offer the bar on the company's buying ends later than the rule assumes. That is reported as an attack, not handled by the rule.
- **Whether the company bought after the bar ended is not known.** It was not checked and is not in the data.

## Rule

Everything below is the default (variant 1). A variant changes only the hold. Sessions are the dates of `common.benchmark(trial)`.

The loader, the event tests, the repair of adjustment factors, the per-name windows by `security`, the placebo pool, the extension pattern, the signal table, the trimmed comparison, the paired histories, the selection rule and the gate are card 18's (`trials/tender_expiry_short/run.py` and the modules it imports) and are reused, not rebuilt. For a long funded out of an account that holds the benchmark see `trials/first_13g_infrequent_filer/run.py` and `trials/ipo_quiet_period_runup/run.py`. What differs is named where it differs: the entry day, the day the liquidity tests are read, the direction, the slots, the placebo's match, the marks and the seed (`2026122619`). No window is grouped by `symbol`.

### The offer list

`/data/contextual/artifacts/alpha-2026-11-10/tender/offers.jsonl`, read **only** through card 18's `offers(trial)`, imported unchanged. It drops every row with no expiry date or whose day 0 (the first session after the expiry date) is after `trial.visible_end`, before anything else, and asserts it. This trial's `run.py` adds one assert: no signal has an entry day after `trial.visible_end`.

- `raw/<accession>.gz`, `amendments.json` and `amend/<accession>.gz` may be read only for rows `offers(trial)` returns.
- **Never read:** `offers.csv`, `tender.json`, `hand_check.json`, `judge.py`'s outputs, `run*.txt` in that folder (the odd-lot project's results for 2020-25).
- **Never read before the judge stage:** anything under `artifacts/quant-factory/tender_expiry_short/` except `tune.json` and `checks.md`. Card 18's `judge` is not run.
- No event after 2019-12-31 is printed, counted or summarised before the judge stage. The one figure known is the 37 signals card 18's judge reported.

### Prices

As card 18: the repaired copy (`repair_factors`) for prices and returns; `raw_close x volume` for dollars traded; share counts from raw prices. Every trade with a one-day move of 20% or more while held is listed by name in the verdict, with the result without those trades.

**SPY's two missing dividends are put back.** The SPY file lacks the dividends of 2016-03-18 and 2018-06-15. On the short cards that gap worked against the rule and was left. Here a slot sells SPY, so a slot open across a missing dividend is flattered by it: 4 of the 27 tuning slots at hold 10 and 3 at hold 5 are open across 2018-06-15 (none across 2016-03-18). After loading, SPY's open and close from each of the two dates on are multiplied by `1 / (1 - y)`, with `y` = 0.0051 for 2016-03-18 and 0.0045 for 2018-06-15. The engine and the benchmark read the same patched series. In the judged window this is one constant factor and changes nothing. The tuning report gives every gate figure with and without the patch; the gate reads the patched ones.

### The entry day

- `E` = the row's `expiry`, the date in the original document.
- A **business day** is the rule's own (17 CFR 240.13e-4(a)(3)): any day but a Saturday, a Sunday or a Federal holiday. Federal holidays here are the ones in 5 U.S.C. 6103 as observed (a Saturday holiday on the Friday before, a Sunday holiday on the Monday after): New Year's Day, the third Monday of January, the third Monday of February, the last Monday of May, 19 June from 2021, 4 July, the first Monday of September, the second Monday of October, 11 November, the fourth Thursday of November, 25 December. No Inauguration Day and no closing by executive order.
- `B` = the eleventh business day after `E` (the first business day after `E` is number one).
- Entry session `e` = the first session on or after `B`. `q` = `e - 1`. Everything the rule reads is known at the close of `q`.
- Asserts, from the count: the eleventh business day after 2019-09-27 is 2019-10-15 (Columbus Day skipped); after 2018-03-14 it is 2018-03-29 (Good Friday is a business day); after 2018-05-16 it is 2018-06-01 (Memorial Day skipped).
- **Against the look.** The look entered on the eleventh session after `E`. On the 27 tuning signals the two differ once: MSG Networks (`E` 2019-09-27) is entered on 2019-10-15, one session later than the look. The two can differ by a day around Columbus Day and Veterans Day (business holidays with a session), Good Friday (a session holiday that is a business day) and, in 2021, 19 June.

### Signal

Reference session `r` = the last session on or before `E`, as on card 18. A row of `offers(trial)` is a **signal** when it passes these tests, in this order:

1. to 5. Card 18's tests 1 to 5, unchanged: a cash price and a ticker were read; `foreign` is false; a bar under the ticker on `r` (the security is the one that bar carries); the security is of `kind == "common"` (only `kind` and `name` are read from `common.securities()`); the check of the parse (the security's last `raw_close` before the filing day is between 0.5 x `low` and 1.5 x `high`). This is the rule that handles the known parse fault (Herbalife, May 2018, a range from before a split).
6. Session `e` exists in the visible data.
7. The security has a bar on `q` with `raw_close` of **$5** or more.
8. At least 61 bars through `q`, and the median of `raw_close x volume` over the last 60 bars through `q` of **$10,000,000** or more.

Card 18 read tests 7 and 8 on `r`; this card reads them on `q`, the session before its own entry. Card 18's short-sale price test is not a test here. Two rows matched to the same security with the same entry session are one signal; the row filed first is kept. A signal belongs to the window that holds its entry session, so an offer that expires in December 2019 and is entered in January 2020 is a judged signal (there is one such row among those that pass tests 1 to 5; nothing else about it was read).

Measures for the placebo, all through `q` on the repaired copy: `p10` = adjusted close on `q` over the adjusted close 10 sessions earlier, less 1 (a bar on both); `v60` = the standard deviation of the last 60 daily returns.

**Groups, reported apart at every stage, the rule unchanged:** Dutch auction or fixed price; extended, not extended or unknown (card 18's `extension`, unchanged); the stock fell or rose against SPY from the close of `r` to the close of `q`; entry session the same as the eleventh session after `E` or not.

### Entry

- On session `e`: a buy limit at **1.03 x the close of `q`** for `floor(0.20 x account equity at the close of q / raw_close of q)` whole shares, good for that session only. Zero shares: skipped and counted.
- Fill from `quant_research.backtesting.limit_fills.buy_limit_fill` with its defaults. A fill at the open pays the open plus the trade's fill distance `u`, never more than the limit. A fill at the limit pays the limit. Unfilled (the stock opened more than 3% up and did not come back, or had no bar): cancelled, skipped and counted. No second day.
- **Five slots of 20%.** A slot is taken when the order is placed and freed if nothing fills; it is free again on the session after its sale. With no free slot the signal is skipped and counted; no waiting list.
- Earliest entry session first. Signals with the same entry session are ranked by a draw: each signal, in the order (entry session, symbol), gets one `random.Random(2026122619).random()`; the lowest goes first.
- **One position a company at a time.** A later offer by a company already held is skipped and counted.

### The SPY legs

The account holds SPY. At each entry SPY is sold at SPY's open on `e` for the cost of the stock; at each sale the proceeds buy SPY at SPY's close on the exit session. So a slot earns the stock's return less SPY's over the same sessions and pays four sides. Dividends are in the adjusted prices on both legs. Base shares, the pooled leg, cash and rounding are the engine's (card 18's pair book with the sign turned): the whole account buys SPY at the first session's close; the SPY given up is reset to the open positions' entry cost at each entry and each sale, in whole shares for the book as a whole. The account never borrows and never holds less than zero SPY: five full slots put it wholly in stocks.

### Exit

- Hold **10 sessions**: sell at the close of session `x` = the 10th session after `e` (the engine's `e + hold`), with an order for the closing auction and no limit. The position is open over eleven closes. The look's hold of 10 sold one session earlier, at the close of `e + 9`.
- No stop and no target. The largest single-slot loss is reported.
- No bar on `x`: sold at the next bar's close.
- A position still open on the window's last session is closed there at the close. As in the engine it has no net slot return and is counted apart.

### Bars end while held

If the security has no bar for 5 consecutive sessions while held, the position is closed at its last close, cash moving on the fifth session; the same rule for placebos. The verdict names each such trade with its last close and gives the result with that sale at the last close less 30%, for the rule and the placebos. None is expected: these are seasoned companies held for two weeks, and a company bought out in that time is paid about its last price.

## Tuning variants

Two, both listed now.

1. Hold 10 sessions (default).
2. Hold 5 sessions.

Where the default comes from. No study measures these sessions (Sources), so there is no literature default. Ten is the regulation's own length and the best of the researcher's look. Five is the challenger because it carries less noise and the look showed most of the gain by then.

Choice on 2016-19, fixed now (`choose` of `trials/private_placement_notice_short/run.py`). For each variant run the base account and its 200 placebo accounts. A variant is eligible with at least **13 trades** in the account (half the 27 counted) and a mean net slot return above zero across all filled signals. The default is chosen unless the challenger is eligible and beats it on all three of: placebo share by at least 10 points, account excess over SPY, and mean matched excess across all filled signals. If the default is not eligible and the challenger is, the challenger is chosen; if neither is eligible the trial ends in tuning. Both variants are logged with `Trial.tune`.

Known before the run. The researcher has seen both holds on these events (`artifacts/quant-factory/cycle-13/lens-o/o_tender_rebound.txt`, `o_tender_floors.txt`), with no slots, no whole shares, a flat 0.5% above the open, 10 bps on four legs, and the unpatched SPY:

| Look, 27 events | Before costs | Net mean | Net median | Up | Without the best two | Net by year, 2016 to 2019 |
|---|---|---|---|---|---|---|
| Hold 10 (sold at `e + 9`) | +2.78% (t 3.1) | +1.87% | +0.90% | 70% | +1.09% | +0.9, +5.8, +0.3, +1.7 |
| Hold 5 (sold at `e + 4`) | +2.19% (t 3.3) | +1.28% | +0.69% | 78% | +0.65% | +0.4, +4.5, +0.8, +0.4 |

Also from the look, hold 10: +2.19% against the 20 stocks nearest in prior 10-session return (t 2.4); the same stocks entered at eight other dates, -0.2% to -3.8% before costs; 2016-17 +3.24% net on 10 events, 2018-19 +1.06% on 17. So the choice between the holds is not blind. Differences from the look: business days, not sessions (one event moves a session); the sale one session later; a limit at 1.03 x the last close, so a stock that opens more than 3% up and stays there is not bought; a drawn fill distance; whole shares and slots; the SPY dividend put back. **This card's rule reproduces all 27 of the look's events and adds none.** The look's files may be read for comparison in the tune stage only.

## Checks before tuning

The dev agent does these first and writes them to `OUT/tender_buyback_return_long/checks.md`. None reads a return of the rule.

1. **Counts.** Reproduce the Event counts below: the funnel, the 27 signals by entry year, 27 orders at each hold. A difference of more than 2 signals means the rule was built differently: stop and report. No mark moves with the recount.
2. **The calendar.** The three asserts above; the Federal holidays of 2016 to 2019 printed; each signal's `E`, `B`, entry session and eleventh session after `E`.
3. **The documents.** Card 18's `checks.md` holds its 28 tuning rows checked against their documents by hand. Confirm that this card's 27 accessions are those 28 less GameStop. Not repeated.
4. **Extended offers.** Expected 2 of 27, both Herbalife, with the dates under Event counts.
5. **Engine self-checks (asserts in the script).** A slot whose stock and SPY are both flat loses exactly its costs. A slot whose stock rises 10% with SPY flat gains 10% less its costs, to rounding. A slot whose stock is flat while SPY rises 10% loses 10% and its costs. The SPY holding is never below zero.
6. **All fills by eye** against `buy_limit_fill`, with their bar, limit and `u`, and the orders that did not fill, by name.
7. **The data cut.** The newest date read from the bars, from SPY and from `offers(trial)`; each on or before `trial.visible_end`. No signal's entry after it. No window grouped by `symbol`.
8. **SPY.** The patched series' return over 2018 and over 2019, printed (about -4.6% and +31.2% are the published figures with dividends; the unpatched 2018 figure is about half a point lower).

## Register

`Trial.register("tender-buyback-return-long", common.LEDGER, question=<the Question's last sentence, ending "Backtest only; nothing is sent to any account.">, benchmark="SPY", pass_mark=<the string under Pass mark>, protocol="recent", max_variants=2)`.

## Tuning gate

The trial is judged only if the chosen variant on 2016-19, after costs, has account excess over SPY bought and held over the same days above zero, beats at least 70% of its 200 placebo accounts, and has a mean net slot return across all filled signals above zero. Otherwise it ends in tuning: nothing is frozen, the judging window is not read, and the status doc records "ended in tuning". The excess is measured over 2016-01-04 to 2019-12-31; the first entry is in May 2016.

Meeting the gate is not evidence for the idea. It only means the idea was not rejected on 27 trades it was found on.

## Pass mark

Fixed now, on 2020-01 to 2025-12, read once, for the frozen variant, everything net of costs.

- `excess` = the account's annual return less SPY's bought and held over the same days, in points a year.
- `placebo_share` = the share of the 200 placebo accounts whose excess is below the rule's.
- **Net slot return** of a filled signal, slots ignored, no share rounding: the stock's return from the price paid to its close on `x`, less SPY's return from its open on `e` to its close on `x`, less 0.4% (10 bps on each of four sides).
- The marks:
  1. **Ahead of SPY:** `excess` above zero. Card 18's verdict turned on how the benchmark's idle dollars under one SPY share were read; here the excess must be above zero on both readings (the engine's benchmark, and SPY's price alone). If they disagree in sign the mark is not met.
  2. **Ahead of the placebo accounts:** `placebo_share` of 90% or more is a pass; 70% to 90% is a shadow candidate.
  3. **Size:** the mean net slot return across all filled signals is at least **+1%**.
  4. **Against matched placebo longs:** that mean is above the mean net slot return of the stocks drawn for those signals in the 200 placebo sets (mean matched excess above zero); **and**, with the best three trades removed from the rule's filled signals and from each placebo set's, the rule's mean is above the median of the 200 placebo sets' means.
  5. **Trades:** at least **18** in the account.
- Pass: all five, with a placebo share of 90% or more. Shadow candidate: the same with a placebo share of 70% to 90%; it sends no orders and may run as a forward no-orders shadow. Anything else fails. A fail on a count alone is a fail.

**The size mark is 1%, and it is the floor.** 1% is the level recorded in the research brief of 2026-12-22 (`artifacts/quant-factory/cycle-11/brief.md`, "Lessons already paid for") below which an effect is not worth a card, and the mark card 18 used. The tuning look shows +1.9% (+1.1% without the best two). The mark is set here before the judged block is read and is not to be changed. The verdict repeats this paragraph.

**The trade mark is 18:** half of the 37 signals card 18's judge found in 2020-25 for these same events. That count is already known and is the only thing known about these events after 2019 besides card 18's verdict. On the tuning years 27 of card 18's 28 signals are signals here.

Register with `pass_mark="2020-25 net of costs: account (SPY, with up to five 20% slots bought out of it) excess over SPY > 0 on both benchmark readings; beats 90% of 200 placebo accounts of same-day longs in liquid common stocks with no tender offer of their own, matched on prior 10-session return and 60-session volatility fifths = pass, 70% = shadow candidate; needs 18+ trades, mean all-signal net slot return (the stock less SPY) >= 1% an event and above its matched placebo longs, and above the placebo median with the best three trades removed from both"`.

### Judging procedure

One command, `judge`, in this order:

1. Refuse unless the tuning gate is met. Freeze the chosen variant.
2. Build the 2020-25 signals, write `OUT/tender_buyback_return_long/events_2020_25.csv` and print it: entry session, ticker, the row's name and the price file's name, filing day, `E`, `B`, `low`, `high`, the close before the filing day, the close on `q`, the 60-session dollar volume, type, the extended group. Then every priced row with a ticker that tests 2, 5, 7 or 8 dropped, with the test; then signals by entry year. **No return is computed before this file is written.** The rule is not changed by what the list shows.
3. Run once and call `record`.

The verifier then draws 12 of the account's trades with `random.Random(2026122619).sample` and checks each against the document and the raw bars, and reads the amendment trail of every judged signal by hand (card 18's verifier found that the pattern missed one extended offer in the judged years, SLM). Once this trial's record is in the ledger, and not before, the verifier may also compare this trial's 2020-25 signals with card 18's `events_2020_25.csv` and name the differences; that is the one use of card 18's judged files. None of this enters a mark.

## Benchmark and idle cash

- Benchmark: SPY bought at the first session's close of the window and held, from `common.benchmark(trial)` with the two dividends put back, dividends in the prices.
- There is no idle cash. Everything not in a filled slot is in SPY, an unfilled slot included. With no signal the account is the benchmark, so the account's excess over SPY is the sum of its slots' results. That is like for like.
- By the count about 6% of the slots are in use on an average day (27 trades of eleven sessions in about 1,000, five slots). The account's excess is the slots' result scaled down: 27 trades at +1.9% on a 20% slot over four years is about 2.5 points a year. The slot figures are the main reading.
- Reported beside the account figure, at each hold tried and for the frozen variant:
  - the net slot return for the account's trades and for all filled signals: count, mean, median, share above zero, the mean without the best three, a t-statistic with trades grouped by entry month, the mean before costs (the trade-level excess over SPY across each holding period), and the mean matched excess;
  - **by entry year**, the same table, with signals, trades and skipped signals, and the mean of the yearly means;
  - **by group** (under Signal), the same table. None enters a mark;
  - the path: the stock less SPY from the close of `r` to the close of `q` (the fall the rule waits out), from the close of `q` to the open of `e` (the gap the rule does not get), and from the open of `e` to each close through `e + 15`;
  - the orders that did not fill, by name, and what they would have earned bought at the open. It enters no mark;
  - the worst single slot, the average of the worst three, the worst drop of the account and of SPY, the lowest SPY holding and the lowest and highest cash balance as a share of equity;
  - the trades that ended because bars ended; the one-day moves of 20% or more; the signals skipped by each rule (zero shares, unfilled limit, no slot, already held);
  - in tuning, every gate figure with the SPY dividend patch off, and how many slots were open across each missing dividend.

## Placebo

200 accounts (seeds 1000 to 1199), in tuning and in judging.

- For each signal of the rule, a random security on the same session `q` that:
  - is in card 18's pool on `q`, unchanged: common, a bar, `raw_close` of $5 or more, at least 61 bars, $10 million a day, and **not in a tender offer of its own** (no row of `offers(trial)` matched to it from its filing day to 60 sessions after its day 0). The pool also leaves out a stock whose low on `q` was 10% or more under its previous close, a few names a day, kept so that card 18's `load` is used as it stands;
  - has a bar 10 sessions before `q`, and is not a signal of the rule;
  - sits in the **same fifth of `p10` and the same fifth of `v60`** as the event stock. Fifths are cut each session over this pool, the two sorts made separately (25 cells). A cell with fewer than 5 candidates falls back to the `p10` fifth alone; such draws are counted;
  - is not held in that placebo account.
- Then the same engine: the same limit (1.03 x its own close on `q`), the fill distance `u` of the trade it shadows, the same entry open and exit close, slots (in the rule's signal order), bars-end rule, costs and SPY legs. The placebo takes its stock whether or not the rule's order filled.
- The same draws, traded with slots ignored, are the 200 placebo sets of mark 4, and give each trade its matched excess.
- Why this match: a stock that fell for ten sessions may bounce for no special reason. 11 of the 27 tuning signals sit in the lowest fifth of prior 10-session return and 17 in the lowest two. A placebo of average stocks would credit the rule with whatever recent fallers did next.
- What it leaves open: **sector**, **size**, and companies in a tender offer that is not on the list. No sector data is on disk.

## Paired histories

40 for the frozen variant on the judging window (and for the chosen variant in tuning), seeds 0 to 39. Each history draws: the fill distance `u` of every trade, uniform on 0.3% to 0.7%; a random 10% of signals missed; and the draws that rank same-session signals. Each rule history is paired with one placebo history on the same seed. Report the median and worst excess over SPY, the share of histories ahead of SPY and the share ahead of their paired placebo. These do not enter the ledger record; the base run and its 200 placebos do.

## Fills and costs

- Orders are limit orders at entry (1.03 x the last close, day order) and closing-auction orders at the sale.
- Fill distance: one `u` per trade, uniform on 0.3% to 0.7% (the paper account's measured range), drawn in signal order by a second `random.Random(2026122619)` in the base run, separate from the ranking draws. The purchase pays the open plus `u`. The sale receives the close: 10 bps stands for the half-spread of an order sent for the close. A placebo trade uses the `u` of the trade it shadows.
- 10 bps a side on both legs: four sides a slot. SPY trades at its open or close with no fill distance.
- A round trip costs about 0.9% of the slot (0.4% + 0.5%).
- `buy_limit_fill` caps a fill at 5% of the day's volume; a $3,000 slot is 0.03% of a day at the $10 million floor, so the cap never binds.
- Not modelled: a halt; an auction with no trade; whether the open prints before a market-on-open order could be in; the settlement gap between the SPY sale and the stock purchase.
- `AGENTS.md` asks a replay to model the account as it trades (kill rule, cash limit, pre-report entry block). Not modelled: this trial sends no order, and a paper proposal after a pass would say how those rules apply. The verdict counts the trades whose hold spans the company's next earnings report if the dates are on disk, and says so if they are not.

### Attacks, reported in the audit and the verdict (none is a mark)

Costs at 25 bps a side on every leg. Fills 1% above the open. The sale at the close less `u`. Entry one session earlier and one later; entry on the eleventh session after `E` (the look's count); entry at the entry-day close. The best three trades removed from the rule and from each placebo. The best year removed. 2020-21 alone and 2022-25 alone. **Extended offers removed** (by the pattern, and again by the verifier's reading), and offers of unknown extension removed; extended offers entered on the eleventh business day after their real end, as a report. Dutch auctions alone. The placebo matched as on card 18 (60-session return and volatility). The rule's stocks entered at eight other dates (120, 90 and 60 sessions earlier; 30, 45, 60, 90 and 120 later). A different placebo seed. The slot limit lifted. SPY legs in fractions of a share. The account at $15,100. Without any one trade. Twelve trades checked by hand.

## Account size

$15,000, whole shares. A slot is about $3,000. A share dearer than the slot cannot be bought and is counted (none in the tuning years: White Mountains, at about $870, takes 3 shares). The SPY leg is rounded for the book as a whole. The result says nothing about a larger account.

## Event counts on 2016-19 (no returns)

Counted on a throwaway `recent` trial in a temp ledger, data to 2019-12-31, by `artifacts/quant-factory/cycle-13/c13_tender_buyback_counts.py` (output: `c13_tender_buyback_counts.txt` beside it). No price after the close of `q` is read; the slot count uses the session calendar only and assumes every order fills.

- Rows with an expiry date and day 0 to 2019-12-31: 164. No cash price read 61; no ticker read 22; priced in another currency 2; no bar under the ticker on `r` 10; a fund 1; check of the parse 0. Entry session after 2019-12-31: 1 (a judged signal if it passes tests 7 and 8).
- Of the 67 left: under $5 on `q` 13; under 61 bars 4; under $10 million a day 23.
- **27 signals** (4, 5, 9, 9 by entry year) on 21 companies; entry from 2016-05-10 to 2019-10-15. 24 Dutch auctions, 3 fixed price. They are card 18's 28 less GameStop (`E` 2019-07-10), which is under $5 on `q`. No signal is new.
- **Orders: 27 at each hold.** No slot is refused: at most 4 positions are open at once at hold 10 and 3 at hold 5 (June 2018). No company is already held when its next offer's entry comes. No sale falls after 2019-12-31. No zero-share order.
- **Entry session against the eleventh session after `E`:** the same in 26 of 27; MSG Networks is one session later. In all 27 `E` is itself a session and so is `B`.
- **Extended: 2 of 27**, both Herbalife, by card 18's pattern.
  - `E` 2017-09-19, extended to 2017-10-05. Entry 2017-10-04, **the day before the offer ended**. The company could buy from 2017-10-23; the ten-session hold ends 2017-10-18. The whole trade is inside the offer and its bar.
  - `E` 2018-05-16, extended to 2018-05-24. Entry 2018-06-01; the company could buy from 2018-06-11, six sessions into the hold.
- **Open across SPY's missing dividend of 2018-06-15:** 4 slots at hold 10 (Herbalife, CIT, Whirlpool, AbbVie), 3 at hold 5. None across 2016-03-18.
- Placebo pool on `q`: median 1,718 securities, smallest 1,602; candidates in the signal's cell: median 70, smallest 36; no fallback.
- Signals by fifth of prior 10-session return (1 lowest): 11, 6, 4, 1, 5. By fifth of volatility: 4, 4, 9, 8, 2.
- Near the floors: six signals have $10 to $14 million a day on `q` (Cosan three times, Greenhill twice, MSG Networks).
- Not counted: any row with day 0 after 2019.

## What the data cannot show

- **Whether the company bought.** The mechanism needs the company to come back as a buyer on the eleventh business day. Monthly repurchase tables are in 10-Q and 10-K filings; they are not on disk and were not checked. A company that has just spent its buyback money in a tender offer may have no reason to buy more for months.
- **Offers not on the list.** Only original SC TO-I filings whose text mentions odd lots. The researcher's population check found that issuer tender filings by liquid companies outside the list in 2016-19 are mostly exchange offers, note and preferred tenders and option exchanges, with perhaps one cash offer for common stock a year. The placebo pool can hold such companies.
- **Offers the parser could not read.** 83 of the 164 rows to 2019 have no cash price or no ticker read.
- **Extended and withdrawn offers.** The rule counts from the original date. An extended offer is entered inside its bar, or inside the offer itself; a withdrawn one is entered as if it had ended. The extension group is read by a pattern that is known to have missed one judged offer.
- **The calendar's edges.** An offer that expires at midnight at the end of `E`, or one minute after 11:59 p.m., is taken to end on `E`. Days closed by executive order (2018-12-05, some 24 Decembers) are counted as business days. Either can move the true first day by one.
- **Affiliates.** The rule also bars affiliates; insiders' purchases are not read.
- **The open.** Whether a buy would fill at the entry-day open, and how far from the print, is not in daily bars.
- **Sector and size matching**, as said under Placebo.
- **Securities of kind `unknown`**: left out, some of them common stocks.
- **The tuning years.** 27 signals in a market that rose in three of four years; 5 of them entered between late August and mid-October 2019.
- **The judged years are uneven.** Offers with a cash price and a ticker on the list fall from 18 to 25 a year in 2020-22 to 7 or 8 in 2024-25 (a 1% tax on buybacks began in 2023). The result will mostly be a result about 2020-22, which holds the crash of March 2020.
- **Scale** beyond $15,000, and anything after 2025.
- **Cleanliness.** Card 18 read 2020-25 for these same events: a short held from session 1 for five sessions, an attack entered one session later, and a reported path of the stock through the close of session 11, which is this card's entry day. Nothing later than that was read by any trial, and the research agent did not open card 18's judged files. The odd-lot project of 2026-11-11 read these stocks from the filing to the expiry-day close. The 2020-25 prices of this file were read by many earlier trials in other families. The ledger holds 32 trials; this is the thirty-third, so about three lucky passes are expected among them.

## What stands against the idea (to be stated in the verdict)

- It is the same event list as a card that failed three days ago, and the window was found by reading that card's population on the tuning years.
- 2017 carries the mean: +5.8% net on 5 events, against +0.9%, +0.3% and +1.7% in the other years. 2018-19 nets +1.06% on 17 events. The median is +0.9%. Without the best two it is +1.09%.
- **The best trade was not the mechanism.** The look's best event (Herbalife, September 2017, +14%) was bought the day before its extended offer ended, and sold before the company was free to buy. Its second best is Greenhill, October 2017. The second Herbalife trade was also entered inside its bar.
- The look's SPY leg lacked a dividend across 4 of its 27 trades, which flattered its mean by about 0.07 points.
- Card 18 showed the first leg at about half size in 2020-25. If the rebound shrank in step it is near +0.5% net, and the 1% mark fails.
- The published record does not show a rebound. Peyer and Vermaelen get "almost identical" results selling leftover shares 2 or 12 days after the expiry (offers of 1987-2001). The SEC chose ten business days as long enough for the offer's effect on the market to subside, not as a period of depressed prices. The nearest thing studied, quarterly blackout windows, shows repurchase volume jumping when companies may buy again; the one test of prices there, by a practitioner, found no rally with it.
- No study of these sessions was found.
- With 18 to 35 judged trades the placebo mark is decided largely by noise.
- About seven trades a year is worth about $400 a year on $15,000 at the tuning figures and about $100 at half of them.
- A strong tuning look on 20 to 40 trades has reversed on five earlier cards.

## Related earlier trials and how this differs

- `tender-expiry-short` (card 18, 2026-12-23, failed: +0.08 pts/yr over SPY, ahead of 89.5% of placebos, 34 trades from 37 signals, mean net slot +0.20% against a 1% mark, matched excess +1.14%). The same events, the short side, sessions 1 to 6. Its fail closes the short after an issuer tender offer ends, with other holds, entries and price tests. This card is the long, from session 11. Its loader, tests, placebo pool and reports are reused.
- Odd-lot tender offers (2026-11-11, failed on three of five parts): bought before the expiry and tendered. It never held a share after the expiry. This card uses its list of documents and none of its results.
- Cycles 3 and 5 closed buying on the announcement of an issuer tender, on 2016-19 looks.
- `first-13g-infrequent-filer` and `ipo-quiet-period-runup`: the long engines funded out of a benchmark holding.
- `reverse-split-short` (passed, fragile), `ipo-lockup-expiry-short`, `private-placement-notice-short`, `acquirer-s4-registration-short`, `dividend-cut-short`: the short engine this card's pieces come from.
- `insider-cluster-thin` (failed; looked fine in tuning through slot luck): hence the all-signal condition in the tuning gate.
- A fail here closes the long after the bar on a company's buying ends. It is not to be registered again with another entry session or hold, the amended expiry date in place of the original, the extended offers removed, a split by offer type or size, or other price and liquidity floors.

## Sources

Read on 2026-12-26 unless noted. The rule text was read; the papers as abstracts and search summaries, so their figures are as summarised.

- SEC Rule 13e-4, 17 CFR 240.13e-4: (a)(3) business day; (a)(5) "termination means the date after which securities may not be tendered"; (f)(6) the ten-business-day bar on the issuer and its affiliates. https://www.law.cornell.edu/cfr/text/17/240.13e-4
- A letter to the SEC staff (CapitalSource, 2012) that quotes the releases behind (f)(6): the adopting release (Exchange Act Release 16112, 1979) calls it an anti-manipulation "cooling-off period"; the proposing release (14234, 1977) says ten business days are enough for the offer's impact on the market to subside. https://www.sec.gov/Archives/edgar/data/0001241199/000117184312002528/filename1.htm
- Peyer and Vermaelen, "The Nature and Persistence of Buyback Anomalies", Review of Financial Studies 22(4), 2009: leftover shares sold 2 or 12 days after the expiry give "almost identical" results; 25 of 141 fixed-price offers were extended once (read for card 18 on 2026-12-23). https://ideas.repec.org/a/oup/rfinst/v22y2009i4p1693-1745.html
- Davidson, Chhachhi and Glascock, "A Test for Price Pressure Effects in Tender Offer Stock Repurchases", Financial Review 31(1), 1996: the fall back after a repurchase tender is read as price pressure, a temporary shift in demand, with volume up at the announcement and the expiry and short selling up between them. The abstract gives no figure for later days. https://ideas.repec.org/a/bla/finrev/v31y1996i1p25-49.html
- Peterson and Peterson, "Dutch Auction versus Fixed-Price Self-Tender Offers", Journal of Financial Research 16(1), 1993: returns on the day after the expiry; nothing on later days. https://econpapers.repec.org/RePEc:bla:jfnres:v:16:y:1993:i:1:p:39-48
- Dittmann, Li, Obernberger and Zheng, "The Corporate Calendar and the Timing of Share Repurchases and Equity-Based Compensation" (ECGI working paper 909/2023; sample 2006-19): repurchases are timed by blackout windows, and volume is about 42% higher in the second month of a fiscal quarter, after the earnings report, when the window opens. No price effect is measured. https://www.ecgi.global/sites/default/files/working_papers/documents/thecorporatecalendarandthetimingofsharerepurchasesandequitybasedcompensation.pdf
- Alpha Architect, "Buyback blackout periods do not negatively impact market performance", January 2019 (a practitioner test, as summarised by search; the page could not be opened): no significant return difference in or after blackout periods for the S&P 500 companies with the largest buybacks. https://alphaarchitect.com/buyback-blackout-periods-do-not-negatively-impact-market-performance/
- Busch and Obernberger, "Actual Share Repurchases, Price Efficiency, and the Information Content of Stock Prices", Review of Financial Studies 30(1), 2017: companies' actual purchases support prices, mostly in falling markets. This is the published ground for calling the company a buyer whose absence matters. https://econpapers.repec.org/RePEc:oup:rfinst:v:30:y:2017:i:1:p:324-362.
- The research file and its looks: `artifacts/quant-factory/cycle-13/lens-o-long-side.md` (section 2), `cycle-13/lens-o/o_tender_rebound.py`, `o_tender_floors.py`, `o_tender_population.py` and their `.txt`; this card's counts: `cycle-13/c13_tender_buyback_counts.py`.

What the sources imply for this card. The regulation gives the date. Nothing published gives the return: no study measures the sessions around the end of the bar, the one finding that reaches day 12 shows no recovery by then, and the nearest analogue (blackout windows) shows buying resume without a price effect. The ten-session hold and the 1% this card asks for rest on the researcher's look at 27 events, whose best trade does not fit the mechanism. The honest prior is a fail.
