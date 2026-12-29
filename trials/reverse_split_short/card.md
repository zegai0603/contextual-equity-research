# reverse_split_short

Trial card, written 2026-12-23 before any run. Ledger name `reverse-split-short`, protocol `recent` (tune on 2016-01 to 2019-12, judge 2020-01 to 2025-12 read once, benchmark SPY), `max_variants=3`. A short-side trial: backtest only, under the bullet "Short-side trials" of `AGENTS.md`. No short order goes to any account from this trial; a pass leads only to a no-orders shadow that records the broker's easy-to-borrow flag at each signal (the lock-up shadow already saves every stock's flag each day). 2026 is never read.

The researcher who found the idea put the odds of a pass at about one in three. After the counts and the reading below, the research agent puts them at about one in six: the short-sale price test removes four of the look's 20 events, among them its two best, and the main study finds the fall only in stocks under $5 after the split, which this rule excludes. It runs because it meets the bar and the gate decides. Nothing below may be changed after a result is seen.

**The tuning years can only reject this idea, not support it.** They hold 16 trades, 8 of them in 2017. A strong tuning result on 20 to 40 trades has failed to carry over five times.

Why the recent protocol: the only price file with delisted names starts in 2016, and these are the stocks that delist.

## Question

A company consolidates its shares after its price has fallen: to stay listed, to get back over the $5 floor that many funds and margin rules use, or to make room to issue more shares. Does selling a liquid common stock short at the open of the session after the ex-date of its reverse split, paired with an equal purchase of SPY, and covering 60 sessions later, earn more than SPY alone and more than the same short in random liquid common stocks of the same recent return and volatility over the same days, after trading costs and a borrow fee, on a $15,000 account?

Three things about this question are fixed by the short rules and the data, not by choice:

- **Only stocks at $5 or more after the split, with $10 million a day traded.** The published fall is strongest in low-priced stocks. No study isolates this group.
- **Entry is after the ex-date.** The announcement and the ex-date reaction have passed.
- **No short on a day the price test is in force.** A stock that fell 10% on the ex-date cannot be sold short at the next open. Reverse splits often fall hard on the ex-date, so this removes a fifth of the tuning events.

## Rule

Everything below is the default (variant 1). A variant changes only the hold. Sessions are the dates of `common.benchmark(trial)`.

The engine is that of `trials/dividend_cut_short/run.py` (which builds on `trials/acquirer_s4_registration_short/run.py` and `trials/private_placement_notice_short/run.py`): its limit sale, SPY pair, slots, half-account limit, bars-end rule, placebo accounts, paired histories, borrow-fee table, repair of wrong adjustment factors and per-name windows by the bars' `security` id are reused, not rebuilt. What differs is named where it differs: the event (the splits file), the return measure of the placebo match (120 bars, held in the engine's return field), the placebo pool, distribution days, the fee table, the marks and the seed (`20261223`). A trade follows its security: bars of a later company under the same ticker are not its bars.

### The splits file

`/data/strategy-factory/data/alpaca-corporate-actions-2015-2025/splits.parquet` (columns `symbol`, `ex_date`, `old_rate`, `new_rate`, `factor` = old shares per new share). It has no gated loader, so `run.py` has **one** function, `splits(trial)`, that reads it: it filters `ex_date <= trial.visible_end.isoformat()` before anything else, asserts that no later row is left, and drops repeated (`symbol`, `ex_date`) rows. Every read in every stage goes through it. No row after 2019-12-31 is printed, counted or summarised before the judge stage.

### Prices

1. Two copies of the bars: the file's own, and the repaired (`repair_factors` from `trials/insider_cluster_thin/run.py`). Prices and returns use the repaired copy.
2. **Volume and price need no rescaling.** The price file's manifest says `raw_close` and `volume` are as traded. So `raw_close x volume` is the dollars traded that day on either side of a split.
3. **Distribution days.** The splits file records spin-offs and other distributions as splits. A row of `factor` 2 or more, matched to a security, whose unadjusted close on the ex-date is below 0.6 x the previous unadjusted close x the factor, is a distribution day. The repaired file shows it as a one-day fall, which is a false gain for a short. On such a day the security's adjusted close-to-close change is set to zero, by rescaling its earlier adjusted open, high, low and close. This is done once, for every security, before any measure is built, so rule and placebo are treated alike. In the tuning years it touches two trades: Alcoa on 2016-11-01 (the Arconic separation, 17 sessions after entry) and DDR on 2018-07-02 (the Retail Value spin-off, 28 sessions after entry). It also removes a real fall when a company's second reverse split comes with a collapse; that is cautious for the rule.
4. A spin-off with no row in the splits file still shows as a fall. Every trade with a one-day fall of 20% or more while short is listed by name in the verdict.
5. Share counts come from raw prices, returns from repaired adjusted prices.

### Signal

Reference session `r` = the ex-date. Entry session `n` = the first session after `r`. Everything is known at the close of `r`. A row of the splits file is a **signal** when it passes these tests, in this order (the order only matters for the printed funnel):

1. `factor` of 2 or more.
2. A bar under that `symbol` on `r`. The security is the one that bar carries.
3. The security is of `kind == "common"` (`common.securities()`; only `kind` and `name` are read, never `first`, `last` or `bars`).
4. The security has an earlier bar.
5. **Ratio test:** `raw_close` on `r` is between 0.6 and 1.5 times the previous bar's `raw_close` times the factor. This drops spin-offs and misdated rows (43 rows in the tuning years: Armstrong, WestRock, Hertz, TEGNA, FNF, Novartis and others).
6. `raw_close` on `r` of **$5** or more.
7. At least 61 bars through `r`, and the median of `raw_close x volume` over the last 60 bars through `r` of **$10,000,000** or more. The 60 bars before `r` give the same answer for every tuning event.
8. A next session `n` exists in the window.
9. **Price test:** the adjusted low of `r` is not 10% or more below the previous adjusted close (the SEC's short-sale price test would be in force on `n`). Dropped and counted. In the tuning years this drops four: California Resources 2016-06-01, DryShips 2017-01-23 and 2017-05-11, Two Harbors 2017-11-02 (a distribution on the ex-date).

No seasoning test: the attack fee is the 25% a year that `AGENTS.md` sets for recent listings, so one fee covers every stock.

A signal belongs to the window that holds its ex-date.

Measures for the placebo, all through `r` on the repaired copy: `p120` = adjusted close on `r` over the adjusted close 120 bars earlier, less 1; `v60` = the standard deviation of the last 60 daily returns; `dv60` = the median in test 7.

**Two groups, reported apart at every stage, the rule unchanged:** "from under $5" (the unadjusted close of the bar before `r` was under $5) and "from $5 up". The second holds large companies that tidied their share count, some alongside a spin-off (Hilton, Xerox, Alcoa, ArcelorMittal). Name words also mark property trusts (REIT, REALTY, PROPERTY, PROPERTIES, RESIDENTIAL, MORTGAGE, TRUST) and shipping companies (SHIP, SHIPPING, TANKER, MARITIME, BULK, NAVIGATION) for one report line. The words miss some (DDR Corp. is a property trust).

### Entry

- On session `n`: a sell-short limit at **0.97 x the close of `r`** for `floor(0.05 x account equity at the close of r / raw_close of r)` whole shares, good for that session only. Zero shares (a stock above the slot): skipped and counted.
- Fill from `quant_research.backtesting.limit_fills.sell_limit_fill` with its defaults. A fill at the open receives the open less the trade's fill distance `u`, never less than the limit; a fill at the limit receives the limit. Unfilled: cancelled, skipped and counted.
- **10 slots of 5%.** A slot is taken when the order is placed and freed if nothing fills; a slot is free again on the session after its cover. With no free slot the signal is skipped and counted; no waiting list. No new short when the open shorts' value at the close of `r` plus the new slot would exceed half the account's equity.
- Earliest entry session first. Signals with the same entry session are ranked by a draw: each signal, in the order (entry session, symbol), gets one `random.Random(20261223).random()`; the lowest goes first.
- **One short a company at a time.** A later reverse split by a company already short is skipped and counted.

### The SPY pair

The account holds SPY. Each short is paired with a purchase of SPY of equal size, so a slot earns SPY's return less the stock's total return (dividends owed by the short are in the adjusted prices). Base shares, pooled pair shares, cash and rounding exactly as in the engine: the whole account buys SPY at the first session's close; pair shares are reset to the open shorts' entry value at each entry (SPY's open) and each cover (SPY's close); no interest either way.

### Exit

- Hold **60 sessions**: buy to cover at the close of session `x` = the 60th session after `n`, at the close plus `u`. An order for the closing auction with no limit.
- No stop and no target. The 5% slot is the protection. The largest single-slot loss is reported.
- No bar on `x`: cover at the next bar's close.
- A short still open on the window's last session is closed there at the close plus `u`.

### Bars end while short

If the security has no bar for 5 consecutive sessions while short, the short is covered at its last close plus `u`, cash moving on the fifth session, borrow fee charged to that day; the same rule for placebos. A stock's bars end because it failed (the short gained more than this books), was bought (the last close is about the deal value) or was renamed (nothing was lost; `test4/data/alpaca-name-changes-2015-2025` is read only to label the reason afterwards, never by the rule). The verdict reports how many trades ended this way, each by name with its last close and the reason. The result is also reported with that cover at the last close plus 10% and plus 30%, for the rule and the placebos, and the verdict says so if the placebo share then falls on the other side of the 70% or 90% mark.

## Tuning variants

Three, all listed now.

1. Hold 60 sessions (default).
2. Hold 40 sessions.
3. Hold 20 sessions.

Where the default comes from. The studies measure the fall over one to three years; one finds the gap to other stocks opens three to five months after the split. A short at a 25% fee cannot hold a year. Sixty sessions is the longest of the three and the nearest to the studies.

Choice on 2016-19, fixed now (`choose` of `trials/private_placement_notice_short/run.py`). For each variant run the base account and its 200 placebo accounts at a 1% borrow fee. A variant is eligible with at least **8 trades** in the account (half the 16 counted) and a mean net slot return above zero across all filled signals. The default is chosen unless an eligible challenger beats it on all three of: placebo share by at least 10 points, account excess over SPY, and mean matched excess across all filled signals. Among challengers that do: highest placebo share, then lowest number. If the default is not eligible, the eligible variant with the highest placebo share is chosen (ties: lowest number); if none is eligible the trial ends in tuning. Every variant is logged with `Trial.tune`.

Known before the run. The researcher has already seen all three holds on the tuning years (`artifacts/quant-factory/cycle-11/lens-z/z_reverse_splits.txt`), on 20 events, with no price test, no slot limit, no whole shares, no costs, no fill distance and no borrow fee:

| Hold | SPY less the stock, mean | Median | Share that earned | Without the two best | Worst |
|---|---|---|---|---|---|
| 20 | +12.2% | +9.0% | 80% | +7.3% | -17.6% |
| 40 | +19.3% | +11.2% | 85% | +11.7% | -14.0% |
| 60 | +22.9% | +13.4% | 85% | +14.4% | -14.2% |

So the choice among holds is not blind: 60 was best in the look. The look's list is not this card's list. This card keeps 16 of its 20 events. The four it drops are the price-test drops above, and both of the look's two best (DryShips) are among them. Two of the 16 (Alcoa, DDR) had a distribution day inside the hold that the look counted as a gain. The tuning result will be lower than the look's. The look's files may be read for comparison in the tune stage only.

## Checks before tuning

The dev agent does these first and writes them to `OUT/reverse_split_short/checks.md`. None reads a return of the rule.

1. **Counts.** Reproduce the Event counts below: the funnel, the 16 signals by year, the 16 trades at each hold. The trade mark is fixed on this card and does not move with the recount. A difference of more than 2 signals means the rule was built differently: stop and report.
2. **The repair does not treat a real reverse split as a fault.** For each signal print the file's factor, the step of `raw_close / close` on `r` in the file's own copy and in the repaired copy, the two unadjusted closes and the two repaired adjusted closes. Assert both steps equal the factor within 2%, and that the adjusted close-to-close change on `r` equals the unadjusted change divided by the factor within 2%. So the unadjusted close jumps by about the factor and the adjusted close does not. Print the repairs to 2019 (49 expected, none left unconfirmed) and those on a signal's security (three expected: Alcoa 2016-11-01, DDR 2018-07-02, Spirit Realty 2018-06-01, none on an ex-date of a signal).
3. **Distribution days.** Print how many are flattened to 2019 and which fall inside a trade at each hold (Alcoa at all three; DDR at 40 and 60).
4. **The whole tuning list by name**: ex-date, ticker, name, factor, the two unadjusted closes, `dv60`, group. Beside each, the audit writes what the headlines in `/data/strategy-factory/data/alpaca-news-2015-2025` say for that company from 90 days before the ex-date to 5 days after: a reverse split reported, a spin-off or merger, or nothing found. This changes no rule and enters no mark.
5. **Engine self-checks (asserts in the script)**: a slot whose stock and SPY are both flat loses exactly its costs; a slot whose stock rises 10% with SPY flat loses 10% more than that, to rounding; a distribution day inside a trade changes its result by nothing.
6. **All 16 fills by eye** against `sell_limit_fill`, with their bar, limit and `u`.
7. **The data cut.** Print the newest date read from the bars, from SPY and from `splits(trial)`; each must be on or before `trial.visible_end`. Assert that no window is grouped by `symbol`.

## Register

`Trial.register("reverse-split-short", common.LEDGER, question=<the Question's second sentence, ending "Backtest only; no short order goes to any account.">, benchmark="SPY", pass_mark=<the string under Pass mark>, protocol="recent", max_variants=3)`.

## Tuning gate

The trial is judged only if the chosen variant on 2016-19, after costs at a 1% borrow fee, has account excess over SPY bought and held over the same days above zero, beats at least 70% of its 200 placebo accounts, and has a mean net slot return across all filled signals above zero. Otherwise it ends in tuning: nothing is frozen, the judging window is not read, and the status doc records "ended in tuning". The excess is measured over 2016-01-04 to 2019-12-31; the first signal is in October 2016.

Meeting the gate is not evidence for the idea. It only means the idea was not rejected on 16 trades.

## Pass mark

Fixed now, on 2020-01 to 2025-12, read once, for the frozen variant, everything net of costs at a 1% borrow fee unless a line says otherwise.

- `excess` = the account's annual return less SPY's bought and held over the same days, in points a year.
- `placebo_share` = the share of the 200 placebo accounts whose excess is below the rule's.
- **Net slot return** of a signal, slots ignored, no share rounding: SPY's return from its open on `n` to its close on `x`, less the stock's return from its sale price to its cover price, less 0.4% (10 bps on each of four sides), less the borrow fee on the short's value at each close from `n` to `x` at 1/252 of the annual fee a session.
- `extra_ok` = all of:
  - **trades:** at least the number in the table below for the frozen variant;
  - **absolute mark, size:** the mean net slot return across all filled signals is at least **+3%** an event;
  - **absolute mark, against matched shorts:** that mean is above the mean net slot return of the stocks drawn for those signals in the 200 placebo sets (mean matched excess above zero);
  - **without the best trades:** with the best three trades removed from the rule's filled signals and from each placebo set's, the rule's mean net slot return is above the median of the 200 placebo sets' means;
  - **at a 25% borrow fee** the account's excess over SPY is still above zero.
- Pass: excess above zero, placebo share of 90% or more, `extra_ok`. Shadow candidate: the same with a placebo share of 70% to 90%. Anything else fails.

**The trade mark, by variant, fixed before tuning.** Formula: `floor(0.5 x 38 x T / 20)`. 38 is the look's count of 2020-25 events (it read the ex-date close and the 60 sessions before each ex-date, never a return). 20 is the look's count for the tuning years. `T` is the trades this card's count gives the variant's account over the same tuning years, after the price test, the slot limit and one short a company.

| Variant | Hold | T (counted, 2016-19) | Trades expected 2020-25 | Mark |
|---|---|---|---|---|
| 1 | 60 | 16 | 30.4 | **15** |
| 2 | 40 | 16 | 30.4 | **15** |
| 3 | 20 | 16 | 30.4 | **15** |

The other way to set it, from the tuning rate alone (16 trades in 3.75 years, six judged years, halved), gives 12. The higher mark is used because it rests on a count of the judged years.

Register with `pass_mark="2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY > 0; beats 90% of 200 placebo accounts of same-day shorts in liquid common stocks with no reverse split in 250 sessions, matched on 120-session return and 60-session volatility fifths = pass, 70% = shadow candidate; needs 15+ trades, mean all-signal net slot return (SPY less the stock) >= 3% an event and above its matched placebo shorts, above the placebo median with the best three trades removed from both, and account excess > 0 at a 25% borrow fee"`.

### Judging procedure

One command, `judge`, in this order:

1. Refuse unless the tuning gate is met. Freeze the chosen variant.
2. Build the 2020-25 signals and write `OUT/reverse_split_short/events_2020_25.csv`, then print it: name, ticker, ex-date, factor, the unadjusted close before and on the ex-date, `dv60`, group, the factor-step check of check 2. Then every row of factor 2 or more for a common stock at $5 and $10 million a day that the ratio test or the price test dropped, with the test; then the distribution days; then the count of signals by entry year. **No return is computed before this file is written**, so the audit can see spin-offs and data faults that got through. The rule is not changed by what the list shows: every signal stays in the account, in `excess`, in `placebo_share` and in every mark.
3. Run once and call `record`.

The verifier then draws 30 of the account's trades with `random.Random(20261223).sample` (all of them if fewer) and checks each against the news headlines on disk, as in check 4: was a reverse split reported for that company around the ex-date. The verdict gives the counts. It enters no mark. If fewer than two thirds are confirmed, the verdict says that the result, pass or fail, is of a list that is mostly not reverse splits.

## Benchmark and idle cash

- Benchmark: SPY bought at the first session's close of the window and held, from `common.benchmark(trial)`, dividends in the prices.
- The account is never in cash. It holds the same SPY as the benchmark, and each slot adds a short and an equal SPY purchase on top. So the account's excess over SPY is the sum of its slots' results and nothing else: with no signal the account is the benchmark. That is like for like.
- By the count about one to two slots are open on average, so the account's excess is small even if the slots do well. The slot figures are the main reading.
- Reported beside the account figure, at each hold tried and for the frozen variant:
  - the net slot return for the account's trades and for all filled signals: count, mean, median, share above zero, the mean without the best three, a t-statistic with trades grouped by entry month, the mean before costs, and the mean matched excess;
  - **by entry year**, the same table, with the count of signals, trades and skipped signals in each year, and the mean of the yearly means;
  - **by group** (from under $5, from $5 up), the same table; and one line each for property trusts, shipping companies and factors of 10 or more. None enters a mark;
  - the signals the price test dropped, by name, and their mean net slot return traded alone as if the short had been possible. It enters no mark;
  - the account at borrow fees of 0%, 1%, 5%, 25% and 50%, and the **break-even fee**: the annual fee at which the mean net slot return across all filled signals is zero, and the fee at which the account's excess is zero;
  - the worst single slot, the average of the worst three, the worst drop of the account and of SPY, and the lowest and highest cash balance as a share of equity;
  - the trades that ended because bars ended, and the result with that cover at plus 10% and plus 30%; the distribution days inside trades; the one-day falls of 20% or more; the signals skipped by each rule (price test, zero shares, unfilled limit, no slot, half-account limit, already short).
- The SPY file lacks two dividends (2016-03-18 and 2018-06-15, about 0.45% each), which understates SPY by about 0.4 points in 2018. Base shares and the benchmark hold the same SPY, so only pair shares open across a missing dividend are touched. No signal is open across the first. By the count two slots are open across 2018-06-15 at 60 and 40 sessions (McDermott, DDR) and one at 20: about 0.02% of the account each, **against the rule, in the tuning years only**. The dividends are not put back, as on the dividend-cut card: the amounts are not in the gated data, and an unsourced number in the benchmark would be worse than a bounded error against the rule. The tuning report prints how many slots were open across 2018-06-15.

## Placebo

200 accounts (seeds 1000 to 1199), in tuning and in judging.

- For each signal of the rule, a random security on the same reference session `r` that:
  - is of kind common, with a bar on `r`, `raw_close` of $5 or more, at least 121 bars and `dv60` of $10 million or more;
  - has **no reverse split:** no row of `splits(trial)` with a factor of 2 or more matched to it in the 250 sessions through `r`, and is not a signal of the rule;
  - is not under the price test on `r`;
  - sits in the **same fifth of `p120` and the same fifth of `v60`** as the event stock. Fifths are cut each session over this pool, the two sorts made separately (25 cells). A cell with fewer than 5 candidates, or an event stock with under 121 bars, falls back to the volatility fifth alone; such draws are counted;
  - is not short in that placebo account.
- Then the same engine: the same limit, the fill distance `u` of the trade it shadows, hold, cover, slots (in the rule's signal order), half-account limit, bars-end rule, distribution days, costs, borrow fee and SPY pair. The placebo takes its stock whether or not the rule's order filled.
- The same draws, traded with slots ignored, are the 200 placebo sets of the absolute marks and of the trimmed comparison, and give each trade its matched excess.
- Why this match: 9 of the 16 tuning signals sit in the highest fifth of volatility and 9 in the two lowest fifths of 120-session return. A placebo of average stocks would credit the rule with whatever fallen, volatile stocks did next.
- What it leaves open: **sector** and **size**. No sector data is on disk. At least four of the 16 tuning signals are property trusts and several are energy or shipping companies, so part of any result is a bet on those sectors that this placebo does not remove.

## Paired histories

40 for the frozen variant on the judging window (and for the chosen variant in tuning), seeds 0 to 39. Each history draws: the fill distance `u` of every trade, uniform on 0.3% to 0.7%; a random 10% of signals missed (no borrow that day); and the draws that rank same-session signals. Each rule history is paired with one placebo history on the same seed. Report the median and worst excess over SPY, the share of histories ahead of SPY and the share ahead of their paired placebo. These do not enter the ledger record; the base run and its 200 placebos do.

## Fills and costs

- Fill distance: one `u` per trade, uniform on 0.3% to 0.7%, drawn in signal order (entry session, then symbol) by a second `random.Random(20261223)` in the base run, separate from the ranking draws. The sale receives the open less `u`; the cover pays the close plus `u`. A placebo trade uses the `u` of the trade it shadows.
- 10 bps a side on both legs: four sides a slot. SPY trades at its open or close with no fill distance.
- Borrow fee: 1% a year in the base case on the short's value at each close; **25% a year** as the attack the pass mark must survive; the break-even fee reported.
- A round trip costs about 1.5% of the slot at 20 sessions (0.4% + 1.0% + 0.08%), 1.6% at 40 and 1.6% at 60. At a 25% fee: 3.4%, 5.4% and 7.4%.
- `sell_limit_fill` caps a fill at 5% of the day's volume; a $750 slot is under 0.01% of a day at the $10 million floor, so the cap never binds.
- Not modelled: the interest on the borrowed money behind the SPY pair, or the lack of interest on the short's proceeds; either works like a higher borrow fee, so the break-even fee is the room for both. Also not modelled: a recall of the borrowed shares, a halt, an auction with no trade, and the price test other than by the daily low of `r`.
- `AGENTS.md` asks a replay to model the account as it trades (kill rule, cash limit, pre-report entry block). This trial sends no order to any account, so the card models the short-side rules only.

## Account size

$15,000, whole shares. A slot is about $750. A stock priced above the slot after its split cannot be shorted and is counted (none in the tuning years; the highest ex-date close is $58). The SPY pair is rounded for the book as a whole. The result says nothing about a larger account.

## Event counts on 2016-19 (no returns)

Counted on a throwaway `recent` trial in a temp ledger, data to 2019-12-31, by `artifacts/quant-factory/cycle-11/c11_reverse_split_counts.py` (output: `c11_reverse_split_counts.txt` beside it). No price after `r` is read; the slot count uses the session calendar only. Every order is assumed filled, the half-account limit is not applied and distribution days are not flattened, so the engine's counts can differ a little.

- Rows of the splits file to 2019-12-31: 977; with a factor of 2 or more: 722.
- Dropped in the rule's order: no bar under the symbol on the ex-date 241; not a common stock 2; no earlier bar 4; ratio test 43. That leaves 432 reverse splits of common stocks.
- Of those: under $5 on the ex-date 281; under 61 bars 11; under $10 million a day 120; price test 4.
- **16 signals** (1, 8, 3, 4 by year), on 16 companies; the first on 2016-10-06.

| Ex-date | Ticker | Factor | Close before | Close on | `dv60`, $ million | Group |
|---|---|---|---|---|---|---|
| 2016-10-06 | AA | 3 | 10.40 | 31.78 | 154 | from $5 up |
| 2017-01-03 | GPT | 3 | 9.18 | 28.14 | 28 | from $5 up (property) |
| 2017-01-04 | HLT | 2.052 | 27.39 | 58.00 | 217 | from $5 up |
| 2017-05-22 | MT | 3 | 7.54 | 22.69 | 142 | from $5 up |
| 2017-06-15 | XRX | 4 | 6.93 | 27.79 | 53 | from $5 up |
| 2017-07-10 | FTR | 15 | 1.06 | 14.93 | 48 | from under $5 |
| 2017-08-02 | SVU | 7 | 3.56 | 24.83 | 14 | from under $5 |
| 2017-11-09 | WLL | 4 | 6.61 | 27.90 | 91 | from $5 up |
| 2017-11-20 | MTW | 4 | 9.79 | 40.34 | 13 | from $5 up |
| 2018-05-10 | MDR | 3 | 6.64 | 20.70 | 57 | from $5 up |
| 2018-05-21 | DDR | 2 | 7.28 | 14.90 | 33 | from $5 up |
| 2018-12-13 | SRC | 5 | 7.65 | 39.72 | 41 | from $5 up (property) |
| 2019-01-18 | STNG | 10 | 1.98 | 21.05 | 13 | from under $5 (shipping) |
| 2019-04-11 | ESV | 4 | 3.97 | 16.37 | 48 | from under $5 |
| 2019-04-22 | RAD | 20 | 0.49 | 10.75 | 11 | from under $5 |
| 2019-06-17 | CUZ | 4 | 9.74 | 38.72 | 64 | from $5 up (property) |

- **Groups: 5 from under $5, 11 from $5 up.** Two thirds of the tuning signals are not the distressed sub-$5 consolidations the studies are about. Hilton's factor of 2.052 is its 1-for-3 consolidation combined with two spin-offs on the same day; it passes the ratio test and stays.
- **Account trades with ten slots and one short a company: 16 at each hold** (1, 8, 3, 4). The slot limit never binds: at most 4 shorts are open at once at 60 sessions, 3 at 40, 2 at 20. No cover falls after 2019-12-31.
- **The repair.** 49 factors changed to 2019, none left unconfirmed. For all 16 signals the factor step on the ex-date equals the file's factor within 2%, in the file's own copy and in the repaired copy: the repair treats none of them as a fault. With the price test in the rule this must hold: a kept event's close is no more than 10% below the previous close times the factor, which the repair reads as a confirmed split.
- **Against the researcher's look.** This card reproduces 16 of its 20 events and adds none. The four dropped are the price-test drops.
- Placebo pool on signal days: median 1,679 securities, smallest 1,555; candidates in the signal's cell: median 76, smallest 31; no fallback. Every signal has a 120-bar return.
- Signals by fifth of 120-session return (1 lowest): 5, 4, 3, 3, 1. By fifth of volatility (5 highest): 1, 3, 1, 2, 9.
- Not counted: any row after 2019.

## What the data cannot show

- **Borrow.** No borrow history exists, so hard-to-borrow names cannot be told apart. Alpaca on 2026-12-20 marked 5,007 of about 14,500 listed US equities shortable, every one easy to borrow at no fee, and keeps no history of that flag. $5 and $10 million a day stand in for easy-to-borrow. The published studies call these stocks very hard to short. The verdict must say both.
- **The price test** beyond the daily low of the ex-date, and whether a short at the open would have been allowed on any given day.
- **Events not in the price file.** 241 of the 722 rows have no bar under their symbol on the ex-date: the stock is not in the file, or it changed ticker that day. A reverse split with a ticker change is missed.
- **What a row is.** A consolidation by a distressed company, a tidy-up by a large one and a consolidation alongside a spin-off all look alike. The two groups are reported apart; the rule does not tell them apart.
- **What a holder received in a spin-off** with no row in the splits file.
- **Sector and size matching**, as said under Placebo.
- **Why bars end** (a rename looks like a delisting).
- **Financing**, recalls and halts, as said under Fills and costs.
- **Securities of kind `unknown`** (3,071 of 13,908 rows): left out, some of them common stocks.
- **The tuning years.** 16 trades, 8 of them in 2017, in a market that rose in three of four years.
- **Scale** beyond $15,000, and anything after 2025.
- **Cleanliness.** The 2020-25 prices of this file were read on the short side by four earlier trials in other families (`acquirer-s4-registration-short`, `ipo-lockup-expiry-short`, `private-placement-notice-short`, `dividend-cut-short`) and on the long side by several more. No rule on splits has read them. The look counted the 2020-25 events but read no return. The ledger holds 30 trials; this is the thirty-first, so about three lucky passes are expected among them.

## What stands against the idea (to be stated in the verdict)

- 16 tuning trades, 8 of them in 2017. The look's two best events, both DryShips, are not tradable under the price test.
- A strong tuning look on few trades has failed to carry over five times.
- The published fall is strongest in low-priced stocks, which the short rules exclude. The conference version of the main study splits its sample at an ex-split price of $5 and finds a significant fall only below it (from a search summary; the published text was not read).
- Two thirds of the tuning signals consolidated from $5 or more, among them large companies tidying their share count.
- One study finds the gap opens three to five months after the split, later than a 60-session hold.
- The published abstract of the newest study says short selling on the announcement and ex-dates carries no more information about later returns than usual.
- With about 30 judged trades the placebo mark is decided largely by noise.
- 2020-25 holds the retail-squeeze years, when heavily shorted fallen stocks rose several hundred percent. Shorts entered in 2020 sank `private-placement-notice-short`.
- The odds are not blind: the researcher knows roughly how some well-known reverse splits after 2019 went.
- The placebo cannot be matched on sector.
- The same 2020-25 prices were read on the short side by four earlier trials.
- Borrow history does not exist, and the studies call these stocks very hard to short.

## Related earlier trials and how this differs

- `dividend-cut-short` (2026-12-22, failed on 2020-25: -1.35 points a year, 33% of placebos, after +2.17 points and 97% in tuning on 39 trades): the same engine. That event is a reduced payment read from the prices; this one is a share consolidation read from a corporate-actions file.
- `private-placement-notice-short` (failed: -1.38 points, 64.5% of placebos, after +7.05 points and 100% in tuning), `acquirer-s4-registration-short` (failed: -1.67 points, 53.5% of placebos) and `ipo-lockup-expiry-short` (met every return mark and failed on a trade count set by guess): the other short-side trials. All three are share-supply events dated from filings. This card's trade mark is a formula over counted events, fixed by variant before tuning.
- `insider-cluster-thin` (failed; looked fine in tuning through slot luck): hence the all-signal condition in the tuning gate.
- Cycle 2 dropped reverse splits in one line because shorts were not allowed then. Lens D of cycle 10 saw the fall after sub-$1 splits in stocks nobody can borrow. No rule on splits has been registered.
- A fail here closes the short after a reverse split in stocks that meet the short rules. It is not to be registered again with another hold, factor floor, price or liquidity band, or with the price test removed.

## Sources

Read as abstracts and search summaries on 2026-12-23; no paper was opened in full, so figures are as summarised.

- Kim, Klein and Rosenfeld, "Return Performance Surrounding Reverse Stock Splits: Can Investors Profit?", Financial Management 37(2), 2008: over 1,600 reverse splits; significant negative abnormal returns over the three years after the split month; poor operating results for four years; the stocks "would be very difficult to sell short". https://ideas.repec.org/a/bla/finmgt/v37y2008i2p173-192.html . The 2006 conference version (40 years of data; the file did not open, read from a search summary): negative on the ex-split day; split at an ex-split price of $5, only the lower-priced group has a significant fall; short interest is lower than in other stocks for three years. https://www.efmaefm.org/0efmameetings/EFMA%20ANNUAL%20MEETINGS/2006-Madrid/papers/568563_full.pdf
- Desai and Jain, "Long-Run Common Stock Returns following Stock Splits and Reverse Splits", Journal of Business 70(3), 1997: 76 reverse splits 1976-91, -10.8% in the first year (as given in the research file). https://papers.ssrn.com/ab_id=8448
- Martell and Webb, "The performance of stocks that are reverse split", Review of Quantitative Finance and Accounting 30(3), 2008: performance is less negative in poor markets than in good ones; the differences appear three to five months after the split. https://ideas.repec.org/a/kap/rqfnac/v30y2008i3p253-279.html
- Hwang, Dimkpah and Ogwu, International Advances in Economic Research 18(4), 2012: reverse splits 1981-2010; a negative and highly significant return on the effective date; negative in months 1 to 12 (as given in the research file). https://ideas.repec.org/a/kap/iaecre/v18y2012i4p439-44910.1007-s11294-012-9370-3.html
- Crutchley and Swidler, "Multiple reverse stock splits (investors beware!)", Journal of Economics and Finance 39(2), 2015: companies with more than one reverse split return less afterwards; 65% of them are liquidated or delisted. https://ideas.repec.org/a/spr/jecfin/v39y2015i2p357-369.html
- Blau, Cox, Griffith and Voges, "Daily short selling around reverse stock splits", Journal of Financial Markets 65, 2023: short selling rises around reverse splits against matched stocks; short selling on the announcement and effective dates does not seem to carry more information about later negative returns than usual. https://ideas.repec.org/a/eee/finmar/v65y2023ics1386418123000307.html . The thesis version (Voges 2021, daily short sales of 2019): negative abnormal returns in the 20 days after the split, most in heavily shorted stocks. https://digitalcommons.usu.edu/gradreports/1533
- Chung and Yang, Financial Management 44(1), 2015: fund holdings rise after a split that lifts the price over $5 (as given in the research file). https://ideas.repec.org/a/bla/finmgt/v44y2015i1p177-216.html
- The research file and its looks: `artifacts/quant-factory/cycle-11/lens-z-gap-audit.md` (section 2), `cycle-11/lens-z/z_reverse_splits.py` and `.txt`; this card's counts: `cycle-11/c11_reverse_split_counts.py`.

What the sources imply for this card. The fall is measured over one to three years, in samples that end in 2010 or earlier and are mostly low-priced stocks the authors say cannot be shorted. Where the sample is split at $5 after the split, the fall is in the lower group, which this rule excludes. One study puts the divergence after month three. The only recent work covers one year of short-sale data and 20 days. No study was found that covers stocks at $5 and $10 million a day, enters after the ex-date and holds a quarter. The 60-session hold rests on the researcher's look, not on a published return. The honest prior is a fail.
