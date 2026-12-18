"""Local album files for sync and playback (no Home Assistant import)."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

MARKER = '.sync.json'


def read_marker(folder: Path) -> dict | None:
    try:
        value = json.loads((folder / MARKER).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def frame_slides(root: Path, albums: list[dict], private_storage: bool, show_manual: bool) -> list[Path]:
    """Private imports keep their existing visibility. Other albums require local opt-in."""
    selected = []
    for record in albums:
        include = private_storage if record.get('remote_job_id') else show_manual
        if include and record.get('path'):
            selected.append((record['id'], record['path']))
    return slides(root, selected)


def slides(root: Path, albums: list[tuple[str, str]]) -> list[Path]:
    result = []
    for album_id, relative in albums:
        folder = root / relative
        if not folder.resolve().is_relative_to(root.resolve()):
            continue
        marker = read_marker(folder) or {}
        if marker.get('album_id') != album_id or not isinstance(marker.get('items'), dict):
            continue
        for name in marker['items'].values():
            if isinstance(name, str) and Path(name).name == name and name.lower().endswith('.jpg'):
                photo = folder / name
                if not photo.is_symlink() and photo.is_file():
                    result.append(photo)
    return result


def write_marker(folder: Path, marker: dict) -> None:
    _replace_via_temp(folder / f'{MARKER}.tmp', folder / MARKER,
                      json.dumps(marker, ensure_ascii=False, indent=2).encode('utf-8'), None)


def write_photo(folder: Path, name: str, data: bytes, mtime: int) -> None:
    _replace_via_temp(folder / f'.partial-{name}', folder / name, data, mtime)


def _replace_via_temp(tmp: Path, target: Path, data: bytes, mtime: int | None) -> None:
    try:
        tmp.write_bytes(data)
        if mtime is not None:
            os.utime(tmp, (mtime, mtime))
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def remove_photo(folder: Path, name: str) -> None:
    (folder / name).unlink(missing_ok=True)


def free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free
