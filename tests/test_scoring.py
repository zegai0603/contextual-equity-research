from quant_research.processing.scoring import execution_quality_score


def test_execution_quality_excludes_research_reaction_salience() -> None:
    assert execution_quality_score(82, {"expectations_gap": 20}) == 62
    assert execution_quality_score(82, {"research_priority": 82}) == 82
