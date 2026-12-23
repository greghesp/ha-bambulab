from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components import ssdp
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult, section
from homeassistant.helpers import device_registry
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .account_discovery import AUTO_ADD_OPTION, account_of, configured_serials
from .const import (
    CONF_AMS_HEATERS,
    DEFAULT_FILAMENT_INVENTORY_INTERVAL,
    DEFAULT_PRINT_CACHE_MAX_MB,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_FILAMENT_INVENTORY,
    ENTRY_TYPE_MAKERWORLD,
    LOGGER,
    OPTION_FILAMENT_INVENTORY_INTERVAL,
)
from .log_redaction import install_logging_filter, register_auth_token, register_serial
from .pybambu import BambuClient, BambuCloud
from .pybambu.bambu_cloud import (
    CloudflareError,
    CodeExpiredError,
    CodeIncorrectError,
    CodeRequiredError,
    CsrfError,
    CsrfObtainError,
    CurlUnavailableError,
    IncorrectPasswordError,
    TfaCodeRequiredError,
)

CONFIG_VERSION = 3

# Options-flow menu choice for linking BIQU Panda devices (Breath, Status, PWR).
PANDA_DEVICES_MODE = "panda_devices"
# Options-flow menu choice for linking a smart plug that powers an external AMS heater.
AMS_HEATER_MODE = "ams_heater"
# Options-flow menu choice for linking Orca Cloud as a source of custom filament presets.
ORCA_CLOUD_MODE = "orca_cloud"
ORCA_UNLINK = "unlink"
# Options-flow menu choice for the account printers opt-in (account_discovery.py).
ACCOUNT_PRINTERS_MODE = "account_printers"


BOOLEAN_SELECTOR = BooleanSelector()
NUMBER_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.NUMBER))
TEXT_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
REGION_LIST = [
    SelectOptionDict(value="AsiaPacific", label="Asia Pacific"),
    SelectOptionDict(value="China", label="China"),
    SelectOptionDict(value="Europe", label="Europe"),
    SelectOptionDict(value="NorthAmerica", label="North America"),
    SelectOptionDict(value="Other", label="Other"),
]
REGION_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=REGION_LIST,
        mode=SelectSelectorMode.LIST,
    )
)


def _async_get_printer_device(hass, serial: str):
    """Find a registered printer's device entry by serial across all config
    entries. async_get_device lookups by identifier are deprecated as of HA
    2026.9 because identifiers are no longer unique across config entries."""
    dev_reg = device_registry.async_get(hass)
    for config_entry in hass.config_entries.async_entries(DOMAIN):
        for device in device_registry.async_entries_for_config_entry(
            dev_reg, config_entry.entry_id
        ):
            if (DOMAIN, serial) in device.identifiers:
                return device
    return None


def _find_cloud_device(device_list: list[dict], serial: str) -> dict | None:
    """Find a printer in the cloud device list. The account may not own it."""
    return next((device for device in device_list if device["dev_id"] == serial), None)


def _saved_cloud_device(entry: config_entries.ConfigEntry) -> dict:
    """Stand in for a configured printer missing from the cloud device list."""
    serial = entry.data["serial"]
    return {
        "dev_id": serial,
        "name": entry.options.get("name") or serial,
        "dev_access_code": entry.options.get("access_code", ""),
    }


async def _get_working_account_credentials(
    hass: HomeAssistant, username: str
) -> dict[str, dict[str, str]]:
    credentials = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.disabled_by is not None or entry.data.get(ENTRY_TYPE) in (
            ENTRY_TYPE_MAKERWORLD,
            ENTRY_TYPE_FILAMENT_INVENTORY,
        ):
            continue
        options = entry.options
        region = options.get("region", "")
        email = options.get("email", "")
        entry_username = options.get("username", "")
        auth_token = options.get("auth_token", "")
        register_auth_token(auth_token)
        if (
            not region
            or not email
            or not entry_username
            or not auth_token
            or entry_username != username
            or entry.entry_id in credentials
        ):
            continue

        cloud = BambuCloud("", "", "", "")
        authenticated = await hass.async_add_executor_job(
            cloud.test_authentication, region, email, entry_username, auth_token
        )
        if authenticated:
            credentials[entry.entry_id] = {
                "region": region,
                "email": email,
                "username": entry_username,
                "auth_token": auth_token,
            }
            break
    return credentials


class BambuLabFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = CONFIG_VERSION
    _bambu_cloud: None
    region: str = ""
    email: str = ""
    serial: str = ""
    authentication_type: str = None
    _show_existing: bool
    _logging_level: None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        if config_entry.data.get(ENTRY_TYPE) == ENTRY_TYPE_MAKERWORLD:
            return MakerWorldOptionsFlowHandler(config_entry)
        if config_entry.data.get(ENTRY_TYPE) == ENTRY_TYPE_FILAMENT_INVENTORY:
            return FilamentInventoryOptionsFlowHandler(config_entry)
        return BambuOptionsFlowHandler(config_entry)

    def __init__(self) -> None:
        install_logging_filter()
        # Set logging level to DEBUG during the configuration flow
        LOGGER.warning("Setting logging level to DEBUG")
        self.__logging_level = LOGGER.getEffectiveLevel()
        LOGGER.setLevel(logging.DEBUG)

        self._bambu_cloud = BambuCloud("", "", "", "")
        self._show_existing = False
        self._makerworld_credentials: dict[str, dict[str, str]] = {}
        self._filament_inventory_credentials: dict[str, dict[str, str]] = {}

    def __del__(self) -> None:
        # This isn't as immediate as I'd like it takes garbage collection but it'll kick in after a bit.
        LOGGER.warning("Restoring logging level")
        LOGGER.setLevel(self.__logging_level)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors = {}

        if user_input is not None:
            if user_input["printer_mode"] == "makerworld":
                return await self.async_step_makerworld(None)
            if user_input["printer_mode"] == "filament_inventory":
                return await self.async_step_filament_inventory(None)
            if user_input["printer_mode"] == "lan":
                self._bambu_cloud = BambuCloud("", "", "", "")
                return await self.async_step_Lan(None)
            if user_input["printer_mode"] == "bambu":
                self._bambu_cloud = BambuCloud("", "", "", "")
                return await self.async_step_Bambu(None)
            if user_input["printer_mode"] != "":
                return await self.async_step_Bambu_Choose_Device(None)

        if user_input is None:
            # Iterate over all existing entries and try any existing credentials to see if they work
            config_entries = self.hass.config_entries.async_entries(DOMAIN)
            for config_entry in config_entries:
                register_auth_token(config_entry.data.get("auth_token"))
                register_auth_token(config_entry.options.get("auth_token"))
            LOGGER.debug(
                f"Found {len(config_entries)} existing config entries for the integration."
            )
            existing_makerworld_accounts = {
                config_entry.data.get("username")
                for config_entry in config_entries
                if config_entry.data.get(ENTRY_TYPE) == ENTRY_TYPE_MAKERWORLD
            }
            existing_filament_inventory_accounts = {
                config_entry.data.get("username")
                for config_entry in config_entries
                if config_entry.data.get(ENTRY_TYPE) == ENTRY_TYPE_FILAMENT_INVENTORY
            }
            for config_entry in config_entries:
                if config_entry.data.get(ENTRY_TYPE) in (
                    ENTRY_TYPE_MAKERWORLD,
                    ENTRY_TYPE_FILAMENT_INVENTORY,
                ):
                    continue
                if (
                    config_entry.options.get("region", "") != ""
                    and config_entry.options.get("email", "") != ""
                    and config_entry.options.get("username", "") != ""
                    and config_entry.options.get("auth_token", "") != ""
                ):
                    LOGGER.debug(
                        f"Testing credentials from existing entry id: {config_entry.entry_id}"
                    )
                    default_region = config_entry.options["region"]
                    default_email = config_entry.options["email"]
                    username = config_entry.options["username"]
                    auth_token = config_entry.options["auth_token"]
                    # test_authentication() leaves the tested credentials on the client, so use a
                    # fresh one per entry to keep a later entry from replacing a working account.
                    cloud = BambuCloud("", "", "", "")
                    if await self.hass.async_add_executor_job(
                        cloud.test_authentication,
                        default_region,
                        default_email,
                        username,
                        auth_token,
                    ):
                        LOGGER.debug("Found working credentials.")
                        if self.email == "":
                            self.region = default_region
                            self.email = default_email
                            self._bambu_cloud = cloud
                        if username not in existing_makerworld_accounts:
                            self._makerworld_credentials.setdefault(
                                username,
                                {
                                    "region": default_region,
                                    "email": default_email,
                                    "username": username,
                                    "auth_token": auth_token,
                                },
                            )
                        if username not in existing_filament_inventory_accounts:
                            self._filament_inventory_credentials.setdefault(
                                username,
                                {
                                    "region": default_region,
                                    "email": default_email,
                                    "username": username,
                                    "auth_token": auth_token,
                                },
                            )

        # Build form
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()

        default_option = ""
        if self.email != "":
            default_option = self.email
            modes = [
                SelectOptionDict(value="bambu", label=""),
                SelectOptionDict(value=self.email, label=self.email),
                SelectOptionDict(value="lan", label=""),
            ]
        else:
            default_option = "bambu"
            modes = [
                SelectOptionDict(value="bambu", label=""),
                SelectOptionDict(value="lan", label=""),
            ]
        if self._makerworld_credentials:
            modes.append(SelectOptionDict(value="makerworld", label=""))
        if self._filament_inventory_credentials:
            modes.append(SelectOptionDict(value="filament_inventory", label=""))
        selector = SelectSelector(
            SelectSelectorConfig(
                options=modes,
                translation_key="configuration_type",
                mode=SelectSelectorMode.LIST,
            )
        )
        fields[vol.Required("printer_mode", default=default_option)] = selector

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            last_step=False,
        )

    async def async_step_makerworld(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if not self._makerworld_credentials:
            return self.async_abort(reason="no_working_credentials")

        if user_input is not None:
            credentials = self._makerworld_credentials[user_input["username"]]
            await self.async_set_unique_id(f"makerworld_{credentials['username']}")
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title="MakerWorld",
                data={ENTRY_TYPE: ENTRY_TYPE_MAKERWORLD, **credentials},
            )

        account_options = [
            SelectOptionDict(value=username, label=credentials["email"] or username)
            for username, credentials in self._makerworld_credentials.items()
        ]
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[vol.Required("username")] = SelectSelector(
            SelectSelectorConfig(options=account_options, mode=SelectSelectorMode.LIST)
        )
        return self.async_show_form(
            step_id="makerworld", data_schema=vol.Schema(fields)
        )

    async def async_step_filament_inventory(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if not self._filament_inventory_credentials:
            return self.async_abort(reason="no_working_credentials")

        if user_input is not None:
            credentials = self._filament_inventory_credentials[user_input["username"]]
            await self.async_set_unique_id(
                f"filament_inventory_{credentials['username']}"
            )
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title="Filament Inventory",
                data={ENTRY_TYPE: ENTRY_TYPE_FILAMENT_INVENTORY, **credentials},
                options={
                    OPTION_FILAMENT_INVENTORY_INTERVAL: DEFAULT_FILAMENT_INVENTORY_INTERVAL
                },
            )

        account_options = [
            SelectOptionDict(value=username, label=credentials["email"] or username)
            for username, credentials in self._filament_inventory_credentials.items()
        ]
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[vol.Required("username")] = SelectSelector(
            SelectSelectorConfig(options=account_options, mode=SelectSelectorMode.LIST)
        )
        return self.async_show_form(
            step_id="filament_inventory", data_schema=vol.Schema(fields)
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        entry = self._get_reconfigure_entry()
        entry_type = entry.data.get(ENTRY_TYPE)
        if entry_type not in (ENTRY_TYPE_MAKERWORLD, ENTRY_TYPE_FILAMENT_INVENTORY):
            return self.async_abort(reason="reconfigure_not_supported")

        username = entry.data.get("username", "")
        credentials = await _get_working_account_credentials(self.hass, username)
        if not credentials:
            return self.async_abort(reason="no_working_credentials")

        if user_input is not None:
            updated_data = {
                **entry.data,
                **credentials[user_input["credential_source"]],
            }
            options = dict(entry.options)
            if entry_type == ENTRY_TYPE_FILAMENT_INVENTORY:
                options[OPTION_FILAMENT_INVENTORY_INTERVAL] = max(
                    1, int(user_input[OPTION_FILAMENT_INVENTORY_INTERVAL])
                )
            self.hass.config_entries.async_update_entry(
                entry, data=updated_data, options=options
            )
            await self.hass.config_entries.async_reload(entry.entry_id)
            return self.async_abort(reason="reconfigure_successful")

        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[vol.Required("credential_source")] = SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(
                        value=source_id, label=source["email"] or source_id
                    )
                    for source_id, source in credentials.items()
                ],
                mode=SelectSelectorMode.LIST,
            )
        )
        if entry_type == ENTRY_TYPE_FILAMENT_INVENTORY:
            interval = entry.options.get(
                OPTION_FILAMENT_INVENTORY_INTERVAL, DEFAULT_FILAMENT_INVENTORY_INTERVAL
            )
            fields[
                vol.Required(OPTION_FILAMENT_INVENTORY_INTERVAL, default=str(interval))
            ] = NUMBER_SELECTOR
        step_id = (
            "makerworld"
            if entry_type == ENTRY_TYPE_MAKERWORLD
            else "filament_inventory"
        )
        return self.async_show_form(step_id=step_id, data_schema=vol.Schema(fields))

    async def async_step_Bambu(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors = {}
        default_region = self.region
        default_email = self.email

        if user_input is not None:
            try:
                if user_input.get("newCode", False):
                    await self.hass.async_add_executor_job(
                        self._bambu_cloud.request_new_code
                    )
                    # The requested code arrives by email/SMS and only the code login accepts it.
                    self.authentication_type = "verifyCode"

                elif self.authentication_type == "verifyCode":
                    if user_input.get("verifyCode", "") != "":
                        await self.hass.async_add_executor_job(
                            self._bambu_cloud.login_with_verification_code,
                            user_input["verifyCode"],
                        )
                        register_auth_token(self._bambu_cloud.auth_token)
                        return await self.async_step_Bambu_Choose_Device(None)
                    else:
                        errors["base"] = "code_needed"

                elif self.authentication_type == "tfaCode":
                    if user_input.get("tfaCode", "") != "":
                        await self.hass.async_add_executor_job(
                            self._bambu_cloud.login_with_2fa_code, user_input["tfaCode"]
                        )
                        register_auth_token(self._bambu_cloud.auth_token)
                        return await self.async_step_Bambu_Choose_Device(None)
                    else:
                        errors["base"] = "code_needed"

                else:
                    self.region = user_input["region"]
                    self.email = user_input["email"]
                    await self.hass.async_add_executor_job(
                        self._bambu_cloud.login,
                        user_input["region"],
                        user_input["email"],
                        user_input.get("password", ""),
                    )
                    register_auth_token(self._bambu_cloud.auth_token)
                    return await self.async_step_Bambu_Choose_Device(None)

            # Handle possible failure cases
            except CloudflareError:
                return self.async_abort(reason="cloudflare")
            except CurlUnavailableError:
                return self.async_abort(reason="curl_unavailable")
            except CodeExpiredError:
                errors["base"] = "code_expired"
                # Fall through to form generation to ask for verification code
            except CodeIncorrectError:
                errors["base"] = "code_incorrect"
                # Fall through to form generation to ask for verification code
            except CodeRequiredError:
                self.authentication_type = "verifyCode"
                errors["base"] = "verifyCode"
                # Fall through to form generation to ask for verification code
            except IncorrectPasswordError:
                errors["base"] = "incorrect_password"
                # Fall through to form generation to ask for the password again
            except TfaCodeRequiredError:
                self.authentication_type = "tfaCode"
                errors["base"] = "tfaCode"
                # Fall through to form generation to ask for verification code
            except CsrfError, CsrfObtainError:
                # The 2FA endpoint lives on the website host (bambulab.com), which now
                # requires a CSRF cookie that the API host never issues, so the code is
                # rejected before it is ever evaluated. The API host still accepts code
                # login, so request a code and fall back to that flow.
                LOGGER.warning(
                    "2FA endpoint blocked by CSRF. Falling back to code login."
                )
                try:
                    await self.hass.async_add_executor_job(
                        self._bambu_cloud.request_new_code
                    )
                    self.authentication_type = "verifyCode"
                    errors["base"] = "tfa_csrf_fallback"
                except Exception as e:
                    LOGGER.error(
                        f"Fallback code request failed with error code {e.args}"
                    )
                    errors["base"] = "cannot_connect"
                # Fall through to form generation to ask for verification code
            except Exception as e:
                LOGGER.error(f"Failed to connect with error code {e.args}")
                errors["base"] = "cannot_connect"

        # Build form
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        if self.authentication_type is None:
            default_region = (
                default_region if user_input is None else user_input.get("region", "")
            )
            fields[vol.Required("region", default=default_region)] = REGION_SELECTOR
            default_email = (
                default_email if user_input is None else user_input.get("email", "")
            )
            fields[vol.Required("email", default=default_email)] = TEXT_SELECTOR
            default_password = (
                "" if user_input is None else user_input.get("password", "")
            )
            # A blank password logs in with an email/SMS code. The frontend won't submit an empty
            # required field, and leaves a cleared optional one out, which a default would refill.
            fields[
                vol.Optional(
                    "password", description={"suggested_value": default_password}
                )
            ] = PASSWORD_SELECTOR
        elif self.authentication_type == "verifyCode":
            fields[vol.Optional("newCode")] = BOOLEAN_SELECTOR
            fields[vol.Optional("verifyCode", default="")] = TEXT_SELECTOR
        elif self.authentication_type == "tfaCode":
            fields[vol.Optional("newCode")] = BOOLEAN_SELECTOR
            fields[vol.Optional("tfaCode", default="")] = TEXT_SELECTOR

        return self.async_show_form(
            step_id="Bambu",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            last_step=False,
        )

    async def async_step_Bambu_Choose_Device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors = {}
        LOGGER.debug("async_step_Bambu_Choose_Device")

        if user_input is not None:
            self.serial = user_input["serial"]
            return await self.async_step_Bambu_Lan(None)

        device_list = await self.hass.async_add_executor_job(
            self._bambu_cloud.get_device_list
        )
        if device_list is None:
            return self.async_abort(reason="device_list_failed")

        for device in device_list:
            register_serial(device.get("dev_id"))

        printer_list = []
        for device in device_list:
            hadevice = _async_get_printer_device(self.hass, device["dev_id"])
            if hadevice is None:
                LOGGER.debug(f"Printer {device['dev_id']} found.")
                printer_list.append(
                    SelectOptionDict(
                        value=device["dev_id"],
                        label=f"{device['name']}: {device['dev_id']}",
                    )
                )
            else:
                LOGGER.debug(f"Printer {device['dev_id']} already registered with HA.")
                if self._show_existing:
                    printer_list.append(
                        SelectOptionDict(
                            value=device["dev_id"],
                            label=f"{device['name']}: {device['dev_id']} (already registered)",
                        )
                    )

        printer_selector = SelectSelector(
            SelectSelectorConfig(options=printer_list, mode=SelectSelectorMode.LIST)
        )

        LOGGER.debug(f"Printer count = {len(printer_list)}")
        if len(printer_list) == 0:
            if self._show_existing:
                return self.async_abort(reason="no_printers")

            LOGGER.debug("No unregistered printers found. Re-showing with full list.")
            self._show_existing = True
            return await self.async_step_Bambu_Choose_Device(None)

        # Build form
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[vol.Required("serial")] = printer_selector

        return self.async_show_form(
            step_id="Bambu_Choose_Device",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            last_step=False,
        )

    async def async_step_Bambu_Lan(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors = {}
        LOGGER.debug("async_step_Bambu_Lan")

        device_list = await self.hass.async_add_executor_job(
            self._bambu_cloud.get_device_list
        )
        if device_list is None:
            return self.async_abort(reason="device_list_failed")

        device = _find_cloud_device(device_list, self.serial)
        if device is None:
            LOGGER.error(f"Unable to find device for serial: {self.serial}")
            return self.async_abort(reason="device_not_found")

        device_type = self._bambu_cloud.get_device_type_from_device_product_name(
            device["dev_product_name"]
        )
        default_host = ""
        LOGGER.debug(
            "Config Flow async_step_Bambu_Lan: Testing cloud mqtt to get printer IP address"
        )
        config = {
            "region": self.region,
            "email": self.email,
            "username": self._bambu_cloud.username,
            "host": "",
            "local_mqtt": False,
            "auth_token": self._bambu_cloud.auth_token,
            "device_type": device_type,
            "serial": device["dev_id"],
        }
        bambu = BambuClient(config)
        result = await bambu.try_connection()
        if result == 0:
            default_host = bambu.get_device().info.ip_address
        elif result == -1:  # Timeout
            errors["base"] = "cannot_connect_cloud_timeout"
        elif result == 5:  # Access denied
            errors["base"] = "cannot_connect_cloud_access_denied"
        elif result == 111:  # Connection refused
            errors["base"] = "cannot_connect_cloud_connection_refused"
        elif result == 113:  # Address unreachable
            errors["base"] = "cannot_connect_cloud_address_unreachable"
        else:
            errors["base"] = "cannot_connect_cloud_unknown"

        if user_input is not None:
            if result == 0:
                force_ip = False
                if user_input.get("local_mqtt", False) or not user_input.get(
                    "skip_local_mqtt", False
                ):
                    LOGGER.debug(
                        f"Config Flow async_step_Bambu_Lan: Testing local mqtt to '{user_input.get('host', '')}'"
                    )
                    config = {
                        "access_code": user_input["access_code"],
                        "device_type": device_type,
                        "host": user_input["host"],
                        "local_mqtt": True,
                        "region": self.region,
                        "serial": device["dev_id"],
                        "disable_ssl_verify": user_input["advanced"][
                            "disable_ssl_verify"
                        ],
                    }
                    bambu = BambuClient(config)
                    result = await bambu.try_connection()
                    if result == 0:
                        force_ip = (
                            user_input["host"] != bambu.get_device().info.ip_address
                        )
                    elif result == -1:  # Timeout
                        errors["base"] = "cannot_connect_local_timeout"
                    elif result == 5:  # Access denied
                        errors["base"] = "cannot_connect_local_access_denied"
                    elif result == 7:  # Incorrect serial number
                        errors["base"] = "cannot_connect_local_incorrect_serial"
                    elif result == 111:  # Connection refused
                        errors["base"] = "cannot_connect_local_incorrect_address"
                    elif result == 113:  # Connection refused
                        errors["base"] = "cannot_connect_local_address_unreachable"
                    else:
                        errors["base"] = "cannot_connect_local_unknown"
                else:
                    user_input["host"] = ""

                if result == 0:
                    if self._show_existing:
                        # Replace any existing entry for this printer. Match on our own entries rather than
                        # the device's, as other integrations can share the device before HA 2026.9.
                        for config_entry in self.hass.config_entries.async_entries(
                            DOMAIN
                        ):
                            if config_entry.data.get("serial") != device["dev_id"]:
                                continue
                            LOGGER.debug(
                                f"Removing existing config_entry: {config_entry.entry_id}"
                            )
                            try:
                                await self.hass.config_entries.async_remove(
                                    config_entry.entry_id
                                )
                                LOGGER.debug("Successfully removed config entry.")
                            except Exception as e:
                                LOGGER.error("Failed to remove config entry: %s", e)

                    printer_name = device["name"]
                    LOGGER.debug(f"Config Flow: Writing entry for '{printer_name}'")
                    data = {"device_type": device_type, "serial": device["dev_id"]}
                    options = {
                        "region": self.region,
                        "email": self.email,
                        "username": self._bambu_cloud.username,
                        "name": printer_name,
                        "host": user_input.get("host", ""),
                        "local_mqtt": user_input.get("local_mqtt", False),
                        "auth_token": self._bambu_cloud.auth_token,
                        "access_code": user_input["access_code"],
                        "print_cache_count": max(
                            -1, int(user_input["print_cache_count"])
                        ),
                        "print_cache_max_mb": max(
                            0, int(user_input.get("print_cache_max_mb", 0))
                        ),
                        "timelapse_cache_count": max(
                            -1, int(user_input["timelapse_cache_count"])
                        ),
                        "usage_hours": float(user_input["usage_hours"]),
                        "disable_ssl_verify": user_input["advanced"][
                            "disable_ssl_verify"
                        ],
                        "enable_firmware_update": user_input["advanced"][
                            "enable_firmware_update"
                        ],
                        "register_cards": user_input["advanced"].get(
                            "register_cards", True
                        ),
                        "force_ip": force_ip,
                    }

                    title = device["dev_id"]
                    return self.async_create_entry(
                        title=title, data=data, options=options
                    )

        default_host = default_host if user_input is None else user_input["host"]
        default_access_code = (
            device["dev_access_code"]
            if user_input is None
            else user_input["access_code"]
        )
        default_print_cache_count = (
            "100" if user_input is None else user_input["print_cache_count"]
        )
        default_timelapse_cache_count = (
            "1" if user_input is None else user_input["timelapse_cache_count"]
        )
        default_usage_hours = "0" if user_input is None else user_input["usage_hours"]
        default_disable_ssl_verify = (
            False
            if user_input is None
            else user_input.get("advanced", {}).get("disable_ssl_verify", "")
        )
        default_enable_firmware_update = (
            False
            if user_input is None
            else user_input.get("advanced", {}).get("enable_firmware_update", "")
        )
        default_register_cards = (
            True
            if user_input is None
            else user_input.get("advanced", {}).get("register_cards", True)
        )

        # Build form
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[vol.Optional("local_mqtt", default=False)] = BOOLEAN_SELECTOR
        fields[vol.Optional("skip_local_mqtt", default=False)] = BOOLEAN_SELECTOR
        fields[vol.Optional("host", default=default_host)] = TEXT_SELECTOR
        fields[vol.Optional("access_code", default=default_access_code)] = TEXT_SELECTOR
        fields[
            vol.Optional("print_cache_count", default=str(default_print_cache_count))
        ] = NUMBER_SELECTOR
        fields[
            vol.Optional(
                "print_cache_max_mb",
                default=str(
                    DEFAULT_PRINT_CACHE_MAX_MB
                    if user_input is None
                    else user_input.get(
                        "print_cache_max_mb", DEFAULT_PRINT_CACHE_MAX_MB
                    )
                ),
            )
        ] = NUMBER_SELECTOR
        fields[
            vol.Optional(
                "timelapse_cache_count", default=str(default_timelapse_cache_count)
            )
        ] = NUMBER_SELECTOR
        fields[vol.Optional("usage_hours", default=default_usage_hours)] = (
            NUMBER_SELECTOR
        )
        fields[vol.Required("advanced")] = section(
            vol.Schema(
                {
                    vol.Required(
                        "disable_ssl_verify", default=default_disable_ssl_verify
                    ): BOOLEAN_SELECTOR,
                    vol.Required(
                        "enable_firmware_update", default=default_enable_firmware_update
                    ): BOOLEAN_SELECTOR,
                    vol.Required(
                        "register_cards", default=default_register_cards
                    ): BOOLEAN_SELECTOR,
                }
            ),
            {"collapsed": True},
        )

        return self.async_show_form(
            step_id="Bambu_Lan",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            last_step=True,
        )

    async def async_step_Lan(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors = {}

        if user_input is not None:
            # Serial must be upper case to work
            user_input["serial"] = user_input["serial"].upper()
            register_serial(user_input["serial"])

            LOGGER.debug(
                f"Config Flow async_step_Lan: Testing local mqtt to '{user_input.get('host', '')}'"
            )
            config = {
                "access_code": user_input["access_code"],
                "serial": user_input["serial"],
                "host": user_input["host"],
                "local_mqtt": True,
                "disable_ssl_verify": user_input["advanced"]["disable_ssl_verify"],
            }
            bambu = BambuClient(config)
            result = await bambu.try_connection()

            if result == 0:
                force_ip = user_input["host"] != bambu.get_device().info.ip_address

                # A second entry for the same printer would clash with the first one's
                # entities, so update the existing entry's connection details instead.
                existing_entry = self._existing_printer_entry(user_input["serial"])
                if existing_entry is not None:
                    LOGGER.debug(
                        f"Config Flow: Updating existing entry {existing_entry.entry_id}"
                    )
                    return self.async_update_reload_and_abort(
                        existing_entry,
                        options={
                            **existing_entry.options,
                            "host": user_input["host"],
                            "local_mqtt": True,
                            "access_code": user_input["access_code"],
                            "disable_ssl_verify": user_input["advanced"][
                                "disable_ssl_verify"
                            ],
                            "force_ip": force_ip,
                        },
                        reason="already_configured_updated",
                    )

                printer_name = (
                    f"{bambu.get_device().info.device_type}-{user_input['serial']}"
                )
                LOGGER.debug(f"Config Flow: Writing entry for '{printer_name}'")
                data = {
                    "device_type": bambu.get_device().info.device_type,
                    "serial": user_input["serial"],
                }
                options = {
                    "region": "",
                    "email": "",
                    "username": "",
                    "name": printer_name,
                    "host": user_input["host"],
                    "local_mqtt": True,
                    "auth_token": "",
                    "access_code": user_input["access_code"],
                    "print_cache_count": max(-1, int(user_input["print_cache_count"])),
                    "print_cache_max_mb": max(
                        0, int(user_input.get("print_cache_max_mb", 0))
                    ),
                    "timelapse_cache_count": max(
                        -1, int(user_input["timelapse_cache_count"])
                    ),
                    "usage_hours": float(user_input["usage_hours"]),
                    "disable_ssl_verify": user_input["advanced"]["disable_ssl_verify"],
                    "enable_firmware_update": user_input["advanced"][
                        "enable_firmware_update"
                    ],
                    "register_cards": user_input["advanced"].get(
                        "register_cards", True
                    ),
                    "force_ip": force_ip,
                }

                title = user_input["serial"]
                return self.async_create_entry(title=title, data=data, options=options)
            elif result == -1:  # Timeout
                errors["base"] = "cannot_connect_local_timeout"
            elif result == 5:  # Access denied
                errors["base"] = "cannot_connect_local_access_denied"
            elif result == 7:  # Incorrect serial number
                errors["base"] = "cannot_connect_local_incorrect_serial"
            elif result == 111:  # Connection refused
                errors["base"] = "cannot_connect_local_incorrect_address"
            elif result == 113:  # Connection refused
                errors["base"] = "cannot_connect_local_address_unreachable"
            else:
                errors["base"] = "cannot_connect_local_unknown"

        default_host = "" if user_input is None else user_input.get("host", "")
        default_serial = "" if user_input is None else user_input.get("serial", "")
        default_access_code = (
            "" if user_input is None else user_input.get("access_code", "")
        )
        default_print_cache_count = (
            "100" if user_input is None else int(user_input["print_cache_count"])
        )
        default_timelapse_cache_count = (
            "1" if user_input is None else int(user_input["timelapse_cache_count"])
        )
        default_usage_hours = "0" if user_input is None else user_input["usage_hours"]
        default_disable_ssl_verify = (
            False
            if user_input is None
            else user_input.get("advanced", {}).get("disable_ssl_verify", "")
        )
        default_enable_firmware_update = (
            False
            if user_input is None
            else user_input.get("advanced", {}).get("enable_firmware_update", "")
        )
        default_register_cards = (
            True
            if user_input is None
            else user_input.get("advanced", {}).get("register_cards", True)
        )

        # Build form
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[vol.Required("host", default=default_host)] = TEXT_SELECTOR
        fields[vol.Required("serial", default=default_serial)] = TEXT_SELECTOR
        fields[vol.Required("access_code", default=default_access_code)] = TEXT_SELECTOR
        fields[
            vol.Optional("print_cache_count", default=str(default_print_cache_count))
        ] = NUMBER_SELECTOR
        fields[
            vol.Optional(
                "print_cache_max_mb",
                default=str(
                    DEFAULT_PRINT_CACHE_MAX_MB
                    if user_input is None
                    else user_input.get(
                        "print_cache_max_mb", DEFAULT_PRINT_CACHE_MAX_MB
                    )
                ),
            )
        ] = NUMBER_SELECTOR
        fields[
            vol.Optional(
                "timelapse_cache_count", default=str(default_timelapse_cache_count)
            )
        ] = NUMBER_SELECTOR
        fields[vol.Optional("usage_hours", default=default_usage_hours)] = (
            NUMBER_SELECTOR
        )
        fields[vol.Required("advanced")] = section(
            vol.Schema(
                {
                    vol.Required(
                        "disable_ssl_verify", default=default_disable_ssl_verify
                    ): BOOLEAN_SELECTOR,
                    vol.Required(
                        "enable_firmware_update", default=default_enable_firmware_update
                    ): BOOLEAN_SELECTOR,
                    vol.Required(
                        "register_cards", default=default_register_cards
                    ): BOOLEAN_SELECTOR,
                }
            ),
            {"collapsed": True},
        )

        return self.async_show_form(
            step_id="Lan",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            last_step=True,
        )

    def _existing_printer_entry(self, serial: str) -> config_entries.ConfigEntry | None:
        """Return this integration's entry for the printer with this serial, if any."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.data.get("serial") == serial:
                return entry
        return None

    async def async_step_ssdp(self, discovery_info: ssdp.SsdpServiceInfo) -> FlowResult:
        LOGGER.debug("async_step_ssdp")
        return await self.async_step_user()

    async def async_step_integration_discovery(
        self, discovery_info: dict[str, Any]
    ) -> FlowResult:
        """A printer on a Bambu account Home Assistant already uses (account_discovery.py).

        It shows up under Discovered and is only added once someone confirms it, in
        cloud mode with the same account sign-in.
        """
        serial = discovery_info["serial"]
        await self.async_set_unique_id(serial)
        self._abort_if_unique_id_configured()
        if serial in configured_serials(self.hass):
            return self.async_abort(reason="already_configured")
        account = discovery_info["account"]
        if not account.get("username") or not account.get("auth_token"):
            return self.async_abort(reason="no_printers")
        self._account_printer = discovery_info
        self.context["title_placeholders"] = {"name": discovery_info["name"]}
        # The user opted in to adding account printers without being asked.
        return await self.async_step_account_printer(
            {} if discovery_info.get("auto_add") else None
        )

    async def async_step_account_printer(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask before adding a printer found on the Bambu account."""
        discovery_info = self._account_printer
        if user_input is None:
            return self.async_show_form(
                step_id="account_printer",
                description_placeholders={
                    "name": discovery_info["name"],
                    "model": discovery_info["dev_product_name"] or "-",
                },
            )
        serial = discovery_info["serial"]
        account = discovery_info["account"]
        device_type = self._bambu_cloud.get_device_type_from_device_product_name(
            discovery_info["dev_product_name"]
        )
        # Read the printer's LAN address over the cloud, as the manual cloud flow does,
        # so camera and file features have it. Cloud mode works without it.
        host = ""
        bambu = BambuClient(
            {
                "region": account.get("region", ""),
                "email": account.get("email", ""),
                "username": account["username"],
                "host": "",
                "local_mqtt": False,
                "auth_token": account["auth_token"],
                "device_type": device_type,
                "serial": serial,
            }
        )
        # try_connection blocks while it waits for the printer (up to 10 s for one that
        # is offline), so it runs in a worker thread with its own event loop.
        try:
            if (
                await self.hass.async_add_executor_job(
                    asyncio.run, bambu.try_connection()
                )
                == 0
            ):
                host = bambu.get_device().info.ip_address or ""
        except Exception:
            LOGGER.debug(f"Could not read the address of {serial} over the cloud")
        return self.async_create_entry(
            title=serial,
            data={"device_type": device_type, "serial": serial},
            options={
                **account,
                "name": discovery_info["name"],
                "host": host,
                "local_mqtt": False,
                "access_code": discovery_info["access_code"],
                "print_cache_count": 100,
                "print_cache_max_mb": DEFAULT_PRINT_CACHE_MAX_MB,
                "timelapse_cache_count": 1,
                "usage_hours": 0.0,
                "disable_ssl_verify": False,
                "enable_firmware_update": False,
                "register_cards": True,
                "force_ip": False,
                AUTO_ADD_OPTION: bool(discovery_info.get("auto_add")),
            },
        )


class BambuOptionsFlowHandler(config_entries.OptionsFlow):
    region: str = ""
    email: str = ""
    authentication_type: str = None
    _logging_level: None
    _config_entry: config_entries.ConfigEntry = None
    # A pybambu.orca_cloud.PkceChallenge while an Orca Cloud sign-in is in progress.
    _orca_pkce = None
    _orca_authorize_url: str = ""
    _orca_refresh_token: str = ""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        register_serial(config_entry.data.get("serial"))
        register_auth_token(config_entry.data.get("auth_token"))
        register_auth_token(config_entry.options.get("auth_token"))
        install_logging_filter()
        # Set logging level to DEBUG during the configuration flow
        LOGGER.warning("Setting logging level to DEBUG")
        self.__logging_level = LOGGER.getEffectiveLevel()
        LOGGER.setLevel(logging.DEBUG)

        self._config_entry = config_entry
        self.region = self._config_entry.options.get("region", "")
        self.email = self._config_entry.options.get("email", "")

        self._bambu_cloud = BambuCloud("", "", "", "")

        LOGGER.debug(self._config_entry)

    def __del__(self) -> None:
        # This isn't as immediate as I'd like it takes garbage collection but it'll kick in after a bit.
        LOGGER.warning("Restoring logging level")
        LOGGER.setLevel(self.__logging_level)

    async def async_step_init(self, user_input: None = None) -> FlowResult:
        errors = {}

        if user_input is not None:
            if user_input["printer_mode"] == PANDA_DEVICES_MODE:
                return await self.async_step_panda_devices(None)
            elif user_input["printer_mode"] == AMS_HEATER_MODE:
                return await self.async_step_ams_heater(None)
            elif user_input["printer_mode"] == ORCA_CLOUD_MODE:
                return await self.async_step_orca_cloud(None)
            elif user_input["printer_mode"] == ACCOUNT_PRINTERS_MODE:
                return await self.async_step_account_printers(None)
            elif user_input["printer_mode"] == "lan":
                self._bambu_cloud = BambuCloud("", "", "", "")
                return await self.async_step_Lan(None)
            elif user_input["printer_mode"] == "bambu":
                self._bambu_cloud = BambuCloud("", "", "", "")
                return await self.async_step_Bambu(None)
            elif user_input["printer_mode"] != "":
                return await self.async_step_Bambu_Lan(None)

        if user_input is None:
            # Only offer a saved account whose login still works. Choosing one Bambu Cloud
            # now rejects can only fail at the next step.
            self.email = ""
            # Iterate over all existing entries and try any existing credentials to see if they work
            config_entries = self.hass.config_entries.async_entries(DOMAIN)
            LOGGER.debug(
                f"Found {len(config_entries)} existing config entries for the integration."
            )
            for config_entry in config_entries:
                if (
                    config_entry.options.get("region", "") != ""
                    and config_entry.options.get("email", "") != ""
                    and config_entry.options.get("username", "") != ""
                    and config_entry.options.get("auth_token", "") != ""
                ):
                    LOGGER.debug(
                        f"Testing credentials from existing entry id: {config_entry.entry_id}"
                    )
                    region = config_entry.options["region"]
                    email = config_entry.options["email"]
                    username = config_entry.options["username"]
                    auth_token = config_entry.options["auth_token"]
                    register_auth_token(auth_token)
                    if await self.hass.async_add_executor_job(
                        self._bambu_cloud.test_authentication,
                        region,
                        email,
                        username,
                        auth_token,
                    ):
                        LOGGER.debug("Found working credentials.")
                        self.region = region
                        self.email = email
                        self._bambu_cloud = BambuCloud(
                            region, email, username, auth_token
                        )
                        break

            if (
                self.email == ""
                and self._config_entry.options.get("auth_token", "") != ""
            ):
                LOGGER.warning(
                    "Bambu Cloud did not accept the saved login. Asking to log in again."
                )
                errors["base"] = "saved_login_failed"

        # Build form
        default_option = ""
        if self.email != "":
            default_option = (
                self.email if self._config_entry.options["auth_token"] != "" else "lan"
            )
            modes = [
                SelectOptionDict(value="bambu", label=""),
                SelectOptionDict(value=self.email, label=self.email),
                SelectOptionDict(value="lan", label=""),
            ]
        else:
            default_option = (
                "bambu" if self._config_entry.options["auth_token"] != "" else "lan"
            )
            modes = [
                SelectOptionDict(value="bambu", label=""),
                SelectOptionDict(value="lan", label=""),
            ]
        modes.append(SelectOptionDict(value=PANDA_DEVICES_MODE, label=""))
        if self._ams_heater_choices():
            modes.append(SelectOptionDict(value=AMS_HEATER_MODE, label=""))
        modes.append(SelectOptionDict(value=ORCA_CLOUD_MODE, label=""))
        if account_of(self._config_entry):
            modes.append(SelectOptionDict(value=ACCOUNT_PRINTERS_MODE, label=""))

        selector = SelectSelector(
            SelectSelectorConfig(
                options=modes,
                translation_key="configuration_type",
                mode=SelectSelectorMode.LIST,
            )
        )
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[vol.Required("printer_mode", default=default_option)] = selector

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            last_step=False,
        )

    async def async_step_Bambu(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors = {}

        if user_input is not None:
            try:
                if user_input.get("newCode", False):
                    await self.hass.async_add_executor_job(
                        self._bambu_cloud.request_new_code
                    )
                    # The requested code arrives by email/SMS and only the code login accepts it.
                    self.authentication_type = "verifyCode"

                elif self.authentication_type == "verifyCode":
                    if user_input.get("verifyCode", "") != "":
                        await self.hass.async_add_executor_job(
                            self._bambu_cloud.login_with_verification_code,
                            user_input["verifyCode"],
                        )
                        register_auth_token(self._bambu_cloud.auth_token)
                        return await self.async_step_Bambu_Lan(None)
                    else:
                        errors["base"] = "code_needed"

                elif self.authentication_type == "tfaCode":
                    if user_input.get("tfaCode", "") != "":
                        await self.hass.async_add_executor_job(
                            self._bambu_cloud.login_with_2fa_code, user_input["tfaCode"]
                        )
                        register_auth_token(self._bambu_cloud.auth_token)
                        return await self.async_step_Bambu_Lan(None)
                    else:
                        errors["base"] = "code_needed"

                else:
                    self.region = user_input["region"]
                    self.email = user_input["email"]
                    await self.hass.async_add_executor_job(
                        self._bambu_cloud.login,
                        user_input["region"],
                        user_input["email"],
                        user_input.get("password", ""),
                    )
                    register_auth_token(self._bambu_cloud.auth_token)
                    return await self.async_step_Bambu_Lan(None)

            # Handle possible failure cases
            except CloudflareError:
                return self.async_abort(reason="cloudflare")
            except CurlUnavailableError:
                return self.async_abort(reason="curl_unavailable")
            except CodeExpiredError:
                errors["base"] = "code_expired"
                # Fall through to form generation to ask for verification code
            except CodeIncorrectError:
                errors["base"] = "code_incorrect"
                # Fall through to form generation to ask for verification code
            except CodeRequiredError:
                self.authentication_type = "verifyCode"
                errors["base"] = "verifyCode"
                # Fall through to form generation to ask for verification code
            except IncorrectPasswordError:
                errors["base"] = "incorrect_password"
                # Fall through to form generation to ask for the password again
            except TfaCodeRequiredError:
                self.authentication_type = "tfaCode"
                errors["base"] = "tfaCode"
                # Fall through to form generation to ask for verification code
            except CsrfError, CsrfObtainError:
                # The 2FA endpoint lives on the website host (bambulab.com), which now
                # requires a CSRF cookie that the API host never issues, so the code is
                # rejected before it is ever evaluated. The API host still accepts code
                # login, so request a code and fall back to that flow.
                LOGGER.warning(
                    "2FA endpoint blocked by CSRF. Falling back to code login."
                )
                try:
                    await self.hass.async_add_executor_job(
                        self._bambu_cloud.request_new_code
                    )
                    self.authentication_type = "verifyCode"
                    errors["base"] = "tfa_csrf_fallback"
                except Exception as e:
                    LOGGER.error(
                        f"Fallback code request failed with error code {e.args}"
                    )
                    errors["base"] = "cannot_connect"
                # Fall through to form generation to ask for verification code
            except Exception as e:
                LOGGER.error(f"Failed to connect with error code {e.args}")
                errors["base"] = "cannot_connect"

        # Build form
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        if self.authentication_type is None:
            default_region = (
                self._config_entry.options.get("region", "")
                if user_input is None
                else user_input.get("region", "")
            )
            fields[vol.Required("region", default=default_region)] = REGION_SELECTOR
            default_email = (
                self._config_entry.options.get("email", "")
                if user_input is None
                else user_input.get("email", "")
            )
            fields[vol.Required("email", default=default_email)] = TEXT_SELECTOR
            default_password = (
                "" if user_input is None else user_input.get("password", "")
            )
            # A blank password logs in with an email/SMS code. The frontend won't submit an empty
            # required field, and leaves a cleared optional one out, which a default would refill.
            fields[
                vol.Optional(
                    "password", description={"suggested_value": default_password}
                )
            ] = PASSWORD_SELECTOR
        elif self.authentication_type == "verifyCode":
            fields[vol.Optional("newCode")] = BOOLEAN_SELECTOR
            fields[vol.Optional("verifyCode", default="")] = TEXT_SELECTOR
        elif self.authentication_type == "tfaCode":
            fields[vol.Optional("newCode")] = BOOLEAN_SELECTOR
            fields[vol.Optional("tfaCode", default="")] = TEXT_SELECTOR

        return self.async_show_form(
            step_id="Bambu",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            last_step=False,
        )

    async def async_step_Bambu_Lan(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors = {}
        LOGGER.debug("async_step_Bambu_Lan")

        device_list = await self.hass.async_add_executor_job(
            self._bambu_cloud.get_device_list
        )
        if device_list is None:
            return self.async_abort(reason="device_list_failed")

        # Get the device we are working with.
        serial = self._config_entry.data["serial"]
        device = _find_cloud_device(device_list, serial)
        missing_from_device_list = device is None
        if missing_from_device_list:
            # Bambu Cloud can leave a printer out of the account's device list, sometimes
            # returning no printers at all, while the account still reaches it over cloud
            # MQTT. Let the cloud MQTT test below decide, using what is already saved.
            LOGGER.warning(
                f"Printer {serial} is not in the Bambu Cloud device list "
                f"({len(device_list)} printers returned). Checking cloud MQTT access instead."
            )
            device = _saved_cloud_device(self._config_entry)

        default_host = ""
        LOGGER.debug(
            "Options Flow async_step_Bambu_Lan: Testing cloud mqtt to get printer IP address"
        )
        config = {
            "region": self.region,
            "email": self.email,
            "username": self._bambu_cloud.username,
            "host": "",
            "local_mqtt": False,
            "auth_token": self._bambu_cloud.auth_token,
            "device_type": self._config_entry.data["device_type"],
            "serial": self._config_entry.data["serial"],
        }
        bambu = BambuClient(config)
        result = await bambu.try_connection()
        if result == 0:
            default_host = bambu.get_device().info.ip_address
        elif result == -1:  # Timeout
            errors["base"] = "cannot_connect_cloud_timeout"
        elif result == 5:  # Access denied
            errors["base"] = "cannot_connect_cloud_access_denied"
        elif result == 111:  # Connection refused
            errors["base"] = "cannot_connect_cloud_connection_refused"
        elif result == 113:  # Address unreachable
            errors["base"] = "cannot_connect_cloud_address_unreachable"
        else:
            errors["base"] = "cannot_connect_cloud_unknown"

        if missing_from_device_list and result != 0:
            LOGGER.error(f"Unable to find device for serial: {serial}")
            return self.async_abort(reason="device_not_found")

        if user_input is not None:
            if result == 0:
                force_ip = False
                if user_input.get("local_mqtt", False) or not user_input.get(
                    "skip_local_mqtt", False
                ):
                    LOGGER.debug(
                        f"Options Flow async_step_Bambu_Lan: Testing local mqtt to '{user_input.get('host', '')}'"
                    )
                    config = {
                        "access_code": user_input["access_code"],
                        "device_type": self._config_entry.data["device_type"],
                        "host": user_input["host"],
                        "local_mqtt": True,
                        "serial": self._config_entry.data["serial"],
                        "disable_ssl_verify": user_input["advanced"][
                            "disable_ssl_verify"
                        ],
                    }
                    bambu = BambuClient(config)
                    result = await bambu.try_connection()
                    if result == 0:
                        force_ip = (
                            user_input["host"] != bambu.get_device().info.ip_address
                        )
                    elif result == -1:  # Timeout
                        errors["base"] = "cannot_connect_local_timeout"
                    elif result == 5:  # Access denied
                        errors["base"] = "cannot_connect_local_access_denied"
                    elif result == 7:  # Incorrect serial number
                        errors["base"] = "cannot_connect_local_incorrect_serial"
                    elif result == 111:  # Connection refused
                        errors["base"] = "cannot_connect_local_incorrect_address"
                    elif result == 113:  # Connection refused
                        errors["base"] = "cannot_connect_local_address_unreachable"
                    else:
                        errors["base"] = "cannot_connect_local_unknown"
                else:
                    user_input["host"] = ""

                if result == 0:
                    printer_name = device["name"]
                    LOGGER.debug(f"Options Flow: Writing entry for '{printer_name}'")
                    data = dict(self._config_entry.data)
                    options = dict(self._config_entry.options)
                    options["region"] = self.region
                    options["email"] = self.email
                    options["username"] = self._bambu_cloud.username
                    options["name"] = printer_name
                    options["host"] = user_input["host"]
                    options["local_mqtt"] = user_input.get("local_mqtt", False)
                    options["auth_token"] = self._bambu_cloud.auth_token
                    options["access_code"] = user_input["access_code"]
                    options["usage_hours"] = float(user_input["usage_hours"])
                    options["disable_ssl_verify"] = user_input["advanced"][
                        "disable_ssl_verify"
                    ]
                    options["enable_firmware_update"] = user_input["advanced"][
                        "enable_firmware_update"
                    ]
                    options["print_cache_count"] = max(
                        -1, int(user_input["print_cache_count"])
                    )
                    options["print_cache_max_mb"] = max(
                        0, int(user_input.get("print_cache_max_mb", 0))
                    )
                    options["timelapse_cache_count"] = max(
                        -1, int(user_input["timelapse_cache_count"])
                    )
                    options["force_ip"] = force_ip
                    options["register_cards"] = user_input["advanced"].get(
                        "register_cards",
                        self._config_entry.options.get("register_cards", True),
                    )

                    title = device["dev_id"]
                    self.hass.config_entries.async_update_entry(
                        entry=self._config_entry,
                        title=title,
                        data=data,
                        options=options,
                    )
                    await self.hass.config_entries.async_reload(
                        self._config_entry.entry_id
                    )
                    return self.async_create_entry(title="", data=None)

        printer_list = []
        printer_list.append(
            SelectOptionDict(
                value=device["dev_id"], label=f"{device['name']}: {device['dev_id']}"
            )
        )
        access_code = device["dev_access_code"]

        printer_selector = SelectSelector(
            SelectSelectorConfig(options=printer_list, mode=SelectSelectorMode.LIST)
        )

        if user_input is not None:
            default_host = user_input["host"]
        default_serial = self._config_entry.data["serial"]
        default_local_mqtt = self._config_entry.options.get("local_mqtt", False)
        # Prefer the cloud's code: the stored one is what's wrong after the printer's code changes.
        default_access_code = (
            (access_code or self._config_entry.options.get("access_code", ""))
            if user_input is None
            else user_input["access_code"]
        )
        default_print_cache_count = (
            self._config_entry.options.get("print_cache_count", "100")
            if user_input is None
            else user_input["print_cache_count"]
        )
        default_timelapse_cache_count = (
            self._config_entry.options.get("timelapse_cache_count", "1")
            if user_input is None
            else user_input["timelapse_cache_count"]
        )
        default_usage_hours = (
            str(self._config_entry.options.get("usage_hours", 0))
            if user_input is None
            else user_input["usage_hours"]
        )
        default_register_cards = (
            (user_input or {})
            .get("advanced", {})
            .get(
                "register_cards", self._config_entry.options.get("register_cards", True)
            )
        )
        default_disable_ssl_verify = (
            self._config_entry.options.get("disable_ssl_verify", False)
            if user_input is None
            else user_input.get("advanced", {}).get(
                "disable_ssl_verify",
                self._config_entry.options.get("disable_ssl_verify", ""),
            )
        )
        default_enable_firmware_update = (
            self._config_entry.options.get("enable_firmware_update", False)
            if user_input is None
            else user_input.get("advanced", {}).get(
                "enable_firmware_update",
                self._config_entry.options.get("enable_firmware_update", ""),
            )
        )

        # Build form
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[vol.Optional("host", default=default_host)] = TEXT_SELECTOR
        fields[vol.Required("serial", default=default_serial)] = printer_selector
        fields[vol.Optional("local_mqtt", default=default_local_mqtt)] = (
            BOOLEAN_SELECTOR
        )
        fields[vol.Optional("skip_local_mqtt", default=False)] = BOOLEAN_SELECTOR
        fields[vol.Optional("access_code", default=default_access_code)] = TEXT_SELECTOR
        fields[
            vol.Optional("print_cache_count", default=str(default_print_cache_count))
        ] = NUMBER_SELECTOR
        fields[
            vol.Optional(
                "print_cache_max_mb",
                default=str(
                    self._config_entry.options.get("print_cache_max_mb", 0)
                    if user_input is None
                    else user_input.get("print_cache_max_mb", 0)
                ),
            )
        ] = NUMBER_SELECTOR
        fields[
            vol.Optional(
                "timelapse_cache_count", default=str(default_timelapse_cache_count)
            )
        ] = NUMBER_SELECTOR
        fields[vol.Optional("usage_hours", default=default_usage_hours)] = (
            NUMBER_SELECTOR
        )
        fields[vol.Required("advanced")] = section(
            vol.Schema(
                {
                    vol.Required(
                        "disable_ssl_verify", default=default_disable_ssl_verify
                    ): BOOLEAN_SELECTOR,
                    vol.Required(
                        "enable_firmware_update", default=default_enable_firmware_update
                    ): BOOLEAN_SELECTOR,
                    vol.Required(
                        "register_cards", default=default_register_cards
                    ): BOOLEAN_SELECTOR,
                }
            ),
            {"collapsed": True},
        )

        return self.async_show_form(
            step_id="Bambu_Lan",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            last_step=True,
        )

    async def async_step_Lan(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors = {}

        if user_input is not None:
            LOGGER.debug(
                f"Options Flow async_step_Lan: Testing local mqtt to '{user_input.get('host', '')}'"
            )
            config = {
                "access_code": user_input["access_code"],
                "device_type": self._config_entry.data["device_type"],
                "host": user_input["host"],
                "local_mqtt": True,
                "serial": self._config_entry.data["serial"],
                "disable_ssl_verify": user_input["advanced"]["disable_ssl_verify"],
            }
            bambu = BambuClient(config)
            result = await bambu.try_connection()

            if result == 0:
                printer_name = (
                    f"{bambu.get_device().info.device_type}-{config['serial']}"
                )
                printer_name = self._config_entry.options.get("name") or printer_name
                LOGGER.debug(f"Options Flow: Writing entry for '{printer_name}'")
                data = dict(self._config_entry.data)
                options = dict(self._config_entry.options)
                options["region"] = self._config_entry.options.get("region", "")
                options["email"] = ""
                options["username"] = ""
                options["name"] = printer_name
                options["host"] = user_input["host"]
                options["local_mqtt"] = True
                options["auth_token"] = ""
                options["access_code"] = user_input["access_code"]
                options["print_cache_count"] = max(
                    -1, int(user_input["print_cache_count"])
                )
                options["print_cache_max_mb"] = max(
                    0, int(user_input.get("print_cache_max_mb", 0))
                )
                options["timelapse_cache_count"] = max(
                    -1, int(user_input["timelapse_cache_count"])
                )
                options["usage_hours"] = float(user_input["usage_hours"])
                options["disable_ssl_verify"] = user_input["advanced"][
                    "disable_ssl_verify"
                ]
                options["enable_firmware_update"] = user_input["advanced"][
                    "enable_firmware_update"
                ]
                options["force_ip"] = (
                    user_input["host"] != bambu.get_device().info.ip_address
                )
                options["register_cards"] = user_input["advanced"].get(
                    "register_cards",
                    self._config_entry.options.get("register_cards", True),
                )

                title = self._config_entry.data["serial"]
                self.hass.config_entries.async_update_entry(
                    entry=self._config_entry, title=title, data=data, options=options
                )
                await self.hass.config_entries.async_reload(self._config_entry.entry_id)
                return self.async_create_entry(title="", data=None)
            elif result == -1:  # Timeout
                errors["base"] = "cannot_connect_local_timeout"
            elif result == 5:  # Access denied
                errors["base"] = "cannot_connect_local_access_denied"
            elif result == 7:  # Incorrect serial number
                errors["base"] = "cannot_connect_local_incorrect_serial"
            elif result == 111:  # Connection refused
                errors["base"] = "cannot_connect_local_incorrect_address"
            elif result == 113:  # Connection refused
                errors["base"] = "cannot_connect_local_address_unreachable"
            else:
                errors["base"] = "cannot_connect_local_unknown"

        # Build form
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        default_host = (
            self._config_entry.options.get("host", "")
            if user_input is None
            else user_input.get("host", self._config_entry.options.get("host", ""))
        )
        default_access_code = (
            self._config_entry.options.get("access_code", "")
            if user_input is None
            else user_input.get(
                "access_code", self._config_entry.options.get("access_code", "")
            )
        )
        default_print_cache_count = (
            self._config_entry.options.get("print_cache_count", "100")
            if user_input is None
            else user_input["print_cache_count"]
        )
        default_timelapse_cache_count = (
            self._config_entry.options.get("timelapse_cache_count", "1")
            if user_input is None
            else user_input["timelapse_cache_count"]
        )
        default_usage_hours = (
            str(self._config_entry.options.get("usage_hours", 0))
            if user_input is None
            else user_input["usage_hours"]
        )
        default_register_cards = (
            (user_input or {})
            .get("advanced", {})
            .get(
                "register_cards", self._config_entry.options.get("register_cards", True)
            )
        )
        default_disable_ssl_verify = (
            self._config_entry.options.get("disable_ssl_verify", False)
            if user_input is None
            else user_input.get("advanced", {}).get(
                "disable_ssl_verify",
                self._config_entry.options.get("disable_ssl_verify", ""),
            )
        )
        default_enable_firmware_update = (
            self._config_entry.options.get("enable_firmware_update", False)
            if user_input is None
            else user_input.get("advanced", {}).get(
                "enable_firmware_update",
                self._config_entry.options.get("enable_firmware_update", ""),
            )
        )

        fields[vol.Required("host", default=default_host)] = TEXT_SELECTOR
        fields[vol.Required("access_code", default=default_access_code)] = TEXT_SELECTOR
        fields[
            vol.Optional("print_cache_count", default=str(default_print_cache_count))
        ] = NUMBER_SELECTOR
        fields[
            vol.Optional(
                "print_cache_max_mb",
                default=str(
                    self._config_entry.options.get("print_cache_max_mb", 0)
                    if user_input is None
                    else user_input.get("print_cache_max_mb", 0)
                ),
            )
        ] = NUMBER_SELECTOR
        fields[
            vol.Optional(
                "timelapse_cache_count", default=str(default_timelapse_cache_count)
            )
        ] = NUMBER_SELECTOR
        fields[vol.Optional("usage_hours", default=default_usage_hours)] = (
            NUMBER_SELECTOR
        )
        fields[vol.Required("advanced")] = section(
            vol.Schema(
                {
                    vol.Required(
                        "disable_ssl_verify", default=default_disable_ssl_verify
                    ): BOOLEAN_SELECTOR,
                    vol.Required(
                        "enable_firmware_update", default=default_enable_firmware_update
                    ): BOOLEAN_SELECTOR,
                    vol.Required(
                        "register_cards", default=default_register_cards
                    ): BOOLEAN_SELECTOR,
                }
            ),
            {"collapsed": True},
        )

        return self.async_show_form(
            step_id="Lan",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            last_step=True,
        )

    async def async_step_panda_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Link (or unlink, with an empty field) BIQU Panda devices by IP address or host name."""
        from .panda_devices import PANDA_KINDS, async_test_panda_connection

        errors = {}
        hosts = {
            spec.option: self._config_entry.options.get(spec.option, "")
            for spec in PANDA_KINDS.values()
        }

        if user_input is not None:
            saved = dict(hosts)
            hosts = {
                option: str(user_input.get(option, "") or "").strip()
                for option in hosts
            }
            in_use = [host.lower() for host in hosts.values() if host]
            for kind, spec in PANDA_KINDS.items():
                host = hosts[spec.option]
                if not host:
                    continue
                if "/" in host or " " in host:
                    errors[spec.option] = "panda_invalid_host"
                elif in_use.count(host.lower()) > 1:
                    errors[spec.option] = "panda_duplicate_host"
                elif host != saved[
                    spec.option
                ] and not await async_test_panda_connection(self.hass, kind, host):
                    # Only new or changed addresses are tested, so one device being
                    # offline doesn't block changes to the others.
                    errors[spec.option] = "panda_cannot_connect"
            if not errors:
                options = dict(self._config_entry.options)
                options.update(hosts)
                self.hass.config_entries.async_update_entry(
                    entry=self._config_entry, options=options
                )
                await self.hass.config_entries.async_reload(self._config_entry.entry_id)
                return self.async_create_entry(title="", data=None)

        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        for option, host in hosts.items():
            fields[vol.Optional(option, description={"suggested_value": host})] = (
                TEXT_SELECTOR
            )
        return self.async_show_form(
            step_id="panda_devices",
            data_schema=vol.Schema(fields),
            errors=errors,
        )

    async def async_step_account_printers(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Opt in to adding the account's new printers without the Discovered question.

        The choice is saved on every printer entry of the same Bambu account, so it
        doesn't matter which printer it was changed on.
        """
        account = account_of(self._config_entry)
        if not account:
            return self.async_abort(reason="no_printers")
        if user_input is not None:
            enabled = bool(user_input.get(AUTO_ADD_OPTION))
            for entry in self.hass.config_entries.async_entries(DOMAIN):
                if account_of(entry) == account:
                    self.hass.config_entries.async_update_entry(
                        entry, options={**entry.options, AUTO_ADD_OPTION: enabled}
                    )
            return self.async_create_entry(title="", data=None)
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[
            vol.Required(
                AUTO_ADD_OPTION,
                default=bool(self._config_entry.options.get(AUTO_ADD_OPTION)),
            )
        ] = bool
        return self.async_show_form(
            step_id="account_printers", data_schema=vol.Schema(fields)
        )

    def _ams_heater_choices(self) -> dict[str, str]:
        """Map a readable field label to each identified AMS serial on this printer."""
        coordinator = self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id)
        if coordinator is None:
            return {}
        choices = {}
        for ams in coordinator.get_model().ams.data.values():
            if ams is not None and ams.serial:
                choices[f"{ams.device_name_suffix} ({ams.model}, {ams.serial})"] = (
                    ams.serial
                )
        return choices

    async def async_step_ams_heater(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Link the smart plug that powers an external heater (e.g. SUNLU AMS Heater, EIBOS Series X) to each AMS."""
        choices = self._ams_heater_choices()
        if not choices:
            return self.async_abort(reason="no_ams")

        if user_input is not None:
            # Keep links for AMS units that are not reported right now; only the
            # units shown in the form are updated or removed.
            heaters = {
                serial: plug
                for serial, plug in self._config_entry.options.get(
                    CONF_AMS_HEATERS, {}
                ).items()
                if serial not in choices.values()
            }
            heaters.update(
                {
                    serial: user_input[label]
                    for label, serial in choices.items()
                    if user_input.get(label)
                }
            )
            options = dict(self._config_entry.options)
            options[CONF_AMS_HEATERS] = heaters
            self.hass.config_entries.async_update_entry(
                entry=self._config_entry, options=options
            )
            await self.hass.config_entries.async_reload(self._config_entry.entry_id)
            return self.async_create_entry(title="", data=None)

        current = self._config_entry.options.get(CONF_AMS_HEATERS, {})
        plug_selector = EntitySelector(EntitySelectorConfig(domain="switch"))
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        for label, serial in choices.items():
            fields[
                vol.Optional(
                    label, description={"suggested_value": current.get(serial)}
                )
            ] = plug_selector

        return self.async_show_form(
            step_id="ams_heater",
            data_schema=vol.Schema(fields),
        )

    async def async_step_orca_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick an Orca Cloud sign-in provider, or unlink the current account."""
        from .const import CONF_ORCA_REFRESH_TOKEN
        from .pybambu.orca_cloud import ORCA_PROVIDERS, build_authorize_url, create_pkce

        is_linked = self._config_entry.options.get(CONF_ORCA_REFRESH_TOKEN, "") != ""

        if user_input is not None:
            choice = user_input["orca_action"]
            if choice == ORCA_UNLINK:
                return await self._async_save_orca_token("")
            self._orca_pkce = create_pkce()
            self._orca_authorize_url = build_authorize_url(
                choice, self._orca_pkce.challenge
            )
            return await self.async_step_orca_cloud_code(None)

        choices = [
            SelectOptionDict(value=provider, label="") for provider in ORCA_PROVIDERS
        ]
        if is_linked:
            choices.append(SelectOptionDict(value=ORCA_UNLINK, label=""))
        selector = SelectSelector(
            SelectSelectorConfig(
                options=choices,
                translation_key="orca_action",
                mode=SelectSelectorMode.LIST,
            )
        )
        return self.async_show_form(
            step_id="orca_cloud",
            data_schema=vol.Schema(
                {vol.Required("orca_action", default=ORCA_PROVIDERS[0]): selector}
            ),
            last_step=False,
        )

    async def async_step_orca_cloud_code(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show the sign-in link and take back the URL the browser was redirected to."""
        from .pybambu.orca_cloud import extract_auth_code

        if self._orca_pkce is None:
            return await self.async_step_orca_cloud(None)
        errors = {}
        if user_input is not None:
            try:
                code = extract_auth_code(user_input.get("redirect_url", ""))
            except ValueError as e:
                LOGGER.debug(f"Orca Cloud redirect URL rejected: {e}")
                errors["base"] = "orca_invalid_redirect"
            else:
                errors = await self._async_link_orca(code)
                if not errors:
                    return await self._async_save_orca_token(self._orca_refresh_token)

        return self.async_show_form(
            step_id="orca_cloud_code",
            data_schema=vol.Schema({vol.Required("redirect_url"): TEXT_SELECTOR}),
            description_placeholders={"url": self._orca_authorize_url},
            errors=errors,
            last_step=True,
        )

    async def _async_link_orca(self, code: str) -> dict[str, str]:
        """Exchange the sign-in code and prove the session works. Returns form errors."""
        from .pybambu.orca_cloud import OrcaCloud, OrcaCloudAuthError, OrcaCloudError

        def link() -> str:
            cloud = OrcaCloud(OrcaCloud.exchange_code(code, self._orca_pkce.verifier))
            cloud.link()
            # The check may have rotated the token; keep the live one.
            return cloud.refresh_token

        try:
            self._orca_refresh_token = await self.hass.async_add_executor_job(link)
        except OrcaCloudAuthError as e:
            LOGGER.warning(f"Orca Cloud sign-in rejected: {e}")
            return {"base": "orca_auth_rejected"}
        except OrcaCloudError as e:
            LOGGER.warning(f"Orca Cloud sign-in failed: {e}")
            return {"base": "cannot_connect"}
        return {}

    async def _async_save_orca_token(self, refresh_token: str) -> FlowResult:
        from homeassistant.helpers import issue_registry

        from .const import CONF_ORCA_REFRESH_TOKEN
        from .pybambu.orca_cloud import drop_shared_client as drop_shared_orca_client

        options = dict(self._config_entry.options)
        if refresh_token:
            options[CONF_ORCA_REFRESH_TOKEN] = refresh_token
        else:
            options.pop(CONF_ORCA_REFRESH_TOKEN, None)
        # The running client holds the old session; drop it so the reload starts fresh
        # and its in-flight rotations can no longer overwrite this change.
        drop_shared_orca_client(self._config_entry.entry_id)
        serial = self._config_entry.data.get("serial", "")
        issue_registry.async_delete_issue(
            self.hass, DOMAIN, f"orca_cloud_authentication_failed_{serial}"
        )
        self.hass.config_entries.async_update_entry(
            entry=self._config_entry, options=options
        )
        await self.hass.config_entries.async_reload(self._config_entry.entry_id)
        return self.async_create_entry(title="", data=None)


class MakerWorldOptionsFlowHandler(config_entries.OptionsFlow):
    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return await self.async_step_makerworld(user_input)

    async def async_step_makerworld(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        username = self._config_entry.data.get("username", "")
        credentials = await _get_working_account_credentials(self.hass, username)
        if not credentials:
            return self.async_abort(reason="no_working_credentials")

        if user_input is not None:
            data = {
                **self._config_entry.data,
                **credentials[user_input["credential_source"]],
            }
            self.hass.config_entries.async_update_entry(self._config_entry, data=data)
            await self.hass.config_entries.async_reload(self._config_entry.entry_id)
            return self.async_create_entry(title="", data=None)

        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[vol.Required("credential_source")] = SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(
                        value=source_id, label=source["email"] or source_id
                    )
                    for source_id, source in credentials.items()
                ],
                mode=SelectSelectorMode.LIST,
            )
        )
        return self.async_show_form(
            step_id="makerworld", data_schema=vol.Schema(fields)
        )


class FilamentInventoryOptionsFlowHandler(config_entries.OptionsFlow):
    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return await self.async_step_filament_inventory(user_input)

    async def async_step_filament_inventory(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        username = self._config_entry.data.get("username", "")
        credentials = await _get_working_account_credentials(self.hass, username)
        if not credentials:
            return self.async_abort(reason="no_working_credentials")

        if user_input is not None:
            data = {
                **self._config_entry.data,
                **credentials[user_input["credential_source"]],
            }
            options = dict(self._config_entry.options)
            options[OPTION_FILAMENT_INVENTORY_INTERVAL] = max(
                1, int(user_input[OPTION_FILAMENT_INVENTORY_INTERVAL])
            )
            self.hass.config_entries.async_update_entry(
                self._config_entry, data=data, options=options
            )
            await self.hass.config_entries.async_reload(self._config_entry.entry_id)
            return self.async_create_entry(title="", data=None)

        interval = self._config_entry.options.get(
            OPTION_FILAMENT_INVENTORY_INTERVAL, DEFAULT_FILAMENT_INVENTORY_INTERVAL
        )
        fields: OrderedDict[vol.Marker, Any] = OrderedDict()
        fields[vol.Required("credential_source")] = SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(
                        value=source_id, label=source["email"] or source_id
                    )
                    for source_id, source in credentials.items()
                ],
                mode=SelectSelectorMode.LIST,
            )
        )
        fields[
            vol.Required(OPTION_FILAMENT_INVENTORY_INTERVAL, default=str(interval))
        ] = NUMBER_SELECTOR
        return self.async_show_form(
            step_id="filament_inventory",
            data_schema=vol.Schema(fields),
        )
