import unittest
from datetime import date, datetime, time, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.services.date_interpretation import business_today, resolve_date_range
from app.services.scheduling_service import get_available_days


class ResolveDateRangeTests(unittest.TestCase):
    today = date(2026, 12, 9)  # Wednesday

    def test_today_and_tomorrow(self):
        self.assertEqual(
            resolve_date_range("today", today=self.today)[:2],
            (date(2026, 12, 9), date(2026, 12, 9)),
        )
        self.assertEqual(
            resolve_date_range("tomorrow", today=self.today)[:2],
            (date(2026, 12, 10), date(2026, 12, 10)),
        )

    def test_calendar_week_boundaries(self):
        self.assertEqual(
            resolve_date_range("this week", today=self.today)[:2],
            (date(2026, 12, 7), date(2026, 12, 13)),
        )
        self.assertEqual(
            resolve_date_range("next week", today=self.today)[:2],
            (date(2026, 12, 14), date(2026, 12, 20)),
        )

    def test_explicit_date_and_range_are_preserved(self):
        self.assertEqual(
            resolve_date_range("2027-01-02", today=self.today)[:2],
            (date(2027, 1, 2), date(2027, 1, 2)),
        )
        self.assertEqual(
            resolve_date_range(
                "between December 28, 2026 and January 3, 2027",
                today=self.today,
            )[:2],
            (date(2026, 12, 28), date(2027, 1, 3)),
        )

    def test_excluded_weekdays_are_returned(self):
        self.assertEqual(
            resolve_date_range("next week except Tuesday and Thursday", today=self.today),
            (date(2026, 12, 14), date(2026, 12, 20), [1, 3]),
        )

    def test_invalid_date_or_weekday_is_rejected(self):
        with self.assertRaises(ValueError):
            resolve_date_range("not a date", today=self.today)
        with self.assertRaises(ValueError):
            resolve_date_range("next week except Funday", today=self.today)

    def test_business_today_uses_configured_timezone(self):
        instant = datetime(2026, 12, 8, 19, 30, tzinfo=timezone.utc)
        with patch(
            "app.services.date_interpretation.get_business_timezone",
            return_value=ZoneInfo("Asia/Kolkata"),
        ):
            self.assertEqual(business_today(None, 1, now=instant), date(2026, 12, 9))


class AvailabilityFilteringTests(unittest.TestCase):
    def test_excluded_weekdays_are_not_checked_or_returned(self):
        with patch(
            "app.services.scheduling_service.get_available_slots",
            return_value=[datetime.min.time()],
        ) as get_slots:
            result = get_available_days(
                db=None,
                resource_id=1,
                service_id=2,
                start_date=date(2026, 12, 14),  # Monday
                end_date=date(2026, 12, 16),
                excluded_weekdays=[1],  # Tuesday
            )

        self.assertEqual([item["date"] for item in result], ["2026-12-14", "2026-12-16"])
        self.assertEqual(get_slots.call_count, 2)

    def test_exclusion_combines_with_preferred_time_filter(self):
        preferred = time(9, 0)
        with patch(
            "app.services.scheduling_service.get_available_slots",
            return_value=[preferred, time(10, 0)],
        ):
            result = get_available_days(
                db=None,
                resource_id=1,
                service_id=2,
                start_date=date(2026, 12, 14),
                end_date=date(2026, 12, 16),
                preferred_time=preferred,
                excluded_weekdays=[1],
            )

        self.assertEqual([item["date"] for item in result], ["2026-12-14", "2026-12-16"])
        self.assertTrue(all(item["slots"] == ["09:00:00"] for item in result))


if __name__ == "__main__":
    unittest.main()
