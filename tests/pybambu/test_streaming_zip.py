"""Tests for StreamingZipReader."""

from io import BytesIO
from zipfile import ZipFile

from pybambu.streaming_zip import StreamingZipReader


def test_keep_regex_filters_archive_entries(tmp_path):
    archive_bytes = BytesIO()
    with ZipFile(archive_bytes, "w") as archive:
        archive.writestr("Metadata/plate_1.png", b"cover")
        archive.writestr("Metadata/project_settings.config", b"settings")
        archive.writestr("Metadata/model_settings.config", b"model")

    reader = StreamingZipReader(
        tmp_path,
        keep=r"(?i)(?:^|/)plate_\d+\.png$",
        stop_at_gcode=False,
    )

    reader.feed(archive_bytes.getvalue())

    assert reader.stop_reason == "central directory reached"
    assert reader.best() == ["Metadata/plate_1.png"]
    assert (tmp_path / "Metadata" / "plate_1.png").read_bytes() == b"cover"
    assert not (tmp_path / "Metadata" / "project_settings.config").exists()


def test_filtered_entry_is_not_buffered_in_memory(tmp_path):
    archive_bytes = BytesIO()
    with ZipFile(archive_bytes, "w") as archive:
        archive.writestr("Metadata/ignored.gcode", b"x" * 32)
        archive.writestr("Metadata/plate_1.png", b"cover")

    reader = StreamingZipReader(
        tmp_path,
        keep=r"(?i)^Metadata/plate_\d+\.png$",
        stop_at_gcode=False,
        max_entry_size=8,
    )

    reader.feed(archive_bytes.getvalue())

    assert reader.stop_reason == "central directory reached"
    assert reader.best() == ["Metadata/plate_1.png"]
