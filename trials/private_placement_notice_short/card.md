# private_placement_notice_short

Trial card, written 2026-12-20 before any run. Ledger name `private-placement-notice-short`, protocol `recent` (tune on 2016-01 to 2019-12, judge 2020-01 to 2025-12 read once, benchmark SPY), `max_variants=3`. A short-side trial: backtest only, under the bullet "Short-side trials" of `AGENTS.md`. No short order goes to any account from this trial; a pass leads only to a no-orders shadow that records the broker's easy-to-borrow flag at each signal. 2026 is never read.

The research agent's odds of a pass are about 12%, and its odds have been poor guides. The published effect sits in small, cash-short companies that are hard to borrow; this rule can only trade liquid, seasoned ones. A clear fail that closes the idea is a useful result. Nothing below may be changed after a result is seen.

Why the recent protocol: the price file with dead names starts in 2016, and private placements by listed companies changed in size and kind after 2019, so older years would not describe the trade as it is now.

## Question

A listed company that sells shares or notes privately must file Form D within 15 days of the first sale. The buyers, mostly funds, buy at a discount, often with warrants, and can sell once the shares are registered or after six months. Does selling the company short at the open of the session after the notice, paired with an equal purchase of SPY, and covering 60 sessions later, earn more than SPY alone and more than the same short in random stocks of the same recent return and volatility over the same days, after trading costs and a borrow fee, on a $15,000 account?

## Rule

Everything below is the default (variant 1). A variant changes only the hold. Sessions are the dates of `common.benchmark(trial)`.

The engine is that of `trials/acquirer_s4_registration_short/run.py`: its index reader, Form 4 ticker, index tests, limit sale, SPY pair, slots, bars-end rule, placebo, paired histories and borrow-fee table are reused, not rebuilt. What differs is named where it differs: the event, the ticker guard, 61 bars in place of a year of bars, the holds, the marks, the split at $25 million a day and the seed.

### Filings (the only data without a gated loader)

1. Source: the EDGAR quarterly form indexes in `/data/contextual/artifacts/alpha-2026-11-10/tender/idx/` (read-only; date only, no time of day). Only quarter files that start on or before `trial.visible_end` are opened; every row with `Date Filed` after `trial.visible_end` is dropped before anything else and the script asserts it, in every stage; `2026Q1.gz` is never opened.
2. Rows used: form type exactly `D`, `424B4` or `424B1`. `D/A` and every other form are ignored. Line pattern: `^(D|424B4|424B1)\s{2,}(.*?)\s+(\d+)\s+(\d{4}-\d{2}-\d{2})\s+edgar/data/\d+/(\S+?)\.txt`.
3. A **notice** = one `D` row: a company number and a filing day `d`. The index cannot tell what was sold (shares, convertible notes, private debt, or shares paid to the sellers in an acquisition) or to whom. The rule takes them all.
4. **Not a blank-cheque company or a recent listing**, both from the index alone, as on the S-4 card:
   - the filer's index name, upper-cased, does not match `ACQUISITION|MERGER|BLANK CHECK`;
   - no `424B4` or `424B1` row carries the filer's company number from `d - 1,100 days` to `d` inclusive. A blank-cheque company comes to market on one of these forms and must merge within about two years, so the private money raised beside its merger falls inside the window whatever its name is by then, as long as the merged company keeps the blank-cheque company's number. A merger into a new holding company with a new number is not caught by this test; the printed list and the flags of the Judging procedure are for that. The test also removes companies that listed in the last three years, for which `AGENTS.md` sets a 25% borrow attack; this card's 5% attack is for seasoned stocks.
5. Reference session `r` = the last session on or before `d`. Entry session `n` = the first session after `d`. Either way the close of `r` is known before `n` opens.

### The stock (point-in-time)

- Ticker of the filer on day `d` = `issuer_symbol` (upper-cased, stripped; `""`, `NONE` and `NA` passed over) on the latest row of `common.insider(trial)` with that `issuer_cik` and `filing_date` strictly before `d` and at most 400 days before `d` (the most frequent symbol when one day has several; ties by alphabet). `test4/data/listed-identity-2026c` is **not used**: it reads the future.
- **Ticker guard (new on this card).** The signal is dropped when a Form 4 of any other company names the same ticker with a `filing_date` in the 400 days before `d`. A Form 4 ticker is free text, and a ticker passes from one company to another. In the tuning years this drops 8 of 120 signals: four that would have shorted the wrong company (Alkaline Water mapped to Aqua America's `WTR`, twice; Swift Energy to Swift Transportation's `SWFT`; Adhera Therapeutics, once Marina Biotech, to Moderna's `MRNA`) and four RealPage notices lost to one stray Form 4. The guard is fixed here from names alone; no return was read.
- The ticker must have a `common.securities()` row of `kind == "common"`, and no `securities()` row whose upper-cased name matches `ACQUISITION|MERGER|BLANK CHECK|\b(?:UNITS?|WARRANTS?|RIGHTS?)\b`. Only `kind` and `name` are read; `first`, `last` and `bars` never.
- Stock tests at `r`, nothing later:
  1. a bar on `r` and at least **61 bars** through `r` (the 60-bar measures need them; the S-4 card's year of bars would remove all of 2016, because the price file starts on 2016-01-04);
  2. `raw_close` on `r` at least **$5**;
  3. the median of `raw_close * volume` over its last 60 bars through `r` at least **$10,000,000**.
- `p60` = adjusted close on `r` over the adjusted close 60 bars earlier, less 1. `v60` = the standard deviation of its last 60 daily returns through `r`. Both feed the placebo. `dv60` = the median in test 3; a signal is in the **$25 million half** when `dv60` is $25,000,000 or more.
- Several notices on one stock with the same entry session are one signal.

### Entry

- No order when the low of `r` is 10% or more below the previous bar's close: the SEC's short-sale price test is then in force on `n`. Counted.
- On session `n`: a sell-short limit at **0.97 x the close of `r`** for `floor(0.05 * account equity at the close of r / raw_close of r)` whole shares, good for that session only. Zero shares: skipped and counted.
- Fill from `quant_research.backtesting.limit_fills.sell_limit_fill` with its defaults. A fill at the open receives the open less the trade's fill distance `u`, never less than the limit; a fill at the limit receives the limit. Unfilled: cancelled, skipped and counted.
- **10 slots of 5%.** A slot is taken when the order is placed and freed if nothing fills. With no free slot the signal is skipped; there is no waiting list. No new short when the open shorts' value at the close of `r` plus the new slot would exceed half the account's equity. Signals competing on one session are ranked by higher `dv60`, then symbol.
- A stock already short is not sold again; a later notice by the same company is a new signal once the first is covered.

### The SPY pair

The account holds SPY. Each short is paired with a purchase of SPY of equal size, so a slot earns SPY's return less the stock's total return (dividends owed by the short are in the adjusted prices). Base shares, pooled pair shares, cash and rounding exactly as on the S-4 card: the whole account buys SPY at the first session's close; pair shares are reset to the open shorts' entry value at each entry (SPY's open) and each cover (SPY's close); no interest either way. At ten open slots the book is 150% SPY and 50% short stock on 100% equity.

### Exit

- Hold **60 sessions**: buy to cover at the close of session `x` = the 60th session after `n`, at the close plus the trade's fill distance `u`. An order for the closing auction with no limit.
- No stop and no target. The 5% slot is the protection. The largest single-slot loss is reported.
- No bar on `x`: cover at the next bar's close.
- A short still open on the window's last session is closed there at the close plus `u`.

### Bars end while short

If the stock has no bar for 5 consecutive sessions while short, the short is covered at its last close plus `u`, cash moving on the fifth session, borrow fee charged to that day; the same rule for placebos. Companies that raise money privately include distressed ones, so this matters more here than on the S-4 card. A stock's bars end because it was bought (the last close is about the deal value), renamed (nothing was lost) or failed (the short gained more than this books), so the last close is fair or cautious for a short. No tuning-years signal lost its bars before the cover at any hold. The verdict reports how many trades ended this way, each by name with its last close and the reason if the name shows it. The result is also reported with the cover at the last close plus 10% and plus 30%, for the rule and the placebos, and the verdict says so if the placebo share falls on the other side of the 70% or 90% mark.

### Prices

Share counts come from raw prices, returns from adjusted prices. `repair_factors` from `trials/insider_cluster_thin/run.py` runs on the bars first. The repair cannot show what a holder received in a spin-off: the file books it as a price fall, which is a false gain for a short. Every trade with a one-day fall of 20% or more is listed by name in the verdict.

## Tuning variants

Three, all listed now.

1. Hold 60 sessions (default).
2. Hold 120 sessions.
3. Hold 40 sessions.

Where the default comes from. No paper gives a hold in sessions. The studies measure one to three years after the placement, and the buyers stay exposed for at least six months. What dates the trade is when the buyers can first sell. Placement contracts usually require the resale registration to be effective 60 to 90 days after closing, and the research plan's figure is about 100 days on average. The notice arrives up to 15 days after the first sale, and 60 sessions is about 87 calendar days after the notice. So the default covers the run-in to the first day the buyers' shares are usually saleable, the shape that worked in `ipo-lockup-expiry-short`. Variant 2 reaches the six-month date of Rule 144 and is the hold closest to the literature's own window; the literature would support it as readily as the default. Variant 3 is the short check. The default is the research plan's first trial, and the choice rule leans to it on purpose.

Choice on 2016-19, fixed now. For each variant run the base account and its 200 placebo accounts at a 1% borrow fee. A variant is eligible with at least two-thirds of its judging trade mark in the account (57 trades at 40 or 60 sessions, 36 at 120) and a mean net slot return above zero in the $25 million half of all filled signals. The default is chosen unless an eligible challenger beats it on all three of: placebo share by at least 10 points, account excess over SPY, and mean matched excess across all filled signals. Among challengers that do: highest placebo share, then lowest number. If the default is not eligible, the eligible variant with the highest placebo share is chosen (ties: lowest number); if none is eligible the trial ends in tuning. Every variant is logged with `Trial.tune`.

Known before the run. The research agent looked once at 2016-19 with a near rule (`artifacts/quant-factory/cycle-8/c8_looks.py`), at all three holds, with this card's cost stack but no slot limit, no whole shares, no index tests, no price test, no limit and no ticker guard:

| Hold | Events | Net mean / median | Positive | $25m+ half, net mean / median | $10m to $25m, net mean / median |
|---|---|---|---|---|---|
| 40 | 120 | +1.4% / +0.4% | 54% | not split | not split |
| 60 | 115 | +3.0% / +3.9% | 57% | +2.2% / +1.3% | +4.1% / +5.6% |
| 120 | 104 | +8.1% / +6.9% | 61% | +1.8% / -1.7% | +16.9% / +13.9% |

Against matched stocks, before costs: +4.7% at 60 sessions (t 2.1 by month; by year +0.9, +6.3, +7.2, +2.2) and +8.0% at 120. At 120 sessions the whole effect sits in the thinner half, the names least likely to be lendable, which is why a mark requires the $25 million half to be positive on its own and both halves are reported at every stage. The same agent rejected this form in cycle 6 as noise when tickers came from the forward-reading identity list (2016 lost 11% then, 1% with Form 4 tickers), so the result is fragile to the ticker mapping. This card's hold-60 account reproduces 90 of the look's 117 events (see Event counts).

## Checks before tuning

The dev agent does these first and writes them to `OUT/private_placement_notice_short/checks.md`. None reads a return of the rule.

1. **Counts.** Reproduce the Event counts below (funnel, signals by year, account trades by year at each hold with the slot limit). The trade marks are fixed on this card and do not move with the recount. A difference of more than 5 account trades at any hold means the rule was built differently: stop and report.
2. **The whole tuning list by name**: filing day, ticker, index name, the `securities()` names of the ticker, `dv60`. Mark every signal whose two names are different companies and every blank-cheque or newly merged company. The research agent read the 112 and saw none of either after the ticker guard. Three or more wrong companies: stop, the mapping is unusable.
3. **Engine self-checks (asserts in the script)**, as on the S-4 card: a slot whose stock and SPY are both flat loses exactly its costs; a slot whose stock rises 10% with SPY flat loses 10% more than that, to rounding.
4. **Ten fills by eye** against `sell_limit_fill`, drawn from the default's tuning signals with `random.Random(20261220).sample`, with their bar, limit and `u`.
5. **The index cut.** Print the newest date read from the index, the Form 4 rows, the bars and SPY; each must be on or before `trial.visible_end`.

## Tuning gate

The trial is judged only if the chosen variant on 2016-19, after costs at a 1% borrow fee, has account excess over SPY above zero, beats at least 70% of its 200 placebo accounts, and has a mean net slot return across all filled signals above zero. Otherwise it ends in tuning: nothing is frozen, the judging window is not read, and the status doc records "ended in tuning". The excess is measured over 2016-01-04 to 2019-12-31; the first signal is in May 2016.

## Pass mark

Fixed now, on 2020-01 to 2025-12, read once, for the frozen variant, everything net of costs at a 1% borrow fee unless a line says otherwise.

- `excess` = the account's annual return less SPY's bought and held over the same days, in points a year.
- `placebo_share` = the share of the 200 placebo accounts whose excess is below the rule's.
- **Net slot return** of a signal, slots ignored, no share rounding: SPY's return from its open on `n` to its close on `x`, less the stock's return from its sale price to its cover price, less 0.4% (10 bps on each of four sides), less the borrow fee on the short's value at each close from `n` to `x` at 1/252 of the annual fee a session.
- `extra_ok` = all of:
  - **trades:** at least **85 trades** in the account when the frozen hold is 40 or 60 sessions, at least **53** when it is 120 (see Event counts for how these were set);
  - **absolute mark, size:** the mean net slot return across all filled signals is at least **+2%** an event;
  - **absolute mark, against matched shorts:** that mean is above the mean net slot return of the stocks drawn for those signals in the 200 placebo sets (mean matched excess above zero);
  - **the lendable half:** the mean net slot return of the filled signals in the $25 million half is above zero;
  - **without the best trades:** with the best 2% of trades (rounded up) removed from the rule's filled signals and from each placebo set's, the rule's mean net slot return is above the median of the 200 placebo sets' means;
  - **at a 5% borrow fee** the account's excess over SPY is still above zero;
  - **without blank-cheque companies:** with the events flagged before any return was computed (see Judging procedure) removed, both absolute marks still hold.
- Pass: excess above zero, placebo share of 90% or more, `extra_ok`. Shadow candidate: the same with a placebo share of 70% to 90%. Anything else fails.

Register with `pass_mark="2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY > 0; beats 90% of 200 placebo accounts of same-day shorts matched on 60-session return and volatility fifths = pass, 70% = shadow candidate; needs 85+ trades (53+ at a 120-session hold), mean all-signal net slot return (SPY less the stock) >= 2% an event and above its matched placebo shorts, mean net slot return > 0 in the signals trading $25 million a day or more, above the placebo median with the best 2% of trades removed from both, account excess > 0 at a 5% borrow fee, and both absolute marks holding without events flagged as blank-cheque or newly merged companies before any return was read"`.

### Judging procedure

Two commands, so the audit sees the names before any return exists.

1. `judge-events`: freeze the chosen variant, build the 2020-25 signals, write `OUT/private_placement_notice_short/events_2020_25.csv` (filing day, ticker, index name, price-file names, `dv60`, bars through `r`, days since the company's last 424B4 or 424B1 if any is in the index) and print it. It computes no return and reads no price after each signal's `r`.
2. The audit reads the list and writes `flags.csv` in the same folder: the signals whose company was a blank-cheque company at the filing day or had merged with one in the three years before it, judged from the names and from what the company was, never from a price or a return, with a line of reason each. The file may be empty. The rule is not changed: flagged events stay in the account, in `excess` and in `placebo_share`. The audit also counts wrong-company matches; they stay in too and the verdict gives the count.
3. `judge`: refuses to run without the flags file, runs once and calls `record`.

## Benchmark and idle cash

- Benchmark: SPY bought at the first session's close of the window and held, from `common.benchmark(trial)`, dividends in the prices.
- The account is never in cash. It holds the same SPY as the benchmark, and each slot adds a short and an equal SPY purchase on top, so the account's excess over SPY is the sum of its slots' results and nothing else: with no signal the account is the benchmark. That is like for like.
- Reported beside the account figure, at each hold tried and for the frozen variant:
  - the net slot return for the account's trades and for **all filled signals**: count, mean, median, share above zero, the mean without the best 2%, a t-statistic with trades grouped by entry month, the mean by calendar year, the mean before costs, and the mean matched excess;
  - **both halves**, the same table: signals of $25 million a day or more, and of $10 to $25 million; and the upper half split again at $100 million (23% of tuning signals are companies of that size, such as Microsoft, Visa and Salesforce);
  - the same table for drug-like names (index name matching `THERAP|PHARM|BIO|MEDIC|GENE|ONCOL|HEALTH|SCIENCES`; 19 of the 112 tuning signals) and the rest, for the rule and for the placebo draws; this enters no mark;
  - the account at borrow fees of 0%, 1%, 5% and 10%, and the **break-even fee**: the annual fee at which the mean net slot return across all filled signals is zero, and the fee at which the account's excess is zero;
  - the worst single slot, the average of the worst 2% of slots, the worst drop of the account and of SPY, and the lowest and highest cash balance as a share of equity;
  - the trades that ended because bars ended, and the result with that cover at plus 10% and plus 30%; the signals skipped by each rule (price test, zero shares, unfilled limit, no slot, half-account limit, already short).
- The SPY file lacks two dividends (2016-03-18 and 2018-06-15, about 0.45% each), which understates SPY by about 0.4 points in 2018. Base shares and the benchmark hold the same SPY, so only the pair shares open across a missing dividend are touched. The first signal is in May 2016, so only 2018-06-15 counts: at most ten slots of 5%, about 0.2% of the account once, **against the rule, in the tuning years only**. The dividends are not put back (it would need amounts from outside the data; the S-4 card left them out for the same reason); the tuning report prints how many slots were open across 2018-06-15.

## Placebo

200 accounts (seeds 1000 to 1199), in tuning and in judging.

- For each signal of the rule, a random stock on the same reference session `r` that: is of kind common and passes the same name test and the same three stock tests (61 bars, $5, $10 million); is the Form 4 ticker of some company on `r` by the same 400-day rule, and that company has no `424B4` or `424B1` row in the prior 1,100 days; is not under the price test on `r`; sits in the **same fifth of `p60` and the same fifth of `v60`** as the event stock; has had no signal of the rule with an entry session in the 120 sessions up to `n`; and is not short in that placebo account. Fifths are cut each session over the pool, the two sorts made separately (25 cells). A cell with fewer than 5 candidates falls back to the volatility fifth alone; such draws are counted.
- Then the same engine: the same limit, fill distance `u` of the trade it shadows, hold, cover, slots (in the rule's signal order), half-account limit, bars-end rule, costs, borrow fee and SPY pair. The placebo takes its stock whether or not the rule's order filled.
- The same draws, traded with slots ignored, are the 200 placebo sets of the absolute marks and of the trimmed comparison, and give each trade its matched excess.
- Why this match: 46 of the 112 tuning signals sit in the highest fifth of 60-session volatility. A placebo of average stocks would credit or debit the rule with whatever volatile stocks did next.
- What it leaves open: **sector** and **size**. No sector data is on disk. One in six tuning signals is a drug developer, and biotech and electric-vehicle issuers rallied after placements in 2020-21 and fell in 2021-22, so part of the judged block is a regime bet that a random-stock placebo does not remove. The drug-like split shows part of this and enters no mark.

## Paired histories

40 for the frozen variant on the judging window (and for the chosen variant in tuning), seeds 0 to 39. Each history draws: the fill distance `u` of every trade, uniform on 0.3% to 0.7%; and a random 10% of signals missed (no borrow that day), which also changes which signals get the slots. Each rule history is paired with one placebo history on the same seed. Report the median and worst excess over SPY, the share of histories ahead of SPY and the share ahead of their paired placebo. These do not enter the ledger record; the base run and its 200 placebos do.

## Fills and costs

- Fill distance: one `u` per trade, uniform on 0.3% to 0.7%, drawn in signal order (entry session, then symbol) by `random.Random(20261220)` in the base run. The sale receives the open less `u`; the cover pays the close plus `u`. A placebo trade uses the `u` of the trade it shadows.
- 10 bps a side on both legs: four sides a slot. SPY trades at its open or close with no fill distance.
- Borrow fee: 1% a year in the base case on the short's value at each close; 5% as the attack the pass mark must survive; the break-even fee reported.
- A round trip costs about 1.56% of the slot at 40 sessions (0.4% + 1.0% + 0.16%), 1.64% at 60 and 1.88% at 120; at a 5% fee 2.2%, 2.6% and 3.8%.
- `sell_limit_fill` caps a fill at 5% of the day's volume; a $750 slot is under 0.01% of a day at the $10 million floor, so the cap never binds.
- Not modelled: the interest on the borrowed money behind the SPY pair, or the lack of interest on the short's proceeds; either works like a higher borrow fee, so the break-even fee is the room for both. Also not modelled: a recall of the borrowed shares, a halt, an auction with no trade, and the price test other than by the daily low of `r`.
- `AGENTS.md` asks a replay to model the account as it trades (kill rule, cash limit, pre-report entry block). This trial sends no order to any account, so the card models the short-side rules only.

## Account size

$15,000, whole shares. A slot is about $750. A stock priced above the slot cannot be shorted and is counted. The SPY pair is rounded for the book as a whole. The result says nothing about a larger account.

## Event counts on 2016-19 (no returns)

Counted on a throwaway `recent` trial in a temp ledger, data to 2019-12-31, by `artifacts/quant-factory/cycle-8/c8_formd_counts.py` (output: `c8_formd_counts.txt` beside it). The only prices read after `r` are the entry session's open (is it under the limit) and whether bars exist later. Every order is assumed filled and the half-account limit is not applied, so the engine's counts can be a few lower.

- Index 2016-19: 103,668 Form D rows (23,363, 24,874, 27,685, 27,746 by year) in 102,466 accessions.
- Dropped in this order: no Form 4 ticker 101,540 (private funds and private companies); ticker not a common stock in the price file 765; ticker also named by another company 15; no next session 1; no bar on `r` 254; blank-cheque name 7; prospectus in the prior 1,100 days 232; under 61 bars 82; under $5 441; under $10 million a day 211. **120 pass** the company and stock tests.
- Four share a stock and entry session with another notice and four are under the price test: **112 signals** (25, 23, 37, 27 by year), on 89 stocks; 3 to 13 a quarter; the first on 2016-05-09. Fifteen stocks have more than one (Salesforce 6, GTT Communications 4, Alexandria Real Estate 3, FireEye 3). None opened more than 3% under the close of `r`.
- **Account trades with ten slots and one short a stock**, by year 2016 to 2019:

  | Hold | Trades | By year | No free slot | Already short | $25m+ / $10m to $25m | Mean slots in use | Implied 2020-25 |
  |---|---|---|---|---|---|---|---|
  | 40 | 106 | 23, 22, 36, 25 | 1 | 5 | 66 / 40 | 4.2 | 159 |
  | 60 | 96 | 21, 22, 30, 23 | 9 | 7 | 58 / 38 | 5.6 | 144 |
  | 120 | 70 | 13, 20, 19, 18 | 38 | 4 | 46 / 24 | 7.8 | 105 |

- **The trade marks, set from this table before any data after 2019 was read.** The research plan's mark was 85, half of the 170 trades its look implied for 2020-25. The orchestrator's rule: where the recount with the full rule and the slot limit implies a 2020-25 count more than a fifth away from 170 (outside 136 to 204), the mark is half the recounted figure. At 40 sessions the recount implies 159 and at 60 sessions 144: both inside, so the mark stays **85**. At 120 sessions it implies 105: outside, so the mark is **53**. These do not change afterwards. Private placements rose in 2020-21, but the judged rule also removes more recent listings than the tuned one could (see below), so the count is not safe: at 60 sessions the mark is 59% of the implied count, not half.
- Bars ending before the cover: none at any hold. Covers falling after 2019-12-31: 4, 5 and 8.
- Dollar volume of the 112: median $33 million; 61% at $25 million or more, 36% at $50 million or more, 23% at $100 million or more. By prior-return fifth, lowest first: 26, 22, 17, 26, 21. By volatility fifth: 8, 20, 14, 24, 46. Bank-like names 8, drug-like names 19.
- Placebo pool on signal days: median 1,572 stocks, smallest 1,395; candidates in the signal's cell: median 67, 5th percentile 29, smallest 16; no fallback.
- **What the prospectus test leaves open in the tuning years.** The index starts in 2016Q1, so the test sees at most one year of prospectuses in 2016, two in 2017, and the full 1,100 days only from 2019-01-05. A company that listed in 2013-15 can therefore be a tuning signal in 2016-18 and could not be a judged one. How many cannot be counted: the price file also starts in 2016 (25 of the 26 signals with under 252 bars are 2016 signals for that reason alone; the other is JBG Smith, a 2017 spin-off). In 2017-19 the test removed 10 otherwise passing notices (Forum Energy twice, Teladoc, Cotiviti, Juno, Beacon Roofing, Tabula Rasa three times, Carvana). One study finds the fall after a placement largest in newly public companies, so the tuning figure may flatter the judged rule.
- **What the ticker guard removes**: 8 signals (see the rule). Over all Form D rows with a Form 4 ticker that is a common stock in the price file, 15 of 1,363 have a contested ticker.
- A Form 4 ticker within 730 days in place of 400 leaves the count of passing notices at 120: the lookback is not what the count rests on.
- **Against the research agent's look.** The look's rule on these files (no index tests, no price test, no ticker guard, no slot limit, cover inside 2019) gives 117 events at 60 sessions; the look reported 115. The card's account takes 91 trades covered inside 2019, and 90 of them are among the 117. The 27 the card lacks: 9 removed by the prospectus test, 6 by the ticker guard, 12 by the slot limit, the price test or the order in which signals take slots. So three-quarters of the look's events are in this card's account, and the card adds one.
- Not counted: any event after 2019.

## What the data cannot show

- **Borrow.** No borrow history exists, so hard-to-borrow names cannot be told apart, and the names that fell may be the ones that could not be shorted. Alpaca on 2026-12-20 marked 5,007 of about 14,500 listed US equities shortable, every one easy to borrow at no fee, and keeps no history of that flag. $5 and $10 million a day stand in for easy-to-borrow; the $25 million half is the nearer stand-in. One of the main studies notes that shorting these issuers is often prohibitively expensive. The verdict must say all of this.
- **What was sold, to whom, at what price.** Shares at a discount to funds, shares at a premium to a partner, convertible notes, private debt, or shares paid to the sellers of an acquired company all file the same form. By the names, many tuning signals are large companies paying for acquisitions in stock (Salesforce, Microsoft, Visa, Danaher), not the cash-short issuers of the studies.
- **The announcement day.** The deal is public at signing, days or weeks before the notice. The notice is stale; this is a drift bet.
- **Sector and size matching**, as said under Placebo.
- **Whether blank-cheque or newly merged companies got through in 2020-22**, when private money raised beside such mergers was heavy. The tests are fixed here on reasoning and on the tuning list; the 2020-25 list is printed and flagged before any return is computed.
- **Recent listings in the tuning years**, as said under Event counts.
- **Wrong companies.** The ticker guard catches a ticker two companies name inside 400 days. It cannot catch a ticker reused after a longer gap, or the price file's one key for two companies when no Form 4 shows it.
- **What happens during the hold**: results days, a second placement, a takeover, a bankruptcy. The rule holds through all of them.
- **The time of day of the filing.**
- **Spin-offs** and other wrong adjustment factors the repair cannot see; a spin-off reads as a gain for a short.
- **Financing**, recalls and the price test, as said under Fills and costs.
- **Companies the Form 4 mapping misses**: listed filers whose insiders filed no Form 4 in 400 days, and tickers written with extra characters. The loss depends on filing habit at the time, not on later survival.
- **The tuning years.** Four years, 96 trades at the default, and a t near 2 in a look has reversed on four earlier cards and held on one.
- **Scale** beyond $15,000, and anything after 2025.
- **Cleanliness.** The 2020-25 years of this price file were read on the short side by `acquirer-s4-registration-short` and `ipo-lockup-expiry-short`, and on the long side by the activist 13D trials, `insider-cluster-thin`, `ipo-quiet-period-runup` and 34 single-stock variants in test4. No rule on private placements has read them. The ledger holds 27 trials; this is the twenty-eighth, so nearly three lucky passes are expected among them.

## What stands against the idea (to be stated in the verdict)

- The notice is stale.
- The studies put the weakness in small companies (93% of issuers under $1 billion in the main sample), in those funded by hedge funds, in discount deals and in newly public companies. This rule removes recent listings and can trade only liquid stocks. In the main recent sample the issuer's share price rose 3.7% on average over the buyers' holding period.
- About a quarter of placements are priced at a premium and do better afterwards; liquid issuers lean that way.
- The judged block is partly a regime bet on biotech and electric-vehicle issuers.
- The placebo cannot be matched on sector.
- The same prices were already read on both sides by earlier trials.
- Borrow history does not exist.

## Related earlier trials and how this differs

- `acquirer-s4-registration-short` (2026-12-17, failed on 2020-25: -1.67 points a year against SPY, 53.5% of placebos, mean slot -1.01% net; its tuning result had been thin): the same engine and form-index shape. That event is a merger paid in registered shares; this one is money raised privately, with buyers who cannot sell at once.
- `ipo-lockup-expiry-short` (2026-12-18, met every return mark and failed on the trade count, 88 against a mark of 100 set before eligible events were counted): the run-in to a date when holders can sell, in recent listings. This card removes recent listings, and its trade marks were set after the eligible events were counted.
- `first-13g-infrequent-filer` (ended in tuning): bought after a new large holder's notice; some of those holders were placement buyers. The other side of the same deals, on a different form. Its look did not carry over once tickers came from Form 4; hence the overlap count here.
- `insider-cluster-thin` (failed; looked fine in tuning through slot luck): hence the all-signal condition in the tuning gate.
- The cycle 5 and 6 screens found the falls after 8-K items, shelf registrations and public offerings real and below cost, and the cycle 6 screen set Form D aside as noise with the identity list's tickers. No trial was registered on it. The cycle 8 looks found nothing after underwritten follow-ons (424B5) or holder selldowns of any company (424B7).
- A fail here closes the mechanism. It is not to be registered again on Form D with another hold, liquidity band, size or sector cut, deal type, or on the 8-K or resale registration that marks the same placement.

## Sources

Read as abstracts and search summaries on 2026-12-20; no paper was opened in full, so figures are as summarised.

- Hertzel, Lemmon, Linck and Rees, "Long-Run Performance following Private Placements of Equity", Journal of Finance 57(6), 2002: positive returns on the announcement, negative share-price performance afterwards, over three years; the authors call it inconsistent with under-reaction. The size of the shortfall was not in the abstract. https://ideas.repec.org/a/bla/jfinan/v57y2002i6p2595-2617.html
- Krishnamurthy, Spindt, Subramaniam and Woidtke, "Does investor identity matter in equity issues? Evidence from private placements", Journal of Financial Intermediation 14, 2005: holders who do not take part earn negative long-run abnormal returns; the buyers get a discount and earn normal returns; returns are better when the shares go to affiliated investors. https://ideas.repec.org/a/eee/jfinin/v14y2005i2p210-238.html
- Brophy, Ouimet and Sialm, "Hedge Funds as Investors of Last Resort?", Review of Financial Studies 22(2), 2009 (NBER working paper 11011): companies financed by hedge funds lag those financed by other investors over the next two years; the funds protect themselves with repricing rights or by shorting the issuer. https://ideas.repec.org/a/oup/rfinst/v22y2009i2p541-574.html and https://www.nber.org/papers/w11011
- Lim, Schwert and Weisbach, "The Economics of PIPEs", NBER working paper 23967 (3,001 common-stock placements, 2001-15): average discount 11.2%; 93% of issuers under $1 billion; buyers stay exposed for at least six months when the shares are registered and a year or more otherwise, 384 days on average; the issuer's price changed +3.7% on average over that holding period; a footnote says shorting these issuers is often prohibitively expensive. Several of these figures come from a later paper's summary of it. https://www.nber.org/papers/w23967
- Bargeron and Floros, "Premium PIPEs: Why Do Investors Frequently Pay More than the Prevailing Market Price?", 2023 draft (12,661 placements): 24% are priced at a premium; announcement and long-run abnormal returns are higher for them than for discount deals. https://finance.business.uconn.edu/wp-content/uploads/sites/723/2023/04/Ioannis-Floros-Paper.pdf
- Momtaz, on post-placement performance, Small Business Economics 60, 2023 (2001-18): newly public companies lose up to 15% in the first year after a placement, more so for those listed after the JOBS Act; governance and information measures explain it best. https://link.springer.com/article/10.1007/s11187-022-00634-5
- Resale registration deadlines, from placement contracts filed as exhibits: filing 15 to 45 days after closing, effectiveness 60 to 90 days after closing. Example: https://www.sec.gov/Archives/edgar/data/1901799/000119312523174559/d646464dex101.htm
- The research plan and its look: `artifacts/quant-factory/cycle-8-plan.md` (rank 1), `cycle-8/c8_looks.py`; this card's counts: `cycle-8/c8_formd_counts.py`.

What the sources imply for this card. The effect is slow, measured over one to three years, and belongs to small, cash-short, newly public issuers that sell at a discount to hedge funds, the same names that are costly or impossible to borrow. No study dates a fall to the Form D, covers 2016-25, or splits by liquidity. A liquid, seasoned universe with acquisition shares mixed in is where the literature expects least. The 60-session hold rests on when the buyers can first sell, not on a measured return. The honest prior is a fail.
