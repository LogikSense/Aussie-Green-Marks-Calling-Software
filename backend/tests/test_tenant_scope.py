"""Tenant isolation and role enforcement.

SEC-01 in the audit: every list endpoint was global and ``User.role`` was never
read. These tests assert the structural guarantees that replace it — a scoped
query cannot see another tenant, a cross-tenant fetch is indistinguishable from
a missing row, and a role gate rejects the roles below it.
"""
from __future__ import annotations

import pytest

from app.core.errors import NotFoundError, PermissionDeniedError
from app.core.deps import TenantScope
from app.models import Campaign, Customer, Provider, Role


class _Request:
    """Minimal stand-in; TenantScope only reads ``client`` for audit metadata."""

    client = None


def _scope(db, user) -> TenantScope:
    return TenantScope(db=db, user=user, request=_Request())


@pytest.fixture
def two_tenants(db, tenant_factory, user_factory):
    alpha, beta = tenant_factory("Alpha"), tenant_factory("Beta")
    alpha_user = user_factory(alpha, Role.AGENT)
    beta_user = user_factory(beta, Role.AGENT)

    for tenant, external_id in ((alpha, "A-1"), (beta, "B-1")):
        db.add(
            Customer(
                tenant_id=tenant.id,
                external_id=external_id,
                first_name="Test",
                last_name="Contact",
                phone_raw="+61406511984",
                phone_e164="+61406511984",
            )
        )
    db.add(Campaign(tenant_id=alpha.id, name="Alpha campaign", provider=Provider.VAPI))
    db.add(Campaign(tenant_id=beta.id, name="Beta campaign", provider=Provider.VAPI))
    db.flush()
    return alpha_user, beta_user


def test_scoped_query_returns_only_the_callers_tenant(db, two_tenants):
    alpha_user, beta_user = two_tenants

    alpha_contacts = db.execute(_scope(db, alpha_user).query(Customer)).scalars().all()
    beta_contacts = db.execute(_scope(db, beta_user).query(Customer)).scalars().all()

    assert [c.external_id for c in alpha_contacts] == ["A-1"]
    assert [c.external_id for c in beta_contacts] == ["B-1"]


def test_cross_tenant_fetch_reports_not_found_not_forbidden(db, two_tenants):
    """A "forbidden" response would confirm the record exists in another tenant."""
    alpha_user, beta_user = two_tenants
    beta_campaign = db.execute(_scope(db, beta_user).query(Campaign)).scalars().one()

    with pytest.raises(NotFoundError):
        _scope(db, alpha_user).get(Campaign, beta_campaign.id)


def test_find_returns_none_across_tenants(db, two_tenants):
    alpha_user, beta_user = two_tenants
    beta_campaign = db.execute(_scope(db, beta_user).query(Campaign)).scalars().one()
    assert _scope(db, alpha_user).find(Campaign, beta_campaign.id) is None
    assert _scope(db, beta_user).find(Campaign, beta_campaign.id) is not None


def test_add_stamps_the_callers_tenant_over_any_supplied_value(db, two_tenants):
    """A caller must not be able to write into another tenant by sending its id."""
    alpha_user, beta_user = two_tenants
    scope = _scope(db, alpha_user)

    smuggled = Campaign(
        tenant_id=beta_user.tenant_id, name="Smuggled", provider=Provider.VAPI
    )
    scope.add(smuggled)
    db.flush()

    assert smuggled.tenant_id == alpha_user.tenant_id


def test_query_on_a_model_without_tenant_id_is_a_programming_error(db, two_tenants):
    from app.models import RefreshToken

    alpha_user, _ = two_tenants
    with pytest.raises(TypeError):
        _scope(db, alpha_user).query(RefreshToken)


# ------------------------------------------------------------ role hierarchy
@pytest.mark.parametrize(
    ("actor", "required", "allowed"),
    [
        (Role.AGENT, Role.AGENT, True),
        (Role.AGENT, Role.SUPERVISOR, False),
        (Role.AGENT, Role.ADMIN, False),
        (Role.SUPERVISOR, Role.AGENT, True),
        (Role.SUPERVISOR, Role.SUPERVISOR, True),
        (Role.SUPERVISOR, Role.ADMIN, False),
        (Role.ADMIN, Role.AGENT, True),
        (Role.ADMIN, Role.SUPERVISOR, True),
        (Role.ADMIN, Role.ADMIN, True),
    ],
)
def test_role_gate(db, tenant_factory, user_factory, actor, required, allowed):
    user = user_factory(tenant_factory(), actor)
    scope = _scope(db, user)

    assert scope.has_role(required) is allowed
    if allowed:
        scope.require(required)
    else:
        with pytest.raises(PermissionDeniedError):
            scope.require(required)


def test_an_agent_cannot_reach_supervisor_actions(db, tenant_factory, user_factory):
    """The concrete regression: supervisor monitoring was open to every user."""
    agent = user_factory(tenant_factory(), Role.AGENT)
    with pytest.raises(PermissionDeniedError):
        _scope(db, agent).require(Role.SUPERVISOR)


def test_require_self_or_role_allows_acting_on_your_own_record(db, tenant_factory, user_factory):
    from app.core.deps import require_self_or_role

    tenant = tenant_factory()
    agent = user_factory(tenant, Role.AGENT)
    other = user_factory(tenant, Role.AGENT)
    scope = _scope(db, agent)

    require_self_or_role(scope, agent.id, Role.ADMIN)  # own record: permitted

    with pytest.raises(PermissionDeniedError):
        require_self_or_role(scope, other.id, Role.ADMIN)
