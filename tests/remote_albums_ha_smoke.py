"""Fictional Synology data exercising remote add, failed replacement and safe swap in Home Assistant."""
import asyncio
import base64
import json
import os
import time
from pathlib import Path

from aiohttp import web
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant

from albums_ha_smoke import FakeSynology, JANUARY, PASSWORD, SHARE_URL, SHARE_URL2, Share, check, jpeg, tree


def sealed_import(identity, job_id, link):
    job = {'id': job_id, 'albumId': job_id, 'action': 'add'}
    payload = json.dumps({**job, 'url': link, 'password': PASSWORD}).encode()
    public = serialization.load_der_public_key(base64.b64decode(identity['publicKey']))
    key, iv = os.urandom(32), os.urandom(12)
    wrapped = public.encrypt(key, padding.OAEP(padding.MGF1(hashes.SHA1()), hashes.SHA1(), None))
    body = AESGCM(key).encrypt(iv, payload, job_id.encode())
    sealed = {k: base64.b64encode(v).decode() for k, v in [('key', wrapped), ('iv', iv), ('body', body)]}
    return {**job, 'sealed': json.dumps(sealed)}


async def main():
    fake = FakeSynology()
    old = Share('TestShare1', PASSWORD, 'First album', JANUARY)
    old.add(1, 'one.jpg', jpeg((22, 33, 44)))
    new = Share('TestShare2', PASSWORD, 'New album', JANUARY)
    # Synology album and item IDs can collide across different sources.
    new.add(1, 'one.jpg', jpeg((99, 10, 18)))
    fake.shares = {old.passphrase: old, new.passphrase: new}
    source = web.Application()
    source.router.add_route('*', '/photo/mo/sharing/webapi/entry.cgi', fake.handle)
    runner = web.AppRunner(source)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', 0).start()

    hass = HomeAssistant('/config')
    loader.async_setup(hass)
    try:
        await bootstrap.async_from_config_dict({}, hass)
        destination = Path(hass.config.path('.storage', 'domosenso-photos-media'))
        destination.mkdir(parents=True, exist_ok=True)
        flow = await hass.config_entries.flow.async_init('domosenso_photos', context={'source': 'user'})
        flow = await hass.config_entries.flow.async_configure(flow['flow_id'], {'next_step_id': 'albums'})
        result = await hass.config_entries.flow.async_configure(flow['flow_id'], {'photo_dir': str(destination)})
        entry = result['result']
        await hass.async_block_till_done()
        hass.config_entries.async_update_entry(entry, options={
            'host_map': [{'from': 'http://photos.invalid', 'to': f'http://127.0.0.1:{runner.addresses[0][1]}'}],
            'free_floor': 0,
        })
        await hass.config_entries.async_reload(entry.entry_id)
        manager = hass.data['domosenso_photos_albums']
        app = manager.frame_api
        album = '763b84c1-7c5c-43bf-a349-57095266d60f'

        async def apply(job, action, url, password, authorize=True):
            for _ in range(200):
                report = app.remote(job, album, action, url, password)
                if report['status'] == 'prepared' and authorize:
                    report = app.remote(job, album, action, url, password, commit_by=int(time.time()*1000)+10000)
                if report['status'] != 'syncing':
                    return report
                await asyncio.sleep(0.05)
            raise AssertionError('remote import did not settle')

        check(await apply(album, 'add', SHARE_URL, PASSWORD) == {'status': 'ready'}, 'add failed')
        await hass.async_block_till_done()
        check(hass.states.get('sensor.domosenso_photos_albums').attributes['albums'] == manager.public_list(),
              'album sensor stale after add')
        first_path, = app.private_paths()
        before = tree(destination / first_path)
        check(before and app.albums()[0]['name'] == 'First album', 'missing cached first album')
        failed = '6a077c43-ab88-4c54-b1d7-2f98c975c382'
        check(await apply(failed, 'replace', SHARE_URL2, 'wrong') ==
              {'status': 'failed', 'code': 'wrong_password'}, 'bad password handling')
        check(app.private_paths() == [first_path] and before == tree(destination / first_path), 'the old cache changed')
        replacement = '7a7c8c95-114b-4ea8-9030-b75a51f3877c'
        check(await apply(replacement, 'replace', SHARE_URL2, PASSWORD, authorize=False) ==
              {'status': 'prepared'}, 'replacement did not stage')
        check(app.private_paths() == [first_path], 'replacement was published without a commit')
        app.remote(replacement, album, 'replace', SHARE_URL2, PASSWORD, commit_by=1)
        check(await apply(replacement, 'replace', SHARE_URL2, PASSWORD, authorize=False) ==
              {'status': 'prepared'}, 'stale permit published or discarded the preparation')
        check(app.private_paths() == [first_path], 'stale permit changed the album')
        check(await apply(replacement, 'replace', SHARE_URL2, PASSWORD) == {'status': 'ready'}, 'replace failed')
        await hass.async_block_till_done()
        check(hass.states.get('sensor.domosenso_photos_albums').attributes['albums'] == manager.public_list(),
              'album sensor stale after replace')
        second_path, = app.private_paths()
        check(first_path != second_path and before != tree(destination / second_path), 'replacement cache did not change')
        check(app.albums()[0]['id'] == album and app.albums()[0]['name'] == 'New album', 'album identity changed')
        check(not Path(hass.config.path('www')).exists(), 'private images leaked to www')
        await hass.config_entries.async_reload(entry.entry_id)
        after_restart = hass.data['domosenso_photos_albums'].frame_api
        check(after_restart.remote(replacement, album, 'replace', SHARE_URL2, PASSWORD) ==
              {'status': 'ready'}, 'job receipt missing after reload')
        await hass.async_block_till_done()
        image = hass.states.get('image.domosenso_photos_frame')
        check(image and image.attributes.get('entity_picture', '').startswith('/api/image_proxy/'),
              'no authenticated image for the running slideshow')
        from homeassistant.components.image import async_get_image
        current = await async_get_image(hass, image.entity_id)
        check(current.content.startswith(b'\xff\xd8'), 'image endpoint did not return a JPEG')
        opts = await hass.config_entries.options.async_init(entry.entry_id)
        check('portal' in opts['menu_options'], 'no way to connect this home to the portal')
        from custom_components.domosenso_photos import portal
        from unittest.mock import AsyncMock, patch
        manager = hass.data['domosenso_photos_albums']
        check(portal.catalog(manager) == {}, 'library should be opt-in')
        manager.library_enabled = True
        identity = await hass.async_add_executor_job(portal.new_identity, 'https://photos.invalid')
        # A background receiver must never send even a test token outside this fixture.
        portal.API = f'http://127.0.0.1:{runner.addresses[0][1]}/unused'
        manager.receiver.identity = identity
        # Direct only the fictional Synology call to the test server.
        server = f'http://127.0.0.1:{runner.addresses[0][1]}/photo'
        link = SHARE_URL.replace('http:', 'https:')
        with patch.object(manager.receiver, 'base', AsyncMock(return_value=server)):
            paths = tree(destination)
            hint = await portal.preview(manager, identity, link, PASSWORD)
            check(hint['suggested'] == '2026-01' and hint['photos'] == 1, 'wrong preview date')
            check(hint.get('source') == 'originals', 'preview missed original access')
            old.no_download = True
            limited = await portal.preview(manager, identity, link, PASSWORD)
            check(limited.get('source') == 'thumbnails', 'preview missed 804')
            old.no_download = False
            check(tree(destination) == paths, 'preview wrote files')
            other = '20345678-7c5c-43bf-a349-57095266d60f'
            job = sealed_import(identity, other, link)
            reports = []

            async def send(kind, **data):
                if kind == 'poll':
                    check(data == {'albumIds': [], 'library': []}, 'unpaired album in portal poll')
                    return {'job': job}
                if kind == 'authorize':
                    check(other not in manager.albums, 'album visible before authorization')
                    return {'commitBy': int(time.time()*1000)+10000}
                check(kind == 'report', 'unexpected portal message')
                reports.append(data)
                return {}

            await portal.receive(manager, identity, send)
            check([r['status'] for r in reports] == ['syncing', 'ready'], 'sealed import failed')
            check(reports[-1]['library'][0]['period'] == '2026-01', 'missing suggested group')
            check(link not in json.dumps(reports) and 'password' not in json.dumps(reports),
                  'share credentials in portal response')
            settings = {'title':'Trip', 'period':'multi', 'auto':False}
            await manager.edit_library(other, settings, int(time.time()*1000)+10000)
            old.add(2, 'extra.jpg', jpeg((40, 40, 40)))
            await manager._sync_all()
            check(manager.albums[other]['photos'] == 1, 'paused album changed')
            await manager.sync(other)
            row, = portal.catalog(manager)['library']
            check(row['photos'] == 2 and row['title']=='Trip' and row['period']=='multi', 'album drifted')
        manager.receiver.identity = None
        local = Share('TestShare3', PASSWORD, 'Local album', JANUARY)
        local.add(1, 'local.jpg', jpeg((5, 80, 120)))
        fake.shares[local.passphrase] = local
        manual = await manager.add(SHARE_URL.replace('TestShare1', local.passphrase), PASSWORD)
        check(manual['status'] == 'ok', 'local import failed')
        check(len(portal.catalog(manager)['library']) == 1, 'manual album leaked into the portal')
        await hass.config_entries.async_reload(entry.entry_id)
        restored = hass.data['domosenso_photos_albums'].albums[other]
        check(restored['period']=='multi' and not restored['auto'], 'settings lost on reload')
        manager = hass.data['domosenso_photos_albums']
        await manager.remove(other)
        await manager.remove(album)
        await hass.async_block_till_done()
        check(hass.states.get('image.domosenso_photos_frame').state == 'unavailable',
              'a portal-only slideshow exposed a manual album')
        print('remote album HA smoke passed')
    finally:
        await hass.async_stop(force=True)
        await runner.cleanup()


if __name__ == '__main__':
    asyncio.run(main())
