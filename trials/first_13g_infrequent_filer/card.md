# first_13g_infrequent_filer

Trial card, written 2026-12-17 before any run. Ledger name `first-13g-infrequent-filer`, protocol `small-cap` (tune on 2016-01 to 2019-12, judge 2020-01 to 2025-12 read once, benchmark IWM), `max_variants=8`.

The research agent's odds of a pass are about 6%. The published evidence finds the effect at the filing and nothing after it, so the honest prior is a fail, and a clear fail that closes the idea is a useful result. Nothing below may be changed after a result is seen. A pass leads at most to a no-orders shadow first.

## Question

An investor who crosses 5% of a listed company and declares itself passive must file a Schedule 13G. When the filer is one who rarely files such a form, and the filing falls outside the calendar filing waves, does buying the stock on the next session with a resting limit order and holding 20 sessions beat IWM, and beat random stocks of the same recent return and volatility bought the same day, after costs, on a $15,000 long-only account?

## Rule

Everything below is the default (variant 1). A variant changes only what its line says. Sessions are the dates of `common.benchmark(trial)`.

### Filings (the only data without a gated loader)

1. Source: the EDGAR quarterly form indexes in `/data/contextual/artifacts/alpha-2026-11-10/tender/idx/` (read-only; date only, no time of day). Only quarter files that start on or before `trial.visible_end` are opened; every row with `Date Filed` after `trial.visible_end` is dropped before anything else and the script asserts it, in every stage; `2026Q1.gz` is never opened.
2. Family rows: form type exactly one of `SC 13G`, `SC 13G/A`, `SC 13D`, `SC 13D/A`, `SCHEDULE 13G`, `SCHEDULE 13G/A`, `SCHEDULE 13D`, `SCHEDULE 13D/A`. The second spelling is the index's name for the same forms from 2024-12-18; both count everywhere. Line pattern and parsing: `PAT` in `artifacts/quant-factory/cycle-5/c5_13g_counts.py` (form, company name, CIK, date, accession number from the file name).
3. A filing = one accession number. A **first 13G** is an accession whose form is `SC 13G` or `SCHEDULE 13G`. It is usable only when it carries exactly two company numbers (the subject and the filer; 23,541 of the 23,787 first 13Gs of 2016-19 do).
4. Filing day `d` = its `Date Filed`. Reference session `r` = the last session on or before `d`. Entry session `n` = the first session after `d`. The filing may have been public before the close of `r` or only after it; either way `r`'s close is known before `n` opens.

### Subject company and its ticker (point-in-time)

- Ticker of a company number on day `d` = `issuer_symbol` (upper-cased, stripped) on the latest row of `common.insider(trial)` with that `issuer_cik` and `filing_date` strictly before `d` and at most 400 days before `d` (the most frequent symbol when one day has several). This is the ticker the company's own insiders wrote at the time, so it holds dead companies and reads nothing later than `d`.
- A company number is **listed** on `d` when that ticker has at least one `common.securities()` row of `kind == "common"`. Only `kind` and `name` of `securities()` are read; `first`, `last` and `bars` never, for any purpose.
- The filing is an event only when exactly one of its two company numbers is listed: that one is the subject, the other the filer. Both listed (a listed bank, fund group or corporate holder as filer: the index cannot say which is the subject) or neither: dropped.
- `test4/data/listed-identity-2026c` is **not used**. It maps only securities that were ever in test4's ranks 501 to 1,500 by dollar volume at some time in 2017-25, so choosing by it reads the future; it reaches 61% of this rule's tuning-years events (see Event counts).

### Filer and freshness

- **Infrequent filer:** the filer's company number appears on at most **two** other first-13G accessions, on any subject, listed or not, dated from `d - 365 days` to `d` inclusive.
- **Pair not on file:** the filer and the subject share no family accession (any of the eight forms) dated before `d`, anywhere in the index files from 2016Q1. This removes a holder moving from a 13D to a 13G and a holder who files a second original for a stake already reported. The index starts in 2016, so the test reaches back one year in 2017 and nine by 2025; it can only get stricter.
- Events need a year of index history: only filings with `d >= 2017-01-01` are events. In tuning, 2016 has none and the account sits in IWM.

### Filing waves (fixed by reasoning; nothing after 2019 can tune it)

Institutions and pre-IPO holders report on a calendar deadline, not on the day they bought, so a wave filing is stale and routine. Before the rule change the deadline was 14 February for stakes held at year-end. The tuning years show the wave's shape: among infrequent filers on stocks passing the filter in 2017-19, 899 first 13Gs came in the 15 days to 14 February, 118 in the 15 days before that, 44 earlier in January, 45 in the 14 days after the deadline, against about 23 in an ordinary half-month. So the wave runs from the day after the period ends to two weeks past the deadline.

- **All years:** filings dated in January or February are never events.
- **From filings dated 2024-10-01** (the SEC's new deadlines apply from 2024-09-30: 45 days after each quarter-end for institutions and exempt holders, so 15 May, 14 August and 14 November join 14 February): filings dated **1 April to 29 May, 1 July to 28 August, or 1 October to 28 November** are also never events. That is the same window as January-February, quarter-end plus 1 day to deadline plus 14 days, applied to each new deadline.
- Left to trade from October 2024: 29 November to 31 December, March, 30 May to 30 June, 29 August to 30 September. The passive investor's own deadline fell from 10 days to 5 business days on the same date; that needs no rule.
- The result is printed separately for filings dated before 2024-10-01 and from that day (see Benchmark and idle cash). The split is reported, not part of the mark.

### Stock filter (at the reference session `r`, nothing later)

The subject's ticker passes when all hold:

1. it has a bar on `r` and at least 61 bars through `r` (a new listing or a new ticker has no 60-session history; its 13Gs are mostly pre-listing holders);
2. `raw_close` on `r` is at least **$5**;
3. the median of `raw_close * volume` over its last 20 bars through `r` is at least **$1,000,000**;
4. the standard deviation of its last 60 daily returns through `r` (adjusted closes) is at least **0.3%** (test4's floor for cash shells and stocks pinned to a buyout price);
5. no `securities()` row of the ticker has a name matching `ACQUISITION|MERGER|WARRANT| UNIT| RIGHT` (upper-cased). Points 4 and 5 barely bite in 2016-19 (5 events) and are there for 2020-21, when blank-cheque companies drew thousands of 13Gs; this is reasoned, not tuned.

`p60` = adjusted close on `r` over the adjusted close 60 bars earlier, less 1. `v60` = the standard deviation in point 4. Both feed the placebo.

Several qualifying filings on one stock with the same entry session are one signal.

### Entry

- On session `n`: a resting buy limit at **1.01 x the close of `r`** (adjusted prices), for `floor(0.10 * account equity at the close of r / raw_close of r)` whole shares. Zero shares: the signal is skipped and counted. The order rests for that one session and is then cancelled.
- Fills from `quant_research.backtesting.limit_fills.buy_limit_fill` with its defaults (5% of the day's volume, 0.1% trade-through).
- **10 slots of 10%.** A slot is taken when the order is placed and freed if nothing fills. A partial fill is kept as it is. With no free slot the signal is skipped; there is no waiting list. Signals competing on one session are ranked by fewer other first 13Gs by the filer, then higher 20-bar median dollar volume, then symbol.
- A name held or with a resting order is not bought again.

### Exit

- Hold **20 sessions**: the first exit order rests on the 20th session after the fill session. No stop, no target.
- A resting sell limit at 0.98 x the previous session's close for all shares, re-priced each session until everything is sold (`sell_limit_fill`, same defaults).

### Bars end while held

If the symbol has no bar for 5 consecutive sessions while held, the position is closed at its last close less **30%**, cash arriving on the fifth session; the same rule applies to placebos. The data does not say whether the name was bought out, renamed or failed, so one haircut covers all three. Shorter gaps are valued at the last close. Positions open on the last day of the window are marked at the last close. The result is also reported with the haircut at 0% and at 100%, for the rule and the placebos, and the verdict says so if the placebo share at 0% falls on the other side of the 70% or 90% mark.

### Prices

Share counts come from raw prices, returns from adjusted prices. `repair_factors` from `trials/insider_cluster_thin/run.py` runs on the bars first (the price file holds wrong adjustment factors). A fill at the limit pays the limit. A fill at the open pays the open plus 0.5% on a buy (never above the limit) and receives the open less 0.5% on a sale. Each trade in the trade list carries its largest one-day move.

## Tuning variants

Eight, all listed now. The literature gives no holding period after the filing: it measures about three days around it and reports nothing later. Variant 1 is therefore the shortest hold on the list with the research plan's filer cut.

| # | Hold (sessions) | Filer's other first 13Gs in 365 days | Buy limit over the close of `r` |
|---|---|---|---|
| 1 | 20 | at most two | 1% |
| 2 | 40 | at most two | 1% |
| 3 | 20 | none | 1% |
| 4 | 20 | at most two | 3% |
| 5 | 40 | none | 1% |
| 6 | 40 | at most two | 3% |
| 7 | 20 | none | 3% |
| 8 | 40 | none | 3% |

Choice on 2016-19, fixed now. For each variant run the base account and its 200 placebo accounts (see Placebo). A variant is eligible with at least 150 filled trades in the account (three seasons of events; the judged mark needs 300 in six years). The default is chosen unless an eligible challenger beats it on all three of: placebo share by at least 10 points, account excess over IWM, and mean matched excess across all filled signals (the statistic of the absolute mark). A variant with two or three changes (5 to 8) qualifies only if each of its single-change parents (2, 3 or 4) also has a higher mean matched excess than the default. Among qualifying challengers: highest placebo share, then highest mean matched excess, then lowest number. Every variant is logged with `Trial.tune`.

Known before the run: the limit hardly matters (476 of 483 default signals fill at 1%, 482 at 3%), and the 40-session variants can take at most 157 trades in the tuning years (150 with the stricter filer cut), so they sit at the edge of eligibility.

The research agent already looked once at 2017-19 with a near rule (`artifacts/quant-factory/cycle-5/c5_13g.py`, `c5_13g_placebo.py`): 529 events, bought at the open with no fill model, mean +1.26% against IWM over 20 sessions (t 2.1), median -0.05%, 49% of trades positive; the filer cut was chosen after seeing three groups. That look used the forward-reading identity list and counted a filer's filings only on mapped stocks; this card's event set is different (483 events, about three-fifths shared). Both are reasons the judging years, not the tuning years, carry the verdict.

## Checks before tuning

The dev agent does these first and writes them to `OUT/first_13g_infrequent_filer/checks.md`. None reads a return of the rule.

1. **Index structure.** For each visible calendar year, the share of first-13G accessions that carry exactly two company numbers. Under 90% in any tuning year: stop, the pairing does not hold. (After the freeze the same table is printed for 2020-25 and for both form names; it is reported, since by then the block is open.)
2. **Counts.** Reproduce the Event counts below to within a few events, or explain the difference.
3. **Twenty names by eye, offline.** From the default's 2017-19 signals sorted by (`d`, symbol), draw 20 with `random.Random(20261217).sample`. For each, compare the subject's company name in the index with the `securities()` names of the mapped ticker. If 3 or more of the 20 are a different company: stop, the Form 4 mapping is unusable.
4. **Twenty misses, offline.** Draw 20 the same way from first 13Gs outside January-February with no listed company number. Say how many subjects match by name a `securities()` common stock with a bar on `r` (foreign issuers whose insiders file no Form 4 are the expected case). Reported only.
5. **Ten fills by eye** against `buy_limit_fill`, drawn with the same seed, with their bar and limit.

## Tuning gate

The trial is judged only if the chosen variant on 2016-19, after costs, has account excess over IWM above zero and beats at least 70% of its 200 placebo accounts. Otherwise it ends in tuning: nothing is frozen, the judging window is not read, and the status doc records "ended in tuning". The excess is measured over the whole window, 2016-01-04 to 2019-12-31; events start in March 2017, so it is also printed from 2017-01-01.

## Pass mark

Fixed now, on 2020-01 to 2025-12, read once, after costs, for the frozen variant.

- `excess` = the account's annual return less IWM's bought and held over the same days, in points a year.
- `placebo_share` = the share of the 200 placebo accounts whose excess is below the rule's.
- `extra_ok` = all of:
  - at least **300 filled trades** in the account;
  - **the absolute mark:** across all filled signals (slots ignored), the mean matched excess is at least **+0.5%** an event. Matched excess of a signal = its net return less the mean net return of the stocks drawn for that signal in the 200 placebo sets, each traded through the same fill and exit rules;
  - **without the best trades:** with the best 2% of trades (rounded up) removed from the rule's filled signals and from each placebo set's, the rule's mean net return is above the median of the 200 placebo sets' means. The tuning-years look was a right tail with a median of zero;
  - the mean trade excess over IWM across all filled signals is above zero (an account can beat IWM on which signals happened to get the slots; `insider-cluster-thin` did in tuning).
- Pass: excess above zero, placebo share of 90% or more, `extra_ok`. Shadow candidate: the same with a placebo share of 70% to 90%. Anything else fails.

Register with `pass_mark="2020-25 after costs: account excess over IWM > 0 with idle cash in IWM; beats 90% of 200 same-day placebo accounts matched on 60-session return and volatility fifths = pass, 70% = shadow candidate; needs 300+ filled trades, mean all-signal excess over matched stocks >= 0.5% an event, all-signal mean above the placebo median with the best 2% of trades removed from both, and mean all-signal trade excess over IWM > 0"`.

## Benchmark and idle cash

- Benchmark: IWM bought on the first session of the window and held, from `common.benchmark(trial)`, dividends in the prices.
- Idle cash is parked in IWM, so the account and the benchmark are compared like for like. The account starts fully in IWM. On a day a stock buy fills, IWM is sold at that day's close for the amount; on a day a stock is sold, the proceeds buy IWM at that day's close. Whole shares, 10 bps a side, no slippage. The account is all IWM in January and February and, by the tuning-years counts, close to full of stocks for the rest of the year at a 20-session hold.
- Reported beside the account figure:
  - trade excess for the account's trades: each trade's net return less IWM's close-to-close return from `r` to its last exit session;
  - the same for **all filled signals**, slots ignored, $1,500 each through the same fill and exit rules: mean, median, share above zero, the mean without the best 2%, a t-statistic with trades grouped by entry month, the mean by calendar year, and the mean matched excess;
  - **before and after the rule change:** the all-signal table (count, mean net return, mean excess over IWM, mean matched excess) and the account's excess over IWM, for filings dated before 2024-10-01 and from that day, and within the later part by form name;
  - **filled against all signals:** for every signal, filled or not, the paper return from the close of `r` over the hold less IWM, no costs, for filled and unfilled signals with the count of each. `ipo-quiet-period-runup` lost here: the orders that filled were the stocks that then fell;
  - the all-signal means by filer count (none, one, two) and by volatility fifth.
- Also reported: the account with idle cash left as cash, the worst drop of the account and of IWM, the result at 50 bps a side, and the bars-end haircut at 0% and 100%.

## Placebo

200 accounts (seeds 1000 to 1199), in tuning and in judging.

- For each signal of the rule, a random stock on the same reference session `r` that: passes the same stock filter; is the Form 4 ticker of some listed company on `r` by the same 400-day rule (so the pool is reachable the way events are); sits in the **same fifth of `p60` and the same fifth of `v60`** as the event stock; is not itself a signal of the rule on that session; and is not held by that placebo account. Fifths are cut each session over the pool, the two sorts made separately (25 cells). A cell with fewer than 5 candidates falls back to the volatility fifth alone; such draws are counted.
- Then the same engine: the same limit, one entry session, hold, exit orders, slots (in the rule's signal order), bars-end rule, costs and IWM park. The placebo takes its random stock whether or not the rule's order filled.
- The same draws, traded with slots ignored, are the 200 placebo sets of the absolute mark and of the trimmed comparison.
- Why this match: by the tuning-years counts 47% of events sit in the most volatile fifth and 26% in the top fifth of prior return. A placebo of average stocks would credit the rule with whatever volatile recent winners did.

## Paired histories

40 for the frozen variant on the judging window (and for the chosen variant in tuning), seeds 0 to 39. Each history draws: the open slippage of every fill from 0.3% to 0.7%; a participation cap for the whole history from 2.5%, 5% or 10% of the day's volume; a random 10% of signals missed, which also changes which signals get the slots. Each rule history is paired with one placebo history on the same seed. Report the median and worst excess over IWM, the share of histories ahead of IWM and the share ahead of their paired placebo. These do not enter the ledger record; the base run and its 200 placebos do.

## Fills and costs

- `quant_research.backtesting.limit_fills`, defaults: at most 5% of the day's volume, a fill at the limit only when the day traded 0.1% through it, at the open when the open is already through the limit.
- `COST_PER_SIDE` (10 bps) on every fill, plus the open slippage above: about 1.2% a round trip for a trade that fills at both opens.
- The filing has no time of day. A filing made during the session of `d` has its first reaction inside `r`'s close; the published three-day effect is then mostly behind the first possible fill. That is a cost of the data, on the rule's side only.
- Not modelled: place in the queue, the order of the day's high and low, halts, an open with no trade.

## Account size

$15,000, long only, whole shares. A slot is about $1,500, 0.15% of a day's trading at the $1 million floor, so the 5% cap does not bind; a share priced above the slot cannot be bought. The result says nothing about a larger account.

## Event counts on 2016-19 (no returns)

Counted on a throwaway trial in a temp ledger, data to 2019-12-31, by `artifacts/quant-factory/cycle-5/c5_13g_counts.py`. The fill counts read the entry session's open and low; nothing else after `r`.

- Index 2016-19: 47,328 `SC 13G` rows in 23,787 accessions; 23,541 carry two company numbers, 246 one. No accession carries three, so joint filers do not arise.
- First 13Gs dated 2017-19: 17,490. One listed company number: 10,520; none: 4,596; both listed: 2,329; no filer row: 45.
- Of the 10,520: 7,173 in January or February; 998 under $5; 354 under 61 bars; 293 under $1 million a day; 128 with no bar on `r`; 3 by name; 2 by the volatility floor; 4 with no next session. **1,565 pass** (540, 517, 508 by year).
- Filer with at most two other first 13Gs: 556. Pair not on file before: **483 default events (171, 151, 161 by year)**, 33 to 66 in each month from March to December, on 340 stocks (62 stocks more than once). Filer with none: 310, then 288 (104, 85, 99).
- Fills on the entry session: limit at 1%: 476 of 483 (415 at the open); at 3%: 482 (478 at the open).
- Ten slots, every signal assumed filled: at most 294 of the 483 at a 20-session hold, 157 at 40. Filer with none: 240 and 150 of 288.
- Placebo cells before the Form 4 restriction: 2,782 liquid commons on a median day; candidates in the event's cell: median 154, 5th percentile 53, smallest 8.
- A Form 4 ticker within 730 days in place of 400 changes 483 to 488.
- The identity list maps 295 of the 483 events on their day (61%). With that list and the same rule there are 361 events.

## What the data cannot show

- **Whether the stake was already public.** A private placement announced in an 8-K, a prospectus naming the holder, a merger arbitrage position in a stock already pinned to a deal price, a company's partner taking shares: each yields a first 13G from an infrequent filer that tells the market nothing. Several first 13Gs on one stock on one day is the usual mark of a placement and is traded as one signal. The typical 13G filer has filed many before, so infrequent filers are an unusual tail and many are of these kinds.
- **The time of day of the filing**, hence how much of the reaction precedes the first fill.
- **Which security the 13G covers.** A 13G on a preferred, a note or a warrant of the same company looks the same in the index.
- **Who the filer is.** The index gives a name and a number; hedge fund, family office, founder or bank is not known, and the published 13G effects are for hedge funds.
- **Companies without Form 4 filings** (foreign issuers listed in the US) and filings where both parties are listed are lost: 4,596 and 2,329 of 17,490 first 13Gs in 2017-19, most of them unlisted subjects and large fund groups, the split not known. This is a selection by filing habit at the time, not by later survival.
- **The rule change.** The wave windows from October 2024 are reasoned from the pre-2020 wave around one deadline; whether the quarterly waves have that shape cannot be checked without reading the judged years. Only about five of the last fifteen months remain tradable, so the after-October-2024 figure will rest on few trades. The 2025 index was looked at for form names only (six rows of 2025Q2 printed while writing this card; the research plan counted form names by year); no event after 2019 was counted and no return read.
- **Why bars ended**, hence the flat 30% haircut; a ticker change looks like a delisting.
- **Wrong adjustment factors** the repair cannot see.
- **A right tail.** Half the events are in the most volatile fifth of stocks. A true mean of half a percent over 20 sessions cannot be told from zero in a few hundred such trades; the 0.5% mark and the trimmed comparison are there because a positive mean alone would not show it.
- **Scale** beyond $15,000, and anything after 2025.
- **Cleanliness.** The 2020-25 years of this price file were read by the activist 13D trials (2026-12-14), by `insider-cluster-thin` and `ipo-quiet-period-runup` (2026-12-17), and by 34 single-stock variants in test4. No 13G rule has read them. The verdict must say that activist 13D filings and insider clusters were judged on the same 2020-25 small-cap file. The ledger holds 24 trials; this is the twenty-fifth, so about two and a half lucky passes are expected among them.

## Related earlier trials and how this differs

- `small-cap-activist-13d`, `cef-activist-13d` (2026-12-14, failed): original Schedule 13D by a hand-listed activist, bought at the open, held 60 sessions, against SPY. A 13D declares an intent to influence and its published announcement return is about ten times a 13G's. This card trades the passive form, selects filers by a count and not a list, and uses limit orders, IWM and a matched placebo. The status row noted "small-company 13Ds by non-activists have no measured edge after 2010"; that was not run and is a different form.
- `insider-cluster-thin` (2026-12-17, failed: -7.9 points a year against IWM; looked fine in tuning through slot luck): the same protocol, price file, fill engine and IWM park; the event was insiders' purchases. Carried over: factor repair, the haircut at 0% and 100%, the all-signal table, and a condition on the all-signal mean so slots cannot carry the result.
- `ipo-quiet-period-runup` (2026-12-17, failed: -17.9 points a year; filled orders were the stocks that fell): carried over: the filled-against-all-signals table. Here 99% of signals fill, so that failure has less room.
- `guidance-rule-events` (2026-12-13, failed), `index-deletion-rebound` (2026-12-07, failed), `small-loser-year-end`, `month-end-long-treasury`, `leveraged-fund-creation`, `sector-fund-redemption` (2026-12-17, failed or dead), `cef-discount-small-large` (ended in tuning), the investor-day run-up (stopped at its event count): other events or funds; none reads ownership filings.
- A fail here closes the mechanism. It is not to be registered again with another filer count, hold, month set or size filter.

## Sources

- Edmans, Fang and Zur, "The Effect of Liquidity on Governance", Review of Financial Studies 26(6), 2013 (hedge-fund blocks): a 13G filing brings positive announcement returns, larger in liquid firms. Abstract read; the paper itself could not be opened. The author's own summary puts it at about one point over three days; the research plan's sub-agent read +0.7% to +0.8% for 1995-2010 and nothing after. https://www.nber.org/papers/w17567 and https://knowledge.wharton.upenn.edu/podcast/knowledge-at-wharton-podcast/the-choice-between-voice-and-exit-the-effect-of-liquidity-on-shareholder-commitment/
- Albuquerque, Fos and Schroth, "Value Creation in Shareholder Activism", Journal of Financial Economics 145(2), 2022: average announcement return 6.33% for Schedule 13D filings and 0.59% for Schedule 13G filings; for 13Gs "stock picking accounts for almost all" of it. Read in the introduction of the September 2020 version; sample years (1996-2017) are from the research plan, not checked. https://repec.cepr.org/repec/cpr/ceprdp/DP14995.pdf
- Karpouzis, Margaritis, Psillaki and Staikouras, "Hedge fund activism and short-term value creation prior to the initial filing: evidence from US firms", International Journal of Banking, Accounting and Finance 13(3), 2023: returns are abnormally high before disclosure; 13D and 13G targets both earn abnormal returns after the filing, well below the pre-filing 13D returns. Abstract only, no figures; the one published hint of anything after a 13G. https://ideas.repec.org/a/ids/injbaf/v13y2023i3p277-320.html
- Clifford, "Value creation or destruction? Hedge funds as shareholder activists", Journal of Corporate Finance 2008: the same funds' passive 13G blocks earn less at the filing than their 13D blocks. Known from summaries; figures not confirmed. https://alphaarchitect.com/academic-alpha-value-creation-hedge-funds-as-activists/
- SEC, "Modernization of Beneficial Ownership Reporting", release 33-11253, adopted 2023-10-10: the revised Schedule 13G deadlines apply from 2024-09-30 (45 days after the quarter-end for institutions and exempt investors; 5 business days for passive investors, as I recall the rule: the search summary confirmed the date and the 45 days only); structured filing from 2024-12-18. https://www.sec.gov/news/press-release/2023-219 and https://corpgov.law.harvard.edu/2023/11/26/sec-adopts-final-rules-to-amend-beneficial-ownership-reporting-rules/
- The research plan and its looks: `artifacts/quant-factory/cycle-5-plan.md` (rank 1), `cycle-5/c5_13g.py`, `c5_13g_placebo.py`; this card's counts: `cycle-5/c5_13g_counts.py`.

What the sources imply for this card. A 13G is worth 0.6% to 1% at the filing, in about three days, and the papers that measure it are about hedge funds before 2018. Nobody reports a drift afterwards with a figure, and nobody has tested infrequent filers. The first fill here comes a session after the filing, a round trip costs about 1.2%, and the tuning-years look had a median of zero. The 20-session hold and the filer count come from the research plan's look, not from the literature. The honest prior is a fail.
