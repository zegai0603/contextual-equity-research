from __future__ import annotations


def execution_quality_score(final_score: float, components: dict[str, float]) -> float:
    """Exclude event-reaction salience from execution-adjacent prioritization."""

    reaction_salience = max(components.get("expectations_gap", 0), 0)
    return round(max(final_score - reaction_salience, 0), 2)
