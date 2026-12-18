"""Optional portal link for the private HA photo directory."""
from __future__ import annotations

import asyncio
import json
import logging
import re

import aiohttp
from homeassistant.helpers.storage import Store

from . import portal
from .album_plan import AlbumError
from .album_share import api_base, parse_share_url
from .remote_import import approved_link

_LOGGER = logging.getLogger(__name__)
KEY = 'domosenso_photos.portal'


class Receiver:
    def __init__(self, manager):
        self.manager = manager
        self.store = Store(manager.hass, 1, KEY, private=True, atomic_writes=True)
        self.identity = None
        self.lock = asyncio.Lock()
        self.state = 'disconnected'

    async def post(self, url, body):
        async with self.manager.session.post(url, json=body, allow_redirects=False,
                                             timeout=aiohttp.ClientTimeout(total=30)) as response:
            if response.status == 401 and url == portal.API:
                raise AlbumError('unpaired')
            if response.status != 200:
                raise AlbumError('unreachable')
            return json.loads(await response.read())

    async def pair(self, code, origin):
        if not self.manager.private_storage or not re.fullmatch('[a-zA-Z0-9_-]{24}', code):
            raise AlbumError('invalid_request')
        async with self.lock:
            if self.identity:
                raise AlbumError('already_paired')
            identity = await self.store.async_load()
            if not identity or identity.get('origin') != origin:
                identity = await self.manager._run_blocking(lambda: portal.new_identity(origin))
                # A lost reply can be recovered by repeating the claim with the same key.
                await self.store.async_save(identity)
            await self.post(portal.API, dict(kind='claim', code=code, token=identity['token'],
                                             publicKey=identity['publicKey']))
            identity['paired'] = True
            await self.store.async_save(identity)
            self.identity = identity
            self.state = 'connected'

    async def load(self):
        if self.manager.private_storage:
            saved = await self.store.async_load()
            if saved and saved.get('paired'):
                self.identity = saved
                self.state = 'connecting'

    async def send(self, kind, **data):
        return await self.post(portal.API, dict(kind=kind, token=self.identity['token'], **data))

    async def run(self):
        from homeassistant.helpers.dispatcher import async_dispatcher_send
        from .albums import SIGNAL
        delay = 30
        while not self.manager.closing:
            previous = self.state
            if self.identity:
                try:
                    await portal.receive(self.manager, self.identity, self.send)
                    self.state = 'connected'
                    delay = 30
                except AlbumError as exc:
                    if exc.code == 'unpaired':
                        self.identity = None
                        self.state = 'disconnected'
                        await self.store.async_remove()
                    else:
                        self.state = 'retrying'
                except Exception as exc:
                    _LOGGER.debug('Portal sync paused (%s)', type(exc).__name__)
                    self.state = 'retrying'
                if self.state == 'retrying':
                    delay = min(300, delay * 2)
                if previous != self.state:
                    async_dispatcher_send(self.manager.hass, SIGNAL)
            await asyncio.sleep(delay)

    async def base(self, record):
        if origin := record.get('portal_origin'):
            url = portal.approved_url(origin, record['url'])
            return await portal.source_base(url, self.post)
        link = (approved_link(record['url'], self.manager.host_map) if record.get('remote_job_id')
                else parse_share_url(record['url']))
        return api_base(link, self.manager.host_map)
