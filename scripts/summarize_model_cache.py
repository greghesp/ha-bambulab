"""Summarize the size of the model cache directory by file extension.

Walks the printer's local file cache and totals the size of files matching
each known model/video/side_car extension pattern.

Usage:
    python scripts/summarize_model_cache.py [cache_dir]
"""

from __future__ import annotations

import argparse
import fnmatch
from collections import defaultdict
from pathlib import Path

DEFAULT_CACHE_DIR = "~/.homeassistant/media/ha-bambulab"

EXTENSIONS = (
    "*.3mf",
    "*.model",
    "*.manifest",
    "*.pick*.png",
    "*.md5",
    "*.json",
    "*.plate*.png",
    "*.project_settings.config",
    "*.slice_info.config",
    "*.gcode",
)


def summarize(cache_dir: Path) -> dict[str, tuple[int, int]]:
    """Return {extension: (file_count, total_bytes)} for files under cache_dir."""
    totals: dict[str, tuple[int, int]] = defaultdict(lambda: (0, 0))
    for path in cache_dir.rglob("*"):
        if not path.is_file():
            continue
        for pattern in EXTENSIONS:
            if fnmatch.fnmatch(path.name, pattern):
                count, size = totals[pattern]
                totals[pattern] = (count + 1, size + path.stat().st_size)
                break
    return dict(totals)


def human_size(num_bytes: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if num_bytes < 1024 or unit == "TiB":
            return f"{num_bytes:.1f} {unit}" if unit != "B" else f"{num_bytes} B"
        num_bytes /= 1024
    return f"{num_bytes:.1f} TiB"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "cache_dir",
        nargs="?",
        default=DEFAULT_CACHE_DIR,
        help=f"cache directory to summarize (default: {DEFAULT_CACHE_DIR})",
    )
    args = parser.parse_args()

    cache_dir = Path(args.cache_dir).expanduser()
    if not cache_dir.is_dir():
        parser.error(f"not a directory: {cache_dir}")

    totals = summarize(cache_dir)
    if not totals:
        print(f"No matching files under {cache_dir}")
        return

    print(f"Cache summary for {cache_dir}\n")
    print(f"{'Extension':<28}{'Files':>8}{'Size':>12}")
    print("-" * 48)
    grand_count = 0
    grand_size = 0
    for pattern in EXTENSIONS:
        if pattern not in totals:
            continue
        count, size = totals[pattern]
        grand_count += count
        grand_size += size
        print(f"{pattern:<28}{count:>8}{human_size(size):>12}")
    print("-" * 48)
    print(f"{'Total':<28}{grand_count:>8}{human_size(grand_size):>12}")


if __name__ == "__main__":
    main()
