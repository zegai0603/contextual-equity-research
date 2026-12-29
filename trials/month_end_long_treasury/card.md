# month_end_long_treasury

Trial card, written 2026-12-17 before any run. Ledger name `month-end-long-treasury`, protocol `standard` (tune on data to 2009-12-31; then 2010-12, 2013-15, 2016-18, 2019-21 and 2022-25 open one block at a time), `max_variants=12`. It is rank 1 of the cycle 2 research plan (`artifacts/quant-factory/cycle-2-plan.md`).

Read this first:

- **No block is clean in the wider sense.** The source paper's sample is 1990-2018, so 2010-18 is inside it; blogs have read TLT's month-ends to 2025. Only 2019-25 is after publication, and that part has its own condition in the pass mark. This project has never read bond returns by day of the month after 2009.
- **Losing years are normal.** A long bond moves about 1.6% over three sessions against a published mean of 0.45%. In a 3x fund that is about 4.8% a month-end on the sixth.
- **What a pass is worth:** roughly $150-270 a year on the account at the published size, $75 a year at the pass mark's floor. A pass leads at most to a forward no-orders shadow first. Changing the live overlay is the owner's decision.
- **Odds.** The plan put a pass at about 35%. With the six conditions fixed below I put it nearer 25%.

## Question

Long Treasuries have earned most of their return in the last sessions of each month. If the overlay's bond sixth is moved from the 7-10 year Treasury fund (IEF) into a long-Treasury fund for the month's last K sessions and back at the month's last close, does the sixth end ahead of the sixth left in IEF all the time, after 10 bps a side on four trades a month, and ahead of the same swap done on other days of the same months?

## Data

All read-only, in the main checkout's `artifacts/`. Nothing is copied into git.

| File | Holds | Runs to |
| --- | --- | --- |
| `diversifier-2026-11-27/data/DGS10.csv` | FRED 10-year constant-maturity yield, percent, daily | 2026-11: cut |
| `quant-factory/cycle-2/DGS30.csv` | FRED 30-year yield, from 1977-02-15 | 2025-12-31 |
| `quant-factory/cycle-2/DGS20.csv` | FRED 20-year yield (no values 1987-01 to 1993-09) | 2025-12-31 |
| `beat-spy-2026-11-08/data/french/F-F_Research_Data_Factors_daily.csv` | `Mkt-RF`, `RF`, daily percent; its dates are the NYSE sessions | 2026: cut |
| `beat-spy-2026-11-08/data/etf.pkl` | pickled dict of pandas frames `open`, `high`, `low`, `close`; IEF, TLT, TMF, SPY among the columns; 2016-01-04 on | 2026-11-06: cut |

No gated loader exists for these. `run.py` has its own, and it must:

1. For each CSV, keep only rows whose date string is `<= trial.visible_end` **before** any value is parsed. An empty value or `.` is "no observation".
2. Assert that the latest date in every frame is `<= trial.visible_end` and that no frame holds a 2026 row.
3. Not open `etf.pkl` at all while `trial.visible_end` is before 2018-12-31 (tuning and the first two blocks). When it is opened, the first statement after `pd.read_pickle` keeps only the `close` frame's columns IEF, TLT, TMF and SPY, sliced with `.loc[:visible_end]` on a sorted index, and drops the rest; nothing is printed or computed before that, and the assertion of point 2 follows.
4. Fail loudly if a yield is outside 0-20%, or if a fund close is missing on a session the real-fund check trades.

Nothing in `trials/month_end_long_treasury/` or anywhere else opens rows after the trial's visible end by any other means.

**The 30-year file between 2002-02-19 and 2006-02-08.** Treasury published no 30-year constant-maturity yield in that stretch, yet the file as downloaded has a value on every day of it. I checked what they are on the rows to 2009 (levels only). They are not the same series: against the 20-year yield the file's value jumps +14 bps on 2002-02-19 and -13 bps on 2006-02-09, days when the 20-year itself moved 3 bps. The levels fit the proxies Treasury published instead (the average yield of bonds with 25 years or more left, then from 2004-06-01 the 20-year yield plus an "extrapolation factor"). A seam of 14 bps is a false one-day move of about 2% in a 30-year bond. So the stretch is not used: on the sessions from 2002-02-19 to 2006-02-09 inclusive the long bond is priced from `DGS20` as a 20-year bond, with both of the day's yields taken from `DGS20`. That stretch is tuning data only; every judged block uses `DGS30` throughout. The tuning output prints the 2000-09 result with the file's own values beside it, as a description.

## Pricing before real funds exist

No real fund prices are on disk before 2016, so the judged record for the whole of 1990-2025 is priced from yields, one way throughout. Real funds are a second record for 2016-25 (see Pass mark, condition d).

- **Sessions** are the dates of the French file. A session with no yield (Columbus Day, Veterans Day, a few others: 45 of 5,043 sessions in 1990-2009) keeps the previous yield, so it earns carry only. A yield on a day that is not a session is ignored.
- **A bond's return on session t**, with s the previous session, d the calendar days between them, y the yield as a decimal and n twice the maturity in years (the formula of `artifacts/month-end-flows-2026-12-14/flows.py`):
  `r = y_s / y_t * (1 - (1 + y_t/2)^-n) + (1 + y_t/2)^-n - 1 + y_s * d / 365.25`
- **10-year stand-in (for IEF):** `DGS10`, n = 20. No fee.
- **Long-bond stand-in (for TLT, the "1x" fund):** `DGS30`, n = 60, with the `DGS20` stretch above (n = 40). No fee: IEF and TLT both charge 0.15% a year, so it cancels.
- **3x stand-in (for TMF):** `3 * r_long - 2 * (RF_t + 0.005/252) - 0.01/252` each session: three times the long bond's daily return, the bill rate plus 0.5% a year on the borrowed two parts, and a 1% yearly fee.
- **Stocks** (for the condition and for the row printed beside): `Mkt-RF + RF`, a substitute for SPY, which does not exist on disk before 2016.

This pricing cannot be checked against real funds now: the first real fund row is 2016-01-04, after the visible end. The check happens inside the judge stage, once each as the 2016-18, 2019-21 and 2022-25 blocks open, on the months visible then: for each pair (10-year stand-in and IEF, long-bond stand-in and TLT, 3x stand-in and TMF) print the yearly return of both, the correlation of daily returns, the correlation of the returns over the rule's windows, and the mean difference over those windows. These are descriptions; condition d of the pass mark is what binds.

**Are the fund closes dividend-adjusted?** The script that built the pickle (`beat-spy-2026-11-08/fetch_etf.py`) asked for bars with `adjustment=all`, described in the fetcher as dividend- and split-adjusted. I did not open the pickle (all its rows are after the visible end). The judge stage confirms it when the 2016-18 block opens, before computing anything from it: IEF and TLT ended 2015 near $106 and $121 a share (from memory of public quotes); a series adjusted backwards for ten years of monthly distributions starts roughly 15-25% below that. If the first closes are within 2% of the raw quotes the file is unadjusted, condition d cannot be computed from it, and the stage stops and reports instead. It matters: bond funds pay monthly and TMF quarterly, sometimes inside the window.

## Rule

Everything below is the default (variant 1). A variant changes only what its line says.

- **Account modelled:** the bond sixth alone, $2,500, standing by itself. It holds one fund at a time, all of it.
- **Window:** the month's last K sessions, K = 3. With the month's sessions numbered 1 to N, the window is sessions N-K+1 to N.
- **Entry:** at the close of session N-K (the close before the window): sell the 10-year fund, buy the long fund with all of the proceeds.
- **Exit:** at the close of session N (the month's last): sell the long fund, buy the 10-year fund.
- **Long fund:** the 3x long-Treasury fund (TMF; its stand-in before real funds).
- **Condition:** none; the swap is done every month.
- **Every other session** the sixth sits in the 10-year fund, as the live account's does.
- **Calendar known in advance.** The window is counted on the calendar as scheduled at the entry close. One month-end since 1990 changed without notice: the exchange was shut on 2012-10-29 and 2012-10-30 by a storm. For October 2012 those two days count as sessions when counting back: K = 5 enters at the close of 2012-10-24, K = 3 at the close of 2012-10-26, and K = 2 (entry due on the 29th, which never traded) makes no swap that month. The closure of 1994-04-27 was announced days ahead, so the file's own sessions are right there.
- **Sizing:** the whole sixth at each swap. Whole shares: see Account size.
- **Slots, universe filter:** none. Three named funds; nothing is selected. The condition of variants 7-12 uses only returns through the entry close.
- **Order prices:** marketable limit orders in the last minutes of the session, 0.1% through the last price, modelled as a fill at the close less 10 bps a side. `limit_fills` (resting limits in thin stocks, 5% of the day's volume) does not apply: these funds trade hundreds of millions of dollars a day against $2,500.
- **Bars end while held:** the stand-ins have no bars; a missing yield on a held session is carried forward. A missing real-fund close on a trade day stops the run (none is expected).
- **Kill rule, cash limit, pre-report entry block, entry fills 0.3-0.7% above the open (AGENTS.md):** skipped. The overlay's stop acts on the mix account's equity, which this engine does not hold; a fund has no report date; the measured open fills are for single stocks at the open, and this rule trades funds at the close. The verdict repeats that these were skipped.

## Tuning variants

Twelve, all listed now: K (2, 3 or 5 sessions) x long fund (3x or 1x) x when (always, or only when stocks are ahead).

"Stocks ahead" means: at the entry close, the stock market's return since the previous month's last close is above the 10-year stand-in's over the same sessions. In such months fixed-mix funds must sell stocks and buy bonds. Counted on data to 2009: 133 to 139 of the 240 months, depending on K.

1. K3, 3x, always. The literature default: Hartley and Schwarz's headline window, in the leveraged fund the plan's arithmetic needs.
2. K2, 3x, always. The last two sessions carry most of the published effect.
3. K5, 3x, always.
4. K3, 1x, always.
5. K2, 1x, always.
6. K5, 1x, always.
7. K3, 3x, stocks ahead.
8. K2, 3x, stocks ahead.
9. K5, 3x, stocks ahead.
10. K3, 1x, stocks ahead.
11. K2, 1x, stocks ahead.
12. K5, 1x, stocks ahead.

The 1x variants cannot reach the pass mark's 3 points a year at 10 bps a side by arithmetic (published gain over the 10-year about 0.22% a month-end against 0.40% of costs). They stay in the list to show whether the effect is in the bond or only in the leverage, and they are read at 2 bps beside.

**Tuning data:** the 240 month-ends of 1990-2009, in two periods, 1990-99 and 2000-09. **October 2001 is left out of every score** (no swap that month): on its last session Treasury announced the end of 30-year issuance and the 30-year yield fell 33 bps in a day (5.22% to 4.89% in the file), an event of that bond and not a month-end flow. In a 3x fund it alone is worth more than a point a year over the decade. Each variant is printed with it included, beside.

**Score** of a variant: the lower of its two periods' account excess (definition under Benchmark and idle cash), after 10 bps a side.

**Eligible** means all of:

- account excess above zero in each period;
- pooled over 1990-2009, account excess of at least 3 points a year and above at least 70% of its 200 placebos;
- worst drop of the sixth no more than 18 points deeper than the benchmark's in each period;
- a neighbour (same fund and condition, K one step away: 2-3 or 3-5) also has account excess above zero in both periods.

**Choice, fixed now.** Variant 1 if it is eligible. A challenger replaces it only if it is eligible and ahead of variant 1 in both periods' account excess and in the pooled placebo share; among such challengers the highest score, then the lowest number. If variant 1 is not eligible, the eligible variant with the highest score, then the lowest number. Every variant is logged with `Trial.tune`.

What is already known, so nobody takes this for a blind choice. The research agent's check on tuning data (10-year bond from `DGS10`, to 2009): last 3 sessions +21.0 bps in 1990-99 and +24.8 bps in 2000-09 (t about 3 each), other days about 2 bps a day. The paper's own tables cover 1990-2009. Data to 2009 is development data for every trial; that is why the choice rule, the costs and the marks are fixed here first.

## Tuning gate

The trial is judged only if the chosen variant is eligible as defined above: on the data to 2009 and after costs it beats the sixth held in the 10-year stand-in all the time in both periods, by at least 3 points a year pooled, and beats at least 70% of its placebos. The stock market's return over the same days is printed beside. Otherwise it ends in tuning: nothing is frozen, no row after 2009 is read, and the status doc records "ended in tuning".

## Pass mark

Fixed now, for the frozen variant, over 2010-2025 (192 month-ends), after 10 bps a side. The judge stage loops over the five blocks in order with the same frozen parameters: `freeze`, reload every frame with the new `visible_end`, compute the record over the window `freeze` returns (2010-01-01 to the newest block's end), `record`, and stop if a record comes back `dead`. The verdict is the last record. The frozen dictionary holds every number of the rule: K, fund, condition, cost, financing spread, fee, placebo count and seeds.

- `excess` = account excess of the sixth over the sixth always in the 10-year stand-in, points a year.
- `placebo_share` = the share of the 200 placebo accounts whose account excess over the same window is below the rule's.
- `extra_ok` = all of the following. It decides only at the last block; on earlier blocks it is computed on what is visible and recorded.
  - a. `excess` of **at least 3 points a year** (0.5 points on the overlay half, the mark the month-end stock tilt was held to).
  - b. Ahead of the benchmark in **at least 3 of the 5 blocks**, each block taken alone.
  - c. The mean trade excess after costs over the month-ends of **2019-2025** is above zero: the years after publication.
  - d. **Real funds, 2016-2025:** the same rule on the closes of IEF and TMF (TLT for a 1x variant), same costs, ends ahead of IEF held all the time.
  - e. The sixth's **worst drop is no more than 18 points deeper** than the benchmark's over 2010-2025, on daily closes.
  - f. At least **60 swaps** in 2010-2025 (binds only for a "stocks ahead" variant).
- **Pass:** `excess` above zero, `placebo_share` of 90% or more, `extra_ok`. **Shadow candidate:** the same with 70% to 90%. Anything else fails.
- **Ceiling:** a pass and a shadow candidate lead to the same next step, a forward no-orders shadow. No paper order follows from this trial without the owner's word.

**Why 18 points in e and not the plan's 5.** The plan asked for a drop no more than 5 points deeper. By arithmetic on the plan's own figures, not on data: the swap's result over a month-end in a 3x fund has a standard deviation of about 4.3% of the sixth, 15% a year. Over 192 month-ends such a series has a worst losing run of roughly 30 to 40 points even with the full published mean. So 5 points would fail every 3x variant whether the effect is alive or not, and the 1x variants fail on return: nothing could pass. 18 points of the sixth is 3 points of the overlay half, the drop mark `overlay-month-end-flows` was held to. The 5-point check is printed beside the result. It stays a hard condition: with no effect at all the expected losing run is deeper still.

Register with:

```
Trial.register(
    "month-end-long-treasury", LEDGER, protocol="standard", max_variants=12,
    question="Does holding the overlay's bond sixth in a long-Treasury fund (3x or 1x) for the month's last K sessions, instead of the 7-10 year fund, beat leaving it in the 7-10 year fund, after 10 bps a side?",
    benchmark="the bond sixth always in the 10-year Treasury stand-in priced from DGS10 (IEF in the real-fund check from 2016); the stock market (Ken French Mkt-RF + RF, a substitute for SPY) printed beside",
    pass_mark="2010-2025, 10 bps a side, bonds priced from FRED yields: account excess over always-10-year > 0 and above >= 90% of 200 same-month random-day placebos = pass, >= 70% = shadow candidate; needs excess >= 3 pts/yr, ahead in 3 of 5 blocks, mean trade excess > 0 in 2019-25, ahead in real funds (IEF, TMF or TLT closes) 2016-25, worst drop <= 18 pts deeper, >= 60 swaps. Ceiling: a no-orders shadow",
)
```

## Benchmark and idle cash

- **Benchmark:** the same $2,500 sixth held in the 10-year stand-in on every session, never traded, no costs. It is the live rule (`SLEEVE` in `services/overlay_layer.py` holds 1/6 in IEF).
- **Idle cash:** there is none. Outside its windows the rule holds exactly what the benchmark holds, so the two accounts differ only on the window sessions and by the costs. The comparison is like for like by construction, and the rule cannot trail merely for sitting in cash.
- **Account excess** = the rule's yearly compound return less the benchmark's, in points a year, from the close before the window's first session to the window's last close (2009-12-31 to the newest block's last close when judged). The December 2025 swap ends at the 2025-12-31 close, inside the data.
- **Trade excess**, printed beside it for every swap: the long fund's return over the window sessions after the four trades' costs, less the 10-year stand-in's over the same sessions. Report the mean, median, standard deviation, share above zero, worst, and the same before costs and at 2 bps a side; by block and by year.
- **Printed beside the result:** the stock market bought and held over the same days (French market to 2025; real SPY in the real-fund check); the result with no costs; the cost per side at which the account excess reaches zero. No deposits are assumed, so there is no "SPY with the same deposits" row.

## Placebo

200 accounts (seeds 1000-1199), through the same engine: the same fund, the same number of sessions, the same costs, in the same months the rule swapped, but on other days.

- For each month the rule swapped, a placebo account enters at a close drawn at random so that its K held sessions all lie in that calendar month and none is one of the month's last five sessions. The five are left out for every K, so the pool does not depend on the variant. The entry may be the previous month's last close.
- Counted to 2009: 6 to 17 possible start days a month (median 15, 14 and 12 for K = 2, 3, 5).
- A month's draw depends only on the seed and the month, so opening a block never changes an earlier month's draw. Same seeds in tuning and judging.
- The placebo asks whether the month's end is special for this swap, or whether three sessions of a leveraged long bond at any time of the month do as well.
- AGENTS.md's placebo of random same-day stocks does not apply: the rule holds no stock and picks nothing.

Descriptions that enter nothing: the trade excess split into quarter-ends and other month-ends (the paper finds quarter-ends weaker); the first three sessions of the next month (insurers sell early in the month; a reversal would show there); for an "always" variant, months with stocks ahead against months with stocks behind.

## Paired histories

40 for the frozen variant when judged and for the chosen variant in tuning, seeds 0 to 39. The engine has no fill to draw, so each history draws, month-end by month-end:

- the cost of that month-end's four trades, one figure between 2 and 18 bps a side (uniform);
- the entry: at the fixed close (4 in 5) or one session later (1 in 5), which stands for a close pass that did not run;
- the exit: at the fixed close (4 in 5) or at the next session's close (1 in 5). The last visible month always exits at the fixed close.

Each rule history is paired with one placebo history on the same seed (same costs and delays, random start days). Report the median and worst account excess, the share of histories ahead of the benchmark and the share ahead of their paired placebo. These do not enter the ledger record.

## Fills and costs

- **Judged case: 10 bps a side** on every trade (AGENTS.md). A swap is four trades of the whole sixth (sell and buy at the entry, sell and buy at the exit): 0.40% of the sixth a month-end, 4.8% a year for an "always" variant.
- **Printed beside: 2 bps a side** (0.08% a month-end). The funds quote a cent wide on prices of about $40 to $100, a half-spread of about 0.5 to 1.3 bps, so 2 bps is near what a small order pays and 10 bps is the cautious case.
- **Inside the 3x stand-in:** the bill rate plus 0.5% a year on the borrowed two parts and a 1% yearly fee, each session.
- **Arithmetic at the published size (K = 3):** the on-the-run 30-year earned about 0.45% and the 10-year 0.23% over the last three sessions, so the 3x swap gains about 1.1% of the sixth before costs and about 0.6% after 0.40% of trading and the fund's financing. It breaks even at roughly 40-45% of the published size.
- The fill is the day's close. For the stand-ins the "close" is the Treasury's yield of about 15:30 New York time; for the real funds it is the 16:00 print.

## Account size

$2,500: a sixth of a $15,000 overlay half. The sixth is modelled alone and is never topped up or rebalanced against the rest of the overlay; the live sleeve is reset monthly and on a change of the overlay's reading.

Whole shares are not modelled, and the data could not model them: the stand-ins have no share price, and the pickle's closes are adjusted backwards, so they are not what a share cost on the day. The size of the error is bounded instead. At about $95 (IEF), $90 (TLT) and $40 (TMF, after its 1-for-10 reverse split of December 2023) a share, $2,500 buys about 26, 27 and 60 shares, and rounding down leaves at most one share idle: under 4% of the sixth, about 2% on average. At the 2020 highs (TLT about $170, IEF about $120) it was up to 7%. That trims the result by a few percent of itself and applies to the benchmark's IEF as well; it does not change a sign. The prices are from memory, not from a quote (this stage makes no broker call). The paper API reported IEF as fractionable on 2026-11-27; TMF and TLT were not checked, and a shadow would check them.

## Counts on data to 2009 (no returns)

Counted with a throwaway trial in a temp ledger, every file cut at 2009-12-31 before parsing.

- 5,043 sessions and 240 month-ends in 1990-2009; 15 to 23 sessions a month (15 in September 2001).
- `DGS10` and `DGS30` each have a value on all but 45 of those sessions; the 45 are bond-market holidays in the middle of a month. No month has a missing yield on its entry day or in its window, for K = 2, 3 or 5.
- Swaps: "always" variants 240 in tuning (239 with October 2001 left out) and 192 when judged; "stocks ahead" variants 135, 133 and 139 of 240 for K = 2, 3, 5 (72-75 in the 1990s, 61-64 in the 2000s), so about 105-110 expected when judged.
- Month-ends by block when judged: 36, 36, 36, 36, 48.

## What the data cannot show

- **A constant-maturity yield is not a fund.** It is read off the newest bonds, which change at auctions; a fund holds every bond of its range, mostly older ones. The 10- and 30-year auctions settle mid-month, so the change does not fall in the window, but it does fall in placebo windows. Treasury also changed how it fits the curve in December 2021 (from memory).
- **Real funds before 2016.** For 2010-15, a third of the judged months, the stand-ins are the only record. The 10-year stand-in ran 0.4 points a year under IEF in 2016-25 (status doc, sleeve row).
- **How a 3x fund really tracks** over three sessions: its swap financing, its premium or discount to net asset value at the close, its quarterly distributions. From 2016 the real TMF answers this; before, nothing does.
- **Fills at the close.** The account's close pass trades with ordinary market orders in the session's last 15 minutes, sale first and buy on a later pass, not in the closing auction. `overlay-month-end-flows` was ahead only with trades at the close and behind (-1.49 points a year) when traded at the next open. The paired histories' one-session delays are the only allowance. The stand-ins' 15:30 yield and the funds' 16:00 close are also not the same moment.
- **Whether the account may trade this way:** four full turns of the sixth a month in a 3x fund, buying with the proceeds of a sale made minutes before.
- **The overlay around it.** The engine holds the sixth alone: no stock exposure, no gold, no overlay stop, no monthly reset. The worst-drop mark is therefore measured on the sixth, which overstates the cost to the account when bonds and stocks fall apart and understates nothing when they fall together (2022).
- **Whole shares** (bounded above, not modelled).
- **Cleanliness.** 2010-18 is inside the paper's sample (its own table shows the 10-year's last three sessions at +0.33% in 2010-14 and +0.27% in 2015-19). Blogs have read TLT and a zero-coupon fund by day of month to 2025 (the plan cites one saying 13 of 16 years were positive and 2023-24 flat). `overlay-month-end-flows` read the 10-year bond in 2010-25 as an input to a stock signal, not its returns by day of month. The card's writer is a language model that knows bonds fell hard in 2022 and has read those claims; the rule was fixed from the paper's tables and the plan, but it was not written blind in that sense.
- **Luck.** The ledger holds 20 trials; this is the 21st. About one in ten would pass by luck.
- Anything after 2025.

## Related earlier trials and how this differs

- `overlay-month-end-flows` (2026-12-14, **passed**; on the paper overlay as the 15:45 close pass, with `services/month_end_shadow.py` as its yardstick). That rule moves the overlay's **stock** exposure one notch, between 1x and 2x, against the month's stock-bond gap, in both directions, and only when a 60/40 mix has drifted 0.75 points. This card leaves the stock exposure alone and changes what the **bond** sixth holds. Its default is unconditional, because its main mechanism (bond indexes lengthening at the month's last close, with insurers buying then) does not depend on what stocks did. Variants 7-12 use the stock-bond gap in one direction with no threshold; in those months the live tilt often steps stocks down, so the two would trade the two legs of the same flow and their results would be correlated. This card does not re-test the stock tilt: no stock position is in its engine.
- `overlay-diversifier-sleeve` (2026-11-27, passed): put the IEF sixth there. This card keeps the sixth and its size; it only swaps the fund for a few sessions a month.
- `overlay-economy-signals` (failed), `overlay-fear-index` (dead): timing the overlay's stock exposure on outside signals. Different mechanism and instrument.
- The Treasury auction cycle (cycle 2 plan, rejected before any run: the concession is about 1 bp and the gain after auctions is gone since 2010). Left out here.
- Drift's idle cash in a bill fund (2026-12-14, failed its mark, not in the ledger): a holding, not a calendar rule.
- No trial of bond returns by day of the month is in the ledger or the status doc, so this is not a failed trial under a new name.

## Sources

Opened and read:

- Hartley and Schwarz, "Predictable End-of-Month Treasury Returns", working paper, 22 November 2019. https://rodneywhitecenter.wharton.upenn.edu/wp-content/uploads/2019/12/17-19.Schwarz.pdf
  - Sample 1990-2018; returns in excess of the repo rate, from a fitted curve of off-the-run bonds, at 2, 5 and 10 years.
  - 10-year: +0.14 / 0.20 / 0.25 / 0.28% over the last 1 / 2 / 3 / 5 sessions; 0.07% over the rest of the month, not different from zero. Positive in 59-65% of months. Sharpe ratio about 0.9.
  - By day: the last session carries most of it (+0.14%), the second-last +0.06%; earlier days are not significant. Quarter-ends are weaker than other month-ends at 5 and 10 years.
  - Newest issues, with auction days controlled for: the 30-year (duration 15.8 years) earned 0.25%, 0.12% and 0.08% on the last, second-last and third-last sessions, the 10-year 0.13%, 0.07% and 0.03%.
  - By five years, 10-year, last three sessions: 0.15 (1990-94), 0.25, 0.30, 0.21 (2005-09), 0.33 (2010-14), 0.27 (2015-19, as the table is headed). The authors find no break but say the last period is smaller than most.
  - Mechanism: insurers' net buying on the month's last session exceeds all other days together and is concentrated in the bonds joining the Bloomberg Treasury index that day; they sell early in the next month. The authors say costs "barely make a dent" at 2-3 bps a spread; they did not test a fund or 10 bps.
- Harvey, Mazzoleni and Melone, "The Unintended Consequences of Rebalancing", NBER w33554 (2025; Fisher College version of January 2026). https://www.nber.org/papers/w33554 . S&P 500 and 10-year note futures, 1997-09 to 2023-03. One standard deviation of the month-end signal: stocks about 17 bps lower the next day, **bonds about 2 bps higher** (4 bps for the threshold signal); strongest in the month's last four days. So the fixed-mix flow is a small part of the bond effect, which is why "stocks ahead" is a variant and not the default.
- The cycle 2 research plan and the status doc rows of 2026-11-27 and 2026-12-14 (local).

From summaries of the page or search results; full text not opened:

- New York Fed staff, "End-of-Month Liquidity in the Treasury Market", Liberty Street Economics, September 2024. Trading volume on the month's last day about 46% above normal since 2020, an effect "essentially nonexistent" before 2015, attributed to index-tracking funds; liquidity that day is better, not worse. It reports no returns. https://libertystreeteconomics.newyorkfed.org/2024/09/end-of-month-liquidity-in-the-treasury-market/
- Jalonen, Vähämaa and Äijö, "Turn-of-the-month and intramonth effects in government bond markets", Research in International Business and Finance 24 (2010): a modest turn-of-the-month effect in 2- and 10-year Treasury notes that survives controls for macro announcements. https://ideas.repec.org/a/eee/riibaf/v24y2010i1p75-81.html
- CXO Advisory's review of Hartley and Schwarz (partly behind a paywall); a search summary says its own check on TLT from 2002 did not corroborate the paper. I could not read that check. https://www.cxoadvisory.com/bonds/term-premium-end-of-month-effect/
- Treasury's notes on the long-term average rate and the extrapolation factor of 2002-2006, and FRED's note that the 30-year series was discontinued on 2002-02-18 and reintroduced on 2006-02-09. https://fred.stlouisfed.org/series/DGS30
- Direxion's notice of TMF's 1-for-10 reverse split, effective after the close of 2023-12-01. https://www.direxion.com/uploads/Direxion-Announces-Reverse-Splits-of-TMF-and-LABU.pdf
- Etula, Rinne, Suominen and Vaittinen (2020) and Lou, Yan and Zhang (2013), as cited by the two papers above: pension funds sell assets before month-end to pay benefits; Treasury prices dip before auctions and recover after.

What the sources imply for this card. The event is the month's last close, when the index takes in new bonds and insurers buy; the last two sessions carry most of it and the gain grows with maturity, which fixes the window and the long fund. The fixed-mix flow adds little to bonds. On decay: the paper ends in 2018 with a smaller last period; volume at month-end has grown since, which fits a living flow but also a crowded one; no study tests returns after 2018, and one unread check on TLT disagrees. Nobody published it in a leveraged fund at 10 bps a side. The honest prior is an effect of about half the published size, which is the break-even: a coin flip on the return mark before the other five conditions.
