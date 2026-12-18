"""An unpaired HA frame, using only the options UI and a local Synology fixture."""
import asyncio
import os
from pathlib import Path

from aiohttp import web
from homeassistant import bootstrap, loader
from homeassistant.components.image import async_get_image
from homeassistant.core import HomeAssistant

from albums_ha_smoke import (
    FakeSynology, JANUARY, PASSWORD, SHARE_URL, SHARE_URL2, Share, check, jpeg, wait_for,
)

IMAGE = 'image.domosenso_photos_frame'
PRIVATE = os.getenv('PHOTOS_PRIVATE') == '1'


async def main():
    fake = FakeSynology()
    winter = Share('TestShare1', PASSWORD, 'Winter', JANUARY)
    winter.add(1, 'lake.jpg', jpeg((20, 100, 220)))
    spring = Share('TestShare2', PASSWORD, 'Spring', JANUARY)
    spring.add(1, 'garden.jpg', jpeg((220, 30, 40)))
    fake.shares = {s.passphrase: s for s in (winter, spring)}
    server = web.Application()
    server.router.add_route('*', '/photo/mo/sharing/webapi/entry.cgi', fake.handle)
    runner = web.AppRunner(server)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', 0).start()
    hass = HomeAssistant('/config')
    loader.async_setup(hass)
    try:
        await bootstrap.async_from_config_dict({}, hass)
        root = Path(hass.config.path('.storage/domosenso-photos-media' if PRIVATE else 'albums'))
        root.mkdir(parents=True, exist_ok=True)
        flow = await hass.config_entries.flow.async_init('domosenso_photos', context={'source': 'user'})
        flow = await hass.config_entries.flow.async_configure(flow['flow_id'], {'next_step_id': 'albums'})
        result = await hass.config_entries.flow.async_configure(flow['flow_id'], {'photo_dir': str(root)})
        entry = result['result']
        await hass.async_block_till_done()

        async def submit(step, data):
            options = hass.config_entries.options
            menu = await options.async_init(entry.entry_id)
            form = await options.async_configure(menu['flow_id'], {'next_step_id': step})
            if step == 'settings':
                check('show_manual_albums' in form['data_schema'].schema, 'missing manual slideshow setting')
            done = await options.async_configure(form['flow_id'], data)
            check(done['type'] == 'create_entry', f'{step} failed: {done.get("errors")}')
            await hass.async_block_till_done()

        def albums():
            return hass.states.get('sensor.domosenso_photos_albums').attributes['albums']

        def hidden():
            state = hass.states.get(IMAGE)
            return state is None or state.state == 'unavailable'

        async def current():
            return (await async_get_image(hass, IMAGE)).content

        settings = {'interval_min': 60, 'max_edge': 2560, 'quality': 85, 'free_floor_gb': 0.1,
                    'host_map': f'http://photos.invalid -> http://127.0.0.1:{runner.addresses[0][1]}'}
        await submit('settings', settings)
        await submit('add_album', {'url': SHARE_URL, 'password': PASSWORD})
        first, = albums()
        check(hidden(), 'an existing album became visible without opt-in')
        unrelated = root / first['path'] / 'untracked.jpg'
        unrelated.write_bytes(jpeg((55, 55, 55)))
        await submit('settings', {**settings, 'show_manual_albums': True})
        check(not hidden(), 'the existing password-protected album did not reach the frame')
        lake = next((root / first['path']).glob('lake*.jpg')).read_bytes()
        check(await current() == lake, 'frame returned an unmanaged file')
        await submit('add_album', {'url': SHARE_URL2, 'password': PASSWORD, 'path': 'Trips/Garden'})
        spring.add(2, 'flowers.jpg', jpeg((110, 33, 20)))
        await submit('sync_now', {})
        await wait_for(lambda: sum(a['photos'] for a in albums()) == 3, 'resync missed the new photo')
        spring.remove(1)
        await submit('sync_now', {})
        await wait_for(lambda: sum(a['photos'] for a in albums()) == 2, 'resync missed the removal')
        garden = next((root / 'Trips/Garden').glob('flowers*.jpg')).read_bytes()
        check(lake != garden, 'fixture images must differ')
        await runner.cleanup()
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        check(len(albums()) == 2 and not hidden(), 'offline reload lost albums')
        seen = {await current()}
        start = hass.states.get(IMAGE).state
        await wait_for(lambda: hass.states.get(IMAGE).state != start, 'no timed rotation', timeout=25)
        seen.add(await current())
        check(seen == {lake, garden}, 'the slideshow did not rotate through both managed albums')
        await submit('remove_album', {'album_id': first['id']})
        check(await current() == garden and unrelated.is_file(), 'removal left stale or deleted unrelated media')
        await submit('settings', {**settings, 'show_manual_albums': False})
        check(hidden() and len(albums()) == 1, 'turning off the slideshow did not preserve the album')
        check(not Path(hass.config.path('.storage/domosenso_photos.portal')).exists(), 'portal identity created')
        check(not Path(hass.config.path('www')).exists(), 'copied media to www')
        print('manual HA slideshow passed', 'private' if PRIVATE else 'ordinary')
    finally:
        await hass.async_stop(force=True)
        await runner.cleanup()


if __name__ == '__main__':
    asyncio.run(main())
