"""Authentication failures must not log token-bearing server responses."""

import logging
from unittest.mock import MagicMock

import pytest
from pybambu.bambu_cloud import (
    BambuCloud,
    CodeIncorrectError,
    UnknownLoginResponseError,
)

SECRET = "synthetic-secret-not-a-real-token"


@pytest.mark.parametrize(
    "reply",
    [{"loginType": "somethingNew"}, {}, {"accessToken": None}],
)
def test_unknown_login_reply_is_not_logged(caplog, reply):
    cloud = BambuCloud("", "", "", "")
    cloud._password = "password"
    response = MagicMock(status_code=200, text=SECRET)
    response.json.return_value = {**reply, "tfaKey": SECRET}
    cloud._post = MagicMock(return_value=response)
    with caplog.at_level(logging.DEBUG), pytest.raises(UnknownLoginResponseError):
        cloud._get_authentication_token()
    assert SECRET not in caplog.text


def test_non_object_login_reply_is_not_logged(caplog):
    cloud = BambuCloud("", "", "", "")
    cloud._password = "password"
    response = MagicMock(status_code=200, text=SECRET)
    response.json.return_value = [SECRET]
    cloud._post = MagicMock(return_value=response)
    with caplog.at_level(logging.DEBUG), pytest.raises(UnknownLoginResponseError):
        cloud._get_authentication_token()
    assert SECRET not in caplog.text


def test_code_rejection_does_not_log_response(caplog):
    cloud = BambuCloud("", "", "", "")
    response = MagicMock(status_code=400)
    response.json.return_value = {"code": 2, "accessToken": SECRET}
    cloud._post = MagicMock(return_value=response)
    with caplog.at_level(logging.DEBUG), pytest.raises(CodeIncorrectError):
        cloud._get_authentication_token_with_verification_code("123456")
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    ("status_code", "reply"),
    [
        (400, {"error": SECRET}),
        (400, {"code": 99, "accessToken": SECRET}),
        (200, {"accessToken": None, "debug": SECRET}),
        (200, {"debug": SECRET}),
    ],
)
def test_unrecognized_code_login_reply_is_not_logged(caplog, status_code, reply):
    cloud = BambuCloud("", "", "", "")
    response = MagicMock(status_code=status_code, text=SECRET)
    response.json.return_value = reply
    cloud._post = MagicMock(return_value=response)
    with caplog.at_level(logging.DEBUG), pytest.raises(UnknownLoginResponseError):
        cloud._get_authentication_token_with_verification_code("123456")
    assert SECRET not in caplog.text
