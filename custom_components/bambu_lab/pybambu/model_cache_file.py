"""One print cache entry: the 3mf, its sidecars and the {name}.manifest that
records the entry's files and the printer's copy.

CachedModelFile owns everything about a single entry's manifest - the
printer's size, name and time, the sidecars that come with the 3mf, what
the entry takes up on disk, what time it orders by - and every change of
the entry goes through it, so the manifest and the files on disk stay
consistent.
ModelCache decides which of its passes and limits run around an entry; this
module holds the entry itself."""

from __future__ import annotations

import glob
import json
import os
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .const import LOGGER
from .media_sources import Ftps990MediaSource, RemoteMediaFile

# The manifest's file suffix: an entry is enumerated off its {name}.manifest.
MODEL_CACHE_MANIFEST_EXTENSION = ".manifest"
PRINT_CACHE_EXTENSIONS = (".3mf",)
TIMELAPSE_CACHE_EXTENSIONS = (".mp4", ".avi", ".mov")
# The version of the extraction scheme the manifest records: a missing manifest
# or a mismatched version means the full asset extraction runs again.
MODEL_CACHE_ASSETS_VERSION = 1
# The manifest field recording the entry's age for cache ordering. It starts
# at the printer's modification time and advances when the user explicitly
# downloads or otherwise reuses it.
CACHE_MODEL_MODIFIED_FIELD = "model_modified"
CACHE_EFFECTIVE_TIME_FIELD = "effective_time"
CACHE_METADATA_COMPLETE_FIELD = "metadata_complete"
CACHE_THUMBNAIL_PATH_FIELD = "thumbnail_path"
# Every sidecar a cached 3mf carries next to it, by name template: {name} is
# the cached 3mf's base name, {plates} a plate the archive sliced. The
# archive entry patterns are looked up case-insensitively; a pattern with no
# {plates} is plate-independent, and an empty one is a target the printer's
# archive never provides directly - {name}.manifest is the extraction's own
# record. The plate-keyed patterns are written for every sliced plate, not
# only the cover's: a plate's cover image is its {name}.plate.{plates}.png.
MODEL_CACHE_SIDECARS = [
    ("{name}.plate.{plates}.png", "Metadata/plate_{plates}.png"),
    ("{name}.plate.{plates}.json", "Metadata/plate_{plates}.json"),
    ("{name}.pick.{plates}.png", "Metadata/pick_{plates}.png"),
    ("{name}.plate.{plates}.gcode.md5", "Metadata/plate_{plates}.gcode.md5"),
    ("{name}.project_settings.config", "Metadata/project_settings.config"),
    ("{name}.slice_info.config", "Metadata/slice_info.config"),
    ("{name}.3dmodel.model", "3D/3dmodel.model"),
]


def _remote_modified_timestamp(modified: datetime) -> float:
    """The printer's modification time as the manifest records it: a POSIX
    timestamp, naive times read as UTC."""
    if modified.tzinfo is None:
        modified = modified.replace(tzinfo=UTC)
    return modified.timestamp()


def _write_migrated_manifest(path: Path, recorded: dict[str, Any]) -> None:
    path.write_text(json.dumps(recorded, indent=2))
    stamp = recorded.get(CACHE_MODEL_MODIFIED_FIELD)
    if isinstance(stamp, (int, float)) and stamp > 0:
        os.utime(path, (path.stat().st_atime, float(stamp)))


class CachedModelFile:
    """One print cache entry: the 3mf, its sidecars, and the {name}.manifest
    that records the entry's files and the printer's copy.

    The manifest is the entry's record and the cache's enumeration point:
    every question about what an entry is - the printer's size and name
    and time, what it takes up on disk, what time it orders by - is
    answered here, and every change of the entry goes through this class so
    the manifest and the files on disk stay consistent."""

    def __init__(
        self,
        entry_path: Path,
        remote_file: RemoteMediaFile | None = None,
    ):
        entry_path = Path(entry_path)
        if entry_path.suffix == MODEL_CACHE_MANIFEST_EXTENSION:
            try:
                recorded = json.loads(entry_path.read_text())
            except (OSError, ValueError) as err:
                raise ValueError(f"Cannot read cache manifest: {entry_path}") from err
            if not isinstance(recorded, dict):
                raise ValueError(f"Cannot read cache manifest: {entry_path}")
            if CACHE_MODEL_MODIFIED_FIELD not in recorded:
                raise ValueError(
                    f"Cache manifest has no modification time: {entry_path}"
                )
            if CACHE_THUMBNAIL_PATH_FIELD not in recorded:
                raise ValueError(f"Cache manifest has no thumbnail path: {entry_path}")
            if "model_name" in recorded:
                recorded.pop("model_name", None)
                _write_migrated_manifest(entry_path, recorded)
            model_path = entry_path.with_suffix(".3mf")
        elif entry_path.suffix.lower() == ".3mf":
            model_path = entry_path
        else:
            raise ValueError(f"Not a 3mf cache entry: {entry_path}")
        self._model_path = model_path
        self.base_name = model_path.name[: -len(".3mf")]
        if remote_file is not None:
            self.record_remote(remote_file)
        else:
            self._initialize_manifest()

    @classmethod
    def from_remote(
        cls, cache_directory: Path, remote_file: RemoteMediaFile
    ) -> CachedModelFile:
        """Build a new cache entry for a printer file."""
        model_path = cls.model_path_from_remote(cache_directory, remote_file)
        return cls(model_path, remote_file)

    @staticmethod
    def model_path_from_remote(
        cache_directory: Path, remote_file: RemoteMediaFile
    ) -> Path:
        """Derive the cache path for a printer file."""
        cache_directory = Path(cache_directory)
        size = max(0, int(remote_file.size))
        filename = remote_file.basename

        if remote_file.source == Ftps990MediaSource.name:
            subdirectory = Path(remote_file.path.replace("\\", "/").lstrip("/")).parent
        else:
            if remote_file.path.startswith("/media/usb0/cache"):
                subdirectory = Path("cache")
            elif remote_file.path.startswith("/media/usb0"):
                subdirectory = Path("")
            elif remote_file.path.startswith("/mnt/sdcard/cache"):
                subdirectory = Path("cache")
            elif remote_file.path.startswith("/mnt/sdcard"):
                subdirectory = Path("")
            else:
                subdirectory = Path("cache")

        if size == 0:
            return cache_directory / subdirectory / filename
        if filename.startswith(f"{size}-"):
            return cache_directory / subdirectory / filename
        return cache_directory / subdirectory / f"{size}-{filename}"

    def _stamp_files(self) -> bool:
        """Set existing entry files to the printer's recorded modification time."""
        remote_modified = self.printer_modified
        if remote_modified <= 0:
            return False
        changed = False
        for path in dict.fromkeys(self.entry_paths):
            try:
                stat = path.stat()
                remote_ns = int(remote_modified * 1e9)
                if stat.st_mtime_ns == remote_ns:
                    continue
                os.utime(path, ns=(stat.st_atime_ns, remote_ns))
                changed = True
            except OSError:
                continue
        return changed

    @property
    def manifest_path(self) -> Path:
        """The entry's {name}.manifest: the cache's enumeration point."""
        return self._model_path.with_name(f"{self.base_name}.manifest")

    @property
    def model_path(self) -> Path:
        """The entry's 3mf, landed or not."""
        return self._model_path

    @property
    def thumbnail_path(self) -> Path:
        recorded = self._recorded.get(CACHE_THUMBNAIL_PATH_FIELD)
        if isinstance(recorded, str) and recorded:
            return self._model_path.parent / Path(recorded).name
        return self.model_path.with_suffix(".png")

    @property
    def slice_info_path(self) -> Path:
        """The path of the cached slice info sidecar."""
        return self._model_path.parent / f"{self.base_name}.slice_info.config"

    # -- the manifest's content ------------------------------------------------

    @property
    def _recorded(self) -> dict[str, Any]:
        """The manifest, as a dict; empty if none is readable."""
        try:
            manifest = json.loads(self.manifest_path.read_text())
        except OSError, ValueError:
            return {}
        return manifest if isinstance(manifest, dict) else {}

    @property
    def recorded(self) -> dict[str, Any]:
        """The manifest, as a dict; empty if none is readable. For callers that
        must hold the record while the entry's files are being removed."""
        return self._recorded

    def _write_recorded(self, recorded: dict[str, Any]) -> None:
        try:
            self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
            self.manifest_path.write_text(json.dumps(recorded, indent=2))
        except OSError as err:
            LOGGER.error(f"Could not write the manifest of {self.base_name}: {err}")

    def cached_model_path(self) -> Path | None:
        """The correctly sized local 3mf for a printer file, if one exists."""
        expected_size = self.model_size
        try:
            if self.model_path.is_file() and (
                expected_size == 0 or self.model_path.stat().st_size == expected_size
            ):
                return self.model_path
        except OSError:
            pass
        return None

    def metadata_download_needed(self) -> bool:
        """Whether an entry still needs its metadata files downloaded."""
        recorded = self._recorded
        return (
            recorded.get(CACHE_METADATA_COMPLETE_FIELD) is not True
            or CACHE_THUMBNAIL_PATH_FIELD not in recorded
        )

    def slice_info_exists(self) -> bool:
        """Whether the archive's slice info sidecar is next to the 3mf."""
        return self.slice_info_path.is_file()

    def reprint_ready(self) -> bool:
        """Whether a model is cached locally or on a reprintable printer path."""
        if self.model_path.is_file():
            return True
        normalized = self.remote_file().path.replace("\\", "/").lstrip("/")
        path = PurePosixPath("/", normalized)
        return path.parent in (
            PurePosixPath("/"),
            PurePosixPath("/cache"),
            PurePosixPath("/mnt/sdcard"),
            PurePosixPath("/mnt/sdcard/cache"),
            PurePosixPath("/media/usb0"),
            PurePosixPath("/media/usb0/cache"),
        )

    def model_download_needed(self) -> bool:
        """Whether the entry's 3mf still has to come off the printer.

        On an ftps990 printer the metadata-only pass aborts the transfer at
        the archive's gcode and cannot keep the slice info - it streams in
        after it - so a cached 3mf without its slice info still needs a
        download. On a TCP6000 printer the slice info is part of the SUB_FILE
        metadata set, so only a missing 3mf counts."""
        if not self.model_path.is_file():
            return True
        return (
            self.remote_source == Ftps990MediaSource.name
            and not self.slice_info_exists()
        )

    @property
    def remote_source(self) -> str:
        """The media source the entry's printer file came from."""
        return str(self._recorded.get("remote_source") or "")

    def record_metadata_complete(self) -> None:
        """Record that the entry's metadata pass has completed."""
        recorded = self._recorded
        recorded[CACHE_METADATA_COMPLETE_FIELD] = True
        self._write_recorded(recorded)
        self._stamp_files()

    @property
    def model_size(self) -> int:
        """The manifest's recorded printer size of the 3mf, or 0 if no manifest
        records one. The 3mf's own presence doesn't matter: the manifest
        records the printer's size of it whether or not it has landed."""
        size = self._recorded.get("model_size")
        if isinstance(size, (int, float)):
            return max(0, int(size))
        try:
            return self.model_path.stat().st_size
        except OSError:
            return 0

    @property
    def remote_filename(self) -> str:
        """The remote file's filename, derived from its recorded path."""
        remote_path = str(self._recorded.get("remote_path") or "")
        return remote_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]

    @property
    def printer_modified(self) -> float:
        """The printer's modification time of the 3mf, as a POSIX timestamp;
        0.0 when the manifest recorded none."""
        stamp = self._recorded.get(CACHE_MODEL_MODIFIED_FIELD)
        if isinstance(stamp, (int, float)):
            return float(stamp)
        return 0.0

    @property
    def effective_time(self) -> float:
        """The timestamp cache ordering and pruning use for this entry."""
        stamp = self._recorded.get(CACHE_EFFECTIVE_TIME_FIELD)
        if isinstance(stamp, (int, float)):
            return float(stamp)
        return self.printer_modified or self.stamp

    # -- state changes ---------------------------------------------------------

    def _record_for_update(self) -> dict[str, Any]:
        """Only a clean cache entry can vouch for a new title match.

        Existing manifests can describe a replacement while retaining the
        previous file's sidecars. Leave those entries usable by filename.
        """
        recorded = self._recorded
        if (
            not recorded
            and self.model_path.suffix.lower() in PRINT_CACHE_EXTENSIONS
            and not any(path.is_file() for path in self.sidecar_paths)
        ):
            recorded["title_match_eligible"] = True
        return recorded

    def record_remote(self, remote_file: RemoteMediaFile) -> None:
        """Record the printer's size, name, path and time of the 3mf in the
        manifest, keeping whatever else it records - the version of the
        extraction scheme and the extraction's own fields.

        The record overwrites what the manifest knows of the printer's copy:
        it is the authoritative record of a file the printer still holds,
        whether the SUB_FILE pass reserved it or a download just landed."""
        recorded = self._record_for_update()
        recorded.setdefault("version", MODEL_CACHE_ASSETS_VERSION)
        recorded["model_size"] = int(remote_file.size)
        recorded["remote_path"] = remote_file.path
        recorded["remote_source"] = remote_file.source
        recorded["remote_storage"] = remote_file.storage
        if remote_file.modified is not None:
            modified = _remote_modified_timestamp(remote_file.modified)
            recorded[CACHE_MODEL_MODIFIED_FIELD] = modified
            recorded.setdefault(CACHE_EFFECTIVE_TIME_FIELD, modified)
        self._write_recorded(recorded)
        self._stamp_files()

    def remote_file(self) -> RemoteMediaFile:
        """The printer descriptor represented by this persisted entry."""
        recorded = self._recorded
        modified = (
            datetime.fromtimestamp(self.printer_modified, tz=UTC)
            if self.printer_modified
            else None
        )
        return RemoteMediaFile(
            name=self.remote_filename,
            path=str(recorded.get("remote_path") or ""),
            size=self.model_size,
            media_type="model",
            source=str(recorded.get("remote_source") or ""),
            storage=str(recorded.get("remote_storage") or ""),
            modified=modified,
        )

    def record_landed(self, remote_file: RemoteMediaFile) -> None:
        """Record a download that just landed: the printer's path and size of
        the 3mf in the manifest, everything else left as it is - the
        extraction already carried its recorded size and name forward - and
        one that cannot be read is written fresh, since the path just proven
        beats no record at all."""
        self.record_remote(remote_file)

    def _initialize_manifest(self) -> None:
        """Ensure an entry read from disk has a manifest."""
        recorded = self._record_for_update()
        changed = not self.manifest_path.is_file()
        try:
            stamp = self.model_path.stat().st_mtime
            size = self.model_path.stat().st_size
        except OSError:
            pass
        else:
            for key, value in (
                ("model_size", size),
                (CACHE_MODEL_MODIFIED_FIELD, stamp),
                (CACHE_EFFECTIVE_TIME_FIELD, stamp),
            ):
                if key not in recorded:
                    recorded[key] = value
                    changed = True
        if changed:
            self._write_recorded(recorded)
            if self.model_path.is_file():
                self._stamp_files()

    def remote_modified_changed(self, remote_file: RemoteMediaFile) -> bool:
        """Whether the printer timestamp differs from the manifest."""
        if remote_file.modified is None:
            return False
        return _remote_modified_timestamp(remote_file.modified) != self.printer_modified

    def mark_effective_now(self) -> None:
        """Make an explicitly downloaded or reused entry newest for cache aging."""
        recorded = self._recorded
        recorded[CACHE_EFFECTIVE_TIME_FIELD] = datetime.now(UTC).timestamp()
        self._write_recorded(recorded)

    def record_thumbnail(self, thumbnail_path: Path) -> None:
        """Record the sidecar used as the entry's print history thumbnail."""
        recorded = self._recorded
        recorded[CACHE_THUMBNAIL_PATH_FIELD] = thumbnail_path.name
        self._write_recorded(recorded)

    def record_extraction(
        self, sidecars_on_disk: list[Path], thumbnail_path: Path | None = None
    ) -> None:
        """Record what a full asset extraction wrote, as the extraction's own
        manifest: the version of the scheme, the sidecars the 3mf now carries,
        the 3mf's time.

        The printer's size, name, time, effective time and path a reservation
        recorded are carried over: they describe the 3mf this extraction ran
        on."""
        recorded = self._recorded
        self._write_recorded(
            {
                "version": MODEL_CACHE_ASSETS_VERSION,
                "title_match_eligible": recorded.get("title_match_eligible") is True,
                "assets": sorted(
                    path.name for path in sidecars_on_disk if path.is_file()
                ),
                "model_mtime": self.model_path.stat().st_mtime,
                "model_size": recorded.get(
                    "model_size", self.model_path.stat().st_size
                ),
                CACHE_MODEL_MODIFIED_FIELD: recorded.get(CACHE_MODEL_MODIFIED_FIELD),
                CACHE_EFFECTIVE_TIME_FIELD: recorded.get(CACHE_EFFECTIVE_TIME_FIELD),
                "remote_path": recorded.get("remote_path", ""),
                "remote_source": recorded.get("remote_source", ""),
                "remote_storage": recorded.get("remote_storage", ""),
                **(
                    {CACHE_THUMBNAIL_PATH_FIELD: thumbnail_path.name}
                    if thumbnail_path is not None
                    else {}
                ),
            }
        )
        self._stamp_files()

    def remove(self) -> int:
        """Permanently remove every file belonging to this cache entry."""
        deleted_count = 0
        paths = [
            *self.entry_paths,
            self.model_path.with_name(f"{self.model_path.name}.part"),
        ]
        for path in dict.fromkeys(paths):
            try:
                if path.is_file():
                    path.unlink()
                    deleted_count += 1
            except OSError as err:
                LOGGER.error(f"Failed to delete {path}: {err}")
        return deleted_count

    # -- the entry's files on disk ---------------------------------------------

    @property
    def sidecar_paths(self) -> list[Path]:
        """The sidecar files one cache entry's {base} carries in its directory,
        as extracted from its archive, the manifest among them.

        The extra sidecars are listed by name template, not by extension, so
        pruning and the time sync match them too. A plate-keyed template stands
        for every plate: the directory is globbed for what the 3mf actually
        carries, which plate or plates included."""
        paths = []
        for template, _ in MODEL_CACHE_SIDECARS:
            if "{plates}" in template:
                paths.extend(
                    self._model_path.parent.glob(
                        template.format(name=glob.escape(self.base_name), plates="*")
                    )
                )
            else:
                paths.append(
                    self._model_path.parent / template.format(name=self.base_name)
                )
        return paths

    @property
    def entry_paths(self) -> list[Path]:
        """The cached file and its sidecars: the entry's manifest and every
        {base}.* file next to it - a name-only sibling with no known sidecar
        suffix included. Every file of one entry shares the same base name."""
        paths = [
            self.model_path,
            self.manifest_path,
            *self._model_path.parent.glob(f"{glob.escape(self.base_name)}.*"),
        ]
        return list(dict.fromkeys(paths))

    def local_size_bytes(self) -> int:
        """The bytes this entry actually occupies, excluding its manifest."""
        size = 0
        for path in dict.fromkeys(self.entry_paths):
            try:
                if (
                    path.is_file()
                    and path != self.manifest_path
                    and path.suffix != ".part"
                ):
                    size += path.stat().st_size
            except OSError:
                pass
        return size

    def cache_size_bytes(self) -> int:
        """The entry's reserved cache footprint, excluding its manifest.

        The 3mf counts only when it is actually present.
        """
        return self.local_size_bytes()

    @property
    def stamp(self) -> float:
        """The time the entry is ordered by: its 3mf's own time once it has
        landed, and the newest of its manifest and its sidecars while it has
        not."""
        try:
            return self.model_path.stat().st_mtime
        except OSError:
            pass
        stamp = 0.0
        for path in (self.manifest_path, *self.sidecar_paths):
            try:
                stamp = max(stamp, path.stat().st_mtime)
            except OSError:
                continue
        return stamp

    @staticmethod
    def list_from_directory(directory: Path) -> list[CachedModelFile]:
        """The entries one directory holds, populated from what is on disk:
        one entry per {name}.manifest, plus one per primary file whose
        manifest is gone - an older cache the integration has not written
        manifests for. The primary files are whatever model_extensions
        names. Newest first by each entry's stamp."""
        entries: list[CachedModelFile] = []
        seen: set[Path] = set()
        for manifest_path in directory.rglob(f"*{MODEL_CACHE_MANIFEST_EXTENSION}"):
            if not manifest_path.is_file():
                LOGGER.error(
                    "Ignoring cache manifest that is not a file: %s", manifest_path
                )
                continue
            try:
                entry = CachedModelFile(manifest_path)
            except ValueError:
                manifest_path.unlink(missing_ok=True)
                continue
            entries.append(entry)
            seen.add(entry.manifest_path)
        for extension in PRINT_CACHE_EXTENSIONS:
            for model_path in directory.rglob(f"*{extension}"):
                if not model_path.is_file():
                    continue
                entry = CachedModelFile(model_path)
                if entry.manifest_path not in seen:
                    entries.append(entry)
        entries.sort(key=lambda entry: entry.stamp, reverse=True)
        return entries

    def sidecars_up_to_date(self) -> bool:
        """Whether the manifest says the sidecars were fully extracted at this version.

        A missing or unreadable manifest, or one written by another version of the
        extraction scheme, means not: the full asset extraction runs again. Neither
        does a manifest whose recorded model time no longer matches the 3mf: the
        3mf was rewritten, so any sidecars it now carries may differ from the ones
        extracted from the old one, and the sync only fixes timestamps, not content.
        """
        try:
            manifest = json.loads(self.manifest_path.read_text())
            if manifest.get("version") != MODEL_CACHE_ASSETS_VERSION:
                return False
            recorded = manifest.get("model_mtime")
            if not isinstance(recorded, (int, float)):
                return False
            return abs(self.model_path.stat().st_mtime - float(recorded)) < 1
        except OSError, ValueError:
            return False

    def sync_sidecar_times(self, paths: list[Path] | None = None) -> bool:
        """Re-stamp the sidecars of one cached 3mf to the 3mf's own modification time.

        The sidecars belong to that one 3mf, so they keep its time: an mtime that
        drifted (a re-extraction, a file browser rewrite) would put them out of step
        with the archive they were extracted from. Returns whether any sidecar was
        re-stamped."""
        try:
            model_mtime = self.model_path.stat().st_mtime
        except OSError:
            return False
        synced = False
        if paths is None:
            paths = self.sidecar_paths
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


class CachedTimelapseFile(CachedModelFile):
    """One cached timelapse video, thumbnail and manifest."""

    @classmethod
    def from_remote(
        cls, cache_directory: Path, remote_file: RemoteMediaFile
    ) -> CachedTimelapseFile:
        primary = Path(cache_directory) / remote_file.basename
        return cls(primary, remote_file=remote_file)

    def __init__(
        self,
        entry_path: Path,
        remote_file: RemoteMediaFile | None = None,
    ):
        entry_path = Path(entry_path)
        if entry_path.suffix == MODEL_CACHE_MANIFEST_EXTENSION:
            try:
                recorded = json.loads(entry_path.read_text())
            except (OSError, ValueError) as err:
                raise ValueError(
                    f"Cannot read timelapse manifest: {entry_path}"
                ) from err
            if not isinstance(recorded, dict):
                raise ValueError(f"Cannot read timelapse manifest: {entry_path}")
            if CACHE_MODEL_MODIFIED_FIELD not in recorded:
                raise ValueError(
                    f"Timelapse manifest has no modification time: {entry_path}"
                )
            if "model_name" in recorded:
                recorded.pop("model_name", None)
                _write_migrated_manifest(entry_path, recorded)
            if (
                remote_filename := str(recorded.get("remote_path") or "")
                .replace("\\", "/")
                .rstrip("/")
                .rsplit("/", 1)[-1]
            ):
                media_path = entry_path.with_name(remote_filename)
            else:
                candidates = [
                    entry_path.with_suffix(extension)
                    for extension in TIMELAPSE_CACHE_EXTENSIONS
                    if entry_path.with_suffix(extension).is_file()
                ]
                if len(candidates) != 1:
                    raise ValueError(f"Cannot resolve timelapse manifest: {entry_path}")
                media_path = candidates[0]
        elif entry_path.suffix.lower() in TIMELAPSE_CACHE_EXTENSIONS:
            media_path = entry_path
        else:
            raise ValueError(f"Not a timelapse cache entry: {entry_path}")
        self._model_path = media_path
        self.base_name = media_path.stem
        if remote_file is not None:
            self.record_remote(remote_file)
        else:
            self._initialize_manifest()

    def record_landed(self, remote_file: RemoteMediaFile) -> None:
        """Record a video that has now been downloaded."""
        super().record_landed(remote_file)

    @property
    def thumbnail_path(self) -> Path:
        return self.model_path.with_suffix(".jpg")

    def thumbnail_download_needed(self) -> bool:
        return not self.thumbnail_path.is_file()

    def video_download_needed(self) -> bool:
        return not self.model_path.is_file()

    @property
    def sidecar_paths(self) -> list[Path]:
        return [self._model_path.with_suffix(".jpg")]

    def cache_size_bytes(self) -> int:
        """The actual local footprint of the video and thumbnail."""
        return self.local_size_bytes()

    @staticmethod
    def list_from_directory(directory: Path) -> list[CachedTimelapseFile]:
        entries: list[CachedTimelapseFile] = []
        seen: set[Path] = set()
        for manifest_path in directory.rglob(f"*{MODEL_CACHE_MANIFEST_EXTENSION}"):
            if not manifest_path.is_file():
                LOGGER.error(
                    "Ignoring cache manifest that is not a file: %s", manifest_path
                )
                continue
            try:
                entry = CachedTimelapseFile(manifest_path)
            except ValueError:
                manifest_path.unlink(missing_ok=True)
                continue
            entries.append(entry)
            seen.add(entry.manifest_path)
        for extension in TIMELAPSE_CACHE_EXTENSIONS:
            for media_path in directory.rglob(f"*{extension}"):
                if not media_path.is_file():
                    continue
                entry = CachedTimelapseFile(media_path)
                if entry.manifest_path not in seen:
                    entries.append(entry)
        entries.sort(key=lambda entry: entry.stamp, reverse=True)
        return entries
