# Investing-section caption excerpts

`excerpts.json.gz` (gzip `mtime=0`) holds, per issuer, the SEC primary documents behind the
operating-cash periods of its latest `sec-companyfacts.v26` snapshot, read on 2026-10-22 from the
canonical SEC URLs. Each excerpt keeps only the `<html>` root attributes, the `xbrli:context` and
`xbrli:unit` elements the cash-flow table cites, and that table, byte for byte as parsed. Nothing
else from the filing is kept, so these test the investing-section reader, not authentication.

Under v26 none of these sections parsed. Captions that blocked them:

- CCC "Purchases of software, equipment, and property", MEDP "Property and equipment
  expenditures" (`PaymentsToAcquirePropertyPlantAndEquipment`).
- EFX "Cash received from divestitures" (`ProceedsFromDivestitureOfBusinesses`), LRCX "Capital
  expenditures and intangible assets" (`PaymentsToAcquireProductiveAssets`).
- RS, SLGN, WDFC, WGO acquisition and disposal captions; SLGN's heading "Cash flows provided by
  (used in) investing activities:".
- TXN captions its subtotal like its heading; it still stops at an issuer-tagged CHIPS Act receipt.

Held on purpose: COTY (contingent consideration and licence receipts tagged as productive-asset
sales), ROKU ("strategic investments"), GM (finance receivables).
