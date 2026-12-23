"""JSON payloads to and from a printer, offered to payload processors first.

Payload processors are any integration's bambu_lab_process_mqtt_payload service. The
coordinator installs a PayloadProcessor as the client's JSON proxy, so the client hands
every payload it would send to the printer, or receive as if from it, to the processors
before anything else sees it. See PayloadProcessor for the chain's rules.
"""

import asyncio
import json
from types import SimpleNamespace

from homeassistant.core import Event, HomeAssistant, callback

from .const import LOGGER

# Service any integration registers to process the JSON payloads this one exchanges
# with a printer. Registered services are enumerated at startup and watched for
# registration/removal, then called serially per payload, each only ever seeing the
# original payload or the modified version the previous processors returned.
PROCESS_PAYLOAD_SERVICE = "bambu_lab_process_mqtt_payload"
# Seconds to wait for each processor's answer before falling back to the original payload.
PROCESS_PAYLOAD_TIMEOUT = 10


def _valid_answer(result):
    """The modified payload in a processor's response, or None.

    A response carries an optional "payload": a JSON string the processor wants in
    place of the one it was offered. Anything else - malformed text, something that
    is not JSON - is treated as no modification, with an error.
    """
    if not isinstance(result, dict):
        return None
    text = result.get("payload")
    if text is None:
        return None
    if not isinstance(text, str):
        LOGGER.error("Payload processor returned an answer without text")
        return None
    try:
        json.loads(text)
    except ValueError:
        LOGGER.error("Payload processor returned something that is not JSON")
        return None
    return text


class PayloadProcessor:
    """Offers the printer's JSON payloads to registered payload processors.

    Installed on the client as its JSON proxy; its __call__ is the proxy.
    """

    def __init__(
        self, hass: HomeAssistant, client, local_mqtt: bool
    ) -> None:
        self.hass = hass
        self.client = client
        # Whether the entry talks to the printer's own MQTT broker directly. Processors
        # only see payloads over local MQTT; see rewrite.
        self.local_mqtt = local_mqtt
        # The last payload processor failure logged, so a repeating failure isn't logged per payload.
        self._last_rewrite_error: str | None = None
        # Cached domains offering the payload processor service, refreshed at startup
        # and on service_registered/service_removed, see discover.
        self.domains: list[str] = []
        self.discover()
        hass.bus.async_listen(
            "service_registered", self._handle_service_registered
        )
        hass.bus.async_listen("service_removed", self._handle_service_removed)

    @callback
    def discover(self) -> None:
        """Cache the domains offering the payload processor service, sorted by domain."""
        try:
            services = self.hass.services.async_services()
        except Exception as err:
            self._log_rewrite_error(f"Payload processor discovery failed: {err}")
            return
        self.domains = sorted(
            domain
            for domain, domain_services in services.items()
            if PROCESS_PAYLOAD_SERVICE in domain_services
        )

    @callback
    def _handle_service_registered(self, event: Event) -> None:
        """Add a domain to the cached processors when it registers the service."""
        if (
            event.data.get("service") == PROCESS_PAYLOAD_SERVICE
            and event.data.get("domain") not in self.domains
        ):
            self.domains.append(event.data["domain"])
            self.domains.sort()

    @callback
    def _handle_service_removed(self, event: Event) -> None:
        """Drop a domain from the cached processors when it unregisters the service."""
        if (
            event.data.get("service") == PROCESS_PAYLOAD_SERVICE
            and event.data.get("domain") in self.domains
        ):
            self.domains.remove(event.data["domain"])

    def __call__(self, payload: str, to_printer: bool) -> None:
        """Offer a JSON payload to the registered payload processors, serially.

        The client's JSON proxy. Runs on paho's network threads, so each processor's
        service call is pushed onto the event loop and awaited with its own timeout: a
        slow or unhappy processor must never stall MQTT traffic. Processors are called
        in domain order; see _process_with_processor for what each one sees and what
        happens to its answer. When no processor has an answer - none registered,
        unhappy, slow, or declining - the original payload is delivered to the client
        itself.

        Payloads through the Bambu Cloud broker are not offered to processors. The
        integration must be configured for local mqtt to enable this feature.
        """
        if not self.domains or not self.local_mqtt:
            self._deliver_text(payload, to_printer)
            return

        # The payload in flight.
        current = payload
        for domain in self.domains:
            outcome = self._process_with_processor(domain, current, to_printer)
            if outcome is None:
                # The payload was passed straight to the client (a processor failed
                # or timed out); the chain ends here.
                break
            current = outcome
        else:
            self._deliver_text(current, to_printer)

    def _process_with_processor(self, domain: str, payload: str, to_printer: bool):
        """Offer the payload to one processor.

        Returns the modified payload for the chain to continue with, or the payload
        unchanged when the processor declines; a failed or timing-out processor
        delivers the payload it was offered to the client itself and returns None,
        ending the chain. Processors are called with the printer's serial so a
        service serving several printers can tell whose payload it is.
        """

        async def call_processor():
            """Call the processor on the event loop, describing any failure there.

            The failure is turned into a string on this thread because Home Assistant
            exceptions translate their message lazily, which only works on the thread
            the loop runs on. The MQTT thread that waits on the future must not format
            the exception itself.
            """
            try:
                return await self.hass.services.async_call(
                    domain,
                    PROCESS_PAYLOAD_SERVICE,
                    {
                        "serial": self.client._serial,
                        "to_printer": to_printer,
                        "payload": payload,
                    },
                    blocking=True,
                    return_response=True,
                )
            except Exception as e:
                return f"ERROR: {type(e).__name__}: {e}"

        future = asyncio.run_coroutine_threadsafe(
            call_processor(),
            self.hass.loop,
        )
        try:
            result = future.result(timeout=PROCESS_PAYLOAD_TIMEOUT)
        except TimeoutError:
            future.cancel()
            self._log_rewrite_error(
                f"Payload processor {domain} did not answer within "
                f"{PROCESS_PAYLOAD_TIMEOUT} seconds; sending the original payload."
            )
            self._deliver_text(payload, to_printer)
            return None
        if isinstance(result, str) and result.startswith("ERROR:"):
            self._log_rewrite_error(
                f"Payload processor {domain} failed, sending the original: {result}"
            )
            self._deliver_text(payload, to_printer)
            return None

        modified = _valid_answer(result)
        return modified if modified is not None else payload

    def _deliver_text(self, payload: str, to_printer: bool) -> None:
        """Deliver a payload to the client: to the printer, or as if the printer sent it."""
        if to_printer:
            self.client.publish_to_printer(payload)
        else:
            self.client.handle_received(
                SimpleNamespace(
                    payload=payload.encode(),
                    topic=f"device/{self.client._serial}/report",
                )
            )

    def _log_rewrite_error(self, message: str) -> None:
        """Log a payload processor failure, but not one that just repeats the previous one.

        Called on paho's network threads. Only a message that differs from the last one logged
        is logged, so a persistently failing processor doesn't log a line per payload, while an
        error that changes - and one that changes back - is logged again.
        """
        if message != self._last_rewrite_error:
            self._last_rewrite_error = message
            LOGGER.error(message)