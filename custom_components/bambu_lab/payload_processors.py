"""JSON payloads to and from a printer, offered to payload processors first.

Payload processors are any integration's bambu_lab_process_mqtt_payload service. The
coordinator installs a PayloadProcessor as the client's JSON proxy, so the client hands
every payload it would send to the printer, or receive as if from it, to the processors
before anything else sees it. See PayloadProcessor for the chain's rules.
"""

import asyncio
import json
from types import SimpleNamespace

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .const import DOMAIN, LOGGER

# Service any integration registers to process the JSON payloads this one exchanges
# with a printer. Registered services are enumerated at startup and watched for
# registration/removal, then called serially per payload, each only ever seeing the
# original payload or the modified version the previous processors returned.
PROCESS_PAYLOAD_SERVICE = "bambu_lab_process_mqtt_payload"
# Seconds to wait for each processor's answer before falling back to the original payload.
PROCESS_PAYLOAD_TIMEOUT = 10
# The storage version of the processor decision store. A domain the user approved
# is trusted for every printer, not one entry: a processor answering the service
# is either trusted or not, wherever the payload came from.
STORE_VERSION = 1
# The storage holding the user's decision per processor domain: {"processors":
# {"example_proxy": "allowed", "another_proxy": "blocked"}}. A domain not listed
# has had no decision yet; see is_trusted.
PROCESSOR_STORE_KEY = f"{DOMAIN}_processors"
# The decision values a processor domain can have in the store.
DECISION_ALLOWED = "allowed"
DECISION_BLOCKED = "blocked"
# The translation key and issue id pattern of the repair issue asking to approve a proxy.
NEW_MQTT_PROXY_ISSUE = "new_mqtt_proxy"
# The issue id prefix of the per-domain repair issue, see issue_id_for_proxy.
NEW_MQTT_PROXY_ISSUE_PREFIX = "new_mqtt_proxy_"

# Loaded at setup with create_processor_stores; the payload processors share them.
# The data is in memory from setup onwards: the chain checks trust per payload on
# the event loop, so it must never block on a disk read.
PROCESSOR_STORE: Store | None = None
DECISIONS: dict[str, str] = {}


def issue_id_for_proxy(proxy_domain: str) -> str:
    """The repair issue id raised for a proxy domain."""
    return f"{NEW_MQTT_PROXY_ISSUE_PREFIX}{proxy_domain}"


async def create_processor_stores(hass: HomeAssistant) -> None:
    """Create the processor decision store and load it.

    Called once at integration setup; the payload processors and the repair flow
    share the module-level store and its loaded data.
    """
    global PROCESSOR_STORE, DECISIONS
    PROCESSOR_STORE = Store(hass, STORE_VERSION, PROCESSOR_STORE_KEY)
    data = await PROCESSOR_STORE.async_load() or {}
    DECISIONS = data.get("processors") or {}


def _refresh_all_printers(hass: HomeAssistant) -> None:
    """Ask every printer for a full push.

    Printers that only send incremental updates never re-send a field on their
    own, so after a decision about a proxy changes every instance is refreshed:
    an approved proxy sees a full payload to modify, a proxy that stopped being
    trusted has its modifications rolled back on the printers it affected.
    """

    async def _refresh(client) -> None:
        try:
            await client.refresh()
        except Exception:
            pass  # Best-effort; a printer may not be connected yet.

    for coordinator in (hass.data.get(DOMAIN) or {}).values():
        if not hasattr(coordinator, "client"):
            continue
        hass.async_create_background_task(
            _refresh(coordinator.client), "bambu_lab refresh after proxy decision"
        )


async def record_processor_decision(
    hass: HomeAssistant, proxy_domain: str, trusted: bool
) -> None:
    """Record the user's decision about a processor domain in the store.

    A later decision overwrites the previous one. After saving the decision,
    every printer is refreshed so its data reflects it right away.
    """
    DECISIONS[proxy_domain] = DECISION_ALLOWED if trusted else DECISION_BLOCKED
    await PROCESSOR_STORE.async_save({"processors": dict(DECISIONS)})
    _refresh_all_printers(hass)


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
        for domain in self.domains:
            self._report_new_proxy(domain)

    def is_trusted(self, domain: str) -> bool:
        """Whether the user approved the domain in the processor decision store."""
        return DECISIONS.get(domain) == DECISION_ALLOWED

    def _report_new_proxy(self, domain: str) -> None:
        """Raise the approval repair issue for a domain no decision has been made about.

        A domain already approved or explicitly rejected by the user gets no issue.
        The issue is raised once, on the printer entry with the lowest serial by
        alphanumeric sorting: the decision applies globally to every printer, see
        PROCESSOR_STORE_KEY. Entries without a serial - MakerWorld, filament
        inventory - are not printers and never own the issue.
        """
        if domain in DECISIONS:
            return
        owner = min(
            (
                entry
                for entry in self.hass.config_entries.async_entries(DOMAIN)
                if entry.source == SOURCE_USER and entry.data.get("serial")
            ),
            key=lambda entry: str(entry.data["serial"]),
            default=None,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id_for_proxy(domain),
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=NEW_MQTT_PROXY_ISSUE,
            translation_placeholders={"proxy_domain": domain},
            config_entry_id=owner.entry_id if owner else None,
            data={"proxy_domain": domain},
        )

    @callback
    def _handle_service_registered(self, event: Event) -> None:
        """Add a domain to the cached processors when it registers the service."""
        if (
            event.data.get("service") == PROCESS_PAYLOAD_SERVICE
            and event.data.get("domain") not in self.domains
        ):
            domain = event.data["domain"]
            self.domains.append(domain)
            self.domains.sort()
            self._report_new_proxy(domain)

    @callback
    def _handle_service_removed(self, event: Event) -> None:
        """Drop a domain from the cached processors when it unregisters the service."""
        if (
            event.data.get("service") == PROCESS_PAYLOAD_SERVICE
            and event.data.get("domain") in self.domains
        ):
            domain = event.data["domain"]
            self.domains.remove(domain)
            # Forget any decision about it, so reinstalling the proxy requires
            # re-approval, and refresh every printer so the data it modified
            # while it was trusted is rolled back right away.
            DECISIONS.pop(domain, None)

            async def _save_and_refresh():
                if PROCESSOR_STORE:
                    await PROCESSOR_STORE.async_save({"processors": dict(DECISIONS)})
                _refresh_all_printers(self.hass)

            self.hass.async_create_task(_save_and_refresh())

    def __call__(self, payload: str, to_printer: bool) -> bool | None:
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
            return self._deliver_text(payload, to_printer)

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
                if not self.is_trusted(domain):
                    # Discovered but never approved: skipped, its repair issue pending.
                    continue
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
        """Deliver a payload to the client on the loop thread: to the printer, or as if the
        printer had sent it.

        Feed the payload on a background thread, like paho does for its own network messages,
        to avoid inconsistent threading behavior when processing the payload.

        Returns the publish result for a payload going to the printer.
        """

        if to_printer:
            return self.client.publish_to_printer(payload)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Already off the loop (paho's thread). Deliver here, in arrival order:
            # the loop-only call below would raise after queuing the delivery, and
            # the client would then process the payload a second time.
            self._deliver_to_client(payload)
            return

        # The task is held until it runs: a delivery must not be dropped for lack of
        # a strong reference, the same way the chains themselves are, see _pending.
        # Home Assistant needs a coroutine here, not the executor job's future. The
        # lock keeps one delivery at a time, in the order they were requested.
        if getattr(self, "_delivery_lock", None) is None:
            self._delivery_lock = asyncio.Lock()

        async def deliver() -> None:
            async with self._delivery_lock:
                await self.hass.async_add_executor_job(self._deliver_to_client, payload)

        task = self.hass.async_create_background_task(
            deliver(), "bambu_lab deliver payload to client"
        )
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    def _deliver_to_client(self, payload: str) -> None:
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
