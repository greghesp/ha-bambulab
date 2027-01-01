from __future__ import annotations

import asyncio
import errno
import ftplib
import functools
import json
import logging
import math
import os
import queue
import re
import socket
import ssl
import struct
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

import paho.mqtt.client as mqtt

from .bambu_cloud import BambuCloud
from .commands import (
    GET_VERSION,
    PUSH_ALL,
    START_PUSH,
)
from .const import (
    LOGGER,
    Features,
)
from .mock_mqtt_client import MockMQTTClient
from .models import Device, SlicerSettings
from .utils import safe_json_loads


class WatchdogThread(threading.Thread):
    def __init__(self, client):
        self._client = client
        self._watchdog_fired = False
        self._stop_event = threading.Event()
        self._last_received_data = time.time()
        super().__init__()
        self.daemon = True

    def stop(self):
        self._stop_event.set()

    def received_data(self):
        self._last_received_data = time.time()

    def run(self):
        self.name = f"{self._client._device.info.device_type}-Watchdog-{threading.get_native_id()}"
        LOGGER.debug("Watchdog thread started.")

        WATCHDOG_TIMER = 60
        while not self._stop_event.is_set():
            # Wait out the remainder of the watchdog delay or 1s, whichever is higher.
            interval = time.time() - self._last_received_data
            wait_time = max(1, WATCHDOG_TIMER - interval)
            if self._stop_event.wait(wait_time):
                # Stop event has been set. Exit thread.
                break
            interval = time.time() - self._last_received_data
            if not self._watchdog_fired and (interval > WATCHDOG_TIMER):
                LOGGER.debug(
                    f"Watchdog fired. No data received for {math.floor(interval)} seconds for {self._client._serial}."
                )
                self._watchdog_fired = True
                self._client._on_watchdog_fired()
            elif interval < WATCHDOG_TIMER:
                self._watchdog_fired = False

        LOGGER.debug("Watchdog thread exited.")


# Seconds to wait for a child thread to exit. Disconnect handling runs on paho's network
# thread, so waiting indefinitely would also stop paho from reconnecting.
THREAD_STOP_TIMEOUT = 5
# Without a timeout, connecting to a host that silently drops packets can block for minutes.
CHAMBER_CONNECT_TIMEOUT = 10
# Seconds a dropped connection gets to come back before the printer is reported offline. Long enough
# for paho's first three reconnect attempts, about 1, 3 and 7 seconds after the drop.
OFFLINE_GRACE_PERIOD = 10
# Frames normally arrive every second or two. If the printer drops off without closing the
# connection, reads just report that no data is ready forever, so reconnect after this long.
CHAMBER_STALL_TIMEOUT = 30
# Consecutive failed connects before slowing down the retries and no longer logging each one.
CHAMBER_FAST_CONNECT_ATTEMPTS = 12
CHAMBER_SLOW_RETRY_INTERVAL = 60
# Seconds between MQTT connects while the printer's hostname doesn't resolve, e.g. because the router
# forgets it while the printer is off. Doubles after each failure up to the maximum.
MQTT_DNS_RETRY_MIN_DELAY = 5
MQTT_DNS_RETRY_MAX_DELAY = 60


def _stop_thread(thread: threading.Thread, name: str) -> None:
    """Ask a child thread to stop and wait for it, but never indefinitely."""
    thread.stop()
    if thread is threading.current_thread():
        return
    thread.join(timeout=THREAD_STOP_TIMEOUT)
    if thread.is_alive():
        LOGGER.warning(
            f"{name} thread did not stop within {THREAD_STOP_TIMEOUT} seconds. Continuing without it."
        )


class ChamberImageThread(threading.Thread):
    def __init__(self, client: BambuClient):
        self._client = client
        self._stop_event = threading.Event()
        super().__init__()
        self.daemon = True

    def stop(self):
        self._stop_event.set()

    def run(self):
        self.name = f"{self._client._device.info.device_type}-Chamber-{threading.get_native_id()}"
        LOGGER.debug("Chamber image thread started.")

        auth_data = bytearray()

        username = "bblp"
        access_code = self._client._access_code
        hostname = self._client._device.info.ip_address
        port = 6000
        connect_attempts = 0

        def log_failure(message: str) -> None:
            retrying_slowly = connect_attempts > CHAMBER_FAST_CONNECT_ATTEMPTS
            LOGGER.log(logging.DEBUG if retrying_slowly else logging.ERROR, message)

        auth_data += struct.pack("<I", 0x40)  # '@'\0\0\0
        auth_data += struct.pack("<I", 0x3000)  # \0'0'\0\0
        auth_data += struct.pack("<I", 0)  # \0\0\0\0
        auth_data += struct.pack("<I", 0)  # \0\0\0\0
        for i in range(0, len(username)):
            auth_data += struct.pack("<c", username[i].encode("ascii"))
        for _i in range(0, 32 - len(username)):
            auth_data += struct.pack("<x")
        for i in range(0, len(access_code)):
            auth_data += struct.pack("<c", access_code[i].encode("ascii"))
        for _i in range(0, 32 - len(access_code)):
            auth_data += struct.pack("<x")

        ctx = self._client.local_tls_context

        jpeg_start = bytearray([0xFF, 0xD8, 0xFF, 0xE0])
        jpeg_end = bytearray([0xFF, 0xD9])

        read_chunk_size = 4096  # 4096 is the max we'll get even if we increase this.

        # Payload format for each image is:
        # 16 byte header:
        #   Bytes 0:3   = little endian payload size for the jpeg image (does not include this header).
        #   Bytes 4:7   = 0x00000000
        #   Bytes 8:11  = 0x00000001
        #   Bytes 12:15 = 0x00000000
        # These first 16 bytes are always delivered by themselves.
        #
        # Bytes 16:19                       = jpeg_start magic bytes
        # Bytes 20:payload_size-2           = jpeg image bytes
        # Bytes payload_size-2:payload_size = jpeg_end magic bytes
        #
        # Further attempts to receive data will get SSLWantReadError until a new image is ready (1-2 seconds later)
        while not self._stop_event.is_set():
            if connect_attempts >= CHAMBER_FAST_CONNECT_ATTEMPTS:
                # Never give up. Nothing restarts this thread while MQTT stays connected.
                if self._stop_event.wait(CHAMBER_SLOW_RETRY_INTERVAL):
                    break
            connect_attempts += 1
            sslSock = None
            try:
                with socket.create_connection(
                    (hostname, port), timeout=CHAMBER_CONNECT_TIMEOUT
                ) as sock:
                    try:
                        sslSock = ctx.wrap_socket(sock, server_hostname=hostname)
                        sslSock.write(auth_data)
                        img = None
                        payload_size = 0

                        status = sslSock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        LOGGER.debug(f"SOCKET STATUS: {status}")
                        if status != 0:
                            log_failure(f"Socket error: {status}")
                    except OSError as e:
                        log_failure(f"Socket error: {e}")
                        # Sleep to allow printer to stabilize during boot when it may fail these connection attempts repeatedly.
                        if self._stop_event.wait(1):
                            break
                        continue

                    sslSock.setblocking(False)
                    last_data_time = time.monotonic()
                    while not self._stop_event.is_set():
                        try:
                            dr = sslSock.recv(read_chunk_size)
                            last_data_time = time.monotonic()
                        except ssl.SSLWantReadError as err:
                            if (
                                time.monotonic() - last_data_time
                                > CHAMBER_STALL_TIMEOUT
                            ):
                                if connect_attempts == 0:
                                    LOGGER.warning(
                                        f"No chamber image data received for {CHAMBER_STALL_TIMEOUT} seconds, reconnecting."
                                    )
                                raise TimeoutError(
                                    "Chamber image connection stalled"
                                ) from err
                            if self._stop_event.wait(1):
                                break
                            continue

                        if img is not None and len(dr) > 0:
                            img += dr
                            if len(img) > payload_size:
                                # We got more data than we expected.
                                LOGGER.error(
                                    f"Unexpected image payload received: {len(img)} > {payload_size}"
                                )
                                # Reset buffer
                                img = None
                            elif len(img) == payload_size:
                                # We should have the full image now.
                                if img[:4] != jpeg_start:
                                    LOGGER.error("JPEG start magic bytes missing.")
                                elif img[-2:] != jpeg_end:
                                    LOGGER.error("JPEG end magic bytes missing.")
                                else:
                                    # Content is as expected. Send it.
                                    self._client.on_jpeg_received(img)

                                # Reset buffer
                                img = None
                            # else:
                            # Otherwise we need to continue looping without reseting the buffer to receive the remaining data
                            # and without delaying.

                        elif len(dr) == 16:
                            # We got the header bytes. Get the expected payload size from it and create the image buffer bytearray.
                            # Reset connect_attempts now we know the connect was successful.
                            connect_attempts = 0
                            img = bytearray()
                            payload_size = int.from_bytes(dr[0:3], byteorder="little")

                        elif len(dr) == 0:
                            # This occurs if the wrong access code was provided.
                            log_failure(
                                "Chamber image connection rejected by the printer. Check provided access code and IP address."
                            )
                            raise RuntimeError("Received no data unexpectedly.")

                        else:
                            log_failure(f"UNEXPECTED DATA RECEIVED: {len(dr)}")
                            raise RuntimeError(
                                f"Unexpected data chunk size received: {len(dr)}"
                            )

            except OSError as e:
                if e.errno == 113 or isinstance(e, TimeoutError):
                    LOGGER.debug(f"Host is unreachable: {e}")
                else:
                    log_failure("Chamber Image thread outer exception occurred:")
                    log_failure(f"Exception. Type: {type(e)} Args: {e}")
                if not self._stop_event.is_set():
                    time.sleep(2)  # Avoid a tight loop if this is a persistent error.

            except Exception as e:
                log_failure("Chamber Image thread exception occurred:")
                log_failure(f"Exception. Type: {type(e)} Args: {e}")
                if not self._stop_event.is_set():
                    time.sleep(2)  # Avoid a tight loop if this is a persistent error.

            finally:
                # wrap_socket() takes over the socket, so the with block does not close it.
                # Release it before retrying as the printer limits the number of viewers.
                if sslSock is not None:
                    sslSock.close()

        LOGGER.debug("Chamber image thread exited.")


class MqttThread(threading.Thread):
    def __init__(self, client):
        self._client = client
        self._stop_event = threading.Event()
        super().__init__()
        self.daemon = True

    def stop(self):
        self._stop_event.set()

    def run(self):
        self.name = (
            f"{self._client._device.info.device_type}-Mqtt-{threading.get_native_id()}"
        )
        LOGGER.debug("MQTT listener thread started.")

        exceptionSeen = ""
        connectionSuccessful = False
        dnsRetryDelay = MQTT_DNS_RETRY_MIN_DELAY
        while not self._stop_event.is_set():
            try:
                host = (
                    self._client.host
                    if self._client._local_mqtt
                    else self._client.bambu_cloud.cloud_mqtt_host
                )
                if connectionSuccessful:
                    # Only log if we did successfully connect. A printer that is off will fail all connection attempts
                    # so this avoids repetitive debug spew.
                    LOGGER.debug(f"Connect: Attempting Connection to {host}")
                connectionSuccessful = False
                # Keepalive must comfortably exceed the worst-case time spent in the
                # message callbacks - the broker drops us after 1.5x keepalive without a
                # ping, and the watchdog already detects dead connections after 60s.
                self._client.client.connect(host, self._client._port, keepalive=30)
                connectionSuccessful = True
                exceptionSeen = ""
                dnsRetryDelay = MQTT_DNS_RETRY_MIN_DELAY

                LOGGER.debug("Starting listen loop")
                self._client.client.loop_forever(retry_first_connection=False)
                LOGGER.debug("Ended listen loop.")
                break
            except TimeoutError as e:
                if exceptionSeen != "TimeoutError":
                    LOGGER.debug(f"TimeoutError: {e}.")
                exceptionSeen = "TimeoutError"
                self._client.on_connect_fail()
                if self._stop_event.wait(5):
                    break
            except ConnectionError as e:
                if exceptionSeen != "ConnectionError":
                    LOGGER.debug(f"ConnectionError: {e}.")
                exceptionSeen = "ConnectionError"
                self._client.on_connect_fail()
                if self._stop_event.wait(5):
                    break
            except socket.gaierror as e:
                # The hostname doesn't resolve. Warn once, then back off quietly until it does.
                if exceptionSeen != "gaierror":
                    LOGGER.warning(
                        f"Unable to resolve printer host '{host}': {e}. Retrying with increasing delay."
                    )
                else:
                    LOGGER.debug(
                        f"Still unable to resolve printer host '{host}': {e}. Retrying in {dnsRetryDelay} seconds."
                    )
                exceptionSeen = "gaierror"
                if self._stop_event.wait(dnsRetryDelay):
                    break
                dnsRetryDelay = min(dnsRetryDelay * 2, MQTT_DNS_RETRY_MAX_DELAY)
            except ssl.SSLCertVerificationError as e:
                # The printer's certificate doesn't verify, e.g. because a CA this version doesn't ship yet
                # signed it. Retrying can't fix that, only an update of the integration can, so log it once
                # and stop instead of failing the same way every second.
                LOGGER.error(
                    f"Unable to verify the TLS certificate of printer '{host}': {e}. "
                    "Not retrying: this version of the integration doesn't trust the certificate."
                )
                break
            except OSError as e:
                self._client.on_connect_fail()
                if exceptionSeen != f"OSError{e.errno}":
                    if e.errno in (
                        errno.EHOSTUNREACH,
                        errno.ENETUNREACH,
                        errno.EHOSTDOWN,
                        errno.ENETDOWN,
                    ):
                        LOGGER.info(f"Could not connect to printer '{host}': {e}.")
                    else:
                        LOGGER.error(
                            f"A listener loop thread exception occurred. Type: {type(e)} Args: {e}"
                        )
                exceptionSeen = f"OSError{e.errno}"
                if self._stop_event.wait(5):
                    break
            except Exception as e:
                LOGGER.error("A listener loop thread exception occurred:")
                LOGGER.error(f"Exception. Type: {type(e)} Args: {e}")
                if self._stop_event.wait(
                    1
                ):  # Avoid a tight loop if this is a persistent error.
                    break

            if self._client.client is None or self._stop_event.is_set():
                break

            try:
                if connectionSuccessful:
                    # Only log if we did successfully connect. A printer that is off will fail all connection attempts
                    # so this avoids repetitive debug spew.
                    LOGGER.debug(
                        "Sleeping for 5 seconds before trying to reconnect MQTT client."
                    )
                self._client.client.disconnect()
            except Exception:
                pass

        LOGGER.debug("MQTT listener thread exited.")


FTPS_PORT = 990
CLEARTEXT_PROBE_TIMEOUT = 3.0
CLEARTEXT_PROBE_MAX_BYTES = 256


def read_cleartext_reply(
    host: str, port: int, timeout: float = CLEARTEXT_PROBE_TIMEOUT
) -> str | None:
    """Read the first line a server sends on a plain connection, or None if it sends nothing readable."""
    deadline = time.monotonic() + timeout
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(max(0.05, deadline - time.monotonic()))
            raw = sock.recv(CLEARTEXT_PROBE_MAX_BYTES)
    except OSError as e:
        LOGGER.debug(
            f"Cleartext probe of {host}:{port} failed: {type(e).__name__}: {e}"
        )
        return None
    # A TLS record starts with a content type byte below 0x20; only printable text is a reply.
    text = raw.decode("ascii", errors="replace").splitlines()[0].strip() if raw else ""
    if not text or not text.isprintable():
        return None
    return text


class ImplicitFTP_TLS(ftplib.FTP_TLS):
    """
    FTP_TLS subclass that automatically wraps sockets in SSL to support implicit FTPS.
    see https://stackoverflow.com/a/36049814
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        """Return the socket."""
        return self._sock

    @sock.setter
    def sock(self, value):
        """When modifying the socket, ensure that it is ssl wrapped."""
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    """
    Increases relability with some printers
    Courtesy @WolfwithSword
    """

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            session = self.sock.session
            if isinstance(self.sock, ssl.SSLSocket):
                session = self.sock.session
            conn = self.context.wrap_socket(
                conn, server_hostname=self.host, session=session
            )
        return conn, size

    def storbinary_no_unwrap(self, cmd, fp, blocksize=8192, callback=None, rest=None):
        """Version of storbinary that skips conn.unwrap() to avoid SSL timeout."""
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while True:
                buf = fp.read(blocksize)
                if not buf:
                    break
                conn.sendall(buf)
                if callback:
                    callback(buf)
            # SKIP conn.unwrap() which causes timeout
            conn.close()
        return self.voidresp()


@dataclass
class BambuClient:
    """Initialize Bambu Client to connect to MQTT Broker"""

    _watchdog = None
    _camera = None
    _mqtt = None
    _usage_hours: float = 0
    _test_mode: bool = False
    _mock: bool = False
    _last_error_code: mqtt.ReasonCode | int = 0
    _connack_code: mqtt.ReasonCode | None = None
    client = None

    def __init__(self, config):
        self._config = config
        self.host = config["host"]
        self._callback = None
        self._test_mode = False

        self._access_code = config.get("access_code", "")
        self._auth_token = config.get("auth_token", "")
        self._device_type = config.get("device_type", "unknown").upper()
        self._local_mqtt = config.get("local_mqtt", False)
        self._serial = config.get("serial", "")
        self._enable_camera = config.get("enable_camera", True) and (self.host != "")
        self._enable_ftp = self.host != ""
        if self._serial.startswith("MOCK-"):
            self._enable_ftp = False
            self._enable_camera = False
            self._mock = True
        self._usage_hours = config.get("usage_hours", 0)
        self._username = config.get("username", "")
        # 0 means no print models are downloaded from the printer at all; only cloud task data is used.
        self._print_cache_count = max(-1, int(config.get("print_cache_count", 1)))
        # Total size limit for the print cache in MB. 0 means no size limit (count limit only).
        self._print_cache_max_mb = max(0, int(config.get("print_cache_max_mb", 0)))
        self._timelapse_cache_count = max(
            -1, int(config.get("timelapse_cache_count", 0))
        )
        self._disable_ssl_verify = config.get("disable_ssl_verify", False)
        self._cache_path = config.get(
            "file_cache_path", f"/media/ha-bambulab/{self._serial}"
        )
        # Shared by all printers so a custom filament learned on one names trays on the others.
        self.custom_filament_store_path = config.get("custom_filament_store_path")
        self._tcp6000_media_supported = None
        self._tcp6000_media_storages = []
        self._tcp6000_media_probe_time = 0.0
        # What the printer last answered port 990 with in cleartext, so the warning isn't repeated.
        self._ftps_cleartext_reply_warned: str | None = None

        self._connected = False
        self._device_confirmed = False
        self._port = 8883
        self._refreshed = False
        self._last_error_code = 0
        # The return code of the last CONNACK, or None before the first one.
        self._connack_code: mqtt.ReasonCode | None = None
        self._offline_timer: threading.Timer | None = None
        self._offline_lock = threading.Lock()

        self._device = Device(self)
        self.bambu_cloud = BambuCloud(
            region=config.get("region", ""),
            email=config.get("email", ""),
            username=config.get("username", ""),
            auth_token=config.get("auth_token", ""),
        )
        self._loaded_slicer_settings = False
        self.slicer_settings = SlicerSettings(
            self,
            startup_delay=config.get("slicer_settings_startup_delay", 0),
        )
        language = config.get("user_language", "pt")
        if "zh" in language:
            language = "zh-CN"
        else:
            language = language[:2]
        self._user_language = language

    @property
    def settings(self):
        return self._config

    @property
    def cache_path(self):
        return self._cache_path

    @property
    def user_language(self):
        return self._user_language

    @property
    def connected(self):
        """Return if connected to server"""
        return self._connected

    @property
    def camera_enabled(self):
        return self._enable_camera

    def callback(self, event: str):
        if self._callback is not None:
            self._callback(event)

    def _describe_sent(self, payload):
        """What to log for a published payload: its command, or the payload itself.

        The command is a string "command" at the top level, or one in a single
        top-level section such as "print", "security" or "info". When it can't be
        identified, the full payload is logged so nothing about the publish is
        lost.
        """
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
            if isinstance(data, dict):
                if isinstance(data.get("command"), str):
                    return f"command '{data['command']}'"
                sections = [
                    value
                    for value in data.values()
                    if isinstance(value, dict) and isinstance(value.get("command"), str)
                ]
                if len(sections) == 1:
                    return f"command '{sections[0]['command']}'"
        except ValueError:
            pass
        return str(payload)

    def publish_to_printer(self, payload):
        """Publish a JSON payload the proxy produced to the printer's request topic."""
        result = self.client.publish(f"device/{self._serial}/request", payload)
        if result.rc == 0:
            LOGGER.debug(
                f"Sent {self._describe_sent(payload)} to topic device/{self._serial}/request"
            )
            return True

        LOGGER.error(f"Failed to send message to topic device/{self._serial}/request")
        return False

    def set_json_proxy(self, proxy):
        """Install the callable the coordinator hands JSON payloads to.

        The proxy is called with a JSON payload (str) and whether it is on its way to the
        printer (bool), and it drives this client itself with whatever the rewrite service
        answered: publish_to_printer to send payloads to the printer, handle_received
        to process payloads as if the printer had sent them. Once called it is in charge
        of the payload; only an exception out of the proxy lets the payload through as if
        there were no proxy at all. A proxy that delivers synchronously returns the
        publish result (False means the printer's broker refused it); one that schedules
        the chain later returns None.
        """
        self._json_proxy = proxy

    def _ask_proxy(self, payload, to_printer):
        """Offer a JSON payload to the proxy, returning (handled, proxy result).

        A proxy that is installed and does not raise is in charge of the payload whatever
        it returns. Only an exception behaves as if there were no proxy, and then only
        that once per distinct failure.
        """
        proxy = getattr(self, "_json_proxy", None)
        if proxy is None:
            return False, None
        try:
            return True, proxy(json.dumps(payload), to_printer)
        except Exception as e:
            failure = f"JSON rewrite proxy failed: {type(e)}: {e}"
            if failure != getattr(self, "_last_proxy_failure", None):
                self._last_proxy_failure = failure
                LOGGER.error(failure)
            return False, None

    def _publish_proxied(self, msg):
        """Publish a message, giving the JSON proxy the first word on it."""
        handled, result = self._ask_proxy(msg, True)
        if handled:
            # A synchronous pass-through reports the broker result; an asynchronous chain
            # returns None and stays optimistic until it delivers.
            return result is not False

        payload = json.dumps(msg)
        result = self.client.publish(f"device/{self._serial}/request", payload)
        if result.rc == 0:
            LOGGER.debug(
                f"Sent {self._describe_sent(msg)} to topic device/{self._serial}/request"
            )
            return True

        LOGGER.error(f"Failed to send message to topic device/{self._serial}/request")
        return False

    def set_camera_enabled(self, enable):
        self._enable_camera = enable and (self.host != "")
        if self._enable_camera:
            self.start_camera()
        else:
            self.stop_camera()

    @property
    def ftp_enabled(self):
        return self._enable_ftp

    @property
    def model_download_enabled(self):
        """Whether each print's 3mf (and the G-code in it) is downloaded from the printer."""
        return self._enable_ftp and self._print_cache_count != 0

    @property
    def local_tls_context(self):
        if self._disable_ssl_verify:
            return create_insecure_ssl_context()
        else:
            return create_local_ssl_context()

    @property
    def tcp6000_media_supported(self):
        return self._tcp6000_media_supported

    @property
    def tcp6000_media_storages(self):
        return self._tcp6000_media_storages

    def probe_remote_media_sources(self, force: bool = False) -> bool:
        """Probe TCP 6000 media support without listing or downloading files."""
        from .media_sources import TCP6000_PROBE_TTL_SECONDS

        now = time.time()
        if (
            not force
            and self._tcp6000_media_supported is not None
            and now - self._tcp6000_media_probe_time < TCP6000_PROBE_TTL_SECONDS
        ):
            return self._tcp6000_media_supported
        if self._mock or not self.ftp_enabled:
            self._tcp6000_media_supported = False
            self._tcp6000_media_storages = []
            self._tcp6000_media_probe_time = now
            return False

        try:
            from .media_sources import Tcp6000MediaSource

            source = Tcp6000MediaSource(self, connect_timeout=3.0, command_timeout=5.0)
            try:
                self._tcp6000_media_storages = source.probe()
                self._tcp6000_media_supported = True
                LOGGER.debug(
                    f"TCP 6000 media probe succeeded: {self._tcp6000_media_storages}"
                )
                return True
            finally:
                source.close()
        except Exception as e:
            self._tcp6000_media_supported = False
            self._tcp6000_media_storages = []
            LOGGER.debug(f"TCP 6000 media probe failed: {type(e)} Args: {e}")
            return False
        finally:
            self._tcp6000_media_probe_time = now

    def setup_tls(self):
        if self._local_mqtt:
            self.client.tls_set_context(self.local_tls_context)
            if self._disable_ssl_verify:
                self.client.tls_insecure_set(True)
        else:
            self.client.tls_set()

    async def connect(self, callback):
        """Connect to the MQTT Broker"""
        if self._mock:
            self.client = MockMQTTClient(self._serial)
        else:
            self.client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=f"ha-bambulab-{uuid.uuid4()}",
                protocol=mqtt.MQTTv311,
                clean_session=True,
            )
            self.client.enable_logger()
        self._callback = callback
        self.client.on_connect = self.on_connect
        self.client.on_connect_fail = self.on_connect_fail
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        # Set reconnect polling back off. Starting at 1s doubling up to 30s between connection attempts.
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)

        # Run the blocking tls_set method in a separate thread
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self.setup_tls)

        if self._local_mqtt:
            self.client.username_pw_set("bblp", password=self._access_code)
        else:
            self.client.username_pw_set(self._username, password=self._auth_token)

        await self._device.print_job.async_prune_print_history_files()
        await self._device.print_job.async_prune_timelapse_files()
        await loop.run_in_executor(None, self.probe_remote_media_sources)

        LOGGER.debug("Starting MQTT listener thread")
        self._mqtt = MqttThread(self)
        self._mqtt.start()

    def subscribe_and_request_info(self):
        self.subscribe()
        self.publish(GET_VERSION)
        self.publish(PUSH_ALL)

    def on_connect(
        self,
        client_: mqtt.Client,
        userdata: None,
        flags: dict[str, Any],
        result_code: mqtt.ReasonCode,
        properties: mqtt.Properties | None = None,
    ):
        """Handle connection"""
        self._connack_code = result_code
        if result_code != 0:
            # The printer turned the connection away. paho closes it and calls on_disconnect next,
            # which needs this code: paho reports every refusal there as code 5.
            LOGGER.debug(
                f"On Connect: Printer refused the connection: {result_code.value}"
            )
            return
        LOGGER.debug(f"On Connect: Connected to printer: {result_code.value}")
        self._on_connect()

    def on_connect_fail(
        self, client_: mqtt.Client | None = None, userdata: None = None
    ):
        """Called when a connection attempt fails: by MqttThread for the first connection and
        by paho for its own reconnects."""
        if self._local_mqtt:
            # The printer is off or its IP address changed. The coordinator finds out which.
            self.callback("event_printer_unreachable")

    def start_camera(self):
        if not self._device.supports_feature(Features.CAMERA_RTSP):
            if self._device.supports_feature(Features.CAMERA_IMAGE):
                if self._enable_camera and not self._test_mode:
                    if self._camera is not None and self._camera.is_alive():
                        LOGGER.debug("Chamber Image thread already running")
                    elif (
                        self._device.info.ip_address != ""
                        and self._device.info.ip_address != "0.0.0.0"
                        and self._access_code != ""
                    ):
                        LOGGER.debug("Starting Chamber Image thread")
                        self._camera = ChamberImageThread(self)
                        self._camera.start()
                    else:
                        LOGGER.debug(
                            "Skipping camera setup as local access details not provided."
                        )

    def stop_camera(self):
        if self._camera is not None:
            LOGGER.debug("Stopping Chamber Image thread")
            _stop_thread(self._camera, "Chamber image")
            self._camera = None

    def _on_connect(self):
        self._connected = True
        self._device_confirmed = False

        self.subscribe_and_request_info()

    def _on_device_confirmed(self):
        """Called on first data payload received from the printer after connection."""
        if self._device_confirmed:
            return
        self._device_confirmed = True
        LOGGER.debug("Device confirmed: first data payload received from printer")

        if (
            self._device.info.ip_address != ""
            and self._device.info.ip_address != "0.0.0.0"
        ):
            LOGGER.debug("Starting watchdog thread")
            self._watchdog = WatchdogThread(self)
            self._watchdog.start()

        # Start camera if enabled
        self.start_camera()

    def on_disconnect(
        self,
        client_: mqtt.Client,
        userdata: None,
        disconnect_flags: mqtt.DisconnectProperties | None,
        result_code: mqtt.ReasonCode,
        properties: mqtt.Properties | None = None,
    ):
        """Called when MQTT Disconnects"""
        if result_code == 5 and self._connack_code not in (None, 4, 5):
            # paho reports every refused connection as code 5, whatever reason the printer gave.
            # Only CONNACK 4 (bad user name or password) and 5 (not authorised) mean the access
            # code was rejected. Anything else, such as 3 (server unavailable), says nothing about
            # the code and may clear up on the next attempt, so let paho keep retrying.
            LOGGER.debug(
                f"On Disconnect: Printer refused the connection with code {self._connack_code.value}. Retrying."
            )
            self._on_disconnect()
            return
        if result_code == 0:
            LOGGER.debug("On Disconnect: Printer disconnected cleanly")
        else:
            if self._last_error_code != result_code:
                if result_code == 5:
                    LOGGER.error(
                        "On Disconnect: Printer disconnected with Access Denied error. Check serial, access code and IP address."
                    )
                    # Tell the integration layer the printer rejected the access code. The usual cause is a
                    # rotated code (a factory reset regenerates it), which the coordinator can recover from
                    # Bambu Cloud for cloud-linked printers - or surface as a repair issue for LAN setups.
                    self.callback("event_printer_access_denied")
                else:
                    LOGGER.debug(
                        f"On Disconnect: Printer disconnected with error code: {result_code.value}"
                    )
            else:
                LOGGER.debug(
                    f"On Disconnect: Printer disconnected with error code: {result_code.value}"
                )
        self._last_error_code = result_code
        # A clean disconnect is one we asked for and access denied won't resolve itself. Anything else
        # may be a momentary drop that paho recovers from straight away.
        self._on_disconnect(allow_grace_period=result_code not in (0, 5))
        if self._last_error_code == 5:
            # Error code 5 is access denied. This is not likely to resolve itself. Do not loop forever.
            self.client.disconnect()

    def _on_disconnect(self, allow_grace_period: bool = True):
        LOGGER.debug("_on_disconnect: Lost connection to the printer")
        self._loaded_slicer_settings = False
        self._connected = False
        self._device_confirmed = False
        if allow_grace_period:
            self._set_offline_after_grace_period()
        else:
            self._set_offline()
        if self._watchdog is not None:
            LOGGER.debug("Stopping watchdog thread")
            _stop_thread(self._watchdog, "Watchdog")
        self.stop_camera()

    def _cancel_offline_timer(self):
        """Callers must hold the offline lock."""
        if self._offline_timer is not None:
            self._offline_timer.cancel()
            self._offline_timer = None

    def _set_online(self):
        with self._offline_lock:
            self._cancel_offline_timer()
            self._device.info.set_online(True)

    def _set_offline(self):
        with self._offline_lock:
            self._cancel_offline_timer()
            self._device.info.set_online(False)

    def _set_offline_after_grace_period(self):
        # State reported before the drop can't be trusted even if the printer never shows as offline.
        self._device.hotend_rack.invalidate_control_state()
        with self._offline_lock:
            if self.client is None:
                # We have been shut down.
                return
            if self._offline_timer is not None or not self._device.info.online:
                # Already waiting or already offline. A repeated drop must not extend the wait.
                return
            self._offline_timer = threading.Timer(
                OFFLINE_GRACE_PERIOD, self._on_grace_period_expired
            )
            self._offline_timer.daemon = True
            self._offline_timer.start()

    def _on_grace_period_expired(self):
        """Called on the timer's own thread."""
        with self._offline_lock:
            if threading.current_thread() is not self._offline_timer:
                # The printer came back just as this timer fired.
                return
            self._offline_timer = None
            LOGGER.debug(
                f"Connection not restored within {OFFLINE_GRACE_PERIOD} seconds."
            )
            self._device.info.set_online(False)

    def _on_watchdog_fired(self):
        LOGGER.info("Watch dog fired")
        self._set_offline()
        self.publish(START_PUSH)

    def on_jpeg_received(self, bytes):
        self._device.chamber_image.set_image(bytes)

    def on_message(self, client, userdata, message):
        """Return the payload when received"""
        try:
            json_data = safe_json_loads(message.payload)
        except Exception as e:
            # Malformed payloads used to be logged and dropped inside handle_received;
            # don't let one escape the paho callback and tear down the listener loop.
            LOGGER.error("An exception occurred processing a message:", exc_info=e)
            LOGGER.debug(message.payload)
            return
        handled, _ = self._ask_proxy(json_data, False)
        if handled:
            # The proxy is in charge and drives the client with the answers.
            return
        self.handle_received(message)

    def handle_received(self, message):
        """Process a payload from the printer (or one the proxy produced on its behalf).

        The proxy calls this with the payloads it wants processed as received, so it must
        not go back through on_message: that would offer them to the proxy again.
        """
        try:
            if self.client is None:
                # We have been shut down. Drop any messages we receive late.
                return

            if not self._loaded_slicer_settings:
                # Only update slicer settings once per successful connection to the printer.
                self._loaded_slicer_settings = True
                # This does blocking cloud HTTP calls. Run it off the paho network thread
                # so a slow cloud response cannot stall the keepalive ping and drop the
                # MQTT connection.
                threading.Thread(
                    target=self.slicer_settings.update,
                    name=f"{self._device.info.device_type}-SlicerSettings",
                    daemon=True,
                ).start()

            if self._refreshed:
                # X1 mqtt payload is inconsistent. Adjust it for consistent logging.
                clean_msg = re.sub(r"\\n *", "", str(message.payload))
                # And adjust all payload to be meet proper json syntax instead of being pythonized so I can feed it directly into an online json prettifier
                clean_msg = re.sub(r"\'", '"', str(clean_msg))
                clean_msg = re.sub(r"True", "true", str(clean_msg))
                clean_msg = re.sub(r"False", "false", str(clean_msg))
                LOGGER.debug(f"Received data: {clean_msg}")

            json_data = safe_json_loads(message.payload)
            if json_data.get("event"):
                # These are events from the bambu cloud mqtt feed and allow us to detect when a local
                # device has connected/disconnected (e.g. turned on/off)
                if json_data.get("event").get("event") == "client.connected":
                    LOGGER.debug("Client connected event received.")
                    self._on_disconnect()  # We aren't guaranteed to recieve a client.disconnected event.
                    self._on_connect()
                elif json_data.get("event").get("event") == "client.disconnected":
                    LOGGER.debug("Client disconnected event received.")
                    self._on_disconnect(allow_grace_period=False)
            else:
                self._set_online()
                self._on_device_confirmed()
                if self._watchdog is not None:
                    self._watchdog.received_data()
                if json_data.get("print"):
                    self._device.print_update(data=json_data.get("print"))
                    if json_data.get("print").get("msg", 0) == 0:
                        self._refreshed = False
                elif (
                    json_data.get("info")
                    and json_data.get("info").get("command") == "get_version"
                ):
                    self._device.info_update(data=json_data.get("info"))
                elif json_data.get("system") and json_data.get("system").get("command"):
                    self._device.observe_system_command(data=json_data.get("system"))
                elif json_data.get("update"):
                    self._device.info.name_update(data=json_data.get("update"))

        except Exception as e:
            LOGGER.error("An exception occurred processing a message:", exc_info=e)
            LOGGER.debug(message.payload)

    def subscribe(self):
        """Subscribe to report topic"""
        LOGGER.debug(f"Subscribing: device/{self._serial}/report")
        self.client.subscribe(f"device/{self._serial}/report")

    def publish(self, msg):
        """Publish a custom message"""
        return self._publish_proxied(msg)

    async def refresh(self):
        """Force refresh data"""
        LOGGER.debug("Force Refresh: Getting Version Info")
        self._refreshed = True
        self.publish(GET_VERSION)
        LOGGER.debug("Force Refresh: Request Push All")
        self._refreshed = True
        self.publish(PUSH_ALL)

    def get_device(self):
        """Return device"""
        return self._device

    def disconnect(self):
        """Disconnect the Bambu Client from server"""
        LOGGER.debug("Disconnect: Client Disconnecting")

        # Break the paho network loop before joining the MQTT thread - loop_forever()
        # only returns once disconnect() has been called, so joining first would always
        # run into the full join timeout and stall the caller for that long.
        if self._mqtt is not None:
            self._mqtt.stop()
        if self.client is not None:
            try:
                self.client.disconnect()
                self.client.loop_stop()
            except Exception as e:
                LOGGER.debug(f"Error during MQTT disconnect: {e}")

        # Stop and wait for background threads
        if self._mqtt is not None:
            LOGGER.debug("Stopping MQTT thread")
            self._mqtt.join(timeout=5)
            self._mqtt = None

        if self._watchdog is not None:
            LOGGER.debug("Stopping watchdog thread")
            self._watchdog.stop()
            self._watchdog.join(timeout=5)
            self._watchdog = None

        if self._camera is not None:
            LOGGER.debug("Stopping camera thread")
            self._camera.stop()
            self._camera.join(timeout=5)
            self._camera = None

        with self._offline_lock:
            self._cancel_offline_timer()
            self.client = None

    def ftp_connection(self) -> ImplicitFTP_TLS:
        ftp = ImplicitFTP_TLS(context=self.local_tls_context)
        try:
            ftp.connect(host=self._device.info.ip_address, port=FTPS_PORT, timeout=15)
        except ssl.SSLError as e:
            if e.reason == "WRONG_VERSION_NUMBER":
                self._report_ftps_cleartext_reply()
            raise
        ftp.login(user="bblp", passwd=self._access_code)
        ftp.prot_p()
        return ftp

    def _report_ftps_cleartext_reply(self) -> None:
        """Say what the printer answered port 990 with when it was not TLS.

        WRONG_VERSION_NUMBER means the printer's first bytes were not a TLS record, typically an
        FTP status line such as "421 ..." sent in cleartext. OpenSSL has consumed those bytes,
        so open one plain connection and read them. Warn once per distinct reply.
        """
        reply = read_cleartext_reply(self._device.info.ip_address, FTPS_PORT)
        if reply is None:
            LOGGER.debug(
                "Printer answered port 990 with something other than TLS, and nothing readable on a retry."
            )
            return
        if reply == self._ftps_cleartext_reply_warned:
            LOGGER.debug(f"Printer answered port 990 in cleartext again: {reply}")
            return
        self._ftps_cleartext_reply_warned = reply
        LOGGER.warning(
            f"The printer refused the FTPS connection on port 990 with a cleartext reply: '{reply}'. "
            f"Print models, cover images and timelapses can't be read over FTPS while it does."
        )

    async def try_connection(self):
        """Test if we can connect to an MQTT broker."""
        LOGGER.debug("Try Connection")

        result: queue.Queue[int] = queue.Queue(maxsize=1)

        self.received_info = False
        self.received_push = False

        def try_on_connect(
            client_: mqtt.Client,
            userdata: None,
            flags: dict[str, Any],
            result_code: mqtt.ReasonCode,
            properties: mqtt.Properties | None = None,
        ):

            LOGGER.debug(f"try_on_connect: Connected to printer: {result_code.value}")
            self.subscribe_and_request_info()

        def try_on_disconnect(
            client_: mqtt.Client,
            userdata: None,
            disconnect_flags: mqtt.DisconnectProperties | None,
            result_code: mqtt.ReasonCode,
            properties: mqtt.Properties | None = None,
        ):
            """Called when MQTT Disconnects"""
            LOGGER.debug("try_on_disconnect: Lost connection to the printer")
            if result_code == 0:
                LOGGER.debug("Printer disconnected cleanly")
            else:
                LOGGER.warning(
                    f"Printer disconnected with error code: {result_code.value}"
                )
                result.put(result_code)

            try_disconnect()

        def try_disconnect():
            if self.client is not None:
                try:
                    self.client.loop_stop()
                    self.client.disconnect()
                except Exception as e:
                    LOGGER.debug(f"Error during MQTT disconnect: {e}")
                finally:
                    self.client = None

        def try_on_message(client, userdata, message):
            try:
                json_data = safe_json_loads(message.payload)
            except Exception as e:
                # A malformed payload must not escape the paho callback during the
                # connection test; drop it the same way on_message does.
                LOGGER.error("An exception occurred processing a message:", exc_info=e)
                LOGGER.debug(message.payload)
                return
            if not isinstance(json_data, dict):
                LOGGER.error(
                    "An exception occurred processing a message: payload was not a JSON object"
                )
                LOGGER.debug(message.payload)
                return

            # X1 mqtt payload is inconsistent. Adjust it for consistent logging.
            clean_msg = re.sub(r"\\n *", "", str(message.payload))
            # And adjust all payload to be meet proper json syntax instead of being pythonized so I can feed it directly into an online json prettifier
            clean_msg = re.sub(r"\'", '"', str(clean_msg))
            clean_msg = re.sub(r"True", "true", str(clean_msg))
            clean_msg = re.sub(r"False", "false", str(clean_msg))

            LOGGER.debug(f"try_on_message: Got '{clean_msg}'")
            info = json_data.get("info")
            if isinstance(info, dict) and info.get("command") == "get_version":
                LOGGER.debug("Got Version Command Data")
                self._device.info_update(data=info)
                self.received_info = True
            print_data = json_data.get("print")
            if (
                isinstance(print_data, dict)
                and print_data.get("command", "") == "push_status"
                and print_data.get("msg", 0) == 0
            ):
                self._device.print_update(data=print_data)
                self.received_push = True
            # Observe system command is not needed here because it is not an initial message.

            if self.received_info and self.received_push:
                result.put(0)

        self._test_mode = True
        if self._mock:
            self.client = MockMQTTClient(self._serial)
        else:
            self.client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2
            )
        self.client.on_connect = try_on_connect
        self.client.on_disconnect = try_on_disconnect
        self.client.on_message = try_on_message

        # Run the blocking tls_set method in a separate thread
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self.setup_tls)

        host = self.host if self._local_mqtt else self.bambu_cloud.cloud_mqtt_host
        if self._local_mqtt:
            self.client.username_pw_set("bblp", password=self._access_code)
        else:
            self.client.username_pw_set(self._username, password=self._auth_token)

        LOGGER.debug(f"Test connection: Connecting to {host}")
        try:
            self.client.connect(host, self._port)
            self.client.loop_start()
            LOGGER.debug("Waiting for reponse.")
            return_result = result.get(timeout=10)
            if return_result == 0:
                LOGGER.debug("Connection test was successful")
            else:
                LOGGER.debug(f"Connection test failed with result: {return_result}")
            return return_result
        except OSError as e:
            LOGGER.error(f"Connection test to '{host}' failed: {type(e)} Args: {e}")
            # A socket timeout has no errno.
            return -1 if isinstance(e, TimeoutError) else e.errno
        except queue.Empty:
            LOGGER.error(f"Connection test to '{host}' failed with timeout")
            return -1
        finally:
            # Make sure we definitely clean up in all paths.
            try_disconnect()

    async def __aenter__(self):
        """Async enter.
        Returns:
            The BambuLab object.
        """
        return self

    async def __aexit__(self, *_exc_info):
        """Async exit.
        Args:
            _exc_info: Exec type.
        """
        self.disconnect()

    def download_3mf_and_extract_metadata(self, model_file, thumbnail_cache_path=None):
        return self._device.print_job.extract_3mf_metadata(
            model_file, thumbnail_cache_path=thumbnail_cache_path
        )


@functools.lru_cache(maxsize=1)
def create_local_ssl_context():
    """
    This context validates the certificate for TLS connections to local printers.
    """
    script_path = os.path.abspath(__file__)
    directory_path = os.path.dirname(script_path)
    context = ssl.create_default_context()
    certs_dir = os.path.join(directory_path, "certs")
    for filename in os.listdir(certs_dir):
        if filename.endswith(".cert"):
            context.load_verify_locations(cafile=os.path.join(certs_dir, filename))

    # Ignore "CA cert does not include key usage extension" error since python 3.13
    # See note in https://docs.python.org/3/library/ssl.html#ssl.create_default_context
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    # Workaround because some users get this error despite SNI: "certificate verify failed: IP address mismatch"
    context.check_hostname = False
    # P2S firmware 01.02.00.00 never responds to a TLS 1.3 ClientHello, hanging the
    # handshake until timeout. TLS 1.2 is answered immediately, so cap it there.
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context


@functools.lru_cache(maxsize=1)
def create_insecure_ssl_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    # P2S firmware 01.02.00.00 never responds to a TLS 1.3 ClientHello, hanging the
    # handshake until timeout. TLS 1.2 is answered immediately, so cap it there.
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context
