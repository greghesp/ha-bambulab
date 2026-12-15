"""The file cache must live outside www/, which HA serves unauthenticated at /local/ (#2167).

file_cache.py has no Home Assistant imports, so it is loaded straight from its
file here rather than through the custom_components package (whose __init__
imports homeassistant).
"""

import importlib.util
from pathlib import Path

_MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "bambu_lab"
    / "file_cache.py"
)
_spec = importlib.util.spec_from_file_location("bambu_file_cache", _MODULE_PATH)
file_cache = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(file_cache)

SERIAL = "0948AD000000000"


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_cache_root_uses_local_media_dir(tmp_path):
    root = file_cache.cache_root(str(tmp_path / "media"), str(tmp_path / "config"))

    assert root == tmp_path / "media" / "ha-bambulab"


def test_cache_root_falls_back_to_config_media_when_no_local_media_dir(tmp_path):
    root = file_cache.cache_root(None, str(tmp_path / "config"))

    assert root == tmp_path / "config" / "media" / "ha-bambulab"


def test_cache_root_is_never_under_www(tmp_path):
    config = tmp_path / "config"
    for media_dir in (None, str(tmp_path / "media")):
        root = file_cache.cache_root(media_dir, str(config))
        assert "www" not in root.relative_to(tmp_path).parts


def test_legacy_cache_dir_points_at_www(tmp_path):
    legacy = file_cache.legacy_cache_dir(str(tmp_path), SERIAL)

    assert legacy == tmp_path / "www" / "media" / "ha-bambulab" / SERIAL


def test_migrate_moves_files_and_removes_public_copy(tmp_path):
    legacy = file_cache.legacy_cache_dir(str(tmp_path / "config"), SERIAL)
    new = tmp_path / "media" / "ha-bambulab" / SERIAL
    _write(legacy / "prints" / "cache" / "123-model.gcode.3mf", b"model")
    _write(legacy / "timelapse" / "video.mp4", b"video")

    file_cache.migrate_legacy_cache(legacy, new)

    assert (new / "prints" / "cache" / "123-model.gcode.3mf").read_bytes() == b"model"
    assert (new / "timelapse" / "video.mp4").read_bytes() == b"video"
    assert not legacy.exists()
    assert not legacy.parent.exists()  # the now-empty ha-bambulab folder
    assert legacy.parent.parent.exists()  # www/media is left for the user


def test_migrate_keeps_existing_destination_files(tmp_path):
    legacy = tmp_path / "www" / "media" / "ha-bambulab" / SERIAL
    new = tmp_path / "media" / "ha-bambulab" / SERIAL
    _write(legacy / "prints" / "a.3mf", b"old")
    _write(new / "prints" / "a.3mf", b"new")

    file_cache.migrate_legacy_cache(legacy, new)

    assert (new / "prints" / "a.3mf").read_bytes() == b"new"
    assert not legacy.exists()


def test_migrate_leaves_other_printers_legacy_cache(tmp_path):
    root = tmp_path / "www" / "media" / "ha-bambulab"
    _write(root / SERIAL / "prints" / "a.3mf", b"a")
    _write(root / "OTHER" / "prints" / "b.3mf", b"b")

    file_cache.migrate_legacy_cache(
        root / SERIAL, tmp_path / "media" / "ha-bambulab" / SERIAL
    )

    assert not (root / SERIAL).exists()
    assert (root / "OTHER" / "prints" / "b.3mf").exists()


def test_migrate_is_a_no_op_without_legacy_cache(tmp_path):
    new = tmp_path / "media" / "ha-bambulab" / SERIAL

    file_cache.migrate_legacy_cache(
        tmp_path / "www" / "media" / "ha-bambulab" / SERIAL, new
    )

    assert not new.exists()


# The media dir can be inside the container's own filesystem (no volume mounted at /media),
# where a container update deletes it. Mounted volumes show up as their own device.
ROOT_DEVICE = 1
VOLUME_DEVICE = 2


def _fake_devices(monkeypatch, tmp_path, devices):
    """Report the device of each path from a {name under tmp_path: device} map."""

    def device(path):
        rel = path.relative_to(tmp_path).parts
        return devices[rel[0] if rel else ""]

    monkeypatch.setattr(file_cache, "_device", device)


def _is_persistent(tmp_path, *, in_container=True, media_dir="media"):
    return file_cache.media_dir_is_persistent(
        str(tmp_path / media_dir) if media_dir else None,
        str(tmp_path / "config"),
        in_container=in_container,
        container_root=str(tmp_path),
    )


def test_media_dir_not_mounted_in_container_is_not_persistent(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "media").mkdir()
    _fake_devices(
        monkeypatch,
        tmp_path,
        {"": ROOT_DEVICE, "config": VOLUME_DEVICE, "media": ROOT_DEVICE},
    )

    assert _is_persistent(tmp_path) is False


def test_missing_media_dir_in_container_is_not_persistent(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    _fake_devices(monkeypatch, tmp_path, {"": ROOT_DEVICE, "config": VOLUME_DEVICE})

    assert _is_persistent(tmp_path) is False


def test_mounted_media_dir_in_container_is_persistent(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "media").mkdir()
    _fake_devices(
        monkeypatch,
        tmp_path,
        {"": ROOT_DEVICE, "config": VOLUME_DEVICE, "media": VOLUME_DEVICE},
    )

    assert _is_persistent(tmp_path) is True


def test_default_media_dir_under_config_is_persistent(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    _fake_devices(monkeypatch, tmp_path, {"": ROOT_DEVICE, "config": VOLUME_DEVICE})

    assert _is_persistent(tmp_path, media_dir=None) is True


def test_media_dir_is_persistent_outside_a_container(tmp_path, monkeypatch):
    _fake_devices(
        monkeypatch,
        tmp_path,
        {"": ROOT_DEVICE, "config": ROOT_DEVICE, "media": ROOT_DEVICE},
    )

    assert _is_persistent(tmp_path, in_container=False) is True


def test_media_dir_is_persistent_when_config_is_not_mounted_either(
    tmp_path, monkeypatch
):
    # Nothing to compare against: don't move the cache or warn.
    (tmp_path / "config").mkdir()
    (tmp_path / "media").mkdir()
    _fake_devices(
        monkeypatch,
        tmp_path,
        {"": ROOT_DEVICE, "config": ROOT_DEVICE, "media": ROOT_DEVICE},
    )

    assert _is_persistent(tmp_path) is True


def test_resolve_cache_root_falls_back_to_config_media_when_not_persistent(tmp_path):
    media, config = str(tmp_path / "media"), str(tmp_path / "config")

    assert (
        file_cache.resolve_cache_root(media, config, True)
        == tmp_path / "media" / "ha-bambulab"
    )
    assert (
        file_cache.resolve_cache_root(media, config, False)
        == tmp_path / "config" / "media" / "ha-bambulab"
    )


def test_move_cache_dir_moves_files_and_removes_old_copy(tmp_path):
    old = tmp_path / "media" / "ha-bambulab" / SERIAL
    new = tmp_path / "config" / "media" / "ha-bambulab" / SERIAL
    _write(old / "timelapse" / "video.mp4", b"video")
    _write(new / "prints" / "a.3mf", b"new")
    _write(old / "prints" / "a.3mf", b"old")

    file_cache.move_cache_dir(old, new)

    assert (new / "timelapse" / "video.mp4").read_bytes() == b"video"
    assert (new / "prints" / "a.3mf").read_bytes() == b"new"
    assert not old.exists()
    assert (tmp_path / "media").exists()  # the media dir itself is left alone


def test_move_cache_dir_to_itself_is_a_no_op(tmp_path):
    cache = tmp_path / "config" / "media" / "ha-bambulab" / SERIAL
    _write(cache / "prints" / "a.3mf", b"a")

    file_cache.move_cache_dir(cache, cache)

    assert (cache / "prints" / "a.3mf").read_bytes() == b"a"


def test_move_cache_dir_to_mount_alias_is_a_no_op(tmp_path):
    cache = tmp_path / "config" / "media" / "ha-bambulab" / SERIAL
    _write(cache / "timelapse" / "video.mp4", b"video")
    alias_root = tmp_path / "media"
    alias_root.parent.mkdir(parents=True, exist_ok=True)
    alias_root.symlink_to(tmp_path / "config" / "media", target_is_directory=True)
    alias = alias_root / "ha-bambulab" / SERIAL

    file_cache.move_cache_dir(cache, alias)

    assert (cache / "timelapse" / "video.mp4").read_bytes() == b"video"


def test_migrate_other_moves_caches_of_printers_not_set_up(tmp_path):
    # A printer removed or disabled before the upgrade never moves its own cache (#2432).
    root = file_cache.legacy_cache_root(str(tmp_path / "config"))
    new_root = tmp_path / "media" / "ha-bambulab"
    _write(root / "REMOVED" / "prints" / "a.gcode.3mf", b"a")
    _write(root / "stray.jpg", b"s")

    file_cache.migrate_other_legacy_caches(root, new_root, skip=set())

    assert (new_root / "REMOVED" / "prints" / "a.gcode.3mf").read_bytes() == b"a"
    assert (new_root / "stray.jpg").read_bytes() == b"s"
    assert not root.exists()
    assert root.parent.exists()  # www/media is left for the user


def test_migrate_other_skips_printers_being_set_up(tmp_path):
    root = file_cache.legacy_cache_root(str(tmp_path / "config"))
    new_root = tmp_path / "media" / "ha-bambulab"
    _write(root / SERIAL / "prints" / "mine.3mf", b"mine")
    _write(root / "OTHER" / "prints" / "b.3mf", b"b")

    file_cache.migrate_other_legacy_caches(root, new_root, skip={SERIAL})

    assert (root / SERIAL / "prints" / "mine.3mf").exists()
    assert not (new_root / SERIAL).exists()
    assert (new_root / "OTHER" / "prints" / "b.3mf").read_bytes() == b"b"
    assert not (root / "OTHER").exists()


def test_migrate_other_drops_stray_file_already_at_destination(tmp_path):
    root = file_cache.legacy_cache_root(str(tmp_path / "config"))
    new_root = tmp_path / "media" / "ha-bambulab"
    _write(root / "stray.jpg", b"old")
    _write(new_root / "stray.jpg", b"new")

    file_cache.migrate_other_legacy_caches(root, new_root, skip=set())

    assert (new_root / "stray.jpg").read_bytes() == b"new"
    assert not root.exists()


def test_migrate_other_is_a_no_op_without_legacy_folder(tmp_path):
    new_root = tmp_path / "media" / "ha-bambulab"

    file_cache.migrate_other_legacy_caches(
        tmp_path / "www" / "media" / "ha-bambulab", new_root, skip=set()
    )

    assert not new_root.exists()
