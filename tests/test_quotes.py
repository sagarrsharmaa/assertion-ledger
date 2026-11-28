"""Grounding checks: the deterministic half of extraction."""

from datetime import date
from decimal import Decimal

import pytest

from assertion_ledger.ingest import quotes

DOC = "AMENDMENT #935-A to contract #935.  Replaces Section 4 (Fees): pay ₹26,000 per month."


def test_exact_quote_is_found_with_its_span():
    start, end = quotes.find_quote(DOC, "pay ₹26,000 per month")
    assert DOC[start:end] == "pay ₹26,000 per month"


def test_whitespace_and_typographic_quotes_are_tolerated_but_mapped_to_the_original():
    text = "He said “the fee is\n  ₹89,000” — final."
    start, end = quotes.find_quote(text, '"the fee is ₹89,000" - final')
    assert text[start:end] == "“the fee is\n  ₹89,000” — final"


@pytest.mark.parametrize(
    "garbled",
    [
        "pay \u201426,000 per month",  # em dash for ₹ (seen in the extraction benchmark)
        "pay \u201826,000 per month",  # left quote for ₹
        "pay \u200926,000 per month",  # thin space for ₹
        "pay \u201126,000 per month",  # non-breaking hyphen for ₹
    ],
)
def test_a_garbled_currency_symbol_still_locates_the_documents_own_text(garbled):
    start, end = quotes.find_quote(DOC, garbled)
    assert DOC[start:end] == "pay ₹26,000 per month"  # later checks read THIS, not the quote


@pytest.mark.parametrize(
    "quote",
    [
        "pay ₹62,000 per month",
        "PAY ₹26,000 PER MONTH",
        "",
        "   ",
        "fee of ₹26,000",
        "pay —62,000 per month",  # tolerance covers the symbol, never the digits
    ],
)
def test_anything_not_copied_from_the_document_is_rejected(quote):
    assert quotes.find_quote(DOC, quote) is None


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("₹89,000 per month", 89000),
        ("INR 1,14,000 monthly", 114000),
        ("Rs.1,14,000", 114000),
        ("114k a month", 114000),
        ("1.14 lakh/month", 114000),
        ("1.2 Cr total", 12000000),
        ("$4,000 per trip", 4000),
        ("₹10/month", 10),
        ("up to $2,500.50", 2500.5),
    ],
)
def test_numbers_are_read_in_indian_and_western_formats(text, value):
    assert quotes.value_in_quote(value, text)


def test_identifier_digits_are_not_read_as_values():
    nums = quotes.numbers_in("policy v4.1, item A3, contract #935")
    assert Decimal("4.1") not in nums and Decimal(3) not in nums and Decimal(935) in nums


def test_a_computed_value_is_not_in_the_quote():
    assert not quotes.value_in_quote(1068000, "₹89,000 per month")  # 12 x 89,000


def test_currencies():
    assert quotes.currencies_in("₹89,000 or INR 89,000") == {"INR"}
    assert quotes.currencies_in("$1,650 per month") == {"USD"}
    assert quotes.currencies_in("1,650 per month") == set()


def test_dates_in_common_written_forms():
    text = "Signed 25 March 2026; effective 1st of April 2026, until Dec. 1, 2026 (or 2027-01-15)."
    assert quotes.dates_in(text) == {
        date(2026, 3, 25),
        date(2026, 4, 1),
        date(2026, 12, 1),
        date(2027, 1, 15),
    }
    assert quotes.dates_in("01/12/2026 and 31 February 2026") == set()  # ambiguous / invalid


def test_date_grounding_allows_the_observed_day():
    assert quotes.date_grounded(date(2026, 11, 20), "effective immediately", date(2026, 11, 20))
    assert not quotes.date_grounded(date(2026, 12, 1), "from next month", date(2026, 11, 20))


@pytest.mark.parametrize(
    ("ref", "source_ref", "match"),
    [
        ("contract #935", "contract #935", True),
        ("#935", "contract #935", True),
        ("ORDER FORM #1303", "contract #1303", True),
        ("v4.1", "travel policy v4.1", True),
        ("price list 2026.1", "price list 2026.1", True),
        ("price list 2026.1", "price list 2026.2", False),
        ("contract #935", "amendment #935-A", False),
        ("all previous contracts", "contract #935", False),
        ("the contract", "contract", False),
        ("contract #935", None, False),
    ],
)
def test_references_link_only_through_identifier_tokens(ref, source_ref, match):
    assert quotes.ref_matches(ref, source_ref) is match


def test_cues():
    assert quotes.has_cue("This supersedes v4.1", quotes.SUPERSESSION_CUE)
    assert quotes.has_cue("Replaces Section 4", quotes.SUPERSESSION_CUE)
    assert not quotes.has_cue("UPDATE: new price", quotes.SUPERSESSION_CUE)
    assert quotes.has_cue("was created in error and VOIDED", quotes.WITHDRAWAL_CUE)
    assert quotes.has_cue("amendment #2043-A was WITHDRAWN", quotes.WITHDRAWAL_CUE)
    assert not quotes.has_cue("Contract #2043 stands.", quotes.WITHDRAWAL_CUE)
