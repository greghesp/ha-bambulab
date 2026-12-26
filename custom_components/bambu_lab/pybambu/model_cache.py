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
import os
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .const import LOGGER
from .media_sources import (
    Ftps990MediaSource,
    RemoteMediaFile,
    RemoteMediaSource,
    Tcp6000MediaSource,
    canonical_storage,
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

    Model data is only read from the local cache: it is filled from the printer in reverse
    time order while the printer is idle, one file at a time, within the print cache
    limits. The same flow fills the timelapse cache, but only after the model cache has
    fully populated. All population work runs on a background thread, never on the caller's.
    PrintJob delegates the members that were moved here, so the public surface
    (last_timelapse_path, model_download_percentage, prune/clear methods) stays on PrintJob.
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
    timelapse_search_paths = ["/timelapse"]

    def __init__(self, print_job: PrintJob):
        self._job = print_job

    @property
    def _client(self):
        return self._job._client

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
        return str(selected)

    @staticmethod
    def _strip_cache_size_prefix(filename: str) -> str:
        """The cached file name without the '{size}-' prefix the print cache adds."""
        match = re.match(r"^\d+-", filename)
        return filename[match.end() :] if match else filename

    def _list_remote_models(
        self, sources: list[RemoteMediaSource]
    ) -> list[RemoteMediaFile]:
        return self._job._collect_remote_files(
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
        self, remote_files: list[RemoteMediaFile], matches: list[RemoteMediaFile]
    ) -> list[RemoteMediaFile]:
        """Aliases of the selected file first, then every other match as a fallback. A copy on
        a different storage volume is not an alias, but it is often the only copy the printer
        will actually serve."""
        ranked = self._rank_model_candidates(matches)
        selected = ranked[0]
        aliases = self._job._remote_file_aliases(matches, selected)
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

        for candidate in self._remote_candidates_for(remote_files, matches):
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
            if not self._job._remote_file_is_stable(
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

    def _async_populate_print_cache(self) -> None:
        """Run the print cache population on its own media thread, deferring a request
        that arrives while a media thread is still running. It never runs on the caller's
        thread, which is Home Assistant's main MQTT payload processor. The population is
        the print cache update: it fills the cache newest-first while the printer is idle."""
        if self._job._ftpThread is not None:
            LOGGER.debug("Print cache population deferred: media thread is running.")
            self._job._printCacheRunAgain = True
            return
        thread = threading.Thread(
            target=self._populate_print_cache_on_thread, daemon=True
        )
        self._job._ftpThread = thread
        thread.start()

    def _populate_print_cache_on_thread(self) -> None:
        current_thread = threading.current_thread()
        current_thread.name = (
            f"{self._client._device.info.device_type}-Media-{threading.get_native_id()}"
        )
        try:
            self._populate_print_cache()
        except Exception as e:
            LOGGER.error(f"Print cache population failed with exception {e}")
        finally:
            self._job._ftpThread = None
        if self._job._printCacheRunAgain:
            self._job._printCacheRunAgain = False
            self._async_populate_print_cache()

    def _populate_print_cache(self) -> None:
        """Fill the print cache from the printer, newest file first.

        Downloads one file at a time only while the cache still has room for it: the newest
        files are the ones downloaded, and pruning afterwards evicts anything beyond the
        configured limits. Nothing is downloaded that the limits would delete at once.
        It runs for every file the cache holds, and when it pulls a new one the task
        match is re-run against it."""
        sources = self._job._remote_media_sources()
        pulled_new_file = False
        try:
            remote_files = self._list_remote_models(sources)
            for remote_file in remote_files:
                if self._job._is_printing():
                    LOGGER.debug(
                        "Printer is no longer idle; stopping cache population."
                    )
                    break
                source = next(
                    (item for item in sources if item.name == remote_file.source), None
                )
                if source is None:
                    continue
                # Already cached at this size; nothing to do but keep it fresh.
                if self._job._cached_model_file(remote_file) is not None:
                    continue
                if self._print_cache_full():
                    break
                result = self._download_model_file_from_remote(source, remote_file)
                if result is None:
                    # The printer refused this one; the rest are likely to fail too.
                    break
                pulled_new_file = True
        finally:
            self._job._close_remote_media_sources(sources)
        self._job.prune_print_history_files()
        # A new file in the cache can be the active print's own, so the match is
        # re-run against it. The match never downloads, it only reads the cache.
        if pulled_new_file:
            self._apply_active_print_model()

    def _print_cache_full(self) -> bool:
        """Whether the print cache already holds the configured number or bytes of models."""
        count = self._client._print_cache_count
        if count == 0:
            return True
        cache_dir = Path(self._client.cache_path) / "prints"
        cached = [
            path
            for path in cache_dir.rglob("*")
            if path.is_file() and path.suffix.lower() in self.PRINT_CACHE_EXTENSIONS
        ]
        if count > 0 and len(cached) >= count:
            return True
        max_bytes = self._client._print_cache_max_mb
        if max_bytes > 0:
            total = sum(path.stat().st_size for path in cached)
            if total >= max_bytes * 1024 * 1024:
                return True
        return False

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

        sources = self._job._remote_media_sources()
        try:
            video_extensions = self.TIMELAPSE_CACHE_EXTENSIONS
            candidates = self._job._collect_remote_files(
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
                    if not self._job._remote_file_is_stable(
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

                            self._job._download_remote_file_atomic(
                                source,
                                remote_file,
                                local_file_path,
                                progress_callback=download_progress_callback,
                            )
                            download_progress_callback(100)

                        if should_download:
                            self._job._download_timelapse_thumbnail(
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
            self._job._close_remote_media_sources(sources)

        end_time = datetime.now()

        self._job.prune_timelapse_files()

        LOGGER.debug(
            f"Done downloading timelapse from remote media. Elapsed time = {(end_time - start_time).seconds}s"
        )
