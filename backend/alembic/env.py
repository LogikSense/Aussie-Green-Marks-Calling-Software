"""Alembic environment.

The database URL and target metadata come from the application itself, so a
migration can never run against a different database than the app, and
autogenerate always sees the full model registry.
"""
from __future__ import annotations

import sys
from importlib.util import find_spec
from logging.config import fileConfig
from pathlib import Path

#: Packages a migration can reach for. Checked up front because a data
#: migration that imports one of these fails *during* the upgrade — the
#: transaction rolls back, but the operator gets a deep traceback instead of
#: being told they are running the wrong Python.
REQUIRED_PACKAGES = ("sqlalchemy", "psycopg2", "pydantic", "cryptography", "phonenumbers")


def _verify_environment() -> None:
    missing = [name for name in REQUIRED_PACKAGES if find_spec(name) is None]
    if not missing:
        return

    venv = Path(__file__).resolve().parents[1] / "venv"
    hint = (
        f"  source {venv}/bin/activate\n"
        if venv.exists()
        else "  python3.11 -m venv venv && source venv/bin/activate\n"
    )
    raise SystemExit(
        "\nThis is not the project's Python environment.\n\n"
        f"  Running:  {sys.executable}\n"
        f"  Missing:  {', '.join(missing)}\n\n"
        "Activate the project environment and try again:\n\n"
        f"{hint}"
        "  pip install -r requirements.txt\n"
        "  alembic upgrade head\n"
    )


_verify_environment()

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.core.config import settings
from app.db.base import Base
import app.models  # noqa: F401 — registers every table on Base.metadata

config = context.config
config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _include_object(obj, name, type_, reflected, compare_to) -> bool:
    """Keep autogenerate focused on application tables."""
    if type_ == "table" and name in {"alembic_version"}:
        return False
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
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
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
            include_object=_include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
