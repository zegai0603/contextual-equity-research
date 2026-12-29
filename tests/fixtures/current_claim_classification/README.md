# Retained current claim-classification sources

`native-current.json.gz` preserves the complete authenticated issuer filing manifests and full
normalized filing texts for RDVT and OPCH at 2026-10-08 12:51:34.432717 UTC. The data was read from
native PostgreSQL using a repeatable-read, read-only transaction with a 15-second statement timeout.
No provider fetch, native write, altered price, valuation, approval, or order occurred.

Each document retains its original raw hash, normalized-text hash, source identity, provider
metadata, immutable object reference, and source clocks. The gzip file has deterministic mtime=0;
its SHA256 is `0a4fab0d035cd1a3e04b3c5bf3eeb29fa4e5be37e37aa3816542f4947a2bd16e`.

The fixture includes the original source rows needed by the claims screen, not a reconstructed
filing excerpt. Tests verify the full source text against its original normalized hash and invoke
the actual manifest-authentication and claims-resolution caller.

- RDVT 10-Q `0001193125-26-342598`: current June 30, 2026 preferred balance is explicitly zero.
- RDVT Form4 `0001193125-26-371390`: five granted/vesting RSU footnotes convert one-for-one to
  issuer common stock. They provide equity-award evidence; they are not convertible senior debt.
- OPCH 10-Q `0001014739-26-000023`: no current preferred shares are outstanding. Its complete
  later filing interval still exceeds the existing 100-occurrence limit; that hold is preserved.

A clear RDVT claims screen does not establish valuation or approval readiness. The fixture retains
incomplete total-capex coverage and a USD 4,894,000 unclassified-liability upper bound rather than
reported debt. Tests assert these source metrics remain unchanged.
