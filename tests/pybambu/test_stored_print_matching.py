"""Stored prints can report the project's embedded title instead of its filename."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest
from pybambu.media_sources import RemoteMediaFile, Tcp6000MediaSource
from pybambu.model_cache import ModelCache
from pybambu.models import PrintJob

TITLE = "Bracket & Stand"
REPORTED = "Bracket &amp; Stand"


@pytest.fixture
def job(tmp_path):
    client = MagicMock()
    client.cache_path = str(tmp_path)
    client.settings = {"download_gcode": True}
    client._print_cache_count = 10
    client._print_cache_max_mb = 0
    client.model_download_enabled = True
    current = PrintJob(client)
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
    downloaded = job.refresh_print_cache()
    job.model_refresh_completed(downloaded)
    return downloaded


def cached(
    job,
    name="unrelated.3mf",
    plates=((2, 60, b"G1 X2"),),
    title=REPORTED,
    filament="",
    suffix="",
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
            if program:
                archive.writestr(f"Metadata/plate_{number}.gcode", program)
        archive.writestr(
            "Metadata/slice_info.config",
            "<config>" + "".join(elements) + "</config>" + suffix,
        )
    job.model_cache._list_remote_models.return_value.append(
        RemoteMediaFile(
            name, "/" + name, path.stat().st_size, "model", "tcp6000", "emmc"
        )
    )
    return path


def test_warm_cache_matches_title_after_unchanged_refresh(job):
    path = cached(job)
    cache = job.model_cache
    cache._extract_model_sidecars(path)
    assert not job._apply_model_from_cache()
    assert not refresh(job)
    assert job.print_weight == 60
    assert job.gcode_file_downloaded == "unrelated.gcode"
    cache._download_model_file_from_remote.assert_not_called()
    cache._list_remote_models.assert_called_once()


def test_first_download_resolves_stored_print(job):
    path = cached(job)
    content = path.read_bytes()
    path.unlink()

    def download(source, remote, index, total):
        path.write_bytes(content)
        return str(path)

    cache = job.model_cache
    cache._download_model_file_from_remote.side_effect = download
    assert refresh(job)
    assert job.print_weight == 60
    cache._download_model_file_from_remote.assert_called_once()


@pytest.mark.parametrize("reported", [0, 1, 2])
def test_path_selects_correct_program_and_usage_even_with_late_plate_idx(job, reported):
    job.plate_idx = reported
    path = cached(job, plates=((1, 100, b"G1 X1"), (2, 60, b"G1 X2")))
    refresh(job)
    manifest = json.loads(ModelCache._model_assets_path(path).read_text())
    assert manifest["title"] == TITLE
    assert set(manifest["plates"]) == {"1", "2"}
    assert manifest["plates"]["1"]["crc32"] != manifest["plates"]["2"]["crc32"]
    assert job.print_weight == 60
    assert (path.parent / job.gcode_file_downloaded).read_bytes() == b"G1 X2"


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
    assert not refresh(job)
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
    manifest = ModelCache._model_assets_path(path)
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


def test_unrelated_download_does_not_confirm_older_cached_slice(job):
    cached(job)
    fresh = cached(job, "unrelated-newer.3mf", title="Unrelated")
    content = fresh.read_bytes()
    fresh.unlink()
    cached(job, "missing.3mf", ((2, 100, b"G1 X1"),)).unlink()

    def download(source, remote, index, total):
        fresh.write_bytes(content)
        return str(fresh)

    cache = job.model_cache
    cache._download_model_file_from_remote.side_effect = download
    assert refresh(job)
    assert not job.gcode_file_downloaded
    assert not job.print_weight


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
    job.refresh_print_cache()
    source.list_files.side_effect = OSError("listing unavailable")
    refresh(job)
    assert not job.print_weight
    source.list_files.side_effect = None
    refresh(job)
    assert job.print_weight == 60


def test_continuous_population_matches_only_after_last_pass(job):
    active = cached(job)
    newer = cached(job, "newer.3mf", title="Another project")
    data = {path.name: path.read_bytes() for path in [active, newer]}
    active.unlink()
    newer.unlink()
    cache = job.model_cache
    cache._list_remote_models.return_value.reverse()
    source = MagicMock()
    source.name = "tcp6000"
    cache._remote_media_source.return_value = source

    def download(source, remote, index, total):
        target = active.parent / remote.name
        target.write_bytes(data[remote.name])
        return str(target)

    cache._download_model_file_from_remote.side_effect = download
    cache._refresh_on_thread()
    cache.refresh_print_cache_async.assert_called_once()
    assert not job.print_weight
    assert not job._task_match_done
    cache._refresh_on_thread()
    assert job.print_weight == 60
    assert job._task_match_done
    assert cache._download_model_file_from_remote.call_count == 2
    cache.refresh_print_cache_async.assert_called_once()


def test_deleted_revision_cannot_confirm_an_older_title_match(job):
    """A deletion marker suppresses downloads but contains no matching evidence."""
    cached(job)
    revision = cached(job, "revision.3mf", ((2, 100, b"G1 X1"),))
    cache = job.model_cache
    source = MagicMock()
    source.name = "tcp6000"
    cache._remote_media_source.return_value = source
    _, ok = cache.delete_cached_file(str(revision.relative_to(job._client.cache_path)))
    assert ok
    assert not refresh(job)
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
    directories = ("/userdata/model/history/", "/media/usb0/", "/userdata/model/bbl/")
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
    assert not refresh(job)
    job.model_cache._download_model_file_from_remote.assert_called_once()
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


def staged(job, checksum=b"1" * 32, download_gcode=False, missing_model=False):
    """Serve only SUB_FILE metadata. The archive download returns no file."""
    cache = job.model_cache
    job._client.settings["download_gcode"] = download_gcode
    job._client._device.supports_feature.return_value = True
    source = MagicMock(spec=Tcp6000MediaSource)
    source.name = "tcp6000"
    cache._remote_media_source.return_value = source
    archive = cached(job, "waiting.3mf")
    remote = cache._list_remote_models.return_value[-1]
    with ZipFile(archive) as z:
        entries = {
            name.lower(): z.read(name)
            for name in ("3D/3dmodel.model", "Metadata/slice_info.config")
        }
    content = archive.read_bytes()
    archive.unlink()
    if missing_model:
        del entries["3d/3dmodel.model"]
    source.fetch_metadata_entries.side_effect = [
        (entries, 1),
        (
            {"metadata/plate_2.gcode.md5": checksum}
            if checksum
            else {"metadata/plate_2.json": b"{}"},
            1,
        ),
    ]
    return cache._model_cache_paths(remote)[0], content


def test_metadata_only_title_and_history_before_download(job):
    path, _ = staged(job)
    assert not refresh(job)
    assert not path.exists()
    assert path in job.model_cache.list_cached_files("prints")
    manifest = json.loads(ModelCache._model_assets_path(path).read_text())
    assert manifest["title"] == TITLE
    assert manifest["remote_path"] == "/waiting.3mf"
    assert job.print_weight == 60
    assert not job.gcode_file_downloaded
    assert not path.with_suffix(".gcode").exists()


@pytest.mark.parametrize("checksum", [None, b"broken"])
def test_incomplete_metadata_cannot_confirm_a_cached_copy(job, checksum):
    cached(job)
    staged(job, checksum)
    refresh(job)
    assert not job.print_weight


def test_requested_gcode_waits_for_archive(job):
    path, content = staged(job, download_gcode=True)
    refresh(job)
    assert not job.gcode_file_downloaded
    assert not job._task_match_done
    path.write_bytes(content)
    refresh(job)
    assert job.print_weight == 60
    assert job.gcode_file_downloaded == path.with_suffix(".gcode").name


@pytest.mark.parametrize("change", ["remote_path", "model_size", "removed", "deleted"])
def test_pending_title_requires_current_path_size_and_slice(job, change):
    path, _ = staged(job)
    job.refresh_print_cache()
    manifest = ModelCache._model_assets_path(path)
    if change == "removed":
        path.with_suffix(".slice_info.config").unlink()
    elif change == "deleted":
        job.model_cache._cache_deleted_sentinel(path).touch()
    else:
        data = json.loads(manifest.read_text())
        data[change] = "/other.3mf" if change == "remote_path" else 1
        manifest.write_text(json.dumps(data))
    assert job.model_cache.match_stored_title() is None


@pytest.mark.parametrize("same_program", [True, False])
def test_compare_full_and_pending_copies(job, same_program):
    path = cached(job)
    with ZipFile(path, "a") as z:
        z.writestr("Metadata/plate_2.gcode.md5", b"1" * 32)
    files = job.model_cache._list_remote_models.return_value
    files[0] = replace(files[0], size=path.stat().st_size)
    staged(job, b"1" * 32 if same_program else b"2" * 32, download_gcode=True)
    refresh(job)
    assert job.print_weight == (60 if same_program else 0)
    assert bool(job.gcode_file_downloaded) == same_program


def test_missing_project_member_does_not_confirm_an_older_copy(job):
    cached(job)
    staged(job, missing_model=True)
    refresh(job)
    assert not job.print_weight


def test_matching_checksum_sidecars_cannot_override_different_programs(job):
    for path in (cached(job), cached(job, "copy.3mf", ((2, 60, b"G1 X3"),))):
        path.with_suffix(".plate.2.gcode.md5").write_bytes(b"1" * 32)
    refresh(job)
    assert not job.print_weight
