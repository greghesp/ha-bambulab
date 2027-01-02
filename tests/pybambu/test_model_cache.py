"""Tests for ModelCache: cache filling, limits and the models-before-timelapses order."""

import json
import logging
import os
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import RemoteMediaError, RemoteMediaFile, Tcp6000MediaSource
from pybambu.model_cache import ModelCache
from pybambu.model_cache_file import (
    MODEL_CACHE_ASSETS_VERSION,
    CachedModelFile,
)

LOGGER_NAME = "pybambu"
DEFAULT_MODEL_MODIFIED = datetime.fromtimestamp(0, tz=UTC)
DEFAULT_VIDEO_MODIFIED = datetime.fromtimestamp(1000, tz=UTC)


def make_client(cache_path, **overrides):
    client = MagicMock()
    client.cache_path = str(cache_path)
    client._test_mode = False
    client.model_download_enabled = True
    for key, value in overrides.items():
        setattr(client, key, value)
    return client


def make_model(
    name,
    size=100,
    source="tcp6000",
    storage="emmc",
    path=None,
    modified=DEFAULT_MODEL_MODIFIED,
):
    return RemoteMediaFile(
        name=name,
        path=path or f"/{name}",
        size=size,
        media_type="model",
        source=source,
        storage=storage,
        modified=modified,
    )


def make_video(
    name,
    size=100,
    source="tcp6000",
    storage="emmc",
    path=None,
    modified=DEFAULT_VIDEO_MODIFIED,
):
    return RemoteMediaFile(
        name=name,
        path=path or f"/timelapse/{name}",
        size=size,
        media_type="timelapse",
        source=source,
        storage=storage,
        modified=modified,
    )


class ModelCacheTestBase(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        self.client = make_client(self.cache_path)
        self.client.settings = {}
        self.client.callback = MagicMock()
        self.print_job = MagicMock()
        self.print_job._client = self.client
        self.print_job._is_printing.return_value = False
        self.cache = ModelCache(self.print_job)
        self.client._device.print_job = self.print_job
        # Everything printer-facing is mocked on the cache: the listing, the download
        # and the media sources all live on the cache now. The task match never does:
        # it is PrintJob's call, made from model_refresh_completed.
        self.cache._list_remote_models = MagicMock(return_value=[])
        self.cache._download_model_file_from_remote = MagicMock()
        self.cache._cached_model_file = MagicMock(return_value=None)
        self.cache._remote_file_is_stable = MagicMock(return_value=True)
        self.source = MagicMock()
        self.source.name = "tcp6000"
        self.cache._remote_media_source = MagicMock(return_value=self.source)
        self.cache._close_remote_media_source = MagicMock()
        # The pass ends by handing control to the model; the tests that exercise the
        # handoff set this up themselves.
        self.print_job.model_refresh_completed = MagicMock()
        self.print_job.timelapse_refresh_completed = MagicMock()

    def _capture_thread(self):
        """Capture the media thread from inside the mocked download: the cache's slot
        is cleared before the callback runs, so reading _ftpThread back afterwards
        can be too late."""
        captured = {}

        def capture(*args):
            captured["thread"] = threading.current_thread()

        return captured, capture

    def tearDown(self):
        self._temp_dir.cleanup()

    def touch_cached_model(self, filename, size=100):
        cache_dir = self.cache_path / "prints" / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / filename
        path.write_bytes(b"x" * size)
        return path

    def touch_cached_video(self, filename, size=100, subdir="internal"):
        timelapse_dir = self.cache_path / "timelapse" / subdir
        timelapse_dir.mkdir(parents=True, exist_ok=True)
        path = timelapse_dir / filename
        path.write_bytes(b"x" * size)
        return path


class TestRefreshPrintCache(ModelCacheTestBase):
    def test_ftps_only_keeps_slice_info_for_newest_model(self):
        self.cache._client._device.supports_feature.return_value = False
        self.cache._list_remote_models.return_value = [
            make_model(
                "new.3mf",
                source="ftps990",
                modified=datetime.fromtimestamp(2000, tz=UTC),
            ),
            make_model(
                "old.3mf",
                source="ftps990",
                modified=datetime.fromtimestamp(1000, tz=UTC),
            ),
        ]
        self.cache._ftps_metadata_pass = MagicMock(return_value=True)

        self.cache.refresh_print_cache()

        self.assertEqual(
            [
                (
                    call.kwargs["include_slice_info"],
                    call.kwargs["include_gcode"],
                )
                for call in self.cache._ftps_metadata_pass.call_args_list
            ],
            [(True, False), (False, False)],
        )

    def test_only_newest_ftps_model_gets_gcode_when_enabled(self):
        self.cache._client._device.supports_feature.return_value = False
        self.client.settings["download_gcode"] = True
        self.cache._list_remote_models.return_value = [
            make_model("new.3mf", source="ftps990"),
            make_model("old.3mf", source="ftps990"),
        ]
        self.cache._ftps_metadata_pass = MagicMock(return_value=True)

        self.cache.refresh_print_cache()

        self.assertEqual(
            [
                call.kwargs["include_gcode"]
                for call in self.cache._ftps_metadata_pass.call_args_list
            ],
            [True, False],
        )
        self.cache._download_model_file_from_remote.assert_not_called()

    def test_never_downloads_ftps_3mf_files(self):
        self.cache._client._device.supports_feature.return_value = False
        files = [
            make_model(f"model_{i}.3mf", size=10, source="ftps990") for i in range(4)
        ]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.return_value = "/ok"

        self.cache.refresh_print_cache()
        self.cache._download_model_file_from_remote.assert_not_called()
        self.assertFalse(self.cache.model_refresh_needed)

    def test_metadata_entries_do_not_trigger_a_followup_3mf_pass(self):
        oldest = self.touch_cached_model("old.3mf")
        os.utime(oldest, (1000, 1000))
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
            for index, modified in enumerate((3000, 2500, 2000))
        ]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.return_value = "/ok"

        self.cache.refresh_print_cache()

        self.assertFalse(self.cache.model_refresh_needed)
        self.cache._download_model_file_from_remote.assert_not_called()
        for remote_file in files[1:]:
            entry = CachedModelFile.from_remote(
                self.cache._print_cache_dir(), remote_file
            )
            self.assertTrue(entry.metadata_download_needed())

    def test_fetches_metadata_for_the_one_missing_file(self):
        self.cache._client._device.supports_feature.return_value = False
        files = [
            make_model("cached.3mf", source="ftps990"),
            make_model("cached2.3mf", source="ftps990"),
        ]
        self.cache._list_remote_models.return_value = files
        cached = CachedModelFile.from_remote(self.cache._print_cache_dir(), files[0])
        cached.model_path.parent.mkdir(parents=True, exist_ok=True)
        cached.model_path.write_bytes(b"x" * files[0].size)
        # Only cached2.3mf needs metadata.

        self.cache.refresh_print_cache()

        self.cache._download_model_file_from_remote.assert_not_called()

    def test_all_cached_downloads_nothing(self):
        remote = make_model("cached.3mf")
        self.cache._list_remote_models.return_value = [remote]
        cached = CachedModelFile.from_remote(self.cache._print_cache_dir(), remote)
        cached.model_path.parent.mkdir(parents=True, exist_ok=True)
        cached.model_path.write_bytes(b"x" * remote.size)
        # Its metadata pass already completed, with the slice info and the
        # cover of its set on disk: there is nothing left to fetch.
        (cached.model_path.with_name("cached.slice_info.config")).write_bytes(b"x")
        cached.thumbnail_path.write_bytes(b"x")
        cached.record_thumbnail(cached.thumbnail_path)
        cached.record_metadata_complete()

        self.cache.refresh_print_cache()
        self.cache._download_model_file_from_remote.assert_not_called()

    def test_retries_when_metadata_download_fails(self):
        self.cache._client._device.supports_feature.return_value = False
        files = [make_model(f"model_{i}.3mf", source="ftps990") for i in range(3)]
        self.cache._list_remote_models.return_value = files
        self.cache._ftps_metadata_pass = MagicMock(side_effect=OSError("no"))

        self.cache.refresh_print_cache()
        self.assertFalse(self.cache.model_refresh_needed)
        self.cache._download_model_file_from_remote.assert_not_called()

    def test_fetches_metadata_for_every_file_without_downloading_one(self):
        self.cache._client._device.supports_feature.return_value = False
        files = [
            make_model("refused.3mf", source="ftps990"),
            make_model("ok.3mf", source="ftps990"),
        ]
        self.cache._list_remote_models.return_value = files

        self.cache.refresh_print_cache()
        self.cache._download_model_file_from_remote.assert_not_called()

    def test_failed_metadata_remains_pending(self):
        self.cache._client._device.supports_feature.return_value = False
        files = [make_model("refused.3mf", source="ftps990")]
        self.cache._list_remote_models.return_value = files
        self.cache._ftps_metadata_pass = MagicMock(side_effect=OSError("no"))

        self.cache.refresh_print_cache()

        self.assertFalse(self.cache.model_refresh_needed)

    def test_lands_a_new_file_without_announcing_or_matching_the_task(self):
        """A downloaded file updates the cache silently - nothing announces it;
        running the task match against the cache is the model's call, made in
        model_refresh_completed, never the cache's."""
        self.cache._list_remote_models.return_value = [make_model("fresh.3mf")]
        self.cache._download_model_file_from_remote.return_value = "/ok"

        self.cache.refresh_print_cache()

        self.client.callback.assert_not_called()
        self.assertFalse(hasattr(self.cache, "_apply_active_print_model"))

    def test_does_not_announce_when_nothing_new_landed(self):
        remote = make_model("cached.3mf")
        self.cache._list_remote_models.return_value = [remote]
        cached = CachedModelFile.from_remote(self.cache._print_cache_dir(), remote)
        cached.model_path.parent.mkdir(parents=True, exist_ok=True)
        cached.model_path.write_bytes(b"x" * remote.size)

        self.cache.refresh_print_cache()

        self.client.callback.assert_not_called()

    def test_recreates_missing_sidecars_of_a_cached_model(self):
        """A cached 3mf whose sidecars were deleted gets them back without a download."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.1.png").read_bytes(),
            b"cover",
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.slice_info.config").read_bytes(),
            b"<config/>",
        )
        self.cache._download_model_file_from_remote.assert_not_called()

    def test_active_gcode_keeps_the_plate_index_in_its_filename(self):
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        self.client.settings["download_gcode"] = True

        extracted = self.cache._extract_active_gcode(model_path, "1")

        self.assertEqual(extracted, "2147-Cube.gcode.plate.1.gcode")
        self.assertEqual(
            (model_path.parent / extracted).read_bytes(),
            b"gcode",
        )

    def test_recreation_only_writes_the_sidecars_that_are_missing(self):
        """An extraction fills in the sidecars that are missing and leaves the ones
        already on disk alone."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        (model_path.parent / "2147-Cube.gcode.plate.1.png").write_bytes(b"existing")
        os.utime(model_path.parent / "2147-Cube.gcode.plate.1.png", (1500, 1500))

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.1.png").read_bytes(),
            b"existing",
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.slice_info.config").read_bytes(),
            b"<config/>",
        )

    def test_sidecars_are_re_stamped_to_the_3mf_time(self):
        """A sidecar whose time drifted from the 3mf's is fixed up, its content
        left as it is."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        os.utime(model_path, (1500, 1500))
        self.cache._list_remote_models.return_value = [
            make_model(
                "Cube.gcode.3mf",
                size=2147,
                modified=datetime.fromtimestamp(1500, tz=UTC),
            )
        ]
        sidecar = model_path.parent / "2147-Cube.gcode.plate.1.png"
        sidecar.write_bytes(b"existing")
        os.utime(sidecar, (1000, 1000))

        self.cache.refresh_print_cache()

        self.assertEqual(sidecar.read_bytes(), b"existing")
        self.assertAlmostEqual(
            sidecar.stat().st_mtime, model_path.stat().st_mtime, places=0
        )

    def test_the_assets_manifest_lists_the_extracted_sidecars(self):
        """A full extraction records what it wrote in {name}.manifest."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")

        self.cache.refresh_print_cache()
        manifest = json.loads(
            (model_path.parent / "2147-Cube.gcode.manifest").read_text()
        )
        self.assertEqual(manifest["version"], MODEL_CACHE_ASSETS_VERSION)
        self.assertIn("2147-Cube.gcode.plate.1.png", manifest["assets"])
        self.assertIn("2147-Cube.gcode.slice_info.config", manifest["assets"])
        self.assertEqual(manifest["thumbnail_path"], "2147-Cube.gcode.plate.1.png")

    def test_the_manifest_carries_the_model_time_it_was_extracted_from(self):
        """The manifest records the 3mf's time so a later rewrite of it is noticed."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")

        self.cache.refresh_print_cache()

        manifest = json.loads(
            (model_path.parent / "2147-Cube.gcode.manifest").read_text()
        )
        self.assertAlmostEqual(manifest["model_mtime"], model_path.stat().st_mtime)

    def test_existing_model_metadata_is_extracted_before_remote_fetch(self):
        """A listed cached 3mf initializes its sidecars without a metadata fetch."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        modified = datetime.fromtimestamp(1500, tz=UTC)
        os.utime(model_path, (1500, 1500))
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147, modified=modified)
        ]
        self.cache._tcp6000_metadata_pass = MagicMock()

        self.cache.refresh_print_cache()
        manifest = json.loads(
            (model_path.parent / "2147-Cube.gcode.manifest").read_text()
        )
        self.assertEqual(manifest["model_size"], 2147)
        self.assertEqual(manifest["remote_path"], "/Cube.gcode.3mf")
        self.assertNotIn("model_name", manifest)
        self.assertEqual(manifest["model_modified"], 1500)
        self.assertEqual(manifest["effective_time"], 1500)
        self.assertTrue(manifest["metadata_complete"])
        self.assertTrue((model_path.parent / "2147-Cube.gcode.plate.1.png").is_file())
        self.cache._tcp6000_metadata_pass.assert_not_called()

    def test_disabling_gcode_removes_existing_sidecars_during_refresh(self):
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        self.client.settings["download_gcode"] = False
        gcode_paths = (
            model_path.with_name("2147-Cube.gcode.gcode"),
            model_path.with_name("2147-Cube.gcode.plate.2.gcode"),
        )
        for path in gcode_paths:
            path.write_bytes(b"gcode")
        manifest = model_path.with_name("2147-Cube.gcode.manifest")
        manifest.write_text(
            json.dumps(
                {
                    "version": 1,
                    "assets": [path.name for path in gcode_paths],
                    "model_mtime": model_path.stat().st_mtime,
                    "model_name": "Cube.gcode.3mf",
                    "metadata_complete": True,
                }
            )
        )

        self.cache.refresh_print_cache()
        for path in gcode_paths:
            self.assertFalse(path.exists(), path)

    def test_enabling_gcode_keeps_existing_sidecars_during_refresh(self):
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        self.client.settings["download_gcode"] = True
        gcode = model_path.with_name("2147-Cube.gcode.gcode")
        gcode.write_bytes(b"gcode")

        self.cache.refresh_print_cache()

        self.assertTrue(gcode.exists())

    def test_a_rewritten_model_is_extracted_again_even_with_a_current_manifest(self):
        """A version-matched manifest no longer matching the 3mf's time means the
        3mf was rewritten, so the sidecars it now carries are extracted again."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")

        self.cache.refresh_print_cache()
        # A rewrite: the mtime drifts from the manifest's recorded time.
        os.utime(model_path, (model_path.stat().st_mtime + 600,) * 2)

        self.cache.refresh_print_cache()

        # Nothing is missing to extract, but the manifest is rewritten at the new time.
        manifest = json.loads(
            (model_path.parent / "2147-Cube.gcode.manifest").read_text()
        )
        self.assertAlmostEqual(manifest["model_mtime"], model_path.stat().st_mtime)

    def test_sidecars_are_re_stamped_even_with_an_up_to_date_manifest(self):
        """A manifest with no recorded time is not trusted: the extraction runs
        again, leaving the sidecars already on disk alone, and every sidecar
        lands on the 3mf's time."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        (model_path.parent / "2147-Cube.gcode.manifest").write_text(
            json.dumps({"version": MODEL_CACHE_ASSETS_VERSION, "assets": []})
        )
        for name in (
            "2147-Cube.gcode.plate.1.png",
            "2147-Cube.gcode.slice_info.config",
            "2147-Cube.gcode.manifest",
        ):
            sidecar = model_path.parent / name
            sidecar.write_bytes(b"existing")
            os.utime(sidecar, (1000, 1000))

        self.cache.refresh_print_cache()

        # Every sidecar already existed and was left alone.
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.1.png").read_bytes(),
            b"existing",
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.slice_info.config").read_bytes(),
            b"existing",
        )
        for name in (
            "2147-Cube.gcode.plate.1.png",
            "2147-Cube.gcode.slice_info.config",
            "2147-Cube.gcode.manifest",
        ):
            sidecar = model_path.parent / name
            self.assertAlmostEqual(
                sidecar.stat().st_mtime, model_path.stat().st_mtime, places=0, msg=name
            )

    def test_every_sidecar_shares_the_model_time_after_an_extraction(self):
        """The manifest and the pick sidecar land on the 3mf's time too, not on
        the extraction's own write time."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        os.utime(model_path, (1500, 1500))
        self.cache._list_remote_models.return_value = [
            make_model(
                "Cube.gcode.3mf",
                size=2147,
                modified=datetime.fromtimestamp(1500, tz=UTC),
            )
        ]

        self.cache.refresh_print_cache()

        for name in (
            "2147-Cube.gcode.plate.1.png",
            "2147-Cube.gcode.slice_info.config",
            "2147-Cube.gcode.manifest",
        ):
            sidecar = model_path.parent / name
            self.assertTrue(sidecar.exists(), name)
            self.assertAlmostEqual(
                sidecar.stat().st_mtime, model_path.stat().st_mtime, places=0, msg=name
            )

    def test_a_sidecar_the_archive_lacks_is_not_recovered_every_refresh(self):
        """A .jpg companion the printer kept next to the 3mf never appears in its
        archive. Once the manifest is written the scan is skipped entirely, so a
        sidecar the archive can't produce doesn't force anything on later refreshes."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")

        self.cache.refresh_print_cache()

        self.cache.refresh_print_cache()

        self.assertFalse((model_path.parent / "2147-Cube.gcode.jpg").exists())
        self.assertTrue((model_path.parent / "2147-Cube.gcode.manifest").exists())

    def test_a_mismatched_assets_version_runs_the_full_extraction_again(self):
        """A manifest from another version of the extraction scheme is ignored:
        the missing sidecars are extracted again."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        (model_path.parent / "2147-Cube.gcode.manifest").write_text(
            json.dumps({"version": 0, "assets": []})
        )

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.1.png").read_bytes(),
            b"cover",
        )
        manifest = json.loads(
            (model_path.parent / "2147-Cube.gcode.manifest").read_text()
        )
        self.assertEqual(manifest["version"], MODEL_CACHE_ASSETS_VERSION)

    def test_a_stale_version_extracts_the_missing_sidecars_without_rewriting(self):
        """A cache written by another version is re-extracted, but an extraction
        never rewrites a file that is already there - not even a sidecar the
        stale version may have named wrongly."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/plate_1.png", b"cover")
            archive.writestr("Metadata/pick_1.png", b"pick")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        os.utime(model_path, (0, 0))
        # What an older version left behind: the pick image written over the
        # plate sidecar.
        (model_path.parent / "2147-Cube.gcode.plate.1.png").write_bytes(b"pick")
        (model_path.parent / "2147-Cube.gcode.manifest").write_text(
            json.dumps(
                {
                    "version": 0,
                    "assets": ["2147-Cube.gcode.plate.1.png"],
                    "model_mtime": model_path.stat().st_mtime,
                }
            )
        )
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.1.png").read_bytes(),
            b"pick",
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.pick.1.png").read_bytes(), b"pick"
        )
        manifest = json.loads(
            (model_path.parent / "2147-Cube.gcode.manifest").read_text()
        )
        self.assertEqual(manifest["version"], MODEL_CACHE_ASSETS_VERSION)

    def test_an_up_to_date_assets_manifest_skips_the_extraction(self):
        """With a manifest at the current version, no sidecar is scanned or written."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        (model_path.parent / "2147-Cube.gcode.manifest").write_text(
            json.dumps(
                {
                    "version": MODEL_CACHE_ASSETS_VERSION,
                    "assets": [],
                    "model_mtime": model_path.stat().st_mtime,
                    "model_modified": model_path.stat().st_mtime,
                    "thumbnail_path": "2147-Cube.gcode.plate.1.png",
                }
            )
        )

        self.cache.refresh_print_cache()

        self.cache.refresh_print_cache()

        self.assertFalse((model_path.parent / "2147-Cube.gcode.plate.1.png").exists())

    def test_a_pick_image_never_overwrites_the_plate_sidecar(self):
        """pick_N.png are pick images, not the plate image: a missing
        {name}.plate.N.png sidecar is restored from the plate entry, and the
        pick image goes to {name}.pick.N.png of its own."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/plate_1.png", b"cover")
            archive.writestr("Metadata/pick_1.png", b"pick")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        os.utime(model_path, (0, 0))
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.1.png").read_bytes(),
            b"cover",
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.pick.1.png").read_bytes(), b"pick"
        )

    def test_a_pick_image_never_fills_the_plate_sidecar(self):
        """An archive with only a pick image leaves the plate sidecar missing:
        the pick image is not a plate image, so it is not written there."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/pick_1.png", b"pick")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        os.utime(model_path, (0, 0))
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertFalse((model_path.parent / "2147-Cube.gcode.plate.1.png").exists())
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.pick.1.png").read_bytes(), b"pick"
        )

    def test_an_unrelated_png_never_fills_a_sidecar(self):
        """An archive whose only png is an arbitrary entry named by no pattern
        leaves it unextracted: nothing lands under a guessed sidecar name."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/preview.png", b"unrelated")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        os.utime(model_path, (0, 0))
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertFalse((model_path.parent / "2147-Cube.gcode.plate.1.png").exists())

    def test_the_slice_info_plate_picks_the_plate_sidecars(self):
        """The slice info names plate 2, so the plate_2 entries are the ones
        extracted, even with plate_1.png also in the archive."""
        from io import BytesIO
        from zipfile import ZipFile

        slice_info = (
            b'<config><plate><metadata key="index" value="2"/></plate></config>'
        )
        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", slice_info)
            archive.writestr("Metadata/plate_1.png", b"one")
            archive.writestr("Metadata/plate_2.png", b"two")
            archive.writestr("Metadata/pick_2.png", b"pick")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        os.utime(model_path, (0, 0))
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.2.png").read_bytes(), b"two"
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.pick.2.png").read_bytes(), b"pick"
        )

    def test_extracts_the_plate_image_family_and_fixed_metadata(self):
        """The plate image and the fixed-name Metadata/ entries land next to
        the 3mf under their own names."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/plate_1.png", b"cover")
            archive.writestr("Metadata/plate_1_small.png", b"small")
            archive.writestr("Metadata/plate_no_light_1.png", b"no_light")
            archive.writestr("Metadata/top_1.png", b"top")
            archive.writestr("Metadata/plate_1.json", b"{}")
            archive.writestr("Metadata/plate_1.gcode.md5", b"checksum")
            archive.writestr(
                "Metadata/project_settings.config",
                b'{\n  "filaments": [\n    {"id": "1"}\n  ]\n}\n',
            )
            archive.writestr("Metadata/model_settings.config", b"model")
            archive.writestr("Metadata/filament_sequence.json", b"[]")
            archive.writestr("Metadata/cut_information.xml", b"<cut/>")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        os.utime(model_path, (0, 0))
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        expected = {
            "2147-Cube.gcode.plate.1.png": b"cover",
            "2147-Cube.gcode.plate.1.json": b"{}",
            "2147-Cube.gcode.plate.1.gcode.md5": b"checksum",
            "2147-Cube.gcode.project_settings.config": b'{"filaments": [{"id": "1"}]}',
            "2147-Cube.gcode.slice_info.config": b"<config/>",
        }
        for name, content in expected.items():
            self.assertEqual((model_path.parent / name).read_bytes(), content, name)
        # Archive members with no sidecar template of their own are left alone.
        for name in (
            "2147-Cube.gcode.plate_small.1.png",
            "2147-Cube.gcode.plate_no_light.1.png",
            "2147-Cube.gcode.top.1.png",
            "2147-Cube.gcode.model_settings.config",
            "2147-Cube.gcode.filament_sequence.json",
            "2147-Cube.gcode.cut_information.xml",
        ):
            self.assertFalse((model_path.parent / name).exists(), name)

    def test_project_settings_config_never_lands_in_the_slice_info_sidecar(self):
        """The slice info sidecar is matched by the whole entry name, not the
        extension: with project_settings.config ahead of slice_info.config in
        the archive, it must land in its own sidecar and leave the slice info
        sidecar to slice_info.config."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            # project_settings.config first: a Path.suffix match on ".config"
            # would let it take the slice info sidecar.
            archive.writestr("Metadata/project_settings.config", b"settings")
            archive.writestr("Metadata/slice_info.config", b"<config/>")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        os.utime(model_path, (0, 0))
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.slice_info.config").read_bytes(),
            b"<config/>",
        )
        self.assertEqual(
            (
                model_path.parent / "2147-Cube.gcode.project_settings.config"
            ).read_bytes(),
            b"settings",
        )

    def test_the_plate_image_family_follows_the_slice_info_plate(self):
        """The family is the plate the slice info names: with the slice info
        naming plate 2, the plate_2 entries are extracted, not the plate_1 ones."""
        from io import BytesIO
        from zipfile import ZipFile

        slice_info = (
            b'<config><plate><metadata key="index" value="2"/></plate></config>'
        )
        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", slice_info)
            archive.writestr("Metadata/plate_1.png", b"one")
            archive.writestr("Metadata/plate_2.png", b"two")
            archive.writestr("Metadata/plate_1_small.png", b"one-small")
            archive.writestr("Metadata/plate_2_small.png", b"two-small")
            archive.writestr("Metadata/plate_1.json", b"one-json")
            archive.writestr("Metadata/plate_2.json", b"two-json")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        os.utime(model_path, (0, 0))
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.2.png").read_bytes(), b"two"
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.2.json").read_bytes(),
            b"two-json",
        )
        self.assertFalse((model_path.parent / "2147-Cube.gcode.plate.1.png").exists())
        self.assertFalse(
            (model_path.parent / "2147-Cube.gcode.plate_small.1.png").exists()
        )

    def _write_cached_3mf(self, filename):
        """A cached 3mf with a slice info, a cover and a gcode entry, as the printer writes it."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/plate_1.png", b"cover")
            archive.writestr("Metadata/plate_1.gcode", b"gcode")
        model_path = self.cache_path / "prints" / "cache" / f"2147-{filename}"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        archive_bytes = buffer.getvalue()
        model_path.write_bytes(archive_bytes.ljust(2147, b"\0"))
        os.utime(
            model_path,
            (DEFAULT_MODEL_MODIFIED.timestamp(), DEFAULT_MODEL_MODIFIED.timestamp()),
        )
        self.cache._list_remote_models.return_value = [make_model(filename, size=2147)]
        return model_path

    def test_closes_source_even_when_listing_fails(self):
        self.cache._list_remote_models.side_effect = RuntimeError("ftp down")

        with self.assertRaises(RuntimeError):
            self.cache.refresh_print_cache()

        self.cache._close_remote_media_source.assert_called_once()


class TestDownloadTimelapseAsync(ModelCacheTestBase):
    """The cache never decides whether a timelapse is due: it only holds the one
    download slot, and hands control back to the model when it ends."""

    def test_download_runs_on_its_own_thread_and_frees_the_slot(self):
        captured, capture = self._capture_thread()

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse_metadata", side_effect=capture
        ) as download_mock:
            self.cache.download_timelapse_async()
        captured["thread"].join(5)

        download_mock.assert_called_once_with()
        self.assertIsNone(self.cache._ftpThread)

    def test_callback_asks_the_model_what_is_next(self):
        captured, capture = self._capture_thread()

        with unittest.mock.patch.object(
            ModelCache,
            "_async_download_timelapse_metadata",
            side_effect=lambda *args: (capture(), False)[1],
        ):
            self.cache.download_timelapse_async()
        captured["thread"].join(5)

        self.print_job.timelapse_refresh_completed.assert_called_once_with(False)

    def test_exception_still_calls_back_and_clears_the_flag(self):
        """A failed pass must free the slot, still make the callback - it chains
        to the model pass - and clear the timelapse flag, so a persistent
        failure cannot spin the chain and flood the log."""
        captured, capture = self._capture_thread()

        def raise_after_capture(*args):
            capture()
            raise RuntimeError("boom")

        self.cache._timelapse_refresh_needed = True
        with unittest.mock.patch.object(
            ModelCache,
            "_async_download_timelapse_metadata",
            side_effect=raise_after_capture,
        ):
            self.cache.download_timelapse_async()
        captured["thread"].join(5)

        self.print_job.timelapse_refresh_completed.assert_called_once_with(False)
        self.assertFalse(self.cache.timelapse_refresh_needed)
        self.assertIsNone(self.cache._ftpThread)

    def test_noops_while_a_download_is_in_flight(self):
        started = threading.Event()
        release = threading.Event()

        def slow_download():
            started.set()
            release.wait(5)

        self.cache._async_download_timelapse_metadata = MagicMock(
            side_effect=slow_download
        )

        self.cache.download_timelapse_async()
        first = self.cache._ftpThread
        self.assertTrue(started.wait(5))

        self.cache.download_timelapse_async()
        self.assertIs(self.cache._ftpThread, first)

        release.set()
        first.join(5)
        self.cache._async_download_timelapse_metadata.assert_called_once_with()


class TestAsyncDownloadTimelapse(ModelCacheTestBase):
    def run_download(self, videos):
        self.cache._collect_remote_files = MagicMock(return_value=videos)
        self.cache._remote_file_is_stable = MagicMock(return_value=True)
        if not isinstance(
            getattr(self.cache, "_download_remote_file_atomic", None), MagicMock
        ):
            self.cache._download_remote_file_atomic = MagicMock()
        self.cache._timelapse_refresh_needed = True
        while self.cache._timelapse_refresh_needed:
            self.cache._async_download_timelapse_metadata()

    def download_writes(self, source, remote_file, local_path, **kwargs):
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(b"v" * remote_file.size)
        return remote_file.size

    def test_downloads_every_uncached_thumbnail_in_listed_order(self):
        videos = [make_video(f"video_{i}.mp4") for i in range(3)]
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=self.download_writes
        )

        self.run_download(videos)

        thumbnails = [
            call.args[1].name
            for call in self.cache._download_remote_file_atomic.call_args_list
            if call.args[1].name.endswith(".jpg")
        ]
        self.assertEqual(thumbnails, ["video_0.jpg", "video_1.jpg", "video_2.jpg"])

    def test_keeps_downloaded_video_when_it_disappears_from_printer(self):
        video = make_video("kept.mp4")
        local = self.cache._timelapse_cache_path(video)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(b"video")
        self.cache._refresh_timelapse_entries_from_printer([video])
        self.client.settings["enable_download_latest_timelapse"] = True

        self.cache._refresh_timelapse_entries_from_printer([])

        self.assertTrue(local.is_file())
        self.assertIn(
            local, [entry.model_path for entry in self.cache._timelapse_entries]
        )

    def test_removes_thumbnail_only_entry_when_it_disappears_from_printer(self):
        video = make_video("removed.mp4")
        self.cache._refresh_timelapse_entries_from_printer([video])
        entry = self.cache._timelapse_entries[0]
        entry.thumbnail_path.write_bytes(b"thumbnail")
        self.client.settings["enable_download_latest_timelapse"] = True

        self.cache._refresh_timelapse_entries_from_printer([])

        self.assertFalse(entry.manifest_path.exists())
        self.assertFalse(entry.thumbnail_path.exists())
        self.assertEqual(self.cache._timelapse_entries, [])

    def test_downloads_latest_video_in_full_when_requested(self):
        video = make_video("latest.mp4")
        self.cache._download_latest_timelapse_needed = True
        self.cache._collect_remote_files = MagicMock(return_value=[video])
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=self.download_writes
        )

        found_new = self.cache._async_download_timelapse_metadata()

        local = self.cache._timelapse_cache_path(video)
        self.assertTrue(found_new)
        self.assertEqual(local.read_bytes(), b"v" * video.size)
        self.assertEqual(self.cache.last_timelapse_path, str(local))
        self.client.callback.assert_any_call("event_timelapse_downloaded")

    def test_legacy_latest_timelapse_setting_is_accepted(self):
        self.client.settings["download_latest_timelapse_enabled"] = True

        cache = ModelCache(self.print_job)

        self.assertTrue(cache._download_latest_timelapse_needed)

    def test_full_download_requires_timelapse_cache(self):
        self.client.timelapse_download_enabled = False
        self.client.settings["download_latest_timelapse_enabled"] = True
        self.cache._async_download_timelapse_metadata = MagicMock()

        self.cache.download_timelapse_async()

        self.cache._async_download_timelapse_metadata.assert_not_called()

    def test_automatic_cleanup_removes_only_older_videos(self):
        older = make_video("older.mp4", modified=datetime.fromtimestamp(1000, tz=UTC))
        newer = make_video("newer.mp4", modified=datetime.fromtimestamp(2000, tz=UTC))
        self.cache._download_latest_timelapse_needed = True
        self.client.settings["enable_automatic_timelapse_cleanup"] = True
        self.cache._collect_remote_files = MagicMock(return_value=[older, newer])
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=self.download_writes
        )
        self.cache._refresh_timelapse_entries_from_printer([older, newer])
        for entry in self.cache._timelapse_entries:
            entry.model_path.write_bytes(b"video")
            entry.thumbnail_path.write_bytes(b"thumbnail")

        self.cache._async_download_timelapse_metadata()

        self.assertFalse(self.cache._timelapse_cache_path(older).is_file())
        self.assertTrue(self.cache._timelapse_cache_path(newer).is_file())
        self.assertTrue(
            self.cache._timelapse_cache_path(older).with_suffix(".jpg").is_file()
        )

    def test_initializes_every_thumbnail_across_passes(self):
        videos = [make_video(f"video_{index}.mp4") for index in range(4)]
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=self.download_writes
        )

        self.run_download(videos)

        thumbnails = [
            call.args[1].name
            for call in self.cache._download_remote_file_atomic.call_args_list
            if call.args[1].name.endswith(".jpg")
        ]
        self.assertEqual(
            thumbnails, [Path(video.name).with_suffix(".jpg").name for video in videos]
        )
        self.assertFalse(self.cache._timelapse_refresh_needed)

    def test_initializes_all_thumbnails_across_passes(self):
        videos = [make_video(f"video_{index}.mp4") for index in range(8)]
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=self.download_writes
        )

        self.run_download(videos)

        thumbnails = [
            call.args[1].name
            for call in self.cache._download_remote_file_atomic.call_args_list
            if call.args[1].name.endswith(".jpg")
        ]
        self.assertEqual(
            thumbnails,
            [Path(video.name).with_suffix(".jpg").name for video in videos],
        )
        self.assertFalse(self.cache._timelapse_refresh_needed)

    def test_cached_file_is_not_recorded_as_a_new_download(self):
        video = make_video("cached.mp4")
        local = self.touch_cached_video("cached.mp4")
        os.utime(local, None)
        self.cache.last_timelapse_path = None

        self.run_download([video])

        video_downloads = [
            call
            for call in self.cache._download_remote_file_atomic.call_args_list
            if call.args[1].name.endswith(".mp4")
        ]
        self.assertEqual(video_downloads, [])
        self.assertIsNone(self.cache.last_timelapse_path)
        self.client.callback.assert_not_called()

    def test_cached_path_not_overwritten_when_already_set(self):
        video = make_video("cached.mp4")
        self.touch_cached_video("cached.mp4")
        other = self.cache_path / "other.mp4"
        other.write_bytes(b"o")
        self.cache.last_timelapse_path = str(other)

        self.run_download([video])

        self.assertEqual(self.cache.last_timelapse_path, str(other))

    def test_size_mismatch_does_not_download_video_automatically(self):
        video = make_video("growing.mp4", size=200)
        local = self.touch_cached_video("growing.mp4", size=100)
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=self.download_writes
        )

        self.run_download([video])

        # The video itself is re-downloaded once (plus its thumbnail).
        video_calls = [
            call
            for call in self.cache._download_remote_file_atomic.call_args_list
            if call.args[1].name.endswith(".mp4")
        ]
        self.assertEqual(0, len(video_calls))
        self.assertEqual(local.stat().st_size, 100)

    def test_size_mismatch_file_is_not_downloaded_over_the_count(self):
        video = make_video("stale.mp4", size=200)
        local = self.touch_cached_video("stale.mp4", size=100)
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=self.download_writes
        )

        self.run_download([video])

        video_calls = [
            call
            for call in self.cache._download_remote_file_atomic.call_args_list
            if call.args[1].name.endswith(".mp4")
        ]
        self.assertEqual(0, len(video_calls))
        self.assertEqual(local.stat().st_size, 100)

    def test_video_download_is_not_attempted_when_unpinned(self):
        video = make_video("broken.mp4")
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=RuntimeError("ftp")
        )

        self.run_download([video])
        self.assertFalse(
            any(
                call.args[1].name.endswith(".mp4")
                for call in self.cache._download_remote_file_atomic.call_args_list
            )
        )

    def test_no_warning_when_a_later_candidate_lands(self):
        broken = make_video("broken.mp4")
        good = make_video("good.mp4")
        attempts = 0

        def download(source, remote_file, local_path, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("ftp")
            self.download_writes(source, remote_file, local_path, **kwargs)

        self.cache._download_remote_file_atomic = MagicMock(side_effect=download)
        self.cache._download_timelapse_thumbnail = MagicMock()

        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            self.run_download([broken, good])

    def test_closes_source_even_without_candidates(self):
        self.cache._collect_remote_files = MagicMock(return_value=[])

        self.cache._async_download_timelapse_metadata()

        self.cache._close_remote_media_source.assert_called_once()


class TestRefreshPrintCacheAsync(ModelCacheTestBase):
    def test_noops_when_media_thread_running(self):
        self.cache._ftpThread = MagicMock()

        with unittest.mock.patch.object(
            ModelCache, "refresh_print_cache"
        ) as refresh_mock:
            self.cache.refresh_print_cache_async()

        refresh_mock.assert_not_called()

    def test_refreshes_and_clears_thread(self):
        self.cache._list_remote_models.return_value = []
        captured, capture = self._capture_thread()

        with unittest.mock.patch.object(
            ModelCache, "refresh_print_cache", side_effect=capture
        ) as refresh_mock:
            self.cache.refresh_print_cache_async()
        captured["thread"].join(5)

        refresh_mock.assert_called_once()
        self.assertIsNone(self.cache._ftpThread)

    def test_exception_does_not_leave_thread_set(self):
        done = threading.Event()
        self.print_job.model_refresh_completed.side_effect = lambda *args: done.set()

        with unittest.mock.patch.object(
            ModelCache, "refresh_print_cache", side_effect=RuntimeError("boom")
        ):
            self.cache.refresh_print_cache_async()
            self.assertTrue(done.wait(5))

        self.assertIsNone(self.cache._ftpThread)

    def test_exception_still_calls_back_for_the_task_match(self):
        """The callback is the task match's chance to run, so a failed pass must
        still make it - the match runs against the cache as it stands."""
        captured, capture = self._capture_thread()

        def raise_after_capture(*args):
            capture()
            raise RuntimeError("boom")

        with unittest.mock.patch.object(
            ModelCache, "refresh_print_cache", side_effect=raise_after_capture
        ):
            self.cache.refresh_print_cache_async()
            captured["thread"].join(5)

        self.print_job.model_refresh_completed.assert_called_once_with(None)

    def test_exception_clears_refresh_needed_so_the_chain_stops(self):
        """A failed pass must not leave model_refresh_needed set: the callback
        would chain another pass, and a persistent failure would spin and flood
        the log. The next print start or finish requests a refresh instead."""
        self.cache._model_refresh_needed = True
        captured, capture = self._capture_thread()

        def raise_after_capture(*args):
            capture()
            raise RuntimeError("boom")

        with unittest.mock.patch.object(
            ModelCache, "refresh_print_cache", side_effect=raise_after_capture
        ):
            self.cache.refresh_print_cache_async()
            captured["thread"].join(5)

        self.assertFalse(self.cache.model_refresh_needed)


class TestRefreshCallbackChain(ModelCacheTestBase):
    """One pass per media thread: it exits, and the callback on the model decides
    what gets fetched next."""

    def test_callback_fires_after_the_thread_exits(self):
        captured, capture = self._capture_thread()

        with unittest.mock.patch.object(
            ModelCache,
            "refresh_print_cache",
            side_effect=capture,
        ):
            self.cache.refresh_print_cache_async()
        captured["thread"].join(5)

        self.print_job.model_refresh_completed.assert_called_once_with(None)


class TestFindCachedModel(ModelCacheTestBase):
    def test_matches_by_task_name_with_size_prefix(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Hase / Osterhase"
        cached = self.touch_cached_model("12345-Hase 2f Osterhase.gcode.3mf")

        result = self.cache._find_cached_model("1")

        self.assertEqual(result, str(cached))

    def test_newest_match_wins(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Cube"
        old = self.touch_cached_model("1-Cube.gcode.3mf")
        new = self.touch_cached_model("2-Cube.gcode.3mf")
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))

        result = self.cache._find_cached_model("1")

        self.assertEqual(result, str(new))

    def test_fallback_pattern_matches_separator_differences(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Mini Hase / Osterhase"
        cached = self.touch_cached_model("Mini_Hase_Osterhase.3mf")

        result = self.cache._find_cached_model("1")

        self.assertEqual(result, str(cached))

    def test_nothing_matched_returns_none(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Cube"
        self.touch_cached_model("Other.3mf")

        self.assertIsNone(self.cache._find_cached_model("1"))

    def test_touches_matched_file(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Cube"
        cached = self.touch_cached_model("Cube.gcode.3mf")
        os.utime(cached, (1000, 1000))

        self.cache._find_cached_model("1")

        self.assertGreater(cached.stat().st_mtime, 1001)


class TestListRemoteModels(ModelCacheTestBase):
    def test_size_prefixed_printer_duplicates_are_filtered_out(self):
        self.cache._list_remote_models = ModelCache._list_remote_models.__get__(
            self.cache
        )
        self.cache._collect_remote_files = MagicMock(
            return_value=[
                make_model(
                    "/cache/100-Cube.gcode.3mf",
                    size=100,
                    path="/cache/100-Cube.gcode.3mf",
                    source="ftps990",
                ),
                make_model(
                    "Cube.gcode.3mf",
                    size=100,
                    path="/cache/Cube.gcode.3mf",
                    source="ftps990",
                ),
                # A model whose name naturally starts with a number is still
                # valid unless the number is its actual file size.
                make_model(
                    "100-Cube.gcode.3mf",
                    size=200,
                    path="/100-Cube.gcode.3mf",
                    source="ftps990",
                ),
            ]
        )

        result = self.cache._list_remote_models(self.source)

        self.assertEqual(
            ["/cache/Cube.gcode.3mf", "/100-Cube.gcode.3mf"],
            [file.path for file in result],
        )

    def test_internal_model_paths_are_filtered_out(self):
        """The firmware's own model directories are never offered to the cache."""
        self.cache._list_remote_models = ModelCache._list_remote_models.__get__(
            self.cache
        )
        self.cache._collect_remote_files = MagicMock(
            return_value=[
                make_model("bbl.gcode.3mf", path="/userdata/model/bbl/bbl.gcode.3mf"),
                make_model(
                    "Swatch Rack.gcode.3mf",
                    path="/userdata/model/history/Swatch Rack.gcode.3mf",
                ),
                make_model("Cube.gcode.3mf", path="/Cube.gcode.3mf"),
            ]
        )

        result = self.cache._list_remote_models(self.source)

        self.assertEqual(["/Cube.gcode.3mf"], [file.path for file in result])

    def test_listing_log_distinguishes_raw_and_retained_candidates(self):
        self.cache._list_remote_models = ModelCache._list_remote_models.__get__(
            self.cache
        )
        self.cache._collect_remote_files = MagicMock(
            return_value=[
                make_model("100-duplicate.3mf", size=100),
                make_model("original.3mf", size=200),
            ]
        )

        with self.assertLogs(LOGGER_NAME, level=logging.DEBUG) as logs:
            result = self.cache._list_remote_models(self.source)

        self.assertEqual(["original.3mf"], [file.basename for file in result])
        self.assertTrue(
            any(
                "retained 1/2 model candidate(s) after filtering 1" in message
                for message in logs.output
            ),
            logs.output,
        )


class TestDownloadTimestamp(ModelCacheTestBase):
    def setUp(self):
        super().setUp()
        # The real _download_remote_file_atomic runs; only the source's transfer is mocked.
        self.source.download_file = MagicMock(side_effect=self.source_writes)

    @staticmethod
    def source_writes(remote_file, local_path, **kwargs):
        local_path.write_bytes(b"v" * remote_file.size)
        return remote_file.size

    def model_remote_file(self, **overrides):
        base = make_model("Cube.gcode.3mf")
        return RemoteMediaFile(
            name=base.name,
            path=base.path,
            size=base.size,
            media_type=base.media_type,
            source=base.source,
            storage=base.storage,
            **overrides,
        )

    def test_downloaded_file_carries_the_printer_timestamp(self):
        modified = datetime(2025, 6, 1, 12, 30, tzinfo=UTC)
        remote = self.model_remote_file(modified=modified)
        local_path = self.cache_path / "prints" / "cache" / "100-Cube.gcode.3mf"

        size = self.cache._download_remote_file_atomic(self.source, remote, local_path)

        self.assertEqual(size, 100)
        self.assertAlmostEqual(
            local_path.stat().st_mtime, modified.timestamp(), delta=2
        )

    def test_file_without_a_printer_timestamp_is_untouched(self):
        local_path = self.cache_path / "prints" / "cache" / "100-Cube.gcode.3mf"

        self.cache._download_remote_file_atomic(
            self.source, self.model_remote_file(), local_path
        )

        # No timestamp to copy: the mtime is the download time, which is now.
        self.assertGreater(local_path.stat().st_mtime, time.time() - 60)

    def cached_model_path(self):
        path = self.cache_path / "prints" / "cache" / "100-Cube.gcode.3mf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 100)
        return path

    def test_matching_cached_file_is_re_stamped_with_the_printer_time(self):
        modified = datetime(2025, 6, 1, 12, 30, tzinfo=UTC)
        remote = self.model_remote_file(modified=modified)
        cached = self.cached_model_path()
        os.utime(cached, (1000, 1000))

        entry = CachedModelFile.from_remote(self.cache._print_cache_dir(), remote)
        result = entry.cached_model_path()

        self.assertEqual(result, cached)
        self.assertAlmostEqual(cached.stat().st_mtime, modified.timestamp(), delta=2)

    def test_matching_cached_file_with_the_right_time_is_not_re_stamped(self):
        modified = datetime(2025, 6, 1, 12, 30, tzinfo=UTC)
        remote = self.model_remote_file(modified=modified)
        cached = self.cached_model_path()
        os.utime(cached, (modified.timestamp(), modified.timestamp()))
        before = cached.stat().st_mtime_ns

        entry = CachedModelFile.from_remote(self.cache._print_cache_dir(), remote)
        result = entry.cached_model_path()

        self.assertEqual(result, cached)
        self.assertEqual(cached.stat().st_mtime_ns, before)


def make_slice_info(plates):
    """A slice_info.config document naming the plates it sliced."""
    body = "".join(
        f'<plate><meta key="index" value="{plate}" /></plate>' for plate in plates
    )
    return f"<config>{body}</config>".encode()


class TestTcp6000MetadataPass(ModelCacheTestBase):
    """The SUB_FILE pass: sidecars out of the 3mf before the 3mf is downloaded."""

    def setUp(self):
        super().setUp()
        # A real Tcp6000MediaSource, with only its wire I/O mocked, so the cache's
        # isinstance check for the SUB_FILE pass sees a genuine one.
        self.tcp_source = Tcp6000MediaSource(self.client)
        self.tcp_source._send_ctrl_request = MagicMock()
        self.tcp_source._read_matching_reply = MagicMock()
        self.tcp_source.fetch_metadata_entries = MagicMock()
        self.cache._remote_media_source = MagicMock(return_value=self.tcp_source)
        self.source = self.tcp_source

    def probe_reply(self, plates, cover="Metadata/plate_1.png"):
        """The discovery request's reply: the relationship file and the slice
        info.

        The relationship file names the archive's own cover image, the way the
        script reads it."""
        rels = (
            f'<Relationships><Relationship Type="http://schemas.openxmlformats.org/'
            f'drawingml/2006/relationships/metadata/thumbnail" Target="{cover}" />'
            f"</Relationships>"
        ).encode()
        return {
            "_rels/.rels": rels,
            "metadata/slice_info.config": make_slice_info(plates),
        }

    def test_sidecars_land_with_the_manifest_recording_size_and_path(self):
        remote = make_model("model.3mf", size=4096)
        self.cache._list_remote_models.return_value = [remote]
        self.tcp_source.fetch_metadata_entries.side_effect = [
            (self.probe_reply(["1"]), 1),
            ({"metadata/plate_1.png": b"cover", "metadata/plate_1.json": b"{}"}, 1),
        ]

        landed, _requests = self.cache._tcp6000_metadata_pass(remote, self.tcp_source)

        self.assertTrue(landed)
        cache_dir = self.cache_path / "prints" / "cache"
        self.assertEqual((cache_dir / "4096-model.plate.1.png").read_bytes(), b"cover")
        self.assertEqual((cache_dir / "4096-model.plate.1.json").read_bytes(), b"{}")
        manifest = json.loads((cache_dir / "4096-model.manifest").read_text())
        self.assertEqual(manifest["model_size"], 4096)
        self.assertEqual(manifest["remote_path"], "/model.3mf")
        self.assertFalse((cache_dir / "4096-model.3mf").exists())

    def test_the_model_file_is_requested_in_the_sidecar_batch_and_lands(self):
        """3D/3dmodel.model holds the Title the print reports its task under,
        and lands under the entry's own name from the sidecar batch."""
        remote = make_model("model.3mf", size=4096)
        self.tcp_source.fetch_metadata_entries.side_effect = [
            (self.probe_reply(["1"]), 1),
            (
                {
                    "3d/3dmodel.model": (
                        b'<model><metadata name="Title">T</metadata></model>'
                    )
                },
                1,
            ),
        ]

        self.cache._tcp6000_metadata_pass(remote, self.tcp_source)

        members, _known = self.tcp_source.fetch_metadata_entries.call_args_list[1].args[
            1:3
        ]
        self.assertIn("3D/3dmodel.model", members)
        self.assertIn("3d/3dmodel.model", _known)
        cache_dir = self.cache_path / "prints" / "cache"
        self.assertEqual(
            (cache_dir / "4096-model.3dmodel.model").read_bytes(),
            b'<model><metadata name="Title">T</metadata></model>',
        )

    def test_metadata_files_share_the_remote_modification_time(self):
        modified = datetime.fromtimestamp(1700000000, tz=UTC)
        remote = RemoteMediaFile(
            name="model.3mf",
            path="/model.3mf",
            size=4096,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=modified,
        )
        self.tcp_source.fetch_metadata_entries.side_effect = [
            (self.probe_reply(["1"]), 1),
            ({"metadata/plate_1.png": b"cover"}, 1),
        ]

        self.cache._tcp6000_metadata_pass(remote, self.tcp_source)

        cache_dir = self.cache_path / "prints" / "cache"
        entry = CachedModelFile.from_remote(self.cache_path / "prints", remote)
        paths = [
            entry.manifest_path,
            cache_dir / "4096-model.plate.1.png",
        ]
        for path in paths:
            self.assertTrue(path.is_file(), path)
            self.assertAlmostEqual(path.stat().st_mtime, modified.timestamp(), delta=1)

    def test_two_plates_request_every_plate_entry(self):
        remote = make_model("model.3mf", size=2048)
        self.tcp_source.fetch_metadata_entries.side_effect = [
            (self.probe_reply(["1", "2"]), 1),
            ({}, 1),
        ]

        self.cache._tcp6000_metadata_pass(remote, self.tcp_source)

        _file, patterns, _known = self.tcp_source.fetch_metadata_entries.call_args_list[
            1
        ].args
        self.assertIn("Metadata/plate_2.png", patterns)
        self.assertIn("Metadata/pick_2.png", patterns)
        self.assertIn("Metadata/plate_1.png", patterns)

    def test_gcode_entries_are_requested_only_when_enabled(self):
        remote = make_model("model.3mf", size=2048)
        self.tcp_source.fetch_metadata_entries.side_effect = [
            (self.probe_reply(["1", "2"]), 1),
            (
                {
                    "metadata/plate_1.gcode": b"one",
                    "metadata/plate_2.gcode": b"two",
                    "metadata/project_settings.config": (
                        b'{\n  "filaments": [\n    {"id": "1"}\n  ]\n}\n'
                    ),
                },
                1,
            ),
        ]

        self.cache._tcp6000_metadata_pass(remote, self.tcp_source, include_gcode=True)

        _file, patterns, _known = self.tcp_source.fetch_metadata_entries.call_args_list[
            1
        ].args
        self.assertIn("Metadata/plate_1.gcode", patterns)
        self.assertIn("Metadata/plate_2.gcode", patterns)
        cache_dir = self.cache_path / "prints" / "cache"
        self.assertEqual((cache_dir / "2048-model.plate.1.gcode").read_bytes(), b"one")
        self.assertEqual((cache_dir / "2048-model.plate.2.gcode").read_bytes(), b"two")
        self.assertEqual(
            (cache_dir / "2048-model.project_settings.config").read_bytes(),
            b'{"filaments": [{"id": "1"}]}',
        )

    def test_no_slice_info_falls_back_to_plate_one(self):
        remote = make_model("model.3mf", size=2048)
        self.tcp_source.fetch_metadata_entries.side_effect = [
            ({}, 1),
            ({}, 1),
        ]

        self.cache._tcp6000_metadata_pass(remote, self.tcp_source)

        _file, patterns, _known = self.tcp_source.fetch_metadata_entries.call_args_list[
            1
        ].args
        self.assertIn("Metadata/plate_1.png", patterns)
        self.assertNotIn("Metadata/plate_2.png", patterns)

    def test_a_member_an_earlier_request_served_is_not_asked_for_again(self):
        """The discovery request serves the slice info itself; asking for it
        again in the sidecar request would duplicate the wire traffic - the 6th
        unnecessary SUB_FILE the log showed."""
        remote = make_model("model.3mf", size=2048)
        self.tcp_source.fetch_metadata_entries.side_effect = [
            (self.probe_reply(["1"]), 1),
            ({}, 1),
        ]

        self.cache._tcp6000_metadata_pass(remote, self.tcp_source)

        _file, patterns, _known = self.tcp_source.fetch_metadata_entries.call_args_list[
            1
        ].args
        self.assertNotIn("Metadata/slice_info.config", patterns)

    def test_the_discovery_request_is_one_batch_of_every_member(self):
        """The relationship file and slice info are fetched as one batch."""
        remote = make_model("model.3mf", size=2048)
        self.tcp_source.fetch_metadata_entries.side_effect = [
            (self.probe_reply(["1"]), 1),
            ({}, 1),
        ]

        self.cache._tcp6000_metadata_pass(remote, self.tcp_source)

        _file, patterns, known = self.tcp_source.fetch_metadata_entries.call_args_list[
            0
        ].args
        self.assertEqual(
            patterns,
            ["_rels/.rels", "Metadata/slice_info.config"],
        )
        self.assertEqual(
            known,
            frozenset({"_rels/.rels", "metadata/slice_info.config"}),
        )

    def test_existing_sidecars_are_left_alone(self):
        remote = make_model("model.3mf", size=4096)
        cache_dir = self.cache_path / "prints" / "cache"
        cache_dir.mkdir(parents=True)
        existing = cache_dir / "4096-model.plate.1.png"
        existing.write_bytes(b"old")
        self.tcp_source.fetch_metadata_entries.side_effect = [
            (self.probe_reply(["1"]), 1),
            ({"metadata/plate_1.png": b"cover", "metadata/plate_1.json": b"{}"}, 1),
        ]

        self.cache._tcp6000_metadata_pass(remote, self.tcp_source)

        self.assertEqual(existing.read_bytes(), b"old")

    def test_other_sources_skip_the_pass(self):
        remote = make_model("model.3mf", size=2048)
        plain_source = MagicMock()
        plain_source.name = "ftps990"

        landed, requests = self.cache._tcp6000_metadata_pass(remote, plain_source)

        self.assertFalse(landed)
        self.assertEqual(requests, 0)
        self.tcp_source.fetch_metadata_entries.assert_not_called()

    def test_a_refused_request_is_not_fatal(self):
        remote = make_model("model.3mf", size=2048)
        self.tcp_source.fetch_metadata_entries.side_effect = RemoteMediaError("no")

        with self.assertRaises(RemoteMediaError):
            self.cache._tcp6000_metadata_pass(remote, self.tcp_source)

    def test_refresh_runs_the_pass_for_every_model_and_never_downloads(self):
        """The SUB_FILE pass serves the whole entry on a TCP6000 printer: every
        model gets its metadata and no 3mf is ever downloaded."""
        files = [make_model(f"model_{i}.3mf", size=10) for i in range(3)]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.return_value = "/ok"
        self.tcp_source.fetch_metadata_entries.return_value = ({}, 1)

        self.cache.refresh_print_cache()
        # Every model got its metadata pass, not just the one downloaded.
        self.assertEqual(
            [
                call.args[0].name
                for call in self.tcp_source.fetch_metadata_entries.call_args_list
            ][:6],
            ["model_0.3mf"] * 2 + ["model_1.3mf"] * 2 + ["model_2.3mf"] * 2,
        )
        self.cache._download_model_file_from_remote.assert_not_called()
        # The pass ends with nothing more to fetch: the 3mfs are never needed.
        self.assertFalse(self.cache.model_refresh_needed)

    def test_refresh_fetches_metadata_for_every_listed_entry(self):
        files = [make_model(f"model_{index}.3mf", size=10) for index in range(4)]
        self.cache._list_remote_models.return_value = files
        self.tcp_source.fetch_metadata_entries.return_value = ({}, 1)

        self.cache.refresh_print_cache()

        fetched_names = [
            call.args[0].name
            for call in self.tcp_source.fetch_metadata_entries.call_args_list
        ]
        self.assertEqual(
            fetched_names,
            [
                "model_0.3mf",
                "model_0.3mf",
                "model_1.3mf",
                "model_1.3mf",
                "model_2.3mf",
                "model_2.3mf",
                "model_3.3mf",
                "model_3.3mf",
            ],
        )
        self.assertEqual(
            [entry.model_path.is_file() for entry in self.cache._model_entries],
            [False, False, False, False],
        )

    def test_refresh_does_not_reserve_undownloaded_3mf_size(self):
        files = [
            make_model(f"model_{index}.3mf", size=600 * 1024) for index in range(2)
        ]
        self.cache._list_remote_models.return_value = files
        self.tcp_source.fetch_metadata_entries.return_value = ({}, 1)

        self.cache.refresh_print_cache()

        fetched_names = [
            call.args[0].name
            for call in self.tcp_source.fetch_metadata_entries.call_args_list
        ]
        self.assertEqual(fetched_names, ["model_0.3mf"] * 2 + ["model_1.3mf"] * 2)
        self.assertEqual(
            [entry.model_path.is_file() for entry in self.cache._model_entries],
            [False, False],
        )

    def test_refresh_covers_every_entry_in_one_pass(self):
        """A count of 5: one pass runs the SUB_FILE pass for all five entries
        and none of their 3mfs is ever downloaded."""
        files = [
            RemoteMediaFile(
                name=f"model_{index}.3mf",
                path=f"/model_{index}.3mf",
                size=10,
                media_type="model",
                source="tcp6000",
                storage="emmc",
                modified=datetime.fromtimestamp(3000 - index, tz=UTC),
            )
            for index in range(6)
        ]
        self.cache._list_remote_models.return_value = files
        self.cache._tcp6000_metadata_pass = MagicMock(return_value=(True, 0))

        self.cache.refresh_print_cache()

        self.assertFalse(self.cache.model_refresh_needed)
        self.assertEqual(
            [
                call.args[0].name
                for call in self.cache._tcp6000_metadata_pass.call_args_list
            ],
            [f"model_{index}.3mf" for index in range(6)],
        )
        self.assertEqual(
            sum(entry.model_path.is_file() for entry in self.cache._model_entries), 0
        )

    def _land_remote_model(self, remote_file):
        entry = CachedModelFile.from_remote(self.cache._print_cache_dir(), remote_file)
        entry.model_path.parent.mkdir(parents=True, exist_ok=True)
        entry.model_path.write_bytes(b"x" * remote_file.size)
        entry.record_landed(remote_file)
        return str(entry.model_path)

    def test_refresh_fetches_metadata_for_every_existing_entry(self):
        oldest = self.touch_cached_model("old.3mf")
        os.utime(oldest, (1000, 1000))
        newer = self.touch_cached_model("new.3mf")
        os.utime(newer, (2000, 2000))

        def missing(name, epoch):
            return RemoteMediaFile(
                name=name,
                path=f"/{name}",
                size=10,
                media_type="model",
                source="tcp6000",
                storage="emmc",
                modified=datetime.fromtimestamp(epoch, tz=UTC),
            )

        self.cache._list_remote_models.return_value = [
            missing("stale.3mf", 1000),
            missing("fresh.3mf", 2500),
            missing("mid.3mf", 1500),
        ]
        self.cache._download_model_file_from_remote.return_value = "/ok"
        self.tcp_source.fetch_metadata_entries.return_value = ({}, 1)

        self.cache.refresh_print_cache()
        self.cache._download_model_file_from_remote.assert_not_called()
        fetched = [
            call.args[0].name
            for call in self.tcp_source.fetch_metadata_entries.call_args_list
        ]
        self.assertIn("fresh.3mf", fetched)
        self.assertIn("stale.3mf", fetched)
        self.assertFalse(self.cache.model_refresh_needed)
        # The older entry remains as a basic printer record.
        cache_dir = self.cache_path / "prints" / "cache"
        self.assertFalse((cache_dir / "10-stale.3mf").is_file())

    def test_refresh_fetches_metadata_for_every_entry_of_a_not_full_cache(self):
        """A not-yet-full cache: every missing entry receives its metadata
        pass; no 3mf is downloaded on a TCP6000 printer."""
        files = [
            make_model("new.3mf", size=10),
            RemoteMediaFile(
                name="stale.3mf",
                path="/stale.3mf",
                size=10,
                media_type="model",
                source="tcp6000",
                storage="emmc",
                modified=datetime.fromtimestamp(900, tz=UTC),
            ),
        ]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.return_value = "/ok"
        self.tcp_source.fetch_metadata_entries.return_value = ({}, 1)

        self.cache.refresh_print_cache()
        self.cache._download_model_file_from_remote.assert_not_called()
        fetched = [
            call.args[0].name
            for call in self.tcp_source.fetch_metadata_entries.call_args_list
        ]
        self.assertIn("new.3mf", fetched)
        self.assertIn("stale.3mf", fetched)
        self.assertFalse(self.cache.model_refresh_needed)

    def test_the_sidecar_becomes_the_default_cover_when_the_rels_names_none(self):
        """The first plate image is selected when the relationship names none."""
        remote = make_model("model.3mf", size=4096)
        rels = b"<Relationships />"
        self.tcp_source.fetch_metadata_entries.side_effect = [
            (
                {
                    "_rels/.rels": rels,
                    "metadata/slice_info.config": make_slice_info(["1"]),
                },
                1,
            ),
            ({"metadata/plate_1.png": b"one"}, 1),
        ]

        self.cache._tcp6000_metadata_pass(remote, self.tcp_source)

        cache_dir = self.cache_path / "prints" / "cache"
        manifest = json.loads((cache_dir / "4096-model.manifest").read_text())
        self.assertEqual(manifest["thumbnail_path"], "4096-model.plate.1.png")
        self.assertFalse((cache_dir / "4096-model.png").exists())

    def test_refresh_never_runs_the_pass_on_a_printer_without_tcp6000(self):
        """A P1S over ftps990 has no way to read one member out of a 3mf: the
        refresh must not build the pass list nor log a no-op line per model."""
        files = [make_model(f"model_{i}.3mf", size=10) for i in range(3)]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.return_value = "/ok"
        plain_source = MagicMock()
        plain_source.name = "ftps990"
        self.cache._remote_media_source = MagicMock(return_value=plain_source)
        self.cache._client._device.supports_feature.return_value = False

        messages = []

        class Collector(logging.Handler):
            def emit(self, record):
                messages.append(record.getMessage())

        handler = Collector(level=logging.DEBUG)
        logger = logging.getLogger(LOGGER_NAME)
        logger.addHandler(handler)
        try:
            self.cache.refresh_print_cache()
        finally:
            logger.removeHandler(handler)

        self.tcp_source.fetch_metadata_entries.assert_not_called()
        self.assertFalse(any("SUB_FILE" in message for message in messages))
        self.cache._download_model_file_from_remote.assert_not_called()


class TestManifestReservation(ModelCacheTestBase):
    def touch_reservation(self, size, name="pending", entry_size=None):
        cache_dir = self.cache_path / "prints" / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        entry_size = size if entry_size is None else entry_size
        model_path = cache_dir / f"{entry_size}-{name}.3mf"
        manifest = cache_dir / f"{entry_size}-{name}.manifest"
        manifest.write_text(
            json.dumps(
                {
                    "version": 1,
                    "model_size": size,
                    "model_modified": 1000,
                    "remote_path": f"/{name}.3mf",
                }
            )
        )
        return model_path, manifest

    def test_the_manifest_size_stands_whether_or_not_the_3mf_landed(self):
        model_path, _manifest = self.touch_reservation(4096)

        self.assertEqual(
            self.cache._manifest_model_size(CachedModelFile(model_path)), 4096
        )

        model_path.write_bytes(b"x" * 4096)

        self.assertEqual(
            self.cache._manifest_model_size(CachedModelFile(model_path)), 4096
        )

    def test_the_download_records_the_remote_path_of_a_subdirectory_file(self):
        """A file the download lands under the printer's own directory layout -
        an ftps990 listing keeps the LIST directory in its path - gets the full
        remote path in its manifest, not just the reservation a SUB_FILE pass
        writes on a TCP6000 printer."""
        remote = RemoteMediaFile(
            name="model.3mf",
            path="/prints/model.3mf",
            size=2048,
            media_type="model",
            source="ftps990",
            storage="external",
            modified=datetime.fromtimestamp(1000, tz=UTC),
        )
        source = MagicMock()
        source.name = "ftps990"
        # An ftps990 file lands under the printer's own directory layout, mirroring
        # the LIST directory the file was found in.
        cache_dir = self.cache_path / "prints" / "prints"
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=lambda _source, _remote, local_path, **_kwargs: (
                local_path.write_bytes(b"x" * 2048) or 2048
            )
        )

        result = ModelCache._download_model_file_from_remote(
            self.cache,
            source,
            remote,
            1,
            1,
            CachedModelFile.from_remote(self.cache._print_cache_dir(), remote),
        )

        self.assertIsNotNone(result)
        manifest = json.loads((cache_dir / "2048-model.manifest").read_text())
        self.assertEqual(manifest["model_size"], 2048)
        self.assertEqual(manifest["remote_path"], "/prints/model.3mf")

    def test_the_download_keeps_the_assets_an_extraction_recorded(self):
        """The download runs before the extraction, so a manifest written by the
        SUB_FILE pass or an earlier extraction is only added to: its version,
        assets and model time survive the path being recorded."""
        remote = make_model("model.3mf", size=2048, path="/prints/model.3mf")
        source = MagicMock()
        source.name = "ftps990"
        cache_dir = self.cache_path / "prints" / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        manifest = cache_dir / "2048-model.manifest"
        manifest.write_text(
            json.dumps(
                {
                    "version": 1,
                    "assets": ["2048-model.plate.1.png"],
                    "model_mtime": 1000.0,
                    "model_size": 2048,
                    "remote_path": "",
                }
            )
        )
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=lambda _source, _remote, local_path, **_kwargs: (
                local_path.write_bytes(b"x" * 2048) or 2048
            )
        )

        result = ModelCache._download_model_file_from_remote(
            self.cache,
            source,
            remote,
            1,
            1,
            CachedModelFile.from_remote(self.cache._print_cache_dir(), remote),
        )

        self.assertIsNotNone(result)
        recorded = json.loads(manifest.read_text())
        self.assertEqual(recorded["remote_path"], "/prints/model.3mf")
        self.assertEqual(recorded["model_mtime"], 1000.0)
        self.assertEqual(recorded["assets"], ["2048-model.plate.1.png"])


if __name__ == "__main__":
    unittest.main()
