import unittest
from unittest.mock import MagicMock

from pybambu.media_sources import RemoteMediaFile, Tcp6000MediaSource
from pybambu.model_cache import ModelCache

BUILT_IN = "/userdata/model/bbl/Brush.gcode.3mf"
HISTORY = "/userdata/model/history/Cube.gcode.3mf"
USB = "/media/usb0/cache/Cube.gcode.3mf"


def listed(allow_reply: dict) -> list[str]:
    source = Tcp6000MediaSource(MagicMock())
    source._send_ctrl_request = MagicMock(return_value=1)
    source._read_matching_reply = MagicMock(
        return_value=({"result": 0, "reply": {"storage": ["emmc"], **allow_reply}}, b"")
    )
    source.media_ability()

    print_job = MagicMock()
    print_job._client = MagicMock()
    print_job._client._device.print_job = print_job
    cache = ModelCache(print_job)
    cache._collect_remote_files = MagicMock(
        return_value=[
            RemoteMediaFile(
                name=path.rsplit("/", 1)[1],
                path=path,
                size=10,
                media_type="model",
                source=source.name,
                storage="",
            )
            for path in (BUILT_IN, HISTORY, USB)
        ]
    )
    return [file.path for file in cache._list_remote_models(source)]


class InternalModelFilterTest(unittest.TestCase):
    def test_history_is_offered_when_the_printer_allows_it(self):
        self.assertEqual(
            listed({"allow_internal_model_download": True}), [HISTORY, USB]
        )

    def test_history_is_skipped_when_the_flag_is_missing_or_false(self):
        self.assertEqual(listed({}), [USB])
        self.assertEqual(listed({"allow_internal_model_download": False}), [USB])


if __name__ == "__main__":
    unittest.main()
