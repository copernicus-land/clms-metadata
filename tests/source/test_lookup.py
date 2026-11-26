import datetime

import pytest
from dateutil.relativedelta import relativedelta

from clms_metadata.models.metadata import ContentDate
from clms_metadata.source.lookup import (
    calculate_content_date,
    get_relativedelta,
    matches_temporal_grid,
    validate_content_date,
)

UTC = datetime.timezone.utc
DAILY = relativedelta(days=1)
HOURLY = relativedelta(hours=1)


@pytest.mark.parametrize(
    ("temporal_grid", "expected"),
    [
        ("daily", relativedelta(days=1)),
        ("10daily", relativedelta(days=10)),
        ("monthly", relativedelta(months=1)),
        ("yearly", relativedelta(years=1)),
        ("3yearly", relativedelta(years=3)),
    ],
)
def test_get_relativedelta(temporal_grid, expected):
    assert expected == get_relativedelta(temporal_grid)


@pytest.mark.parametrize(
    ("content_date", "temporal_grid", "expected"),
    [
        (  # content date delta is too long
            ContentDate(start="2022-08-02T00:00:00Z", end="2023-02-28T23:59:59Z"),
            relativedelta(days=10),
            False,
        ),
        (  # normal case
            ContentDate(start="2023-01-11T00:00:00Z", end="2023-01-20T23:59:59Z"),
            relativedelta(days=10),
            True,
        ),
        (  # special case for months with 31 days
            ContentDate(start="2024-03-21T00:00:00Z", end="2024-03-31T23:59:59Z"),
            relativedelta(days=10),
            True,
        ),
        (  # special case for February
            ContentDate(start="2023-02-21T00:00:00Z", end="2023-02-28T23:59:59Z"),
            relativedelta(days=10),
            True,
        ),
        (  # special case for February with leap day
            ContentDate(start="2024-02-21T00:00:00Z", end="2024-02-29T23:59:59Z"),
            relativedelta(days=10),
            True,
        ),
        (
            ContentDate(start="2024-04-01T00:00:00Z", end="2024-04-30T23:59:59Z"),
            relativedelta(months=1),
            True,
        ),
        (
            ContentDate(start="2021-01-01T00:00:00Z", end="2021-01-01T00:00:00Z"),
            relativedelta(years=1),
            False,
        ),
        (
            ContentDate(start="2025-12-20T12:00:00Z", end="2025-12-31T12:00:00Z"),
            relativedelta(days=10),
            True,
        ),
        (  # hourly, centred on the nominal hour
            ContentDate(start="2014-09-26T15:30:00Z", end="2014-09-26T16:30:00Z"),
            HOURLY,
            True,
        ),
        (  # hourly, no rounding to the next day near midnight
            ContentDate(start="2014-09-26T22:30:00Z", end="2014-09-26T23:30:00Z"),
            HOURLY,
            True,
        ),
        (  # hourly, tolerance is proportional to the grid
            ContentDate(start="2014-09-26T09:30:00Z", end="2014-09-26T12:30:00Z"),
            HOURLY,
            False,
        ),
    ],
)
def test_matches_temporal_grid(
    content_date: ContentDate, temporal_grid: relativedelta, expected: bool
):
    assert expected == matches_temporal_grid(content_date, temporal_grid)


@pytest.mark.parametrize(
    ("nominal_date", "temporal_grid", "expected"),
    [
        (
            datetime.datetime(2023, 2, 10, tzinfo=datetime.timezone.utc),
            relativedelta(days=10),
            ContentDate(
                start="2023-02-01T00:00:00.000Z", end="2023-02-10T23:59:59.999999Z"
            ),
        ),
        (  # special case for February
            datetime.datetime(2023, 2, 28, tzinfo=datetime.timezone.utc),
            relativedelta(days=10),
            ContentDate(
                start="2023-02-21T00:00:00Z", end="2023-02-28T23:59:59.999999Z"
            ),
        ),
        (  # special case for February with leap day
            datetime.datetime(2024, 2, 21, tzinfo=datetime.timezone.utc),
            relativedelta(days=10),
            ContentDate(
                start="2024-02-21T00:00:00Z", end="2024-02-29T23:59:59.999999Z"
            ),
        ),
        (  # special case for months with 31 days, nominal date == end
            datetime.datetime(2024, 1, 31, tzinfo=datetime.timezone.utc),
            relativedelta(days=10),
            ContentDate(
                start="2024-01-21T00:00:00Z", end="2024-01-31T23:59:59.999999Z"
            ),
        ),
        (  # special case for months with 31 days, nominal date == start
            datetime.datetime(2024, 1, 21, tzinfo=datetime.timezone.utc),
            relativedelta(days=10),
            ContentDate(
                start="2024-01-21T00:00:00Z", end="2024-01-31T23:59:59.999999Z"
            ),
        ),
        (
            datetime.datetime(2024, 2, 1, tzinfo=datetime.timezone.utc),
            relativedelta(months=1),
            ContentDate(
                start="2024-02-01T00:00:00Z", end="2024-02-29T23:59:59.999999Z"
            ),
        ),
        (
            datetime.datetime(2023, 3, 31, tzinfo=datetime.timezone.utc),
            relativedelta(months=1),
            ContentDate(
                start="2023-03-01T00:00:00Z", end="2023-03-31T23:59:59.999999Z"
            ),
        ),
        (
            datetime.datetime(2024, 9, 30, tzinfo=datetime.timezone.utc),
            relativedelta(months=1),
            ContentDate(
                start="2024-09-01T00:00:00Z", end="2024-09-30T23:59:59.999999Z"
            ),
        ),
        *(
            (
                datetime.datetime(2021, 1, day, tzinfo=UTC),
                DAILY,
                ContentDate(
                    start=f"2021-01-{day:02d}T00:00:00Z",
                    end=f"2021-01-{day:02d}T23:59:59.999999Z",
                ),
            )
            for day in (1, 2, 15, 30, 31)
        ),
        (
            datetime.datetime(2024, 8, 1, 22, tzinfo=UTC),
            HOURLY,
            ContentDate(
                start="2024-08-01T22:00:00Z", end="2024-08-01T22:59:59.999999Z"
            ),
        ),
    ],
)
def test_calculate_content_date(
    nominal_date: datetime.datetime, temporal_grid: relativedelta, expected: ContentDate
):
    assert expected == calculate_content_date(nominal_date, temporal_grid)


@pytest.mark.parametrize(
    ("content_date", "nominal_date", "temporal_grid", "valid"),
    [
        (
            ContentDate(start="2021-04-04T00:00:00Z", end="2021-04-04T23:59:59Z"),
            datetime.datetime(2021, 4, 4, tzinfo=UTC),
            DAILY,
            True,
        ),
        (  # compositing window longer than the grid is not an error
            ContentDate(start="2008-02-20T00:00:00Z", end="2008-06-19T23:59:59Z"),
            datetime.datetime(2008, 4, 20, tzinfo=UTC),
            relativedelta(days=10),
            True,
        ),
        (  # end before start (LIE-NH v1)
            ContentDate(start="2021-04-04T23:57:30Z", end="2021-04-04T21:56:20Z"),
            datetime.datetime(2021, 4, 4, tzinfo=UTC),
            DAILY,
            False,
        ),
        (  # wrong hour (LST 5 km hourly v1)
            ContentDate(start="2021-01-18T06:30:00Z", end="2021-01-18T07:30:00Z"),
            datetime.datetime(2021, 1, 18, 22, tzinfo=UTC),
            HOURLY,
            False,
        ),
        (  # content of another day (HF 300 m v1)
            ContentDate(start="2025-11-27T00:00:00Z", end="2025-11-27T23:59:59Z"),
            datetime.datetime(2025, 11, 24, tzinfo=UTC),
            DAILY,
            False,
        ),
    ],
)
def test_validate_content_date(
    content_date: ContentDate,
    nominal_date: datetime.datetime,
    temporal_grid: relativedelta,
    valid: bool,
):
    if valid:
        validate_content_date(content_date, nominal_date, temporal_grid)
    else:
        with pytest.raises(ValueError):
            validate_content_date(content_date, nominal_date, temporal_grid)
