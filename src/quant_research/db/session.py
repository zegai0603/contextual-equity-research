from collections.abc import Generator

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from quant_research.config import get_settings


class Base(DeclarativeBase):
    pass


settings = get_settings()
engine = create_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


def assert_database_schema_current(bind: Engine | Connection = engine) -> None:
    """Fail deployed PostgreSQL processes closed when Alembic is not at one exact head."""

    if bind.dialect.name != "postgresql":
        return
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    heads = script.get_heads()
    if len(heads) != 1:
        raise RuntimeError(f"database schema requires one Alembic head; found {heads}")
    if isinstance(bind, Engine):
        with bind.connect() as connection:
            current = MigrationContext.configure(connection).get_current_revision()
    else:
        current = MigrationContext.configure(bind).get_current_revision()
    if current != heads[0]:
        raise RuntimeError(
            f"database schema is not current: applied={current!r}, expected={heads[0]!r}"
        )


def get_session() -> Generator[Session, None, None]:
    with SessionLocal() as session:
        yield session
