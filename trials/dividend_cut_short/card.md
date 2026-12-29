# dividend_cut_short

Trial card, written 2026-12-22 before any run. Ledger name `dividend-cut-short`, protocol `recent` (tune on 2016-01 to 2019-12, judge 2020-01 to 2025-12 read once, benchmark SPY), `max_variants=3`. A short-side trial: backtest only, under the bullet "Short-side trials" of `AGENTS.md`. No short order goes to any account from this trial; a pass leads only to a no-orders shadow that records the broker's easy-to-borrow flag at each signal. 2026 is never read.

The research agent's odds of a pass are about 8%, and the researcher who found the idea advised holding it. It runs because it meets the bar and the gate decides. Nothing below may be changed after a result is seen.

Why the recent protocol: the price file with dead names starts in 2016, and the dividends are read out of that file.

## Question

A company that reduces its regular dividend has given bad news that the price may take in slowly. Does selling a liquid common stock short at the open of the session after the ex-date of its first reduced payment, paired with an equal purchase of SPY, and covering 60 sessions later, earn more than SPY alone and more than the same short in random liquid dividend payers of the same recent return and volatility over the same days, after trading costs and a borrow fee, on a $15,000 account?

Three things about this question are fixed by the data, not by choice:

- **Entry is weeks after the announcement.** No announcement dates are on disk. The ex-date of the reduced payment usually falls two to six weeks after the company said it would cut.
- **Only reductions, never suspensions.** A dividend that is stopped has no ex-date, so it gives no signal. The published effect is strongest for dividends that were stopped.
- **The event list is noisy.** Payments are inferred from rounded adjusted prices. By the research agent's reading of the 39 tuning signals (from memory of the companies, not checked against the news file), about 27 are real cuts, 2 are payments reduced by a spin-off and 10 are something else: a special payment that ended, a payment split in two by a merger, a payer whose dividend varies, or a payment the source lost.

## Rule

Everything below is the default (variant 1). A variant changes only the hold. Sessions are the dates of `common.benchmark(trial)`.

The engine is that of `trials/private_placement_notice_short/run.py` (which builds on `trials/acquirer_s4_registration_short/run.py`): its limit sale, SPY pair, slots, half-account limit, bars-end rule, placebo accounts, paired histories and borrow-fee table are reused, not rebuilt. What differs is named where it differs: the event (read from the bars, no filings), every per-name window grouped by the bars' `security` id and never by `symbol`, the order of same-session signals, the placebo pool, the holds, the marks and the seed. A trade follows its security: bars of a later company under the same ticker are not its bars.

### Payments (from the gated bars only)

No dividend file is read. Everything comes from `common.bars(trial)`, which stops at `trial.visible_end`.

1. Two copies of the bars: **the file's own** (as loaded) and **the repaired** (`repair_factors` from `trials/insider_cluster_thin/run.py`). Prices, payments and returns use the repaired copy. The file's own copy is used in one screen only (test 5 under Signal).
2. Factor `f` = `raw_close / close`. **Step** on a bar = `1 - f / f of the security's previous bar`; 0 on a security's first bar.
3. A **payment** = a bar of a security of `kind == "common"` (`common.securities()`; only `kind` and `name` are read, never `first`, `last` or `bars`) whose step is above **0.15%** and below **15%**. Its ex-date is that bar's date. Its **amount** = step x the previous bar's adjusted close.
   - Why the adjusted close: a stock split changes the raw price and the factor together, so amounts on either side of a split stay comparable and a split is not read as a cut. The ratio of two amounts depends only on the factors between the two dates, so it does not read the future.
   - A split is a step of 15% or more (or a negative step); it is never a payment. A step of 3% to 15% is a payment for the purpose of the sequence, and tests 4 and 5 under Signal then remove any signal near it.
4. Per security, payments in date order. For a payment on ex-date `e`: `amt` its amount, `a1` and `a2` the amounts of the two payments before it, `g1` the calendar days from the previous payment to `e`, `g2` the days between the two before, `s1` the step of the previous payment.
5. A **raw cut** = a payment with all of:
   - `g1` and `g2` both from 60 to 130 days (a quarterly payer; monthly and half-yearly payers never signal);
   - `|a1 / a2 - 1| < 0.10` (the old rate was paid twice);
   - `amt < 0.70 x a1` (30% or more below it).

### Signal

A raw cut is a **signal** when it passes these tests, applied in this order (the order only matters for the printed funnel). Reference session `r` = the ex-date `e`; entry session `n` = the first session after `e`. Everything is known at the close of `r`.

1. `raw_close` on `r` at least **$5**.
2. At least 61 bars through `r`, and the median of `raw_close x volume` over the last 60 bars through `r` at least **$10,000,000**.
3. **Old payment large enough to measure:** `s1` at least **0.5%** of the price (a yield of about 2% a year). The file's adjusted closes are stored to the cent from $10 and to a tenth of a cent below, so a step can be wrong by up to 0.1% of the price. Below this floor a 30% cut is smaller than that error. Amphenol on 2019-03-18 is the tuning example: it paid $0.23 both times and the file shows a cut of 31%. A stock yielding under 2% is also not held for income, so the mechanism does not apply to it.
4. **No large step before it, repaired copy:** no bar of the security in the 250 bars before `e` (fewer when the file has fewer) with a step of 3% or more in absolute size. This removes stocks with a split, a special payment or a booked spin-off in the prior year, and any payment sequence that crosses one.
5. **No large step before it, the file's own copy:** the same test on the unrepaired factor. The repair removes a spin-off that the file booked as a split, and with it the evidence that test 4 needs. Without this test the repair adds three false cuts in the tuning years, all parents paying less after a spin-off (R.R. Donnelley 2016-11-10, TEGNA 2017-06-07, Delphi Technologies 2018-02-05). Fixed here from the names; no return was read.
6. **Not a yearly repeat:** no raw cut of the same security with an ex-date 335 to 395 days before `e`. The source sometimes loses one of two payments with the same ex-date (a regular and an extra payment), which shows as a cut that returns each year (Fulton Financial every late November). The first such false cut cannot be caught and is traded (Fulton 2016-11-30, Ford 2017-01-18). A real second cut a year after a first is also dropped; in the tuning years that is one event (see Event counts).
7. A next session `n` exists.
8. **Price test:** the low of `r` is not 10% or more below the previous bar's close (the SEC's short-sale price test would be in force on `n`). Counted.
9. **Seasoned:** at least 250 bars through `r`, unless the security's bars begin on the file's first session (2016-01-04). This keeps the 5% borrow attack, which `AGENTS.md` sets for seasoned stocks, the right one. No tuning signal fails it.

Where this differs from the idea as proposed: tests 3, 5 and 9 are added, and test 6 is made exact (a day window in place of "the same month", looking back only). Each was fixed from the event names, the file's rounding and the counts. No return was read.

`p60` = adjusted close on `r` over the adjusted close 60 bars earlier, less 1. `v60` = the standard deviation of the last 60 daily returns through `r`. `dv60` = the median in test 2. `p60` and `v60` feed the placebo.

### Entry

- On session `n`: a sell-short limit at **0.97 x the close of `r`** for `floor(0.05 x account equity at the close of r / raw_close of r)` whole shares, good for that session only. Zero shares (a stock above the slot): skipped and counted.
- Fill from `quant_research.backtesting.limit_fills.sell_limit_fill` with its defaults. A fill at the open receives the open less the trade's fill distance `u`, never less than the limit; a fill at the limit receives the limit. Unfilled: cancelled, skipped and counted.
- **10 slots of 5%.** A slot is taken when the order is placed and freed if nothing fills; a slot is free again on the session after its cover. With no free slot the signal is skipped and counted; there is no waiting list. No new short when the open shorts' value at the close of `r` plus the new slot would exceed half the account's equity.
- **Which signals get the slots:** earliest entry session first. Signals with the same entry session are ranked by a draw: each signal, taken in the order (entry session, symbol), gets one `random.Random(20261222).random()`; the lowest draw goes first. The 2020 wave of cuts is expected to bring more signals than slots, so this rule and the count of skipped signals matter.
- A stock already short is not sold again; a later cut by the same company is a new signal once the first is covered.

### The SPY pair

The account holds SPY. Each short is paired with a purchase of SPY of equal size, so a slot earns SPY's return less the stock's total return (dividends owed by the short are in the adjusted prices). Base shares, pooled pair shares, cash and rounding exactly as on the S-4 card: the whole account buys SPY at the first session's close; pair shares are reset to the open shorts' entry value at each entry (SPY's open) and each cover (SPY's close); no interest either way. At ten open slots the book is 150% SPY and 50% short stock on 100% equity.

### Exit

- Hold **60 sessions**: buy to cover at the close of session `x` = the 60th session after `n`, at the close plus the trade's fill distance `u`. An order for the closing auction with no limit.
- No stop and no target. The 5% slot is the protection. The largest single-slot loss is reported.
- No bar on `x`: cover at the next bar's close.
- A short still open on the window's last session is closed there at the close plus `u`.

### Bars end while short

If the security has no bar for 5 consecutive sessions while short, the short is covered at its last close plus `u`, cash moving on the fifth session, borrow fee charged to that day; the same rule for placebos. A stock's bars end because it was bought (the last close is about the deal value), renamed (nothing was lost; `test4/data/alpaca-name-changes-2015-2025` shows renames and is read only to label the reason afterwards, never by the rule) or failed (the short gained more than this books). So the last close is fair or cautious for a short. The verdict reports how many trades ended this way, each by name with its last close and the reason. The result is also reported with that cover at the last close plus 10% and plus 30%, for the rule and the placebos, and the verdict says so if the placebo share then falls on the other side of the 70% or 90% mark.

### Prices

Share counts come from raw prices, returns from repaired adjusted prices. The repair cannot show what a holder received in a spin-off: the file books it as a price fall, which is a false gain for a short. Every trade with a one-day fall of 20% or more while short is listed by name in the verdict.

## Tuning variants

Three, all listed now.

1. Hold 60 sessions (default).
2. Hold 40 sessions.
3. Hold 20 sessions.

Where the default comes from. The studies measure the drift over the year after the announcement and find it gone after that year; none gives a hold in sessions. Sixty sessions is a quarter of that year, starting a few weeks in, and it ends about when the next payment goes ex-dividend. Variants 2 and 3 are the shorter checks.

Choice on 2016-19, fixed now. For each variant run the base account and its 200 placebo accounts at a 1% borrow fee. A variant is eligible with at least 20 trades in the account and a mean net slot return above zero across all filled signals. The default is chosen unless an eligible challenger beats it on all three of: placebo share by at least 10 points, account excess over SPY, and mean matched excess across all filled signals. Among challengers that do: highest placebo share, then lowest number. If the default is not eligible, the eligible variant with the highest placebo share is chosen (ties: lowest number); if none is eligible the trial ends in tuning. Every variant is logged with `Trial.tune`.

Known before the run. The researcher has already seen all three holds on the tuning years (`artifacts/quant-factory/cycle-10/lens-d/look_dividend_cuts_short.py`), with no slot limit, no whole shares, no costs and no placebo, on 41 events:

| Hold | SPY less the stock, before costs | By year 2016 to 2019 | Without the three best shorts | After about 1.6% of costs |
|---|---|---|---|---|
| 20 | +0.7% | not kept | not kept | about -0.8% |
| 40 | +3.3% (t 2.5) | -3.5, +4.4, +3.7, +4.6 | +2.0% | about +1.7% |
| 60 | +5.9% (t 2.6) | -4.0, +9.1, +6.6, +6.3 | +3.4% | about +4.3% |

The figures are the research file's table with the sign turned to the short's side. So the choice among holds is not blind: 60 was best in the look. The look's list is not this card's list. Six of its 41 events are not signals here (four payments reduced by a spin-off, one rounding error, one end of a run of special payments), and this card adds four (see Event counts). The look's first version read stock splits as cuts, a third of its events, before it was corrected.

## Checks before tuning

The dev agent does these first and writes them to `OUT/dividend_cut_short/checks.md`. None reads a return of the rule.

1. **Counts.** Reproduce the Event counts below: the funnel, the 39 signals by year, the account trades at each hold. The trade mark is fixed on this card and does not move with the recount. A difference of more than 3 signals means the rule was built differently: stop and report.
2. **The repair.** Print how many factors the repair changes to 2019 (49 expected, none left unconfirmed) and the signal list with and without the repair. With both screens (tests 4 and 5) the two lists are the same 39; the repair removes no event and adds none.
3. **The whole tuning list by name**: ex-date, ticker, name, `a2`, `a1`, `amt`, both steps, `dv60`. Beside each, the audit writes what the headlines in `/data/strategy-factory/data/alpaca-news-2015-2025` say for that company in the 120 days before the ex-date: a cut or reduction reported, a spin-off or merger, a special or variable payment, or nothing found. This changes no rule and enters no mark; it measures how noisy the list is before the judging years open.
4. **Engine self-checks (asserts in the script)**: a slot whose stock and SPY are both flat loses exactly its costs; a slot whose stock rises 10% with SPY flat loses 10% more than that, to rounding.
5. **Ten fills by eye** against `sell_limit_fill`, drawn from the default's tuning signals with `random.Random(20261222).sample`, with their bar, limit and `u`.
6. **The data cut.** Print the newest date read from the bars and from SPY; each must be on or before `trial.visible_end`. Assert that no window is grouped by `symbol`.

## Register

`Trial.register("dividend-cut-short", common.LEDGER, question=<the Question's second sentence, ending "Backtest only; no short order goes to any account.">, benchmark="SPY", pass_mark=<the string under Pass mark>, protocol="recent", max_variants=3)`.

## Tuning gate

The trial is judged only if the chosen variant on 2016-19, after costs at a 1% borrow fee, has account excess over SPY above zero, beats at least 70% of its 200 placebo accounts, and has a mean net slot return across all filled signals above zero. Otherwise it ends in tuning: nothing is frozen, the judging window is not read, and the status doc records "ended in tuning". The excess is measured over 2016-01-04 to 2019-12-31; the first signal is in September 2016, because a signal needs three payments inside the file.

## Pass mark

Fixed now, on 2020-01 to 2025-12, read once, for the frozen variant, everything net of costs at a 1% borrow fee unless a line says otherwise.

- `excess` = the account's annual return less SPY's bought and held over the same days, in points a year.
- `placebo_share` = the share of the 200 placebo accounts whose excess is below the rule's.
- **Net slot return** of a signal, slots ignored, no share rounding: SPY's return from its open on `n` to its close on `x`, less the stock's return from its sale price to its cover price, less 0.4% (10 bps on each of four sides), less the borrow fee on the short's value at each close from `n` to `x` at 1/252 of the annual fee a session.
- `extra_ok` = all of:
  - **trades:** at least **29 trades** in the account, at any hold (see Event counts for how this was set);
  - **absolute mark, size:** the mean net slot return across all filled signals is at least **+2%** an event;
  - **absolute mark, against matched shorts:** that mean is above the mean net slot return of the stocks drawn for those signals in the 200 placebo sets (mean matched excess above zero);
  - **without the best trades:** with the best three trades removed from the rule's filled signals and from each placebo set's, the rule's mean net slot return is above the median of the 200 placebo sets' means;
  - **at a 5% borrow fee** the account's excess over SPY is still above zero.
- Pass: excess above zero, placebo share of 90% or more, `extra_ok`. Shadow candidate: the same with a placebo share of 70% to 90%. Anything else fails.

Register with `pass_mark="2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY > 0; beats 90% of 200 placebo accounts of same-day shorts in liquid dividend payers matched on 60-session return and volatility fifths = pass, 70% = shadow candidate; needs 29+ trades, mean all-signal net slot return (SPY less the stock) >= 2% an event and above its matched placebo shorts, above the placebo median with the best three trades removed from both, and account excess > 0 at a 5% borrow fee"`.

### Judging procedure

One command, `judge`, in this order:

1. Refuse unless the tuning gate is met. Freeze the chosen variant.
2. Build the 2020-25 signals and write `OUT/dividend_cut_short/events_2020_25.csv`, then print it, with the number of signals the repair adds or removes (the list built with and without it): name, ticker, ex-date, `a2`, `a1`, `amt`, the cut in percent, both steps, `raw_close`, `dv60`, bars through `r`; then every raw cut that was dropped, with the test that dropped it; then the count of signals by entry month. **No return is computed before this file is written**, so the audit can see splits, specials and spin-offs that got through. The rule is not changed by what the list shows: every signal stays in the account, in `excess`, in `placebo_share` and in every mark.
3. Run once and call `record`.

The verifier then draws 30 of the account's trades with `random.Random(20261222).sample` (all of them if fewer) and checks each against the news headlines on disk, as in check 3: was a dividend cut or suspension reported for that company in the 120 days before the ex-date. The verdict gives the four counts. It enters no mark. If fewer than 20 of the 30 are confirmed, the verdict says that the result, pass or fail, is of a list that is mostly not dividend cuts.

## Benchmark and idle cash

- Benchmark: SPY bought at the first session's close of the window and held, from `common.benchmark(trial)`, dividends in the prices.
- The account is never in cash. It holds the same SPY as the benchmark, and each slot adds a short and an equal SPY purchase on top, so the account's excess over SPY is the sum of its slots' results and nothing else: with no signal the account is the benchmark. That is like for like.
- Reported beside the account figure, at each hold tried and for the frozen variant:
  - the net slot return for the account's trades and for **all filled signals**: count, mean, median, share above zero, the mean without the best three, a t-statistic with trades grouped by entry month, the mean before costs, and the mean matched excess;
  - **by entry year**, the same table, with the count of signals, trades and skipped signals in each year; the mean of the yearly means; and the all-signal mean **without the entries of 2020**. The 2020 wave may hold most of the judged signals, so the all-signal marks can rest on a few months; the verdict says what share of signals entered in March to August 2020;
  - by depth of cut (30% to 50%, 50% or more) and by `dv60` ($25 million a day or more, under it); these enter no mark;
  - the all-signal mean with test 6 switched off (the yearly-repeat rule), for the reason given under Event counts; it enters no mark;
  - the account at borrow fees of 0%, 1%, 5% and 10%, and the **break-even fee**: the annual fee at which the mean net slot return across all filled signals is zero, and the fee at which the account's excess is zero;
  - the worst single slot, the average of the worst three slots, the worst drop of the account and of SPY, and the lowest and highest cash balance as a share of equity;
  - the trades that ended because bars ended, and the result with that cover at plus 10% and plus 30%; the signals skipped by each rule (price test, zero shares, unfilled limit, no slot, half-account limit, already short).
- The SPY file lacks two dividends (2016-03-18 and 2018-06-15, about 0.45% each), which understates SPY by about 0.4 points in 2018. Base shares and the benchmark hold the same SPY, so only pair shares open across a missing dividend are touched. The first signal is in September 2016, so only 2018-06-15 counts: by the count one slot is open across it at the 60-session hold (Colony NorthStar) and none at the shorter holds, about 0.02% of the account once, **against the rule, in the tuning years only**. The dividends are not put back: the amounts are not in the gated data and a web search did not confirm them, and an unsourced number in the benchmark would be worse than a bounded error against the rule. The tuning report prints how many slots were open across 2018-06-15.

## Placebo

200 accounts (seeds 1000 to 1199), in tuning and in judging.

- For each signal of the rule, a random security on the same reference session `r` that:
  - is of kind common, with a bar on `r`, `raw_close` of $5 or more, at least 61 bars and `dv60` of $10 million or more, and passes test 9 (seasoned);
  - **pays a dividend:** has at least two payments with steps between 0.15% and 3% in its 250 bars through `r`;
  - has no step of 3% or more in absolute size in those 250 bars, on the repaired or the file's own factor;
  - has **no cut signal:** no raw cut with an ex-date in the 250 sessions through `r`, and is not a signal of the rule;
  - is not under the price test on `r`;
  - sits in the **same fifth of `p60` and the same fifth of `v60`** as the event stock. Fifths are cut each session over this pool, the two sorts made separately (25 cells). A cell with fewer than 5 candidates falls back to the volatility fifth alone; such draws are counted;
  - is not short in that placebo account.
- Then the same engine: the same limit, the fill distance `u` of the trade it shadows, hold, cover, slots (in the rule's signal order), half-account limit, bars-end rule, costs, borrow fee and SPY pair. The placebo takes its stock whether or not the rule's order filled.
- The same draws, traded with slots ignored, are the 200 placebo sets of the absolute marks and of the trimmed comparison, and give each trade its matched excess.
- Why this match: 22 of the 39 tuning signals sit in the lowest fifth of 60-session return among dividend payers and 26 in the highest fifth of volatility. The cutter has already fallen and is already volatile. A placebo of average payers would credit the rule with whatever fallen, volatile stocks did next.
- What it leaves open: **sector** and **size**. No sector data is on disk. Cuts cluster in energy, property and banks, above all in 2020, so part of the judged block is a bet on those sectors that a random-payer placebo does not remove.

## Paired histories

40 for the frozen variant on the judging window (and for the chosen variant in tuning), seeds 0 to 39. Each history draws: the fill distance `u` of every trade, uniform on 0.3% to 0.7%; a random 10% of signals missed (no borrow that day); and the draws that rank same-session signals. The last two change which signals get the slots. Each rule history is paired with one placebo history on the same seed. Report the median and worst excess over SPY, the share of histories ahead of SPY and the share ahead of their paired placebo. These do not enter the ledger record; the base run and its 200 placebos do.

## Fills and costs

- Fill distance: one `u` per trade, uniform on 0.3% to 0.7%, drawn in signal order (entry session, then symbol) by a second `random.Random(20261222)` in the base run, separate from the ranking draws. The sale receives the open less `u`; the cover pays the close plus `u`. A placebo trade uses the `u` of the trade it shadows.
- 10 bps a side on both legs: four sides a slot. SPY trades at its open or close with no fill distance.
- Borrow fee: 1% a year in the base case on the short's value at each close; 5% as the attack the pass mark must survive; the break-even fee reported.
- A round trip costs about 1.48% of the slot at 20 sessions (0.4% + 1.0% + 0.08%), 1.56% at 40 and 1.64% at 60; at a 5% fee 1.8%, 2.2% and 2.6%.
- `sell_limit_fill` caps a fill at 5% of the day's volume; a $750 slot is under 0.01% of a day at the $10 million floor, so the cap never binds.
- Not modelled: the interest on the borrowed money behind the SPY pair, or the lack of interest on the short's proceeds; either works like a higher borrow fee, so the break-even fee is the room for both. Also not modelled: a recall of the borrowed shares, a halt, an auction with no trade, and the price test other than by the daily low of `r`.
- `AGENTS.md` asks a replay to model the account as it trades (kill rule, cash limit, pre-report entry block). This trial sends no order to any account, so the card models the short-side rules only.

## Account size

$15,000, whole shares. A slot is about $750. A stock priced above the slot cannot be shorted and is counted (none in the tuning years). The SPY pair is rounded for the book as a whole. The result says nothing about a larger account.

## Event counts on 2016-19 (no returns)

Counted on a throwaway `recent` trial in a temp ledger, data to 2019-12-31, by `artifacts/quant-factory/cycle-10/c10_dividend_cut_counts.py` (output: `c10_dividend_cut_counts.txt` beside it). No price after `r` is read; the slot count uses the session calendar only. Every order is assumed filled and the half-account limit is not applied, so the engine's counts can be a little lower.

- Payments found in common stocks: 29,630. Raw cuts: 135.
- Dropped in the rule's order: under $5 28; under $10 million a day 52; old payment under 0.5% of the price 4; a step of 3% or more in the prior 250 bars on the repaired factor 6, on the file's own factor 2; flagged a year earlier 4; no next session 0; price test 0; not seasoned 0.
- **39 signals** (5, 9, 11, 14 by year), on 39 stocks; the first on 2016-09-22; at most 5 in a month (March 2019).
- **Account trades with ten slots and one short a stock: 39 at each hold** (5, 9, 11, 14). The slot limit never binds in the tuning years. Covers falling after 2019-12-31: 2 at 60 and 40 sessions, 1 at 20.
- **The trade mark, set from this count before any data after 2019 was read:** 39 trades in four years is 9.75 a year, 58.5 over six years; half of that is **29**. It does not change afterwards. The four-year divisor is cautious: no signal is possible before May 2016 and the first came in September. The 2020 wave should lift the judged count above the rate, but ten slots cap what the account can take in a few months, so the count is not safe.
- The repair: 49 factors changed to 2019. With tests 4 and 5 both applied, the signal list is the same 39 with and without the repair.
- The four dropped as yearly repeats: Fulton Financial three times (2017, 2018, 2019) and **GE on 2018-12-19**, a real second cut ($0.12 to $0.01) 358 days after its first. GE rose sharply in early 2019, which is general knowledge and not a computed return, so test 6 as proposed flatters the tuning years by one trade. The test is kept as proposed; the report prints the all-signal mean with it switched off.
- Depth of cut: 18 of 30% to 50%, 21 of 50% or more. `dv60`: median $37 million; 24 at $25 million or more, 10 at $100 million or more.
- Placebo pool on signal days: median 907 dividend payers, smallest 840; candidates in the signal's cell: median 56, 5th percentile 22, smallest 15; no fallback.
- **Against the researcher's look.** Its 41 events are those of its cleaned list whose 60-session window ended inside 2019. This card's rule reproduces **35 of the 41**. The six it drops: R.R. Donnelley, TEGNA, Delphi Technologies and Ashland (parents paying less after a spin-off), Amphenol (rounding) and LogMeIn (the end of a run of special payments, under the 0.5% floor). It adds four: Fulton 2016-11-30 and GE 2017-12-26 (the look dropped both by reading later years), and Nielsen and Fluor (late 2019, which the look could not measure).
- **The research agent's reading of the 39 names**, from memory and unchecked: real cuts 27 (Viacom, Potash, Diebold, Oceaneering, Columbia Property, Time, Mosaic, Mattel, GE, Waddell & Reed, WisdomTree, Dine Brands, Colony NorthStar, LaSalle Hotel, SCANA, Dean Foods, Owens & Minor, Pitney Bowes, L Brands, Kraft Heinz, CenturyLink, Tupperware, Lexington Realty, Senior Housing, Guess, Nielsen, Fluor); after a spin-off the file shows as a plain price fall, which no test here can see, 2 (Pentair, KAR); other 10 (Fulton and Ford: a lost payment; Columbia Banking and W.R. Berkley: extra payments that ended; Windstream, RLJ and Pebblebrook: a payment split by a merger; Antero Midstream: a merger of two share classes; Blackstone and Sturm Ruger: payers whose dividend varies). Check 3 replaces this reading with the headlines.
- Not counted: any event after 2019.

## What the data cannot show

- **Borrow.** No borrow history exists, so hard-to-borrow names cannot be told apart. Alpaca on 2026-12-20 marked 5,007 of about 14,500 listed US equities shortable, every one easy to borrow at no fee, and keeps no history of that flag. $5 and $10 million a day stand in for easy-to-borrow. These are long-listed dividend payers, the names most likely to have been lendable, which is the idea's one structural merit. The verdict must say that borrow history does not exist.
- **The announcement day**, and so the first weeks of any drift.
- **Suspensions.** A stopped dividend gives no signal; nor does a cut to a payment under 0.15% of the price.
- **What a step is.** A cash payment, a special payment under 3%, a payment the source lost or recorded wrongly, and a payment after a spin-off the file shows as a price fall all look alike. Alpaca's own dividend records carry the same faults (Ford 2017-01-18 shows $0.05 where $0.20 was paid) and no announcement dates, so they do not clean the list.
- **Sector and size matching**, as said under Placebo.
- **Why bars end** (a rename looks like a delisting), and what a holder received in a spin-off.
- **Financing**, recalls and the price test, as said under Fills and costs.
- **Securities of kind `unknown`** (3,071 of 13,908 rows): left out, some of them common stocks.
- **The tuning years.** Four years and 39 events, in a market that rose in three of them.
- **Scale** beyond $15,000, and anything after 2025.
- **Cleanliness.** The 2020-25 years of this price file were read on the short side by `acquirer-s4-registration-short`, `ipo-lockup-expiry-short` and `private-placement-notice-short`, and on the long side by the activist 13D trials, `insider-cluster-thin`, `ipo-quiet-period-runup` and 34 single-stock variants in test4. No rule on dividend changes has read them. The ledger holds 28 trials; this is the twenty-ninth, so nearly three lucky passes are expected among them.

## What stands against the idea (to be stated in the verdict)

- Entry is weeks after the announcement, because no announcement dates are on disk.
- The rule trades reductions only. The largest published effect is for dividends that were stopped.
- One study of 2020 (Pettenuzzo, Sabbatucci and Timmermann) finds that companies which suspended payouts recovered faster, and that companies which cut without stopping had large positive returns around the announcement. Shorts entered in 2020 sank `private-placement-notice-short`. The judged block will be weighted to 2020.
- 39 tuning events is thinner than each of three earlier samples that looked better than this and then reversed.
- The main later study finds the drift after a cut is the drift after bad earnings and nothing more. The project's Drift strategy already trades that from the long side.
- The first study found little sign that income holders leave, which is the mechanism this card states.
- By the studies' own figure, 11% over a year, a quarter's share is under 3% before costs of 1.6%: below the 2% mark.
- About three in ten tuning signals are not dividend cuts.
- The placebo cannot be matched on sector.
- The same prices were already read on both sides by earlier trials.
- Borrow history does not exist.

## Related earlier trials and how this differs

- `private-placement-notice-short` (2026-12-20, failed on 2020-25: -1.38 points a year, 64.5% of placebos, after +7.05 points and 100% of placebos in tuning): the same engine. That event is money raised privately; this one is a reduced payment to holders.
- `acquirer-s4-registration-short` (failed: -1.67 points a year, 53.5% of placebos) and `ipo-lockup-expiry-short` (met every return mark and failed on a trade count of 88 against a mark of 100 set before eligible events were counted): the other two short-side trials. This card's trade mark was set after the eligible events were counted.
- `guidance-rule-events` (2026-12-13, failed: -0.24 points a trade): a short after bad news in earnings releases. The nearest earlier test of slow reaction to bad news; it read release text, not dividends.
- The dividend-month idea of cycles 3 and 4 was a long calendar rule on payers and died on its tuning years. The cycle 1 report set special dividends aside. Lens D of cycle 10 looked at stopped dividends (112 events, nothing) and at buying after a cut (wrong sign). No dividend-change rule has been registered.
- `insider-cluster-thin` (failed; looked fine in tuning through slot luck): hence the all-signal condition in the tuning gate.
- A fail here closes the mechanism on dividends read from prices. It is not to be registered again with another hold, depth of cut, liquidity band, yield floor or cleaning rule, or with stopped dividends from the same source.

## Sources

Read as abstracts and search summaries on 2026-12-22; no paper was opened in full, so figures are as summarised.

- Michaely, Thaler and Womack, "Price Reactions to Dividend Initiations and Omissions: Overreaction or Drift?", Journal of Finance 50(2), 1995 (NBER working paper 4778): in the 12 months after the announcement, leaving out the event month, omitting companies return 11.0% less than the market and initiating ones 7.5% more; the drift after omissions is the stronger and more robust; buying initiations and shorting omissions paid in 22 of 25 years; the authors call it distinct from the drift after earnings surprises and find little evidence of a change in who holds the stock. https://www.nber.org/papers/w4778
- Liu, Szewczyk and Zantout, "Underreaction to Dividend Reductions and Omissions?", Journal of Finance 63(2), 2008: 2,337 reductions and omissions, 1927-1999; negative abnormal returns that last one year only; driven by the drift after earnings announcements; after controlling for earnings and for skewness, no compelling evidence of a separate drift. https://ideas.repec.org/a/bla/jfinan/v63y2008i2p987-1020.html
- Van Eaton, Review of Quantitative Finance and Accounting 12(2), 1999 (1971-1990): about -11% after decreases and -17% after omissions over the following year. https://ideas.repec.org/a/kap/rqfnac/v12y1999i2p113-33.html
- Pettenuzzo, Sabbatucci and Timmermann, "Dividend Suspensions and Cash Flows During the Covid-19 Pandemic" (CEPR discussion paper 14921, 2020): suspending companies had large negative returns around the announcement; companies that cut substantially without stopping had large positive ones. "Outlasting the Pandemic: Corporate Payout and Financing Decisions During Covid-19" (CEPR discussion paper 16145, 2021): suspensions of dividends and buybacks went with a faster recovery in the share price. https://econpapers.repec.org/RePEc:cpr:ceprdp:14921 and https://ideas.repec.org/p/cpr/ceprdp/16145.html
- Bulan, working paper on dividend omissions: about a quarter of omitting companies resumed payments within three years. https://people.brandeis.edu/~lbulan/divomit1.pdf
- The research file and its looks: `artifacts/quant-factory/cycle-10/lens-d-forced-sellers.md` (section 2), `cycle-10/lens-d/look_dividend_cuts.py`, `look_dividend_cuts_short.py`; this card's counts: `cycle-10/c10_dividend_cut_counts.py`.

What the sources imply for this card. The effect is measured from the announcement, over a year, in samples that end in 1999 or earlier, and is largest for stopped dividends. The one later study that looked for it apart from the earnings drift did not find it. No study was found that covers US stocks after 2000, enters at the ex-date, or splits by liquidity. This rule enters weeks late, holds a quarter, trades only reductions in liquid stocks, and is judged on years that begin with the 2020 wave, for which the one study points the other way. The 60-session hold rests on the studies' one-year window, not on a measured return. The honest prior is a fail.
