"""Remove duplicated raw/model payload storage.

Revision ID: 20260805_0002
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260805_0002"
down_revision: str | None = "20260805_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    document_columns = {item["name"] for item in inspector.get_columns("documents")}
    if connection.dialect.name == "postgresql":
        op.execute(
            """
            UPDATE model_runs
            SET request_payload = json_build_object(
                'document_sha256', request_payload->>'document_sha256',
                'document_text_sha256', input_hash,
                'universe_count', COALESCE(json_array_length(request_payload->'securities'), 0),
                'universe_hash', NULL,
                'compacted_from_legacy', true
            )
            WHERE request_payload->'document_text' IS NOT NULL
               OR request_payload->'securities' IS NOT NULL
            """
        )
    if "raw_inline" in document_columns:
        op.drop_column("documents", "raw_inline")


def downgrade() -> None:
    # Raw bytes remain losslessly available in object storage. Reintroducing
    # duplicate inline copies or expanded model prompts would only create bloat.
    pass
