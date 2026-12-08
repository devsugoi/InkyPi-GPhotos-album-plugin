"""Parsing and validation of the plugin's settings.

InkyPi stores every plugin setting as a string, so everything here is
defensive: unknown or malformed values fall back to safe defaults instead of
raising, because the background scheduler reads settings of every instance.
"""
import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

PLUGIN_ID = "gphotos_album"
ALLOWED_HOSTS = {"photos.app.goo.gl", "photos.google.com"}
EXTRA_ALLOWED_HOSTS = set()  # populated by tests only

FIT_MODES = ("crop", "blur", "skip_portrait")
CROP_ANCHORS = ("auto", "center", "top")
VIDEO_MODES = ("thumbnail", "skip")
ORDERS = ("sequential", "shuffle")
MANUAL_ACTIONS = ("next", "previous", "random")
PLAY_ICON_POSITIONS = ("center", "top_left", "top_right", "bottom_left", "bottom_right")

MAX_ZOOM = 4.0
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _choice(value, allowed, default):
    value = str(value or "").strip().lower()
    return value if value in allowed else default


def _int(value, default=0, lo=None, hi=None):
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    if lo is not None:
        number = max(lo, number)
    if hi is not None:
        number = min(hi, number)
    return number


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


def parse_overrides(raw) -> dict:
    """Per-photo adjustments saved by the editor on the settings page.

    JSON object keyed by photo id:  {"<id>": {"m": "crop"|"blur", "x": 0..1, "y": 0..1,
    "z": 1..4, "h": true}}   m = fit mode, x/y = centre of the crop window as a
    fraction of the photo, z = zoom, h = hide. Anything malformed is dropped.
    """
    if isinstance(raw, dict):
        data = raw
    else:
        try:
            data = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
        except ValueError:
            return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for photo_id, ov in list(data.items())[:5000]:
        if not isinstance(photo_id, str) or len(photo_id) > 200 or not isinstance(ov, dict):
            continue
        clean = {}
        if str(ov.get("h")).lower() in ("1", "true"):
            clean["h"] = True
        if ov.get("m") in ("crop", "blur"):
            clean["m"] = ov["m"]
        try:
            if "x" in ov and "y" in ov:
                clean["x"] = _clamp(float(ov["x"]), 0.0, 1.0)
                clean["y"] = _clamp(float(ov["y"]), 0.0, 1.0)
                clean["z"] = _clamp(float(ov.get("z", 1.0)), 1.0, MAX_ZOOM)
        except (TypeError, ValueError):
            clean.pop("x", None); clean.pop("y", None); clean.pop("z", None)
        if clean:
            out[photo_id] = clean
    return out


_PHOTO_ID_RE = re.compile(r"^[\w\-]{1,200}$")


def normalize_url(url) -> str:
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    return url.rstrip("/")


def validate_album_url(url: str) -> str:
    """Return the normalized URL or raise ValueError with a user-facing message."""
    url = normalize_url(url)
    if not url:
        raise ValueError("Album link is required.")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in EXTRA_ALLOWED_HOSTS and parsed.scheme in ("http", "https"):
        return url
    if parsed.scheme != "https" or host not in ALLOWED_HOSTS:
        raise ValueError(
            "The album link must be a Google Photos share link "
            "(for example https://photos.app.goo.gl/...)."
        )
    return url


@dataclass(frozen=True)
class Options:
    album_url: str = ""
    sync_time: str = "00:00"
    sync_every_days: int = 1
    fit_mode: str = "crop"
    crop_anchor: str = "auto"
    videos: str = "thumbnail"
    play_icon: bool = False
    play_icon_position: str = "center"
    order: str = "sequential"
    max_photos: int = 0           # 0 = keep everything
    full_refresh_every: int = 0   # 0 = never
    display_width: int = 0        # 0 = auto-detect
    display_height: int = 0
    manual_action: str = "next"
    sync_now: bool = False
    photo_overrides: dict = field(default_factory=dict)
    show_photo: str = ""          # one-shot: show this photo id on the next refresh

    @classmethod
    def from_settings(cls, settings) -> "Options":
        s = settings or {}
        sync_time = str(s.get("sync_time") or "00:00").strip()
        if not _TIME_RE.match(sync_time):
            sync_time = "00:00"
        return cls(
            album_url=normalize_url(s.get("album_url")),
            sync_time=sync_time,
            sync_every_days=_int(s.get("sync_every_days"), 1, 1, 365),
            fit_mode=_choice(s.get("fit_mode"), FIT_MODES, "crop"),
            crop_anchor=_choice(s.get("crop_anchor"), CROP_ANCHORS, "auto"),
            videos=_choice(s.get("videos"), VIDEO_MODES, "thumbnail"),
            play_icon=_truthy(s.get("play_icon", "no")),
            play_icon_position=_choice(s.get("play_icon_position"), PLAY_ICON_POSITIONS, "center"),
            order=_choice(s.get("order"), ORDERS, "sequential"),
            max_photos=_int(s.get("max_photos"), 0, 0, 100000),
            full_refresh_every=_int(s.get("full_refresh_every"), 0, 0, 1000),
            display_width=_int(s.get("display_width"), 0, 0, 10000),
            display_height=_int(s.get("display_height"), 0, 0, 10000),
            manual_action=_choice(s.get("manual_action"), MANUAL_ACTIONS, "next"),
            sync_now=_truthy(s.get("sync_now", "no")),
            photo_overrides=parse_overrides(s.get("photo_overrides")),
            show_photo=(str(s.get("show_photo") or "").strip()
                        if _PHOTO_ID_RE.match(str(s.get("show_photo") or "").strip()) else ""),
        )

    def validate(self) -> str:
        """Return the normalized album URL, or raise ValueError."""
        return validate_album_url(self.album_url)

    @property
    def sync_hour_minute(self):
        hour, minute = self.sync_time.split(":")
        return int(hour), int(minute)


def effective_display_size(opts: Options, device_config):
    """Size (w, h) to render at: the panel's resolution, orientation-adjusted.

    The manual override (advanced setting) replaces the detected resolution.
    The override is entered in landscape terms, like the detected resolution.
    """
    if opts.display_width > 0 and opts.display_height > 0:
        width, height = opts.display_width, opts.display_height
    else:
        width, height = device_config.get_resolution()
    if device_config.get_config("orientation") == "vertical":
        width, height = height, width
    return int(width), int(height)
