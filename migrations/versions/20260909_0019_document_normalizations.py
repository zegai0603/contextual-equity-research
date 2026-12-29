"""Retain immutable normalized representations of the same source bytes.

Revision ID: 20260909_0019
Revises: 20260818_0018
"""

import re
from datetime import datetime
from hashlib import sha256

import sqlalchemy as sa
from alembic import op

revision = "20260909_0019"
down_revision = "20260818_0018"
branch_labels = None
depends_on = None


def _legacy_text_hash(text: str, object_key: str, metadata: object) -> str:
    # Frozen retention envelope: do not import a future application implementation here.
    if (
        object_key.startswith(("expired:", "expiring:"))
        and text == "[payload expired; claims and evidence spans retained]"
        and isinstance(metadata, dict)
    ):
        retained_hash = metadata.get("retained_normalized_sha256")
        retired_at = metadata.get("raw_retention_expired_at")
        if (
            isinstance(retained_hash, str)
            and re.fullmatch(r"[0-9a-f]{64}", retained_hash)
            and isinstance(retired_at, str)
        ):
            try:
                if datetime.fromisoformat(retired_at).tzinfo is not None:
                    return retained_hash
            except ValueError:
                pass
    return sha256(text.encode()).hexdigest()


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if not inspector.has_table("documents"):
        return
    if "normalized_text_sha256" not in {
        column["name"] for column in inspector.get_columns("documents")
    }:
        op.add_column(
            "documents", sa.Column("normalized_text_sha256", sa.String(64), nullable=True)
        )
    documents = sa.Table("documents", sa.MetaData(), autoload_with=connection)
    while rows := connection.execute(
        sa.select(
            documents.c.id,
            documents.c.normalized_text,
            documents.c.object_key,
            documents.c.provider_metadata,
        )
        .where(documents.c.normalized_text_sha256.is_(None))
        .limit(250)
    ).all():
        connection.execute(
            documents.update()
            .where(documents.c.id == sa.bindparam("document_id"))
            .values(normalized_text_sha256=sa.bindparam("text_hash")),
            [
                {
                    "document_id": row.id,
                    "text_hash": _legacy_text_hash(
                        row.normalized_text, row.object_key, row.provider_metadata
                    ),
                }
                for row in rows
            ],
        )
    constraints = {
        constraint["name"]
        for constraint in sa.inspect(connection).get_unique_constraints("documents")
    }
    with op.batch_alter_table("documents") as batch:
        batch.alter_column("normalized_text_sha256", existing_type=sa.String(64), nullable=False)
        for name in ("uq_document_source_provider", "uq_document_sha256"):
            if name in constraints:
                batch.drop_constraint(name, type_="unique")
        if "uq_document_source_provider_text" not in constraints:
            batch.create_unique_constraint(
                "uq_document_source_provider_text",
                ["source_id", "provider_id", "normalized_text_sha256"],
            )
        if "uq_document_sha256_text" not in constraints:
            batch.create_unique_constraint(
                "uq_document_sha256_text", ["sha256", "normalized_text_sha256"]
            )


def downgrade() -> None:
    raise RuntimeError(
        "Normalized evidence versions cannot be collapsed without losing audit history"
    )
