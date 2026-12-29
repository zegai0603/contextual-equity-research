# Architecture and invariants

## Evidence path

Raw bytes are written before transformation. A document records provider ID, canonical URL, publication, first-seen, retrieval and effective timestamps, content hashes, session classification, source entitlement and retention policy. Normalized text preserves headings, tables and PDF page offsets. Claims contain exact start/end offsets and fail validation if the stored span differs from the normalized source.

Exact hashes are idempotency keys. Same-security, same-archetype, adjacent-date reports form one market event; SimHash identifies syndicated copies, which never count as independent corroboration. Each distinct, non-syndicated source adds its claims and one corroboration. A conflicting same-period numeric claim marks the event's contradiction status critical. A new market event invalidates the security's open trade intents as new material evidence, and a contradiction invalidates them again.

Within one UTC day and session, an unchanged SEC filing inventory renews a thin, immutable
coverage observation instead of creating another financial snapshot. Reuse requires the same issuer, normalizer version,
financial values, source hashes, corporate-action basis and filing inventory. The SEC checked
cutoff and its manifest hash may differ. A later same-day corporate-action check may also reuse
the original authority when its canonical source, complete inventory and independently valid
share basis are identical; the original action clocks remain unchanged. New approvals freeze the exact coverage receipt, while
entry independently requires coverage no older than two hours. An equivalent renewal restores
current freshness without rewriting the approval or changing valuation inputs. Discovery screens
instead accept coverage cut off at or after the close of the session before the latest completed
one, provided the hourly SEC feed is proven read from that cutoff to within two hours of the
screen and retains no newer primary filing for the issuer (`services/filing_coverage.py`); each
screen records the bound it applied. Approval and entry still require coverage no older than two
hours, which the hourly renewal of admitted and held issuers restores. Renewal only ever renews an
issuer's latest snapshot, so entry also accepts current coverage from a newer snapshot whose
decision inputs equal the approval's (a share-action or inventory renewal successor); a new
primary filing or any changed decision input still blocks. Missing or changed source evidence
still blocks the affected case.

Share-action coverage advances without new SEC facts. Each fundamental refresh pass reads one
complete, observed, market-wide corporate-action ledger. When an issuer's latest snapshot's
coverage no longer reconciles at the current close, the pass appends a copy of that snapshot that
carries the ledger, marked `share_actions_renewal` (base and previous snapshot IDs, ledger
reference). It writes the copy only if the new share basis is ok with the same shares and factor
and no decision metric changes. A split, a new or aged-out action, or any other difference waits
for the issuer's full SEC refresh. A renewal is never an SEC refresh: the refresh queue, held
position refresh and persist reuse ignore it, inventory renewal reads its SEC-written base
instead, and the next real refresh appends an unmarked row. It carries the base's latest
filing-coverage cutoff, so the copy never makes the issuer's coverage older. A renewal is written at most once
per close, after the new price has already changed every research and scan input, so it never
invalidates an approval whose inputs did not change.

An unchanged inventory on a later UTC day, or after the close moved the share basis, appends one
`sec_inventory_renewal` row instead (`services/filing_inventory_renewal.py`). It is an SEC
refresh: companyfacts bytes and the filing inventory were reacquired and proven identical. It
carries the SEC-written base's facts with the renewed manifest and the pass's action ledger, and
records the last full normalization (`base_as_of`). Normalized output moves with the cutoff only
where a source date is compared with it, so the row is written only while no XBRL fact date, no
current-share 370-day limit and no date stated in the documents' text or periodic inline XBRL
contexts falls in the days since the base was proven, the full normalization is at most five days
old (both renewal kinds measure from it), the issuer is US GAAP without an FX translation, and
the share basis renews with no decision metric changed. Anything else takes the full refresh.

Extraction is deterministic. Its prompt version, provider, model, input document/security
snapshot, output and latency are persisted, and it cannot change hard gates or score weights.

## Opportunity order

The event detectors were retired in cleanup wave 5. Document ingestion, clustering and
market-event extraction continue, because the reverse-expectations scan reads market events and
an open event position is still monitored against them. Extraction no longer opens a candidate.
New opportunities come only from the daily reverse-expectations scan:

1. Confirm active universe membership, complete liquidity inputs and point-in-time price freshness.
2. Run the daily reverse-expectations scan, and disclose missing evidence as diligence work.
3. Record a finding only at a research-priority score of 55 or more (0–100; buckets at 65 and 75).
4. Publish at most five names a day.

Stored event-detector candidates, research and intents stay readable in the API and web console.
None is prepared for a new entry or approved again (`event_detector_entry_path_retired`). The open
YELP capital-allocation paper position, entered through one, stays fully managed until it exits.
Each cycle's held review re-runs event underwriting (`services/event_underwriting.py`) for it, so
its evidence deadline keeps moving. The resting target sell, the frozen monitoring controls, the
thesis and valuation invalidations, reconciliation and the primary-event failure check also
continue. That check (`_load_event_source_status`) breaks the thesis when a later primary market
event for the same security states that the event failed, such as a cancelled buyback.

Event underwriting reads its terms only from the `ModelRun` response bound to the candidate's
`MarketEvent`, never from candidate JSON. Every term it uses must reproduce exactly (value, unit,
payer, recipient, span text) from an active core `EvidenceItem` in the primary document that run
names, or the case blocks. The value is a 10% FCFF DCF with 2% terminal growth and a policy cash
tax rate of 20% base and 30% downside. An event's effect is finite: discounted once to its
source end date and never carried into terminal cash; restructuring savings are halved, and the
downside takes no event benefit. The failure check reads only later primary events whose
`ModelRun` names their canonical document, and breaks the thesis only on an issuer's own
`announced` or `confirmed` failure statement.

Candidates proceed through `scored → daily_queue → evidence_gathering → valuation_ready → ready_for_review → approved_trade_intent | rejected | deferred | expired`. A publishable candidate creates its research case automatically. On each autonomous cycle, a structured reverse-DCF queue candidate is transformed deterministically into a versioned base/downside equity contract and portfolio-relative risk proposal. Unsupported valuation types stay in the queue with a visible block instead of receiving fabricated assumptions. Source documents, feature snapshots, evidence, valuations, research snapshots, portfolio snapshots, risk proposals, approvals and intent invalidations are append-only. Corrections create a new snapshot rather than rewriting history.

Publication into the daily queue also creates an immutable `CandidatePublication`. Its canonical,
SHA-256-sealed payload freezes the conclusion, score, detector and calculation versions, prices,
evidence, claims, referenced financial snapshots, model-run manifest and complete source chain as
they existed at publication. Re-publishing unchanged inputs is idempotent; a material change creates
the next version. History is read from these sealed versions, never reconstructed from mutable rows.

The final packet separates research priority from diligence readiness and trade readiness. Normal approval requires a source-linked wedge and mechanism, current common-equity bridge, reproducible base/downside valuation, two falsifiers, catalyst/evidence window, fresh price/liquidity/portfolio data, and portfolio-relative sizing. Approvals come only from the paper policy, which can waive only explicitly named failures and records a rationale for each one. `ResearchDecisionService.decide` still has the normal/override modes behind `policy=False`; no entry point calls them, they cannot waive financial-contract gates, and the tests use them as fixtures.

## Execution boundary

`ApprovedTradeIntentRecord` is an immutable, broker-neutral record containing side, maximum notional, entry ceiling, expiry, price timestamp, approval ID and risk constraints. It is never itself executable. The paper executor derives only a long-buy, whole-share, day-limit order from that record and hardcodes `https://paper-api.alpaca.markets`; no live host or arbitrary-order endpoint exists.

Paper execution is feature-gated and locked until an append-only enable event is recorded. Research and risk preparation remains active while that stop is locked; approval and order transmission do not. In autonomous mode, complete versioned packets receive a policy approval. The only policy waivers are detector immaturity and four named completeness gaps: untagged restructuring/TRA incidence verification, the economic-capex bridge, pro-forma mandatory common-equity claims, and the projected dilution schedule. Each waiver is recorded; unresolved completeness gaps reduce the already bounded notional by another 75%. Current-price and portfolio freshness, capital-structure reconciliation, valid base/downside ordering, positive sizing capacity, broker-state certainty, and paper-host isolation cannot be waived. Every entry refreshes the paper account, portfolio, asset, market clock and latest trade, records a deterministic outbox before contacting Alpaca, and resolves timeouts by client ID. When the latest IEX trade is older than `paper_quote_max_age_seconds`, the entry queue, entry preflight, exit decision and policy-exit collar may instead price from a fresh, uncrossed IEX quote whose spread is within `paper_quote_max_spread_fraction` of its midpoint, at the ask for buys and the bid for sells, recording the source used; without one they remain blocked as stale. Equity entry limits are rounded down to Alpaca's accepted tick (two decimals at or above $1, four below $1), so normalization can never exceed the approved entry ceiling. An entry limit counts durable submissions rather than blocked preflights, so one stale or overpriced candidate cannot starve a later valid candidate. Portfolio changes, expired intents, and terminal zero-fill entries return unfilled candidates to portfolio-relative underwriting; any partial fill or unresolved outbox prevents automatic re-entry. Each filled position receives an idempotent, broker-resident GTC sell limit at the recorded base value, rounded up to the accepted tick so it cannot fill below the versioned target. Target execution therefore does not depend on the five-minute application cadence. A share-actions ledger that already covers the New York date keeps the target resting through the UTC date rollover; any other unavailable price basis cancels it. The recurring cycle reconciles fills and evaluates the frozen monitoring controls, maximum holding period, and thesis/valuation invalidations. New automatic source-monitoring targets retain intrinsic downside for scenario sizing and review; it is not an executable stop or a guaranteed maximum loss. Historical intents and explicit authored price stops retain their frozen behavior. Primary event failure or case rejection breaks the new thesis, while fundamental updates and evidence deadlines require review. If one of those higher-priority fallbacks triggers, the target limit is canceled and reconciled before a fresh marketable paper limit with a bounded collar is submitted. Terminal incomplete exits can create a new immutable numbered attempt for only the unsold quantity, while active attempts remain idempotent. Reconciliation stores lifecycle changes, synchronizes fills, detects missing/orphan/mismatched orders and locks all sends on ambiguity. Definitive broker 4xx responses are recorded as terminal rejections; timeouts, transport failures, and server errors remain ambiguous until client-ID reconciliation proves otherwise. Paper orders are submitted only by the autonomous policy; the operator CLI (`python -m quant_research.paper_control`) can stop or resume transmission, cancel one open paper order, and record a position review. The API and web console are read-only, except that the console can append the same stop or resume event as the CLI. Live brokerage hosts are structurally rejected.

New research, evidence, valuation, portfolio, price or material-event snapshots append an intent invalidation instead of mutating the signed intent. The effective history therefore preserves both what was approved and why it later became stale.
