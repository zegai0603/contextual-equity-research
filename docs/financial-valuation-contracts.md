# Financial and valuation contracts

Contextual treats valuation as deterministic software, not as narrative arithmetic. A number can
enter a valuation only through a `FinancialMetric`; a valuation can be published only through a
versioned `ValuationScenario` (or `TargetPriceContract` for a base/downside target). Pydantic rejects
semantically incompatible inputs before a `ValuationRun` is created.

The contract implementation is in `quant_research.domain.financials`; calculations are in
`quant_research.processing.valuation`; research publication enforcement is in
`quant_research.services.research_workflow`.

## Metric taxonomy

Every financial metric carries:

- stable metric ID, metric name, decimal value, unit, and currency;
- fiscal period, period type, and as-of date;
- reported, derived, or assumed status;
- source URL/document/location when available;
- GAAP, non-GAAP, or not-applicable status;
- enterprise-level, equity-level, or not-applicable capital claim;
- levered, unlevered, or not-applicable status;
- cash, non-cash, mixed, or not-applicable status;
- SBC treatment;
- explicit treatment of interest, taxes, capex, working capital, restructuring, litigation, and
  TRA payments;
- transition/normalized/terminal classification, confidence, validation flags, and provenance;
- a share-count definition for every share metric; and
- an assumption label for every assumed metric.

Derived metrics must name their source metric IDs. A cash-flow bridge must also embed the typed
source metrics behind every adjustment; an orphan string ID is rejected. Companyfacts observations
retain their original XBRL concept, accession, period, and component payload while adding this
semantic contract.

## Cash-flow definitions and bridges

Cash-flow names are not interchangeable. Use a sign-explicit `CashFlowBridge` for every conversion.
The output must equal the starting metric plus every adjustment, and its provenance must contain
the starting metric and all adjustment sources.

| Definition | Normal capital claim | Leverage | Important bridge requirement |
| --- | --- | --- | --- |
| EBITDA | Enterprise | Unlevered precursor | Taxes, capex, working capital, and other cash costs must be explicit before DCF use |
| Adjusted operating income | Enterprise | Unlevered precursor | Bridge taxes, D&A/capex, working capital, and cash exceptions |
| Operating cash flow | Equity | Levered | State interest/tax incidence and deduct complete economic capex |
| Management-defined UFCF | As disclosed | As disclosed | Reconcile management adjustments; do not infer EV/equity ownership from the label |
| Actual levered free cash flow | Equity | Levered | Interest and senior claims remain deducted |
| Normalized after-SBC unlevered cash | Enterprise | Unlevered | Add back after-tax interest and deduct SBC economically; do not also dilute |
| Shareholder-adjusted owner earnings | Equity | Levered | Deduct SBC and use a fixed share count |
| Cash potentially available for debt repayment | Equity | Levered | Deduct actual interest, exceptional cash costs, TRA, and other senior cash claims; do not deduct non-cash SBC |

Positive and negative signs belong to adjustments, not prose. Every adjustment stores a factor for
each embedded source metric, and the adjustment amount must reproduce from `source value × factor`.
Derived adjustment sources must embed their own dependencies. One-time adjustments carry a
`recurring` flag. A bridge that does not tie or reproduce raises an error.

The fixed-stress event model also supports a narrowly authenticated gross treasury-income
forecast (`gross_interest_and_residual_forecast`). The issuer's complete, comparable primary
statements must separately reconcile gross investment interest, financing expense, miscellaneous
income, and their subtotal; annual and current interest-bearing investment balances must be
source-disclosed. Its single deduction is the greater of matched-period LTM gross interest and
the three-year annual peak, plus positive matched-period miscellaneous income. Negative residuals
provide no credit. Paid financing costs and taxes remain deducted. This is an explicit accrual-based
forecast assumption, not measured cash receipts or an absolute upper bound; the endogenous-growth
reverse model still rejects assumed treasury normalization. Publication and each new approval must
reproduce the original source receipt and exactly one deduction. Resolving this calculation alone
does not establish a qualifying event, an acceptable price, or authority to open a paper position.

## Valuation type rules

These are hard failures:

- EV with anything other than unlevered enterprise cash flow;
- equity value with cash flow that is not after interest and senior claims;
- EBITDA in a DCF without explicit taxes, capex, and working-capital treatment;
- SBC deducted economically while projected dilution is also used;
- SBC-deducted value described as literal debt-repayment cash;
- non-recurring restructuring, litigation, or TRA cash in terminal cash flow;
- terminal growth greater than or equal to the discount rate;
- net debt placed in a gross-debt field or cash subtracted twice;
- a weighted-average income-statement share count used for spot market capitalization;
- a target price without a selected future share count and definition;
- transition-period cash grown perpetually without an explicit override;
- material unresolved flags; and
- changed scenario inputs without an incremented scenario version.

The invariant calculations are:

```text
market cap          = reference price × selected current shares
enterprise value    = market cap + gross debt + other senior claims − cash
target equity value = target EV − gross debt − other senior claims + cash
per-share value     = target equity value ÷ selected future shares
```

An authenticated primary `us-gaap:Cash` row labelled `Cash` retains that cash-only label and excludes
restricted or composite cash. A newer cash presentation that cannot be reconciled holds the cash
input; it cannot silently reuse an obsolete cash-equivalent balance.

Financial-contract failures remain unwaivable at research approval. Other evidence-stage gaps may
still follow the existing explicit, recorded override policy.

The deterministic paper-policy adapter derives scenario versions from immutable valuation lineage.
An exact input retry reuses the latest version and snapshot. A change to any typed contract input,
including provenance-bearing timestamps, advances the prior version by one before the append-only
valuation/snapshot write. The research workflow's general same-version mutation rejection remains
unchanged, and a new snapshot makes an older risk proposal ineligible for approval until risk is
recomputed.

## SBC methods

Select exactly one method per scenario.

### Cash and dilution

- SBC is not subtracted from cash available for debt repayment.
- The cash-flow metric uses `sbc_treatment=dilution`.
- The scenario supplies projected diluted or fully diluted future shares.
- Per-share value uses those projected shares.

### Owner earnings

- SBC is deducted as an economic cost.
- Current and future shares are identical and explicitly defined as fixed current shares.
- The result is labelled **shareholder-adjusted value creation**, not debt-repayment cash.

## TRA economics

Use `TRAEconomics`, not a debt plug. It separately stores gross tax benefits, holder/issuer
percentages, current scheduled payments, actual cash payments, the non-current accounting
liability, timing differences, change-of-control acceleration risk, whether management cash flow
already captures the tax saving, and the cash-flow-statement location.

Unknown terms remain `null` and become validation/evidence gaps. An assumed payment must be a
`FinancialMetric(status=assumed)` with an explicit assumption label. A reported payment does not by
itself establish the payment schedule, liability, or statement incidence.
When actual material TRA cash is present, publication requires statement location, timing,
change-of-control acceleration treatment, and an explicit answer on whether management cash flow
already captures the tax saving.

## Transition and terminal periods

Metrics distinguish reported/guided, transition, normalized, and terminal cash. Restructuring,
litigation, transaction, and TRA treatments state whether they recur. Expected savings must be
source-linked and must state whether guidance already includes them. DCFs reject transition cash as
the perpetual base unless `allow_transition_terminal_override=true`; that override should remain a
visible warning and must never change a one-time cost's recurring flag.

Reverse DCF uses `cash_flow_periods.terminal_cash` as the terminal cash base. Validation inspects
that object—not merely the selected current cash metric—so a non-recurring payment cannot be hidden
in a separate terminal field.

## Scenario and version discipline

Every `ValuationScenario` includes scenario ID/version, as-of date, typed reference price, horizon,
method, target claim, selected cash flow, share schedule, gross-debt/cash bridge, SBC method,
discount/forecast/terminal convention, TRA economics when applicable, and a source/assumption
snapshot.

When a later version is stored, Contextual recursively compares the complete target-price contract
and writes an `assumption_difference_report` into the `ValuationRun` and research packet. It lists
the exact fields that changed, including method, cash definition, values, capital structure, share
schedule, assumptions, and sensitivities. Same-version mutations and unlinked scenario-ID changes
are rejected.

## Reverse DCF

`run_reverse_dcf` records the starting cash metric ID, EV/equity target, discount rate, first-year
cash convention, explicit forecast period, terminal convention, and solved growth. It then runs the
solution forward and requires the reproduced observed value to be within tolerance. Out-of-range
solutions fail instead of returning a boundary-clamped growth rate.

Sensitivity output varies discount rates, terminal growth, and every supplied compatible cash-flow
definition. The interpretation is always `model_implied_not_market_guaranteed`.

## Narrative contract

Valuation narrative supplied for publication is linted against structured outputs. The linter
rejects unsupported currency values/multiples/percentages, gross/net-debt label mismatches, after-SBC amounts called
debt-repayment cash, growth without a period/comparison, hidden rerating, constant-EV cases called
constant-multiple cases, market-guarantee language, and target prices without method/horizon/
assumptions. Target-price amounts are checked in `$`, `USD`, and adjacent plain-number forms.
Reverse-DCF prose must name the exact structured starting cash definition. Rounded multiples must
show the calculated value and say that rounding occurred.

LLM extraction is source-only. The prompt explicitly prohibits normalization, valuation, metric
synonyms, and narrative rounding. Deterministic code owns calculations and publication language.

## Validation severity and failed checks

- **Schema/type error:** the metric or scenario is internally impossible. Correct the typed input;
  it cannot be published or waived.
- **Financial hard gate:** current price, capital bridge, typed valuation, or valid downside is
  missing or stale. Complete/reconcile/refresh it; approval is prohibited.
- **Core evidence blocker:** the mechanism or common-equity ownership remains unresolved. Add the
  cited evidence or use the existing explicitly recorded research-stage override only where policy
  allows.
- **Validation flag/warning:** the metric is usable for screening but has limited scope, confidence,
  or source coverage. Resolve it before relying on the affected claim at a later stage.

Do not delete a failed check or replace it with a narrative caveat. Correct the source metric,
bridge, scenario, or evidence record and create a new version.

Material financial evidence gaps—current LTM/interest/capex normalization, TRA incidence, projected
dilution, and pro-forma mandatory common-equity claims—can remain visible during discovery but are
unwaivable for an execution recommendation.

## Adding a company safely

1. Capture dated SEC/issuer sources and point-in-time market data.
2. Normalize Companyfacts and inspect metric period, currency, XBRL concept, share-count quality,
   capex coverage, and cash-flow-quality flags.
3. Reconcile gross debt, cash, other senior claims, point-in-time current shares, and price. Keep
   weighted-average diluted shares separate and do not proceed when the point-in-time count is
   missing or materially conflicts with the filing context.
4. Build named cash-flow bridges. Mark every adjustment's sign, source, and recurrence.
5. Complete TRA terms and payment incidence when applicable.
6. Choose cash-and-dilution or owner earnings; create the corresponding share schedule.
7. Separate transition cash from normalized and terminal cash.
8. Create a new scenario ID/version with a frozen source/assumption snapshot.
9. Run the valuation/reverse DCF and narrative lint. Inspect the reproduction error, sensitivities,
   and assumption-difference report.
10. Publish only when no financial hard gate remains. A new value or method requires a new version.


## Source-backed foreign parent earnings

A source-backed IFRS parent forecast can retain native EUR income while an explicit
`equity_currency_translation` converts equity to the USD listing exactly once. The current
ordinary denominator uses issued shares less treasury shares; authenticated annual ADS rights
then determine the listed denominator. Historical capital balances translated with the same
ECB original are display/risk inputs, not an extra cash addition or debt/NCI/pension deduction
from already-parent earnings.

The source contract reproduces the annual SEC original, current SEC release anchor, linked
issuer-distributed release, visible PDF report and ECB XML. Original receipt clocks remain
unchanged. SEC originals share a 20-second I/O budget and external originals share another
20 seconds; bounded PDF parsing is additional CPU work. Rates older than five UTC calendar
days cannot support a new approval or entry. Historical approved authority retains its frozen
rate and source proof.

Nokia's supported forecast is explicitly assumed, retains adverse discontinued costs, and
removes sourced positive nonoperating/disposal contributions without a tax credit. Its declared
financing-cost forecast and exchange-rate sensitivities are not guaranteed bounds. Publication
may preserve a conditional research valuation while mandatory funding is unresolved; that
research cannot become trade approval. Undisclosed NXP lease rent/acquisition price and later
closing/payment incidence remain named financial evidence requirements.
