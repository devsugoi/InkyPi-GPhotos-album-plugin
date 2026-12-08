import logging
import time
from datetime import datetime

from PIL import Image

from plugins.base_plugin.base_plugin import BasePlugin
from plugins.gphotos_album import rotation
from plugins.gphotos_album.image_fit import (crop_window, draw_play_icon, fit_image, is_wrong_orientation,
                                              pad_blur)
from plugins.gphotos_album.options import Options, effective_display_size
from plugins.gphotos_album.scheduling import AlbumScheduler, device_timezone, is_sync_due
from plugins.gphotos_album.store import AlbumStore, cache_key, get_data_root
from plugins.gphotos_album.sync import INITIAL_BATCH, run_sync, start_background_sync

logger = logging.getLogger(__name__)

WAIT_FOR_RUNNING_SYNC_SECONDS = 90
MIN_SECONDS_BETWEEN_MANUAL_SYNCS = 120
DEFAULT_DISPLAY_SIZE = (800, 480)


class GPhotosAlbum(BasePlugin):
    """Cycles through the photos of a public Google Photos shared album."""

    # ------------------------------------------------------------------ UI
    def generate_settings_template(self):
        params = super().generate_settings_template()
        params["gphotos_status"] = self._cache_status()
        params["gphotos_albums"] = self._editor_data()
        params["gphotos_preview_url"] = "/static/gphotos_album"
        return params

    def _cache_status(self):
        """One row per cached album, shown at the bottom of the settings page."""
        rows = []
        try:
            root = get_data_root()
            for key in AlbumStore.list_keys(root):
                manifest = AlbumStore(root, key).load_manifest()
                last = manifest.get("last_sync_ts")
                rows.append({
                    "title": manifest.get("title") or "(album not synced yet)",
                    "photos": sum(1 for i in manifest["items"] if i.get("file")),
                    "total": len(manifest["items"]),
                    "last_sync": datetime.fromtimestamp(last).strftime("%Y-%m-%d %H:%M") if last else "never",
                    "error": manifest.get("last_error") or "",
                    "warnings": manifest.get("warnings") or [],
                })
        except Exception:
            logger.exception("Could not read cache status")
        return rows

    def _editor_data(self):
        """Photos of every cached album for the per-photo editor, keyed by cache key.

        The settings page cannot know which album the open instance uses, so the page
        computes the cache key from the link in the form and picks the matching album.
        """
        albums = {}
        try:
            root = get_data_root()
            for key in AlbumStore.list_keys(root):
                store = AlbumStore(root, key)
                manifest = store.load_manifest()
                photos = [
                    {"id": i["id"], "p": i["file"], "w": i.get("width"), "h": i.get("height"),
                     "v": bool(i.get("is_video"))}
                    for i in manifest["items"]
                    if i.get("file") and store.preview_exists(i["file"])
                ]
                if photos:
                    size = store.load_state().get("display_size") or list(DEFAULT_DISPLAY_SIZE)
                    albums[key] = {"title": manifest.get("title") or "Album", "size": size, "photos": photos}
        except Exception:
            logger.exception("Could not read editor data")
        return albums

    # -------------------------------------------------------------- render
    def generate_image(self, settings, device_config):
        opts = Options.from_settings(settings)
        try:
            url = opts.validate()
        except ValueError as exc:
            raise RuntimeError(str(exc))

        size = effective_display_size(opts, device_config)
        store = AlbumStore(get_data_root(), cache_key(url))
        store.touch()
        AlbumScheduler.ensure_started(device_config)

        self._ensure_photos(store, url, opts, size, device_config)

        # one-shot flags: reset so a saved "previous" / "sync now" / "show photo" can't repeat on every refresh
        action, target = opts.manual_action, None
        if opts.show_photo:
            action, target = "show", opts.show_photo
        if isinstance(settings, dict):
            if opts.manual_action != "next":
                settings["manual_action"] = "next"
            if opts.sync_now:
                settings["sync_now"] = "no"
            if opts.show_photo:
                settings["show_photo"] = ""

        manifest = store.load_manifest()
        items = self._displayable(manifest, store, opts, size)
        if not items:
            raise RuntimeError(manifest.get("last_error") or "No photos available yet.")
        by_id = {i["id"]: i for i in items}
        ids = [i["id"] for i in items]
        if target not in by_id:
            action, target = (opts.manual_action if action == "show" else action), None

        state = store.load_state()
        for _ in range(3):  # a corrupt file is deleted (re-downloaded by the next sync) and skipped
            photo_id, state = rotation.choose_next(state, ids, opts.order, action, target=target)
            item = by_id[photo_id]
            override = opts.photo_overrides.get(photo_id, {})
            source = self._load(store.path(item["file"]), size, full=override.get("z", 1.0) > 1.0)
            if source is not None:
                break
            store.delete_file(item["file"])
            ids = [i for i in ids if i != photo_id]
            if not ids:
                raise RuntimeError("Cached photos could not be read; they will be re-downloaded.")
            action, target = "next", None
        else:
            raise RuntimeError("Cached photos could not be read; they will be re-downloaded.")
        state["display_size"] = list(size)
        store.save_state(state)

        image = self._fit(source, size, opts, override)
        if opts.play_icon and item["is_video"]:
            image = draw_play_icon(image, opts.play_icon_position)
        return image

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _fit(source, size, opts, override):
        """Per-photo adjustment (from the editor) wins over the global fit settings."""
        mode = override.get("m")
        if mode == "blur":
            return pad_blur(source, size)
        if "x" in override:
            return crop_window(source, size, override["x"], override["y"], override.get("z", 1.0))
        return fit_image(source, size, "crop" if mode == "crop" else opts.fit_mode, opts.crop_anchor)

    def _ensure_photos(self, store, url, opts, size, device_config):
        if not store.has_files():
            # First run (or album link just changed): get a few photos now, rest in background.
            result = run_sync(store, url, opts, size, max_downloads=INITIAL_BATCH)
            if result.busy:
                self._wait_for_running_sync(store)
            if not store.has_files():
                message = store.load_manifest().get("last_error")
                if result.busy:
                    message = message or "The album is still being downloaded; try again in a minute."
                else:
                    message = result.error or message
                raise RuntimeError(message or "No photos could be downloaded from this album.")
            if result.pending > 0 or store.load_manifest().get("pending", 0) > 0:
                start_background_sync(store, url, opts, size)
            return
        manifest = store.load_manifest()
        manual_ok = time.time() - (manifest.get("last_attempt_ts") or 0) > MIN_SECONDS_BETWEEN_MANUAL_SYNCS
        if (opts.sync_now and manual_ok) or is_sync_due(manifest, opts, device_timezone(device_config)):
            start_background_sync(store, url, opts, size)

    @staticmethod
    def _wait_for_running_sync(store):
        deadline = time.time() + WAIT_FOR_RUNNING_SYNC_SECONDS
        while time.time() < deadline and not store.has_files() and store.sync_lock.locked():
            time.sleep(2)

    @staticmethod
    def _displayable(manifest, store, opts, size):
        items = [i for i in manifest["items"] if i.get("file") and store.file_exists(i["file"])]
        if opts.videos == "skip":
            items = [i for i in items if not i["is_video"]]
        visible = [i for i in items if not opts.photo_overrides.get(i["id"], {}).get("h")]
        items = visible or items  # never end up with nothing to show
        if opts.fit_mode == "skip_portrait":
            landscape = [i for i in items
                         if not is_wrong_orientation(i.get("width"), i.get("height"), size)
                         or opts.photo_overrides.get(i["id"], {}).get("m") == "blur"
                         or "x" in opts.photo_overrides.get(i["id"], {})]
            items = landscape or items
        return items

    @staticmethod
    def _load(path, size, full=False):
        try:
            with Image.open(path) as im:
                if not full:
                    im.draft("RGB", size)  # JPEG: decode at reduced size (faster on a Pi Zero)
                return im.convert("RGB")
        except Exception:
            logger.warning("Could not read cached photo")
            return None

    # ------------------------------------------------------------- cleanup
    def cleanup(self, settings):
        """Called when an instance is deleted. The scheduler removes the cache once
        no other instance uses the same album."""
        try:
            url = Options.from_settings(settings).validate()
            AlbumStore(get_data_root(), cache_key(url)).request_delete()
            AlbumScheduler.request_wake()
        except Exception:
            logger.exception("cleanup failed")
