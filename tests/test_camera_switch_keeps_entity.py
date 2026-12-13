"""Issue #2077: turning the camera switch off must not delete the camera entity.

The switch used to stop the camera platform from creating the entity, and the
cleanup after a reload then removed it from the entity registry. Dashboards and
automations that pointed at it broke. The entity now stays and goes unavailable.
"""

import asyncio
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import camera as camera_platform
from custom_components.bambu_lab import image as image_platform
from custom_components.bambu_lab.camera import (
    CHAMBER_CAMERA_SENSOR,
    BambuLabImageCamera,
    BambuLabRtspCamera,
)
from custom_components.bambu_lab.const import DOMAIN, Options
from custom_components.bambu_lab.image import CHAMBER_IMAGE_SENSOR, ChamberImage
from custom_components.bambu_lab.pybambu.const import Features

RTSP_URL = "rtsps://192.168.1.50:322/streaming/live/1"


def _make_coordinator(*, camera: bool, image_camera: bool = False, rtsp: bool = False):
    options = {Options.CAMERA: camera, Options.IMAGECAMERA: image_camera}
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.get_option_enabled.side_effect = lambda option: options[option]
    coordinator.options = options
    model = coordinator.get_model()
    model.has_full_printer_data = True
    model.info.online = True
    model.info.serial = "PRINTER"
    model.info.ip_address = "192.168.1.50"
    model.camera.rtsp_url = RTSP_URL
    features = {Features.CAMERA_RTSP: rtsp, Features.CAMERA_IMAGE: not rtsp}
    model.supports_feature.side_effect = lambda feature: features.get(feature, False)
    return coordinator


def _config_entry():
    entry = MagicMock()
    entry.entry_id = "entry"
    entry.data = {"serial": "PRINTER"}
    entry.options = {"access_code": "12345678"}
    return entry


def _setup_camera_platform(coordinator):
    entry = _config_entry()
    hass = MagicMock()
    hass.data = {DOMAIN: {entry.entry_id: coordinator}}
    added = []
    asyncio.run(camera_platform.async_setup_entry(hass, entry, added.extend))
    return added


def _setup_image_platform(coordinator):
    entry = _config_entry()
    hass = MagicMock()
    hass.data = {DOMAIN: {entry.entry_id: coordinator}}
    added = []
    asyncio.run(image_platform.async_setup_entry(hass, entry, added.extend))
    return added


@pytest.mark.parametrize(
    ("rtsp", "camera_class"),
    [(True, BambuLabRtspCamera), (False, BambuLabImageCamera)],
)
def test_camera_entity_is_created_when_camera_switch_is_off(rtsp, camera_class):
    coordinator = _make_coordinator(camera=False, rtsp=rtsp)

    added = _setup_camera_platform(coordinator)

    assert [type(entity) for entity in added] == [camera_class]


def test_chamber_image_entity_is_created_when_camera_switch_is_off():
    coordinator = _make_coordinator(camera=False, image_camera=True)

    added = _setup_image_platform(coordinator)

    assert any(isinstance(entity, ChamberImage) for entity in added)


def test_exists_fn_no_longer_depends_on_camera_switch():
    coordinator = _make_coordinator(camera=False)
    assert CHAMBER_CAMERA_SENSOR.exists_fn(coordinator)
    assert not CHAMBER_IMAGE_SENSOR.exists_fn(coordinator)

    coordinator.options[Options.IMAGECAMERA] = True
    assert not CHAMBER_CAMERA_SENSOR.exists_fn(coordinator)
    assert CHAMBER_IMAGE_SENSOR.exists_fn(coordinator)


def test_rtsp_camera_unavailable_while_camera_switch_is_off():
    coordinator = _make_coordinator(camera=True, rtsp=True)
    camera = BambuLabRtspCamera(coordinator, _config_entry())
    assert camera.available

    coordinator.options[Options.CAMERA] = False

    assert not camera.available
    assert not camera.is_streaming
    assert asyncio.run(camera.stream_source()) is None


def test_image_camera_unavailable_while_camera_switch_is_off():
    coordinator = _make_coordinator(camera=True)
    camera = BambuLabImageCamera(coordinator, _config_entry())
    assert camera.available

    coordinator.options[Options.CAMERA] = False

    assert not camera.available
    assert not camera.is_streaming


def test_chamber_image_unavailable_while_camera_switch_is_off():
    coordinator = _make_coordinator(camera=True, image_camera=True)
    image = ChamberImage(MagicMock(), coordinator, CHAMBER_IMAGE_SENSOR)
    assert image.available

    coordinator.options[Options.CAMERA] = False

    assert not image.available
