import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import Ftps990MediaSource, RemoteMediaFile
from pybambu.model_cache import ModelCache


@unittest.skip("active-print remote matching was removed")
class TestModelSelectionForRepeatedTaskName(unittest.TestCase):
    """A new print can share its task name with an older job still on the printer (#2176)."""

    def setUp(self):
        # The selection logic lives on ModelCache; its PrintJob-facing accessors are all it
        # needs here, so a stand-in is enough.
        self.print_job = MagicMock()
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = ""
        self.print_job.plate_idx = None
        self.cache = ModelCache(self.print_job)
        self.print_job._client._device.print_job = self.print_job

    def remote(self, path, modified, size=1000):
        return RemoteMediaFile(
            name=path.rsplit("/", 1)[-1],
            path=path,
            size=size,
            media_type="model",
            source=Ftps990MediaSource.name,
            storage="external",
            modified=modified,
        )

    def test_the_file_the_printer_reports_is_tried_first(self):
        self.print_job._subtask_name = "Kostka"
        self.print_job.gcode_file = "Kostka.gcode.3mf"

        candidates = self.cache._model_filenames_to_try()

        self.assertEqual(candidates[0], "Kostka.gcode.3mf")
        self.assertEqual(len(candidates), len(set(candidates)))

    def test_a_non_3mf_gcode_file_stays_a_last_resort(self):
        self.print_job._subtask_name = "dragon"
        self.print_job.gcode_file = "/data/Metadata/plate_1.gcode"

        self.assertEqual(self.cache._model_filenames_to_try()[0], "dragon.3mf")


class TestCachedModelSearch(unittest.TestCase):
    """The active print is matched against the local print cache by file name alone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.print_job = MagicMock()
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = ""
        self.cache = ModelCache(self.print_job)
        self.print_job._client._device.print_job = self.print_job
        self.cache._client.cache_path = self.tmp.name
        self.cache_dir = Path(self.tmp.name) / "prints"
        self.cache_dir.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def cached(self, name, age_seconds=0):
        path = self.cache_dir / name
        path.write_bytes(b"3mf")
        mtime = time.time() - age_seconds
        os.utime(path, (mtime, mtime))
        return str(path)

    def test_matches_the_task_name(self):
        self.print_job._subtask_name = "Kostka"
        self.cached("Kostka.gcode.3mf")

        self.assertTrue(self.cache._find_cached_model("1").endswith("Kostka.gcode.3mf"))

    def test_strips_the_size_prefix_the_cache_adds(self):
        self.print_job._subtask_name = "Kostka"
        self.cached("1234-Kostka.gcode.3mf")

        self.assertTrue(self.cache._find_cached_model("1").endswith("Kostka.gcode.3mf"))

    def test_matches_the_3mf_the_printer_reports(self):
        self.print_job.gcode_file = "Kostka.gcode.3mf"
        self.cached("1234-Kostka.gcode.3mf")

        self.assertTrue(self.cache._find_cached_model("1").endswith("Kostka.gcode.3mf"))

    def test_newer_cache_file_with_the_task_name_wins(self):
        self.print_job._subtask_name = "Kostka"
        self.cached("Kostka.gcode.3mf", age_seconds=86400)
        newer = self.cached("1234-Kostka.gcode.3mf", age_seconds=10)

        self.assertEqual(newer, self.cache._find_cached_model("1"))

    def test_no_match_returns_none(self):
        self.print_job._subtask_name = "Kostka"
        self.cached("Something else.gcode.3mf")

        self.assertIsNone(self.cache._find_cached_model("1"))

    def test_nothing_to_match_returns_none(self):
        self.assertIsNone(self.cache._find_cached_model("1"))

    def test_touches_the_matched_file(self):
        self.print_job._subtask_name = "Kostka"
        match = self.cached("Kostka.gcode.3mf", age_seconds=86400)

        self.cache._find_cached_model("1")

        self.assertGreater(os.path.getmtime(match), time.time() - 60)

    def test_match_keeps_only_the_selected_model_s_extracted_gcode(self):
        """Once a new print is matched, the previous print's extracted gcode is deleted."""
        self.print_job._subtask_name = "Kostka"
        self.cached("Kostka.gcode.3mf")
        self.cached("Older.gcode.3mf")
        keep = self.cache_dir / "Kostka.gcode.plate.1.gcode"
        keep.write_bytes(b"new")
        stale = self.cache_dir / "Older.gcode.plate.1.gcode"
        stale.write_bytes(b"old")

        self.cache._find_cached_model("1")

        self.assertTrue(keep.exists())
        self.assertFalse(stale.exists())

    def test_no_match_leaves_extracted_gcodes_alone(self):
        self.print_job._subtask_name = "Kostka"
        self.cached("Older.gcode.3mf")
        stale = self.cache_dir / "Older.gcode.3mf.gcode"
        stale.write_bytes(b"old")

        self.assertIsNone(self.cache._find_cached_model("1"))

        self.assertTrue(stale.exists())
