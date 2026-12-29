# small_loser_year_end

Trial card, written 2026-12-17 before any run. Ledger name `small-loser-year-end`, protocol `standard` (tune on data to 2009-12-31; then 2010-12, 2013-15, 2016-18, 2019-21 and 2022-25 open one block at a time), `max_variants=12`.

This is a once-a-year seasonal rule on paper portfolios, not on stocks an account could buy. Whatever the ledger says at the end, the most this trial can support is a forward no-orders shadow on real quotes. It never supports an order.

## Question

Do the smallest, most beaten-down US stocks, bought at the end of December and sold in the first days of January, beat the US market over the same days by more than a realistic cost of trading them, and by more than (a) the same portfolio held for the same number of days at other times of the year and (b) other small stocks over the same days? The closed-end fund version of this mechanism already passed and trades on the paper account; this asks whether small beaten-down stocks add anything of their own.

## Data

Two files of Ken French's, read-only, in `artifacts/alpha-search-2026-12-07/structural-events/french_raw/` (main checkout), both built from the 2026-09 CRSP file, so both hold rows of 2026:

- `25_Portfolios_ME_Prior_12_2_Daily.csv`: 5 size by 5 prior-return portfolios, daily returns in percent, a value-weighted section and then an equal-weighted section. `-99.99` and `-999` mean missing.
- `F-F_Research_Data_Factors_daily.csv`: `Mkt-RF`, `SMB`, `HML`, `RF`.

The file's own header says the portfolios are **formed daily**: size is market value at the end of the previous day, the prior return runs from day -250 to day -21, breakpoints are NYSE fifths. So the membership that earns day t's return uses nothing later than the close of day t-1. That makes the selection point-in-time by construction, and it means the paper portfolio changes its members a little every day at no charge (see Fills and costs).

No gated loader exists for these files, and `common.benchmark` is not used (its SPY file starts in 2016). `run.py` has its own loader, and it must:

1. keep only rows whose date string is `<= trial.visible_end` **before** any number is parsed, for both sections of the portfolio file and for the factor file;
2. assert the latest date in each frame is `<= trial.visible_end` and that no frame holds a 2026 row;
3. fail loudly on a missing value inside any holding window (there is none to 2009 in the five cells used most).

Nothing in `trials/small_loser_year_end/` or anywhere else opens rows after the trial's visible end by any other means.

## Rule

Everything below is the default (variant 1). A variant changes only what its line says.

- **Portfolio (universe filter):** the value-weighted `SMALL LoPRIOR` cell: the smallest NYSE size fifth crossed with the lowest fifth of return over days -250 to -21. Point-in-time as described above; the size rank at the entry close uses that close itself, which a real order placed minutes before the close would know to within the last minutes' move.
- **Entry:** at the close of the last December session. The first return earned is that of the first January session.
- **Exit:** at the close of the 5th January session.
- **Return of a turn:** the compounded daily returns of the sessions after the entry close through the exit session (5 sessions for the default), times `(1 - cost of the turn)`; see Fills and costs. Sessions are the dates in the file (special closures are simply absent).
- **A turn belongs to the year it is sold in.** The turn sold in January 2010 is the first judged one; the turn bought in December 2025 is never completed and never counted (2026 is not read).
- **Sizing:** the whole account at each turn. Whole shares are meaningless here: the cell is several hundred mostly tiny stocks weighted by market value, the file holds no prices or member lists, and $30,000 across about 500 names is $60 a name before value weights, less than one share of many.
- **Slots:** none; the account holds one portfolio or the market. Does not apply.
- **Order prices as limit orders:** not possible, the data has no price, high or low. `limit_fills` does not apply; the cost of the turn stands in for the fill.
- **Bars end while held:** does not apply. French's cell returns include CRSP's delisting returns as he computes them; there is no single position to lose its bars.
- **Kill rule, cash limit, pre-report entry block (AGENTS.md):** skipped. They are rules for single-stock positions in the Drift and overlay layers; a five-session holding of a paper portfolio has no report dates and no layer to kill. The verdict must repeat that these were skipped.

## Tuning variants

Twelve, all listed now. Portfolio A = `SMALL LoPRIOR`. Portfolio B = half `SMALL LoPRIOR` and half `ME2 PRIOR1` (the losers of the two smallest size fifths), each half compounded over the window on its own and the two averaged. All value-weighted. "L1, L2, L5" = entry at the close of the last, 2nd-last, 5th-last December session; "J3, J5, J10" = exit at the close of the 3rd, 5th, 10th January session. Sessions held in brackets.

1. A, L1, J5 (5). The literature default: Keim's first five January sessions, in the cell Reinganum and Roll point to, bought after the last day on which a loss can be realised.
2. A, L2, J5 (6). Adds the last December session (Roll's turn of the year begins there).
3. A, L5, J5 (9).
4. A, L1, J3 (3).
5. A, L1, J10 (10).
6. A, L5, J10 (14). The closed-end fund trial's window; Lynch, Puckett and Yan compare the last ten December sessions with the first ten of January.
7. B, L1, J5 (5).
8. B, L2, J5 (6).
9. B, L5, J5 (9).
10. B, L1, J3 (3).
11. B, L1, J10 (10).
12. B, L5, J10 (14).

Not variants, fixed for all twelve: value weights (the equal-weighted section is reported beside the result as a description only, because equal weights lean on the tiniest names where closing prices bounce between bid and ask); no condition on whether the year was a down year (reported as a split only; conditioning would leave four or five turns to judge).

**Tuning data:** the 26 turns sold January 1984 to January 2009, after the 1983 papers. Two eras: sold 1984-1999 (16 turns) and 2000-2009 (10 turns). Turns before 1984 are printed for context and choose nothing.

**Choice, fixed now.** For each variant compute, after base costs: the mean turn excess in each era, the median turn excess over the 26 turns, and the two placebo shares (below). The default is chosen unless a challenger beats it on all four of: mean turn excess in 1984-1999, mean turn excess in 2000-2009, median turn excess over the 26 turns, and the lower of its two placebo shares (not below the default's). Among such challengers: highest median over the 26 turns, then lowest number. Every variant is logged with `Trial.tune`. The median is used because one turn (sold January 2001, +33 points over ten sessions in the earlier screen) would otherwise choose the variant.

What is already known, so nobody mistakes it for a blind choice: the 12-07 screen (`toy_screen.log`, same file, value weights, data to 2009, no costs) showed small losers ahead of the market by 4.1 points at the year-ends of 1983-99 and 2.8 points at those of 2000-08 (ahead in 56% of them) over the default window, and by 5.7 and 6.4 points over the L5-J10 window. The data to 2009 is development data for every trial, so this is allowed; it is why the choice rule and the costs are fixed here first.

## Tuning gate

The trial is judged only if the chosen variant, on the 26 turns sold 1984-2009 and after base costs, has all of:

- mean turn excess over the market above zero,
- account excess over the market above zero (definition under Benchmark and idle cash),
- the lower of its two placebo shares at 70% or more.

Otherwise it ends in tuning: nothing is frozen, no row after 2009 is read, and the status doc records "ended in tuning". Costs in tuning are today's (see Fills and costs), not the far higher costs of 1984-2009, so a pass here says the effect was large enough to matter at today's costs, not that it was tradeable then.

## Pass mark

Fixed now, for the frozen variant, on the 16 turns sold January 2010 to January 2025, after base costs. The judge stage loops over the five blocks in order with the same parameters: `freeze`, reload with the new `visible_end`, compute the record over the window `freeze` returns (turns sold from January 2010 through the newest block: 3, 6, 9, 12 and 16 turns), `record`, and stop if a record comes back `dead`.

- `excess` = account excess over the market in points a year, idle months in the market.
- `placebo_share` = the **lower** of two shares: the share of the 200 random-date placebo accounts and the share of the 200 neighbour-portfolio placebo accounts whose account excess is below the rule's.
- `extra_ok` (decides only at the last block; on earlier blocks it is computed pro rata and recorded) = all of:
  - the turn excess after base costs is above zero in at least **11 of the 16 turns** (69%; at even odds that happens by chance about one time in ten, and the costs make the odds worse than even);
  - the mean turn excess is still above zero at **double the stock-side cost**;
  - the mean turn excess after base costs of the eight latest turns (sold January 2018 to January 2025) is above zero, because the published decay is the main risk.
- Pass: `excess` above zero, `placebo_share` of 90% or more, `extra_ok`. Shadow candidate: the same with 70% to 90%. Anything else fails.
- **Ceiling:** a pass and a shadow candidate lead to the same thing, a forward no-orders shadow of a real basket of single stocks. No paper order follows from this trial.

Three turns a block make the early records noisy; with the lower of two shares, a small real effect can die at the first block. That is accepted. A dead or failed trial is not registered again with another window or cell.

Register with:

```
Trial.register(
    "small-loser-year-end", LEDGER, protocol="standard", max_variants=12,
    question="Do the smallest beaten-down US stocks (French SMALL LoPRIOR, value-weighted), bought at the end of December and sold in early January, beat the market over the same days after costs?",
    benchmark="Ken French daily market return (Mkt-RF + RF), a substitute for SPY; idle months held in the market",
    pass_mark="16 turns sold Jan 2010-Jan 2025, after costs (1.0% a side smallest fifth, 0.5% second fifth, 2% of the portfolio re-traded per extra session, 10 bps a side on the market fund): account excess over the market > 0; lower of two placebo shares (200 random-date accounts, 200 neighbour-portfolio accounts) >= 90% = pass, >= 70% = shadow candidate; needs 11+ of 16 turns ahead, mean turn excess > 0 at double stock cost, mean of the last 8 turns > 0. Ceiling: a no-orders shadow, never an order",
)
```

## Benchmark and idle cash

- **Benchmark:** Ken French's daily market return, `Mkt-RF + RF` (all CRSP US stocks, value-weighted, dividends included). It is a **substitute for SPY**: the SPY file on disk starts in 2016, the tuning turns start in 1984 (before SPY existed), and the cells and the market come from the same CRSP closes on the same sessions, so the comparison is like for like. The verdict names the substitute.
- **Idle cash:** the rule is in its portfolio for 3 to 14 sessions a year. For the rest of the year the account holds the market, not cash; otherwise it would trail a fully invested benchmark by construction. So the account earns the market's return on every session except the held sessions of each turn, where it earns the portfolio's, and it pays the cost of the turn at each exit (which includes 10 bps a side for selling and rebuying the market fund).
- **Account excess** = the account's annual return less the market's, in points a year, measured from the entry close of the first counted turn to the entry close of the first uncounted turn (December 2025 for the last block, inside the visible data), so every window is a whole number of years.
- **Turn excess**, reported beside it for every turn: the turn's return after costs less the market's return over the same sessions. Mean, median, number above zero, worst turn, and the same before costs. With one turn a year the account excess is close to the mean turn excess; both are printed.
- Also reported: the market bought and held over the same days (the benchmark itself); the account with idle months in bills (`RF`) to show how much of the account's return is simply the market; the worst turn of the account and of the market. No deposits are assumed, so there is no "SPY with the same deposits" row.

## Placebo

Two kinds, 200 accounts each, through the same engine (same sessions held, same costs for the cell's size fifth, idle months in the market, same account window). Same seeds in tuning and in judging.

- **Random dates (seeds 1000-1199).** For each counted turn sold in January of year Y, the same portfolio is held for the same number of sessions starting on a random session, drawn so the whole window lies between the first February session and the last November session of year Y. That is about 200 possible start days a year (207 to 212 sessions in each February-November of 1984-2009), all inside the visible data and none touching the turn of the year. This asks whether the turn of the year is special for this portfolio or whether any week does as well.
- **Neighbour portfolios (seeds 2000-2199).** For each counted turn, the same calendar window in one cell drawn at random from the eight non-loser cells of the two smallest size fifths (`ME1 PRIOR2`, `ME1 PRIOR3`, `ME1 PRIOR4`, `SMALL HiPRIOR`, `ME2 PRIOR2` to `ME2 PRIOR5`), the same pool for all variants. This asks whether being beaten down matters or whether every small stock does the same in early January.

The ledger gets the lower of the two shares. Beside them, as descriptions that enter nothing: the same calendar windows in all 25 cells (a table, with `ME1 PRIOR2`, `ME2 PRIOR1`, `ME2 PRIOR2`, `ME3 PRIOR1` and `BIG LoPRIOR` picked out), and the split by whether the market fell in the year before the turn. A placebo of random single stocks on the same days, which AGENTS.md asks for, cannot be built: the files hold no single stocks. The neighbour cells are the nearest thing.

## Paired histories

40 for the frozen variant on the judging turns (and for the chosen variant in tuning), seeds 0 to 39. Nothing here has a fill to draw, so each history draws, turn by turn: the stock-side cost, uniform between half and double the base; the entry, at the fixed close or one session earlier (even odds); the exit, at the fixed close, one session earlier or one later (a third each). An account buying a few dozen thin names would not finish at one close, which is what the date draws stand for. Each rule history is paired with one random-date placebo history on the same seed (same costs, same lengths). Report the median and worst account excess, the share of histories ahead of the market and the share ahead of their paired placebo. These do not enter the ledger record.

## Fills and costs

The data has no fill, spread or volume, so one fixed cost per turn stands in for them.

- **Stock side, base: 1.0% a side for a cell of the smallest size fifth, 0.5% a side for a cell of the second fifth.** Portfolio B pays each on its own half.
  - Why a whole spread a side and not half: in late December the recorded closes of such stocks are mostly at the bid and in early January mostly at the ask (Keim 1989). A real buyer pays about a full spread over the December close the data uses, and a real seller receives about a full spread under the January close.
  - Why 1.0% and 0.5%: measured effective spreads (full) were 0.99-1.24% at the median and 1.24-1.76% on average for stocks under $100 million, 0.36-0.64% and 0.48-0.91% for $100-250 million, 0.17-0.37% and 0.24-0.51% for $250-500 million, in 2013 with stocks under $2 left out (SEC staff, Collver 2014); 1.05% for the smallest third of stocks outside the S&P 500 and 0.45% for the middle third in 2019-22 (Dyhrberg, Shkilko and Werner); the mean spread paid by published anomaly portfolios was 0.67% in 2014 (Chen and Velikov). Figures as read in the 12-14 trading-cost review (`artifacts/small-cap-2026-12-14/research_notes/.../trading_costs.md`, in the `month-end-shadow` worktree). Where the cell's value weight sits among those buckets is my assumption; the file gives no market values.
- **Members changing:** the cells are re-formed every day for free. Each session held after the first adds 2% of the round-trip stock cost (2% of the portfolio assumed replaced a day; published 12-month momentum portfolios turn over 14% to 35% a month). An assumption the data cannot check.
- **Market fund:** 10 bps a side to sell it at entry and rebuy it at exit (AGENTS.md), 0.2% a turn.
- **Cost of a turn** = round-trip stock cost x (1 + 0.02 x (sessions held - 1)) + 0.2%, taken off the turn's return at the exit. Portfolio A: 2.28% (3 sessions), 2.36% (5), 2.40% (6), 2.52% (9), 2.56% (10), 2.72% (14). Portfolio B: 1.76%, 1.82%, 1.85%, 1.94%, 1.97%, 2.09%.
- **Double cost** (part of the pass mark): the stock side doubled, 2.0% and 1.0% a side, the market fund unchanged. Default turn: 4.52%. It stands for what the base leaves out: stocks under $2, December spreads wider than the yearly average (Clark, McConnell and Singh 1992), and the price a buyer moves in names that trade a few thousand dollars a day.
- Also reported: the result with no costs, and the cost at which the mean turn excess reaches zero.
- The paper account's measured entry fills (0.3% to 0.7% above the open) are for liquid stocks at the open and do not apply; the base here is higher.

## Account size

$30,000, long only, the whole account in the portfolio for the held sessions. The figure is nominal: nothing in the result depends on it, because the data is a return series with no prices. A real $30,000 account could hold perhaps 20 to 30 of the several hundred names, so its turn would be far noisier than the cell's and would pay wider spreads than the cell's value-weighted average if it reached into the smallest names. The result says nothing at any account size about fills.

## Counts on data to 2009 (no returns)

Counted with a throwaway trial in a temp ledger, rows cut at 2009-12-31 before parsing.

- 22,026 sessions from 1926-11-03 to 2009-12-31 in both sections; every portfolio day has a market row; no missing value in `SMALL LoPRIOR`, `ME1 PRIOR2`, `ME1 PRIOR3`, `ME2 PRIOR1` or `ME2 PRIOR2`, in either section.
- 83 complete turns sold January 1927 to January 2009. Tuning turns: 26 (16 sold 1984-1999, 10 sold 2000-2009).
- Judging turns: 16, sold January 2010 to January 2025: 3, 3, 3, 3 and 4 by block.
- December 2009 has 22 sessions in the cut data, so the turn sold January 2010 has its entry days in the tuning data for every variant; its January days are first read at the first freeze.

## What the data cannot show

- **Whether anyone could have earned it.** No spreads, no volumes, no single stocks. The cost is a stand-in built from spread studies of other years and other samples. Bhardwaj and Brooks (1992) found the January excess of low-priced stocks did not cover the costs and the bid-ask bias of the time.
- **How much of the measured return is bid-ask bounce.** CRSP closes are trades, not mid-quotes. If December closes sit at the bid and January closes at the ask, part of the cell's turn-of-year return is a move from bid to ask that no buyer receives. The full-spread-a-side cost is meant to take that back; whether it takes back enough is unknowable here. The equal-weighted section is worse on this and is why it is description only.
- **What a small account would hold.** The cell is several hundred names; the account could hold a few dozen. Which few dozen, and whether the liquid ones among them carry the effect, is exactly what a forward shadow would have to find out. Lynch, Puckett and Yan find the effect strongest in stocks institutions do not trade, which are the hardest to buy.
- **The daily re-forming of the cell,** charged by assumption only.
- **Buying at the close.** The rule buys at the last December close and sells at a January close. Closing auctions in the smallest names are thin or absent; the paired histories' date draws are the only allowance.
- **Costs in the tuning years** were several times today's, so the tuning figures overstate what was earnable then.
- **Sixteen turns.** One year in sixteen moves the mean by a sixteenth of its own size; the earlier screen had one turn of +33 points. The 11-of-16 condition is there because the mean alone proves little.
- **Cleanliness.** The 16 turns are not untouched for this mechanism: `cef-year-end-basket` read the same turns in closed-end funds on 2026-12-07 and passed (its worst turn was the one sold January 2016), so it is known that beaten-down closed-end funds rebounded over these windows; this result will be correlated with that one and is not independent evidence. French's size-crossed monthly portfolios were read to 2025 by `small-cap-quality-screen` (small caps trailed the market by about 3 points a year over 2010-2025), and his daily market series by the overlay trials. This file's rows after 2009 have not been read by any script here. The card's writer is a language model with general knowledge of how small stocks fared in recent Januaries; the rule was fixed from the papers and the 2009 screen, but it was not written blind in that sense.
- **Luck.** The ledger holds 18 trials; this is the 19th. About one in ten would pass by luck.
- Anything after 2025.

## Related earlier trials and how this differs

- `cef-year-end-basket` (2026-12-07, **passed**, paper trade from 2026-12-15): the same tax-loss mechanism in the 15 closed-end funds that fell most, real fund prices, $1,000 each in whole shares, bought at the open of the 5th-last December session and sold at the open of the 10th January session. This card uses stocks, not funds; paper portfolios, not tradeable prices; and cannot lead to an order. It does not re-test the fund rule. If small stocks show nothing beyond what the funds show, the fund basket stays the only year-end rule.
- `toy_screen.py` (2026-12-07 alpha search): a description of this same file to 2009, no costs, no placebo, no ledger. It is the lead this card turns into a trial. Not a failed trial.
- `small-cap-quality-screen` (2026-12-14, failed): a yearly accounting screen in French's size-crossed monthly portfolios, held all year. Same data family, different mechanism (no season, no prior-return sort).
- `index-deletion-rebound` (2026-12-07, failed): a rebound after forced selling of stocks dropped from an index; gone since 2019. A different forced seller and event.
- `insider-cluster-thin` (2026-12-17, failed), `small-cap-activist-13d` and `cef-activist-13d` (2026-12-14, failed): events in thin stocks on test4's price file from 2016. Different mechanisms and data. The status doc closed US small caps "on this data" and left this year-end idea open by name.
- No trial of the turn of the year in stocks is in the ledger, so this is not a failed trial under a new name.

## Sources

Opened and read:

- Lynch, Puckett and Yan, "Institutions and the turn-of-the-year effect: Evidence from actual institutional trades", Journal of Banking & Finance 49 (2014) 56-68. December 1999 to January 2005: abnormal returns in the first ten January sessions exceed those of the last ten December sessions by 3.9 points across all stocks, 6.8 in the smallest NYSE size fifth, 14.0 among extreme losers of January-November and 16.6 for the smallest extreme losers (equal-weighted); concentrated in down-market years (7.4 against 0.3); stronger in stocks with no institutional trading, which points to individuals. https://www.lehigh.edu/~xuy219/research/ToY.pdf
- Chen and Velikov, "Zeroing in on the Expected Returns of Anomalies", Fed working paper 2020-039 (JFQA 2023): the mean effective spread paid by published anomaly portfolios was 67 bps in 2014 and 111 bps on average after publication; a trade costs half the spread; estimators from daily prices overstate spreads by 25-50 bps after 2003. https://www.federalreserve.gov/econres/feds/files/2020039pap.pdf
- Novy-Marx and Velikov, "A Taxonomy of Anomalies and their Trading Costs", Review of Financial Studies 2016: spreads fall steeply with size and fell most outside the largest stocks in the 2000s; mid-turnover strategies such as momentum turn over 14% to 35% a month. https://mysimon.rochester.edu/novy-marx/research/ToAatTC.pdf
- The 12-14 trading-cost review (local, path above) for Collver, SEC staff paper on small-cap liquidity, September 2014 (https://www.sec.gov/marketstructure/research/small_cap_liquidity.pdf) and Dyhrberg, Shkilko and Werner, "The Retail Execution Quality Landscape", JFE 2025 (https://www.aeaweb.org/conference/2024/program/paper/5Gtsa7ra).
- `toy_screen.log` (local), the 12-07 description of this file to 2009.

From abstracts, search summaries or memory of the abstract; full text not opened:

- Keim, "Size-related anomalies and stock return seasonality", Journal of Financial Economics 12 (1983) 13-32: about half of the yearly size premium falls in January, and more than half of that in the first week of trading, most on the first day.
- Reinganum, "The anomalous stock market behavior of small firms in January: Empirical tests for tax-loss selling effects", Journal of Financial Economics 12 (1983) 89-104: the very large returns of the first few January days belong to small firms that fell in the prior year; small winners also do well in January but not in those first days.
- Roll, "Vas ist das? The turn-of-the-year effect and the return premia of small firms", Journal of Portfolio Management 9 (1983) 18-28: the effect runs from the last December session through the first four of January and is tied to the prior year's losers.
- Ritter, "The buying and selling behavior of individual investors at the turn of the year", Journal of Finance 43 (1988) 701-717: individuals' buy-to-sell ratio is below normal in late December and above it in early January. https://site.warrington.ufl.edu/ritter/files/2016/01/The-Buying-and-Selling-Behavior-of-Individual-Investors-at-the-Turn-of-the-Year-1988-07.pdf
- Keim, "Trading patterns, bid-ask spreads, and estimated security returns: The case of common stocks at calendar turning points", Journal of Financial Economics 25 (1989) 75-97: closes tend to be recorded at the bid in late December and at the ask in early January, which explains part of the measured return. https://econpapers.repec.org/RePEc:fth:pennfi:22-89
- Bhardwaj and Brooks, "The January anomaly: Effects of low share price, transaction costs, and bid-ask bias", Journal of Finance 47 (1992) 553-575: the effect is mostly one of low-priced stocks, and costs and the bid-ask bias explain why it was not traded away. https://ideas.repec.org/a/bla/jfinan/v47y1992i2p553-75.html
- Clark, McConnell and Singh, "Seasonalities in NYSE bid-ask spreads and stock returns in January", Journal of Finance 47 (1992): spreads are wider at the end of December than at the end of January, most in low-priced stocks. https://business.purdue.edu/faculty/mcconnell/publications/Seasonalites-in-NYSE-Bid-Ask-Spreads-and-Stock-Returns-in-January.pdf
- Haug and Hirschey, "The January Effect", Financial Analysts Journal 62(5) (2006) 78-88: still present in small stocks to 2004, after the 1986 tax reform. https://ideas.repec.org/a/taf/ufajxx/v62y2006i5p78-88.html
- Starks, Yong and Zheng (2006) on closed-end funds: the source of the fund trial, not used here.

What the sources imply for this card. The event that carries the effect is being small and down on the year; the days are the last December session or two and the first three to five of January; the buyers and sellers are individuals. That fixes the default. On decay: the papers stop in 2005 at the latest and none charges today's costs; the searches found no study of 2010-2025. The measured return is known to be inflated by bid-ask bounce and was not earnable at the costs of its time. The earlier screen already shows the effect thinning in 2000-08 (ahead in 56% of years). The honest prior is a small or zero net effect that fails the double-cost or the 11-of-16 condition; the trial is worth one run because a clear fail closes the stock version of the idea and leaves the fund basket as the only year-end rule.
