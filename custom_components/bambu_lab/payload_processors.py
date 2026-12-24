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

    def __init__(self, hass: HomeAssistant, client, local_mqtt: bool) -> None:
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
        # Serializes whole processor chains, so overlapping payloads still reach the
        # client one chain at a time, in the order they were offered.
        self._chain_lock = asyncio.Lock()
        # Strong references to the in-flight chains; asyncio only references a task
        # weakly while it is scheduled, and a chain must survive until it delivers.
        self._pending: set = set()
        self.discover()
        hass.bus.async_listen("service_registered", self._handle_service_registered)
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
        """Offer a JSON payload to the registered payload processors.

        The client's JSON proxy. Called from paho's network threads and from the event
        loop thread itself, so it never blocks: the chain runs as a task on the event
        loop whoever the caller is, and delivers the payload once every processor has
        seen it. A processor is never called on the calling thread, so a caller on the
        loop cannot deadlock itself waiting for it.

        Payloads through the Bambu Cloud broker are not offered to processors. The
        integration must be configured for local mqtt to enable this feature.
        """
        if not self.domains or not self.local_mqtt:
            self._deliver_text(payload, to_printer)
            return

        # The chain runs on the event loop. From the loop thread it is a plain task;
        # from any other thread it is pushed onto the loop.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            task = loop.create_task(self._run_chain(payload, to_printer))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)
        else:
            future = asyncio.run_coroutine_threadsafe(
                self._run_chain(payload, to_printer), self.hass.loop
            )
            self._pending.add(future)
            future.add_done_callback(lambda _f=None: self._pending.discard(future))

    async def _run_chain(self, payload: str, to_printer: bool) -> None:
        """Offer the payload to each processor in turn, then deliver the outcome.

        Runs entirely on the event loop, so neither caller nor loop is ever blocked on
        a processor. Each processor's service call gets its own timeout: a slow or
        unhappy processor ends the chain and the payload it was offered goes to the
        client unchanged from that point on. Processors are called with the printer's
        serial so a service serving several printers can tell whose payload it is.
        """
        async with self._chain_lock:
            # The payload in flight.
            current = payload
            for domain in self.domains:
                try:
                    result = await asyncio.wait_for(
                        self.hass.services.async_call(
                            domain,
                            PROCESS_PAYLOAD_SERVICE,
                            {
                                "serial": self.client._serial,
                                "to_printer": to_printer,
                                "payload": current,
                            },
                            blocking=True,
                            return_response=True,
                        ),
                        PROCESS_PAYLOAD_TIMEOUT,
                    )
                except TimeoutError:
                    self._log_rewrite_error(
                        f"Payload processor {domain} did not answer within "
                        f"{PROCESS_PAYLOAD_TIMEOUT} seconds; sending the original payload."
                    )
                    self._deliver_text(current, to_printer)
                    return
                except Exception as e:
                    # The failure is described here, on the loop thread: Home Assistant
                    # exceptions translate their message lazily, which only works there.
                    self._log_rewrite_error(
                        f"Payload processor {domain} failed, sending the original: "
                        f"{type(e).__name__}: {e}"
                    )
                    self._deliver_text(current, to_printer)
                    return

                modified = _valid_answer(result)
                if modified is not None:
                    current = modified
            self._deliver_text(current, to_printer)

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

        Called on the event loop, from whichever chain hit the failure. Only a message that differs from the last one logged
        is logged, so a persistently failing processor doesn't log a line per payload, while an
        error that changes - and one that changes back - is logged again.
        """
        if message != self._last_rewrite_error:
            self._last_rewrite_error = message
            LOGGER.error(message)
