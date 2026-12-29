# insider_cluster_thin

Trial card, written 2026-12-17 before any run. Ledger name `insider-cluster-thin`, protocol `small-cap` (tune on 2016-01 to 2019-12, judge 2020-01 to 2025-12 read once, benchmark IWM), `max_variants=15`.

## Question

When three or more officers and directors of the same thinly traded US company buy its shares on the open market within a month, does buying the stock after the filings are public, with resting limit orders, and holding about three months beat IWM and random similar stocks after costs, on a $30,000 long-only account?

## Rule

Everything below is the default (variant 1). A variant changes only what its line says.

### Qualifying purchase (one Form 4 row)

A row of `common.insider(trial)` counts when all of these hold:

1. `form == "4"`. Amendments (`4/A`) are never read: not as purchases and not to correct an original.
2. `trans_code == "P"` and `acquired_disposed == "A"`, `price > 0`, `shares > 0`. Value = `shares * price`.
3. The reporter is an officer or a director (`officer or director`). A reporter who is a 10% owner and not an officer is dropped (`ten_percent_owner and not officer`): that is how funds and their board deputies file. Reporters flagged only `other` or only `ten_percent_owner` are dropped by the same test.
4. `security_title` matches `(?i)common|ordinary|class [ab]` and does not match `(?i)unit|preferred|warrant|note|beneficial interest|depositary`.
5. Not a planned trade and not an offering: `rule_10b5_1` is not true, and `footnotes` does not match `(?i)10b5-?1|offering|private placement|underwrit|reinvest|purchase plan|401\(k\)|subscription|rights`. (The 10b5-1 column is empty before April 2023, so the footnote text carries that test in tuning.)
6. `issuer_symbol`, upper-cased and stripped, has a bar on `trans_date`, and `price` is within 20% of that day's `raw_close`. No bar on that day: dropped.
7. Rows of one issuer with the same `trans_date`, `shares` and `price` count once (the same purchase filed by two related reporters).

### Public day

Public day of a row = the later of `filing_date` and the New York calendar date of `accepted_at` (when present). The filing is treated as public only after the close of that day. `accepted_at` is used only to make a filing later, never earlier: 73% to 81% of purchase rows filed in 2015-2019 have no `accepted_at`, and the rule that is tuned must be the rule that is judged.

### Cluster

For an issuer (`issuer_cik`), on each public day `d` that brings a new qualifying purchase:

- window = qualifying purchases with public day `<= d` and `trans_date` in `[d - 30 calendar days, d]`;
- cluster when the window holds at least **3 distinct `reporter_cik`** and its total value is at least **$100,000**;
- no cluster for an issuer within 90 calendar days after its previous cluster day.

### Universe filter (point-in-time, at the reference session)

Reference session `r` = the last session on or before `d`. Sessions are the dates of `common.benchmark(trial)`. The stock passes when:

- its symbol has a bar on `r` and at least 60 bars within the 70 sessions ending at `r`;
- thin and small: the median of `raw_close * volume` over its last 60 bars is between **$100,000 and $5,000,000** (volume in the file is unadjusted, checked on reverse splits before 2020, so the raw close is the right price);
- `raw_close` on `r` is at least **$2**;
- its `kind` is not `etf`, `fund`, `spac`, `preferred`, `unit`, `right` or `depositary`, where the kind of a reused symbol is that of the `securities()` row with the latest `first` on or before `r`. No other use of `first`, `last` or `bars`.

There is no share count in the data, so "small" is defined by dollar volume and price only.

### Entry

- Entry sessions are the three sessions after `r` (when `d` is a session, the first is the next session).
- A resting buy limit at **1.02 x the close of `r`** (adjusted prices), for `floor(0.10 * account equity at the close of r / raw_close of r)` whole shares. Unfilled shares rest on the second and third session at the same limit, then are cancelled. One order per name per day.
- Fills from `buy_limit_fill` with its defaults (5% of the day's volume, 0.1% trade-through).
- A slot is taken when the order is placed and freed if nothing fills in three sessions. A partial position is kept as it is.
- 10 slots. With no free slot the signal is skipped; there is no waiting list. Several signals on one day are ranked by more insiders, then larger total value, then symbol.
- A name already held or with a resting order is not bought again.

### Exit

- Hold **60 sessions** counted from the first fill day. No stop, no target.
- From the next session, a resting sell limit at 0.98 x the previous session's close for all shares, re-priced each session until everything is sold (`sell_limit_fill`, same defaults).

### Bars end while held

If the symbol has no bar for 5 consecutive sessions while held, the position is closed at its last close less **30%**, cash arriving on the fifth session. The data does not say whether the name was bought out or failed, so one haircut covers both; the same rule applies to placebos. Shorter gaps are valued at the last close. Positions open on the last day of the window are marked at the last close.

### Fill prices

Share counts come from raw prices, returns from adjusted prices. A fill at the limit pays the limit. A fill at the open pays the open plus 0.5% on a buy (never above the limit) and receives the open less 0.5% on a sell: the middle of the paper account's measured 0.3% to 0.7%. `COST_PER_SIDE` (10 bps) on every fill.

## Tuning variants

Fifteen, all listed now. Each changes the default only as stated.

1. Default (literature shape): 3 insiders in 30 days, $100,000, dollar volume $100,000 to $5,000,000, price $2 or more, limit 2% above the reference close for 3 sessions, hold 60 sessions, 10 slots.
2. 2 or more insiders.
3. 4 or more insiders.
4. Window of 10 calendar days.
5. Total value of $250,000 or more.
6. Total value of $25,000 or more.
7. At least one of the counted buyers is an officer.
8. Dollar-volume ceiling $2,000,000.
9. Dollar-volume ceiling $20,000,000.
10. Hold 20 sessions.
11. Hold 120 sessions.
12. Passive entry: limit at the reference close, resting 5 sessions.
13. 2 or more insiders and hold 20 sessions (any pair of colleagues, one month: the Alldredge and Blank shape).
14. 20 slots of 5% of equity each.
15. 2 or more insiders and total value of $250,000 or more.

Choice on 2016-19, fixed now. For each variant run the base account and 200 placebo accounts. A variant is eligible with at least 60 filled trades in the account. The default is chosen unless an eligible challenger beats it on all three of: placebo share by at least 10 points, account excess over IWM, and mean trade excess over IWM across all signals. Among such challengers: highest placebo share, then highest mean trade excess, then lowest number. Every variant is logged with `Trial.tune`.

## Tuning gate

The trial is judged only if the chosen variant on 2016-19, after costs, has account excess over IWM above zero and beats at least 70% of its 200 placebo accounts. Otherwise it ends in tuning: nothing is frozen, the judging window is not read, and the status doc records "ended in tuning".

## Pass mark

Fixed now, on 2020-01 to 2025-12, read once, after costs, for the frozen variant.

- `excess` = the account's annual return less IWM's bought and held over the same days, in points a year.
- `placebo_share` = share of the 200 placebo accounts whose excess is below the rule's.
- `extra_ok` = all of: at least 100 filled trades in the account; mean trade excess over IWM across all signals above zero; account excess still above zero at 50 bps a side instead of 10.
- Pass: excess above zero, placebo share of 90% or more, `extra_ok`. Shadow candidate: the same with a placebo share of 70% to 90%. Anything else fails.

Register with `pass_mark="2020-25 after costs: account excess over IWM > 0 with idle cash in IWM; beats 90% of 200 same-bucket placebo accounts = pass, 70% = shadow candidate; needs 100+ filled trades, mean all-signal trade excess over IWM > 0, and excess > 0 at 50 bps a side"`.

## Benchmark and idle cash

- Benchmark: IWM bought on the first session of the window and held, from `common.benchmark(trial)`, dividends in the prices.
- Idle cash is parked in IWM, so the account and the benchmark are compared like for like. The account starts fully in IWM. On a day a stock buy fills, IWM is sold at that day's close for the amount; on a day a stock sale fills, the proceeds buy IWM at that day's close. Whole shares, 10 bps a side, no slippage.
- Reported beside the account figure, because the account takes only part of the signals:
  - trade excess for the account's trades: each trade's net return less IWM's close-to-close return from its first fill day to its last exit day;
  - the same for **all signals**, slots ignored, $3,000 each through the same fill rules. Mean, median, share above zero, and a t-statistic with trades grouped by entry month.
- Also reported: the account with idle cash left as cash, and the worst drop of the account and of IWM.

## Placebo

For each signal the placebo replaces the stock with a random one that, on the same reference session, passes the same universe filter, sits in the same bucket, is not the signal stock, is not already held by that placebo account, and whose issuer had no qualifying purchase made public in the previous 90 days. Buckets: raw close $2 to $5, $5 to $15, $15 and over; median dollar volume $100,000 to $500,000, $500,000 to $2,000,000, $2,000,000 to the ceiling (a variant with a $20,000,000 ceiling adds $5,000,000 to $20,000,000). The placebo list then runs through the same engine: slots, limit orders, hold, bars-end rule, costs, IWM park. 200 placebo accounts, seeds 1000 to 1199, in tuning and in judging. On sampled 2016 days the smallest bucket held 24 eligible names.

## Paired histories

40 for the frozen variant on the judging window (and for the chosen variant in tuning), seeds 0 to 39. Each history draws: the open slippage of every fill from 0.3% to 0.7%; a participation cap for the whole history from 2.5%, 5% or 10% of the day's volume; a random 10% of signals missed, which also changes which signals get the slots. Each rule history is paired with one placebo history on the same seed. Report the median and worst excess over IWM, the share of histories ahead of IWM and the share ahead of their paired placebo. These do not enter the ledger record; the base run and its 200 placebos do.

## Fills and costs

- `quant_research.backtesting.limit_fills`, defaults: at most 5% of the day's volume, a fill at the limit only when the day traded 0.1% through it, at the open when the open is already through the limit.
- 10 bps a side on every fill, plus the open slippage above. Result also reported at 50 bps a side (part of the pass mark) and with the bars-end haircut at 0% and at 100%.
- Not modelled: place in the queue, the order of the day's high and low, halts, an open with no trade.

## Account size

$30,000, long only, whole shares. A slot is about $3,000, 3% of a day's trading at the $100,000 floor, so one day at 5% participation normally fills it. The result says nothing about a larger account: at $300,000 a slot would be 30% of a day's volume in the thinnest names.

## Event counts on 2016-19 (no returns)

Counted on a throwaway trial in a temp ledger, data to 2019-12-31.

- Purchase rows from 2015-10: 156,099; after the officer or director test 89,212; after the title, price and footnote tests 68,619; with a bar on the trade date and a sane price 45,575.
- Default: 1,534 clusters, 550 after the universe filter (95, 123, 164, 168 by year); 523 fill with the 2% limit in 3 sessions; 10 slots at 60 sessions take 150 and skip 400. Hence the all-signals table.
- Variants after the filter: 2 insiders 942; 4 insiders 316; 10-day window 422; $250,000 296; $25,000 735; officer required 481; ceiling $2,000,000 371; ceiling $20,000,000 778; 2 insiders and $250,000 492. Hold 20 takes 308 slots, hold 120 takes 80. Passive limit fills 439 of 550.
- Bars start 2016-01-04, so the first signal that can pass the 60-bar test falls about April 2016.

## What the data cannot show

- When a live reader would have seen the filing. Most rows before 2020 have no acceptance time, so every entry is at least one session after the filing day. Published work puts much of the price reaction in the first two or three sessions; this rule gives part of that up by design.
- The spread. Thin stocks trade 1% to 3% wide; the fill model charges the open slippage and 10 bps. The 50 bps run is the guard, not a measurement.
- Why bars ended (buy-out or failure), hence the flat 30% haircut.
- Company size. No share counts: a large company with a small float could pass, and "small" is a dollar-volume statement.
- Symbols. The Form 4 symbol is typed by the filer; about a third of purchase rows match no bar (unlisted issuers, typing errors, class suffixes) and are dropped. A reused ticker is one key in the price file.
- Offerings and planned trades are found only by footnote wording.
- Which insiders are routine buyers (Cohen, Malloy and Pomorski need three years of each insider's history; the file starts in 2015).
- Intraday order: a daily bar cannot say whether the low came before the high.
- Scale beyond $30,000, and anything after 2025.
- One history: the judging window is six years with one crash (insider buying bunches in sell-offs such as March 2020, so slots fill at those times), one small-cap boom and one bear market. Thin stocks trailed IWM's larger members over much of it; the placebo accounts carry that, the IWM comparison does not.
- Cleanliness: the listed price file for 2020-25 was read once by the 13D trials (2026-12-14), and insider purchases were read as a tilt on drift picks in large caps over 2018-2026 (2026-11-08, 2026-11-10). The verdict must say the window is not untouched for this data. The ledger holds 17 trials, so about 1.7 lucky passes are expected among them.

## Related earlier trials and how this differs

- 2026-11-08 and 2026-11-10, insider-buying tilt: insider purchases used to size or order earnings-drift picks in liquid large caps; behind the live rule in 32 of 40 histories. That tested insider buying as a modifier of another signal in stocks where the literature finds little; this is a standalone event rule in thin stocks, where the literature places the effect.
- 2026-12-14, `small-cap-quality-screen`: a yearly accounting screen on size-sorted portfolios; failed (ahead of 37% of placebos). No event, no insider data.
- 2026-12-14, `small-cap-activist-13d` and `cef-activist-13d`: outside activists' 13D filings, bought at the open, held 60 sessions, against SPY; failed (-0.27 and -1.29 points a trade). Different filer (outsiders taking 5%), different form, market orders, different benchmark. Same price file and the same 60-session hold, which is why the hold here comes from the insider literature and has 20 and 120 as listed variants.
- No standalone insider-purchase rule is in the ledger. A fail here closes the mechanism: it is not to be registered again with a different insider count or holding period.

## Changes after the pre-judge audit (2026-12-17, before the judging window was read)

The rule, the variants, the selection rule, the tuning gate and the pass mark are unchanged. Two things changed in how the data is treated and reported; the tune stage was rerun with them (same fifteen parameter sets) and the default was chosen again.

### Data repair: adjustment factors the raw price does not confirm

The price file holds wrong adjustment factors (spin-off ratios booked as splits, factors applied twice, factors dated a bar away from the raw price). Left alone, each becomes a one-day gain or loss that never happened. `repair_factors` in `run.py` runs on every symbol before anything else reads prices, so signals and placebos get the same treatment:

- factor = `raw_close / close`. A step in it of more than 15% between two bars of a symbol must show in the raw close of the same bar: the raw close moved the same way by at least half the factor's size (in logs).
- If not, the three bars either side are searched for a raw move within 25% (in logs) of the factor on a bar with no factor step of its own. Found: the factor is moved to that bar (the adjusted open, high, low and close of the bars between are rescaled). The nearest such bar wins.
- Not found: the factor is removed by rescaling every earlier adjusted open, high, low and close of the symbol.
- Raw closes and volumes are never changed. Smaller factor steps (ordinary dividends) are left alone.

2016-19: 49 symbol-days repaired (3 moved, 46 removed), listed in `tune.json` and `judge.json` under `factor_repairs`. One was inside the tuned base account (HCHC 2017-01-05, a trade booked at +120% that was about +35%). Variant 1 went from +8.74 to +5.04 points a year and from 99.5% to 98.5% of placebos.

What the repair cannot do, because the file does not hold it:

- a real split with no factor at all shows as a loss or gain in both series (SLGN 2017-05-30, UA 2016-04-08, MFCB 2017-07-14);
- on a spin-off the raw price falls by the value handed to the holder; with the false split factor removed that fall stays in the series as a loss (OSG 2016-12-01 -62%, EQT 2018-11-13 -46%);
- a symbol that passes from one company to another on consecutive bars.

Each trade in the trade list carries `largest_day_move`, the first day to check.

### Bars-end haircut: placebo share at 0% and 100%

The 30% haircut stays the recorded figure. It falls almost only on placebos (a stock pinned to a cash deal price ends its bars at about that price, and insiders cannot buy into a pending deal), so `bars_end_haircut` in `tune.json` and `judge.json` gives the excess, the placebo share and the placebo median with base and placebos both at 0% and at 100%. The verdict says so if the share at 0% falls on the other side of the 70% or 90% mark (`haircut_0_crosses_a_mark`).

### Other points for the verdict

- The ledger registered `max_variants=20` where this card says 15; only the fifteen listed were run, and a trial is registered once.
- The ledger holds 18 trials with this one, not 17.

## Sources

- Lakonishok and Lee, "Are Insider Trades Informative?", Review of Financial Studies 2001: the predictive power is in purchases and in small firms; sales carry none. https://ideas.repec.org/a/oup/rfinst/v14y2001i1p79-111.html
- Jeng, Metrick and Zeckhauser, "Estimating the Returns to Insider Trading", Review of Economics and Statistics 2003: purchases earn over 6% a year abnormal, a quarter of it in the first five days and half in the first month; no size difference in their portfolios. https://www.nber.org/papers/w6913
- Cohen, Malloy and Pomorski, "Decoding Inside Information", Journal of Finance 2012: only non-routine trades predict returns (82 bps a month value-weighted, 180 equal-weighted, 1986-2007). https://www.nber.org/papers/w16454
- Alldredge and Blank, "Do Insiders Cluster Trades with Colleagues?", Journal of Financial Research 2019: purchases clustered with a colleague's are followed by over 2% abnormal return in the next month, about 0.9 points more than solitary ones. https://ideas.repec.org/a/bla/jfnres/v42y2019i2p331-360.html
- Kang, Kim and Wang, "Cluster Trading of Corporate Insiders", working paper 2018 (1986-2016): about 40% of insider trades are in clusters; cluster purchases draw a stronger reaction at disclosure. Read from summaries only. https://www.interactivebrokers.com/campus/traders-insight/securities/stocks/what-corporate-insider-buying-can-tell-investors-evidence-from-academic-research/
- Biggerstaff, Cicero and Wintoki, "Insider Trading Patterns", 2015 (1986-2012): isolated purchases are followed by 115 to 160 bps in the next month, holding before and after Sarbanes-Oxley and in small and large firms; filings made after the close carry more. https://www.wichita.edu/academics/business/accountancy/documents/InsiderTradingPatternsWintokiNov2016.pdf
- Brochet on Sarbanes-Oxley section 403: with two-day reporting the three-day reaction to purchase filings rose from 0.59% to 1.89%. https://corpgov.law.harvard.edu/2009/10/30/sox-and-insider-trades/
- Zhao, arXiv 2602.06198 (2026, not refereed), purchases in $30 million to $500 million companies, 2018-2024: the reaction lasts two to three sessions, the 29-day drift is imprecise (t = 1.70) and a calendar-time portfolio that skips the first day earns no significant alpha. https://arxiv.org/abs/2602.06198

What the sources imply for this card. The effect is in purchases, in smaller firms and in clusters, and it is front-loaded: the older samples leave half of it after the first week, the one recent small-company sample leaves little after the first day for single purchases. That recent sample overlaps the judging window and points to a fail, so the honest prior is that this trial fails; clusters, a three-month hold and a capped limit are where the older evidence leaves room. None of the papers charges a thin stock's spread.
