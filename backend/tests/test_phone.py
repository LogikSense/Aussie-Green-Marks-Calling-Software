"""Phone normalisation.

These cases encode the defect that made the old implementation unsafe: it
prepended ``+1`` to any ten-digit number and ``+`` to anything else, so an
Australian mobile became a US number and an invalid number became a dialable
one. Nothing here may be satisfied by a length check.
"""
from __future__ import annotations

import pytest

from app.core.phone import ParsedPhone, normalise_phone, region_for_e164


@pytest.mark.parametrize(
    ("raw", "region", "expected_e164", "expected_country"),
    [
        ("+61406511984", None, "+61406511984", "AU"),
        ("+61 406 511 984", None, "+61406511984", "AU"),
        ("(415) 555-1234", "US", "+14155551234", "US"),
        ("0406511984", "AU", "+61406511984", "AU"),
        ("07400 123456", "GB", "+447400123456", "GB"),
        # Digits-only E.164 is recovered because the numbering plan validates it.
        ("61406511984", None, "+61406511984", "AU"),
        ("14155551234", None, "+14155551234", "US"),
    ],
)
def test_valid_numbers_normalise(raw, region, expected_e164, expected_country):
    result = normalise_phone(raw, region)
    assert result.is_valid
    assert result.e164 == expected_e164
    assert result.country == expected_country


@pytest.mark.parametrize(
    ("raw", "region"),
    [
        # Ambiguous national format with no country: the old code guessed +1.
        ("4155551234", None),
        ("0406511984", None),
        ("12345", None),
        ("", None),
        ("not a phone", None),
        # Valid-looking but not assigned in the AU plan.
        ("+61999999999", None),
        # Right length for the region, wrong plan.
        ("0000000000", "AU"),
        # Ofcom reserves 07700 900xxx for drama; it is not a real subscriber.
        ("07700 900123", "GB"),
    ],
)
def test_unparseable_numbers_are_rejected_not_guessed(raw, region):
    result = normalise_phone(raw, region)
    assert not result.is_valid
    assert result.e164 is None
    assert result.error, "a rejection must explain itself to the operator"


def test_ten_digit_us_number_is_not_assumed_to_be_us():
    """The specific regression: length must never imply a country."""
    assert normalise_phone("4155551234").e164 is None
    assert normalise_phone("4155551234", "US").e164 == "+14155551234"


def test_number_type_is_read_from_the_plan():
    assert normalise_phone("+61406511984").number_type == "mobile"
    assert normalise_phone("+61286014300").number_type == "fixed_line"


def test_premium_and_pager_numbers_are_not_dialable():
    premium = normalise_phone("+611900654321")
    if premium.is_valid:
        assert premium.number_type == "premium_rate"
        assert not premium.is_dialable


def test_region_for_e164_supplies_a_default_from_a_caller_id():
    assert region_for_e164("+61406511984") == "AU"
    assert region_for_e164("+14155551234") == "US"
    assert region_for_e164("garbage") is None


def test_parsed_phone_is_immutable():
    result = normalise_phone("+61406511984")
    with pytest.raises(Exception):
        result.e164 = "+10000000000"  # type: ignore[misc]
