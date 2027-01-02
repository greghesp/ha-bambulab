"""Stored prints can report the project's embedded title instead of its filename."""

import hashlib
import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest
from pybambu.media_sources import (
    Ftps990MediaSource,
    RemoteMediaFile,
    Tcp6000MediaSource,
)
from pybambu.model_cache_file import CachedModelFile
from pybambu.models import PrintJob

TITLE = "Bracket & Stand"
REPORTED = "Bracket &amp; Stand"


@pytest.fixture
def job(tmp_path):
    client = MagicMock()
    client.cache_path = str(tmp_path)
    client.settings = {"download_gcode": True}
    client.model_download_enabled = True
    current = PrintJob(client)
    client._device.print_job = current
    current._print_type = "local"
    current._subtask_name = REPORTED
    current.gcode_file = "/data/Metadata/plate_2.gcode"
    current.plate_idx = 2
    source = MagicMock()
    source.name = "tcp6000"
    client._device.supports_feature.return_value = False
    current.model_cache._remote_media_source = MagicMock(return_value=source)
    current.model_cache._list_remote_models = MagicMock(return_value=[])
    current.model_cache._download_model_file_from_remote = MagicMock(return_value=None)
    current.model_cache.refresh_print_cache_async = MagicMock()
    current._download_timelapse = MagicMock()
    return current


def refresh(job):
    job.model_cache.refresh_print_cache()
    job.model_refresh_completed()


def cached(
    job,
    name="unrelated.3mf",
    plates=((2, 60, b"G1 X2"),),
    title=REPORTED,
    filament="",
    suffix="",
    include_md5=True,
):
    directory = Path(job._client.cache_path) / "prints/cache"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "3D/3dmodel.model",
            f'<model xmlns="urn:3mf"><metadata name="Title">{title}</metadata></model>',
        )
        elements = []
        for number, grams, program in plates:
            elements.append(
                f'<plate><metadata key="index" value="{number}"/>'
                f'<metadata key="weight" value="{grams}"/>{filament}</plate>'
            )
            archive.writestr(f"Metadata/plate_{number}.png", b"preview")
            if program:
                if include_md5:
                    archive.writestr(
                        f"Metadata/plate_{number}.gcode.md5",
                        hashlib.md5(program, usedforsecurity=False).hexdigest(),
                    )
                archive.writestr(f"Metadata/plate_{number}.gcode", program)
        archive.writestr(
            "Metadata/slice_info.config",
            "<config>" + "".join(elements) + "</config>" + suffix,
        )
    modified = datetime(2026, 1, 1, tzinfo=UTC)
    os.utime(path, (modified.timestamp(), modified.timestamp()))
    job.model_cache._list_remote_models.return_value.append(
        RemoteMediaFile(
            name, "/" + name, path.stat().st_size, "model", "tcp6000", "emmc", modified
        )
    )
    remote = job.model_cache._list_remote_models.return_value[-1]
    return path.rename(CachedModelFile.model_path_from_remote(directory.parent, remote))


def test_warm_cache_matches_title_after_unchanged_refresh(job):
    path = cached(job)
    cache = job.model_cache
    cache._extract_model_sidecars(
        CachedModelFile.from_remote(
            path.parent.parent, cache._list_remote_models.return_value[0]
        )
    )
    assert not job._apply_model_from_cache()
    refresh(job)
    assert job.print_weight == 60
    assert job.gcode_file_downloaded == path.with_suffix(".plate.2.gcode").name
    cache._download_model_file_from_remote.assert_not_called()
    cache._list_remote_models.assert_called_once()


@pytest.mark.parametrize("reported, expected", [(1, 100), (2, 60), ("2", 60)])
def test_printer_plate_takes_priority_over_gcode_path(job, reported, expected):
    job.plate_idx = reported
    path = cached(job, plates=((1, 100, b"G1 X1"), (2, 60, b"G1 X2")))
    refresh(job)
    assert job.print_weight == expected
    assert (
        path.parent / job.gcode_file_downloaded
    ).read_bytes() == f"G1 X{reported}".encode()


@pytest.mark.parametrize("unknown", [None, 0, "0", "", -1])
def test_no_title_guess_before_printer_identifies_plate(job, unknown):
    job.plate_idx = unknown
    cached(job)
    refresh(job)
    assert not job._task_match_done
    assert not job.print_weight
    job.plate_idx = 2
    refresh(job)
    assert job.print_weight == 60


def test_plate_idx_identifies_plate_without_active_path(job):
    job.gcode_file = ""
    cached(job, plates=((1, 100, b"G1 X1"), (2, 60, b"G1 X2")))
    refresh(job)
    assert job.print_weight == 60


def test_multiple_plates_without_plate_identity_stay_unresolved(job):
    job.gcode_file = ""
    job.plate_idx = 0
    cached(job, plates=((1, 100, b"G1 X1"), (2, 60, b"G1 X2")))
    refresh(job)
    assert not job.gcode_file_downloaded


@pytest.mark.parametrize("plates", [((1, 100, b"G1 X1"),), ((2, 60, None),)])
def test_unavailable_program_is_not_a_match(job, plates):
    cached(job, plates=plates)
    refresh(job)
    assert not job.gcode_file_downloaded


@pytest.mark.parametrize("weight,program", [(60, b"G1 X8"), (100, b"G1 X2")])
def test_conflicting_program_or_accounting_never_resolves_by_age(job, weight, program):
    cached(job)
    cached(job, "revision.3mf", ((2, weight, program),))
    refresh(job)
    assert not job.gcode_file_downloaded
    assert not job.print_weight


def test_equivalent_copies_and_unrelated_plates(job):
    cached(job)
    cached(job, "copy.3mf")
    cached(job, "other-plate.3mf", ((1, 100, b"G1 X1"),))
    refresh(job)
    assert job.print_weight == 60


def test_unlisted_archive_is_not_a_candidate(job):
    cached(job)
    job.model_cache._list_remote_models.return_value.clear()
    cached(job, "other.3mf", title="Other")
    refresh(job)
    assert not job.gcode_file_downloaded


def test_incomplete_cache_cannot_confirm_only_local_match(job):
    cached(job)
    cached(job, "missing.3mf").unlink()
    refresh(job)
    assert not job.gcode_file_downloaded


def test_disabled_downloads_do_not_initiate_title_lookup(job):
    cached(job)
    job._client.model_download_enabled = False
    refresh(job)
    assert not job.gcode_file_downloaded
    job.model_cache._list_remote_models.assert_not_called()


def test_cloud_task_does_not_inherit_a_local_title_match(job):
    cached(job)
    job._print_type = "cloud"
    refresh(job)
    assert not job.gcode_file_downloaded


def test_filename_keeps_priority(job):
    cached(job)
    cached(job, TITLE + ".3mf", ((2, 32, b"G1 X4"),), title="Other")
    refresh(job)
    assert job.print_weight == 32


def test_old_manifest_is_rebuilt_and_invalid_manifest_is_not_used(job):
    path = cached(job)
    manifest = path.with_suffix(".manifest")
    manifest.write_text(json.dumps({"version": 1, "model_mtime": path.stat().st_mtime}))
    refresh(job)
    assert job.print_weight == 60
    manifest.write_text("broken")
    assert job.model_cache.match_stored_title() is None


def test_refresh_from_previous_job_cannot_confirm_same_title_reprint(job):
    cached(job)
    job.task_id = "old"

    def listing(_sources):
        job.task_id = "new"
        return job.model_cache._list_remote_models.return_value

    job.model_cache._list_remote_models.side_effect = listing
    refresh(job)
    assert not job.gcode_file_downloaded


def test_duplicate_listing_of_same_file_is_harmless(job):
    cached(job)
    files = job.model_cache._list_remote_models.return_value
    files.append(replace(files[0]))
    refresh(job)
    assert job.print_weight == 60


def test_different_paths_colliding_in_cache_are_ambiguous(job):
    cached(job)
    files = job.model_cache._list_remote_models.return_value
    files.append(replace(files[0], path="/other/unrelated.3mf"))
    refresh(job)
    assert not job.print_weight


def test_previous_listing_cannot_confirm_new_print_with_same_identity(job):
    cached(job)
    refresh(job)
    assert job.print_weight == 60
    job._clear_model_data()
    job._match_active_model()
    assert not job.print_weight
    refresh(job)
    assert job.print_weight == 60


def test_failed_listing_cannot_reuse_previous_results(job):
    cached(job)
    cache = job.model_cache
    source = cache._remote_media_source.return_value
    source.list_files.return_value = cache._list_remote_models.return_value
    del cache._list_remote_models
    job.model_cache.refresh_print_cache()
    source.list_files.side_effect = OSError("listing unavailable")
    refresh(job)
    assert not job.print_weight
    source.list_files.side_effect = None
    refresh(job)
    assert job.print_weight == 60


def test_deleted_revision_cannot_confirm_an_older_title_match(job):
    """A listed revision with no remaining metadata cannot rule out a conflict."""
    cached(job)
    revision = cached(job, "revision.3mf", ((2, 100, b"G1 X1"),))
    cache = job.model_cache
    source = MagicMock()
    source.name = "tcp6000"
    cache._remote_media_source.return_value = source
    _, ok = cache.delete_cached_file(str(revision.relative_to(job._client.cache_path)))
    assert ok
    refresh(job)
    cache._download_model_file_from_remote.assert_not_called()
    assert not cache.model_refresh_needed
    assert not job._task_match_done
    assert not job.print_weight


def history_listing(job, allowed):
    """Exercise the source's history filter before testing the title fallback."""
    cache = job.model_cache
    files = cache._list_remote_models.return_value
    del cache._list_remote_models
    source = MagicMock()
    source.name = "tcp6000"
    source.allow_internal_model_download = allowed
    cache._remote_media_source.return_value = source
    directories = (
        "/userdata/model/history/",
        "/media/usb0/cache/",
        "/userdata/model/bbl/",
    )
    cache._collect_remote_files = MagicMock(
        return_value=[
            replace(
                file,
                path=directory + file.name,
                storage="usb" if "usb" in directory else "emmc",
            )
            for file, directory in zip(files, directories, strict=False)
        ]
    )


@pytest.mark.parametrize("allowed", [None, False, True])
def test_history_title_requires_current_download_permission(job, allowed):
    cached(job, "stored.3mf")
    history_listing(job, allowed)
    refresh(job)
    assert job.print_weight == (60 if allowed else 0)
    assert bool(job.gcode_file_downloaded) == (allowed is True)


@pytest.mark.parametrize(
    ("grams", "program", "expected"),
    [(60, b"G1 X2", 60), (60, b"G1 X3", 0), (90, b"G1 X2", 0)],
)
def test_history_and_usb_titles_must_agree_on_plate(job, grams, program, expected):
    cached(job, "stored.3mf", ((2, grams, program),))
    cached(job, "copy.3mf")
    cached(job, "built-in.3mf", ((2, 99, b"G1 X9"),))
    history_listing(job, True)
    refresh(job)
    assert job.print_weight == expected
    assert bool(job.gcode_file_downloaded) == bool(expected)


def test_refused_history_cannot_confirm_cached_usb_title(job):
    cached(job, "stored.3mf").unlink()
    cached(job, "copy.3mf")
    history_listing(job, True)
    refresh(job)
    job.model_cache._download_model_file_from_remote.assert_not_called()
    assert not job.model_cache.model_refresh_needed
    assert not job._task_match_done
    assert not job.print_weight


def test_ignore_formatting_and_other_plates(job):
    cached(job)
    cached(job, "copy.3mf", ((1, 90, b"G1 X3"), (2, "60.00", b"G1 X2")), suffix="\n")
    refresh(job)
    assert job.print_weight == 60


def test_different_filament_split_with_same_total_is_ambiguous(job):
    def split(a, b):
        return (
            f'<filament id="1" used_g="{a}" used_m="2"/>'
            f'<filament id="2" used_g="{b}" used_m="3"/>'
        )

    cached(job, filament=split(10, 50))
    cached(job, "copy.3mf", filament=split(50, 10))
    refresh(job)
    assert not job._task_match_done
    assert not job.print_weight


def test_full_archive_cannot_substitute_for_missing_plate_checksum(job):
    cached(job, include_md5=False)
    refresh(job)
    assert not job._task_match_done
    assert not job.print_weight


def minimal(job, *paths, omit=(), checksum=b"1" * 32, download_gcode=False):
    """Serve just the requested archive members in each SUB_FILE batch."""
    cache = job.model_cache
    job._client.settings["download_gcode"] = download_gcode
    job._client._device.supports_feature.return_value = True
    source = MagicMock(spec=Tcp6000MediaSource)
    source.name = "tcp6000"
    cache._remote_media_source.return_value = source
    files = {}
    for path in paths:
        with ZipFile(path) as archive:
            items = {name.lower(): archive.read(name) for name in archive.namelist()}
        path.unlink()
        items["metadata/plate_2.gcode.md5"] = checksum
        items["metadata/plate_1.png"] = b"preview"
        files[path.name.split("-", 1)[1]] = items

    def fetch(remote, patterns, known):
        items = files[remote.basename]
        return {
            name.lower(): items[name.lower()]
            for name in patterns
            if name.lower() in items and (remote.basename, name.lower()) not in omit
        }, 1

    source.fetch_metadata_entries.side_effect = fetch
    return source


def test_cold_and_warm_metadata_without_gcode(job):
    path = cached(job)
    source = minimal(job, path)
    refresh(job)
    assert job.print_weight == 60
    assert not job.gcode_file_downloaded
    assert not path.exists()
    assert not path.with_suffix(".plate.2.gcode").exists()
    assert path.with_suffix(".3dmodel.model").is_file()
    assert "title" not in json.loads(path.with_suffix(".manifest").read_text())
    source.fetch_metadata_entries.reset_mock()
    job._clear_model_data()
    refresh(job)
    assert job.print_weight == 60
    source.fetch_metadata_entries.assert_not_called()


@pytest.mark.parametrize(
    "missing",
    ["3d/3dmodel.model", "metadata/slice_info.config", "metadata/plate_2.gcode.md5"],
)
def test_preview_cannot_exclude_a_competing_plate(job, missing):
    other = cached(job, "other.3mf", ((1, 15, b"first"), (2, 90, b"other")))
    minimal(job, other, cached(job), omit={("other.3mf", missing)})
    refresh(job)
    assert other.with_suffix(".plate.1.png").exists()
    assert not job.print_weight
    assert not job._task_match_done


@pytest.mark.parametrize(
    "xml",
    [
        "<config/>",
        "broken",
        "<config><plate/></config>",
        '<config><plate><metadata key="index" value="1"/></plate><plate/></config>',
        '<config><plate><metadata key="index" value="1"/></plate><plate><metadata key="index" value="1"/></plate></config>',
    ],
)
def test_incomplete_slice_list_cannot_exclude_a_competing_plate(job, xml):
    other = cached(job, "other.3mf", ((1, 15, b"first"),))
    source = minimal(job, other, cached(job))
    fetch = source.fetch_metadata_entries.side_effect

    def partial(remote, patterns, known):
        entries, count = fetch(remote, patterns, known)
        if remote.basename == "other.3mf" and "metadata/slice_info.config" in entries:
            entries["metadata/slice_info.config"] = xml.encode()
        return entries, count

    source.fetch_metadata_entries.side_effect = partial
    refresh(job)
    assert not job.print_weight


def test_verified_other_plate_is_excluded(job):
    minimal(job, cached(job), cached(job, "other.3mf", ((1, 15, b"first"),)))
    refresh(job)
    assert job.print_weight == 60


@pytest.mark.parametrize(
    "missing", ["metadata/slice_info.config", "metadata/plate_2.png"]
)
def test_incomplete_unrelated_title_does_not_block(job, missing):
    minimal(
        job,
        cached(job, "other.3mf", title="Other"),
        cached(job),
        omit={("other.3mf", missing)},
    )
    refresh(job)
    assert job.print_weight == 60


def test_selected_program_uses_its_own_sidecar(job):
    path = cached(job, plates=((1, 15, b"first"), (2, 60, b"second")))
    minimal(job, path, download_gcode=True)
    refresh(job)
    assert job.print_weight == 60
    assert (path.parent / job.gcode_file_downloaded).read_bytes() == b"second"


def test_missing_program_does_not_report_plate_one_gcode(job):
    path = cached(job, plates=((1, 15, b"first"), (2, 60, b"second")))
    minimal(
        job,
        path,
        download_gcode=True,
        omit={("unrelated.3mf", "metadata/plate_2.gcode")},
    )
    refresh(job)
    assert job.print_weight == 60
    assert not job.gcode_file_downloaded


@pytest.mark.parametrize("change", ["remote_path", "model_size", "slice", "modified"])
def test_changed_sidecars_or_source_invalidate_title(job, change):
    path = cached(job)
    minimal(job, path)
    job.model_cache.refresh_print_cache()
    if change == "slice":
        path.with_suffix(".slice_info.config").write_bytes(b"<config/>")
    else:
        manifest = path.with_suffix(".manifest")
        record = json.loads(manifest.read_text())
        if change == "modified":
            record["model_modified"] = 123
        else:
            record[change] = 123
        manifest.write_text(json.dumps(record))
    assert not job.model_cache.match_stored_title()


@pytest.mark.parametrize("same", [True, False])
def test_compare_full_and_minimal_copies(job, same):
    cached(job)
    checksum = hashlib.md5(b"G1 X2", usedforsecurity=False).hexdigest().encode()
    minimal(job, cached(job, "copy.3mf"), checksum=checksum if same else b"2" * 32)
    refresh(job)
    assert job.print_weight == (60 if same else 0)


def ftps(job, *paths, before_gcode=False):
    """Prepare FTPS responses with the last fixture as the newest file."""
    cache = job.model_cache
    job._client.settings["download_gcode"] = False
    source = MagicMock(spec=Ftps990MediaSource)
    source.name = "ftps990"
    cache._remote_media_source.return_value = source
    files = cache._list_remote_models.return_value
    content = {}
    for index, path in enumerate(paths):
        with ZipFile(path) as archive:
            header = archive.read("3D/3dmodel.model")
            xml = archive.read("Metadata/slice_info.config")
        with ZipFile(path, "w") as archive:
            archive.writestr("3D/3dmodel.model", header + b" " * 70000)
            archive.writestr("Metadata/plate_2.png", b"preview")
            archive.writestr("Metadata/plate_2.gcode.md5", b"1" * 32)
            if before_gcode:
                archive.writestr("Metadata/slice_info.config", xml)
            archive.writestr("Metadata/plate_2.gcode", b"second")
            if not before_gcode:
                archive.writestr("Metadata/slice_info.config", xml)
        data = path.read_bytes()
        content[files[index].basename] = data
        path.unlink()
        files[index] = replace(
            files[index],
            source="ftps990",
            size=len(data),
            modified=datetime(2026, 1, index + 1, tzinfo=UTC),
        )

    def stream(remote, target, streaming_reader):
        streaming_reader.feed(content[remote.basename])

    source.download_file.side_effect = stream
    return source


@pytest.mark.parametrize("before_gcode", [True, False])
def test_ftps_matches_slice_before_or_after_gcode(job, before_gcode):
    source = ftps(job, cached(job), before_gcode=before_gcode)
    refresh(job)
    assert job.print_weight == 60
    assert not job.gcode_file_downloaded
    assert len(list(Path(job._client.cache_path).rglob("*.3dmodel.model"))) == 1
    source.download_file.assert_called_once()
    reader = source.download_file.call_args.kwargs["streaming_reader"]
    assert reader.stop_reason == "central directory reached"


@pytest.mark.parametrize("older_title, expected", [(REPORTED, 0), ("Other", 60)])
def test_ftps_older_preview_does_not_trigger_more_transfers(job, older_title, expected):
    older = cached(job, "older.3mf", ((2, 90, b"older"),), title=older_title)
    source = ftps(job, older, cached(job))
    refresh(job)
    assert job.print_weight == expected
    assert source.download_file.call_count == 2
    older_pass = source.download_file.call_args_list[1]
    assert older_pass.args[0].basename == "older.3mf"
    assert older_pass.kwargs["streaming_reader"].stop_reason == "reached gcode header"
    source.download_file.reset_mock()
    job._clear_model_data()
    refresh(job)
    assert job.print_weight == expected
    source.download_file.assert_not_called()


def test_reset_during_refresh_with_identical_job_fields(job):
    cached(job)

    def reset(_source):
        job._clear_model_data()
        return job.model_cache._list_remote_models.return_value

    job.model_cache._list_remote_models.side_effect = reset
    refresh(job)
    assert not job.print_weight


@pytest.mark.parametrize("complete", [True, False])
def test_older_stored_plate_with_a_newer_unrelated_file(job, complete):
    old = cached(job, "old.3mf", ((1, 15, b"first"), (2, 90, b"other")))
    recent = cached(job, "recent.3mf", title="Different")
    minimal(
        job,
        old,
        recent,
        omit=set() if complete else {("old.3mf", "metadata/slice_info.config")},
    )
    refresh(job)
    assert job.print_weight == (90 if complete else 0)
    assert not job.gcode_file_downloaded


def test_two_complete_minimal_revisions_disagree(job):
    other = cached(job, "other.3mf", ((1, 15, b"first"), (2, 90, b"other")))
    minimal(job, other, cached(job))
    refresh(job)
    assert not job.print_weight
    assert not job._task_match_done


def test_corrupt_checksum_cannot_confirm_program(job):
    minimal(job, cached(job), checksum=b"bad")
    refresh(job)
    assert not job.print_weight


@pytest.mark.parametrize("cache", ["tcp", "ftps", "full"])
def test_valid_but_stale_slice_weight_cannot_match(job, cache):
    path = cached(job)
    with ZipFile(path) as archive:
        current = archive.read("Metadata/slice_info.config")
    if cache == "ftps":
        ftps(job, path)
        remote = job.model_cache._list_remote_models.return_value[0]
        path = CachedModelFile.model_path_from_remote(
            job.model_cache._print_cache_dir(), remote
        )
    elif cache != "full":
        minimal(job, path)

    # Both files describe plate 2 and have the same size and valid XML.
    stale = current.replace(b'value="60"', b'value="90"')
    assert stale != current
    path.with_suffix(".slice_info.config").write_bytes(stale)
    refresh(job)
    assert path.with_suffix(".slice_info.config").read_bytes() == stale
    assert not job._task_match_done
    assert not job.print_weight


def test_stale_slice_cannot_hide_a_competing_plate(job):
    other = cached(job, "other.3mf", ((2, 90, b"other"),))
    with ZipFile(other) as archive:
        current = archive.read("Metadata/slice_info.config")
    minimal(job, cached(job), other)
    other.with_suffix(".slice_info.config").write_bytes(
        current.replace(b'value="2"', b'value="1"')
    )
    refresh(job)
    assert not job._task_match_done
    assert not job.print_weight


@pytest.mark.parametrize("legacy", ["same", "stale", "unrelated"])
def test_legacy_metadata_cannot_verify_its_own_slice(job, legacy):
    path = cached(job, title="Other" if legacy == "unrelated" else REPORTED)
    paths = [path]
    if legacy == "unrelated":
        paths.append(cached(job, "current.3mf"))
    source = minimal(job, *paths)
    job.model_cache.refresh_print_cache()
    manifest = path.with_suffix(".manifest")
    record = json.loads(manifest.read_text())
    record.pop("title_match_eligible")
    manifest.write_text(json.dumps(record))
    if legacy == "stale":
        xml = path.with_suffix(".slice_info.config")
        xml.write_bytes(xml.read_bytes().replace(b'value="60"', b'value="90"'))
    source.fetch_metadata_entries.reset_mock()
    refresh(job)
    assert job.print_weight == (60 if legacy == "unrelated" else 0)
    assert json.loads(manifest.read_text())["version"] == 1
    source.fetch_metadata_entries.assert_not_called()


@pytest.mark.parametrize("header", [None, b"broken", b"<model/>", b" " * 65536])
def test_missing_or_unreadable_cached_title_cannot_rule_out_another_file(job, header):
    other = cached(job, "other.3mf", ((2, 90, b"other"),))
    source = minimal(job, other, cached(job))
    job.model_cache.refresh_print_cache()
    sidecar = other.with_suffix(".3dmodel.model")
    if header is None:
        sidecar.unlink()
    else:
        sidecar.write_bytes(header)
    source.fetch_metadata_entries.reset_mock()
    refresh(job)
    assert not job.print_weight
    source.fetch_metadata_entries.assert_not_called()


@pytest.mark.parametrize("sparse", [False, True])
def test_timestamp_change_refreshes_same_size_replacement(job, sparse):
    path = cached(job)
    source = minimal(
        job, path, omit={("unrelated.3mf", "metadata/plate_2.png")} if sparse else ()
    )
    files = job.model_cache._list_remote_models.return_value
    files[0] = replace(files[0], modified=datetime(2026, 1, 1, tzinfo=UTC))
    refresh(job)
    assert job.print_weight == 60
    job._clear_model_data()
    files[0] = replace(files[0], modified=datetime(2026, 2, 1, tzinfo=UTC))
    fetch = source.fetch_metadata_entries.side_effect

    def replacement(*args):
        entries, count = fetch(*args)
        key = "metadata/slice_info.config"
        if key in entries:
            entries[key] = entries[key].replace(b'value="60"', b'value="90"')
        return entries, count

    source.fetch_metadata_entries.side_effect = replacement
    refresh(job)
    assert job.print_weight == 90


@pytest.mark.parametrize("retry", [False, True])
def test_undated_listing_cannot_confirm_a_reused_title(job, retry):
    path = cached(job)
    missing = {("unrelated.3mf", "metadata/plate_2.png")} if retry else ()
    minimal(job, path, omit=missing)
    files = job.model_cache._list_remote_models.return_value
    files[0] = replace(files[0], modified=None)
    job.model_cache.refresh_print_cache()
    xml = path.with_suffix(".slice_info.config")
    xml.write_bytes(xml.read_bytes().replace(b'value="60"', b'value="90"'))
    refresh(job)
    assert not job.print_weight
    assert not job._task_match_done


@pytest.mark.parametrize("full", [False, True])
def test_on_demand_download_before_refresh_replaces_stale_metadata(job, full):
    # Two revisions with the same name, archive size, title and plate.
    first = cached(job)
    old = first.read_bytes()
    source = minimal(job, first)
    cache = job.model_cache
    cache.refresh_print_cache()
    files = cache._list_remote_models.return_value
    original = files.pop()
    second = cached(job, plates=((2, 90, b"G1 X3"),))
    assert files[0].size == original.size
    data = second.read_bytes()
    second.unlink()
    if full:
        first.write_bytes(old)
        os.utime(first, (original.modified.timestamp(), original.modified.timestamp()))
    files[0] = replace(files[0], modified=datetime(2026, 2, 1, tzinfo=UTC))

    previous = cache._model_entry_for_path(first)
    assert previous is not None

    def download(remote, target, progress_callback):
        assert len(cache._model_entries) == 1
        entry = cache._model_entry_for_path(first)
        assert entry is not None and entry is not previous
        assert entry.printer_modified == remote.modified.timestamp()
        assert not entry.slice_info_path.exists()
        assert not entry.model_path.exists()
        return target.write_bytes(data)

    source.download_file.side_effect = download
    del cache._download_model_file_from_remote
    assert cache.download_model_to_cache(original.path) == str(first)
    assert first.read_bytes() == data
    cache._model_entries_lazy = None
    refresh(job)
    assert job.print_weight == 90
    source.download_file.assert_called_once()


@pytest.mark.parametrize("old_archive", [False, True])
def test_legacy_download_with_replacement_timestamp_stays_unresolved(job, old_archive):
    # Earlier on-demand downloads recorded the new timestamp even if the
    # same-sized archive or its sidecars still belonged to the old revision.
    path = cached(job)
    cache = job.model_cache
    cache.refresh_print_cache()
    original = cache._list_remote_models.return_value.pop()
    before = path.read_bytes()
    sidecar = path.with_suffix(".slice_info.config")
    old_xml = sidecar.read_bytes()
    path.unlink()
    replacement = cached(job, plates=((2, 90, b"G1 X3"),))
    assert replacement == path
    if old_archive:
        path.write_bytes(before)
    stamp = datetime(2026, 2, 1, tzinfo=UTC)
    os.utime(path, (stamp.timestamp(), stamp.timestamp()))
    cache._list_remote_models.return_value[0] = replace(original, modified=stamp)
    manifest = path.with_suffix(".manifest")
    record = json.loads(manifest.read_text())
    record.pop("title_match_eligible")
    record.update(model_modified=stamp.timestamp(), model_mtime=stamp.timestamp())
    manifest.write_text(json.dumps(record))
    cache._model_entries_lazy = None
    refresh(job)
    assert sidecar.read_bytes() == old_xml
    assert not job._task_match_done
    assert not job.print_weight
    cache._download_model_file_from_remote.assert_not_called()


def test_explicit_download_registers_entry_before_transfer_and_reuses_it(job):
    cache = job.model_cache
    cached(job, "kept.3mf")
    cache.refresh_print_cache()
    (kept,) = cache._model_entries
    path = cached(job, "new.3mf")
    remote = cache._list_remote_models.return_value[-1]
    path.unlink()
    cache._list_remote_models.return_value = [remote]
    seen = []

    def refuse(*args, entry, **kwargs):
        assert cache._model_entry_for_path(path) is entry
        assert kept in cache._model_entries
        seen.append(entry)
        return None

    cache._download_model_file_from_remote.side_effect = refuse
    assert cache.download_model_to_cache(remote.path) is None
    assert cache.download_model_to_cache(remote.path) is None
    assert seen[0] is seen[1]
    assert len(cache._model_entries) == 2
