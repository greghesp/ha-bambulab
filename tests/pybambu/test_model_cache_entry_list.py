"""Tests for the maintained print cache entry list: its initial population
from the manifest files on disk, and its reconciliation against the printer's
file listing on each refresh pass.

ModelCache holds one CachedModelFile per entry, populated once from the
manifest files on disk and kept up to date from then on - reconciled against
the printer's listing so a file the printer gained gets a starting entry and
an entry whose printer file is gone is deleted completely and dropped. The
list persists call to call instead of being rebuilt from scratch."""

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from pybambu.media_sources import RemoteMediaFile
from pybambu.model_cache import ModelCache
from pybambu.model_cache_file import CachedModelFile


def make_model(name, size=100):
    filename = name if name.endswith(".3mf") else f"{name}.3mf"
    return RemoteMediaFile(
        name=filename,
        path=f"/{filename}",
        size=size,
        media_type="model",
        source="tcp6000",
        storage="emmc",
        modified=datetime.fromtimestamp(1000, tz=UTC),
    )


class EntryListTestBase(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        self.client = MagicMock()
        self.client.cache_path = str(self.cache_path)
        self.client._test_mode = False
        self.client.model_download_enabled = True
        self.client.callback = MagicMock()
        print_job = MagicMock()
        print_job._client = self.client
        self.cache = ModelCache(print_job)
        self.client._device.print_job = print_job
        self.cache_dir = self.cache_path / "prints" / "cache"
        self.cache_dir.mkdir(parents=True)

    def tearDown(self):
        self._temp_dir.cleanup()

    def write_manifest(self, stem, size=100, mtime=None):
        """One {stem}.manifest: the cache's enumeration point for one entry."""
        path = self.cache_dir / f"{size}-{stem}.manifest"
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "model_size": size,
                    "model_modified": mtime or 1000,
                    "thumbnail_path": f"{size}-{stem}.png",
                }
            )
        )
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def write_model(self, stem, size=100, mtime=None):
        """A landed 3mf under the cache's {size}-prefixed name."""
        path = self.cache_dir / f"{size}-{stem}.3mf"
        path.write_bytes(b"x" * size)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path


class TestInitialPopulation(EntryListTestBase):
    def test_the_list_is_populated_from_the_manifests_on_disk(self):
        """The first look at the list finds one entry per manifest on disk."""
        self.write_manifest("reserved", size=100)
        self.write_model("landed", size=200)
        self.write_manifest("landed", size=200)

        entries = self.cache._model_entries

        self.assertEqual(
            sorted(entry.base_name for entry in entries),
            ["100-reserved", "200-landed"],
        )

    def test_a_3mf_without_a_manifest_is_its_own_entry(self):
        self.write_model("legacy", size=300)

        entries = self.cache._model_entries

        self.assertEqual([entry.base_name for entry in entries], ["300-legacy"])
        self.assertEqual(entries[0].model_size, 300)
        self.assertTrue(entries[0].manifest_path.is_file())

    def test_a_legacy_3mf_gets_its_missing_sidecars_extracted(self):
        path = self.cache_dir / "300-legacy.3mf"
        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/plate_1.png", b"cover")
        path.write_bytes(buffer.getvalue())

        entry = self.cache._model_entries[0]

        self.assertTrue(entry.manifest_path.is_file())
        self.assertTrue((self.cache_dir / "300-legacy.slice_info.config").is_file())
        self.assertTrue((self.cache_dir / "300-legacy.plate.1.png").is_file())

    def test_the_list_is_ordered_newest_first(self):
        self.write_model("old", size=100, mtime=1000)
        self.write_model("new", size=200, mtime=2000)

        entries = self.cache._model_entries

        self.assertEqual([entry.base_name for entry in entries], ["200-new", "100-old"])

    def test_a_manifest_with_no_sidecars_or_3mf_still_populates(self):
        self.write_manifest("orphan", size=100, mtime=1500)

        entries = self.cache._model_entries

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].base_name, "100-orphan")

    def test_undated_manifest_is_rebuilt_from_local_model(self):
        model = self.write_model("job", size=100, mtime=1500)
        sidecar = self.cache_dir / "100-job.plate.1.png"
        sidecar.write_bytes(b"cover")
        manifest = self.cache_dir / "100-job.manifest"
        manifest.write_text(
            json.dumps(
                {
                    "model_name": "job.3mf",
                    "model_size": 100,
                    "remote_path": "/job.3mf",
                }
            )
        )

        entries = CachedModelFile.list_from_directory(self.cache_dir)

        self.assertEqual([entry.model_path for entry in entries], [model])
        self.assertTrue(manifest.is_file())
        self.assertTrue(sidecar.is_file())
        recorded = json.loads(manifest.read_text())
        self.assertNotIn("remote_path", recorded)
        self.assertEqual(recorded["model_modified"], 1500)

    def test_a_manifest_directory_is_reported_and_not_silently_ignored(self):
        manifest = self.cache_dir / "invalid.manifest"
        manifest.mkdir()

        with patch("pybambu.model_cache_file.LOGGER") as logger:
            self.assertEqual(
                CachedModelFile.list_from_directory(self.cache_dir),
                [],
            )

        logger.error.assert_called_once_with(
            "Ignoring cache manifest that is not a file: %s", manifest
        )

    def test_manifest_and_model_paths_create_the_same_entry(self):
        model = self.write_model("same", size=100)
        manifest = self.write_manifest("same", size=100)

        from_model = CachedModelFile(model)
        from_manifest = CachedModelFile(manifest)

        self.assertEqual(from_model.model_path, from_manifest.model_path)
        self.assertEqual(from_model.manifest_path, from_manifest.manifest_path)
        self.assertEqual(from_model.base_name, from_manifest.base_name)

    def test_a_missing_cache_directory_populates_nothing(self):
        """A cache whose directory did not exist yet stays unpopulated, so a
        later look finds its files."""
        os.rmdir(self.cache_dir)
        os.rmdir(self.cache_path / "prints")

        self.assertEqual(self.cache._model_entries, [])

        self.cache_dir.mkdir(parents=True)
        self.write_manifest("late", size=100)
        self.assertEqual(
            [entry.base_name for entry in self.cache._model_entries], ["100-late"]
        )

    def test_the_static_method_reads_a_plain_directory(self):
        """list_from_directory populates from manifests and bare 3mfs alike,
        newest first."""
        self.write_manifest("old", size=100, mtime=1000)
        self.write_model("new", size=200, mtime=2000)

        entries = CachedModelFile.list_from_directory(self.cache_dir)

        self.assertEqual([entry.base_name for entry in entries], ["200-new", "100-old"])
        self.assertTrue(all(entry.manifest_path.is_file() for entry in entries))


class TestReconciliationWithPrinter(EntryListTestBase):
    def test_preferred_storage_wins_duplicate_local_model_path(self):
        old_external = RemoteMediaFile(
            name="job.3mf",
            path="/mnt/sdcard/job.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="sdcard",
            modified=datetime.fromtimestamp(1000, tz=UTC),
        )
        newer_other = RemoteMediaFile(
            name="job.3mf",
            path="/cache/job.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(3000, tz=UTC),
        )

        self.cache._refresh_model_entries_from_printer([newer_other, old_external])

        self.assertEqual(len(self.cache._model_entries), 1)
        self.assertEqual(
            self.cache._model_entries[0].remote_file().path, old_external.path
        )

    def test_newest_file_wins_within_preferred_storage_paths(self):
        old_usb = RemoteMediaFile(
            name="job.3mf",
            path="/media/usb0/job.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="usb",
            modified=datetime.fromtimestamp(1000, tz=UTC),
        )
        newer_sdcard = RemoteMediaFile(
            name="job.3mf",
            path="/mnt/sdcard/job.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="sdcard",
            modified=datetime.fromtimestamp(3000, tz=UTC),
        )

        self.cache._refresh_model_entries_from_printer([old_usb, newer_sdcard])

        self.assertEqual(
            self.cache._model_entries[0].remote_file().path, newer_sdcard.path
        )

    def test_a_printer_file_gains_a_starting_entry(self):
        """A file the printer lists and the cache holds no entry for gets its
        starting entry from the manifest the passes have written for it."""
        self.write_manifest("reserved", size=100)

        self.cache._refresh_model_entries_from_printer(
            [make_model("reserved", size=100)]
        )

        self.assertEqual(
            [entry.base_name for entry in self.cache._model_entries], ["100-reserved"]
        )

    def test_a_printer_file_with_nothing_written_gets_one_from_its_name(self):
        """No manifest, no 3mf: the printer's file still gets a starting entry,
        named off the listing."""
        self.cache._refresh_model_entries_from_printer([make_model("fresh", size=100)])

        self.assertEqual(
            [entry.base_name for entry in self.cache._model_entries], ["100-fresh"]
        )

    def test_an_entry_whose_printer_file_is_gone_is_deleted_completely(self):
        """The rest of the cache's copy goes with the entry - the manifest
        removed with it - and nothing is left behind."""
        kept_manifest = self.write_manifest("kept", size=100)
        self.write_manifest("dropped", size=200)
        self.write_model("dropped", size=200)

        self.cache._refresh_model_entries_from_printer([make_model("kept", size=100)])

        self.assertEqual(
            [entry.base_name for entry in self.cache._model_entries], ["100-kept"]
        )
        self.assertTrue(kept_manifest.exists())
        self.assertFalse((self.cache_dir / "200-dropped.manifest").exists())
        self.assertFalse((self.cache_dir / "200-dropped.3mf").exists())

    def test_an_unlisted_entry_takes_its_sidecars_with_it(self):
        self.write_manifest("dropped", size=100)
        (self.cache_dir / "100-dropped.png").write_bytes(b"x")

        self.cache._refresh_model_entries_from_printer([])

        self.assertEqual(self.cache._model_entries, [])
        self.assertEqual(list(self.cache_dir.iterdir()), [])

    def test_a_listed_entry_keeps_its_files(self):
        self.write_model("kept", size=100, mtime=1000)

        self.cache._refresh_model_entries_from_printer([make_model("kept", size=100)])

        self.assertTrue((self.cache_dir / "100-kept.3mf").exists())

    def test_changed_remote_modified_time_replaces_the_cached_entry(self):
        initial = RemoteMediaFile(
            name="job.3mf",
            path="/job.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(1000, tz=UTC),
        )
        self.cache._refresh_model_entries_from_printer([initial])
        entry = self.cache._model_entries[0]
        stale_files = [
            entry.model_path,
            self.cache_dir / "100-job.plate.1.png",
            self.cache_dir / "100-job.plate.1.gcode",
            self.cache_dir / "100-job.slice_info.config",
        ]
        for path in stale_files:
            path.write_bytes(b"stale")
        recorded = entry.recorded
        recorded["metadata_complete"] = True
        recorded["assets"] = [path.name for path in stale_files]
        entry.manifest_path.write_text(json.dumps(recorded))

        changed = RemoteMediaFile(
            name="job.3mf",
            path="/job.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(2000, tz=UTC),
        )
        self.cache._refresh_model_entries_from_printer([changed])

        replacement = self.cache._model_entries[0]
        self.assertEqual(replacement.printer_modified, 2000)
        self.assertTrue(replacement.manifest_path.is_file())
        self.assertNotIn("metadata_complete", replacement.recorded)
        self.assertNotIn("assets", replacement.recorded)
        for path in stale_files:
            self.assertFalse(path.exists(), path)

    def test_a_changed_remote_size_creates_a_distinct_entry(self):
        (self.cache_dir / "job.3mf").write_bytes(b"x" * 100)
        changed = RemoteMediaFile(
            name="job.3mf",
            path="/700-job.3mf",
            size=700,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(2000, tz=UTC),
        )

        self.cache._refresh_model_entries_from_printer([changed])

        self.assertFalse((self.cache_dir / "job.3mf").exists())
        self.assertEqual(
            [entry.base_name for entry in self.cache._model_entries], ["700-job"]
        )

    def test_the_list_persists_across_calls(self):
        """The list is kept call to call, not rebuilt from scratch: the second
        call reconciles the list the first one settled on."""
        self.cache._refresh_model_entries_from_printer([make_model("fresh", size=100)])

        self.cache._refresh_model_entries_from_printer(
            [make_model("fresh", size=100), make_model("second", size=200)]
        )

        self.assertEqual(
            sorted(entry.base_name for entry in self.cache._model_entries),
            ["100-fresh", "200-second"],
        )

    def test_an_entry_kept_by_its_legacy_spelling_survives(self):
        """The listing's unprefixed spelling finds the same entry as the
        size-prefixed name the cache wrote it under."""
        self.write_model("job", size=100, mtime=1000)

        legacy = RemoteMediaFile(
            name="100-job.3mf",
            path="/100-job.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(1000, tz=UTC),
        )
        self.cache._refresh_model_entries_from_printer([legacy])

        self.assertTrue((self.cache_dir / "100-job.3mf").exists())
        self.assertEqual(
            [entry.base_name for entry in self.cache._model_entries], ["100-job"]
        )


class TestRefreshPassReconciles(EntryListTestBase):
    def test_entries_keep_printer_order_after_metadata_lands(self):
        files = [
            RemoteMediaFile(
                name=f"model_{index}.3mf",
                path=f"/model_{index}.3mf",
                size=100,
                media_type="model",
                source="tcp6000",
                storage="emmc",
                modified=datetime.fromtimestamp(modified, tz=UTC),
            )
            for index, modified in enumerate((1000, 3000, 2000))
        ]
        self.cache._refresh_model_entries_from_printer(files)
        for local_modified, entry in enumerate(self.cache._model_entries, start=1):
            sidecar = entry.model_path.with_name(f"{entry.base_name}.png")
            sidecar.write_bytes(b"metadata")
            os.utime(
                sidecar,
                (9000 - local_modified, 9000 - local_modified),
            )

        newest = self.cache._model_entries_newest_first()

        self.assertEqual(
            [entry.remote_filename for entry in newest],
            ["model_1.3mf", "model_2.3mf", "model_0.3mf"],
        )

    def test_a_refresh_pass_reconciles_the_list(self):
        """A full refresh pass leaves the maintained list settled on the
        printer's listing: files the printer gained are in, files it no
        longer holds are gone - files and entries alike."""
        self.write_manifest("dropped", size=200)
        self.cache._list_remote_models = MagicMock(
            return_value=[make_model("reserved", size=100)]
        )
        self.cache._download_model_file_from_remote = MagicMock(return_value="/ok")
        self.cache._cached_model_file = MagicMock(return_value=None)
        self.cache._remote_file_is_stable = MagicMock(return_value=True)
        source = MagicMock()
        source.name = "tcp6000"
        self.cache._remote_media_source = MagicMock(return_value=source)
        self.cache._close_remote_media_source = MagicMock()

        self.cache.refresh_print_cache()

        self.assertEqual(
            [entry.base_name for entry in self.cache._model_entries], ["100-reserved"]
        )
        self.assertFalse((self.cache_dir / "200-dropped.manifest").exists())

    def test_a_failed_listing_does_not_delete_local_entries(self):
        manifest = self.write_manifest("kept", size=100)
        source = MagicMock()
        source.name = "ftps990"
        source.list_files.side_effect = OSError("listing failed")
        self.cache._remote_media_source = MagicMock(return_value=source)
        self.client._device.supports_feature.return_value = False

        self.cache.refresh_print_cache()
        self.assertTrue(manifest.exists())
        self.assertFalse(self.cache.model_refresh_needed)


if __name__ == "__main__":
    unittest.main()
