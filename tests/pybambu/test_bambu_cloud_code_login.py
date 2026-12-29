import json
import unittest
from unittest.mock import MagicMock

from pybambu.bambu_cloud import (
    BambuCloud,
    BambuUrl,
    CodeExpiredError,
    CodeRequiredError,
    IncorrectPasswordError,
    UnknownLoginResponseError,
)

EMAIL = "user@example.com"
PHONE = "13800000000"


def _response(status_code, body):
    response = MagicMock()
    response.status_code = status_code
    response.text = json.dumps(body)
    response.json.return_value = body
    return response


class FakeBambuCloud(BambuCloud):
    """Answers POST requests from a table and records them."""

    def __init__(self, answers):
        super().__init__("", "", "", "")
        self.answers = answers
        self.requests = []

    def _post(self, urlenum, json, headers=None, return400=False):
        self.requests.append((urlenum, json))
        response = self.answers[urlenum]
        self._test_response(response, return400)
        return response

    def _get_username_from_authentication_token(self):
        return "u_1"


class TestLoginWithoutPassword(unittest.TestCase):
    """Accounts made with Google, Apple or Facebook have no Bambu password (#1877)."""

    def test_blank_password_emails_a_code_without_trying_a_password(self):
        cloud = FakeBambuCloud({BambuUrl.EMAIL_CODE: _response(200, {})})

        with self.assertRaises(CodeRequiredError):
            cloud.login("Europe", EMAIL, "")

        self.assertEqual(
            cloud.requests,
            [(BambuUrl.EMAIL_CODE, {"email": EMAIL, "type": "codeLogin"})],
        )

    def test_blank_password_texts_a_code_to_a_phone_account(self):
        cloud = FakeBambuCloud({BambuUrl.SMS_CODE: _response(200, {})})

        with self.assertRaises(CodeRequiredError):
            cloud.login("China", PHONE, "")

        self.assertEqual(
            cloud.requests,
            [(BambuUrl.SMS_CODE, {"phone": PHONE, "type": "codeLogin"})],
        )

    def test_code_completes_the_login(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.EMAIL_CODE: _response(200, {}),
                BambuUrl.LOGIN: _response(200, {"accessToken": "token"}),
            }
        )
        with self.assertRaises(CodeRequiredError):
            cloud.login("Europe", EMAIL, "")

        cloud.login_with_verification_code("123456")

        self.assertEqual(
            cloud.requests[-1],
            (BambuUrl.LOGIN, {"account": EMAIL, "code": "123456"}),
        )
        self.assertEqual(cloud.auth_token, "token")

    def test_failed_code_request_is_not_reported_as_a_sent_code(self):
        cloud = FakeBambuCloud({BambuUrl.EMAIL_CODE: _response(500, {})})

        with self.assertRaises(PermissionError):
            cloud.login("Europe", EMAIL, "")


class TestVerificationCodeResponse(unittest.TestCase):
    def test_expired_code_requests_a_new_one(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.EMAIL_CODE: _response(200, {}),
                BambuUrl.LOGIN: _response(400, {"code": 1, "error": "Code expired"}),
            }
        )
        cloud._email = EMAIL

        with self.assertRaises(CodeExpiredError):
            cloud.login_with_verification_code("123456")

        self.assertEqual(
            cloud.requests[-1],
            (BambuUrl.EMAIL_CODE, {"email": EMAIL, "type": "codeLogin"}),
        )
        self.assertEqual(cloud.auth_token, "")

    def test_unrecognized_400_raises_unknown_login_response(self):
        for body in ({"error": "Something else"}, {"code": 7}, {"code": None}):
            with self.subTest(body=body):
                cloud = FakeBambuCloud(
                    {BambuUrl.LOGIN: _response(400, body)},
                )
                with self.assertRaises(UnknownLoginResponseError):
                    cloud.login_with_verification_code("123456")
                self.assertEqual(cloud.auth_token, "")

    def test_unexpected_status_is_rejected(self):
        cloud = FakeBambuCloud(
            {BambuUrl.LOGIN: _response(202, {"accessToken": "token"})},
        )

        with self.assertRaises(UnknownLoginResponseError):
            cloud.login_with_verification_code("123456")

        self.assertEqual(cloud.auth_token, "")

    def test_success_without_usable_access_token_is_rejected(self):
        for body in (
            {},
            {"accessToken": None},
            {"accessToken": ""},
            {"accessToken": 123},
        ):
            with self.subTest(body=body):
                cloud = FakeBambuCloud({BambuUrl.LOGIN: _response(200, body)})
                with self.assertRaises(UnknownLoginResponseError):
                    cloud.login_with_verification_code("123456")
                self.assertEqual(cloud.auth_token, "")

    def test_non_json_reply_is_rejected(self):
        for status_code in (200, 400):
            with self.subTest(status_code=status_code):
                cloud = FakeBambuCloud({BambuUrl.LOGIN: _response(status_code, {})})
                cloud.answers[BambuUrl.LOGIN].json.side_effect = ValueError("not json")
                with self.assertRaises(UnknownLoginResponseError):
                    cloud.login_with_verification_code("123456")
                self.assertEqual(cloud.auth_token, "")


class TestIncorrectPassword(unittest.TestCase):
    def test_both_observed_error_codes_raise_incorrect_password(self):
        # Code 2 was reported on #1877, code 1 on #1496.
        for code in (1, 2):
            with self.subTest(code=code):
                cloud = FakeBambuCloud(
                    {
                        BambuUrl.LOGIN: _response(
                            400, {"code": code, "error": "Incorrect password"}
                        ),
                    }
                )
                with self.assertRaises(IncorrectPasswordError):
                    cloud.login("Europe", EMAIL, "wrong")

    def test_other_400_stays_a_permission_error(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.LOGIN: _response(400, {"code": 7, "error": "Something else"}),
            }
        )
        with self.assertRaises(PermissionError):
            cloud.login("Europe", EMAIL, "password")

    def test_correct_password_still_logs_in(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.LOGIN: _response(200, {"accessToken": "token"}),
            }
        )

        cloud.login("Europe", EMAIL, "password")

        self.assertEqual(cloud.auth_token, "token")
        self.assertEqual(cloud.requests[0][1]["password"], "password")

    def test_unrecognized_login_reply_raises_and_leaves_token_empty(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.LOGIN: _response(200, {"loginType": "somethingNew"}),
            }
        )

        with self.assertRaises(UnknownLoginResponseError):
            cloud.login("Europe", EMAIL, "password")

        self.assertEqual(cloud.auth_token, "")

    def test_null_access_token_is_rejected(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.LOGIN: _response(200, {"accessToken": None}),
            }
        )

        with self.assertRaises(UnknownLoginResponseError):
            cloud.login("Europe", EMAIL, "password")

        self.assertEqual(cloud.auth_token, "")

    def test_non_object_login_reply_is_rejected(self):
        for body in ([], ["synthetic-secret"], "ok", None, 123):
            with self.subTest(body=body):
                cloud = FakeBambuCloud(
                    {BambuUrl.LOGIN: _response(200, body)},
                )

                with self.assertRaises(UnknownLoginResponseError):
                    cloud.login("Europe", EMAIL, "password")

                self.assertEqual(cloud.auth_token, "")

    def test_non_json_login_reply_is_rejected(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.LOGIN: _response(200, {}),
            }
        )
        cloud.answers[BambuUrl.LOGIN].json.side_effect = ValueError("not json")

        with self.assertRaises(UnknownLoginResponseError):
            cloud.login("Europe", EMAIL, "password")

        self.assertEqual(cloud.auth_token, "")


if __name__ == "__main__":
    unittest.main()
