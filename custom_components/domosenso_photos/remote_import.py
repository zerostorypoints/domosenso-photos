"""Prepare a replacement in independent storage before publishing its album record."""
from dataclasses import dataclass
from pathlib import Path
import re

from .album_plan import AlbumError
from .album_files import read_marker
from .album_share import parse_share_url
from .album_sync import AlbumRecord


def is_private_root(directory: Path, config: Path) -> bool:
    return directory.resolve() == config.resolve() / '.storage' / 'domosenso-photos-media'


def approved_link(url: str, host_map: list[dict[str, str]]):
    try:
        link = parse_share_url(url)
    except ValueError:
        raise AlbumError('invalid_link') from None
    if (link.base not in (link.origin, f'{link.origin}/photo')
            or not any(entry.get('from') == link.origin for entry in host_map)):
        raise AlbumError('source_not_allowed')
    return link


def pending_record(album_id: str, job_id: str, url: str, password: str | None) -> AlbumRecord:
    path = f'.remote-albums/{job_id}'
    return AlbumRecord(
        id=album_id, url=url, password=password or None, path_override=path, path=path,
        remote_album_id=None, name=None, version=None, last_sync=None, last_full_list=None,
        status='syncing', error=None, mode=None, heic=None, photos=0, skipped=[], skipped_at=None,
        remote_job_id=job_id,
    )


def revision(record: AlbumRecord | None) -> tuple[str, str | None, str | None] | None:
    if record is None:
        return None
    return record['url'], record.get('password'), record.get('remote_job_id')


@dataclass(frozen=True)
class PreparedImport:
    candidate: AlbumRecord
    previous_revision: tuple[str, str | None, str | None] | None


def stale_stages(root: Path, committed: set[str | None], now: int) -> list[dict]:
    staging = root / '.remote-albums'
    if staging.is_symlink() or not staging.is_dir():
        return []
    stale = []
    for stage in staging.iterdir():
        if stage.is_symlink() or not stage.is_dir() or not re.fullmatch(r'[0-9a-f-]{36}', stage.name):
            continue
        path = f'.remote-albums/{stage.name}'
        try:
            if path in committed or now - stage.stat().st_mtime < 26 * 3600:
                continue
            marker = read_marker(stage)
        except OSError:
            continue
        if marker and isinstance(marker.get('album_id'), str):
            stale.append({'id': marker['album_id'], 'path': path})
    return stale
