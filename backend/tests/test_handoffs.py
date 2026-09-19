"""Handing a live call to a person.

The client's people sit on their own PBX. The agent qualifies the caller and,
when the conversation warrants it, hands the call to an extension or a queue
there. What is worth protecting:

* a destination is exactly what the operator saved — no parameters, no
  headers, nothing a model could be talked into adding;
* each engine is asked to do only what it can — SignalWire cannot brief the
  person first, and a warm destination is refused for it when saved, not
  downgraded on the call;
* what reaches the engine is what was saved, all the way through the dial;
* when the agent does hand off, the platform records where, without inventing
  a person who made the decision.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

import pytest

from app.core.errors import ValidationError
from app.models import (
    Call,
    CallStatus,
    CallTransferLog,
    Campaign,
    CampaignStatus,
    Customer,
    Provider,
    Role,
    TenantSettings,
    TransferStatus,
    TransferType,
)
from app.providers import markup
from app.providers.base import AgentHandoff, HandoffDestination, HandoffSpec, ProviderCredentials
from app.providers.vapi import VapiProvider, _handoff_tool_payload
from app.schemas.models import HandoffSettings, TransferRequest, validate_sip_uri
from app.services import handoffs as handoff_service, supervision

SALES = {
    "label": "Sales team",
    "target": "sip:sales@pbx.example.com",
    "description": "The caller asks about pricing or wants to buy.",
}
MANAGER = {
    "label": "Duty manager",
    "target": "+61406511984",
    "description": "The caller is upset and asks for a manager.",
    "warm": True,
}


# ==================================================================== shape
@pytest.mark.parametrize(
    "target",
    [
        "sip:2001@pbx.example.com;transport=tcp",  # parameters
        "sip:2001@pbx.example.com?X-Header=1",  # embedded headers
        "sip:2001@192.168.1.10",  # unreachable from a cloud engine
        "sip:2001@127.0.0.1",
        "sip:2001@localhost",  # not a public name
        "sip:@pbx.example.com",
        "sip:2001@pbx.example.com:70000",
        "sip:2001 @pbx.example.com",
    ],
)
def test_a_destination_that_a_cloud_engine_cannot_or_should_not_dial_is_refused(target):
    with pytest.raises(ValueError):
        validate_sip_uri(target)


def test_a_plain_sip_address_is_normalised():
    assert validate_sip_uri("SIP:Sales@PBX.Example.com:5060") == "sip:Sales@pbx.example.com:5060"


def test_a_public_ip_is_accepted():
    assert validate_sip_uri("sip:queue@13.54.10.2") == "sip:queue@13.54.10.2"


def test_a_phone_number_destination_is_normalised_to_e164():
    settings = HandoffSettings(destinations=[{**MANAGER, "target": "+61 406 511 984"}])
    assert settings.destinations[0].target == "+61406511984"


def test_two_destinations_cannot_share_a_name():
    """The model chooses a destination by its name."""
    with pytest.raises(ValueError, match="both called"):
        HandoffSettings(destinations=[SALES, {**MANAGER, "label": "sales team"}])


def test_an_operator_transfer_names_exactly_one_target():
    with pytest.raises(ValueError, match="exactly one"):
        TransferRequest(call_id=1, target_phone="+61406511984", target_sip_uri="sip:1@a.co")
    with pytest.raises(ValueError, match="exactly one"):
        TransferRequest(call_id=1)


# ======================================================= per-engine ability
def test_the_engines_disagree_about_warm_handoffs_and_say_so():
    assert handoff_service.supports_warm_handoff(Provider.VAPI) is True
    assert handoff_service.supports_warm_handoff(Provider.SIGNALWIRE) is False


def test_a_warm_destination_is_refused_for_an_engine_that_cannot_brief():
    with pytest.raises(ValidationError) as raised:
        handoff_service.validate(
            provider=Provider.SIGNALWIRE, choice=HandoffSettings(destinations=[SALES, MANAGER])
        )
    assert "Duty manager" in str(raised.value)
    assert "Vapi" in str(raised.value)


def test_the_same_destinations_are_accepted_for_vapi():
    handoff_service.validate(
        provider=Provider.VAPI, choice=HandoffSettings(destinations=[SALES, MANAGER])
    )


# ================================================================ rendering
def _spec(*items: dict) -> HandoffSpec:
    parsed = HandoffSettings(destinations=list(items))
    return HandoffSpec(
        destinations=tuple(
            HandoffDestination(
                label=i.label, target=i.target, description=i.description, warm=i.warm, message=i.message
            )
            for i in parsed.destinations
        )
    )


def test_vapi_renders_a_transfer_tool_with_one_destination_each():
    body = _handoff_tool_payload(_spec(SALES, MANAGER))

    sip, number = body["destinations"]
    assert sip == {
        "type": "sip",
        "sipUri": "sip:sales@pbx.example.com",
        "description": "Sales team: The caller asks about pricing or wants to buy.",
        "message": "One moment, I'll put you through to Sales team.",
        "transferPlan": {"mode": "blind-transfer"},
    }
    assert number["type"] == "number"
    assert number["number"] == "+61406511984"
    # Warm asks the engine to summarise the conversation to whoever answers.
    assert number["transferPlan"] == {
        "mode": "warm-transfer-say-summary",
        "summaryPlan": {"enabled": True},
    }


def test_signalwire_renders_one_function_per_destination_carrying_its_own_transfer():
    """A single function with a destination *parameter* would need the model to
    reproduce a SIP address verbatim, which models do not do reliably. One
    function per destination means the model picks a name and the address is
    ours — exactly what was saved."""
    document = markup.swml_ai_agent("Talk.", answer_first=False, handoff=_spec(SALES))
    ai = next(step["ai"] for step in document["sections"]["main"] if "ai" in step)

    (function,) = ai["SWAIG"]["functions"]
    assert function["function"] == "hand_off_to_sales_team"
    assert function["description"] == SALES["description"]
    assert function["parameters"] == {"type": "object", "properties": {}}
    actions = function["data_map"]["output"]["action"]
    assert actions[0]["SWML"]["sections"]["main"] == [
        {"connect": {"to": "sip:sales@pbx.example.com"}}
    ]
    assert actions[1] == {"stop": True}


def test_a_document_without_a_handoff_has_no_functions():
    document = markup.swml_ai_agent("Talk.", answer_first=False)
    ai = next(step["ai"] for step in document["sections"]["main"] if "ai" in step)
    assert "SWAIG" not in ai


def test_twilio_dials_a_sip_address_as_an_element_not_a_string():
    xml = markup.VoiceResponse().dial_sip("sip:2001@pbx.example.com", caller_id="+61345178340").to_xml()
    assert "<Sip>sip:2001@pbx.example.com</Sip>" in xml
    assert 'callerId="+61345178340"' in xml


def test_twilio_refuses_a_sip_address_with_parameters_at_the_markup_boundary():
    with pytest.raises(ValidationError):
        markup.VoiceResponse().dial_sip("sip:2001@pbx.example.com;transport=tcp")


# ================================================================ resolution
@pytest.fixture
def tenant(db, tenant_factory, user_factory):
    tenant = tenant_factory()
    user_factory(tenant, Role.ADMIN)
    return tenant


def _campaign(db, tenant, *, provider=Provider.SIGNALWIRE, handoff=None, agent_id=None) -> Campaign:
    campaign = Campaign(
        tenant_id=tenant.id,
        name=f"Campaign {provider.value}",
        provider=provider,
        status=CampaignStatus.DRAFT,
        agent_prompt="Hello.",
        voice_agent_id=agent_id,
        handoff_settings=handoff,
    )
    db.add(campaign)
    db.flush()
    return campaign


def test_a_campaigns_destinations_win_over_the_organisation_default(db, tenant):
    db.add(TenantSettings(tenant_id=tenant.id, handoff_settings={"destinations": [MANAGER]}))
    campaign = _campaign(db, tenant, handoff={"destinations": [SALES]})
    db.flush()

    resolved = handoff_service.resolve(db, campaign)
    assert [d.label for d in resolved.destinations] == ["Sales team"]


def test_a_campaign_without_its_own_inherits_the_organisation_default(db, tenant):
    db.add(TenantSettings(tenant_id=tenant.id, handoff_settings={"destinations": [MANAGER]}))
    campaign = _campaign(db, tenant)
    db.flush()

    resolved = handoff_service.resolve(db, campaign)
    assert [d.label for d in resolved.destinations] == ["Duty manager"]
    assert resolved.destinations[0].warm is True


def test_no_destinations_anywhere_means_the_agent_cannot_hand_off(db, tenant):
    assert handoff_service.resolve(db, _campaign(db, tenant)) is None


def test_an_unreadable_document_costs_the_handoff_not_the_dial(db, tenant):
    campaign = _campaign(db, tenant, handoff={"destinations": [{"label": "x"}]})
    assert handoff_service.resolve(db, campaign) is None


def test_the_dialer_carries_the_handoff_into_the_agent_spec(db, tenant):
    from app.services import dialer

    campaign = _campaign(db, tenant, handoff={"destinations": [SALES]})
    spec = dialer.resolve_agent(db, campaign)
    assert spec.handoff is not None
    assert spec.handoff.destinations[0].target == "sip:sales@pbx.example.com"


# ===================================================== keeping Vapi in step
class StubVapi:
    """Records the tool and assistant operations the sync performs."""

    def __init__(self, *, existing_tool_ids=()):
        self.tools: dict[str, dict] = {}
        self.assistant_tool_ids = list(existing_tool_ids)
        self.counter = 0

    async def ensure_handoff_tool(self, handoff, *, tool_id=None):
        if tool_id and tool_id in self.tools:
            self.tools[tool_id] = _handoff_tool_payload(handoff)
            return tool_id
        self.counter += 1
        new_id = f"tool-{self.counter}"
        self.tools[new_id] = _handoff_tool_payload(handoff)
        return new_id

    async def attach_tool(self, assistant_id, tool_id):
        if tool_id in self.assistant_tool_ids:
            return False
        self.assistant_tool_ids.append(tool_id)
        return True

    async def detach_tool(self, assistant_id, tool_id):
        if tool_id not in self.assistant_tool_ids:
            return False
        self.assistant_tool_ids.remove(tool_id)
        return True


@pytest.fixture
def vapi(monkeypatch):
    stub = StubVapi(existing_tool_ids=["their-own-tool"])
    monkeypatch.setattr(handoff_service, "get_voice_provider", lambda db, tenant_id, provider: stub)
    return stub


@pytest.mark.asyncio
async def test_saving_a_vapi_campaign_attaches_one_tool_and_updates_it_in_place(db, tenant, vapi):
    campaign = _campaign(db, tenant, provider=Provider.VAPI, handoff={"destinations": [SALES]}, agent_id="asst-1")

    first = await handoff_service.sync_engine(db, campaign)
    campaign.handoff_settings = {"destinations": [SALES, MANAGER]}
    second = await handoff_service.sync_engine(db, campaign)

    assert first == second == campaign.handoff_tool_id
    assert len(vapi.tools) == 1, "a change updates the tool, it does not mint another"
    assert len(vapi.tools[first]["destinations"]) == 2
    # The assistant's own tools are preserved, not replaced.
    assert vapi.assistant_tool_ids == ["their-own-tool", first]


@pytest.mark.asyncio
async def test_clearing_the_destinations_detaches_the_tool_but_remembers_it(db, tenant, vapi):
    campaign = _campaign(db, tenant, provider=Provider.VAPI, handoff={"destinations": [SALES]}, agent_id="asst-1")
    tool_id = await handoff_service.sync_engine(db, campaign)

    campaign.handoff_settings = None
    await handoff_service.sync_engine(db, campaign)

    assert vapi.assistant_tool_ids == ["their-own-tool"]
    assert campaign.handoff_tool_id == tool_id


@pytest.mark.asyncio
async def test_a_campaign_inheriting_the_default_uses_the_organisations_tool(db, tenant, vapi):
    settings = TenantSettings(
        tenant_id=tenant.id, vapi_assistant_id="asst-org", handoff_settings={"destinations": [MANAGER]}
    )
    db.add(settings)
    campaign = _campaign(db, tenant, provider=Provider.VAPI)
    db.flush()

    tool_id = await handoff_service.sync_engine(db, campaign)

    assert settings.handoff_tool_id == tool_id
    assert campaign.handoff_tool_id is None


@pytest.mark.asyncio
async def test_signalwire_needs_nothing_ahead_of_time(db, tenant, vapi):
    campaign = _campaign(db, tenant, provider=Provider.SIGNALWIRE, handoff={"destinations": [SALES]})
    assert await handoff_service.sync_engine(db, campaign) is None
    assert vapi.tools == {}


@pytest.mark.asyncio
async def test_a_vapi_campaign_without_an_assistant_is_left_alone(db, tenant, vapi):
    campaign = _campaign(db, tenant, provider=Provider.VAPI, handoff={"destinations": [SALES]})
    assert await handoff_service.sync_engine(db, campaign) is None


# ================================================= what the engine reports
def test_a_transfer_update_is_parsed_into_where_the_call_went():
    provider = VapiProvider(ProviderCredentials(api_key="k"))
    handoff = provider.parse_transfer(
        {
            "message": {
                "type": "transfer-update",
                "call": {"id": "call-9"},
                "destination": {
                    "type": "sip",
                    "sipUri": "sip:sales@pbx.example.com",
                    "transferPlan": {"mode": "warm-transfer-say-summary"},
                },
            }
        }
    )
    assert handoff == AgentHandoff(
        provider_call_id="call-9", target="sip:sales@pbx.example.com", warm=True, label=None
    )


def test_other_messages_are_not_transfers():
    provider = VapiProvider(ProviderCredentials(api_key="k"))
    assert provider.parse_transfer({"message": {"type": "status-update", "call": {"id": "c"}}}) is None


def test_an_agent_handoff_is_recorded_once_with_nobody_as_the_actor(db, tenant):
    call = Call(
        tenant_id=tenant.id,
        provider=Provider.VAPI,
        provider_call_id="call-9",
        to_number="+61406511984",
        status=CallStatus.IN_PROGRESS,
    )
    db.add(call)
    db.flush()
    handoff = AgentHandoff(provider_call_id="call-9", target="sip:sales@pbx.example.com", warm=True)

    first = supervision.record_agent_handoff(db, call=call, handoff=handoff)
    again = supervision.record_agent_handoff(db, call=call, handoff=handoff)

    assert first is again, "engines redeliver webhooks; one hand-off is one row"
    assert first.from_user_id is None
    assert first.to_sip_uri == "sip:sales@pbx.example.com"
    assert first.transfer_type is TransferType.WARM
    assert first.status is TransferStatus.BRIDGED
    assert db.query(CallTransferLog).count() == 1
