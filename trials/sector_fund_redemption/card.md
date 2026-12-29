# sector_fund_redemption

Trial card, written 2026-12-17 before any run. Ledger name `sector-fund-redemption`, protocol `standard` (tune on data to 2009-12-31; then 2010-12, 2013-15, 2016-18, 2019-21 and 2022-25 open one block at a time), `max_variants=8`. It is rank 3 of the cycle 3 research plan (`artifacts/quant-factory/cycle-3-plan.md`).

Read this first:

- **The paper's own numbers for funds of this kind are small.** Brown, Davies and Ringgenberg's 1.1 to 2.0% a month is the gap between the most-redeemed and the most-created tenth of all funds, and it is carried by leveraged funds and by the short side. For unlevered funds the gap is about 0.19% a month (2.3% a year). Sector funds show a smaller gap than other funds. The most-redeemed tenth alone has a four-factor alpha of 0.07 to 0.37% a month. This card buys the bottom third of nine large unlevered sector funds, long only. A pass needs more than the paper found for such funds.
- **Share counts of these funds are noisy.** To 2009 the median one-day change in shares is 2% for XLB, XLE and XLF, and single days reach +65%. Read one session later or earlier, one pick in five changes. The funds with the most volatile share counts (XLB, XLE, XLF, XLY) are picked most often, and they are also the funds most often among the three largest rises. So part of the rule is a standing tilt to those four funds. The placebo below is matched on it.
- **Tuning can show little.** Shares start on 2006-05-31, so tuning is October 2006 to December 2009: 39 months, one crisis, eight variants. Treat the tuning gate as a plumbing check with a real chance of passing by luck. The weight is on the judged blocks and the pass mark.
- **No block is clean in the wider sense.** 2010-16 is inside the paper's sample. Only 2017-25 is after it, and that part has its own condition. The same nine funds were searched for momentum rotation on 2018-26 (a price signal; rotation rules were closed on 2026-12-15). `leveraged-fund-creation`, a fund-share signal from the same authors' line of work, died at its first block today.
- **Three sectors hold less technology than SPY.** The picks are a third each in three of nine sectors. To 2009 XLK was picked in 11 of 42 months, so about a tenth of the account sits in technology on average, against a far larger share of SPY, and none of it in the names moved to XLC in 2018. The writer is a language model that knows technology led 2010-25. The rule starts behind and has to make that up from the signal.
- **Odds.** The plan put a pass at about 4%; after reading the paper I put it at 2 to 4%. The owner's instruction is to test ideas that meet the bar and let the gate decide. Nothing here may be bent to rescue it.
- **What a pass is worth:** about $300 a year (2 points on $15,000). A pass leads at most to a forward no-orders shadow first.

## Question

Each month-end, does holding the three of the nine original sector funds whose shares outstanding fell most over the last month, equal weight, for one month, beat SPY bought and held over the same days after 10 bps a side, and beat the same funds held in other months?

## Data

All read-only. Nothing is copied into git. `C3` is `/data/contextual/artifacts/quant-factory/cycle-3`.

| File | Holds | Runs to |
| --- | --- | --- |
| `C3/ssga/{XLB,XLE,XLF,XLI,XLK,XLP,XLU,XLV,XLY,SPY}.csv` | State Street's own history: `date`, `nav` (no dividends), `shares_outstanding` (written like `7.4776E7`), `net_assets`; `-` is no value. NAV from 2003-12-01, shares from 2006-05-31 | 2025-12-31 |
| `/data/strategy-factory/data/sp500-yahoo-1995-2015/bars.parquet` | `symbol`, `date`, `open`, `high`, `low`, `close`, `volume`; SPY with dividend-adjusted closes. No sector fund is in it (439 symbols to 2009) | 2015 |
| `/data/contextual/artifacts/beat-spy-2026-11-08/data/mkts.pkl` | pickled dict of pandas frames; `close` holds closes adjusted for dividends and splits (Alpaca `adjustment=all`) of the nine funds and SPY from 2016-01-04 | 2026-11-06: cut |

No gated loader exists for these. `run.py` has its own, and it must:

1. Keep only rows dated `<= trial.visible_end` before any value is parsed or computed, in every file.
2. Assert that the latest date in every frame is `<= trial.visible_end` and that no frame holds a 2026 row.
3. Not open `mkts.pkl` while `trial.visible_end` is before 2018-12-31. When it is opened, the first statement after `pd.read_pickle` keeps only the `close` frame's columns for the nine funds and SPY, sliced with `.loc[:visible_end]` on a sorted index, and drops the rest (XLRE and XLC included). pandas is not a project dependency; `trials/month_end_long_treasury/run.py` shows how the judge stage restarts under `uv run --offline --with pandas`.
4. Fail loudly if any of the nine funds or SPY lacks a value on a session it is needed.

Nothing in `trials/sector_fund_redemption/` or anywhere else opens rows after the trial's visible end by any other means.

**Sessions** are the dates of SPY's bars: the Yahoo file to 2015-12-31, the pickle from 2016-01-04. To 2009 they match the State Street dates exactly (905 sessions from 2006-05-31).

**Shares outstanding: the State Street file is as reported, not restated.** This is the opposite of the ProShares file. Checked on rows to 2009: the NAVs on 2009-12-31 are the quotes of that day (XLF 14.39, XLK 22.89, SPY 111.51), and `net_assets / nav` equals `shares_outstanding` to within 0.03% on every row but one (XLI 2007-07-02, 2.7%).

- Shares are the `shares_outstanding` column. Assert `|net_assets / nav / shares - 1| < 0.05` on every row used.
- **Splits.** Five of the funds split 2-for-1 on 2025-12-05 (XLK, XLY, XLE, XLU, XLB; State Street, 2025-11-20). A session on which a fund's NAV is below 0.6 times or above 1.67 times the previous session's is a split with ratio `r = round(previous NAV / NAV)` (or its inverse); shares from that session on are divided by `r`. Assert that no split is found before 2025-12-05 and that exactly those five are found on that date once it is visible; anything else stops the run. The split touches only the December 2025 reading, which sets a position held in 2026 and so never judged.
- **XLRE (September 2016).** XLF paid out its real estate holdings as XLRE shares, ex-date 2016-09-19. XLF's share count did not change by it, so the signal needs no adjustment. Its NAV fell by about a fifth; NAV is not used for returns after 2016-01-04.
- **XLC (September 2018).** Media and telecom names left XLK and XLY's indexes. No shares were exchanged, so the signal needs no adjustment. Redemptions by holders who moved to XLC are real flows and stay in.
- **Dividend dates.** The funds go ex-dividend on the third Friday of March, June, September and December. To 2009, on that day shares stood well below their level ten sessions earlier (median -22% XLY, -15% XLB, -10% XLE, about -5% XLI, XLU, XLP, XLV, little in XLK and XLF; 14 quarters) and were back within one to three sessions. Third Fridays of other months show nothing (within 2%). The reading day below is 3 to 9 sessions after the third Friday (median 7). What is left of this is handled in the placebo's strata and printed by quarter-end and other months.

**Returns**, all daily:

- **The nine funds from 2016-01-05:** ratio of the pickle's adjusted closes. Real prices with dividends.
- **The nine funds to 2016-01-04:** ratio of State Street NAVs, plus a dividend credit on each session to 2015-12-31 of the fund's yearly figure below divided by 252. No ex-date falls on 2016-01-04 (the last was 2015-12-18).

  | XLU | XLP | XLB | XLI | XLE | XLF | XLV | XLK | XLY |
  | --- | --- | --- | --- | --- | --- | --- | --- | --- |
  | 3.7% | 2.6% | 2.2% | 2.0% | 1.8% | 1.8% | 1.7% | 1.4% | 1.3% |

  These are my figures for the funds' typical distribution yields in 2006-15, from memory and not checked; no dividend history for the funds is on disk. Without a credit, NAV returns run about 2 points a year behind SPY's real return and penalise XLU and XLP most. With it, an error of half a point on a fund moves the account by at most half a point a year before 2016 and about 0.2 over 2010-25. The credit is the same in the rule and every placebo, and the matched placebo holds each fund as often as the rule, so it cancels there. Printed beside: the result with no credit on the funds and SPY's NAV in place of its adjusted close (no dividends on either side); SPY's measured yield by year (adjusted return less NAV return) as a check on the method; and, when the 2016-18 block opens, each fund's measured yield in 2016-18 beside the table. If any fund's is more than a point from the table, the verdict says so.
- **SPY:** ratio of Yahoo adjusted closes to 2015-12-31; on 2016-01-04 the ratio of State Street NAVs; from 2016-01-05 the pickle.
- **XLRE in the pickle.** When the 2016-18 block opens: if XLF's return on 2016-09-19 is more than 10 points below SPY's, the pickle is not adjusted for the distribution, and XLF's return on that one session is set to SPY's, in the rule, the placebos and the descriptions. The run prints which case held. Any other one-session return of a fund below -30% or above +30% stops the run.
- **Share prices for sizing** are the State Street NAVs as reported, which is what a share cost on the day. The split rule adjusts the share count the signal reads, never the price.

## Rule

Everything below is the default (variant 1). A variant changes only what its line says.

- **Universe:** XLB, XLE, XLF, XLI, XLK, XLP, XLU, XLV, XLY. No filter; nothing else is read or held. XLRE and XLC are never held, so from 2016 the account cannot hold real estate and from 2018 it cannot hold the media and internet names in XLC.
- **Reading, monthly.** For each fund, `shares(second-last session of this month) / shares(second-last session of the previous month) - 1`. The first reading is July 2006.
- **Why the second-last session:** a day's share count is published the next morning, so that row was public before the last session's close. I assume this held throughout; it is not verified.
- **Picks:** the three funds with the lowest reading, whatever its sign; ties go to the earlier ticker in the alphabet (no tie occurred to 2009). This is the paper's sort on last month's change. To 2009 the third pick had net creation in 13 of 42 months.
- **Entry and exit:** at the close of the month's last session the account is set to one third in each pick. A fund that stays is trimmed or topped up to its third. Positions are held to the close of the next month's last session. The account is always fully invested; there are no slots to fill and no signal that leaves it empty.
- **Sizing:** $15,000 at the start; at each month-end each pick gets a third of the account's value, rounded down to whole shares at that close's NAV. The remainder is cash at no interest until the next month-end.
- **Order prices:** marketable limit orders in the session's last minutes, 0.1% through the last price, modelled as a fill at the close (the NAV before 2016-01-05) with 10 bps a side on the value traded. `limit_fills` (resting limits in thin stocks, 5% of the day's volume) does not apply: each fund trades hundreds of millions of dollars a day against $5,000.
- **Bars end while held:** the funds do not end. A missing value on a session stops the run. At the last visible close positions are marked at that close and no sale is charged, in the rule, the placebos and the benchmark alike. A reading that sets a position not held inside the visible data is ignored.
- **Kill rule, cash limit, pre-report entry block, entry fills 0.3-0.7% above the open (AGENTS.md):** skipped. They belong to the single-stock layers; a fund has no report date, the measured open fills are for single stocks, and this account trades at the close. The verdict repeats that these were skipped.

## Tuning variants

Eight, all listed now: change over one month or three; three funds or two; no delay or a week's delay.

- **Three-month change:** `shares(second-last session of this month) / shares(second-last session of three months before) - 1`. First reading September 2006.
- **Two funds:** the two lowest readings, half the account each.
- **A week's delay:** the reading is unchanged; the trade is at the close of the fifth session of the next month, and the position is held to the close of the fifth session of the month after. (Davies 2022 finds nothing in the first days of the month for the related market signal.)

1. One month, three funds, no delay. The plan's first trial and the paper's own sort: last month's change, next month's return.
2. One month, three funds, a week's delay.
3. One month, two funds, no delay.
4. One month, two funds, a week's delay.
5. Three months, three funds, no delay.
6. Three months, three funds, a week's delay.
7. Three months, two funds, no delay.
8. Three months, two funds, a week's delay.

**Tuning data:** from the close of 2006-09-29 to 2009-12-31, 39 months, in two halves: October 2006 to April 2008, and May 2008 to December 2009. Every account starts with $15,000 at the close of 2006-09-29 and buys the position its variant would hold then. Variants 6 and 8 have no reading until September 2006's is traded on the fifth session of October; they hold SPY until then and pay for the switch.

**Score:** account excess over SPY over the whole window (definition under Benchmark and idle cash), after costs.

**Eligible** means both: account excess above zero; above at least 70% of its 200 placebos.

**Choice, fixed now.** Variant 1 if it is eligible. A challenger replaces it only if it is eligible and strictly ahead of variant 1 in each half's account excess and in the placebo share; among such challengers the highest score, then the lowest number. If variant 1 is not eligible, the eligible variant with the highest score, then the lowest number. Every variant is logged with `Trial.tune`.

What is already known, so nobody takes this for a blind choice. The writer is a language model that remembers how the sectors moved in 2006-09 (financials fell most; staples, health care and utilities fell least) and that financial-fund shares swung most in those years. With eight variants on 39 months, one of them clearing both conditions by luck is likely enough (my guess: one time in three) that the tuning gate proves little. That is why the choice rule, the costs and the marks are fixed here first, and why variant 1 is the default.

## Tuning gate

The trial is judged only if the chosen variant is eligible as defined above: on the data to 2009 and after costs it beats SPY bought and held over the same days and at least 70% of its placebos. Otherwise it ends in tuning: nothing is frozen, no row after 2009 is read, and the status doc records "ended in tuning".

## Pass mark

Fixed now, for the frozen variant, over 2010-2025 (192 months), after 10 bps a side. The judge stage loops over the five blocks in order with the same frozen parameters: `freeze`, reload every frame with the new `visible_end`, compute the record over the window `freeze` returns (2010-01-01 to the newest block's end, from the close of 2009-12-31), `record`, and stop if a record comes back `dead`. The verdict is the last record. The frozen dictionary holds every number of the rule: months of change, number of funds, delay in sessions, reading session, the dividend table, cost, account size, the absolute mark, placebo count, strata and seeds.

- `excess` = account excess over SPY bought and held over the same days, points a year.
- `placebo_share` = the share of the 200 matched placebo accounts whose account excess over the same window is below the rule's, counting a tie as half.
- `extra_ok` = all of the following. It decides only at the last block; on earlier blocks it is computed on what is visible and recorded.
  - a. **The absolute mark:** over all holding months of 2010-25 (holding periods wholly inside it for a delay variant), the mean of (the picks' mean return less the mean return of the funds not picked, same sessions, dividends in, before costs) is **at least 0.25 points a month**. At that size the picks beat an equal holding of all nine by about 2 points a year, a little more than the trading costs. It is above the 0.19 points a month the paper reports between the extreme tenths of unlevered funds.
  - b. Ahead of SPY in **at least 3 of the 5 blocks**, each block's account excess taken alone.
  - c. **After publication:** account excess above zero from the close of 2016-12-30 to the close of 2025-12-31.
  - d. **On real adjusted prices:** account excess above zero from the close of 2016-01-04 to the close of 2025-12-31, the stretch in which every return is a real dividend-adjusted close.
- **Pass:** `excess` above zero, `placebo_share` of 90% or more, `extra_ok`. **Shadow candidate:** the same with 70% to 90%. Anything else fails.
- No minimum number of trades is set: the account trades every month, 192 pick sets when judged.
- **Ceiling:** a pass and a shadow candidate lead to the same next step, a forward no-orders shadow. No paper order follows from this trial without the owner's word.

Register with:

```
Trial.register(
    "sector-fund-redemption", LEDGER, protocol="standard", max_variants=8,
    question="Does holding, each month, the three of the nine original sector funds (XLB, XLE, XLF, XLI, XLK, XLP, XLU, XLV, XLY) whose shares outstanding fell most over the last month, equal weight, beat SPY bought and held over the same days after 10 bps a side?",
    benchmark="SPY bought and held over the same days, dividends counted, $15,000 in whole shares; an equal holding of all nine funds printed beside",
    pass_mark="2010-2025, 10 bps a side: account excess over SPY > 0 and above >= 90% of 200 placebos holding the rule's own picks in shuffled months = pass, >= 70% = shadow candidate; needs picks >= 0.25 pts a month ahead of the funds not picked, ahead of SPY in 3 of 5 blocks, ahead over 2017-25 alone, ahead over 2016-25 on real adjusted prices. Ceiling: a no-orders shadow",
)
```

## Benchmark and idle cash

- **Benchmark:** SPY bought and held over the same days, dividends counted: $15,000 at the window's first close, whole shares at that close's NAV, 10 bps on the purchase, never traded again.
- **Idle cash:** there is none by rule. The account holds its picks in every session, so it cannot trail SPY merely for sitting in cash, and nothing needs parking. The only cash is the whole-share remainder: under one share a fund, at most about 1.6% of a $5,000 slot, at no interest, in the rule and the placebos alike; SPY's account has its own remainder from its one purchase.
- **Account excess** = the rule's yearly compound return less SPY's, in points a year, from the close before the window's first session to the window's last close. Sub-windows (each block, 2016-25, 2017-25) are read off the same two accounts.
- **Trade excess**, printed beside it: for every pick and holding month, the fund's return less SPY's over the same sessions. Report the mean, median, share above zero and worst, before costs and with the month's cost shared among the picks; by block, by year and by fund.
- **Printed beside the result:** an equal holding of all nine funds rebalanced monthly through the same engine, so the reader sees (rule less nine funds) and (nine funds less SPY, the technology shortfall) apart; the result at no cost and at 20 bps a side; the result with fractional shares; the share of the account in each fund over the window; the yearly turnover. No deposits are assumed, so there is no "SPY with the same deposits" row.

## Placebo

**The trap, thought through before fixing it.** The previous trial's placebo was unmatched on a state that drove its result. The equivalent here is which funds the rule holds, and when:

- A fund with a volatile share count is picked more often. To 2009 (variant 1, 42 readings): XLF 18, XLY 18, XLE 17, XLB 16, XLU 14, XLI 13, XLK 11, XLV 11, XLP 8. A placebo of three random funds a month holds every fund equally. Against it the rule would win or lose by its standing tilt (more energy, financials and materials, less technology and staples), by those funds' volatility and, before 2016, by their dividend credit. None of that is the signal.
- Share counts move around the quarterly ex-dates, so picks made at quarter-ends may differ in kind from the others.
- A rule that keeps its picks longer pays less. The three-month variants keep 56% of their picks from month to month against 27% for variant 1; three random funds keep 33%.

**The placebo that decides: the rule's own picks in shuffled months.** 200 accounts (seeds 1000-1199), through the same engine, prices and whole-share sizing.

- Each account holds, in every holding month, the pick set the rule held in some other holding month of the same stratum, by one random permutation of the stratum's months (a month may keep its own set).
- Strata: the tuning window as one period and each judged block as one; within each, holding months that follow a quarter-end reading (March, June, September, December) and the rest, separately. In a three-year block that is 12 and 24 months; in tuning 13 and 26.
- So each account holds every fund exactly as often as the rule, in sets of the same size, as often after an ex-dividend month. Only the timing is random.
- Costs: each account pays, each month, the same fraction of its value the rule paid that month. Shuffled sets turn over at a different rate from the rule's, and that difference must not be what separates them. The placebo share with each account paying for its own trades is printed beside.
- A stratum's permutation depends only on the seed and the stratum, so opening a block never changes an earlier block's draw.
- What this placebo cannot do: it tells timing from tilt, not redemptions from anything else that varies by month, such as last month's return. The descriptions below are for that.
- AGENTS.md's placebo of random same-day stocks does not apply as written: the choice is among nine funds, and the random-fund form is the first description below.

Descriptions that enter nothing:

- **Random funds:** 200 accounts (seeds 2000-2199) holding three (or two) funds drawn at random each month, paying for their own trades; the rule's share ahead of them. This is the placebo the plan named. If it and the matched share disagree, the verdict says which way and that the tilt is the reason.
- **The mirror:** the three largest rises in shares. If it does as well as the rule, the direction of the flow carries nothing.
- **Last month's return in place of the share data:** the three funds with the lowest return over the reading's own span. If this does as well, the share data adds nothing to "buy last month's losing sectors", and the verdict must say so.
- **A steadier reading:** the mean of the last five sessions' shares ending on the reading day, against the same a month before.
- The trade excess split by quarter-end and other readings, and the months of September 2016 (XLF) and September 2018 (XLK, XLY) shown apart.

## Paired histories

40 for the frozen variant when judged and for the chosen variant in tuning, seeds 0 to 39. Each history draws:

- for each trading day, one cost figure between 2 and 18 bps a side (uniform), used by every account that trades at that close;
- for each month's reading: the second-last session (4 in 5) or the third-last (1 in 5), which stands for a count published late;
- for each month-end trade: at the fixed close (4 in 5) or one session later (1 in 5), which stands for a close pass that did not run. The last visible month always acts at the fixed close.

Each rule history is paired with SPY and with one matched placebo account (seed 1000 + history seed, shuffling that history's own picks) on the same draws. Report the median and worst account excess, the share of histories ahead of SPY and the share ahead of their paired placebo. These do not enter the ledger record.

## Fills and costs

- **Judged case: 10 bps a side** on the value traded at each month-end, replaced picks and the trimming of kept ones alike.
- **Turnover, from the counts below:** variant 1 replaces 73% of its picks a month, about 1.75% of the account a year at 20 bps a round trip; the two-fund form 82% (2.0%); the three-month forms 44 to 49% (1.1 to 1.2%). The plan's figure was 1.5%.
- **Arithmetic at the published size**, from the paper, not from the judged data. For unlevered funds the extreme tenths differ by 0.19 points a month, and the paper finds no pattern between the second and ninth tenths. If the bottom third of nine funds earned half of that over the rest (0.10 points a month), the picks would beat an equal holding of all nine by 0.8 points a year: less than half the trading cost, before any shortfall of nine equal sectors against SPY. Beating SPY needs the picks about 0.25 points a month ahead of the rest plus whatever nine equal sectors lost to SPY over 2010-25, which the writer believes was more than a point a year.
- The fill is the day's close: the 16:00 print for the pickle's closes, the NAV before 2016-01-05. The paper notes that NAV and price returns give similar results at a monthly horizon.

## Account size

$15,000, a third in each pick, in whole shares at the State Street NAV as reported, which is what a share cost on the day (about $14 to $80 a share to 2009). Dividends are inside the return series and stay in the position; they are not paid out as cash. Fractional shares are printed beside.

## Counts on data to 2009 (no returns)

Counted with a throwaway trial in a temp ledger, every file cut at 2009-12-31 (`artifacts/quant-factory/sector_fund_redemption/counts.py`).

- 1,533 rows a fund to 2009; shares on every session from 2006-05-31; no NAV moved more than 19% in a day (XLF, 2008-12-01), so no split before 2010.
- Shares change on most days: unchanged on 2% of sessions (XLE) to 37% (XLP, XLV). Median one-day change: 2.1% XLB and XLF, 2.0% XLE, 1.4% XLY, 1.1% XLI, 0.6% XLU, 0.3% XLK, XLP, XLV. Largest: +65% (XLB, 2008-09-22).
- Median size of a monthly change, all funds: 6.7%; of a three-month change: 11.4%. A median four of the nine funds had a fall in a month.

| Form | Readings | All picks had a fall | Median change of the picks | Picks kept next month |
| --- | --- | --- | --- | --- |
| One month, three funds | 42 (Jul 2006 - Dec 2009) | 29 months | -7.9% | 27% |
| One month, two funds | 42 | 39 | -10.7% | 18% |
| Three months, three funds | 40 (Sep 2006 - Dec 2009) | 28 | -8.9% | 56% |
| Three months, two funds | 40 | 34 | -12.9% | 51% |

- Times among the three largest falls, one month: XLF 18, XLY 18, XLE 17, XLB 16, XLU 14, XLI 13, XLK 11, XLV 11, XLP 8. Among the three largest rises: XLY 19, XLB 17, XLF 16, XLV 15, XLE 13, XLI 13, XLK 13, XLP 12, XLU 8.
- How much the picks depend on the reading day (one month, three funds): 80% are the same read on the last session, 84% on the third-last, 60% on the sixth-last, 74% with a five-session mean.
- The delay variants need a fifth session in every month; every month from June 2006 has one.

## What the data cannot show

- **Tuning.** 39 months and one crisis. It cannot tell a picks-less-others gap of 0.25 points a month from zero (my estimate of its standard error over 39 months is about 0.3 points, from general sector dispersion, not measured here), nor which of the eight variants is better.
- **Shares as first published.** The file is today's download and may hold restated counts. Publication the next morning is assumed. One pick in five changes with a one-day shift of the reading, so a small timing error changes the account.
- **What a redemption means.** A fall in shares may be holders selling, short sellers returning borrowed shares that had been created for lending, or dealers' ex-date activity. The data cannot tell them apart.
- **Dividends before 2016** (a fixed table from memory) and the NAV against the traded close before 2016.
- **The XLRE distribution** if the pickle is not adjusted for it (one session replaced by SPY's return).
- **A whole market.** After 2016 and 2018 the nine funds leave out real estate and the names in XLC.
- **The account as it trades.** No open prices before 2016, so "traded the next morning" cannot be shown; the paired histories' one-session delay is the only allowance.
- **Cleanliness.** 2010-16 is inside the paper's sample; the nine funds' prices were read for momentum rotation on 2018-26; the writer knows which sectors led and lagged in 2010-25 (technology ahead, energy behind for most of it) and that the rule leans to energy, financials and materials on the tuning counts.
- **Luck.** The ledger holds 22 trials; this is the 23rd. About one in ten would pass by luck.
- Anything after 2025.

## Related earlier trials and how this differs

- `leveraged-fund-creation` (2026-12-17, **dead** at block 1): net share creation in six leveraged index funds as a contrary signal for the whole market, capping the overlay. Same data type and the same line of papers, so the verdict must say one member of the family is already dead. It is not a re-registration: other funds, a choice among sectors and not a market signal, SPY as benchmark.
- Momentum rotation among sector and other funds (2026-11-08, on 2018-26; rotation rules closed 2026-12-15): a price signal, chasing leaders. This card reads share counts and buys what was redeemed. The years from 2018 are still not clean for these nine funds.
- `etf-cheap-against-peers` (2026-12-15, **dead**): a fund's price against near-identical peers. A price gap, not a flow.
- `overlay-month-end-flows` (2026-12-14, **passed**): flows of fixed-mix funds inside the month's last sessions, read from prices, on the overlay.
- `small-loser-year-end` (failed): a rebound of losing stocks. The "last month's return" description above is this card's check that it is not the same idea in sector funds.
- No trial of sector-fund share counts, or of any fund's redemptions as a buy signal, is in the ledger or the status doc.

## Sources

Opened and read:

- Brown, Davies and Ringgenberg, "ETF Arbitrage and Return Predictability", working paper, draft of 2017-12-20 (the working-paper form of the Review of Finance article). https://www.aeaweb.org/conference/2018/preliminary/paper/HGzHsdRe
  - Signal: `shares(t) / shares(t-1) - 1`, monthly; funds sorted into tenths on last month's change; returns of the following month. Sample 2007-16, 1,707 funds in this draft, funds of at least $50 million.
  - Most-redeemed less most-created tenth: 0.83 to 1.99% a month raw. Four-factor alpha of the most-redeemed tenth 0.07 to 0.37% a month, of the most-created tenth -0.69 to -1.77%: most of the gap is the short side.
  - No clear pattern between the second and ninth tenths; a linear term is not significant.
  - Leveraged and inverse funds drive it. Among unlevered funds the extreme tenths differ by about 0.19% a month. Sector, bond, commodity and international funds show smaller gaps than other funds (point estimates).
  - Stronger where creations and redemptions happen on more days: no gap in the least active third, 1.8 to 2.9% a month in the most active. The sector funds change shares on most days, which is the one point in the rule's favour.
  - Weaker in 2012-16 than in 2007-11 (18.7% against 26.1% a year); the investor-level cost falls from 55 to 7 bps.
  - The event figure shows the gap reversing over one to three months.
  - NAV and price returns give similar results at a monthly horizon.
- Davies, "Speculation Sentiment", JFQA 2022 (read for the previous card): the related market signal shows nothing in the first days of the next month.

From summaries of the page or search results; full text not opened:

- The published article: Review of Finance 25(4), 2021, 937-972: 2,196 funds, 1.1 to 2.0% a month. https://doi.org/10.1093/rof/rfaa027
- State Street, "Share Splits for Five Select Sector SPDR ETFs", 2025-11-20: XLK, XLY, XLE, XLU, XLB 2-for-1, trading at the new prices from 2025-12-05. https://www.businesswire.com/news/home/20251120957218/en
- Exchange notice on XLF's distribution of XLRE shares: ex-date 2016-09-19. The ratio was not confirmed and is not used. https://miaxglobal.com/sites/default/files/alert-files/XLF_Distribution_39575.pdf
- Evans, Moussawi, Pagano and Sedunov (2019), on dealers selling fund shares before creating them, and reports of shares created to be lent to short sellers (SPY's shares rose about 26% around the 2008 short-sale ban): reasons a share count moves without any holder buying or selling.
- Xu, Yin and Zhao (2018, via Quantpedia), 2012-16: daily creations are followed by a higher return the next day, the opposite sign at the shortest horizon.
- No test of the cross-fund flow sort after 2016 and no independent replication was found in six searches.

What the sources imply for this card. The event is last month's percentage change in shares, and the return is the following month's, which fixes the default. The three-month change and the week's delay have thin support: the gap reverses over one to three months, and the related market signal is silent in a month's first days. On decay: the effect halved inside the paper's own sample, sits in leveraged funds and the short side, and is about a tenth of the headline size in unlevered funds. Nobody has published it long only, in sector funds, or after costs. The honest prior is a gap well under the 0.25 points a month the absolute mark asks for.
