"""Portal envelope compatibility and source validation, without Home Assistant."""
import base64
import importlib
import json
import os

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from test_frame_api import AlbumError, URL

JOB = '763b84c1-7c5c-43bf-a349-57095266d60f'
ORIGIN = 'https://photos.example.org'


@pytest.fixture
def portal():
    return importlib.import_module('photos_facade_pkg.portal')


def test_envelope_is_bound_to_the_job_and_action(portal):
    identity = portal.new_identity(ORIGIN)
    key = serialization.load_der_public_key(base64.b64decode(identity['publicKey']))
    raw, iv = os.urandom(32), os.urandom(12)
    job = {'id': JOB, 'albumId': JOB, 'action': 'add'}
    data = {**job, 'url': URL, 'password': 'test-only'}
    sealed = {'key': key.encrypt(raw, padding.OAEP(padding.MGF1(hashes.SHA1()), hashes.SHA1(), None)),
              'iv': iv, 'body': AESGCM(raw).encrypt(iv, json.dumps(data).encode(), JOB.encode())}
    job['sealed'] = json.dumps({k: base64.b64encode(v).decode() for k, v in sealed.items()})
    assert portal.open_job(identity, job) == data
    for change in ({'action': 'replace'}, {'id': '../bad'}, {'albumId': '1' * 16}, {'sealed': '{}'}):
        with pytest.raises(AlbumError, match='invalid_request'):
            portal.open_job(identity, {**job, **change})


def test_quickconnect_only_contacts_the_approved_host(portal):
    origin = 'https://home-example.quickconnect.to'
    url = origin + '/mo/sharing/ABC123'
    assert portal.approved_url(origin, url.replace('https:', 'http:')) == url
    for bad in (url.replace('home-example', 'other'), url.replace('to/', 'to.evil/'),
                url.replace('/mo/', '/unexpected/mo/'), url.replace('home-', 'bad@home-')):
        with pytest.raises(AlbumError):
            portal.approved_url(origin, bad)
    with pytest.raises(AlbumError):
        portal.approved_url('http://photos.example.org', URL.replace('https:', 'http:'))


def test_relay_follows_only_synology_and_uses_tls(portal):
    import asyncio
    async def exercise():
        async def reply(endpoint, data):
            assert endpoint in ('https://global.quickconnect.to/Serv.php', 'https://eu1.quickconnect.to/Serv.php')
            return [{'errno': 0, 'env': {'control_host': 'eu1.quickconnect.to', 'relay_region': 'de3'}}]
        link = 'https://family.quickconnect.to/mo/sharing/ABC'
        assert await portal.source_base(link, reply) == 'https://family.de3.quickconnect.to'
        async def bad(endpoint, data):
            return [{'errno': 0, 'env': {'control_host': 'untrusted.invalid'}}]
        with pytest.raises(AlbumError):
            await portal.source_base(link, bad)
    asyncio.run(exercise())


def test_replay_after_lost_receipt_preserves_current_album(portal):
    import asyncio
    from types import SimpleNamespace
    async def exercise():
        events = []
        async def send(kind, **kwargs):
            events.append((kind, kwargs))
            if kind == 'poll':
                return {'job': {'id': JOB, 'albumId': JOB, 'action': 'add', 'sealed': 'unused'}}
            return {'ok': True}
        manager = SimpleNamespace(albums={
            JOB: {'remote_job_id': JOB, 'portal_origin': ORIGIN},
            'manual': {'name': 'Private local album'},
            'other': {'remote_job_id': 'local-frame-import'},
        })
        await portal.receive(manager, {}, send)
        assert events == [('poll', {'albumIds': [JOB]}), ('report', {'id': JOB, 'status': 'ready'})]
    asyncio.run(exercise())


def test_month_suggestion_uses_local_time_and_keeps_assignment(portal):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    tz = ZoneInfo('Europe/Warsaw')
    first = datetime(2024, 6, 30, 22, 20, tzinfo=timezone.utc).timestamp()
    hint = portal.suggest([first, first, first - 86400], tz)
    assert hint == {'suggested': '2024-07', 'matches': 2}
    assert portal.suggest([first, first - 86400], tz)['suggested'] == 'multi'
    assert portal.suggest([], tz)['suggested'] == 'multi'
    rec = dict(id=JOB, name='Example', photos=3, url=URL, password='private', **hint)
    portal.assign(rec, {'title': 'Summer', 'period': '2022-08', 'auto': False})
    rec.update(portal.suggest([first]*4, tz))
    result = portal.summary(rec)
    assert result['period'] == '2022-08' and result['title'] == 'Summer' and result['auto'] is False
    assert 'password' not in result and 'url' not in result
    for invalid in ['2026-13', '1999-00', '../', '']:
        with pytest.raises(AlbumError):
            portal.assign(rec, {'title':'Test', 'period':invalid, 'auto':True})


def test_library_reports_source_without_confusing_decode_with_permissions(portal):
    rec = dict(id=JOB, name='Example', photos=3, url=URL, password='private', mode='originals')
    assert portal.summary(rec)['source'] == 'originals'
    assert portal.summary(dict(rec, mode='thumbnails'))['source'] == 'thumbnails'
    assert portal.summary(dict(rec, heic='thumbnails'))['source'] == 'fallback'
