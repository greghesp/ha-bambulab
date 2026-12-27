"""Downloading, caching and pruning of the printer's files.

PrintJob owns the printer-facing state (the task it reports, its download percentage, the
path of the latest timelapse). This class holds the media logic around it: matching the
active print against the local cache and the printer's files by name, filling the cache
from the printer in reverse time order when it is idle, within its limits. PrintJob keeps
its public surface by delegating to ModelCache.

PrintJob's state is reached through the _job accessors below; the logic itself does not
touch PrintJob attributes directly.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree
from zipfile import ZipFile

from .const import LOGGER
from .media_sources import (
    Ftps990MediaSource,
    ProgressCallback,
    RemoteMediaError,
    RemoteMediaFile,
    RemoteMediaSource,
    Tcp6000MediaSource,
    canonical_storage,
    dedupe_remote_files,
    sort_newest_first,
    source_priority,
    storage_cache_segment,
)

if TYPE_CHECKING:
    from .models import PrintJob

# Characters that cannot appear in a file name on the printer's storage. The printer stores
# each one in a model name as its hex code with the '%' dropped: a project called
# "Hase / Osterhase" is saved as "Hase 2f Osterhase.gcode.3mf". The MQTT payload still
# carries the original name, so the two have to be reconciled before they can be compared.
FILENAME_ILLEGAL_CHARS = '/\\:*?"<>|'


def encode_illegal_filename_chars(name: str) -> str:
    """The spelling the printer uses on disk for a model name: illegal characters as lowercase hex."""
    return "".join(
        format(ord(c), "02x") if c in FILENAME_ILLEGAL_CHARS else c for c in name
    )


def has_illegal_filename_chars(name: str) -> bool:
    return any(c in FILENAME_ILLEGAL_CHARS for c in name)


# Characters that commonly differ between a task name and the file it was saved as: a file copied
# by hand often has underscores where the title has spaces.
FILENAME_SEPARATOR_CHARS = " _-"


def task_name_variants(name: str) -> list[str]:
    """The task name as reported, plus the same with XML character references decoded. The firmware
    copies a 3mf title into the MQTT task name verbatim, so a title containing & < > or quotes
    arrives as &amp; &lt; &gt; &quot; while the file on disk carries the real characters."""
    variants = [name]
    decoded = html.unescape(name)
    if decoded != name:
        variants.append(decoded)
    return variants


# Substitutions observed for a character that cannot appear in a file name: the printer's hex
# code ("/" -> "2f"), an underscore, or nothing at all (Bambu Studio deletes it when saving to
# the card). Anything broader lets an illegal character stand for unrelated text, which turns a
# missed match into a wrong one.
ILLEGAL_CHAR_SUBSTITUTION = "(?:[0-9a-f]{2}|_)?"


def model_name_pattern(name: str) -> re.Pattern:
    """A pattern matching any on-disk spelling of a model name.

    A run of spaces, underscores, hyphens and illegal characters is treated as one gap: Bambu
    Studio deletes the illegal characters and collapses the whitespace around them, so
    "Mini Hase / Osterhase" is saved as "Mini_Hase_Osterhase". Within a gap each illegal
    character may appear as one of the observed substitutions. Case is ignored.
    """
    separator = f"[{re.escape(FILENAME_SEPARATOR_CHARS)}]"
    gap_chars = FILENAME_SEPARATOR_CHARS + FILENAME_ILLEGAL_CHARS
    parts = []
    i = 0
    while i < len(name):
        if name[i] not in gap_chars:
            parts.append(re.escape(name[i]))
            i += 1
            continue
        end = i
        while end < len(name) and name[end] in gap_chars:
            end += 1
        illegal_count = sum(1 for c in name[i:end] if c in FILENAME_ILLEGAL_CHARS)
        if illegal_count:
            parts.append(
                f"{separator}*".join(
                    [""] + [ILLEGAL_CHAR_SUBSTITUTION] * illegal_count + [""]
                )
            )
        elif i == 0 or end == len(name):
            parts.append(f"{separator}*")
        else:
            parts.append(f"{separator}+")
        i = end
    return re.compile("".join(parts), re.IGNORECASE)


def strip_model_extension(filename: str) -> str:
    lowered = filename.lower()
    for extension in (".gcode.3mf", ".3mf"):
        if lowered.endswith(extension):
            return filename[: -len(extension)]
    return filename


class ModelCache:
    """Downloads and caches the printer's files: models, metadata and timelapses.

    This class is the sole manager of the model and timelapse caches: everything that
    talks to the printer over FTPS or port 6000 to fill them lives here. Model data is
    only read from the local cache; the cache is refreshed from the printer by
    refresh_print_cache(), which downloads the first missing file that would survive
    pruning, and reports through the cache_new_file event when it found one.
    All refresh and download work runs on a background thread, never on the caller's.
    PrintJob delegates the members that were moved here, so the public surface
    (last_timelapse_path, model_download_percentage, prune/clear methods) stays on PrintJob.
    """

    # Minimum time between remote model download progress updates.
    MODEL_DOWNLOAD_PROGRESS_INTERVAL = 10.0

    # Files kept in the local print history and timelapse caches. A sidecar shares its primary
    # file's base name and is removed along with it. The extracted gcode is not a generic
    # sidecar: only the active print's is kept (see _extract_gcode).
    PRINT_CACHE_EXTENSIONS = [".3mf"]
    # {name}.manifest records which sidecars a full asset extraction wrote for a
    # cached 3mf, with the version of that extraction scheme. A missing manifest or
    # a mismatched version means the full extraction runs again.
    PRINT_CACHE_ASSETS_SUFFIX = ".manifest"
    PRINT_CACHE_ASSETS_VERSION = 1
    # Companions the printer stored next to the 3mf on its own storage, never
    # extracted from the archive: matched by suffix, so the scan can't tell which
    # of the 3mf's own pngs a bare .png belongs to. Every other sidecar is listed
    # by name in PRINT_CACHE_EXTRA_SIDECARS.
    PRINT_CACHE_SIDECAR_EXTENSIONS = [".jpg", ".jpeg", ".png"]
    # Every sidecar a cached 3mf carries next to it, by name template: {name} is
    # the cached 3mf's base name, {plate} the plate the cover came from. The
    # archive entry patterns are looked up case-insensitively; a pattern with no
    # {plate} is plate-independent, and an empty one is a target the printer's
    # archive never provides directly - {name}.png is the cover, the plate_N.png
    # the slice info names; {name}.pick.png the pick_N.png entry; {name}.manifest
    # the extraction's own record.
    PRINT_CACHE_EXTRA_SIDECARS = [
        # The cover: always rewritten from the archive, the pick image may be
        # sitting under its name.
        ("{name}.png", ""),
        # The plate image family: the plate image itself, a small preview, a
        # no-light render, the plate top render, the plate metadata and the gcode
        # checksum. Only the plate the cover came from.
        ("{name}.plate.png", "Metadata/plate_{plate}.png"),
        ("{name}.plate_small.png", "Metadata/plate_{plate}_small.png"),
        ("{name}.plate_no_light.png", "Metadata/plate_no_light_{plate}.png"),
        ("{name}.top.png", "Metadata/top_{plate}.png"),
        ("{name}.plate.json", "Metadata/plate_{plate}.json"),
        ("{name}.plate.gcode.md5", "Metadata/plate_{plate}.gcode.md5"),
        # The fixed-name Metadata/ entries.
        ("{name}.project_settings.config", "Metadata/project_settings.config"),
        ("{name}.model_settings.config", "Metadata/model_settings.config"),
        ("{name}.filament_sequence.json", "Metadata/filament_sequence.json"),
        ("{name}.cut_information.xml", "Metadata/cut_information.xml"),
        ("{name}.slice_info.config", "Metadata/slice_info.config"),
        # The pick image: always rewritten from the archive for the same reason
        # as the cover.
        ("{name}.pick.png", ""),
        # The extraction's own record, written after the sidecars land.
        ("{name}" + PRINT_CACHE_ASSETS_SUFFIX, ""),
    ]
    TIMELAPSE_CACHE_EXTENSIONS = [".mp4", ".avi", ".mov"]
    TIMELAPSE_CACHE_SIDECAR_EXTENSIONS = [".jpg", ".jpeg", ".png"]

    # FTP implementation differences between P1 and X1 printers:
    # - X1 includes the path in the returned filenames for the NLST command
    # - P1 just returns the bare filename
    #
    # Known filepath configurations:
    #
    # X1 lan mode print
    #   Orca 2.2.0 'print' of 3mf file
    #     "gcode_file": "/data/Metadata/plate_1.gcode",
    #     "subtask_name": "Clamshell Parts Box",
    #     FILE: /Clamshell Parts Box.gcode.3mf
    #
    # P1 lan mode print:
    #   Bambu Studio 'print' of 3mf file
    #     "gcode_file": "36mm.gcode.3mf",
    #     "subtask_name": "36mm",
    #     FILE: /36mm.gcode.3mf
    #
    # X1C cloud print:
    #   Bambu Studio 'print' of unsaved workspace
    #     gcode_filename = data/metadata/plate_1.gcode (ramdisk - not accessible via ftp)
    #     subtask_name = FILENAME
    #     FILE: /cache/FILENAME.3mf
    #
    # P1 cloud print:
    #   Bambu Studio 'print' of unsaved workspace
    #     gcode_filename = Cube + Cube + Cube + Cube + Cube.3mf
    #     subtask_name = Cube + Cube + Cube + Cube + Cube
    #     FILE: /cache/Cube + Cube + Cube + Cube + Cube.3mf
    #
    # X1 cloud print:
    #   Makerworld print
    #     gcode_filename = /data/metadata/plate_3.gcode
    #     subtask_name = Lovers Valentine Day Shadowbox
    #     FILE: /cache/Lovers Valentine Day Shadowbox.3mf
    #
    # P1 cloud print:
    #   Makerworld print
    #     gcode_filename = Lovers Valentine Day Shadowbox.3mf
    #     subtask_name = Lovers Valentine Day Shadowbox
    #     FILE: /cache/Lovers Valentine Day Shadowbox.3mf
    #

    ftp_search_paths = ["/cache/", "/"]
    timelapse_search_paths = ["/timelapse"]

    def __init__(self, print_job: PrintJob):
        self._job = print_job

    @property
    def _client(self):
        return self._job._client

    def _remote_media_sources(self) -> list[RemoteMediaSource]:
        if not self._client.ftp_enabled:
            return []

        try:
            self._client.probe_remote_media_sources()
        except Exception as e:
            LOGGER.debug(
                f"Remote media source probe failed during media trigger: {type(e)} Args: {e}"
            )

        sources: list[RemoteMediaSource] = []
        if self._client.tcp6000_media_supported is True:
            sources.append(Tcp6000MediaSource(self._client))
        sources.append(Ftps990MediaSource(self._client))
        return sources

    def _close_remote_media_sources(self, sources: list[RemoteMediaSource]) -> None:
        for source in sources:
            try:
                source.close()
            except Exception:
                pass

    def _collect_remote_files(
        self,
        sources: list[RemoteMediaSource],
        media_type: str,
        extensions: list[str],
        ftps_search_paths: list[str] | None = None,
    ) -> list[RemoteMediaFile]:
        files: list[RemoteMediaFile] = []
        errors: list[str] = []
        for source in sources:
            try:
                source_files = source.list_files(
                    media_type=media_type,
                    extensions=extensions,
                    search_paths=ftps_search_paths
                    if source.name == Ftps990MediaSource.name
                    else None,
                )
                LOGGER.debug(
                    f"{source.name} found {len(source_files)} {media_type} candidate(s)"
                )
                files.extend(source_files)
            except Exception as e:
                LOGGER.debug(
                    f"{source.name} failed listing {media_type}: {type(e)} Args: {e}"
                )
                errors.append(f"{source.name}: {type(e).__name__}: {e}")

        self._report_media_reachability(media_type, sources, errors)
        return sort_newest_first(dedupe_remote_files(files))

    def _download_remote_file_atomic(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        final_path: Path,
        progress_callback: ProgressCallback | None = None,
    ) -> int:
        final_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = Path(f"{final_path}.part")
        try:
            if part_path.exists():
                part_path.unlink()
        except Exception:
            pass

        try:
            downloaded_size = source.download_file(
                remote_file,
                part_path,
                progress_callback=progress_callback,
            )
            expected_size = int(remote_file.size or 0)
            if expected_size > 0 and downloaded_size != expected_size:
                raise RemoteMediaError(
                    f"Remote download size mismatch for {remote_file.path}: "
                    f"{downloaded_size} != {expected_size}"
                )
            os.replace(part_path, final_path)
            self._stamp_cache_file_time(final_path, remote_file)
            return downloaded_size
        except Exception:
            try:
                if part_path.exists():
                    part_path.unlink()
            except Exception:
                pass
            raise

    @staticmethod
    def _stamp_cache_file_time(local_path: Path, remote_file: RemoteMediaFile) -> bool:
        """Give the local copy the file's modification time from the printer's listing.

        The cache's own ordering (pruning, matching, "is this cached?") runs on mtime, so a
        file that carries the printer's time keeps the order of the printer's files. Only
        the modification time is set; the access time is left at now, which is what the
        touch-the-file-on-every-use behaviour relied on. Returns whether it was set."""
        if remote_file.modified is None:
            return False
        modified = remote_file.modified
        if modified.tzinfo is None:
            modified = modified.replace(tzinfo=UTC)
        try:
            current_mtime = local_path.stat().st_mtime
            remote_stamp = modified.timestamp()
            if abs(current_mtime - remote_stamp) < 1:
                return False
            os.utime(local_path, ns=(time.time_ns(), int(remote_stamp * 1e9)))
            return True
        except OSError as err:
            LOGGER.debug(
                f"Could not set the cache time of {local_path} to the printer's "
                f"{modified.isoformat()}: {err}"
            )
            return False

    def _sync_cache_file_time(
        self, local_path: Path, remote_file: RemoteMediaFile
    ) -> None:
        """Re-stamp a file that is already cached but carries a different time from the
        printer's, so the cache order keeps matching the printer's order."""
        self._stamp_cache_file_time(local_path, remote_file)

    def _remote_file_aliases(
        self,
        remote_files: list[RemoteMediaFile],
        selected: RemoteMediaFile,
    ) -> list[RemoteMediaFile]:
        aliases = [
            file
            for file in remote_files
            if self._same_remote_media_file(file, selected)
        ]
        return sorted(
            aliases,
            key=lambda file: (source_priority(file.source), file.sort_time, file.size),
            reverse=True,
        )

    def _remote_file_is_stable(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        media_type: str,
        extensions: list[str],
        ftps_search_paths: list[str] | None = None,
        wait_seconds: float = 1.0,
    ) -> bool:
        expected_size = int(remote_file.size or 0)
        if expected_size <= 0:
            return True

        time.sleep(wait_seconds)
        try:
            refreshed_files = source.list_files(
                media_type=media_type,
                extensions=extensions,
                search_paths=ftps_search_paths
                if source.name == Ftps990MediaSource.name
                else None,
            )
        except Exception as e:
            LOGGER.debug(
                f"Could not confirm remote file stability for {remote_file.path}: {type(e)} Args: {e}"
            )
            return True

        refreshed = next(
            (
                file
                for file in refreshed_files
                if self._same_remote_media_file(file, remote_file)
            ),
            None,
        )
        if refreshed is None:
            LOGGER.debug(f"Remote file disappeared before download: {remote_file.path}")
            return False
        if int(refreshed.size or 0) != expected_size:
            LOGGER.debug(
                f"Remote file is still changing: {remote_file.path} "
                f"{expected_size} -> {refreshed.size}"
            )
            return False
        return True

    def _job_gcode_file(self) -> str:
        return self._job.gcode_file

    def _job_subtask_name(self) -> str:
        return self._job._subtask_name

    def _end_failed_model_download(self) -> None:
        self._job._end_failed_model_download()

    @property
    def last_timelapse_path(self) -> str | None:
        return self._job.last_timelapse_path

    @last_timelapse_path.setter
    def last_timelapse_path(self, value: str | None) -> None:
        self._job.last_timelapse_path = value

    def _report_media_reachability(
        self, media_type: str, sources: list[RemoteMediaSource], errors: list[str]
    ) -> None:
        """Warn once when no media source could be read, and say when one works again."""
        if not sources:
            return
        if len(errors) == len(sources):
            if not self._job._media_unreachable_warned:
                self._job._media_unreachable_warned = True
                LOGGER.warning(
                    f"Could not read the printer's storage to fetch {media_type} files "
                    f"({'; '.join(errors)}). Print models and timelapses will not be cached "
                    f"until Home Assistant can reach the printer on port 990 (FTPS)."
                )
        elif self._job._media_unreachable_warned:
            self._job._media_unreachable_warned = False
            LOGGER.info(
                "The printer's storage is reachable again for model and timelapse downloads."
            )

    def _same_remote_media_file(
        self, left: RemoteMediaFile, right: RemoteMediaFile
    ) -> bool:
        if left.media_type != right.media_type:
            return False
        if canonical_storage(left.storage) != canonical_storage(right.storage):
            return False
        left_path = left.path.replace("\\", "/").strip("/").lower()
        right_path = right.path.replace("\\", "/").strip("/").lower()
        if left_path and right_path and left_path == right_path:
            return True
        if left.size > 0 and right.size > 0 and left.size != right.size:
            return False
        return left.basename.lower() == right.basename.lower()

    def _model_filenames_to_try(self) -> list[str]:
        filenames_to_try = []

        # The 3mf the printer says it is printing identifies this job. A task name doesn't: an
        # older job with the same name can still be on the printer under a different file name.
        if self._job_gcode_file().endswith(".3mf"):
            filenames_to_try.append(self._job_gcode_file())

        if self._job_subtask_name() != "":
            # The raw name is only worth trying when it could be a file name at all. One containing
            # a path separator never is, and its truncated basename could match an unrelated file.
            names = []
            for task_name in task_name_variants(self._job_subtask_name()):
                if "/" not in task_name and "\\" not in task_name:
                    names.append(task_name)
                if has_illegal_filename_chars(task_name):
                    names.append(encode_illegal_filename_chars(task_name))
            names = list(dict.fromkeys(names))
            for name in names:
                if name.endswith(".3mf"):
                    filenames_to_try.append(name)
                else:
                    filenames_to_try.append(f"{name}.3mf")
                    filenames_to_try.append(f"{name}.gcode.3mf")

        if (
            (self._job_gcode_file() != "")
            and not self._job_gcode_file().endswith(".3mf")
            and (self._job_subtask_name() != self._job_gcode_file())
        ):
            filenames_to_try.append(f"{self._job_gcode_file()}.3mf")
            filenames_to_try.append(f"{self._job_gcode_file()}.gcode.3mf")

        return list(dict.fromkeys(filenames_to_try))

    def _remote_model_matches(
        self, remote_file: RemoteMediaFile, candidate: str
    ) -> bool:
        candidate = candidate.replace("\\", "/").lstrip("/")
        remote_path = remote_file.path.replace("\\", "/").lstrip("/")
        remote_name = remote_file.basename.replace("\\", "/")
        return remote_path == candidate or remote_name == candidate.rsplit("/", 1)[-1]

    def _model_cache_paths(self, remote_file: RemoteMediaFile) -> tuple[Path, Path]:
        cache_root = Path(self._client.cache_path) / "prints"
        size = int(remote_file.size)
        filename = remote_file.basename

        if remote_file.source == Ftps990MediaSource.name:
            relative_path = Path(remote_file.path.lstrip("/"))
            subdir = relative_path.parent
        else:
            subdir = Path("cache")

        if size <= 0:
            cache_file_path = cache_root / subdir / filename
            cache_file_path_legacy = cache_file_path
        elif filename.startswith(f"{size}-"):
            cache_file_path = cache_root / subdir / filename
            cache_file_path_legacy = (
                cache_root / subdir / filename.removeprefix(f"{size}-")
            )
        else:
            cache_file_path = cache_root / subdir / f"{size}-{filename}"
            cache_file_path_legacy = cache_root / subdir / filename

        return cache_file_path, cache_file_path_legacy

    def _download_model_file_from_remote(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        progress_callback=None,
    ) -> str | None:
        cache_file_path, cache_file_path_legacy = self._model_cache_paths(remote_file)
        size = int(remote_file.size)
        cache_file_path.parent.mkdir(parents=True, exist_ok=True)

        if (
            size > 0
            and cache_file_path.exists()
            and cache_file_path.stat().st_size == size
        ):
            # File already in cache
            os.utime(cache_file_path, None)
            return str(cache_file_path)

        if (
            size > 0
            and cache_file_path_legacy.exists()
            and cache_file_path_legacy.stat().st_size == size
        ):
            # File already in legacy cache
            extensions = [
                ".3mf",
                ".gcode",
                ".png",
                ".slice_info.config",
            ]
            for extension in extensions:
                src = cache_file_path_legacy.with_suffix("").with_suffix(extension)
                dst = cache_file_path.with_suffix("").with_suffix(extension)
                if src.exists():
                    LOGGER.debug(f"Moving {src} -> {dst}")
                    try:
                        shutil.move(str(src), str(dst))
                    except Exception as e:
                        LOGGER.debug(f"Failed moving {src} -> {dst}: {e}")
            os.utime(cache_file_path, None)
            return str(cache_file_path)

        total_start_time = time.time()
        last_percentage = -1
        last_progress_time: float | None = None
        self._job._ftp_download_percentage = 0

        def download_progress_callback(percentage: int) -> None:
            nonlocal last_percentage, last_progress_time
            if last_percentage == percentage:
                return

            self._job._ftp_download_percentage = int(percentage)
            self._client.callback("event_printer_data_update")
            if progress_callback:
                progress_callback(percentage)

            current_time = time.monotonic()
            if (
                percentage < 100
                and last_progress_time is not None
                and current_time - last_progress_time
                < self.MODEL_DOWNLOAD_PROGRESS_INTERVAL
            ):
                return

            LOGGER.debug(f"Remote model download progress: {percentage:.0f}%")
            last_percentage = percentage
            last_progress_time = current_time

        try:
            downloaded_size = self._download_remote_file_atomic(
                source,
                remote_file,
                cache_file_path,
                progress_callback=download_progress_callback,
            )
            download_progress_callback(100)
            download_time = time.time() - total_start_time
            download_speed = downloaded_size / download_time if download_time > 0 else 0
            LOGGER.debug(
                f"Successfully downloaded '{remote_file.path}' from {remote_file.source}/"
                f"{remote_file.storage} to cache. Time: {download_time:.0f}s, "
                f"Speed: {download_speed / 1024:.0f} KB/s"
            )
            return str(cache_file_path)
        except Exception as e:
            LOGGER.debug(
                f"Failed downloading model {remote_file.path} from {remote_file.source}/"
                f"{remote_file.storage}: {type(e)} Args: {e}"
            )
            self._end_failed_model_download()
            return None

    def _cached_model_file(self, remote_file: RemoteMediaFile) -> str | None:
        """The local copy of a printer 3mf, if the print cache already holds it. Never downloads."""
        size = int(remote_file.size)
        for path in self._model_cache_paths(remote_file):
            if path.exists():
                local_size = path.stat().st_size
                if size > 0 and local_size != size:
                    continue
                self._sync_cache_file_time(path, remote_file)
                return str(path)
        return None

    def _extract_missing_model_sidecars(self) -> bool:
        """Recreate the sidecars a cached 3mf should have next to it.

        The refresh comparison only checks the 3mf itself, so a sidecar created only in
        a later version of the integration would be missing. The decision runs off the
        {name}.manifest manifest: no manifest, or one whose version doesn't match,
        means the full asset extraction runs; an up-to-date manifest means nothing is
        scanned. A sidecar the archive can't produce - a .jpg companion the printer
        kept next to the 3mf, say - is left missing rather than invented. Whether the
        extraction ran or not, the sidecars are re-stamped to the 3mf's time if they
        drifted. Returns whether any cached file's sidecars were touched."""
        cache_dir = Path(self._client.cache_path) / "prints"
        if not cache_dir.is_dir():
            return False
        touched = False
        for model_path in cache_dir.rglob("*.3mf"):
            if not model_path.is_file():
                continue
            if not self._model_assets_up_to_date(model_path):
                if self._extract_model_sidecars(model_path):
                    touched = True
            # The time check runs on every cached 3mf, not only on a refreshed one:
            # sidecars written by an older version of the integration never went
            # through the sync, and their times must be fixed up too.
            if self._sync_model_sidecar_times(model_path):
                touched = True
        return touched

    @classmethod
    def _model_assets_path(cls, model_path: Path) -> Path:
        """The {name}.manifest of one cached 3mf."""
        return model_path.with_name(
            model_path.name[: -len(".3mf")] + cls.PRINT_CACHE_ASSETS_SUFFIX
        )

    @classmethod
    def _model_assets_up_to_date(cls, model_path: Path) -> bool:
        """Whether the manifest says the sidecars were fully extracted at this version.

        A missing or unreadable manifest, or one written by another version of the
        extraction scheme, means not: the full asset extraction runs again. Neither
        does a manifest whose recorded model time no longer matches the 3mf: the
        3mf was rewritten, so any sidecars it now carries may differ from the ones
        extracted from the old one, and the sync only fixes timestamps, not content.
        """
        try:
            manifest = json.loads(cls._model_assets_path(model_path).read_text())
            if manifest.get("version") != cls.PRINT_CACHE_ASSETS_VERSION:
                return False
            recorded = manifest.get("model_mtime")
            if not isinstance(recorded, (int, float)):
                return False
            return abs(model_path.stat().st_mtime - float(recorded)) < 1
        except OSError, ValueError:
            return False

    @classmethod
    def _model_sidecar_paths(cls, model_path: Path) -> list[Path]:
        """The sidecar files a cached 3mf carries next to it, as extracted from its archive.

        The extra sidecars are listed by name template, not by extension, so
        pruning and the time sync match them too."""
        base = model_path.name[: -len(".3mf")]
        paths = [
            model_path.with_name(base + extension)
            for extension in ModelCache.PRINT_CACHE_SIDECAR_EXTENSIONS
        ]
        paths += [
            model_path.with_name(template.format(name=base))
            for template, _ in cls.PRINT_CACHE_EXTRA_SIDECARS
        ]
        return paths

    @staticmethod
    def _sync_model_sidecar_times(
        model_path: Path, paths: list[Path] | None = None
    ) -> bool:
        """Re-stamp the sidecars of one cached 3mf to the 3mf's own modification time.

        The sidecars belong to that one 3mf, so they keep its time: an mtime that
        drifted (a re-extraction, a file browser rewrite) would put them out of step
        with the archive they were extracted from. Returns whether any sidecar was
        re-stamped."""
        try:
            model_mtime = model_path.stat().st_mtime
        except OSError:
            return False
        synced = False
        if paths is None:
            paths = ModelCache._model_sidecar_paths(model_path)
        for path in paths:
            try:
                stat = path.stat()
            except OSError:
                continue
            if abs(stat.st_mtime - model_mtime) < 1:
                continue
            os.utime(path, ns=(stat.st_atime_ns, int(model_mtime * 1e9)))
            synced = True
        return synced

    @classmethod
    def _extract_model_sidecars(cls, model_path: Path) -> bool:
        """Run the full asset extraction for one cached 3mf, writing every sidecar it
        can find, and record what it wrote in the {name}.manifest.

        Called when the manifest is missing or from another version: the cover and
        pick images are overwritten from the archive, because a wrong pick image
        may be sitting in the cover sidecar, while every other sidecar already on
        disk is left alone. Returns whether the manifest was written: the manifest
        only lands when the archive was read, so a 3mf that can't be opened is
        retried on later refreshes."""
        # Every sidecar has a name in PRINT_CACHE_EXTRA_SIDECARS, so nothing is
        # matched by extension: each entry with an archive pattern is extracted
        # from exactly the entry its pattern names, and the entries without one -
        # the cover, the pick image and the manifest - are written specially
        # below. A file the archive holds under no pattern is left alone rather
        # than guessed into a sidecar by suffix.
        paths = cls._model_sidecar_paths(model_path)
        cover_target = next(
            (path for path in paths if path.name.endswith(".png")),
            None,
        )
        pick_target = next(
            (path for path in paths if path.name.endswith(".pick.png")),
            None,
        )
        written = False

        def write(entry_name: str, target: Path) -> None:
            nonlocal written
            with (
                archive.open(entry_name) as entry,
                open(target, "wb") as out,
            ):
                shutil.copyfileobj(entry, out)
            written = True
            LOGGER.debug(f"Restored missing cache sidecar: {target}")

        try:
            with ZipFile(model_path) as archive:
                names = archive.namelist()
                by_lower = {name.lower(): name for name in names}
                model_base = model_path.name[: -len(".3mf")]
                # The cover is the plate_N.png the slice info names; nothing else.
                cover_name = cls._find_cover_image(archive)
                plate_number = cls._slice_info_plate_index(archive)
                if cover_name is not None and cover_target is not None:
                    # Always rewritten: the version mismatch is what called this,
                    # and the file on disk may be the pick image under the cover's
                    # name.
                    write(cover_name, cover_target)
                # The plate the cover came from: the index the slice info names,
                # falling back to plate 1. Entries whose pattern takes no {plate}
                # extract the same way whichever plate it is.
                plate = plate_number or "1"
                for template, entry_pattern in cls.PRINT_CACHE_EXTRA_SIDECARS:
                    if not entry_pattern:
                        # The cover, the pick image and the manifest are handled
                        # around this loop.
                        continue
                    target = model_path.with_name(template.format(name=model_base))
                    if target.exists():
                        continue
                    entry_name = by_lower.get(entry_pattern.format(plate=plate).lower())
                    if entry_name is not None:
                        write(entry_name, target)
                if pick_target is not None:
                    # The pick image gets its own sidecar, always rewritten at this
                    # version for the same reason as the cover.
                    pick_name = next(
                        (
                            n
                            for n in names
                            if n.startswith("Metadata/pick_")
                            and n.lower().endswith(".png")
                        ),
                        None,
                    )
                    if pick_name is not None:
                        write(pick_name, pick_target)
        except Exception as e:
            LOGGER.debug(
                f"Could not restore the missing sidecars of {model_path.name}: "
                f"{type(e)} Args: {e}"
            )
            return written
        # The manifest records what the extraction wrote, so later refreshes skip
        # it until the version changes. Every sidecar the extraction touched, the
        # manifest included, is stamped to the 3mf's time: they belong to that one
        # 3mf, and the manifest also carries that time, so a rewrite of the 3mf it
        # was extracted from is caught instead of skipped.
        #
        # The recorded assets are all the sidecars the 3mf carries, not just the
        # ones written by this extraction: an earlier refresh may have written
        # some, and a later refresh is judged up-to-date off this list.
        try:
            manifest_path = cls._model_assets_path(model_path)
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": cls.PRINT_CACHE_ASSETS_VERSION,
                        "assets": sorted(
                            path.name
                            for path in cls._model_sidecar_paths(model_path)
                            if path.exists()
                        ),
                        "model_mtime": model_path.stat().st_mtime,
                    }
                )
            )
            cls._sync_model_sidecar_times(model_path, [manifest_path])
        except OSError as err:
            LOGGER.debug(
                f"Could not write the assets manifest of {model_path.name}: {err}"
            )
        return written

    @staticmethod
    def _slice_info_plate_index(archive: ZipFile) -> str | None:
        """The plate index the slice info names, or None when it is missing or unreadable."""
        try:
            slice_info = ElementTree.fromstring(
                archive.read("Metadata/slice_info.config")
            )
            for plate in slice_info.findall("plate"):
                for meta in plate:
                    if meta.get("key") == "index":
                        return meta.get("value")
        except Exception:
            pass
        return None

    @classmethod
    def _find_cover_image(cls, archive: ZipFile) -> str | None:
        """The archive entry whose png is the model's cover image.

        Only a plate_N.png entry the slice info names: plate_1.png when the slice
        info is missing or unreadable, or its index when it names one. Nothing
        else - never a pick image, never an arbitrary png."""
        names = archive.namelist()
        by_lower = {n.lower(): n for n in names}
        index = cls._slice_info_plate_index(archive)
        candidates = [f"Metadata/plate_{index}.png"] if index is not None else []
        candidates.append("Metadata/plate_1.png")
        for candidate in candidates:
            if candidate.lower() in by_lower:
                return by_lower[candidate.lower()]
        return None

    def _find_cached_model(self) -> str | None:
        """The cached file the active print was made from, by file name alone.

        The print cache stores files as '{size}-{filename}' (except the FTPS mirror path), so
        the size prefix is stripped before matching. Matched against the 3mf the printer says
        it is printing and the task name, each with the printer's spelling of illegal file
        name characters allowed to differ. The 3mf itself is never opened: only its file name
        is compared. Newest cached match first."""
        names_to_match = []
        gcode_file = self._job_gcode_file()
        if gcode_file.endswith(".3mf"):
            names_to_match.append(gcode_file)
        subtask_name = self._job_subtask_name()
        if subtask_name != "":
            for task_name in task_name_variants(subtask_name):
                if "/" not in task_name and "\\" not in task_name:
                    names_to_match.append(task_name)
                if has_illegal_filename_chars(task_name):
                    names_to_match.append(encode_illegal_filename_chars(task_name))
        names_to_match = list(dict.fromkeys(names_to_match))
        # No candidate spelling matched exactly: accept a file whose name matches the task name
        # once case, separators and the substitution of illegal characters are allowed to differ.
        fallback_pattern = (
            model_name_pattern(html.unescape(subtask_name))
            if subtask_name != ""
            else None
        )
        if not names_to_match and fallback_pattern is None:
            return None

        cache_dir = Path(self._client.cache_path) / "prints"
        if not cache_dir.is_dir():
            return None

        candidates = []
        for path in cache_dir.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in (".3mf", ".gcode.3mf"):
                continue
            name = self._strip_cache_size_prefix(path.name)
            base = strip_model_extension(name)
            matched = False
            for candidate in names_to_match:
                candidate_base = strip_model_extension(candidate)
                if base == candidate_base or (
                    model_name_pattern(candidate_base).fullmatch(base)
                ):
                    matched = True
                    break
            if (
                not matched
                and fallback_pattern is not None
                and (fallback_pattern.fullmatch(base))
            ):
                matched = True
            if matched:
                candidates.append(path)
        if not candidates:
            return None

        # Newest match first: an older job with the same name must not beat the one just printed.
        candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        selected = candidates[0]
        LOGGER.debug(f"Matched the active print to cached model {selected}")
        os.utime(selected, None)
        self._prune_extracted_gcodes(selected)
        return str(selected)

    def _prune_extracted_gcodes(self, selected: Path) -> None:
        """Delete every extracted gcode except the selected model's own.

        Only the print the match identified keeps an extracted gcode, and that print's
        is extracted by the model match itself: once the active print is matched to a
        cached file, the previous print's is deleted."""
        keep = selected.parent / (selected.name + ".gcode")
        cache_dir = Path(self._client.cache_path) / "prints"
        if not cache_dir.is_dir():
            return
        for path in cache_dir.rglob("*"):
            if path.suffix.lower() != ".gcode" or not path.is_file():
                continue
            if path.parent != keep.parent or path.name != keep.name:
                path.unlink(missing_ok=True)

    @staticmethod
    def _strip_cache_size_prefix(filename: str) -> str:
        """The cached file name without the '{size}-' prefix the print cache adds."""
        match = re.match(r"^\d+-", filename)
        return filename[match.end() :] if match else filename

    def _list_remote_models(
        self, sources: list[RemoteMediaSource]
    ) -> list[RemoteMediaFile]:
        return self._collect_remote_files(
            sources,
            media_type="model",
            extensions=[".3mf"],
            ftps_search_paths=self.ftp_search_paths,
        )

    def _model_candidate_score(self, remote_file: RemoteMediaFile) -> tuple:
        path = remote_file.path.replace("\\", "/").lower()
        name = remote_file.basename.lower()
        in_cache = 1 if "/cache/" in path or path.startswith("cache/") else 0
        gcode_3mf = 1 if name.endswith(".gcode.3mf") else 0
        if remote_file.source == Ftps990MediaSource.name:
            source_rank = 2
        elif remote_file.source == Tcp6000MediaSource.name:
            source_rank = 1
        else:
            source_rank = 0
        return (in_cache, remote_file.sort_time, gcode_3mf, source_rank)

    def _rank_model_candidates(
        self, remote_files: list[RemoteMediaFile]
    ) -> list[RemoteMediaFile]:
        """Best candidate first. Newest wins so an older file in /cache can't beat the job that
        was just sent, but that can only be judged if every candidate has a timestamp."""
        all_dated = all(file.modified is not None for file in remote_files)

        def score(remote_file: RemoteMediaFile) -> tuple:
            in_cache, sort_time, gcode_3mf, source_rank = self._model_candidate_score(
                remote_file
            )
            if all_dated:
                return (sort_time, in_cache, gcode_3mf, source_rank)
            return (in_cache, sort_time, gcode_3mf, source_rank)

        return sorted(remote_files, key=score, reverse=True)

    def _remote_candidates_for(
        self, matches: list[RemoteMediaFile]
    ) -> list[RemoteMediaFile]:
        """Aliases of the selected file first, then every other match as a fallback. A copy on
        a different storage volume is not an alias, but it is often the only copy the printer
        will actually serve."""
        ranked = self._rank_model_candidates(matches)
        selected = ranked[0]
        aliases = self._remote_file_aliases(matches, selected)
        remaining = [
            file for file in ranked if not self._same_remote_media_file(file, selected)
        ]
        return aliases + remaining

    def _apply_active_print_model(self) -> None:
        """Re-run the task match against the cache after a population pulled a new file."""
        self._job._apply_model_from_cache()

    def _attempt_remote_model_download(
        self,
        sources: list[RemoteMediaSource],
    ) -> str | None:
        """Download the active print's file, trying each named match until one lands.

        A model can be matched by more than the file name: when no candidate spelling matches,
        a file whose name matches the task name once case, separators and the substitution of
        illegal characters are allowed to differ is accepted. Nothing is ever guessed."""
        remote_files = [
            file
            for file in self._list_remote_models(sources)
            if "Metadata" not in file.path
        ]
        filenames_to_try = self._model_filenames_to_try()
        matches: list[RemoteMediaFile] = []
        for filename in filenames_to_try:
            matches = [
                file
                for file in remote_files
                if self._remote_model_matches(file, filename)
            ]
            if matches:
                break
        if not matches and self._job_subtask_name() != "":
            pattern = model_name_pattern(html.unescape(self._job_subtask_name()))
            matches = [
                file
                for file in remote_files
                if pattern.fullmatch(strip_model_extension(file.basename))
            ]
            if matches:
                selected = self._rank_model_candidates(matches)[0]
                LOGGER.debug(
                    f"Matched task name '{self._job_subtask_name()}' to {selected.path} from "
                    f"{selected.source}/{selected.storage} by pattern"
                )
        if not matches:
            # The names of the files that didn't match are left out on purpose: they are
            # the user's file names, and logging them is more than a debug message needs.
            LOGGER.debug(
                f"No model candidate matched task name '{self._job_subtask_name()}'"
            )
            return None

        return self._download_model_candidate(sources, matches)

    def _download_model_candidate(
        self,
        sources: list[RemoteMediaSource],
        matches: list[RemoteMediaFile],
    ) -> str | None:
        """Download one of the printer's copies of a matched file, best first."""
        for candidate in self._remote_candidates_for(matches):
            source = next(
                (item for item in sources if item.name == candidate.source), None
            )
            if source is None:
                # The alias helper only ever picks among matches from these sources, so a
                # missing object here means a mismatched test fixture, not a real source.
                LOGGER.debug(
                    f"No media source object found for selected model source {candidate.source}"
                )
                continue
            if not self._remote_file_is_stable(
                source,
                candidate,
                media_type="model",
                extensions=self.PRINT_CACHE_EXTENSIONS,
                ftps_search_paths=self.ftp_search_paths,
            ):
                continue

            result = self._download_model_file_from_remote(source, candidate)
            if result is not None:
                return result

        return None

    # The media thread a refresh runs on, and a request that arrives while it is busy.
    _ftpThread: threading.Thread | None = None
    _printCacheRunAgain = False

    def _refresh_on_thread(self) -> None:
        current_thread = threading.current_thread()
        current_thread.name = (
            f"{self._client._device.info.device_type}-Media-{threading.get_native_id()}"
        )
        try:
            self.refresh_print_cache()
        except Exception as e:
            LOGGER.error(f"Print cache refresh failed with exception {e}")
        finally:
            self._ftpThread = None
        if self._printCacheRunAgain:
            self._printCacheRunAgain = False
            self.refresh_print_cache_async()

    def refresh_print_cache(self) -> bool:
        """Fill the print cache from the printer with one missing file, if there is one.

        Downloads only the first missing file that the cache's limits would keep: a file
        that is not newer than the oldest cached file and would push the count or size
        past the limits is left alone, because pruning would only delete it again.
        Anything newer than the oldest cached file is always downloaded; the cache is
        pruned afterwards when it now exceeds the limits. Returns whether a new file was
        downloaded. Runs on its own thread via refresh_print_cache_async(); never on the
        caller's."""
        sources = self._remote_media_sources()
        found_new = False
        try:
            remote_files = [
                file
                for file in self._list_remote_models(sources)
                if "Metadata" not in file.path
            ]
            for remote_file in remote_files:
                source = next(
                    (item for item in sources if item.name == remote_file.source), None
                )
                if source is None:
                    continue
                # Already cached at this size; nothing to re-download.
                if self._cached_model_file(remote_file) is not None:
                    continue
                if not self._file_would_be_kept(remote_file):
                    continue
                result = self._download_model_file_from_remote(source, remote_file)
                if result is None:
                    # The printer refused this one; the rest are likely to fail too.
                    break
                found_new = True
                break
        finally:
            self._close_remote_media_sources(sources)
        # The comparison only looks at the 3mf itself, so a sidecar deleted after
        # its 3mf was cached is recreated here.
        sidecars_touched = self._extract_missing_model_sidecars()
        if found_new:
            # A new file can be the active print's own: prune to the limits, then
            # re-run the task match against the cache and announce the new file.
            self.prune_print_history_files()
            self._apply_active_print_model()
            self._client.callback("cache_new_file")
        elif sidecars_touched:
            self._apply_active_print_model()
        return found_new

    def _file_would_be_kept(self, remote_file: RemoteMediaFile) -> bool:
        """Whether the limits would keep the file if it were downloaded now.

        A file that is not newer than the oldest cached file, and would push the cache
        past the configured count or combined size, would be pruned again at once: the
        oldest file is always kept, so a file that is only as old can never replace it.
        Anything newer than the oldest cached file is always kept.
        """
        limit_count = self._client._print_cache_count
        limit_bytes = self._client._print_cache_max_mb * 1024 * 1024
        if limit_count == 0:
            return False
        cache_dir = Path(self._client.cache_path) / "prints"
        if not cache_dir.is_dir():
            return True
        cached = sorted(
            (
                path
                for path in cache_dir.rglob("*")
                if path.is_file() and path.suffix.lower() in self.PRINT_CACHE_EXTENSIONS
            ),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        if not cached:
            return True
        if limit_count > 0 and len(cached) >= limit_count:
            oldest_stamp = cached[-1].stat().st_mtime
            if remote_file.sort_time.timestamp() <= oldest_stamp:
                return False
            return True
        if limit_bytes > 0:
            total = sum(
                self._cache_entry_size(path, self._print_cache_sidecar_suffixes())
                for path in cached
            )
            if (
                total + int(remote_file.size) > limit_bytes
                and remote_file.sort_time.timestamp() <= cached[-1].stat().st_mtime
            ):
                return False
        return True

    def refresh_print_cache_async(self) -> None:
        """Run a cache refresh on its own media thread, deferring a request that
        arrives while a media thread is still running. It never runs on the caller's
        thread, which is Home Assistant's main MQTT payload processor."""
        if self._ftpThread is not None:
            self._printCacheRunAgain = True
            return
        thread = threading.Thread(target=self._refresh_on_thread, daemon=True)
        self._ftpThread = thread
        thread.start()

    def prune_print_history_files(self):
        if self._client._test_mode:
            return
        self._prune_print_history(
            keep=self._client._print_cache_count,
            max_bytes=self._client._print_cache_max_mb * 1024 * 1024,
        )

    def prune_timelapse_files(self):
        if self._client._test_mode:
            return
        LOGGER.debug("Pruning timelapse history")
        self._prune_timelapses(keep=self._client._timelapse_cache_count)

    def clear_print_history_files(self):
        """Delete every cached print model and its extracted sidecars, ignoring print_cache_count."""
        LOGGER.info("Clearing cached print history")
        self._prune_print_history(keep=0)

    def clear_timelapse_files(self):
        """Delete every cached timelapse video and thumbnail, ignoring timelapse_cache_count."""
        LOGGER.info("Clearing cached timelapses")
        self._prune_timelapses(keep=0)

    def _print_cache_sidecar_suffixes(self) -> list[str]:
        """The suffixes a cached 3mf's sidecars add to its base name, for pruning
        and size accounting: the printer's companions plus every name template in
        PRINT_CACHE_EXTRA_SIDECARS with {name} left empty."""
        return [
            *self.PRINT_CACHE_SIDECAR_EXTENSIONS,
            *(
                template.format(name="")
                for template, _ in self.PRINT_CACHE_EXTRA_SIDECARS
            ),
        ]

    def _prune_print_history(self, keep: int, max_bytes: int = 0):
        cache_dir = os.path.join(self._client.cache_path, "prints")
        self._prune_old_files(
            directory=cache_dir,
            extensions=self.PRINT_CACHE_EXTENSIONS,
            keep=keep,
            extra_extensions=self._print_cache_sidecar_suffixes(),
            max_bytes=max_bytes,
        )
        gcode_to_keep = (
            1 if (keep != 0 and self._client.settings.get("download_gcode")) else 0
        )
        self._prune_old_files(
            directory=cache_dir, extensions=[".gcode"], keep=gcode_to_keep
        )

    def _prune_timelapses(self, keep: int):
        cache_file_path = os.path.join(self._client.cache_path, "timelapse")
        self._prune_old_files(
            directory=cache_file_path,
            extensions=self.TIMELAPSE_CACHE_EXTENSIONS,
            keep=keep,
            extra_extensions=self.TIMELAPSE_CACHE_SIDECAR_EXTENSIONS,
        )
        self._refresh_last_timelapse_path(Path(cache_file_path))

    def _refresh_last_timelapse_path(self, timelapse_dir: Path):
        """Keep last_timelapse_path pointing at a file that exists.

        Pruning can delete the file, and after a restart nothing has been downloaded yet, so
        fall back to the newest timelapse already in the cache.
        """
        if self.last_timelapse_path is not None and os.path.isfile(
            self.last_timelapse_path
        ):
            return

        newest = None
        if timelapse_dir.is_dir():
            videos = [
                path
                for path in timelapse_dir.rglob("*")
                if path.is_file() and path.suffix.lower() in (".mp4", ".avi", ".mov")
            ]
            if videos:
                newest = str(max(videos, key=lambda path: path.stat().st_mtime))

        if newest != self.last_timelapse_path:
            self.last_timelapse_path = newest
            self._client.callback("event_printer_data_update")

    def _cleanup_stale_part_files(
        self, dir_path: Path, older_than_seconds: int = 24 * 60 * 60
    ) -> int:
        cutoff_time = time.time() - older_than_seconds
        deleted_count = 0
        for part_file in dir_path.rglob("*.part"):
            if not part_file.is_file():
                continue
            try:
                if os.path.getmtime(part_file) >= cutoff_time:
                    continue
                os.remove(part_file)
                deleted_count += 1
                LOGGER.debug(f"Deleted stale partial download: {part_file}")
            except Exception as e:
                LOGGER.error(
                    f"Failed to delete stale partial download {part_file}: {e}"
                )
        return deleted_count

    @staticmethod
    def _cache_entry_size(primary_file: Path, extra_extensions: list[str]) -> int:
        """Size in bytes of a cached file plus any sidecars that are pruned with it."""
        size = 0
        base_name = os.path.splitext(primary_file)[0]
        for path in [str(primary_file)] + [base_name + ext for ext in extra_extensions]:
            try:
                size += os.path.getsize(path)
            except OSError:
                pass
        return size

    def _prune_old_files(
        self,
        directory: str,
        extensions: list[str],
        keep: int,
        extra_extensions=None,
        max_bytes: int = 0,
    ):
        dir_path = Path(directory)
        if not dir_path.is_dir():
            return

        self._cleanup_stale_part_files(dir_path)

        if keep == -1 and max_bytes <= 0:
            # Cache pruning is disabled.
            LOGGER.debug("Skipping as pruning is disabled.")
            return

        if extra_extensions is None:
            extra_extensions = []

        extension_set = {extension.lower() for extension in extensions}

        # Get list of files matching the provided list of extensions
        matching_files = [
            f
            for f in dir_path.rglob("*")
            if f.is_file() and f.suffix.lower() in extension_set
        ]

        # Sort files by last modification time, newest first
        matching_files.sort(key=lambda x: os.path.getmtime(x), reverse=True)

        # Files to delete: those beyond the 'keep' most recent (-1 keeps any number)
        if keep == -1:
            kept_files, old_files = matching_files, []
        else:
            kept_files, old_files = matching_files[:keep], matching_files[keep:]

        LOGGER.debug(
            f"Keeping up to {keep} files. Deleting {len(old_files)} excess files."
        )

        if max_bytes > 0:
            # Also enforce a total size limit across each kept file and its sidecars. The newest
            # file is always kept so the active print's model is never removed.
            total_bytes = 0
            for index, primary_file in enumerate(kept_files):
                total_bytes += self._cache_entry_size(primary_file, extra_extensions)
                if index > 0 and total_bytes > max_bytes:
                    over_limit = kept_files[index:]
                    LOGGER.debug(
                        f"Cache exceeds {max_bytes} bytes. Deleting {len(over_limit)} more files."
                    )
                    old_files = over_limit + old_files
                    break

        for primary_file in old_files:
            try:
                os.remove(primary_file)
                LOGGER.debug(f"Deleted: {primary_file}")
            except Exception as e:
                LOGGER.error(f"Failed to delete {primary_file}: {e}")
                continue

            # Get base name without extension
            base_name = os.path.splitext(primary_file)[0]

            # Delete associated files with alternate extensions
            for ext in extra_extensions:
                assoc_file = base_name + ext
                if os.path.exists(assoc_file):
                    try:
                        os.remove(assoc_file)
                        LOGGER.debug(f"Deleted associated: {assoc_file}")
                    except Exception as e:
                        LOGGER.error(f"Failed to delete associated {assoc_file}: {e}")

    def _download_timelapse_thumbnail(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        local_file_path: Path,
    ) -> None:
        filename_without_extension, _ = os.path.splitext(remote_file.basename)
        thumbnail_filename = f"{filename_without_extension}.jpg"
        thumbnail_local_path = local_file_path.parent / thumbnail_filename
        if thumbnail_local_path.exists():
            return

        remote_dir = os.path.dirname(remote_file.path.replace("\\", "/"))
        if remote_dir:
            thumbnail_path = f"{remote_dir}/thumbnail/{thumbnail_filename}"
        else:
            thumbnail_path = f"thumbnail/{thumbnail_filename}"

        thumbnail_remote = RemoteMediaFile(
            name=thumbnail_filename,
            path=thumbnail_path,
            size=0,
            media_type="timelapse",
            source=remote_file.source,
            storage=remote_file.storage,
            modified=remote_file.modified,
        )

        try:
            LOGGER.debug(f"Downloading timelapse thumbnail '{thumbnail_path}'")
            self._download_remote_file_atomic(
                source, thumbnail_remote, thumbnail_local_path
            )
        except Exception as e:
            LOGGER.debug(
                f"Failed to download timelapse thumbnail {thumbnail_path}: {type(e)} Args: {e}"
            )

    def _timelapse_cache_path(self, remote_file: RemoteMediaFile) -> Path:
        if remote_file.source == Ftps990MediaSource.name:
            return Path(self._client.cache_path) / remote_file.path.lstrip("/")

        storage_segment = storage_cache_segment(remote_file.storage)
        return (
            Path(self._client.cache_path)
            / "timelapse"
            / storage_segment
            / remote_file.basename
        )

    def _download_timelapse(self):
        # If we are running in connection test mode, skip updating the last print task data.
        if self._job._client._test_mode:
            return
        if not self._job._client.ftp_enabled:
            return
        if self._job._client._timelapse_cache_count == 0:
            return
        if self._timelapse_cache_needs_population():
            thread = threading.Thread(
                target=self._async_download_timelapse, daemon=True
            )
            thread.start()

    def _timelapse_cache_needs_population(self) -> bool:
        """Whether the timelapse cache is due for a download."""
        if self._job._is_printing():
            return False
        if self.last_timelapse_path and os.path.isfile(self.last_timelapse_path):
            return False
        timelapse_dir = Path(self._client.cache_path) / "timelapse"
        if not timelapse_dir.is_dir():
            return True
        count = sum(
            1
            for path in timelapse_dir.rglob("*")
            if path.is_file() and path.suffix.lower() in self.TIMELAPSE_CACHE_EXTENSIONS
        )
        return count < self._client._timelapse_cache_count

    def _async_download_timelapse(self):
        current_thread = threading.current_thread()
        current_thread.name = (
            f"{self._client._device.info.device_type}-Media-{threading.get_native_id()}"
        )
        start_time = datetime.now()
        LOGGER.debug("Downloading latest timelapse from remote media sources")

        sources = self._remote_media_sources()
        try:
            video_extensions = self.TIMELAPSE_CACHE_EXTENSIONS
            candidates = self._collect_remote_files(
                sources,
                media_type="timelapse",
                extensions=video_extensions,
                ftps_search_paths=self.timelapse_search_paths,
            )
            if not candidates:
                LOGGER.debug("No remote timelapse candidates found.")
            else:
                download_errors: list[str] = []
                completed = False
                for remote_file in candidates:
                    source = next(
                        (item for item in sources if item.name == remote_file.source),
                        None,
                    )
                    if source is None:
                        LOGGER.debug(
                            f"No media source object found for selected timelapse source {remote_file.source}"
                        )
                        continue
                    if not self._remote_file_is_stable(
                        source,
                        remote_file,
                        media_type="timelapse",
                        extensions=video_extensions,
                        ftps_search_paths=self.timelapse_search_paths,
                        wait_seconds=2.0,
                    ):
                        continue

                    try:
                        local_file_path = self._timelapse_cache_path(remote_file)
                        should_download = False
                        if local_file_path.exists():
                            local_file_size = local_file_path.stat().st_size
                            if (
                                remote_file.size > 0
                                and local_file_size == remote_file.size
                            ):
                                LOGGER.debug("Timelapse file found in cache.")
                                os.utime(local_file_path, None)
                                if self.last_timelapse_path is None:
                                    self.last_timelapse_path = str(local_file_path)
                                    self._client.callback("event_timelapse_downloaded")
                                completed = True
                                # A negative count means unlimited, and the newest video wins:
                                # never download more than a single file in that case.
                                if self._client._timelapse_cache_count < 0:
                                    break
                                continue
                            else:
                                LOGGER.debug(
                                    f"Timelapse file size differs (local: {local_file_size}, "
                                    f"remote: {remote_file.size}). Re-downloading."
                                )
                                should_download = True
                        else:
                            LOGGER.debug(
                                "Timelapse file doesn't exist locally. Downloading."
                            )
                            should_download = True

                        if should_download:
                            LOGGER.debug(
                                f"Downloading timelapse '{remote_file.path}' from "
                                f"{remote_file.source}/{remote_file.storage}"
                            )
                            last_percentage = -1
                            last_progress_time: float | None = None

                            def download_progress_callback(percentage: int) -> None:
                                nonlocal last_percentage, last_progress_time
                                if last_percentage == percentage:
                                    return

                                current_time = time.monotonic()
                                if (
                                    percentage < 100
                                    and last_progress_time is not None
                                    and current_time - last_progress_time
                                    < self.MODEL_DOWNLOAD_PROGRESS_INTERVAL
                                ):
                                    return

                                LOGGER.debug(
                                    f"Timelapse download progress: {percentage:.0f}%"
                                )
                                last_percentage = percentage
                                last_progress_time = current_time

                            self._download_remote_file_atomic(
                                source,
                                remote_file,
                                local_file_path,
                                progress_callback=download_progress_callback,
                            )
                            download_progress_callback(100)

                        if should_download:
                            self._download_timelapse_thumbnail(
                                source, remote_file, local_file_path
                            )
                            self.last_timelapse_path = str(local_file_path)
                            LOGGER.debug(
                                f"Latest timelapse available at '{self.last_timelapse_path}'"
                            )
                            self._client.callback("event_timelapse_downloaded")
                        completed = True
                        if self._client._timelapse_cache_count < 0:
                            # Unlimited count: the newest video is the only one needed.
                            break
                    except Exception as e:
                        LOGGER.debug(
                            f"Failed downloading timelapse {remote_file.path} from "
                            f"{remote_file.source}/{remote_file.storage}: {type(e)} Args: {e}"
                        )
                        download_errors.append(
                            f"{remote_file.source}/{remote_file.storage}: {type(e).__name__}: {e}"
                        )
                if not completed and download_errors:
                    LOGGER.warning(
                        f"Could not download timelapse '{candidates[0].name}' from the printer "
                        f"({'; '.join(download_errors)})."
                    )
        finally:
            self._close_remote_media_sources(sources)

        end_time = datetime.now()

        self.prune_timelapse_files()

        LOGGER.debug(
            f"Done downloading timelapse from remote media. Elapsed time = {(end_time - start_time).seconds}s"
        )
