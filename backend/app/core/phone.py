"""Phone number parsing and validation.

Replaces the previous heuristic — "if it is ten digits prepend +1, otherwise
prepend +" — which silently produced unroutable numbers for every non-US
contact. Parsing goes through libphonenumber, which carries Google's maintained
metadata for every numbering plan, so validity, region and line type are read
from the plan rather than guessed from length.

The default region is never hardcoded. It is supplied by the caller from real
context, in this order of preference:
  1. an explicit region on the import or request,
  2. the region of the caller ID the call will be placed from,
  3. the tenant's configured default,
and when none is available a national-format number is rejected rather than
assumed, because assuming is how a contact gets dialled in the wrong country.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberType, geocoder

_TYPE_NAMES = {
    PhoneNumberType.MOBILE: "mobile",
    PhoneNumberType.FIXED_LINE: "fixed_line",
    PhoneNumberType.FIXED_LINE_OR_MOBILE: "fixed_or_mobile",
    PhoneNumberType.TOLL_FREE: "toll_free",
    PhoneNumberType.PREMIUM_RATE: "premium_rate",
    PhoneNumberType.SHARED_COST: "shared_cost",
    PhoneNumberType.VOIP: "voip",
    PhoneNumberType.PERSONAL_NUMBER: "personal",
    PhoneNumberType.PAGER: "pager",
    PhoneNumberType.UAN: "uan",
    PhoneNumberType.VOICEMAIL: "voicemail",
}

#: Line types that cannot receive a normal voice call, or that carry a cost to
#: the *caller's* recipient and must never be auto-dialled by a campaign.
NON_DIALABLE_TYPES = frozenset({"premium_rate", "pager", "voicemail", "shared_cost"})


@dataclass(frozen=True)
class ParsedPhone:
    e164: Optional[str]
    country: Optional[str]
    number_type: Optional[str]
    is_valid: bool
    error: Optional[str] = None

    @property
    def is_dialable(self) -> bool:
        return (
            self.is_valid
            and self.e164 is not None
            and (self.number_type or "") not in NON_DIALABLE_TYPES
        )


def region_for_e164(number: str) -> Optional[str]:
    """Region code of an E.164 number, used to supply a default region from a
    caller ID rather than assuming one."""
    try:
        parsed = phonenumbers.parse(number, None)
    except NumberParseException:
        return None
    return phonenumbers.region_code_for_number(parsed)


def normalise_phone(raw: Optional[str], default_region: Optional[str] = None) -> ParsedPhone:
    """Parse a phone number into E.164 plus the facts libphonenumber knows.

    Resolution order, most trustworthy first:

    1. Already international (``+61…``) — parse it directly.
    2. A region was supplied — parse as a national number of that region, and
       accept only if it is valid in that numbering plan.
    3. Digits only, no usable region — try reading it as E.164 with the plus
       restored, and accept **only** if the full international number is valid.
       This recovers the common export artefact ``61406511984`` without
       guessing: a ten-digit US national number tried this way resolves to an
       unassigned country code and is rejected rather than silently dialled.

    Anything that survives none of these is returned invalid with a reason an
    operator can act on, instead of being turned into an unroutable number.
    """
    value = (raw or "").strip()
    if not value:
        return ParsedPhone(None, None, None, False, "No phone number supplied.")

    region = (default_region or "").strip().upper() or None
    digits = "".join(character for character in value if character.isdigit())

    if value.startswith("+"):
        return _parse_or_invalid(value, None)

    if region:
        candidate = _parse_or_invalid(value, region)
        if candidate.is_valid:
            return candidate

    if digits:
        recovered = _parse_or_invalid(f"+{digits}", None)
        if recovered.is_valid:
            return recovered

    if region:
        return ParsedPhone(
            None,
            region,
            None,
            False,
            f"Number is not valid in the {region} numbering plan, and is not a "
            "valid international number either.",
        )
    return ParsedPhone(
        None,
        None,
        None,
        False,
        "Number is in national format and no country was supplied. Provide it "
        "in international format (+61…) or set a country for the import.",
    )


def _parse_or_invalid(value: str, region: Optional[str]) -> ParsedPhone:
    try:
        parsed = phonenumbers.parse(value, region)
    except NumberParseException as exc:
        return ParsedPhone(None, None, None, False, _parse_error_message(exc))

    if not phonenumbers.is_possible_number(parsed):
        return ParsedPhone(
            None, None, None, False, "Number has an impossible length for its country."
        )
    if not phonenumbers.is_valid_number(parsed):
        return ParsedPhone(
            None,
            phonenumbers.region_code_for_number(parsed),
            None,
            False,
            "Number is not valid in its country's numbering plan.",
        )

    return ParsedPhone(
        e164=phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164),
        country=phonenumbers.region_code_for_number(parsed),
        number_type=_TYPE_NAMES.get(phonenumbers.number_type(parsed), "unknown"),
        is_valid=True,
    )


def format_for_speech(number: str) -> str:
    """A number grouped the way people say it, for text-to-speech.

    ``+61 406 511 984`` is read digit by digit in groups; ``+61406511984`` is
    read as a quantity in the billions. Falls back to the input when it is
    not a parseable number.
    """
    try:
        parsed = phonenumbers.parse(number, None)
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.INTERNATIONAL)
    except NumberParseException:
        return number


def describe(number: str) -> str:
    """Human-readable location for an E.164 number, for operator-facing display."""
    try:
        parsed = phonenumbers.parse(number, None)
    except NumberParseException:
        return ""
    return geocoder.description_for_number(parsed, "en") or ""


def _parse_error_message(exc: NumberParseException) -> str:
    if exc.error_type == NumberParseException.INVALID_COUNTRY_CODE:
        return "Number does not start with a recognised country calling code."
    if exc.error_type == NumberParseException.NOT_A_NUMBER:
        return "Value does not look like a phone number."
    if exc.error_type == NumberParseException.TOO_SHORT_NSN:
        return "Number is too short."
    if exc.error_type == NumberParseException.TOO_LONG:
        return "Number is too long."
    return "Number could not be parsed."
