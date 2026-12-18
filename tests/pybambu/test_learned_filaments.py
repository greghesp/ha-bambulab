import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock
from zipfile import ZipFile

from pybambu.learned_filaments import (
    LearnedFilamentStore,
    get_learned_filament_store,
    parse_project_settings,
)
from pybambu.media_sources import Tcp6000MediaSource
from pybambu.models import AMSTray, ExternalSpool, PrintJob, SlicerSettings
from pybambu.utils import get_filament_name


def _project_settings(**overrides) -> bytes:
    settings = {
        "filament_ids": ["P9816594", "GFA00"],
        "filament_settings_id": [
            "ELEGOO PLA Black @Bambu Lab P1S 0.6 nozzle",
            "Bambu PLA Basic @BBL P1S",
        ],
        "filament_type": ["PLA", "PLA"],
        "filament_vendor": ["ELEGOO", "Bambu Lab"],
        "filament_density": ["1.24", "1.26"],
        "nozzle_temperature_range_high": ["240", "230"],
        "nozzle_temperature_range_low": ["190", "190"],
    }
    settings.update(overrides)
    return json.dumps(settings).encode("utf-8")


class TestParseProjectSettings(unittest.TestCase):
    def test_extracts_only_custom_filaments(self):
        result = parse_project_settings(_project_settings())

        self.assertEqual(list(result), ["P9816594"])
        info = result["P9816594"]
        self.assertEqual(info.name, "ELEGOO PLA Black")
        self.assertEqual(info.filament_vendor, "ELEGOO")
        self.assertEqual(info.filament_type, "PLA")
        self.assertAlmostEqual(info.filament_density, 1.24)
        self.assertEqual(info.nozzle_temperature_range_high, 240)
        self.assertEqual(info.nozzle_temperature_range_low, 190)

    def test_short_or_missing_arrays_do_not_raise(self):
        result = parse_project_settings(
            _project_settings(
                filament_ids=["P1", "P2"],
                filament_settings_id=["Only One @X"],
                filament_vendor=None,
                filament_density=["not-a-number"],
            )
        )
        self.assertEqual(result["P1"].name, "Only One")
        self.assertEqual(result["P1"].filament_vendor, "")
        self.assertEqual(result["P1"].filament_density, 0)
        # No settings name means nothing useful to show: skip it.
        self.assertNotIn("P2", result)

    def test_invalid_payload_returns_empty(self):
        self.assertEqual(parse_project_settings(b"not json"), {})
        self.assertEqual(parse_project_settings(b"[1, 2]"), {})
        self.assertEqual(parse_project_settings(b""), {})


class TestLearnedFilamentStore(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._dir.name, "sub", "filaments.json")

    def tearDown(self):
        self._dir.cleanup()

    def test_learn_persists_and_reloads(self):
        store = LearnedFilamentStore(self.path)
        self.assertTrue(store.learn_from_project_settings(_project_settings()))

        reloaded = LearnedFilamentStore(self.path)
        self.assertEqual(reloaded.filaments["P9816594"].name, "ELEGOO PLA Black")

    def test_construction_defers_reading_the_file(self):
        first = LearnedFilamentStore(self.path)
        first.learn_from_project_settings(_project_settings())

        store = LearnedFilamentStore(self.path)
        # Learn another entry after `store` was constructed. Had the constructor
        # read the file, load() would have nothing new to pick up and this entry
        # would be missing.
        first.learn_from_project_settings(
            _project_settings(
                filament_ids=["P1111111"], filament_settings_id=["Other @X"]
            )
        )
        store.load()
        self.assertEqual(set(store.filaments), {"P9816594", "P1111111"})

        # Loading again is a no-op and must not re-read the file.
        os.unlink(self.path)
        store.load()
        self.assertEqual(set(store.filaments), {"P9816594", "P1111111"})

    def test_relearning_same_data_does_not_rewrite(self):
        store = LearnedFilamentStore(self.path)
        store.learn_from_project_settings(_project_settings())
        mtime = os.stat(self.path).st_mtime_ns
        self.assertFalse(store.learn_from_project_settings(_project_settings()))
        self.assertEqual(os.stat(self.path).st_mtime_ns, mtime)

    def test_rename_updates_entry(self):
        store = LearnedFilamentStore(self.path)
        store.learn_from_project_settings(_project_settings())
        renamed = _project_settings(
            filament_settings_id=["ELEGOO PLA Matte Black @P1S", "x"]
        )
        self.assertTrue(store.learn_from_project_settings(renamed))
        self.assertEqual(store.filaments["P9816594"].name, "ELEGOO PLA Matte Black")

    def test_merges_entries_written_by_another_store(self):
        first = LearnedFilamentStore(self.path)
        second = LearnedFilamentStore(self.path)
        first.learn_from_project_settings(_project_settings())
        second.learn_from_project_settings(
            _project_settings(
                filament_ids=["P1111111"], filament_settings_id=["Other @X"]
            )
        )

        reloaded = LearnedFilamentStore(self.path)
        self.assertEqual(set(reloaded.filaments), {"P9816594", "P1111111"})

    def test_corrupt_file_is_ignored(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{broken")
        store = LearnedFilamentStore(self.path)
        self.assertEqual(store.filaments, {})
        self.assertTrue(store.learn_from_project_settings(_project_settings()))

    def test_memory_only_store_without_path(self):
        store = LearnedFilamentStore(None)
        self.assertTrue(store.learn_from_project_settings(_project_settings()))
        self.assertIn("P9816594", store.filaments)

    def test_shared_store_per_path(self):
        self.assertIs(
            get_learned_filament_store(self.path), get_learned_filament_store(self.path)
        )
        self.assertIsNot(
            get_learned_filament_store(None), get_learned_filament_store(None)
        )

    def test_learn_from_3mf(self):
        buf = io.BytesIO()
        with ZipFile(buf, "w") as archive:
            archive.writestr("Metadata/project_settings.config", _project_settings())
        buf.seek(0)
        store = LearnedFilamentStore(None)
        with ZipFile(buf) as archive:
            self.assertTrue(store.learn_from_3mf(archive))
        self.assertIn("P9816594", store.filaments)

    def test_learn_from_3mf_without_settings(self):
        buf = io.BytesIO()
        with ZipFile(buf, "w") as archive:
            archive.writestr("Metadata/slice_info.config", "<config/>")
        buf.seek(0)
        with ZipFile(buf) as archive:
            self.assertFalse(LearnedFilamentStore(None).learn_from_3mf(archive))


class _FakeCloud:
    auth_token = ""


class _FakeClient:
    def __init__(self, path):
        self.bambu_cloud = _FakeCloud()
        self.custom_filament_store_path = path


class TestSlicerSettingsUsesLearnedFilaments(unittest.TestCase):
    def test_learned_filament_names_resolve_in_lan_mode(self):
        settings = SlicerSettings(_FakeClient(None))
        settings.learned.learn_from_project_settings(_project_settings())
        settings.update()  # LAN mode: no cloud token, must not drop learned entries

        self.assertEqual(
            get_filament_name("P9816594", settings.filaments), "ELEGOO PLA Black"
        )

    def test_cloud_entries_take_precedence(self):
        settings = SlicerSettings(_FakeClient(None))
        settings.learned.learn_from_project_settings(_project_settings())
        settings._load_custom_filaments(
            {
                "filament": {
                    "private": [
                        {
                            "name": "Cloud Name @X",
                            "filament_id": "P9816594",
                            "filament_vendor": "ELEGOO",
                            "filament_type": "PLA",
                            "nozzle_temperature": [190, 240],
                        }
                    ]
                }
            }
        )
        self.assertEqual(settings.filaments["P9816594"].name, "Cloud Name")


class _Listener:
    def __init__(self):
        self.calls = []

    def on_learned(self, filament_ids):
        self.calls.append(filament_ids)


class TestStoreListeners(unittest.TestCase):
    def test_listener_gets_only_the_changed_ids(self):
        store = LearnedFilamentStore(None)
        listener = _Listener()
        store.add_listener(listener.on_learned)

        store.learn_from_project_settings(_project_settings())
        store.learn_from_project_settings(_project_settings())  # nothing new
        store.learn_from_project_settings(
            _project_settings(
                filament_ids=["P1111111"], filament_settings_id=["Other @X"]
            )
        )

        self.assertEqual(listener.calls, [{"P9816594"}, {"P1111111"}])

    def test_a_dropped_listener_is_not_kept_alive(self):
        store = LearnedFilamentStore(None)
        listener = _Listener()
        store.add_listener(listener.on_learned)
        del listener

        self.assertTrue(store.learn_from_project_settings(_project_settings()))

    def test_a_failing_listener_does_not_stop_learning(self):
        store = LearnedFilamentStore(None)

        class _Broken:
            def on_learned(self, _ids):
                raise RuntimeError("boom")

        broken = _Broken()
        store.add_listener(broken.on_learned)

        self.assertTrue(store.learn_from_project_settings(_project_settings()))
        self.assertIn("P9816594", store.filaments)


def _printer(store_path):
    """A client with real SlicerSettings and a device holding one AMS."""
    client = MagicMock()
    client.custom_filament_store_path = store_path
    client.slicer_settings = SlicerSettings(client)
    client._device.external_spool = []
    client._device.ams.data = {}
    return client


def _loaded_tray(client, idx, tray_type="PLA"):
    tray = AMSTray(client)
    tray.print_update(
        {"id": "0", "state": 11, "tray_info_idx": idx, "tray_type": tray_type}
    )
    return tray


class TestLoadedTraysAreRenamed(unittest.TestCase):
    """A tray already showing its type gets the name as soon as it is learned."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._dir.name, "filaments.json")

    def tearDown(self):
        self._dir.cleanup()

    def test_ams_tray_is_renamed_and_an_update_is_sent(self):
        client = _printer(None)
        tray = _loaded_tray(client, "P9816594")
        unrelated = _loaded_tray(client, "P0000000")
        client._device.ams.data = {0: MagicMock(tray=[tray, unrelated, None, None])}
        self.assertEqual(tray.name, "PLA")

        client.slicer_settings.learned.learn_from_project_settings(_project_settings())

        self.assertEqual(tray.name, "ELEGOO PLA Black")
        self.assertEqual(unrelated.name, "PLA")
        client.callback.assert_called_with("event_printer_data_update")

    def test_trays_on_other_printers_sharing_the_store_are_renamed(self):
        first = _printer(self.path)
        second = _printer(self.path)
        spool = ExternalSpool(client=second, index=0)
        spool.print_update(
            {"vt_tray": {"id": "254", "tray_info_idx": "P9816594", "tray_type": "PLA"}}
        )
        second._device.external_spool = [spool]
        self.assertEqual(spool.name, "PLA")

        first.slicer_settings.learned.learn_from_project_settings(_project_settings())

        self.assertEqual(spool.name, "ELEGOO PLA Black")
        second.callback.assert_called_with("event_printer_data_update")

    def test_no_update_when_no_tray_uses_the_filament(self):
        client = _printer(None)

        client.slicer_settings.learned.learn_from_project_settings(_project_settings())

        client.callback.assert_not_called()


class TestLearnsFromActiveMetadataOverTcp6000(unittest.TestCase):
    """P2S/X1/H2 keep the running job's Metadata on a RAM drive only TCP 6000 can read."""

    def _download(self, remote_files):
        def download(_source, remote_file, local_path, progress_callback=None):
            if remote_file.path not in remote_files:
                raise FileNotFoundError(remote_file.path)
            Path(local_path).parent.mkdir(parents=True, exist_ok=True)
            Path(local_path).write_bytes(remote_files[remote_file.path])
            return len(remote_files[remote_file.path])

        return download

    def _run(self, remote_files):
        client = MagicMock()
        print_job = PrintJob(client)
        print_job.gcode_file = "/data/Metadata/plate_1.gcode"
        print_job.plate_idx = 1
        print_job.ams_mapping = []
        source = MagicMock()
        source.name = Tcp6000MediaSource.name
        with tempfile.TemporaryDirectory() as temp_dir:
            client.cache_path = temp_dir
            print_job._download_remote_file_atomic = MagicMock(
                side_effect=self._download(remote_files)
            )
            result = print_job._try_active_metadata_from_printer([source])
        return client, print_job, result

    def test_project_settings_are_learned(self):
        client, _, result = self._run(
            {
                "/data/Metadata/slice_info.config": b'<config><plate><metadata key="index" value="1" /></plate></config>',
                "/data/Metadata/project_settings.config": _project_settings(),
            }
        )

        self.assertTrue(result)
        client.slicer_settings.learned.learn_from_project_settings.assert_called_once_with(
            _project_settings()
        )

    def test_a_learning_failure_does_not_stop_the_metadata(self):
        client = MagicMock()
        client.slicer_settings.learned.learn_from_project_settings.side_effect = (
            RuntimeError("boom")
        )
        remote_files = {
            "/data/Metadata/slice_info.config": b'<config><plate><metadata key="index" value="1" />'
            b'<metadata key="weight" value="12.5" /></plate></config>',
            "/data/Metadata/project_settings.config": _project_settings(),
        }
        print_job = PrintJob(client)
        print_job.gcode_file = "/data/Metadata/plate_1.gcode"
        print_job.plate_idx = 1
        print_job.ams_mapping = []
        source = MagicMock()
        source.name = Tcp6000MediaSource.name
        with tempfile.TemporaryDirectory() as temp_dir:
            client.cache_path = temp_dir
            print_job._download_remote_file_atomic = MagicMock(
                side_effect=self._download(remote_files)
            )
            self.assertTrue(print_job._try_active_metadata_from_printer([source]))

        self.assertEqual(print_job.print_weight, 12.5)

    def test_missing_project_settings_still_loads_the_metadata(self):
        client, print_job, result = self._run(
            {
                "/data/Metadata/slice_info.config": b'<config><plate><metadata key="index" value="1" />'
                b'<metadata key="weight" value="7.5" /></plate></config>',
            }
        )

        self.assertTrue(result)
        self.assertEqual(print_job.print_weight, 7.5)
        client.slicer_settings.learned.learn_from_project_settings.assert_not_called()


if __name__ == "__main__":
    unittest.main()
