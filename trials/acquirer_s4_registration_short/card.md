# acquirer_s4_registration_short

Trial card, written 2026-12-17 before any run. Ledger name `acquirer-s4-registration-short`, protocol `recent` (tune on 2016-01 to 2019-12, judge 2020-01 to 2025-12 read once, benchmark SPY), `max_variants=3`. The factory's first short-side trial: backtest only, under the bullet "Short-side trials" of `AGENTS.md`. No short order goes to any account; a pass leads to a no-orders shadow that records the broker's easy-to-borrow flag at each signal.

The research agent's odds of a pass are about 15%. No published study dates a fall in the acquirer to the registration filing, the tuning years were years when acquirers lagged generally, and this card charges about half a point more a trade than the look that proposed it. A clear fail that closes the idea is a useful result. Nothing below may be changed after a result is seen.

## Question

In a merger paid in shares the acquirer registers the new shares on Form S-4, about 40 days after the deal is announced. In the weeks that follow, arbitrage funds are short the acquirer and the new shares overhang the price. Does selling the acquirer short at the next session's open, paired with an equal purchase of SPY, and covering 20 sessions later, earn more than SPY alone and more than the same short in random stocks of the same recent return and volatility over the same days, after trading costs and a borrow fee, on a $15,000 account?

## Rule

Everything below is the default (variant 1). A variant changes only the hold. Sessions are the dates of `common.benchmark(trial)`.

### Filings (the only data without a gated loader)

1. Source: the EDGAR quarterly form indexes in `/data/contextual/artifacts/alpha-2026-11-10/tender/idx/` (read-only; date only, no time of day). Only quarter files that start on or before `trial.visible_end` are opened; every row with `Date Filed` after `trial.visible_end` is dropped before anything else and the script asserts it, in every stage; `2026Q1.gz` is never opened.
2. Rows used: form type exactly `S-4`, `425`, `424B4` or `424B1`. `S-4/A`, `F-4` and every other form are ignored. Line pattern and parsing: `PAT` in `artifacts/quant-factory/cycle-6/c6_s4_counts.py` (form, company name, company number, date, accession number from the file name).
3. A **registration** = one accession of form `S-4` that has exactly **one** index row, so one registrant. An S-4 under several company numbers is mostly an exchange of notes guaranteed by subsidiaries and is never an event (256 of the 1,174 S-4s of 2016-19).
4. **Merger communication:** at least one `425` row carrying the registrant's company number, dated from `d - 150 days` to `d` inclusive, where `d` is the S-4's `Date Filed`. A 425 row carries the filer and the subject company, so this holds whichever of the two the registrant is. Without it the S-4 is a note exchange or a reorganisation and is not an event.
5. **Not a blank-cheque company or a recent listing**, both from the index alone:
   - the registrant's index name, upper-cased, does not match `ACQUISITION|MERGER|BLANK CHECK`;
   - no `424B4` or `424B1` row (the final prospectus of a priced offering, the form on which a blank-cheque company and nearly every other IPO comes to market) carries the registrant's company number from `d - 1,100 days` to `d` inclusive. A blank-cheque company must merge within about two years of its IPO, so its registration falls inside this window whatever its name. The test also removes companies that listed in the last three years, the stocks for which `AGENTS.md` sets a 25% borrow attack; this card's 5% attack is for seasoned stocks.
6. Reference session `r` = the last session on or before `d`. Entry session `n` = the first session after `d`. The filing has no time of day; either way `r`'s close is known before `n` opens.

### The stock (point-in-time)

- Ticker of the registrant on day `d` = `issuer_symbol` (upper-cased, stripped) on the latest row of `common.insider(trial)` with that `issuer_cik` and `filing_date` strictly before `d` and at most 400 days before `d` (the most frequent symbol when one day has several; ties by alphabet). This is the ticker the company's own insiders wrote at the time. `test4/data/listed-identity-2026c` is **not used**: it reads the future.
- The ticker must have a `common.securities()` row of `kind == "common"`, and no `securities()` row whose upper-cased name matches `ACQUISITION|MERGER|BLANK CHECK|\b(?:UNITS?|WARRANTS?|RIGHTS?)\b`. Only `kind` and `name` are read; `first`, `last` and `bars` never. The word boundaries matter: the 13G trial's pattern ` UNIT` also matches "People's United Financial", a bank with three registrations in the tuning years. The price file's name is the security's last name, so this test can lean on the future; in the tuning years it removes no event, and the index tests in point 5 carry the weight.
- Stock tests at `r`, nothing later:
  1. a bar on `r`, and bars on at least **240 of the 252 sessions** ending at `r` (listed a year; the price file starts on 2016-01-04, so the first possible event is in mid-December 2016);
  2. `raw_close` on `r` at least **$5**;
  3. the median of `raw_close * volume` over its last 60 bars through `r` at least **$10,000,000**.
- `p60` = adjusted close on `r` over the adjusted close 60 bars earlier, less 1. `v60` = the standard deviation of its last 60 daily returns through `r`. Both feed the placebo.
- Several registrations on one stock with the same entry session are one signal.

### Entry

- No order when the low of `r` is 10% or more below the previous bar's close: the SEC's short-sale price test is then in force on `n`. Counted.
- On session `n`: a sell-short limit at **0.97 x the close of `r`** for `floor(0.05 * account equity at the close of r / raw_close of r)` whole shares, good for that session only. The limit is far enough below the market to fill at the open on an ordinary day and keeps the rule from selling into a gap down. Zero shares (a share dearer than the slot): skipped and counted.
- Fill from `quant_research.backtesting.limit_fills.sell_limit_fill` with its defaults. A fill at the open receives the open less the trade's fill distance `u`, never less than the limit; a fill at the limit receives the limit. Unfilled: cancelled, the signal is skipped and counted.
- **10 slots of 5%.** A slot is taken when the order is placed and freed if nothing fills. With no free slot the signal is skipped; there is no waiting list. No new short when the open shorts' value at the close of `r` plus the new slot would exceed half the account's equity. Signals competing on one session are ranked by higher 60-bar median dollar volume, then symbol.
- A stock already short is not sold again; a later registration by the same company is a new signal once the first is covered.

### The SPY pair

The account holds SPY. Each short is paired with a purchase of SPY of equal size, so a slot earns SPY's return less the stock's total return (dividends owed by the short are in the adjusted prices).

- SPY held = base shares + pair shares. Base: the whole account buys SPY in whole shares at the first session's close, as the benchmark does.
- Pair shares are reset to `round(sum of the entry values of the open shorts / SPY price)` at each entry (SPY's open on `n`) and at each cover (SPY's close on the cover session); the difference is traded at that price. The stock leg is in whole shares because a short cannot be fractional; pooling the SPY leg keeps its rounding to half a SPY share for the whole book.
- Cash: after a cover, cash of one SPY share or more buys base shares; cash below zero sells base shares to bring it to zero or above. No interest either way.
- At ten open slots the book is 150% SPY and 50% short stock on 100% equity, which is the usual 50% initial margin for positions held overnight.

### Exit

- Hold **20 sessions**: buy to cover at the close of session `x` = the 20th session after `n`, at the close plus the trade's fill distance `u`. This is an order for the closing auction with no limit: a short that has reached its day is closed whatever the price.
- No stop and no target. The 5% slot is the protection. The largest single-slot loss is reported.
- No bar on `x`: cover at the next bar's close.

### Bars end while short

If the stock has no bar for 5 consecutive sessions while short, the short is covered at its last close plus `u`, cash moving on the fifth session, borrow fee charged to that day; the same rule for placebos. A liquid stock's bars end because it was bought (the last close is then about the deal value), renamed (nothing was lost) or failed (the short gained more than this books), so the last close is fair or cautious for a short. An acquirer rarely delists inside 60 sessions: no tuning-years signal lost its bars before the cover at any hold. The result is also reported with the cover at the last close plus 10% and plus 30%, for the rule and the placebos, and the verdict says so if the placebo share falls on the other side of the 70% or 90% mark.

### Prices

Share counts come from raw prices, returns from adjusted prices. `repair_factors` from `trials/insider_cluster_thin/run.py` runs on the bars first (the price file holds wrong adjustment factors). The repair cannot show what a holder received in a spin-off: the file books it as a price fall, which is a false gain for a short. Each trade in the trade list carries its largest one-day move, and every trade with a one-day fall of 20% or more is listed by name in the verdict.

## Tuning variants

Three, all listed now. The literature gives no holding period for this window: it measures the announcement, the pricing period of floating-ratio deals and the closing, and finds the pressure short-lived. Variant 1 is therefore the shortest hold on the list.

1. Hold 20 sessions (default).
2. Hold 40 sessions.
3. Hold 60 sessions.

Choice on 2016-19, fixed now. For each variant run the base account and its 200 placebo accounts at a 1% borrow fee. A variant is eligible with at least 75 trades in the account. The default is chosen unless an eligible challenger beats it on all three of: placebo share by at least 10 points, account excess over SPY, and mean matched excess across all signals (see Pass mark). Among challengers that do: highest placebo share, then lowest number. Every variant is logged with `Trial.tune`.

Known before the run. The research agent looked once at 2017-19 with a near rule (`artifacts/quant-factory/cycle-6/c6_short.py`, part `s4`): 110 events, SPY less the stock net of the look's costs +1.8% at 20 sessions (median +2.1%, 59% positive, t 2.4), +2.4% at 40 and +3.2% at 60; against matched stocks, before costs, +2.1%, +2.4% and +2.8%. That look mapped tickers with the forward-reading identity list, which holds only stocks ranked 501 to 1,500 by dollar volume at some time in 2017-25, so it had no large acquirer. This card's event set is different (see Event counts: 141 signals, 104 shared). The look also charged no fill distance on the cover: this card's round trip costs about 1.48% at 20 sessions against the look's 0.98%, so the look's +1.8% is about +1.3% here before the event set changes. Longer holds earned more per event in the look; the choice rule leans to the default on purpose.

## Checks before tuning

The dev agent does these first and writes them to `OUT/acquirer_s4_registration_short/checks.md`. None reads a return of the rule.

1. **Index structure.** For each visible year, S-4 accessions by number of registrants, and the share of one-registrant S-4s with a 425 in the prior 150 days.
2. **Counts.** Reproduce the Event counts below to within a few events, or explain the difference.
3. **Twenty names by eye, offline.** From the default's tuning signals sorted by (`d`, symbol), draw 20 with `random.Random(20261217).sample`. Compare the registrant's index name with the `securities()` names of the mapped ticker. Three or more of the 20 a different company: stop, the Form 4 mapping is unusable.
4. **The whole tuning list by name**, with any blank-cheque company marked. The research agent saw none among the 141.
5. **Engine self-checks (asserts in the script).** A slot whose stock and SPY are both flat loses exactly its costs: four sides of 10 bps, two fill distances and the borrow fee. A slot whose stock rises 10% with SPY flat loses 10% more than that, to rounding. A new short engine has no earlier run to be compared with.
6. **Ten fills by eye** against `sell_limit_fill`, drawn with the same seed, with their bar, limit and `u`.

## Tuning gate

The trial is judged only if the chosen variant on 2016-19, after costs at a 1% borrow fee, has account excess over SPY above zero, beats at least 70% of its 200 placebo accounts, and has a mean net slot return across all signals above zero (an account can beat its benchmark on which signals got the slots; `insider-cluster-thin` did in tuning). Otherwise it ends in tuning: nothing is frozen, the judging window is not read, and the status doc records "ended in tuning". The excess is measured over 2016-01-04 to 2019-12-31; signals start in December 2016, so it is also printed from 2017-01-01.

## Pass mark

Fixed now, on 2020-01 to 2025-12, read once, for the frozen variant, everything net of costs at a 1% borrow fee unless a line says otherwise.

- `excess` = the account's annual return less SPY's bought and held over the same days, in points a year.
- `placebo_share` = the share of the 200 placebo accounts whose excess is below the rule's.
- **Net slot return** of a signal, slots ignored, no share rounding: SPY's return from its open on `n` to its close on `x`, less the stock's return from its sale price to its cover price, less 0.4% (10 bps on each of four sides), less the borrow fee on the short's value at each close from `n` to `x` at 1/252 of the annual fee a session.
- `extra_ok` = all of:
  - at least **150 trades** in the account;
  - **absolute mark, size:** the mean net slot return across all filled signals is at least **+0.5%** an event;
  - **absolute mark, against matched shorts:** that mean is above the mean net slot return of the stocks drawn for those signals in the 200 placebo sets (mean matched excess above zero);
  - **without the best trades:** with the best 2% of trades (rounded up) removed from the rule's filled signals and from each placebo set's, the rule's mean net slot return is above the median of the 200 placebo sets' means;
  - **at a 5% borrow fee** the account's excess over SPY is still above zero;
  - **without blank-cheque companies:** with the events flagged before any return was computed (see Judging procedure) removed, both absolute marks still hold.
- Pass: excess above zero, placebo share of 90% or more, `extra_ok`. Shadow candidate: the same with a placebo share of 70% to 90%. Anything else fails.

Register with `pass_mark="2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY > 0; beats 90% of 200 placebo accounts of same-day shorts matched on 60-session return and volatility fifths = pass, 70% = shadow candidate; needs 150+ trades, mean all-signal net slot return (SPY less the stock) >= 0.5% an event and above its matched placebo shorts, above the placebo median with the best 2% of trades removed from both, account excess > 0 at a 5% borrow fee, and both absolute marks holding without events flagged as blank-cheque companies before any return was read"`.

### Judging procedure

Two commands, so the audit sees the names before any return exists.

1. `judge-events`: freeze the chosen variant, build the 2020-25 signals, write `OUT/acquirer_s4_registration_short/events_2020_25.csv` (filing date, ticker, index name, price-file name, 60-bar dollar volume, days since the first 425) and print it. It computes no return and reads no price after each signal's `r`.
2. The audit reads the list and writes `spac_flags.csv` in the same folder: the accession numbers of registrants that were blank-cheque companies at the filing date, judged from the name and nothing else, with a line of reason each. The file may be empty. It is not a list of deals known to have gone well or badly, and the rule is not changed: flagged events stay in the account, in `excess` and in `placebo_share`.
3. `judge`: refuses to run without the flags file, runs once and calls `record`.

## Benchmark and idle cash

- Benchmark: SPY bought at the first session's close of the window and held, from `common.benchmark(trial)`, dividends in the prices.
- The account is never in cash. It holds the same SPY as the benchmark, and each slot adds a short and an equal SPY purchase on top, so the account's excess over SPY is the sum of its slots' results and nothing else: with no signal the account is the benchmark. That is like for like.
- Reported beside the account figure, at each hold tried and for the frozen variant:
  - the net slot return for the account's trades and for **all filled signals**: count, mean, median, share above zero, the mean without the best 2%, a t-statistic with trades grouped by entry month, the mean by calendar year, the mean before costs, and the mean matched excess;
  - the same table split by bank-like names (index name matching `BANC|BANK|FINANCIAL|SAVINGS|TRUST`) and the rest, for the rule and for the placebo draws that carry such names (43 of the 141 tuning signals are bank-like);
  - the account at borrow fees of 0%, 1%, 5% and 10%, and the **break-even fee**: the annual fee at which the mean net slot return across all signals is zero, and the fee at which the account's excess is zero;
  - the worst single slot, the average of the worst 2% of slots, the worst drop of the account and of SPY, and the lowest and highest cash balance as a share of equity;
  - the bars-end cover at plus 10% and plus 30%; the signals skipped by each rule (price test, zero shares, unfilled limit, no slot, half-account limit, already short).
- The SPY file lacks two dividends (2016-03-18 and 2018-06-15, about 0.45% each). Base shares and the benchmark hold the same SPY, so only the pair shares open across 2018-06-15 are touched: at most ten slots of 5%, about 0.2% of the account once, against the rule, in the tuning years only. The dividends are not put back (their amounts could not be confirmed); the tuning report prints how many slots were open across that date. From 2019 the file is within 0.13 points a year of Yahoo's adjusted series.

## Placebo

200 accounts (seeds 1000 to 1199), in tuning and in judging.

- For each signal of the rule, a random stock on the same reference session `r` that: is of kind common and passes the same name test and the same three stock tests ($5, $10 million, a year of bars); is the Form 4 ticker of some company on `r` by the same 400-day rule, and that company has no `424B4` or `424B1` row in the prior 1,100 days; is not under the price test on `r`; sits in the **same fifth of `p60` and the same fifth of `v60`** as the event stock; has had no signal of the rule with an entry session in the 60 sessions up to `n`; and is not short in that placebo account. Fifths are cut each session over the pool, the two sorts made separately (25 cells). A cell with fewer than 5 candidates falls back to the volatility fifth alone; such draws are counted.
- Then the same engine: the same limit, fill distance `u` of the trade it shadows, hold, cover, slots (in the rule's signal order), half-account limit, bars-end rule, costs, borrow fee and SPY pair. The placebo takes its stock whether or not the rule's order filled.
- The same draws, traded with slots ignored, are the 200 placebo sets of the absolute marks and of the trimmed comparison.
- Why this match: 81 of the 141 tuning signals sit in the two lowest fifths of prior 60-session return, because an acquirer usually falls when the deal is announced. A placebo of average stocks would credit or debit the rule with whatever recent losers did next.
- What it leaves open: **sector**. No sector data is on disk. Three in ten tuning signals are banks, and others are energy and property trusts. If those sectors lag SPY in a window, the rule beats random-stock shorts for a reason that has nothing to do with the filing (2017-19); if they lead, it loses for the same non-reason (the banks and energy companies that did the large share deals of 2020-21 then beat SPY). The bank-like split above shows part of this and enters no mark.

## Paired histories

40 for the frozen variant on the judging window (and for the chosen variant in tuning), seeds 0 to 39. Each history draws: the fill distance `u` of every trade, uniform on 0.3% to 0.7%; and a random 10% of signals missed (no borrow that day), which also changes which signals get the slots. Each rule history is paired with one placebo history on the same seed. Report the median and worst excess over SPY, the share of histories ahead of SPY and the share ahead of their paired placebo. These do not enter the ledger record; the base run and its 200 placebos do.

## Fills and costs

- Fill distance: one `u` per trade, uniform on 0.3% to 0.7%, drawn in signal order (entry session, then symbol) by `random.Random(20261217)` in the base run. The sale receives the open less `u`; the cover pays the close plus `u`. A placebo trade uses the `u` of the trade it shadows.
- 10 bps a side on both legs: four sides a slot. SPY trades at its open or close with no fill distance.
- Borrow fee: 1% a year in the base case on the short's value at each close; 5% as the attack; the break-even fee reported.
- A round trip at 20 sessions costs about 1.48% of the slot (0.4% + 1.0% + 0.08%); at 60 sessions 1.64%; at a 5% fee 1.8% and 2.6%.
- `sell_limit_fill` caps a fill at 5% of the day's volume; a $750 slot is under 0.01% of a day at the $10 million floor, so the cap never binds.
- Not modelled: the interest on the borrowed money behind the SPY pair, or the lack of interest on the short's proceeds. Either works like a higher borrow fee, so the break-even fee is the room for both together. Also not modelled: a recall of the borrowed shares, a halt, an auction with no trade, and the price test other than by the daily low of `r`.
- `AGENTS.md` asks a replay to model the account as it trades (kill rule, cash limit, pre-report entry block). No short account exists, so this card models the short-side rules only.

## Account size

$15,000, whole shares. A slot is about $750. A stock priced above the slot cannot be shorted and is counted. The SPY pair is rounded for the book as a whole. The result says nothing about a larger account, though at $10 million a day the rule would take far more.

## Event counts on 2016-19 (no returns)

Counted on a throwaway `recent` trial in a temp ledger, data to 2019-12-31, by `artifacts/quant-factory/cycle-6/c6_s4_counts.py` (output: `c6_s4_counts.txt` beside it). The only prices read after `r` are the entry session's open (is the open under the limit) and whether bars exist later.

- Index 2016-19: 1,174 S-4 accessions (284, 330, 324, 236 by year); 918 with one registrant, 256 with several.
- Of the 1,174, dropped in this order: several registrants 256; no 425 in the prior 150 days 303; no Form 4 ticker 60; ticker not a common stock in the price file 45; no next session 1; no bar on `r` 11; blank-cheque name 0; prospectus in the prior 1,100 days 42; under a year of bars 114; under $5 27; under $10 million a day 170. **145 pass** (6, 40, 59, 40 by year).
- Three share an entry session with another registration of the same stock; one opened more than 3% under the close of `r` and is counted here as unfilled (the fill function can still fill it at the limit later in the session); none was under the price test. **141 signals** (6 in December 2016, then 40, 56, 39), on 122 stocks (16 stocks more than once; 5 signals follow an earlier one on the same stock within 150 days). 5 to 20 a quarter. Days from the first 425 in the window to the S-4: median 40, quartiles 30 and 56.
- Ten slots, every order assumed filled: the account takes at most 137 of 141 at a 20-session hold, 126 at 40, 102 at 60 (36 signals find no free slot). Mean slots in use over the whole window: 2.9, 5.1 and 6.2.
- Bars ending before the cover: none at any hold.
- Placebo pool on signal days: median 1,533 stocks, smallest 1,455; candidates in the signal's cell: median 69, 5th percentile 29, smallest 18.
- Signals by prior-return fifth, lowest first: 36, 45, 28, 19, 13. By volatility fifth: 23, 35, 28, 40, 15. Median 60-bar dollar volume $47 million; 34 signals under $20 million, 48 at $100 million or more.
- The prospectus test alone removes 7 otherwise passing registrations, all companies that had listed or sold shares on a prospectus within three years (Concho, Cadence Bancorporation, Univar, Cloudera, Twilio, Tilray, Gardner Denver). Among illiquid or newly listed registrants it catches the blank-cheque companies whose names say nothing (Leo Holdings, and the former shells behind Waitr, Concrete Pumping and Magnolia Oil & Gas). The index starts in 2016, so the test reaches back one year in 2017 and the full three from 2019; it can only get stricter.
- One-registrant S-4s with no 425 that pass every other test (excluded by the rule): 58.
- A Form 4 ticker within 730 days in place of 400 changes 145 to 146.
- **Against the research agent's look.** The same tests with the identity list give 114 signals (the look reported 110). 104 are shared with the card's 141. The card has 37 the look lacked, nearly all large companies outside the identity list's ranks (Abbott, UnitedHealth, Verizon, CVS, Disney, Salesforce, Bristol-Myers, BB&T, Occidental, United Technologies and others). The look has 10 the card lacks: 6 removed by the prospectus test, 2 whose Form 4 ticker is written with extra characters (`NASDAQ:GOV`, `(SIRI)`) and 2 whose Form 4 ticker is not the price file's symbol (Forest City's two share classes; Antero Midstream GP, filed under its later symbol). So three-quarters of this card's signals were in the look and a quarter are new and larger.
- Not counted: any event after 2019. At the tuning rate (46 a year) six years give about 275 signals; the mark needs 150 trades.

## What the data cannot show

- **Borrow.** No borrow history exists, so hard-to-borrow names cannot be told apart, and the stocks that fall may be the ones that could not be borrowed. $5 and $10 million a day stand in for easy-to-borrow. The verdict must say so.
- **What kind of deal it is.** The index gives a form and a name. It does not say how much of the price is paid in shares, whether the ratio is fixed or floating, how large the target is against the acquirer, or which side the registrant is. By the research agent's memory of the tuning list, not checked, the events include plain share acquisitions (most), buy-ins of a company's own listed partnership (ONEOK, Williams, Dominion, Enbridge, Cheniere), exchanges of one share class for another (Dell's Class V, Liberty Interactive) and deals in which the registrant is in substance the company being bought (Forestar, GGP, HRG Group). Arbitrage funds short only some of these.
- **Sector**, as said under Placebo.
- **What happens during the hold**: the vote, the closing, a rival bid, a broken deal, results day. The rule holds through all of them.
- **The time of day of the filing.**
- **Whether blank-cheque companies got through in 2020-22**, when several hundred of them registered mergers on S-4. The tests are fixed here on reasoning and on four tuning-years examples; the list is printed and flagged before any return is computed.
- **The tuning years.** Signals come from three years, 2017-19, when acquirers lagged generally, and a t near 2 on such years has reversed on every earlier card.
- **Spin-offs** and other wrong adjustment factors the repair cannot see; a spin-off reads as a gain for a short.
- **Financing**, recalls and the price test, as said under Fills and costs.
- **Companies the Form 4 mapping misses.** 60 one-registrant S-4s with a 425 in 2016-19 have no Form 4 in the prior 400 days, mostly new holding companies formed for the deal; 45 more have a Form 4 ticker that is not a common stock in the price file. The ticker on a Form 4 is free text: cleaning it (dropping an exchange prefix and brackets) would add 2 signals to the 141, too few to justify a rule of its own, so the plain text is used as in the 13G trial. The loss depends on filing habit at the time, not on later survival.
- **Scale** beyond $15,000, and anything after 2025.
- **Cleanliness.** The 2020-25 years of this price file were read on the long side by the activist 13D trials (2026-12-14), `insider-cluster-thin` and `ipo-quiet-period-runup` (2026-12-17) and 34 single-stock variants in test4. No short rule and no merger rule has read them. The ledger holds 25 trials; this is the twenty-sixth, so about two and a half lucky passes are expected among them.

## Related earlier trials and how this differs

- Merger arbitrage (2026-11-14, failed in development: median spread 1.3%, about one deal in 20 broke; `artifacts/alpha-2026-11-14/structural/merger`): bought the target and held to the close of the deal. This card trades the other company, on the other side, for a fixed 20 sessions from a different date, and takes no view on whether the deal closes.
- `first-13g-infrequent-filer` (2026-12-17, ended in tuning): the same shape (form-index events, Form 4 tickers, matched placebo, slots). Its look did not carry over because it used the identity list; three-fifths of its events were shared. Here three-quarters are shared and the new quarter are large companies. Carried over: the checks, the all-signal table, the trimmed comparison.
- `insider-cluster-thin` (failed; looked fine in tuning through slot luck): hence the all-signal condition in the tuning gate.
- `ipo-quiet-period-runup` (failed) read recent IPOs on the long side; the cycle 6 plan's rank 1 (short recent IPOs before the lock-up ends) is a separate card. This card removes recent listings.
- Odd-lot tender offers (2026-11-11, failed), `index-deletion-rebound`, `guidance-rule-events`, the small-cap and fund trials: other events; none sells short.
- The cycle 6 screen found the falls after 8-K items, shelf registrations and offerings real and below cost; they are not this rule.
- A fail here closes the mechanism. S-4, 425 and the merger's final prospectus (424B3) mark the same deal, so it is not to be registered again on another of those forms, with another hold, window, size filter or sector cut.

## Sources

Read as abstracts and search summaries on 2026-12-17; no paper was opened in full, so figures are as summarised.

- Mitchell, Pulvino and Stafford, "Price Pressure around Mergers", Journal of Finance 59(1), 2004 (2,130 mergers, 1994-2000): about half of the acquirer's fall on the announcement of a share deal is pressure from arbitrage short selling; in floating-ratio deals the acquirer falls about 3.2% in the pricing period and recovers about 2.5% in the following month; there is pressure at the closing too; the effects are short-lived. https://www.johnhcochrane.com/s/mitchell_price_pressure_JF.pdf and https://www.aqr.com/Insights/Research/Journal-Article/Price-Pressure-Around-Mergers
- Liu and Wu, "Merger arbitrage short selling and price pressure", Journal of Corporate Finance 27, 2014: with daily short-sale flow, most of the announcement fall is arbitrage pressure; tested also at the closings of floating-ratio deals and on withdrawn deals. https://ideas.repec.org/a/eee/corfin/v27y2014icp36-54.html
- Blau, Fuller and Wade, "Short Selling and Price Pressure Around Merger Announcements", Journal of Financial Services Research 48(2), 2015: short selling rises after the announcement of share deals, but acquirers' returns after it are unrelated to how much shorting there is; no undue pressure. Sample years not stated in the abstract. https://ideas.repec.org/a/kap/jfsres/v48y2015i2p143-160.html
- Alexandridis, Antypas and Travlos, "Value creation from M&As: New evidence", Journal of Corporate Finance 45, 2017 (deals of 2010-15): after 2009 share-for-share deals no longer cost the acquirer on announcement. https://centaur.reading.ac.uk/70385/
- Savor and Lu, "Do Stock Mergers Create Value for Acquirers?", Journal of Finance 64(3), 2009, and Ben-David, Drake and Roulstone on short interest in acquirers: share acquirers are the more overvalued and more shorted companies and lag over years, on older samples; a slow effect, not one dated to a filing. https://ideas.repec.org/a/bla/jfinan/v64y2009i3p1061-1097.html and https://faculty.fuqua.duke.edu/corpfinance/papers/2013.Ben-David_Drake_Roulstone.pdf
- The research plan and its look: `artifacts/quant-factory/cycle-6-plan.md` (rank 2 and section 3), `cycle-6/c6_short.py`; this card's counts: `cycle-6/c6_s4_counts.py`.

What the sources imply for this card. The measured pressure is at the announcement, the pricing period and the closing, and it reverses within about a month. The S-4 comes about 40 days after the announcement, when by the 1994-2000 evidence the acquirer is recovering, not falling, which is against a short. The later studies find the announcement fall gone or unrelated to shorting. Nobody has measured the weeks after the registration, and a search for such a study found none. The 20-session hold and the 150-day window come from the research plan's look, not from the literature. The honest prior is a fail.
