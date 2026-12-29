# tender_expiry_short

Trial card, written 2026-12-23 before any run. Ledger name `tender-expiry-short`, protocol `recent` (tune on 2016-01 to 2019-12, judge 2020-01 to 2025-12 read once, benchmark SPY), `max_variants=2`. A short-side trial: backtest only, under the bullet "Short-side trials" of `AGENTS.md`. No short order goes to any account from this trial; a pass leads only to a no-orders shadow that records the broker's easy-to-borrow flag at each signal. 2026 is never read.

The researcher who found the idea held it back as a near miss and put a pass at 15% to 25%. After the counts and the reading below, the research agent puts it at about 15%. It runs because the owner's standing instruction is to test an idea that has a mechanism, a rule fixable beforehand, data on disk and unread judging years, and to let the gate decide. Nothing below may be changed after a result is seen, and nothing may be bent to rescue it.

**The tuning years can only reject this idea, not support it.** They hold 28 signals and 26 trades. The researcher has already seen them at both holds (below). A tuning result on 20 to 40 trades has failed to carry over five times.

Why the recent protocol: the only price file with delisted names starts in 2016, the offer list covers filings of 2016-25, and the published profit from trading these offers was gone by 2000-15 (Sources), so older samples describe a market that no longer exists.

## Question

A company offers to buy back a block of its own shares at a fixed price or inside a price range. While the offer is open its bid holds the price up and traders buy to tender. The offer ends on a date printed in the offer document. From the next session the bid is gone, the company may not buy its own shares in the market for ten business days (SEC Rule 13e-4(f)(6)), and shares that were tendered and not taken come back to their holders. Does selling a liquid common stock short at the open of the first session after the expiry date printed in its own tender offer document, paired with an equal purchase of SPY, and covering at the close five sessions later, earn more than SPY alone and more than the same short in random liquid common stocks of the same recent return and volatility over the same days, after trading costs and a borrow fee, on a $15,000 account?

Four things about this question are fixed by the short rules and the data, not by choice:

- **Only stocks at $5 or more with $10 million a day traded.** The published samples are mostly smaller companies.
- **Entry is after the expiry.** The preliminary result of the offer is usually announced before that open. The rule ignores it.
- **The expiry date is the one in the original document.** An offer that was extended is entered early. That is reported as an attack, not handled by the rule.
- **Only offers whose document mentions odd lots.** The list was built for another project and holds no others.

## Rule

Everything below is the default (variant 1). A variant changes only the hold. Sessions are the dates of `common.benchmark(trial)`.

The engine is that of `trials/reverse_split_short/run.py` as it uses `trials/dividend_cut_short/run.py`, `trials/acquirer_s4_registration_short/run.py` and `trials/private_placement_notice_short/run.py`: the limit sale, SPY pair, slots, half-account limit, bars-end rule, placebo accounts, signal table, paired histories, borrow-fee figures, trimmed comparison, selection rule, gate, repair of wrong adjustment factors (`repair_factors`) and per-name windows by the bars' `security` id are reused, not rebuilt. What differs is named where it differs: the event (the offer list), the tests on it, the placebo's exclusion, the reports, the marks and the seed (`2026122318`). A trade follows its security: bars of a later company under the same ticker are not its bars. No window is grouped by `symbol`.

### The offer list

`/data/contextual/artifacts/alpha-2026-11-10/tender/offers.jsonl`: 438 rows, one for each original SC TO-I filing of 2016-25 whose text mentions odd lots, written by `parse.py` in that folder for the odd-lot project of 2026-11-11. Fields used: `accession`, `day` (the filing day), `name`, `ticker`, `low` and `high` (the cash price or price range; equal for a fixed price), `expiry`, `foreign`, `other`, `priority`. 180 rows have a cash price and a ticker.

It has no gated loader, so `run.py` has **one** function, `offers(trial)`, that reads it. For each row it works out day 0, the first session after the row's `expiry` date. It keeps a row only when the row has an expiry date and that date is before the last session of `common.benchmark(trial)`, so day 0 exists and is on or before `trial.visible_end`. It does this before anything else and asserts that no kept row has a day 0 or an expiry after `trial.visible_end`. Every read in every stage goes through it. No row with day 0 after 2019-12-31 is printed, counted or summarised before the judge stage.

Other files of that folder:

- `raw/<accession>.gz` (the offer documents) and `amendments.json` with `amend/<accession>.gz` (later filings of the same offer) may be read, **only for rows `offers(trial)` returns**, for the checks and the extension attack below.
- **Never read:** `offers.csv`, `tender.json`, `hand_check.json`, `run2.txt`, `run3.txt`, `run4.txt`. They are the odd-lot project's results for 2020-25 (prices paid, returns, final prices). No other file of the folder is needed.

### Prices

1. Two copies of the bars: the file's own, and the repaired (`repair_factors` from `trials/insider_cluster_thin/run.py`). Prices and returns use the repaired copy.
2. `raw_close` and `volume` are as traded, so `raw_close x volume` is the dollars traded that day on either side of a split.
3. Share counts come from raw prices, returns from repaired adjusted prices.
4. A spin-off shows in the adjusted prices as a one-day fall, which is a false gain for a short. Every trade with a one-day fall of 20% or more while short is listed by name in the verdict, with the result without those trades.

### Signal

Reference session `r` = the last session on or before the expiry date. Entry session `n` = day 0 = the first session after the expiry date, which is `r + 1`. Everything is known at the close of `r`. A row of `offers(trial)` is a **signal** when it passes these tests, in this order (the order only matters for the printed funnel):

1. A cash price was read (`low` is not null) and a ticker was read.
2. `foreign` is false (the offer is not priced in another currency).
3. A bar under that `ticker` on `r`. The security is the one that bar carries.
4. The security is of `kind == "common"` (`common.securities()`; only `kind` and `name` are read, never `first`, `last` or `bars`).
5. **Check of the parse:** the security has a bar before the filing day, and the `raw_close` of its last bar before the filing day is between 0.5 x `low` and 1.5 x `high`. This is a test of the ticker and the price together: a wrong ticker, a price for a note or a receipt, or a price in other units fails it. It is made on the day the document was written, so a split between the filing and the expiry does not fail it. Herbalife's offer of April 2018 (range $98 to $108, a 2-for-1 split before the expiry, close on `r` $55.05) passes and stays, as it should: it is a real offer.
6. `raw_close` on `r` of **$5** or more.
7. At least 61 bars through `r`, and the median of `raw_close x volume` over the last 60 bars through `r` of **$10,000,000** or more.
8. A next session `n` exists in the window.
9. **Price test:** the adjusted low of `r` is not 10% or more below the previous adjusted close (the SEC's short-sale price test would be in force on `n`). Dropped and counted.

Two rows matched to the same security with the same day 0 are one signal; the row filed first is kept.

Not tests, printed for each signal: `other` (the parser's flag for words about an exchange offer, options or notes near the top of the document; no tuning signal has one), `priority`, and whether the offer is a Dutch auction (`low` below `high`) or at a fixed price.

Wherever the price range is compared with a price on `r`, it is first put in the share units of `r`: `high x (raw_close / close on r) / (raw_close / close on the last bar before the filing day)`, and the same for `low`. A dividend between the two days moves this by under 1%.

A signal belongs to the window that holds its day 0.

Measures for the placebo, all through `r` on the repaired copy: `p60` = adjusted close on `r` over the adjusted close 60 bars earlier, less 1; `v60` = the standard deviation of the last 60 daily returns; `dv60` = the median in test 7.

**Groups, reported apart at every stage, the rule unchanged:**

- Dutch auction, or fixed price.
- **Extended**, or not. An offer is extended when an SC TO-I/A in its amendment trail (`amendments.json`), filed on or before day 0, matches the pattern below in its text (tags removed, white space collapsed, the first 600,000 bytes) and has, within 300 characters after the match, a date written as month, day, year that is later than the original expiry and not later than the end of the next calendar year. The pattern, case ignored, as in `c12_tender_counts.py`: `extending the (?:expiration|offer|tender offer)|extension of the (?:expiration|offer|tender offer)|(?:has|have|had|is|are) (?:been )?extend(?:ed|ing) (?:the|its|their|until|to)\b|(?:has|have|had) been extended|announced (?:an|the) extension|extended the (?:expiration|offer|tender offer)`. The plain words "unless the offer is extended" do not match. Offers with no amendment trail on disk are a third group, "unknown" (the trail was fetched only for rows with `priority`; all 28 tuning signals have one).
- Close of `r` **above the top of the range**, or not. Above the top, nobody gains by tendering, so the mechanism does not apply.

### Entry

- On session `n`: a sell-short limit at **0.97 x the close of `r`** for `floor(0.05 x account equity at the close of r / raw_close of r)` whole shares, good for that session only. Zero shares (a stock priced above the slot): skipped and counted.
- Fill from `quant_research.backtesting.limit_fills.sell_limit_fill` with its defaults. A fill at the open receives the open less the trade's fill distance `u`, never less than the limit; a fill at the limit receives the limit. Unfilled: cancelled, skipped and counted.
- **10 slots of 5%.** A slot is taken when the order is placed and freed if nothing fills; a slot is free again on the session after its cover. With no free slot the signal is skipped and counted; no waiting list. No new short when the open shorts' value at the close of `r` plus the new slot would exceed half the account's equity.
- Earliest entry session first. Signals with the same entry session are ranked by a draw: each signal, in the order (entry session, symbol), gets one `random.Random(2026122318).random()`; the lowest goes first.
- **One short a company at a time.** A later offer by a company already short is skipped and counted.

### The SPY pair

The account holds SPY. Each short is paired with a purchase of SPY of equal size, so a slot earns SPY's return less the stock's total return (dividends owed by the short are in the adjusted prices). Base shares, pooled pair shares, cash and rounding exactly as in the engine: the whole account buys SPY at the first session's close; pair shares are reset to the open shorts' entry value at each entry (SPY's open) and each cover (SPY's close); no interest either way.

### Exit

- Hold **5 sessions**: buy to cover at the close of session `x` = the 5th session after `n` (the engine's `n + hold`), at the close plus `u`. An order for the closing auction with no limit. The short is open over six closes.
- No stop and no target. The 5% slot is the protection. The largest single-slot loss is reported.
- No bar on `x`: cover at the next bar's close.
- A short still open on the window's last session is closed there at the close plus `u`.

### Bars end while short

If the security has no bar for 5 consecutive sessions while short, the short is covered at its last close plus `u`, cash moving on the fifth session, borrow fee charged to that day; the same rule for placebos. The verdict reports how many trades ended this way, each by name with its last close. The result is also reported with that cover at the last close plus 10% and plus 30%, for the rule and the placebos. None is expected: these are seasoned companies held for one or two weeks.

## Tuning variants

Two, both listed now.

1. Hold 5 sessions (default).
2. Hold 10 sessions.

Where the default comes from. The published record puts the fall at the expiry, not after it: Peyer and Vermaelen get "almost identical" results whether leftover shares are sold 2 or 12 days after the expiry. So the literature gives no reason to hold longer than a few sessions, and the shorter hold pays less borrow and carries less noise. Ten sessions is the challenger because two mechanical things last that long: the company may not buy its own shares in the market until ten business days after the offer ends, and Lakonishok and Vermaelen note that the pro-rata count is not final until about ten days after the expiry, which is when shares not taken are back with their holders.

Choice on 2016-19, fixed now (`choose` of `trials/private_placement_notice_short/run.py`). For each variant run the base account and its 200 placebo accounts at a 1% borrow fee. A variant is eligible with at least **13 trades** in the account (half the 26 counted) and a mean net slot return above zero across all filled signals. The default is chosen unless the challenger is eligible and beats it on all three of: placebo share by at least 10 points, account excess over SPY, and mean matched excess across all filled signals. If the default is not eligible and the challenger is, the challenger is chosen; if neither is eligible the trial ends in tuning. Both variants are logged with `Trial.tune`.

Known before the run. The researcher has already seen both holds on the tuning years (`artifacts/quant-factory/cycle-12/lens-j/j_tender3.txt`), on these same 28 events, with no slots, no whole shares, a flat 0.5% against on each end, 10 bps on four legs and a 1% borrow fee:

| Look's hold | Before costs | Net mean | Net median | Share that earned | Without the two best | Worst | Net by year, 2016 to 2019 |
|---|---|---|---|---|---|---|---|
| 5 | +2.4% | +1.0% | +1.1% | 64% | +0.4% | -6.8% | -0.6, -0.6, +1.1, +2.8 |
| 10 | +2.9% | +1.5% | +2.3% | 57% | +0.3% | -12.9% | -2.1, -0.8, +0.7, +5.6 |
| 5, entered one session later | +1.7% | +0.3% | +0.1% | 54% | -0.4% | -4.5% | -0.5, +0.5, -0.2, +1.2 |

So the choice between the holds is not blind. Three differences from the look:

- The look's hold of 5 covered at the close of `n + 4` and its hold of 10 at `n + 9`. This card's cover one session later, the engine's count.
- The look sold at the open less a flat 0.5%. This card sells through a limit at 0.97 x the last close, so a stock that opens more than 3% down and does not come back is not sold.
- The account skips White Mountains twice (a share costs more than a slot).

The research agent had also seen the look's result for each event (`j_tender4.txt`) before writing the tests above. The tests keep all 28 of the look's events and add none, so no event was chosen in or out by them. The look's files may be read for comparison in the tune stage only.

## Checks before tuning

The dev agent does these first and writes them to `OUT/tender_expiry_short/checks.md`. None reads a return of the rule.

1. **Counts.** Reproduce the Event counts below: the funnel, the 28 signals by year, the 26 trades at each hold. The trade mark is fixed on this card and does not move with the recount. A difference of more than 2 signals means the rule was built differently: stop and report.
2. **Every tuning signal against its document, by hand.** For each of the 28: the row (`accession`, `name`, `ticker`, `low`, `high`, `expiry`), the price file's name for the security, and from `raw/<accession>.gz` the sentence that gives the expiry (the first match of `parse.py`'s `EXPIRES` pattern, with 60 characters after it) and the sentence that gives the price. Confirm by eye that the company is the same, that the ticker is the company's own common stock, that the expiry date and hour are the document's, and that the price is the document's. A row that is wrong is reported by name; **the rule is not changed and the row stays in**, because the same parser builds the judged list and nobody will correct that one by hand. The research agent compared the two names for all 28 (all agree) and read the expiry sentence of 11 documents (all agree with the row; the hour is 5:00 p.m., 11:59 p.m. or midnight at the end of the day, so the first session after the date is the first without the offer).
3. **The check of the parse** (test 5): print for each signal the close before the filing day beside `low` and `high`. None fails in the tuning years. Print the priced rows with a ticker that fail it, by name.
4. **Extended offers.** Print the amendment trail of each signal (day and form) and the group. Expected: 2 of 28 extended, both Herbalife (2017-09-19 moved to 2017-10-05; 2018-05-16 moved to 2018-05-24). Every other signal has an amendment with the words "preliminary results" or "final results" within two sessions after the original expiry.
5. **Above the top of the range**: expected 4 of 28 (Trinseo 2016-04, Greenhill 2017-10, Herbalife 2018-05 after its split, Cosan 2019-09).
6. **Engine self-checks (asserts in the script)**: a slot whose stock and SPY are both flat loses exactly its costs; a slot whose stock rises 10% with SPY flat loses 10% more than that, to rounding.
7. **All 26 fills by eye** against `sell_limit_fill`, with their bar, limit and `u`, and the signals that did not fill.
8. **The data cut.** Print the newest date read from the bars, from SPY and from `offers(trial)` (day 0); each must be on or before `trial.visible_end`. Assert that no window is grouped by `symbol`.

## Register

`Trial.register("tender-expiry-short", common.LEDGER, question=<the Question's last sentence, ending "Backtest only; no short order goes to any account.">, benchmark="SPY", pass_mark=<the string under Pass mark>, protocol="recent", max_variants=2)`.

## Tuning gate

The trial is judged only if the chosen variant on 2016-19, after costs at a 1% borrow fee, has account excess over SPY bought and held over the same days above zero, beats at least 70% of its 200 placebo accounts, and has a mean net slot return across all filled signals above zero. Otherwise it ends in tuning: nothing is frozen, the judging window is not read, and the status doc records "ended in tuning". The excess is measured over 2016-01-04 to 2019-12-31; the first signal is in April 2016.

Meeting the gate is not evidence for the idea. It only means the idea was not rejected on 26 trades.

## Pass mark

Fixed now, on 2020-01 to 2025-12, read once, for the frozen variant, everything net of costs at a 1% borrow fee unless a line says otherwise.

- `excess` = the account's annual return less SPY's bought and held over the same days, in points a year.
- `placebo_share` = the share of the 200 placebo accounts whose excess is below the rule's.
- **Net slot return** of a signal, slots ignored, no share rounding: SPY's return from its open on `n` to its close on `x`, less the stock's return from its sale price to its cover price, less 0.4% (10 bps on each of four sides), less the borrow fee on the short's value at each close from `n` to `x` at 1/252 of the annual fee a session.
- `extra_ok` = all of:
  - **trades:** at least **22** in the account;
  - **absolute mark, size:** the mean net slot return across all filled signals is at least **+1%** an event;
  - **absolute mark, against matched shorts:** that mean is above the mean net slot return of the stocks drawn for those signals in the 200 placebo sets (mean matched excess above zero);
  - **without the best trades:** with the best three trades removed from the rule's filled signals and from each placebo set's, the rule's mean net slot return is above the median of the 200 placebo sets' means;
  - **at a 5% borrow fee** the account's excess over SPY is still above zero.
- Pass: excess above zero, placebo share of 90% or more, `extra_ok`. Shadow candidate: the same with a placebo share of 70% to 90%. Anything else fails.

**The size mark is 1%, and it is the floor.** Cards 13, 14 and 15 fixed a mean net slot of 2% and card 17 fixed 3%. This idea's own tuning years show 1.0% to 1.5%, so a 2% mark would fail it before the run. 1% is the level recorded in the research brief of 2026-12-22 (`artifacts/quant-factory/cycle-11/brief.md`, "Lessons already paid for") below which an effect is not worth a card. It is set here before the judged block is read and is not to be changed. The verdict repeats this paragraph.

**The trade mark is 22**, for either hold: half of the 45 liquid events the researcher counted with day 0 in 2020-25 (9, 10, 12, 7, 5, 2 by year; the count read the 61 sessions up to the close before day 0 and nothing after). It is the same for both holds because the slots do not bind. Card 17's formula, scaled by this card's tuning count, would give `floor(0.5 x 45 x 26 / 28)` = 20; the mark of 22 was fixed before that count and is kept because it is the stricter of the two. About 42 trades are expected.

Register with `pass_mark="2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY > 0; beats 90% of 200 placebo accounts of same-day shorts in liquid common stocks with no tender offer of their own, matched on 60-session return and volatility fifths = pass, 70% = shadow candidate; needs 22+ trades, mean all-signal net slot return (SPY less the stock) >= 1% an event and above its matched placebo shorts, above the placebo median with the best three trades removed from both, and account excess > 0 at a 5% borrow fee"`.

### Judging procedure

One command, `judge`, in this order:

1. Refuse unless the tuning gate is met. Freeze the chosen variant.
2. Build the 2020-25 signals and write `OUT/tender_expiry_short/events_2020_25.csv`, then print it: day 0, ticker, the row's name and the price file's name, filing day, expiry, `low`, `high`, the close before the filing day, the close on `r`, `dv60`, type, `other`, the extended group, above the top or not. Then every priced row with a ticker that tests 2, 5 or 9 dropped, with the test; then the count of signals by entry year. **No return is computed before this file is written**, so the audit can see wrong tickers and wrong dates that got through. The rule is not changed by what the list shows: every signal stays in the account, in `excess`, in `placebo_share` and in every mark.
3. Run once and call `record`.

The verifier then draws 12 of the account's trades with `random.Random(2026122318).sample` and checks each as in check 2, against the document and the raw bars. The verdict gives the counts. It enters no mark. If fewer than two thirds are right, the verdict says that the result, pass or fail, is of a list that is mostly not what the card describes.

## Benchmark and idle cash

- Benchmark: SPY bought at the first session's close of the window and held, from `common.benchmark(trial)`, dividends in the prices.
- The account is never in cash. It holds the same SPY as the benchmark, and each slot adds a short and an equal SPY purchase on top. So the account's excess over SPY is the sum of its slots' results and nothing else: with no signal the account is the benchmark. That is like for like.
- By the count well under one slot is open on average (26 trades of five or ten sessions in about 1,000). The account's excess is therefore small even if the slots do well: 42 trades at 1% on a 5% slot over six years is about 0.35 points a year, about $50 a year on $15,000. The slot figures are the main reading.
- Reported beside the account figure, at each hold tried and for the frozen variant:
  - the net slot return for the account's trades and for all filled signals: count, mean, median, share above zero, the mean without the best three, a t-statistic with trades grouped by entry month, the mean before costs (the trade-level excess over SPY across each holding period), and the mean matched excess;
  - **by entry year**, the same table, with the count of signals, trades and skipped signals in each year, and the mean of the yearly means;
  - **by group** (Dutch auction or fixed price; extended, not, unknown; above the top of the range or not), the same table. None enters a mark;
  - the path: the stock less SPY from the close of `r` to the open of `n` (the gap the rule does not get), and from the open of `n` to each close through `n + 10`;
  - the signals the price test dropped, by name, and their mean net slot return traded alone as if the short had been possible. It enters no mark;
  - the account at borrow fees of 0%, 1%, 5%, 10% and 25%, and the **break-even fee**: the annual fee at which the mean net slot return across all filled signals is zero, and the fee at which the account's excess is zero;
  - the worst single slot, the average of the worst three, the worst drop of the account and of SPY, and the lowest and highest cash balance as a share of equity;
  - the trades that ended because bars ended; the one-day falls of 20% or more; the signals skipped by each rule (price test, zero shares, unfilled limit, no slot, half-account limit, already short).
- The SPY file lacks two dividends (2016-03-18 and 2018-06-15, about 0.45% each). Base shares and the benchmark hold the same SPY, so only pair shares open across a missing dividend are touched. By the count no slot is open across either at either hold. The dividends are not put back, as on the earlier cards. The tuning report prints how many slots were open across each.

## Placebo

200 accounts (seeds 1000 to 1199), in tuning and in judging.

- For each signal of the rule, a random security on the same reference session `r` that:
  - is of kind common, with a bar on `r`, `raw_close` of $5 or more, at least 61 bars and `dv60` of $10 million or more;
  - is **not in a tender offer of its own:** no row of `offers(trial)` with a ticker, matched to it by test 3, whose filing day is on or before `r` and whose day 0 is `n - 60` sessions or later; and is not a signal of the rule;
  - is not under the price test on `r`;
  - sits in the **same fifth of `p60` and the same fifth of `v60`** as the event stock. Fifths are cut each session over this pool, the two sorts made separately (25 cells). A cell with fewer than 5 candidates falls back to the volatility fifth alone; such draws are counted;
  - is not short in that placebo account.
- Then the same engine: the same limit, the fill distance `u` of the trade it shadows, hold, cover, slots (in the rule's signal order), half-account limit, bars-end rule, costs, borrow fee and SPY pair. The placebo takes its stock whether or not the rule's order filled.
- The same draws, traded with slots ignored, are the 200 placebo sets of the absolute marks and of the trimmed comparison, and give each trade its matched excess.
- Why this match: a stock at the end of its own buyback offer has usually risen (16 of the 28 tuning signals sit in the two highest fifths of 60-session return). A placebo of average stocks would credit the rule with whatever recent risers did next.
- What it leaves open: **sector**, **size**, and companies in a tender offer that is not on the list (a document that does not mention odd lots). No sector data is on disk.

## Paired histories

40 for the frozen variant on the judging window (and for the chosen variant in tuning), seeds 0 to 39. Each history draws: the fill distance `u` of every trade, uniform on 0.3% to 0.7%; a random 10% of signals missed (no borrow that day); and the draws that rank same-session signals. Each rule history is paired with one placebo history on the same seed. Report the median and worst excess over SPY, the share of histories ahead of SPY and the share ahead of their paired placebo. These do not enter the ledger record; the base run and its 200 placebos do.

## Fills and costs

- Orders are limit orders at entry (0.97 x the last close, day order) and closing-auction orders at the cover.
- Fill distance: one `u` per trade, uniform on 0.3% to 0.7%, drawn in signal order (entry session, then symbol) by a second `random.Random(2026122318)` in the base run, separate from the ranking draws. The sale receives the open less `u`; the cover pays the close plus `u`. A placebo trade uses the `u` of the trade it shadows.
- 10 bps a side on both legs: four sides a slot. SPY trades at its open or close with no fill distance.
- Borrow fee: 1% a year in the base case on the short's value at each close; **5% a year** as the attack the pass mark must survive (the fee `AGENTS.md` sets for seasoned stocks); the break-even fee reported.
- A round trip costs about 1.4% of the slot at either hold (0.4% + 1.0% + 0.02% to 0.04%). At a 5% fee: 1.5% and 1.6%.
- `sell_limit_fill` caps a fill at 5% of the day's volume; a $750 slot is under 0.01% of a day at the $10 million floor, so the cap never binds.
- Not modelled: the interest on the borrowed money behind the SPY pair, or the lack of interest on the short's proceeds; a recall of the borrowed shares; a halt; an auction with no trade; the price test other than by the daily low of `r`.
- `AGENTS.md` asks a replay to model the account as it trades (kill rule, cash limit, pre-report entry block). This trial sends no order to any account, so the card models the short-side rules only.

### Attacks, reported in the audit and the verdict (none is a mark unless named under Pass mark)

Costs at 25 bps a side on every leg. Fills 1% against on each end. Entry one session later. Entry at the day-0 close. The best three trades removed from the rule and from each placebo. The best year removed. 2020-21 alone and 2022-25 alone. Extended offers removed, and offers of unknown extension removed. Dutch auctions alone and fixed-price offers alone. Offers above the top of their range removed. A 5% and a 10% borrow fee and the break-even fee. A different placebo seed. The slot limit lifted. The price test removed. The account at $15,100. Without any one trade. Twelve trades checked by hand against the raw bars and the offer rows.

## Account size

$15,000, whole shares. A slot is about $750. A stock priced above the slot cannot be shorted and is counted (White Mountains, twice in the tuning years, at about $870 a share). The SPY pair is rounded for the book as a whole. The result says nothing about a larger account.

## Event counts on 2016-19 (no returns)

Counted on a throwaway `recent` trial in a temp ledger, data to 2019-12-31, by `artifacts/quant-factory/cycle-12/c12_tender_counts.py` (output: `c12_tender_counts.txt` beside it). No price after `r` is read; the slot count uses the session calendar only. Every order is assumed filled and the half-account limit is not applied, so the engine's counts can differ a little.

- Rows of the offer list with an expiry date and day 0 to 2019-12-31: 164. No cash price read: 61. No ticker read: 22. **Priced, with a ticker: 81.**
- Dropped in the rule's order: priced in another currency 2 (Brookfield Property Partners, Encana); no bar under the ticker on `r` 10; a fund 1; check of the parse 0. That leaves 68 common stocks.
- Of those: under $5 on `r` 12; under 61 bars 5; under $10 million a day 23; price test 0.
- **28 signals** (5, 5, 9, 9 by year) on 22 companies; day 0 from 2016-04-26 to 2019-09-30. 25 Dutch auctions, 3 fixed price. Every one has the odd-lot priority flag and none has an `other` flag. In all 28 the expiry date is itself a session.

| Day 0 | Ticker | Low | High | Close before filing | Close on `r` | `dv60`, $ million | Notes |
|---|---|---|---|---|---|---|---|
| 2016-04-26 | TSE | 35.63 | 35.63 | 35.14 | 43.49 | 17 | fixed; above the top |
| 2016-06-09 | MNST | 142.00 | 160.00 | 148.79 | 155.18 | 168 | |
| 2016-08-05 | MSM | 66.00 | 72.50 | 72.51 | 72.22 | 39 | |
| 2016-11-16 | SLGN | 45.50 | 52.25 | 47.81 | 51.61 | 12 | |
| 2016-12-16 | WBMD | 55.00 | 55.00 | 53.83 | 52.86 | 35 | fixed |
| 2017-05-25 | CIT | 43.00 | 48.00 | 45.36 | 47.58 | 98 | |
| 2017-09-15 | WTM | 825.00 | 875.00 | 850.65 | 872.01 | 16 | zero shares |
| 2017-09-20 | HLF | 60.00 | 68.00 | 61.95 | 67.21 | 63 | extended to 2017-10-05 |
| 2017-10-26 | GHL | 17.00 | 17.00 | 16.85 | 17.30 | 10 | fixed; above the top |
| 2017-12-20 | CZZ | 9.23 | 9.65 | 8.39 | 9.41 | 10 | |
| 2018-02-08 | CHDN | 230.00 | 265.00 | 238.65 | 257.55 | 28 | |
| 2018-03-15 | GHL | 18.50 | 20.50 | 18.60 | 20.50 | 10 | |
| 2018-05-08 | WTM | 825.00 | 875.00 | 806.17 | 864.00 | 29 | zero shares |
| 2018-05-17 | HLF | 98.00 | 108.00 | 103.02 | 55.05 | 99 | 2-for-1 split before `r`; extended to 2018-05-24; above the top |
| 2018-05-24 | CIT | 50.00 | 56.00 | 52.90 | 55.26 | 55 | |
| 2018-05-24 | WHR | 150.00 | 170.00 | 155.48 | 164.65 | 155 | |
| 2018-05-30 | ABBV | 99.00 | 114.00 | 96.55 | 99.47 | 726 | |
| 2018-08-28 | QCOM | 60.00 | 67.50 | 62.04 | 67.34 | 577 | |
| 2018-12-31 | CZZ | 8.88 | 9.30 | 8.09 | 8.95 | 11 | |
| 2019-03-26 | BPR | 19.00 | 21.00 | 19.95 | 20.16 | 28 | |
| 2019-06-03 | JCI | 36.00 | 40.00 | 38.98 | 38.52 | 212 | |
| 2019-07-09 | LYB | 77.00 | 88.00 | 79.22 | 87.37 | 254 | |
| 2019-07-11 | GME | 5.20 | 6.00 | 5.44 | 5.18 | 29 | 18 cents above the $5 floor |
| 2019-08-16 | ADS | 144.00 | 162.00 | 158.00 | 152.50 | 102 | |
| 2019-08-19 | DVA | 53.50 | 61.50 | 56.05 | 57.82 | 134 | |
| 2019-09-10 | LBTYA | 25.25 | 29.00 | 25.98 | 27.44 | 46 | |
| 2019-09-26 | CZZ | 12.00 | 14.10 | 12.82 | 15.40 | 12 | above the top |
| 2019-09-30 | MSGN | 15.00 | 17.50 | 14.32 | 16.32 | 10 | |

- **Account trades with ten slots and one short a company: 26 at each hold** (5, 4, 8, 9 by year). The two skipped are White Mountains (zero shares). The slot limit never binds: at most 3 shorts are open at once at 5 sessions and 4 at 10 (late May 2018). No company is already short when its next offer ends. No cover falls after 2019-12-31. No slot is open across a missing SPY dividend.
- **Extended: 2 of 28**, both Herbalife. They are entered 12 and 6 sessions before the offer really ended.
- **Above the top of the range on `r`: 4 of 28.**
- **Near the floors:** seven signals have a `dv60` of $10 to $12 million (Silgan, Greenhill twice, Cosan three times, MSG Networks) and GameStop closed at $5.18. GameStop is one of the look's two best events.
- **Against the researcher's look.** This card's tests reproduce all 28 of its events and add none.
- Placebo pool on signal days: median 1,719 securities, smallest 1,594; candidates in the signal's cell: median 72, smallest 13; no fallback. (The count left out only the rule's own signals of the last 60 sessions, not every company in an offer; the engine's pool is a few names smaller.)
- Signals by fifth of 60-session return (1 lowest): 5, 1, 6, 8, 8. By fifth of volatility (5 highest): 7, 7, 3, 8, 3.
- Not counted: any row with day 0 after 2019. The researcher's single count of 45 for 2020-25 is the only figure from those years on this card.

## What the data cannot show

- **Borrow.** No borrow history exists, so hard-to-borrow names cannot be told apart. $5 and $10 million a day stand in for easy-to-borrow. These are mostly large seasoned companies, so this is a smaller worry here than on the earlier short cards, but a stock in the last days of a tender offer is one that arbitrageurs may already be short. The verdict must say that borrow history does not exist.
- **Offers not on the list.** The list holds only original SC TO-I filings whose text mentions odd lots. How many issuer tender offers lack an odd-lot clause was not measured. The placebo pool can hold such companies.
- **Offers the parser could not read.** 83 of the 164 rows to 2019 have no cash price or no ticker read. Some are funds and offers for other securities; some are real offers for common stock that the patterns missed.
- **Extended and withdrawn offers.** The rule enters at the original date. An extended offer is entered while the bid still stands; a withdrawn one is entered as if it had ended. The extension group is read from amendments by a pattern, checked by hand only on the tuning years, and only where the trail is on disk.
- **Raised or lowered prices.** The range is the original document's. An amendment that changed it is not read (Cosan in September 2019 may be one: its close on `r` is above the original top).
- **The open of day 0.** The preliminary result is announced before it. Whether a short would fill at that open on a news morning, and at what distance from the print, is not in daily bars. Entered one session later the look's result is 0.3%.
- **The price test** beyond the daily low of `r`.
- **Settlement.** A purchase settled three days later until 2017-09-05, two days later until 2024-05-28 and one day later after that; the last day on which a buyer can still tender without a guarantee of delivery moved with it. The judged years hold two of the three.
- **Sector and size matching**, as said under Placebo.
- **Financing**, recalls and halts, as said under Fills and costs.
- **Securities of kind `unknown`**: left out, some of them common stocks.
- **The tuning years.** 28 signals in a market that rose in three of four years; 8 of them in June to September 2019.
- **The judged years are uneven.** By the count 31 of the 45 events fall in 2020-22 and 7 in 2024-25 (a 1% tax on buybacks began in 2023). The result will mostly be a result about 2020-22.
- **Scale** beyond $15,000, and anything after 2025.
- **Cleanliness.** The 2020-25 prices of this file were read on the short side by five earlier trials in other families (`acquirer-s4-registration-short`, `ipo-lockup-expiry-short`, `private-placement-notice-short`, `dividend-cut-short`, `reverse-split-short`) and on the long side by several more. No trial has traded a stock after a tender offer ends. The odd-lot project of 2026-11-11 read these same stocks for 2020-25 from the filing to the expiry-day close and was paid the offer price; its results sit in the files this trial may not read, and the research agent did not open them. The ledger holds 31 trials; this is the thirty-second, so about three lucky passes are expected among them.

## What stands against the idea (to be stated in the verdict)

- After costs the effect is 1.0% to 1.5% an event on its own tuning years, and 0.3% to 0.4% without the two best (GameStop in July 2019, Alliance Data in August 2019).
- Two of four tuning years lose after costs. 2019 carries the ten-session figure.
- Entered one session later it earns 0.3%.
- The one split fixed beforehand, the size of the offer against the stock's own trading, went the wrong way: the larger half fell less.
- The published record shows the fall at the expiry, not a drift over the days after it (Peyer and Vermaelen: the same result selling 2 or 12 days after). Their table 13 also shows that by 1996-2001 the price before the expiry already matched the price after it once every holder is assumed to tender.
- The profit from tendering into these offers was gone by 2000-15 (Kadapakkam, Zhang and Yildirim). No study was found of the days after the expiry in any recent year.
- Two tuning offers were extended and four ended with the stock above the top of the range. In those six the mechanism the card describes was not at work on day 0, and the rule trades them anyway.
- GameStop, one of the two best, sat 18 cents above the $5 floor.
- With about 42 judged trades the placebo mark is decided largely by noise, and most of them fall in 2020-22.
- About 42 trades at 1% on a 5% slot is about $50 a year on $15,000. A pass leads to a shadow that sends no orders.
- The size mark is at the floor. Cards 13 to 15 used 2% and card 17 used 3%.
- Borrow history does not exist.

## Related earlier trials and how this differs

- Odd-lot tender offers (2026-11-11, failed on three of five parts; `artifacts/alpha-2026-11-10/tender`): the long side of the same offers. It bought 99 shares after the filing and tendered them at the offer price. It never held a share after the expiry. This card uses its list of documents and none of its results.
- Cycles 3 and 5 closed the long side of issuer tenders (buy on the announcement) on 2016-19 looks. This card trades the other side after the offer has ended.
- `reverse-split-short` (2026-12-23, passed, fragile: the gain is the entry day): the same engine. That event is a share consolidation; its 2020-25 years are closed to any variant of it. This is a different event population.
- `ipo-lockup-expiry-short` (met every return mark, failed a trade-count mark set by guess), `private-placement-notice-short`, `acquirer-s4-registration-short` and `dividend-cut-short` (all failed on return): the other short-side trials. Like the lock-up card, this one acts on a calendar date printed in a document. Its trade mark comes from a count of the judged years' events, not a guess.
- `insider-cluster-thin` (failed; looked fine in tuning through slot luck): hence the all-signal condition in the tuning gate.
- A fail here closes the short after an issuer tender offer ends in stocks that meet the short rules. It is not to be registered again with another hold, another entry session, a split by offer type or size, the extended offers removed, or other price and liquidity floors.

## Sources

Read on 2026-12-23. Peyer and Vermaelen was read in its section 5 and table 13 from the working-paper text; the others as abstracts and search summaries, so their figures are as summarised.

- Lakonishok and Vermaelen, "Anomalous Price Behavior Around Repurchase Tender Offers", Journal of Finance 45(2), 1990: fixed-price offers 1962-86; buying before the expiry and tendering earned more than 9% in under a week; shares not taken were sold 12 days after the expiry because the pro-rata count is not final until about ten days after (the last point as Peyer and Vermaelen report it). https://ideas.repec.org/a/bla/jfinan/v45y1990i2p455-77.html
- Kadapakkam and Seth, "Trading Profits in Dutch Auction Self-Tender Offers", Journal of Finance 49(1), 1994: buying after the announcement and selling before the expiry earned about 1.7%, buying before the expiry and tendering about 1.4%; larger in smaller companies. https://ideas.repec.org/a/bla/jfinan/v49y1994i1p291-306.html
- Peyer and Vermaelen, "The Nature and Persistence of Buyback Anomalies", Review of Financial Studies 22(4), 2009: 141 fixed-price offers 1987-2001, premium 22%, holders who did not tender ended 8% up; the tendering rule earned 8.6% (80 events, t 5.5); 200 Dutch auctions earned 2.9% (t 4.3); 25 of the 141 offers were extended once, 5 twice and 1 four times; results "almost identical" selling 2 or 12 days after the expiry; in 1996-2001 the return expected if every holder tenders was 0.0%. https://ideas.repec.org/a/oup/rfinst/v22y2009i4p1693-1745.html ; text read: http://www.dimfunds.com/wp-content/uploads/2015/09/08.03.27-Nature-of-Buyback-Anomalies.pdf
- Kadapakkam, Zhang and Yildirim, "A reexamination of the tendering profit anomaly", Review of Quantitative Finance and Accounting 56(4), 2021: for 2000-2015 "abnormal profits from tendering have disappeared" in operating companies; in closed-end funds about 0.5%, not significant after costs. https://ideas.repec.org/a/kap/rqfnac/v56y2021i4d10.1007_s11156-020-00935-4.html
- Kadapakkam and Seth, "Capital Gains Taxes and Stockholders' Response to Dutch Auction Tender Offers", Financial Review 32(4), 1997: studies returns on the expiry day of Dutch auctions; the abstract gives no figure. https://ideas.repec.org/a/bla/finrev/v32y1997i4p779-99.html
- SEC Rule 13e-4(f)(6), 17 CFR 240.13e-4: an issuer may not buy the shares that were the subject of its tender offer, other than through the offer, until ten business days after the offer ends. Read from SEC staff letters that describe the rule, not from the rule text. https://www.sec.gov/Archives/edgar/data/0000859737/000119312513453691/filename1.htm
- The research file and its looks: `artifacts/quant-factory/cycle-12/lens-j-first-sessions.md` (section 3), `cycle-12/lens-j/j_tender2.py`, `j_tender3.py`, `j_tender4.py` and their `.txt`; this card's counts: `cycle-12/c12_tender_counts.py`.

What the sources imply for this card. Every study is about the holder who tenders, in samples that end in 2015 or earlier. They agree that the price after the expiry sits below the price paid, and that by the late 1990s the market priced this in before the expiry. None measures a short entered after the expiry, in liquid stocks, in the years this card judges. The one finding that bears on the hold says the price is the same 2 and 12 days after. The five-session hold and the 1% this card asks for rest on the researcher's look at 28 events, not on a published return. The honest prior is a fail.
