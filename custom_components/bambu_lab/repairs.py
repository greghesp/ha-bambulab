"""The approval flow behind the discovered MQTT proxy repair issue."""

import probatio
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
)

from .payload_processors import record_processor_decision


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str] | None
) -> RepairsFlow:
    """Create the fix flow behind the issue with this id."""
    assert data and data.get("proxy_domain")
    return ProxyApprovalRepairFlow(data)


class ProxyApprovalRepairFlow(RepairsFlow):
    """Asks whether a discovered payload processor proxy may be called."""

    def __init__(self, data: dict[str, str]) -> None:
        """Initialize with the issue's data."""
        self.data = data

    async def async_step_init(
        self,
        user_input: dict | None = None,
    ) -> RepairsFlowResult:
        # The repairs manager passes the issue's data, including "issue_id", as
        # user_input on the initial call, so a submission is recognised by the
        # decision the form collected, not by user_input merely being present.
        if user_input is not None and "decision" in user_input:
            proxy_domain = self.data["proxy_domain"]

            if user_input["decision"] == "allow":
                # Add proxy_domain to the trusted processors store.
                await record_processor_decision(self.hass, proxy_domain, trusted=True)
            else:
                # Explicitly leave it untrusted.
                await record_processor_decision(self.hass, proxy_domain, trusted=False)

            return self.async_create_entry(data={})

        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                {
                    probatio.Required("decision", default=False): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value="allow", label="Allow"),
                                SelectOptionDict(value="disallow", label="Disallow"),
                            ]
                        )
                    )
                }
            ),
            description_placeholders={"proxy_domain": self.data["proxy_domain"]},
        )


async def approve_proxy(hass: HomeAssistant, proxy_domain: str) -> None:
    """Record proxy_domain as trusted for every printer, and clear its repair issue."""
    await record_processor_decision(hass, proxy_domain, trusted=True)


async def reject_proxy(hass: HomeAssistant, proxy_domain: str) -> None:
    """Record proxy_domain as explicitly not trusted, and clear its repair issue."""
    await record_processor_decision(hass, proxy_domain, trusted=False)
