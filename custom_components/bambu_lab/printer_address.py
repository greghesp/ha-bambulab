"""Finds a printer that moved to a new IP address.

Printers announce themselves on the local network every few seconds with an SSDP NOTIFY
broadcast to UDP port 2021 (the one Bambu Studio listens on), carrying their serial (USN) and
IP address (Location). Listening for those costs nothing on the network and needs no cloud
account, and a printer that is switched off simply stays quiet.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Callable, Mapping
from typing import Any

from .const import LOGGER
from .pybambu import BambuClient, BambuCloud

ANNOUNCEMENT_PORT = 2021
PRINTER_TYPE = "urn:bambulab-com:device:3dprinter:1"


def can_follow(options: Mapping[str, Any]) -> bool:
    """Whether a new address may be picked up for this config entry."""
    if not options.get("local_mqtt", False):
        return False
    if options.get("force_ip", False):
        # The user chose an address other than the one the printer reports (NAT, proxy...).
        return False
    if options.get("disable_ssl_verify", False):
        # The access code is only sent to a new address that proves it is a Bambu printer.
        return False
    try:
        ipaddress.ip_address(options.get("host", ""))
    except ValueError:
        # A hostname follows the printer by itself.
        return False
    return True


def parse_announcement(packet: bytes) -> tuple[str, str] | None:
    """Return the serial and IP address in a printer announcement, or None."""
    lines = packet.decode("utf-8", errors="replace").split("\r\n")
    if not lines[0].startswith("NOTIFY "):
        return None
    headers = {}
    for line in lines[1:]:
        name, separator, value = line.partition(":")
        if separator:
            headers[name.strip().lower()] = value.strip()
    if headers.get("nt") != PRINTER_TYPE:
        return None
    serial = headers.get("usn", "")
    address = headers.get("location", "")
    try:
        ipaddress.IPv4Address(address)
    except ValueError:
        return None
    if serial == "":
        return None
    return serial, address


class _AnnouncementProtocol(asyncio.DatagramProtocol):
    def __init__(self, serial: str, on_address: Callable[[str], None]):
        self._serial = serial
        self._on_address = on_address

    def datagram_received(self, data: bytes, addr) -> None:
        announcement = parse_announcement(data)
        if announcement is not None and announcement[0] == self._serial:
            self._on_address(announcement[1])

    def error_received(self, exc: Exception) -> None:
        LOGGER.debug(f"Printer announcement listener error: {exc}")


def _announcement_socket(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        # Other printers' entries, Bambu Studio or other tools may listen on the same port.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", port))
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    return sock


async def listen_for_printer(
    serial: str, on_address: Callable[[str], None], port: int = ANNOUNCEMENT_PORT
) -> asyncio.DatagramTransport | None:
    """Call on_address with the address in every announcement from this printer until the
    returned transport is closed. None if the port can't be opened."""
    try:
        sock = _announcement_socket(port)
    except OSError as e:
        LOGGER.debug(f"Can't listen for printer announcements on UDP port {port}: {e}")
        return None
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: _AnnouncementProtocol(serial, on_address), sock=sock
    )
    return transport


def verify_moved_printer(
    data: Mapping[str, Any], options: Mapping[str, Any], address: str
) -> dict[str, str] | None:
    """Return the host and access code to save for a printer seen at a new address, or None
    if it doesn't answer there. Blocking: run in the executor."""
    access_code = options.get("access_code", "")
    if _connects(data, address, access_code):
        return {"host": address, "access_code": access_code}

    # A factory reset changes both the address and the access code. Bambu Cloud knows the new
    # code; this only runs once the printer has been seen at a new address, so it's rare.
    cloud_code = _get_cloud_access_code(data["serial"], options)
    if cloud_code not in ("", access_code) and _connects(data, address, cloud_code):
        return {"host": address, "access_code": cloud_code}
    return None


def _connects(data: Mapping[str, Any], address: str, access_code: str) -> bool:
    LOGGER.debug(f"Printer announced itself at {address}. Testing it.")
    client = BambuClient(
        {
            "access_code": access_code,
            "device_type": data["device_type"],
            "host": address,
            "local_mqtt": True,
            "serial": data["serial"],
            "disable_ssl_verify": False,
        }
    )
    # try_connection blocks, so it gets an event loop of its own rather than Home Assistant's.
    return asyncio.run(client.try_connection()) == 0


def _get_cloud_access_code(serial: str, options: Mapping[str, Any]) -> str:
    if options.get("auth_token", "") == "":
        return ""
    cloud = BambuCloud(
        options.get("region", ""),
        options.get("email", ""),
        options.get("username", ""),
        options["auth_token"],
    )
    device = next(
        (
            device
            for device in cloud.get_device_list() or []
            if device.get("dev_id") == serial
        ),
        None,
    )
    return "" if device is None else device.get("dev_access_code") or ""
