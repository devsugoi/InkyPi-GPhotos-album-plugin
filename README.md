# Google Photos Album — an InkyPi plugin

Shows the photos of a **public Google Photos shared album** on an
[InkyPi](https://github.com/fatihak/InkyPi) e-ink display, one photo per
refresh. Built for a Waveshare 7.3" PhotoPainter on a Raspberry Pi Zero
(800×480, landscape), but it adapts to whatever resolution and orientation
InkyPi reports for your panel.

- Paste an album link, nothing else to set up (no Google account, no API key).
- Photos are cropped to fill the screen, so no borders and no stretching.
- The album is copied to the Pi and refreshed on a schedule (default: every day at 00:00).
- Only **new** photos are downloaded on each refresh; removed photos are deleted.
- Videos show as a still thumbnail (or are skipped).
- Next / previous / random photo from the web UI.
- **A visual editor to fix the framing of individual photos**, e.g. to keep everyone's
  face in the frame of a group photo (see *Adjusting individual photos*).

> **Status.** The code was tested offline (76 automated tests, including the editor
> driven in a real Chromium browser, against a fake Google Photos server) and
> against InkyPi `main` (November 2026). The Google
> page parsing, the video marker, the size parameters and the `-no` thumbnail
> parameter were checked against two real albums (30 and 229 items). It has
> **not** yet been run on a Pi with a real panel, so please report anything odd.

---

## Install

The plugin is the `gphotos_album/` folder of this repository. InkyPi finds plugins
automatically by scanning `src/plugins/`, and the folder name must stay `gphotos_album`
(it is the plugin's id).

**Option A: InkyPi's plugin installer** (on the Pi; it also restarts InkyPi for you)

```bash
inkypi plugin install gphotos_album https://github.com/<your-user>/inkypi-gphotos-album-plugin
```

To update later, run the same command again. Your downloaded photos and per-photo
adjustments are kept: the cache lives outside the plugin folder and the adjustments live in
InkyPi's settings.

**Option B: copy the folder**

```bash
git clone https://github.com/<your-user>/inkypi-gphotos-album-plugin
cp -r inkypi-gphotos-album-plugin/gphotos_album ~/InkyPi/src/plugins/
sudo systemctl restart inkypi.service
```

No extra Python packages are needed (`requests`, `Pillow` and `pytz` already
ship with InkyPi).

## Set up (3 steps)

1. Open the InkyPi web UI → **Google Photos Album** plugin.
2. Paste your album link, e.g. `https://photos.app.goo.gl/XXXXXXXX`, and press **Update Now**.
   The album must be shared so that *anyone with the link can view it*.
3. Add it to a playlist with **Save As…** and choose a **Refresh interval**
   (that is the minutes per photo, see below).

The first run downloads a few photos (about 10 seconds), shows one, and
downloads the rest in the background.

## How the timing works

InkyPi decides when the display changes; a plugin cannot do that itself. So
"minutes per photo" uses InkyPi's own two settings rather than a plugin field:

| What you want | Where to set it |
|---|---|
| **Minutes per photo** (default 1 hour) | This plugin's **Refresh interval**, shown when you add it to a playlist |
| How often InkyPi checks what to show | **Settings → Plugin cycle interval** (device-wide, default 1 hour) |

For a frame that shows only this plugin, set both to the same value. Each
refresh moves to the next photo. If the cycle interval is shorter than the
plugin's refresh interval, the same photo stays on screen until the plugin's
interval has passed. If the playlist contains other plugins, each gets a turn
every cycle, so a photo stays up longer.

Avoid intervals under about 5 minutes: an e-ink panel takes ~30 seconds to
redraw and is not designed for constant refreshing.

## Settings

| Setting | Default | Notes |
|---|---|---|
| Album link | (required) | Must be a `photos.app.goo.gl` / `photos.google.com` share link |
| Photos that don't match the display shape | Crop to fill | Or: fit whole photo over a blurred background, or skip portrait photos |
| Crop focus | Auto | Auto = centre for landscape photos, favour the top for portrait ones (faces). Or Center / Top |
| Videos | Show thumbnail | Or Skip. Thumbnails are requested without Google's play-button overlay |
| Play icon on video thumbnails | No | When Yes, the plugin draws its own black-and-white play icon |
| Where to draw the play icon | Center | Or one of the four corners. The icon is smaller in a corner so it covers less of the photo. Only shown when the play icon is on |
| Photo order | Sequential | Or Shuffle (every photo once per round; new photos jump the queue) |
| When I press "Update Now" | Next photo | Or Previous / Random. See *Manual cycling* |
| Update the local copy at | 00:00 | In the device's timezone |
| Every how many days | 1 | |
| Also sync the album at the next refresh | No | One-time; resets itself |
| Keep at most N photos | 0 (all) | If set, the newest N photos are kept |
| Re-download everything every N syncs | 0 (never) | Use if you edit photos in Google Photos (see *Limitations*) |
| Display size override | empty (auto) | Only if InkyPi reports the wrong size. Enter landscape width × height |
| Adjust individual photos | none | Per-photo framing, fit and hiding. See the next section |

The bottom of the settings page lists the cached albums with photo counts, last
sync time and any error.

## Adjusting individual photos

By default every photo is cropped automatically. A group photo can lose the people at
the edges, because a 4:3 or panoramic photo has to be cut to the display's 5:3 shape.
The editor lets you decide, photo by photo, what is shown.

1. Open the plugin page and expand **Adjust individual photos**. It shows the photos of
   the album whose link is in the form (the album must already be downloaded; press
   **Update Now** once if it isn't).
2. Click a photo. A bright frame with the display's exact shape shows what will appear
   on the screen; everything outside it is cropped away. The small **On the display**
   picture below it shows the result as you go.
3. **Drag the frame**, or tap a spot on the photo to move it there. Use **Zoom** to
   make the frame smaller (zooming in) if you want a tighter shot.
4. If the people simply don't fit in a screen-shaped frame (a wide group photo),
   tick **Fit the whole photo instead**: the entire photo is shown over a blurred
   copy of itself, so nobody is cut off.
5. Tick **Don't show this photo** to leave it out of the rotation.
6. Press **Update Now** to see your changes on the display (no need to save first), or
   **Show this photo next** and then **Update Now** to jump straight to the photo you
   are editing. Press **Save** to keep your adjustments.

Tiles in the grid are marked **crop**, **fit** or **hidden** when they have an
adjustment, and **Only adjusted photos** filters the grid. **Reset this photo** goes
back to the automatic framing.

Good to know:

- The largest possible frame (zoom 1×) already fills the photo's width or height. If a
  group is wider than the screen shape, moving the frame can't include everyone: use
  *Fit the whole photo*.
- Zoom goes up to 4×. Photos are stored at up to 1600 px, so strong zoom looks softer.
- Adjustments follow the photo, not its position: they keep working when the album
  changes or is re-synced, and they are ignored if the photo leaves the album.
- Adjustments are stored in this plugin instance's settings. Two instances showing the
  same album each have their own.
- The preview uses your screen's colours; the e-ink panel will look different.
- The editor works from the web page only; there is no way to adjust a photo from the
  display itself.

## How syncing works

- On each scheduled sync the plugin loads the album page once, compares photo
  IDs with what is already on disk, and downloads **only photos it does not
  have**. An unchanged album costs one page request and no downloads.
- Photos removed from the album are deleted from the device.
- Photos are stored at up to 1600 px on the long side (2× the display, so crops
  keep detail). Expect roughly 300–600 KB per photo.
- Writes are atomic and progress is saved every few photos, so an interrupted
  sync (power loss) resumes where it stopped.
- **Safeguards:** nothing is deleted if the album page looks incomplete, or if the
  album suddenly shrinks by more than half in one sync (usually a Google
  hiccup, not real deletions). A warning is shown on the settings page.
- A failed sync keeps the existing photos and retries after 30 minutes,
  doubling up to 6 hours.
- The sync schedule is checked by a small background thread every 5 minutes, so
  the midnight sync may start a few minutes late. If the Pi was off at the
  scheduled time, it catches up as soon as possible.
- **Limitation:** InkyPi waits one full cycle after boot before its first refresh,
  and the background thread starts then. After a reboot, a missed sync can
  therefore be late by up to one cycle.

## Changing the album link

Changing the link starts a **clean slate**: nothing from the old album can be
shown, and the new album's photos, position and shuffle order start fresh. The
old album's files are deleted by a cleanup that runs with the background thread
(roughly 10–15 minutes after the link stops being used). If you switch back
within that time, the old photos are reused instead of downloaded again.
Deleting the plugin instance removes its cache too, within about 5 minutes.

If the new link is invalid, the refresh fails with a clear message and InkyPi
keeps showing the last image on screen.

## Manual cycling

- **Update Now** (on the plugin page) and the **Display Now** button (on the
  instance in the Playlist page) both show the next photo.
- Set **When I press "Update Now"** to *Previous* or *Random* to go back or jump
  to a random photo. The plugin keeps a history of the last 20 photos shown.
  This applies once, then the setting resets to *Next* so scheduled refreshes
  never walk backwards. (If the dropdown still shows *Previous* on the page,
  pressing Update Now again keeps going back.)

## Videos

Videos in the album are recognised by a marker in the album data. By default
their **thumbnail** (a still frame) is shown; Google's own play-button overlay
is not included. Turn on *Play icon on video thumbnails* if you want to see
which ones are videos, and choose where it goes (center or any corner). Choose *Skip videos* to leave them out entirely; videos
are then not downloaded at all.

## Where files are stored

`<InkyPi>/src/config/gphotos_album_cache/<album hash>/` — one folder per album
link, containing `manifest.json`, `state.json` and `source/*.jpg`. Small previews for
the editor (about 640 px, roughly 40–80 KB each) live in
`<InkyPi>/src/static/gphotos_album/<album hash>/`, because the browser can only load
files from InkyPi's `static` folder. Set the
environment variable `GPHOTOS_ALBUM_DATA_DIR` to store it elsewhere (for
example an external drive). The folder names are hashes, so your album link
never appears in a file path. If you track InkyPi with git, add
`src/config/gphotos_album_cache/` and `src/static/gphotos_album/` to `.git/info/exclude`.
The folder names are hashes of the link. Previews are deleted together with the
album's cache. Set `GPHOTOS_ALBUM_PREVIEW_DIR` to move them (the new place must be
served by the web server, so this is mainly for testing).

A 229-photo album takes roughly 70–130 MB, plus about 10–20 MB of previews.

## Limitations

- **This reads Google's public share page; there is no official API for it.**
  Google can change the page format, which would break the plugin until
  `album_fetcher.py` is updated (all format-specific code is in that one file).
  Your existing local copy keeps being displayed in the meantime.
- Albums must be link-shared. Private albums do not work.
- Large albums load from a single page (a 229-photo album did). If Google ever
  signals that a page is incomplete, the plugin warns and deletes nothing; it
  does not yet page through the rest.
- The short link and the long link of the same album count as different albums
  (each gets its own cache).
- Photos edited in Google Photos may keep the same ID and so are not re-downloaded
  automatically. Use *Re-download everything every N syncs*, or change the link
  and change it back after the cleanup period.
- Photo order is the order of the share page. Shuffle gives a random order.
- On a Pi Zero the first sync of a large album takes a few minutes (it runs in the
  background, one photo at a time).
- The editor's previews are served by InkyPi's web server like everything else on its
  pages, so anyone on your network who can open the InkyPi page can see them. InkyPi
  has no login of its own.
- **Keep the album link private.** It contains an access key; anyone with it can
  view the album. The plugin does not log it or include it in error messages, but it
  is stored in InkyPi's `device.json` like any other setting.

## Troubleshooting

View logs: `journalctl -u inkypi -f`

| Message / symptom | Meaning |
|---|---|
| "Album link is required." / "must be a Google Photos share link" | The link is empty or not a `photos.app.goo.gl` / `photos.google.com` URL |
| "No photos found. Check that the link is a shared album…" | The page loaded but no photos were found: album empty, not link-shared, or Google changed the format |
| "This album is not shared publicly" | Google asked for sign-in; turn on link sharing for the album |
| "Album not found" | The album was deleted or unshared |
| "Could not reach Google Photos" | No internet from the Pi |
| "The album is still being downloaded; try again in a minute." | First sync is still running; wait and press Update Now again |
| Display doesn't change | The change happens at InkyPi's next cycle; check the Plugin cycle interval and the plugin's Refresh interval |
| "No photos downloaded yet" in the editor | The album hasn't been synced: enter the link, press Update Now, wait a minute, reload the page |
| Editor thumbnails are blank | Previews are created during sync. Wait for the sync to finish (the next sync also creates missing previews). Check that `src/static/gphotos_album/` is writable by the InkyPi service |
| New photos don't appear | The next scheduled sync hasn't run yet: tick *Also sync the album at the next refresh*, then press Update Now |

## Development and tests

```
inkypi-gphotos-album-plugin/
  gphotos_album/              <- the plugin (this folder is what gets installed)
    gphotos_album.py          plugin class: rendering, first-run sync, one-shot flags
    album_fetcher.py          reads the share page (all Google-specific parsing)
    sync.py                   incremental download, previews, safeguards, resume
    scheduling.py             due-time maths, background thread, cleanup of unused caches
    rotation.py               next / previous / random / shuffle / "show this photo"
    image_fit.py              crop-to-fill, movable crop window, blurred padding, play icon
    options.py                settings parsing and validation (including per-photo adjustments)
    store.py                  on-disk cache (manifest, state, photo files, previews)
    settings.html             settings form and the per-photo editor (HTML + JavaScript)
    plugin-info.json, icon.png
  tests/test_gphotos_album.py 76 offline tests (fake Google server, JavaScript-vs-Python
                              checks, and the editor in a real browser)
  tools/spike_gphotos.py      standalone script to inspect an album's page data
  README.md, .gitignore
```

The tests import the plugin as part of InkyPi, so it must sit in InkyPi's plugins folder.
On your development machine, link (or copy) the folder there, then run the tests:

```bash
# Linux / macOS / WSL
ln -s "$PWD/gphotos_album" ~/InkyPi/src/plugins/gphotos_album
INKYPI_SRC=~/InkyPi/src python -m pytest tests/test_gphotos_album.py -v
```

They need `pytest`, `requests`, `Pillow`, `pytz` and `jinja2`; the JavaScript checks need
`node`, and the browser tests need `playwright` with Chromium. Each of those is skipped
automatically if it is missing.

If an album stops working, run `python tools/spike_gphotos.py "<album link>" --probe`
and compare its output with what `album_fetcher.py` expects. The script saves
`spike_out/page.html` and `report.json`, which contain your album key: do not share or
commit them (`.gitignore` already excludes them).

## License

InkyPi is GPL-3.0. If you publish this plugin, use a compatible license.
