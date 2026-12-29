# ipo_quiet_period_runup

Trial card, written 2026-12-17 before any run. Ledger name `ipo-quiet-period-runup`, protocol `small-cap` (tune on 2016-01 to 2019-12, judge 2020-01 to 2025-12 read once, benchmark IWM), `max_variants=12`.

The research agent's odds of a pass are about 8%. A clear fail that closes the idea is a useful result. Nothing below may be changed after a result is seen.

## Question

Underwriters' analysts start coverage of a US IPO about 25 calendar days after it lists, nearly always with buy ratings. Does buying a new IPO with a resting limit order in the week before that day and selling at the close of that day beat IWM, the same stocks bought at random times in their first three months, and random seasoned stocks bought on the same days, after costs, on a $30,000 long-only account?

## Rule

Everything below is the default (variant 1). A variant changes only what its line says. Sessions are the dates of `common.benchmark(trial)`.

### The IPO list (point-in-time)

A stock's first bar and its prospectus are both public within a week of listing, so the list on any day uses nothing later than that day.

1. Listing day `L` of a symbol = the date of its first bar in `common.bars(trial)`, kept only when `L >= 2016-02-01` (the file starts 2016-01-04, so a January first bar cannot tell a new listing from a quiet old one). One listing per symbol: a ticker reused later by another company is never a second IPO.
2. Names = the `name` of every `common.securities()` row of that symbol (a reused symbol has several). The columns `first`, `last` and `bars` of `securities()` are never read, for any purpose.
3. Prospectus rows = lines of the EDGAR quarterly form indexes in `/data/contextual/artifacts/alpha-2026-11-10/tender/idx/` (read-only) whose form type is exactly `424B4` or `424B1`. Only quarter files that start on or before `trial.visible_end` are opened; rows with `Date Filed` after `trial.visible_end` are dropped before anything else; `2026Q1.gz` is never opened. Line pattern: `^(\S+)\s+(.*?)\s+(\d+)\s+(\d{4}-\d{2}-\d{2})\s+edgar` (form, company, CIK, date).
4. Name key, applied to both sides: upper-case; cut at the first of ` COMMON`, ` CLASS `, ` ORDINARY`, ` AMERICAN DEPOSIT`, ` - `, a trailing `/XX` state suffix, ` DEPOSITARY`, ` SHARES`; drop every character that is not a letter, digit or space; drop the words INC, CORP, CORPORATION, LTD, LIMITED, CO, COMPANY, PLC, SA, NV, LP, LLC, HOLDINGS, HOLDING, GROUP, THE, AG, SE; join the first three remaining words. (`key()` in `artifacts/quant-factory/cycle-2/ipo_quiet_period_counts.py`; an empty name matches nothing.)
5. Match: a prospectus with the same key filed from 4 calendar days before `L` to 7 calendar days after `L`. The matched `securities()` row gives the stock's `kind` and `name`.
6. Dropped: `kind` not in `common`, `unknown`, `depositary`; or the upper-cased name matches `ACQUISITION|WARRANT| UNIT| RIGHT|MERGER` (SPACs, units, warrants, rights).

No test for earlier SEC reports is applied. It was counted (see Event counts): once the price and volume floors apply it removes five real IPOs of companies with public debt (LEVI, EAF, AGS, VICI, ADSW) for one uplisting.

### Event day and universe filter

- `E` = the first session on or after `L + 25 calendar days`. The reports are published before the open of that session. A signal is used only when `E + 1` is a session inside the visible data.
- Reference session `r` = the session before the first entry session (`E-6` for the default).
- The stock passes at `r` when: it has a bar on `r`; `raw_close` on `r` is at least **$5**; the median of `raw_close * volume` over its bars after the first bar up to `r` is at least **$1,000,000**; the prospectus was filed on or before `r`.

### Entry

- Entry sessions: **`E-5`** and, for what did not fill, `E-4`.
- On `E-5`: a resting buy limit at the close of `r`, for `floor(0.10 * account equity at the close of r / raw_close of r)` whole shares. On `E-4`: the unfilled remainder rests at the close of `E-5`. Then the order is cancelled. One order per name per day.
- Fills from `buy_limit_fill` with its defaults (5% of the day's volume, 0.1% trade-through).
- 10 slots of 10%. A slot is taken when the order is placed and freed when nothing has filled after the second entry session. A partial position is kept as it is. With no free slot the signal is skipped; there is no waiting list. Signals competing for slots on one day are ranked by higher median dollar volume, then symbol.
- One trade per IPO, ever.

### Exit

- All shares are sold at the **close of `E`** with a closing order. No stop, no target.
- At most 5% of that session's volume is sold; any remainder is sold at the next session's close in the same way.
- No bar on the exit session: sold at the close of the next session that has a bar.

### Bars end while held

If the symbol has no bar for 5 consecutive sessions while held, the position is closed at its last close less **30%**, cash arriving on the fifth session; the same rule applies to placebos. Positions open on the last day of the window are marked at the last close. The result is also reported with this haircut at 0% and at 100%, for the rule and for the placebos.

### Prices

Share counts come from raw prices, returns from adjusted prices. `repair_factors` from `trials/insider_cluster_thin/run.py` runs on the bars first (the price file holds wrong adjustment factors). Any trade with a step of more than 1% in `raw_close / close` between `r` and its exit is listed in the output.

## Tuning variants

Twelve, all listed now. Each changes the default only as stated. "First-day winners" = the first bar's close is above its open (the offer price is not on disk, so this is the first day after the opening trade, not the underpricing).

1. Default (literature shape: buy in the week before, sell once the reports are out): entry `E-5`, exit at the close of `E`, $1 million floor, all IPOs.
2. Entry `E-7` (sessions `E-7`, `E-6`).
3. Entry `E-3` (sessions `E-3`, `E-2`).
4. Exit at the close of `E-1` (sell before the reports).
5. Exit at the close of `E+1`.
6. Dollar-volume floor $5 million (large deals, the stand-in for many managing underwriters).
7. First-day winners only.
8. Entry `E-3` and exit at the close of `E-1` (the two days that carried most of the published return).
9. Entry `E-7` and exit at the close of `E+1`.
10. Floor $5 million and first-day winners only.
11. Floor $5 million and entry `E-7` (the trade the 2004 paper proposed for deals with many managers).
12. Floor $5 million and exit at the close of `E-1`.

Choice on 2016-19, fixed now. For each variant run the base account, 200 timing placebos and 200 bucket placebos (see Placebo); its placebo share is the lower of the two shares. A variant is eligible with at least 80 filled trades in the account. The default is chosen unless an eligible challenger beats it on all three of: placebo share by at least 10 points, account excess over IWM, and mean trade excess over IWM across all filled signals. A combined variant (8 to 12) qualifies only if each of its two single-change parents (8: 3 and 4; 9: 2 and 5; 10: 6 and 7; 11: 6 and 2; 12: 6 and 4) also has a higher mean all-signal trade excess than the default. Among qualifying challengers: highest placebo share, then highest mean all-signal trade excess, then lowest number. Every variant is logged with `Trial.tune`.

The research agent already looked once at 2016-19 (close of `E-5` to close of `E+1` less IWM, no fill model: 317 IPOs, mean +1.21%, median +0.03%, 50% winners, t 2.3; the next five sessions -1.38%). That is the shape of variant 5 and is the reason the judging years, not the tuning years, carry the verdict.

## Checks before tuning

The dev agent does these first and writes them to `OUT/ipo_quiet_period_runup/checks.md`. None reads a return of the rule.

1. **Twenty names by hand.** From the default variant's 2016-19 signals sorted by (`L`, symbol), draw 20 with `random.Random(20261217).sample`. For each, look up the prospectus (the index row gives its EDGAR path) and write down whether it was a first public offering sold through underwriters, as against a follow-on, an uplisting of a stock that already traded, a spin-off, a direct listing or a best-efforts deal, and whether `L` was its first trading day. If 3 or more of the 20 are not underwritten IPOs, stop: do not tune, report the list as unusable.
2. **Twenty misses.** Draw 20 the same way from symbols with a first bar on or after 2016-02-01, no prospectus match, a `raw_close` of $5 or more and $1 million median dollar volume on their eleventh bar. Say how many were underwritten IPOs the match lost (renamed companies, odd names). Reported only.
3. **Fills in a stock's first weeks.** For the default's signals: share filled on the first entry session, on the second, never; fills at the open against fills at the limit; fills cut by the 5% cap; bars between `L` and `E+1` with zero volume, a low above the open or close, or a high below them. Print ten fills drawn with the same seed with their bar and limit, and confirm each by eye against `buy_limit_fill`. Expected from the counts below: about 86% on the first session, 97% by the second, none cut by the cap.
4. **Counts.** Reproduce the Event counts below to within a few names, or explain the difference.

After the judge run, a second sample of 20 from the 2020-25 signals is checked as in point 1 and reported with the verdict. It changes nothing in the record.

## Tuning gate

The trial is judged only if the chosen variant on 2016-19, after costs, has account excess over IWM above zero and a placebo share (the lower of the two) of at least 70%. Otherwise it ends in tuning: nothing is frozen, the judging window is not read, and the status doc records "ended in tuning".

## Pass mark

Fixed now, on 2020-01 to 2025-12, read once, after costs, for the frozen variant.

- `excess` = the account's annual return less IWM's bought and held over the same days, in points a year.
- `placebo_share` = the lower of: the share of the 200 timing placebo accounts whose excess is below the rule's, and the same share of the 200 bucket placebo accounts.
- `extra_ok` = all of:
  - at least 100 filled trades in the account;
  - mean trade excess over IWM across all filled signals above zero;
  - the same mean still above zero at 50 bps a side instead of 10;
  - the same mean still above zero with the best 1% of trades removed (rounded up, at least 3 trades), because the tuning-years look was a right tail with a median of zero;
  - the account ahead of IWM in at least 4 of the 6 calendar years.
- Pass: excess above zero, placebo share of 90% or more, `extra_ok`. Shadow candidate: the same with a placebo share of 70% to 90%. Anything else fails.

Register with `pass_mark="2020-25 after costs: account excess over IWM > 0 with idle cash in IWM; beats 90% of 200 same-stock random-timing placebos and 90% of 200 same-day same-bucket placebos = pass, 70% = shadow candidate; needs 100+ filled trades, mean all-signal trade excess over IWM > 0 at 10 and at 50 bps a side and with the best 1% of trades removed, and ahead of IWM in 4 of 6 years"`.

## Benchmark and idle cash

- Benchmark: IWM bought on the first session of the window and held, from `common.benchmark(trial)`, dividends in the prices.
- Idle cash is parked in IWM, so the account and the benchmark are compared like for like. The account starts fully in IWM. On a day a stock buy fills, IWM is sold at that day's close for the amount; on a day a stock is sold, the proceeds buy IWM at that day's close. Whole shares, 10 bps a side, no slippage. In 2016-19 the rule would have held about two positions on an average day, so the account is about four-fifths IWM and its excess is the trades' excess scaled down.
- Reported beside the account figure:
  - trade excess for the account's trades: each trade's net return less IWM's close-to-close return from the session before its first fill to its exit session;
  - the same for **all filled signals**, slots ignored, $3,000 each through the same fill and exit rules: mean, median, share above zero, the mean without the best 1%, a t-statistic with trades grouped by entry month, and the mean by calendar year;
  - **filled against all signals**: for every signal, filled or not, the paper return from the close of `r` to the exit close less IWM, no costs, shown separately for signals filled on the first entry session, filled on the second, and never filled, with the count of each. A resting bid at the last close fills more readily in the names that then fall; this table is where that shows.
- Also reported: the account with idle cash left as cash, the worst drop of the account and of IWM, and the all-signal mean with the exit slippage at zero (a closing-auction order filled at the close).

## Placebo

Two families of 200 accounts each, in tuning and in judging. The recorded share is the lower of the two.

- **Timing placebo (seeds 1000 to 1199).** The same stocks as the rule's signals. For each, the event day is replaced by a session drawn uniformly from those for which the first entry session is the stock's fourth bar or later and the exit session is its 61st bar or earlier and inside the visible data. Windows that overlap the true one are allowed. The filter is not applied again at the drawn date. Then the same engine: two entry sessions at the previous close, the same exit offset, slots, bars-end rule, costs, IWM park.
- **Bucket placebo (seeds 2000 to 2199).** The same sessions as the rule's signals. Each signal's stock is replaced by a random one that on the same `r` has a bar; is not a new listing (its first bar in the visible data is in the file's first week or at least 120 sessions before `r`); has a `kind` of `common`, `unknown` or `depositary`; sits in the same bucket; and is not held by that placebo account. Buckets: `raw_close` $5 to $15, $15 to $40, $40 and over; median `raw_close * volume` over its last 20 bars $1 to $5 million, $5 to $25 million, $25 million and over. Then the same engine.

The timing placebo is a low bar by itself: about two-thirds of its windows fall after day 25, where the tuning-years look saw new IPOs fall (-1.38% in five sessions). A rule that is merely flat would beat it. The conditions on IWM and on the mean trade are what stop that from passing; the output also gives the timing placebo's mean trade for windows that end before `E-7` and for windows that start after `E+1`.

## Paired histories

40 for the frozen variant on the judging window (and for the chosen variant in tuning), seeds 0 to 39. Each history draws: the slippage of every open fill and every closing sale from 0.3% to 0.7%; a participation cap for the whole history from 2.5%, 5% or 10% of the day's volume; a random 10% of signals missed, which also changes which signals get the slots. Each rule history is paired with one timing-placebo history on the same seed. Report the median and worst excess over IWM, the share of histories ahead of IWM and the share ahead of their paired placebo. These do not enter the ledger record; the base run and its 400 placebos do.

## Fills and costs

- Buys: `quant_research.backtesting.limit_fills.buy_limit_fill`, defaults: at most 5% of the day's volume, a fill at the limit only when the day traded 0.1% below it, at the open when the open is already at or below the limit. A fill at the limit pays the limit. A fill at the open pays the open plus 0.5%, never more than the limit.
- Sales: a closing order, not a resting limit, because a daily bar cannot place a resting sell at a close nobody knows yet. It receives the close less 0.5%, for at most `floor(0.05 * volume)` shares.
- `COST_PER_SIDE` (10 bps) on every fill. A typical round trip therefore costs about 0.7%; published effective spreads of new listings are 0.5% to 0.7%, so a marketable sale pays about half of that.
- The 50 bps case keeps the slippage and raises the per-side cost, about 1.5% a round trip. It is a stress on purpose and is part of the pass mark.
- Not modelled: place in the queue, the order of the day's high and low, halts, an open with no trade, the closing auction's own price move.

## Account size

$30,000, long only, whole shares. A slot is about $3,000, 0.3% of a day's trading at the $1 million floor, so the 5% cap does not bind. The result says nothing about an account large enough to move a three-week-old stock.

## Event counts on 2016-19 (no returns)

Counted on a throwaway trial in a temp ledger, data to 2019-12-31, by `artifacts/quant-factory/cycle-2/ipo_quiet_period_counts.py`.

- 6,067 symbols have bars by the end of 2019; 1,383 have a first bar after the file's first session; 492 match a prospectus and pass the kind and name test (91, 128, 145, 128 by year; 473 on form 424B4, 19 on 424B1; 4 depositary). None has a first bar before 2016-02-01.
- The prospectus is filed on the first bar's day for 262, the next day for 152, two to five days later for 76, and before the first bar for 2 (one and four days).
- `E` is 15 to 19 sessions after the first bar (16 or 17 for 316 of 355).
- Default: 355 signals (60, 91, 104, 100 by year); 40 dropped under $5, 91 for dollar volume, 2 with no bar. 305 fill on the first entry session, 346 by the second, 9 never, none in part. Ten slots take 336 and skip 10.
- Entry `E-7`: 364 signals; entry `E-3`: 352. Floor $5 million: 176 (default entry). First-day winners: 177. Both: 93. Exit `E-1` takes 344 of the default's filled signals, exit `E+1` 334.
- 36 of the 492 issuers had filed a 10-K, 10-Q, 20-F or 40-F at least 30 days before the prospectus; 30 of them fail the price or volume floor anyway, and of the 6 that pass 5 are real IPOs. Hence no such test in the rule.

## What the data cannot show

- **How many underwriters and when the analysts really wrote.** The published return sits in deals with three or more managers and grows with the number of initiations. Neither is on disk: the day is assumed from the 25-day habit, the deal size from dollar volume. Initiations on session `L + 25 days` are the practice as far as I recall single cases (not checked against a file); the exit variants bracket a day either side.
- **The offer price**, so no underpricing, and "first-day winner" is open to close.
- **Whether the list is IPOs.** It is a company-name match of first bars to prospectus rows. Follow-ons on an uplisting, direct listings and best-efforts deals carry the same forms; the hand check samples 20 of several hundred. A company renamed after its IPO carries its later name in the price file, fails the match and is lost: a selection on a later event, in tuning and judging alike, of unknown size.
- **The spread and the queue** in a stock three weeks old. The resting bid is assumed filled whenever the day trades 0.1% through it; whether `limit_fills` is fair in these names is checked only by counts and by eye.
- **Why bars ended**, hence the flat 30% haircut; a ticker change looks like a delisting.
- **Wrong adjustment factors** the repair cannot see (a real split with no factor).
- **A right tail.** A week in a new IPO has a standard deviation near 9%. With a few hundred trades a true mean of half a percent cannot be told from zero, and one hot year (by the research plan's count 2021 had about four times the IPOs of 2022) can carry the six.
- **Scale** beyond $30,000, and anything after 2025.
- **Cleanliness.** The 2020-25 years of this price file were read by the 13D trials (2026-12-14) and by `insider-cluster-thin` (2026-12-17), and test4 ran 34 single-stock variants on it. No IPO rule has read them, but the research agent's screen counted the 2020-25 IPOs by year (names and first-bar dates, no returns). The verdict must say the window is not untouched. The ledger holds 19 trials; this is the twentieth, so about two lucky passes are expected among them.

## Related earlier trials and how this differs

- No IPO, new-listing or analyst-coverage rule is in the ledger or the status doc. The cycle 1 report rejected "new listings after their first quarters" unread, as a long hold (small IPOs lag in their first year); this is a one-week event trade inside the first month.
- `insider-cluster-thin` (2026-12-17, failed: -7.9 points a year against IWM): the same protocol, price file, fill engine and IWM park; a different event (insider purchases), a 60-session hold and thin stocks. Its lessons are carried over: factor repair, the haircut at 0% and 100%, the all-signal table, and a placebo share read beside the placebo's own level.
- `small-cap-activist-13d`, `cef-activist-13d` (2026-12-14, failed): filings matched by company name to the same price file, bought at the open, held 60 sessions against SPY. Same name-match weakness; different event, order type and horizon.
- `index-deletion-rebound` (2026-12-07, failed) and `cef-year-end-basket` (passed): other calendar-known events; neither touches new listings.
- `small-loser-year-end` (2026-12-17, failed): a seasonal on paper portfolios.
- A fail here closes the mechanism. It is not to be registered again with another day count, entry day or size filter.

## Sources

- Bradley, Jordan and Ritter, "The Quiet Period Goes Out with a Bang", Journal of Finance 2003 (1,611 IPOs, 1996-2000): coverage starts at once for 76% of firms, almost always favourably; five-day abnormal return 4.1% with coverage against 0.1% without; larger with more initiations. https://ideas.repec.org/a/bla/jfinan/v58y2003i1p1-36.html
- Bradley, Jordan, Ritter and Wolf, "The IPO Quiet Period Revisited", Journal of Investment Management 2004: of the 3.1% over days -2 to +2, 2.32% falls on days -2 and -1; the run-up starts about seven sessions before; 1.7% with one initiation, 6.4% with more than three; the number of managers predicts the number of initiations; for IPOs of 2001 to mid-2002 (94 deals) the return is 1.4% and not significant. https://site.warrington.ufl.edu/ritter/files/2016/01/The-IPO-Quiet-Period-Revisited-2004-02.pdf
- Highfield, Lach and White, "The quiet period is making noise again", Applied Financial Economics 2008 (2002-05, 40-day period): 1.89%, read from the thesis below. https://ideas.repec.org/a/taf/apfiec/v18y2008i17p1363-1378.html
- Kempen, "The IPO Quiet Period Anomaly", Erasmus thesis 2018: 0.62% in the 2007-09 bear market (not significant), 1.17% in 2009-11 (1.13% of it on days -2 and -1), and -0.12% for 538 IPOs of 2012-15 measured at day 41, which by then was no longer the day most banks wrote. https://thesis.eur.nl/pub/45325/Kempen-F.R.M.-450773-.pdf
- Dambra, Field, Gustafson and Pisciotta, "The consequences to analyst involvement in the IPO process: Evidence surrounding the JOBS Act", Journal of Accounting and Economics 2018: after the JOBS Act the price reaction to affiliated analysts' initiations is significantly muted. Abstract only. https://econpapers.repec.org/RePEc:eee:jaecon:v:65:y:2018:i:2:p:302-330
- FINRA Rule 2241 (2015) cut the required quiet period to 10 days; underwriters keep to 25 days, the prospectus-delivery period. Search summary of FINRA notices, not read in full. https://www.finra.org/rules-guidance/notices/15-30
- The research plan's own figures (25-day habit in about 78% of 2012-14 initiations; the tuning-years look): `artifacts/quant-factory/cycle-2-plan.md`, rank 2.

What the sources imply for this card. The effect was 3% to 4% in the 1990s, about 1% to 2% in each later sample, belongs to deals with several managers, and sits mostly in the two sessions before the reports. Nobody has published a test at day 25 after 2015, and the one paper on the JOBS Act years finds the reaction to these reports muted. Against that stand a round trip of about 0.7% and a tuning-years median of zero. The honest prior is a fail.
