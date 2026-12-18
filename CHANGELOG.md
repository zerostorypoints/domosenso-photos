# Changes

## 0.3.1

- Check original download access during Synology portal previews. Report the
  source of the frame copies and distinguish download restrictions from decoding problems.
- Upgrade existing permission-limited slides during manual or automatic sync
  when sharing permissions change. Keep each old slide until its replacement is ready.

## 0.3.0

- Each Lightroom entry has an optional image entity for the bundled photo clock.
  Enable it in Home Assistant to show that account’s locally synced, filtered photos.
  Manual Synology and Lightroom playback require no DomoSenso account.
- Adobe Lightroom (cloud) as a second photo source, next to Synology albums: sign in through
  Application Credentials, one folder per Lightroom album and one per month for photos in no album,
  edits as in Lightroom, read-only towards Adobe. Adds the `lightroom_sync` and `lightroom_preview`
  actions, a Lightroom sensor, safety holds and repair issues (including `signin_expiring`).
- Filter for the Lightroom photos (ratings, flag, albums, dates, edited, camera or lens) with a
  preview of what a change would add and remove before it is saved.
- Lightroom: progress while syncing, also while the library is read (Lightroom sensor attributes
  `phase`, `done`, `total` and `progress` in %).
- Lightroom: the photo folder and subfolder can be changed in Settings, also during a sync (which
  stops); the photos are downloaded again into the new folder and the old folder is left as it is.
- Lightroom: albums land at their path in the album tree (`<set>/<album>`); folders from the flat
  layout move there without a download, and set folders a move empties are removed.
- Photos keep their colour profile (ICC); wide-gamut photos, such as iPhone originals, no longer shift in colour.
- Let HA users include manually added Synology albums in the photo clock without
  a portal account. Enable this in Photos settings for either a regular or private
  photo folder. Existing frames keep their selection until the owner opts in.
- Add opt-in portal library summaries, Synology preview, stable calendar or
  multi-year groups, editable labels and a per-album automatic-sync switch.
- Support paired Home Assistant import and the private offline photo clock.

## 0.2.0 — 2026-11-22

- Add `AlbumsManager.frame_api`, a versioned in-process facade (`albums`, `check`, `add`,
  `remove`, `sync`) for the paired Frame device. Services, options and sync behaviour are
  unchanged. While the entry unloads, its `check`, `add`, `remove` and `sync` raise
  `photos_unavailable` and change nothing.
- The share client's User-Agent is `domosenso-photos/0.2.0`.

## 0.1.2 — 2026-11-21

- Own brand icon (a photo frame), with dark variants and @2x sizes, in place of the Frame icon.

## 0.1.1 — 2026-11-21

- The albums sensor no longer keeps showing `syncing` after a sync finishes: it is updated again
  once the album's lock is released.
- The integration no longer closes Home Assistant's managed aiohttp session on unload (HA logged
  a warning); HA detaches it with the entry.

## 0.1.0 — 2026-11-21

- Sync shared Synology Photos albums into a photo folder for a slideshow. Each album is added by
  its share link; photos are converted to screen-sized JPEG files (HEIC supported through
  `pillow-heif`), GPS location is always removed, and the link password stays in `.storage`.
- Add the `album_add`, `album_remove` and `album_sync` actions (administrators only, with
  responses) and `sensor.domosenso_photos_albums`.
- Hold deletions that would remove more than half of an album and ask for confirmation.
- Install `pillow-heif` 1.8.1 from the entry setup, in the background, instead of a manifest
  requirement: without network the entry still loads and converts HEIC photos from the share's
  thumbnail (`heic: thumbnails`).
- `album_add` takes no password, because service data is recorded in `call_service` events; a
  link with a password is added in the options form.
- Sync Live Photos as photos; fall back to the share's thumbnail when an original cannot be
  decoded, and retry skipped photos at most once a day while the album is unchanged.
- One album syncs at a time; redirects are not followed, a response is limited to 200 MB and a
  request to 15 minutes; a missing photo folder is reported as `photo_dir_missing` and never
  created again.
- Skip the photo listing while the album's version, name and local files are unchanged, with a
  full listing at least once a day.
