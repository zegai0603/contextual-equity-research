# leveraged_fund_creation

Trial card, written 2026-12-17 before any run. Ledger name `leveraged-fund-creation`, protocol `standard` (tune on data to 2009-12-31; then 2010-12, 2013-15, 2016-18, 2019-21 and 2022-25 open one block at a time), `max_variants=8`. It is rank 2 of the cycle 3 research plan (`artifacts/quant-factory/cycle-3-plan.md`). The plan suggested the small-cap protocol's windows; the orchestrator chose the standard protocol: no gate change, sixteen judged years in place of six.

Read this first:

- **Tuning can show almost nothing.** The signal exists from October 2006 and needs twelve months of its own history, so the tuning window is October 2007 to December 2009: 27 months, one crisis. In it the default variant's cap changes the account on 16 sessions (November and December 2007). For the rest of the window the overlay was already at 1x whenever the signal was high. The tuning gate below is kept as the factory requires, but for a cap-only variant it is decided by two months, and the writer remembers late 2007 as falling months. Treat the tuning stage as a plumbing check. The weight is on the judged blocks and on the seven conditions of the pass mark.
- **No block is clean in the wider sense.** The source paper's sample is October 2006 to December 2019, so 2010-12, 2013-15, 2016-18 and a third of 2019-21 are inside it. Only 2020-25 is after it, and that part has its own condition. Seven earlier trials of the overlay or its parts have read 2010-25 on other signals.
- **The paper's own evidence is weak after 2009.** For the S&P 500 from January 2010: coefficient -1.19% a month per standard deviation, t -1.93, adjusted R-squared 0.02; out-of-sample R-squared 0.00 from 2010 and negative from 2012 and from 2013. With the variance premium as a control the full-sample coefficient falls to -0.75 (t -1.40). Over the full sample the sign was right in 57% of months.
- **It is partly the closed fear-index family.** The signal correlates -0.45 with the variance premium and is high in falling months (it moves against the same month's return, t about -9). So "cap after a high reading" overlaps with "step down on fear", the form that lost in `overlay-fear-index` (dead at its second block) because fear came before rebounds.
- **Odds.** The plan put a pass at about 5%. The arithmetic under Fills and costs says a pass needs slightly more than the paper's full post-2009 effect in the months that count; I put it at 3 to 5%. The owner's instruction is to test ideas that meet the bar and let the gate decide. Nothing here may be bent to rescue it.
- **What a pass is worth:** $75 a year on a $15,000 overlay at the pass mark's floor, up to about $225 (the plan's range). A pass leads at most to a forward no-orders shadow first. Changing the live overlay is the owner's decision.

## Question

Retail demand for 2x index funds is met by creating shares. When the month's net creation in the long 2x funds less the inverse 2x funds is in the top quarter of its own history, and the overlay is held to 1x for the next month, does the overlay end ahead of the overlay left alone, on real fund prices after 10 bps a side, and ahead of the same number of capped months placed at random?

## Data

All read-only. Nothing is copied into git. `C3` is `/data/contextual/artifacts/quant-factory/cycle-3`.

| File | Holds | Runs to |
| --- | --- | --- |
| `C3/proshares/historical_nav.csv` | ProShares' own history, 151 funds: `Date` (M/D/YYYY), `Ticker`, `NAV`, `Prior NAV`, `NAV Change (%)`, `Shares Outstanding (000)`, `Assets Under Management` | 2025-12-31 |
| `C3/proshares/etf_splits.csv` | `Symbol`, `Split Type`, `Ratio`, `Date of Split` (M/D/YYYY) | 2025-11 |
| `C3/ssga/SPY.csv` | State Street: `date`, `nav` (no dividends), `shares_outstanding`, `net_assets` | 2025 |
| `/data/strategy-factory/data/sp500-yahoo-1995-2015/bars.parquet` | `symbol`, `date`, `open`, `high`, `low`, `close`, `volume`; SPY from 1995-01-03; closes dividend-adjusted (82.96 on 2009-12-31 against a raw quote near 111.4) | 2015 |
| `/data/contextual/artifacts/beat-spy-2026-11-08/data/etf.pkl` | pickled dict of pandas frames; `close` holds dividend-adjusted closes of SPY and SSO among others, from 2016-01-04 | 2026-11: cut |

No gated loader exists for these. `run.py` has its own, and it must:

1. Keep only rows dated `<= trial.visible_end` before any value is parsed or computed, in every file, the split file included.
2. Assert that the latest date in every frame is `<= trial.visible_end` and that no frame holds a 2026 row.
3. Not open `etf.pkl` or `SPY.csv` while `trial.visible_end` is before 2018-12-31 (tuning and the first two blocks). When the pickle is opened, the first statement after `pd.read_pickle` keeps only the `close` frame's columns SPY and SSO, sliced with `.loc[:visible_end]` on a sorted index (time zone handled as `funds()` in `artifacts/month-end-flows-2026-12-14/flows.py`), and drops the rest. pandas is not a project dependency; `trials/month_end_long_treasury/run.py` shows how the judge stage restarts under `uv run --offline --with pandas`.
4. Fail loudly if any of the six funds, SPY or SSO lacks a value on a session it is needed, or if the last SPY bar of the Yahoo file is not 2015-12-31 once that date is visible.

Nothing in `trials/leveraged_fund_creation/` or anywhere else opens rows after the trial's visible end by any other means.

**Shares outstanding: the file is already split-adjusted. Do not apply the split file to it.** Checked on rows to 2009: SSO's NAV on 2009-12-31 is 2.39 in the file against a real quote near $38, and QID's first NAV is 448,000. Both NAV and shares are restated for every later split. The `Shares Outstanding (000)` column is rounded to two decimals (QID starts at 0.02), which is up to 17% wrong in 2006 and about 0.5% wrong in late 2006. So:

- **Shares = `Assets Under Management` / `NAV`** on every row. To 2009 this matches the rounded column to within its rounding for all six funds, and has no gaps.
- Only ratios of shares are used. The levels encode later splits and must never enter a rule.
- The split file is used for one assertion: for each of the six funds and each split dated `<= visible_end`, the day-over-day change in shares on the split date, the session before and the session after satisfies `|ln(change)| < 0.5 * |ln(ratio)|`. A failure means that stretch is not adjusted; the run stops and reports. No split is dated before 2010, so this first runs when the 2010-12 block opens.

**Prices**, all "real fund prices":

- **Sessions** are the dates of SPY's bars: the Yahoo file to 2015-12-31, the pickle from 2016-01-04.
- **SPY's daily return:** ratio of Yahoo adjusted closes to 2015-12-31; on 2016-01-04 the ratio of State Street NAVs (2015-12-31 to 2016-01-04; SPY's last distribution went ex on 2015-12-18, so no dividend falls on it); from 2016-01-05 the ratio of the pickle's closes.
- **SSO's daily return:** ratio of ProShares NAVs through 2016-01-04; from 2016-01-05 the ratio of the pickle's closes. SSO's first NAV is 2006-06-19.
- **SSO's distributions before 2016 are missing** (the file's `Prior NAV` is always the previous row's NAV). Left alone this favours a cap: in a capped month the rule holds SPY with its dividends while the benchmark holds SSO without. So on every session before 2016-01-05 on which the benchmark holds SSO and the rule holds SPY, SSO's return gets `+0.010/252`. No credit is given where the rule holds SSO and the benchmark SPY. 1.0% a year is my upper figure for SSO's distribution yield in 2010-15, from memory and not checked; it costs the rule at most about 0.06 points a year on the judged record. When the 2016-18 block opens the judge stage prints SSO's measured yield (pickle return less NAV return, by year) beside; if it is above 1.0% the verdict says so.
- **The reading's price series** is SPY's total-return level chained from these returns, from 1995-01-03.

## Rule

Everything below is the default (variant 1). A variant changes only what its line says.

- **Benchmark reading, after each close t** (`overlay_reading` in `src/quant_research/services/overlay_layer.py`; the same rule as `base_on` in `artifacts/econ-filter-2026-11-27/econ.py`, which `flows.py` replays): 2x when SPY's level is above the mean of its last 200 levels (today's included) and the sample standard deviation of its last 20 daily returns times the square root of 252 is under 0.25; otherwise 1x.
- **Holding:** exposure set at the close of t earns the return of t+1: SPY's at 1x, SSO's at 2x (`real()` in `flows.py`). Never cash, never above 2x.
- **Signal, monthly.** For each of the six funds, the month's change is `shares(second-last session of this month) / shares(second-last session of the previous month) - 1`. The reading is the sum over SSO, QLD and DDM less the sum over SDS, QID and DXD (Davies, equations 1 and 2). The first reading is October 2006, as in the paper.
- **High:** with n readings to date, this month's included, and n at least 12, the month is high when fewer than 0.25 n of them are strictly above it. The first month that can be high is September 2007.
- **Entry:** at the close of a high month's last session, the cap starts: for exposure set at that close and at every close through the second-last session of the next month, the exposure is 1x whatever the reading says. So every session of the next month earns at most 1x.
- **Exit:** at the close of the next month's last session the cap ends, unless that month is high too. The exposure goes back to the reading.
- **Why the second-last session:** shares for a day are published by the next morning, and funds report with a one-day lag at times (Staer 2017, cited by the paper). The row of the second-last session was public before the last session's close in either case.
- **Sizing:** the whole overlay account in one fund at a time. Slots: none.
- **Universe filter:** none. Six named funds give the signal and two named funds are held; nothing is selected.
- **Order prices:** marketable limit orders in the session's last minutes, 0.1% through the last price, modelled as a fill at the close with 10 bps a side. `limit_fills` (resting limits in thin stocks, 5% of the day's volume) does not apply: SPY and SSO trade billions of dollars a day against $15,000.
- **Bars end while held:** the funds do not end. A missing close or NAV on a session stops the run.
- **Kill rule, cash limit, pre-report entry block, entry fills 0.3-0.7% above the open (AGENTS.md):** skipped, as in the earlier overlay replays. The overlay's stop acts on the mix account's equity, which this engine does not hold; a fund has no report date; the measured open fills are for single stocks. The verdict repeats that these were skipped.

## Tuning variants

Eight, all listed now: change over one month or three, top quarter or top fifth, cap only or cap and lift.

- **Three-month change:** the sum of the last three monthly readings; high and low are ranked within that series, which needs 12 values of its own (first usable month November 2007).
- **Top fifth:** 0.20 in place of 0.25.
- **Lift:** a month is low when fewer than q n of the readings to date are strictly below it. For the next month the exposure is 2x whatever the reading says. A month cannot be both high and low.

1. One month, top quarter, cap only. The plan's first trial, and the nearest form of the paper's long-only managed portfolio that trades a few times a year.
2. One month, top fifth, cap only.
3. One month, quarter, cap and lift.
4. One month, fifth, cap and lift.
5. Three months, quarter, cap only.
6. Three months, fifth, cap only.
7. Three months, quarter, cap and lift.
8. Three months, fifth, cap and lift.

**Not a variant: the 3x funds.** UPRO and SPXU have shares from 2009-06-23 and TQQQ from 2010-02-09, so an index that adds them differs from the six-fund one in five tuning months at most. A choice made on that would be blind. The paper's baseline also keeps the six original funds "to avoid cherry-picking". The 3x form is printed as a description when judged (see Placebo) and enters nothing.

**Tuning data:** 2007-10-01 to 2009-12-31, 27 months, in two halves: October 2007 to October 2008, and November 2008 to December 2009. A variant with no usable reading yet holds the benchmark.

**Score:** account excess over the whole window (definition under Benchmark and idle cash), after costs.

**Eligible** means all of: account excess above zero; above at least 70% of its 200 placebos; worst drop no deeper than the benchmark's over the window.

**Choice, fixed now.** Variant 1 if it is eligible. A challenger replaces it only if it is eligible and strictly ahead of variant 1 in each half's account excess and in the placebo share; among such challengers the highest score, then the lowest number. If variant 1 is not eligible, the eligible variant with the highest score, then the lowest number. Every variant is logged with `Trial.tune`.

What is already known, so nobody takes this for a blind choice. From the counts below (no returns): variants 1 and 2 cap the same two binding months, and 5 and 6 the same one, so the eight variants have about five distinct tuning results. The lift variants are decided by March, June and September 2008 and April to June 2009. The writer is a language model that remembers how the market moved in those months. That is why the choice rule, the costs and the marks are fixed here first, and why variant 1 is the default.

## Tuning gate

The trial is judged only if the chosen variant is eligible as defined above: on the data to 2009 and after costs it beats the overlay left alone (the live trend overlay rule replayed without this signal), with SPY printed beside it, and at least 70% of its placebos, with a worst drop no deeper. Otherwise it ends in tuning: nothing is frozen, no row after 2009 is read, and the status doc records "ended in tuning".

## Pass mark

Fixed now, for the frozen variant, over 2010-2025 (192 months), after 10 bps a side, on the real fund prices above. The judge stage loops over the five blocks in order with the same frozen parameters: `freeze`, reload every frame with the new `visible_end`, compute the record over the window `freeze` returns (2010-01-01 to the newest block's end), `record`, and stop if a record comes back `dead`. The verdict is the last record. The frozen dictionary holds every number of the rule: months of change, q, lift or not, minimum history, first reading month, cost, the SSO credit, placebo count and seeds.

- `excess` = account excess over the overlay left alone, points a year.
- `placebo_share` = the share of the 200 placebo accounts whose account excess over the same window is below the rule's, counting a tie as half.
- `extra_ok` = all of the following. It decides only at the last block; on earlier blocks it is computed on what is visible and recorded.
  - a. `excess` of **at least 0.5 points a year**.
  - b. **The absolute mark:** SPY's mean monthly return in capped months is at least 0.5 points below its mean in months that are neither capped nor lifted. Every capped month of 2010-25 counts, binding or not. For a lift variant, also: SPY's mean in lifted months is at least 0.5 points above the same other months.
  - c. The rule's **worst drop is no deeper** than the overlay's left alone over 2010-2025, on daily closes, compared without rounding.
  - d. **After the paper's sample:** account excess above zero over 2020-2025 alone (close of 2019-12-31 to close of 2025-12-31).
  - e. Ahead of the overlay left alone in **at least 3 of the 5 blocks**, each block taken alone. A block in which the rule changed nothing is a tie and does not count as ahead.
  - f. At least **16 binding months** in 2010-2025: months in which the cap or the lift changed the exposure on at least one session.
- **Pass:** `excess` above zero, `placebo_share` of 90% or more, `extra_ok`. **Shadow candidate:** the same with 70% to 90%. Anything else fails.
- **Ceiling:** a pass and a shadow candidate lead to the same next step, a forward no-orders shadow. No paper order and no change to the live overlay follow from this trial without the owner's word.

Register with:

```
Trial.register(
    "leveraged-fund-creation", LEDGER, protocol="standard", max_variants=8,
    question="Does holding the overlay to 1x for the month after net share creation in the 2x long funds (SSO, QLD, DDM) less the 2x inverse funds (SDS, QID, DXD) was in the top quarter of its own history beat the overlay left alone, on real fund prices after 10 bps a side?",
    benchmark="the overlay left alone: the live trend rule (2x while SPY is above its 200-session average with 20-session volatility under 25%, else 1x) replayed on SPY and SSO without this signal, 10 bps a side; SPY bought and held printed beside",
    pass_mark="2010-2025, real SPY and SSO prices, 10 bps a side: account excess over the overlay left alone > 0 and above >= 90% of 200 random-month placebos = pass, >= 70% = shadow candidate; needs excess >= 0.5 pts/yr, SPY's mean return in capped months >= 0.5 pts below other months, worst drop no deeper, ahead over 2020-25 alone, ahead in 3 of 5 blocks, >= 16 binding months. Ceiling: a no-orders shadow",
)
```

## Benchmark and idle cash

- **Benchmark:** the overlay left alone. The same account, same prices, same costs, following the reading on every session with no cap and no lift. It is the replay of `flows.py` (`real()`: SPY at 1x, SSO at 2x, closes), with two differences stated here: the reading comes from SPY's own closes, which is what the live rule reads, where `flows.py` took it from the Ken French market; and a switch costs 20 bps of the account (see Fills and costs) where `flows.py` charged 10.
- **Idle cash:** there is none. The rule always holds SPY or SSO. Outside capped and lifted months it holds exactly what the benchmark holds, so the two accounts differ only in binding months and by their costs. The comparison is like for like by construction, and the rule cannot trail merely for sitting in cash.
- **Account excess** = the rule's yearly compound return less the benchmark's, in points a year, from the close before the window's first session to the window's last close (2009-12-31 to the newest block's last close when judged; 2007-09-28 to 2009-12-31 in tuning).
- **Trade excess**, printed beside it for every binding month: the rule's return over that month less the benchmark's, after both accounts' costs. Report the mean, median, share above zero and worst, and the same before costs; by block and by year.
- **Printed beside the result:** SPY bought and held over the same days; the result with no costs; the result without the SSO credit; SPY's mean return in capped, lifted and other months; the number of capped, lifted and binding months and binding sessions by year. No deposits are assumed, so there is no "SPY with the same deposits" row.

## Placebo

200 accounts (seeds 1000-1199), through the same overlay replay, prices and costs.

- A capped month that does not bind changes nothing, so the placebo matches **binding** months. Within each stratum (the tuning window as one; each judged block as one), a placebo account caps as many months as the rule had binding capped months there, drawn at random without replacement from the stratum's months in which a cap would bind (the reading is 2x after at least one close that the cap would govern). For a lift variant it likewise lifts as many months as the rule had binding lifted months, drawn from the months in which a lift would bind and that it did not cap.
- **Amended 2026-12-17 after the verifier's audit, before any block was opened and with no row after 2009 read: the draw is also matched on the overlay's reading at the entry close.** Within each stratum the account caps, separately, as many months as the rule had binding capped months *entered at 1x* from the can-bind months entered at 1x, and as many as it had *entered at 2x* from those entered at 2x (the reading after the last close of the month before); lifts likewise. Seeds, count and strata are unchanged; the rule, its variants and the pass mark are unchanged. Why: a cap's effect depends on whether the overlay enters the month at 1x or 2x, which is known at the entry close without any fund data, and the signal is high after falling months, when the overlay is more often at 1x. Against the unmatched placebo a rule with no fund data, "cap every month the overlay enters at 1x", beat 99% of placebos on SPY 1996-2006 with a synthetic 2x fund (+2.34 points a year) and its mirror 4% (`artifacts/quant-factory/leveraged_fund_creation/verify/null_placebo.py`), so the unmatched share could not tell share creation from the overlay's state. The eight tuning variants were logged again with the matched placebo (same parameter dictionaries, so no new variant); the earlier output is kept as `tune.before-placebo-fix.json`.
- A stratum's draw depends only on the seed and the stratum, so opening a block never changes an earlier block's draw.
- Why binding months and not all capped months: the signal is high after falling months, when the overlay is more often at 1x already. A placebo capping random months would bind more often, and in a rising market every binding cap costs return. The rule would then beat such placebos by doing less, which is no evidence. Printed beside: the rule's and the placebos' median binding sessions.
- In tuning the pools are small: 11 of the 27 months could bind a cap and 20 a lift. Variant 1 has two binding months, one entered at 1x (of 3 such can-bind months) and one at 2x (of 8), so its matched placebos are 24 distinct pairs (55 before the amendment).
- AGENTS.md's placebo of random same-day stocks does not apply: the rule holds no stock and picks nothing.

Descriptions that enter nothing:

- **The overlay's state in place of the creation data** (added with the amendment above): a cap on every month the overlay enters at 1x. If this does as well, the result is the overlay's state and not share creation.
- **Last month's return in place of the creation data:** the same cap placed after the months whose SPY return was in the bottom quarter of its own history to date. If this does as well, the fund data adds nothing to "cap after a fall".
- **With the 3x funds:** the frozen variant with UPRO, TQQQ and UDOW added to the long side and SPXU, SQQQ and SDOW to the short side, each from its fourth monthly change (launch creations left out), if the file holds them; the three later tickers start after 2009 and were not looked up.
- The trade excess split by whether the capped month followed a month in which SPY fell.

## Paired histories

40 for the frozen variant when judged and for the chosen variant in tuning, seeds 0 to 39. The engine has no fill to draw, so each history draws:

- for each session, one cost figure between 2 and 18 bps a side (uniform), used by every account that trades at that close;
- for each month-end at which the rule starts or ends a cap or a lift: at the fixed close (4 in 5) or one session later (1 in 5), which stands for a close pass that did not run. The last visible month always acts at the fixed close.

Each rule history is paired with the benchmark and with one placebo account (seed 1000 + history seed) on the same draws. Report the median and worst account excess, the share of histories ahead of the benchmark and the share ahead of their paired placebo. These do not enter the ledger record.

## Fills and costs

- **Judged case: 10 bps a side.** A change between 1x and 2x sells all of one fund and buys the other: two sides, 20 bps of the account at that close. The benchmark pays the same on its own switches.
- A binding cap adds at most two switches (on and off); fewer when the reading changes inside the month. At two or three binding months a year that is 0.8 to 1.2% of the account a year at most.
- SSO's fee and financing are inside its NAV and closes; nothing is added.
- **Arithmetic at the published size**, from the paper and public figures, not from the judged data. In a binding capped month the rule gives up one unit of market exposure, so it gains about minus the market's return that month, less up to 0.4% of costs. The market made about 1.1% a month over 2010-25 (14.0% a year, status doc). The paper's post-2009 fit says one standard deviation of the signal lowers next month by 1.19%; top-quarter months average about 1.3 standard deviations, so about 1.5 points below normal, which leaves the market near -0.4% in those months and the rule about level after costs. Reaching 0.5 points a year on two or three binding months a year needs the market near -0.6% in them, 1.7 points below normal: slightly more than the full published effect, in a sample where the paper's own t is -1.93.
- The fill is the day's close: the 16:00 print for the pickle's closes, the NAV for SSO before 2016.

## Account size

$15,000, the overlay's money. Whole shares are not modelled, and the prices could not model them: the Yahoo and pickle closes are adjusted backwards for dividends and the ProShares NAVs for later splits (SSO shows 2.39 at the end of 2009), so none is what a share cost on the day. The error is bounded instead: SPY near $680 a share leaves at most one share idle at 1x, under 5% of the account and about 2% on average, in the rule and the benchmark alike; it does not change a sign. The price is from memory, not from a quote (this stage makes no broker call). The paper API reported SPY as fractionable on 2026-11-27 (status doc).

## Counts on data to 2009 (no returns)

Counted with a throwaway trial in a temp ledger, every file cut at 2009-12-31 (`artifacts/quant-factory/leveraged_fund_creation/counts.py`, `look.py`, `look2.py`).

- ProShares rows to 2009: 40,477, 70 funds. SSO, QLD, DDM from 2006-06-19; SDS, QID, DXD from 2006-07-11; none of the six misses a session after its first. No split in the split file is dated before 2010.
- 39 monthly readings, October 2006 to December 2009. They are large: -288 to +355 percentage points (the sum of three funds' monthly changes less three others'). October 2006 to June 2007 are all negative while the inverse funds grew from small bases; the extremes are January, September and October 2008 and April 2009.
- The overlay left alone was at 2x on 188 of the 569 sessions from October 2007 to December 2009 (October to December 2007, five sessions of May 2008, June to December 2009) and switched 14 times.

| Variant | Capped months of 27 | Binding (sessions) | Lifted months | Binding (sessions) |
| --- | --- | --- | --- | --- |
| 1: one month, quarter, cap | 10 | 2 (16): Nov, Dec 2007 | | |
| 2: one month, fifth, cap | 7 | 2 (16): the same | | |
| 3: one month, quarter, cap and lift | 10 | 2 (16) | 7 | 6 (109) |
| 4: one month, fifth, cap and lift | 7 | 2 (16) | 4 | 4 (67) |
| 5: three months, quarter, cap | 9 | 1 (8): Dec 2007 | | |
| 6: three months, fifth, cap | 9 | 1 (8): the same | | |
| 7: three months, quarter, cap and lift | 9 | 1 (8) | 5 | 2 (26) |
| 8: three months, fifth, cap and lift | 9 | 1 (8) | 4 | 2 (26) |

- Lifted months of variant 3: March, June and September 2008, April, May, June and August 2009.
- When judged: 192 months. If readings stayed as spread out as in 2006-09 a quarter of them, 48, would be capped; the overlay has been at 2x about two thirds of the time, so about 30 would bind. See the next section for why fewer is likely.

## What the data cannot show

- **Tuning.** 27 months and 16 binding sessions for the default. It cannot show whether the signal works outside a crisis, whether a quarter or a fifth is better, or whether one month or three is better. Any tuning result is an anecdote.
- **Whether the top quarter stays reachable.** The rank is against all readings since October 2006, and those of 2006-09 are extreme (young funds, a crisis). If later readings are smaller, few months reach the top quarter for years after 2010. The rule then does little, and condition f fails it. The rank was fixed by the plan as "its own history to date"; a rolling window would be a different rule and is not tested.
- **Whether the six funds still carry the signal.** Leveraged trading has moved to 3x and single-stock funds and to options since the paper's sample. The 3x description is printed but decides nothing.
- **Shares as first published.** The file is today's download. It may hold restated counts; the reporting lag has varied between same-day and one day (Staer 2017), and dealers may delay creating shares by up to six days (Evans and others 2019, both cited by the paper). Reading the second-last session allows for one day, not for restatement.
- **SSO's distributions before 2016** (replaced by the one-sided 1.0% credit), and NAV against the traded close before 2016.
- **The account as it trades.** The live overlay holds its 2x in a 3x fund beside a gold and bond sleeve, trades the plain reading the next morning and a month-end tilt at the close, and has a stop. This engine holds SPY or SSO alone, at the close. How a cap would sit with the month-end tilt, which steps up to 2x after stocks lag, is not modelled: the two can point opposite ways in the same month.
- **Fills.** No SSO open is on disk before 2016, so "traded at the next open" cannot be shown; the paired histories' one-session delay is the only allowance.
- **Whole shares** (bounded above, not modelled).
- **Cleanliness.** 2010-19 is inside the paper's sample. 2010-25 has been read by `overlay-economy-signals` and its `-recent` rerun, `overlay-diversifier-sleeve`, `overlay-fear-index`, `overlay-month-end-flows`, `mix-split-by-reading` and `month-end-long-treasury`; the benchmark rule itself was chosen with 2018-26 in view, so this judges the change, not the overlay. The writer is a language model that knows the market rose through most of 2010-25, so that a cap costs return in the average month, and knows the shape of 2020 and 2022.
- **Luck.** The ledger holds 21 trials; this is the 22nd. About one in ten would pass by luck.
- Anything after 2025.

## Related earlier trials and how this differs

- `overlay-fear-index` (2026-11-30, **dead** at block 2): stepping the overlay down or up on the VIX. Every step-down on fear gave up return because high fear came before better returns. This card's signal is a count of fund shares, not an option price, and the paper finds the two together explain more than either alone (adjusted R-squared 0.10 against 0.07 for the index alone). But the two share a component (correlation -0.45) and the reading is high in falling months, so part of this trial repeats the direction that lost there. It is not a re-registration: different data, different mechanism, a monthly rule; the verdict must still say the family overlaps.
- `overlay-economy-signals` and `-recent` (failed, dead): outside signals from the economy on the same overlay. Different signal.
- Market breadth on the overlay (2026-11-30, ended in tuning, not in the ledger): a price-derived signal.
- `overlay-month-end-flows` (2026-12-14, **passed**; on the paper overlay as the close pass): also a flow argument, but the flow is fixed-mix funds rebalancing inside the month's last sessions, read from prices. This card reads leveraged-fund share counts and acts for the whole next month.
- `overlay-diversifier-sleeve` (passed) and `month-end-long-treasury` (failed its real-fund mark): the sleeve, not the stock exposure. The second is why this card is judged on real fund prices throughout.
- Rank 3 of the same plan (sector funds investors redeemed) uses share counts of other funds to pick among sectors. Different funds, a cross-section and not a market signal.
- No trial of leveraged-fund flows, fund share creation or a sentiment index built from flows is in the ledger or the status doc.

## Sources

Opened and read:

- Davies, "Speculation Sentiment", Journal of Financial and Quantitative Analysis 57(7), 2022, 2485-2515. https://doi.org/10.1017/S0022109022000291
  - Index: for SSO, QLD, DDM (long) and SDS, QID, DXD (short), each month's percentage change in shares outstanding; the index is the long sum less the short sum. The mid-cap pair was left out for lack of trading. Monthly, because daily counts can be a day stale and creations delayed.
  - Sample: returns October 2006 to December 2019. Same month: one standard deviation more, S&P 500 -2.52% (t -9.0). Next month: -1.14% (t -2.57, adjusted R-squared 0.07); from January 2010, -1.19% (t -1.93, 0.02). Larger for equal-weighted stocks (-1.67%).
  - Horizon: nothing in the first days of the next month, then growing through day 20; cumulative effect grows to about month four, most of it in the first.
  - Out-of-sample R-squared for the S&P 500 by start year, to December 2019: 2010 0.00, 2011 0.01, 2012 -0.02, 2013 -0.01, 2014 0.04, 2015 0.05, 2016 0.03, 2017 0.01.
  - Controls: correlation with the variance premium -0.45. With it as a control the S&P 500 coefficient is -0.75 (t -1.40) over the full sample, the weakest of all the controls (the range across them is -0.75 to -1.18); the two together reach an adjusted R-squared of 0.10.
  - Next month's S&P 500 return has the sign the index predicts in 57% of months, full sample.
- The paper's supplement (same DOI, supplementary material): the reporting-lag and delayed-creation cautions; an index that adds later 2x and 3x pairs gives "qualitatively the same" results to 2019; a long-only portfolio that holds the index only when the reading is negative has an alpha of 0.60% a month on the S&P 500 (t 2.1), 0.51% after 2009, before any cost. That portfolio is out of the market about half the time; the plan's top quarter is a stricter form of it.
- The cycle 3 research plan and the status doc rows of 2026-11-30 and 2026-12-14 (local). The plan gives the post-2009 t as -1.83; the published table reads -1.93 for the S&P 500 (-1.83 is the equal-weighted index with the variance premium controlled). Its 57% is the full sample, not the years after 2009.

From summaries of the page or search results; full text not opened:

- Brown, Davies and Ringgenberg, "ETF Arbitrage, Non-Fundamental Demand, and Return Predictability", Review of Finance 25(4), 2021: across funds, low-flow less high-flow funds earn 1.1-2.0% a month; flows mark demand that later reverses. https://doi.org/10.1093/rof/rfaa027
- "The Costs and Benefits of Leveraged ETFs", arXiv 2611.01392: flows into long leveraged funds move against the last 1, 5 and 21 days' returns, and do not predict future returns. Not checked for review status. It disagrees with Davies on prediction. https://arxiv.org/abs/2611.01392
- No test of the index after 2019 and no independent replication was found in four searches.

What the sources imply for this card. The event is the month's net creation across the six original funds, long less short; the effect, where it exists, is spread over the whole next month and not its first days, which fixes a one-month hold from the month's last close. A three-month form is reasonable because the effect builds for about four months. On decay: the paper's own post-2009 numbers are a third as strong in R-squared and no longer significant at 5%, its out-of-sample fit for the S&P 500 is about zero, and a later working paper finds no prediction. Nobody published it as a cap on a leveraged trend rule or after costs. The honest prior is an effect of half the published size or less, against a pass that needs all of it.
