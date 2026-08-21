"""Alembic environment.

Two things worth explaining:

**Sync driver for migrations.**  The application runs on ``asyncpg``, but
Alembic's DDL execution is synchronous.  Rather than wrap everything in
``run_sync`` gymnastics, the URL is rewritten to ``psycopg`` here
(``Settings.alembic_url``).  Migrations are a short-lived administrative
operation, not a hot path, so there is nothing to gain from async and a real
cost in complexity.

**Importing the models package.**  ``app.models`` must be imported for
``Base.metadata`` to be populated.  If a model module is never imported, its
table is invisible to ``--autogenerate`` — and autogenerate would then emit a
``drop_table`` for it.  Importing the package (whose ``__init__`` lists every
model explicitly) makes that failure impossible.
"""

from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, pool

# The backend directory, so `import app...` works when alembic is invoked from
# anywhere.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings  # noqa: E402
from app.core.database import Base  # noqa: E402
import app.models  # noqa: E402,F401  - populates Base.metadata (see docstring)

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

settings = get_settings()

# NOTE: the URL is deliberately NOT written back with
# ``config.set_main_option("sqlalchemy.url", ...)``.  Alembic stores that in a
# ``ConfigParser``, which treats ``%`` as interpolation syntax — so any password
# containing a character that percent-encodes in a URL (``=`` -> ``%3D``, ``@``,
# ``:`` ...) makes Alembic die with "invalid interpolation syntax" before it
# runs a single migration.  Escaping to ``%%`` would work, but building the
# engine straight from ``Settings`` removes the whole class of quoting bug and
# is one less place the connection string can be mangled.

target_metadata = Base.metadata


def _include_object(object_, name, type_, reflected, compare_to):  # noqa: ANN001
    """Filter what autogenerate considers.

    Excludes anything in a non-public schema so that extensions installed into
    their own schema (or a future audit schema managed elsewhere) are never
    proposed for deletion.
    """
    if type_ == "table" and getattr(object_, "schema", None) not in (None, "public"):
        return False
    return True


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of executing it (``alembic upgrade --sql``).

    Useful in environments where a DBA applies migrations by hand, and for
    reviewing exactly what a migration will do before it touches production.
    """
    context.configure(
        url=settings.alembic_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(
        settings.alembic_url,
        # NullPool: a migration run opens one connection, does its work and
        # exits.  A pool would just hold connections open for a process that is
        # about to die.
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            # Detect column-type and default drift, not just added/dropped
            # tables — otherwise a changed VARCHAR length silently diverges
            # between the models and the database.
            compare_type=True,
            compare_server_default=True,
            include_object=_include_object,
            # Wrap each migration in its own transaction.  PostgreSQL supports
            # transactional DDL, so a migration that fails halfway leaves no
            # partially-applied schema — the single biggest operational
            # advantage of PostgreSQL for schema changes, and it would be a
            # waste not to use it.
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
