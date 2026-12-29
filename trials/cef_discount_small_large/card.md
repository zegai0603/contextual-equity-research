# cef_discount_small_large

Trial card, written 2026-12-17 before any run. Ledger name `cef-discount-small-large`, protocol `recent` (tune on 2016-01 to 2019-12; 2020-01 to 2025-12 is one block, read once; benchmark SPY bought and held over the same days), `max_variants=5`. It is rank 2 of the cycle 4 research plan (`artifacts/quant-factory/cycle-4-plan.md`) and the first trial under the `recent` protocol.

Read this first:

- **The published evidence is old, and the newest study of it is against.** Neal and Wheatley (1998, data 1933-93) and Swaminathan (1996) report that the discount on closed-end stock funds forecasts small stocks against large. Qiu and Welch (2004) find it worked only in Januaries and not at all after 1985. No test on US data after 2000 was found in eight searches. Nobody has published it as a monthly switch, long only, after costs.
- **This card changes the plan's first trial in one respect.** The plan averaged all funds. The papers use stock funds, and on the counts below three in four of the funds on disk are bond and municipal funds, whose discounts follow interest rates. The stock-fund reading and the all-fund reading disagree in 20 of the 48 tuning months. Variant 1 is therefore stock funds; the plan's all-fund form is variant 4. The 2-point threshold is dropped and the 1-point threshold kept once: the others would hold IWM in 3 to 7 of 48 tuning months (counts below), too few to tune or to judge.
- **Tuning can show almost nothing.** 48 months, in which variant 1 holds IWM in three stretches (January-October 2016, January 2017, November 2018-September 2019). The two trials that looked best on four tuning years (cards 1 and 5 of this factory) reversed in 2020-25. The tuning gate checks the plumbing and removes a rule that is plainly behind; it cannot show the effect exists.
- **The judged block can show little more.** IWM less SPY moves about 2.5 to 3 points a month (my figure, not measured here). Over 20 to 30 signal months the mean is known to about plus or minus 0.55 points, so the absolute mark of 0.5 points sits under one standard error. A pass would be weak evidence. That is why a pass leads at most to a no-orders shadow.
- **What the writer already knows.** The writer is a language model. It remembers that IWM trailed SPY by several points a year over 2020-25, that IWM led strongly from November 2020 to February 2021, and that fund discounts were very wide in March 2020 and wide again in 2022-23. It has not seen the reading's months after 2019. One strong stretch after March 2020 could carry the whole record; conditions b and c of the pass mark exist for that. For tuning it remembers that small stocks' lead in 2016 came mostly in November and December, months variant 1 does not flag, so it expects variant 1 may end in tuning. Nothing was changed for either memory.
- **Odds.** The plan put a pass at about 3%. After the searches I put it at 2 to 3%. The owner's instruction is to test ideas that meet the bar and let the gate decide. Nothing here may be bent to rescue it.
- **What a pass is worth:** $150 to $350 a year on $15,000 at the pass mark's own minimums (arithmetic under Fills and costs); the plan said about $100.

## Question

At each month-end, when the average discount of closed-end stock funds is wider than its own mean of the previous 24 months, does holding IWM for the next month, and SPY otherwise, beat SPY bought and held over the same days after 10 bps a side, and beat the same number of IWM months placed in other months?

## Why the recent window, and why older data does not apply

- IWM and SPY bars on disk start on 2016-01-04. No small-stock fund history before that is on disk.
- The mechanism needs individuals to be the main holders of small stocks. That was true in the published samples (1933-93). It is far less true now: index funds and institutions hold most of the Russell 2000 (from memory, not checked). If discounts say anything about small stocks today, it is a different effect from the one measured before 1993, and old data cannot confirm it.
- The one study that looked later (Qiu and Welch) found nothing after 1985. So older data argues against the idea, and only recent data can speak for it.
- Searched before: the discount file was read by this project for rules on the funds themselves (2001-15 and 2018-26, `cef-year-end-basket` on 2010-25, `cef-activist-13d`). Price-timing rules on the index were searched from 2018. As a signal for IWM against SPY, 2020-25 is unread. The verdict repeats this.
- The cycle 3 version of this idea (standard protocol, tune on 2000-09) was held for lack of prices and never registered. Nothing failed on the standard blocks is being registered again.

## Data

All read-only. Nothing is copied into git. `CEF` is `/data/contextual/artifacts/alpha-2026-11-14/structural/cef`.

| File | Holds | Runs to |
| --- | --- | --- |
| `CEF/px.parquet` | `date`, `sym`, `open`, `high`, `low`, `close` (as traded), `adj`, `div`, `vol`; 253 funds with a NAV to 2019; Yahoo, fetched 2026-11-14 | 2026: cut |
| `CEF/nav.parquet` | `date`, `sym`, `nav` (Yahoo's NAV tickers, `XADEX` for ADX) | 2026: cut |
| `CEF/spy.parquet` | `date`, `open`, `close`, `adj`, `div`; SPY from 2001 | 2026: cut |
| `test4/data/daily-2016-2025/SPY.parquet` through `common.benchmark(trial)` | daily bars from 2016-01-04, Alpaca `adjustment=all` | 2025-12-31 |
| `test4/data/daily-2016-2025/IWM.parquet` | the same for IWM | 2025-12-31 |

Loaders. No gated loader exists for the `CEF` files or for IWM. `run.py` has its own, and it must:

1. For each `CEF` file: scan, cast `date` to a date, keep only rows with `date <= trial.visible_end`, then collect. Nothing is parsed, pivoted or computed before that filter.
2. Assert, for every frame, that its latest date is `<= trial.visible_end` and that it holds no 2026 row.
3. Read IWM exactly as `common.benchmark` reads SPY (same folder, same New York day conversion, same filter on `trial.visible_end`), and assert the same.
4. Assert that the sessions of `CEF/spy.parquet` from 2016-01-04 equal the sessions of `common.benchmark(trial)`, and that IWM has a bar on each. They do to 2019-12-31 (1,006 sessions).
5. Use polars and numpy only. pandas is not needed.

Nothing in `trials/cef_discount_small_large/` or anywhere else opens rows after the trial's visible end by any other means.

**Sessions** are the dates of `CEF/spy.parquet` (needed back to 2012 for the reading), which equal the benchmark's from 2016.

**Prices are dividend-adjusted.** The index folder's manifest says `adjustment: all`, and the numbers agree: SPY's first close in the file is 170.68 on 2016-01-04, against a quoted price near 201 that day; IWM's is 95.99 against about 110. Returns therefore include dividends. Share counts are sized on these adjusted closes (see Account size).

## Rule

Everything below is the default (variant 1). A variant changes only what its line says.

### The reading

- **Reading session:** the third-last session of each month.
- **Why the third-last.** A fund's NAV for a day is published that evening. The reading uses closes and NAVs dated the reading session, so all of it is public before the next session opens, and the order is placed two sessions later. One session would do; the second is a margin for funds that report a day late, because the file shows the date a NAV is for and not the date it was published. On the counts below the choice of day changes one or two months in 48.
- **A fund's discount on a session** = `close / nav - 1`, both dated that session, `close` as traded. Dropped when `nav <= 0`, when the result is at or below -60% or at or above +100%, or when either value is missing. No value is carried forward.
- **Seasoned:** the fund has a discount on at least 252 sessions up to and including the reading session. A new fund lists at a premium and slides to a discount; this keeps that slide out of the average.
- **Stock fund, point in time.** Over the 252 sessions ending at the reading session, take the fund's daily NAV change (between consecutive sessions, both NAVs present; changes of 25% or more either way dropped) and SPY's daily change from `CEF/spy.parquet` `adj`. With at least 200 sessions where both exist, the slope of the fund's change on SPY's is its beta. A stock fund has a beta of 0.5 or more. This uses nothing after the reading session and no fund names. To 2019 it selects 71 to 97 funds: equity, covered-call, sector, convertible and some single-country funds; bond, municipal, loan and preferred funds fall below it.
- **Average discount** `D(m)` = the equal-weighted mean, in percentage points, of the discounts on month `m`'s reading session of all seasoned stock funds.
- **The reading** `R(m) = D(m) - mean(D(m-24) ... D(m-1))`. The current month is not in the mean. A month with fewer than 24 earlier values has no reading (none occurs from December 2015).
- **Signal:** `R(m) < 0`, the discount is wider than its own two-year mean.

### Entry, exit, sizing

- **One slot.** The whole account is in IWM or in SPY, never both, never cash by rule.
- **At the close of month `m`'s last session:** if the signal is on, the account holds IWM for the next month; if not, SPY. When the holding does not change, nothing is traded. When it changes, all shares of the one are sold and whole shares of the other are bought with the proceeds and any cash, at the same close.
- **Exit:** the same decision a month later. No stop, no target.
- **Sizing:** $15,000 at the start. Whole shares, rounded down, at the close traded. The remainder is cash at no interest until the next switch.
- **Order prices:** marketable limit orders in the session's last minutes, limit 0.1% through the last price, modelled as a fill at the close with 10 bps a side on the value traded. `limit_fills` (resting limits in thin stocks, 5% of the day's volume) does not apply: to 2019 the smallest day's trading was $686 million in IWM and $6.0 billion in SPY, against a $15,000 order.
- **Universe filter:** none beyond the two funds. The closed-end funds are read, never held.
- **Bars end while held:** IWM and SPY do not end. A missing bar on a needed session stops the run. At the last visible close the position is marked at that close and no sale is charged, in the rule, the placebos and the benchmark alike. A reading that sets a holding outside the visible data is ignored.
- **Windows.** Tuning: every account starts with $15,000 at the close of 2016-01-04 (the first bar) holding what the December 2015 reading says, and runs to the close of 2019-12-31: 48 holding months, the first short by one session. Judged: $15,000 at the close of 2019-12-31, holding what the December 2019 reading says, to the close of 2025-12-31: 72 holding months.
- **Kill rule, cash limit, slots, pre-report entry block, entry fills 0.3-0.7% above the open (AGENTS.md):** skipped. They belong to the single-stock layers; an index fund has no report date, the measured open fills are for single stocks, and this account trades at the close. The verdict repeats that these were skipped.

## Tuning variants

Five, all listed now. Two universes, two lengths of the mean, one threshold.

- **All funds:** every seasoned fund, whatever its beta (238 to 248 funds to 2019).
- **12-month mean:** `R(m) = D(m) - mean(D(m-12) ... D(m-1))`.
- **Wider by 1 point:** signal when `R(m) <= -1`.

1. Stock funds, 24-month mean, any amount wider. The literature's measure (the discount on stock funds, read as a level against its own past) in the plan's rule.
2. Stock funds, 12-month mean, any amount wider.
3. Stock funds, 24-month mean, wider by 1 point.
4. All funds, 24-month mean, any amount wider. The plan's first trial.
5. All funds, 12-month mean, any amount wider.

**Tuning data:** the close of 2016-01-04 to the close of 2019-12-31, in two halves: holding months of 2016-17 and of 2018-19.

**Score:** account excess over SPY over the whole window (definition under Benchmark and idle cash), after costs.

**Eligible** means all three: account excess above zero; `placebo_share` (as defined under Placebo, the smaller of the two shares) of at least 70%; at least 10 signal months in at least 2 runs. A run is a stretch of consecutive signal months.

**Choice, fixed now.** Variant 1 if it is eligible. A challenger replaces it only if it is eligible and strictly ahead of variant 1 in each half's account excess and in the placebo share; among such challengers the highest score, then the lowest number. If variant 1 is not eligible, the eligible variant with the highest score, then the lowest number. Every variant is logged with `Trial.tune`.

What is already known, so nobody takes this for a blind choice:

- The research agent looked once at 2016-19 for the all-fund form (the mean including the current month, read on the last session): 16 signal months, IWM 0.39 points ahead of SPY the next month (t 0.7), 0.27 behind after the other months. Variants 4 and 5 are close to that look. No return has been read for the stock-fund reading.
- The writer's memory of 2016-19 is stated at the top.
- With five variants on 48 months and three or four runs each, one clearing the gate by luck is likely enough (my guess: one time in three) that the gate proves little.

## Tuning gate

The trial is judged only if the chosen variant is eligible as defined above: on 2016-19 and after costs it beats SPY bought and held over the same days and at least 70% of its placebos, with at least 10 signal months in 2 runs. Otherwise it ends in tuning: nothing is frozen, no row after 2019 is read, and the status doc records "ended in tuning".

**What the gate can show:** that the loaders cut where they should, that the engine, the placebos and the counts below reproduce, and that the rule was not plainly behind. **What it cannot show:** that the effect exists, which variant is better, or anything about 2020-25. Sixteen to twenty-two signal months in three stretches are three observations, not twenty.

## Pass mark

Fixed now, for the frozen variant, over 2020-2025 (72 holding months), after 10 bps a side. The judge stage calls `freeze` once, reloads every frame with the new `visible_end` (2025-12-31; the `CEF` files are cut there and asserted), computes the record once and calls `record` once. The frozen dictionary holds every number of the rule: universe, beta floor and window, seasoning, reading session, months in the mean, threshold, cost, account size, the marks below, placebo counts, strata and seeds.

- `excess` = account excess over SPY bought and held over the same days, points a year.
- `placebo_share` = the smaller of the two placebo shares defined under Placebo.
- `extra_ok` = all of:
  - a. **The absolute mark:** over the signal months, the mean of (IWM's return less SPY's over the holding month, close to close, dividends in, before costs) is **at least 0.5 points**. IWM has trailed SPY by a few tenths of a point a month in recent years (from memory), so a signal worth having must more than reverse that.
  - b. **Enough months, in enough stretches:** at least **15** signal months, in at least **3** runs.
  - c. **Not one episode:** with the best run removed (the run whose summed IWM-less-SPY is largest), the mean over the remaining signal months is above zero.
  - d. **Not the January effect:** the mean over signal months other than those held in January is above zero. Qiu and Welch find the published effect only in Januaries, and the year-end rebound in small stocks already failed here (`small-loser-year-end`).
- **Pass:** `excess` above zero, `placebo_share` of 90% or more, `extra_ok`. **Shadow candidate:** the same with 70% to 90%. Anything else fails.
- **Ceiling:** a pass and a shadow candidate lead to the same next step, a forward no-orders shadow. No paper order follows from this trial without the owner's word.

Register with:

```
Trial.register(
    "cef-discount-small-large", LEDGER, protocol="recent", max_variants=5,
    question="At each month-end, when the average discount of closed-end stock funds is wider than its own mean of the previous 24 months, does holding IWM for the next month (SPY otherwise) beat SPY bought and held over the same days after 10 bps a side?",
    benchmark="SPY bought and held over the same days, dividends counted, $15,000 in whole shares; IWM bought and held printed beside",
    pass_mark="2020-2025, 10 bps a side: account excess over SPY > 0 and above >= 90% of placebos (the smaller of two shares: 200 accounts with the same number of IWM months matched on the market's prior month, 200 with the rule's own runs moved) = pass, >= 70% = shadow candidate; needs IWM >= 0.5 pts a month ahead of SPY in signal months, >= 15 signal months in >= 3 runs, ahead with the best run removed, ahead outside January. Ceiling: a no-orders shadow",
)
```

## Benchmark and idle cash

- **Benchmark:** SPY bought and held over the same days, dividends counted: $15,000 at the window's first close, whole shares, 10 bps on the purchase, never traded again.
- **Idle cash:** there is none by rule. In every month without a signal the account holds SPY, which is the benchmark itself, so the account cannot trail merely for sitting out. The account differs from the benchmark only in signal months and by the cost of switching. The only cash is the whole-share remainder: under one share's worth, at no interest, in the rule, the placebos and the benchmark alike.
- **Account excess** = the rule's yearly compound return less SPY's, in points a year, from the window's first close to its last. The tuning halves are read off the same two accounts.
- **Trade excess**, printed beside it: for every signal month, IWM's return less SPY's over the holding month. Report the mean, median, share above zero and worst, before costs and with each run's 0.4% of switching cost (two sides in, two sides out) spread over its months; by run, by year, and for January and other months apart.
- **Printed beside the result:** IWM bought and held (the headwind every IWM month starts with); the result at no cost and at 20 bps a side; the result with fractional shares; the number of switches; the share of months in IWM. No deposits are assumed, so there is no "SPY with the same deposits" row.

## Placebo

**The traps, thought through before fixing it.**

- **Wide discounts follow market falls.** A fund's price falls faster than its NAV in a sell-off. To 2019 the reading moves with SPY's return over the 21 sessions before it (correlation 0.25 for stock funds, 0.37 for all funds), and variant 1 flags 10 of the 16 months with the weakest prior market against 4 of the middle 16. So the rule may only be "buy small stocks after a fall". A placebo of random months would not show that.
- **Signal months come in runs.** IWM's lead or lag against SPY also comes in stretches. A rule that caught one stretch looks better against scattered random months than it should. Scattered months also switch far more often and pay more.

Two placebos, through the same engine, prices and whole-share sizing. The recorded `placebo_share` is the **smaller** of the two shares. Each share is the fraction of its 200 accounts whose account excess over the same window is below the rule's, a tie counting half.

1. **Matched on the market's prior month** (seeds 1000-1199). Sort the window's holding months into thirds by SPY's return over the 21 sessions ending at each month's reading session (24 months a third when judged, 16 in tuning; ties to the earlier month). Each account holds IWM in as many months of each third as the rule does, drawn at random within the third, and SPY otherwise. So only the choice of month within a market state is random. It pays, each month, the fraction of its value the rule paid that month, and nothing for its own switches, so that scattered months are not beaten on costs alone. If fewer than 2,000 distinct accounts exist, all of them are run in place of the 200 draws.
2. **The rule's own runs, moved** (seeds 2000-2199). Each account holds IWM in runs of the rule's own lengths, in random order, placed at random among the window's months with at least one SPY month between runs. Same number of IWM months, same number of switches, own costs. Not matched on the market's state.

What these cannot do: with a handful of runs, the second placebo is coarse; and neither tells a discount signal from any other slow variable that happened to be low in the same months. The descriptions below are for that. AGENTS.md's placebo of random same-day stocks does not apply as written: the choice is between two funds.

Descriptions that enter nothing:

- **The market's fall in place of the discount:** IWM in the same number of months, those with the lowest prior 21-session SPY return. If this does as well, the discount adds nothing to "buy small stocks after a fall", and the verdict must say so.
- **Small stocks' own lag in place of the discount:** IWM in the same number of months, those where IWM trailed SPY most over the prior 21 sessions.
- **The mirror:** IWM when the discount is narrower than its mean, SPY when wider.
- **The other universe:** the all-fund reading if a stock-fund variant is frozen, and the reverse; and the reading from funds with a beta under 0.5 alone.
- **The reading taken on the last, second-last and fifth-last session.**
- Trade excess by run, and January against other months.

## Paired histories

40 for the frozen variant when judged and for the chosen variant in tuning, seeds 0 to 39. Each history draws:

- for each trading day, one cost figure between 2 and 18 bps a side (uniform), used by every account that trades at that close;
- for each month's reading: the third-last session (3 in 5), the second-last (1 in 5) or the fifth-last (1 in 5);
- for each month-end trade: at the fixed close (4 in 5) or one session later (1 in 5), which stands for a close pass that did not run. The last visible month always acts at the fixed close;
- once per history: a beta floor of 0.4, 0.5 or 0.6 (stock-fund variants only);
- once per history: a random 80% of the funds, the rest left out for the whole history. This shows how much the reading depends on which funds are in the file, which matters because the dead ones are missing.

Each rule history is paired with SPY and with one account of the first placebo (seed 1000 + history seed, matched on that history's own signal months) on the same draws. Report the median and worst account excess, the share of histories ahead of SPY and the share ahead of their paired placebo. These do not enter the ledger record.

## Fills and costs

- **Judged case: 10 bps a side** on the value traded. A switch sells one fund and buys the other: 0.2% of the account.
- **Turnover, from the counts below:** variant 1 switches 5 times in the four tuning years, about 0.25 points a year. Costs do not decide this trial.
- **Arithmetic.** 20 to 30 signal months at the absolute mark of 0.5 points are 10 to 15 points over six years before costs, about 1.7 to 2.5 points a year, less about 0.25 for switching: $210 to $340 a year on $15,000. At the minimum of 15 months it is about 1 point a year, $150.
- The fill is the day's closing print of the adjusted series.

## Account size

$15,000, all in one fund, whole shares. Share counts are sized on dividend-adjusted closes, which are below the price quoted on the day (SPY by about 15% in 2016, less each year after). A real share cost more, so the real remainder differs; the effect is bounded by one share's worth of cash. The result with fractional shares is printed beside. Dividends are inside the return series and stay in the position.

## Counts on data to 2019 (no returns)

Counted with a throwaway trial in a temp ledger (`protocol="recent"`), every file cut at 2019-12-31 before anything was computed (`artifacts/quant-factory/cef_discount_small_large/counts.py`, `counts2.py`). Nothing sets IWM against SPY.

- Funds with a discount on the reading session, seasoned: 238 (December 2015) to 248 (December 2019). Every one had a NAV dated the reading session.
- Stock funds by the beta rule: 87 in December 2015, 97 at the most (2016-17), 71 at the least (July 2019). From one month to the next at least 93% stay (median 99%). Funds with a beta of 0.4 or more: 84 to 109; of 0.6 or more: 64 to 91 (before the seasoning test).
- Average discount at the readings from December 2015 to November 2019: stock funds -11.1% to -3.3%; all funds -9.4% to -2.8%. The reading ranges from -4.8 to +4.3 points (stock funds).
- The stock-fund and all-fund signals agree in 28 of 48 months (correlation of the readings 0.57). The all-fund reading is the bond funds' (correlation 0.96 with a bond-name subset): it was on for most of 2018, when rates rose.

| Variant | Signal months of 48 | Runs | Switches | Held in January | By holding year 2016 / 17 / 18 / 19 |
| --- | --- | --- | --- | --- | --- |
| 1. Stock, 24 months, any | 22 | 3 | 5 | 3 | 10 / 1 / 2 / 9 |
| 2. Stock, 12 months, any | 13 | 3 | 5 | 3 | 4 / 1 / 2 / 6 |
| 3. Stock, 24 months, 1 point | 11 | 3 | 5 | 2 | 5 / 0 / 2 / 4 |
| 4. All, 24 months, any | 18 | 3 | 5 | 2 | 3 / 0 / 10 / 5 |
| 5. All, 12 months, any | 17 | 4 | 7 | 4 | 3 / 2 / 11 / 1 |

- Left out, for the record: stock funds at 2 points with a 24-month mean 6 months in 2 runs; stock funds at 1 point with a 12-month mean 7; all funds at 1 point 7 to 8; all funds at 2 points 3 to 4.
- Variant 1's stretches: January to October 2016, January 2017, November 2018 to September 2019. Its signal months split 11 and 11 between the tuning halves; variant 4's split 3 and 15. Every variant starts the tuning window in IWM.
- The reading day (counted on the all-fund reading): the signal is the same in 47 of 48 months read on the second-last session, 46 on the last, 46 on the fifth-last.
- Signal months by third of SPY's prior 21-session return: variant 1 weakest 10 of 16, middle 4, strongest 8; variant 4: 8, 4, 6.
- Seasoning changes no signal month for the all-fund reading.

## What the data cannot show

- **Dead funds.** The file holds the funds listed in 2026. Funds that were liquidated, merged or turned into open-end funds are missing. Two effects, in opposite directions. Before its end, such a fund often traded at one of the widest discounts, which is why it was wound up; without it the survivors' average is too narrow in those months. In its last months its discount closed towards zero; without it the survivors' average stays wider than the real one, so the reading may say "wider than usual" for longer than it was. The reading is a difference from its own two-year mean, which removes a constant bias but not one that drifts, and wind-ups cluster after wide-discount years. The 80% draw in the paired histories shows how much the fund list matters, not the direction of the bias. The file cannot settle it.
- **NAVs as first published.** The file is a 2026 download dated by the day a NAV is for. Late or restated NAVs cannot be seen; the two-session lag is the allowance.
- **Which funds are stock funds.** The beta rule lets in some single-country and convertible funds and moves a fund in or out when its beta crosses 0.5. Lee, Shleifer and Thaler used domestic stock funds weighted by value (from memory); this is an equal-weighted stand-in.
- **Tuning and judging both.** Three stretches in tuning; perhaps four to eight when judged. Neither can tell 0.5 points a month from zero with any confidence.
- **Why a result came out as it did.** A lead in signal months may be the market's rebound after a fall, a rate cycle, or one stretch such as late 2020. The placebos and descriptions narrow that; they do not settle it.
- **Prices as traded.** Adjusted closes, not the prices of the day; no intraday or closing-auction detail.
- **Cleanliness.** The discount file was read here for rules on the funds over 2018-26 and on 2010-25. The writer knows roughly how IWM and SPY did in 2020-25 and when discounts were wide. Index timing was searched from 2018, though by price rules, not by this signal.
- **Luck.** The ledger holds 23 trials; this is the 24th. About one in ten would pass the placebo mark by luck.
- Anything after 2025.

## Related earlier trials and how this differs

- `cef-year-end-basket` (2026-12-07, **passed**), `cef-activist-13d` (**failed**) and the 2026-11-14 discount-reversion run: rules that buy the closed-end funds themselves. This card never holds a fund; it reads their average discount to choose between two index funds.
- `small-loser-year-end` (**failed**): the January rebound in small losing stocks. The published discount effect sits in Januaries (Qiu and Welch), so condition d of the pass mark keeps this card from passing on the same thing.
- `small-cap-quality-screen`, `small-cap-activist-13d`, `insider-cluster-thin` (all **failed**) and test4's 34 small-cap variants: stock picking inside small caps. This card picks no stock.
- `overlay-fear-index` (**dead**), `overlay-economy-signals` (**failed**) and `leveraged-fund-creation` (**dead**): outside signals used to time the whole market on the overlay. This card never leaves the market; it switches between small and large. It is still a sentiment reading used for timing, so the verdict must say that three trials of that family are dead or failed.
- `sector-fund-redemption` (**failed**): a monthly switch among index funds on fund-share data.
- The cycle 3 plan's version of this idea was held for lack of prices before 2016 and never registered. No trial of fund discounts as a signal for small against large stocks is in the ledger or the status doc.

## Sources

Opened and read:

- Doukas and Milonas, "Investor Sentiment and the Closed-end Fund Puzzle: Out-of-sample Evidence", European Financial Management 10(2), 2004, abstract page. In a market the authors call more open to sentiment than the US, changes in discounts do not move stock returns. https://ideas.repec.org/a/bla/eufman/v10y2004i2p235-266.html

From abstracts or search summaries; full text not opened (the NBER copies returned 403):

- Neal and Wheatley, "Do Measures of Investor Sentiment Predict Returns?", JFQA 33(4), 1998, 523-547. Data 1933-93: the level of fund discounts and net mutual fund redemptions predict the size premium; the odd-lot ratio does not. The horizon was not confirmed. https://ideas.repec.org/a/cup/jfinqa/v33y1998i04p523-547_00.html
- Swaminathan, "Time-Varying Expected Small Firm Returns and Closed-End Fund Discounts", Review of Financial Studies 9(3), 1996, 845-887. Discounts forecast small-firm returns, independently of the dividend yield and the default and term spreads; the author reads this as a rational effect tied to expected earnings growth, not sentiment. The horizon was not confirmed. https://ideas.repec.org/a/oup/rfinst/v9y1996i3p845-87.html
- Qiu and Welch, "Investor Sentiment Measures", NBER working paper 10794, 2004. The discount explains small-stock returns only in Januaries even in the original sample, and not after 1985; it does not move with a direct survey of investors, while consumer confidence does. https://www.nber.org/papers/w10794
- Lee, Shleifer and Thaler, "Investor Sentiment and the Closed-End Fund Puzzle", Journal of Finance, 1991. Discounts narrow in the months small stocks do well, because individuals hold both. This is a same-month relation, not a forecast. https://www.nber.org/papers/w3465

From memory, not checked:

- Chen, Kan and Miller (Journal of Finance, 1993): the link between discounts and small-stock returns is weaker than Lee, Shleifer and Thaler claimed.
- Lee, Shleifer and Thaler's index: about 20 domestic stock funds, weighted by value.
- Institutions and index funds hold most of the Russell 2000 today.

What the sources imply for this card. The measure is the discount on stock funds, which fixes variant 1's universe. No source gives a one-month horizon or a threshold; the papers run regressions on the level, so "wider than its own two-year mean" is this card's translation and the 12-month mean and the 1-point threshold have no published support. On decay: the one later study finds nothing after 1985 and nothing outside January. Nobody has tested it on US data since 2000, with index funds, or after costs. The honest prior is no effect.
