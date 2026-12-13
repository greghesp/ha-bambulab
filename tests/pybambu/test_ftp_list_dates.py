"""Dates in the printer's FTP directory listing (issue #2445).

A listing gives the time instead of the year for files from about the last six months, so the
year has to be worked out. A wrong guess dates an old print into the future, and the search for
the newest 3mf then picks it.
"""

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from pybambu.media_sources import _parse_ftp_list_line, _parse_ftp_timestamp
from pybambu.models import PrintJob


def utc(*args):
    return datetime(*args, tzinfo=UTC)


def listing_line(date_column: str, name: str) -> str:
    return f"-rw-r--r--    1 1000     1000      1632221 {date_column} {name}"


class FtpListingYearTest(unittest.TestCase):
    def parse_at(self, now, date_column):
        with patch("pybambu.media_sources._utc_now", return_value=now):
            return _parse_ftp_timestamp(date_column, has_year=False)

    def test_file_from_almost_six_months_ago_is_dated_last_year(self):
        # 180 days before Jan 5 is Jul 9 of last year. Taken as this year it was 185 days ahead.
        self.assertEqual(
            self.parse_at(utc(2027, 1, 5, 12), "Jul 09 10:00"), utc(2026, 7, 9, 10)
        )

    def test_file_from_earlier_this_year_is_dated_this_year(self):
        self.assertEqual(
            self.parse_at(utc(2026, 12, 8, 12), "Jun 10 10:00"), utc(2026, 6, 10, 10)
        )

    def test_printer_clock_ahead_over_new_year_is_dated_next_year(self):
        self.assertEqual(
            self.parse_at(utc(2026, 12, 31, 20), "Jan 01 04:00"), utc(2027, 1, 1, 4)
        )

    def test_printer_clock_a_little_ahead_stays_this_year(self):
        self.assertEqual(
            self.parse_at(utc(2026, 12, 8, 12), "Dec 09 03:00"), utc(2026, 12, 9, 3)
        )

    def test_leap_day_is_parsed(self):
        self.assertEqual(
            self.parse_at(utc(2028, 3, 10, 12), "Feb 29 10:00"), utc(2028, 2, 29, 10)
        )

    def test_every_recent_file_gets_its_own_year(self):
        start = utc(2026, 1, 1, 12)
        for day in range(0, 730, 3):
            now = start + timedelta(days=day)
            for age in range(0, 183, 4):
                written = now - timedelta(days=age)
                with self.subTest(now=now.date(), written=written.date()):
                    parsed = self.parse_at(now, written.strftime("%b %d %H:%M"))
                    self.assertEqual(parsed.date(), written.date())

    def test_line_with_a_date_that_cannot_exist_is_skipped(self):
        line = listing_line("Feb 30 10:00", "odd.3mf")
        self.assertIsNone(_parse_ftp_list_line("model", "/", line, [".3mf"]))


class FindLatestFileTest(unittest.TestCase):
    def setUp(self):
        client = MagicMock()
        client.cache_path = "unused"
        self.job = PrintJob(client)

    def find_latest(self, now, listings):
        ftp = MagicMock()

        def retrlines(command, callback):
            for line in listings[command.removeprefix("LIST ")]:
                callback(line)

        ftp.retrlines.side_effect = retrlines
        with patch("pybambu.media_sources._utc_now", return_value=now):
            return self.job._find_latest_file(ftp, ["/cache/", "/"], [".3mf"])

    def test_picks_the_newest_print_not_one_from_six_months_ago(self):
        latest = self.find_latest(
            utc(2027, 1, 5, 12),
            {
                "/cache/": [
                    listing_line("Jul 09 10:00", "six_months_ago.3mf"),
                    listing_line("Jan 02 18:30", "newest.3mf"),
                ],
                "/": [listing_line("Dec 05  2025", "a_year_ago.3mf")],
            },
        )
        self.assertEqual(latest, "/cache/newest.3mf")

    def test_one_odd_line_does_not_drop_the_rest_of_the_listing(self):
        latest = self.find_latest(
            utc(2026, 12, 8, 12),
            {
                "/cache/": [
                    listing_line("Feb 30 10:00", "odd.3mf"),
                    listing_line("Dec 01 09:00", "newest.3mf"),
                ],
                "/": [listing_line("Nov 20  2025", "old.3mf")],
            },
        )
        self.assertEqual(latest, "/cache/newest.3mf")

    def test_upper_case_extension_is_found(self):
        latest = self.find_latest(
            utc(2026, 12, 8, 12),
            {"/cache/": [listing_line("Dec 01 09:00", "Newest.3MF")], "/": []},
        )
        self.assertEqual(latest, "/cache/Newest.3MF")

    def test_no_model_files_finds_nothing(self):
        latest = self.find_latest(
            utc(2026, 12, 8, 12),
            {"/cache/": [listing_line("Dec 01 09:00", "notes.txt")], "/": []},
        )
        self.assertIsNone(latest)


if __name__ == "__main__":
    unittest.main()
