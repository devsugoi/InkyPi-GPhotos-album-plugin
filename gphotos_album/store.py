"""On-disk cache for one album: manifest, rotation state and photo files.

Layout (one folder per album link, named by a hash so the link's access key is
never written to disk paths):

    <data root>/<key>/manifest.json   album listing + per-photo file info
                      state.json      rotation position / shuffle bag / history
                      source/*.jpg    downloaded photos
                      .last_used      touched whenever the plugin renders
"""
import hashlib
import json
import logging
import os
import shutil
import threading
import time

logger = logging.getLogger(__name__)

_KEY_LEN = 16
_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def cache_key(album_url: str) -> str:
    """16-hex-digit folder name for a (normalized) album link: FNV-1a 64-bit.

    Deliberately simple so the settings page (JavaScript) can compute the very
    same key from the link typed into the form and find that album's photos.
    """
    h = 0xCBF29CE484222325
    for byte in album_url.encode("utf-8"):
        h = ((h ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def get_data_root() -> str:
    override = os.environ.get("GPHOTOS_ALBUM_DATA_DIR")
    if override:
        return override
    try:
        from utils.app_utils import resolve_path
        return resolve_path("config/gphotos_album_cache")
    except Exception:
        return os.path.join(os.getcwd(), "gphotos_album_cache")


def get_preview_root() -> str:
    """Where editor previews live. Must be inside InkyPi's static folder so the browser can load them."""
    override = os.environ.get("GPHOTOS_ALBUM_PREVIEW_DIR")
    if override:
        return override
    try:
        from utils.app_utils import resolve_path
        return resolve_path("static/gphotos_album")
    except Exception:
        return os.path.join(os.getcwd(), "gphotos_album_previews")


def _lock_for(key):
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _atomic_write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _empty_manifest():
    return {
        "version": 1, "album_id": "", "title": "", "items": [],
        "last_sync_ts": None, "last_attempt_ts": None, "last_ok": None,
        "fail_count": 0, "last_error": None, "pending": 0, "partial": False,
        "sync_count": 0, "warnings": [],
    }


class AlbumStore:
    def __init__(self, root: str, key: str, preview_root: str = None):
        self.root = root
        self.key = key
        self.preview_root = preview_root or get_preview_root()
        self.preview_dir = os.path.join(self.preview_root, key)
        self.dir = os.path.join(root, key)
        self.source_dir = os.path.join(self.dir, "source")
        self.manifest_path = os.path.join(self.dir, "manifest.json")
        self.state_path = os.path.join(self.dir, "state.json")
        self.sync_lock = _lock_for(os.path.abspath(self.dir))  # one lock per cache folder

    # -- lifecycle ---------------------------------------------------------
    def ensure(self):
        os.makedirs(self.source_dir, exist_ok=True)

    def dir_exists(self) -> bool:
        return os.path.isdir(self.dir)

    def file_exists(self, name) -> bool:
        return os.path.isfile(self.path(name))

    def touch(self):
        self.ensure()
        with open(os.path.join(self.dir, ".last_used"), "w") as fh:
            fh.write(str(time.time()))
        marker = os.path.join(self.dir, ".delete_requested")
        if os.path.exists(marker):
            os.remove(marker)

    def last_used(self) -> float:
        for name in (".last_used", "manifest.json"):
            try:
                return os.path.getmtime(os.path.join(self.dir, name))
            except OSError:
                continue
        try:
            return os.path.getmtime(self.dir)
        except OSError:
            return 0.0

    def request_delete(self):
        if os.path.isdir(self.dir):
            with open(os.path.join(self.dir, ".delete_requested"), "w") as fh:
                fh.write("1")

    def delete_requested(self) -> bool:
        return os.path.exists(os.path.join(self.dir, ".delete_requested"))

    def delete(self):
        """Remove this album's cache and previews. Refuses anything outside the expected roots."""
        for root, target in ((self.root, self.dir), (self.preview_root, self.preview_dir)):
            real_root = os.path.realpath(root)
            real_dir = os.path.realpath(target)
            if len(self.key) != _KEY_LEN or not real_dir.startswith(real_root + os.sep):
                logger.error("Refusing to delete unexpected path")
                continue
            shutil.rmtree(real_dir, ignore_errors=True)

    @staticmethod
    def list_keys(root: str):
        try:
            names = os.listdir(root)
        except OSError:
            return []
        return [n for n in names
                if len(n) == _KEY_LEN and all(c in "0123456789abcdef" for c in n)
                and os.path.isdir(os.path.join(root, n))]

    # -- files ---------------------------------------------------------------
    @staticmethod
    def filename_for(item_id: str) -> str:
        return hashlib.sha1(item_id.encode("utf-8")).hexdigest()[:20] + ".jpg"

    def path(self, name: str) -> str:
        return os.path.join(self.source_dir, os.path.basename(name))

    def delete_file(self, name):
        if name:
            for path in (self.path(name), self.preview_path(name)):
                try:
                    os.remove(path)
                except OSError:
                    pass

    def preview_path(self, name: str) -> str:
        return os.path.join(self.preview_dir, os.path.basename(name))

    def preview_exists(self, name) -> bool:
        return bool(name) and os.path.isfile(self.preview_path(name))

    def has_files(self) -> bool:
        return any(i.get("file") and self.file_exists(i["file"]) for i in self.load_manifest()["items"])

    # -- json ----------------------------------------------------------------
    def load_manifest(self) -> dict:
        try:
            with open(self.manifest_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            base = _empty_manifest()
            base.update(data)
            return base
        except (OSError, ValueError):
            return _empty_manifest()

    def save_manifest(self, manifest: dict):
        self.ensure()
        _atomic_write_json(self.manifest_path, manifest)

    def load_state(self) -> dict:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def save_state(self, state: dict):
        self.ensure()
        _atomic_write_json(self.state_path, state)
