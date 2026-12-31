"""Tests for the print cache entry states and the cache usage calculation.

A print cache entry is enumerated off its {name}.manifest, which carries the
entry's state:

- placeholder: the manifest alone stands in for the printer's copy, with no
  record of the entry behind it. It occupies no size, and a file that would
  fit the cache rules is still downloaded.
- minimal: the metadata sidecars are cached; the 3mf is never downloaded
  automatically.
- full: metadata is eligible for caching and any downloaded 3mf is on disk.
  A manifest recording no state is a full entry, whether or not its 3mf has
  landed.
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
from pybambu.model_cache_file import CACHE_STATE_FIELD as STATE
from pybambu.model_cache_file import CACHE_STATE_FULL as FULL
from pybambu.model_cache_file import CACHE_STATE_MINIMAL as MINIMAL
from pybambu.model_cache_file import CACHE_STATE_PLACEHOLDER as PLACEHOLDER
from pybambu.model_cache_file import CachedModelFile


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


class CacheStateTestBase(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        self.client = MagicMock()
        self.client.cache_path = str(self.cache_path)
        self.client._test_mode = False
        self.client._print_cache_count = 10
        self.client._print_cache_max_mb = 0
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

    def write_manifest(
        self, stem, size=100, state=None, model_name=None, effective_time=None
    ):
        """One {stem}.manifest: the cache's enumeration point for one entry."""
        recorded = {"version": 1, "model_size": size}
        if model_name is not None:
            recorded["model_name"] = model_name
        if state is not None:
            recorded[STATE] = state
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


class TestManifestState(CacheStateTestBase):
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
        self.assertEqual(entry.state, FULL)

    def test_a_manifest_with_no_state_is_full(self):
        manifest = self.write_manifest("job", size=500)

        self.assertEqual(CachedModelFile(manifest).state, FULL)

    def test_each_recorded_state_is_read_back(self):
        for state in (PLACEHOLDER, MINIMAL, FULL):
            manifest = self.write_manifest(f"job_{state}", state=state)

            self.assertEqual(CachedModelFile(manifest).state, state)

    def test_an_unknown_state_reads_as_full(self):
        manifest = self.write_manifest("job", size=500, state="mysterious")

        self.assertEqual(CachedModelFile(manifest).state, FULL)


class TestCacheUsage(CacheStateTestBase):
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

    def test_a_minimal_entry_counts_only_what_is_on_disk(self):
        """A minimal entry keeps its metadata but its 3mf is never downloaded,
        so its recorded size takes no part: only its sidecars on disk count."""
        self.write_manifest("job", size=5000, state=MINIMAL)
        (self.cache_dir / "5000-job.png").write_bytes(b"y" * 100)

        self.assertEqual(self.usage(), 100)

    def test_a_placeholder_manifest_contributes_nothing(self):
        self.write_manifest("job", size=5000, state=PLACEHOLDER)

        self.assertEqual(self.usage(), 0)

    def test_a_placeholder_contributes_nothing(self):
        self.write_manifest("job", size=5000, state=PLACEHOLDER)

        self.assertEqual(self.usage(), 0)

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

    def test_states_are_summed_across_entries(self):
        self.write_model("landed", size=100)
        self.write_manifest("landed", size=100)
        self.write_manifest("reserved", size=200)
        self.write_manifest("minimal", size=5000, state=MINIMAL)
        self.write_manifest("gone", size=7000, state=PLACEHOLDER)
        self.write_manifest("placeholder", size=7500, state=PLACEHOLDER)
        self.write_manifest("held", size=8000, effective_time=3000)

        expected = 100
        self.assertEqual(self.usage(), expected)


class TestAutomaticModelDownloadState(CacheStateTestBase):
    def model(self):
        return make_model("job.3mf", size=100)

    def test_placeholder_and_minimal_download_work_differs(self):
        model = self.model()
        for state, needed in ((PLACEHOLDER, True), (MINIMAL, False)):
            with self.subTest(state=state):
                manifest = self.write_manifest(f"job_{state}", size=100, state=state)
                entry = CachedModelFile(manifest)
                entry.record_remote(model)

                self.assertEqual(entry.model_download_needed(), needed)

    def test_a_full_missing_entry_needs_a_download(self):
        model = self.model()
        manifest = self.write_manifest("job_full", size=100)
        entry = CachedModelFile(manifest)
        entry.record_remote(model)

        self.assertTrue(entry.model_download_needed())

    def test_a_correctly_sized_model_does_not_need_a_download(self):
        model = self.model()
        model_path = self.write_model("job", size=100)
        manifest = self.write_manifest("job", size=100)

        entry = CachedModelFile(manifest)
        entry.record_remote(model)

        self.assertEqual(entry.cached_model_path(), model_path)
        self.assertFalse(entry.model_download_needed())

    def test_a_wrongly_sized_model_needs_replacement(self):
        manifest = self.write_manifest("job", size=100)
        (self.cache_dir / "100-job.3mf").write_bytes(b"x" * 50)
        entry = CachedModelFile(manifest)
        entry.record_remote(self.model())

        self.assertTrue(entry.model_download_needed())


class TestEntryEnumeration(CacheStateTestBase):
    def test_manifests_and_orphan_3mfs_are_all_enumerated(self):
        self.write_manifest("reserved", size=100)
        self.write_model("landed", size=100)
        self.write_manifest("landed", size=100)

        states = dict(
            (entry.manifest_path.name, entry.state)
            for entry in CachedModelFile.list_from_directory(self.cache_dir)
        )

        self.assertEqual(
            states, {"100-reserved.manifest": FULL, "100-landed.manifest": FULL}
        )

    def test_a_3mf_without_a_manifest_is_a_full_entry(self):
        self.write_model("legacy", size=100)

        entries = CachedModelFile.list_from_directory(self.cache_dir)

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].state, FULL)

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


class TestPruneWithStates(CacheStateTestBase):
    def test_revert_to_placeholder_removes_the_model_and_metadata(self):
        model_path = self.write_model("job", size=100)
        manifest = self.write_manifest("job", size=100)
        thumbnail = self.cache_dir / "100-job.png"
        thumbnail.write_bytes(b"metadata")

        CachedModelFile(model_path).revert_to_placeholder()

        self.assertFalse(model_path.exists())
        self.assertTrue(manifest.exists())
        self.assertFalse(thumbnail.exists())
        self.assertEqual(CachedModelFile(manifest).state, PLACEHOLDER)
        self.assertEqual(CachedModelFile(manifest).cache_size_bytes(), 0)

    def test_pending_metadata_entries_beyond_count_become_placeholders(self):
        landed = self.write_model("landed", size=100, mtime=2000)
        self.write_manifest("landed", size=100)
        pending = [
            self.write_manifest(f"pending_{index}", size=100) for index in range(6)
        ]
        for index, path in enumerate(pending):
            os.utime(path, (1000 + index, 1000 + index))

        self.cache._prune_print_history(keep=1)

        self.assertTrue(landed.exists())
        self.assertTrue(all(path.exists() for path in pending))
        self.assertTrue(
            all(CachedModelFile(path).state == PLACEHOLDER for path in pending)
        )

    def test_effective_time_protects_a_recently_used_entry(self):
        self.client._print_cache_count = 1
        self.write_model("held", size=100, mtime=1000)
        self.write_manifest("held", size=100, effective_time=3000)
        self.write_model("newest", size=100, mtime=2000)
        self.write_manifest("newest", size=100, effective_time=2000)

        self.cache._prune_print_history(keep=1)

        self.assertTrue((self.cache_dir / "100-held.3mf").exists())
        self.assertFalse((self.cache_dir / "100-newest.3mf").exists())

    def test_placeholder_entries_are_never_pruned_and_take_no_slot(self):
        self.client._print_cache_count = 1
        self.write_model("kept", size=100, mtime=2000)
        self.write_manifest("kept", size=100)
        gone = self.write_manifest("gone", size=100, state=PLACEHOLDER)
        os.utime(gone, (1000, 1000))

        self.cache._prune_print_history(keep=1)

        self.assertTrue((self.cache_dir / "100-kept.3mf").exists())
        self.assertTrue(gone.exists())

    def test_an_unlanded_entry_beyond_count_becomes_placeholder(self):
        self.write_model("kept", size=100, mtime=2000)
        self.write_manifest("kept", size=100)
        self.write_manifest("reserved", size=9000)
        (self.cache_dir / "9000-reserved.png").write_bytes(b"x")
        os.utime(self.cache_dir / "9000-reserved.manifest", (1000, 1000))
        os.utime(self.cache_dir / "9000-reserved.png", (1000, 1000))

        self.cache._prune_print_history(keep=1)

        self.assertFalse((self.cache_dir / "9000-reserved.png").exists())
        stand_in = self.cache_dir / "9000-reserved.manifest"
        self.assertTrue(stand_in.exists())
        self.assertEqual(CachedModelFile(stand_in).state, PLACEHOLDER)

    def test_the_size_limit_ignores_an_unlanded_3mf(self):
        self.client._print_cache_max_mb = 1
        newest = self.write_model("newest", size=100, mtime=2000)
        self.write_manifest("newest", size=100)
        self.write_manifest("reserved", size=1024 * 1024)
        os.utime(self.cache_dir / "1048576-reserved.manifest", (1500, 1500))

        self.cache._prune_print_history(keep=10, max_bytes=1024 * 1024)

        self.assertTrue(newest.exists(), "the newest entry is never removed")
        self.assertEqual(
            CachedModelFile(self.cache_dir / "1048576-reserved.manifest").state,
            FULL,
        )

    def test_the_size_limit_can_remove_an_old_downloaded_entry(self):
        self.client._print_cache_max_mb = 1
        held = self.write_model("held", size=100, mtime=1000)
        self.write_manifest("held", size=100, effective_time=3000)
        self.write_model("newest", size=100, mtime=2000)
        self.write_manifest("newest", size=100)

        self.cache._prune_print_history(keep=10, max_bytes=100)

        self.assertTrue(held.exists())
        self.assertFalse((self.cache_dir / "100-newest.3mf").exists())
        self.assertEqual(
            CachedModelFile(self.cache_dir / "100-newest.manifest").state,
            PLACEHOLDER,
        )


if __name__ == "__main__":
    unittest.main()
