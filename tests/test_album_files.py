import os

import importlib
import types
from pathlib import Path
import sys

pkg = types.ModuleType('album_files_pkg')
pkg.__path__ = [str(Path(__file__).parents[1] / 'custom_components/domosenso_photos')]
sys.modules[pkg.__name__] = pkg
album_files = importlib.import_module('album_files_pkg.album_files')

KEYS = {'album_id', 'remote_album_id', 'source_host', 'version', 'items', 'last_sync'}


def test_write_photo_atomic(tmp_path):
    album_files.write_photo(tmp_path, 'a_1.jpg', b'data', 1_700_000_000)
    assert [p.name for p in tmp_path.iterdir()] == ['a_1.jpg']
    assert (tmp_path / 'a_1.jpg').read_bytes() == b'data'
    assert int(os.stat(tmp_path / 'a_1.jpg').st_mtime) == 1_700_000_000


def test_remove_photo_missing_is_fine(tmp_path):
    album_files.write_photo(tmp_path, 'a.jpg', b'x', 1)
    album_files.remove_photo(tmp_path, 'a.jpg')
    album_files.remove_photo(tmp_path, 'a.jpg')
    assert list(tmp_path.iterdir()) == []


def test_marker_roundtrip_has_no_secret_keys(tmp_path):
    marker = dict.fromkeys(KEYS, 'x') | {'items': {'1': 'a_1.jpg'}, 'version': 3}
    album_files.write_marker(tmp_path, marker)
    assert album_files.read_marker(tmp_path) == marker
    assert set(album_files.read_marker(tmp_path)) == KEYS
    assert [p.name for p in tmp_path.iterdir()] == ['.sync.json']


def test_read_marker_missing_unreadable_or_non_dict(tmp_path):
    assert album_files.read_marker(tmp_path) is None
    (tmp_path / '.sync.json').write_text('{bad')
    assert album_files.read_marker(tmp_path) is None
    (tmp_path / '.sync.json').write_text('[1]')
    assert album_files.read_marker(tmp_path) is None


def test_free_bytes(tmp_path):
    assert album_files.free_bytes(tmp_path) > 0


def test_failed_replace_leaves_no_temp_files(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError('disk')
    monkeypatch.setattr(album_files.os, 'replace', boom)
    for call in (lambda: album_files.write_photo(tmp_path, 'a.jpg', b'x', 1),
                 lambda: album_files.write_marker(tmp_path, {'a': 1})):
        try:
            call()
        except OSError:
            pass
        else:
            raise AssertionError('expected OSError')
    assert list(tmp_path.iterdir()) == []


def test_private_rotation_excludes_staging_and_unknown_files(tmp_path):
    root = tmp_path / '.remote-albums' / 'album-id'
    root.mkdir(parents=True)
    (root / 'one.jpg').write_bytes(b'photo')
    album_files.write_marker(root, {'album_id': 'album-id', 'items': {'1': 'one.jpg', '2': '../other.jpg'}})
    (root / 'untracked.jpg').write_bytes(b'not managed')
    (root.parent / 'other.jpg').write_bytes(b'secret')
    assert album_files.slides(tmp_path, []) == []
    assert album_files.slides(tmp_path, [('album-id', '.remote-albums/album-id')]) == [root / 'one.jpg']
    assert album_files.slides(tmp_path, [('wrong', '.remote-albums/album-id')]) == []


def test_frame_sources_are_independent_and_skip_pending_albums(tmp_path):
    manual = {'id': 'a', 'path': '2026/01/Walk'}
    remote = {'id': 'b', 'path': '.remote-albums/first', 'remote_job_id': 'first'}
    pending = {'id': 'c', 'path': None}
    albums = [manual, remote, pending]
    for album in (manual, remote):
        folder = tmp_path / album['path']
        folder.mkdir(parents=True)
        album_files.write_marker(folder, {'album_id': album['id'], 'items': {'1': 'photo.jpg'}})
        (folder / 'photo.jpg').write_bytes(b'photo')
        (folder / 'local-only.jpg').write_bytes(b'not in sync')

    def shown(private, manual):
        return album_files.frame_slides(tmp_path, albums, private, manual)

    walk = tmp_path / '2026/01/Walk/photo.jpg'
    first = tmp_path / '.remote-albums/first/photo.jpg'
    assert shown(False, False) == []
    assert shown(False, True) == [walk]
    assert shown(True, False) == [first]
    assert shown(True, True) == [walk, first]
