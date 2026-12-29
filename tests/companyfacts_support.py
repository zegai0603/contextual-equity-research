from __future__ import annotations


def _ltm_flow_observations(
    annual: str, current_ytd: str, prior_ytd: str
) -> list[dict[str, object]]:
    return [
        {
            "val": annual,
            "start": "2025-01-01",
            "end": "2025-12-31",
            "filed": "2026-02-15",
            "form": "10-K",
            "fp": "FY",
            "accn": "annual-2025",
        },
        {
            "val": prior_ytd,
            "start": "2025-01-01",
            "end": "2025-06-30",
            "filed": "2026-07-30",
            "form": "10-Q",
            "fp": "Q2",
            "accn": "quarter-2026",
        },
        {
            "val": current_ytd,
            "start": "2026-01-01",
            "end": "2026-06-30",
            "filed": "2026-07-30",
            "form": "10-Q",
            "fp": "Q2",
            "accn": "quarter-2026",
        },
    ]
