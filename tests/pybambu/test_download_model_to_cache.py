"""Tests for ModelCache.download_model_to_cache."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import RemoteMediaFile, Tcp6000MediaSource
from pybambu.model_cache import ModelCache
from pybambu.model_cache_file import CachedModelFile


def make_model(name, size=100, path=None):
    return RemoteMediaFile(
        name=name,
        path=path or f"/{name}",
        size=size,
        media_type="model",
        source="tcp6000",
        storage="emmc",
    )


class DownloadModelToCacheTest(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        client = MagicMock()
        client.cache_path = str(self.cache_path)
        client._test_mode = False
        client._print_cache_count = 10
        client._print_cache_max_mb = 0
        client.model_download_enabled = True
        client.callback = MagicMock()
        print_job = MagicMock()
        print_job._client = client
        self.client = client
        self.cache = ModelCache(print_job)
        # Spec'd as a Tcp6000MediaSource so the metadata-only fetch's isinstance
        # check dispatches to the SUB_FILE pass, like a real TCP6000 printer.
        self.source = MagicMock(spec=Tcp6000MediaSource)
        self.source.name = "tcp6000"
        self.cache._remote_media_source = MagicMock(return_value=self.source)
        self.cache._close_remote_media_source = MagicMock()
        self.cache._list_remote_models = MagicMock(return_value=[])
        self.cache._download_model_file_from_remote = MagicMock(return_value=None)
        self.cache.prune_print_history_files = MagicMock()

    def tearDown(self):
        self._temp_dir.cleanup()

    def land(self, name="job.3mf", size=100):
        """The file the mocked download leaves on disk, as the real one would."""
        remote = make_model(name, size=size)
        model_path = CachedModelFile.from_remote(
            self.cache._print_cache_dir(), remote
        ).model_path
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(b"x" * size)

        def download(
            source,
            remote_file,
            index,
            total,
            progress_callback=None,
            entry=None,
        ):
            return str(
                (
                    entry
                    or CachedModelFile.from_remote(
                        self.cache._print_cache_dir(), remote_file
                    )
                ).model_path
            )

        self.cache._download_model_file_from_remote = MagicMock(side_effect=download)
        return model_path

    def test_fetches_the_named_file_and_updates_effective_time(self):
        model_path = self.land()
        self.cache._list_remote_models = MagicMock(
            return_value=[make_model("other.3mf"), make_model("job.3mf")]
        )

        result = self.cache.download_model_to_cache("/job.3mf")

        self.assertEqual(result, str(model_path))
        manifest = json.loads(CachedModelFile(model_path).manifest_path.read_text())
        self.assertEqual(manifest["state"], "full")
        self.assertAlmostEqual(manifest["effective_time"], time.time(), delta=2)
        self.assertNotIn("deleted", manifest)
        # A landed file updates the cache silently; nothing announces it.
        self.client.callback.assert_not_called()
        self.cache.prune_print_history_files.assert_not_called()

    def test_lifts_a_deleted_stand_in(self):
        model_path = self.land()
        stand_in = model_path.with_suffix("").with_suffix(".manifest")
        stand_in.write_text(
            json.dumps(
                {
                    "version": 1,
                    "model_size": 100,
                    "model_name": "job.3mf",
                    "state": "placeholder",
                }
            )
        )
        self.cache._list_remote_models = MagicMock(return_value=[make_model("job.3mf")])

        result = self.cache.download_model_to_cache("/job.3mf")

        self.assertEqual(result, str(model_path))
        manifest = json.loads(stand_in.read_text())
        self.assertEqual(manifest["state"], "full")
        self.assertIn("effective_time", manifest)
        self.assertNotIn("deleted", manifest)

    def test_a_downloaded_entry_is_not_exempt_from_cache_limits(self):
        model_path = self.land()
        self.cache._list_remote_models = MagicMock(return_value=[make_model("job.3mf")])
        self.cache.download_model_to_cache("/job.3mf")
        remote = make_model("job.3mf")
        entry = CachedModelFile.from_remote(self.cache._print_cache_dir(), remote)

        entry.record_remote(remote)
        entry.delete()

        manifest = json.loads(CachedModelFile(model_path).manifest_path.read_text())
        self.assertEqual(manifest["state"], "deleted")

    def test_an_unknown_path_fetches_nothing(self):
        self.cache._list_remote_models = MagicMock(return_value=[make_model("job.3mf")])

        self.assertIsNone(self.cache.download_model_to_cache("/other.3mf"))

        self.cache._download_model_file_from_remote.assert_not_called()
        self.cache.prune_print_history_files.assert_not_called()
        self.client.callback.assert_not_called()

    def test_a_refused_download_fetches_nothing_further(self):
        self.cache._list_remote_models = MagicMock(return_value=[make_model("job.3mf")])

        self.assertIsNone(self.cache.download_model_to_cache("/job.3mf"))

        self.cache._download_model_file_from_remote.assert_called_once()
        self.cache.prune_print_history_files.assert_not_called()

    def test_nothing_is_fetched_when_the_cache_is_off(self):
        self.land()
        self.client.model_download_enabled = False

        self.assertIsNone(self.cache.download_model_to_cache("/job.3mf"))

        self.cache._download_model_file_from_remote.assert_not_called()

    def test_nothing_is_fetched_without_a_media_source(self):
        self.cache._remote_media_source = MagicMock(return_value=None)

        self.assertIsNone(self.cache.download_model_to_cache("/job.3mf"))

        self.cache._download_model_file_from_remote.assert_not_called()

    def test_metadata_only_runs_the_metadata_pass_instead_of_a_download(self):
        remote = make_model("job.3mf")
        self.cache._list_remote_models = MagicMock(return_value=[remote])
        entry = CachedModelFile.from_remote(self.cache._print_cache_dir(), remote)
        self.cache._tcp6000_metadata_pass = MagicMock(return_value=(True, 2))

        result = self.cache.download_model_to_cache("/job.3mf", metadata_only=True)

        self.assertEqual(result, str(entry.model_path))
        self.cache._tcp6000_metadata_pass.assert_called_once()
        self.cache._download_model_file_from_remote.assert_not_called()
        manifest = json.loads(entry.manifest_path.read_text())
        # The metadata pass ran, but the entry is not made newer for cache
        # aging - an on-demand metadata fetch changes nothing about it.
        self.assertNotIn("effective_time", manifest)
        # Nothing announces the landed metadata; the cache updates silently.
        self.client.callback.assert_not_called()

    def test_metadata_only_reports_a_pass_that_landed_nothing(self):
        remote = make_model("job.3mf")
        self.cache._list_remote_models = MagicMock(return_value=[remote])
        self.cache._tcp6000_metadata_pass = MagicMock(return_value=(False, 1))

        self.assertIsNone(
            self.cache.download_model_to_cache("/job.3mf", metadata_only=True)
        )

        self.client.callback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
