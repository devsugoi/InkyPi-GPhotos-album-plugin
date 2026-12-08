"""When to sync, the background scheduler thread, and cleanup of unused caches.

InkyPi has no per-plugin scheduler, so one daemon thread (started the first time
the plugin renders) wakes every few minutes, reads the *current* settings of
every instance of this plugin from the playlist manager, and syncs any album
that is due. It also deletes cache folders that no instance points to anymore.
"""
import logging
import threading
import time
from datetime import datetime, timedelta, time as dtime

import pytz

from plugins.gphotos_album.options import Options, PLUGIN_ID, effective_display_size
from plugins.gphotos_album.store import AlbumStore, cache_key, get_data_root, get_preview_root
from plugins.gphotos_album.sync import run_sync

logger = logging.getLogger(__name__)

RETRY_BASE_MINUTES = 30
RETRY_MAX_MINUTES = 360
PENDING_RETRY_SECONDS = 600


def device_timezone(device_config):
    name = device_config.get_config("timezone", default=None)
    try:
        return pytz.timezone(name) if isinstance(name, str) and name else pytz.utc
    except Exception:
        return pytz.utc


def next_due(last_ts, every_days, hour, minute, tz):
    """First HH:MM slot, at least (every_days - 1) days after the last sync."""
    last = datetime.fromtimestamp(last_ts, tz)
    base = tz.normalize(last + timedelta(days=max(1, every_days) - 1))
    candidate = tz.localize(datetime.combine(base.date(), dtime(hour, minute)))
    if candidate <= base:
        candidate = tz.localize(datetime.combine(base.date() + timedelta(days=1), dtime(hour, minute)))
    return candidate


def is_sync_due(manifest, opts, tz, now=None) -> bool:
    now = time.time() if now is None else now
    last_attempt = manifest.get("last_attempt_ts") or 0
    if manifest.get("last_ok") is False:
        fails = max(1, int(manifest.get("fail_count") or 1))
        wait = min(RETRY_BASE_MINUTES * 2 ** (fails - 1), RETRY_MAX_MINUTES) * 60
        return now - last_attempt >= wait
    if int(manifest.get("pending") or 0) > 0:
        return now - last_attempt >= PENDING_RETRY_SECONDS
    last = manifest.get("last_sync_ts")
    if not last:
        return True
    hour, minute = opts.sync_hour_minute
    return datetime.fromtimestamp(now, tz) >= next_due(last, opts.sync_every_days, hour, minute, tz)


class AlbumScheduler:
    TICK_SECONDS = 300
    INITIAL_DELAY = 60
    GRACE_SECONDS = 600

    _instance = None
    _guard = threading.Lock()

    def __init__(self, device_config):
        self.device_config = device_config
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="gphotos-scheduler", daemon=True)

    @classmethod
    def ensure_started(cls, device_config):
        with cls._guard:
            if cls._instance is None:
                cls._instance = cls(device_config)
                cls._instance.thread.start()
                logger.info("Google Photos album scheduler started")
            return cls._instance

    @classmethod
    def request_wake(cls):
        if cls._instance:
            cls._instance.wake.set()

    # -- loop ------------------------------------------------------------------
    def _loop(self):
        self.wake.wait(self.INITIAL_DELAY)
        while True:
            self.wake.clear()
            try:
                self.tick()
            except Exception:
                logger.exception("Scheduler tick failed")
            self.wake.wait(self.TICK_SECONDS)

    def _instance_settings(self):
        manager = self.device_config.get_playlist_manager()
        return [p.settings for playlist in manager.playlists for p in playlist.plugins
                if p.plugin_id == PLUGIN_ID]

    def tick(self):
        root = get_data_root()
        tz = device_timezone(self.device_config)
        referenced = set()
        for settings in self._instance_settings():
            opts = Options.from_settings(settings)
            try:
                url = opts.validate()
            except ValueError:
                continue
            key = cache_key(url)
            referenced.add(key)
            store = AlbumStore(root, key)
            if not store.dir_exists():
                continue  # never rendered yet; generate_image does the first sync
            if is_sync_due(store.load_manifest(), opts, tz):
                run_sync(store, url, opts, effective_display_size(opts, self.device_config))
        # Only clean up when we positively found instances: never wipe on a read problem.
        if referenced:
            self.collect_garbage(referenced, root)

    def collect_garbage(self, referenced, root=None, now=None):
        root = root or get_data_root()
        now = time.time() if now is None else now
        for key in AlbumStore.list_keys(root):
            if key in referenced:
                continue
            store = AlbumStore(root, key)
            if store.sync_lock.locked():
                continue
            if store.delete_requested() or now - store.last_used() > self.GRACE_SECONDS:
                logger.info("Removing cache of an album no instance uses anymore")
                store.delete()
        # preview folders left behind without a cache (e.g. the cache was deleted by hand)
        cached = set(AlbumStore.list_keys(root))
        for key in AlbumStore.list_keys(get_preview_root()):
            if key not in referenced and key not in cached:
                AlbumStore(root, key).delete()
