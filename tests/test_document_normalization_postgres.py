"""Opt-in real PostgreSQL race check; all writes stay in one disposable schema."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from queue import Queue
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.orm import Session

from quant_research.db.models import Document, Source
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.services.pipeline_documents import DocumentIngestor
from quant_research.storage import MemoryObjectStore
from tests.raw_document_support import storage_raw_document


@pytest.fixture
def postgres_document_database():
    url = os.environ.get("CONTEXTUAL_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("requires explicit CONTEXTUAL_TEST_POSTGRES_URL; never uses canonical tables")
    engine = sa.create_engine(url)
    assert engine.dialect.name == "postgresql"
    schema = f"normalization_race_{uuid4().hex}"
    migration = importlib.import_module("migrations.versions.20260909_0019_document_normalizations")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}", public')
            connection.exec_driver_sql("CREATE TABLE sources (LIKE public.sources INCLUDING ALL)")
            connection.exec_driver_sql(
                "CREATE TABLE documents (LIKE public.documents INCLUDING ALL)"
            )
            quote = connection.dialect.identifier_preparer.quote
            for constraint in sa.inspect(connection).get_unique_constraints("documents"):
                old_name = {
                    ("source_id", "provider_id"): "uq_document_source_provider",
                    ("sha256",): "uq_document_sha256",
                    (
                        "source_id",
                        "provider_id",
                        "normalized_text_sha256",
                    ): "uq_document_source_provider_text",
                    ("sha256", "normalized_text_sha256"): "uq_document_sha256_text",
                }.get(tuple(constraint["column_names"]))
                if old_name and constraint["name"] != old_name:
                    connection.exec_driver_sql(
                        f"ALTER TABLE documents RENAME CONSTRAINT {quote(constraint['name'])} "
                        f"TO {quote(old_name)}"
                    )
            previous = migration.op
            migration.op = Operations(MigrationContext.configure(connection))
            try:
                migration.upgrade()
            finally:
                migration.op = previous
        scoped = sa.create_engine(url, connect_args={"options": f"-csearch_path={schema},public"})
        try:
            isolated = scoped.execution_options(schema_translate_map={None: schema})
            yield isolated, engine
        finally:
            scoped.dispose()
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        engine.dispose()


def test_concurrent_provider_raw_conflict_is_serialized_in_postgresql(postgres_document_database):
    isolated, engine = postgres_document_database
    source_name = f"normalization-race-{uuid4().hex}"
    with Session(isolated) as session:
        session.add(
            Source(
                name=source_name,
                source_type=SourceType.ISSUER_IR,
                evidence_tier=EvidenceTier.PRIMARY,
            )
        )
        session.commit()
    first = storage_raw_document("same-provider").model_copy(update={"source_name": source_name})
    conflicting = first.model_copy(update={"raw_bytes": b"Different immutable source bytes."})
    inserted = Event()
    release = Event()
    second_pid: Queue[int] = Queue()
    store = MemoryObjectStore()

    def original_writer():
        with Session(isolated) as session:
            result = DocumentIngestor(session, store).ingest(first)
            assert result is not None
            inserted.set()
            assert release.wait(10)
            session.commit()
            return result.record.id

    def conflicting_writer():
        with Session(isolated) as session:
            second_pid.put(session.scalar(sa.select(sa.func.pg_backend_pid())))
            result = DocumentIngestor(session, store).ingest(conflicting)
            session.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as workers:
        original_future = workers.submit(original_writer)
        assert inserted.wait(5)
        conflicting_future = workers.submit(conflicting_writer)
        try:
            pid = second_pid.get(timeout=5)
            deadline = monotonic() + 5
            waiting = False
            with engine.connect() as observer:
                while monotonic() < deadline and not conflicting_future.done():
                    waiting = bool(
                        observer.scalar(
                            sa.text(
                                "SELECT EXISTS (SELECT 1 FROM pg_locks "
                                "WHERE pid=:pid AND locktype='advisory' AND NOT granted)"
                            ),
                            {"pid": pid},
                        )
                    )
                    if waiting:
                        break
                    sleep(0.01)
            assert waiting, "competing insert did not wait for the source transaction"
        finally:
            release.set()
        identifier = original_future.result(timeout=5)
        assert conflicting_future.result(timeout=5) is None
    with Session(isolated) as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(Document)) == 1
        stored = session.get(Document, identifier)
        assert stored.normalized_text == first.raw_bytes.decode()
        assert DocumentIngestor(session, store).ingest(first) is None


@pytest.fixture(params=["sqlite", "postgresql"])
def retention_database(request, tmp_path):
    if request.param == "postgresql":
        databases = request.getfixturevalue("postgres_document_database")
        yield databases
        return
    engine = sa.create_engine(f"sqlite+pysqlite:///{tmp_path / 'retention.db'}")
    Source.__table__.create(engine)
    Document.__table__.create(engine)
    try:
        yield engine, engine
    finally:
        engine.dispose()


def test_alembic_cli_commits_upgrade_visible_to_a_fresh_connection(retention_database):
    isolated, engine = retention_database
    schema = isolated.get_execution_options().get("schema_translate_map", {}).get(None)
    metadata = sa.MetaData(schema=schema)
    documents = sa.Table(
        "documents",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("source_id", sa.String, nullable=False),
        sa.Column("provider_id", sa.String, nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("normalized_text", sa.Text, nullable=False),
        sa.Column("object_key", sa.String, nullable=False),
        sa.Column("provider_metadata", sa.JSON, nullable=False),
        sa.UniqueConstraint("source_id", "provider_id", name="uq_document_source_provider"),
        sa.UniqueConstraint("sha256", name="uq_document_sha256"),
    )
    versions = sa.Table(
        "alembic_version",
        metadata,
        sa.Column("version_num", sa.String(32), primary_key=True),
    )
    original = {
        "id": "immutable-original",
        "source_id": "source",
        "provider_id": "provider",
        "sha256": "a" * 64,
        "normalized_text": "Original immutable evidence.",
        "object_key": "raw/source",
        "provider_metadata": {},
    }
    with isolated.begin() as connection:
        Document.__table__.drop(connection)
        metadata.create_all(connection)
        connection.execute(documents.insert(), original)
        connection.execute(versions.insert(), {"version_num": "20260818_0018"})
        if schema:
            # The catalogue query must still work with actual partition children.
            connection.exec_driver_sql(
                f'CREATE TABLE "{schema}".price_bars (id integer) PARTITION BY RANGE (id)'
            )
            connection.exec_driver_sql(
                f'CREATE TABLE "{schema}".price_bars_partition '
                f'PARTITION OF "{schema}".price_bars FOR VALUES FROM (0) TO (10)'
            )
    environment = os.environ | {"DATABASE_URL": engine.url.render_as_string(hide_password=False)}
    if schema:
        environment["PGOPTIONS"] = f"-c search_path={schema}"
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "20260909_0019"],
            cwd=Path(__file__).resolve().parents[1],
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, "isolated Alembic CLI upgrade failed"
        # A successful log/exit alone is insufficient: a separate connection must see commit.
        with isolated.connect() as connection:
            assert connection.scalar(sa.select(versions.c.version_num)) == "20260909_0019"
            migrated = sa.Table("documents", sa.MetaData(), schema=schema, autoload_with=connection)
            row = dict(connection.execute(sa.select(migrated)).mappings().one())
            assert row == original | {
                "normalized_text_sha256": sha256(original["normalized_text"].encode()).hexdigest()
            }
