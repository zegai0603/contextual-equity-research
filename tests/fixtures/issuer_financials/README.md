# Issuer financial source originals

`sources.json` and `anchor.json` bind the exact free distributor release, linked original PDF, ECB response and SEC anchor used by the source/readback tests. Original bytes and acquisition clocks are preserved.

`nok-retained-normalization-20261013.json.gz` is a read-only native capture at 2026-10-13 15:48:27.976763+00:00 of the two issuer documents first persisted at 11:51 UTC. It contains their exact metadata and normalized representations plus the retained original release bytes (SHA-256 `49ed4b29640ae46e4eb08e5ac1983911b6af6e36f52283925f867752f62fe957`). Its PDF original is the existing identical `6792b45b61c9512332f296bcd02e97704768a24e5153082586f282ad9771d505` fixture; it is not duplicated. The test database supplies non-authority `simhash`/session fields locally. Capture receipts are under `artifacts/runtime/coverage-storage-2026-10-13/financial/nok-{provenance,normalization-inputs,retained-release-original}*`.

This authentic pair demonstrates that an obsolete PDF normalization proof should trigger re-normalization of the retained raw originals, not rediscovery of a dynamic release page and rebinding of an unchanged PDF. A separate controlled old-normalizer text mutation tests append-only representation replacement; it is explicitly not an observed native financial change.
