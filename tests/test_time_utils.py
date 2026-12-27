"""Tests for shared time helpers."""

from datetime import datetime, timedelta, timezone

import pytest

from worsaga.time_utils import (
    calculate_days_left,
    parse_since,
    timestamp_to_display,
    timestamp_to_iso,
)


def test_timestamp_to_iso_uses_utc():
    assert timestamp_to_iso(0) == ""
    assert timestamp_to_iso(1700000000).endswith("+00:00")


def test_timestamp_to_display_with_utc_tz_is_compact():
    assert timestamp_to_display(
        1700000000, tz=timezone.utc, now=1700000000 + 86400,
    ) == "Nov 14 22:13 UTC"


def test_timestamp_to_display_gives_the_year_of_another_year():
    # Nov 14 2023, seen a year later and seen from just before New Year.
    assert timestamp_to_display(
        1700000000, tz=timezone.utc, now=1700000000 + 366 * 86400,
    ) == "Nov 14 2023 22:13 UTC"
    new_year = 1704067200
    assert timestamp_to_display(
        new_year, tz=timezone.utc, now=new_year - 60,
    ) == "Jan 01 2024 00:00 UTC"
    # "This year" is the reader's: the same moment, an hour to the east.
    east = timezone(timedelta(hours=1))
    assert timestamp_to_display(
        new_year, tz=east, now=new_year - 60,
    ) == "Jan 01 01:00 UTC+01:00"


def test_timestamp_to_display_uses_local_zone_with_offset_label():
    import re

    result = timestamp_to_display(1700000000, now=1700000000)
    # Local-zone rendering: always labelled UTC or UTC±HH:MM.
    assert re.fullmatch(r"[A-Z][a-z]{2} \d{2} \d{2}:\d{2} UTC([+-]\d{2}:\d{2})?", result)


def test_timestamp_to_display_empty_for_missing():
    assert timestamp_to_display(None) == ""
    assert timestamp_to_display(0) == ""


def test_calculate_days_left_handles_missing_and_future():
    assert calculate_days_left(None, now=1000) is None
    assert calculate_days_left(1000 + 3 * 86400, now=1000) == 3


def test_parse_since_relative_days_and_hours():
    assert parse_since("7d", now=1000) == 1000 - 7 * 86400
    assert parse_since("24h", now=1000) == 1000 - 24 * 3600


def test_parse_since_absolute_date():
    expected = int(datetime(2026, 4, 29, tzinfo=timezone.utc).timestamp())
    assert parse_since("2026-04-29", now=1000) == expected


def test_parse_since_rejects_bad_value():
    with pytest.raises(ValueError, match="--since"):
        parse_since("last week", now=1000)


@pytest.mark.parametrize("given", [1_700_000_000_000, 10**18, 10**30, -(10**13)])
def test_a_number_that_is_no_date_is_given_as_it_is(given):
    """Milliseconds for one: read as seconds, the year 55,000."""
    assert timestamp_to_iso(given) == ""
    assert timestamp_to_display(given) == str(given)
