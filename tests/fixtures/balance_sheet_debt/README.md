# Retained balance-sheet debt originals

Each directory holds the exact SEC companyfacts body and the periodic primary document that the
`sec-companyfacts.v24` refresh normalized for the issuer's latest snapshot. They were read on
2026-10-16 from native PostgreSQL (`default_transaction_read_only=on`) and the immutable object
store; no provider fetch, write, valuation, approval or order occurred. Bytes are unchanged:
`packet.json` records the companyfacts SHA-256, each document's raw SHA-256, its stored metadata
and clocks, and the snapshot cutoff. The gzip files use `mtime=0`.

- APD 10-Q `0000002969-26-000036` (2026-06-30): long-term debt is tagged only under
  `RelatedPartyTransactionsByRelatedPartyAxis` (contexts `c-14`, `c-16`); companyfacts drops both.
  The balance-sheet rows reproduce the note carrying amount (17,540.8m) plus short-term
  borrowings (126.7m).
- TGT 10-Q `0000027419-26-000042` (2026-08-01): equity is headed "Shareholders' investment".
- SPHR 10-Q `0001628280-26-051125` (2026-06-30): the cash caption includes restricted cash and a
  related-party payable is a member-context row. The MSG Networks term loan carrying amount follows
  troubled-debt-restructuring accounting (includes future interest), so debt is carrying basis.
- FUN 10-Q `0001999001-26-000096` (2026-06-28): an unlabeled `LongTermDebtNoncurrent` subtotal
  totals the revolver, term debt and notes rows.

- OXY 10-Q `0001628280-26-053388` and MMSI 10-Q `0000856982-26-000044`: paginated statements, one
  without a total-liabilities line and one with a page-footer table between the halves.
- DXCM 10-Q `0001093557-26-000143`: convertible notes tagged `ConvertibleLongTermNotesPayable`
  (v24 counted only the finance lease row).
- SFL 6-K `0001289877-26-000027`, HRI 10-Q `0001364479-26-000109`, PEP 10-Q
  `0000077476-26-000048` and FDX 10-K `0001048911-26-000105`: current debt captions and
  short-term rows next to a note's current principal or commercial paper. v24 added those amounts
  a second time for HRI (27m) and PEP (4,800m). PEP (4,800m commercial paper vs a 9,223m
  short-term row), HRI (32m caption vs 27m note amount) and FDX (750m commercial paper face vs 745m
  short-term borrowings) stay held because containment is not proven exactly.
- NI, AVAH, SMCI, ESLT and AGNC: fail-closed controls. NI's long-term debt sits under
  "Capitalization", outside its current and noncurrent subtotals; AVAH and SMCI present
  extension-tagged borrowing rows beside recognised ones; ESLT has a negative borrowing component;
  AGNC's only tagged borrowing row is a dash while its repurchase agreements stay in the bound.

Tests mutate single facts by their unique `id` only to show fail-closed behavior; a mutated body
drops its retained normalization proof because it is no longer the original.
