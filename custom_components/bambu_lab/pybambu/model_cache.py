"""Downloading, caching and pruning of the printer's files.

PrintJob owns the printer-facing state (the task it reports, its download percentage, the
path of the latest timelapse). This class holds the FTP logic around it: picking which
remote file belongs to the active print, fetching it into the local cache, and pruning
what the cache keeps. PrintJob keeps its public surface by delegating to ModelCache.

PrintJob's state is reached through the _job accessors below; the logic itself does not
touch PrintJob attributes directly.
"""

from __future__ import annotations

import ftplib
import html
import os
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from zipfile import ZipFile

from .const import LOGGER
from .media_sources import (
    Ftps990MediaSource,
    RemoteMediaFile,
    RemoteMediaSource,
    Tcp6000MediaSource,
    canonical_storage,
    sort_newest_first,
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


_MODEL_TITLE_RE = re.compile(r'<metadata name="Title">([^<]*)</metadata>')


def model_title(path: str) -> str:
    """The Title a 3mf was saved with. A print started from the printer's own file list reports
    this as its task name, and it need not match the file name."""
    with ZipFile(path) as archive:
        with archive.open("3D/3dmodel.model") as model:
            head = model.read(65536).decode("utf-8", errors="ignore")
    match = _MODEL_TITLE_RE.search(head)
    return html.unescape(match.group(1)).strip() if match else ""


def model_gcode_checksums(path: str, plate: str) -> frozenset[tuple[str, int]]:
    """Name and checksum of the plate's gcode in a 3mf, or of every plate's when plate is empty.
    Empty when the 3mf doesn't hold that gcode. Two files with the same result print the same."""
    name = rf"Metadata/plate_{re.escape(plate) if plate else '[0-9]+'}\.gcode"
    with ZipFile(path) as archive:
        return frozenset(
            (entry.filename, entry.CRC)
            for entry in archive.infolist()
            if re.fullmatch(name, entry.filename)
        )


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

    Owns the remote media fetching (tcp6000 / FTPS), the size-based local print cache and
    the timelapse cache. PrintJob delegates the members that were moved here, so the
    public surface (last_timelapse_path, model_download_percentage, prune/clear methods)
    stays on PrintJob.
    """

    # Minimum time between remote model download progress updates.
    MODEL_DOWNLOAD_PROGRESS_INTERVAL = 10.0

    # Files kept in the local print history and timelapse caches. A sidecar shares its primary
    # file's base name and is removed along with it.
    PRINT_CACHE_EXTENSIONS = [".3mf"]
    PRINT_CACHE_SIDECAR_EXTENSIONS = [".jpg", ".jpeg", ".png", ".slice_info.config"]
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

    def __init__(self, print_job: PrintJob):
        self._job = print_job

    @property
    def _client(self):
        return self._job._client

    def _job_gcode_file(self) -> str:
        return self._job.gcode_file

    def _job_subtask_name(self) -> str:
        return self._job._subtask_name

    def _job_plate_idx(self) -> int:
        return self._job.plate_idx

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

    def _model_candidate_score(
        self, remote_file: RemoteMediaFile
    ) -> tuple[int, object, int, int]:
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

    def _select_model_file(
        self,
        remote_files: list[RemoteMediaFile],
        filenames_to_try: list[str],
    ) -> RemoteMediaFile | None:
        selected_files = self._select_model_files(remote_files, filenames_to_try)
        return selected_files[0] if selected_files else None

    def _select_model_files(
        self,
        remote_files: list[RemoteMediaFile],
        filenames_to_try: list[str],
        allow_newest_fallback: bool = True,
    ) -> list[RemoteMediaFile]:
        remote_files = [file for file in remote_files if "Metadata" not in file.path]
        for filename in filenames_to_try:
            matches = [
                file
                for file in remote_files
                if self._remote_model_matches(file, filename)
            ]
            if matches:
                ranked = self._rank_model_candidates(matches)
                selected = ranked[0]
                LOGGER.debug(
                    f"Selected model candidate {selected.path} from {selected.source}/{selected.storage}"
                )
                # Aliases of the selected file first, then every other match as a
                # fallback. A copy on a different storage volume is not an alias
                # (_same_remote_media_file rejects it), but it is often the only
                # copy the printer will actually serve.
                aliases = self._job._remote_file_aliases(matches, selected)
                remaining = [
                    file
                    for file in ranked
                    if not self._same_remote_media_file(file, selected)
                ]
                return aliases + remaining

        if self._job_subtask_name() != "":
            # No candidate spelling matched. Accept a file whose name matches the task name once
            # case, separators and the substitution of illegal characters are allowed to differ.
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
                aliases = self._job._remote_file_aliases(matches, selected)
                remaining = [
                    file
                    for file in sorted(
                        matches, key=self._model_candidate_score, reverse=True
                    )
                    if not self._same_remote_media_file(file, selected)
                ]
                return aliases + remaining

        if self._job_subtask_name() == "":
            if not allow_newest_fallback:
                # The newest 3mf is only a guess and often belongs to an older print. When the
                # active print's own thumbnail is already loaded, keep it rather than guess.
                LOGGER.debug(
                    "Task name unknown and active cover already loaded; not guessing the newest 3mf."
                )
                return []
            LOGGER.debug("Falling back to newest remote 3mf file across media sources.")
            sorted_files = sort_newest_first(remote_files)
            if not sorted_files:
                return []
            return self._job._remote_file_aliases(remote_files, sorted_files[0])

        if remote_files:
            # The names of the files that didn't match are left out on purpose: they are
            # the user's file names, and logging them is more than a debug message needs.
            LOGGER.debug(
                f"No model candidate matched task name '{self._job_subtask_name()}'"
            )
        return []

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
            LOGGER.debug(f"File already in cache: {cache_file_path}")
            os.utime(cache_file_path, None)
            return str(cache_file_path)

        if (
            size > 0
            and cache_file_path_legacy.exists()
            and cache_file_path_legacy.stat().st_size == size
        ):
            LOGGER.debug(f"File already in legacy cache: {cache_file_path_legacy}")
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
            downloaded_size = self._job._download_remote_file_atomic(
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
            if path.exists() and (size <= 0 or path.stat().st_size == size):
                return str(path)
        return None

    def _find_cached_model_by_title(
        self, sources: list[RemoteMediaSource]
    ) -> str | None:
        """Last resort when no file name matches the task name: the printer can report the 3mf Title
        as the task name, so compare it with the Title of the 3mf files already in the print cache.
        Nothing is downloaded, so it only helps when the print cache is on and holds the file. The
        file must hold the printing plate, and files that would print differently are not told
        apart: no weight is better than another job's weight."""
        if not self._client.model_download_enabled:
            return None
        title = html.unescape(self._job_subtask_name() or "").strip()
        if not title:
            return None

        remote_files = self._job._list_remote_models(sources)
        if self._job._select_model_files(
            remote_files, self._job._model_filenames_to_try()
        ):
            # A file name does match, it just couldn't be downloaded. Don't guess another file.
            return None

        plate_match = re.search(r"plate_(\d+)\.gcode", self._job_gcode_file() or "")
        if plate_match:
            plate = plate_match.group(1)
        else:
            plate = str(self._job_plate_idx()) if self._job_plate_idx() else ""

        matches: dict[frozenset[tuple[str, int]], str] = {}
        for remote_file in sort_newest_first(remote_files):
            path = self._job._cached_model_file(remote_file)
            if path is None:
                continue
            try:
                if model_title(path) != title:
                    continue
                checksums = model_gcode_checksums(path, plate)
            except Exception as e:
                LOGGER.debug(f"Could not read the Title of {path}: {e}")
                continue
            if checksums:
                matches.setdefault(checksums, path)

        if not matches:
            LOGGER.debug(
                f"No cached 3mf has the Title '{title}' and the printing plate"
            )
            return None
        if len(matches) > 1:
            LOGGER.debug(
                f"Several different cached 3mf files have the Title '{title}', "
                f"not guessing: {list(matches.values())}"
            )
            return None

        path = next(iter(matches.values()))
        LOGGER.debug(f"Matched task name '{title}' to cached {path} by its 3mf Title")
        os.utime(path, None)
        return path

    def _list_remote_models(
        self, sources: list[RemoteMediaSource]
    ) -> list[RemoteMediaFile]:
        return self._job._collect_remote_files(
            sources,
            media_type="model",
            extensions=[".3mf"],
            ftps_search_paths=self.ftp_search_paths,
        )

    def _attempt_remote_model_download(
        self,
        sources: list[RemoteMediaSource],
        allow_newest_fallback: bool = True,
    ) -> str | None:
        filenames_to_try = self._job._model_filenames_to_try()
        remote_files = self._job._list_remote_models(sources)
        selected_files = self._job._select_model_files(
            remote_files,
            filenames_to_try,
            allow_newest_fallback=allow_newest_fallback,
        )
        if not selected_files:
            return None

        for selected in selected_files:
            source = next(
                (item for item in sources if item.name == selected.source), None
            )
            if source is None:
                LOGGER.debug(
                    f"No media source object found for selected model source {selected.source}"
                )
                continue
            if not self._job._remote_file_is_stable(
                source,
                selected,
                media_type="model",
                extensions=[".3mf"],
                ftps_search_paths=self.ftp_search_paths,
            ):
                continue

            result = self._job._download_model_file_from_remote(source, selected)
            if result is not None:
                return result

        return None

    # The cached files also include the file size appended to them so that new prints of the same model
    # filename but different settings can be cached independently. This keeps the print history truer and
    # allows reprints of earlier prints that had the same name.
    #
    # The legacy caching approach just put them in a matching path in the local cache for
    # the printer. If we encounter that, we move the files to the new size-based subdirectory.
    def _attempt_ftp_download_of_file(self, ftp, file_path, progress_callback=None):
        if "Metadata" in file_path:
            # This is a ram drive on the X1 and is not accessible via FTP
            return None

        cache_root = os.path.join(self._client.cache_path, "prints")

        try:
            LOGGER.debug(f"Looking for '{file_path}'")
            size = int(ftp.size(file_path))
            LOGGER.debug(f"File exists. Size: {size} bytes.")

            relative_path = Path(file_path.lstrip("/"))
            subdir = relative_path.parent
            filename = relative_path.name

            if filename.startswith(f"{size}-"):
                # Craft legacy cache filepath for backwards compatibility:
                cache_file_path = Path(cache_root) / subdir / filename
                cache_file_path_legacy = (
                    Path(cache_root) / subdir / filename.removeprefix(f"{size}-")
                )
            else:
                cache_file_path = Path(cache_root) / subdir / f"{size}-{filename}"
                cache_file_path_legacy = Path(cache_root) / subdir / filename

            # Ensure the directory exists
            cache_file_path.parent.mkdir(parents=True, exist_ok=True)

            # First check the new cache file path:
            if cache_file_path.exists() and cache_file_path.stat().st_size == size:
                LOGGER.debug(f"File already in cache: {cache_file_path}")
                # Update last edited time to refresh its cache lifetime and print order in history.
                os.utime(cache_file_path, None)
                return str(cache_file_path)

            # Check the legacy path second for backwards compatibility.
            if (
                cache_file_path_legacy.exists()
                and cache_file_path_legacy.stat().st_size == size
            ):
                LOGGER.debug(f"File already in cache: {cache_file_path_legacy}")
                # File exists but in the old naming scheme. Move files to new location.
                extensions = [
                    ".3mf",
                    ".gcode",
                    ".png",
                    ".slice_info.config",
                ]
                # Base path without the final suffix (so we can swap extensions)
                for extension in extensions:
                    src = cache_file_path_legacy.with_suffix("").with_suffix(extension)
                    dst = cache_file_path.with_suffix("").with_suffix(extension)
                    if src.exists():
                        LOGGER.debug(f"Moving {src} -> {dst}")
                        try:
                            shutil.move(str(src), str(dst))
                        except Exception as e:
                            LOGGER.debug(f"Failed moving {src} -> {dst}: {e}")

                # Update last edited time to refresh it's cache lifetime and print order in history.
                os.utime(cache_file_path, None)
                return str(cache_file_path)

            # Download to cache with progress tracking
            total_downloaded = 0
            start_time = time.time()
            last_log_percentage = 0

            self._job._ftp_download_percentage = 0

            def download_progress_callback(data):
                nonlocal total_downloaded, last_log_percentage
                try:
                    total_downloaded += len(data)
                    percentage = int((total_downloaded / size) * 100)

                    # Only log when the percentage changes.
                    if last_log_percentage != percentage:
                        LOGGER.debug(
                            f"FTP download progress: {percentage:.0f}% ({total_downloaded // 1024}/{size // 1024} KB)"
                        )
                        self._job._ftp_download_percentage = int(percentage)
                        last_log_percentage = percentage
                        self._client.callback("event_printer_data_update")

                    if progress_callback:
                        progress_callback(percentage)
                except Exception as e:
                    LOGGER.debug(f"Error in progress callback: {e}")
                    # Don't let progress callback errors break the download

            with open(str(cache_file_path), "wb") as f:
                # Create a wrapper function that combines file writing and progress tracking
                def write_with_progress(data):
                    f.write(data)
                    download_progress_callback(data)

                ftp.retrbinary(f"RETR {file_path}", write_with_progress)
                f.flush()

            # Calculate download statistics
            self._job._ftp_download_percentage = 100
            end_time = time.time()
            download_time = end_time - start_time
            download_speed = size / download_time if download_time > 0 else 0

            LOGGER.debug(
                f"Successfully downloaded '{file_path}' to cache. Time: {download_time:.0f}s, Speed: {download_speed / 1024:.0f} KB/s"
            )
            return str(cache_file_path)

        except ftplib.error_perm as e:
            if "550" not in str(e.args):  # 550 is unavailable.
                LOGGER.debug(f"Failed to download model at '{file_path}': {e}")
            self._end_failed_model_download()
        except Exception as e:
            LOGGER.debug(f"Unexpected exception at '{file_path}': {type(e)} Args: {e}")
            self._end_failed_model_download()
        return None

    def _attempt_ftp_download_of_file_from_search_path(self, ftp, filename):
        for path in self.ftp_search_paths:
            file_path = f"{path}{filename.lstrip('/')}"
            result = self._attempt_ftp_download_of_file(ftp, file_path)
            if result is not None:
                return result
        return None

    def _attempt_ftp_download(self, ftp) -> str | None:

        filenames_to_try = []

        # First test if the subtaskname exists as a 3mf
        if self._job_subtask_name() != "":
            if self._job_subtask_name().endswith(".3mf"):
                filenames_to_try.append(self._job_subtask_name())
            else:
                filenames_to_try.append(f"{self._job_subtask_name()}.3mf")
                filenames_to_try.append(f"{self._job_subtask_name()}.gcode.3mf")

        # If we didn't find it then try the gcode file
        if (self._job_gcode_file() != "") and (
            self._job_subtask_name() != self._job_gcode_file()
        ):
            if self._job_gcode_file().endswith(".3mf"):
                filenames_to_try.append(self._job_gcode_file())
            else:
                filenames_to_try.append(f"{self._job_gcode_file()}.3mf")
                filenames_to_try.append(f"{self._job_gcode_file()}.gcode.3mf")

        # Try each candidate filename in order
        for filename in filenames_to_try:
            model_file = self._attempt_ftp_download_of_file_from_search_path(
                ftp, filename=filename
            )
            if model_file is not None:
                return model_file

        if self._job_subtask_name() == "":
            # Fall back to find the latest file by timestamp but only if we don't have a subtask name set - printer must have been rebooted.
            LOGGER.debug("Falling back to searching for latest 3mf file.")
            model_path = self._job._find_latest_file(
                ftp, self.ftp_search_paths, [".3mf"]
            )
            if model_path is not None:
                model_file_path = self._attempt_ftp_download_of_file(ftp, model_path)
                return model_file_path

        return None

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
        thread = threading.Thread(
            target=self._job._async_download_timelapse, daemon=True
        )
        thread.start()

    def _async_download_timelapse(self):
        current_thread = threading.current_thread()
        current_thread.name = (
            f"{self._client._device.info.device_type}-Media-{threading.get_native_id()}"
        )
        start_time = datetime.now()
        LOGGER.debug("Downloading latest timelapse from remote media sources")

        sources = self._job._remote_media_sources()
        try:
            video_extensions = [".mp4", ".avi", ".mov"]
            candidates = self._job._collect_remote_files(
                sources,
                media_type="timelapse",
                extensions=video_extensions,
                ftps_search_paths=["/timelapse"],
            )
            if not candidates:
                LOGGER.debug("No remote timelapse candidates found.")
            else:
                download_errors: list[str] = []
                selected_aliases = self._job._remote_file_aliases(
                    candidates, candidates[0]
                )
                for remote_file in selected_aliases:
                    source = next(
                        (item for item in sources if item.name == remote_file.source),
                        None,
                    )
                    if source is None:
                        LOGGER.debug(
                            f"No media source object found for selected timelapse source {remote_file.source}"
                        )
                        continue
                    if not self._job._remote_file_is_stable(
                        source,
                        remote_file,
                        media_type="timelapse",
                        extensions=video_extensions,
                        ftps_search_paths=["/timelapse"],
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

                            self._job._download_remote_file_atomic(
                                source,
                                remote_file,
                                local_file_path,
                                progress_callback=download_progress_callback,
                            )
                            download_progress_callback(100)

                        self._job._download_timelapse_thumbnail(
                            source, remote_file, local_file_path
                        )
                        self.last_timelapse_path = str(local_file_path)
                        LOGGER.debug(
                            f"Latest timelapse available at '{self.last_timelapse_path}'"
                        )
                        self._client.callback("event_timelapse_downloaded")
                        break
                    except Exception as e:
                        LOGGER.debug(
                            f"Failed downloading timelapse {remote_file.path} from "
                            f"{remote_file.source}/{remote_file.storage}: {type(e)} Args: {e}"
                        )
                        download_errors.append(
                            f"{remote_file.source}/{remote_file.storage}: {type(e).__name__}: {e}"
                        )
                else:
                    if download_errors:
                        LOGGER.warning(
                            f"Could not download timelapse '{candidates[0].name}' from the printer "
                            f"({'; '.join(download_errors)})."
                        )
        finally:
            self._job._close_remote_media_sources(sources)

        end_time = datetime.now()

        self._job.prune_timelapse_files()

        LOGGER.debug(
            f"Done downloading timelapse from remote media. Elapsed time = {(end_time - start_time).seconds}s"
        )
