# new_preferred_month_end

Trial card, written 2026-12-22 before any run. Ledger name `new-preferred-month-end`, protocol `recent` (the protocol allows tuning to 2019-12; this card tunes on 2019 only; judge 2020-01 to 2025-12 read once; benchmark SPY), `max_variants=6`. A long rule: a pass may lead to paper orders, so "What stands against the idea" below goes into the verdict whatever the result. 2026 is never read.

The researcher who found the idea put a pass at 15 to 20%. Mine is under 10%: this card adds the cost of the SPY legs, a stricter fill rule and five slots to a look that showed +0.18% an event against SPY before them. The likeliest single outcome is that the trial ends in tuning. It runs because it meets the bar and the gate decides. Nothing below may be changed after a result is seen.

Why the recent protocol, and why 2019 only: the largest preferred-share fund (PFF) has tracked an ICE index rebalanced at each month-end since 2019-02-01. Before that it tracked an S&P index on a quarterly schedule, and new preferreds behaved differently around its dates (a rise 10 to 15 sessions ahead, then a fall into and through the date; researcher's look). Earlier years describe another rule book. Tuning is therefore eleven month-ends, 2019-02-28 to 2019-12-31.

## Question

A newly listed NYSE preferred share that qualifies for the ICE index is added at the first month-end after its listing, and the fund buys it at that close. Does buying each new NYSE preferred with a resting limit order five sessions before its first month-end and selling at the close one session before it, in up to five slots funded out of an SPY holding, beat SPY bought and held, and beat seasoned preferreds bought over the same sessions through the same orders, after the costs of both legs, on a $15,000 account?

## Data

- Bars: `artifacts/quant-factory/cycle-10/card16-data/bars_raw.parquet` (unadjusted) and `bars_all.parquet` (adjusted), in the main checkout. Columns symbol, date, open, high, low, close, volume; 821 preferred symbols plus PFF and SPY; 2018-06-01 to 2025-12-31; fetched from Alpaca by `fetch.py` beside them. They are not in `trials/common.py`.
- **One loader.** `run.py` has one function that reads these two files. It drops every row dated after `trial.visible_end` before anything else and asserts it. Every stage reads the bars through it and in no other way. Before the judge stage nothing dated after 2019-12-31 is printed, counted or summarised.
- `symbols.csv` in the same folder is used only for the name text of a symbol, and only in reported tables, never in the rule. Its names come from the first snapshot that showed the symbol, so a name may postdate the event, and for a reused symbol it is stale (`JPM.PRC` and `NEE.PRO` carry the names of earlier securities).
- Sessions are the dates of SPY's bars from the loader. For a calendar month, `T` is its last session and `T-j` is the session `j` sessions before it.
- Dividends. The adjusted file is rounded to the cent on a back-adjusted scale, so its factor (adjusted close over raw close) wobbles by up to 0.2% a day and its level depends on dividends paid up to 2025. Only a step is read: a dividend goes ex on session `d` when the factor rises by **0.2% or more** from the symbol's previous bar; its amount is the previous raw close times `1 - previous factor / factor on d`. A step of 20% or more is a split: the event or placebo draw is skipped and counted. Prices, share counts and limits are raw. A holding's return is its raw price change plus the dividends that go ex after its fill session and on or before its exit session. SPY and PFF returns come from their adjusted closes and opens.

## Rule

Everything below is the default (variant 1). A variant changes only what its line says.

### Events (nothing later than the close of T-5 is read to decide)

1. Universe: every symbol in the bars with the preferred suffix (`.PR` in the symbol).
2. First bar `f`: the symbol's earliest bar. A symbol whose first bar is 2018-06-01, the file's first day, was listed earlier and is never an event.
3. Age at a month-end: `k` = the number of sessions from `f` to `T`. The symbol's month-end is the first `T` with `k` of 6 or more. It is an event there when `k` is at most 30, it has a bar on `T-5`, and `T` is 2019-02-28 or later. One event a symbol. (With `k` under 6 the issue listed after the index's cut-off, the third business day before the last; whether an issue listed four or five sessions before `T` made that month's index is not known, and such an issue is bought a month late if it did.)
4. Not a symbol change: the symbol is dropped when another preferred symbol with the same text after `.PR` has its last bar on the session just before `f`, has no bar from `f` to `T-5`, and its last raw close is within 2% of this symbol's first raw open. That is the same issue under a new issuer symbol; it is already in the index. On 2019 this drops six (`CTA.PRA`, `CTA.PRB`, `GL.PRC`, `TFC.PRF`, `TFC.PRG`, `TFC.PRH`) and misses one (`TFC.PRI`, the old `STI.PRA` under another series letter).
5. No filter on price, size or type. The rule buys every new NYSE preferred symbol, and some never entered the index.

### Entry

- Slot: one fifth of the account's equity at the close of `T-5`.
- Order: a buy limit at the raw close of `T-5`, rounded down to the cent, for `floor(slot / limit)` whole shares. It rests on `T-4`; what is unfilled rests on `T-3`; the rest is then cancelled. Zero shares (a share dearer than the slot): skipped and counted.
- Fills: `quant_research.backtesting.limit_fills.buy_limit_fill` with its defaults, on the raw bar: at most 5% of the session's volume; at the limit only when the low trades 0.1% through it; at the open when the open is at or under the limit. A session with no bar fills nothing.
- Price paid: a fill at the limit pays the limit. A fill at the open pays the open plus `u`, never more than the limit; `u` = 0.5% in the base run.
- A dividend that goes ex on a working session lowers the limit by its amount (rounded down to the cent) from that session on, as an exchange does with a resting buy order.
- **Five slots.** A month-end with more than five events takes five by a seeded draw made before any order is placed: `random.Random(int(T.replace("-", ""))).sample(sorted(symbols), 5)`. An unfilled order is not replaced.

### Exit

- All shares at the raw close of `T-1`. At most 5% of that session's volume; any rest is sold at the close of each following session under the same cap.
- No stop and no target. The position is held three sessions at most (`T-4` to `T-1`); the largest single loss is reported.

### The SPY legs

The account holds SPY. Preferred shares are whole; SPY is traded in fractions of a share (see Account size).

- **Sale.** At the close of each session on which a preferred buy filled, SPY is sold at its close for the cost of that session's fills, costs included.
- **Buy-back.** At the moment the preferred is sold, the proceeds buy SPY: at SPY's close on `T-1` (variants 3 and 4: SPY's open on `T`, SPY's close on `T`).
- An order that does not fill trades no SPY and pays nothing: the slot stays in SPY.
- From a fill to that session's close the account holds both the preferred and the SPY it will sell, up to twice its equity for part of a session. It needs a margin account's buying power; no financing is charged because both trades settle together.
- So the account's result is SPY's, plus each filled slot's result, less SPY's from the close of the fill session to the exit.

### Bars end while held

No bar on the exit session: sold at the close of the next bar. No bar for 5 consecutive sessions: closed at the last close, counted and listed (a called preferred is paid at about its last price; a renamed one continues). Same for placebos.

Clarified 2026-12-22 after the audit, before the freeze: the file prints zero-volume bars for some symbols after their last trade, so a bar with volume 0 counts here as no bar. No 2019 figure changes.

## Tuning variants

Six, all listed now. No published study gives a window for preferreds (see Sources), so variant 1 is the researcher's look, not a literature default.

1. Default: limit at the `T-5` close, working `T-4` and `T-3`; exit at the `T-1` close; first bar 6 to 30 sessions before `T`.
2. Entry two sessions earlier: limit at the `T-7` close, working `T-6` and `T-5`; slot, bar and symbol-change tests read at `T-7`. Needs `k` of 8 or more, so an event with `k` of 6 or 7 is not traded.
3. Exit at the open of `T`: receives the open less `u`.
4. Exit at the close of `T`, the close the fund buys at.
5. Limit 0.1% below the `T-5` close, rounded down to the cent.
6. First bar 6 to 15 sessions before `T`: an event with `k` of 16 or more is dropped, not deferred.

Choice on the eleven month-ends of 2019, fixed now. For each variant run the base account and its 200 placebo accounts. A variant is eligible with at least **20 trades** in the account. The default is chosen unless an eligible challenger beats it on all three: account excess over SPY; mean matched slot excess across all filled signals (see Pass mark); and a placebo share at least as high. Among challengers that do: the highest mean matched slot excess, then the lowest number. Every variant is logged with `Trial.tune`.

Known before the run (researcher's look, `artifacts/quant-factory/cycle-10/lens-c2/look4.py` and `look6.py`, 2019, 77 events on 12 month-ends, returns less 10 bps a side on the preferred only): with a limit at the `T-5` close that fills a cent through, 63 filled, +0.51% an event, +0.18% against SPY over the same sessions (t 0.7 by month-end). Limit 0.1% lower: +0.42% against SPY on 52 fills. Exit at the open of `T`: +0.14%. Bought at the `T-4` open plus 0.5%: -0.04% before any SPY comparison. The look charged nothing for the SPY legs (0.2% here), had no slot limit and no whole shares, and filled at a cent through, not 0.1%. **By the look's own figures the default is at about zero against SPY after the SPY legs.** The variants on this list were seen in that look; the verdict says so.

This card's default reproduces 69 of the look's 77 events. Two of the 77 are at 2019-01-31, before the start; six are the symbol changes dropped above. It adds six the look's symbol list lacked (`AEP.PRB`, `CEQP.PR`, `ETP.PRE`, `JPM.PRC`, `NEE.PRO`, `NGL.PRC`), for 75.

## Checks before tuning

The dev agent does these first and writes them to `OUT/new_preferred_month_end/checks.md`. None reads a return of the rule.

1. **SPY.** From the loader's adjusted file, SPY's close on 2019-12-31 over its close on 2018-12-31 is between +30.5% and +32.0% (known: about +31.2% with dividends). Outside: stop; the benchmark file is wrong.
2. **Counts.** Reproduce Event counts below to within two events and two fills, or explain the difference.
3. **Dividends.** Of the preferreds with bars through all of 2019, at least 350 show exactly four dividend steps (counted: 358 of 398). For 20 seasoned preferreds and windows drawn with `random.Random(20261222)`, the raw-plus-dividend return from the `T-5` close to the `T-1` close is within 0.15% of the adjusted file's. Otherwise stop.
4. **Engine self-checks (asserts).** A filled slot whose preferred and SPY are both flat loses exactly four sides of 10 bps. A slot whose preferred rises 1% with SPY flat gains 1% less that. An unfilled order changes nothing.
5. **Ten fills by eye** against `buy_limit_fill`, drawn with the same seed, with their bar, limit and price paid.

## Tuning gate

The trial is judged only if the chosen variant on 2019 (account opened with $15,000 of SPY at the 2019-01-31 close, month-ends 2019-02-28 to 2019-12-31), after all costs, has account excess over SPY bought and held above zero and is ahead of at least 70% of its 200 placebo accounts. Otherwise it ends in tuning: nothing is frozen, the judging window is not read, and the status doc records "ended in tuning".

## Pass mark

Fixed now, on 2020-01 to 2025-12 (account opened with $15,000 of SPY at the 2019-12-31 close; month-ends 2020-01-31 to 2025-12-31), read once, for the frozen variant, everything net of all costs.

- `excess` = the account's annual return less SPY's bought and held over the same days, in points a year.
- `placebo_share` = the share of the 200 placebo accounts whose excess is below the rule's.
- **Net slot excess** of a filled signal, slots ignored, no share rounding: the preferred's return from the price paid to the exit price, dividends in, less SPY's return from its close on the fill session to the exit moment, less 0.4% (10 bps on each of four sides). A signal filled over two sessions is weighted by shares.
- `extra_ok` = all of:
  - **trades:** at least **68 trades** in the account (a trade = an order with any fill);
  - **against SPY, by trade:** the mean net slot excess across all filled signals is above zero;
  - **against matched placebo slots:** that mean is above the mean of the 200 placebo sets' mean net slot excess (mean matched slot excess above zero);
  - **without the best three:** with the three best trades removed from the rule's filled signals and from each placebo set's, the rule's mean net slot excess is above the median of the 200 sets' means;
  - **harder fills:** with a limit filling only when the low trades 0.5% through it (`through=0.005`), the account's excess over SPY is still above zero;
  - **2022-25 alone:** the mean net slot excess across filled signals with `T` from 2022-01 to 2025-12 is above zero, on at least **29** filled signals. Issuance was heavy in 2020-21 and thin after; the effect must not rest on two years.
- Pass: excess above zero, placebo share of 90% or more, `extra_ok`. Shadow candidate: the same with a placebo share of 70% to 90%. Anything else fails. A fail on a count alone is a fail; no mark is lowered.

**Where 68 and 29 come from**, written before any price after 2019 was read. New NYSE preferred symbols by first-bar year, counted from the bars file by the orchestrator (a count of listings, no price): 57, 88, 25, 13, 26, 17 for 2020 to 2025. On 2019, 81 new symbols gave 75 events (0.926) and 58 of 75 orders filled (0.773). Events at a month-end are taken as Poisson with a mean of a twelfth of the year's events, and orders as the smaller of that number and five (on 2019 this gives 51.4 orders against 51 counted).

| Year | Listings | Events | Orders after five slots | Trades |
|---|---|---|---|---|
| 2020 | 57 | 52.8 | 45.9 | 35.5 |
| 2021 | 88 | 81.5 | 56.0 | 43.3 |
| 2022 | 25 | 23.1 | 22.9 | 17.7 |
| 2023 | 13 | 12.0 | 12.0 | 9.3 |
| 2024 | 26 | 24.1 | 23.8 | 18.4 |
| 2025 | 17 | 15.7 | 15.7 | 12.1 |
| Total | 226 | 209.3 | 176.3 | 136.4 |

Half of 136.4 is 68. For 2022-25, 81 listings give 58 filled signals with slots ignored; half is 29. The listing counts include symbol changes, which the rule drops; if those were a larger share after 2019 than in 2019, both counts fall short through no fault of the effect, and that is still a fail.

Register with `pass_mark="2020-25 net of 10 bps a side on the preferred and on the SPY legs: account (SPY plus up to five slots) excess over SPY > 0; beats 90% of 200 placebo accounts of seasoned NYSE preferreds bought over the same sessions through the same orders = pass, 70% = shadow candidate; needs 68+ trades, mean all-signal net slot excess over SPY > 0 and above its matched placebo slots, above the placebo median with the best three trades removed from both, account excess > 0 with fills only 0.5% through the limit, and mean net slot excess > 0 on 29+ filled signals in 2022-25 alone"`.

## Benchmark and idle cash

- Benchmark: $15,000 of SPY bought at the close before the window and held, dividends in the adjusted prices, fractions of a share, from the loader.
- There is no idle cash. Everything not in a filled slot is in SPY, an unfilled slot included, so the account and the benchmark differ only by the filled slots and their costs.
- Reported beside the account figure:
  - the account's excess in dollars and in points a year, and the money in slots as a share of account-days;
  - **all filled signals**, slots ignored: count, mean, median and share above zero of the net slot excess; a t-statistic with signals grouped by month-end; the mean by year; the mean without the best three; the mean matched slot excess; the same less PFF in place of SPY;
  - **per order offered**: the mean with unfilled orders at zero;
  - **filled against unfilled**: for every signal, the paper return from the `T-5` close to the exit less SPY, no costs, for filled and unfilled signals, and by fill at the open or at the limit. A resting limit fills what is falling; `ipo-quiet-period-runup` lost there;
  - **the fund's footprint**: the event's volume on `T` over its median volume on `T-5` to `T-1`, median and share at three times or more (2019 look: 6 times, 71%). If this is gone, the mechanism is gone;
  - by name kind (plain, fund, notes, convertible, units) from `symbols.csv` names; by median dollar volume through `T-5` above and below $1 million; without the symbols a looser symbol-change test flags (any series letter, last bar 1 to 3 sessions before; 26 of the 75 in 2019, among them the one true miss);
  - attacks, each on the account and on the all-signal mean: open fills paying the open itself (the engine's default, kinder); closing exits at the close less 0.2%; SPY legs in whole shares;
  - the worst drop of the account and of SPY; the largest single trade loss.

## Placebo

200 accounts (seeds 1000 to 1199), in tuning and in judging.

- Pool at a month-end `T`: preferred symbols whose first bar is at least 60 sessions before `T` (or on the file's first day), with a bar on the reference session (`T-5`; `T-7` for variant 2) and a median of raw close times volume over their last 20 bars through it of at least $100,000, so that 5% of a day covers a slot. PFF and SPY are not in it.
- For each month-end, each seed draws without replacement as many pool symbols as the variant has events there. They are traded over the same sessions through the same engine: limit rule, dividend rule, fills, exit, costs and SPY legs. A placebo order may or may not fill, like the rule's.
- The first five drawn at a month-end (all, when five or fewer) are that seed's placebo account. All of them, slots ignored, are that seed's placebo set for the slot marks.
- What it answers: whether buying any liquid seasoned preferred with a resting limit over those sessions earns the same. A resting limit sold at a close earns something in any quiet security, and month-ends may lift all preferreds; the rule must beat both.

## Paired histories

40 for the frozen variant on the judging window (and for the chosen variant in tuning), seeds 0 to 39. Each history draws: which events get the five slots (`random.Random(int(T.replace("-", "")) + 100_000_000 * (seed + 1))`); `u` for every fill at an open from 0.3% to 0.7%; a participation cap for the whole history from 2.5%, 5% or 10%; a trade-through for the whole history from 0.05%, 0.1% or 0.2%; a random 10% of orders never placed. Each rule history is paired with one placebo history on the same seed. Report the median and worst excess over SPY, the share of histories ahead of SPY and the share ahead of their paired placebo. These do not enter the ledger record; the base run and its 200 placebos do.

## Fills and costs

- `limit_fills` defaults: at most 5% of the session's volume; a fill at the limit only when the session traded 0.1% through it (about 2.5 cents on a $25 share; the look used one cent); at the open when the open is already through.
- `COST_PER_SIDE` (10 bps) on every preferred fill and on every SPY leg: 0.4% a filled slot. An unfilled slot costs nothing.
- A fill at an open pays up to 0.5% over it, capped at the limit, so an open just under the limit gives no better price than the limit. Half of the 2019 fills are at the open (29 of 58).
- A sale at a close gets the close: 10 bps stands for the half-spread of a market order sent minutes before it. Alpaca Paper's closing-auction orders have expired unfilled, so a paper account would sell that way.
- Not modelled: the order's place in the queue, whether the low came before the close, a fill in the last minutes (after the SPY sale for that day is sent), halts, an open with no trade.

## Account size

$15,000, long only. A slot is about $3,000: about 118 shares of a $25 preferred, in whole shares. In 2019 5% of the `T-4` volume was under a slot in 1 of 75 events, and every filled order filled in full. Two events closed under $10 and one over $1,000 on `T-5`.

SPY legs are in fractions of a share, and the result says why whole shares are meaningless there: one SPY share was $250 to $690 over the window, 8% to 23% of a slot, so whole-share legs would leave idle cash whose drift is larger than the effect being measured. Alpaca trades SPY in fractions. The whole-share version is reported as an attack.

**What a pass would be worth.** About 23 trades a year of $3,000 each. At a net slot excess of +0.3% that is about $20 a year on $15,000. The trial asks whether the effect exists after honest costs, not whether this account can live on it.

## Event counts on 2019 (no returns)

Counted on a throwaway trial in a temp ledger, data to 2019-12-31, by `artifacts/quant-factory/cycle-10/c10_pref_month_end_counts.py` (output `c10_pref_month_end_counts.txt` beside it). The fill counts read the open, low and volume of the working sessions; nothing else after the reference close.

- Bars to 2019: 593 preferred symbols over 399 sessions; 461 with a first bar on the file's first day; first bars after it: 46 in 2018, 86 in 2019.
- New symbols whose month-end falls from 2019-02-28 to 2019-12-31: 81. Symbol changes dropped: 6. **Default events: 75 on 11 month-ends** (4, 11, 3, 6, 5, 7, 4, 8, 6, 8, 13); seven month-ends have more than five. Two more events fall at 2019-01-31 and are not traded. Three symbols first traded after 2019-12-20; their event is 2020-01-31, in the judged window.
- By name: 62 plain preferreds, 6 closed-end fund preferreds, 4 notes, 3 convertibles. Age `k`: 6 to 27 sessions, 40 of them 15 or under.
- A dividend going ex inside the window: none on `T-4` to `T-2`, one on `T-1`, three on `T`.
- Fills, default, slots ignored: **58 of 75** (55 on `T-4`, 3 on `T-3`; 29 at an open, 29 at the limit; all in full). At a cent through, the look's rule: 62. At 0.5% through, the pass mark's attack: 37, of them 35 at an open.
- With the base draw: 51 orders, **36 trades**.
- Variant 2: 67 events, 52 filled; 48 orders after slots. Variants 3 and 4: the default's entries. Variant 5: 35 of 75 filled. Variant 6: 40 events on 9 month-ends, 33 filled; 34 orders after slots.
- Placebo pool: 454 to 466 seasoned preferreds with a bar on `T-5`; 320 to 341 of them at $100,000 a day. 19 to 77 pool members have a dividend going ex on `T-4` to `T-1`, most in December.
- Dividends in the adjusted file: of 398 preferreds with bars through all of 2019, 358 show four steps, 8 twelve, 21 none (most are issuers that had stopped paying: PG&E, Maiden, Navios and three others; three Public Storage series and two NextEra units were not explained).
- The symbol-change test on the 48 new symbols before 2019-02-28 (not traded): it flags `CLNY.PRG`, `CLNY.PRI`, `CLNY.PRJ`, `SITC.PRJ` and `ETP.PRD`. By their names about 13 of the 48 were carry-overs (Colony, SITE Centers, and the Pebblebrook, Two Harbors and Annaly series that replaced a bought company's), so the test caught 4 of about 13 there and 6 of 7 in 2019, and `ETP.PRD` is probably a wrong flag. The same test with 1 to 3 sessions adds three wrong flags in 2019 and no right one, so it was not used.

## What stands against the idea

This goes into the verdict, pass or fail.

- **The edge is the size of a fill.** In the look the whole gain is the gap between a resting-limit fill and a fill at the open: bought at the `T-4` open plus 0.5%, the result is -0.04%.
- **Against SPY it is about zero before it starts.** +0.18% an event (t 0.7) over the same sessions, before about 0.2% for switching out of SPY and back.
- **One tuning year**, eleven month-ends, 36 trades, and the variants were seen in the look. 2019 was also the year the fund moved to this index in ten monthly steps, so its month-end buying in 2019 may overstate later years, and a year of falling yields, when new issues were well bid.
- **Few events since 2022**: 13 to 26 new symbols a year against 57 to 88 in 2020-21.
- **No published study** measures the effect in exchange-listed preferreds. Where index effects are measured they have shrunk as the changes became predictable (see Sources).
- **It is visible to anyone who reads the index rules.** A run-up that was at `T-5` to `T-1` in 2019 may have moved earlier, as it sat earlier under the old schedule, and then `T-5` buys the top.
- **Paper fills of resting limit orders are kinder than real ones**, and a daily bar cannot show the queue.
- **Size.** See "What a pass would be worth".

## What the data cannot show

- **Whether an issue entered the index.** The fund's own index rule book could not be opened; the sister index's was (Sources). Size, volume and type rules are not applied, so closed-end fund preferreds, equity units, small issues and issues listed after the cut-off are bought although the fund never bought them or bought them a month earlier. The index provider's and the fund's holdings history are not free.
- **Symbol changes after a merger.** The test catches an issuer's change of symbol that keeps the series letter. A preferred of a bought company that reappears under the buyer's symbol with another letter stays in as an event and dilutes the result. Bars cannot tell it from a new issue: both trade near $25.
- **Issues missed.** The symbol list is every preferred-suffix symbol of NYSE (786) and NYSE American (38) in dated snapshots; snapshots after 2019 are dated 2020-02-15, 2022-01-07, 2022-04-27, 2022-12-30, 2024-04-29, 2024-06-16 and 2025-10-07, so an issue that listed and vanished between two of them is missed. 821 of 824 symbols returned bars (436 of the 441 since removed). Nasdaq-listed preferreds are left out (38 new ones in 2019).
- **The listing day** is the first bar in a consolidated feed; a first bar on the file's first day hides the true one.
- **Dividend dates** are inferred from the adjusted file. A dividend it lacks reads as a loss on the ex-date, for events and placebos alike; placebos have more ex-dates in the window than new issues do (19 to 77 of about 460 a month-end against 1 of 75), so a gap there would favour the rule. Check 3 bounds it.
- **New, or about to be indexed?** Seasoned preferreds are the placebo. A drift that every new preferred has in its first weeks, index or no index, would pass as the effect. The look's control found none in 2019 (-0.05% against PFF over 806 five-session windows away from index dates); this trial does not test it again.
- **Fills**, as under Fills and costs. The placebo is less liquid than new issues ($100,000 a day against a median of $3.1 million), so its limit orders meet wider spreads.
- **Scale** beyond $15,000, and anything after 2025.
- **Cleanliness.** No trial has read these preferred bars; the file was fetched on 2026-12-22. SPY's 2020-25 has been read by every recent-protocol trial. The ledger holds 29 trials; this is the thirtieth, so about three lucky passes are expected among them.

## Related earlier trials and how this differs

- No preferred-share trial and no index-addition trial has run.
- `index-deletion-rebound` (2026-12-07, failed): stocks removed from the S&P 600, bought after the removal; the effect was gone after 2019. A stock index, the deletion side, and a rebound after the date. This card buys before the date and sells before the fund buys.
- `month-end-long-treasury` (2026-12-17, failed on real-fund closes) and `overlay-month-end-flows` (2026-12-14, passed): month-end flows in Treasuries and in the stock-bond mix. Other instruments and another buyer. Their lesson is carried over: the Treasury effect existed before costs and was the size of the cost, which is this card's main risk.
- `ipo-quiet-period-runup` (2026-12-17, failed: filled orders were the stocks that fell) and `ipo-lockup-expiry-short` (2026-12-20, met its return marks, failed a trade count set by guess): calendar dates in new common-stock listings. Carried over: the filled-against-unfilled table, and a trade-count mark computed from counted events and not guessed.
- `insider-cluster-thin` and `first-13g-infrequent-filer` (2026-12-17): the same fill engine with resting limits, whole shares, placebos and paired histories. Reuse their engine shapes (`trials/insider_cluster_thin/run.py`, `trials/first_13g_infrequent_filer/run.py`); the bars, the dividend rule and the SPY legs are this card's own.
- `etf-cheap-against-peers` (2026-12-15, dead) held preferred funds among its ten fund groups. Funds, not single issues.
- A fail here closes the mechanism. It is not to be registered again with another window, limit, listing age or exchange.

## Sources

- ICE Data Indices, rules of the ICE Exchange-Listed Fixed & Adjustable Rate Non-Financial Preferred Securities Index (PFAN), dated 2021-12-26, read in full (two pages): rebalanced on the last calendar day of the month on information up to and including the third business day before the last business day, with no changes between rebalancings; primary listing on NYSE or Nasdaq; at least 250,000 shares of average monthly volume over six months, a new issue's part-month scaled up; $250 million outstanding for that index; closed-end fund securities and purchase units excluded. It is the sister index, not the fund's: the fund's own rule book (PHGY) returned an error to the researcher, so its size floor is not confirmed. https://www.ice.com/publicdocs/data/PFAN.pdf
- The fund's change of index: news items "Largest Preferred ETF 'PFF' is Getting a New Index" (titles seen, pages not opened), and a search summary of the transition index's description: at the 2019-01-31 rebalancing it held 90% of the old-style index and 10% of the new one, moving in monthly steps. https://www.etftrends.com/fixed-income-channel/largest-preferred-etf-pff-getting-a-new-index/
- Greenwood and Sammon, "The Disappearing Index Effect", Journal of Finance 80(2), 2025: the abnormal return of a stock added to the S&P 500 fell from about 7.4% in the 1990s to under 1% in 2010-20; more predictable changes and more liquidity around the dates are among the reasons. Search summary of the abstract; paper not opened. https://www.nber.org/system/files/working_papers/w30748/w30748.pdf
- Garg and Wang, "The Reconstitution Cost of US Corporate Bonds Indexing", Dimensional research paper, August 2026, as summarised in Dimensional's "The Hidden Costs of Index Reconstitution: Bond Edition": in a bond index rebalanced at month-end, bonds deleted on a downgrade lose 2.17% against matched bonds in the 20 sessions before the date and regain 0.48% in the 20 after (2017-24); new issues and upgrades show the mirror pattern, with no figure given; the cost to the index is 3 to 8 bps a year. Article read through a summariser; paper not opened. https://www.dimensional.com/ca-en/insights/the-hidden-costs-of-index-reconstitution-bond-edition
- A conference paper on bonds crossing an index cut-off (authors not confirmed; search summary only): buying before the crossing month and selling after earns excess returns that reverse over about three months. A Barclays count quoted in the trade press: trading in investment-grade corporate bonds is about 82% higher on the last day of a month.
- Petajisto, "The index premium and its hidden cost for index funds", Journal of Empirical Finance 18(2), 2011: from memory, not opened today: additions gained about 8.8% (S&P 500) and 4.7% (Russell 2000) around the change in 1990-2005.
- Searches for a study of preferred-share index additions or of PFF's rebalance found none: the researcher's three rounds and two of mine. Only forecast blog posts exist.
- The researcher's file and looks: `artifacts/quant-factory/cycle-10/lens-c2-fund-leads.md` (section 2), `lens-c2/look4.py`, `look5.py`, `look6.py`, `events_2019_clean.csv`. This card's counts: `cycle-10/c10_pref_month_end_counts.py`.

What the sources imply for this card. A fund that must buy on a known date at a known close moves the price before it; that is measured in stocks and in month-end bond indices. Where the change is predictable the effect has shrunk to under 1% in stocks, and in bonds the figure with a number is the deletion side. Nobody has measured exchange-listed preferreds, so the window (`T-5` to `T-1`), the limit and the listing ages come from one year of one look, and the 0.7% it found is the size of the costs. The honest prior is a fail or an end in tuning.
