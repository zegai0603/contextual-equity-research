from typing import Any

from quant_research.api import openapi_contract


def test_repeated_financial_schemas_are_checked_once_per_reference_ancestry(
    monkeypatch: Any,
) -> None:
    schemas: dict[str, Any] = {"Leaf": {"type": "number"}}
    previous = "Leaf"
    for index in range(16):
        name = f"Branch{index}"
        schemas[name] = {"anyOf": [{"$ref": f"#/components/schemas/{previous}"}] * 2}
        previous = name
    document = {
        "components": {"schemas": schemas},
        "paths": {
            "/valuation": {
                "get": {
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": f"#/components/schemas/{previous}",
                                    }
                                }
                            },
                        }
                    }
                }
            }
        },
    }
    resolve = openapi_contract._resolve_ref
    calls = 0

    def counted_resolve(document: dict[str, Any], reference: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return resolve(document, reference)

    monkeypatch.setattr(openapi_contract, "_resolve_ref", counted_resolve)
    assert openapi_contract.unconstrained_response_objects(document) == []
    assert calls == len(schemas)


def test_cached_schema_errors_preserve_every_location_and_stop_recursive_refs() -> None:
    reference = {"$ref": "#/components/schemas/Case"}
    document = {
        "components": {
            "schemas": {
                "Case": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"parent": reference, "open": {"type": "object"}},
                }
            }
        },
        "paths": {
            "/valuation": {
                "get": {
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {"schema": {"anyOf": [reference, reference]}}
                            },
                        }
                    }
                }
            }
        },
    }
    assert openapi_contract.unconstrained_response_objects(document) == [
        f"/valuation GET 200 application/json.anyOf[{index}]"
        " -> #/components/schemas/Case.open: unspecified additionalProperties"
        for index in range(2)
    ]
