"""The campaign execution engine.

FAB-07: campaigns stored leads and nothing ever dialled them.

These tests cover the gates that make the engine lawful and operable — calling
windows in the recipient's own timezone, suppression, pacing, credit — and the
caller-ID selection that is supposed to be evidence-based rather than fixed.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.models import (
    Call,
    CallOutcome,
    CallStatus,
    Campaign,
    CampaignLead,
    CampaignStatus,
    Customer,
    LeadStatus,
    PhoneNumber,
    Provider,
    Role,
    Suppression,
    SuppressionReason,
)
from app.services import dialer


@pytest.fixture
def setup(db, tenant_factory, user_factory):
    tenant = tenant_factory()
    owner = user_factory(tenant, Role.ADMIN)
    campaign = Campaign(
        tenant_id=tenant.id,
        name="Spring outreach",
        provider=Provider.SIGNALWIRE,
        status=CampaignStatus.RUNNING,
        created_by_user_id=owner.id,
        agent_prompt="You are a scheduling assistant.",
        calling_window_start=time(9, 0),
        calling_window_end=time(20, 0),
        calling_days=[1, 2, 3, 4, 5],
        default_timezone="Australia/Sydney",
        max_concurrent_calls=5,
        calls_per_minute=20,
        max_attempts=3,
    )
    db.add(campaign)
    db.flush()
    return tenant, owner, campaign


def _contact(db, tenant, *, e164="+61406511984", tz=None, external_id="C-1") -> Customer:
    customer = Customer(
        tenant_id=tenant.id,
        external_id=external_id,
        first_name="Marcus",
        last_name="Vance",
        phone_raw=e164,
        phone_e164=e164,
        timezone=tz,
    )
    db.add(customer)
    db.flush()
    return customer


def _number(db, tenant, *, e164, country, health=None, provider=Provider.SIGNALWIRE):
    number = PhoneNumber(
        tenant_id=tenant.id,
        provider=provider,
        phone_number=e164,
        country=country,
        health_score=health,
    )
    db.add(number)
    db.flush()
    return number


# ================================================== calling window (lawfulness)
def test_window_is_evaluated_in_the_contacts_timezone(db, setup):
    """9am Sydney is 11pm the previous day in London. The window must follow
    the recipient, not the operator."""
    tenant, _, campaign = setup
    sydney = _contact(db, tenant, tz="Australia/Sydney", external_id="C-SYD")
    london = _contact(db, tenant, tz="Europe/London", e164="+447400123456", external_id="C-LON")

    # 2026-09-16 00:30 UTC == 10:30 Sydney (inside) == 01:30 London (outside).
    moment = datetime(2026, 9, 16, 0, 30, tzinfo=timezone.utc)

    assert dialer.within_calling_window(campaign, sydney, now=moment)
    assert not dialer.within_calling_window(campaign, london, now=moment)


def test_timezone_is_derived_from_the_number_when_the_contact_has_none(db, setup):
    """An imported list has no timezone column; the number's numbering plan
    supplies one, rather than applying the operator's own hours."""
    tenant, _, campaign = setup
    au_contact = _contact(db, tenant, e164="+61406511984", tz=None)

    zone = dialer.contact_timezone(au_contact, campaign)
    assert "Australia" in str(zone)


def test_weekend_is_refused_when_not_in_calling_days(db, setup):
    tenant, _, campaign = setup
    contact = _contact(db, tenant, tz="Australia/Sydney")

    saturday = datetime(2026, 9, 19, 2, 0, tzinfo=timezone.utc)  # Sat 12:00 Sydney
    assert saturday.astimezone(ZoneInfo("Australia/Sydney")).isoweekday() == 6
    assert not dialer.within_calling_window(campaign, contact, now=saturday)


def test_next_opening_is_in_the_future_and_inside_the_window(db, setup):
    tenant, _, campaign = setup
    contact = _contact(db, tenant, tz="Australia/Sydney")
    night = datetime(2026, 9, 15, 14, 0, tzinfo=timezone.utc)  # 00:00 Sydney

    opening = dialer.next_window_opening(campaign, contact, now=night)

    assert opening > night
    assert dialer.within_calling_window(campaign, contact, now=opening)


@pytest.mark.asyncio
async def test_a_lead_outside_the_window_is_rescheduled_not_dialled(db, setup):
    tenant, _, campaign = setup
    contact = _contact(db, tenant, tz="Australia/Sydney")
    lead = CampaignLead(
        tenant_id=tenant.id, campaign_id=campaign.id, customer_id=contact.id
    )
    db.add(lead)
    db.flush()

    # Force the window shut regardless of when the suite runs. A one-minute
    # window on a day that is never allowed is shut at every instant; the
    # previous `calling_days = []` did *not* shut it — see the test below.
    campaign.calling_days = [_tomorrow_weekday()]
    campaign.calling_window_start = time(3, 0)
    campaign.calling_window_end = time(3, 1)
    db.flush()

    assert await dialer.dial_lead(db, lead=lead, campaign=campaign) is False
    assert lead.status is LeadStatus.PENDING
    assert lead.next_attempt_at is not None
    assert "calling hours" in lead.status_reason


def _tomorrow_weekday() -> int:
    """A weekday that is never today in the contact's own zone."""
    from datetime import datetime, timezone as _tz
    from zoneinfo import ZoneInfo

    today = datetime.now(_tz.utc).astimezone(ZoneInfo("Australia/Sydney")).isoweekday()
    return today % 7 + 1


@pytest.mark.asyncio
async def test_a_campaign_with_no_calling_days_calls_nobody(db, setup):
    """Clearing every day switched the campaign *on* for Monday to Friday.

    ``campaign.calling_days or [1, 2, 3, 4, 5]`` read "no days" and "never
    configured" as the same thing, so a campaign an operator had switched off
    in the interface kept calling people — an outbound dialer ringing outside
    the hours it was told to keep.
    """
    tenant, _, campaign = setup
    contact = _contact(db, tenant, tz="Australia/Sydney")
    lead = CampaignLead(
        tenant_id=tenant.id, campaign_id=campaign.id, customer_id=contact.id
    )
    db.add(lead)

    campaign.calling_days = []
    # Wide open in every other respect, so only the day list can stop it.
    campaign.calling_window_start = time(0, 0)
    campaign.calling_window_end = time(23, 59)
    db.flush()

    assert dialer.within_calling_window(campaign, contact) is False
    assert await dialer.dial_lead(db, lead=lead, campaign=campaign) is False
    assert lead.status is LeadStatus.PENDING
    assert "no calling days" in lead.status_reason
    # Re-checked tomorrow rather than never, so switching a day back on resumes.
    assert lead.next_attempt_at is not None


def test_days_never_configured_still_fall_back_to_weekdays(db, setup):
    """Null is not the same as empty: rows migrated from the old schema had no
    such column, and must keep the sensible default."""
    tenant, _, campaign = setup
    contact = _contact(db, tenant, tz="Australia/Sydney")

    campaign.calling_days = None
    assert dialer.calling_days(campaign) == list(dialer.DEFAULT_CALLING_DAYS)

    campaign.calling_days = []
    assert dialer.calling_days(campaign) == []


# ============================================================ suppression (DNC)
@pytest.mark.asyncio
async def test_a_suppressed_number_is_never_dialled(db, setup):
    tenant, _, campaign = setup
    contact = _contact(db, tenant)
    db.add(
        Suppression(
            tenant_id=tenant.id,
            phone_e164=contact.phone_e164,
            reason=SuppressionReason.DO_NOT_CALL,
        )
    )
    lead = CampaignLead(tenant_id=tenant.id, campaign_id=campaign.id, customer_id=contact.id)
    db.add(lead)
    db.flush()

    assert await dialer.dial_lead(db, lead=lead, campaign=campaign) is False
    assert lead.status is LeadStatus.SUPPRESSED
    assert db.query(Call).count() == 0


def test_suppression_is_scoped_to_the_tenant(db, tenant_factory):
    alpha, beta = tenant_factory(), tenant_factory()
    db.add(Suppression(tenant_id=alpha.id, phone_e164="+61406511984"))
    db.flush()

    assert dialer.is_suppressed(db, tenant_id=alpha.id, phone_e164="+61406511984")
    assert not dialer.is_suppressed(db, tenant_id=beta.id, phone_e164="+61406511984")


def test_an_expired_suppression_no_longer_blocks(db, tenant_factory):
    tenant = tenant_factory()
    db.add(
        Suppression(
            tenant_id=tenant.id,
            phone_e164="+61406511984",
            expires_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
    )
    db.flush()
    assert not dialer.is_suppressed(db, tenant_id=tenant.id, phone_e164="+61406511984")


@pytest.mark.asyncio
async def test_a_contact_without_a_valid_number_fails_rather_than_dialling(db, setup):
    tenant, _, campaign = setup
    contact = Customer(
        tenant_id=tenant.id,
        external_id="C-BAD",
        first_name="Bad",
        last_name="Number",
        phone_raw="not a phone",
        phone_e164=None,
    )
    db.add(contact)
    db.flush()
    lead = CampaignLead(tenant_id=tenant.id, campaign_id=campaign.id, customer_id=contact.id)
    db.add(lead)
    db.flush()

    assert await dialer.dial_lead(db, lead=lead, campaign=campaign) is False
    assert lead.status is LeadStatus.FAILED
    assert "no valid phone number" in lead.status_reason


# =============================================== caller-ID selection (evidence)
def test_local_presence_is_preferred(db, setup):
    tenant, _, _ = setup
    _number(db, tenant, e164="+12024909125", country="US", health=95)
    au = _number(db, tenant, e164="+61345178340", country="AU", health=70)

    chosen = dialer.select_caller_id(
        db, tenant_id=tenant.id, provider=Provider.SIGNALWIRE, destination="+61406511984"
    )
    assert chosen.id == au.id, "an AU destination should be called from an AU number"


def test_among_equals_the_healthier_number_wins(db, setup):
    tenant, _, _ = setup
    weak = _number(db, tenant, e164="+61345178001", country="AU", health=45)
    strong = _number(db, tenant, e164="+61345178002", country="AU", health=92)

    chosen = dialer.select_caller_id(
        db, tenant_id=tenant.id, provider=Provider.SIGNALWIRE, destination="+61406511984"
    )
    assert chosen.id == strong.id


def test_an_unscored_number_ranks_below_a_proven_one(db, setup):
    """A new number is unproven, not good."""
    tenant, _, _ = setup
    unscored = _number(db, tenant, e164="+61345178003", country="AU", health=None)
    proven = _number(db, tenant, e164="+61345178004", country="AU", health=90)

    chosen = dialer.select_caller_id(
        db, tenant_id=tenant.id, provider=Provider.SIGNALWIRE, destination="+61406511984"
    )
    assert chosen.id == proven.id


def test_unhealthy_numbers_are_excluded_entirely(db, setup):
    tenant, _, _ = setup
    _number(db, tenant, e164="+61345178005", country="AU", health=10)

    chosen = dialer.select_caller_id(
        db, tenant_id=tenant.id, provider=Provider.SIGNALWIRE, destination="+61406511984"
    )
    assert chosen is None, "a number below the health floor must not be used"


def test_spare_numbers_are_not_used_for_calls(db, setup):
    tenant, _, _ = setup
    spare = _number(db, tenant, e164="+61345178006", country="AU", health=99)
    spare.is_spare = True
    db.flush()

    assert (
        dialer.select_caller_id(
            db, tenant_id=tenant.id, provider=Provider.SIGNALWIRE, destination="+61406511984"
        )
        is None
    )


@pytest.mark.asyncio
async def test_no_caller_id_holds_the_lead_rather_than_dialling_from_nothing(db, setup):
    tenant, _, campaign = setup
    contact = _contact(db, tenant, tz="Australia/Sydney")
    lead = CampaignLead(tenant_id=tenant.id, campaign_id=campaign.id, customer_id=contact.id)
    db.add(lead)
    db.flush()
    # Hold the window open regardless of when the suite runs, so this test
    # exercises caller-ID selection rather than the clock.
    campaign.calling_days = list(range(1, 8))
    campaign.calling_window_start = time(0, 0)
    campaign.calling_window_end = time(23, 59)
    db.flush()

    assert await dialer.dial_lead(db, lead=lead, campaign=campaign) is False
    assert lead.status is LeadStatus.PENDING
    assert "caller ID" in lead.status_reason


# ========================================================================= pacing
def test_pacing_respects_concurrency(db, setup):
    tenant, _, campaign = setup
    contact = _contact(db, tenant)
    for index in range(3):
        db.add(
            Call(
                tenant_id=tenant.id,
                provider=Provider.SIGNALWIRE,
                provider_call_id=f"live-{index}",
                campaign_id=campaign.id,
                customer_id=contact.id,
                to_number=contact.phone_e164,
                status=CallStatus.IN_PROGRESS,
            )
        )
    db.flush()

    assert dialer.active_call_count(db, campaign.id) == 3
    assert dialer.pacing_allowance(db, campaign) == 2  # max_concurrent_calls is 5


def test_pacing_respects_calls_per_minute(db, setup):
    tenant, _, campaign = setup
    campaign.max_concurrent_calls = 100
    campaign.calls_per_minute = 5
    contact = _contact(db, tenant)
    for index in range(4):
        db.add(
            Call(
                tenant_id=tenant.id,
                provider=Provider.SIGNALWIRE,
                provider_call_id=f"recent-{index}",
                campaign_id=campaign.id,
                customer_id=contact.id,
                to_number=contact.phone_e164,
                status=CallStatus.COMPLETED,
            )
        )
    db.flush()

    assert dialer.pacing_allowance(db, campaign) == 1


def test_completed_calls_outside_the_minute_do_not_count_against_the_rate(db, setup):
    tenant, _, campaign = setup
    campaign.calls_per_minute = 5
    contact = _contact(db, tenant)
    old = Call(
        tenant_id=tenant.id,
        provider=Provider.SIGNALWIRE,
        provider_call_id="old-1",
        campaign_id=campaign.id,
        customer_id=contact.id,
        to_number=contact.phone_e164,
        status=CallStatus.COMPLETED,
    )
    db.add(old)
    db.flush()
    old.created_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    db.flush()

    assert dialer.calls_in_last_minute(db, campaign.id) == 0


# ================================================================= claiming
def test_only_running_campaigns_are_claimed_from(db, setup):
    """Nothing starts dialling because the service restarted."""
    tenant, _, campaign = setup
    contact = _contact(db, tenant)
    db.add(CampaignLead(tenant_id=tenant.id, campaign_id=campaign.id, customer_id=contact.id))
    db.flush()

    campaign.status = CampaignStatus.PAUSED
    db.flush()
    assert dialer.claim_leads(db, worker_id="w1", limit=10) == []

    campaign.status = CampaignStatus.RUNNING
    db.flush()
    assert len(dialer.claim_leads(db, worker_id="w1", limit=10)) == 1


def test_a_claimed_lead_is_not_claimed_again(db, setup):
    tenant, _, campaign = setup
    contact = _contact(db, tenant)
    db.add(CampaignLead(tenant_id=tenant.id, campaign_id=campaign.id, customer_id=contact.id))
    db.flush()

    first = dialer.claim_leads(db, worker_id="w1", limit=10)
    second = dialer.claim_leads(db, worker_id="w2", limit=10)

    assert len(first) == 1
    assert second == [], "a lead in flight must not be picked up by another worker"


def test_a_stale_claim_is_reclaimed(db, setup):
    """A crashed worker must not strand its leads forever."""
    tenant, _, campaign = setup
    contact = _contact(db, tenant)
    lead = CampaignLead(tenant_id=tenant.id, campaign_id=campaign.id, customer_id=contact.id)
    db.add(lead)
    db.flush()

    dialer.claim_leads(db, worker_id="crashed", limit=10)
    lead.claimed_at = datetime.now(timezone.utc) - timedelta(
        seconds=dialer.CLAIM_LEASE_SECONDS + 60
    )
    lead.status = LeadStatus.DIALING
    db.flush()

    reclaimed = dialer.claim_leads(db, worker_id="healthy", limit=10)
    assert len(reclaimed) == 1
    assert reclaimed[0].claimed_by == "healthy"


def test_leads_scheduled_for_the_future_are_not_claimed(db, setup):
    tenant, _, campaign = setup
    contact = _contact(db, tenant)
    db.add(
        CampaignLead(
            tenant_id=tenant.id,
            campaign_id=campaign.id,
            customer_id=contact.id,
            next_attempt_at=datetime.now(timezone.utc) + timedelta(hours=2),
        )
    )
    db.flush()

    assert dialer.claim_leads(db, worker_id="w1", limit=10) == []


def test_terminal_leads_are_never_reclaimed(db, setup):
    tenant, _, campaign = setup
    for index, status in enumerate(
        (LeadStatus.COMPLETED, LeadStatus.SUPPRESSED, LeadStatus.EXHAUSTED, LeadStatus.CANCELLED)
    ):
        contact = _contact(db, tenant, external_id=f"C-{index}", e164=f"+6140651198{index}")
        db.add(
            CampaignLead(
                tenant_id=tenant.id,
                campaign_id=campaign.id,
                customer_id=contact.id,
                status=status,
            )
        )
    db.flush()

    assert dialer.claim_leads(db, worker_id="w1", limit=10) == []


# =============================== caller-ID rotation on a bought-in trunk
def test_a_vapi_campaign_rotates_between_bridged_numbers(db, setup):
    """Vapi campaigns used to skip caller-ID selection entirely and always dial
    from one organisation-wide number, so the reputation engine had nothing to
    act on. A number bridged to Vapi over a carrier's trunk is a real caller ID
    and must be chosen like any other — whichever carrier sold it.
    """
    from app.models import NumberStatus, PhoneNumber

    tenant, _, campaign = setup
    campaign.provider = Provider.VAPI

    healthy = PhoneNumber(
        tenant_id=tenant.id,
        provider=Provider.CRAZYTEL,
        phone_number="+61283193000",
        country="AU",
        status=NumberStatus.ACTIVE,
        voice_engine_number_id="vapi-number-1",
    )
    # Same organisation, same carrier, but never bridged: the engine cannot
    # reach it, so it must never be offered as a caller ID.
    unbridged = PhoneNumber(
        tenant_id=tenant.id,
        provider=Provider.CRAZYTEL,
        phone_number="+61283193001",
        country="AU",
        status=NumberStatus.ACTIVE,
    )
    db.add_all([healthy, unbridged])
    db.flush()

    chosen = dialer.select_caller_id(
        db, tenant_id=tenant.id, destination="+61406511984", bridged_only=True
    )
    assert chosen is not None
    assert chosen.phone_number == "+61283193000"

    # And the engine is addressed by that number's own identifier, so the
    # rotation actually decides what the recipient sees.
    assert dialer.provider_number_id(db, campaign, chosen) == "vapi-number-1"


def test_a_vapi_campaign_without_bridged_numbers_keeps_the_organisation_setting(
    db, setup
):
    """Organisations using numbers Vapi itself owns are unaffected."""
    from app.models import TenantSettings

    tenant, _, campaign = setup
    campaign.provider = Provider.VAPI
    db.add(TenantSettings(tenant_id=tenant.id, vapi_phone_number_id="vapi-owned-1"))
    db.flush()

    assert (
        dialer.select_caller_id(
            db, tenant_id=tenant.id, destination="+61406511984", bridged_only=True
        )
        is None
    )
    assert dialer.provider_number_id(db, campaign, None) == "vapi-owned-1"


# ================================================= who the AI may dial from
def test_a_persons_number_is_never_dialled_by_a_campaign(db, setup):
    """A customer rung by the AI from the number they then call back to reach
    a person is the confusion this prevents. Previously every active number
    was in the pool, an agent's softphone number included."""
    from app.models import NumberAssignment

    tenant, owner, _ = setup
    theirs = _number(db, tenant, e164="+61283193000", country="AU")
    theirs.assigned_to_user_id = owner.id
    theirs.assignment_type = NumberAssignment.AGENT.value
    db.flush()

    assert dialer.select_caller_id(
        db, tenant_id=tenant.id, provider=Provider.SIGNALWIRE, destination="+61406511984"
    ) is None


def test_ai_assigned_and_unassigned_numbers_are_the_pool(db, setup):
    from app.models import NumberAssignment

    tenant, _, _ = setup
    pool = _number(db, tenant, e164="+61283193001", country="AU")
    pool.assignment_type = NumberAssignment.AI.value
    unassigned = _number(db, tenant, e164="+61283193002", country="AU")
    db.flush()

    chosen = {
        dialer.select_caller_id(
            db, tenant_id=tenant.id, provider=Provider.SIGNALWIRE, destination="+61406511984"
        ).id
    }
    assert chosen <= {pool.id, unassigned.id}
