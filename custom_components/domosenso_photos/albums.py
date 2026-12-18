"""DomoSenso Photos config entry: album registry, timer, transport, services and repair issues."""
from __future__ import annotations

import asyncio
import importlib
import logging
import re
import secrets
import time
from datetime import timedelta
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import aiohttp
import voluptuous as vol
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.requirements import async_process_requirements
from homeassistant.util import dt as dt_util

from . import portal
from .album_layout import sanitize_name
from .album_plan import AlbumError
from .album_share import ShareClient, parse_share_url, same_link
from .album_sync import AlbumRecord, SyncOptions, remove_album, sync_album
from .frame_api import FrameApi
from .receiver import Receiver, KEY as PORTAL_KEY
from .remote_import import (PreparedImport, is_private_root, pending_record, revision,
                            stale_stages)
from .transport import make_transport

_LOGGER = logging.getLogger(__name__)
DOMAIN = 'domosenso_photos'
DATA = 'domosenso_photos_albums'
SIGNAL = 'domosenso_photos_albums_updated'
STORE_KEY = 'domosenso_photos.albums'
PLATFORMS = ['sensor', 'image']
SERVICES = ('album_add', 'album_remove', 'album_sync')
DEFAULT_PHOTO_DIR = '/config/www/ramka'
DEFAULTS = {'interval_min': 60, 'max_edge': 2560, 'quality': 85, 'free_floor': 1_000_000_000, 'host_map': []}
# Installed at entry setup, not from the manifest: a missing wheel or no network must not fail the
# entry. Until it is importable, HEIC items use the share's thumbnail.
HEIF_REQUIREMENT = 'pillow-heif==1.8.1'
UNLOAD_WAIT_S = 30
STARTUP_DELAY_S = 60
FLOW_ERRORS = {'auth_failed': 'wrong_password', 'unreachable': 'unreachable'}
FLOW_ACCEPTED = ('ok', 'awaiting_confirmation')


def parse_host_map(text: str) -> list[dict[str, str]]:
    """Lines `from -> to`, each side an origin only; raises ValueError otherwise."""
    entries = []
    for line in (text or '').splitlines():
        if not line.strip():
            continue
        left, arrow, right = line.partition('->')
        if not arrow:
            raise ValueError(line)
        entries.append({'from': _origin(left), 'to': _origin(right)})
    return entries


def format_host_map(entries: list[dict[str, str]]) -> str:
    return '\n'.join(f"{e['from']} -> {e['to']}" for e in entries)


def _origin(text: str) -> str:
    text = text.strip()
    parts = urlsplit(text)
    if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.path or '?' in text
            or '#' in text or '@' in parts.netloc or parts.netloc.endswith(':')):
        raise ValueError(text)
    parts.port  # raises ValueError for a bad port
    return f'{parts.scheme}://{parts.netloc.lower()}'


def _clean_path(path: str | None) -> str | None:
    return (path or '').strip().strip('/') or None


def path_collides(rec: dict) -> bool:
    """The resolved path is the wanted one with a `-<n>` suffix (another folder held the name).

    Wanted is the override, else the album name under the same parent: initial_path keeps the
    YYYY/MM parent and a remote rename keeps the current parent, so only the last part differs.
    """
    path, name = rec.get('path'), rec.get('name')
    if not path:
        return False
    wanted = rec.get('path_override') or (name and str(PurePosixPath(path).with_name(sanitize_name(name))))
    return bool(wanted) and re.fullmatch(re.escape(wanted) + r'-\d+', path) is not None


class AlbumsManager:
    def __init__(self, hass, entry):
        self.hass, self.entry = hass, entry
        self.photo_dir = Path(entry.data['photo_dir'])
        self.config_dir = Path(hass.config.config_dir)
        self.private_storage = False
        opts = {**DEFAULTS, **entry.options}
        self.options = SyncOptions(max_edge=int(opts['max_edge']), quality=int(opts['quality']),
                                   free_floor=int(opts['free_floor']))
        self.interval = int(opts['interval_min'])
        self.host_map = list(opts['host_map'])
        self.store = Store(hass, 1, STORE_KEY)
        self.albums: dict[str, AlbumRecord] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.one_sync = asyncio.Semaphore(1)  # one album syncs at a time, across all albums
        self.storage_lock = asyncio.Lock()
        self.heif_install: asyncio.Task | None = None
        # Own session without a cookie jar: the client sends sharing_sid itself, and a shared jar
        # would mix sessions of albums on the same host.
        self.session = async_create_clientsession(hass, cookie_jar=aiohttp.DummyCookieJar())
        self._transport = make_transport(self.session)
        self.closing = False
        self._unsubs: list = []
        self._task: asyncio.Task | None = None
        self._running: set[asyncio.Task] = set()
        self.frame_api = FrameApi(self)
        self.receiver = Receiver(self)
        self.show_manual_albums = bool(opts.get('show_manual_albums', False))
        self.library_enabled = bool(opts.get('portal_library', False))

    async def async_load(self) -> None:
        self.private_storage = await self._run_blocking(lambda: is_private_root(self.photo_dir, self.config_dir))
        await self.receiver.load()
        data = await self.store.async_load() or {}
        self.albums = {rec['id']: rec for rec in data.get('albums', [])}
        for rec in self.albums.values():
            if rec.get('status') == 'syncing':  # HA stopped mid-sync; the startup sync settles it
                rec.update(status='error', error='interrupted')
            self._issues(rec)
        if self.library_enabled and self.private_storage:
            changed = False
            for rec in self.albums.values():
                if rec.get('portal_origin') and 'period' not in rec:
                    await self._hint(rec)
                    changed = True
            if changed:
                await self._save()

    async def _hint(self, rec):
        try:
            hint = await self._run_blocking(lambda: portal.cached_hint(
                self.photo_dir, rec, dt_util.get_default_time_zone()))
        except OSError:
            return
        rec.update(hint)
        rec.setdefault('period', hint['suggested'])

    async def edit_library(self, album_id, settings, commit_by):
        lock = self._lock(album_id)
        if lock.locked():
            raise AlbumError('album_busy')
        async with lock, self.storage_lock:
            record = self.albums.get(album_id)
            if not self.library_enabled or not record or not record.get('portal_origin'):
                raise AlbumError('unknown_album')
            if self.closing or not 0 < commit_by - int(time.time() * 1000) <= 20000:
                raise AlbumError('album_busy')
            updated = record.copy()
            portal.assign(updated, settings)
            await self.store.async_save({'albums': list({**self.albums, album_id: updated}.values())})
            self.albums[album_id] = updated
        async_dispatcher_send(self.hass, SIGNAL)

    def start(self) -> None:
        if self.private_storage:
            self._running.add(self.entry.async_create_background_task(
                self.hass, self.receiver.run(), 'domosenso_photos portal'))
        self._unsubs = [
            async_call_later(self.hass, STARTUP_DELAY_S, self._tick),
            async_track_time_interval(self.hass, self._tick, timedelta(minutes=self.interval),
                                      name='domosenso_photos albums', cancel_on_shutdown=True)]

    async def async_close(self) -> None:
        """Stop timers, cancel every running sync and wait for it (bounded); nothing is saved after.

        Photo and marker writes are atomic and already running executor jobs finish their file.
        """
        self.closing = True
        for unsub in self._unsubs:
            unsub()
        tasks = [t for t in (self._task, *self._running) if t and not t.done()]
        for task in tasks:
            task.cancel()
        try:
            async with asyncio.timeout(UNLOAD_WAIT_S):
                await asyncio.gather(*tasks, return_exceptions=True)
                while any(lk.locked() for lk in self.locks.values()):
                    await asyncio.sleep(0.2)
        except TimeoutError:
            _LOGGER.warning('Album sync still running after %s s', UNLOAD_WAIT_S)
        # The session was created during entry setup, so HA detaches it when the entry unloads.

    def public(self, rec: AlbumRecord) -> dict:
        lock = self.locks.get(rec['id'])
        return {'id': rec['id'], 'name': rec.get('name'), 'path': rec.get('path'), 'photos': rec.get('photos', 0),
                'last_sync': rec.get('last_sync'),
                **({'library': portal.summary(rec)} if rec.get('period') else {}),
                'status': 'syncing' if lock and lock.locked() else rec.get('status'),
                'error': rec.get('error'), 'mode': rec.get('mode'), 'heic': rec.get('heic'),
                'skipped_count': len(rec.get('skipped') or [])}

    def public_list(self) -> list[dict]:
        return [self.public(rec) for rec in self.albums.values()]

    async def _create(self, url: str, password: str | None, path: str | None) -> tuple[str, AlbumRecord]:
        url = str(url).strip()
        try:
            link = parse_share_url(url)
        except ValueError as err:
            raise AlbumError('invalid_link') from err
        if any(same_link(rec['url'], link) for rec in self.albums.values()):
            raise AlbumError('already_added')
        rid = secrets.token_hex(8)
        self.albums[rid] = AlbumRecord(
            id=rid, url=url, password=password or None, path_override=_clean_path(path), path=None,
            remote_album_id=None, name=None, version=None, last_sync=None, last_full_list=None,
            status='syncing', error=None, mode=None, heic=None, photos=0, skipped=[], skipped_at=None)
        await self._save()
        return rid, self.albums[rid]

    async def add(self, url: str, password: str | None = None, path: str | None = None) -> AlbumRecord:
        """Create, save and sync once; the record is kept whatever the first sync returns."""
        rid, rec = await self._create(url, password, path)
        return await self._sync_one(rid) or rec

    async def add_background(self, url: str, password: str | None = None, path: str | None = None) -> AlbumRecord:
        """Create and save; the first sync runs as a tracked task and is not awaited."""
        rid, rec = await self._create(url, password, path)
        task = self.hass.async_create_task(self._sync_one(rid), 'domosenso_photos first album sync')
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return rec

    def _start_remote_task(self, operation):
        task = self.hass.async_create_task(operation, 'domosenso_photos remote album')
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return task

    def start_remote_import(self, job_id, album_id, action, url, password):
        return self._start_remote_task(self._prepare_remote_import(job_id, album_id, action, url, password))

    def start_remote_commit(self, prepared, commit_by):
        return self._start_remote_task(self._commit_remote_import(prepared, commit_by))

    async def _prepare_remote_import(self, job_id, album_id, action, url, password):
        candidate = pending_record(album_id, job_id, url, password)
        lock = self._lock(album_id)
        if lock.locked():
            return {'status': 'failed', 'code': 'album_busy'}
        async with lock, self.one_sync:
            previous = self.albums.get(album_id)
            if (action == 'replace') != (previous is not None):
                return {'status': 'failed', 'code': 'unknown_album' if action == 'replace' else 'already_added'}
            try:
                link = parse_share_url(url)
                if any(rid != album_id and same_link(rec['url'], link) for rid, rec in self.albums.items()):
                    return {'status': 'failed', 'code': 'already_added'}
                if self.receiver.identity:
                    candidate['portal_origin'] = self.receiver.identity['origin']
                client = ShareClient(self._transport, await self.receiver.base(candidate), link.passphrase, password)
                result = await sync_album(
                    candidate, client, self.photo_dir, self.options, dt_util.get_default_time_zone(),
                    int(time.time()), self._run_blocking,
                )
                candidate = result.record
                if candidate['status'] == 'ok' and candidate['photos'] and not candidate.get('skipped'):
                    if self.library_enabled and candidate.get('portal_origin'):
                        if previous:
                            for key in ('period', 'title', 'auto'):
                                if key in previous:
                                    candidate[key] = previous[key]
                        await self._hint(candidate)
                    return PreparedImport(candidate, revision(previous))
                _LOGGER.warning('Remote import incomplete status=%s error=%s saved=%d skipped=%d',
                                candidate['status'], candidate.get('error'), candidate['photos'],
                                len(candidate.get('skipped', [])))
                await remove_album(candidate, self.photo_dir, self._run_blocking)
                code = {
                    'auth_failed': 'wrong_password', 'unreachable': 'unreachable',
                    'ok': 'no_photos' if not candidate['photos'] else 'album_failed',
                }.get(candidate['status'], 'album_failed')
                return {'status': 'failed', 'code': code}
            except Exception as err:
                _LOGGER.warning('Remote album preparation failed (%s)', type(err).__name__)
                return {'status': 'failed', 'code': 'album_failed'}

    async def _commit_remote_import(self, prepared: PreparedImport, commit_by: int):
        candidate = prepared.candidate
        album_id = candidate['id']
        failed = None
        lock = self._lock(album_id)
        if lock.locked():
            return prepared
        async with lock, self.storage_lock:
            if self.closing:
                raise asyncio.CancelledError
            remaining_ms = commit_by - int(time.time() * 1000)
            if not 0 < remaining_ms <= 20000:
                return prepared
            previous = self.albums.get(album_id)
            link = parse_share_url(candidate['url'])
            if revision(previous) != prepared.previous_revision:
                failed = 'album_changed'
            elif any(rid != album_id and same_link(rec['url'], link) for rid, rec in self.albums.items()):
                failed = 'already_added'
            else:
                updated = {**self.albums, album_id: candidate}
                try:
                    await self.store.async_save({'albums': list(updated.values())})
                except Exception as err:
                    _LOGGER.warning('Remote album commit failed (%s)', type(err).__name__)
                    failed = 'album_failed'
                else:
                    self.albums[album_id] = candidate

        if failed:
            await remove_album(candidate, self.photo_dir, self._run_blocking)
            return {'status': 'failed', 'code': failed}
        # The sensor reports syncing while the album lock is held.
        async_dispatcher_send(self.hass, SIGNAL)
        if previous and previous.get('path') != candidate['path']:
            try:
                await remove_album(previous, self.photo_dir, self._run_blocking)
            except OSError as err:
                _LOGGER.warning('Remote album cache cleanup failed (%s)', type(err).__name__)
        return {'status': 'ready'}

    async def remove(self, album_id: str) -> AlbumRecord | None:
        """None when removed; the record shown as syncing when its sync is running."""
        if album_id not in self.albums:
            raise AlbumError('unknown_album')
        lock = self._lock(album_id)
        if lock.locked():
            return {**self.albums[album_id], 'status': 'syncing'}
        async with lock:
            rec = self.albums[album_id]
            await remove_album(rec, self.photo_dir, self._run_blocking)
            del self.albums[album_id]
            for key in ('awaiting_confirmation', 'path_collision'):
                ir.async_delete_issue(self.hass, DOMAIN, f'album_{album_id}_{key}')
            await self._save()
        self.locks.pop(album_id, None)
        return None

    async def sync(self, album_id: str | None = None, confirm_deletions: bool = False) -> list[AlbumRecord]:
        if album_id is not None and album_id not in self.albums:
            raise AlbumError('unknown_album')
        ids = [album_id] if album_id is not None else list(self.albums)
        # Only holds that exist now are confirmed; a hold this run creates stays.
        held = {rid for rid in ids if confirm_deletions and self.albums[rid].get('status') == 'awaiting_confirmation'}
        results = [await self._sync_one(rid, rid in held) for rid in ids]
        return [rec for rec in results if rec is not None]

    def _lock(self, album_id: str) -> asyncio.Lock:
        return self.locks.setdefault(album_id, asyncio.Lock())

    def _run_blocking(self, fn):
        return self.hass.async_add_executor_job(fn)

    async def _sync_one(self, album_id: str, confirm: bool = False) -> AlbumRecord | None:
        """Every sync runs as a tracked task, so unload can cancel it."""
        rec = self.albums.get(album_id)
        if rec is None or self.closing:
            return rec
        if self._lock(album_id).locked():
            return {**rec, 'status': 'syncing'}
        task = self.hass.async_create_task(self._sync_locked(album_id, confirm), 'domosenso_photos album sync')
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return await task

    async def _sync_locked(self, album_id: str, confirm: bool) -> AlbumRecord | None:
        lock = self._lock(album_id)
        if lock.locked():
            rec = self.albums.get(album_id)
            return {**rec, 'status': 'syncing'} if rec else None
        try:
            async with lock:
                if self.albums.get(album_id) is None:
                    return None
                async_dispatcher_send(self.hass, SIGNAL)  # shown as syncing while it waits its turn
                async with self.one_sync:
                    return await self._sync_body(album_id, confirm)
        finally:
            async_dispatcher_send(self.hass, SIGNAL)  # the lock is free: show the final status

    async def _sync_body(self, album_id: str, confirm: bool) -> AlbumRecord | None:
        rec = self.albums.get(album_id)
        if rec is None:
            return None
        try:
            link = parse_share_url(rec['url'])
            client = ShareClient(self._transport, await self.receiver.base(rec), link.passphrase,
                                 rec.get('password'))
            result = await sync_album(rec, client, self.photo_dir, self.options, dt_util.get_default_time_zone(),
                                      int(time.time()), self._run_blocking, confirm)
            rec = result.record
            if self.library_enabled and rec.get('portal_origin') and (result.changed or 'period' not in rec):
                await self._hint(rec)
        except AlbumError as err:
            rec = {**rec, 'status': 'error', 'error': err.code}
        except Exception as err:  # noqa: BLE001 - one album must not stop the others
            _LOGGER.error('Album %s sync failed unexpectedly: %s', album_id, type(err).__name__)
            rec = {**rec, 'status': 'error', 'error': 'unexpected'}
        self.albums[album_id] = rec
        self._issues(rec)
        await self._save()
        return rec

    @callback
    def _tick(self, _now) -> None:
        if not self.closing and (self._task is None or self._task.done()):
            self._task = self.entry.async_create_background_task(self.hass, self._sync_all(),
                                                                 'domosenso_photos album sync')

    async def _sync_all(self) -> None:
        if self.private_storage:
            async with self.one_sync:
                committed = {rec.get('path') for rec in self.albums.values()}
                try:
                    stale = await self._run_blocking(lambda: stale_stages(self.photo_dir, committed, int(time.time())))
                    for record in stale:
                        await remove_album(record, self.photo_dir, self._run_blocking)
                except OSError as err:
                    _LOGGER.warning('Could not sweep retired remote albums (%s)', type(err).__name__)
        for rid in list(self.albums):
            if self.closing:
                return
            if not self.albums.get(rid, {}).get('auto', True):
                continue
            lock = self.locks.get(rid)
            if lock is None or not lock.locked():
                await self._sync_one(rid)

    async def _save(self) -> None:
        if self.closing:  # a closed manager must not overwrite what its successor saves
            return
        async with self.storage_lock:
            await self.store.async_save({'albums': list(self.albums.values())})
        async_dispatcher_send(self.hass, SIGNAL)

    def _issues(self, rec: AlbumRecord) -> None:
        placeholders = {'name': rec.get('name') or rec['id'], 'path': rec.get('path') or ''}
        for key, active in (('awaiting_confirmation', rec.get('status') == 'awaiting_confirmation'),
                            ('path_collision', path_collides(rec))):
            issue_id = f"album_{rec['id']}_{key}"
            if active:
                ir.async_create_issue(self.hass, DOMAIN, issue_id, is_fixable=False,
                                      severity=ir.IssueSeverity.WARNING, translation_key=f'album_{key}',
                                      translation_placeholders=placeholders)
            else:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)


# No password field: service data is recorded in call_service events. A link with a password is
# added in the options form; in-process callers use AlbumsManager.add.
ADD_SCHEMA = vol.Schema({vol.Required('url'): cv.string, vol.Optional('path'): cv.string})
REMOVE_SCHEMA = vol.Schema({vol.Required('album_id'): cv.string})
SYNC_SCHEMA = vol.Schema({vol.Optional('album_id'): cv.string,
                          vol.Optional('confirm_deletions', default=False): cv.boolean})


def _invalid(err: AlbumError) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=err.code)


def _register_services(hass) -> None:
    async def album_add(call):
        manager = hass.data[DATA]
        try:
            rec = await manager.add(call.data['url'], None, call.data.get('path'))
        except AlbumError as err:
            raise _invalid(err) from err
        return {'album': manager.public(rec)}

    async def album_remove(call):
        manager = hass.data[DATA]
        try:
            busy = await manager.remove(call.data['album_id'])
        except AlbumError as err:
            raise _invalid(err) from err
        return {'removed': busy is None}

    async def album_sync(call):
        manager = hass.data[DATA]
        try:
            records = await manager.sync(call.data.get('album_id') or None, call.data['confirm_deletions'])
        except AlbumError as err:
            raise _invalid(err) from err
        return {'albums': [manager.public(rec) for rec in records]}

    for name, handler, schema in (('album_add', album_add, ADD_SCHEMA), ('album_remove', album_remove, REMOVE_SCHEMA),
                                  ('album_sync', album_sync, SYNC_SCHEMA)):
        async_register_admin_service(hass, DOMAIN, name, handler, schema=schema,
                                     supports_response=SupportsResponse.OPTIONAL)


async def _reload(hass, entry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def _install_heif(hass) -> None:
    """Best effort: a failure only means HEIC items keep using the share's thumbnail."""
    try:
        await async_process_requirements(hass, DOMAIN, [HEIF_REQUIREMENT], is_built_in=False)
    except Exception as err:  # noqa: BLE001 - RequirementsNotFound, pip or network errors
        _LOGGER.warning('pillow-heif could not be installed (%s); HEIC photos use the share thumbnail',
                        type(err).__name__)
    else:
        importlib.invalidate_caches()


async def async_setup_entry(hass, entry) -> bool:
    manager = AlbumsManager(hass, entry)
    await manager.async_load()
    hass.data[DATA] = manager
    _register_services(hass)
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        await _teardown(hass, manager)
        raise
    entry.async_on_unload(entry.add_update_listener(_reload))
    manager.heif_install = entry.async_create_background_task(hass, _install_heif(hass),
                                                              'domosenso_photos pillow-heif install')
    manager.start()
    return True


async def _teardown(hass, manager) -> None:
    await manager.async_close()
    for name in SERVICES:
        hass.services.async_remove(DOMAIN, name)
    hass.data.pop(DATA, None)


async def async_unload_entry(hass, entry) -> bool:
    if manager := hass.data.get(DATA):
        await manager.async_close()
    for name in SERVICES:
        hass.services.async_remove(DOMAIN, name)
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data.pop(DATA, None)
    return unloaded


async def async_remove_entry(hass, entry) -> None:
    """The registry holds passwords and passphrases; it goes with the entry. Photo folders stay."""
    await Store(hass, 1, STORE_KEY).async_remove()
    await Store(hass, 1, PORTAL_KEY).async_remove()
