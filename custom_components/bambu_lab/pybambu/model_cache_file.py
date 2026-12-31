"""One print cache entry: the 3mf, its sidecars and the {name}.manifest that
records the entry's state and the printer's copy.

CachedModelFile owns everything about a single entry's manifest - its state,
the printer's size, name and time, the sidecars that come with the 3mf, what
the entry takes up on disk, what time it orders by - and every state change
goes through it, so the manifest and the files on disk stay consistent.
ModelCache decides which of its passes and limits run around an entry; this
module holds the entry itself."""

from __future__ import annotations

import glob
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zlib import crc32

from .const import LOGGER
from .media_sources import Ftps990MediaSource, RemoteMediaFile

# The manifest's file suffix: an entry is enumerated off its {name}.manifest.
MODEL_CACHE_ASSETS_SUFFIX = ".manifest"
# The version of the extraction scheme the manifest records: a missing manifest
# or a mismatched version means the full asset extraction runs again.
MODEL_CACHE_ASSETS_VERSION = 2
# The manifest field recording the printer's time of the 3mf, a POSIX timestamp.
CACHE_MODEL_MODIFIED_FIELD = "model_modified"
# The entry's age for cache ordering. It starts at the printer's modification
# time and advances when the user explicitly downloads or otherwise reuses it.
CACHE_EFFECTIVE_TIME_FIELD = "effective_time"
CACHE_METADATA_COMPLETE_FIELD = "metadata_complete"

# The manifest field recording the entry's state. The states are:
# - deleted: the manifest alone remains after explicit deletion. It prevents
#   automatic downloads until the entry is explicitly requested again.
# - placeholder: the manifest alone stands in for the printer's copy, with
#   no metadata or 3mf retained. It occupies no cache size and blocks
#   automatic metadata/model downloads until capacity becomes available.
# - minimal: the metadata sidecars are cached and the 3mf or timelapse is
#   never downloaded automatically.
#   A configuration for a later version: nothing writes the state yet, and
#   the accounting already reads it as an entry whose 3mf takes no size.
# - full: the entry participates in cache limits. Its 3mf may be absent when
#   only metadata has been cached, or present after an explicit download.
CACHE_STATE_FIELD = "state"
CACHE_STATE_DELETED = "deleted"
CACHE_STATE_PLACEHOLDER = "placeholder"
CACHE_STATE_MINIMAL = "minimal"
CACHE_STATE_FULL = "full"
CACHE_STATES = (
    CACHE_STATE_DELETED,
    CACHE_STATE_PLACEHOLDER,
    CACHE_STATE_MINIMAL,
    CACHE_STATE_FULL,
)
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
MODEL_CACHE_SIDECARS = [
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
    ("{name}.3dmodel.model", "3D/3dmodel.model"),
    # The extraction's own record, written after the sidecars land.
    ("{name}" + MODEL_CACHE_ASSETS_SUFFIX, ""),
]


def _remote_modified_timestamp(modified: datetime) -> float:
    """The printer's modification time as the manifest records it: a POSIX
    timestamp, naive times read as UTC."""
    if modified.tzinfo is None:
        modified = modified.replace(tzinfo=UTC)
    return modified.timestamp()


class CachedModelFile:
    """One print cache entry: the 3mf, its sidecars, and the {name}.manifest
    that records the entry's state and the printer's copy.

    The manifest is the entry's record and the cache's enumeration point:
    every question about what an entry is - its state, the printer's size
    and name and time, what it takes up on disk, what time it orders by -
    is answered here, and every change of state goes through this class so
    the manifest and the files on disk stay consistent. Deleting an entry
    takes its sidecars with it and leaves the manifest as the stand-in."""

    def __init__(
        self,
        primary_file: Path,
        legacy_model_path: Path | None = None,
        remote_file: RemoteMediaFile | None = None,
    ):
        # The entry, named off whichever path it has been handed: its 3mf, a
        # name with no 3mf behind it, or the manifest itself, as the
        # enumeration hands it. The base name both derive from strips the
        # manifest suffix off a manifest, and the 3mf suffix off a 3mf - a
        # "name.gcode.3mf" keeps its .gcode, a timelapse "name.mp4" splits to
        # "name".
        self.primary_file = Path(primary_file)
        name = self.primary_file.name
        if name.endswith(MODEL_CACHE_ASSETS_SUFFIX):
            base_name = name[: -len(MODEL_CACHE_ASSETS_SUFFIX)]
        elif name.lower().endswith(".3mf"):
            base_name = name[: -len(".3mf")]
        else:
            base_name = os.path.splitext(name)[0]
        self.base_name = base_name
        self.legacy_model_path = legacy_model_path or self.model_path
        if remote_file is not None:
            self.record_remote(remote_file)

    @classmethod
    def from_remote(
        cls, cache_directory: Path, remote_file: RemoteMediaFile
    ) -> CachedModelFile:
        """Build a new cache entry for a printer file."""
        model_path, legacy_path = cls.model_paths_from_remote(
            cache_directory, remote_file
        )
        return cls(model_path, legacy_path, remote_file)

    @staticmethod
    def model_paths_from_remote(
        cache_directory: Path, remote_file: RemoteMediaFile
    ) -> tuple[Path, Path]:
        """Derive the current and legacy cache paths for a printer file."""
        cache_directory = Path(cache_directory)
        size = max(0, int(remote_file.size))
        filename = remote_file.basename

        if remote_file.source == Ftps990MediaSource.name:
            subdirectory = Path(remote_file.path.replace("\\", "/").lstrip("/")).parent
        else:
            subdirectory = Path("cache")

        if size == 0:
            model_path = cache_directory / subdirectory / filename
            legacy_path = model_path
        elif filename.startswith(f"{size}-"):
            model_path = cache_directory / subdirectory / filename
            legacy_path = model_path.with_name(filename.removeprefix(f"{size}-"))
        else:
            model_path = cache_directory / subdirectory / f"{size}-{filename}"
            legacy_path = model_path.with_name(filename)
        return model_path, legacy_path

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
        """The entry's {name}.manifest: the one file an entry keeps once it has
        been deleted, and the cache's enumeration point."""
        return self.primary_file.with_name(f"{self.base_name}.manifest")

    @property
    def model_path(self) -> Path:
        """The entry's 3mf, landed or not."""
        return self.primary_file.with_name(f"{self.base_name}.3mf")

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

    @property
    def state(self) -> str:
        """The entry's state, read off its manifest: one of the CACHE_STATE_*
        values.

        A manifest recording no state at all is a full entry."""
        state = self._recorded.get(CACHE_STATE_FIELD)
        if state in CACHE_STATES:
            return state
        return CACHE_STATE_FULL

    @property
    def is_full(self) -> bool:
        return self.state == CACHE_STATE_FULL

    @property
    def is_stand_in(self) -> bool:
        """Whether the entry's own files are gone and the manifest alone
        stands in for the printer's copy."""
        return self.state in (CACHE_STATE_DELETED, CACHE_STATE_PLACEHOLDER)

    @property
    def is_placeholder(self) -> bool:
        return self.state == CACHE_STATE_PLACEHOLDER

    @property
    def is_deleted(self) -> bool:
        return self.state == CACHE_STATE_DELETED

    @property
    def blocks_auto_download(self) -> bool:
        """Whether the placeholder keeps automatic downloads out."""
        return self.state == CACHE_STATE_DELETED

    def cached_model_path(self) -> Path | None:
        """The correctly sized local 3mf for a printer file, if one exists."""
        if self.is_stand_in or self.state == CACHE_STATE_MINIMAL:
            return None
        expected_size = self.model_size
        for path in dict.fromkeys((self.model_path, self.legacy_model_path)):
            try:
                if path.is_file() and (
                    expected_size == 0 or path.stat().st_size == expected_size
                ):
                    return path
            except OSError:
                continue
        return None

    def model_download_needed(self) -> bool:
        """Whether the automatic cache pass should fetch the entry's 3mf.

        Placeholder and minimal entries do not request a 3mf. Full entries
        follow the file on disk.
        """
        if self.blocks_auto_download or self.state == CACHE_STATE_MINIMAL:
            return False
        return self.cached_model_path() is None

    def metadata_download_needed(self) -> bool:
        """Whether a TCP6000 entry still needs its metadata SUB_FILE pass."""
        return (
            self.model_download_needed()
            and self._recorded.get(CACHE_METADATA_COMPLETE_FIELD) is not True
        )

    @staticmethod
    def _title_source(record: dict) -> list:
        """Keep the original identity even when record_remote refreshes a manifest."""
        return [
            record.get(key)
            for key in (
                "remote_source",
                "remote_storage",
                "remote_path",
                "model_size",
                CACHE_MODEL_MODIFIED_FIELD,
            )
        ]

    @classmethod
    def matches_recorded_source(cls, record: dict) -> bool:
        return record.get("title_source") == cls._title_source(record)

    def record_metadata_complete(self, slice_crc: int | None = None) -> None:
        """Record that the entry's metadata pass has completed."""
        recorded = self._recorded
        recorded[CACHE_METADATA_COMPLETE_FIELD] = True
        recorded["title_source"] = self._title_source(recorded)
        recorded["slice_crc"] = slice_crc
        recorded.pop("programs", None)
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
    def model_name(self) -> str:
        """The printer's name of the 3mf, as the manifest recorded it."""
        return str(self._recorded.get("model_name") or "")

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

    def record_remote(self, remote_file: RemoteMediaFile) -> None:
        """Record the printer's size, name, path and time of the 3mf in the
        manifest, keeping whatever else it records - the version of the
        extraction scheme, the extraction's own fields, the entry's state.

        The record overwrites what the manifest knows of the printer's copy:
        it is the authoritative record of a file the printer still holds,
        whether the SUB_FILE pass reserved it or a download just landed."""
        recorded = self._recorded
        # Preserve the original printer identity of a warm metadata-only
        # cache from before title matching, before updating the listing.
        if (
            recorded.get(CACHE_METADATA_COMPLETE_FIELD)
            and "title_source" not in recorded
        ):
            recorded["title_source"] = self._title_source(recorded)
            try:
                recorded["slice_crc"] = crc32(
                    self.model_path.with_suffix(".slice_info.config").read_bytes()
                )
            except OSError:
                recorded["slice_crc"] = None
        recorded.setdefault("version", MODEL_CACHE_ASSETS_VERSION)
        recorded["model_size"] = int(remote_file.size)
        recorded["model_name"] = remote_file.basename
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
            name=self.model_name,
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

    def mark_effective_now(self) -> None:
        """Make an explicitly downloaded or reused entry newest for cache aging."""
        recorded = self._recorded
        recorded[CACHE_EFFECTIVE_TIME_FIELD] = datetime.now(UTC).timestamp()
        recorded[CACHE_STATE_FIELD] = CACHE_STATE_FULL
        self._write_recorded(recorded)

    def revert_to_placeholder(self) -> int:
        """Remove the 3mf and metadata, leaving only the manifest."""
        recorded = self._recorded
        deleted_count = 0
        paths = [path for path in self.entry_paths if path != self.manifest_path]
        paths.append(self.model_path.with_name(f"{self.model_path.name}.part"))
        for path in dict.fromkeys(paths):
            try:
                if path.is_file():
                    path.unlink()
                    deleted_count += 1
            except OSError as err:
                LOGGER.error(f"Failed to remove cache file {path}: {err}")
        recorded.pop(CACHE_METADATA_COMPLETE_FIELD, None)
        self._write_recorded({**recorded, CACHE_STATE_FIELD: CACHE_STATE_PLACEHOLDER})
        self._stamp_files()
        return deleted_count

    def promote_to_full(self) -> None:
        """Make a placeholder eligible for metadata and 3mf download."""
        recorded = self._recorded
        recorded[CACHE_STATE_FIELD] = CACHE_STATE_FULL
        self._write_recorded(recorded)
        self._stamp_files()

    def promote_to_minimal(self) -> None:
        """Make a placeholder eligible for metadata-only caching."""
        recorded = self._recorded
        recorded[CACHE_STATE_FIELD] = CACHE_STATE_MINIMAL
        self._write_recorded(recorded)
        self._stamp_files()

    def record_extraction(
        self,
        sidecars_on_disk: list[Path],
        slice_crc: int | None = None,
        programs: dict | None = None,
    ) -> None:
        """Record what a full asset extraction wrote, as the extraction's own
        manifest: the version of the scheme, the sidecars the 3mf now carries,
        the 3mf's time.

        The printer's size, name, time, effective time and path a reservation
        recorded are carried over: they describe the 3mf this extraction ran
        on."""
        recorded = self._recorded
        state = self.state
        self._write_recorded(
            {
                "version": MODEL_CACHE_ASSETS_VERSION,
                "title_source": self._title_source(recorded),
                "slice_crc": slice_crc,
                "programs": programs,
                "assets": sorted(
                    path.name for path in sidecars_on_disk if path.is_file()
                ),
                "model_mtime": self.model_path.stat().st_mtime,
                "model_size": recorded.get(
                    "model_size", self.model_path.stat().st_size
                ),
                "model_name": recorded.get("model_name", ""),
                CACHE_MODEL_MODIFIED_FIELD: recorded.get(CACHE_MODEL_MODIFIED_FIELD),
                CACHE_EFFECTIVE_TIME_FIELD: recorded.get(CACHE_EFFECTIVE_TIME_FIELD),
                "remote_path": recorded.get("remote_path", ""),
                "remote_source": recorded.get("remote_source", ""),
                "remote_storage": recorded.get("remote_storage", ""),
                "state": state,
            }
        )
        self._stamp_files()

    def delete(self) -> int:
        """Remove the entry's files and leave a deleted manifest marker."""
        recorded = self._recorded
        deleted_count = self.remove()
        self._write_recorded({**recorded, CACHE_STATE_FIELD: CACHE_STATE_DELETED})
        self._stamp_files()
        return deleted_count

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
                    self.primary_file.parent.glob(
                        template.format(name=glob.escape(self.base_name), plates="*")
                    )
                )
            else:
                paths.append(
                    self.primary_file.parent / template.format(name=self.base_name)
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
            *self.primary_file.parent.glob(f"{glob.escape(self.base_name)}.*"),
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
    def list_from_directory(
        directory: Path, model_extensions: tuple[str, ...] = (".3mf",)
    ) -> list[CachedModelFile]:
        """The entries one directory holds, populated from what is on disk:
        one entry per {name}.manifest, plus one per primary file whose
        manifest is gone - an older cache the integration has not written
        manifests for. The primary files are whatever model_extensions
        names. Newest first by each entry's stamp."""
        entries: list[CachedModelFile] = []
        seen: set[Path] = set()
        for manifest_path in directory.rglob(f"*{MODEL_CACHE_ASSETS_SUFFIX}"):
            if not manifest_path.is_file():
                continue
            entries.append(CachedModelFile(manifest_path))
            seen.add(manifest_path)
        for extension in model_extensions:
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
        primary_file: Path,
        remote_file: RemoteMediaFile | None = None,
    ):
        primary_file = Path(primary_file)
        if primary_file.suffix == MODEL_CACHE_ASSETS_SUFFIX:
            recorded_name = ""
            try:
                recorded = json.loads(primary_file.read_text())
                if isinstance(recorded, dict):
                    recorded_name = str(recorded.get("model_name") or "")
            except OSError, ValueError:
                pass
            if recorded_name:
                primary_file = primary_file.with_name(recorded_name)
            else:
                primary_file = primary_file.with_suffix(".mp4")
        self.primary_file = primary_file
        self.base_name = primary_file.stem
        self.legacy_model_path = primary_file
        if remote_file is not None:
            self.record_remote(remote_file)

    def record_remote(self, remote_file: RemoteMediaFile) -> None:
        """Record printer data without reserving an on-demand video."""
        had_record = self.manifest_path.is_file()
        super().record_remote(remote_file)
        if had_record:
            return
        recorded = self._recorded
        recorded[CACHE_STATE_FIELD] = (
            CACHE_STATE_FULL if self.model_path.is_file() else CACHE_STATE_MINIMAL
        )
        self._write_recorded(recorded)
        self._stamp_files()

    def record_landed(self, remote_file: RemoteMediaFile) -> None:
        """Record a video that has now been downloaded."""
        super().record_landed(remote_file)
        if self.state != CACHE_STATE_DELETED:
            self.promote_to_full()

    @property
    def thumbnail_path(self) -> Path:
        return self.model_path.with_suffix(".jpg")

    def thumbnail_download_needed(self) -> bool:
        return (
            self.state
            in (
                CACHE_STATE_FULL,
                CACHE_STATE_MINIMAL,
            )
            and not self.thumbnail_path.is_file()
        )

    def video_download_needed(self) -> bool:
        return False

    @property
    def model_path(self) -> Path:
        return self.primary_file

    @property
    def sidecar_paths(self) -> list[Path]:
        return [self.primary_file.with_suffix(".jpg")]

    def cache_size_bytes(self) -> int:
        """The actual local footprint of the video and thumbnail."""
        return self.local_size_bytes()

    @staticmethod
    def list_from_directory(directory: Path) -> list[CachedTimelapseFile]:
        entries: list[CachedTimelapseFile] = []
        seen: set[Path] = set()
        for manifest_path in directory.rglob(f"*{MODEL_CACHE_ASSETS_SUFFIX}"):
            if not manifest_path.is_file():
                continue
            entry = CachedTimelapseFile(manifest_path)
            entries.append(entry)
            seen.add(entry.manifest_path)
        for extension in (".mp4", ".avi", ".mov"):
            for media_path in directory.rglob(f"*{extension}"):
                if not media_path.is_file():
                    continue
                entry = CachedTimelapseFile(media_path)
                if entry.manifest_path not in seen:
                    entries.append(entry)
        entries.sort(key=lambda entry: entry.stamp, reverse=True)
        return entries
