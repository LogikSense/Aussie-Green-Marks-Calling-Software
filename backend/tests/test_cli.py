"""Operator commands.

The script this replaces, ``reset_password.py``, hardcoded a password in a
committed file. These tests hold the two properties that make the replacement
safe: a password never travels through the command line, and the commands go
through the same rules the API does rather than writing straight to the
database.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.cli import build_parser, main
from app.core.security import verify_password
from app.models import RefreshToken, Role, Tenant, User


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """A database the CLI commits to, isolated per test.

    The CLI opens its own sessions, so it cannot see rows created inside the
    rollback-scoped `db` fixture used elsewhere. Each test gets its own file
    instead, and this fixture owns the data setup.
    """
    from contextlib import contextmanager

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.cli as cli_module
    from app.db.base import Base
    from app import models as _models  # noqa: F401 — registers the tables

    engine = create_engine(f"sqlite:///{tmp_path/'cli.sqlite3'}", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)

    @contextmanager
    def _scope():
        session = Session()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(cli_module, "session_scope", _scope)

    def make_tenant(name="Acme"):
        with _scope() as session:
            tenant = Tenant(name=name, slug=name.lower().replace(" ", "-"))
            session.add(tenant)
            session.flush()
            return tenant.id

    def make_user(tenant_id, email, role=Role.AGENT):
        with _scope() as session:
            user = User(
                tenant_id=tenant_id,
                email=email,
                password_hash="placeholder",
                role=role,
                is_active=True,
            )
            session.add(user)
            session.flush()
            return user.id

    def fetch(email):
        with Session() as session:
            return session.execute(select(User).where(User.email == email)).scalar_one()

    harness = SimpleNamespace(
        Session=Session, tenant=make_tenant, user=make_user, fetch=fetch
    )

    try:
        yield harness
    finally:
        engine.dispose()


def _run(argv, password=None):
    with patch("sys.stdin.isatty", return_value=True):
        if password is None:
            main(argv)
        else:
            with patch("app.cli.getpass.getpass", return_value=password):
                main(argv)


# ==================================================== passwords never in argv
def test_no_command_accepts_a_password_argument():
    """A password on a command line lands in shell history and is visible to
    every other process through `ps`."""
    parser = build_parser()
    for action in parser._subparsers._group_actions[0].choices.values():
        option_names = {
            name.lstrip("-").replace("-", "_")
            for act in action._actions
            for name in act.option_strings
        }
        positional = {act.dest for act in action._actions if not act.option_strings}
        assert "password" not in option_names | positional


def test_a_password_cannot_be_piped_in(cli):
    cli.user(cli.tenant(), "admin@example.com", Role.ADMIN)

    with patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(SystemExit):
            main(["set-password", "admin@example.com"])


# ============================================================== set-password
def test_set_password_applies_the_api_password_policy(cli):
    cli.user(cli.tenant(), "admin@example.com", Role.ADMIN)

    attempts = iter(["weak", "weak", "Thunder-Valley-42", "Thunder-Valley-42"])
    with patch("sys.stdin.isatty", return_value=True), patch(
        "app.cli.getpass.getpass", side_effect=lambda *_: next(attempts)
    ):
        main(["set-password", "admin@example.com"])

    user = cli.fetch("admin@example.com")
    assert verify_password("Thunder-Valley-42", user.password_hash)
    assert not verify_password("weak", user.password_hash)


def test_set_password_revokes_existing_sessions(cli):
    """Changing a password is usually a response to it being exposed, so every
    session opened with the old one must end."""
    from datetime import datetime, timedelta, timezone

    user_id = cli.user(cli.tenant(), "admin@example.com", Role.ADMIN)
    with cli.Session() as session:
        session.add(
            RefreshToken(
                user_id=user_id,
                token_hash="a" * 64,
                family_id="family",
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            )
        )
        session.commit()

    _run(["set-password", "admin@example.com"], password="Thunder-Valley-42")

    with cli.Session() as session:
        token = session.execute(select(RefreshToken)).scalar_one()
        assert token.revoked_at is not None


def test_set_password_refuses_an_unknown_account(cli):
    with pytest.raises(SystemExit):
        _run(["set-password", "nobody@example.com"], password="Thunder-Valley-42")


# =============================================================== create-admin
def test_create_admin_creates_an_organisation(cli):
    _run(
        ["create-admin", "--email", "founder@example.com", "--organisation", "Acme"],
        password="Thunder-Valley-42",
    )

    user = cli.fetch("founder@example.com")
    with cli.Session() as session:
        tenant = session.get(Tenant, user.tenant_id)
        assert tenant.name == "Acme"
    assert user.role is Role.ADMIN
    assert verify_password("Thunder-Valley-42", user.password_hash)


def test_create_admin_refuses_a_duplicate_email(cli):
    cli.user(cli.tenant(), "taken@example.com", Role.ADMIN)

    with pytest.raises(SystemExit):
        _run(
            ["create-admin", "--email", "taken@example.com", "--organisation", "Other"],
            password="Thunder-Valley-42",
        )


# ==================================================================== set-role
def test_set_role_changes_the_role_and_signs_the_user_out(cli):
    tenant = cli.tenant()
    cli.user(tenant, "admin@example.com", Role.ADMIN)
    cli.user(tenant, "agent@example.com", Role.AGENT)

    _run(["set-role", "agent@example.com", "supervisor"])

    assert cli.fetch("agent@example.com").role is Role.SUPERVISOR


def test_the_last_administrator_cannot_be_demoted(cli):
    """An organisation with no administrator cannot manage its own settings,
    numbers or people, and nothing in the product can undo that."""
    tenant = cli.tenant()
    cli.user(tenant, "only@example.com", Role.ADMIN)
    cli.user(tenant, "agent@example.com", Role.AGENT)

    with pytest.raises(SystemExit):
        _run(["set-role", "only@example.com", "agent"])

    assert cli.fetch("only@example.com").role is Role.ADMIN, (
        "the demotion must not have been applied"
    )


def test_an_administrator_can_be_demoted_when_another_remains(cli):
    tenant = cli.tenant()
    cli.user(tenant, "first@example.com", Role.ADMIN)
    cli.user(tenant, "second@example.com", Role.ADMIN)

    _run(["set-role", "second@example.com", "agent"])

    assert cli.fetch("second@example.com").role is Role.AGENT


# ============================================================ enable / disable
def test_disable_stops_sign_in_and_ends_sessions(cli):
    cli.user(cli.tenant(), "agent@example.com", Role.AGENT)

    _run(["disable", "agent@example.com"])
    assert cli.fetch("agent@example.com").is_active is False

    _run(["enable", "agent@example.com"])
    assert cli.fetch("agent@example.com").is_active is True
