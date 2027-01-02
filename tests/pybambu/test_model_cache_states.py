"""Tests for the print cache usage calculation.

A print cache entry is enumerated off its {name}.manifest. The manifest
records the entry's metadata, and whether the 3mf has landed is read off the
file's presence on disk.
"""

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import RemoteMediaFile
from pybambu.model_cache import ModelCache
from pybambu.model_cache_file import CachedModelFile, CachedTimelapseFile


def make_model(name, size=100, modified_epoch=None):
    return RemoteMediaFile(
        name=name,
        path=f"/{name}",
        size=size,
        media_type="model",
        source="tcp6000",
        storage="emmc",
        modified=(
            datetime.fromtimestamp(modified_epoch, tz=UTC)
            if modified_epoch is not None
            else None
        ),
    )


class CacheUsageTestBase(unittest.TestCase):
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

    def write_manifest(self, stem, size=100, model_name=None, effective_time=None):
        """One {stem}.manifest: the cache's enumeration point for one entry."""
        recorded = {
            "version": 1,
            "model_size": size,
            "model_modified": 1000,
            "thumbnail_path": f"{size}-{stem}.png",
        }
        if model_name is not None:
            recorded["model_name"] = model_name
        if effective_time is not None:
            recorded["effective_time"] = effective_time
        path = self.cache_dir / f"{size}-{stem}.manifest"
        path.write_text(json.dumps(recorded))
        return path

    def write_model(self, stem, size=100, mtime=None):
        """A landed 3mf under the cache's {size}- prefixed name."""
        path = self.cache_dir / f"{size}-{stem}.3mf"
        path.write_bytes(b"x" * size)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def usage(self):
        return sum(
            entry.cache_size_bytes()
            for entry in CachedModelFile.list_from_directory(self.cache_dir)
        )


class TestManifestMetadata(CacheUsageTestBase):
    def test_remote_modified_time_initializes_effective_time_once(self):
        manifest = self.write_manifest("job", size=100)
        entry = CachedModelFile(manifest)
        entry.record_remote(make_model("job.3mf", modified_epoch=1000))
        entry.record_remote(make_model("job.3mf", modified_epoch=2000))

        self.assertEqual(entry.printer_modified, 2000)
        self.assertEqual(entry.effective_time, 1000)

    def test_mark_effective_now_updates_effective_time_without_file_times(self):
        manifest = self.write_manifest("job", size=100, effective_time=1000)
        entry = CachedModelFile(manifest)
        before = manifest.stat().st_mtime

        entry.mark_effective_now()

        self.assertGreater(entry.effective_time, before)


class TestCacheUsage(CacheUsageTestBase):
    def test_a_full_entry_counts_its_files_on_disk(self):
        """A landed 3mf is counted at its recorded size plus its sidecars, the
        manifest itself included."""
        self.write_model("job", size=500)
        self.write_manifest("job", size=500)
        (self.cache_dir / "500-job.png").write_bytes(b"y" * 200)
        expected = 500 + 200

        self.assertEqual(self.usage(), expected)

    def test_an_unlanded_3mf_does_not_count_its_recorded_size(self):
        self.write_manifest("job", size=500)

        self.assertEqual(self.usage(), 0)

    def test_a_reserved_entry_counts_only_its_local_sidecars(self):
        self.write_manifest("reserved", size=900)
        (self.cache_dir / "900-reserved.png").write_bytes(b"y" * 100)

        self.assertEqual(self.usage(), 100)

    def test_an_entry_with_only_a_manifest_counts_nothing(self):
        """The recorded 3mf size takes no part until the file lands: only
        what is on disk counts."""
        self.write_manifest("job", size=5000)
        (self.cache_dir / "5000-job.png").write_bytes(b"y" * 100)

        self.assertEqual(self.usage(), 100)

    def test_a_downloaded_entry_counts_its_3mf_and_sidecars(self):
        model_path = self.write_model("held", size=400)
        self.write_manifest("held", size=400)
        (self.cache_dir / "400-held.png").write_bytes(b"x" * 100)

        entry = CachedModelFile(model_path)
        self.assertEqual(entry.cache_size_bytes(), 500)
        self.assertEqual(self.usage(), 500)
        self.assertTrue(model_path.exists())

    def test_a_bare_3mf_without_a_manifest_counts_its_recorded_none(self):
        """An older cache the integration has not written manifests for: the
        3mf on disk is the entry, with no recorded 3mf size of its own - only
        the file itself counts."""
        self.write_model("legacy", size=300)

        self.assertEqual(self.usage(), 300)

    def test_usage_is_summed_across_entries(self):
        self.write_model("landed", size=100)
        self.write_manifest("landed", size=100)
        self.write_manifest("reserved", size=200)
        self.write_manifest("metadata_only", size=5000)
        self.write_manifest("gone", size=7000)
        self.write_manifest("held", size=8000, effective_time=3000)

        expected = 100
        self.assertEqual(self.usage(), expected)


class TestEntryEnumeration(CacheUsageTestBase):
    def test_manifests_and_orphan_3mfs_are_all_enumerated(self):
        self.write_manifest("reserved", size=100)
        self.write_model("landed", size=100)
        self.write_manifest("landed", size=100)

        names = [
            entry.manifest_path.name
            for entry in CachedModelFile.list_from_directory(self.cache_dir)
        ]

        self.assertEqual(
            sorted(names), ["100-landed.manifest", "100-reserved.manifest"]
        )

    def test_a_3mf_without_a_manifest_is_one_entry(self):
        self.write_model("legacy", size=100)

        entries = CachedModelFile.list_from_directory(self.cache_dir)

        self.assertEqual(len(entries), 1)

    def test_a_landed_3mf_is_not_double_counted_as_an_orphan(self):
        """The landed 3mf and its manifest share the same size-prefixed base
        name. It is one entry, not two."""
        self.write_model("landed", size=100)
        self.write_manifest("landed", size=100)

        entries = CachedModelFile.list_from_directory(self.cache_dir)

        self.assertEqual(
            [entry.manifest_path.name for entry in entries], ["100-landed.manifest"]
        )

    def test_an_empty_cache_enumerates_nothing(self):
        self.assertEqual(CachedModelFile.list_from_directory(self.cache_dir), [])

    def test_corrupt_model_manifest_is_deleted(self):
        manifest = self.cache_dir / "job.manifest"
        manifest.write_text("{invalid")

        self.assertEqual(CachedModelFile.list_from_directory(self.cache_dir), [])
        self.assertFalse(manifest.exists())


class TestTimelapseEnumeration(CacheUsageTestBase):
    def test_corrupt_manifest_is_logged_and_ignored(self):
        manifest = self.cache_dir / "video.manifest"
        manifest.write_text("{invalid")

        entries = CachedTimelapseFile.list_from_directory(self.cache_dir)

        self.assertEqual(entries, [])
        self.assertFalse(manifest.exists())

    def test_legacy_model_name_is_migrated_to_video_name(self):
        manifest = self.cache_dir / "video.manifest"
        manifest.write_text(
            json.dumps(
                {
                    "model_name": "legacy.mp4",
                    "remote_path": "/video.mp4",
                    "model_size": 5,
                    "model_modified": 1000,
                }
            )
        )
        os.utime(manifest, (999, 999))

        entries = CachedTimelapseFile.list_from_directory(self.cache_dir)

        self.assertEqual(entries[0].remote_filename, "video.mp4")
        recorded = json.loads(manifest.read_text())
        self.assertEqual(recorded["remote_path"], "/video.mp4")
        self.assertNotIn("video_name", recorded)
        self.assertNotIn("model_name", recorded)
        self.assertEqual(manifest.stat().st_mtime, 1000)

    def test_new_timelapse_manifest_uses_remote_path(self):
        remote = RemoteMediaFile(
            name="video.mp4",
            path="/video.mp4",
            size=5,
            media_type="timelapse",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(1000, tz=UTC),
        )
        video = self.cache_dir / "video.mp4"

        CachedTimelapseFile(video, remote)

        recorded = json.loads((self.cache_dir / "video.manifest").read_text())
        self.assertEqual(recorded["remote_path"], "/video.mp4")
        self.assertNotIn("video_name", recorded)
        self.assertNotIn("model_name", recorded)


if __name__ == "__main__":
    unittest.main()
