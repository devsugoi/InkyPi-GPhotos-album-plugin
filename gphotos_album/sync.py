"""Incremental album sync.

Only photos that are not already on disk are downloaded. Files are written
atomically, the manifest is saved every few photos (so an interrupted sync
resumes where it stopped), and nothing is deleted if the album listing looks
broken (partial page, or a sudden drop of more than half the photos).
"""
import io
import logging
import os
import threading
import time
from dataclasses import dataclass, field

from PIL import Image

from plugins.gphotos_album import album_fetcher
from plugins.gphotos_album.album_fetcher import AlbumFetchError

logger = logging.getLogger(__name__)

INITIAL_BATCH = 8          # photos downloaded synchronously on the very first run
DOWNLOAD_PAUSE = 0.1       # seconds between downloads (be gentle on the Pi and on Google)
MAX_CONSECUTIVE_FAILURES = 5
SAVE_EVERY = 5
PREVIEW_PX = 640           # longest side of the editor previews


@dataclass
class SyncResult:
    ok: bool = True
    busy: bool = False
    added: int = 0
    removed: int = 0
    downloaded: int = 0
    failed: int = 0
    total: int = 0
    pending: int = 0
    partial: bool = False
    error: str = ""
    warnings: list = field(default_factory=list)


def source_px(display_size) -> int:
    """Longest side requested from Google: 2x the display so crops keep detail."""
    return int(min(4096, max(1600, 2 * max(display_size))))


def make_preview(source, dest):
    """Small JPEG for the settings-page editor. `source` is a file path or the image bytes."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with Image.open(io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source) as im:
        im.draft("RGB", (PREVIEW_PX, PREVIEW_PX))
        im = im.convert("RGB")
        im.thumbnail((PREVIEW_PX, PREVIEW_PX), Image.LANCZOS)
        tmp = dest + ".part"
        im.save(tmp, "JPEG", quality=80)
    os.replace(tmp, dest)


def _download(session, url, dest):
    response = session.get(url, headers=album_fetcher.REQUEST_HEADERS, timeout=(10, 60))
    if response.status_code != 200:
        raise IOError(f"HTTP {response.status_code}")
    if not response.headers.get("content-type", "").startswith("image/"):
        raise IOError("not an image")
    data = response.content
    if len(data) < 1024:
        raise IOError("image too small")
    with Image.open(io.BytesIO(data)) as im:
        im.verify()
    tmp = dest + ".part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, dest)
    return data


def _fail(store, manifest, message) -> SyncResult:
    manifest["last_ok"] = False
    manifest["fail_count"] = int(manifest.get("fail_count") or 0) + 1
    manifest["last_error"] = message
    store.save_manifest(manifest)
    logger.warning("Album sync failed: %s", message)
    return SyncResult(ok=False, error=message)


def run_sync(store, album_url, opts, display_size, session=None, max_downloads=None) -> SyncResult:
    """Sync one album. Returns immediately with busy=True if a sync is already running."""
    if not store.sync_lock.acquire(blocking=False):
        return SyncResult(ok=False, busy=True, error="A sync is already running.")
    try:
        store.ensure()
        return _run_locked(store, album_url, opts, display_size, session, max_downloads)
    except Exception as exc:  # last resort: never let the thread die silently
        logger.exception("Unexpected error during album sync")
        manifest = store.load_manifest()
        return _fail(store, manifest, f"Unexpected error ({type(exc).__name__}).")
    finally:
        store.sync_lock.release()


def _run_locked(store, album_url, opts, display_size, session, max_downloads) -> SyncResult:
    now = time.time()
    session = session or album_fetcher.get_session()
    manifest = store.load_manifest()
    manifest["last_attempt_ts"] = now
    px = source_px(display_size)

    try:
        listing = album_fetcher.fetch_album(album_url, session=session)
    except AlbumFetchError as exc:
        return _fail(store, manifest, str(exc))

    result = SyncResult(total=len(listing.items), partial=listing.partial)
    old = {i["id"]: i for i in manifest["items"]}
    new_ids = {i.id for i in listing.items}
    removed_ids = [i for i in old if i not in new_ids]

    suspicious_drop = len(old) >= 10 and len(listing.items) < 0.5 * len(old)
    keep_missing = listing.partial or suspicious_drop
    if listing.partial:
        result.warnings.append("The album page reports more photos than it listed; nothing was deleted.")
    if suspicious_drop:
        result.warnings.append("The album suddenly shrank by more than half; nothing was deleted.")

    # ---- build the new item list (album order) ----------------------------
    items = []
    for it in listing.items:
        prev = old.get(it.id, {})
        items.append({
            "id": it.id, "base_url": it.base_url, "width": it.width, "height": it.height,
            "ts": it.timestamp, "is_video": it.is_video, "keys": it.keys,
            "file": prev.get("file"), "src_px": prev.get("src_px"),
        })
    result.added = sum(1 for it in listing.items if it.id not in old)
    if keep_missing:
        items.extend(old[i] for i in removed_ids)
    else:
        for i in removed_ids:
            store.delete_file(old[i].get("file"))
        result.removed = len(removed_ids)

    manifest["album_id"] = listing.album_id or manifest.get("album_id", "")
    manifest["title"] = listing.title or manifest.get("title", "")
    manifest["partial"] = listing.partial
    manifest["warnings"] = result.warnings
    manifest["sync_count"] = int(manifest.get("sync_count") or 0) + 1
    full = opts.full_refresh_every > 0 and manifest["sync_count"] % opts.full_refresh_every == 0

    # ---- which photos should exist locally --------------------------------
    eligible = [e for e in items if not (e["is_video"] and opts.videos == "skip")]
    if opts.max_photos > 0:
        newest_first = sorted(eligible, key=lambda e: e.get("ts") or 0, reverse=True)
        keep = {e["id"] for e in newest_first[:opts.max_photos]}
    else:
        keep = {e["id"] for e in eligible}
    for e in items:
        if e["id"] not in keep and e.get("file"):
            store.delete_file(e["file"])
            e["file"], e["src_px"] = None, None

    def needs_download(e):
        if full:
            return True
        name = e.get("file")
        if not name or not store.file_exists(name):
            return True
        return (e.get("src_px") or 0) < px

    todo = [e for e in items if e["id"] in keep and e["id"] in new_ids and needs_download(e)]
    if max_downloads is not None and len(todo) > max_downloads:
        todo = todo[:max_downloads]

    # ---- download only what is missing ------------------------------------
    consecutive, aborted = 0, False
    for n, e in enumerate(todo, 1):
        name = store.filename_for(e["id"])
        try:
            data = _download(session, album_fetcher.image_url(e["base_url"], px, e["is_video"]),
                             store.path(name))
            e["file"], e["src_px"] = name, px
            try:
                make_preview(data, store.preview_path(name))
            except Exception as exc:  # a missing preview must never fail a download
                logger.warning("Preview creation failed (%s)", type(exc).__name__)
            result.downloaded += 1
            consecutive = 0
        except Exception as exc:
            result.failed += 1
            consecutive += 1
            logger.warning("Photo download failed (%s)", type(exc).__name__)
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                aborted = True
                break
        if n % SAVE_EVERY == 0:
            manifest["items"] = items
            store.save_manifest(manifest)
        time.sleep(DOWNLOAD_PAUSE)

    # previews for photos that were downloaded before previews existed (cheap: local files only)
    for e in items:
        name = e.get("file")
        if name and store.file_exists(name) and not store.preview_exists(name):
            try:
                make_preview(store.path(name), store.preview_path(name))
            except Exception as exc:
                logger.warning("Preview creation failed (%s)", type(exc).__name__)

    # ---- finish -------------------------------------------------------------
    pending = sum(1 for e in items
                  if e["id"] in keep and e["id"] in new_ids
                  and not (e.get("file") and store.file_exists(e["file"])))
    result.pending = pending
    manifest["items"] = items
    manifest["pending"] = pending
    result.ok = result.failed == 0 and not aborted
    if result.ok:
        manifest.update(last_ok=True, last_sync_ts=now, fail_count=0, last_error=None)
    else:
        result.error = (f"{result.failed} photo download(s) failed"
                        + (" (stopped after repeated failures)" if aborted else "") + ".")
        manifest.update(last_ok=False, fail_count=int(manifest.get("fail_count") or 0) + 1,
                        last_error=result.error)
    store.save_manifest(manifest)
    logger.info("Album sync done: +%d new, -%d removed, %d downloaded, %d failed, %d pending",
                result.added, result.removed, result.downloaded, result.failed, pending)
    return result


def start_background_sync(store, album_url, opts, display_size) -> bool:
    """Run a full sync in a daemon thread. Returns False if one is already running."""
    if store.sync_lock.locked():
        return False
    threading.Thread(target=run_sync, args=(store, album_url, opts, display_size),
                     name="gphotos-sync", daemon=True).start()
    return True
