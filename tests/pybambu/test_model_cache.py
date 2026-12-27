"""Tests for ModelCache: cache filling, limits and the models-before-timelapses order."""

import json
import os
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import RemoteMediaFile
from pybambu.model_cache import ModelCache

LOGGER_NAME = "pybambu"


def make_client(cache_path, **overrides):
    client = MagicMock()
    client.cache_path = str(cache_path)
    client._test_mode = False
    client._print_cache_count = 10
    client._print_cache_max_mb = 0
    client._timelapse_cache_count = 3
    client.model_download_enabled = True
    for key, value in overrides.items():
        setattr(client, key, value)
    return client


def make_model(name, size=100, source="tcp6000", storage="emmc", path=None):
    return RemoteMediaFile(
        name=name,
        path=path or f"/{name}",
        size=size,
        media_type="model",
        source=source,
        storage=storage,
    )


def make_video(name, size=100, source="tcp6000", storage="emmc", path=None):
    return RemoteMediaFile(
        name=name,
        path=path or f"/timelapse/{name}",
        size=size,
        media_type="timelapse",
        source=source,
        storage=storage,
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
        self.print_job.last_timelapse_path = None
        self.print_job._is_printing.return_value = False
        self.cache = ModelCache(self.print_job)
        # Everything printer-facing is mocked on the cache: the listing, the download,
        # the media sources and the task re-match all live on the cache now.
        self.cache._list_remote_models = MagicMock(return_value=[])
        self.cache._download_model_file_from_remote = MagicMock()
        self.cache._apply_active_print_model = MagicMock()
        self.cache._cached_model_file = MagicMock(return_value=None)
        self.cache._remote_file_is_stable = MagicMock(return_value=True)
        self.source = MagicMock()
        self.source.name = "tcp6000"
        self.cache._remote_media_sources = MagicMock(return_value=[self.source])
        self.cache._close_remote_media_sources = MagicMock()

    def tearDown(self):
        self._temp_dir.cleanup()

    def touch_cached_model(self, filename, size=100):
        prints_dir = self.cache_path / "prints"
        prints_dir.mkdir(parents=True, exist_ok=True)
        path = prints_dir / filename
        path.write_bytes(b"x" * size)
        return path

    def touch_cached_video(self, filename, size=100, subdir="internal"):
        timelapse_dir = self.cache_path / "timelapse" / subdir
        timelapse_dir.mkdir(parents=True, exist_ok=True)
        path = timelapse_dir / filename
        path.write_bytes(b"x" * size)
        return path


class TestFileWouldBeKept(ModelCacheTestBase):
    def test_zero_count_keeps_nothing(self):
        self.client._print_cache_count = 0
        self.assertFalse(self.cache._file_would_be_kept(make_model("a.3mf")))

    def test_unlimited_count_keeps_anything(self):
        self.client._print_cache_count = -1
        for i in range(5):
            self.touch_cached_model(f"model_{i}.3mf")
        self.assertTrue(self.cache._file_would_be_kept(make_model("new.3mf")))

    def test_empty_cache_keeps_anything(self):
        self.assertTrue(self.cache._file_would_be_kept(make_model("a.3mf")))

    def test_ignores_files_that_are_not_models(self):
        self.client._print_cache_count = 0
        timelapse_dir = self.cache_path / "timelapse" / "internal"
        timelapse_dir.mkdir(parents=True)
        (timelapse_dir / "video.mp4").write_bytes(b"v")
        # Still False: the count limit of 0 keeps nothing regardless.
        self.assertFalse(self.cache._file_would_be_kept(make_model("a.3mf")))

    def test_older_than_the_oldest_cached_file_is_skipped(self):
        self.client._print_cache_count = 1
        oldest = self.touch_cached_model("old.3mf")
        os.utime(oldest, (1000, 1000))
        # Older than the oldest cached file: pruning would only delete it again.
        remote = RemoteMediaFile(
            name="older.3mf",
            path="/older.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(900, tz=UTC),
        )
        self.assertFalse(self.cache._file_would_be_kept(remote))

    def test_newer_than_the_oldest_cached_file_is_always_kept(self):
        self.client._print_cache_count = 1
        oldest = self.touch_cached_model("old.3mf")
        os.utime(oldest, (1000, 1000))
        newer = RemoteMediaFile(
            name="new.3mf",
            path="/new.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(2000, tz=UTC),
        )
        self.assertTrue(self.cache._file_would_be_kept(newer))

    def test_older_file_over_the_size_limit_is_skipped(self):
        self.client._print_cache_count = 100
        self.client._print_cache_max_mb = 1
        oldest = self.touch_cached_model("old.3mf", size=1024 * 1024)
        os.utime(oldest, (1000, 1000))
        remote = RemoteMediaFile(
            name="old_size.3mf",
            path="/old_size.3mf",
            size=600 * 1024,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(1000),
        )
        self.assertFalse(self.cache._file_would_be_kept(remote))

    def test_newer_file_over_the_size_limit_is_kept(self):
        self.client._print_cache_count = 100
        self.client._print_cache_max_mb = 1
        oldest = self.touch_cached_model("old.3mf", size=1024 * 1024)
        os.utime(oldest, (1000, 1000))
        newer = RemoteMediaFile(
            name="new.3mf",
            path="/new.3mf",
            size=600 * 1024,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(2000),
        )
        self.assertTrue(self.cache._file_would_be_kept(newer))


class TestRefreshPrintCache(ModelCacheTestBase):
    def test_downloads_only_the_first_missing_file(self):
        """One refresh downloads at most one file; further ones come from later refreshes."""
        files = [make_model(f"model_{i}.3mf", size=10) for i in range(4)]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.return_value = "/ok"

        found_new = self.cache.refresh_print_cache()

        self.assertTrue(found_new)
        self.assertEqual(self.cache._download_model_file_from_remote.call_count, 1)
        self.assertEqual(
            self.cache._download_model_file_from_remote.call_args.args[1].name,
            "model_0.3mf",
        )

    def test_downloads_the_one_missing_file(self):
        files = [make_model("cached.3mf"), make_model("cached2.3mf")]
        self.cache._list_remote_models.return_value = files
        self.cache._cached_model_file.side_effect = lambda remote_file: (
            "/cache/prints/x" if remote_file.name == "cached.3mf" else None
        )
        # Only cached2.3mf is missing.
        self.cache._download_model_file_from_remote.return_value = "/ok"

        self.assertTrue(self.cache.refresh_print_cache())

        names = [
            call.args[1].name
            for call in self.cache._download_model_file_from_remote.call_args_list
        ]
        self.assertEqual(names, ["cached2.3mf"])

    def test_all_cached_downloads_nothing(self):
        files = [make_model("cached.3mf")]
        self.cache._list_remote_models.return_value = files
        self.cache._cached_model_file.return_value = "/cache/prints/cached.3mf"

        found_new = self.cache.refresh_print_cache()

        self.assertFalse(found_new)
        self.cache._download_model_file_from_remote.assert_not_called()

    def test_skips_files_whose_source_is_not_available(self):
        files = [make_model("no_source.3mf", source="other"), make_model("ok.3mf")]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.return_value = "/ok"

        self.cache.refresh_print_cache()

        names = [
            call.args[1].name
            for call in self.cache._download_model_file_from_remote.call_args_list
        ]
        self.assertEqual(names, ["ok.3mf"])

    def test_stops_when_a_download_fails(self):
        files = [make_model(f"model_{i}.3mf") for i in range(3)]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.return_value = None

        found_new = self.cache.refresh_print_cache()

        # A refused file means the rest are likely to fail too: stop after the first miss.
        self.assertFalse(found_new)
        self.assertEqual(self.cache._download_model_file_from_remote.call_count, 1)

    def test_skips_a_file_the_limits_would_prune(self):
        """A file no newer than the oldest cached one is left alone: downloading it
        would only be pruned again."""
        self.client._print_cache_count = 2
        oldest = self.touch_cached_model("old.3mf")
        os.utime(oldest, (1000, 1000))
        newer = self.touch_cached_model("new.3mf")
        os.utime(newer, (2000, 2000))
        stale = RemoteMediaFile(
            name="stale.3mf",
            path="/stale.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(1000, tz=UTC),
        )
        self.cache._list_remote_models.return_value = [stale]

        found_new = self.cache.refresh_print_cache()

        self.assertFalse(found_new)
        self.cache._download_model_file_from_remote.assert_not_called()

    def test_prunes_history_after_a_new_file(self):
        self.cache._list_remote_models.return_value = [make_model("fresh.3mf")]
        self.cache._download_model_file_from_remote.return_value = "/ok"
        self.cache.prune_print_history_files = MagicMock()

        self.cache.refresh_print_cache()

        self.cache.prune_print_history_files.assert_called_once_with()

    def test_re_matches_the_task_when_a_new_file_landed(self):
        """A downloaded file may be the active print's own, so the task match is
        re-run against the cache and the new file is announced."""
        self.cache._list_remote_models.return_value = [make_model("fresh.3mf")]
        self.cache._download_model_file_from_remote.return_value = "/ok"

        self.cache.refresh_print_cache()

        self.cache._apply_active_print_model.assert_called_once_with()
        self.client.callback.assert_any_call("cache_new_file")

    def test_does_not_re_match_when_nothing_new_landed(self):
        self.cache._list_remote_models.return_value = [make_model("cached.3mf")]
        self.cache._cached_model_file.return_value = "/cache/prints/cached.3mf"

        self.cache.refresh_print_cache()

        self.cache._apply_active_print_model.assert_not_called()
        self.client.callback.assert_not_called()

    def test_recreates_missing_sidecars_of_a_cached_model(self):
        """A cached 3mf whose sidecars were deleted gets them back without a download."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.png").read_bytes(), b"cover"
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.slice_info.config").read_bytes(),
            b"<config/>",
        )
        self.cache._download_model_file_from_remote.assert_not_called()

    def test_recreation_only_writes_the_sidecars_that_are_missing(self):
        """An extraction fills in the sidecars that are missing and leaves the ones
        already on disk alone - except the cover, which is always rewritten from
        the archive because what is on disk may be a wrong image."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        (model_path.parent / "2147-Cube.gcode.png").write_bytes(b"existing")
        os.utime(model_path.parent / "2147-Cube.gcode.png", (1500, 1500))

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.png").read_bytes(), b"cover"
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.slice_info.config").read_bytes(),
            b"<config/>",
        )

    def test_sidecars_are_re_stamped_to_the_3mf_time(self):
        """A sidecar whose time drifted from the 3mf's is fixed up; the cover is
        rewritten from the archive as always."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        os.utime(model_path, (1500, 1500))
        sidecar = model_path.parent / "2147-Cube.gcode.png"
        sidecar.write_bytes(b"existing")
        os.utime(sidecar, (1000, 1000))

        self.cache.refresh_print_cache()

        self.assertEqual(sidecar.read_bytes(), b"cover")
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
        self.assertEqual(manifest["version"], 1)
        self.assertIn("2147-Cube.gcode.png", manifest["assets"])
        self.assertIn("2147-Cube.gcode.slice_info.config", manifest["assets"])

    def test_the_manifest_carries_the_model_time_it_was_extracted_from(self):
        """The manifest records the 3mf's time so a later rewrite of it is noticed."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")

        self.cache.refresh_print_cache()

        manifest = json.loads(
            (model_path.parent / "2147-Cube.gcode.manifest").read_text()
        )
        self.assertAlmostEqual(manifest["model_mtime"], model_path.stat().st_mtime)

    def test_a_rewritten_model_is_extracted_again_even_with_a_current_manifest(self):
        """A version-matched manifest no longer matching the 3mf's time means the
        3mf was rewritten, so the sidecars it now carries are extracted again."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")

        self.cache.refresh_print_cache()
        self.cache._apply_active_print_model.reset_mock()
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
        again, rewriting the cover from the archive, and every sidecar lands on
        the 3mf's time."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        (model_path.parent / "2147-Cube.gcode.manifest").write_text(
            json.dumps({"version": 1, "assets": []})
        )
        for name in (
            "2147-Cube.gcode.png",
            "2147-Cube.gcode.slice_info.config",
            "2147-Cube.gcode.manifest",
        ):
            sidecar = model_path.parent / name
            sidecar.write_bytes(b"existing")
            os.utime(sidecar, (1000, 1000))

        self.cache.refresh_print_cache()

        # The cover was rewritten from the archive; the slice info already existed
        # and was left alone.
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.png").read_bytes(), b"cover"
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.slice_info.config").read_bytes(),
            b"existing",
        )
        for name in (
            "2147-Cube.gcode.png",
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

        self.cache.refresh_print_cache()

        for name in (
            "2147-Cube.gcode.png",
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
        self.cache._apply_active_print_model.reset_mock()

        self.cache.refresh_print_cache()

        self.assertFalse((model_path.parent / "2147-Cube.gcode.jpg").exists())
        self.assertTrue((model_path.parent / "2147-Cube.gcode.manifest").exists())
        self.cache._apply_active_print_model.assert_not_called()

    def test_a_mismatched_assets_version_runs_the_full_extraction_again(self):
        """A manifest from another version of the extraction scheme is ignored:
        the missing sidecars are extracted again."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        (model_path.parent / "2147-Cube.gcode.manifest").write_text(
            json.dumps({"version": 0, "assets": []})
        )

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.png").read_bytes(), b"cover"
        )
        manifest = json.loads(
            (model_path.parent / "2147-Cube.gcode.manifest").read_text()
        )
        self.assertEqual(manifest["version"], 1)

    def test_a_stale_version_overwrites_the_cover_with_the_plate_image(self):
        """A cache written by another version can hold a pick image under the
        cover's name. The version mismatch re-extracts and overwrites it with
        the real plate_N.png entry, and the pick sidecar with its own."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/plate_1.png", b"cover")
            archive.writestr("Metadata/pick_0.png", b"pick")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        # What an older version left behind: the pick image written over the cover.
        (model_path.parent / "2147-Cube.gcode.png").write_bytes(b"pick")
        (model_path.parent / "2147-Cube.gcode.manifest").write_text(
            json.dumps(
                {
                    "version": 0,
                    "assets": ["2147-Cube.gcode.png"],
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
            (model_path.parent / "2147-Cube.gcode.png").read_bytes(), b"cover"
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.pick.png").read_bytes(), b"pick"
        )
        manifest = json.loads(
            (model_path.parent / "2147-Cube.gcode.manifest").read_text()
        )
        self.assertEqual(manifest["version"], 1)

    def test_an_up_to_date_assets_manifest_skips_the_extraction(self):
        """With a manifest at the current version, no sidecar is scanned or written
        and the task match is not re-run."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        (model_path.parent / "2147-Cube.gcode.manifest").write_text(
            json.dumps(
                {
                    "version": 1,
                    "assets": [],
                    "model_mtime": model_path.stat().st_mtime,
                }
            )
        )

        self.cache.refresh_print_cache()
        self.cache._apply_active_print_model.reset_mock()

        self.cache.refresh_print_cache()

        self.assertFalse((model_path.parent / "2147-Cube.gcode.png").exists())
        self.cache._apply_active_print_model.assert_not_called()

    def test_a_pick_image_never_overwrites_the_cover(self):
        """pick_N.png are pick images, not the cover. Only plate_1.png is the
        cover, so a missing .png sidecar is restored from the plate entry, and
        the pick image goes to {name}.pick.png of its own."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/plate_1.png", b"cover")
            archive.writestr("Metadata/pick_0.png", b"pick")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.png").read_bytes(), b"cover"
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.pick.png").read_bytes(), b"pick"
        )

    def test_a_pick_image_never_fills_the_cover_sidecar(self):
        """An archive with only a pick image leaves the .png cover sidecar
        missing: the pick image is not a cover, so it is not written there."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/pick_0.png", b"pick")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertFalse((model_path.parent / "2147-Cube.gcode.png").exists())
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.pick.png").read_bytes(), b"pick"
        )

    def test_an_unrelated_png_never_fills_the_cover_sidecar(self):
        """The cover is only ever a plate_N.png entry. An archive whose only png
        is an arbitrary entry named in neither the slice info nor plate_1 leaves
        the .png cover sidecar missing."""
        from io import BytesIO
        from zipfile import ZipFile

        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("Metadata/slice_info.config", b"<config/>")
            archive.writestr("Metadata/preview.png", b"unrelated")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertFalse((model_path.parent / "2147-Cube.gcode.png").exists())

    def test_the_slice_info_plate_picks_the_cover(self):
        """The slice info names the plate whose png is the cover, so plate_2.png
        is written even when plate_1.png is also in the archive."""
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
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.png").read_bytes(), b"two"
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.pick.png").read_bytes(), b"pick"
        )

    def test_extracts_the_plate_image_family_and_fixed_metadata(self):
        """The plate image family follows the cover's plate, and the fixed-name
        Metadata/ entries land next to the 3mf under their own names."""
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
            archive.writestr("Metadata/project_settings.config", b"settings")
            archive.writestr("Metadata/model_settings.config", b"model")
            archive.writestr("Metadata/filament_sequence.json", b"[]")
            archive.writestr("Metadata/cut_information.xml", b"<cut/>")
        model_path = self.cache_path / "prints" / "cache" / "2147-Cube.gcode.3mf"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(buffer.getvalue())
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        expected = {
            "2147-Cube.gcode.plate.png": b"cover",
            "2147-Cube.gcode.plate_small.png": b"small",
            "2147-Cube.gcode.plate_no_light.png": b"no_light",
            "2147-Cube.gcode.top.png": b"top",
            "2147-Cube.gcode.plate.json": b"{}",
            "2147-Cube.gcode.plate.gcode.md5": b"checksum",
            "2147-Cube.gcode.project_settings.config": b"settings",
            "2147-Cube.gcode.model_settings.config": b"model",
            "2147-Cube.gcode.filament_sequence.json": b"[]",
            "2147-Cube.gcode.cut_information.xml": b"<cut/>",
        }
        for name, content in expected.items():
            self.assertEqual((model_path.parent / name).read_bytes(), content, name)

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
        """The family is the plate the cover came from: with the slice info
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
        self.cache._list_remote_models.return_value = [
            make_model("Cube.gcode.3mf", size=2147)
        ]
        self.cache._cached_model_file.return_value = str(model_path)

        self.cache.refresh_print_cache()

        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.png").read_bytes(), b"two"
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate_small.png").read_bytes(),
            b"two-small",
        )
        self.assertEqual(
            (model_path.parent / "2147-Cube.gcode.plate.json").read_bytes(),
            b"two-json",
        )
        self.assertFalse((model_path.parent / "2147-Cube.gcode.top.png").exists())

    def test_prune_removes_the_fixed_name_sidecars(self):
        """The fixed-name Metadata sidecars are pruned with their 3mf, like the
        extension-based ones."""
        model_path = self._write_cached_3mf("Cube.gcode.3mf")
        for name in (
            "2147-Cube.gcode.project_settings.config",
            "2147-Cube.gcode.cut_information.xml",
        ):
            (model_path.parent / name).write_bytes(b"x")

        self.cache._prune_print_history(keep=0)

        self.assertFalse(model_path.exists())
        self.assertFalse(
            (model_path.parent / "2147-Cube.gcode.project_settings.config").exists()
        )
        self.assertFalse(
            (model_path.parent / "2147-Cube.gcode.cut_information.xml").exists()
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
        model_path.write_bytes(buffer.getvalue())
        self.cache._list_remote_models.return_value = [make_model(filename, size=2147)]
        self.cache._cached_model_file.return_value = str(model_path)
        return model_path

    def test_closes_sources_even_when_listing_fails(self):
        self.cache._list_remote_models.side_effect = RuntimeError("ftp down")

        with self.assertRaises(RuntimeError):
            self.cache.refresh_print_cache()

        self.cache._close_remote_media_sources.assert_called_once()


class TestTimelapseCacheNeedsPopulation(ModelCacheTestBase):
    def test_false_while_printing(self):
        self.print_job._is_printing.return_value = True

        self.assertFalse(self.cache._timelapse_cache_needs_population())

    def test_false_when_last_timelapse_file_still_exists(self):
        video = self.touch_cached_video("done.mp4")
        self.print_job.last_timelapse_path = str(video)

        self.assertFalse(self.cache._timelapse_cache_needs_population())

    def test_true_when_timelapse_cache_is_short(self):
        self.client._timelapse_cache_count = 2
        self.touch_cached_video("only.mp4")

        self.assertTrue(self.cache._timelapse_cache_needs_population())

    def test_false_when_timelapse_cache_is_full(self):
        self.client._timelapse_cache_count = 1
        self.touch_cached_video("full.mp4")

        self.assertFalse(self.cache._timelapse_cache_needs_population())

    def test_true_when_no_timelapse_dir(self):
        self.client._timelapse_cache_count = 3

        self.assertTrue(self.cache._timelapse_cache_needs_population())


class TestDownloadTimelapseGate(ModelCacheTestBase):
    def test_test_mode_does_nothing(self):
        self.client._test_mode = True

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse"
        ) as download_mock:
            self.cache._download_timelapse()

        download_mock.assert_not_called()

    def test_ftp_disabled_does_nothing(self):
        self.client.ftp_enabled = False

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse"
        ) as download_mock:
            self.cache._download_timelapse()

        download_mock.assert_not_called()

    def test_zero_count_disables(self):
        self.client._timelapse_cache_count = 0

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse"
        ) as download_mock:
            self.cache._download_timelapse()

        download_mock.assert_not_called()

    def test_printing_does_not_fetch_timelapse(self):
        self.print_job._is_printing.return_value = True

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse"
        ) as download_mock:
            self.cache._download_timelapse()

        download_mock.assert_not_called()

    def test_fetches_timelapse_when_needed(self):
        self.client._timelapse_cache_count = 1

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse"
        ) as download_mock:
            self.cache._download_timelapse()

        download_mock.assert_called_once()


class TestAsyncDownloadTimelapse(ModelCacheTestBase):
    def run_download(self, videos):
        self.cache._collect_remote_files = MagicMock(return_value=videos)
        self.cache._remote_file_is_stable = MagicMock(return_value=True)
        if not isinstance(
            getattr(self.cache, "_download_remote_file_atomic", None), MagicMock
        ):
            self.cache._download_remote_file_atomic = MagicMock()
        self.cache.prune_timelapse_files = MagicMock()
        self.cache._async_download_timelapse()

    def download_writes(self, source, remote_file, local_path, **kwargs):
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(b"v" * remote_file.size)
        return remote_file.size

    def test_downloads_every_uncached_video_in_listed_order(self):
        videos = [make_video(f"video_{i}.mp4") for i in range(3)]
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=self.download_writes
        )

        self.run_download(videos)

        downloaded = [
            call.args[1].name
            for call in self.cache._download_remote_file_atomic.call_args_list
            if call.args[1].name.endswith(".mp4")
        ]
        self.assertEqual(downloaded, ["video_0.mp4", "video_1.mp4", "video_2.mp4"])

    def test_cached_file_records_path_without_download(self):
        self.client._timelapse_cache_count = 1
        video = make_video("cached.mp4")
        local = self.touch_cached_video("cached.mp4")
        os.utime(local, None)
        self.print_job.last_timelapse_path = None

        self.run_download([video])

        self.cache._download_remote_file_atomic.assert_not_called()
        self.assertEqual(self.print_job.last_timelapse_path, str(local))
        self.client.callback.assert_any_call("event_timelapse_downloaded")

    def test_cached_path_not_overwritten_when_already_set(self):
        self.client._timelapse_cache_count = 1
        video = make_video("cached.mp4")
        self.touch_cached_video("cached.mp4")
        other = self.cache_path / "other.mp4"
        other.write_bytes(b"o")
        self.print_job.last_timelapse_path = str(other)

        self.run_download([video])

        self.assertEqual(self.print_job.last_timelapse_path, str(other))

    def test_size_mismatch_re_downloads(self):
        self.client._timelapse_cache_count = 2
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
        self.assertEqual(1, len(video_calls))
        self.assertEqual(local.stat().st_size, 200)

    def test_size_mismatch_file_is_re_downloaded_even_over_the_count(self):
        # Pruning evicts older videos, so a stale local copy is replaced, never left alone.
        self.client._timelapse_cache_count = 1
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
        self.assertEqual(1, len(video_calls))
        self.assertEqual(local.stat().st_size, 200)

    def test_warns_when_nothing_downloaded(self):
        self.client._timelapse_cache_count = 1
        video = make_video("broken.mp4")
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=RuntimeError("ftp")
        )

        with self.assertLogs(LOGGER_NAME, level="WARNING") as logs:
            self.run_download([video])

        self.assertIn("broken.mp4", logs.records[0].getMessage())

    def test_no_warning_when_a_later_candidate_lands(self):
        self.client._timelapse_cache_count = 2
        broken = make_video("broken.mp4")
        good = make_video("good.mp4")
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=[
                RuntimeError("ftp"),
                lambda source, remote_file, local_path, **kwargs: (
                    local_path.write_bytes(b"v")
                ),
            ]
        )

        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            self.run_download([broken, good])

    def test_prunes_timelapses_after_download(self):
        self.client._timelapse_cache_count = 1
        self.run_download([])

        self.cache.prune_timelapse_files.assert_called_once()

    def test_closes_sources_even_without_candidates(self):
        self.cache._collect_remote_files = MagicMock(return_value=[])

        self.cache._async_download_timelapse()

        self.cache._close_remote_media_sources.assert_called_once()


class TestRefreshPrintCacheAsync(ModelCacheTestBase):
    def tearDown(self):
        ModelCache._ftpThread = None
        ModelCache._printCacheRunAgain = False
        super().tearDown()

    def test_defers_when_media_thread_running(self):
        self.cache._ftpThread = MagicMock()
        self.cache._printCacheRunAgain = False

        with unittest.mock.patch.object(
            ModelCache, "refresh_print_cache"
        ) as refresh_mock:
            self.cache.refresh_print_cache_async()

        self.assertTrue(self.cache._printCacheRunAgain)
        refresh_mock.assert_not_called()

    def test_refreshes_and_clears_thread(self):
        ModelCache._ftpThread = None
        ModelCache._printCacheRunAgain = False
        self.cache._list_remote_models.return_value = []

        with unittest.mock.patch.object(
            ModelCache, "refresh_print_cache"
        ) as refresh_mock:
            self.cache.refresh_print_cache_async()

        refresh_mock.assert_called_once()
        self.assertIsNone(ModelCache._ftpThread)

    def test_exception_does_not_leave_thread_set(self):
        ModelCache._ftpThread = None
        ModelCache._printCacheRunAgain = False
        self.cache._list_remote_models.side_effect = RuntimeError("boom")

        self.cache.refresh_print_cache_async()

        self.assertIsNone(ModelCache._ftpThread)


class TestFindCachedModel(ModelCacheTestBase):
    def test_matches_by_task_name_with_size_prefix(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Hase / Osterhase"
        cached = self.touch_cached_model("12345-Hase 2f Osterhase.gcode.3mf")

        result = self.cache._find_cached_model()

        self.assertEqual(result, str(cached))

    def test_newest_match_wins(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Cube"
        old = self.touch_cached_model("1-Cube.gcode.3mf")
        new = self.touch_cached_model("2-Cube.gcode.3mf")
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))

        result = self.cache._find_cached_model()

        self.assertEqual(result, str(new))

    def test_fallback_pattern_matches_separator_differences(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Mini Hase / Osterhase"
        cached = self.touch_cached_model("Mini_Hase_Osterhase.3mf")

        result = self.cache._find_cached_model()

        self.assertEqual(result, str(cached))

    def test_nothing_matched_returns_none(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Cube"
        self.touch_cached_model("Other.3mf")

        self.assertIsNone(self.cache._find_cached_model())

    def test_touches_matched_file(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Cube"
        cached = self.touch_cached_model("Cube.gcode.3mf")
        os.utime(cached, (1000, 1000))

        self.cache._find_cached_model()

        self.assertGreater(cached.stat().st_mtime, 1001)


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
        # The base class mocks _cached_model_file; these tests need the real lookup.
        self.cache._cached_model_file = ModelCache._cached_model_file.__get__(
            self.cache
        )
        # make_model() uses the tcp6000 source, whose cache lives under prints/cache.
        path = self.cache_path / "prints" / "cache" / "100-Cube.gcode.3mf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 100)
        return path

    def test_matching_cached_file_is_re_stamped_with_the_printer_time(self):
        modified = datetime(2025, 6, 1, 12, 30, tzinfo=UTC)
        remote = self.model_remote_file(modified=modified)
        cached = self.cached_model_path()
        os.utime(cached, (1000, 1000))

        result = self.cache._cached_model_file(remote)

        self.assertEqual(result, str(cached))
        self.assertAlmostEqual(cached.stat().st_mtime, modified.timestamp(), delta=2)

    def test_matching_cached_file_with_the_right_time_is_not_re_stamped(self):
        modified = datetime(2025, 6, 1, 12, 30, tzinfo=UTC)
        remote = self.model_remote_file(modified=modified)
        cached = self.cached_model_path()
        os.utime(cached, (modified.timestamp(), modified.timestamp()))
        before = cached.stat().st_mtime_ns

        result = self.cache._cached_model_file(remote)

        self.assertEqual(result, str(cached))
        self.assertEqual(cached.stat().st_mtime_ns, before)


if __name__ == "__main__":
    unittest.main()
