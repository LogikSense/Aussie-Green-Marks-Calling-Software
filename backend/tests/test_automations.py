"""Rules: when an event happens, if conditions hold, do one thing.

What is worth holding: a rule fires on its event and only when every condition
holds; each action does what the product does by hand and nothing more; a
failing rule never takes the business operation down; and every offer is in
the run log with a reason.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.core.errors import ValidationError
from app.models import (
    AutomationAction,
    AutomationRule,
    AutomationRun,
    AutomationRunOutcome,
    Call,
    CallDirection,
    CallStatus,
    Campaign,
    CampaignLead,
    CampaignStatus,
    Customer,
    Provider,
    Role,
    Suppression,
    TenantSettings,
    WebhookDelivery,
    WebhookEvent,
)
from app.providers.base import CallSnapshot
from app.schemas.models import RuleCondition
from app.services import automations, billing, calls as call_service, events


@pytest.fixture
def org(db, tenant_factory, user_factory, monkeypatch):
    monkeypatch.setattr("app.workers.dialer.request_pass", lambda: False)
    tenant = tenant_factory()
    owner = user_factory(tenant, Role.ADMIN)
    billing.get_or_create_wallet(db, tenant_id=tenant.id, user_id=owner.id)
    contact = Customer(
        tenant_id=tenant.id, external_id="C-1", first_name="Marcus", last_name="Vance",
        phone_raw="+61406511984", phone_e164="+61406511984", status="new",
    )
    follow_up = Campaign(
        tenant_id=tenant.id, name="Follow-up", provider=Provider.SIGNALWIRE,
        status=CampaignStatus.PAUSED, agent_prompt="x", created_by_user_id=owner.id,
    )
    db.add_all([contact, follow_up])
    db.flush()
    return {"tenant": tenant, "owner": owner, "contact": contact, "follow_up": follow_up}


def _rule(db, org, *, event=WebhookEvent.CALL_COMPLETED, conditions=(), action=AutomationAction.ADD_TO_CAMPAIGN, params=None, name="Voicemail → follow-up"):
    rule = AutomationRule(
        tenant_id=org["tenant"].id, name=name, enabled=True, event=event,
        conditions=list(conditions), action=action,
        action_params=params if params is not None else {"campaign_id": org["follow_up"].id},
        created_by_user_id=org["owner"].id,
    )
    db.add(rule)
    db.flush()
    return rule


def _finish_call(db, org, *, reason="voicemail", duration=0):
    call = Call(
        tenant_id=org["tenant"].id, provider=Provider.SIGNALWIRE, provider_call_id=f"auto-{reason}-{duration}",
        direction=CallDirection.OUTBOUND, customer_id=org["contact"].id, to_number="+61406511984",
        status=CallStatus.IN_PROGRESS, started_at=datetime.now(timezone.utc),
    )
    db.add(call)
    db.flush()
    call_service.apply_snapshot(
        db, call=call,
        snapshot=CallSnapshot(provider_call_id=call.provider_call_id, status=CallStatus.COMPLETED,
                              ended_reason=reason, duration_seconds=duration, ended_at=datetime.now(timezone.utc)),
    )
    return call


# ================================================================ conditions
@pytest.mark.parametrize(
    "condition, data, expected",
    [
        ({"field": "outcome", "op": "eq", "value": "voicemail"}, {"outcome": "voicemail"}, True),
        ({"field": "outcome", "op": "eq", "value": "Voicemail"}, {"outcome": "voicemail"}, True),
        ({"field": "outcome", "op": "eq", "value": "busy"}, {"outcome": "voicemail"}, False),
        ({"field": "outcome", "op": "in", "value": ["voicemail", "no_answer"]}, {"outcome": "no_answer"}, True),
        ({"field": "duration_seconds", "op": "gte", "value": 30}, {"duration_seconds": 45}, True),
        ({"field": "duration_seconds", "op": "lt", "value": 30}, {"duration_seconds": 45}, False),
        ({"field": "summary", "op": "contains", "value": "quote"}, {"summary": "Asked for a QUOTE."}, True),
        ({"field": "campaign_id", "op": "exists"}, {"campaign_id": 3}, True),
        ({"field": "campaign_id", "op": "exists"}, {"campaign_id": None}, False),
        ({"field": "campaign_id", "op": "not_exists"}, {}, True),
        ({"field": "progress.total_leads", "op": "gt", "value": 0}, {"progress": {"total_leads": 5}}, True),
        ({"field": "missing", "op": "eq", "value": 1}, {}, False),
    ],
)
def test_a_condition_holds_or_says_why(condition, data, expected):
    ok, why = automations.holds(RuleCondition(**condition), data)
    assert ok is expected
    if not ok:
        assert why


def test_operator_shapes_are_checked_when_the_rule_is_written():
    with pytest.raises(ValueError, match="needs a list"):
        RuleCondition(field="outcome", op="in", value="voicemail")
    with pytest.raises(ValueError, match="needs a number"):
        RuleCondition(field="duration_seconds", op="gt", value="30")
    with pytest.raises(ValueError, match="takes no value"):
        RuleCondition(field="outcome", op="exists", value="x")
    with pytest.raises(ValueError, match="Unknown operator"):
        RuleCondition(field="outcome", op="like", value="x")


# ================================================================== catalogue
def test_the_fields_a_rule_may_test_come_from_the_event_schema():
    by_event = {item["event"]: item for item in automations.catalogue()}
    call_fields = {f["path"] for f in by_event[WebhookEvent.CALL_COMPLETED]["fields"]}
    assert {"outcome", "duration_seconds", "customer_id", "direction"} <= call_fields
    # Nested schemas one level deep: a campaign's progress figures.
    campaign_fields = {f["path"] for f in by_event[WebhookEvent.CAMPAIGN_COMPLETED]["fields"]}
    assert "progress.total_leads" in campaign_fields
    # Actions fit the event: a wallet event names no contact.
    assert AutomationAction.ADD_TO_CAMPAIGN in by_event[WebhookEvent.CALL_COMPLETED]["actions"]
    assert by_event[WebhookEvent.WALLET_LOW]["actions"] == [AutomationAction.SEND_WEBHOOK]
    assert WebhookEvent.WEBHOOK_TEST not in by_event


# =================================================================== actions
def test_voicemail_twice_moves_the_contact_to_the_follow_up_campaign(db, org):
    """The rule the whole feature exists for, end to end through a real call."""
    _rule(db, org, conditions=[{"field": "outcome", "op": "eq", "value": "voicemail"}])

    _finish_call(db, org, reason="voicemail")

    lead = db.query(CampaignLead).filter(CampaignLead.campaign_id == org["follow_up"].id).one()
    assert lead.customer_id == org["contact"].id
    (run,) = db.query(AutomationRun).all()
    assert run.outcome is AutomationRunOutcome.APPLIED
    assert "Follow-up" in run.detail

    # A second voicemail does not add them twice.
    _finish_call(db, org, reason="voicemail", duration=1)
    assert db.query(CampaignLead).filter(CampaignLead.campaign_id == org["follow_up"].id).count() == 1
    assert db.query(AutomationRun).filter(AutomationRun.detail.like("Already in%")).count() == 1


def test_a_call_that_does_not_match_is_skipped_with_the_reason(db, org):
    _rule(db, org, conditions=[{"field": "outcome", "op": "eq", "value": "voicemail"}])
    _finish_call(db, org, reason="customer-ended-call", duration=60)

    assert db.query(CampaignLead).count() == 0
    (run,) = db.query(AutomationRun).all()
    assert run.outcome is AutomationRunOutcome.SKIPPED
    assert "outcome is 'answered_human'" in run.detail


def test_set_status_and_do_not_call_act_on_the_contact(db, org):
    _rule(db, org, action=AutomationAction.SET_CONTACT_STATUS, params={"status": "left voicemail"}, name="status")
    _rule(db, org, conditions=[{"field": "outcome", "op": "eq", "value": "rejected"}],
          action=AutomationAction.ADD_TO_DO_NOT_CALL, params={"reason": "opt_out"}, name="dnc")

    _finish_call(db, org, reason="customer-did-not-give-microphone-permission")

    db.refresh(org["contact"])
    assert org["contact"].status == "left voicemail"
    (suppression,) = db.query(Suppression).all()
    assert suppression.phone_e164 == "+61406511984"
    assert suppression.reason.value == "opt_out"


def test_send_webhook_delivers_an_event_the_organisation_did_not_subscribe_to(db, org):
    db.add(TenantSettings(tenant_id=org["tenant"].id, webhook_url="https://crm.example.com/h", webhook_events=["wallet.low"]))
    db.flush()
    _rule(db, org, action=AutomationAction.SEND_WEBHOOK, params={}, name="forward")

    _finish_call(db, org, reason="voicemail")

    (delivery,) = db.query(WebhookDelivery).all()
    assert delivery.event is WebhookEvent.CALL_COMPLETED


def test_a_disabled_rule_is_not_offered_the_event(db, org):
    rule = _rule(db, org)
    rule.enabled = False
    db.flush()
    _finish_call(db, org, reason="voicemail")
    assert db.query(AutomationRun).count() == 0


def test_a_rule_that_fails_does_not_take_the_call_down(db, org):
    """The campaign vanished after the rule was written. The call still
    finalises; the run says why the rule could not act."""
    rule = _rule(db, org)
    rule.action_params = {"campaign_id": 999_999}
    db.flush()

    call = _finish_call(db, org, reason="voicemail")

    assert call.billed_at is not None, "the business operation completed"
    (run,) = db.query(AutomationRun).all()
    assert run.outcome is AutomationRunOutcome.FAILED
    assert "no longer exists" in run.detail


def test_rules_never_cross_organisations(db, org, tenant_factory, user_factory):
    """A rule pointing at another organisation's campaign is refused when
    written, and a contact from elsewhere is never acted on."""
    other = tenant_factory()
    other_campaign = Campaign(tenant_id=other.id, name="Theirs", provider=Provider.SIGNALWIRE, status=CampaignStatus.PAUSED, agent_prompt="x")
    db.add(other_campaign)
    db.flush()
    with pytest.raises(ValidationError, match="your organisation"):
        automations.validate_params(
            db, tenant_id=org["tenant"].id, event=WebhookEvent.CALL_COMPLETED,
            action=AutomationAction.ADD_TO_CAMPAIGN, params={"campaign_id": other_campaign.id},
        )


def test_a_contact_action_needs_an_event_that_names_a_contact(db, org):
    with pytest.raises(ValidationError, match="does not name a contact"):
        automations.validate_params(
            db, tenant_id=org["tenant"].id, event=WebhookEvent.WALLET_LOW,
            action=AutomationAction.ADD_TO_CAMPAIGN, params={"campaign_id": org["follow_up"].id},
        )


def test_the_rule_limit_holds(db, org, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "automation_max_rules_per_tenant", 2)
    _rule(db, org, name="one")
    _rule(db, org, name="two")
    with pytest.raises(ValidationError, match="already has 2 rules"):
        automations.enforce_limit(db, org["tenant"].id)


def test_a_rule_cannot_trigger_a_rule(db, org):
    """send_webhook re-emits the event for delivery; that re-emission must not
    be offered to the rules again, or a forwarding rule would run for ever."""
    _rule(db, org, action=AutomationAction.SEND_WEBHOOK, params={}, name="forward")
    db.add(TenantSettings(tenant_id=org["tenant"].id, webhook_url="https://crm.example.com/h", webhook_events=[]))
    db.flush()

    _finish_call(db, org, reason="voicemail")

    assert db.query(AutomationRun).count() == 1
    assert db.query(WebhookDelivery).count() == 1
