import {test} from 'node:test';
import assert from 'node:assert/strict';
import {photoUrl, timeLabels} from '../custom_components/domosenso_photos/frontend/photo-clock.mjs';

test('uses the configured home time zone and Polish date',()=>{
  const local = timeLabels(new Date('2026-12-17T23:27:00Z'), 'Europe/Warsaw','pl');
  assert.equal(local.time, '00:27');
  assert.match(local.date, /piątek.*18 grudnia/i);
});
test('only an available HA image from this origin is displayed, with a fresh revision',()=>{
  const first = {state:'1', attributes:{entity_picture:'/api/image_proxy/image.frame?token=TEST'}};
  assert.equal(photoUrl(null), null);
  assert.equal(photoUrl({...first, state:'unavailable'}), null);
  assert.equal(photoUrl({...first, attributes:{entity_picture:'//unsafe.invalid/img'}}),null);
  assert.match(photoUrl(first),/^\/api\/image_proxy\/image.frame\?token=TEST&/);
  assert.notEqual(photoUrl(first), photoUrl({...first, state:'2'}));
});
