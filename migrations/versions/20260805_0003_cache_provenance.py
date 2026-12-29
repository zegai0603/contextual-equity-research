"""Represent cumulative SEC cache provenance without dangling object references.

Revision ID: 20260805_0003
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20260805_0003"
down_revision: str | None = "20260805_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    for table in ("fundamental_snapshots", "capital_structure_snapshots"):
        op.execute(
            f"""
            UPDATE {table}
            SET source_document_ids = COALESCE(
                (
                    SELECT json_agg(
                        CASE
                            WHEN value LIKE 'sec_companyfacts/%'
                            THEN 'companyfacts_sha256:' ||
                                 split_part(split_part(value, '/', 3), '-', 1)
                            ELSE value
                        END
                    )
                    FROM json_array_elements_text(source_document_ids) AS value
                ),
                '[]'::json
            )
            WHERE source_document_ids::text LIKE '%sec_companyfacts/%'
            """
        )


def downgrade() -> None:
    # Cache keys are deliberately not reconstructed: the retained digest and
    # SEC accessions are the persistent provenance contract.
    pass
