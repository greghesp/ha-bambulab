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

import glob
import html
import json
import os
import re
import shutil
import threading
import time
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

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


def _model_title(header: bytes) -> str:
    """Parse only the project header, never the following mesh."""
    try:
        for _, element in ElementTree.iterparse(BytesIO(header[:65536])):
            if (
                element.tag.rsplit("}", 1)[-1] == "metadata"
                and element.get("name") == "Title"
            ):
                return (element.text or "").strip()
    except ElementTree.ParseError:
        pass
    return ""


def _archive_title(archive: ZipFile) -> str:
    try:
        with archive.open("3D/3dmodel.model") as model:
            return _model_title(model.read(65536))
    except KeyError, OSError, RuntimeError, BadZipFile:
        return ""


def _plate_usage(path: Path, number: str) -> tuple | None:
    """Compare only the selected slice. Physical tray assignment belongs to MQTT."""
    try:
        root = ElementTree.parse(path.with_suffix(".slice_info.config"))
        plates = [
            plate
            for plate in root.findall("plate")
            if any(
                m.get("key") == "index" and m.get("value") == number
                for m in plate.findall("metadata")
            )
        ]
        if len(plates) != 1:
            return None
        plate = plates[0]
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
    except OSError, ElementTree.ParseError, TypeError, ValueError:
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
    # {name}.manifest records the printer's size and path of the 3mf, and which
    # sidecars a full asset extraction wrote for it, with the version of that
    # extraction scheme. The SUB_FILE pass writes it for a 3mf whose metadata
    # sidecars landed while the 3mf is still off the printer, so the cache's size
    # accounting counts the 3mf before it lands. A missing manifest or a mismatched
    # version means the full extraction runs again.
    PRINT_CACHE_ASSETS_SUFFIX = ".manifest"
    PRINT_CACHE_ASSETS_VERSION = 3
    # {name}.deleted is written next to a cached file the user deleted through the
    # integration, standing in for the removed file so the refresh passes don't
    # immediately re-download the printer's copy. Like sidecars, it is removed
    # together with its entry; a leftover is swept whenever the cache is refilled.
    CACHE_DELETED_SUFFIX = ".deleted"
    # Every sidecar a cached 3mf carries next to it, by name template: {name} is
    # the cached 3mf's base name, {plates} a plate the archive sliced. The
    # archive entry patterns are looked up case-insensitively; a pattern with no
    # {plates} is plate-independent, and an empty one is a target the printer's
    # archive never provides directly - {name}.manifest is the extraction's own
    # record. The plate-keyed patterns are written for every sliced plate, not
    # only the cover's: a plate's cover image is its {name}.plate.{plates}.png.
    # The plate-independent cover - {name}.png, the print history's thumbnail -
    # is written by copying plate 1's cover out of the archive, not extracted
    # from an entry itself.
    PRINT_CACHE_SIDECARS = [
        # The plate image family: the plate image itself, a small preview, a
        # no-light render, the plate top render, the plate metadata, the gcode
        # checksum and the pick image. Every sliced plate has its own.
        ("{name}.plate.{plates}.png", "Metadata/plate_{plates}.png"),
        ("{name}.plate_small.{plates}.png", "Metadata/plate_{plates}_small.png"),
        (
            "{name}.plate_no_light.{plates}.png",
            "Metadata/plate_no_light_{plates}.png",
        ),
        ("{name}.top.{plates}.png", "Metadata/top_{plates}.png"),
        ("{name}.plate.{plates}.json", "Metadata/plate_{plates}.json"),
        ("{name}.pick.{plates}.png", "Metadata/pick_{plates}.png"),
        ("{name}.plate.{plates}.gcode.md5", "Metadata/plate_{plates}.gcode.md5"),
        # The plate-independent cover image, copied from the archive's
        # plate_1.png once the plate-keyed sidecars are written.
        ("{name}.png", ""),
        # The fixed-name Metadata/ entries.
        ("{name}.project_settings.config", "Metadata/project_settings.config"),
        ("{name}.model_settings.config", "Metadata/model_settings.config"),
        ("{name}.filament_sequence.json", "Metadata/filament_sequence.json"),
        ("{name}.cut_information.xml", "Metadata/cut_information.xml"),
        ("{name}.slice_info.config", "Metadata/slice_info.config"),
        # The extraction's own record, written after the sidecars land.
        ("{name}" + PRINT_CACHE_ASSETS_SUFFIX, ""),
    ]
    TIMELAPSE_CACHE_EXTENSIONS = [".mp4", ".avi", ".mov"]

    # The sidecar templates whose archive entries the SUB_FILE pass can pull
    # straight out of a 3mf on a TCP6000 printer, as a sidecar name template and
    # the printer path pattern to request with. The plate-independent targets -
    # {name}.png, the cover, which the extraction copies from plate 1's entry, and
    # {name}.manifest - are not requested: SUB_FILE has no entry for them.
    PRINT_CACHE_METADATA_SIDECARS = [
        ("{name}.plate.{plates}.png", "Metadata/plate_{plates}.png"),
        ("{name}.plate_small.{plates}.png", "Metadata/plate_{plates}_small.png"),
        (
            "{name}.plate_no_light.{plates}.png",
            "Metadata/plate_no_light_{plates}.png",
        ),
        ("{name}.top.{plates}.png", "Metadata/top_{plates}.png"),
        ("{name}.plate.{plates}.json", "Metadata/plate_{plates}.json"),
        ("{name}.pick.{plates}.png", "Metadata/pick_{plates}.png"),
        ("{name}.plate.{plates}.gcode.md5", "Metadata/plate_{plates}.gcode.md5"),
        ("{name}.project_settings.config", "Metadata/project_settings.config"),
        ("{name}.model_settings.config", "Metadata/model_settings.config"),
        ("{name}.filament_sequence.json", "Metadata/filament_sequence.json"),
        ("{name}.cut_information.xml", "Metadata/cut_information.xml"),
        ("{name}.slice_info.config", "Metadata/slice_info.config"),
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
        self._job = print_job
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
        self._title_listing: tuple[dict, list[RemoteMediaFile]] | None = None

    def reset_model_refresh_needed(self) -> None:
        """Re-arm the model refresh flag at print start.

        The last print's verdict is stale: a timelapse download still in flight at
        print start reports back through timelapse_refresh_completed, which chains
        to the model pass whenever the flag is True. Setting it True makes that
        callback start a fresh model pass for the new print - one listing that
        settles whether more are actually out there."""
        self._model_refresh_needed = True

    @property
    def _client(self):
        return self._job._client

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
    ) -> list[RemoteMediaFile]:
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
                f"{source.name} found {len(source_files)} {media_type} candidate(s)"
            )
            files.extend(source_files)
        except Exception as e:
            LOGGER.debug(
                f"{source.name} failed listing {media_type}: {type(e)} Args: {e}"
            )
            errors.append(f"{source.name}: {type(e).__name__}: {e}")

        self._report_media_reachability(media_type, source, errors)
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

    def _sync_cache_file_time(
        self, local_path: Path, remote_file: RemoteMediaFile
    ) -> None:
        """Re-stamp a file that is already cached but carries a different time from the
        printer's, so the cache order keeps matching the printer's order."""
        self._stamp_cache_file_time(local_path, remote_file)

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

    def _job_plate_index(self) -> str:
        return str(self._job.plate_idx or "")

    def _job_identity(self) -> dict:
        return self._job._active_print_identity()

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

    def _record_landed_model_path(
        self, model_path: Path, remote_file: RemoteMediaFile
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
        manifest_path = self._model_assets_path(model_path)
        recorded: dict[str, Any] = {}
        try:
            existing = json.loads(manifest_path.read_text())
            if isinstance(existing, dict):
                recorded = existing
        except OSError, ValueError:
            pass
        recorded.setdefault("version", self.PRINT_CACHE_ASSETS_VERSION)
        recorded.setdefault("model_size", int(remote_file.size))
        recorded["remote_path"] = remote_file.path
        try:
            manifest_path.write_text(json.dumps(recorded, indent=2))
        except OSError as err:
            LOGGER.debug(
                f"Could not record the printer's copy of {model_path.name}: {err}"
            )

    def _download_model_file_from_remote(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        index: int,
        total: int,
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

            if percentage > 5 and percentage < 100:
                LOGGER.debug(f"Remote model download progress: {percentage:.0f}%")
            last_percentage = percentage
            last_progress_time = current_time

        try:
            LOGGER.debug(
                f"Downloading {index}/{total}: '{remote_file.path}' from {remote_file.source}/"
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
            self._record_landed_model_path(cache_file_path, remote_file)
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
        paths = self._model_cache_paths(remote_file)
        # Deleted on purpose this session; the sentinel keeps it out of the cache.
        if any(self._cache_entry_deleted(path) for path in paths):
            return "deleted"
        for path in paths:
            if path.exists():
                local_size = path.stat().st_size
                if size > 0 and local_size != size:
                    continue
                self._sync_cache_file_time(path, remote_file)
                return str(path)
        return None

    # ------------------------------------------------------------------
    # The SUB_FILE metadata pass
    #
    # On a printer that supports TCP6000, the metadata sidecars of a 3mf the cache
    # doesn't hold can be pulled straight out of the archive by SUB_FILE, before
    # the 3mf itself is ever downloaded. The sidecars land in the cache under the
    # 3mf's own {size}- prefixed name, and the 3mf's {name}.manifest records the
    # printer's size and path of the 3mf while it is still off the printer, so the
    # cache's size accounting stays correct before the download lands. The 3mf
    # itself is deferred to the download pass afterwards; printers without TCP6000
    # skip the pass entirely and the sidecars keep coming out of the downloaded
    # archive as they always did.
    # ------------------------------------------------------------------

    def _metadata_entry_targets(
        self, model_path: Path, plates: list[str]
    ) -> dict[str, Path]:
        """The sidecar files one model's SUB_FILE metadata pass would write, keyed
        by lower-cased printer path pattern. The plate-independent cover is not
        among them: it is copied from plate 1's entry by the extraction."""
        targets: dict[str, Path] = {}
        base = model_path.name[: -len(".3mf")]
        for template, entry_pattern in self.PRINT_CACHE_METADATA_SIDECARS:
            for plate in plates:
                sidecar_name = template.format(name=base, plates=plate)
                entry_path = entry_pattern.format(plates=plate)
                targets[entry_path.lower()] = model_path.parent / sidecar_name
        return targets

    def _metadata_entry_patterns(self, plates: list[str]) -> list[str]:
        """The printer paths SUB_FILE should be asked for, for one model's plates."""
        patterns: list[str] = []
        for _template, entry_pattern in self.PRINT_CACHE_METADATA_SIDECARS:
            patterns.extend(entry_pattern.format(plates=plate) for plate in plates)
        return ordered_unique(patterns)

    def _tcp6000_metadata_pass(
        self,
        remote_file: RemoteMediaFile,
        source: RemoteMediaSource,
    ) -> bool:
        """Pull a 3mf's metadata sidecars off the printer with SUB_FILE, without
        downloading the 3mf.

        The first request batches the project model, relationships and slice
        info. Only the title is retained from the model. The relationships
        name the cover, which can differ from plate 1's image. The slice info
        identifies the sliced plates. If a missing member causes the printer to
        refuse the batch, the members are retried individually. The sidecars
        are then requested as one batch of known archive members - the
        X1C refuses a whole batch over a single absent member, so anything not
        proven is probed one at a time and a missing member is skipped. The
        sidecars land under the 3mf's own name, and the {name}.manifest
        recording the printer's size and path of the 3mf is written next to
        them, so the cache's total accounting counts the 3mf that is still to
        come. Returns whether anything landed; the number of SUB_FILE requests
        the pass needed is left in self._metadata_requests for the refresh
        log."""
        if not isinstance(source, Tcp6000MediaSource):
            return False
        self._metadata_requests = 0
        model_path, _legacy = self._model_cache_paths(remote_file)
        entries, requests = source.fetch_metadata_entries(
            remote_file,
            ["_rels/.rels", "Metadata/slice_info.config", "3D/3dmodel.model"],
            frozenset(
                {"_rels/.rels", "metadata/slice_info.config", "3d/3dmodel.model"}
            ),
        )
        # An unavailable model can hide a conflicting title. An explicitly
        # untitled project is different and can be ruled out.
        model = entries.pop("3d/3dmodel.model", None)
        title = _model_title(model) if model else None
        del model
        cover = self._rels_thumbnail_target(entries.get("_rels/.rels"))
        slice_info = entries.get("metadata/slice_info.config")
        plates = (
            self._slice_info_bytes_plate_indexes(slice_info) if slice_info else []
        ) or ["1"]
        patterns = self._metadata_entry_patterns(plates)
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
        # absence costs requests, not the batch. Only filament_sequence.json and
        # cut_information.xml are not in every archive, and are probed one at a
        # time so one absence costs one request, not the whole batch.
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
        # Metadata/filament_sequence.json is a known member that some 3mf
        # archives simply do not carry (the printer refuses the request with
        # result=14); its absence is expected, so the probe does not log it.
        # Members an earlier request already served - the slice info itself,
        # here - are not asked for again: the entry is already in hand and the
        # request would only duplicate the wire traffic. They still land on
        # disk below, through the entries dict.
        sidecar_entries, sidecar_requests = source.fetch_metadata_entries(
            remote_file,
            [p for p in patterns if p.lower() not in entries],
            frozenset(known),
            optional_members=frozenset({"Metadata/filament_sequence.json"}),
        )
        entries.update(sidecar_entries)
        self._metadata_requests = requests + sidecar_requests
        targets = self._metadata_entry_targets(model_path, plates)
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
            self._reserve_pending_model_size(model_path, remote_file, title, plates)
        return landed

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

    def _reserve_pending_model_size(
        self,
        model_path: Path,
        remote_file: RemoteMediaFile,
        title: str | None,
        plates: list[str],
    ) -> None:
        """Record the printer's size and path of a 3mf whose sidecars are cached
        but whose 3mf is still off the printer, in its {name}.manifest, so the
        cache's size accounting counts it. The manifest carries no model time, so
        the full extraction still runs once the 3mf lands and overwrites it."""
        size = int(remote_file.size)
        if size <= 0:
            return
        try:
            self._model_assets_path(model_path).write_text(
                json.dumps(
                    {
                        "version": self.PRINT_CACHE_ASSETS_VERSION,
                        "title": title,
                        "plates": {p: {} for p in plates if p.isdecimal()},
                        "model_size": size,
                        "remote_path": remote_file.path,
                    },
                    indent=2,
                )
            )
        except OSError as err:
            LOGGER.debug(
                f"Could not record the printer's copy of {model_path.name}: {err}"
            )

    def _manifest_model_size(self, model_path: Path) -> int:
        """The manifest's recorded printer size of a 3mf, or 0 if no manifest
        records one. The 3mf's own presence doesn't matter: the manifest records
        the printer's size of it whether or not it has landed."""
        try:
            manifest = json.loads(self._model_assets_path(model_path).read_text())
        except OSError, ValueError:
            return 0
        size = manifest.get("model_size")
        return max(0, int(size)) if isinstance(size, (int, float)) else 0

    def _sidecar_only_entries(self, directory: Path) -> list[tuple[Path, Path, int]]:
        """The (manifest, 3mf path, recorded size) triples of cache entries whose
        manifest reserves a size but whose 3mf is still on the printer. The 3mf
        path stands in for the entry until the file lands."""
        entries: list[tuple[Path, Path, int]] = []
        suffix_len = len(self.PRINT_CACHE_ASSETS_SUFFIX)
        for manifest_path in directory.rglob(f"*{self.PRINT_CACHE_ASSETS_SUFFIX}"):
            if not manifest_path.is_file():
                continue
            model_path = manifest_path.with_name(
                manifest_path.name[:-suffix_len] + ".3mf"
            )
            size = self._manifest_model_size(model_path)
            if size > 0:
                entries.append((manifest_path, model_path, size))
        return entries

    @staticmethod
    def _sidecar_entry_stamp(manifest_path: Path) -> float:
        """The time a sidecar-only entry is ordered by: the newest of its
        manifest and its sidecars, as the SUB_FILE pass or a sync left them."""
        stamp = 0.0
        try:
            stamp = max(stamp, manifest_path.stat().st_mtime)
        except OSError:
            pass
        for sidecar in manifest_path.parent.glob(
            f"{glob.escape(manifest_path.name[: -len(ModelCache.PRINT_CACHE_ASSETS_SUFFIX)])}.*"
        ):
            try:
                stamp = max(stamp, sidecar.stat().st_mtime)
            except OSError:
                continue
        return stamp

    @classmethod
    def _delete_sidecar_only_entry(cls, primary_file: Path) -> int:
        """Delete a sidecar-only entry: the 3mf's sidecars - the manifest included,
        which is one of them - without a deleted sentinel, as the 3mf has no local
        copy to stand in for. Returns how many files were removed."""
        deleted_count = 0
        for path in cls._model_sidecar_paths(primary_file):
            try:
                if path.is_file():
                    os.remove(path)
                    deleted_count += 1
            except OSError as err:
                LOGGER.error(f"Failed to delete {path}: {err}")
        return deleted_count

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
        extracted = 0
        extracted_for = 0
        for model_path in cache_dir.rglob("*.3mf"):
            if not model_path.is_file():
                continue
            if self._read_model_manifest(model_path) is None:
                count = self._extract_model_sidecars(model_path)
                if count:
                    extracted += count
                    extracted_for += 1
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
    def _read_model_manifest(
        cls, model_path: Path, *, for_matching: bool = False
    ) -> dict | None:
        """For matching, also admit pending manifests and check the size of full files.

        A missing or unreadable manifest, or one written by another version of the
        extraction scheme, means not: the full asset extraction runs again. Neither
        does a manifest whose recorded model time no longer matches the 3mf: the
        3mf was rewritten, so any sidecars it now carries may differ from the ones
        extracted from the old one, and the sync only fixes timestamps, not content.
        """
        try:
            manifest = json.loads(cls._model_assets_path(model_path).read_text())
            if (
                not isinstance(manifest, dict)
                or manifest.get("version") != cls.PRINT_CACHE_ASSETS_VERSION
            ):
                return None
            if (
                for_matching
                and "model_mtime" not in manifest
                and not model_path.exists()
            ):
                return manifest
            recorded = manifest.get("model_mtime")
            stat = model_path.stat()
            if (
                isinstance(recorded, (int, float))
                and abs(stat.st_mtime - recorded) < 1
                and (not for_matching or stat.st_size == manifest.get("model_size"))
            ):
                return manifest
        except OSError, ValueError:
            pass
        return None

    @classmethod
    def _model_sidecar_paths(cls, model_path: Path) -> list[Path]:
        """The sidecar files a cached 3mf carries next to it, as extracted from its
        archive.

        The extra sidecars are listed by name template, not by extension, so
        pruning and the time sync match them too. A plate-keyed template stands
        for every plate: the directory is globbed for what the 3mf actually
        carries, which plate or plates included."""
        base = model_path.name[: -len(".3mf")]
        paths = []
        for template, _ in cls.PRINT_CACHE_SIDECARS:
            if "{plates}" in template:
                paths.extend(
                    model_path.parent.glob(
                        template.format(name=glob.escape(base), plates="*")
                    )
                )
            else:
                paths.append(model_path.with_name(template.format(name=base)))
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
    def _extract_model_sidecars(cls, model_path: Path) -> int:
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
        # Every sidecar has a name in PRINT_CACHE_SIDECARS, so nothing is
        # matched by extension: each entry with an archive pattern is extracted
        # from exactly the entry its pattern names, and the entry without one -
        # the manifest - is written after the loop below. A file the archive
        # holds under no pattern is left alone rather than guessed into a
        # sidecar by suffix.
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
                plate_indexes = cls._slice_info_plate_indexes(archive)
                title = _archive_title(archive)
                signatures = {}
                for index in plate_indexes:
                    entry = by_lower.get(f"metadata/plate_{index}.gcode")
                    if entry and index.isdecimal():
                        program = archive.getinfo(entry)
                        if program.file_size:
                            signatures[index] = {
                                "crc32": program.CRC,
                                "size": program.file_size,
                            }
                # Every plate the archive sliced, falling back to plate 1: the
                # sidecars are needed for any plate MQTT can say is printing.
                plates = plate_indexes or ["1"]
                model_base = model_path.name[: -len(".3mf")]
                for template, entry_pattern in cls.PRINT_CACHE_SIDECARS:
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
            try:
                recorded = json.loads(cls._model_assets_path(model_path).read_text())
            except OSError, ValueError:
                recorded = {}
            if not isinstance(recorded, dict):
                recorded = {}
            manifest_path = cls._model_assets_path(model_path)
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": cls.PRINT_CACHE_ASSETS_VERSION,
                        "title": title,
                        "plates": signatures,
                        "assets": sorted(
                            path.name
                            for path in cls._model_sidecar_paths(model_path)
                            if path.exists()
                        ),
                        "model_mtime": model_path.stat().st_mtime,
                        "model_size": recorded.get(
                            "model_size", model_path.stat().st_size
                        ),
                        "remote_path": recorded.get("remote_path", ""),
                    },
                    indent=2,
                )
            )
            cls._sync_model_sidecar_times(model_path, [manifest_path])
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
            self._sync_model_sidecar_times(model_path, [cover])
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
            self._sync_model_sidecar_times(model_path, [target])
            return target.name
        except Exception as e:
            LOGGER.error(f"Error while extracting gcode from {model_path.name}: {e}")
            return "ERROR"

    def clear_title_listing(self) -> None:
        self._title_listing = None

    def match_stored_title(self) -> tuple[str, str] | None:
        """Only a completed listing for this print can establish a unique title."""
        listing = self._title_listing
        if listing is None or listing[0] != self._job_identity():
            return None
        return self._find_cached_model_by_title(self._title_candidates(listing[1]))

    def _title_candidates(self, files: list[RemoteMediaFile]) -> dict[Path, dict]:
        """Require a current manifest for every eligible file, including pending downloads."""
        paths = {}
        candidates = {}
        for remote in files:
            key = (
                remote.source,
                canonical_storage(remote.storage),
                remote.path.replace("\\", "/"),
            )
            primary, legacy = self._model_cache_paths(remote)
            if remote.size <= 0 or any(
                self._cache_entry_deleted(p) for p in (primary, legacy)
            ):
                return {}
            for path in (primary, legacy):
                manifest = self._read_model_manifest(path, for_matching=True)
                if manifest is None or manifest.get("model_size") != remote.size:
                    continue
                if (
                    manifest.get("remote_path")
                    and manifest["remote_path"] != remote.path
                ):
                    return {}
                if "model_mtime" not in manifest and (
                    path != primary or not manifest.get("remote_path")
                ):
                    return {}
                if paths.setdefault(path, key) != key:
                    return {}  # Distinct remote paths collapsed onto one cache entry.
                candidates[path] = manifest
                break
            else:
                return {}  # A partial listing could hide a second revision.
        return candidates

    def _active_plate_index(self) -> str:
        """The active G-code path can identify the plate before plate_idx arrives."""
        path = (self._job_gcode_file() or "").replace("\\", "/")
        match = re.search(r"(?:^|/)plate_(\d+)\.gcode$", path, re.IGNORECASE)
        return match[1] if match else self._job_plate_index()

    def _find_cached_model_by_title(
        self, candidates: dict[Path, dict]
    ) -> tuple[str, str] | None:
        """Try the embedded Title only after a filename miss. No printer I/O."""
        title = html.unescape(self._job_subtask_name() or "").strip()
        if not title or not candidates or not self._client.model_download_enabled:
            return None
        index = self._active_plate_index()
        selected = None
        signature = None
        archive_program = None
        for path, manifest in candidates.items():
            if not isinstance(manifest.get("title"), str):
                return None
            if manifest.get("title") != title:
                continue
            plates = manifest.get("plates")
            if not isinstance(plates, dict):
                return None
            if not index and len(plates) != 1:
                return None
            number = index or next(iter(plates))
            if number not in plates:
                continue
            entry = plates[number]
            if not isinstance(entry, dict) or not number.isdecimal():
                return None
            if "model_mtime" in manifest:
                # Do not let a stale checksum sidecar override different ZIP entries.
                if not entry.get("size") or "crc32" not in entry:
                    return None
                if archive_program is not None and archive_program != entry:
                    return None
                archive_program = entry
            program = _plate_program(path, number, entry)
            usage = _plate_usage(path, number)
            if program is None or usage is None:
                return None
            if selected is not None and signature != (number, program, usage):
                LOGGER.debug("Different cached slices share the active title and plate")
                return None
            signature = (number, program, usage)
            if selected is None or path.is_file():
                selected = (path, number)
        if selected is None:
            return None
        path, number = selected
        if not path.is_file():
            if self._client.settings.get("download_gcode"):
                return None  # Wait for the requested G-code.
            return str(path), number
        self._sync_active_cover_image(path, number)
        self._prune_extracted_gcodes(path)
        return str(path), number

    def _find_cached_model(self, plate: str) -> str | None:
        """The cached file the active print was made from, by file name alone.

        The print cache stores files as '{size}-{filename}' (except the FTPS mirror path), so
        the size prefix is stripped before matching. Matched against the 3mf the printer says
        it is printing and the task name, each with the printer's spelling of illegal file
        name characters allowed to differ. The 3mf itself is never opened: only its file name
        is compared. Newest cached match first. The plate is the active print's, as the model
        reports it: the match syncs the print history's thumbnail to it."""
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
        LOGGER.debug(f"Matched the active print to {selected}")
        os.utime(selected, None)
        self._prune_extracted_gcodes(selected)
        self._sync_active_cover_image(selected, plate)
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

    # Printer-internal model directories that are never offered to the cache: the
    # firmware copies its own models and per-print history into these paths.
    # Models that ship with the printer: never part of the user's print history.
    _BUILT_IN_MODEL_PATH_PREFIX = "/userdata/model/bbl/"
    # The user's own prints on internal storage: only served by some printers, some
    # of the time.
    _HISTORY_MODEL_PATH_PREFIX = "/userdata/model/history/"

    def _list_remote_models(self, source: RemoteMediaSource) -> list[RemoteMediaFile]:
        files = self._collect_remote_files(
            source,
            media_type="model",
            extensions=[".3mf"],
            ftps_search_paths=self.ftp_search_paths,
        )

        # Read after listing, which is when the source learns what its printer
        # allows.
        def wanted(file: RemoteMediaFile) -> bool:
            path = file.path.replace("\\", "/").lower()
            if path.startswith(self._BUILT_IN_MODEL_PATH_PREFIX):
                return False
            if path.startswith(self._HISTORY_MODEL_PATH_PREFIX):
                return source.allow_internal_model_download is True
            return True

        return [file for file in files if wanted(file)]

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

    def _attempt_remote_model_download(
        self,
        source: RemoteMediaSource,
    ) -> str | None:
        """Download the active print's file, trying each named match until one lands.

        A model can be matched by more than the file name: when no candidate spelling matches,
        a file whose name matches the task name once case, separators and the substitution of
        illegal characters are allowed to differ is accepted. Nothing is ever guessed."""
        remote_files = [
            file
            for file in self._list_remote_models(source)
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

        return self._download_model_candidate(source, matches)

    def _download_model_candidate(
        self,
        source: RemoteMediaSource,
        matches: list[RemoteMediaFile],
    ) -> str | None:
        """Download the printer's copy of the best matched file, best first."""
        for candidate in self._rank_model_candidates(matches):
            if not self._remote_file_is_stable(
                source,
                candidate,
                media_type="model",
                extensions=self.PRINT_CACHE_EXTENSIONS,
                ftps_search_paths=self.ftp_search_paths,
            ):
                continue

            result = self._download_model_file_from_remote(source, candidate, 0)
            if result is not None:
                return result

        return None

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
        finally:
            self._ftpThread = None
        # One pass, then this thread exits: the completion callback on the model is
        # its chance to decide whether another pass is worth starting, and to run
        # the task match if appropriate.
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
        """Fill the print cache from the printer with one missing file, if there is one.

        On a TCP6000 printer, first pulls the metadata sidecars of every missing
        file out of its 3mf with SUB_FILE, so the models' details are in the cache
        before any 3mf is downloaded. Then downloads the first missing file that the
        cache's limits would keep: a file that is not newer than the oldest cached
        file and would push the count or size past the limits is left alone, because
        pruning would only delete it again. A file the printer refuses to serve is
        skipped and the next one tried.
        Anything newer than the oldest cached file is always downloaded; the cache is
        pruned afterwards when it now exceeds the limits. Returns whether a new file was
        downloaded. Runs on its own thread via refresh_print_cache_async(); the model's
        model_refresh_completed decides whether another pass follows."""
        self.clear_title_listing()
        identity = self._job_identity()
        if not self._client.model_download_enabled:
            # Nothing is downloaded when the print cache count is 0.
            return False

        # Sweep stale deleted markers before deciding what is missing: a marker
        # whose primary is gone for good must not keep the file out of the cache.
        self._sweep_delete_sentinels()
        source = self._remote_media_source()
        if source is None:
            return False
        found_new = False
        refused: set[str] = set()
        try:
            remote_files = [
                file
                for file in self._list_remote_models(source)
                if "Metadata" not in file.path
            ]
            # First pass: on a TCP6000 printer, pull the metadata sidecars of every
            # 3mf the cache doesn't hold out of the archive with SUB_FILE, before
            # any 3mf is downloaded. No file is fetched whole here, so every model
            # of the listing gets its sidecars in one pass; its 3mf is deferred to
            # the download pass below. An FTPS printer has no way to read one
            # member out of a 3mf, so it skips the pass entirely - not run per
            # model to log a no-op - and its sidecars come out of the downloaded
            # archive as they always did.
            total = len(remote_files)
            use_tcp6000 = self._client._device.supports_feature(Features.USE_TCP6000)
            # The models this pass will actually fetch: the metadata pass skips
            # cached files and manifests already on disk, so the log counts
            # against that, not the whole listing.
            pending = []
            if use_tcp6000:
                for remote_file in remote_files:
                    if self._cached_model_file(remote_file) is not None:
                        continue
                    if not self._file_would_be_kept(remote_file):
                        continue
                    model_path, _legacy = self._model_cache_paths(remote_file)
                    if self._model_assets_path(model_path).is_file():
                        # The manifest is the SUB_FILE pass's success marker: its
                        # sidecars are already on disk, so it is not fetched again.
                        continue
                    pending.append(remote_file)
            fetched = 0
            for remote_file in pending:
                fetched = fetched + 1
                try:
                    start_time = time.time()
                    self._tcp6000_metadata_pass(remote_file, source)
                    download_time = time.time() - start_time
                    LOGGER.debug(
                        f"Fetched metadata {fetched}/{len(pending)}: "
                        f"'{remote_file.path}' in {download_time:.1f}s "
                        f"({getattr(self, '_metadata_requests', 0)} requests)"
                    )
                except (RemoteMediaError, OSError) as err:
                    LOGGER.debug(
                        f"Failed metadata {fetched}/{len(pending)} for "
                        f"'{remote_file.path}' from {remote_file.source}/: {err}"
                    )
            # Second pass: download the first missing file the limits would keep,
            # as before.
            index = 0
            for remote_file in remote_files:
                index = index + 1
                # Already cached at this size; nothing to re-download.
                if self._cached_model_file(remote_file) is not None:
                    continue
                if not self._file_would_be_kept(remote_file):
                    continue
                result = self._download_model_file_from_remote(
                    source, remote_file, index, total
                )
                if result is None:
                    # The printer refused this one; skip to the next file.
                    LOGGER.debug(
                        f"Refused {index}/{total}: '{remote_file.path}' from {remote_file.source}/"
                    )
                    refused.add(self._model_download_key(remote_file))
                    continue
                found_new = True
                break
        finally:
            self._close_remote_media_source(source)
        # Whether another pass is worth starting: anything the cache doesn't hold yet
        # and the limits would keep, minus the files this pass just failed on, so a
        # file the printer refuses doesn't keep re-triggering passes that only fail.
        self._model_refresh_needed = any(
            file
            for file in remote_files
            if self._cached_model_file(file) is None
            and self._file_would_be_kept(file)
            and self._model_download_key(file) not in refused
        )
        # Housekeeping only. When to run the task match against the cache is the
        # model's call, made in model_refresh_completed, never the cache's.
        self._extract_missing_model_sidecars()
        # A downloaded file can be the active print's own: prune to the limits and
        # announce the new file.
        if found_new:
            self.prune_print_history_files()
            self._client.callback("cache_new_file")
        if remote_files and self._job_subtask_name() and not self._model_refresh_needed:
            self._title_listing = (identity, remote_files)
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
            total = sum(self._cache_entry_size(path) for path in cached)
            # 3mfs whose metadata sidecars are cached but whose 3mf is still on the
            # printer reserve their size through their manifest, so the reserve
            # counts before the download lands. The file being judged is left out:
            # its own manifest would count its size twice.
            judged_manifest = self._model_assets_path(
                self._model_cache_paths(remote_file)[0]
            )
            for manifest_path, _model_path, size in self._sidecar_only_entries(
                cache_dir
            ):
                if manifest_path == judged_manifest:
                    continue
                total += size
            if (
                total + int(remote_file.size) > limit_bytes
                and remote_file.sort_time.timestamp() <= cached[-1].stat().st_mtime
            ):
                return False
        return True

    def _is_cache_enabled(self):
        if self._client._test_mode:
            return False
        if not self._client.ftp_enabled:
            return False
        return True

    def _timelapse_cache_short(self) -> bool:
        """Whether the timelapse cache is due for a download: fewer cached videos
        than the configured count, so another one is worth fetching."""
        timelapse_dir = Path(self._client.cache_path) / "timelapse"
        if not timelapse_dir.is_dir():
            return True
        count = sum(
            1
            for path in timelapse_dir.rglob("*")
            if path.is_file()
            and path.suffix.lower() in ModelCache.TIMELAPSE_CACHE_EXTENSIONS
        )
        return count < self._client._timelapse_cache_count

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

    def list_cached_files(self, file_type: str) -> list[Path]:
        """Every primary cached file of one type, newest first.

        file_type is "prints" (cached models) or "timelapse" (cached videos);
        anything else yields nothing. The cache's own layout knowledge lives
        here: the extension that identifies the type, the directories that hold
        it, and the size the cache's naming schemes give a file. Sidecars are
        not listed; their sizes come from _cache_entry_size. Deleted entries
        are absent - the file is gone; the sentinel only stops re-downloads.
        Prints whose metadata sidecars have landed but whose 3mf is still on the
        printer are listed too, through their manifest's size reservation."""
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
            # no file to stat, so its order comes from its sidecars' newest time.
            # Once the 3mf lands, the file above stands for the entry: skip the
            # manifest that would list the same path a second time.
            listed = {path for path, _stamp in files}
            files.extend(
                (model_path, self._sidecar_entry_stamp(manifest_path))
                for manifest_path, model_path, _size in self._sidecar_only_entries(
                    cache_dir
                )
                if model_path not in listed
            )
        files.sort(key=lambda entry: entry[1], reverse=True)
        return [path for path, _stamp in files]

    def cached_files_metadata(self, file_type: str) -> list[dict[str, Any]]:
        """Everything the file listing API reports about each cached file of one
        type, newest first: the path (the entry's stand-in name for a 3mf still
        on the printer), the size in bytes of the file and its sidecars, and the
        entry's modification time. The cache's layout knowledge - the sidecars
        that come with a file, the manifest standing in for one that hasn't
        landed - stays here; the caller only formats these figures."""
        files = []
        for path in self.list_cached_files(file_type):
            try:
                modified = path.stat().st_mtime
            except OSError:
                # A 3mf whose sidecars landed while it is still on the printer:
                # its manifest is the entry's record.
                modified = self._sidecar_entry_stamp(self._model_assets_path(path))
            files.append(
                {
                    "path": path,
                    "size": self._cache_entry_size(path),
                    "modified": modified,
                }
            )
        return files

    @staticmethod
    def _cache_deleted_sentinel(primary_file: Path) -> Path:
        """The {name}.deleted sentinel standing in for a deleted cached file."""
        return primary_file.with_name(
            primary_file.name + ModelCache.CACHE_DELETED_SUFFIX
        )

    def _cache_entry_deleted(self, primary_file: Path) -> bool:
        """Whether a deleted sentinel stands in for this cached file."""
        return self._cache_deleted_sentinel(primary_file).exists()

    def _delete_cache_entry(self, file_path: Path) -> int:
        """Delete one cached file with its sidecars and partial download, then write the
        deleted sentinel in its place so the refresh passes don't immediately re-download
        the printer's copy. Returns how many files were removed."""
        deleted_count = 0
        paths = [
            *self._cache_entry_paths(file_path),
            Path(f"{file_path}.part"),
        ]
        for path in paths:
            try:
                if path.is_file():
                    os.remove(path)
                    deleted_count += 1
            except OSError as err:
                LOGGER.error(f"Failed to delete {path}: {err}")
        try:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            self._cache_deleted_sentinel(file_path).touch()
        except OSError as err:
            # The delete succeeded; without the sentinel the file simply comes back
            # on the next refresh.
            LOGGER.error(f"Could not write the deleted marker for {file_path}: {err}")
        return deleted_count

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
        "timelapse/name.mp4". A {name}.deleted sentinel is written in the entry's
        place so the refresh passes don't immediately re-download the file - except
        for a sidecar-only entry, whose manifest is the reservation standing in for
        the 3mf still on the printer: deleting its sidecars removes the entry whole.
        Returns (deleted_count, True) on success; the path is rejected with (0,
        False) unless it names a cached file pybambu itself wrote.
        """
        file_path = self._resolve_cached_file_path(relative_path)
        if file_path is None:
            return 0, False
        if not file_path.is_file():
            # A sidecar-only entry: the manifest stands in for the 3mf, and its
            # basename - the manifest's - names the sidecars to take with it.
            manifest_path = file_path.with_name(
                file_path.stem + self.PRINT_CACHE_ASSETS_SUFFIX
            )
            if manifest_path.is_file() and self._manifest_model_size(file_path) > 0:
                deleted_count = self._delete_sidecar_only_entry(file_path)
                self._client.callback("event_printer_data_update")
                return deleted_count, True
            return 0, False

        deleted_count = self._delete_cache_entry(file_path)
        self._client.callback("event_printer_data_update")
        return deleted_count, True

    def _sweep_delete_sentinels(self) -> None:
        """Remove sentinels that are standing in for a primary file that is no
        longer deletable: one whose primary is back (re-downloaded or re-extracted),
        or one with no primary at all (a cache clear removed both)."""
        suffix_len = len(self.CACHE_DELETED_SUFFIX)
        for cache_dir in ("prints", "timelapse"):
            directory = Path(self._client.cache_path) / cache_dir
            if not directory.is_dir():
                continue
            for sentinel in directory.rglob(f"*{self.CACHE_DELETED_SUFFIX}"):
                primary_file = sentinel.with_name(sentinel.name[:-suffix_len])
                # The sentinel's own name minus the suffix: "job.3mf.deleted" -> "job.3mf".
                stale = primary_file.exists() or primary_file.suffix.lower() not in (
                    *self.PRINT_CACHE_EXTENSIONS,
                    *self.TIMELAPSE_CACHE_EXTENSIONS,
                )
                if stale:
                    sentinel.unlink(missing_ok=True)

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

    @classmethod
    def _cache_entry_base_name(cls, primary_file: Path) -> str:
        """The base name a cached file's sidecars share: the file name without
        its media extension, so a timelapse "name.mp4" splits to "name" and a
        cached model "name.gcode.3mf" splits to "name.gcode". The full model
        extension is stripped, not just the last suffix: a cached 3mf's
        sidecars keep the .gcode of a "name.gcode.3mf" in their name."""
        if primary_file.suffix.lower() == ".3mf":
            return strip_model_extension(primary_file.name)
        return os.path.splitext(primary_file.name)[0]

    @classmethod
    def _cache_entry_paths(cls, primary_file: Path) -> list[Path]:
        """The cached file and its sidecars: every {base}.* file next to it, the
        primary itself included."""
        base = cls._cache_entry_base_name(primary_file)
        paths = [primary_file, *primary_file.parent.glob(f"{glob.escape(base)}.*")]
        return list(dict.fromkeys(paths))

    @classmethod
    def _cache_entry_size(cls, primary_file: Path) -> int:
        """Size in bytes of a cached file plus any sidecars that are pruned with it."""
        size = 0
        for path in cls._cache_entry_paths(primary_file):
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

        # Get list of files matching the provided list of extensions
        matching_files = [
            f
            for f in dir_path.rglob("*")
            if f.is_file() and f.suffix.lower() in extension_set
        ]

        # Sort files by last modification time, newest first
        matching_files.sort(key=lambda f: os.path.getmtime(f), reverse=True)

        # Files to delete: those beyond the 'keep' most recent (-1 keeps any number)
        if keep == -1:
            kept_files, old_files = matching_files, []
        else:
            kept_files, old_files = matching_files[:keep], matching_files[keep:]

        # Sidecar-only entries: a 3mf whose metadata landed through SUB_FILE but
        # whose 3mf is still on the printer takes part in the count limit like any
        # cached file. Entries beyond the limit are appended to the deletion list
        # with their 3mf path, and the deletion loop takes their sidecars - the
        # reservation manifest included; keep == -1 deletes no 3mf, so no
        # sidecar-only entry is deleted either.
        sidecar_only_entries = self._sidecar_only_entries(dir_path)
        if sidecar_only_entries and keep != -1:
            # The 3mf is not on disk to sort by, so the entry's sidecars - whose
            # time the SUB_FILE pass stamped - stand in for its place in order.
            sidecar_only_entries.sort(
                key=lambda item: self._sidecar_entry_stamp(item[0]), reverse=True
            )
            kept_sidecar_only = max(0, keep - len(kept_files))
            old_files = [
                entry[1] for entry in sidecar_only_entries[kept_sidecar_only:]
            ] + old_files

        if len(old_files) != 0:
            LOGGER.debug(
                f"Keeping up to {keep} files. Deleting {len(old_files)} excess files."
            )

        if max_bytes > 0:
            # Also enforce a total size limit across each kept file and its sidecars. The newest
            # file is always kept so the active print's model is never removed.
            total_bytes = sum(size for _manifest, _model, size in sidecar_only_entries)
            for index, primary_file in enumerate(kept_files):
                total_bytes += self._cache_entry_size(primary_file)
                if index > 0 and total_bytes > max_bytes:
                    over_limit = kept_files[index:]
                    LOGGER.debug(
                        f"Cache exceeds {max_bytes} bytes. Deleting {len(over_limit)} more files."
                    )
                    old_files = over_limit + old_files
                    break

        for primary_file in old_files:
            for path in self._cache_entry_paths(primary_file):
                try:
                    os.remove(path)
                except Exception as e:
                    LOGGER.error(f"Failed to delete {path}: {e}")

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
        finally:
            self._ftpThread = None
        self._job.timelapse_refresh_completed(found_new)

    def _async_download_timelapse(self) -> bool:
        start_time = datetime.now()
        LOGGER.debug("Downloading latest timelapse from remote media sources")

        # Sweep stale deleted markers before deciding what to fetch, like the
        # model pass: a marker whose primary came back must not block re-download.
        self._sweep_delete_sentinels()
        source = self._remote_media_source()
        if source is None:
            return False
        found_new = False
        try:
            video_extensions = self.TIMELAPSE_CACHE_EXTENSIONS
            candidates = self._collect_remote_files(
                source,
                media_type="timelapse",
                extensions=video_extensions,
                ftps_search_paths=self.timelapse_search_paths,
            )
            # The listing the pass just made says what is still out there: the
            # newest file the cache doesn't hold at this size.
            self._timelapse_refresh_needed = any(
                file
                for file in candidates
                if not (
                    file.size > 0
                    and not self._cache_entry_deleted(self._timelapse_cache_path(file))
                    and self._timelapse_cache_path(file).exists()
                    and self._timelapse_cache_path(file).stat().st_size == file.size
                )
            )
            if not candidates:
                LOGGER.debug("No remote timelapse candidates found.")
            else:
                download_errors: list[str] = []
                completed = False
                for remote_file in candidates:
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
                        if self._cache_entry_deleted(local_file_path):
                            # Deleted through the integration; the sentinel keeps the
                            # file out of the cache, like _cached_model_file does for
                            # models.
                            LOGGER.debug(
                                f"Timelapse '{remote_file.path}' was deleted from the "
                                "cache; leaving the marker in place."
                            )
                            continue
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
                            found_new = True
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
            self._close_remote_media_source(source)

        end_time = datetime.now()
        self.prune_timelapse_files()

        LOGGER.debug(
            f"Done downloading timelapse from remote media. Elapsed time = {(end_time - start_time).seconds}s"
        )
        return found_new
