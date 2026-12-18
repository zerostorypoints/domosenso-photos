"""Offline slideshow from locally synced albums, served by the HA image integration."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import random
from homeassistant.components.image import ImageEntity
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .album_files import frame_slides
from .albums import DATA, SIGNAL
from .lightroom import KIND as LIGHTROOM, signal as lightroom_signal


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.data.get('kind') == LIGHTROOM:
        async_add_entities([LightroomFrameImage(entry.runtime_data)])
        return
    manager = hass.data[DATA]
    if manager.private_storage or manager.show_manual_albums:
        async_add_entities([FrameImage(manager)])


class FrameImage(ImageEntity):
    _attr_name = 'DomoSenso Photos Frame'
    _attr_unique_id = 'domosenso_photos_frame'
    _attr_should_poll = False
    _attr_content_type = 'image/jpeg'

    signal = SIGNAL

    def __init__(self, manager):
        super().__init__(manager.hass, verify_ssl=True)
        self.manager = manager
        self.files = []
        self.current = None
        self.lock = asyncio.Lock()

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, self.signal, self.refresh))
        self.async_on_remove(async_track_time_interval(self.hass, self.advance, timedelta(seconds=20)))
        await self.refresh()

    async def load_slides(self):
        manager = self.manager
        return await self.hass.async_add_executor_job(
            frame_slides, manager.photo_dir, list(manager.albums.values()),
            manager.private_storage, manager.show_manual_albums,
        )

    async def refresh(self):
        async with self.lock:
            self.files = await self.load_slides()
            random.shuffle(self.files)
            if self.current not in self.files:
                await self.advance(None)

    async def advance(self, now):
        if self.files:
            self.files.append(self.files.pop(0))
            self.current = self.files[0]
        else:
            self.current = None
        self._attr_available = self.current is not None
        self._attr_image_last_updated = dt_util.utcnow()
        self.async_write_ha_state()

    def image(self):
        path = self.current
        if path and not path.is_symlink() and path.resolve().is_relative_to(self.manager.photo_dir.resolve()):
            try:
                return path.read_bytes()
            except OSError:
                return None
        return None


class LightroomFrameImage(FrameImage):
    """One locally enabled image per Adobe account, independent of Synology and the portal."""

    _attr_name = 'DomoSenso Photos Lightroom Frame'
    _attr_entity_registry_enabled_default = False

    def __init__(self, manager):
        super().__init__(manager)
        self._attr_unique_id = f'{manager.entry.entry_id}_lightroom_frame'
        self.signal = lightroom_signal(manager.entry.entry_id)

    async def refresh(self):
        # The sensor also announces progress. Index the local library once the sync unlocks.
        if not self.manager.lock.locked():
            await super().refresh()

    async def load_slides(self):
        return await self.hass.async_add_executor_job(self.manager.slides)
