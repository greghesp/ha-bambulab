import logging

from custom_components.bambu_lab import log_redaction
from custom_components.bambu_lab.log_redaction import (
    LogObfuscationFilter,
    mask_serial,
    register_auth_token,
)


def test_redacts_serial_from_formatted_message_and_extra_fields():
    redactor = LogObfuscationFilter()
    serial = "TESTSERIAL12345678"
    redactor.add_replacement(serial, mask_serial(serial))
    record = logging.LogRecord(
        "custom_components.bambu_lab",
        logging.INFO,
        __file__,
        1,
        "Printer serial: %s",
        (serial,),
        None,
    )
    record.device = f"Printer {serial}"

    assert redactor.filter(record)
    assert record.getMessage() == "Printer serial: TEST************78"
    assert record.device == "Printer TEST************78"


def test_short_serial_is_fully_masked():
    redactor = LogObfuscationFilter()
    redactor.add_replacement("ABC12", mask_serial("ABC12"))
    record = logging.LogRecord(
        "custom_components.bambu_lab",
        logging.INFO,
        __file__,
        1,
        "Serial ABC12",
        (),
        None,
    )

    redactor.filter(record)

    assert record.getMessage() == "Serial *****"


def test_redacts_arbitrary_sensitive_value_case_insensitively():
    obfuscator = LogObfuscationFilter()
    obfuscator.add_replacement("person@example.invalid", "[EMAIL]")
    record = logging.LogRecord(
        "custom_components.bambu_lab",
        logging.INFO,
        __file__,
        1,
        "Account: %s",
        ("PERSON@EXAMPLE.INVALID",),
        None,
    )

    obfuscator.filter(record)

    assert record.getMessage() == "Account: [EMAIL]"


def test_auth_token_is_replaced_with_fixed_label(monkeypatch):
    redactor = LogObfuscationFilter()
    monkeypatch.setattr(log_redaction, "LOG_OBFUSCATION_FILTER", redactor)
    auth_token = "TEST_AUTH_TOKEN_123"
    register_auth_token(auth_token)
    record = logging.LogRecord(
        "custom_components.bambu_lab",
        logging.INFO,
        __file__,
        1,
        "Cloud token: %s",
        (auth_token,),
        None,
    )

    redactor.filter(record)

    assert record.getMessage() == "Cloud token: AUTH_TOKEN"


def test_replacements_are_applied_once_to_original_text():
    redactor = LogObfuscationFilter()
    redactor.add_replacement("token", "AUTH_TOKEN")
    redactor.add_replacement("TEST_AUTH_TOKEN_123", "AUTH_TOKEN")
    record = logging.LogRecord(
        "custom_components.bambu_lab",
        logging.INFO,
        __file__,
        1,
        "Cloud token: %s",
        ("test_auth_token_123",),
        None,
    )
    record.device = "test_auth_token_123"
    record.exc_text = "Exception: test_auth_token_123"
    record.stack_info = "Stack: test_auth_token_123"

    redactor.filter(record)

    assert record.getMessage() == "Cloud AUTH_TOKEN: AUTH_TOKEN"
    assert record.device == "AUTH_TOKEN"
    assert record.exc_text == "Exception: AUTH_TOKEN"
    assert record.stack_info == "Stack: AUTH_TOKEN"
