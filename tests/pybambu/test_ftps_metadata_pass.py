"""Tests for the ftps990 metadata pass: the manifest it records and the
plate-independent cover it copies from one of the staged plate images."""

import io
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock
from zipfile import ZipFile

from pybambu.media_sources import Ftps990MediaSource, RemoteMediaFile
from pybambu.model_cache import ModelCache
from pybambu.model_cache_file import CachedModelFile

PRINTER_TIME = datetime(2026, 9, 21, 22, 40, tzinfo=UTC)
PRINTER_TS = PRINTER_TIME.timestamp()


def remote_model():
    return RemoteMediaFile(
        name="job.3mf",
        path="/job.3mf",
        size=1000,
        media_type="model",
        source="ftps990",
        storage="external",
        modified=PRINTER_TIME,
    )


def make_archive(entries):
    """The bytes of a 3mf holding the named entries, as the FTPS pass sees
    them on the wire."""
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as handle:
        for name, content in entries.items():
            handle.writestr(name, content)
    return buffer.getvalue()


class TestFtpsMetadataPass(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        self.client = MagicMock()
        self.client.cache_path = str(self.cache_path)
        print_job = MagicMock()
        print_job._client = self.client
        self.cache = ModelCache(print_job)
        self.cache_dir = self.cache_path / "prints" / "cache"
        self.cache_dir.mkdir(parents=True)

    def tearDown(self):
        self._temp_dir.cleanup()

    def run_pass(self, entries, cover=b"", **pass_options):
        """Run the ftps metadata pass with a source whose download feeds the
        archive through the streaming reader, like the FTPS source does."""
        remote_file = remote_model()
        entry = CachedModelFile.from_remote(self.cache_dir, remote_file)
        if cover:
            (self.cache_dir / "1000-job.png").write_bytes(cover)
        data = make_archive(entries)
        # spec'd so the pass's isinstance check passes.
        source = MagicMock(spec=Ftps990MediaSource)

        def download(remote, local_path, progress_callback=None, streaming_reader=None):
            self.reader = streaming_reader
            streaming_reader.feed(data)
            streaming_reader.feed(None)
            return remote.size

        source.download_file.side_effect = download
        landed = self.cache._ftps_metadata_pass(
            remote_file, source, entry, **pass_options
        )
        return landed, entry

    def test_a_staged_plate_image_becomes_the_cover_stamped_to_the_3mf(self):
        """The manifest points at a staged plate image without making a copy."""
        landed, entry = self.run_pass(
            {
                "Metadata/plate_1.png": b"one",
                "Metadata/plate_2.png": b"two",
                "Metadata/plate_1_small.png": b"small",
                "Metadata/plate_1.gcode": b"gcode",
                "Metadata/slice_info.config": b"<config />",
            }
        )

        self.assertTrue(landed)
        cover = self.cache_dir / "1000-job.plate.1.png"
        self.assertTrue(cover.is_file())
        self.assertEqual(cover.read_bytes(), b"one")
        # The manifest records the printer's copy, path and time, and the
        # metadata-complete flag goes in last.
        recorded = json.loads((self.cache_dir / "1000-job.manifest").read_text())
        self.assertEqual(recorded["model_size"], 1000)
        self.assertEqual(recorded["remote_path"], "/job.3mf")
        self.assertEqual(recorded["metadata_complete"], True)
        self.assertEqual(recorded["thumbnail_path"], cover.name)
        # The cover and the staged sidecars are stamped to the printer's time.
        self.assertAlmostEqual(cover.stat().st_mtime, PRINTER_TS, delta=1)
        self.assertAlmostEqual(
            (self.cache_dir / "1000-job.plate.1.png").stat().st_mtime,
            PRINTER_TS,
            delta=1,
        )
        # The cover belongs to the entry: it is in entry_paths, so the stamp
        # and the size accounting see it.
        self.assertIn(cover, entry.entry_paths)
        self.assertFalse((self.cache_dir / "1000-job.png").exists())

    def test_an_existing_legacy_cover_is_not_used_as_the_thumbnail(self):
        """A legacy copied cover remains untouched but is not newly selected."""
        landed, entry = self.run_pass(
            {"Metadata/plate_1.png": b"one", "Metadata/plate_1.gcode": b"gcode"},
            cover=b"original",
        )

        self.assertTrue(landed)
        self.assertEqual((self.cache_dir / "1000-job.png").read_bytes(), b"original")
        self.assertEqual(
            json.loads(entry.manifest_path.read_text())["thumbnail_path"],
            "1000-job.plate.1.png",
        )

    def test_ftps_uses_the_same_metadata_names_as_tcp6000(self):
        entries = {
            "Metadata/plate_1.png": b"image",
            "Metadata/plate_1.json": b"{}",
            "Metadata/pick_1.png": b"pick",
            "Metadata/plate_1.gcode.md5": b"md5",
            "Metadata/project_settings.config": (
                b'{\n  "filaments": [\n    {"id": "1"}\n  ]\n}\n'
            ),
            "Metadata/slice_info.config": b"<config />",
            "3D/3dmodel.model": b"<model />",
        }

        self.run_pass(entries)

        for name in (
            "1000-job.plate.1.png",
            "1000-job.plate.1.json",
            "1000-job.pick.1.png",
            "1000-job.plate.1.gcode.md5",
            "1000-job.project_settings.config",
            "1000-job.slice_info.config",
            "1000-job.3dmodel.model",
        ):
            self.assertTrue((self.cache_dir / name).is_file(), name)
        self.assertEqual(
            (self.cache_dir / "1000-job.3dmodel.model").read_bytes(), b"<model />"
        )
        self.assertEqual(
            (self.cache_dir / "1000-job.project_settings.config").read_bytes(),
            b'{"filaments": [{"id": "1"}]}',
        )
        self.assertFalse((self.cache_dir / "3D").exists())

    def test_older_archive_does_not_keep_slice_info(self):
        self.run_pass(
            {
                "Metadata/plate_1.png": b"image",
                "Metadata/slice_info.config": b"<config />",
                "Metadata/plate_1.gcode": b"gcode",
            },
            include_slice_info=False,
        )

        self.assertTrue((self.cache_dir / "1000-job.plate.1.png").is_file())
        self.assertFalse((self.cache_dir / "1000-job.slice_info.config").exists())
        self.assertFalse((self.cache_dir / "1000-job.plate.1.gcode").exists())
        self.assertTrue(self.reader.stop_at_gcode)

    def test_gcode_is_kept_only_when_requested(self):
        self.run_pass(
            {
                "Metadata/plate_1.png": b"image",
                "Metadata/plate_1.gcode": b"gcode",
                "Metadata/plate_2.gcode": b"other",
            },
            include_gcode=True,
        )

        self.assertEqual(
            (self.cache_dir / "1000-job.plate.1.gcode").read_bytes(), b"gcode"
        )
        self.assertEqual(
            (self.cache_dir / "1000-job.plate.2.gcode").read_bytes(),
            b"other",
        )
        self.assertFalse(self.reader.stop_at_gcode)


if __name__ == "__main__":
    unittest.main()
