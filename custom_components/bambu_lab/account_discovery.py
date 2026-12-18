"""Offers the other printers on a Bambu account that Home Assistant already uses.

One check runs per Bambu account (not per printer entry): it reads the account's
printer list when Home Assistant starts and then once a day. A printer that has no
entry yet shows up under Discovered, through the integration_discovery config flow
step, and is only added when someone presses Add; it is then set up in cloud mode
with the same account sign-in. Turning on "Add new account printers by themselves"
(AUTO_ADD_OPTION, off by default) in any printer's options on that account skips
the question. A printer that has left the account gets a repair
issue instead of being removed, because removing an entry deletes its history.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, LOGGER

DISCOVERY_INTERVAL = timedelta(hours=24)
_KEY = f"{DOMAIN}_account_discovery"
# Options copied from the entry that found the printer: the shared account sign-in.
ACCOUNT_OPTIONS = ("region", "email", "username", "auth_token")
# Opt-in: add new account printers without the Discovered confirmation.
AUTO_ADD_OPTION = "auto_add_account_printers"


def configured_serials(hass: HomeAssistant) -> set[str]:
    """Serials with an entry, including ignored discoveries (unique_id only)."""
    serials = set()
    for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=True):
        if entry.data.get("serial"):
            serials.add(entry.data["serial"])
        if entry.unique_id:
            serials.add(entry.unique_id)
    return serials


def auto_add_enabled(hass: HomeAssistant, account: str | None) -> bool:
    """Whether any printer entry on this account opted in to adding printers by itself."""
    return bool(account) and any(
        other.options.get(AUTO_ADD_OPTION)
        for other in hass.config_entries.async_entries(DOMAIN)
        if account_of(other) == account
    )


def discovery_info(entry, device: dict, auto_add: bool = False) -> dict:
    """What the discovery flow step needs to create the new printer's entry."""
    return {
        "auto_add": auto_add,
        "serial": device["dev_id"],
        "name": device.get("name") or device["dev_id"],
        "dev_product_name": device.get("dev_product_name", ""),
        "access_code": device.get("dev_access_code", ""),
        "account": {
            key: entry.options[key] for key in ACCOUNT_OPTIONS if key in entry.options
        },
    }


async def async_check_account(hass: HomeAssistant, entry, cloud) -> None:
    """Offer new account printers and flag entries whose printer left the account."""
    devices = await hass.async_add_executor_job(cloud.get_device_list)
    if not isinstance(devices, list):
        LOGGER.debug("Account printer check skipped: the printer list is unavailable")
        return
    bound = {device.get("dev_id") for device in devices if isinstance(device, dict)}
    known = configured_serials(hass)
    auto_add = auto_add_enabled(hass, account_of(entry))
    for device in devices:
        if (
            not isinstance(device, dict)
            or not device.get("dev_id")
            or device["dev_id"] in known
        ):
            continue
        LOGGER.debug(f"Found printer {device['dev_id']} on the Bambu account")
        await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_INTEGRATION_DISCOVERY},
            data=discovery_info(entry, device, auto_add),
        )

    account = account_of(entry)
    for other in hass.config_entries.async_entries(DOMAIN):
        serial = other.data.get("serial")
        if not serial or account_of(other) != account:
            continue
        issue_id = account_issue_id(serial)
        if serial in bound:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
        else:
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="printer_not_on_account",
                translation_placeholders={
                    "name": other.options.get("name") or serial,
                    "serial": serial,
                },
            )


def account_of(entry) -> str | None:
    """The Bambu account a cloud-signed-in printer entry uses, or None."""
    options = getattr(entry, "options", None) or {}
    if not options.get("auth_token"):
        return None
    return options.get("username") or None


def account_issue_id(serial: str) -> str:
    return f"printer_not_on_account_{serial}"


@callback
def start_account_discovery(
    hass: HomeAssistant, entry, coordinator, check_now: bool = True
) -> None:
    """Run the account check for this entry's account, once per account.

    When the entry running it unloads, another loaded entry on the same account
    takes it over, so the check keeps running while HA uses the account.
    """
    account = account_of(entry)
    if not account:
        return
    running = hass.data.setdefault(_KEY, {})
    if account in running:
        return

    async def check(_now=None) -> None:
        try:
            await async_check_account(hass, entry, coordinator.client.bambu_cloud)
        except Exception:  # never let a background check take the printer down
            LOGGER.exception("Bambu account printer check failed")

    unsub = async_track_time_interval(hass, check, DISCOVERY_INTERVAL)
    running[account] = entry.entry_id
    if check_now:
        entry.async_create_background_task(
            hass, check(), f"{DOMAIN} account printer check"
        )

    @callback
    def stop() -> None:
        unsub()
        if running.get(account) != entry.entry_id:
            return
        running.pop(account, None)
        for entry_id, other_coordinator in list(hass.data.get(DOMAIN, {}).items()):
            other = hass.config_entries.async_get_entry(entry_id)
            if entry_id == entry.entry_id or other is None:
                continue
            if account_of(other) == account:
                start_account_discovery(hass, other, other_coordinator, check_now=False)
                return

    entry.async_on_unload(stop)
