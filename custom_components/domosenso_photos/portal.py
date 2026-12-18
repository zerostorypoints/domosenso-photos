"""HA-side receiver for sealed album jobs. All credentials stay out of entity state."""
from __future__ import annotations

import asyncio
import base64
from collections import Counter
from datetime import datetime
import json
import re
import secrets
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .album_files import slides
from .album_plan import AlbumError, PHOTO_TYPES
from .album_share import AuthFailed, NoDownload, ShareClient, ShareError, Unreachable, parse_share_url, same_link

API = 'https://app.domosenso.com/api/portal'
UUID = re.compile('[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
QC = re.compile(r'([a-z0-9-]+)\.quickconnect\.to')


def new_identity(origin):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    return {'token': secrets.token_hex(32), 'publicKey': base64.b64encode(public).decode(),
            'private': private.decode(), 'origin': origin}


def approved_url(origin, url):
    # Synology's mobile app can copy an HTTP link even when the relay supports HTTPS.
    if url.startswith('http://') and QC.fullmatch(urlsplit(origin).netloc):
        url = 'https://' + url[7:]
    try:
        link = parse_share_url(url)
    except ValueError:
        raise AlbumError('invalid_link') from None
    if not origin.startswith('https://') or link.origin != origin or link.base not in (origin, origin + '/photo'):
        raise AlbumError('source_not_allowed')
    return link.base + '/mo/sharing/' + link.passphrase


def open_job(identity, job):
    try:
        if (not UUID.fullmatch(job['id']) or not UUID.fullmatch(job['albumId'])
                or job['action'] not in ('add', 'replace', 'preview', 'edit')
                or job['action'] in ('add', 'preview') and job['albumId'] != job['id']
                or len(job['sealed']) > 10000):
            raise ValueError
        sealed = json.loads(job['sealed'])
        encrypted, iv, body = (base64.b64decode(sealed[k], validate=True) for k in ('key', 'iv', 'body'))
        private = serialization.load_pem_private_key(identity['private'].encode(), None)
        # Wire format of Frame portal sealAlbum(): OAEP-SHA1 wraps an AES-256-GCM key.
        key = private.decrypt(encrypted, padding.OAEP(padding.MGF1(hashes.SHA1()), hashes.SHA1(), None))
        if len(key) != 32 or len(iv) != 12:
            raise ValueError
        data = json.loads(AESGCM(key).decrypt(iv, body, job['id'].encode()))
        if (any(data[k] != job[k] for k in ('id', 'albumId', 'action'))
                or not isinstance(data['url'], str) or not isinstance(data['password'], str)):
            raise ValueError
    except (KeyError, TypeError, ValueError, InvalidTag):
        raise AlbumError('invalid_request') from None
    if job['action'] != 'edit':
        data['url'] = approved_url(identity['origin'], data['url'])
    return data


async def source_base(url, post):
    """Resolve the approved QuickConnect ID each sync, before sending any share credentials."""
    link = parse_share_url(url)
    qc = QC.fullmatch(urlsplit(link.origin).netloc)
    if not qc:
        return link.base
    alias = qc.group(1)
    host = 'global.quickconnect.to'
    for cmd in ('get_server_info', 'request_tunnel'):
        if not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)*\.quickconnect\.to', host):
            raise AlbumError('source_not_allowed')
        body = [{'version': 1, 'command': cmd, 'id': 'mainapp_https', 'serverID': alias,
                 'stop_when_error': False, 'stop_when_success': cmd == 'request_tunnel',
                 'is_gofile': False, 'path': ''}]
        reply = (await post('https://' + host + '/Serv.php', body))[0]
        if reply.get('errno') != 0:
            raise AlbumError('unreachable')
        env = reply['env']
        host = env.get('control_host', '')
    region = env.get('relay_region', '')
    if not re.fullmatch('[a-z0-9-]+', region):
        raise AlbumError('unreachable')
    return f'https://{alias}.{region}.quickconnect.to' + link.base[len(link.origin):]


def suggest(times, tz):
    counts = Counter()
    for stamp in times:
        try:
            date = datetime.fromtimestamp(stamp, tz)
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        if 1000 <= date.year <= 9999 and stamp:
            counts[date.strftime('%Y-%m')] += 1
    top = counts.most_common(2)
    if not top or (len(top) == 2 and top[0][1] == top[1][1]):
        return {'suggested': 'multi', 'matches': 0}
    return {'suggested': top[0][0], 'matches': top[0][1]}


def cached_hint(root, record, tz):
    files = slides(root, [(record['id'], record['path'])])
    return suggest([p.stat().st_mtime for p in files], tz)


def title(name):
    return re.sub(r'[\x00-\x1f\x7f]', ' ', str(name or '')).strip()[:80].strip() or 'Album'


def assign(record, settings):
    if not isinstance(settings, dict):
        raise AlbumError('invalid_request')
    name, period, auto = (settings.get(key) for key in ('title', 'period', 'auto'))
    if (not isinstance(name, str) or name != title(name) or not isinstance(auto, bool)
            or not isinstance(period, str) or not re.fullmatch(r'multi|[1-9][0-9]{3}-(0[1-9]|1[0-2])', period)):
        raise AlbumError('invalid_request')
    record.update(title=name, period=period, auto=auto)


def summary(record):
    source = record.get('mode')
    if source == 'thumbnails' and record.get('thumbnail_count', record['photos']) < record['photos']:
        source = 'mixed'
    elif source == 'originals' and record.get('decode_fallback', record.get('heic') == 'thumbnails'):
        source = 'fallback'
    return dict(source=source, id=record['id'], title=record.get('title') or title(record.get('name')),
                photos=record['photos'], auto=record.get('auto', True),
                period=record.get('period', 'multi'), suggested=record.get('suggested', 'multi'),
                matches=min(record.get('matches', 0), record['photos']))


def catalog(manager):
    if not getattr(manager, 'library_enabled', False):
        return {}
    return {'library': [summary(r) for r in manager.albums.values() if r.get('portal_origin')]}


async def preview(manager, identity, url, password):
    from homeassistant.util import dt as dt_util
    link = parse_share_url(url)
    if any(same_link(rec['url'], link) for rec in manager.albums.values()):
        raise AlbumError('already_added')
    try:
        base = await manager.receiver.base({'url': url, 'portal_origin': identity['origin']})
        client = ShareClient(manager._transport, base, link.passphrase, password)
        await client.login()
        album = await client.album()
        items = await client.items()
        if len({item.id for item in items}) != album.item_count:
            raise AlbumError('album_changed')
        photos = [item for item in items if item.type in PHOTO_TYPES]
        if not photos:
            raise AlbumError('no_photos')
        # The listing alone also works for view-only links. Probe the smallest
        # photo in memory. Only an explicit permission refusal means previews.
        sample = min(photos, key=lambda item: item.filesize)
        try:
            async with asyncio.timeout(60):
                raw = await client.original(sample)
            if not raw or (sample.filesize > 0 and len(raw) != sample.filesize):
                raise AlbumError('unreachable')
            source = 'originals'
        except NoDownload:
            source = 'thumbnails'
        times = [item.time for item in photos]
        return dict(title=title(album.name), photos=len(photos), source=source,
                    bytes=sum(item.filesize for item in photos),
                    **suggest(times, dt_util.get_default_time_zone()))
    except AuthFailed:
        raise AlbumError('wrong_password') from None
    except (ShareError, Unreachable, OSError, KeyError, TypeError, IndexError):
        raise AlbumError('unreachable') from None


async def receive(manager, identity, send):
    album_ids = [key for key, record in manager.albums.items() if record.get('portal_origin')]
    job = (await send('poll', albumIds=album_ids, **catalog(manager))).get('job')
    if not job:
        return
    job_id, album_id, action = job['id'], job['albumId'], job['action']
    if manager.albums.get(album_id, {}).get('remote_job_id') == job_id:
        await send('report', id=job_id, status='ready', **catalog(manager))
        return
    try:
        data = await manager._run_blocking(lambda: open_job(identity, job))
        if (action in ('preview', 'edit') or 'settings' in data) and not manager.library_enabled:
            raise AlbumError('invalid_request')
        await send('report', id=job_id, status='syncing')
        if action == 'preview':
            details = await preview(manager, identity, data['url'], data['password'])
            result = {'status': 'ready', 'preview': details}
        elif action == 'edit':
            permit = await send('authorize', id=job_id)
            await manager.edit_library(album_id, data.get('settings'), permit['commitBy'])
            result = {'status': 'ready'}
        else:
            settings = data.get('settings')
            if settings is not None:
                assign({}, settings)
            prepared = await manager.start_remote_import(job_id, album_id, action, data['url'], data['password'])
            if isinstance(prepared, dict):
                result = prepared
            else:
                if settings is not None:
                    assign(prepared.candidate, settings)
                permit = await send('authorize', id=job_id)
                result = await manager.start_remote_commit(prepared, permit['commitBy'])
                if not isinstance(result, dict):
                    return
    except AlbumError as err:
        result = {'status': 'failed', 'code': err.code}
    await send('report', id=job_id, **result, **catalog(manager))
