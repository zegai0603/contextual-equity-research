"""Ordinary acquisition persists partial originals and keeps failures retry-owned."""

from types import SimpleNamespace

import pytest
from httpx import Response
from sqlalchemy import select

from quant_research.adapters.http import ProviderResponseTooLargeError
from quant_research.adapters.sec import SecCompanyFactsSource
from quant_research.db.models import Document
from quant_research.orchestration import fundamental_assets
from tests.test_fundamental_manifest_recovery import refresh, selected_body_refresh  # noqa: F401
from tests.test_sec_filing_components import ACCESSION, BODY, index_source


@pytest.mark.parametrize("failure", [None, "timeout", "blank", "truncated"])
def test_ordinary_oversized_submission_uses_components_without_losing_failure_owner(
    session,
    refresh,  # noqa: F811
    selected_body_refresh,  # noqa: F811
    monkeypatch,
    failure,  # noqa: F811
):
    state = selected_body_refresh
    for values in state.submissions["filings"]["recent"].values():
        values.pop()
    state.supplementary_error = ProviderResponseTooLargeError(
        "200000000-byte complete submission limit"
    )
    captures = []
    real_persist = fundamental_assets.persist_fundamentals

    def capture(*args, **kwargs):
        captures.append(list(kwargs["supplementary_filing_documents"]))
        return real_persist(*args, **kwargs)

    monkeypatch.setattr(fundamental_assets, "persist_fundamentals", capture)

    async def components(self, cik, filing, destination):
        async def get(url, **kwargs):
            if url.endswith("-index.htm"):
                return Response(
                    200, content=index_source(filing), headers={"content-type": "text/html"}
                )
            if failure == "timeout":
                raise TimeoutError("bounded component deadline")
            body = (
                b" " * len(BODY)
                if failure == "blank"
                else BODY[:-1]
                if failure == "truncated"
                else BODY
            )
            return Response(200, content=body, headers={"content-type": "text/html"})

        return await SecCompanyFactsSource.get_filing_components(
            SimpleNamespace(client=SimpleNamespace(get=get)), cik, filing, destination
        )

    monkeypatch.setattr(
        fundamental_assets.SecCompanyFactsSource, "get_filing_components", components, raising=False
    )
    result = refresh.run(bounded=True)
    manifest = refresh.persisted_manifests[-1]
    assert manifest["component_accessions"] == [ACCESSION]
    assert manifest["complete"] == (failure is None)
    assert len(captures[-1]) == (2 if failure is None else 1)
    assert sum(
        "sec_component" in doc.provider_metadata for doc in session.scalars(select(Document))
    ) >= len(captures[-1])
    if failure is None:
        assert result["source_fetch_failures"] == 0
        assert result["retry_security_ids"] == []
    elif failure in {"timeout", "blank", "truncated"}:
        assert result["source_fetch_failures"] > 0
        assert str(refresh.security.id) in result["retry_security_ids"]
