"""Putting contacts into a campaign.

One implementation, used by the route an operator clicks and by a rule that
fires on an event. Contacts whose number could not be parsed are reported
rather than added: a lead the dialer can never call is not progress.
"""
from __future__ import annotations

from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.calling import Campaign, CampaignLead
from app.models.crm import Customer
from app.models.enums import LeadStatus
from app.schemas.models import AddLeadsResult


def add_contacts(db: Session, *, campaign: Campaign, customers: Iterable[Customer]) -> AddLeadsResult:
    existing = {
        lead_customer_id
        for (lead_customer_id,) in db.execute(
            select(CampaignLead.customer_id).where(CampaignLead.campaign_id == campaign.id)
        ).all()
    }

    added = already = unreachable = 0
    for customer in customers:
        if customer.tenant_id != campaign.tenant_id:
            # Never silently cross an organisation; the caller scoped wrongly.
            raise ValueError("Contact and campaign belong to different organisations.")
        if customer.id in existing:
            already += 1
            continue
        if not customer.phone_e164:
            unreachable += 1
            continue
        db.add(
            CampaignLead(
                tenant_id=campaign.tenant_id,
                campaign_id=campaign.id,
                customer_id=customer.id,
                status=LeadStatus.PENDING,
            )
        )
        existing.add(customer.id)
        added += 1

    db.flush()
    return AddLeadsResult(added=added, already_present=already, skipped_unreachable=unreachable)
