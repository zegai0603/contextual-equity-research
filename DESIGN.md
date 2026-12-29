# Contextual web console design

The console is black and white, after zhekhai.com: a black page, white type, one grey, thin
Sora for headings and figures, JetBrains Mono for everything else, and hairline rules instead
of cards. Colour is kept for meaning only: green for gains, red for losses, amber for warnings.
Tokens live in `apps/web/app/globals.css`; this file records why they are what they are.

## Pages

| Page | Question it answers |
| --- | --- |
| Overview `/` | What is each account worth against SPY, is it trading, and which path is closest to its gate? |
| Positions `/positions` | What each account is worth against SPY, what is held and where it exits, what comes next, and what each closed trade made; a switch narrows every section to one account |
| Strategies `/strategies` | Every entry path and layer side by side against its profit gate and kill rule, then both accounts on the same rows |
| System `/system` | Did the trading jobs run, what needs attention, and how to stop trading |

Every section loads and fails on its own. A failed read says what failed and shows nothing
older in its place. Stopping and resuming are the account page's Stop switch, or `make paper-stop` and
`make paper-resume` on the Mac and `make server-stop` on the strategy server, shown as text on
System. The console words itself for the machine it runs on: the strategy server (no research
cycle in `/health`) shows no research-only rows, and unread health is shown as unknown.

## Layout

- A header row holds the wordmark, the four pages as small uppercase tabs (`+` on each, `−` on
  the current one) and, on the right, Paper and the server's monthly cost. Content is centred,
  at most 1240px wide.
- Each page opens with its title in large thin Sora, one grey line of answer, then its key
  figures in a row split by hairlines (`.statusLine`): an uppercase label, then the value.
  Figures that are the answer (`.is-figures`) print in Sora at 34px. The account page's row is
  four figures, all the account's own: its value, its profit (the note gives the return and
  the close it counts from), its last day, and its gap to SPY in points with SPY's return as
  the note. Each label is one line, so the figures share a baseline. They sit four across, and
  two by two under 820px.
- Sections (`LedgerSection`) sit under a hairline with a 28px Sora heading and a grey note.
  They span both grid columns unless marked `half`, which pairs two short sections.
- Tables: uppercase 10.5px column labels over a mid-grey rule, hairline rows, figures
  right-aligned in tabular numerals. Switches (account, view, day range, period) are
  uppercase text tabs; the current one is white and underlined. Buttons are square, white on
  black. The `$ / %` switch and the calendar's month arrows are small boxed pairs in a
  mid-grey rule; an arrow with no month to go to is dimmed. A column label that sorts its
  table is a button: the sorted one is white with an arrow, and a second click reverses it. A
  totals line closes the table under a mid-grey rule.
- The account page carries all of its views in one response. Performance, By half (the
  strategy account only), Holdings and every
  view option switch on the page and rewrite the address (`view`, `range`, `from`, `to`,
  `period`, `unit`), so a reload or a shared link opens the same thing. A view is drawn
  when first shown, and a row's chart when the row is opened. The From and To dates sit
  behind Custom, the last option of the range switch: they show when it is chosen or a date
  is in the address, Custom with no date is every day, and a quick range clears them.
- By half sets Drift stocks beside Overlay funds on the same columns: dollars in, value or
  proceeds, profit over its percent, the same dollars in SPY and the gap to it. A half's
  percent is of what it started with (its share of the account before the first fill) and a
  position's is of its dollars in; one sentence under the table says so. A half opens to its
  positions, one row for each stretch in a symbol from flat to flat, and a position opens to
  its fills in a sentence. Below, each half's profit at every close shares one dollar axis,
  Drift solid in ink and the overlay dashed in grey, each named in the reading above the
  chart. There is no totals row: the header's Profit owns the account's figure. A phone keeps
  the name over its dates, the profit and the gap to SPY, with the rest in the opened row. In
  Holdings a fund's row carries its cost and open P&L like a stock's, its opened row adds what
  its sales and dividends made, and a fund the overlay left is a row in Trades.
- Text that never changes (the overlay's rule, how the research queue is ranked, how the SPY
  figure is worked out) folds behind a closed disclosure under the table it explains.
- On the account Performance view, four facts for the days shown lead (days up, best day, worst
  day, largest fall), four across and two by two under 820px, as an opened holding's facts
  are; a single day has none. Under
  them the charts and the P&L calendar sit on the left and the picked day on the right (under
  them below 1100px); the table of every day runs full width beneath, by day, week or month,
  in seven columns: date, day P&L, day %, SPY %, vs SPY, account value, total P&L. The calendar shows one month of weekdays with each week's
  total in a last column; a week that crosses a month end counts that month's days only, so
  the weeks add up to the month. It opens on the picked day's month, and its arrows step
  through the months of the days shown without changing the picked day. One `$ / %` switch sets the
  measure for the charts and the calendar. A weekday with no session reads "Market closed" in
  the table and "Closed" on the calendar. Picking a row or a cell picks that day everywhere.
- The activity feed folds skips with the same reason at the same moment into one row.
- Under 820px (a phone) the grid is one column and navigation moves to a fixed bottom bar. The
  header is one line (the wordmark, then Paper and the cost) over a 32px title, so a page's
  figures start near the top of the screen. Every control and text link is at least
  44px high at the text size it has, and a text switch at least 44px wide; the range switch
  spreads across the screen with the dates, when shown, on the row beneath. The stop switch is
  one row: its state and sentence, then the button.
- On a phone the status items of Overview and System read as rows, the label left and the
  value right, so an account's value is on the first screen; the account page's four figures
  stay two by two. Overview's "Accounts" heading repeats the page title, so there it is kept
  for screen readers only. A fact whose value is a figure gives its label the row and ends at
  the right edge (an account's facts, running costs, records); a fact that is a sentence
  keeps a 108px label column.
- The account page's tables fit a phone and do not scroll sideways. The day table keeps the
  date, P&L, return and the gap to the benchmark (a week reads "16 to 20 Nov"); the picked day
  prints the benchmark's day and the chart draws the total. Holdings keep the ticker with its
  exit price as a quiet note beneath ("stop $18.33"; "no stop" for the overlay's fund), the
  day's change and open P&L, each dollars over percent in a row near 56px, and total as the
  count, the day and open P&L. Trades keep the ticker, P&L and why it closed. An opened row
  carries the columns hidden there, the full exit sentence first. What is coming up wraps in
  its columns.
- The other pages' tables fit a phone too. A job on System keeps its name and its result on
  one line; a quiet line under them says when it last started, how long it took and its
  schedule, and an error wraps under that. The accounts table on Strategies wraps in its
  cells beside a narrow column of row names, and the regime's runs keep the regime, the dates
  and the layer. Only a table that sets two or more columns side by side (the strategies
  compared, two accounts, the order log) scrolls, inside its own focusable container with the
  first column pinned.
- The holdings table says when its marks are from once, beside the heading: the newest last
  trade, or the newest close when no mark is live. A row's own time is in its opened row, and
  under its mark only when that mark is from an earlier session than the newest. Under 820px
  the note also gives the cost, which the totals line has no column for there.
- Section notes and lead sentences are for screen readers unless they say what the figures do
  not: a failed read, an empty lead, or the time zone of a list (`showNote`, `notice`).
- Clock times end in "SGT"; schedules name New York. A base session reads "the 10 Nov 2026 close".
- No icons, logos, ticker badges, rounded corners, shadows or gradients.

## Type

| Role | Face | Fallback |
| --- | --- | --- |
| Page titles, section headings, key figures | Sora 200, tracked tight | Helvetica Neue, Arial |
| Everything else: text, tables, labels | JetBrains Mono 300, 13.5px, tabular figures | ui-monospace, Menlo |

The faces load from Google Fonts with a `<link>` in `app/layout.tsx`; Turbopack drops remote
CSS `@import`s.

## Colour

The page is dark only. Every coloured value also carries a sign or a word, so colour is never
the only cue. Ratios are WCAG contrast against `--paper` (black).

| Token | Value | Ratio | Use |
| --- | --- | ---: | --- |
| `--paper`, `--panel` | `#000000` | | Background |
| `--ink` | `#ffffff` | 21.0 | Text, the account's chart line |
| `--ink-2` | `#d4d4d4` | 14.2 | Secondary text |
| `--ink-3` | `#8c8c8c` | 6.2 | Labels, notes, the benchmark line |
| `--rule` | `#262626` | 1.4 | Hairlines (decorative) |
| `--rule-strong` | `#4d4d4d` | 2.5 | Rules under table heads (decorative) |
| `--track` | `#141414` | | Picked row and day, code background |
| `--gain` | `#4fd394` | 11.1 | Positive amounts, gain fills and tints, trading |
| `--loss` | `#ff6b6b` | 7.6 | Negative amounts, loss fills and tints |
| `--alert` | `#f5b942` | 11.9 | Stopped, failed, flagged, locked |

## Numbers and copy

- A figure is printed once, in the block that owns it. On the account page the header owns the
  account's whole history, the chart's key the result for the days shown, the four facts what
  neither prints, the drawdown strip its shape (its worst figure is the Largest fall fact), the
  picked day one day's returns and movers, and a table's totals line its sums. The server's
  cost is the top bar's on every page.
- Money is signed (`+$497.25`, `−$41.50` with a true minus), rounded half-up from exact decimal
  strings, never through a float. Prices show cents from $1 and four decimals below it.
- A gap between two returns is in points (`−1.29 pts`), toned as a gain or a loss. Beside a 34px
  figure the unit is set small, and drops under the figure when a phone's tile is too narrow.
- Price lines show where a position stands: a 6px track scaled to its entry, mark and resting
  exit, the move since entry filled `--gain` or `--loss`, a short tick at entry, a dot at the
  mark and a tall tick at the exit, with the exit price and its distance printed beside it.
- Performance charts plot an account's return in `--ink` against the benchmark in `--ink-3`
  on one percentage axis with zero ruled, both 2px; the reading above the plot names and
  prints both values at the picked session, and in forced colours the benchmark is dashed.
  Sparklines use the same two lines and zero rule at 56px high, with no axis or reading: every
  value they draw is printed in the account's facts beside them, and the full chart is one
  disclosure away.
- Calendar cells are tinted `--gain` or `--loss` at 8% to 40%, deeper for a larger move against
  the largest in the days shown. The figure stays in `--ink` and keeps its sign, and the picked
  day takes an `--ink` outline, so the tint is never the only cue. A cell prints the chosen
  measure with the other in grey beneath it (the figure alone under 820px, where six columns
  fit a 375px screen in whole dollars). A week's total is toned text with no tint.
- Accounts are the unit of the console. Overview and Positions both open on one column per
  account (value, day change, return since it started against SPY, then holdings), and the
  Positions switch (`?account=research|strategy`) filters every section, not just one table.
- Two accounts are always reported on the same rows from the same sources (equity and its
  largest drop from the recorded account value, holdings and closed trades from positions,
  runs from health). A measure only one account has, such as the research scorecard or the
  regime ribbon, sits beneath the shared rows, never as a second column with other rows. The
  regime block is left out where no SPY closes are stored (the strategy server reads its bars
  from Alpaca), and says why in a sentence when too few are stored for a ribbon.
- Trades are round trips, not orders: one row per position bought and sold back to flat, with
  entry, exit, P&L and why it closed. Raw broker orders stay in a collapsed order log.
- Meters show progress toward a limit: a 6px track, the value always printed beside it, and a
  mark line at the gate. Drawdown meters add a shorter `--alert` mark at the kill limit. Over
  the gate the fill turns `--alert`.
- Plain verbs and the system's own terms: gate, kill rule, path, layer, regime. No em dashes, no
  marketing words. Empty states say why something is empty and what fills it.
