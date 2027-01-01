"""Tests for remote media source helper behavior."""

import unittest

from pybambu.media_sources import (
    RemoteMediaFile,
    Tcp6000MediaSource,
    storage_cache_segment,
)


class FakeClient:
    pass


class TestRemoteMediaSources(unittest.TestCase):
    def test_tcp6000_storage_candidates_cover_internal_and_external(self):
        source = Tcp6000MediaSource(FakeClient())
        source._ability_storages = ["internal"]

        candidates = source._storage_candidates("timelapse")

        self.assertIn("internal", candidates)
        self.assertIn("emmc", candidates)
        self.assertIn("udisk", candidates)
        self.assertIn("sdcard", candidates)
        self.assertIn("", candidates)

    def test_storage_cache_segment_groups_known_storage_aliases(self):
        self.assertEqual("internal", storage_cache_segment("emmc"))
        self.assertEqual("external", storage_cache_segment("udisk"))

    def test_tcp6000_download_request_uses_relative_path_with_directories(self):
        remote_file = RemoteMediaFile(
            name="video.jpg",
            path="thumbnail/video.jpg",
            size=0,
            media_type="timelapse",
            source=Tcp6000MediaSource.name,
            storage="internal",
        )

        request = Tcp6000MediaSource._download_request(remote_file)

        self.assertEqual({"path": "thumbnail/video.jpg", "offset": 0}, request)


if __name__ == "__main__":
    unittest.main()
