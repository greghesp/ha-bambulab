"""Without a cloud login, say how to get print figures the printer won't hand over (#2417)."""

import logging
import unittest
from unittest.mock import MagicMock

from pybambu.models import PrintJob

LOGGER_NAME = "pybambu"
HINT = "Sign in to Bambu Cloud"


def _print_job(auth_token: str) -> PrintJob:
    client = MagicMock()
    client.bambu_cloud.auth_token = auth_token
    return PrintJob(client)


def _hints(logs) -> list[str]:
    return [
        r.getMessage()
        for r in logs.records
        if r.levelno >= logging.WARNING and HINT in r.getMessage()
    ]


class TestCloudTaskHint(unittest.TestCase):
    def test_warns_once_without_a_cloud_login(self):
        print_job = _print_job("")

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            print_job._log_cloud_task_hint()
            print_job._log_cloud_task_hint()

        self.assertEqual(len(_hints(logs)), 1)

    def test_silent_with_a_cloud_login(self):
        print_job = _print_job("token")

        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            print_job._log_cloud_task_hint()


if __name__ == "__main__":
    unittest.main()
