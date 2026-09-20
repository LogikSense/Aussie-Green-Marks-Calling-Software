"""A contact's history and notes.

The proposal promised "customer notes" and "customer interaction history";
neither existed. What matters here: the history is one timeline paged as one
list, a note is attributed and removable only by its author or an admin, and
none of it can cross an organisation boundary.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models import (
    Call,
    CallDirection,
    CallOutcome,
    CallStatus,
    CallTransferLog,
    Customer,
    CustomerNote,
    Provider,
    TransferStatus,
    TransferType,
)


def _register(client, email, org):
    response = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "Thunder-Valley-42", "full_name": "P", "organisation_name": org},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _auth(session):
    return {"Authorization": f"Bearer {session['access_token']}"}


@pytest.fixture
def alpha(client):
    return _register(client, "alpha-hist@example.com", "Alpha Hist")


@pytest.fixture
def contact(client, alpha):
    return client.post(
        "/api/v1/contacts", headers=_auth(alpha),
        json={"first_name": "Marcus", "phone": "+61406511984"},
    ).json()


def _seed_timeline(api_db, tenant_id, contact_id):
    """Two calls (one inbound, one outbound, one with a hand-off) and a note,
    with distinct times so the order is unambiguous."""
    base = datetime(2026, 9, 1, 9, 0, tzinfo=timezone.utc)
    outbound = Call(
        tenant_id=tenant_id, provider=Provider.SIGNALWIRE, provider_call_id="hist-out-1",
        direction=CallDirection.OUTBOUND, customer_id=contact_id, to_number="+61406511984",
        status=CallStatus.COMPLETED, outcome=CallOutcome.ANSWERED_HUMAN, duration_seconds=120,
        provider_ended_reason="customer-ended-call", transcript="Assistant: hi",
    )
    inbound = Call(
        tenant_id=tenant_id, provider=Provider.SIGNALWIRE, provider_call_id="hist-in-1",
        direction=CallDirection.INBOUND, customer_id=contact_id, to_number="+61345178340",
        from_number="+61406511984", status=CallStatus.COMPLETED, outcome=CallOutcome.CONNECTED,
        duration_seconds=30, provider_ended_reason="completed",
    )
    api_db.add_all([outbound, inbound])
    api_db.flush()
    outbound.created_at = base
    inbound.created_at = base + timedelta(hours=2)
    handoff = CallTransferLog(
        tenant_id=tenant_id, provider_call_sid="hist-out-1", from_user_id=None,
        to_sip_uri="sip:sales@pbx.example.com", transfer_type=TransferType.WARM,
        status=TransferStatus.BRIDGED,
    )
    api_db.add(handoff)
    api_db.flush()
    handoff.created_at = base + timedelta(hours=1)
    api_db.commit()


def test_history_is_one_timeline_newest_first(client, alpha, contact, api_db):
    _seed_timeline(api_db, alpha["user"]["tenant_id"], contact["id"])
    client.post(f"/api/v1/contacts/{contact['id']}/notes", headers=_auth(alpha), json={"body": "Wants a callback."})

    body = client.get(f"/api/v1/contacts/{contact['id']}/history", headers=_auth(alpha)).json()

    assert body["total"] == 4
    kinds = [item["kind"] for item in body["items"]]
    assert kinds == ["note", "call", "handoff", "call"], kinds
    note, inbound, handoff, outbound = body["items"]
    assert note["body"] == "Wants a callback."
    assert note["author_name"] == "P"
    assert inbound["direction"] == "inbound"
    assert handoff["transfer_target"] == "sip:sales@pbx.example.com"
    assert handoff["transfer_by_agent"] is True
    assert handoff["transfer_type"] == "warm"
    assert outbound["outcome"] == "answered_human"
    assert outbound["outcome_label"], "a plain-language outcome, not a code"
    assert outbound["has_transcript"] is True
    assert outbound["has_recording"] is False


def test_history_pages_across_kinds(client, alpha, contact, api_db):
    """Page two is the next slice of the merged timeline, not of any one table."""
    _seed_timeline(api_db, alpha["user"]["tenant_id"], contact["id"])
    client.post(f"/api/v1/contacts/{contact['id']}/notes", headers=_auth(alpha), json={"body": "n"})

    first = client.get(
        f"/api/v1/contacts/{contact['id']}/history", headers=_auth(alpha), params={"limit": 2, "offset": 0}
    ).json()
    second = client.get(
        f"/api/v1/contacts/{contact['id']}/history", headers=_auth(alpha), params={"limit": 2, "offset": 2}
    ).json()

    assert [i["kind"] for i in first["items"]] == ["note", "call"]
    assert [i["kind"] for i in second["items"]] == ["handoff", "call"]
    assert first["total"] == second["total"] == 4


def test_a_note_is_removed_by_its_author_or_an_admin_only(client, alpha, contact):
    created = client.post(
        f"/api/v1/contacts/{contact['id']}/notes", headers=_auth(alpha), json={"body": "Mine"}
    ).json()

    client.post(
        "/api/v1/auth/users", headers=_auth(alpha),
        json={"email": "agent-hist@example.com", "password": "Thunder-Valley-42", "role": "agent"},
    )
    agent = client.post(
        "/api/v1/auth/login", json={"email": "agent-hist@example.com", "password": "Thunder-Valley-42"}
    ).json()

    refused = client.delete(
        f"/api/v1/contacts/{contact['id']}/notes/{created['id']}", headers=_auth(agent)
    )
    assert refused.status_code == 403

    theirs = client.post(
        f"/api/v1/contacts/{contact['id']}/notes", headers=_auth(agent), json={"body": "Agent's"}
    ).json()
    own = client.delete(f"/api/v1/contacts/{contact['id']}/notes/{theirs['id']}", headers=_auth(agent))
    assert own.status_code == 200

    admin = client.delete(
        f"/api/v1/contacts/{contact['id']}/notes/{created['id']}", headers=_auth(alpha)
    )
    assert admin.status_code == 200


def test_an_empty_note_is_refused(client, alpha, contact):
    response = client.post(
        f"/api/v1/contacts/{contact['id']}/notes", headers=_auth(alpha), json={"body": "   "}
    )
    assert response.status_code == 422


def test_notes_and_history_do_not_cross_organisations(client, alpha, contact, api_db):
    beta = _register(client, "beta-hist@example.com", "Beta Hist")
    client.post(f"/api/v1/contacts/{contact['id']}/notes", headers=_auth(alpha), json={"body": "secret"})

    assert client.get(f"/api/v1/contacts/{contact['id']}/history", headers=_auth(beta)).status_code == 404
    assert client.get(f"/api/v1/contacts/{contact['id']}/notes", headers=_auth(beta)).status_code == 404
    assert client.post(
        f"/api/v1/contacts/{contact['id']}/notes", headers=_auth(beta), json={"body": "x"}
    ).status_code == 404


def test_deleting_a_contact_takes_its_notes_with_it(client, alpha, contact, api_db):
    client.post(f"/api/v1/contacts/{contact['id']}/notes", headers=_auth(alpha), json={"body": "gone"})
    assert client.delete(f"/api/v1/contacts/{contact['id']}", headers=_auth(alpha)).status_code == 200
    api_db.expire_all()
    assert api_db.query(CustomerNote).count() == 0
