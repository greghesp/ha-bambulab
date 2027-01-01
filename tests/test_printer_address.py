"""A printer that moved to a new IP address is found again through its own LAN announcements
(issue #1954), without polling Bambu Cloud.

Run in a Home Assistant Python environment; skips when Home Assistant is absent.
"""

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import config_flow, printer_address
from custom_components.bambu_lab import coordinator as coordinator_module
from custom_components.bambu_lab.config_flow import BambuOptionsFlowHandler
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator

SERIAL = "TESTSERIAL"
OLD_IP = "192.0.2.196"
NEW_IP = "192.0.2.198"
DATA = {"serial": SERIAL, "device_type": "P1S"}
OPTIONS = {
    "name": "P1S",
    "region": "NorthAmerica",
    "email": "user@example.com",
    "username": "u_1",
    "auth_token": "token",
    "access_code": "11111111",
    "host": OLD_IP,
    "local_mqtt": True,
    "force_ip": False,
}
UNREACHABLE = "event_printer_unreachable"
ACCESS_DENIED = "event_printer_access_denied"
READY = "event_printer_ready"


def _announcement(
    serial=SERIAL,
    location=NEW_IP,
    nt="urn:bambulab-com:device:3dprinter:1",
    start="NOTIFY * HTTP/1.1",
):
    # As captured from a P2S; the Host header is informational, the packet goes to UDP 2021.
    return "\r\n".join(
        [
            start,
            "Host: 239.255.255.250:1990",
            "Server: UPnP/1.0",
            f"Location: {location}",
            f"NT: {nt}",
            "NTS: ssdp:alive",
            f"USN: {serial}",
            "Cache-Control: max-age=1800",
            "DevModel.bambu.com: C12",
            "DevName.bambu.com: P1S: workshop",
            "DevConnect.bambu.com: cloud",
            "",
            "",
        ]
    ).encode()


class _Network:
    """The cloud account and the local network, as the integration sees them."""

    def __init__(self):
        self.device = {"dev_id": SERIAL, "dev_access_code": "11111111", "online": True}
        self.devices = [
            {"dev_id": "OTHER", "dev_access_code": "99999999", "online": True},
            self.device,
        ]
        self.printer_at = (NEW_IP, "11111111")
        self.tested = []
        self.cloud_calls = 0

    def client(self, config):
        async def try_connection():
            assert config["local_mqtt"] and not config["disable_ssl_verify"]
            target = (config["host"], config["access_code"])
            self.tested.append(target)
            return 0 if target == self.printer_at else -1

        return SimpleNamespace(try_connection=try_connection)

    def cloud(self, *args):
        def get_device_list(raise_auth_error=False):
            self.cloud_calls += 1
            return self.devices

        return SimpleNamespace(get_device_list=get_device_list)


@pytest.fixture
def network(monkeypatch):
    network = _Network()
    monkeypatch.setattr(printer_address, "BambuClient", network.client)
    monkeypatch.setattr(printer_address, "BambuCloud", network.cloud)
    monkeypatch.setattr(coordinator_module, "BambuCloud", network.cloud)
    return network


# Announcements


def test_announcement_gives_serial_and_address():
    assert printer_address.parse_announcement(_announcement()) == (SERIAL, NEW_IP)


@pytest.mark.parametrize(
    "packet",
    [
        _announcement(start="M-SEARCH * HTTP/1.1"),
        _announcement(nt="urn:schemas-upnp-org:device:MediaRenderer:1"),
        _announcement(location="printer.example.com"),
        _announcement(location="http://192.0.2.198/desc.xml"),
        _announcement(serial=""),
        b"\xff\xfe garbage",
        b"",
    ],
)
def test_other_packets_are_ignored(packet):
    assert printer_address.parse_announcement(packet) is None


def _free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_listener_reports_only_its_printer_over_a_real_socket():
    port = _free_udp_port()

    async def run():
        heard = []
        received = asyncio.Event()

        def on_address(address):
            heard.append(address)
            received.set()

        transport = await printer_address.listen_for_printer(SERIAL, on_address, port)
        # Another entry, or Bambu Studio, can listen on the same port at the same time.
        other = await printer_address.listen_for_printer(
            "OTHER", lambda address: None, port
        )
        # Printers broadcast, which reaches every listener on the port. These test packets
        # are unicast, which Linux hands to only one of the sockets sharing a port
        # (SO_REUSEPORT), so the other listener has to be gone before they are sent.
        if other is not None:
            other.close()
            await asyncio.sleep(0)  # The socket itself is closed on the next loop pass.
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.sendto(
                    _announcement(serial="OTHER", location="192.0.2.50"),
                    ("127.0.0.1", port),
                )
                sender.sendto(_announcement(), ("127.0.0.1", port))
            await asyncio.wait_for(received.wait(), 5)
        finally:
            transport.close()
        return heard, other

    heard, other = asyncio.run(run())
    assert heard == [NEW_IP]
    assert other is not None


def test_port_that_cannot_be_opened_is_reported_as_none(monkeypatch):
    def fail(port):
        raise OSError(98, "Address already in use")

    monkeypatch.setattr(printer_address, "_announcement_socket", fail)

    assert (
        asyncio.run(printer_address.listen_for_printer(SERIAL, lambda address: None))
        is None
    )


# Checking the new address


def _verify(**options):
    return printer_address.verify_moved_printer(DATA, {**OPTIONS, **options}, NEW_IP)


def test_new_address_that_answers_is_used_without_the_cloud(network):
    assert _verify() == {"host": NEW_IP, "access_code": "11111111"}
    assert network.cloud_calls == 0


def test_access_code_that_changed_along_with_the_address_is_picked_up(network):
    network.device["dev_access_code"] = "22222222"
    network.printer_at = (NEW_IP, "22222222")

    assert _verify() == {"host": NEW_IP, "access_code": "22222222"}
    assert network.cloud_calls == 1


def test_address_that_does_not_answer_is_not_used(network):
    network.printer_at = None

    assert _verify() is None
    # The cloud code matches the stored one, so it isn't tried twice.
    assert network.tested == [(NEW_IP, "11111111")]


def test_lan_only_entry_never_asks_the_cloud(network):
    network.printer_at = None

    assert _verify(auth_token="") is None
    assert network.cloud_calls == 0


@pytest.mark.parametrize(
    "devices", [None, [], [{"dev_id": "OTHER", "dev_access_code": "99999999"}]]
)
def test_printer_missing_from_the_account_changes_nothing(network, devices):
    network.printer_at = None
    network.devices = devices

    assert _verify() is None
    assert network.tested == [(NEW_IP, "11111111")]


def test_entries_that_follow_the_printer():
    assert printer_address.can_follow(OPTIONS)
    assert printer_address.can_follow({**OPTIONS, "auth_token": ""})


@pytest.mark.parametrize(
    "options",
    [
        {"force_ip": True},
        {"local_mqtt": False},
        {"host": "printer.example.com"},
        {"disable_ssl_verify": True},
    ],
)
def test_entries_that_keep_their_address(options):
    assert not printer_address.can_follow({**OPTIONS, **options})


# The coordinator


class _Listeners:
    """Stands in for the UDP socket."""

    def __init__(self):
        self.opened = []
        self.available = True

    async def listen(self, serial, on_address):
        if not self.available:
            return None
        transport = MagicMock()
        self.opened.append(
            SimpleNamespace(serial=serial, announce=on_address, transport=transport)
        )
        return transport

    @property
    def current(self):
        return self.opened[-1]


@pytest.fixture
def listeners(monkeypatch):
    listeners = _Listeners()
    monkeypatch.setattr(printer_address, "listen_for_printer", listeners.listen)
    return listeners


@pytest.fixture
def coordinator():
    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator._shutdown = False
    coordinator._access_denied_handled = False
    coordinator._listening_for_printer = False
    coordinator._announcement_listener = None
    coordinator._address_check_running = False
    coordinator._failed_address = None
    coordinator._printer_ready = MagicMock()
    coordinator.config_entry = SimpleNamespace(
        entry_id="entry", data=DATA, options=dict(OPTIONS)
    )

    def update_entry(entry, *, data, options):
        entry.options = options

    coordinator._hass = coordinator.hass = MagicMock()
    coordinator._hass.config_entries.async_update_entry.side_effect = update_entry
    coordinator._hass.config_entries.async_reload = AsyncMock()
    coordinator._report_access_code_rejected_issue = MagicMock()
    return coordinator


def _run(coordinator, *steps):
    """Run each step (an event name or a callable) on an event loop, letting the tasks it
    starts finish before the next step."""

    async def run():
        loop = asyncio.get_running_loop()
        tasks = []
        coordinator._hass.async_add_executor_job = lambda func, *args: (
            loop.run_in_executor(None, func, *args)
        )
        coordinator._hass.async_create_task = lambda coro, *args, **kwargs: (
            tasks.append(loop.create_task(coro))
        )
        coordinator._hass.async_create_background_task = (
            coordinator._hass.async_create_task
        )
        for step in steps:
            if callable(step):
                step()
            else:
                coordinator.event_handler_internal(step)
            while tasks:
                await tasks.pop(0)

    asyncio.run(run())


def test_unreachable_printer_is_listened_for_without_the_cloud(
    coordinator, listeners, network
):
    _run(coordinator, UNREACHABLE, UNREACHABLE, UNREACHABLE)

    assert [listener.serial for listener in listeners.opened] == [SERIAL]
    assert network.cloud_calls == 0
    assert network.tested == []


def test_printer_announced_at_a_new_address_is_moved_there(
    coordinator, listeners, network
):
    _run(coordinator, UNREACHABLE, lambda: listeners.current.announce(NEW_IP))

    assert coordinator.config_entry.options == {**OPTIONS, "host": NEW_IP}
    coordinator._hass.config_entries.async_reload.assert_awaited_once_with("entry")
    listeners.current.transport.close.assert_called_once()
    assert network.cloud_calls == 0


def test_printer_announced_at_its_own_address_is_left_alone(
    coordinator, listeners, network
):
    _run(coordinator, UNREACHABLE, lambda: listeners.current.announce(OLD_IP))

    assert network.tested == []
    coordinator._hass.config_entries.async_update_entry.assert_not_called()


def test_listening_stops_once_connected(coordinator, listeners):
    _run(coordinator, UNREACHABLE, READY)

    listeners.current.transport.close.assert_called_once()
    _run(coordinator, UNREACHABLE)
    assert len(listeners.opened) == 2


def test_listener_opened_after_connecting_is_closed(coordinator, listeners):
    _run(
        coordinator,
        lambda: (
            coordinator.event_handler_internal(UNREACHABLE),
            coordinator.event_handler_internal(READY),
        ),
    )

    listeners.current.transport.close.assert_called_once()
    assert coordinator._announcement_listener is None


@pytest.mark.parametrize(
    "options", [{"force_ip": True}, {"host": "printer.example.com"}]
)
def test_entries_that_keep_their_address_do_not_listen(coordinator, listeners, options):
    coordinator.config_entry.options = {**OPTIONS, **options}

    _run(coordinator, UNREACHABLE)

    assert listeners.opened == []


def test_unavailable_port_is_not_retried_on_every_failure(
    coordinator, listeners, monkeypatch
):
    attempts = []
    listeners.available = False
    original = listeners.listen

    async def counting(serial, on_address):
        attempts.append(serial)
        return await original(serial, on_address)

    monkeypatch.setattr(printer_address, "listen_for_printer", counting)

    _run(coordinator, UNREACHABLE, UNREACHABLE)

    assert attempts == [SERIAL]


def test_address_that_does_not_answer_is_retried_only_after_a_while(
    coordinator, listeners, network, monkeypatch
):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        coordinator_module, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    network.printer_at = None

    _run(coordinator, UNREACHABLE, *[lambda: listeners.current.announce(NEW_IP)] * 3)
    assert network.tested == [(NEW_IP, "11111111")]

    clock.now += coordinator_module.ADDRESS_RETRY_INTERVAL
    network.printer_at = (NEW_IP, "11111111")
    _run(coordinator, lambda: listeners.current.announce(NEW_IP))
    assert coordinator.config_entry.options["host"] == NEW_IP


def test_only_one_check_runs_at_a_time(coordinator, listeners, network):
    def announce_twice():
        listeners.current.announce(NEW_IP)
        listeners.current.announce(NEW_IP)

    _run(coordinator, UNREACHABLE, announce_twice)

    assert network.tested == [(NEW_IP, "11111111")]
    coordinator._hass.config_entries.async_reload.assert_awaited_once_with("entry")


def test_entry_unloaded_during_the_check_is_not_touched(
    coordinator, listeners, network
):
    def announce_then_unload():
        listeners.current.announce(NEW_IP)
        coordinator._shutdown = True

    _run(coordinator, UNREACHABLE, announce_then_unload)

    coordinator._hass.config_entries.async_update_entry.assert_not_called()


def test_failing_check_is_logged_and_can_run_again(
    coordinator, listeners, network, monkeypatch, caplog
):
    def fail(data, options, address):
        raise KeyError("devices")

    with monkeypatch.context() as patch:
        patch.setattr(printer_address, "verify_moved_printer", fail)
        _run(coordinator, UNREACHABLE, lambda: listeners.current.announce(NEW_IP))
    assert "devices" in caplog.text
    coordinator._hass.config_entries.async_reload.assert_not_awaited()

    coordinator._failed_address = None
    _run(coordinator, lambda: listeners.current.announce(NEW_IP))
    assert coordinator.config_entry.options["host"] == NEW_IP


def test_access_denied_by_another_printer_on_the_old_address(
    coordinator, listeners, network
):
    _run(coordinator, ACCESS_DENIED, lambda: listeners.current.announce(NEW_IP))

    assert coordinator.config_entry.options["host"] == NEW_IP
    coordinator._hass.config_entries.async_reload.assert_awaited_once_with("entry")
    coordinator._report_access_code_rejected_issue.assert_not_called()


# The reconfigure form


def _access_code_in_form(monkeypatch, cloud_code, user_input=None):
    """The access code the reconfigure form shows. The printer refuses any code submitted."""

    def client(config):
        info = SimpleNamespace(ip_address=NEW_IP)
        return SimpleNamespace(
            try_connection=AsyncMock(return_value=5 if config["local_mqtt"] else 0),
            get_device=lambda: SimpleNamespace(info=info),
        )

    monkeypatch.setattr(config_flow, "BambuClient", client)
    flow = BambuOptionsFlowHandler(SimpleNamespace(data=DATA, options=dict(OPTIONS)))
    flow.hass = MagicMock()
    flow.hass.async_add_executor_job = AsyncMock(
        return_value=[{"dev_id": SERIAL, "name": "P1S", "dev_access_code": cloud_code}]
    )

    result = asyncio.run(flow.async_step_Bambu_Lan(user_input))

    return next(
        key.default() for key in result["data_schema"].schema if key == "access_code"
    )


def test_form_shows_the_current_code_from_the_cloud(monkeypatch):
    assert _access_code_in_form(monkeypatch, "22222222") == "22222222"


def test_form_shows_the_stored_code_when_the_cloud_has_none(monkeypatch):
    assert _access_code_in_form(monkeypatch, "") == "11111111"


def test_form_keeps_the_typed_code_after_an_error(monkeypatch):
    user_input = {
        "host": NEW_IP,
        "access_code": "33333333",
        "local_mqtt": True,
        "enable_model_cache": True,
        "enable_timelapse_cache": True,
        "usage_hours": "0",
        "advanced": {"disable_ssl_verify": False, "enable_firmware_update": False},
    }

    assert _access_code_in_form(monkeypatch, "22222222", user_input) == "33333333"
