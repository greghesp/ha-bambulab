"""Say how to get print figures the printer won't hand over (#2417)."""

import logging
import unittest
from unittest.mock import MagicMock

from pybambu.models import PrintJob

LOGGER_NAME = "pybambu"
SIGN_IN_HINT = "Sign in to Bambu Cloud"
NO_CLOUD_TASK_HINT = "has no Bambu Cloud print task"


def _print_job(auth_token: str, print_type: str = "cloud") -> PrintJob:
    client = MagicMock()
    client.bambu_cloud.auth_token = auth_token
    print_job = PrintJob(client)
    print_job._print_type = print_type
    return print_job


def _warnings(logs, text: str) -> list[str]:
    return [
        r.getMessage()
        for r in logs.records
        if r.levelno >= logging.WARNING and text in r.getMessage()
    ]


class TestCloudTaskHint(unittest.TestCase):
    def test_warns_once_without_a_cloud_login(self):
        print_job = _print_job("")

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            print_job._log_cloud_task_hint()
            print_job._log_cloud_task_hint()

        self.assertEqual(len(_warnings(logs, SIGN_IN_HINT)), 1)
        self.assertEqual(_warnings(logs, NO_CLOUD_TASK_HINT), [])

    def test_silent_for_a_cloud_print_with_a_cloud_login(self):
        print_job = _print_job("token")

        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            print_job._log_cloud_task_hint()

    def test_local_print_with_a_cloud_login_warns_once_there_is_no_cloud_task(self):
        # A job uploaded with "Send" and started on the touchscreen (#2417, P2S).
        print_job = _print_job("token", print_type="local")

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            print_job._log_cloud_task_hint()
            print_job._log_cloud_task_hint()

        self.assertEqual(len(_warnings(logs, NO_CLOUD_TASK_HINT)), 1)
        self.assertEqual(_warnings(logs, SIGN_IN_HINT), [])

    def test_local_print_without_a_cloud_login_doesnt_suggest_signing_in(self):
        # Signing in wouldn't help: a local print registers no cloud task.
        print_job = _print_job("", print_type="local")

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            print_job._log_cloud_task_hint()

        self.assertEqual(len(_warnings(logs, NO_CLOUD_TASK_HINT)), 1)
        self.assertEqual(_warnings(logs, SIGN_IN_HINT), [])


if __name__ == "__main__":
    unittest.main()
