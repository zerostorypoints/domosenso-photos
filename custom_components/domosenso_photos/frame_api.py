"""Versioned in-process facade for other integrations (the paired Frame bridge).

No homeassistant imports. The album password is only handed to ShareClient: it never reaches a
URL, a log line, an exception text or a return value.
"""
from __future__ import annotations

import asyncio

from .album_plan import AlbumError
from .album_share import AuthFailed, ShareClient, ShareError, Unreachable, api_base, parse_share_url, same_link
from .remote_import import PreparedImport, approved_link

CHECK_TIMEOUT_S = 10


class FrameApi:
    version = 1

    def __init__(self, manager):
        self._manager = manager
        self._tasks: set[asyncio.Task] = set()
        self._remote_jobs: dict[str, asyncio.Task] = {}

    def albums(self) -> list[dict]:
        return self._manager.public_list()

    def _open(self):
        """The manager; AlbumError('photos_unavailable') while the integration unloads (nothing is saved then)."""
        if self._manager.closing:
            raise AlbumError('photos_unavailable')
        return self._manager

    async def check(self, url: str, password: str | None) -> str:
        """The album name when the link opens with this password; AlbumError(code) otherwise."""
        m = self._open()
        try:
            link = parse_share_url(str(url).strip())
        except ValueError:
            raise AlbumError('invalid_link') from None
        if any(same_link(rec['url'], link) for rec in m.albums.values()):
            raise AlbumError('already_added')
        client = ShareClient(m._transport, api_base(link, m.host_map), link.passphrase, password or None)
        try:
            async with asyncio.timeout(CHECK_TIMEOUT_S):
                await client.login()
                return (await client.album()).name
        except AuthFailed:
            raise AlbumError('wrong_password') from None
        except (Unreachable, ShareError, TimeoutError, LookupError, TypeError):  # the last two: a reply of another shape
            raise AlbumError('unreachable') from None

    async def add(self, url: str, password: str | None) -> dict:
        """Save the album and start its first sync in the background."""
        rec = await self._open().add_background(url, password or None)
        return {'id': rec['id'], 'name': rec.get('name')}

    def has_private_storage(self) -> bool:
        manager = self._open()
        return manager.private_storage

    def private_paths(self) -> list[str]:
        manager = self._open()
        if not self.has_private_storage():
            return []
        return [album['path'] for album in manager.albums.values() if album.get('path')]

    def remote(self, job_id: str, album_id: str, action: str, url: str, password: str | None,
               commit_by: int | None = None) -> dict:
        manager = self._open()
        existing = manager.albums.get(album_id)
        if existing and existing.get('remote_job_id') == job_id:
            return {'status': 'ready'}
        task = self._remote_jobs.get(job_id)
        if task and not task.cancelled():
            if not task.done():
                return {'status': 'syncing'}
            preparation = task.result()
            if not isinstance(preparation, PreparedImport):
                return preparation
            if commit_by is None:
                return {'status': 'prepared'}
            self._remote_jobs[job_id] = manager.start_remote_commit(preparation, commit_by)
            return {'status': 'syncing'}
        if commit_by is not None:
            return {'status': 'syncing'}
        if not self.has_private_storage():
            raise AlbumError('private_storage_required')
        link = approved_link(url, manager.host_map)
        if action == 'replace' and existing is None:
            raise AlbumError('unknown_album')
        if (action == 'add' and existing is not None) or any(
            rid != album_id and same_link(record['url'], link) for rid, record in manager.albums.items()
        ):
            raise AlbumError('already_added')
        if any(not previous.done() for previous in self._remote_jobs.values()):
            return {'status': 'syncing'}
        if len(self._remote_jobs) >= 64:
            self._remote_jobs.pop(next(iter(self._remote_jobs)))
        self._remote_jobs[job_id] = manager.start_remote_import(job_id, album_id, action, url, password)
        return {'status': 'syncing'}

    async def remove(self, album_id: str) -> str:
        m = self._open()
        if album_id not in m.albums:
            raise AlbumError('unknown_album')
        return 'removed' if await m.remove(album_id) is None else 'busy'

    async def sync(self, album_id: str) -> None:
        m = self._open()
        if album_id not in m.albums:
            raise AlbumError('unknown_album')
        task = asyncio.get_running_loop().create_task(m._sync_one(album_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
