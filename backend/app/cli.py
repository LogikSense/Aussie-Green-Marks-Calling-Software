"""Operator commands.

    python -m app.cli --help

Replaces the ad-hoc scripts this repository used to carry. The one it directly
supersedes, ``reset_password.py``, hardcoded ``Admin123456`` in a committed
file and wrote it straight into the database.

Two rules shape this module:

* **A password is never an argument.** It is prompted for and never echoed.
  Anything on a command line is recorded in shell history and visible to every
  other process on the machine through ``ps``.
* **It goes through the same rules as the API.** The same password policy, the
  same session revocation, the same tenant scoping. A back door that skips
  validation is how a database ends up in a state the application cannot read.
"""
from __future__ import annotations

import argparse
import getpass
import sys
from typing import Optional

from sqlalchemy import func, select

from app.core.security import hash_password, password_policy_error
from app.db.session import session_scope
from app.models import Role, Tenant, TenantSettings, TenantStatus, User
from app.services import auth as auth_service


def _fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def _prompt_password(confirm: bool = True) -> str:
    """Read a password from the terminal, twice, without echoing it."""
    if not sys.stdin.isatty():
        _fail("a password must be entered interactively, not piped in")

    while True:
        password = getpass.getpass("New password: ")
        if (problem := password_policy_error(password)) is not None:
            print(f"  {problem}")
            continue
        if confirm and password != getpass.getpass("Confirm password: "):
            print("  The two entries did not match.")
            continue
        return password


def _find_user(db, email: str) -> User:
    user = db.execute(
        select(User).where(func.lower(User.email) == email.strip().lower())
    ).scalar_one_or_none()
    if user is None:
        _fail(f"no account with the email {email}")
    return user


# ------------------------------------------------------------------ commands
def cmd_list_users(args: argparse.Namespace) -> None:
    with session_scope() as db:
        rows = db.execute(select(User).order_by(User.tenant_id, User.id)).scalars().all()
        if not rows:
            print("No accounts exist. Create one with:  python -m app.cli create-admin")
            return

        tenants = {t.id: t for t in db.execute(select(Tenant)).scalars()}
        print(f"{'ID':>4}  {'EMAIL':<34} {'ROLE':<11} {'ACTIVE':<7} ORGANISATION")
        for user in rows:
            tenant = tenants.get(user.tenant_id)
            print(
                f"{user.id:>4}  {user.email:<34} {user.role.value:<11} "
                f"{'yes' if user.is_active else 'no':<7} "
                f"{tenant.name if tenant else '(missing)'}"
            )


def cmd_set_password(args: argparse.Namespace) -> None:
    """Set an account's password and end its other sessions."""
    with session_scope() as db:
        user = _find_user(db, args.email)
        password = _prompt_password()

        user.password_hash = hash_password(password)
        # Same as the API: changing a password signs the account out everywhere,
        # because the reason for changing it is often that it was exposed.
        revoked = auth_service.revoke_all_sessions(db, user_id=user.id)

        print(f"\nPassword set for {user.email}.")
        if revoked:
            print(f"{revoked} existing session{'s' if revoked != 1 else ''} revoked.")


def cmd_create_admin(args: argparse.Namespace) -> None:
    """Create an organisation with its first administrator."""
    email = args.email or input("Email: ").strip()
    organisation = args.organisation or input("Organisation name: ").strip()

    with session_scope() as db:
        if db.execute(
            select(User.id).where(func.lower(User.email) == email.lower())
        ).first():
            _fail(f"an account with the email {email} already exists")

        password = _prompt_password()
        user = auth_service.register_organisation(
            db,
            email=email,
            password=password,
            full_name=args.name,
            organisation_name=organisation,
        )
        print(f"\nCreated {user.email} as administrator of {organisation}.")


def cmd_set_role(args: argparse.Namespace) -> None:
    with session_scope() as db:
        user = _find_user(db, args.email)
        role = Role(args.role)

        # An organisation that loses its last administrator cannot manage its
        # own settings, numbers or people, and nothing in the product can undo
        # that — so the demotion is refused here rather than discovered later.
        if user.role is Role.ADMIN and role is not Role.ADMIN:
            remaining = db.execute(
                select(func.count(User.id)).where(
                    User.tenant_id == user.tenant_id,
                    User.role == Role.ADMIN,
                    User.is_active.is_(True),
                    User.id != user.id,
                )
            ).scalar_one()
            if not remaining:
                _fail(
                    "this is the only administrator in the organisation; "
                    "promote someone else first"
                )

        previous = user.role.value
        user.role = role
        auth_service.revoke_all_sessions(db, user_id=user.id)
        print(f"{user.email}: {previous} -> {role.value} (signed out; sign in again)")


def cmd_activate(args: argparse.Namespace) -> None:
    with session_scope() as db:
        user = _find_user(db, args.email)
        user.is_active = args.active
        if not args.active:
            auth_service.revoke_all_sessions(db, user_id=user.id)
        print(f"{user.email} is now {'active' if args.active else 'disabled'}.")


def cmd_check(args: argparse.Namespace) -> None:
    """Report what this deployment can and cannot do.

    Only genuine problems are flagged. A deliberate, correct configuration —
    an empty egress allowlist when no tenant has an external endpoint, no mail
    transport in local development — is reported as fine, because a check that
    cries wolf teaches people to ignore it.
    """
    from app.core.config import settings
    from app.core.ratelimit import limiter
    from app.models import TenantSettings

    ok, warn, info = "ok", "!!", "  "
    lines: list[tuple[str, str]] = []

    with session_scope() as db:
        tenants = db.execute(select(func.count(Tenant.id))).scalar_one()
        accounts = db.execute(select(func.count(User.id))).scalar_one()
        # Whether anything actually depends on the egress allowlist.
        external_endpoints = db.execute(
            select(func.count(TenantSettings.id)).where(
                (func.coalesce(TenantSettings.crm_endpoint, "") != "")
                | (func.coalesce(TenantSettings.webhook_url, "") != "")
            )
        ).scalar_one()

    print(f"environment          {settings.environment}")
    print(f"database             {settings.database_url.rsplit('@', 1)[-1]}")
    print(f"organisations        {tenants}")
    print(f"accounts             {accounts}")

    # --- call results -------------------------------------------------------
    if settings.public_base_url.startswith("https://"):
        lines.append((ok, "call results arrive by provider callback, immediately"))
    else:
        lines.append(
            (
                info,
                "no public callback address: call results are reconciled by polling "
                "instead, so they arrive within about a minute rather than instantly. "
                "Set PUBLIC_BASE_URL to receive them immediately and to answer "
                "inbound calls.",
            )
        )

    # --- rate limiting ------------------------------------------------------
    if limiter.is_shared:
        lines.append((ok, "rate limits shared across instances"))
    elif settings.is_production:
        lines.append(
            (warn, "REDIS_URL unset in production: rate limits do not hold across instances")
        )
    else:
        lines.append((info, "rate limits count per process (fine for a single local process)"))

    # --- email --------------------------------------------------------------
    if settings.email_configured:
        lines.append((ok, "password reset emails can be sent"))
    elif settings.environment == "local":
        lines.append((info, "password reset links are written to the log (local only)"))
    else:
        lines.append(
            (warn, "SMTP_HOST unset: password reset is accepted but no mail is sent")
        )

    # --- outbound allowlist -------------------------------------------------
    if settings.outbound_http_allowed_hosts:
        lines.append(
            (ok, f"outbound allowlist: {', '.join(settings.outbound_http_allowed_hosts)}")
        )
    elif external_endpoints:
        lines.append(
            (
                warn,
                f"{external_endpoints} organisation(s) have configured an external "
                "endpoint, but OUTBOUND_HTTP_ALLOWED_HOSTS is empty, so those calls "
                "are refused",
            )
        )
    else:
        lines.append((ok, "outbound requests denied by default; nothing needs them"))

    # --- dialer -------------------------------------------------------------
    lines.append(
        (ok, "campaign dialer running in this process")
        if settings.dialer_enabled
        else (info, "dialer disabled here; a separate worker must run it")
    )

    print("\ncapabilities")
    for marker, message in lines:
        print(f"  {marker}  {message}")

    providers = [
        (settings.twilio_voice_sdk_configured, "twilio voice sdk", "browser softphone"),
        (settings.twilio_rest_configured, "twilio rest", "numbers, transfers, supervision"),
        (settings.signalwire_configured, "signalwire", "ai calls and numbers"),
        (settings.telnyx_configured, "telnyx", "numbers"),
        (
            settings.elevenlabs_configured,
            "elevenlabs",
            # Optional by design: an organisation with its own key does not
            # need this one, and speech is billed by the voice engine either way.
            "shared voice catalogue",
        ),
    ]
    print("\nproviders")
    for configured, name, purpose in providers:
        marker = ok if configured else info
        suffix = f"— {purpose}" if configured else f"— not configured ({purpose} unavailable)"
        print(f"  {marker}  {name:<18} {suffix}")

    problems = sum(1 for marker, _ in lines if marker == warn)
    print(
        f"\n{problems} problem(s) to fix." if problems else "\nNothing needs attention."
    )


# --------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Operator commands for the outcalling platform.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    listing = subcommands.add_parser("list-users", help="list every account")
    listing.set_defaults(func=cmd_list_users)

    password = subcommands.add_parser(
        "set-password",
        help="set an account's password (prompted, never passed as an argument)",
    )
    password.add_argument("email")
    password.set_defaults(func=cmd_set_password)

    create = subcommands.add_parser(
        "create-admin", help="create an organisation and its first administrator"
    )
    create.add_argument("--email")
    create.add_argument("--organisation")
    create.add_argument("--name", help="the person's full name")
    create.set_defaults(func=cmd_create_admin)

    role = subcommands.add_parser("set-role", help="change an account's role")
    role.add_argument("email")
    role.add_argument("role", choices=[r.value for r in Role])
    role.set_defaults(func=cmd_set_role)

    disable = subcommands.add_parser("disable", help="stop an account signing in")
    disable.add_argument("email")
    disable.set_defaults(func=cmd_activate, active=False)

    enable = subcommands.add_parser("enable", help="let an account sign in again")
    enable.add_argument("email")
    enable.set_defaults(func=cmd_activate, active=True)

    check = subcommands.add_parser(
        "check", help="report what this deployment can and cannot do"
    )
    check.set_defaults(func=cmd_check)

    return parser


def main(argv: Optional[list[str]] = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
