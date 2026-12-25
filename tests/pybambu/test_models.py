import io
import json
import os
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, call, patch
from zipfile import ZipFile

from PIL import Image
from pybambu.const import FansEnum, Features, Printers
from pybambu.media_sources import (
    Ftps990MediaSource,
    RemoteMediaFile,
    Tcp6000MediaSource,
)
from pybambu.models import (
    AMSList,
    Camera,
    Device,
    Extruder,
    Fans,
    FilamentTrackSwitch,
    HMSList,
    Hotend,
    HotendRack,
    Info,
    PrintError,
    PrintJob,
    StageAction,
    Temperature,
    ams_slot_name,
    encode_illegal_filename_chars,
    model_gcode_checksums,
    model_title,
    normalize_ams_slot,
)


class TestPrintJob(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.print_job = PrintJob(self.client)
        # Load test data from P1P.json
        with open(os.path.join(os.path.dirname(__file__), "P1P.json")) as f:
            self.test_data = json.load(f)

    def test_print_update_basic(self):
        # Test basic print update with minimal data
        data = self.test_data["push_all"]

        result = self.print_job.print_update(data)
        self.assertTrue(result)
        self.assertEqual(self.print_job.print_percentage, 0)
        self.assertEqual(self.print_job.gcode_state, "FAILED")
        self.assertEqual(self.print_job.remaining_time, 759)
        self.assertEqual(self.print_job.current_layer, 1)
        self.assertEqual(self.print_job.total_layers, 70)

    def test_normalize_ams_slot(self):
        # Touchscreen-started print from the second AMS HT: ams_mapping [516] = unit 129, tray 0.
        self.assertEqual(normalize_ams_slot(516), 17)
        self.assertEqual(normalize_ams_slot(512), 16)
        self.assertEqual(ams_slot_name(normalize_ams_slot(516)), "AMS HT 2")
        # Regular trays, flat HT slots and the external spool are left alone.
        for index in (0, 3, 15, 16, 23, 254, 255):
            self.assertEqual(normalize_ams_slot(index), index)

    def test_ams_mapping_is_normalized_on_receipt(self):
        self.print_job.print_update({"ams_mapping": [3, 516]})
        self.assertEqual(self.print_job.ams_mapping, [3, 17])

    def test_ams_slot_name(self):
        # Regular AMS units occupy slots 0-15, four trays each.
        self.assertEqual(ams_slot_name(0), "AMS 1 Tray 1")
        self.assertEqual(ams_slot_name(3), "AMS 1 Tray 4")
        self.assertEqual(ams_slot_name(4), "AMS 2 Tray 1")
        self.assertEqual(ams_slot_name(15), "AMS 4 Tray 4")
        # AMS HT units follow on at slots 16-23, one spool each. Observed in a real
        # amsDetailMapping entry pairing {'ams': 16} with {'amsId': 128, 'slotId': 0}.
        self.assertEqual(ams_slot_name(16), "AMS HT 1")
        self.assertEqual(ams_slot_name(23), "AMS HT 8")
        # The AMS HT unit ids are also accepted, as reported by amsId and the active tray.
        self.assertEqual(ams_slot_name(128), "AMS HT 1")
        self.assertEqual(ams_slot_name(135), "AMS HT 8")
        # Anything else is not a real slot - 255 is reported when no AMS is in use.
        # (24-27 are the AMS Lite of an A2L, see test_a2l_ams_lite_slots.py.)
        self.assertIsNone(ams_slot_name(44))
        self.assertIsNone(ams_slot_name(127))
        self.assertIsNone(ams_slot_name(136))
        self.assertIsNone(ams_slot_name(255))
        self.assertIsNone(ams_slot_name(-1))

    def test_ams_mapping_from_tray_mapping(self):
        # Real H2C job: AMS HT unit 129, then AMS unit 1 trays 1, 4 and 3, plus an unused filament.
        self.print_job.print_update({"mapping": [33024, 256, 259, 258, 65535]})
        self.assertEqual(
            self.print_job.get_ams_mapping,
            [
                {"ams": 129, "tray": 0},
                {"ams": 1, "tray": 0},
                {"ams": 1, "tray": 3},
                {"ams": 1, "tray": 2},
                None,
            ],
        )

    def test_ams_mapping_external_spool(self):
        self.print_job.print_update({"mapping": [65280]})
        self.assertEqual(self.print_job.get_ams_mapping, [{"ams": 255, "tray": 0}])

    def test_ams_mapping_falls_back_to_slot_indexes(self):
        # Printers without print.mapping only send ams_mapping with flat slot indexes.
        self.print_job.print_update({"ams_mapping": [5, 16, 0]})
        self.assertEqual(
            self.print_job.get_ams_mapping,
            [
                {"ams": 1, "tray": 1},
                {"ams": 128, "tray": 0},
                {"ams": 0, "tray": 0},
            ],
        )

    def test_ams_mapping_prefers_tray_mapping(self):
        self.print_job.print_update({"ams_mapping": [0], "mapping": [32768]})
        self.assertEqual(self.print_job.get_ams_mapping, [{"ams": 128, "tray": 0}])

    def test_get_print_weights_includes_ams_ht(self):
        self.client._device.external_spool[0].active = False
        self.client._device.external_spool[1].active = False

        # Mirrors a real two colour print across an AMS 2 Pro and an AMS HT.
        self.print_job._ams_print_weights[16] = 49.43  # AMS HT 1
        self.print_job._ams_print_weights[3] = 1.38  # AMS 1 Tray 4

        self.assertEqual(
            self.print_job.get_print_weights,
            {"AMS 1 Tray 4": 1.38, "AMS HT 1": 49.43},
        )
        self.assertEqual(
            list(self.print_job.get_print_weights), ["AMS 1 Tray 4", "AMS HT 1"]
        )

    def test_get_print_lengths_includes_ams_ht(self):
        self.client._device.external_spool[0].active = False
        self.client._device.external_spool[1].active = False

        self.print_job._ams_print_lengths[3] = 0.45  # AMS 1 Tray 4
        self.print_job._ams_print_lengths[17] = 16.06  # AMS HT 2

        self.assertEqual(
            self.print_job.get_print_lengths,
            {"AMS 1 Tray 4": 0.45, "AMS HT 2": 16.06},
        )

    def test_running_to_pause_fires_print_paused(self):
        """A running print that pauses raises one paused event."""
        self.print_job.gcode_state = "RUNNING"
        self.print_job.print_update({"gcode_state": "PAUSE"})
        self.client.callback.assert_any_call("event_print_paused")

        self.client.callback.reset_mock()
        self.print_job.print_update({"gcode_state": "PAUSE"})
        self.assertNotIn(
            call("event_print_paused"), self.client.callback.call_args_list
        )

    def test_pause_from_prepare_does_not_fire_print_paused(self):
        """Only a pause during printing counts, matching the old alert."""
        self.print_job.gcode_state = "PREPARE"
        self.print_job.print_update({"gcode_state": "PAUSE"})
        self.assertNotIn(
            call("event_print_paused"), self.client.callback.call_args_list
        )

    def test_late_subtask_name_reloads_model_data(self):
        """Model data loaded by fallback is refreshed when the task name arrives."""
        self.print_job.gcode_state = "RUNNING"
        self.print_job._loaded_model_data = True
        self.print_job._clear_model_data = MagicMock()
        self.print_job._update_task_data = MagicMock()

        self.print_job.print_update({"subtask_name": "Current print"})

        self.print_job._clear_model_data.assert_called_once_with()
        self.print_job._update_task_data.assert_called_once_with()

    def test_known_subtask_name_does_not_reload_model_data(self):
        """Repeated task-name updates do not restart model downloads."""
        self.print_job.gcode_state = "RUNNING"
        self.print_job._subtask_name = "Current print"
        self.print_job._loaded_model_data = True
        self.print_job._clear_model_data = MagicMock()
        self.print_job._update_task_data = MagicMock()

        self.print_job.print_update({"subtask_name": "Current print"})

        self.print_job._clear_model_data.assert_not_called()
        self.print_job._update_task_data.assert_not_called()

    def test_late_subtask_name_does_not_reload_finished_print(self):
        """Late idle-state updates do not fetch model data for an old print."""
        self.print_job.gcode_state = "FINISH"
        self.print_job._loaded_model_data = True
        self.print_job._clear_model_data = MagicMock()
        self.print_job._update_task_data = MagicMock()

        self.print_job.print_update({"subtask_name": "Finished print"})

        self.print_job._clear_model_data.assert_not_called()
        self.print_job._update_task_data.assert_not_called()

    def _start_print_without_task_name(self, now):
        self.client.ftp_enabled = True
        self.client._device.supports_feature.return_value = False
        self.print_job.gcode_state = "FINISH"
        self.print_job._update_task_data = MagicMock()
        with patch("pybambu.models.time.monotonic", return_value=now):
            self.print_job.print_update({"gcode_state": "PREPARE", "subtask_name": ""})
        self.client.publish.reset_mock()

    def test_missing_task_name_requests_pushall(self):
        """A touchscreen reprint with no task name asks the printer for its full status."""
        from pybambu import commands

        self._start_print_without_task_name(now=1000)

        with patch("pybambu.models.time.monotonic", return_value=1029):
            self.print_job.print_update({"gcode_state": "RUNNING"})
        self.client.publish.assert_not_called()

        with patch("pybambu.models.time.monotonic", return_value=1030):
            self.print_job.print_update({"gcode_state": "RUNNING"})
        self.client.publish.assert_called_once_with(commands.PUSH_ALL)

    def test_missing_task_name_requests_are_throttled_and_capped(self):
        """Pushall is heavy on the P1 series: five minutes apart, three at most."""
        from pybambu import commands

        self._start_print_without_task_name(now=1000)

        for now in (1030, 1100, 1330, 1500, 1630, 1930, 5000):
            with patch("pybambu.models.time.monotonic", return_value=now):
                self.print_job.print_update({"gcode_state": "RUNNING"})

        self.assertEqual(
            self.client.publish.call_args_list, [call(commands.PUSH_ALL)] * 3
        )

    def test_known_task_name_does_not_request_pushall(self):
        """Prints that report their task name never trigger the extra request."""
        self._start_print_without_task_name(now=1000)

        with patch("pybambu.models.time.monotonic", return_value=1030):
            self.print_job.print_update(
                {"gcode_state": "RUNNING", "subtask_name": "Current print"}
            )
        self.client.publish.assert_not_called()

    def test_finished_print_does_not_request_pushall(self):
        """An idle printer with no task name is not a missing name."""
        self._start_print_without_task_name(now=1000)

        with patch("pybambu.models.time.monotonic", return_value=1030):
            self.print_job.print_update({"gcode_state": "FINISH"})
        self.client.publish.assert_not_called()

    def test_print_update_tracks_active_print_identity(self):
        """MQTT job identifiers are retained for model-data validation."""
        self.print_job.gcode_state = "RUNNING"

        self.print_job.print_update(
            {
                "model_id": "US-current-model",
                "task_id": "8291",
                "plate_idx": 2,
            }
        )

        self.assertEqual(self.print_job.model_id, "US-current-model")
        self.assertEqual(self.print_job.task_id, "8291")
        self.assertEqual(self.print_job.plate_idx, 2)

    def test_local_print_does_not_apply_cloud_cover_when_ftp_available(self):
        """A stale cloud task must not overwrite a local print's FTP cover."""
        self.client.ftp_enabled = True
        self.client.bambu_cloud.auth_token = "token"
        self.client.bambu_cloud.get_latest_task_for_printer.return_value = {
            "cover": "https://example.invalid/stale.png",
            "status": 2,
        }
        self.print_job._print_type = "local"

        self.print_job._download_task_data_from_cloud()

        self.client.bambu_cloud.download.assert_not_called()
        self.client._device.cover_image.set_image.assert_not_called()

    def test_active_cover_loads_from_current_gcode_metadata_path(self):
        """The active plate thumbnail can be loaded without finding the full 3mf."""
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"
        self.print_job.plate_idx = 1

        source = MagicMock()
        source.name = "tcp6000"

        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.cache_path = temp_dir

            def download_cover(
                _source, remote_file, local_path, progress_callback=None
            ):
                self.assertEqual(remote_file.path, "/data/Metadata/plate_1.png")
                Path(local_path).parent.mkdir(parents=True, exist_ok=True)
                Path(local_path).write_bytes(b"active-cover")
                return len(b"active-cover")

            self.print_job._download_remote_file_atomic = MagicMock(
                side_effect=download_cover
            )

            result = self.print_job._try_active_cover_from_printer([source])

        self.assertTrue(result)
        self.client._device.cover_image.set_image.assert_called_once_with(
            b"active-cover"
        )

    @staticmethod
    def _pick_png_with_object_1() -> bytes:
        """A pick image where identify_id 1 is drawn as the colour (r=1, g=0, b=0)."""
        pick = Image.new("RGBA", (2, 1), (0, 0, 0, 0))
        pick.putpixel((0, 0), (1, 0, 0, 255))
        pick_buf = io.BytesIO()
        pick.save(pick_buf, format="PNG")
        return pick_buf.getvalue()

    def _tcp6000_metadata_download(self, remote_files: dict):
        """Fake _download_remote_file_atomic that serves remote_files by path, failing others."""
        requested = []

        def download(_source, remote_file, local_path, progress_callback=None):
            requested.append(remote_file.path)
            if remote_file.path not in remote_files:
                raise FileNotFoundError(remote_file.path)
            Path(local_path).parent.mkdir(parents=True, exist_ok=True)
            Path(local_path).write_bytes(remote_files[remote_file.path])
            return len(remote_files[remote_file.path])

        return download, requested

    def test_active_metadata_loads_pick_image_over_tcp6000(self):
        """With no 3mf, the pick image and objects come from the active Metadata dir (#2175)."""
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"
        self.print_job.plate_idx = 1
        self.print_job.ams_mapping = []
        pick_bytes = self._pick_png_with_object_1()

        source = MagicMock()
        source.name = Tcp6000MediaSource.name

        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.cache_path = temp_dir
            download, requested = self._tcp6000_metadata_download(
                {
                    "/data/Metadata/slice_info.config": (
                        b'<config><plate><metadata key="index" value="1" />'
                        b'<object identify_id="1" name="Cube" skipped="false" />'
                        b'<object identify_id="2" name="Hidden" skipped="false" />'
                        b"</plate></config>"
                    ),
                    "/data/Metadata/pick_1.png": pick_bytes,
                }
            )
            self.print_job._download_remote_file_atomic = MagicMock(
                side_effect=download
            )

            result = self.print_job._try_active_metadata_from_printer([source])

        self.assertTrue(result)
        self.client._device.pick_image.set_image.assert_called_with(pick_bytes)
        self.assertEqual(self.print_job.get_printable_objects, {"1": "Cube"})
        self.assertIn("/data/Metadata/pick_1.png", requested)

    def test_active_metadata_sets_pick_image_without_slice_info(self):
        """The pick image is still shown when slice_info.config cannot be read."""
        self.print_job.gcode_file = "/data/Metadata/plate_2.gcode"
        self.print_job.plate_idx = 2
        pick_bytes = self._pick_png_with_object_1()

        source = MagicMock()
        source.name = Tcp6000MediaSource.name

        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.cache_path = temp_dir
            download, _ = self._tcp6000_metadata_download(
                {
                    "/data/Metadata/pick_2.png": pick_bytes,
                }
            )
            self.print_job._download_remote_file_atomic = MagicMock(
                side_effect=download
            )

            result = self.print_job._try_active_metadata_from_printer([source])

        self.assertTrue(result)
        self.client._device.pick_image.set_image.assert_called_with(pick_bytes)

    def test_active_metadata_skips_without_tcp6000_source(self):
        """Only the TCP 6000 source can reach the printer's Metadata RAM drive."""
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"
        self.print_job.plate_idx = 1
        source = MagicMock()
        source.name = Ftps990MediaSource.name
        self.print_job._download_remote_file_atomic = MagicMock()

        self.assertFalse(self.print_job._try_active_metadata_from_printer([source]))
        self.print_job._download_remote_file_atomic.assert_not_called()

    def test_worker_falls_back_to_active_metadata_when_no_3mf(self):
        """P2S: no 3mf and no FTPS Metadata dir, but TCP 6000 still provides the pick image."""
        self.client._device.supports_feature.return_value = True
        self.print_job.prune_print_history_files = MagicMock()
        sources = [MagicMock()]
        self.print_job._remote_media_sources = MagicMock(return_value=sources)
        self.print_job._try_active_cover_from_printer = MagicMock(return_value=True)
        self.print_job._attempt_remote_model_download = MagicMock(return_value=None)
        self.print_job._attempt_direct_metadata_download = MagicMock(return_value=False)
        self.print_job._try_active_metadata_from_printer = MagicMock(return_value=True)
        close_sources = MagicMock()
        self.print_job._close_remote_media_sources = close_sources

        self.assertTrue(self.print_job._async_download_task_data_from_printer_worker())
        self.print_job._try_active_metadata_from_printer.assert_called_once_with(
            sources
        )
        # The TCP 6000 sources must still be open when the metadata fallback runs.
        close_sources.assert_called_once_with(sources)

    def test_ftp_cover_uses_active_mqtt_plate(self):
        """The active MQTT plate wins when archive metadata points elsewhere."""
        self.client.ftp_enabled = True
        self.client._device.supports_feature.return_value = False
        self.print_job.plate_idx = 2
        self.print_job.ams_mapping = []
        self.print_job.prune_print_history_files = MagicMock()

        with tempfile.TemporaryDirectory() as temp_dir:
            model_path = os.path.join(temp_dir, "current.3mf")
            with ZipFile(model_path, "w") as archive:
                archive.writestr(
                    "Metadata/slice_info.config",
                    '<config><plate><metadata key="index" value="4" /></plate></config>',
                )
                archive.writestr("Metadata/plate_2.png", b"active-plate-cover")
                archive.writestr("Metadata/plate_4.png", b"stale-plate-cover")
                archive.writestr("Metadata/plate_4.gcode", b"gcode")
                archive.writestr(
                    "Metadata/plate_4.json", '{"bed_type": "textured_plate"}'
                )

            sources = [MagicMock()]
            self.print_job._remote_media_sources = MagicMock(return_value=sources)
            self.print_job._attempt_remote_model_download = MagicMock(
                return_value=model_path
            )
            self.print_job._close_remote_media_sources = MagicMock()

            result = self.print_job._async_download_task_data_from_printer_worker()

        self.assertTrue(result)
        self.client._device.cover_image.set_image.assert_called_once_with(
            b"active-plate-cover"
        )

    def test_active_cover_is_retried_when_x1c_media_is_not_ready(self):
        """X1C retries the active cover while its media endpoint starts up."""
        self.client._device.supports_feature.return_value = False
        sources = [MagicMock()]
        self.print_job._remote_media_sources = MagicMock(return_value=sources)
        self.print_job._attempt_remote_model_download = MagicMock(return_value=None)
        self.print_job._close_remote_media_sources = MagicMock()
        self.print_job._try_active_cover_from_printer = MagicMock(
            side_effect=[False, True]
        )

        with patch("pybambu.models.time.sleep") as sleep:
            self.print_job._async_download_task_data_from_printer_worker()

        self.print_job._try_active_cover_from_printer.assert_has_calls(
            [call(sources), call(sources)]
        )
        self.assertEqual(
            self.print_job._try_active_cover_from_printer.call_count,
            2,
        )
        self.assertEqual(sleep.call_count, 11)

    def test_missing_active_cover_is_retried_after_initial_window(self):
        """A failed initial download is retried on a later running update."""
        self.client._device.supports_feature.return_value = False
        self.print_job.gcode_state = "RUNNING"
        self.print_job._loaded_model_data = True
        self.print_job._remote_media_sources = MagicMock(return_value=[])
        self.print_job._attempt_remote_model_download = MagicMock(return_value=None)
        self.print_job._close_remote_media_sources = MagicMock()
        self.print_job._try_active_cover_from_printer = MagicMock(return_value=False)

        with (
            patch("pybambu.models.time.sleep"),
            patch("pybambu.models.time.monotonic", return_value=1000),
        ):
            self.print_job._async_download_task_data_from_printer_worker()

        self.assertFalse(self.print_job._loaded_model_data)
        self.assertEqual(self.print_job._next_model_retry_at, 1300)

        self.print_job._update_task_data = MagicMock()
        with patch("pybambu.models.time.monotonic", return_value=1299):
            self.print_job.print_update({"gcode_state": "RUNNING"})
        self.print_job._update_task_data.assert_not_called()

        with patch("pybambu.models.time.monotonic", return_value=1300):
            self.print_job.print_update({"gcode_state": "RUNNING"})
        self.print_job._update_task_data.assert_called_once_with()

    def test_slice_info_weight_is_a_float(self):
        """The 3MF stores the weight as text; print_weight is a float everywhere else."""
        self.client.ftp_enabled = True
        self.client._device.supports_feature.return_value = False
        self.client._device.external_spool[0].active = True
        self.print_job.plate_idx = 1
        self.print_job.ams_mapping = []
        self.print_job.prune_print_history_files = MagicMock()

        with tempfile.TemporaryDirectory() as temp_dir:
            model_path = os.path.join(temp_dir, "current.3mf")
            with ZipFile(model_path, "w") as archive:
                archive.writestr(
                    "Metadata/slice_info.config",
                    '<config><plate><metadata key="index" value="1" />'
                    '<metadata key="weight" value="49.59" /></plate></config>',
                )
                archive.writestr("Metadata/plate_1.png", b"cover")
                archive.writestr("Metadata/plate_1.gcode", b"gcode")
                archive.writestr(
                    "Metadata/plate_1.json", '{"bed_type": "textured_plate"}'
                )

            self.print_job._remote_media_sources = MagicMock(return_value=[MagicMock()])
            self.print_job._attempt_remote_model_download = MagicMock(
                return_value=model_path
            )
            self.print_job._close_remote_media_sources = MagicMock()

            self.assertTrue(
                self.print_job._async_download_task_data_from_printer_worker()
            )

        self.assertEqual(self.print_job.print_weight, 49.59)
        self.assertEqual(self.print_job.get_print_weights, {"External Spool": 49.59})

    def test_pick_image_sets_printable_objects_without_error(self):
        """Objects found in the pick image are kept and nothing is logged as an error (#2218)."""
        self.client.ftp_enabled = True
        self.client._device.supports_feature.return_value = False
        self.client._device.external_spool[0].active = True
        self.print_job.plate_idx = 1
        self.print_job.ams_mapping = []
        self.print_job.prune_print_history_files = MagicMock()

        # identify_id 1 is drawn as the colour (r=1, g=0, b=0); identify_id 2 is hidden.
        pick = Image.new("RGBA", (2, 1), (0, 0, 0, 0))
        pick.putpixel((0, 0), (1, 0, 0, 255))
        pick_buf = io.BytesIO()
        pick.save(pick_buf, format="PNG")

        with tempfile.TemporaryDirectory() as temp_dir:
            model_path = os.path.join(temp_dir, "current.3mf")
            with ZipFile(model_path, "w") as archive:
                archive.writestr(
                    "Metadata/slice_info.config",
                    '<config><plate><metadata key="index" value="1" />'
                    '<object identify_id="1" name="Cube" skipped="false" />'
                    '<object identify_id="2" name="Hidden" skipped="false" />'
                    "</plate></config>",
                )
                archive.writestr("Metadata/plate_1.png", b"cover")
                archive.writestr("Metadata/pick_1.png", pick_buf.getvalue())
                archive.writestr("Metadata/plate_1.gcode", b"gcode")
                archive.writestr(
                    "Metadata/plate_1.json", '{"bed_type": "textured_plate"}'
                )

            self.print_job._remote_media_sources = MagicMock(return_value=[MagicMock()])
            self.print_job._attempt_remote_model_download = MagicMock(
                return_value=model_path
            )
            self.print_job._close_remote_media_sources = MagicMock()

            with patch("pybambu.models.LOGGER") as logger:
                self.assertTrue(
                    self.print_job._async_download_task_data_from_printer_worker()
                )

        logged_errors = [str(c.args[0]) for c in logger.error.call_args_list]
        self.assertFalse([m for m in logged_errors if "pick image" in m], logged_errors)
        self.assertEqual(self.print_job.get_printable_objects, {"1": "Cube"})

    def _parse_multi_plate_3mf(self, plate_idx, extra_covers=()):
        """Run the FTP worker over a two plate 3MF, as written by "Export all sliced file".

        Bambu Studio writes one <plate> per sliced plate, so the indices need not be contiguous.
        Returns the contents of the gcode file the worker extracted.
        """
        self.client.ftp_enabled = True
        self.client._device.supports_feature.return_value = False
        self.client._device.external_spool[0].active = False
        self.print_job.plate_idx = plate_idx
        self.print_job.ams_mapping = [2]
        self.print_job.prune_print_history_files = MagicMock()

        with tempfile.TemporaryDirectory() as temp_dir:
            model_path = os.path.join(temp_dir, "current.3mf")
            with ZipFile(model_path, "w") as archive:
                archive.writestr(
                    "Metadata/slice_info.config",
                    "<config>"
                    '<plate><metadata key="index" value="1" /><metadata key="weight" value="12.5" />'
                    '<filament id="1" type="PLA" used_m="4.2" used_g="12.5" /></plate>'
                    '<plate><metadata key="index" value="3" /><metadata key="weight" value="87.25" />'
                    '<filament id="1" type="PLA" used_m="29.1" used_g="87.25" /></plate>'
                    "</config>",
                )
                for plate, bed_type in (("1", "cool_plate"), ("3", "textured_plate")):
                    archive.writestr(
                        f"Metadata/plate_{plate}.png", f"plate-{plate}-cover".encode()
                    )
                    archive.writestr(
                        f"Metadata/plate_{plate}.gcode", f"plate-{plate}-gcode".encode()
                    )
                    archive.writestr(
                        f"Metadata/plate_{plate}.json",
                        json.dumps({"bed_type": bed_type}),
                    )
                for plate in extra_covers:
                    archive.writestr(
                        f"Metadata/plate_{plate}.png", f"plate-{plate}-cover".encode()
                    )

            self.print_job._remote_media_sources = MagicMock(return_value=[MagicMock()])
            self.print_job._attempt_remote_model_download = MagicMock(
                return_value=model_path
            )
            self.print_job._close_remote_media_sources = MagicMock()

            self.assertTrue(
                self.print_job._async_download_task_data_from_printer_worker()
            )

            with open(
                os.path.join(temp_dir, self.print_job.gcode_file_downloaded), "rb"
            ) as gcode:
                return gcode.read()

    def test_multi_plate_3mf_uses_active_plate_metadata(self):
        """Weight, filaments, gcode and bed come from the plate MQTT says is printing, not plate 1."""
        gcode = self._parse_multi_plate_3mf(plate_idx=3)

        self.client._device.cover_image.set_image.assert_called_once_with(
            b"plate-3-cover"
        )
        self.assertEqual(self.print_job.print_weight, 87.25)
        self.assertEqual(self.print_job.print_length, 29.1)
        self.assertEqual(self.print_job.get_print_weights, {"AMS 1 Tray 3": 87.25})
        self.assertEqual(self.print_job.get_print_lengths, {"AMS 1 Tray 3": 29.1})
        self.assertEqual(self.print_job.print_bed_type, "textured_plate")
        self.assertEqual(gcode, b"plate-3-gcode")

    def test_metadata_accumulates_filaments_in_same_slot(self):
        self.client._device.external_spool[0].active = False
        self.client._device.external_spool[1].active = False
        self.print_job.ams_mapping = [17, 3, 17]
        self.print_job._ams_print_weights[2] = 99
        self.print_job._ams_print_lengths[2] = 99
        slice_info = (
            b'<config><plate><metadata key="index" value="1" />'
            b'<filament id="1" used_m="1.5" used_g="3" />'
            b'<filament id="2" used_m="3.25" used_g="7" />'
            b'<filament id="3" used_m="0.5" used_g="1" />'
            b"</plate></config>"
        )

        self.assertTrue(self.print_job._parse_and_apply_model_metadata(slice_info))
        self.assertEqual(self.print_job._ams_print_weights, {17: 4.0, 3: 7.0})
        self.assertEqual(self.print_job._ams_print_lengths, {17: 2.0, 3: 3.25})
        self.assertEqual(
            list(self.print_job.get_print_lengths), ["AMS 1 Tray 4", "AMS HT 2"]
        )

    def test_multi_plate_3mf_without_active_plate_uses_first_plate(self):
        """With no plate_idx from MQTT the first plate is used, as before."""
        gcode = self._parse_multi_plate_3mf(plate_idx=0)

        self.client._device.cover_image.set_image.assert_called_once_with(
            b"plate-1-cover"
        )
        self.assertEqual(self.print_job.print_weight, 12.5)
        self.assertEqual(self.print_job.print_bed_type, "cool_plate")
        self.assertEqual(gcode, b"plate-1-gcode")

    def test_multi_plate_3mf_with_string_active_plate_uses_that_plate(self):
        """A plate_idx sent as a string selects the same plate as the int."""
        gcode = self._parse_multi_plate_3mf(plate_idx="3")

        self.assertEqual(self.print_job.print_weight, 87.25)
        self.assertEqual(self.print_job.print_bed_type, "textured_plate")
        self.assertEqual(gcode, b"plate-3-gcode")

    def test_multi_plate_3mf_with_unlisted_active_plate_uses_first_plate(self):
        """A plate_idx with no <plate> in slice_info selects the first plate's data.

        Only the plate selection is pinned here. The cover lookup from #2112 still reads
        plate_<plate_idx>.png, so the archive carries one; a real export has no cover for an
        unlisted plate, and there the worker stops at that read on main as well.
        """
        gcode = self._parse_multi_plate_3mf(plate_idx=2, extra_covers=("2",))

        self.client._device.cover_image.set_image.assert_called_once_with(
            b"plate-2-cover"
        )
        self.assertEqual(self.print_job.print_weight, 12.5)
        self.assertEqual(self.print_job.print_bed_type, "cool_plate")
        self.assertEqual(gcode, b"plate-1-gcode")

    def test_direct_metadata_download_fallback(self):
        """When no 3MF is found, fallback directly downloads slice_info and plate image from Metadata directory."""
        self.client.ftp_enabled = True
        self.client._device.supports_feature.return_value = True
        self.client._device.external_spool[0].active = True
        self.print_job.plate_idx = 2
        self.print_job.ams_mapping = []
        self.print_job.prune_print_history_files = MagicMock()

        ftp_mock = MagicMock()
        self.client.ftp_connection.return_value = ftp_mock

        def mock_cwd(path):
            if path == "/data/Metadata":
                return
            raise Exception(f"Directory {path} not found")

        ftp_mock.cwd.side_effect = mock_cwd
        ftp_mock.nlst.return_value = [
            "slice_info.config",
            "plate_2.png",
            "plate_2.gcode",
            "plate_2.json",
        ]

        def mock_retrbinary(cmd, callback):
            if "slice_info.config" in cmd:
                callback(
                    b'<config><plate><metadata key="index" value="2" />'
                    b'<metadata key="weight" value="32.85" /></plate></config>'
                )
            elif "plate_2.png" in cmd:
                callback(b"direct-plate-cover-bytes")
            elif "plate_2.json" in cmd:
                callback(b'{"bed_type": "textured_plate"}')

        ftp_mock.retrbinary.side_effect = mock_retrbinary

        self.print_job._remote_media_sources = MagicMock(return_value=[MagicMock()])
        self.print_job._attempt_remote_model_download = MagicMock(return_value=None)
        self.print_job._close_remote_media_sources = MagicMock()

        self.assertTrue(self.print_job._async_download_task_data_from_printer_worker())
        self.assertEqual(self.print_job.print_weight, 32.85)
        self.assertEqual(self.print_job.print_bed_type, "textured_plate")
        self.client._device.cover_image.set_image.assert_called_with(
            b"direct-plate-cover-bytes"
        )

    def test_direct_metadata_download_uses_pick_1_fallback(self):
        """Single-plate exports name the pick image pick_1.png even when the plate index differs."""
        self.client.ftp_enabled = True
        self.print_job.plate_idx = 2
        self.print_job.ams_mapping = []
        pick_bytes = self._pick_png_with_object_1()

        ftp_mock = MagicMock()
        self.client.ftp_connection.return_value = ftp_mock
        ftp_mock.nlst.return_value = ["slice_info.config", "plate_1.png", "pick_1.png"]

        def mock_retrbinary(cmd, callback):
            if "slice_info.config" in cmd:
                callback(
                    b'<config><plate><metadata key="index" value="2" />'
                    b'<object identify_id="1" name="Cube" skipped="false" />'
                    b"</plate></config>"
                )
            elif "pick_1.png" in cmd:
                callback(pick_bytes)
            elif "plate_1.png" in cmd:
                callback(b"cover")

        ftp_mock.retrbinary.side_effect = mock_retrbinary

        self.assertTrue(self.print_job._attempt_direct_metadata_download())
        self.client._device.pick_image.set_image.assert_called_with(pick_bytes)
        self.assertEqual(self.print_job.get_printable_objects, {"1": "Cube"})

    def test_select_model_files_prefers_ftps_and_retains_fallback(self):
        ftps_file = RemoteMediaFile(
            name="all_models.gcode.3mf",
            path="/all_models.gcode.3mf",
            size=1000,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
        )
        tcp_file = RemoteMediaFile(
            name="all_models.gcode.3mf",
            path="/userdata/model/history/all_models.gcode.3mf",
            size=1000,
            media_type="model",
            source=Tcp6000MediaSource.name,
            storage="emmc",
        )
        selected = self.print_job._select_model_files(
            [tcp_file, ftps_file], ["all_models.gcode.3mf"]
        )
        self.assertEqual(len(selected), 2)
        self.assertEqual(selected[0].source, Ftps990MediaSource.name)
        self.assertEqual(selected[1].source, Tcp6000MediaSource.name)

    def test_prune_cleans_stale_part_files_even_when_pruning_disabled(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            stale_part = Path(temp_dir) / "stale.3mf.part"
            recent_part = Path(temp_dir) / "recent.3mf.part"
            stale_part.write_bytes(b"partial")
            recent_part.write_bytes(b"partial")
            old_time = time.time() - (25 * 60 * 60)
            os.utime(stale_part, (old_time, old_time))

            self.print_job._prune_old_files(temp_dir, [".3mf"], keep=-1)

            self.assertFalse(stale_part.exists())
            self.assertTrue(recent_part.exists())

    def test_prune_deletes_model_sidecars(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            old_model = Path(temp_dir) / "old.3mf"
            new_model = Path(temp_dir) / "new.3mf"
            old_model.write_bytes(b"old")
            new_model.write_bytes(b"new")
            sidecars = [
                Path(temp_dir) / "old.jpg",
                Path(temp_dir) / "old.jpeg",
                Path(temp_dir) / "old.png",
                Path(temp_dir) / "old.slice_info.config",
                Path(temp_dir) / "old.gcode",
            ]
            for sidecar in sidecars:
                sidecar.write_bytes(b"sidecar")

            old_time = time.time() - 60
            new_time = time.time()
            os.utime(old_model, (old_time, old_time))
            os.utime(new_model, (new_time, new_time))

            self.print_job._prune_old_files(
                temp_dir,
                [".3mf"],
                keep=1,
                extra_extensions=[
                    ".jpg",
                    ".jpeg",
                    ".png",
                    ".slice_info.config",
                    ".gcode",
                ],
            )

            self.assertFalse(old_model.exists())
            for sidecar in sidecars:
                self.assertFalse(sidecar.exists())
            self.assertTrue(new_model.exists())

    def _make_cached_model(
        self, directory, name, model_bytes, gcode_bytes, age_seconds
    ):
        model = Path(directory) / f"{name}.3mf"
        gcode = Path(directory) / f"{name}.gcode"
        model.write_bytes(b"m" * model_bytes)
        gcode.write_bytes(b"g" * gcode_bytes)
        mtime = time.time() - age_seconds
        os.utime(model, (mtime, mtime))
        return model, gcode

    def test_prune_enforces_size_limit_including_sidecars(self):
        """Old models are pruned once the total size, counting sidecars, passes max_bytes."""
        with tempfile.TemporaryDirectory() as temp_dir:
            newest = self._make_cached_model(temp_dir, "newest", 300, 300, 10)
            middle = self._make_cached_model(temp_dir, "middle", 300, 300, 20)
            oldest = self._make_cached_model(temp_dir, "oldest", 300, 300, 30)

            self.print_job._prune_old_files(
                temp_dir,
                [".3mf"],
                keep=100,
                extra_extensions=[".gcode"],
                max_bytes=1500,
            )

            for path in newest + middle:
                self.assertTrue(path.exists(), path)
            for path in oldest:
                self.assertFalse(path.exists(), path)

    def test_prune_size_limit_always_keeps_newest_model(self):
        """A single model larger than the limit is kept so the active print keeps its model."""
        with tempfile.TemporaryDirectory() as temp_dir:
            newest = self._make_cached_model(temp_dir, "newest", 2000, 2000, 10)
            older = self._make_cached_model(temp_dir, "older", 10, 10, 20)

            self.print_job._prune_old_files(
                temp_dir,
                [".3mf"],
                keep=100,
                extra_extensions=[".gcode"],
                max_bytes=1000,
            )

            for path in newest:
                self.assertTrue(path.exists(), path)
            for path in older:
                self.assertFalse(path.exists(), path)

    def test_prune_size_limit_applies_when_count_is_unlimited(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            newest = self._make_cached_model(temp_dir, "newest", 600, 0, 10)
            oldest = self._make_cached_model(temp_dir, "oldest", 600, 0, 20)

            self.print_job._prune_old_files(
                temp_dir, [".3mf"], keep=-1, extra_extensions=[".gcode"], max_bytes=1000
            )

            self.assertTrue(newest[0].exists())
            self.assertFalse(oldest[0].exists())

    def test_prune_without_size_limit_is_count_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models = [
                self._make_cached_model(temp_dir, f"m{i}", 5000, 5000, 10 * (i + 1))
                for i in range(3)
            ]

            self.print_job._prune_old_files(
                temp_dir, [".3mf"], keep=2, extra_extensions=[".gcode"]
            )

            self.assertTrue(models[0][0].exists())
            self.assertTrue(models[1][0].exists())
            self.assertFalse(models[2][0].exists())
            self.assertFalse(models[2][1].exists())

    def test_prune_print_history_files_uses_client_size_limit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.cache_path = temp_dir
            self.client._test_mode = False
            self.client._print_cache_count = 100
            self.client._print_cache_max_mb = 1
            cache_dir = Path(temp_dir) / "prints" / "cache"
            cache_dir.mkdir(parents=True)
            newest = self._make_cached_model(cache_dir, "newest", 700 * 1024, 0, 10)
            oldest = self._make_cached_model(cache_dir, "oldest", 700 * 1024, 0, 20)

            self.print_job.prune_print_history_files()

            self.assertTrue(newest[0].exists())
            self.assertFalse(oldest[0].exists())

    def test_prune_print_history_keeps_only_newest_gcode_regardless_of_model_count(
        self,
    ):
        for keep, expected_gcode_count in ((0, 0), (1, 1), (3, 1)):
            with self.subTest(keep=keep), tempfile.TemporaryDirectory() as temp_dir:
                self.client.cache_path = temp_dir
                cache_dir = Path(temp_dir) / "prints" / "cache"
                cache_dir.mkdir(parents=True)
                models = [
                    self._make_cached_model(cache_dir, name, 100, 100, age)
                    for name, age in (("old", 30), ("middle", 20), ("new", 10))
                ]

                self.print_job._prune_print_history(keep=keep)

                self.assertEqual(
                    sum(model.exists() for model, _ in models), min(keep, len(models))
                )
                self.assertEqual(
                    sum(gcode.exists() for _, gcode in models), expected_gcode_count
                )

    def test_clear_print_history_deletes_every_model_and_sidecar(self):
        """Clearing removes all cached prints, even when pruning is disabled (#1585)."""
        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.cache_path = temp_dir
            self.client._print_cache_count = -1
            cache_dir = Path(temp_dir) / "prints" / "cache"
            cache_dir.mkdir(parents=True)
            files = []
            for name in ("123-plate.3mf", "456-other.gcode.3mf"):
                stem = name.removesuffix(".3mf")
                for suffix in (".3mf", ".png", ".jpg", ".slice_info.config", ".gcode"):
                    path = cache_dir / f"{stem}{suffix}"
                    path.write_bytes(b"data")
                    files.append(path)

            self.print_job.clear_print_history_files()

            for path in files:
                self.assertFalse(path.exists(), path)

    def test_clear_timelapse_deletes_every_video_and_thumbnail(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.cache_path = temp_dir
            self.client._timelapse_cache_count = -1
            timelapse_dir = Path(temp_dir) / "timelapse"
            timelapse_dir.mkdir(parents=True)
            video = timelapse_dir / "video_2026.mp4"
            thumbnail = timelapse_dir / "video_2026.jpg"
            video.write_bytes(b"video")
            thumbnail.write_bytes(b"thumb")

            self.print_job.clear_timelapse_files()

            self.assertFalse(video.exists())
            self.assertFalse(thumbnail.exists())

    def test_clear_print_history_leaves_timelapses_alone(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.cache_path = temp_dir
            (Path(temp_dir) / "prints").mkdir()
            timelapse_dir = Path(temp_dir) / "timelapse"
            timelapse_dir.mkdir()
            video = timelapse_dir / "video.mp4"
            video.write_bytes(b"video")

            self.print_job.clear_print_history_files()

            self.assertTrue(video.exists())

    def test_clear_with_missing_cache_directory_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            self.client.cache_path = os.path.join(temp_dir, "missing")

            self.print_job.clear_print_history_files()
            self.print_job.clear_timelapse_files()

    def test_model_selection_keeps_other_storage_copies_as_fallback(self):
        """A copy on another volume stays available when the preferred one cannot be read."""
        emmc = RemoteMediaFile(
            name="dragon.gcode.3mf",
            path="/userdata/model/history/dragon.gcode.3mf",
            size=954727,
            media_type="model",
            source=Tcp6000MediaSource.name,
            storage="emmc",
            modified=datetime(2026, 9, 21, 22, 42, tzinfo=UTC),
        )
        sdcard = RemoteMediaFile(
            name="dragon.gcode.3mf",
            path="/dragon.gcode.3mf",
            size=954727,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=datetime(2026, 9, 21, 22, 40, tzinfo=UTC),
        )

        selected = self.print_job._select_model_files(
            [emmc, sdcard], ["dragon.gcode.3mf"]
        )

        self.assertEqual([emmc, sdcard], selected)

    def test_model_selection_returns_every_match_exactly_once(self):
        """The aliases/remaining split is a partition: nothing lost, nothing repeated."""
        files = [
            RemoteMediaFile(
                name="widget.gcode.3mf",
                path="/cache/widget.gcode.3mf",
                size=1000,
                media_type="model",
                source=Tcp6000MediaSource.name,
                storage="emmc",
                modified=datetime(2026, 9, 22, 10, 0, tzinfo=UTC),
            ),
            RemoteMediaFile(
                name="widget.gcode.3mf",
                path="/widget.gcode.3mf",
                size=1000,
                media_type="model",
                source=Ftps990MediaSource.name,
                storage="external",
                modified=datetime(2026, 9, 22, 9, 0, tzinfo=UTC),
            ),
            RemoteMediaFile(
                name="widget.gcode.3mf",
                path="/cache/widget.gcode.3mf",
                size=1000,
                media_type="model",
                source=Ftps990MediaSource.name,
                storage="external",
                modified=datetime(2026, 9, 22, 8, 0, tzinfo=UTC),
            ),
        ]

        selected = self.print_job._select_model_files(files, ["widget.gcode.3mf"])

        self.assertEqual(len(files), len(selected))
        for file in files:
            self.assertEqual(1, selected.count(file))

    def test_model_download_falls_through_when_the_preferred_copy_fails(self):
        """A failed download on the first candidate is retried on the next."""
        emmc = RemoteMediaFile(
            name="dragon.gcode.3mf",
            path="/userdata/model/history/dragon.gcode.3mf",
            size=954727,
            media_type="model",
            source=Tcp6000MediaSource.name,
            storage="emmc",
            modified=datetime(2026, 9, 21, 22, 42, tzinfo=UTC),
        )
        sdcard = RemoteMediaFile(
            name="dragon.gcode.3mf",
            path="/dragon.gcode.3mf",
            size=954727,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=datetime(2026, 9, 21, 22, 40, tzinfo=UTC),
        )

        tcp_source = MagicMock()
        tcp_source.name = Tcp6000MediaSource.name
        ftp_source = MagicMock()
        ftp_source.name = Ftps990MediaSource.name

        self.print_job._subtask_name = "dragon"
        self.print_job.gcode_file = ""
        self.print_job._collect_remote_files = MagicMock(return_value=[emmc, sdcard])
        self.print_job._remote_file_is_stable = MagicMock(return_value=True)

        def download(source, remote_file, progress_callback=None):
            # Mirrors the real wrapper, which logs and returns None on failure.
            return None if remote_file is emmc else "/cache/prints/dragon.gcode.3mf"

        self.print_job._download_model_file_from_remote = MagicMock(
            side_effect=download
        )

        result = self.print_job._attempt_remote_model_download([tcp_source, ftp_source])

        self.assertEqual("/cache/prints/dragon.gcode.3mf", result)
        self.assertEqual(2, self.print_job._download_model_file_from_remote.call_count)

    def test_remote_model_progress_is_throttled_and_logs_completion(self):
        """Progress updates are throttled without suppressing the final 100%."""
        remote_file = RemoteMediaFile(
            name="dragon.gcode.3mf",
            path="/dragon.gcode.3mf",
            size=1000,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=datetime(2026, 9, 21, 22, 40, tzinfo=timezone.utc),  # noqa: UP017
        )
        source = MagicMock()
        progress_updates = []

        def download(*args, progress_callback=None, **kwargs):
            for percentage in (0, 20, 50, 60, 100):
                progress_callback(percentage)
            return remote_file.size

        with tempfile.TemporaryDirectory() as cache_dir:
            self.client.cache_path = cache_dir
            self.print_job._download_remote_file_atomic = MagicMock(
                side_effect=download
            )
            with (
                patch(
                    "pybambu.models.time.monotonic",
                    side_effect=[0.0, 1.0, 9.0, 10.0, 10.1],
                ),
                patch("pybambu.models.LOGGER.debug") as debug,
            ):
                result = self.print_job._download_model_file_from_remote(
                    source, remote_file, progress_callback=progress_updates.append
                )

        self.assertIsNotNone(result)
        self.assertEqual([0, 20, 50, 60, 100], progress_updates)
        progress_messages = [
            call.args[0]
            for call in debug.call_args_list
            if call.args and call.args[0].startswith("Remote model download progress:")
        ]
        self.assertEqual(
            [
                "Remote model download progress: 0%",
                "Remote model download progress: 60%",
                "Remote model download progress: 100%",
            ],
            progress_messages,
        )

    def test_failed_remote_download_does_not_leave_download_percentage_at_zero(self):
        """A failed download must not leave the sensor stuck below 100 (issue #2233)."""
        remote_file = RemoteMediaFile(
            name="dragon.gcode.3mf",
            path="/dragon.gcode.3mf",
            size=954727,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=datetime(2026, 9, 21, 22, 40, tzinfo=UTC),
        )
        source = MagicMock()
        source.name = Ftps990MediaSource.name

        with tempfile.TemporaryDirectory() as cache_dir:
            self.client.cache_path = cache_dir
            self.print_job._download_remote_file_atomic = MagicMock(
                side_effect=OSError("connection reset")
            )

            result = self.print_job._download_model_file_from_remote(
                source, remote_file
            )

        self.assertIsNone(result)
        self.assertEqual(100, self.print_job.model_download_percentage)

    def test_failed_ftp_download_does_not_leave_download_percentage_at_zero(self):
        """A failed FTP transfer must not leave the sensor stuck below 100 (issue #2233)."""
        ftp = MagicMock()
        ftp.size.return_value = 954727
        ftp.retrbinary.side_effect = EOFError("connection closed")

        with tempfile.TemporaryDirectory() as cache_dir:
            self.client.cache_path = cache_dir
            result = self.print_job._attempt_ftp_download_of_file(
                ftp, "/dragon.gcode.3mf"
            )

        self.assertIsNone(result)
        self.assertEqual(100, self.print_job.model_download_percentage)

    def test_newest_file_fallback_still_returns_only_aliases(self):
        """With no subtask name, the newest-file fallback must not fan out to unrelated models."""
        newest = RemoteMediaFile(
            name="newest.3mf",
            path="/cache/newest.3mf",
            size=100,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=datetime(2026, 9, 22, 12, 0, tzinfo=UTC),
        )
        unrelated = RemoteMediaFile(
            name="unrelated.3mf",
            path="/unrelated.3mf",
            size=200,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=datetime(2026, 9, 22, 11, 0, tzinfo=UTC),
        )

        self.print_job._subtask_name = ""

        selected = self.print_job._select_model_files([newest, unrelated], [])

        self.assertEqual([newest], selected)

        # With the active print's own thumbnail already loaded, the guess is skipped.
        selected = self.print_job._select_model_files(
            [newest, unrelated], [], allow_newest_fallback=False
        )
        self.assertEqual([], selected)

    def test_named_match_ignores_newest_fallback_flag(self):
        """Disabling the guess never blocks a file matched by the task name."""
        named = RemoteMediaFile(
            name="Updated_Ghibli.gcode.3mf",
            path="/Updated_Ghibli.gcode.3mf",
            size=100,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=datetime(2026, 9, 22, 11, 0),
        )
        self.print_job._subtask_name = "Updated_Ghibli"

        selected = self.print_job._select_model_files(
            [named],
            self.print_job._model_filenames_to_try(),
            allow_newest_fallback=False,
        )

        self.assertEqual([named], selected)

    def test_worker_keeps_active_cover_instead_of_guessing_newest_3mf(self):
        """Once the active plate thumbnail loads, the newest-3mf guess is not used."""
        self.client._device.supports_feature.return_value = True
        self.print_job.prune_print_history_files = MagicMock()
        sources = [MagicMock()]
        self.print_job._remote_media_sources = MagicMock(return_value=sources)
        self.print_job._close_remote_media_sources = MagicMock()
        self.print_job._try_active_cover_from_printer = MagicMock(return_value=True)
        self.print_job._attempt_remote_model_download = MagicMock(return_value=None)
        self.print_job._attempt_direct_metadata_download = MagicMock(return_value=False)
        self.print_job._try_active_metadata_from_printer = MagicMock(return_value=False)

        self.print_job._async_download_task_data_from_printer_worker()

        self.print_job._attempt_remote_model_download.assert_called_once_with(
            sources, allow_newest_fallback=False
        )

    def test_worker_guesses_newest_3mf_without_active_cover(self):
        """Without the active thumbnail the existing newest-3mf fallback still applies."""
        self.client._device.supports_feature.return_value = True
        self.print_job.prune_print_history_files = MagicMock()
        sources = [MagicMock()]
        self.print_job._remote_media_sources = MagicMock(return_value=sources)
        self.print_job._close_remote_media_sources = MagicMock()
        self.print_job._try_active_cover_from_printer = MagicMock(return_value=False)
        self.print_job._attempt_remote_model_download = MagicMock(return_value=None)
        self.print_job._attempt_direct_metadata_download = MagicMock(return_value=False)
        self.print_job._try_active_metadata_from_printer = MagicMock(return_value=False)

        self.print_job._async_download_task_data_from_printer_worker()

        self.print_job._attempt_remote_model_download.assert_called_once_with(
            sources, allow_newest_fallback=True
        )

    # A stale Bambu Cloud task must never be presented as the running print's own
    # figures. Observed on an H2C: a touchscreen print whose 3mf lookup failed
    # reported the weight of a cloud send twelve minutes earlier.

    @staticmethod
    def _stale_cloud_task():
        """A finished cloud task for an earlier, unrelated print."""
        return {
            "id": 1275849996,
            "weight": 4.44,
            "length": 145,
            "bedType": "textured_plate",
            "cover": "",
            "status": 4,
            "startTime": "2026-09-23T14:32:00Z",
            "endTime": "2026-09-23T14:33:07Z",
            "amsDetailMapping": [{"ams": 2, "weight": 4.44}],
        }

    def test_clearing_model_data_clears_the_previous_jobs_weight(self):
        """The weight fields must not survive into the next print."""
        self.print_job.print_weight = 4.44
        self.print_job.print_length = 1.45
        self.print_job._ams_print_weights[2] = 4.44
        self.print_job._ams_print_lengths[2] = 1.45
        self.print_job.gcode_file_downloaded = "959381-Hase 2f Osterhase.gcode.gcode"

        self.print_job._clear_model_data()

        self.assertEqual(0, self.print_job.print_weight)
        self.assertEqual(0, self.print_job.print_length)
        self.assertEqual({}, self.print_job._ams_print_weights)
        self.assertEqual({}, self.print_job._ams_print_lengths)
        self.assertEqual("", self.print_job.gcode_file_downloaded)

    def test_cloud_task_weight_is_not_applied_to_a_local_print_with_ftp(self):
        """The printer's own 3mf is authoritative for a local print, as it already is for the cover."""
        self.client.ftp_enabled = True
        self.client.bambu_cloud.auth_token = "token"
        self.client.bambu_cloud.get_latest_task_for_printer.return_value = (
            self._stale_cloud_task()
        )
        self.print_job._print_type = "local"
        self.print_job.print_weight = 0

        self.print_job._download_task_data_from_cloud()

        self.assertEqual(0, self.print_job.print_weight)

    def test_cloud_task_ams_weights_are_not_applied_to_a_local_print_with_ftp(self):
        """A stale task's amsDetailMapping would charge the wrong tray."""
        self.client.ftp_enabled = True
        self.client.bambu_cloud.auth_token = "token"
        self.client.bambu_cloud.get_latest_task_for_printer.return_value = (
            self._stale_cloud_task()
        )
        self.print_job._print_type = "local"

        self.print_job._download_task_data_from_cloud()

        self.assertEqual({}, self.print_job._ams_print_weights)

    def test_cloud_task_weight_is_still_applied_to_a_cloud_print(self):
        """A sent job has no other weight source, so the cloud task must still be used."""
        self.client.ftp_enabled = True
        self.client.bambu_cloud.auth_token = "token"
        self.client.bambu_cloud.get_latest_task_for_printer.return_value = (
            self._stale_cloud_task()
        )
        self.print_job._print_type = "cloud"

        self.print_job._download_task_data_from_cloud()

        self.assertEqual(4.44, self.print_job.print_weight)
        self.assertEqual(4.44, self.print_job._ams_print_weights[2])

    def test_cloud_task_replaces_sparse_ams_usage(self):
        self.client._device.external_spool[0].active = False
        self.client._device.external_spool[1].active = False
        self.print_job._print_type = "cloud"
        self.print_job._ams_print_weights[3] = 10.0
        self.print_job._ams_print_lengths[3] = 5.0
        task = self._stale_cloud_task()
        task["amsDetailMapping"] = [{"ams": 128, "weight": 4.44}]

        self.print_job._apply_cloud_task(task)

        self.assertEqual({128: 4.44}, self.print_job._ams_print_weights)
        self.assertEqual({128: 1.45}, self.print_job._ams_print_lengths)
        self.assertEqual({"AMS HT 1": 4.44}, self.print_job.get_print_weights)
        self.assertEqual({"AMS HT 1": 1.45}, self.print_job.get_print_lengths)

    def test_cloud_task_weight_is_still_applied_to_a_local_print_without_ftp(self):
        """Without FTP there is no 3mf to read, so the cloud task remains the only source."""
        self.client.ftp_enabled = False
        self.client.bambu_cloud.auth_token = "token"
        self.client.bambu_cloud.get_latest_task_for_printer.return_value = (
            self._stale_cloud_task()
        )
        self.print_job._print_type = "local"

        self.print_job._download_task_data_from_cloud()

        self.assertEqual(4.44, self.print_job.print_weight)

    def test_cloud_task_times_are_not_applied_to_a_local_print_with_ftp(self):
        """A stale task's start time would be counted as usage hours at print end (#2242)."""
        self.client.ftp_enabled = True
        self.client.bambu_cloud.auth_token = "token"
        self.client.bambu_cloud.get_latest_task_for_printer.return_value = (
            self._stale_cloud_task()
        )
        self.print_job._print_type = "local"
        generated_start = datetime(2026, 11, 11, 9, 0, tzinfo=UTC)
        self.print_job.start_time = generated_start
        self.print_job.end_time = None

        self.print_job._download_task_data_from_cloud()

        self.assertEqual(generated_start, self.print_job.start_time)
        self.assertIsNone(self.print_job.end_time)

    def test_cloud_task_times_are_still_applied_to_a_cloud_print(self):
        self.client.ftp_enabled = True
        self.client.bambu_cloud.auth_token = "token"
        self.client.bambu_cloud.get_latest_task_for_printer.return_value = (
            self._stale_cloud_task()
        )
        self.print_job._print_type = "cloud"
        end_from_remaining_time = datetime.fromisoformat("2026-09-23T16:00:00+00:00")
        self.print_job.end_time = end_from_remaining_time

        self.print_job._download_task_data_from_cloud()

        self.assertEqual(
            datetime(2026, 9, 23, 14, 32, tzinfo=UTC), self.print_job.start_time
        )
        # A running task's endTime is only a placeholder (#2388).
        self.assertEqual(end_from_remaining_time, self.print_job.end_time)

    def test_usage_hours_count_whole_days_of_a_long_print(self):
        """timedelta.seconds drops the days, so a 26 hour print used to add 2 hours."""
        from datetime import timedelta

        from pybambu.utils import get_end_time

        self.client._device.info.usage_hours = 0.0
        self.print_job.gcode_state = "RUNNING"
        self.print_job.start_time = get_end_time(0) - timedelta(hours=26)

        self.print_job.print_update({"gcode_state": "FINISH"})

        self.assertAlmostEqual(26.0, self.client._device.info.usage_hours, delta=0.05)


class TestInfo(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.info = Info(self.client)

        # Create a _device object on the client
        self.client._device = MagicMock()
        self.client._device.extruder = Extruder(self.client._device)

        # Load test data from P1P.json
        with open(os.path.join(os.path.dirname(__file__), "P1P.json")) as f:
            self.test_data = json.load(f)

    def test_info_update_basic(self):
        # Test basic info update
        data = self.test_data["get_version"]

        self.info.info_update(data)
        self.assertEqual(self.info.sw_ver, "01.07.00.00")

    def test_info_update_nozzle(self):
        # Test basic info update
        data = self.test_data["push_all"]

        self.client._device.extruder.print_update(data)
        self.info.print_update(data)

        self.assertEqual(self.info.active_nozzle_diameter, 0.4)
        self.assertEqual(self.info.active_nozzle_type, "hardened_steel")

    def test_info_update_upgrade_state_none(self):
        # Regression test for https://github.com/greghesp/ha-bambulab/issues/2057
        # The printer can send "upgrade_state": null (rather than omitting the key)
        # which must not raise AttributeError: 'NoneType' object has no attribute 'get'.
        data = dict(self.test_data["push_all"])
        data["upgrade_state"] = None

        # Should not raise.
        self.info.print_update(data)

        # With upgrade_state explicitly null, new_version_state should be left unchanged
        # (falls back to its previous value, same as if the key were absent).
        self.assertEqual(self.info.new_version_state, 0)

    def test_info_update_net_none(self):
        # Same explicit-null issue can occur for the "net" key used for IP address discovery.
        # Force the code path that reads "net" (it's skipped when force_ip is enabled).
        self.info._force_ip = False
        data = dict(self.test_data["push_all"])
        data["net"] = None

        # Should not raise.
        self.info.print_update(data)


class TestCamera(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.camera = Camera(self.client)
        self.client._enable_camera = False

        # Load test data from P1P.json
        with open(os.path.join(os.path.dirname(__file__), "P1P.json")) as f:
            self.test_data = json.load(f)

    def test_camera_update_ipcam_none(self):
        # Same explicit-null issue can occur for the "ipcam" key.
        data = dict(self.test_data["push_all"])
        data["ipcam"] = None

        # Should not raise.
        result = self.camera.print_update(data)
        self.assertFalse(result)


class TestStageAction(unittest.TestCase):
    def test_stage_update_stage_none(self):
        # Same explicit-null issue can occur for the "stage" key.
        stage_action = StageAction()
        data = {"print_type": "idle", "stage": None}

        # Should not raise.
        stage_action.print_update(data)

    def test_stage_resets_to_idle_after_cancel(self):
        # A cancelled print reports gcode_state FAILED, but the printer keeps
        # sending the stage it was in when the print was cancelled.
        stage_action = StageAction()
        stage_action.print_update(
            {"print_type": "cloud", "gcode_state": "PREPARE", "stg_cur": 54}
        )
        self.assertEqual(stage_action.description, "waiting_for_heatbed_temperature")

        stage_action.print_update(
            {"print_type": "idle", "gcode_state": "FAILED", "stg_cur": 54}
        )
        self.assertEqual(stage_action.description, "idle")

        # Later partial updates without gcode_state keep it idle.
        stage_action.print_update({"stg_cur": 54})
        self.assertEqual(stage_action.description, "idle")

        # The next print reports its stages again.
        stage_action.print_update(
            {"print_type": "cloud", "gcode_state": "PREPARE", "stg_cur": 2}
        )
        self.assertEqual(stage_action.description, "heatbed_preheating")

    def test_stage_zero_at_boot_is_idle(self):
        # On boot the printer reports stg_cur 0 with print_type idle.
        stage_action = StageAction()
        stage_action.print_update(
            {"print_type": "idle", "gcode_state": "IDLE", "stg_cur": 0}
        )
        self.assertEqual(stage_action.description, "idle")

        stage_action = StageAction()
        stage_action.print_update({"print_type": "idle", "stg_cur": 0})
        self.assertEqual(stage_action.description, "idle")

    def test_running_print_with_idle_print_type_is_printing(self):
        # A P1S can switch print_type to idle mid-print (after a reconnect)
        # while gcode_state stays RUNNING and stg_cur 0 (printing).
        stage_action = StageAction()
        stage_action.print_update(
            {"print_type": "local", "gcode_state": "RUNNING", "stg_cur": 0}
        )
        self.assertEqual(stage_action.description, "printing")

        stage_action.print_update(
            {"print_type": "idle", "gcode_state": "RUNNING", "stg_cur": 0}
        )
        self.assertEqual(stage_action.description, "printing")

        # Partial updates without gcode_state keep it printing.
        stage_action.print_update({"stg_cur": 0})
        self.assertEqual(stage_action.description, "printing")

        # Once the print finishes the boot correction applies again.
        stage_action.print_update(
            {"print_type": "idle", "gcode_state": "IDLE", "stg_cur": 0}
        )
        self.assertEqual(stage_action.description, "idle")


class TestAMSList(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        # Create a _device object on the client
        self.client._device = MagicMock()
        self.client._device.extruder = Extruder(self.client._device)
        self.info = Info(self.client)
        self.ams_list = AMSList(self.client)
        # Load test data from P1P.json
        with open(os.path.join(os.path.dirname(__file__), "P1P.json")) as f:
            self.test_data = json.load(f)
        # Load H2D test data
        with open(os.path.join(os.path.dirname(__file__), "H2D.json")) as f:
            self.h2d_data = json.load(f)
        # Load 2AMS1-1AMS2-1AMSHT test data
        with open(
            os.path.join(os.path.dirname(__file__), "2AMS1-1AMS2-1AMSHT.json")
        ) as f:
            self.multi_ams_data = json.load(f)

    def test_ams_info_update(self):
        # Test AMS info update
        data = self.test_data["get_version"]

        self.ams_list.info_update(data)
        self.assertIn(0, self.ams_list.data)
        self.assertEqual(self.ams_list.data[0].sw_version, "00.00.06.49")

    def test_ams_info_update_reports_identity_changes(self):
        data = self.test_data["get_version"]

        self.assertTrue(self.ams_list.info_update(data))
        self.assertFalse(self.ams_list.info_update(data))

    def test_late_ams_version_metadata_retriggers_ready(self):
        """Complete AMS identity arriving after startup must rebuild HA entities."""
        client = MagicMock()
        device = Device(client)
        client._device = device

        # A full status push can arrive before version metadata and creates an AMS
        # placeholder with no serial/model identity.
        device.print_update(self.test_data["push_all"])
        self.assertIn(0, device.ams.data)
        self.assertEqual(device.ams.data[0].serial, "")
        self.assertEqual(device.ams.data[0].model, "Unknown")

        # Simulate the first get_version response being incomplete (printer module
        # present, AMS module omitted). Startup still becomes ready at this point.
        incomplete_version = json.loads(json.dumps(self.test_data["get_version"]))
        incomplete_version["module"] = [
            module
            for module in incomplete_version.get("module", [])
            if not module.get("name", "").startswith(
                ("ams/", "ams_f1/", "n3f/", "n3s/")
            )
        ]
        device.info_update(incomplete_version)
        self.assertTrue(device.has_full_printer_data)
        client.callback.assert_any_call("event_printer_ready")
        ready_count = client.callback.call_args_list.count(call("event_printer_ready"))

        # A later complete version response fills in the real AMS identity. This
        # must fire ready again so the coordinator reruns entity registration.
        device.info_update(self.test_data["get_version"])
        self.assertNotEqual(device.ams.data[0].serial, "")
        self.assertNotEqual(device.ams.data[0].model, "Unknown")
        self.assertEqual(
            client.callback.call_args_list.count(call("event_printer_ready")),
            ready_count + 1,
        )

    def test_ams_print_update(self):
        # Test AMS print update
        data = self.test_data["push_all"]

        result = self.client._device.extruder.print_update(data)
        result = self.ams_list.print_update(data)
        self.assertTrue(result)
        self.assertIn(0, self.ams_list.data)

    def test_ams_status_from_push_all(self):
        # P1P.json reports ams_status 768 (0x0300, "assist") with slot 1 of AMS 0 loaded and the print failed
        data = self.test_data["push_all"]

        self.client._device.extruder.print_update(data)
        self.ams_list.print_update(data)
        self.assertEqual(self.ams_list.data[0].status, "filament_loaded")

    def test_ams_status_filament_change_steps(self):
        data = self.test_data["push_all"]
        self.client._device.extruder.print_update(data)
        self.ams_list.print_update(data)

        # Captured on a P1S mid print: swapping from slot 1 to slot 4 of AMS 0, cutting step
        self.ams_list.print_update(
            {"ams_status": 259, "ams": {"tray_now": "0", "tray_tar": "3"}}
        )
        self.assertEqual(self.ams_list.data[0].status, "cutting_filament")

        self.assertTrue(self.ams_list.print_update({"ams_status": 0x0107}))
        self.assertEqual(self.ams_list.data[0].status, "purging_old_filament")

        # Delta payloads without ams_status keep the last known state
        self.ams_list.print_update({"mc_percent": 74})
        self.assertEqual(self.ams_list.data[0].status, "purging_old_filament")

        # "Just wait" and unknown sub-steps fall back to the generic state
        self.ams_list.print_update({"ams_status": 0x0109})
        self.assertEqual(self.ams_list.data[0].status, "changing_filament")

        self.ams_list.print_update({"ams_status": 0})
        self.assertEqual(self.ams_list.data[0].status, "idle")

        self.ams_list.print_update({"ams_status": 0x4000})
        self.assertEqual(self.ams_list.data[0].status, "unknown")

    def test_ams_status_filament_change_only_on_involved_units(self):
        self.ams_list.info_update(self.multi_ams_data["get_version"])

        # Unload from AMS 0 slot 2 and load AMS 1 slot 2: the other units stay idle
        self.ams_list.print_update(
            {"ams_status": 0x0107, "ams": {"tray_now": "1", "tray_tar": "5"}}
        )
        self.assertEqual(self.ams_list.data[0].status, "purging_old_filament")
        self.assertEqual(self.ams_list.data[1].status, "purging_old_filament")
        self.assertEqual(self.ams_list.data[2].status, "idle")
        self.assertEqual(self.ams_list.data[128].status, "idle")

        # Once loaded, only the unit feeding the extruder reports the filament as loaded
        self.ams_list.print_update(
            {"ams_status": 0x0300, "ams": {"tray_now": "5", "tray_tar": "5"}}
        )
        self.assertEqual(self.ams_list.data[0].status, "idle")
        self.assertEqual(self.ams_list.data[1].status, "filament_loaded")
        self.assertEqual(self.ams_list.data[2].status, "idle")
        self.assertEqual(self.ams_list.data[128].status, "idle")

        # States that can't be tied to one unit are shown on all of them
        self.ams_list.print_update({"ams_status": 0x0400})
        self.assertEqual(self.ams_list.data[0].status, "calibration")
        self.assertEqual(self.ams_list.data[128].status, "calibration")

    def test_ams_status_external_spool_change_is_reported_at_printer_level(self):
        # An external spool load/unload involves no AMS unit, so the units stay idle but the
        # printer-level status still reports the step (#2307)
        self.ams_list.info_update(self.multi_ams_data["get_version"])

        self.ams_list.print_update(
            {"ams_status": 0x0103, "ams": {"tray_now": "254", "tray_tar": "254"}}
        )
        self.assertEqual(self.ams_list.status, "cutting_filament")
        for index in self.ams_list.data:
            self.assertEqual(self.ams_list.data[index].status, "idle")

        self.ams_list.print_update({"ams_status": 0x0105})
        self.assertEqual(self.ams_list.status, "pushing_new_filament")

        self.ams_list.print_update({"ams_status": 0})
        self.assertEqual(self.ams_list.status, "idle")

    def _push_extruder(self, snow, star, **fields):
        data = {
            "device": {
                "extruder": {
                    "state": 1,
                    "info": [{"id": 0, "snow": snow, "star": star}],
                }
            },
            **fields,
        }
        self.client._device.extruder.print_update(data)
        self.ams_list.print_update(data)

    def test_active_tray_on_single_nozzle_while_a_print_starts(self):
        # snow/star as an X1C with one AMS reported them from idle to feeding. The external spool has
        # filament set but isn't feeding, so it must not show up as the active tray (#1963)
        self.ams_list.info_update(self.multi_ams_data["get_version"])

        self._push_extruder(snow=0xFFFF, star=0xFF)
        self.assertIsNone(self.ams_list.active_tray)
        self.assertEqual(self.ams_list.target_ams_index, 255)

        self._push_extruder(snow=0xFFFF, star=0xFFFF)
        self.assertIsNone(self.ams_list.active_tray)
        self.assertEqual(self.ams_list.target_ams_index, 255)

        self._push_extruder(snow=0xFFFF, star=0)
        self.assertIsNone(self.ams_list.active_tray)
        self.assertEqual(self.ams_list.target_ams_index, 0)

        self._push_extruder(snow=0, star=0)
        self.assertIs(self.ams_list.active_tray, self.ams_list.data[0].tray[0])

    def test_extruder_bare_255_is_no_tray_rather_than_ams_0(self):
        # The capture is idle with nothing loaded: snow 0xFFFF and star 0xFF
        data = self.multi_ams_data["push_all"]
        self.client._device.extruder.print_update(data)
        self.ams_list.print_update(data)
        self.assertEqual(self.ams_list.target_ams_index, 255)

        self._push_extruder(snow=0xFF, star=0xFF)
        self.assertIsNone(self.ams_list.active_tray)
        self.assertFalse(self.ams_list.data[0].active)

    def test_ams_status_unload_is_not_shown_on_ams_0(self):
        self.ams_list.info_update(self.multi_ams_data["get_version"])

        # Unload AMS 1 slot 2, with nothing to load afterwards
        self._push_extruder(snow=0x0101, star=0xFF, ams_status=0x0103)
        self.assertEqual(self.ams_list.data[1].status, "cutting_filament")
        self.assertEqual(self.ams_list.data[0].status, "idle")

        # Unload the external spool: no AMS unit is involved
        self._push_extruder(snow=0xFF00, star=0xFF, ams_status=0x0103)
        for index in self.ams_list.data:
            self.assertEqual(self.ams_list.data[index].status, "idle")

    def test_ams_status_printer_level_without_any_ams(self):
        # Printers with only an external spool still get the step
        self.assertEqual(self.ams_list.data, {})
        self.assertTrue(self.ams_list.print_update({"ams_status": 0x0107}))
        self.assertEqual(self.ams_list.status, "purging_old_filament")

    def test_h2d_ams_detection(self):
        # Test that two AMS files are properly detected from H2D.json
        data = self.h2d_data["push_all"]

        result = self.client._device.extruder.print_update(data)
        result = self.ams_list.print_update(data)
        self.assertTrue(result)

        # Verify that both AMS files are detected
        self.assertIn(0, self.ams_list.data)
        self.assertIn(128, self.ams_list.data)

        # Verify AMS 0 details
        ams0 = self.ams_list.data[0]
        self.assertEqual(ams0.humidity, 24)
        self.assertEqual(ams0.temperature, 26.2)
        self.assertEqual(len(ams0.tray), 4)  # Should have 4 trays

        # Verify AMS 1 details
        ams_ht = self.ams_list.data[128]
        self.assertEqual(ams_ht.humidity, 6)
        self.assertEqual(ams_ht.temperature, 27.9)
        self.assertEqual(len(ams_ht.tray), 1)  # Should have 4 trays

        # Verify tray details for AMS 0
        tray0 = ams0.tray[0]
        self.assertEqual(tray0.remain, 47)
        self.assertEqual(tray0.type, "PLA")
        self.assertEqual(tray0.color, "FFFFFFFF")
        self.assertEqual(tray0.tray_weight, "1000")

    def test_h2d_ams_connected_nozzle(self):
        data = self.h2d_data["push_all"]
        self.client._device.extruder.print_update(data)
        self.ams_list.print_update(data)

        self.assertEqual(self.ams_list.data[0].connected_nozzle, "left")
        self.assertEqual(self.ams_list.data[128].connected_nozzle, "right")

    def test_unloaded_active_nozzle_has_no_active_tray(self):
        self.ams_list.print_update(
            {
                "device": {
                    "extruder": {
                        "info": [
                            {"id": 0, "snow": 0xFFFF},
                            {"id": 1, "snow": 0xFEFF},
                        ]
                    }
                }
            }
        )

        self.client._device.extruder.print_update(
            {"device": {"extruder": {"state": 0x02}}}
        )
        self.assertIsNone(self.ams_list.active_tray)
        self.client._device.extruder.print_update(
            {"device": {"extruder": {"state": 0x12}}}
        )
        self.assertIsNone(self.ams_list.active_tray)

    def test_multi_ams_detection(self):
        # Test detection of 4 different AMS instances (2 AMS, 1 AMS 2 Pro, 1 AMS HT)

        # First initialize the version data as we get the model names from that.
        data = self.multi_ams_data["get_version"]
        result = self.ams_list.info_update(data)

        # Verify all four AMS instances are detected
        self.assertIn(0, self.ams_list.data)  # First AMS
        self.assertIn(1, self.ams_list.data)  # Second AMS
        self.assertIn(2, self.ams_list.data)  # AMS 2 Pro
        self.assertIn(128, self.ams_list.data)  # AMS HT

        ams0 = self.ams_list.data[0]
        ams1 = self.ams_list.data[1]
        ams2 = self.ams_list.data[2]
        ams_ht = self.ams_list.data[128]

        # Verify they have the right model names
        self.assertEqual(ams0.model, "AMS")  # Verify model name
        self.assertEqual(ams1.model, "AMS")  # Verify model name
        self.assertEqual(ams2.model, "AMS 2 Pro")  # Verify model name
        self.assertEqual(ams_ht.model, "AMS HT")  # Verify model name

        # Now that we have the models, we can populate the sensor data from the payload.
        data = self.multi_ams_data["push_all"]

        result = self.client._device.extruder.print_update(data)
        result = self.ams_list.print_update(data)
        self.assertTrue(result)

        # Verify all four AMS instances are detected
        self.assertIn(0, self.ams_list.data)  # First AMS
        self.assertIn(1, self.ams_list.data)  # Second AMS
        self.assertIn(2, self.ams_list.data)  # AMS 2 Pro
        self.assertIn(128, self.ams_list.data)  # AMS HT

        # Refresh the variables after the print_update call.
        ams0 = self.ams_list.data[0]
        ams1 = self.ams_list.data[1]
        ams2 = self.ams_list.data[2]
        ams_ht = self.ams_list.data[128]

        # Verify AMS 0 (First AMS)
        self.assertEqual(len(ams0.tray), 4)  # Should have 4 trays
        self.assertEqual(ams0.humidity, 8)
        self.assertEqual(ams0.temperature, 26.2)

        # Verify AMS 1 (Second AMS)
        self.assertEqual(len(ams1.tray), 4)  # Should have 4 trays
        self.assertEqual(ams1.humidity, 4)
        self.assertEqual(ams1.temperature, 25.4)

        # Verify AMS 2 (AMS 2 Pro)
        self.assertEqual(len(ams2.tray), 4)  # Should have 4 trays
        self.assertEqual(ams2.humidity, 9)
        self.assertEqual(ams2.temperature, 65.0)

        # Verify AMS HT
        self.assertEqual(len(ams_ht.tray), 1)  # Should have only 1 tray
        self.assertEqual(ams_ht.humidity, 8)
        self.assertEqual(ams_ht.temperature, 45.2)

        # Verify tray details for first tray in AMS 0
        tray0 = ams0.tray[0]
        self.assertEqual(tray0.remain, 93)
        self.assertEqual(tray0.type, "PLA")
        self.assertEqual(tray0.color, "000000FF")
        self.assertEqual(tray0.tray_weight, "1000")

        # Verify tray details for first tray in AMS HT
        tray0 = ams_ht.tray[0]
        self.assertEqual(tray0.remain, 100)
        self.assertEqual(tray0.type, "PA-CF")
        self.assertEqual(tray0.color, "000000FF")
        self.assertEqual(tray0.tray_weight, "1000")


class TestHms(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.hms = HMSList(self.client)
        self.maxDiff = None  # show entire dict on failure

    def test_no_errors(self):
        """When the HMS list is empty, no errors should be reported."""
        data = {"hms": []}
        result = self.hms.print_update(data)
        self.assertFalse(result)
        self.assertEqual(0, self.hms.error_count)
        self.assertDictEqual({"Count": 0}, self.hms.errors)

    def test_first_layer_inspection_is_not_an_error(self):
        """The X1C's routine first layer inspection notice is not reported as an error."""
        self.client._device.info.device_type = Printers.X1C
        self.client.user_language = "en"

        # HMS_0C00_0300_0003_000B: Inspecting the first layer: please wait a moment.
        result = self.hms.print_update({"hms": [{"attr": 201327360, "code": 196619}]})
        self.assertFalse(result)
        self.assertEqual(0, self.hms.error_count)
        self.assertDictEqual({"Count": 0}, self.hms.errors)

        # No cleared event either once the inspection ends.
        result = self.hms.print_update({"hms": []})
        self.assertFalse(result)
        self.client.callback.assert_not_called()

    def test_first_layer_inspection_does_not_hide_other_errors(self):
        """An error reported along with the inspection notice is still reported, as the first one."""
        self.client._device.info.device_type = Printers.X1C
        self.client.user_language = "en"
        inspecting = {"attr": 201327360, "code": 196619}
        heatbed = {"attr": 50331904, "code": 65543}

        self.assertFalse(self.hms.print_update({"hms": [inspecting]}))
        self.assertTrue(self.hms.print_update({"hms": [inspecting, heatbed]}))
        self.assertEqual(1, self.hms.error_count)
        self.assertEqual("HMS_0300_0100_0001_0007", self.hms.errors["1-Code"])

        # The inspection ending doesn't fire the event for the remaining error again.
        self.assertFalse(self.hms.print_update({"hms": [heatbed]}))
        self.client.callback.assert_called_once_with("event_printer_error")

    def test_first_layer_inspection_result_is_an_error(self):
        """Possible first layer defects (HMS_0C00_0300_0003_0007) are still reported."""
        self.client._device.info.device_type = Printers.X1C
        self.client.user_language = "en"

        self.assertTrue(
            self.hms.print_update({"hms": [{"attr": 201327360, "code": 196615}]})
        )
        self.assertEqual(1, self.hms.error_count)
        self.assertEqual("HMS_0C00_0300_0003_0007", self.hms.errors["1-Code"])
        self.client.callback.assert_called_once_with("event_printer_error")

    def test_error_english(self):
        """When the user language is English, an HMS error message is in English."""
        self.client._device.info.device_type = Printers.X1
        self.client.user_language = "en"
        data = {"hms": [{"attr": 50331904, "code": 65543}]}

        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_called_once_with("event_printer_error")
        self.assertEqual(1, self.hms.error_count)
        self.assertDictEqual(
            self.hms.errors,
            {
                "Count": 1,
                "1-Code": "HMS_0300_0100_0001_0007",
                "1-Error": "The heatbed temperature is abnormal; the sensor may have an open circuit.",
                "1-Wiki": "https://wiki.bambulab.com/en/x1/troubleshooting/hmscode/0300_0100_0001_0007",
                "1-Severity": "fatal",
            },
        )

    def test_error_french(self):
        """When the user language is French, an HMS error message is in French."""
        self.client._device.info.device_type = Printers.X1
        self.client.user_language = "fr"
        data = {"hms": [{"attr": 50331904, "code": 65543}]}

        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_called_once_with("event_printer_error")
        self.assertEqual(1, self.hms.error_count)
        self.assertDictEqual(
            self.hms.errors,
            {
                "Count": 1,
                "1-Code": "HMS_0300_0100_0001_0007",
                "1-Error": "La température du plateau est anormale, le circuit de mesure est peut être interrompu.",
                "1-Wiki": "https://wiki.bambulab.com/en/x1/troubleshooting/hmscode/0300_0100_0001_0007",
                "1-Severity": "fatal",
            },
        )

    def test_error_unknown_language(self):
        """When the user language is unknown, an HMS error message is in English."""
        self.client._device.info.device_type = Printers.X1
        self.client.user_language = "zz"
        data = {"hms": [{"attr": 50331904, "code": 65543}]}

        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_called_once_with("event_printer_error")
        self.assertEqual(1, self.hms.error_count)
        self.assertDictEqual(
            self.hms.errors,
            {
                "Count": 1,
                "1-Code": "HMS_0300_0100_0001_0007",
                "1-Error": "The heatbed temperature is abnormal; the sensor may have an open circuit.",
                "1-Wiki": "https://wiki.bambulab.com/en/x1/troubleshooting/hmscode/0300_0100_0001_0007",
                "1-Severity": "fatal",
            },
        )

    def test_error_unknown_printer(self):
        """When the printer is unknown, the most common message and URL are returned."""
        self.client._device.info.device_type = "Z-1000"
        self.client.user_language = "es"
        data = {"hms": [{"attr": 50332160, "code": 65537}]}

        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_called_once_with("event_printer_error")
        self.assertEqual(1, self.hms.error_count)

        self.assertDictEqual(
            self.hms.errors,
            {
                "Count": 1,
                "1-Code": "HMS_0300_0200_0001_0001",
                "1-Error": "La medición de la temperatura de la boquilla es anormal. El sensor de temperatura de la boquilla puede estar roto.",
                "1-Wiki": "https://wiki.bambulab.com/en/x1/troubleshooting/hmscode/0300_0200_0001_0001",
                "1-Severity": "fatal",
            },
        )

    def test_error_model_specific_url(self):
        """When the wiki has a printer-specific troubleshooting URL, this is presented."""
        self.client._device.info.device_type = Printers.X2D
        self.client.user_language = "en"
        data = {"hms": [{"attr": 50331904, "code": 65543}]}

        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_called_once_with("event_printer_error")
        self.assertEqual(1, self.hms.error_count)
        self.assertDictEqual(
            self.hms.errors,
            {
                "Count": 1,
                "1-Code": "HMS_0300_0100_0001_0007",
                "1-Error": "The heatbed temperature is abnormal; the sensor may have an open circuit.",
                "1-Wiki": "https://wiki.bambulab.com/en/x2d/troubleshooting/hmscode/0300_0100_0001_0007",
                "1-Severity": "fatal",
            },
        )

    def test_error_synonym_url_1(self):
        """When the wiki treats an HMS code as a synonym, the correct URL is presented (main entry)."""
        self.client._device.info.device_type = Printers.H2D
        self.client.user_language = "en"
        data = {"hms": [{"attr": 117440768, "code": 131088}]}

        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_called_once_with("event_printer_error")
        self.assertEqual(1, self.hms.error_count)
        self.assertDictEqual(
            self.hms.errors,
            {
                "Count": 1,
                "1-Code": "HMS_0700_0100_0002_0010",
                "1-Error": "AMS A The assist motor resistance is abnormal. The assist motor may be faulty.",
                "1-Wiki": "https://wiki.bambulab.com/en/h2/troubleshooting/hmscode/0700_0100_0002_0010",
                "1-Severity": "serious",
            },
        )

    def test_error_synonym_url_2(self):
        """When the wiki treats an HMS code as a synonym, the correct URL is presented (synonym)."""
        self.client._device.info.device_type = Printers.H2D
        self.client.user_language = "en"
        data = {"hms": [{"attr": 117571840, "code": 131088}]}

        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_called_once_with("event_printer_error")
        self.assertEqual(1, self.hms.error_count)
        self.assertDictEqual(
            self.hms.errors,
            {
                "Count": 1,
                "1-Code": "HMS_0702_0100_0002_0010",
                "1-Error": "AMS C The assist motor resistance is abnormal. The assist motor may be faulty.",
                "1-Wiki": "https://wiki.bambulab.com/en/h2/troubleshooting/hmscode/0700_0100_0002_0010",
                "1-Severity": "serious",
            },
        )

    def test_error_multiple(self):
        """When there are multiple HMS errors, all are reported in the user language."""
        self.client._device.info.device_type = Printers.A1
        self.client.user_language = "en"
        data = {
            "hms": [
                {"attr": 50331904, "code": 65543},
                {"attr": 134180864, "code": 131075},
            ]
        }

        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_called_once_with("event_printer_error")
        self.assertEqual(2, self.hms.error_count)
        self.assertDictEqual(
            self.hms.errors,
            {
                "Count": 2,
                "1-Code": "HMS_0300_0100_0001_0007",
                "1-Error": "The heatbed temperature is abnormal; the sensor may have an open circuit.",
                "1-Wiki": "https://wiki.bambulab.com/en/x1/troubleshooting/hmscode/0300_0100_0001_0007",
                "1-Severity": "fatal",
                "2-Code": "HMS_07FF_7000_0002_0003",
                "2-Error": "Please check if the filament is coming out of the nozzle. If not, gently push the material and try to extrude again.",
                "2-Wiki": "https://wiki.bambulab.com/en/h2/troubleshooting/hmscode/07FE_7000_0002_0003",
                "2-Severity": "serious",
            },
        )

    def test_error_ignored(self):
        """When an HMS error has empty text, it is ignored."""
        self.client._device.info.device_type = Printers.P2S
        self.client.user_language = "en"
        data = {
            "hms": [
                {"attr": 201326848, "code": 131086},
                {"attr": 134180864, "code": 131075},
            ]
        }

        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_called_once_with("event_printer_error")
        self.assertEqual(1, self.hms.error_count)

        # The first error (0C00_0100_0002_000E) is ignored because the text is an empty string.
        self.assertDictEqual(
            self.hms.errors,
            {
                "Count": 1,
                "1-Code": "HMS_07FF_7000_0002_0003",
                "1-Error": "Please check if the filament is coming out of the nozzle. If not, gently push the material and try to extrude again.",
                "1-Wiki": "https://wiki.bambulab.com/en/p2s/troubleshooting/hmscode/07FF_7000_0002_0003",
                "1-Severity": "serious",
            },
        )

    def test_error_cleared(self):
        data = {"hms": [{"attr": 50331904, "code": 65543}]}

        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_called_once_with("event_printer_error")
        self.assertEqual(1, self.hms.error_count)

        data = {"hms": []}
        result = self.hms.print_update(data)
        self.assertTrue(result)
        self.client.callback.assert_has_calls([call("event_printer_error")] * 2)
        self.assertEqual(0, self.hms.error_count)
        self.assertDictEqual({"Count": 0}, self.hms.errors)


class TestPrintErrors(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client.info = MagicMock()
        self.print_error = PrintError(self.client)

    def test_no_errors(self):
        data = {"print_error": 0}
        result = self.print_error.print_update(data)

        self.assertFalse(result)
        self.assertFalse(self.print_error.on)
        self.client.callback.assert_not_called()
        self.assertIsNone(self.print_error.error)

    def test_error_english(self):
        """An error message is in English when this is the user language."""
        self.client._device.info.device_type = Printers.P1P
        self.client.user_language = "en"

        data = {"print_error": 83902476}  # 0x0500400C
        result = self.print_error.print_update(data)

        self.assertFalse(result)
        self.client.callback.assert_called_once_with("event_print_error")

        self.assertDictEqual(
            self.print_error.error,
            {
                "code": "0500_400C",
                "error": "Please insert a MicroSD card and restart the print job.",
            },
        )
        self.assertTrue(self.print_error.on)

    def test_error_spanish(self):
        """An error message is in Spanish when this is the user language."""
        self.client._device.info.device_type = Printers.X1
        self.client.user_language = "es"

        data = {"print_error": 50348041}  # 0x03004009
        result = self.print_error.print_update(data)

        self.assertFalse(result)
        self.client.callback.assert_called_once_with("event_print_error")

        self.assertDictEqual(
            self.print_error.error,
            {"code": "0300_4009", "error": "Homing Ejes XY Fallido"},
        )
        self.assertTrue(self.print_error.on)

    def test_error_code_without_leading_zero(self):
        """Codes that use all eight hex digits are not shifted."""
        self.client._device.info.device_type = Printers.P1S
        self.client.user_language = "en"

        data = {"print_error": 302022657}  # 0x12008001
        result = self.print_error.print_update(data)

        self.assertFalse(result)
        self.client.callback.assert_called_once_with("event_print_error")

        self.assertDictEqual(
            self.print_error.error,
            {
                "code": "1200_8001",
                "error": "Cutting the filament failed. Please check to see if the cutter is stuck. Refer to the Assistant for solutions.",
            },
        )
        self.assertTrue(self.print_error.on)

    def test_error_cleared(self):
        """Error state is cleared when the error is resolved."""
        self.client._device.info.device_type = Printers.P1P
        self.client.user_language = "en"

        data = {"print_error": 83902476}  # 0x0500400C
        result = self.print_error.print_update(data)

        self.assertFalse(result)
        self.client.callback.assert_called_once_with("event_print_error")

        data = {"print_error": 0}  # 0x0500400C
        result = self.print_error.print_update(data)
        self.assertFalse(result)
        self.client.callback.assert_has_calls([call("event_print_error")] * 2)
        self.assertFalse(self.print_error.on)
        self.assertIsNone(self.print_error.error)


class TestH2D(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.info = Info(self.client)
        self.temperature = Temperature(self.client)

        # Create a _device object on the client
        self.client._device = MagicMock()
        self.client._device.extruder = Extruder(self.client._device)

        # Load H2D test data
        with open(os.path.join(os.path.dirname(__file__), "H2D.json")) as f:
            self.h2d_data = json.load(f)

        # Mock feature support
        self.client._device.supports_feature.return_value = True

    def test_h2d_nozzle_info(self):
        data = self.h2d_data["push_all"]
        result = self.client._device.extruder.print_update(data)
        result = self.info.print_update(data)
        self.assertTrue(result)

        self.assertEqual(
            self.client._device.extruder.active_nozzle_index, 0
        )  # right is active
        self.assertEqual(self.info.active_nozzle_diameter, 0.4)
        self.assertEqual(self.info.active_nozzle_type, "hardened_steel")
        self.assertEqual(self.info.left_nozzle_diameter, 0.4)
        self.assertEqual(self.info.right_nozzle_diameter, 0.4)
        self.assertEqual(self.info.left_nozzle_type, "high_flow_hardened_steel")
        self.assertEqual(self.info.right_nozzle_type, "hardened_steel")

        data = self.h2d_data["push_alt_nozzle_info"]
        result = self.info.print_update(data)
        self.assertEqual(self.info.active_nozzle_diameter, 0.2)
        self.assertEqual(self.info.active_nozzle_type, "stainless_steel")
        self.assertEqual(self.info.left_nozzle_diameter, 0.6)
        self.assertEqual(self.info.left_nozzle_type, "tungsten_carbide")
        self.assertEqual(self.info.right_nozzle_diameter, 0.2)
        self.assertEqual(self.info.right_nozzle_type, "stainless_steel")

        data = self.h2d_data["push_left_extruder"]
        result = self.client._device.extruder.print_update(data)
        self.assertEqual(self.client._device.extruder.active_nozzle_index, 1)

        self.assertEqual(self.info.active_nozzle_diameter, 0.6)
        self.assertEqual(self.info.active_nozzle_type, "tungsten_carbide")
        self.assertEqual(self.info.left_nozzle_diameter, 0.6)
        self.assertEqual(self.info.left_nozzle_type, "tungsten_carbide")
        self.assertEqual(self.info.right_nozzle_diameter, 0.2)
        self.assertEqual(self.info.right_nozzle_type, "stainless_steel")

    def test_h2d_extruder_filament_state(self):
        self.info.print_update(self.h2d_data["push_all"])

        self.assertTrue(self.info.extruder_filament_state)
        self.assertFalse(self.info.left_extruder_filament_state)
        self.assertTrue(self.info.right_extruder_filament_state)

    def test_h2d_door_open(self):
        data = self.h2d_data["push_all"]
        result = self.info.print_update(data)
        self.assertTrue(result)

        self.assertFalse(self.info.door_open)

        # On the H2D, door status is in the stat field.
        data = self.h2d_data["push_door_opened"]
        result = self.info.print_update(data)
        self.assertTrue(result)
        self.assertTrue(self.info.door_open)

        # On the H2D, door status is in the stat field.
        data = self.h2d_data["push_door_closed"]
        result = self.info.print_update(data)
        self.assertTrue(result)
        self.assertFalse(self.info.door_open)

    def test_h2d_top_cover_open(self):
        data = self.h2d_data["push_all"]
        result = self.info.print_update(data)
        self.assertTrue(result)
        self.assertFalse(self.info.top_cover_open)

        # Top glass cover status is bit 0x01000000 of the stat field (issue #1805).
        data = self.h2d_data["push_top_cover_opened"]
        result = self.info.print_update(data)
        self.assertTrue(result)
        self.assertTrue(self.info.top_cover_open)
        self.assertFalse(self.info.door_open)

        data = self.h2d_data["push_top_cover_closed"]
        result = self.info.print_update(data)
        self.assertTrue(result)
        self.assertFalse(self.info.top_cover_open)
        self.assertFalse(self.info.door_open)

    def test_h2d_door_does_not_set_top_cover(self):
        data = self.h2d_data["push_door_opened"]
        self.info.print_update(data)
        self.assertTrue(self.info.door_open)
        self.assertFalse(self.info.top_cover_open)

    def test_h2d_door_ignores_old_flag(self):
        data = self.h2d_data["push_all"]
        result = self.info.print_update(data)
        self.assertTrue(result)

        self.assertFalse(self.info.door_open)

        # On the H2D, door status is in the stat field, not home_flag.
        data = self.h2d_data["push_old_door_opened"]
        _ = self.info.print_update(data)
        self.assertFalse(self.info.door_open)

        data = self.h2d_data["push_old_door_closed"]
        _ = self.info.print_update(data)
        self.assertFalse(self.info.door_open)

    def test_h2d_nozzles(self):
        data = self.h2d_data["push_all"]
        result = self.temperature.print_update(data)
        self.assertTrue(result)

        # Test right nozzle (index 0) temperatures
        self.assertEqual(self.temperature.right_nozzle_temperature, 264)
        self.assertEqual(self.temperature.right_nozzle_target_temperature, 225)

        # Test left nozzle (index 1) temperatures
        self.assertEqual(self.temperature.left_nozzle_temperature, 40)
        self.assertEqual(self.temperature.left_nozzle_target_temperature, 0)

    def test_legacy_payload_does_not_corrupt_right_nozzle_on_dual_nozzle_printer(self):
        """Regression test: a partial MQTT payload with no device.extruder.info
        block must not stomp the right nozzle's reading with the legacy
        single-extruder fields, which mirror whichever nozzle is currently
        active rather than the right nozzle specifically."""
        data = self.h2d_data["push_all"]
        result = self.temperature.print_update(data)
        self.assertTrue(result)
        self.assertEqual(self.temperature.right_nozzle_temperature, 264)
        self.assertEqual(self.temperature.right_nozzle_target_temperature, 225)

        # Dual-nozzle printer (mocked via supports_feature=True in setUp).
        # A legacy-shaped payload naming the *left* nozzle's active temp
        # must not be written into the right nozzle slot (index 0).
        legacy_payload = {
            "nozzle_temper": 79,
            "nozzle_target_temper": 0,
        }
        result = self.temperature.print_update(legacy_payload)
        self.assertEqual(self.temperature.right_nozzle_temperature, 264)
        self.assertEqual(self.temperature.right_nozzle_target_temperature, 225)

    def test_legacy_payload_still_updates_single_nozzle_printer(self):
        """Genuinely single-nozzle printers must keep using the legacy
        nozzle_temper/nozzle_target_temper fallback."""
        self.client._device.supports_feature.return_value = False

        legacy_payload = {
            "nozzle_temper": 79,
            "nozzle_target_temper": 0,
        }
        result = self.temperature.print_update(legacy_payload)
        self.assertTrue(result)
        self.assertEqual(self.temperature.right_nozzle_temperature, 79)
        self.assertEqual(self.temperature.right_nozzle_target_temperature, 0)

    def test_h2d_active_nozzle(self):
        extruder = self.client._device.extruder
        self.assertIsNone(extruder.active_nozzle)

        extruder.print_update(self.h2d_data["push_all"])
        self.assertEqual(extruder.active_nozzle, "right")

        extruder.print_update(self.h2d_data["push_left_extruder"])
        self.assertEqual(extruder.active_nozzle, "left")

    def test_h2d_active_nozzle_keeps_side_while_switching(self):
        extruder = self.client._device.extruder
        extruder.print_update(self.h2d_data["push_left_extruder"])

        # Index 15 is reported mid-switch (#1815).
        extruder.print_update({"device": {"extruder": {"state": 0xF2}}})
        self.assertEqual(extruder.active_nozzle_index, 15)
        self.assertEqual(extruder.active_nozzle, "left")


class TestX2D(unittest.TestCase):
    """X2D with an AMS 2 Pro and AMS HT feeding a Filament Track Switch."""

    def setUp(self):
        self.client = MagicMock()
        self.client._device = MagicMock()
        self.client._device.extruder = Extruder(self.client._device)

        with open(
            os.path.join(os.path.dirname(__file__), "X2D.json"), encoding="utf-8"
        ) as f:
            self.x2d_data = json.load(f)

    def test_track_switch_one_input(self):
        track_switch = FilamentTrackSwitch(self.client)
        self.assertTrue(track_switch.print_update(self.x2d_data["push_ams_ht_left"]))

        self.assertTrue(track_switch.installed)
        self.assertEqual(track_switch.input_nozzle(0), "left")
        self.assertEqual(track_switch.input_tray(0), (128, 0))
        self.assertEqual(track_switch.input_nozzle(1), "empty")
        self.assertIsNone(track_switch.input_tray(1))

    def test_track_switch_both_inputs(self):
        track_switch = FilamentTrackSwitch(self.client)
        track_switch.print_update(self.x2d_data["push_dual_nozzle"])

        self.assertEqual(track_switch.input_nozzle(0), "left")
        self.assertEqual(track_switch.input_tray(0), (128, 0))
        self.assertEqual(track_switch.input_nozzle(1), "right")
        self.assertEqual(track_switch.input_tray(1), (0, 2))

    def test_track_switch_ams_nozzle(self):
        track_switch = FilamentTrackSwitch(self.client)

        track_switch.print_update(self.x2d_data["push_ams_ht_left"])
        self.assertEqual(track_switch.ams_nozzle(128), "left")
        self.assertIsNone(track_switch.ams_nozzle(0))

        track_switch.print_update(self.x2d_data["push_dual_nozzle"])
        self.assertEqual(track_switch.ams_nozzle(128), "left")
        self.assertEqual(track_switch.ams_nozzle(0), "right")

    def test_track_switch_removed(self):
        track_switch = FilamentTrackSwitch(self.client)
        track_switch.print_update(self.x2d_data["push_dual_nozzle"])
        track_switch.print_update({"device": {"fila_switch": None}})

        self.assertFalse(track_switch.installed)

    def test_ams_connected_to_track_switch(self):
        ams_list = AMSList(self.client)
        data = self.x2d_data["push_dual_nozzle"]
        self.client._device.extruder.print_update(data)
        ams_list.print_update(data)

        self.assertEqual(ams_list.data[0].connected_nozzle, "track_switch")
        self.assertEqual(ams_list.data[128].connected_nozzle, "track_switch")
        self.assertEqual(ams_list.active_tray, ams_list.data[0].tray[2])

    def test_extruder_filament_state(self):
        info = Info(self.client)

        info.print_update(self.x2d_data["push_ams_ht_left"])
        self.assertTrue(info.extruder_filament_state)
        self.assertTrue(info.left_extruder_filament_state)
        self.assertFalse(info.right_extruder_filament_state)

        info.print_update(self.x2d_data["push_dual_nozzle"])
        self.assertTrue(info.left_extruder_filament_state)
        self.assertTrue(info.right_extruder_filament_state)

    def test_exhaust_fan_is_chamber_fan(self):
        """The printer screen showed the exhaust at 70% and then 80% for these captures."""
        fans = Fans(self.client)

        fans.print_update(self.x2d_data["push_ams_ht_left"])
        self.assertEqual(fans.get_fan_speed(FansEnum.CHAMBER), 70)

        fans.print_update(self.x2d_data["push_dual_nozzle"])
        self.assertEqual(fans.get_fan_speed(FansEnum.CHAMBER), 80)

    def test_h2_only_features(self):
        device = Device(self.client)
        device.info.device_type = Printers.X2D
        device.info.sw_ver = "01.02.00.00"

        self.assertFalse(device.supports_feature(Features.CHAMBER_LIGHT_2))
        self.assertFalse(device.supports_feature(Features.HEATBED_LIGHT))
        self.assertFalse(device.supports_feature(Features.FIRE_ALARM_BUZZER))

    def test_aux_fans_are_not_swapped(self):
        device = Device(self.client)
        device.info.device_type = Printers.X2D
        device.info.sw_ver = "01.02.00.00"

        self.assertFalse(device.supports_feature(Features.SWAPPED_AUX_FAN))


class TestH2CHotendRack(unittest.TestCase):
    """Regression coverage for H2C Vortek telemetry."""

    def setUp(self):
        self.rack = HotendRack(MagicMock())

    def test_print_time_is_parsed_in_seconds(self):
        data = {
            "device": {
                "nozzle": {
                    "exist": 1 << 16,
                    "info": [{"id": 16, "p_t": 7384, "type": "NH01"}],
                    "tar_id": 16,
                }
            }
        }

        self.assertTrue(self.rack.print_update(data))
        self.assertEqual(self.rack.hotends[16].print_time, 7384)

    def test_partial_update_preserves_print_time(self):
        hotend = Hotend(16)
        hotend.print_update({"p_t": 7384})

        self.assertTrue(hotend.print_update({"wear": 1}))
        self.assertEqual(hotend.print_time, 7384)

    def test_non_vortek_payload_is_ignored(self):
        data = {
            "device": {
                "nozzle": {
                    "exist": 1,
                    "info": [{"id": 0, "p_t": 7384, "type": "NH01"}],
                }
            }
        }

        self.assertFalse(self.rack.print_update(data))
        self.assertEqual(self.rack.hotends, {})


class TestFans(unittest.TestCase):
    """Regression tests for the SECONDARY_AUXILIARY fan path.

    The X2D's right auxiliary fan reports its speed in
    device.airduct.parts[id=160].state (already a percentage). Live
    capture used in this test mirrors that payload.
    """

    AIRDUCT_DATA = {
        "device": {
            "airduct": {
                "parts": [
                    {"func": 0, "id": 16, "state": 20, "tar_state": 20},
                    {"func": 5, "id": 32, "state": 40, "tar_state": 40},
                    {"func": 6, "id": 160, "state": 30, "tar_state": 30},
                    {"func": 2, "id": 48, "state": 10, "tar_state": 10},
                ],
            },
        },
    }

    def setUp(self):
        self.client = MagicMock()
        self.fans = Fans(self.client)

    def test_secondary_aux_reads_airduct_state(self):
        # Field is read from .state (not the non-existent .value), and is
        # written directly into _percentage rather than being run back
        # through fan_percentage() which expects a 0-15 PWM value.
        self.fans.print_update(self.AIRDUCT_DATA)
        self.assertEqual(self.fans._secondary_aux_fan_speed_percentage, 30)
        self.assertEqual(self.fans.get_fan_speed(FansEnum.SECONDARY_AUXILIARY), 30)

    def test_secondary_aux_override_expiry_clears_correct_field(self):
        # An expired override on the secondary aux fan must clear its
        # own override-time. The buggy version cleared
        # _cooling_fan_speed_override_time instead, so this exercise
        # specifically asserts the secondary_aux field is the one
        # nulled out.
        from datetime import timedelta

        self.fans._secondary_aux_fan_speed_override = 70
        self.fans._secondary_aux_fan_speed_override_time = datetime.now() - timedelta(
            seconds=6
        )

        self.fans.print_update(self.AIRDUCT_DATA)

        self.assertIsNone(self.fans._secondary_aux_fan_speed_override_time)

    def test_get_fan_speed_returns_secondary_override_not_chamber(self):
        # While an override is fresh, get_fan_speed must return the
        # secondary aux override value (not the chamber fan's override).
        self.fans._secondary_aux_fan_speed_override = 70
        self.fans._chamber_fan_speed_override = 99  # decoy
        self.fans._secondary_aux_fan_speed_override_time = datetime.now()

        self.assertEqual(self.fans.get_fan_speed(FansEnum.SECONDARY_AUXILIARY), 70)

    def test_ams3h_chamber_fan_reads_reported_speed_and_partial_updates(self):
        self.assertIsNone(self.fans.get_fan_speed(FansEnum.AMS3H_CHAMBER))
        self.fans.print_update(
            {"device": {"airduct": {"parts": [{"id": 240, "state": 70}]}}}
        )
        self.assertEqual(self.fans.get_fan_speed(FansEnum.AMS3H_CHAMBER), 70)
        self.fans.print_update(
            {"device": {"airduct": {"parts": [{"id": 160, "state": 80}]}}}
        )
        self.assertEqual(self.fans.get_fan_speed(FansEnum.AMS3H_CHAMBER), 70)
        self.fans.print_update(
            {"device": {"airduct": {"parts": [{"id": 240, "state": 256 + 60}]}}}
        )
        self.assertEqual(self.fans.get_fan_speed(FansEnum.AMS3H_CHAMBER), 60)
        for invalid in (None, -1, 101, "70", True):
            self.fans.print_update(
                {"device": {"airduct": {"parts": [{"id": 240, "state": invalid}]}}}
            )
            self.assertEqual(self.fans.get_fan_speed(FansEnum.AMS3H_CHAMBER), 60)

    def test_ams3h_chamber_fan_sends_verified_mqtt_command(self):
        self.fans.print_update(
            {
                "device": {
                    "airduct": {
                        "modeCur": 0,
                        "modeList": [
                            {"modeId": 0, "ctrl": [16, 32, 160, 48, 240], "off": []}
                        ],
                        "parts": [{"id": 240, "state": 70}],
                    }
                }
            }
        )
        self.client.publish.return_value = True
        self.assertTrue(self.fans.set_fan_speed(FansEnum.AMS3H_CHAMBER, 60))
        self.client.publish.assert_called_once_with(
            {
                "print": {
                    "command": "set_fan",
                    "sequence_id": "0",
                    "fan_index": 15,
                    "speed": 60,
                }
            }
        )
        # A published command is not proof of a physical state change.
        self.assertEqual(self.fans.get_fan_speed(FansEnum.AMS3H_CHAMBER), 70)
        self.fans.print_update(
            {"device": {"airduct": {"parts": [{"id": 240, "state": 60}]}}}
        )
        self.assertEqual(self.fans.get_fan_speed(FansEnum.AMS3H_CHAMBER), 60)
        self.assertTrue(self.fans.set_fan_speed(FansEnum.AMS3H_CHAMBER, 70))
        self.fans.print_update(
            {"device": {"airduct": {"parts": [{"id": 240, "state": 70}]}}}
        )
        self.assertEqual(self.fans.get_fan_speed(FansEnum.AMS3H_CHAMBER), 70)

    def test_ams3h_chamber_fan_requires_reported_manual_control(self):
        self.assertFalse(self.fans.set_fan_speed(FansEnum.AMS3H_CHAMBER, 60))
        self.fans.print_update(
            {
                "device": {
                    "airduct": {
                        "modeList": [
                            {"modeId": 0, "ctrl": [240], "off": []},
                            {"modeId": 1, "ctrl": [160], "off": []},
                        ],
                        "modeCur": 0,
                    }
                }
            }
        )
        self.assertTrue(self.fans.ams3h_chamber_fan_controllable)
        self.assertFalse(self.fans.set_fan_speed(FansEnum.AMS3H_CHAMBER, 101))
        self.fans.print_update({"device": {"airduct": {"modeCur": 1}}})
        self.assertFalse(self.fans.ams3h_chamber_fan_controllable)
        self.assertFalse(self.fans.set_fan_speed(FansEnum.AMS3H_CHAMBER, 60))
        self.fans.print_update(
            {
                "device": {
                    "airduct": {
                        "modeCur": 0,
                        "modeList": [
                            {"modeId": 0, "ctrl": [240], "off": [240]},
                        ],
                    }
                }
            }
        )
        self.assertFalse(self.fans.ams3h_chamber_fan_controllable)
        self.client.publish.assert_not_called()

    def test_ams3h_chamber_fan_reports_publish_failure(self):
        self.fans.print_update(
            {
                "device": {
                    "airduct": {
                        "modeCur": 0,
                        "modeList": [{"modeId": 0, "ctrl": [240]}],
                    }
                }
            }
        )
        self.client.publish.return_value = False
        self.assertFalse(self.fans.set_fan_speed(FansEnum.AMS3H_CHAMBER, 70))

    def test_chamber_fan_reads_airduct_state(self):
        # Chamber fan (id 48) should read from airduct.parts when available.
        # The printer reports "big_fan2_speed": "2" but airduct.parts shows 10%,
        # and HA should display the accurate 10% not the rounded 20%.
        self.fans.print_update({"big_fan2_speed": "2"})
        self.assertEqual(self.fans.get_fan_speed(FansEnum.CHAMBER), 20)  # legacy path

        # Now with airduct data, it should use that instead.
        self.fans.print_update(
            {
                "device": {
                    "airduct": {
                        "parts": [{"func": 2, "id": 48, "state": 10, "tar_state": 10}]
                    }
                }
            }
        )
        self.assertEqual(self.fans.get_fan_speed(FansEnum.CHAMBER), 10)

    def test_aux_fan_reads_airduct_state(self):
        # Aux fan (id 32) should read from airduct.parts when available.
        # The printer reports "big_fan1_speed": "11" but airduct.parts shows 70%,
        # and HA should display the accurate 70% not the rounded 80%.
        self.fans.print_update({"big_fan1_speed": "11"})
        self.assertEqual(self.fans.get_fan_speed(FansEnum.AUXILIARY), 80)  # legacy path

        # Now with airduct data, it should use that instead.
        self.fans.print_update(
            {
                "device": {
                    "airduct": {
                        "parts": [{"func": 1, "id": 32, "state": 70, "tar_state": 70}]
                    }
                }
            }
        )
        self.assertEqual(self.fans.get_fan_speed(FansEnum.AUXILIARY), 70)

    def test_cooling_fan_reads_airduct_state(self):
        # Part cooling fan (id 16) should read from airduct.parts when available.
        # The printer reports "cooling_fan_speed": "15" but airduct.parts shows 100%,
        # and they should match (raw 15 = 100%).
        self.fans.print_update({"cooling_fan_speed": "15"})
        self.assertEqual(self.fans.get_fan_speed(FansEnum.PART_COOLING), 100)

        # Now with airduct data, it should still be 100%.
        self.fans.print_update(
            {
                "device": {
                    "airduct": {
                        "parts": [{"func": 0, "id": 16, "state": 100, "tar_state": 100}]
                    }
                }
            }
        )
        self.assertEqual(self.fans.get_fan_speed(FansEnum.PART_COOLING), 100)

    def test_falls_back_to_legacy_when_airduct_never_seen(self):
        # Without any airduct.parts data, fans should use legacy fan_percentage().
        self.fans.print_update(
            {"big_fan1_speed": "11", "big_fan2_speed": "2", "cooling_fan_speed": "15"}
        )
        self.assertEqual(self.fans.get_fan_speed(FansEnum.AUXILIARY), 80)
        self.assertEqual(self.fans.get_fan_speed(FansEnum.CHAMBER), 20)
        self.assertEqual(self.fans.get_fan_speed(FansEnum.PART_COOLING), 100)

    def test_airduct_data_takes_precedence_over_legacy(self):
        # Once airduct data is seen, it takes precedence even if legacy data continues.
        self.fans.print_update({"big_fan2_speed": "2"})
        self.assertEqual(self.fans.get_fan_speed(FansEnum.CHAMBER), 20)

        self.fans.print_update(
            {"device": {"airduct": {"parts": [{"id": 48, "state": 10}]}}}
        )
        self.assertEqual(self.fans.get_fan_speed(FansEnum.CHAMBER), 10)

        # Legacy update comes in but should be ignored now.
        self.fans.print_update({"big_fan2_speed": "5"})
        self.assertEqual(self.fans.get_fan_speed(FansEnum.CHAMBER), 10)

    def test_h2c_fan_speed_reporting_scenario(self):
        # Test the exact scenario from the H2C bug report:
        # Chamber fan set to 10%, legacy reports raw "2" (which rounds to 20%),
        # but airduct.parts shows accurate 10%.
        self.fans.print_update(
            {"big_fan2_speed": "2", "big_fan1_speed": "11", "cooling_fan_speed": "15"}
        )

        # Initially, before any airduct data, we get the legacy percentages
        self.assertEqual(
            self.fans.get_fan_speed(FansEnum.CHAMBER), 20
        )  # legacy: raw 2 -> 20%
        self.assertEqual(
            self.fans.get_fan_speed(FansEnum.AUXILIARY), 80
        )  # legacy: raw 11 -> 80%
        self.assertEqual(
            self.fans.get_fan_speed(FansEnum.PART_COOLING), 100
        )  # legacy: raw 15 -> 100%

        # Now the printer sends accurate airduct data
        self.fans.print_update(
            {
                "device": {
                    "airduct": {
                        "parts": [
                            {
                                "func": 0,
                                "id": 16,
                                "range": 6553600,
                                "state": 100,
                                "tar_state": 100,
                            },
                            {
                                "func": 1,
                                "id": 32,
                                "range": 6553600,
                                "state": 70,
                                "tar_state": 70,
                            },
                            {
                                "func": 2,
                                "id": 48,
                                "range": 6553600,
                                "state": 10,
                                "tar_state": 10,
                            },
                        ]
                    }
                }
            }
        )

        # Now we get the accurate percentages from airduct
        self.assertEqual(self.fans.get_fan_speed(FansEnum.CHAMBER), 10)
        self.assertEqual(self.fans.get_fan_speed(FansEnum.AUXILIARY), 70)
        self.assertEqual(self.fans.get_fan_speed(FansEnum.PART_COOLING), 100)


class TestModelNameMatching(unittest.TestCase):
    """Locating the 3mf when the model name contains characters that cannot appear in a file name."""

    def setUp(self):
        self.client = MagicMock()
        self.print_job = PrintJob(self.client)

    def remote(self, path, modified_hour=12):
        return RemoteMediaFile(
            name=path.rsplit("/", 1)[-1],
            path=path,
            size=954727,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=datetime(2026, 9, 21, modified_hour, 0, tzinfo=UTC),
        )

    def test_encode_illegal_filename_chars(self):
        self.assertEqual(
            encode_illegal_filename_chars("Hase / Osterhase"), "Hase 2f Osterhase"
        )
        self.assertEqual(
            encode_illegal_filename_chars("Bracket 10/12mm"), "Bracket 102f12mm"
        )
        self.assertEqual(
            encode_illegal_filename_chars('A|B:C*D?E"F<G>H\\I'),
            "A7cB3aC2aD3fE22F3cG3eH5cI",
        )
        self.assertEqual(encode_illegal_filename_chars("dragon"), "dragon")

    def test_name_with_slash_yields_encoded_candidates_and_no_truncated_ones(self):
        self.print_job._subtask_name = "Bracket 10/12mm"
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"

        candidates = self.print_job._model_filenames_to_try()

        self.assertIn("Bracket 102f12mm.3mf", candidates)
        self.assertIn("Bracket 102f12mm.gcode.3mf", candidates)
        self.assertIn("/data/Metadata/plate_1.gcode.3mf", candidates)
        self.assertFalse(
            any("Bracket 10/12mm" in candidate for candidate in candidates)
        )
        self.assertNotIn("12mm.3mf", candidates)

    def test_name_with_other_illegal_chars_keeps_the_raw_spelling_too(self):
        self.print_job._subtask_name = "Why?"
        self.print_job.gcode_file = ""

        candidates = self.print_job._model_filenames_to_try()

        self.assertEqual(
            candidates, ["Why?.3mf", "Why?.gcode.3mf", "Why3f.3mf", "Why3f.gcode.3mf"]
        )

    def test_plain_name_candidates_are_unchanged(self):
        self.print_job._subtask_name = "dragon"
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"

        candidates = self.print_job._model_filenames_to_try()

        self.assertEqual(
            candidates,
            [
                "dragon.3mf",
                "dragon.gcode.3mf",
                "/data/Metadata/plate_1.gcode.3mf",
                "/data/Metadata/plate_1.gcode.gcode.3mf",
            ],
        )

    def test_selects_the_printers_encoded_file_for_a_name_with_a_slash(self):
        self.print_job._subtask_name = "Hase / Osterhase"
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"
        remote_files = [
            self.remote("/cache/Other Model.gcode.3mf"),
            self.remote(
                "/cache/ Osterhase.gcode.3mf"
            ),  # what the truncated basename used to match
            self.remote("/cache/Hase 2f Osterhase.gcode.3mf"),
        ]

        selected = self.print_job._select_model_files(
            remote_files, self.print_job._model_filenames_to_try()
        )

        self.assertEqual(
            [file.path for file in selected], ["/cache/Hase 2f Osterhase.gcode.3mf"]
        )

    def test_falls_back_to_a_pattern_match_for_an_unexpected_substitution(self):
        self.print_job._subtask_name = "Bracket 10/12mm"
        self.print_job.gcode_file = ""
        remote_files = [
            self.remote("/cache/Bracket 10mm.gcode.3mf"),
            self.remote("/cache/Bracket 10_12mm.gcode.3mf"),
            self.remote("/cache/Bracket 10-12mm v2.gcode.3mf"),
        ]

        selected = self.print_job._select_model_files(
            remote_files, self.print_job._model_filenames_to_try()
        )

        self.assertEqual(
            [file.path for file in selected], ["/cache/Bracket 10_12mm.gcode.3mf"]
        )

    def test_plain_name_fallback_tolerates_case_but_not_extra_text(self):
        # FAT file names are case insensitive; a longer name is a different model.
        self.print_job._subtask_name = "dragon"
        self.print_job.gcode_file = ""
        remote_files = [
            self.remote("/cache/dragons.gcode.3mf"),
            self.remote("/cache/Dragon.gcode.3mf"),
        ]

        selected = self.print_job._select_model_files(
            remote_files, self.print_job._model_filenames_to_try()
        )

        self.assertEqual([file.path for file in selected], ["/cache/Dragon.gcode.3mf"])

    def test_fallback_tolerates_underscores_for_spaces(self):
        # A file copied by hand is often spelled with underscores where the title has spaces.
        self.print_job._subtask_name = "PUMPKIN GHOST CLICKER"
        self.print_job.gcode_file = ""
        remote_files = [
            self.remote("/PUMPKIN_GHOST_CLICKER_v2.gcode.3mf"),
            self.remote("/PUMPKIN_GHOST_CLICKER.gcode.3mf"),
        ]

        selected = self.print_job._select_model_files(
            remote_files, self.print_job._model_filenames_to_try()
        )

        self.assertEqual(
            [file.path for file in selected], ["/PUMPKIN_GHOST_CLICKER.gcode.3mf"]
        )

    def remote_aged(self, path, age):
        return RemoteMediaFile(
            name=path.rsplit("/", 1)[-1],
            path=path,
            size=1486368,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=datetime.now(UTC) - age,
        )

    def use_cloud_print_names(self):
        # Observed on an H2D: a cloud print of a MakerWorld profile, which the printer saved
        # under the model's name instead.
        self.print_job._subtask_name = (
            '2.8" CYD (ESP32-2432S028R) - Original Bezel / 45°'
        )
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"

    def test_cloud_print_saved_under_the_model_name_picks_the_recent_file(self):
        self.use_cloud_print_names()
        model = "/CYD_Desk_Buddy_for_Bambu_Lab_Home_Assistant.gcode.3mf"
        remote_files = [
            self.remote_aged("/cache/Older_Print.gcode.3mf", timedelta(days=60)),
            self.remote_aged("/Yesterdays_Print.gcode.3mf", timedelta(hours=30)),
            self.remote_aged(model, timedelta(minutes=2)),
        ]

        selected = self.print_job._select_model_files(
            remote_files, self.print_job._model_filenames_to_try()
        )

        self.assertEqual([file.path for file in selected], [model])

    def test_cloud_print_does_not_pick_a_file_that_is_old(self):
        self.use_cloud_print_names()
        remote_files = [
            self.remote_aged("/Last_Week.gcode.3mf", timedelta(days=7)),
            self.remote_aged("/cache/Hours_Ago.gcode.3mf", timedelta(hours=13)),
        ]

        selected = self.print_job._select_model_files(
            remote_files, self.print_job._model_filenames_to_try()
        )

        self.assertEqual(selected, [])

    def test_cloud_print_recent_guess_ignores_files_without_a_date(self):
        self.use_cloud_print_names()
        undated = RemoteMediaFile(
            name="Undated.gcode.3mf",
            path="/Undated.gcode.3mf",
            size=1,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
        )

        selected = self.print_job._select_model_files(
            [undated], self.print_job._model_filenames_to_try()
        )

        self.assertEqual(selected, [])

    def test_cloud_print_recent_guess_is_skipped_when_the_cover_is_loaded(self):
        self.use_cloud_print_names()
        remote_files = [self.remote_aged("/Model.gcode.3mf", timedelta(minutes=2))]

        selected = self.print_job._select_model_files(
            remote_files,
            self.print_job._model_filenames_to_try(),
            allow_newest_fallback=False,
        )

        self.assertEqual(selected, [])

    def test_fallback_matches_a_studio_copy_where_the_slash_was_deleted_between_spaces(
        self,
    ):
        # Bambu Studio deletes "/" and collapses the surrounding whitespace into one "_".
        # Measured on an H2C: "Mini Hase / Osterhase" saved to the card as "Mini_Hase_Osterhase".
        self.print_job._subtask_name = "Mini Hase / Osterhase"
        self.print_job.gcode_file = ""
        remote_files = [self.remote("/Mini_Hase_Osterhase.gcode.3mf")]

        selected = self.print_job._select_model_files(
            remote_files, self.print_job._model_filenames_to_try()
        )

        self.assertEqual(
            [file.path for file in selected], ["/Mini_Hase_Osterhase.gcode.3mf"]
        )

    def test_fallback_does_not_let_an_illegal_character_stand_for_arbitrary_text(self):
        # A wrong match reports another job's weight, which is worse than no match.
        self.print_job._subtask_name = "Part/1"
        self.print_job.gcode_file = ""
        remote_files = [self.remote("/Part_v21.gcode.3mf")]

        selected = self.print_job._select_model_files(
            remote_files, self.print_job._model_filenames_to_try()
        )

        self.assertEqual(selected, [])

    def test_fallback_accepts_every_observed_substitution_for_a_slash(self):
        # The printer's hex code, an underscore, or the character deleted outright.
        self.print_job._subtask_name = "Mini Hase / Osterhase"
        self.print_job.gcode_file = ""
        for on_disk in (
            "Mini Hase 2f Osterhase",
            "Mini_Hase_2f_Osterhase",
            "Mini_Hase_Osterhase",
            "mini hase osterhase",
        ):
            with self.subTest(on_disk=on_disk):
                remote_files = [self.remote(f"/{on_disk}.gcode.3mf")]
                selected = self.print_job._select_model_files(
                    remote_files, self.print_job._model_filenames_to_try()
                )
                self.assertEqual(
                    [file.path for file in selected], [f"/{on_disk}.gcode.3mf"]
                )

    def test_xml_character_references_in_the_task_name_are_decoded(self):
        # The firmware copies a 3mf title into the task name verbatim, references included.
        self.print_job._subtask_name = "Tom &amp; Jerry &lt;3"
        self.print_job.gcode_file = ""
        remote_files = [self.remote("/cache/Tom & Jerry 3c3.gcode.3mf")]

        candidates = self.print_job._model_filenames_to_try()
        selected = self.print_job._select_model_files(remote_files, candidates)

        self.assertIn("Tom & Jerry 3c3.gcode.3mf", candidates)
        self.assertEqual(
            [file.path for file in selected], ["/cache/Tom & Jerry 3c3.gcode.3mf"]
        )


class TestModelTitleMatching(unittest.TestCase):
    """A print started from the printer's file list reports the 3mf Title as its task name.
    The Title search only reads 3mf files already in the print cache."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.client = MagicMock()
        self.client.cache_path = self.tmp.name
        self.client.model_download_enabled = True
        self.print_job = PrintJob(self.client)
        self.source = MagicMock()
        self.source.name = Ftps990MediaSource.name
        self.print_job._download_model_file_from_remote = MagicMock(
            side_effect=AssertionError("the Title search must not download")
        )

    def tearDown(self):
        self.tmp.cleanup()

    def find(self, *remote_files):
        self.print_job._collect_remote_files = MagicMock(
            return_value=list(remote_files)
        )
        return self.print_job._find_cached_model_by_title([self.source])

    def write_3mf(self, path, title, plates=(1,), gcode="; gcode"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with ZipFile(path, "w") as archive:
            archive.writestr(
                "3D/3dmodel.model",
                '<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter">\n'
                f' <metadata name="Title">{title}</metadata>\n</model>\n',
            )
            archive.writestr(
                "Metadata/slice_info.config",
                '<config><plate><metadata key="index" value="1" />'
                '<metadata key="weight" value="12.34" /></plate></config>',
            )
            for plate in plates:
                archive.writestr(f"Metadata/plate_{plate}.gcode", gcode)
        return path

    def remote(self, path, modified_hour, title=None, plates=(1,), gcode="; gcode"):
        """A printer file; with a title, its 3mf is also put in the print cache."""
        size = 0
        local = None
        if title is not None:
            local = self.write_3mf(
                os.path.join(self.tmp.name, "staging", path.lstrip("/")),
                title,
                plates,
                gcode,
            )
            size = os.path.getsize(local)
        remote_file = RemoteMediaFile(
            name=path.rsplit("/", 1)[-1],
            path=path,
            size=size or 1000,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=datetime(2026, 11, 30, modified_hour, 0, tzinfo=UTC),
        )
        if local is None:
            return remote_file, None
        cached = self.print_job._model_cache_paths(remote_file)[0]
        cached.parent.mkdir(parents=True, exist_ok=True)
        os.replace(local, cached)
        return remote_file, str(cached)

    def test_model_title_reads_and_decodes_the_title(self):
        path = self.write_3mf(os.path.join(self.tmp.name, "a.3mf"), "Tom &amp; Jerry")
        self.assertEqual(model_title(path), "Tom & Jerry")

    def test_gcode_checksums_cover_the_plate_or_every_plate(self):
        path = self.write_3mf(os.path.join(self.tmp.name, "a.3mf"), "A", (1, 12))
        self.assertEqual(len(model_gcode_checksums(path, "1")), 1)
        self.assertEqual(len(model_gcode_checksums(path, "")), 2)
        self.assertFalse(model_gcode_checksums(path, "2"))

    def test_finds_the_cached_model_by_title_when_no_file_name_matches(self):
        other, _ = self.remote("/Other.gcode.3mf", 14, title="Something else")
        wanted, wanted_path = self.remote(
            "/BaumNapf_-_Normal_-_11cm.gcode.3mf", 12, title="Eck Baumnapf"
        )
        self.print_job._subtask_name = "Eck Baumnapf"
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"

        self.assertEqual(wanted_path, self.find(other, wanted))
        self.print_job._download_model_file_from_remote.assert_not_called()

    def test_picks_the_file_that_holds_the_printing_plate(self):
        newer, _ = self.remote(
            "/Drawer_A.gcode.3mf", 14, title="Storage unit", plates=(1,)
        )
        older, older_path = self.remote(
            "/Drawer_B.gcode.3mf", 12, title="Storage unit", plates=(1, 3)
        )
        self.print_job._subtask_name = "Storage unit"
        self.print_job.gcode_file = "/data/Metadata/plate_3.gcode"

        self.assertEqual(older_path, self.find(newer, older))

    def test_ignores_a_file_without_the_printing_plate(self):
        remote_file, _ = self.remote("/Drawer_A.gcode.3mf", 14, title="Storage unit")
        self.print_job._subtask_name = "Storage unit"
        self.print_job.gcode_file = "/data/Metadata/plate_3.gcode"

        self.assertIsNone(self.find(remote_file))

    def test_does_not_guess_between_different_files_with_the_same_title(self):
        first, _ = self.remote("/A.gcode.3mf", 14, title="Bracket", gcode="; 12 g")
        second, _ = self.remote("/B.gcode.3mf", 12, title="Bracket", gcode="; 48 g")
        self.print_job._subtask_name = "Bracket"
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"

        self.assertIsNone(self.find(first, second))

    def test_accepts_copies_of_the_same_print(self):
        newer, newer_path = self.remote("/A.gcode.3mf", 14, title="Bracket")
        older, _ = self.remote("/B.gcode.3mf", 12, title="Bracket")
        self.print_job._subtask_name = "Bracket"
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"

        self.assertEqual(newer_path, self.find(older, newer, newer))

    def test_skips_printer_files_that_are_not_cached(self):
        uncached, _ = self.remote("/Eck.gcode.3mf", 14)
        self.print_job._subtask_name = "Eck Baumnapf"
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"

        self.assertIsNone(self.find(uncached))
        self.print_job._download_model_file_from_remote.assert_not_called()

    def test_does_nothing_when_the_print_cache_is_off(self):
        remote_file, _ = self.remote("/Eck.gcode.3mf", 14, title="Eck Baumnapf")
        self.client.model_download_enabled = False
        self.print_job._subtask_name = "Eck Baumnapf"

        self.assertIsNone(self.find(remote_file))
        self.print_job._collect_remote_files.assert_not_called()

    def test_does_not_guess_when_a_file_name_matches(self):
        # The named file is the job; it just couldn't be downloaded.
        named, _ = self.remote("/Bracket.gcode.3mf", 14)
        other, _ = self.remote("/Other.gcode.3mf", 12, title="Bracket")
        self.print_job._subtask_name = "Bracket"
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"

        self.assertIsNone(self.find(named, other))

    def test_returns_none_when_no_title_matches(self):
        remote_file, _ = self.remote("/Other.gcode.3mf", 14, title="Something else")
        self.print_job._subtask_name = "Eck Baumnapf"
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"

        self.assertIsNone(self.find(remote_file))

    def run_worker(self, direct_metadata):
        """Run the download worker with no file name match; returns the order of the lookups."""
        self.client._device.supports_feature.return_value = False
        job = self.print_job
        order = []

        def step(name, result):
            return MagicMock(side_effect=lambda *a, **k: order.append(name) or result)

        job._remote_media_sources = MagicMock(return_value=[self.source])
        job._close_remote_media_sources = MagicMock()
        job._try_active_cover_from_printer = MagicMock(return_value=True)
        job.prune_print_history_files = MagicMock()
        job._attempt_remote_model_download = step("name", None)
        job._attempt_direct_metadata_download = step("direct", direct_metadata)
        job._find_cached_model_by_title = step("title", None)
        job._try_active_metadata_from_printer = step("active", False)
        with patch("pybambu.models.time.sleep"):
            job._async_download_task_data_from_printer_worker()
        return order

    def test_title_is_only_tried_after_every_file_name_lookup(self):
        # The job's own file can take a while to show up on the printer.
        self.assertEqual(
            self.run_worker(direct_metadata=False),
            ["name"] * 12 + ["direct", "title", "active"],
        )

    def test_title_is_not_tried_when_the_printer_gave_the_metadata(self):
        self.assertEqual(
            self.run_worker(direct_metadata=True), ["name"] * 12 + ["direct"]
        )

    def test_worker_loads_the_weight_from_the_title_match(self):
        self.client._device.supports_feature.return_value = True
        job = self.print_job
        remote_file, _ = self.remote("/Eck.gcode.3mf", 12, title="Eck Baumnapf")
        job._subtask_name = "Eck Baumnapf"
        job.gcode_file = "/data/Metadata/plate_1.gcode"
        job.plate_idx = 1
        job._remote_media_sources = MagicMock(return_value=[self.source])
        job._close_remote_media_sources = MagicMock()
        job._collect_remote_files = MagicMock(return_value=[remote_file])
        job._try_active_cover_from_printer = MagicMock(return_value=True)
        job._attempt_direct_metadata_download = MagicMock(return_value=False)
        job.prune_print_history_files = MagicMock()

        self.assertTrue(job._async_download_task_data_from_printer_worker())
        self.assertEqual(job.print_weight, 12.34)
