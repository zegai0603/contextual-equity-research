# Contextual

> **This is a public copy of my private repo, taken on 29 December 2026.** I left out the old commit history, my working log and the server runbook. I still work in the private one, so this copy may be a bit behind.

A research system for US stocks that I built to answer one question: what is the market already expecting from this company?

It reads company filings from the SEC and works backwards from the share price to the cash-flow growth that price needs (a reverse DCF). If the price needs far less than looks reasonable, the company gets a closer look.

![Of 1,409 eligible companies, 521 got a valuation and only 8 scored 50 or more](docs/images/screen-funnel.svg)

Most companies never get through, and that is on purpose. If an input is missing, the company is skipped instead of guessed.

## How it works

1. **Collect:** save every SEC filing exactly as received, so any past day can be rebuilt.
2. **Clean:** turn the filings into cash flow, debt and share counts. A number only counts from the day it was filed.
3. **Value:** solve for the growth rate that explains today's price.
4. **Check:** block anything with stale, missing or conflicting data.
5. **Paper trade:** send small orders to a paper account, with stop orders, reconciliation and a kill switch.

## Testing ideas without fooling myself

Before a strategy sees its test data, I write down the rule and what counts as a pass. After that nothing can change. 28 strategies have been judged this way and 18 failed. The write-ups are in [`trials/`](trials/), including the failures.

The reverse DCF screen itself has not been shown to beat the market. That was a bit painful to find out, but it is much cheaper to learn it on paper.

## Where to look

| Folder | What is inside |
| --- | --- |
| `src/quant_research/processing` | Filings to numbers, and the valuation maths |
| `src/quant_research/orchestration` | The Dagster schedules |
| `src/quant_research/backtesting` | Backtests and the staged pass-or-fail gate |
| `src/quant_research/adapters` | SEC and broker connections (paper trading only) |
| `apps/web` | The Next.js console |
| `trials` | One folder per strategy: the rule, the pass mark and the code |

Built with Python, Dagster, FastAPI, PostgreSQL, MinIO and Next.js. Design notes are in [architecture](docs/architecture.md), and instructions to run it are in [setup](docs/setup.md).

## Notes

Market data and some large annual-report files are also not included, together with the tests that need those files. I built this with AI coding agents.

Paper trading only. Nothing here is investment advice.
