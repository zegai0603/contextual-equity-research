from scripts.deploy_services import schema_refusal


def test_a_one_service_deploy_may_not_move_the_schema_under_the_other() -> None:
    # 2026-12-16: an api-only deploy migrated to 0029 while dagster-code kept 0026 code.
    refusal = schema_refusal(["api"], "20261022_0026", "20261214_0029")
    assert refusal is not None
    assert 'make rebuild SERVICES="api dagster-code"' in refusal
    assert "dagster-code would keep code for the old schema" in refusal
    assert schema_refusal(["web"], "20261022_0026", "20261214_0029") is not None


def test_deploys_that_keep_the_schema_or_carry_every_reader_go_ahead() -> None:
    assert schema_refusal(["api"], "20261214_0029", "20261214_0029") is None
    assert schema_refusal(["web"], "20261214_0029", "20261214_0029") is None
    assert schema_refusal(["dagster-code", "api"], "20261022_0026", "20261214_0029") is None
