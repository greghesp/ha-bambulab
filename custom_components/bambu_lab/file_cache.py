"""Where the per-printer file cache lives, and moving it out of www/.

The cache used to live under <config>/www/media/ha-bambulab/<serial>. Home
Assistant serves <config>/www at /local/ with no authentication, so cached
print files (.3mf models, slicer settings, thumbnails) and timelapses could be
downloaded by anyone who could reach HA (#2167). The cache now lives in the
local media directory, which is only reachable through authenticated APIs
(the integration's own /api/bambu_lab/file_cache view, or the media browser).

In a container whose media folder is not a mounted volume, the media dir is
lost whenever the container is recreated, so the cache then stays under
<config>/media instead and a repair issue tells the user to mount it.

This module deliberately has no Home Assistant imports so it can be unit
tested without an HA install.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Collection
from pathlib import Path

LOGGER = logging.getLogger(__name__)

CACHE_DIR_NAME = "ha-bambulab"
LEGACY_RELATIVE_ROOT = Path("www") / "media" / CACHE_DIR_NAME


def cache_root(media_dir: str | None, config_dir: str) -> Path:
    """Root of the file cache: <local media dir>/ha-bambulab.

    Falls back to <config>/media when no "local" media dir is configured, which
    is also Home Assistant's own default for that media dir outside HAOS.
    """
    base = Path(media_dir) if media_dir else Path(config_dir) / "media"
    return base / CACHE_DIR_NAME


def fallback_cache_root(config_dir: str) -> Path:
    """Cache root used when the local media dir would not survive a container update."""
    return Path(config_dir) / "media" / CACHE_DIR_NAME


def _nearest_existing(path: Path) -> Path:
    """The path itself, or its closest parent that exists (the media dir may not exist yet)."""
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def _device(path: Path) -> int:
    """The filesystem device a path is on; a mounted volume has its own."""
    return path.stat().st_dev


def _running_in_container() -> bool:
    # /.dockerenv is what Home Assistant's own is_docker_env() checks; Podman uses /run/.containerenv.
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def media_dir_is_persistent(
    media_dir: str | None,
    config_dir: str,
    *,
    in_container: bool | None = None,
    container_root: str = "/",
) -> bool:
    """Whether files under the local media dir survive the container being recreated.

    In a container, a folder that is not on a mounted volume lives in the container's own
    filesystem and is lost when the container is deleted to update Home Assistant. That is
    the case when the media dir is on the same device as the container's root while the
    config dir (always a mounted volume in a working setup) is not. Outside a container, or
    when the config dir is not a separate mount either, it is treated as persistent.
    """
    if in_container is None:
        in_container = _running_in_container()
    if not in_container:
        return True
    media = Path(media_dir) if media_dir else Path(config_dir) / "media"
    try:
        root_dev = _device(Path(container_root))
        if _device(Path(config_dir)) == root_dev:
            return True
        return _device(_nearest_existing(media)) != root_dev
    except OSError as err:
        LOGGER.debug("Could not check whether '%s' is persistent: %s", media, err)
        return True


def resolve_cache_root(
    media_dir: str | None, config_dir: str, media_is_persistent: bool
) -> Path:
    """Cache root to use: the local media dir, or <config>/media when that is not persistent."""
    if media_is_persistent:
        return cache_root(media_dir, config_dir)
    return fallback_cache_root(config_dir)


def legacy_cache_root(config_dir: str) -> Path:
    """The old, publicly served folder that held every printer's cache."""
    return Path(config_dir) / LEGACY_RELATIVE_ROOT


def legacy_cache_dir(config_dir: str, serial: str) -> Path:
    """The old, publicly served cache location for a printer."""
    return legacy_cache_root(config_dir) / serial


def _same_directory(left: Path, right: Path) -> bool:
    """Return whether two paths refer to the same directory, including mounts."""
    if left == right:
        return True
    try:
        return left.samefile(right)
    except OSError:
        return False


def migrate_legacy_cache(legacy_dir: Path, new_dir: Path) -> None:
    """Move a printer's cache out of www/ and delete the public copy.

    Files already present at the destination win, so a partial earlier
    migration never overwrites newer data. Anything that cannot be moved is
    still removed from www/, since leaving it there keeps it publicly readable
    and the integration re-downloads what it needs.
    """
    if not legacy_dir.is_dir() or _same_directory(legacy_dir, new_dir):
        return

    _move_cache(legacy_dir, new_dir)
    if legacy_dir.exists():
        LOGGER.error(
            "Could not remove old Bambu Lab file cache '%s'. It is served publicly at "
            "/local/ and should be deleted manually.",
            legacy_dir,
        )


def move_cache_dir(old_dir: Path, new_dir: Path) -> None:
    """Move a printer's cache between the media dir and the <config>/media fallback.

    Same rules as migrate_legacy_cache: files already at the destination win.
    """
    if not old_dir.is_dir() or _same_directory(old_dir, new_dir):
        return

    _move_cache(old_dir, new_dir)
    if old_dir.exists():
        LOGGER.warning("Could not remove old Bambu Lab file cache '%s'", old_dir)


def _move_cache(old_dir: Path, new_dir: Path) -> None:
    """Move every file not already at the destination, then delete old_dir."""
    LOGGER.info("Moving Bambu Lab file cache from '%s' to '%s'", old_dir, new_dir)
    for src in sorted(p for p in old_dir.rglob("*") if p.is_file()):
        dest = new_dir / src.relative_to(old_dir)
        if dest.exists():
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
        except OSError as err:
            LOGGER.warning("Could not move cached file '%s': %s", src, err)

    shutil.rmtree(old_dir, ignore_errors=True)
    if old_dir.exists():
        return

    # Tidy up the ha-bambulab folder we created once the last printer has moved.
    # The folders above it (www/, www/media, the media dir) are left for the user.
    try:
        old_dir.parent.rmdir()
    except OSError:
        pass


def migrate_other_legacy_caches(
    legacy_root: Path, new_root: Path, skip: Collection[str]
) -> None:
    """Move what is left in the old www/ folder, except the caches named in skip.

    Each printer moves its own cache when it is set up, so caches of printers that
    were removed, disabled or ignored before the upgrade would otherwise stay
    publicly readable forever (#2432). skip holds the serials of the printers that
    are being set up, so this never races with their own migration.
    """
    if not legacy_root.is_dir():
        return

    for child in sorted(legacy_root.iterdir()):
        if child.name in skip:
            continue
        if child.is_dir():
            migrate_legacy_cache(child, new_root / child.name)
            continue
        dest = new_root / child.name
        try:
            if dest.exists():
                child.unlink()
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(child), str(dest))
        except OSError as err:
            LOGGER.warning("Could not move cached file '%s': %s", child, err)

    if not legacy_root.is_dir():
        return
    remaining = sorted(p.name for p in legacy_root.iterdir() if p.name not in skip)
    if remaining:
        LOGGER.error(
            "Could not remove everything from the old Bambu Lab file cache '%s' (%s). It is "
            "served publicly at /local/ and should be deleted manually.",
            legacy_root,
            ", ".join(remaining),
        )
        return

    try:
        legacy_root.rmdir()
    except OSError:
        pass
