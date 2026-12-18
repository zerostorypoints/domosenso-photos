import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_frame_api import AlbumError, URL, frame_api

remote = __import__('importlib').import_module('photos_facade_pkg.remote_import')
JOB = '763b84c1-7c5c-43bf-a349-57095266d60f'
ALBUM = '1234567890abcdef'


def test_only_locally_approved_origin_and_private_destination(tmp_path):
    private = tmp_path / '.storage' / 'domosenso-photos-media'
    private.mkdir(parents=True)
    approved = [{'from': 'https://photos.example.org', 'to': 'https://photos.example.org'}]
    assert remote.approved_link(URL, approved).origin == 'https://photos.example.org'
    with pytest.raises(AlbumError, match='source_not_allowed'):
        remote.approved_link(URL.replace('photos.example.org', 'other.example.org'), approved)
    with pytest.raises(AlbumError, match='source_not_allowed'):
        remote.approved_link(URL.replace('/mo/', '/untrusted/mo/'), approved)
    assert remote.is_private_root(private, tmp_path)
    assert not remote.is_private_root(tmp_path / 'www', tmp_path)


def test_replacement_record_does_not_copy_previous_index_or_link(tmp_path):
    old = {'id': ALBUM, 'path': 'show/previous', 'photos': 9, 'version': 8, 'remote_album_id': 7}
    pending = remote.pending_record(ALBUM, JOB, URL, 'new password')
    assert pending['id'] == old['id']
    assert pending['path'] != old['path']
    assert pending['url'] == URL
    assert pending['photos'] == 0 and pending['version'] is None and pending['remote_album_id'] is None
    assert old['photos'] == 9


def test_retry_replays_completed_job_without_touching_importer(tmp_path):
    async def main():
        manager = SimpleNamespace(
            closing=False,
            albums={ALBUM: {'remote_job_id': JOB}},
            host_map=[],
            photo_dir=Path(tmp_path),
        )
        result = frame_api.FrameApi(manager).remote(JOB, ALBUM, 'replace', URL, None)
        assert result == {'status': 'ready'}
    asyncio.run(main())
