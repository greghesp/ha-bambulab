"""Downloading, caching and pruning of the printer's files.

PrintJob owns the printer-facing state (the task it reports, its download percentage, the
path of the latest timelapse). This class holds the media logic around it: matching the
active print against the local cache and the printer's files by name, filling the cache
from the printer in reverse time order when it is idle, within its limits. PrintJob keeps
its public surface by delegating to ModelCache.

PrintJob's state is reached through the _job accessors below; the logic itself does not
touch PrintJob attributes directly.

The PrintJob is never stored on the cache: a stored back-reference closes a cycle in the
object graph (client -> device -> print_job -> model_cache -> print_job), which serializing
walks cannot unwind. It is reached through the client instead, which holds the device that
owns the print job. Any _client references get skipped during the serialization.
"""

from __future__ import annotations

import html
import os
import re
import shutil
import threading
import time
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree
from zipfile import ZipFile
from zlib import crc32

from .const import LOGGER, Features
from .media_sources import (
    Ftps990MediaSource,
    ProgressCallback,
    RemoteMediaError,
    RemoteMediaFile,
    RemoteMediaSource,
    Tcp6000MediaSource,
    canonical_storage,
    ordered_unique,
    sort_newest_first,
    storage_cache_segment,
)
from .model_cache_file import (
    MODEL_CACHE_SIDECARS,
    CachedModelFile,
    CachedTimelapseFile,
)
from .streaming_zip import StreamingZipReader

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


def _model_title(path: Path) -> str:
    """Read only the header of the project sidecar already in the cache."""
    with path.with_suffix(".3dmodel.model").open("rb") as model:
        header = model.read(65536)
    for _, element in ElementTree.iterparse(BytesIO(header)):
        if (
            element.tag.rsplit("}", 1)[-1] == "metadata"
            and element.get("name") == "Title"
        ):
            return (element.text or "").strip()
    return ""


def _slice_plates(data: bytes) -> dict[str, ElementTree.Element]:
    """A thumbnail or a guessed plate 1 is never a plate inventory."""
    plates = {}
    for plate in ElementTree.fromstring(data).findall("plate"):
        indexes = plate.findall("metadata[@key='index']")
        if len(indexes) != 1:
            return {}
        index = indexes[0].get("value", "")
        if not re.fullmatch("[1-9][0-9]*", index) or index in plates:
            return {}
        plates[index] = plate
    return plates


def _plate_usage(plate: ElementTree.Element) -> tuple | None:
    """Compare only the selected slice. Physical tray assignment belongs to MQTT."""
    try:
        weight = plate.find("metadata[@key='weight']")
        if weight is None:
            return None
        return float(weight.get("value")), sorted(
            (
                f.get("id"),
                float(f.get("used_g")),
                float(f.get("used_m")),
                f.get("type", ""),
                f.get("color", ""),
                f.get("tray_info_idx", ""),
            )
            for f in plate.findall("filament")
        )
    except TypeError, ValueError:
        return None


def _plate_program(path: Path, plate: str, archive_entry: dict) -> str | None:
    """Use the stored checksum shared by both caches, or ZIP data for older 3MFs."""
    checksum = path.with_suffix(f".plate.{plate}.gcode.md5")
    try:
        with checksum.open("rb") as f:
            value = f.read(65)
        if len(value) <= 64 and re.fullmatch(b"[0-9a-fA-F]{32}", value.strip()):
            return value.strip().lower().decode("ascii")
    except OSError:
        pass
    if archive_entry.get("size") and "crc32" in archive_entry:
        return f"zip:{archive_entry['crc32']}:{archive_entry['size']}"
    return None


class ModelCache:
    """Downloads and caches the printer's files: models, metadata and timelapses.

    This class is the mechanism, not the policy: everything that talks to the printer
    over FTPS or port 6000 to fill the caches lives here, and it manages what the
    caches hold. When to fetch, and what to fetch next, is PrintJob's call: the cache
    only ever holds the single media download in flight, and hands control back to
    PrintJob.model_refresh_completed or PrintJob.timelapse_refresh_completed when it
    ends.
    """

    # Minimum time between remote model download progress updates.
    MODEL_DOWNLOAD_PROGRESS_INTERVAL = 10.0

    # Files kept in the local print history and timelapse caches. A sidecar shares its
    # primary file's base name and is removed along with it.
    PRINT_CACHE_EXTENSIONS = [".3mf"]
    # {name}.manifest records the printer's size, name and path of the 3mf, and
    # which sidecars a full asset extraction wrote for it, with the version of
    # that extraction scheme. The SUB_FILE pass writes it for a 3mf whose metadata
    # sidecars landed while the 3mf is still off the printer, so the cache's size
    # accounting counts the 3mf before it lands. It is the only extra file of an
    # entry: deleting an entry leaves its manifest carrying the placeholder state
    # instead, and that manifest alone - no 3mf, no other sidecars - stands in
    # for the entry: the refresh passes don't re-download what the printer still
    # holds, and the print history lists the entry from the record. A missing
    # manifest or a mismatched version means the full extraction runs again.
    # The manifest's content, fields and states are CachedModelFile's own;
    # the cache never reads or writes them directly.
    TIMELAPSE_CACHE_EXTENSIONS = [".mp4", ".avi", ".mov"]

    # The sidecar templates whose archive entries the SUB_FILE pass can pull
    # straight out of a 3mf on a TCP6000 printer, as a sidecar name template and
    # the printer path pattern to request with. The plate-independent targets -
    # {name}.png, the cover, which the extraction copies from plate 1's entry, and
    # {name}.manifest - are not requested: SUB_FILE has no entry for them.
    PRINT_CACHE_METADATA_SIDECARS = [
        ("{name}.plate.{plates}.png", "Metadata/plate_{plates}.png"),
        ("{name}.plate.{plates}.json", "Metadata/plate_{plates}.json"),
        ("{name}.pick.{plates}.png", "Metadata/pick_{plates}.png"),
        ("{name}.plate.{plates}.gcode.md5", "Metadata/plate_{plates}.gcode.md5"),
        ("{name}.project_settings.config", "Metadata/project_settings.config"),
        ("{name}.slice_info.config", "Metadata/slice_info.config"),
        ("{name}.3dmodel.model", "3D/3dmodel.model"),
    ]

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
        # The client, not the print job: PrintJob holds this cache, so storing the job
        # here would close a cycle in the object graph the diagnostics serialization
        # walks. The client is pruned from that walk by name, and the job is reached
        # back through it. The constructor argument is only the job's own reference to
        # this cache; the printer is already reachable from it.
        self._client = print_job._client
        # Only one media download - model or timelapse - runs at a time. The slot is
        # this attribute; what is fetched next is PrintJob's decision, made in its
        # model_refresh_completed and timelapse_refresh_completed when the download in
        # flight ends.
        self._ftpThread: threading.Thread | None = None
        # Local path of the most recently downloaded timelapse video, if any.
        self.last_timelapse_path: str | None = None
        # Set post-download from the listings the pass just made: whether another
        # file that would meet the cache policies is still out there. PrintJob uses
        # these to decide what to fetch next; they are only ever refreshed by a
        # completed download, never stale-queried. The timelapse flag starts True:
        # no timelapse listing has been made yet, so there is nothing to say the
        # cache doesn't want one - the first pass's listing settles it either way.
        self._model_refresh_needed = True
        self._timelapse_refresh_needed = True
        # The print cache's entries: one CachedModelFile per entry on disk,
        # populated from the manifest files on first use and kept up to date
        # from then on - reconciled against the printer's listing on each
        # refresh pass - so no pass rebuilds it from scratch. The attribute
        # is always addressable; the backing list is None until the first
        # use populates it, and a cache whose directory did not exist yet
        # stays unpopulated so a later look finds its files.
        self._title_generation = 0
        self._title_listing: tuple[dict, list[RemoteMediaFile]] | None = None
        self._model_entries_lazy: list[CachedModelFile] | None = None
        self._timelapse_entries_lazy: list[CachedTimelapseFile] | None = None

    @property
    def _model_entries(self) -> list[CachedModelFile]:
        """The maintained entry list, populated on first use from the
        manifest files on disk."""
        # getattr: instances built without __init__ - test doubles and
        # restored pickles - hold no backing list yet.
        lazy = getattr(self, "_model_entries_lazy", None)
        cache_dir = self._print_cache_dir()
        if lazy is None and cache_dir.is_dir():
            lazy = CachedModelFile.list_from_directory(
                cache_dir, tuple(self.PRINT_CACHE_EXTENSIONS)
            )
            self._model_entries_lazy = lazy
            return lazy
        return lazy or []

    @_model_entries.setter
    def _model_entries(self, entries: list[CachedModelFile]) -> None:
        self._model_entries_lazy = entries

    @property
    def _timelapse_entries(self) -> list[CachedTimelapseFile]:
        """Persisted timelapse entries, populated once from disk."""
        lazy = getattr(self, "_timelapse_entries_lazy", None)
        cache_dir = Path(self._client.cache_path) / "timelapse"
        if lazy is None and cache_dir.is_dir():
            lazy = CachedTimelapseFile.list_from_directory(cache_dir)
            self._timelapse_entries_lazy = lazy
        return lazy or []

    @_timelapse_entries.setter
    def _timelapse_entries(self, entries: list[CachedTimelapseFile]) -> None:
        self._timelapse_entries_lazy = entries

    def _timelapse_entries_newest_first(self) -> list[CachedTimelapseFile]:
        if not any(
            entry.printer_modified or entry.recorded.get("effective_time")
            for entry in self._timelapse_entries
        ):
            return list(self._timelapse_entries)
        return sorted(
            self._timelapse_entries,
            key=lambda entry: entry.effective_time,
            reverse=True,
        )

    def _refresh_timelapse_entries_from_printer(
        self, remote_files: list[RemoteMediaFile]
    ) -> None:
        entries = self._timelapse_entries
        by_path = {entry.model_path: entry for entry in entries}
        kept = []
        listed = set()
        for remote_file in remote_files:
            model_path = self._timelapse_cache_path(remote_file)
            entry = by_path.get(model_path)
            if entry is None:
                entry = CachedTimelapseFile(model_path, remote_file)
            else:
                entry.record_remote(remote_file)
            kept.append(entry)
            listed.add(model_path)
        for entry in entries:
            if entry.model_path not in listed:
                entry.remove()
        self._timelapse_entries = kept

    def _print_cache_dir(self) -> Path:
        """The directory the print cache's entries live in."""
        return Path(self._client.cache_path) / "prints"

    def _model_entry_sort_key(self, entry: CachedModelFile) -> float:
        """Order entries by effective cache time."""
        return entry.effective_time

    def _refresh_model_entries_from_printer(
        self, remote_files: list[RemoteMediaFile]
    ) -> None:
        """Reconcile the maintained entry list against the printer's listing.

        A printer file the cache holds no entry for - one the passes reserved
        or a download landed since the last pass - gets its starting entry,
        from the manifest the entry is written under, or the 3mf's own name
        when nothing is written yet. A printer file no longer listed has the
        rest of the cache's copy deleted completely and its entry dropped -
        the manifest removed with it, no deleted stand-in left behind. The
        result is kept for the next call, never rebuilt from scratch."""
        entries = self._model_entries
        by_model: dict[Path, CachedModelFile] = {}
        for entry in entries:
            by_model[entry.model_path] = entry
        kept: list[CachedModelFile] = []
        listed: set[Path] = set()
        for remote_file in remote_files:
            model_path, legacy_path = CachedModelFile.model_paths_from_remote(
                self._print_cache_dir(), remote_file
            )
            entry = by_model.get(model_path)
            if entry is None:
                entry = CachedModelFile(model_path, legacy_path, remote_file)
            else:
                entry.record_remote(remote_file)
            listed.add(entry.model_path)
            if entry.model_path not in {candidate.model_path for candidate in kept}:
                kept.append(entry)
        for entry in entries:
            if entry.model_path in listed:
                continue
            # No longer on the printer: the rest of the cache's copy goes
            # too, manifest included - no stand-in is left behind.
            entry.remove()
        self._model_entries = kept

    def _model_entries_newest_first(self) -> list[CachedModelFile]:
        """The maintained entry list, newest first."""
        return sorted(self._model_entries, key=self._model_entry_sort_key, reverse=True)

    def reset_model_refresh_needed(self) -> None:
        """Re-arm the model refresh flag at print start.

        The last print's verdict is stale: a timelapse download still in flight at
        print start reports back through timelapse_refresh_completed, which chains
        to the model pass whenever the flag is True. Setting it True makes that
        callback start a fresh model pass for the new print - one listing that
        settles whether more are actually out there."""
        self._model_refresh_needed = True

    @property
    def _job(self) -> PrintJob:
        """The print job this cache serves, reached through the client the device owns.

        Not stored: PrintJob holds this cache, so keeping the job here would close a
        cycle in the object graph the diagnostics serialization walks."""
        return self._client._device.print_job

    def _remote_media_source(self) -> RemoteMediaSource | None:
        """The printer's media source: one source per printer, TCP6000 or FTPS,
        chosen by what the printer says it supports."""
        if not self._client.ftp_enabled:
            return None

        if self._client._device.supports_feature(Features.USE_TCP6000):
            return Tcp6000MediaSource(self._client)
        return Ftps990MediaSource(self._client)

    def _close_remote_media_source(self, source: RemoteMediaSource | None) -> None:
        if source is None:
            return
        try:
            source.close()
        except Exception:
            pass

    def _collect_remote_files(
        self,
        source: RemoteMediaSource,
        media_type: str,
        extensions: list[str],
        ftps_search_paths: list[str] | None = None,
    ) -> list[RemoteMediaFile] | None:
        files: list[RemoteMediaFile] = []
        errors: list[str] = []
        try:
            source_files = source.list_files(
                media_type=media_type,
                extensions=extensions,
                search_paths=ftps_search_paths
                if source.name == Ftps990MediaSource.name
                else None,
            )
            LOGGER.debug(
                f"{source.name} listed {len(source_files)} {media_type} candidate(s)"
            )
            files.extend(source_files)
        except Exception as e:
            LOGGER.debug(
                f"{source.name} failed listing {media_type}: {type(e)} Args: {e}"
            )
            errors.append(f"{source.name}: {type(e).__name__}: {e}")

        self._report_media_reachability(media_type, source, errors)
        if errors:
            return None
        return sort_newest_first(files)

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

    def _report_media_reachability(
        self, media_type: str, source: RemoteMediaSource, errors: list[str]
    ) -> None:
        """Warn once when the media source could not be read, and say when it works again."""
        if errors:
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

    def _record_landed_model_path(
        self, entry: CachedModelFile, remote_file: RemoteMediaFile
    ) -> None:
        """Record the printer's full path of a 3mf the download just landed, in its
        {name}.manifest's remote_path field.

        The download pass serves every source, ftps990 included, so the reservation
        a SUB_FILE pass writes on a TCP6000 printer is not the only way a manifest
        learns the path: an ftps990 file's extraction has no remote_file to carry
        over from, and without this its manifest would record an empty path. An
        existing manifest is otherwise left as it is - the extraction already
        carried its recorded size and path forward - and one that cannot be read
        is written fresh, since the path just proven beats no record at all."""
        entry.record_landed(remote_file)

    def _download_model_file_from_remote(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        index: int,
        total: int,
        progress_callback=None,
        entry: CachedModelFile | None = None,
    ) -> str | None:
        entry = entry or CachedModelFile.from_remote(
            self._print_cache_dir(), remote_file
        )
        cache_file_path = entry.model_path
        cache_file_path_legacy = entry.legacy_model_path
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

            if percentage > 5 and percentage < 100:
                LOGGER.debug(f"Remote model download progress: {percentage:.0f}%")
            last_percentage = percentage
            last_progress_time = current_time

        try:
            LOGGER.debug(
                f"Downloading {index}/{total}: '{remote_file.path}' "
                f"({remote_file.size} bytes) from {remote_file.source}/"
            )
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
                f"Successfully downloaded. Time: {download_time:.0f}s, "
                f"Speed: {download_speed / 1024:.0f} KB/s"
            )
            self._record_landed_model_path(entry, remote_file)
            return str(cache_file_path)
        except Exception as e:
            LOGGER.debug(
                f"Failed downloading model {remote_file.path} from {remote_file.source}/"
                f"{remote_file.storage}: {type(e)} Args: {e}"
            )
            self._end_failed_model_download()
            return None

    # ------------------------------------------------------------------
    # The SUB_FILE metadata pass
    #
    # On a printer that supports TCP6000, the metadata sidecars of a 3mf the cache
    # doesn't hold can be pulled straight out of the archive by SUB_FILE. The
    # sidecars land in the cache under the
    # 3mf's own {size}- prefixed name, and the 3mf's {name}.manifest records the
    # printer's size and path. The 3mf itself is never downloaded by this pass.
    # ------------------------------------------------------------------

    def _metadata_entry_targets(
        self,
        model_path: Path,
        plates: list[str],
        *,
        include_slice_info: bool = True,
        include_gcode: bool = False,
    ) -> dict[str, Path]:
        """The sidecar files one model's SUB_FILE metadata pass would write, keyed
        by lower-cased printer path pattern. The plate-independent cover is not
        among them: it is copied from plate 1's entry by the extraction."""
        targets: dict[str, Path] = {}
        base = model_path.name[: -len(".3mf")]
        for template, entry_pattern in self.PRINT_CACHE_METADATA_SIDECARS:
            if not include_slice_info and entry_pattern == "Metadata/slice_info.config":
                continue
            for plate in plates:
                sidecar_name = template.format(name=base, plates=plate)
                entry_path = entry_pattern.format(plates=plate)
                targets[entry_path.lower()] = model_path.parent / sidecar_name
        if include_gcode:
            for plate in plates:
                sidecar_name = (
                    f"{base}.gcode" if plate == "1" else f"{base}.plate.{plate}.gcode"
                )
                targets[f"metadata/plate_{plate}.gcode"] = (
                    model_path.parent / sidecar_name
                )
        return targets

    def _metadata_entry_patterns(
        self,
        plates: list[str],
        *,
        include_slice_info: bool = True,
        include_gcode: bool = False,
    ) -> list[str]:
        """The printer paths SUB_FILE should be asked for, for one model's plates."""
        patterns: list[str] = []
        for _template, entry_pattern in self.PRINT_CACHE_METADATA_SIDECARS:
            if not include_slice_info and entry_pattern == "Metadata/slice_info.config":
                continue
            patterns.extend(entry_pattern.format(plates=plate) for plate in plates)
        if include_gcode:
            patterns.extend(f"Metadata/plate_{plate}.gcode" for plate in plates)
        return ordered_unique(patterns)

    def _metadata_entry_keep_pattern(
        self, *, include_slice_info: bool, include_gcode: bool
    ) -> str:
        """Regex for archive members the FTPS metadata pass may keep."""
        entry_patterns = [
            entry_pattern
            for _template, entry_pattern in self.PRINT_CACHE_METADATA_SIDECARS
            if include_slice_info or entry_pattern != "Metadata/slice_info.config"
        ]
        if include_gcode:
            entry_patterns.append("Metadata/plate_{plates}.gcode")
        alternatives = []
        for entry_pattern in entry_patterns:
            alternatives.append(re.escape(entry_pattern).replace(r"\{plates\}", r"\d+"))
        return rf"(?i)^(?:{'|'.join(alternatives)})$"

    def _metadata_sidecar_target(
        self,
        model_path: Path,
        entry_name: str,
    ) -> Path | None:
        """Map a streamed archive member to its cache sidecar name."""
        normalized = entry_name.replace("\\", "/")
        lowered = normalized.lower()
        base = model_path.name[: -len(".3mf")]
        for template, entry_pattern in self.PRINT_CACHE_METADATA_SIDECARS:
            if "{plates}" not in entry_pattern:
                if lowered == entry_pattern.lower():
                    return model_path.with_name(template.format(name=base))
                continue
            prefix, suffix = entry_pattern.lower().split("{plates}")
            if not (lowered.startswith(prefix) and lowered.endswith(suffix)):
                continue
            plate = normalized[len(prefix) : len(normalized) - len(suffix)]
            if plate.isdigit():
                return model_path.with_name(template.format(name=base, plates=plate))
        gcode_match = re.fullmatch(
            r"metadata/plate_(\d+)\.gcode", normalized, re.IGNORECASE
        )
        if gcode_match:
            plate = gcode_match.group(1)
            name = f"{base}.gcode" if plate == "1" else f"{base}.plate.{plate}.gcode"
            return model_path.with_name(name)
        return None

    def _tcp6000_metadata_pass(
        self,
        remote_file: RemoteMediaFile,
        source: RemoteMediaSource,
        entry: CachedModelFile | None = None,
        *,
        include_slice_info: bool = True,
        include_gcode: bool = False,
    ) -> tuple[bool, int]:
        """Pull a 3mf's metadata sidecars off the printer with SUB_FILE, without
        downloading the 3mf.

        The first request asks for the archive's relationship file and the slice
        info as one batch: the relationship file names the thumbnail the printer
        itself considers the model's cover - not necessarily plate 1's image,
        and the slice info says which plates the archive sliced. Both are
        members every sliced 3mf carries, so they go as one known batch; an
        archive that somehow lacks one is refused as a whole and re-probed one
        at a time, so the other still lands. The sidecar members are then
        requested as one batch of the ones proven to be in the archive - the
        X1C refuses a whole batch over a single absent member, so anything not
        proven is probed one at a time and a missing member is skipped. The
        sidecars land under the 3mf's own name, and the {name}.manifest
        recording the printer's size and path of the 3mf is written next to
        them. Returns whether anything landed and how many SUB_FILE requests
        the pass made."""
        if not isinstance(source, Tcp6000MediaSource):
            return False, 0
        entry = entry or CachedModelFile.from_remote(
            self._print_cache_dir(), remote_file
        )
        model_path = entry.model_path
        # Discover what the archive holds: the relationship file names the cover
        # image, the slice info names the plates, and the model file itself holds
        # the Title the print reports its task under. One batch, since all are
        # members every sliced 3mf carries.
        entries, requests = source.fetch_metadata_entries(
            remote_file,
            ["_rels/.rels", "Metadata/slice_info.config", "3D/3dmodel.model"],
            frozenset(
                {"_rels/.rels", "metadata/slice_info.config", "3d/3dmodel.model"}
            ),
        )
        cover = self._rels_thumbnail_target(entries.get("_rels/.rels"))
        slice_info = entries.get("metadata/slice_info.config")
        plates = (
            self._slice_info_bytes_plate_indexes(slice_info) if slice_info else []
        ) or ["1"]
        patterns = self._metadata_entry_patterns(
            plates,
            include_slice_info=include_slice_info,
            include_gcode=include_gcode,
        )
        if cover and cover.lower() not in {p.lower() for p in patterns}:
            # The printer's own cover: request it under the plate-independent
            # target the extraction writes ({name}.png), like the archive copy.
            patterns.append(cover)
        # Everything the slice info and the relationship file prove is in the
        # archive - each plate's image, its pick image, the cover - plus the
        # sidecars sliced archives always carry (the small/no-light/top images,
        # the plate json and md5, the two settings configs), go as one batch:
        # members that all exist cost one request instead of many. If the batch
        # is refused whole, its members are re-probed one at a time, so one
        # absence costs requests, not the batch.
        known = set()
        for plate in plates:
            known.update(
                pattern.lower()
                for pattern in (
                    f"Metadata/plate_{plate}.png",
                    f"Metadata/pick_{plate}.png",
                    f"Metadata/plate_{plate}_small.png",
                    f"Metadata/plate_no_light_{plate}.png",
                    f"Metadata/top_{plate}.png",
                    f"Metadata/plate_{plate}.json",
                    f"Metadata/plate_{plate}.gcode.md5",
                )
            )
        known.update(
            pattern.lower()
            for pattern in (
                "Metadata/project_settings.config",
                "Metadata/model_settings.config",
            )
        )
        if cover:
            known.add(cover.lower())
        if include_gcode:
            known.update(f"metadata/plate_{plate}.gcode" for plate in plates)
        sidecar_entries, sidecar_requests = source.fetch_metadata_entries(
            remote_file,
            [p for p in patterns if p.lower() not in entries],
            frozenset(known),
        )
        entries.update(sidecar_entries)
        request_count = requests + sidecar_requests
        targets = self._metadata_entry_targets(
            model_path,
            plates,
            include_slice_info=include_slice_info,
            include_gcode=include_gcode,
        )
        landed = False
        for entry_pattern in patterns:
            content = entries.get(entry_pattern.lower())
            target = targets.get(entry_pattern.lower())
            if target is None and entry_pattern.lower() == cover.lower():
                # The cover has no plate-indexed template of its own: it takes
                # the plate-independent name.
                target = model_path.parent / f"{model_path.name[: -len('.3mf')]}.png"
            if content is None or target is None:
                continue
            if target.exists():
                # A sidecar already on disk is left alone, like the extraction.
                landed = True
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            except OSError as err:
                LOGGER.debug(
                    f"Could not write the SUB_FILE metadata sidecar {target.name}: {err}"
                )
                continue
            landed = True
        if landed:
            # Like the FTPS pass, the archive's relationship file is the cover
            # when it names one; otherwise the first plate image is copied over
            # as the print history's thumbnail, so the entry always has one.
            self._write_default_cover(model_path)
        # A successful pass may legitimately find no sidecars. Still record it
        # as complete so one sparse archive is not re-fetched on every refresh.
        # This also stamps every file that did land.
        entry.record_metadata_complete(
            crc32(slice_info) if include_slice_info and slice_info else None
        )
        return landed, request_count

    def _ftps_metadata_pass(
        self,
        remote_file: RemoteMediaFile,
        source: RemoteMediaSource,
        entry: CachedModelFile,
        *,
        include_slice_info: bool = True,
        include_gcode: bool = False,
    ) -> bool:
        """Pull the metadata entries of a 3mf off an ftps990 printer without
        downloading the 3mf.

        The archive's metadata entries come first and its sliced gcode last, so
        the transfer is stopped at the first gcode header and only the plate
        files and the project settings config are kept. They land next to the
        entry's manifest, under the 3mf's own name, and the manifest records
        the printer's size, path and time of the 3mf while it is still off the
        printer, so the cache's size accounting counts it before it lands.
        Returns whether anything landed."""
        if not isinstance(source, Ftps990MediaSource):
            return False
        model_path = entry.model_path
        if model_path.is_file():
            # Already cached; nothing to fetch.
            return True
        model_path.parent.mkdir(parents=True, exist_ok=True)
        target_dir = model_path.parent
        reader = StreamingZipReader(
            target_dir,
            keep=self._metadata_entry_keep_pattern(
                include_slice_info=include_slice_info,
                include_gcode=include_gcode,
            ),
            # The slice info comes after the gcode, so wanting it means reading on.
            stop_at_gcode=not (include_gcode or include_slice_info),
        )
        try:
            source.download_file(
                remote_file,
                target_dir,
                streaming_reader=reader,
            )
        except Exception as err:
            LOGGER.debug(
                f"ftps990 metadata pass for {remote_file.path} failed: "
                f"{type(err).__name__}: {err}"
            )
            return False

        slice_crc = None
        for name in reader.extracted:
            if name.lower() == "metadata/slice_info.config":
                try:
                    slice_crc = crc32((target_dir / name).read_bytes())
                except OSError:
                    pass
        landed = self._ftps_stage_metadata(reader, target_dir, model_path)
        # The raw archive layout is not part of the cache: remove it.
        self._ftps_remove_staging(target_dir, remote_file)
        if landed:
            entry.record_remote(remote_file)
            self._write_default_cover(model_path)
        # Mark a successful, possibly sparse, pass complete. This stamps any
        # sidecars and the cover that landed to the printer's time.
        # A transfer that was cut off or unreadable is tried again next refresh.
        if reader.stop_reason in ("reached gcode header", "central directory reached"):
            entry.record_metadata_complete(slice_crc)
        return landed

    def _ftps_stage_metadata(
        self, reader: StreamingZipReader, target_dir: Path, model_path: Path
    ) -> bool:
        """Move the metadata entries the streaming pass staged under the 3mf's
        name, next to its manifest. The manifest is written before any file is
        moved, so a crash mid-pass cannot orphan staged files."""
        model_base = model_path.name[: -len(".3mf")]
        landed = False
        staged = []
        for entry_name in reader.extracted:
            source_path = target_dir.joinpath(
                *PurePosixPath(entry_name.replace("\\", "/")).parts
            )
            if source_path.is_file():
                staged.append((source_path, entry_name))
        if not staged:
            return False
        # Write the manifest first: entry_paths globs {base}.* siblings, so a
        # staged file moved before the manifest exists would be missed.
        if not model_path.with_name(f"{model_base}.manifest").is_file():
            model_path.with_name(f"{model_base}.manifest").write_text("{}")
        for source_path, entry_name in staged:
            target = self._metadata_sidecar_target(model_path, entry_name)
            if target is None:
                continue
            if target.exists():
                continue
            try:
                os.replace(source_path, target)
                landed = True
            except OSError as err:
                LOGGER.debug(f"Could not move metadata entry {entry_name}: {err}")
        return landed

    @staticmethod
    def _write_default_cover(model_path: Path) -> None:
        """Copy one plate image of a metadata pass to the entry's
        plate-independent cover, {name}.png, the print history's thumbnail.

        The plate images carry the archive's own plate_{N} name under either
        sidecar naming - the FTPS pass's plate_{N} and the SUB_FILE pass's
        plate.{N} - so both are enumerated and the first is copied over;
        never an existing cover, which stays. The copy is stamped to the
        printer's time of the 3mf by the manifest record that follows it in
        the pass."""
        base = model_path.name[: -len(".3mf")]
        target = model_path.with_name(f"{base}.png")
        if target.exists():
            return
        plate = re.compile(
            rf"{re.escape(base)}\.(?:plate_\d+|plate\.\d+)\.png$",
            re.IGNORECASE,
        )
        try:
            source = next(
                path
                for path in sorted(model_path.parent.iterdir())
                if plate.search(path.name)
            )
            shutil.copyfile(source, target)
        except StopIteration:
            return
        except OSError as err:
            LOGGER.debug(f"Could not write the cover image of {model_path.name}: {err}")

    @staticmethod
    def _ftps_remove_staging(target_dir: Path, remote_file: RemoteMediaFile) -> None:
        """Remove the staging directories the streaming pass may have created
        under the entry's directory."""
        for name in ("Metadata", "_rels"):
            directory = target_dir / name
            try:
                if directory.is_dir():
                    shutil.rmtree(directory, ignore_errors=True)
            except OSError:
                pass

    @staticmethod
    def _rels_thumbnail_target(rels: bytes | None) -> str | None:
        """The thumbnail path a 3mf's _rels/.rels names, the way the standalone
        script reads it: the relationship of type .../metadata/thumbnail. Returns
        None when the file is missing or names no thumbnail."""
        if not rels:
            return None
        try:
            root = ElementTree.fromstring(rels)
        except ElementTree.ParseError:
            return None
        for rel in root:
            if rel.get("Type", "").endswith("/metadata/thumbnail"):
                return rel.get("Target", "").lstrip("/")
        return None

    @staticmethod
    def _manifest_model_size(entry: CachedModelFile) -> int:
        """The manifest's recorded printer size of a 3mf, or 0 if no manifest
        records one. The 3mf's own presence doesn't matter: the manifest records
        the printer's size of it whether or not it has landed."""
        return entry.model_size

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
        touched = False
        extracted = 0
        extracted_for = 0
        for entry in self._model_entries:
            if not entry.model_path.is_file():
                continue
            if not entry.sidecars_up_to_date():
                count = self._extract_model_sidecars(entry)
                if count:
                    extracted += count
                    extracted_for += 1
                    touched = True
            # The time check runs on every cached 3mf, not only on a refreshed one:
            # sidecars written by an older version of the integration never went
            # through the sync, and their times must be fixed up too.
            if entry.sync_sidecar_times():
                touched = True
        return touched

    @classmethod
    def _extract_model_sidecars(cls, entry: CachedModelFile) -> int:
        """Run the full asset extraction for one cached 3mf, writing every sidecar it
        can find, and record what it wrote in the {name}.manifest.

        Called when the manifest is missing or from another version: every
        sidecar already on disk is left alone, so only the missing ones are
        written. The plate-keyed sidecars - the image family, the plate
        metadata and the sliced gcode - are written for every plate the archive
        sliced, so the model match can read a plate's data without opening the
        3mf. Returns how many sidecars were written: zero means nothing landed,
        so the manifest was never written and the 3mf is retried on later
        refreshes."""
        # Every sidecar has a name in MODEL_CACHE_SIDECARS, so nothing is
        # matched by extension: each entry with an archive pattern is extracted
        # from exactly the entry its pattern names, and the entry without one -
        # the manifest - is written after the loop below. A file the archive
        # holds under no pattern is left alone rather than guessed into a
        # sidecar by suffix.
        model_path = entry.model_path
        written = 0

        def write(entry_name: str, target: Path) -> None:
            nonlocal written
            with (
                archive.open(entry_name) as entry,
                open(target, "wb") as out,
            ):
                shutil.copyfileobj(entry, out)
            written += 1

        def write_default_cover() -> None:
            # The print history's thumbnail is {name}.png, next to no plate
            # index: a copy of the archive's plate_1.png, written once the
            # plate-keyed sidecars are in. An archive that sliced no plate 1 is
            # left without a thumbnail rather than guessed at.
            target = model_path.with_name(f"{model_base}.png")
            if target.exists():
                return
            # As a default, find the first plate image and write that as the cover image
            # so we always have something to show in the print history even if we never
            # observed the print to know which was actually the active plate.
            for plate in plates:
                entry_name = by_lower.get(f"metadata/plate_{plate}.png")
                if entry_name is not None:
                    write(entry_name, target)
                    return

        def write_plate(template: str, entry_pattern: str, plates: list[str]) -> None:
            # A plate-keyed target is never rewritten: no wrong file is known to
            # sit there, so a sidecar already on disk stays.
            for plate in plates:
                target = model_path.with_name(
                    template.format(name=model_base, plates=plate)
                )
                if target.exists():
                    continue
                entry_name = by_lower.get(entry_pattern.format(plates=plate).lower())
                if entry_name is not None:
                    write(entry_name, target)

        try:
            with ZipFile(model_path) as archive:
                by_lower = {name.lower(): name for name in archive.namelist()}
                programs = {}
                for member in archive.infolist():
                    match = re.fullmatch(
                        r"metadata/plate_([0-9]+)\.gcode",
                        member.filename,
                        re.IGNORECASE,
                    )
                    if match:
                        programs[match[1]] = {
                            "size": member.file_size,
                            "crc32": member.CRC,
                        }
                slice_name = by_lower.get("metadata/slice_info.config")
                slice_crc = archive.getinfo(slice_name).CRC if slice_name else None
                plate_indexes = cls._slice_info_plate_indexes(archive)
                # Every plate the archive sliced, falling back to plate 1: the
                # sidecars are needed for any plate MQTT can say is printing.
                plates = plate_indexes or ["1"]
                model_base = model_path.name[: -len(".3mf")]
                for template, entry_pattern in MODEL_CACHE_SIDECARS:
                    if not entry_pattern:
                        # The manifest is handled after this loop.
                        continue
                    if "{plates}" in template:
                        write_plate(template, entry_pattern, plates)
                        continue
                    # A plate-independent entry extracts the same way whichever
                    # plate it would name.
                    target = model_path.with_name(template.format(name=model_base))
                    if target.exists():
                        continue
                    entry_name = by_lower.get(
                        entry_pattern.format(plates=plates[0]).lower()
                    )
                    if entry_name is not None:
                        write(entry_name, target)
                write_default_cover()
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
        # some, and a later refresh is judged up-to-date off this list. The
        # printer's size and path the SUB_FILE pass recorded are carried over:
        # they describe the 3mf this extraction ran on.
        try:
            entry.record_extraction(entry.sidecar_paths, slice_crc, programs)
            entry.sync_sidecar_times([entry.manifest_path])
        except OSError as err:
            LOGGER.debug(
                f"Could not write the assets manifest of {model_path.name}: {err}"
            )
        return written

    @staticmethod
    def _slice_info_plate_indexes(archive: ZipFile) -> list[str]:
        """Every plate index the slice info names, in document order.

        "Export all sliced file" writes one <plate> per sliced plate; the order
        the archive lists them in is the order the extraction writes them."""
        try:
            return ModelCache._slice_info_bytes_plate_indexes(
                archive.read("Metadata/slice_info.config")
            )
        except Exception:
            return []

    @staticmethod
    def _slice_info_bytes_plate_indexes(slice_info: bytes) -> list[str]:
        """The plate indexes a slice_info.config document names, in order."""
        try:
            root = ElementTree.fromstring(slice_info)
        except ElementTree.ParseError:
            return []
        indexes = []
        for plate in root.findall("plate"):
            for meta in plate:
                if meta.get("key") == "index":
                    index = meta.get("value")
                    if index and index not in indexes:
                        indexes.append(index)
                    break
        return indexes

    def _sync_active_cover_image(self, model_path: Path, plate: str) -> None:
        """Make {name}.png, the print history's thumbnail, show the matched print's plate.

        The thumbnail is served with no plate index, so the match copies the
        print's own {name}.plate.{plates}.png over it, stamped to the 3mf's time.
        """
        base = model_path.name[: -len(".3mf")]
        cover = model_path.with_name(f"{base}.png")
        plate_cover = model_path.with_name(f"{base}.plate.{plate}.png")
        try:
            if not plate_cover.is_file():
                return
            shutil.copyfile(plate_cover, cover)
            entry = self._model_entry_for_path(model_path)
            if entry is not None:
                entry.sync_sidecar_times([cover])
        except OSError as e:
            LOGGER.debug(f"Could not sync the cover image of {model_path.name}: {e}")

    def _extract_active_gcode(self, model_path: Path, plate: str) -> str | None:
        """Extract the plate's sliced gcode next to the cached 3mf, if that plate
        was sliced and the gcode download is enabled.

        Called for the plate the active print is on, which the cache sidecar
        extraction never writes for every plate. Returns the extracted gcode's
        file name - {name}.gcode, the one the pruning keeps for the active print -
        "ERROR" when the extraction failed, or None when there is nothing to
        extract."""
        if not self._client.settings.get("download_gcode"):
            return None
        try:
            with ZipFile(model_path) as archive:
                by_lower = {name.lower(): name for name in archive.namelist()}
                entry_name = by_lower.get(f"metadata/plate_{plate}.gcode".lower())
                if entry_name is None:
                    return None
                target = model_path.parent / f"{model_path.name[: -len('.3mf')]}.gcode"
                with (
                    archive.open(entry_name) as entry,
                    open(target, "wb") as out,
                ):
                    shutil.copyfileobj(entry, out)
            entry = self._model_entry_for_path(model_path)
            if entry is not None:
                entry.sync_sidecar_times([target])
            return target.name
        except Exception as e:
            LOGGER.error(f"Error while extracting gcode from {model_path.name}: {e}")
            return "ERROR"

    def _model_entry_for_path(self, model_path: Path) -> CachedModelFile | None:
        """The persisted cache entry that owns model_path."""
        model_path = Path(model_path)
        return next(
            (entry for entry in self._model_entries if entry.model_path == model_path),
            None,
        )

    def clear_title_listing(self) -> None:
        self._title_generation += 1
        self._title_listing = None

    def match_stored_title(self) -> tuple[str, str] | None:
        """After a local filename miss, require evidence for the entire listing."""
        listing = self._title_listing
        if not listing or listing[0] != self._job._active_print_identity():
            return None
        title = html.unescape(self._job_subtask_name() or "").strip()
        if not title or not self._client.model_download_enabled:
            return None
        candidates = {}
        for remote in listing[1]:
            path, _ = CachedModelFile.model_paths_from_remote(
                self._print_cache_dir(), remote
            )
            if candidates.setdefault(path, remote) != remote:
                return None  # Different printer files share a cache path.
        entries = {entry.model_path: entry for entry in self._model_entries}
        if candidates.keys() != entries.keys():
            return None
        try:
            match = self._match_title_plate(title, candidates, entries)
            if (
                not match
                or self._title_listing is not listing
                or listing[0] != self._job._active_print_identity()
            ):
                return None
            path, number = match
            self._sync_active_cover_image(path, number)
            self._prune_extracted_gcodes(path, number)
            return str(path), number
        except OSError, ElementTree.ParseError, LookupError, ValueError:
            return None

    def _active_plate_index(self) -> str:
        """The active G-code path can identify the plate before plate_idx arrives."""
        path = (self._job_gcode_file() or "").replace("\\", "/")
        match = re.search(r"(?:^|/)plate_(\d+)\.gcode$", path, re.IGNORECASE)
        return match[1] if match else str(self._job.plate_idx or "")

    def _match_title_plate(
        self,
        title: str,
        candidates: dict[Path, RemoteMediaFile],
        entries: dict[Path, CachedModelFile],
    ) -> tuple[Path, str] | None:
        index = self._active_plate_index()
        selected = signature = archive_program = None
        for path, remote in candidates.items():
            entry = entries[path]
            manifest = entry.recorded
            if (
                entry.is_stand_in
                or manifest.get("remote_path") != remote.path
                or manifest.get("model_size") != remote.size
                or not entry.matches_recorded_source(manifest)
            ):
                return None
            candidate_title = _model_title(path)
            if not candidate_title:
                return None
            if candidate_title != title:
                continue
            data = path.with_suffix(".slice_info.config").read_bytes()
            if crc32(data) != manifest.get("slice_crc"):
                return None
            plates = _slice_plates(data)
            if not plates or (not index and len(plates) != 1):
                return None
            number = index or next(iter(plates))
            programs = manifest.get("programs")
            if (programs is None) == path.is_file():
                return None  # A full extraction and a metadata pass have distinct evidence.
            if programs is not None:
                if (
                    not isinstance(programs, dict)
                    or not entry.sidecars_up_to_date()
                    or path.stat().st_size != remote.size
                    or programs.keys() != plates.keys()
                ):
                    return None
            if number not in plates:
                continue  # Only a verified slice inventory can exclude this file.
            program = {}
            if programs is not None:
                program = programs[number]
                if (
                    not isinstance(program, dict)
                    or not program.get("size")
                    or "crc32" not in program
                ):
                    return None
                if archive_program is not None and archive_program != program:
                    return None
                archive_program = program
            identity = _plate_program(path, number, program)
            usage = _plate_usage(plates[number])
            if identity is None or usage is None:
                return None
            if signature and signature != (number, identity, usage):
                return None
            signature = (number, identity, usage)
            if selected is None or path.is_file():
                selected = (path, number)
        return selected

    def _find_cached_model(self, plate: str) -> str | None:
        """The cached file the active print was made from, by file name alone.

        The print cache stores files as '{size}-{filename}' (except the FTPS mirror path), so
        the size prefix is stripped before matching. Matched against the 3mf the printer says
        it is printing and the task name, each with the printer's spelling of illegal file
        name characters allowed to differ. The 3mf itself is never opened: only its file name
        is compared. Newest cached match first. The plate is the active print's, as the model
        reports it: the match syncs the print history's thumbnail to it."""
        candidates = self._find_cached_model_candidates()
        if not candidates:
            return None

        selected = candidates[0]
        LOGGER.debug(f"Matched the active print to {selected}")
        if selected.is_file():
            os.utime(selected, None)
        self._prune_extracted_gcodes(selected, plate)
        self._sync_active_cover_image(selected, plate)
        return str(selected)

    def _find_cached_model_candidates(self) -> list[Path]:
        """Every cached 3mf whose name matches the active print, newest first.

        An entry whose 3mf never landed - a TCP6000 printer's, held as sidecars
        under its manifest's reservation - matches through the {name}.slice_info.config
        sidecar the SUB_FILE pass wrote for it, so the match works for the whole
        entry, not only the 3mf on disk."""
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
            return []

        cache_dir = Path(self._client.cache_path) / "prints"
        if not cache_dir.is_dir():
            return []

        def matches_name(name: str) -> bool:
            base = strip_model_extension(self._strip_cache_size_prefix(name))
            for candidate in names_to_match:
                candidate_base = strip_model_extension(candidate)
                if base == candidate_base or (
                    model_name_pattern(candidate_base).fullmatch(base)
                ):
                    return True
            return fallback_pattern is not None and bool(
                fallback_pattern.fullmatch(base)
            )

        candidates: list[tuple[float, Path]] = []
        seen: set[Path] = set()

        def collect(path: Path) -> None:
            if path.is_file() and path not in seen:
                seen.add(path)
                candidates.append((path.stat().st_mtime, path))

        for path in cache_dir.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in (".3mf", ".gcode.3mf"):
                continue
            if matches_name(path.name):
                collect(path)
        # A 3mf that never landed still carries its entry's name and stamp: the
        # slice info sidecar stands in for the archive in the match.
        for entry in self._model_entries:
            slice_info = entry.model_path.with_name(
                f"{entry.model_path.name[: -len('.3mf')]}.slice_info.config"
            )
            if (
                not entry.model_path.is_file()
                and slice_info.is_file()
                and matches_name(entry.model_path.name)
                and entry.model_path not in seen
            ):
                seen.add(entry.model_path)
                candidates.append((slice_info.stat().st_mtime, entry.model_path))
        if not candidates:
            return []
        candidates.sort(key=lambda item: item[0], reverse=True)
        return [path for _stamp, path in candidates]

    def _prune_extracted_gcodes(self, selected: Path, plate: str) -> None:
        """Delete every extracted gcode except the selected model's own.

        Only the print the match identified keeps an extracted gcode, and that print's
        is extracted by the model match itself: once the active print is matched to a
        cached file, the previous print's is deleted."""
        base = selected.name[: -len(".3mf")]
        keep = {
            f"{base}.gcode",
            f"{base}.plate.{plate}.gcode",
            f"{selected.name}.gcode",
        }
        cache_dir = Path(self._client.cache_path) / "prints"
        if not cache_dir.is_dir():
            return
        for path in cache_dir.rglob("*"):
            if path.suffix.lower() != ".gcode" or not path.is_file():
                continue
            if path.parent != selected.parent or path.name not in keep:
                path.unlink(missing_ok=True)

    @staticmethod
    def _strip_cache_size_prefix(filename: str) -> str:
        """The cached file name without the '{size}-' prefix the print cache adds."""
        match = re.match(r"^\d+-", filename)
        return filename[match.end() :] if match else filename

    # Printer-internal model directories that are never offered to the cache: the
    # firmware copies its own models and per-print history into these paths.
    # Models that ship with the printer: never part of the user's print history.
    _BUILT_IN_MODEL_PATH_PREFIX = "/userdata/model/bbl/"
    # The user's own prints on internal storage: only served by some printers, some
    # of the time.
    _HISTORY_MODEL_PATH_PREFIX = "/userdata/model/history/"

    def _list_remote_models(
        self, source: RemoteMediaSource
    ) -> list[RemoteMediaFile] | None:
        files = self._collect_remote_files(
            source,
            media_type="model",
            extensions=[".3mf"],
            ftps_search_paths=self.ftp_search_paths,
        )
        if files is None:
            return None

        # Read after listing, which is when the source learns what its printer
        # allows.
        def wanted(file: RemoteMediaFile) -> bool:
            path = file.path.replace("\\", "/").lower()
            basename = file.basename.replace("\\", "/").rsplit("/", 1)[-1]
            cache_prefix = re.fullmatch(r"(\d+)-.+\.3mf", basename, re.IGNORECASE)
            if cache_prefix and int(cache_prefix.group(1)) == int(file.size):
                # Older integrations could upload their size-prefixed local cache
                # name back to the printer. Ignore that duplicate so its sidecars
                # are not cached under the original printer entry too.
                return False
            if path.startswith(self._BUILT_IN_MODEL_PATH_PREFIX):
                return False
            if path.startswith(self._HISTORY_MODEL_PATH_PREFIX):
                return source.allow_internal_model_download is True
            return True

        retained = [file for file in files if wanted(file)]
        filtered = len(files) - len(retained)
        if filtered:
            LOGGER.debug(
                f"{source.name} retained {len(retained)}/{len(files)} model "
                f"candidate(s) after filtering {filtered}"
            )
        return retained

    def _refresh_on_thread(self) -> None:
        current_thread = threading.current_thread()
        current_thread.name = (
            f"{self._client._device.info.device_type}-Media-{threading.get_native_id()}"
        )
        found_new = False
        try:
            found_new = self.refresh_print_cache()
        except Exception as e:
            LOGGER.error(f"Print cache refresh failed with exception {e}")
            # Clear the flag a failed pass leaves behind, so the callback below
            # runs the task match and does not chain another pass: a persistent
            # problem such as an unwritable cache folder would spin and flood
            # the log. The next print start or finish requests a refresh, which
            # tries again.
            self._model_refresh_needed = False
        finally:
            self._ftpThread = None
        self._job.model_refresh_completed(found_new)

    @staticmethod
    def _model_download_key(remote_file: RemoteMediaFile) -> str:
        """The identity of a printer file, for tracking a download that just failed."""
        return "/".join(
            (
                remote_file.source,
                canonical_storage(remote_file.storage),
                remote_file.path.replace("\\", "/").strip("/").lower(),
            )
        )

    def refresh_print_cache(self) -> bool:
        """Reconcile the cache with the printer without downloading a 3mf.

        The maintained entries are reconciled first. On TCP6000 printers, the
        missing entries receive their metadata serially - the SUB_FILE pass
        serves the whole entry, so no 3mf is ever downloaded on those printers.
        On ftps990 printers the metadata arrives through a streaming zip pass
        that stops at the archive's gcode unless the newest gcode is enabled.
        The newest archive carries slice information; older archives retain all
        other metadata but omit it.
        Ineligible metadata-only entries become deleted markers, so the history
        still describes the printer file without retaining its sidecars."""
        self.clear_title_listing()
        generation = self._title_generation
        identity = self._job._active_print_identity()
        if not self._client.model_download_enabled:
            # Nothing is downloaded when the print cache count is 0.
            return False

        use_tcp6000 = self._client._device.supports_feature(Features.USE_TCP6000)

        source = self._remote_media_source()
        if source is None:
            return False
        found_new = False
        try:
            listed_files = self._list_remote_models(source)
            if listed_files is None:
                self._model_refresh_needed = False
                return False
            remote_files = sort_newest_first(
                file for file in listed_files if "Metadata" not in file.path
            )
            self._refresh_model_entries_from_printer(remote_files)
            entries = self._model_entries_newest_first()
            total = len(entries)
            limit_count = self._client._print_cache_count
            limit_bytes = self._client._print_cache_max_mb * 1024 * 1024
            retained_count = 0
            retained_bytes = 0

            for index, entry in enumerate(entries, start=1):
                remote_file = entry.remote_file()
                if entry.state == "placeholder":
                    if (
                        limit_count >= 0
                        and retained_count >= limit_count
                        or limit_bytes > 0
                        and retained_bytes + entry.cache_size_bytes() > limit_bytes
                    ):
                        continue
                    entry.promote_to_full()
                entry_size = entry.cache_size_bytes()
                consumes_slot = entry.state in ("full", "minimal")
                exceeds_count = (
                    consumes_slot and limit_count >= 0 and retained_count >= limit_count
                )
                exceeds_size = (
                    consumes_slot
                    and limit_bytes > 0
                    and retained_bytes + entry_size > limit_bytes
                )
                if exceeds_count or exceeds_size:
                    entry.revert_to_placeholder()
                    retained_bytes += entry.cache_size_bytes()
                    continue
                retained_bytes += entry_size
                if consumes_slot:
                    retained_count += 1
                if entry.metadata_download_needed():
                    include_gcode = index == 1 and bool(
                        self._client.settings.get("download_gcode")
                    )
                else:
                    continue

                if use_tcp6000:
                    try:
                        start_time = time.time()
                        landed, request_count = self._tcp6000_metadata_pass(
                            remote_file,
                            source,
                            entry,
                            include_gcode=include_gcode,
                        )
                        found_new = True
                        download_time = time.time() - start_time
                        LOGGER.debug(
                            f"Fetched metadata {index}/{total}: "
                            f"'{remote_file.path}' in {download_time:.1f}s "
                            f"({request_count} requests, landed={landed})"
                        )
                    except (RemoteMediaError, OSError) as err:
                        LOGGER.debug(
                            f"Failed metadata {index}/{total} for "
                            f"'{remote_file.path}' from {remote_file.source}/: {err}"
                        )
                else:
                    # Metadata from every 3mf that fits the cache policies is
                    # streamed off FTPS. Slice info is retained only for the
                    # newest archive, where it identifies the active model.
                    try:
                        start_time = time.time()
                        landed = self._ftps_metadata_pass(
                            remote_file,
                            source,
                            entry,
                            include_slice_info=index == 1,
                            include_gcode=include_gcode,
                        )
                        found_new = True
                        download_time = time.time() - start_time
                        LOGGER.debug(
                            f"Fetched metadata {index}/{total}: "
                            f"'{remote_file.path}' in {download_time:.1f}s "
                            f"(landed={landed})"
                        )
                    except Exception as err:
                        LOGGER.debug(
                            f"Failed metadata {index}/{total} for "
                            f"'{remote_file.path}' from {remote_file.source}/: "
                            f"{type(err).__name__}: {err}"
                        )

        finally:
            self._close_remote_media_source(source)

        # This pass has settled the listing. A failed metadata request is retried
        # by the next refresh trigger, not by an immediate completion-chain loop.
        self._model_refresh_needed = False

        # Housekeeping only. When to run the task match against the cache is the
        # model's call, made in model_refresh_completed, never the cache's.
        self._extract_missing_model_sidecars()
        if (
            remote_files
            and generation == self._title_generation
            and self._job_subtask_name()
        ):
            self._title_listing = (identity, remote_files)
        # A metadata-only entry can be the active print's own.
        if found_new:
            self._client.callback("cache_new_file")
        return found_new

    def _is_cache_enabled(self):
        if self._client._test_mode:
            return False
        if not self._client.ftp_enabled:
            return False
        return True

    def _timelapse_cache_short(self) -> bool:
        """Whether the timelapse cache is due for a download: fewer cached videos
        than the configured count, so another one is worth fetching."""
        limit = self._client._timelapse_cache_count
        if not isinstance(limit, int):
            return True
        if limit < 0:
            return True
        timelapse_dir = Path(self._client.cache_path) / "timelapse"
        if not timelapse_dir.is_dir():
            return True
        count = sum(
            1
            for path in timelapse_dir.rglob("*")
            if path.is_file()
            and path.suffix.lower() in ModelCache.TIMELAPSE_CACHE_EXTENSIONS
        )
        return count < limit

    @property
    def model_refresh_needed(self) -> bool:
        """Whether a model file the cache policies would keep is still off the
        printer, per the listing the last refresh pass made."""
        return self._model_refresh_needed

    @property
    def timelapse_refresh_needed(self) -> bool:
        """Whether the timelapse cache is short of what its count limit holds, and
        the last timelapse listing made still had candidates: a new video is worth
        coming back for."""
        return self._timelapse_refresh_needed

    def refresh_print_cache_async(self) -> None:
        """Run a cache refresh on its own media thread. It never runs on the caller's
        thread, which is Home Assistant's main MQTT payload processor.

        A request that arrives while a media thread is still running is a no-op: the
        running pass is already fetching from the printer, and anything still wanted
        is picked up by the next refresh, whether that is the one this pass schedules
        through model_refresh_completed or a request from elsewhere."""

        if not self._is_cache_enabled():
            return False

        if self._ftpThread is not None:
            return
        thread = threading.Thread(target=self._refresh_on_thread, daemon=True)
        self._ftpThread = thread
        thread.start()

    def download_model_to_cache(
        self, remote_path: str, metadata_only: bool = False
    ) -> str | None:
        """Fetch one of the printer's 3mfs on demand, by its printer path.

        The cache's own passes fetch what the limits would keep; this fetches
        what the caller asked for, whatever the limits say. Landing the file
        advances its effective time so normal cache aging sees it as recent.
        With metadata_only, the 3mf itself is never downloaded: like the cache's
        own metadata passes, the sidecars and cover image are pulled off the
        printer instead - with SUB_FILE on a TCP6000 printer and a stop-at-gcode
        stream on ftps990 - and the entry stays metadata-only.
        Returns the landed file's path, or None if the cache is off, no such
        file is on the printer, or the printer refused it.
        """
        if not self._client.model_download_enabled:
            # Nothing is downloaded when the print cache count is 0.
            return None
        source = self._remote_media_source()
        if source is None:
            return None
        try:
            needle = remote_path.replace("\\", "/").strip("/")
            listed_files = self._list_remote_models(source)
            if listed_files is None:
                return None
            matches = [
                file
                for file in listed_files
                if file.path.replace("\\", "/").strip("/").lower() == needle.lower()
            ]
            if not matches:
                LOGGER.debug(
                    f"No file '{remote_path}' on the printer; nothing downloaded."
                )
                return None
            remote_file = matches[0]
            entry = CachedModelFile.from_remote(self._print_cache_dir(), remote_file)
            if metadata_only:
                return self._download_model_metadata_only(source, remote_file, entry)
            result = self._download_model_file_from_remote(
                source, remote_file, 1, 1, entry=entry
            )
            if result is None:
                # The printer refused this one.
                return None
            entry.mark_effective_now()
            if all(
                existing.model_path != entry.model_path
                for existing in self._model_entries
            ):
                self._model_entries = [*self._model_entries, entry]
            self._client.callback("cache_new_file")
            return result
        finally:
            self._close_remote_media_source(source)

    def _download_model_metadata_only(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        entry: CachedModelFile,
    ) -> str | None:
        """Pull one 3mf's metadata sidecars and cover for an on-demand request.

        Uses the same passes the cache's own refresh makes - SUB_FILE on a
        TCP6000 printer, a stop-at-gcode stream on ftps990 - so the 3mf itself
        never comes off the printer. Returns the entry's path if anything landed.
        """
        use_tcp6000 = isinstance(source, Tcp6000MediaSource)
        if use_tcp6000:
            try:
                landed, _requests = self._tcp6000_metadata_pass(
                    remote_file, source, entry
                )
            except (RemoteMediaError, OSError) as err:
                LOGGER.debug(
                    f"Metadata pass for '{remote_file.path}' failed: {type(err).__name__}: {err}"
                )
                return None
        else:
            landed = self._ftps_metadata_pass(remote_file, source, entry)
        if not landed:
            return None
        if all(
            existing.model_path != entry.model_path for existing in self._model_entries
        ):
            self._model_entries = [*self._model_entries, entry]
        self._client.callback("cache_new_file")
        return str(entry.model_path)

    def download_timelapse_to_cache(
        self, remote_path: str, thumbnail_only: bool = False
    ) -> str | None:
        """Fetch one printer timelapse on demand and pin it.

        With thumbnail_only, the video itself is not downloaded: only its cover
        image is, and the entry is left without a video.
        """
        source = self._remote_media_source()
        if source is None:
            return None
        try:
            candidates = self._collect_remote_files(
                source,
                media_type="timelapse",
                extensions=self.TIMELAPSE_CACHE_EXTENSIONS,
                ftps_search_paths=self.timelapse_search_paths,
            )
            if candidates is None:
                return None
            needle = remote_path.replace("\\", "/").strip("/").lower()
            remote_file = next(
                (
                    candidate
                    for candidate in candidates
                    if candidate.path.replace("\\", "/").strip("/").lower() == needle
                ),
                None,
            )
            if remote_file is None:
                return None
            entry = CachedTimelapseFile(
                self._timelapse_cache_path(remote_file), remote_file
            )
            self._download_timelapse_thumbnail(source, remote_file, entry.model_path)
            if thumbnail_only:
                if all(
                    existing.model_path != entry.model_path
                    for existing in self._timelapse_entries
                ):
                    self._timelapse_entries = [*self._timelapse_entries, entry]
                self.last_timelapse_path = str(entry.model_path)
                self._client.callback("event_timelapse_downloaded")
                return self.last_timelapse_path
            entry.model_path.parent.mkdir(parents=True, exist_ok=True)
            last_percentage = -1
            last_progress_time: float | None = None

            def download_progress_callback(percentage: int) -> None:
                nonlocal last_percentage, last_progress_time
                if last_percentage == percentage:
                    return
                self._job._report_video_download_percentage(int(percentage))
                current_time = time.monotonic()
                if (
                    percentage < 100
                    and last_progress_time is not None
                    and current_time - last_progress_time
                    < self.MODEL_DOWNLOAD_PROGRESS_INTERVAL
                ):
                    return
                LOGGER.debug(f"Timelapse download progress: {percentage:.0f}%")
                last_percentage = percentage
                last_progress_time = current_time

            self._download_remote_file_atomic(
                source,
                remote_file,
                entry.model_path,
                progress_callback=download_progress_callback,
            )
            download_progress_callback(100)
            entry.record_landed(remote_file)
            entry.mark_effective_now()
            if all(
                existing.model_path != entry.model_path
                for existing in self._timelapse_entries
            ):
                self._timelapse_entries = [*self._timelapse_entries, entry]
            self.last_timelapse_path = str(entry.model_path)
            self._client.callback("event_timelapse_downloaded")
            return self.last_timelapse_path
        except (OSError, RemoteMediaError) as err:
            LOGGER.warning(
                f"Could not download timelapse '{remote_path}': {type(err).__name__}: {err}"
            )
            self._job._report_video_download_percentage(100)
            return None
        finally:
            self._close_remote_media_source(source)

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
        """Delete every cached print model, as permanently as deleting each by hand."""
        LOGGER.info("Clearing cached print history")
        self._delete_all_cached_files("prints")

    def clear_timelapse_files(self):
        """Delete every cached timelapse, as permanently as deleting each by hand."""
        LOGGER.info("Clearing cached timelapses")
        self._delete_all_cached_files("timelapse")

    def _delete_all_cached_files(self, file_type: str) -> None:
        cache_dir = Path(self._client.cache_path) / file_type
        if not cache_dir.is_dir():
            return
        if file_type == "prints":
            entries = CachedModelFile.list_from_directory(
                cache_dir, tuple(self.PRINT_CACHE_EXTENSIONS)
            )
        elif file_type == "timelapse":
            entries = CachedTimelapseFile.list_from_directory(cache_dir)
        else:
            return
        for entry in entries:
            entry.delete()
        if file_type == "timelapse":
            self.last_timelapse_path = None

    def list_cached_files(self, file_type: str) -> list[Path]:
        """Every primary cached file of one type, newest first.

        file_type is "prints" (cached models) or "timelapse" (cached videos);
        anything else yields nothing. The cache's own layout knowledge lives
        here: the extension that identifies the type, the directories that hold
        it, and the size the cache's naming schemes give a file. Sidecars are
        not listed; their sizes come from the entry itself. Deleted entries
        are absent - the file is gone; the deleted manifest only stops
        re-downloads. Prints whose metadata sidecars have landed but whose 3mf
        is still on the printer are listed too, through their manifest's size
        reservation. For maintenance only (clearing, deleting): for what the
        file listing API shows, use print_history_metadata."""
        type_dirs = {
            "prints": ("prints", self.PRINT_CACHE_EXTENSIONS),
            "timelapse": ("timelapse", self.TIMELAPSE_CACHE_EXTENSIONS),
        }.get(file_type)
        if type_dirs is None:
            return []
        cache_dir = Path(self._client.cache_path) / type_dirs[0]
        if not cache_dir.is_dir():
            return []
        extensions = tuple(extension.lower() for extension in type_dirs[1])
        files = [
            (path, path.stat().st_mtime)
            for path in cache_dir.rglob("*")
            if path.is_file() and path.suffix.lower() in extensions
        ]
        if type_dirs[0] == "prints":
            # A 3mf whose sidecars landed but which is still on the printer has
            # no file to stat, so its order comes from the entry's stamp - the
            # newest of its manifest and sidecars. Once the 3mf lands, the
            # file above stands for the entry: skip the manifest that would
            # list the same path a second time. A stand-in entry's
            # manifest lists nothing either.
            files.extend(
                (entry.model_path, entry.stamp)
                for entry in self._model_entries_newest_first()
                if not entry.is_stand_in
                and not entry.model_path.is_file()
                and entry.manifest_path.is_file()
            )
        # One entry per file: a landed 3mf can also be named by a manifest,
        # and the two would otherwise list the same path twice.
        listed: set[Path] = set()
        unique = []
        for path, stamp in files:
            if path not in listed:
                listed.add(path)
                unique.append((path, stamp))
        files = unique
        files.sort(key=lambda entry: entry[1], reverse=True)
        return [path for path, _stamp in files]

    def print_history_metadata(self) -> list[dict[str, Any]]:
        """What the print history listing shows about the cache's print entries,
        newest first. Like cached_files_metadata, plus the printer-only entries:
        a placeholder manifest stands in for a 3mf that was
        deleted or pruned for the limits, and records the printer's name and
        time of the 3mf that stays on the printer. Those entries have no local
        file, so they come with cached=False and no thumbnail - the name and
        date only. The cache's layout knowledge stays here; the caller only
        formats these figures."""
        cache_dir = Path(self._client.cache_path) / "prints"
        if not cache_dir.is_dir():
            return []
        entries: list[tuple[float, dict[str, Any]]] = []
        for entry in self._model_entries_newest_first():
            if not entry.is_stand_in:
                continue
            name = entry.model_name
            if not name:
                # Nothing ever recorded the printer's copy: the entry has no
                # name or date to show, so there is nothing to list.
                continue
            modified = entry.printer_modified
            entries.append(
                (
                    modified,
                    {
                        "name": name,
                        "path": None,
                        "size": 0,
                        "modified": modified,
                        "cached": False,
                        "placeholder": entry.is_placeholder,
                        "deleted": entry.is_deleted,
                        "remote_path": entry.remote_file().path,
                    },
                )
            )
        for _path, name, entry in self._print_entry_metadata():
            entries.append(
                (
                    entry["modified"],
                    {**entry, "name": name, "cached": True},
                )
            )
        entries.sort(key=lambda item: item[0], reverse=True)
        return [entry for _stamp, entry in entries]

    def _print_entry_metadata(
        self,
    ) -> list[tuple[Path, str, dict[str, Any]]]:
        """The locally cached print entries with their figures: each 3mf on
        disk, plus each 3mf whose sidecars landed but which is still on the
        printer, newest first, each with the printer's name of its 3mf.
        Stand-in entries are absent."""
        candidates = [
            entry
            for entry in self._model_entries
            if not entry.is_stand_in
            and (entry.model_path.is_file() or entry.manifest_path.is_file())
        ]
        candidates.sort(key=self._model_entry_sort_key, reverse=True)
        result = []
        for entry in candidates:
            result.append(
                (
                    entry.model_path,
                    entry.model_name,
                    {
                        "path": entry.model_path,
                        "size": entry.local_size_bytes(),
                        "placeholder": False,
                        "deleted": False,
                        "remote_path": entry.remote_file().path,
                        "modified": entry.stamp,
                    },
                )
            )
        return result

    def cached_files_metadata(self, file_type: str) -> list[dict[str, Any]]:
        """Everything the file listing API reports about each cached file of one
        type, newest first: the path, the size in bytes of the file and its
        sidecars, and the entry's modification time. The cache's layout
        knowledge - the sidecars that come with a file, the manifest standing
        in for one that hasn't landed - stays here; the caller only formats
        these figures. Only the locally cached files: the printer-only entries
        the print history shows come from print_history_metadata."""
        if file_type == "prints":
            return [entry for _path, _name, entry in self._print_entry_metadata()]
        if file_type != "timelapse":
            return []
        result = []
        for entry in self._timelapse_entries_newest_first():
            remote_path = entry.remote_file().path
            if entry.is_stand_in:
                result.append(
                    {
                        "name": entry.model_name,
                        "path": None,
                        "size": 0,
                        "placeholder": entry.is_placeholder,
                        "deleted": entry.is_deleted,
                        "remote_path": remote_path,
                        "modified": entry.printer_modified,
                        "cached": False,
                    }
                )
                continue
            result.append(
                {
                    "path": entry.model_path,
                    "size": entry.local_size_bytes(),
                    "placeholder": False,
                    "deleted": False,
                    "remote_path": remote_path,
                    "modified": entry.stamp,
                }
            )
        return result

    def _cache_entry_deleted(self, primary_file: Path) -> bool:
        """Whether the entry's stand-in manifest is deleted: the file and
        its sidecars are gone, the manifest alone stands in for the printer's
        copy, and the entry is not downloaded again - even a copy that would
        fit the cache's rules. A placeholder manifest records no entry behind
        it and does not block."""
        entry_type = (
            CachedTimelapseFile
            if "timelapse" in primary_file.parts
            else CachedModelFile
        )
        return entry_type(primary_file).blocks_auto_download

    def _delete_cache_entry(self, file_path: Path) -> int:
        """Delete one cached file with its sidecars and partial download, then
        keep its stand-in manifest - flagged deleted and holding the printer's
        record - as the entry's stand-in, so the refresh passes don't
        immediately re-download the printer's copy and the print history can
        still show the entry - name and date, no image. Returns how many files
        were removed."""
        entry_type = (
            CachedTimelapseFile if "timelapse" in file_path.parts else CachedModelFile
        )
        return entry_type(file_path).delete()

    def _resolve_cached_file_path(self, relative_path: str) -> Path | None:
        """A cached file inside the cache root, or None if the path isn't one.

        Joining to the cache root and resolving catches absolute paths, ".."
        segments and symlinks out of the cache with a single containment check.
        The file must be one of the extensions the cache stores."""
        if not isinstance(relative_path, str) or not relative_path:
            return None
        cache_root = Path(self._client.cache_path).resolve()
        file_path = (cache_root / relative_path).resolve()
        try:
            file_path.relative_to(cache_root)
        except ValueError:
            return None
        if file_path.suffix.lower() not in (
            *self.PRINT_CACHE_EXTENSIONS,
            *self.TIMELAPSE_CACHE_EXTENSIONS,
        ):
            return None
        return file_path

    def delete_cached_file(self, relative_path: str) -> tuple[int, bool]:
        """Delete one cached model or timelapse and its sidecars.

        relative_path is relative to the cache root, e.g. "prints/cache/name.3mf" or
        "timelapse/name.mp4". The entry's stand-in manifest is kept - flagged
        deleted and holding the printer's record - as the entry's stand-in, so
        the refresh passes don't immediately re-download the file and the print
        history can still show it - name and date, no image. Returns
        (deleted_count, True) on success; the path is rejected with (0, False)
        unless it names a cached file pybambu itself wrote.
        """
        file_path = self._resolve_cached_file_path(relative_path)
        if file_path is None:
            return 0, False
        if not file_path.is_file():
            # A sidecar-only entry: the manifest stands in for the 3mf, and its
            # basename - the manifest's - names the sidecars to take with it.
            entry_type = (
                CachedTimelapseFile
                if "timelapse" in file_path.parts
                else CachedModelFile
            )
            entry = entry_type(file_path)
            if self._manifest_model_size(entry) > 0:
                # The sidecars - the manifest included - are deleted; a manifest
                # rewritten from the record stands in their place, flagged
                # deleted: the 3mf is still on the printer, the refresh doesn't
                # fetch it again, and the print history lists the entry from the
                # record - name and date, no image.
                deleted_count = entry.delete()
                self._client.callback("event_printer_data_update")
                return deleted_count, True
            return 0, False

        deleted_count = self._delete_cache_entry(file_path)
        return deleted_count, True

    def _prune_print_history(self, keep: int, max_bytes: int = 0):
        cache_dir = os.path.join(self._client.cache_path, "prints")
        self._prune_old_files(
            directory=cache_dir,
            extensions=self.PRINT_CACHE_EXTENSIONS,
            keep=keep,
            max_bytes=max_bytes,
        )

    def _prune_timelapses(self, keep: int):
        cache_file_path = os.path.join(self._client.cache_path, "timelapse")
        self._prune_old_files(
            directory=cache_file_path,
            extensions=self.TIMELAPSE_CACHE_EXTENSIONS,
            keep=keep,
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

    @property
    def last_timelapse_name(self) -> str | None:
        """File name of the most recently downloaded timelapse video."""
        if not self.last_timelapse_path:
            return None
        return os.path.basename(self.last_timelapse_path)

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

    def _prune_old_files(
        self,
        directory: str,
        extensions: list[str],
        keep: int,
        max_bytes: int = 0,
    ):
        dir_path = Path(directory)
        if not dir_path.is_dir():
            return

        self._cleanup_stale_part_files(dir_path)

        if keep == -1 and max_bytes <= 0:
            # Cache pruning is disabled.
            return

        extension_set = {extension.lower() for extension in extensions}

        if extension_set & {
            extension.lower() for extension in self.TIMELAPSE_CACHE_EXTENSIONS
        }:
            candidates = CachedTimelapseFile.list_from_directory(dir_path)
            candidates.sort(key=lambda entry: entry.effective_time, reverse=True)
            retained_count = 0
            for entry in candidates:
                consumes_slot = entry.state in ("full", "minimal")
                if consumes_slot and keep >= 0 and retained_count >= keep:
                    entry.revert_to_placeholder()
                    continue
                if consumes_slot:
                    retained_count += 1
            return

        # The print cache is enumerated off its entries whenever the caller
        # asks to prune them.
        if extension_set & {
            extension.lower() for extension in self.PRINT_CACHE_EXTENSIONS
        }:
            candidates = CachedModelFile.list_from_directory(
                dir_path, tuple(extensions)
            )
            candidates.sort(key=self._model_entry_sort_key, reverse=True)
            retained_count = 0
            retained_bytes = 0
            for entry in candidates:
                entry_size = entry.cache_size_bytes()
                consumes_slot = entry.state in ("full", "minimal")
                exceeds_count = consumes_slot and keep >= 0 and retained_count >= keep
                exceeds_size = (
                    consumes_slot
                    and max_bytes > 0
                    and retained_bytes + entry_size > max_bytes
                )
                if exceeds_count or exceeds_size:
                    entry.revert_to_placeholder()
                    retained_bytes += entry.cache_size_bytes()
                    continue
                retained_bytes += entry_size
                if consumes_slot:
                    retained_count += 1
            return

        # Timelapse: files matching the provided list of extensions, newest first.
        matching_files = [
            f
            for f in dir_path.rglob("*")
            if f.is_file() and f.suffix.lower() in extension_set
        ]
        matching_files.sort(key=lambda path: os.path.getmtime(path), reverse=True)

        # Files to delete: those beyond the 'keep' most recent (-1 keeps any number)
        if keep == -1:
            old_files = []
        else:
            old_files = matching_files[keep:]

        if len(old_files) != 0:
            LOGGER.debug(
                f"Keeping up to {keep} files. Deleting {len(old_files)} excess files."
            )

        for path in old_files:
            try:
                path.unlink(missing_ok=True)
            except Exception as e:
                LOGGER.error(f"Failed to delete {path}: {e}")

    def _download_timelapse_thumbnail(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        local_file_path: Path,
        index: int = 1,
        total: int = 1,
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
            LOGGER.debug(
                f"Downloading timelapse thumbnail {index}/{total} '{thumbnail_path}'"
            )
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

    def download_timelapse_async(self) -> bool:
        """Download the newest timelapses off the printer, on the media thread.

        Like the model refresh, a request that arrives while another media download is
        in flight is a no-op: PrintJob asks again from timelapse_refresh_completed
        once the download in flight ends."""

        if not self._is_cache_enabled():
            return False
        if self._client._timelapse_cache_count == 0:
            return False

        if self._ftpThread is not None:
            return False
        thread = threading.Thread(target=self._timelapse_on_thread, daemon=True)
        self._ftpThread = thread
        self._timelapse_refresh_needed = False
        thread.start()

    def _timelapse_on_thread(self) -> None:
        current_thread = threading.current_thread()
        current_thread.name = (
            f"{self._client._device.info.device_type}-Media-{threading.get_native_id()}"
        )
        found_new = False
        try:
            found_new = self._async_download_timelapse()
        except Exception as e:
            # Like the model pass: log it, and clear the flag so the callback
            # below does not chain another pass - a persistent failure would
            # spin and flood the log. There is no task match to run here, so
            # the chain simply ends and the next print start or finish asks
            # again.
            LOGGER.error(f"Timelapse download failed with exception {e}")
            self._timelapse_refresh_needed = False
        finally:
            self._ftpThread = None
        self._job.timelapse_refresh_completed(found_new)

    def _async_download_timelapse(self) -> bool:
        start_time = datetime.now()
        LOGGER.debug("Downloading latest timelapse from remote media sources")

        source = self._remote_media_source()
        if source is None:
            return False
        found_new = False
        try:
            candidates = self._collect_remote_files(
                source,
                media_type="timelapse",
                extensions=self.TIMELAPSE_CACHE_EXTENSIONS,
                ftps_search_paths=self.timelapse_search_paths,
            )
            if candidates is None:
                self._timelapse_refresh_needed = False
                return False
            if not candidates:
                LOGGER.debug("No remote timelapse candidates found.")
                self._timelapse_refresh_needed = False
                return False

            self._refresh_timelapse_entries_from_printer(candidates)
            entries = self._timelapse_entries_newest_first()
            limit_count = self._client._timelapse_cache_count
            retained_count = 0
            eligible: list[CachedTimelapseFile] = []
            refused: set[str] = set()
            download_errors: list[str] = []

            for entry in entries:
                remote_file = entry.remote_file()
                if entry.state == "placeholder":
                    if limit_count >= 0 and retained_count >= limit_count:
                        continue
                    entry.promote_to_minimal()
                consumes_slot = entry.state in ("full", "minimal")
                if consumes_slot and limit_count >= 0 and retained_count >= limit_count:
                    entry.revert_to_placeholder()
                    continue
                if consumes_slot:
                    retained_count += 1
                eligible.append(entry)

            for index, entry in enumerate(eligible, start=1):
                if entry.thumbnail_download_needed():
                    self._download_timelapse_thumbnail(
                        source,
                        entry.remote_file(),
                        entry.model_path,
                        index,
                        len(eligible),
                    )

            for index, entry in enumerate(eligible, start=1):
                if not entry.video_download_needed():
                    if self.last_timelapse_path is None and entry.model_path.is_file():
                        self.last_timelapse_path = str(entry.model_path)
                        self._client.callback("event_timelapse_downloaded")
                    continue
                remote_file = entry.remote_file()
                LOGGER.debug(
                    f"Downloading timelapse {index}/{len(eligible)} "
                    f"'{remote_file.path}' from {remote_file.source}/{remote_file.storage}"
                )
                self._job._report_video_download_percentage(0)
                try:
                    last_percentage = -1
                    last_progress_time: float | None = None

                    def download_progress_callback(percentage: int) -> None:
                        nonlocal last_percentage, last_progress_time
                        if last_percentage == percentage:
                            return
                        self._job._report_video_download_percentage(int(percentage))
                        current_time = time.monotonic()
                        if (
                            percentage < 100
                            and last_progress_time is not None
                            and current_time - last_progress_time
                            < self.MODEL_DOWNLOAD_PROGRESS_INTERVAL
                        ):
                            return
                        LOGGER.debug(f"Timelapse download progress: {percentage:.0f}%")
                        last_percentage = percentage
                        last_progress_time = current_time

                    self._download_remote_file_atomic(
                        source,
                        remote_file,
                        entry.model_path,
                        progress_callback=download_progress_callback,
                    )
                    download_progress_callback(100)
                    entry.record_landed(remote_file)
                    self.last_timelapse_path = str(entry.model_path)
                    found_new = True
                    self._client.callback("event_timelapse_downloaded")
                    break
                except Exception as err:
                    self._job._report_video_download_percentage(100)
                    refused.add(self._model_download_key(remote_file))
                    download_errors.append(
                        f"{remote_file.path} from {remote_file.source}/{remote_file.storage}: "
                        f"{type(err).__name__}: {err}"
                    )
                    continue

            if download_errors and not found_new:
                LOGGER.warning(
                    f"Could not download a timelapse from the printer "
                    f"({'; '.join(download_errors)})."
                )
            self._timelapse_refresh_needed = any(
                entry.video_download_needed()
                and self._model_download_key(entry.remote_file()) not in refused
                for entry in self._timelapse_entries
            )
        finally:
            self._close_remote_media_source(source)

        end_time = datetime.now()
        LOGGER.debug(
            f"Done downloading timelapse from remote media. Elapsed time = {(end_time - start_time).seconds}s"
        )
        return found_new
