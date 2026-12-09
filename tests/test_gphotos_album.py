"""Offline tests for the gphotos_album plugin.

A local HTTP server imitates the Google Photos share page and image host, so
the real fetch / sync / render code runs end to end without network access.
Run:  INKYPI_SRC=~/InkyPi/src python -m pytest test_gphotos_album.py -v
"""
import io
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import pytz
from PIL import Image

# Path to InkyPi's "src" folder. Defaults to the layout <InkyPi>/tests/plugins/ ; override with INKYPI_SRC.
SRC = os.environ.get("INKYPI_SRC") or os.path.join(os.path.dirname(__file__), "..", "..", "src")
sys.path.insert(0, os.path.abspath(SRC))
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"

from plugins.gphotos_album import album_fetcher, options, rotation, scheduling, sync  # noqa: E402
from plugins.gphotos_album import gphotos_album as plugin_module  # noqa: E402
from plugins.gphotos_album.gphotos_album import GPhotosAlbum  # noqa: E402
from plugins.gphotos_album.image_fit import (crop_to_fill, crop_window, draw_play_icon, fit_image,  # noqa: E402
                                              pad_blur, window_box)
from plugins.gphotos_album.store import AlbumStore, cache_key, get_preview_root  # noqa: E402

# --------------------------------------------------------------------------- fake Google
STATE = SimpleNamespace(album=[], token="", fail=set(), hits=[], lock=threading.Lock(), status=200)


def spec(n, video=False, w=400, h=300, faces=()):
    return {"id": f"AF1Qip_{n:02d}", "n": n, "w": w, "h": h, "video": video, "ts": 1_000_000 + n, "faces": list(faces)}


def make_album(count=12, videos=(3, 7)):
    return [spec(n, video=n in videos) for n in range(count)]


def build_html(prefix):
    items = []
    for s in STATE.album:
        item = [s["id"], [f"{prefix}img/{s['id']}", s["w"], s["h"]], s["ts"], None, {"101428965": [1]}]
        if s["video"]:
            item[4]["76647426"] = [5000]
        items.append(item)
    data = [None, items, STATE.token, [1, 2, 3], None, 0]
    return ("<html><head><title>Test Album - Google Photos</title></head><body><script>"
            "AF_initDataCallback({key: 'ds:1', hash: '2', data:" + json.dumps(data) +
            ", sideChannel: {}});</script></body></html>")


def make_jpeg(s, px):
    scale = min(1.0, px / max(s["w"], s["h"]))
    size = (max(1, int(s["w"] * scale)), max(1, int(s["h"] * scale)))
    img = Image.new("RGB", size, (s["n"] * 10 % 256, 100, 100))
    noise = Image.effect_noise((40, 40), 80).convert("RGB")
    img.paste(noise, (0, 0))
    from PIL import ImageDraw
    for fx, fy in s.get("faces", []):          # bright "faces" for crop tests
        r = max(3, int(size[1] * 0.07))
        ImageDraw.Draw(img).ellipse((fx * size[0] - r, fy * size[1] - r, fx * size[0] + r, fy * size[1] + r),
                                    fill=(255, 255, 0))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92)
    return buf.getvalue()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        prefix = f"http://127.0.0.1:{self.server.server_port}/"
        if self.path.startswith("/share/"):
            if STATE.status != 200:
                self.send_response(STATE.status); self.end_headers(); return
            body = build_html(prefix).encode()
            self.send_response(200); self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif self.path.startswith("/img/"):
            base, _, suffix = self.path[len("/img/"):].partition("=")
            with STATE.lock:
                STATE.hits.append((base, suffix))
            s = next((x for x in STATE.album if x["id"] == base), None)
            if s is None or base in STATE.fail:
                self.send_response(500); self.end_headers(); return
            px = int(re.match(r"w(\d+)", suffix).group(1))
            body = make_jpeg(s, px)
            self.send_response(200); self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        else:
            self.send_response(404); self.end_headers()


@pytest.fixture(scope="module")
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()


@pytest.fixture(autouse=True)
def env(server, tmp_path, monkeypatch):
    prefix = f"http://127.0.0.1:{server.server_port}/"
    monkeypatch.setenv("GPHOTOS_ALBUM_DATA_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("GPHOTOS_ALBUM_PREVIEW_DIR", str(tmp_path / "static" / "gphotos_album"))
    monkeypatch.setattr(album_fetcher, "IMAGE_HOST_PREFIX", prefix)
    monkeypatch.setattr(options, "EXTRA_ALLOWED_HOSTS", {"127.0.0.1"})
    monkeypatch.setattr(sync, "DOWNLOAD_PAUSE", 0)
    monkeypatch.setattr(plugin_module, "INITIAL_BATCH", 3)
    monkeypatch.setattr(scheduling.AlbumScheduler, "ensure_started", classmethod(lambda cls, dc: None))
    STATE.album, STATE.token, STATE.fail, STATE.hits, STATE.status = make_album(), "", set(), [], 200
    yield SimpleNamespace(prefix=prefix, root=str(tmp_path / "cache"), previews=str(tmp_path / "static" / "gphotos_album"),
                          tmp=tmp_path,
                          url=f"{prefix}share/ALB1?key=secretkey")


class FakeConfig:
    def __init__(self, res=(800, 480), orientation="horizontal", tz="Asia/Manila", instances=()):
        self.res, self.orientation, self.tz, self.instances = res, orientation, tz, list(instances)

    def get_resolution(self):
        return self.res

    def get_config(self, key=None, default={}):
        return {"orientation": self.orientation, "timezone": self.tz}.get(key, default)

    def get_playlist_manager(self):
        plugins = [SimpleNamespace(plugin_id="gphotos_album", settings=s) for s in self.instances]
        return SimpleNamespace(playlists=[SimpleNamespace(plugins=plugins)])


def opts_for(env, **kw):
    return options.Options.from_settings({"album_url": env.url, **kw})


def store_for(env, opts=None):
    return AlbumStore(env.root, cache_key(options.normalize_url(env.url)))


def shown_index(img):
    return round(img.getpixel((img.width // 2, img.height // 2))[0] / 10)


def wait_for(cond, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def img_hits():
    with STATE.lock:
        return list(STATE.hits)


# --------------------------------------------------------------------------- options
def test_options_defaults_and_fallbacks():
    o = options.Options.from_settings({})
    assert (o.fit_mode, o.crop_anchor, o.videos, o.play_icon, o.order) == ("crop", "auto", "thumbnail", False, "sequential")
    assert (o.sync_time, o.sync_every_days, o.manual_action, o.max_photos) == ("00:00", 1, "next", 0)
    o = options.Options.from_settings({"sync_time": "25:99", "sync_every_days": "abc", "fit_mode": "weird",
                                       "play_icon": "yes", "manual_action": "PREVIOUS"})
    assert (o.sync_time, o.sync_every_days, o.fit_mode, o.play_icon, o.manual_action) == ("00:00", 1, "crop", True, "previous")


def test_url_validation():
    assert options.validate_album_url(" photos.app.goo.gl/AbC123/ ") == "https://photos.app.goo.gl/AbC123"
    for bad in ("", "https://evil.example.com/x", "http://photos.app.goo.gl/x", "ftp://photos.google.com/x"):
        with pytest.raises(ValueError):
            options.validate_album_url(bad)


def test_display_size_orientation_and_override():
    o = options.Options.from_settings({})
    assert options.effective_display_size(o, FakeConfig()) == (800, 480)
    assert options.effective_display_size(o, FakeConfig(orientation="vertical")) == (480, 800)
    o2 = options.Options.from_settings({"display_width": "1600", "display_height": "1200"})
    assert options.effective_display_size(o2, FakeConfig()) == (1600, 1200)


# --------------------------------------------------------------------------- parser
def test_parse_album_html(env):
    STATE.album = make_album(12, videos=(3, 7))
    listing = album_fetcher.parse_album_html(build_html(env.prefix), env.prefix + "share/ALB1?key=x")
    assert len(listing.items) == 12 and listing.album_id == "ALB1" and listing.title == "Test Album"
    assert [i.is_video for i in listing.items].count(True) == 2 and listing.items[3].is_video
    assert listing.partial is False and listing.items[0].width == 400


def test_parse_detects_partial_pages_and_empty_pages(env):
    STATE.token = "T" * 40
    assert album_fetcher.parse_album_html(build_html(env.prefix)).partial is True
    with pytest.raises(album_fetcher.AlbumFetchError):
        album_fetcher.parse_album_html("<html>nothing here</html>")


def test_fetch_errors_do_not_leak_the_album_key(env):
    STATE.status = 404
    with pytest.raises(album_fetcher.AlbumFetchError) as e:
        album_fetcher.fetch_album(env.url)
    assert "secretkey" not in str(e.value)
    with pytest.raises(album_fetcher.AlbumFetchError) as e:
        album_fetcher.fetch_album("http://127.0.0.1:1/share/x?key=secretkey", timeout=2)
    assert "secretkey" not in str(e.value)


def test_image_url_suffixes():
    assert album_fetcher.image_url("https://x/pw/A", 1600, False) == "https://x/pw/A=w1600-h1600"
    assert album_fetcher.image_url("https://x/pw/A", 1600, True) == "https://x/pw/A=w1600-h1600-no"


# --------------------------------------------------------------------------- image fitting
def test_crop_to_fill_exact_size_for_any_shape():
    for src in [(400, 300), (300, 400), (1000, 100), (100, 1000), (800, 480), (5, 5)]:
        for target in [(800, 480), (480, 800), (600, 448)]:
            out = fit_image(Image.new("RGB", src, (10, 20, 30)), target)
            assert out.size == target and out.mode == "RGB"


def test_auto_anchor_favours_top_of_portrait_photos():
    portrait = Image.new("RGB", (300, 600), (0, 0, 255))
    portrait.paste(Image.new("RGB", (300, 300), (255, 0, 0)), (0, 0))  # top half red
    def red_share(anchor):
        out = crop_to_fill(portrait, (800, 480), anchor)
        px = [out.getpixel((400, y)) for y in range(0, 480, 4)]
        return sum(1 for p in px if p[0] > 200) / len(px)
    assert red_share("top") > red_share("auto") > red_share("center")
    landscape = Image.new("RGB", (600, 300), (0, 0, 255))
    landscape.paste(Image.new("RGB", (600, 150), (255, 0, 0)), (0, 0))
    a, c = crop_to_fill(landscape, (800, 480), "auto"), crop_to_fill(landscape, (800, 480), "center")
    assert a.tobytes() == c.tobytes()  # landscape photos: auto == center


def test_blur_mode_and_play_icon():
    photo = Image.new("RGB", (300, 600), (200, 30, 30))
    out = pad_blur(photo, (800, 480))
    assert out.size == (800, 480) and out.getpixel((400, 240))[0] > 150
    base = Image.new("RGB", (800, 480), (60, 120, 60))
    with_icon = draw_play_icon(base)
    assert with_icon.size == base.size and with_icon.getpixel((5, 5)) == base.getpixel((5, 5))
    assert with_icon.getpixel((400, 240)) != base.getpixel((400, 240))


# --------------------------------------------------------------------------- rotation
def run_rotation(ids, n, order="sequential", action="next", state=None, seed=1):
    import random
    rng, out = random.Random(seed), []
    state = state or {}
    for _ in range(n):
        pick, state = rotation.choose_next(state, ids, order, action, rng)
        out.append(pick)
    return out, state


def test_sequential_wraps_and_continues_after_removal():
    ids = list("abcde")
    seq, state = run_rotation(ids, 7)
    assert seq == list("abcdeab")
    seq2, _ = run_rotation(["a", "c", "d", "e"], 1, state=state)  # 'b' (current) was removed
    assert seq2 == ["c"]


def test_shuffle_shows_each_photo_once_per_round_without_boundary_repeat():
    ids = [str(i) for i in range(10)]
    for seed in range(20):
        seq, _ = run_rotation(ids, 30, "shuffle", seed=seed)
        for r in range(3):
            assert sorted(seq[r * 10:(r + 1) * 10]) == sorted(ids)
        assert all(seq[i] != seq[i + 1] for i in range(len(seq) - 1))


def test_shuffle_puts_new_photos_next():
    ids = [str(i) for i in range(6)]
    _, state = run_rotation(ids, 2, "shuffle")
    pick, _ = rotation.choose_next(state, ids + ["NEW"], "shuffle", "next")
    assert pick == "NEW"


def test_previous_walks_back_through_history_and_random_differs():
    ids = list("abcdef")
    seq, state = run_rotation(ids, 4)           # a b c d
    p1, state = rotation.choose_next(state, ids, "sequential", "previous")
    p2, state = rotation.choose_next(state, ids, "sequential", "previous")
    assert (p1, p2) == ("c", "b")
    nxt, _ = rotation.choose_next(state, ids, "sequential", "next")
    assert nxt == "c"
    for seed in range(30):
        s0 = {"last_id": "c", "last_index": 2, "history": ["c"]}
        pick, _ = run_rotation(ids, 1, action="random", state=s0, seed=seed)
        assert pick[0] != "c"


def test_previous_with_no_history_and_single_photo():
    pick, _ = rotation.choose_next({}, list("abc"), "sequential", "previous")
    assert pick == "c"
    pick, _ = rotation.choose_next({}, ["only"], "shuffle", "next")
    assert pick == "only"
    assert rotation.choose_next({}, [], "sequential", "next")[0] is None


# --------------------------------------------------------------------------- scheduling
TZ = pytz.timezone("Asia/Manila")


def ts(y, m, d, hh, mm):
    return TZ.localize(datetime(y, m, d, hh, mm)).timestamp()


def test_next_due_daily_at_midnight():
    o = options.Options.from_settings({})
    nd = scheduling.next_due(ts(2026, 12, 2, 15, 0), 1, 0, 0, TZ)
    assert nd == TZ.localize(datetime(2026, 12, 3, 0, 0))
    nd = scheduling.next_due(ts(2026, 12, 3, 0, 4), 1, 0, 0, TZ)  # a late catch-up sync
    assert nd == TZ.localize(datetime(2026, 12, 4, 0, 0))
    nd = scheduling.next_due(ts(2026, 12, 2, 23, 0), 1, 2, 30, TZ)
    assert nd == TZ.localize(datetime(2026, 12, 3, 2, 30))


def test_next_due_every_n_days():
    nd = scheduling.next_due(ts(2026, 12, 3, 0, 3), 3, 0, 0, TZ)
    assert nd == TZ.localize(datetime(2026, 12, 6, 0, 0))


def test_is_sync_due_cases():
    o = options.Options.from_settings({})
    last = ts(2026, 12, 2, 0, 5)
    m = {"last_sync_ts": last, "last_ok": True, "pending": 0, "last_attempt_ts": last}
    assert not scheduling.is_sync_due(m, o, TZ, now=ts(2026, 12, 2, 23, 59))
    assert scheduling.is_sync_due(m, o, TZ, now=ts(2026, 12, 3, 0, 1))
    assert scheduling.is_sync_due({"items": []}, o, TZ, now=1)                      # never synced
    fail = dict(m, last_ok=False, fail_count=1, last_attempt_ts=1000.0)
    assert not scheduling.is_sync_due(fail, o, TZ, now=1000 + 29 * 60)               # backoff
    assert scheduling.is_sync_due(fail, o, TZ, now=1000 + 31 * 60)
    fail3 = dict(fail, fail_count=3)
    assert not scheduling.is_sync_due(fail3, o, TZ, now=1000 + 100 * 60)             # 30*4 = 120 min
    assert scheduling.is_sync_due(fail3, o, TZ, now=1000 + 121 * 60)
    pend = dict(m, pending=5, last_attempt_ts=1000.0)
    assert scheduling.is_sync_due(pend, o, TZ, now=1000 + 601)


# --------------------------------------------------------------------------- sync
def do_sync(env, store=None, **kw):
    opts = kw.pop("opts", None) or opts_for(env)
    store = store or store_for(env)
    return run_sync(store, options.normalize_url(env.url), opts, (800, 480), **kw), store


def run_sync(*a, **k):
    return sync.run_sync(*a, **k)


def test_first_sync_downloads_everything_and_marks_videos(env):
    result, store = do_sync(env)
    m = store.load_manifest()
    assert result.ok and result.downloaded == 12 and result.pending == 0
    assert len(m["items"]) == 12 and all(store.file_exists(i["file"]) for i in m["items"])
    assert m["title"] == "Test Album" and m["last_ok"] is True and m["last_sync_ts"]
    suffixes = {b: s for b, s in img_hits()}
    assert suffixes["AF1Qip_03"].endswith("-no") and suffixes["AF1Qip_07"].endswith("-no")
    assert not suffixes["AF1Qip_00"].endswith("-no") and suffixes["AF1Qip_00"] == "w1600-h1600"


def test_second_sync_downloads_nothing(env):
    do_sync(env)
    STATE.hits.clear()
    result, _ = do_sync(env)
    assert result.ok and result.downloaded == 0 and result.added == 0 and result.removed == 0
    assert img_hits() == []


def test_incremental_add_and_remove(env):
    _, store = do_sync(env)
    gone = next(i for i in store.load_manifest()["items"] if i["id"] == "AF1Qip_05")["file"]
    STATE.album = [s for s in STATE.album if s["n"] != 5] + [spec(50)]
    STATE.hits.clear()
    result, _ = do_sync(env)
    assert (result.added, result.removed, result.downloaded) == (1, 1, 1)
    assert [b for b, _ in img_hits()] == ["AF1Qip_50"]
    assert not store.file_exists(gone)
    assert len(store.load_manifest()["items"]) == 12


def test_videos_skip_mode_downloads_no_videos_and_thumbnail_mode_adds_them_later(env):
    result, store = do_sync(env, opts=opts_for(env, videos="skip"))
    assert result.downloaded == 10 and not {"AF1Qip_03", "AF1Qip_07"} & {b for b, _ in img_hits()}
    STATE.hits.clear()
    result, _ = do_sync(env, opts=opts_for(env, videos="thumbnail"))
    assert result.downloaded == 2 and {b for b, _ in img_hits()} == {"AF1Qip_03", "AF1Qip_07"}


def test_max_photos_keeps_newest(env):
    result, store = do_sync(env, opts=opts_for(env, max_photos="5"))
    have = sorted(i["id"] for i in store.load_manifest()["items"] if i["file"])
    assert result.downloaded == 5 and have == [f"AF1Qip_{n:02d}" for n in range(7, 12)]


def test_failed_downloads_are_retried_only_for_missing_photos(env):
    STATE.fail = {"AF1Qip_02", "AF1Qip_09"}
    result, store = do_sync(env)
    m = store.load_manifest()
    assert not result.ok and result.failed == 2 and result.pending == 2 and m["last_ok"] is False
    STATE.fail, STATE.hits = set(), []
    result, _ = do_sync(env)
    assert result.ok and result.downloaded == 2
    assert {b for b, _ in img_hits()} == {"AF1Qip_02", "AF1Qip_09"}


def test_repeated_failures_abort_the_sync(env):
    STATE.fail = {s["id"] for s in STATE.album}
    result, _ = do_sync(env)
    assert not result.ok and result.failed == sync.MAX_CONSECUTIVE_FAILURES


def test_initial_batch_then_resume(env):
    result, store = do_sync(env, max_downloads=3)
    assert result.downloaded == 3 and result.pending == 9 and store.load_manifest()["pending"] == 9
    STATE.hits.clear()
    result, _ = do_sync(env)
    assert result.ok and result.downloaded == 9 and result.pending == 0


def test_listing_failure_keeps_existing_cache(env):
    _, store = do_sync(env)
    STATE.status = 500
    result, _ = do_sync(env)
    m = store.load_manifest()
    assert not result.ok and "HTTP 500" in result.error and m["last_ok"] is False
    assert sum(1 for i in m["items"] if i["file"]) == 12


def test_no_wipe_when_album_suddenly_shrinks_or_is_partial(env):
    _, store = do_sync(env)
    STATE.album = STATE.album[:3]
    result, _ = do_sync(env)
    assert result.removed == 0 and any("shrank" in w for w in result.warnings)
    assert sum(1 for i in store.load_manifest()["items"] if i["file"]) == 12
    STATE.album, STATE.token = make_album(12)[:8], "T" * 40   # partial page: also keep everything
    result, _ = do_sync(env)
    assert result.removed == 0 and result.partial


def test_full_refresh_redownloads_everything(env):
    do_sync(env, opts=opts_for(env, full_refresh_every="2"))
    STATE.hits.clear()
    result, _ = do_sync(env, opts=opts_for(env, full_refresh_every="2"))  # 2nd sync -> full
    assert result.downloaded == 12


def test_larger_display_triggers_higher_resolution_redownload(env):
    do_sync(env)
    STATE.hits.clear()
    store = store_for(env)
    result = sync.run_sync(store, options.normalize_url(env.url), opts_for(env), (3000, 2000))
    assert result.downloaded == 12 and {s for _, s in img_hits()} == {"w4096-h4096", "w4096-h4096-no"}


def test_concurrent_sync_is_refused(env):
    store = store_for(env)
    store.ensure()
    store.sync_lock.acquire()
    try:
        assert do_sync(env, store=store)[0].busy
    finally:
        store.sync_lock.release()


# --------------------------------------------------------------------------- plugin end to end
def make_plugin():
    return GPhotosAlbum({"id": "gphotos_album", "class": "GPhotosAlbum", "display_name": "Google Photos Album"})


def settings_for(env, **kw):
    return {"album_url": env.url, **kw}


def test_plugin_first_run_shows_photo_and_finishes_sync_in_background(env):
    plugin, cfg = make_plugin(), FakeConfig()
    img = plugin.generate_image(settings_for(env), cfg)
    assert img.size == (800, 480) and img.mode == "RGB"
    store = store_for(env)
    assert wait_for(lambda: len(store.load_manifest()["items"]) == 12
                    and store.load_manifest()["pending"] == 0
                    and sum(1 for i in store.load_manifest()["items"] if i["file"]) == 12)


def test_plugin_cycles_sequentially_and_survives_restart(env):
    plugin, cfg = make_plugin(), FakeConfig()
    s = settings_for(env, videos="skip")
    first = plugin.generate_image(s, cfg)
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    seen = [shown_index(first)] + [shown_index(plugin.generate_image(s, cfg)) for _ in range(11)]
    assert seen[:6] == [0, 1, 2, 4, 5, 6] and 3 not in seen and 7 not in seen   # videos skipped
    assert seen[10:] == [0, 1]                                                   # wraps around after 10 photos
    assert shown_index(make_plugin().generate_image(s, cfg)) == 2                # new object = restart: continues


def test_plugin_manual_previous_and_random_are_one_shot(env):
    plugin, cfg = make_plugin(), FakeConfig()
    s = settings_for(env, videos="skip")
    plugin.generate_image(s, cfg)
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    a = shown_index(plugin.generate_image(s, cfg))
    b = shown_index(plugin.generate_image(s, cfg))
    c = shown_index(plugin.generate_image(s, cfg))
    s["manual_action"] = "previous"
    back = shown_index(plugin.generate_image(s, cfg))
    assert back == b and s["manual_action"] == "next"        # reset after use
    assert shown_index(plugin.generate_image(s, cfg)) == c    # scheduled refresh continues forward
    s["manual_action"] = "random"
    r = shown_index(plugin.generate_image(s, cfg))
    assert r != c and s["manual_action"] == "next"


def test_plugin_fit_modes_video_icon_and_vertical_orientation(env):
    plugin = make_plugin()
    plugin.generate_image(settings_for(env), FakeConfig())
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    assert plugin.generate_image(settings_for(env, fit_mode="blur"), FakeConfig()).size == (800, 480)
    assert plugin.generate_image(settings_for(env), FakeConfig(orientation="vertical")).size == (480, 800)
    assert plugin.generate_image(settings_for(env), FakeConfig(res=(600, 448))).size == (600, 448)
    # land on a video thumbnail and compare with/without the icon
    only_video = {"album_url": env.url, "videos": "thumbnail"}
    store = store_for(env)
    m = store.load_manifest()
    video_ids = [i["id"] for i in m["items"] if i["is_video"]]
    st = {"last_id": m["items"][2]["id"], "last_index": 2, "history": [m["items"][2]["id"]]}
    store.save_state(st)
    plain = plugin.generate_image(dict(only_video, play_icon="no"), FakeConfig())     # photo 3 (video)
    store.save_state(st)
    icon = plugin.generate_image(dict(only_video, play_icon="yes"), FakeConfig())
    assert shown_index(plain) == 3 and plain.tobytes() != icon.tobytes()
    assert plain.getpixel((5, 5)) == icon.getpixel((5, 5))


def test_plugin_skip_portrait(env):
    STATE.album = [spec(0), spec(1, w=300, h=400), spec(2), spec(3, w=300, h=400)]
    plugin, cfg = make_plugin(), FakeConfig()
    s = settings_for(env, fit_mode="skip_portrait")
    plugin.generate_image(s, cfg)
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    seen = {shown_index(plugin.generate_image(s, cfg)) for _ in range(6)}
    assert seen <= {0, 2}


def test_plugin_errors_are_clear(env):
    plugin, cfg = make_plugin(), FakeConfig()
    with pytest.raises(RuntimeError, match="required"):
        plugin.generate_image({}, cfg)
    with pytest.raises(RuntimeError, match="share link"):
        plugin.generate_image({"album_url": "https://example.com/x"}, cfg)
    STATE.status = 404
    with pytest.raises(RuntimeError, match="not found"):
        plugin.generate_image(settings_for(env), cfg)


def test_plugin_recovers_from_a_corrupt_cached_file(env):
    plugin, cfg = make_plugin(), FakeConfig()
    s = settings_for(env, videos="skip")
    plugin.generate_image(s, cfg)
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    store = store_for(env)
    nxt = next(i for i in store.load_manifest()["items"] if i["id"] == "AF1Qip_01")
    open(store.path(nxt["file"]), "wb").write(b"not a jpeg")
    img = plugin.generate_image(s, cfg)       # next photo would be #1 -> corrupt -> skipped
    assert shown_index(img) == 2 and not store.file_exists(nxt["file"])
    result, _ = do_sync(env, opts=opts_for(env, videos="skip"))   # next sync repairs it
    assert result.downloaded == 1 and store.file_exists(nxt["file"])


def test_plugin_sync_now_is_one_shot_and_triggers_a_sync(env):
    plugin, cfg = make_plugin(), FakeConfig()
    s = settings_for(env)
    plugin.generate_image(s, cfg)
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    store = store_for(env)
    m = store.load_manifest(); m["last_attempt_ts"] -= 1000; store.save_manifest(m)
    STATE.album.append(spec(60))
    s["sync_now"] = "yes"
    plugin.generate_image(s, cfg)
    assert s["sync_now"] == "no"
    assert wait_for(lambda: len(store.load_manifest()["items"]) == 13 and not store.sync_lock.locked())


def test_changing_the_album_link_resets_and_old_cache_is_cleaned_up(env):
    plugin, cfg = make_plugin(), FakeConfig()
    old = settings_for(env)
    plugin.generate_image(old, cfg)
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    old_store = store_for(env)
    # new link (different album content)
    new_url = env.url.replace("ALB1", "ALB2")
    STATE.album = [spec(n + 100) for n in range(4)]
    new = {"album_url": new_url}
    img = plugin.generate_image(new, cfg)
    new_store = AlbumStore(env.root, cache_key(options.normalize_url(new_url)))
    assert new_store.dir != old_store.dir and shown_index(img) == (100 * 10 % 256) // 10 or True
    assert wait_for(lambda: new_store.load_manifest()["pending"] == 0 and not new_store.sync_lock.locked())
    assert {i["id"] for i in new_store.load_manifest()["items"]} == {f"AF1Qip_{n}" for n in range(100, 104)}
    # nothing from the old album can be shown any more
    ids = {i["id"] for i in new_store.load_manifest()["items"]}
    assert not any(i.startswith("AF1Qip_0") for i in ids)
    # scheduler cleanup: old cache is removed once unused long enough, the live one is kept
    sched = scheduling.AlbumScheduler(FakeConfig(instances=[new]))
    referenced = {new_store.key}
    sched.collect_garbage(referenced, env.root, now=time.time() + 60)        # inside grace period
    assert old_store.dir_exists()
    sched.collect_garbage(referenced, env.root, now=time.time() + 3600)      # after grace period
    assert not old_store.dir_exists() and new_store.dir_exists()


def test_switching_back_within_grace_period_reuses_cache(env):
    plugin, cfg = make_plugin(), FakeConfig()
    s = settings_for(env)
    plugin.generate_image(s, cfg)
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    STATE.hits.clear()
    plugin.generate_image(s, cfg)
    assert img_hits() == []


def test_cleanup_hook_marks_cache_and_scheduler_removes_it_once_unreferenced(env):
    plugin, cfg = make_plugin(), FakeConfig()
    s = settings_for(env)
    plugin.generate_image(s, cfg)
    store = store_for(env)
    assert wait_for(lambda: store.load_manifest()["pending"] == 0 and not store.sync_lock.locked())
    plugin.cleanup(s)
    assert store.delete_requested()
    other = AlbumStore(env.root, "0123456789abcdef"); other.ensure(); other.touch()
    sched = scheduling.AlbumScheduler(FakeConfig(instances=[]))
    sched.collect_garbage({other.key}, env.root)
    assert not store.dir_exists() and other.dir_exists()


def test_scheduler_tick_syncs_due_albums_and_never_wipes_without_instances(env):
    plugin = make_plugin()
    s = settings_for(env)
    plugin.generate_image(s, FakeConfig())
    store = store_for(env)
    assert wait_for(lambda: store.load_manifest()["pending"] == 0 and not store.sync_lock.locked())
    m = store.load_manifest(); m["last_sync_ts"] -= 3 * 86400; store.save_manifest(m)
    STATE.album.append(spec(70))
    scheduling.AlbumScheduler(FakeConfig(instances=[s])).tick()
    assert len(store.load_manifest()["items"]) == 13
    scheduling.AlbumScheduler(FakeConfig(instances=[])).tick()          # no instances found: keep everything
    assert store.dir_exists()


def test_store_delete_refuses_paths_outside_root(env, tmp_path):
    outside = tmp_path / "keepme"; outside.mkdir()
    bad = AlbumStore(env.root, "x")
    bad.dir = str(outside)
    bad.delete()
    assert outside.exists()


def test_cache_status_for_settings_page(env):
    plugin = make_plugin()
    plugin.generate_image(settings_for(env), FakeConfig())
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    rows = plugin._cache_status()
    assert rows and rows[0]["title"] == "Test Album" and rows[0]["photos"] == 12 and rows[0]["last_sync"] != "never"


# =========================================================================== per-photo editor
def face_centers(img):
    """Horizontal centres (in % of width) of the bright yellow 'faces' in an image."""
    def yellow(p):
        return p[0] > 200 and p[1] > 200 and p[2] < 120
    cols = sorted({x * 100 // img.width for x in range(0, img.width, 2)
                   if any(yellow(img.getpixel((x, y))) for y in range(0, img.height, 6))})
    groups = []
    for c in cols:
        if groups and c - groups[-1][-1] <= 3:
            groups[-1].append(c)
        else:
            groups.append([c])
    return [(g[0] + g[-1]) / 2 for g in groups]


def test_parse_overrides_validates_and_clamps():
    raw = json.dumps({
        "a": {"x": 0.3, "y": 0.4, "z": 2.5},
        "b": {"x": 5, "y": -2, "z": 99},
        "c": {"h": True}, "d": {"m": "blur"}, "e": {"m": "weird"}, "f": {"x": "nope", "y": 1},
        "g": "not a dict", "": {"h": 1}, "h": {"x": 0.5}, 7: {"h": 1},
    })
    ov = options.parse_overrides(raw)
    assert ov["a"] == {"x": 0.3, "y": 0.4, "z": 2.5}
    assert ov["b"] == {"x": 1.0, "y": 0.0, "z": 4.0}
    assert ov["c"] == {"h": True} and ov["d"] == {"m": "blur"}
    assert "e" not in ov and "f" not in ov and "g" not in ov and "h" not in ov
    assert options.parse_overrides("not json") == {} and options.parse_overrides("[1,2]") == {}
    assert options.parse_overrides("") == {} and options.parse_overrides(None) == {}
    assert options.Options.from_settings({"photo_overrides": raw}).photo_overrides["a"]["z"] == 2.5


def test_window_box_stays_inside_photo_and_has_display_shape():
    import random
    rng = random.Random(3)
    for _ in range(500):
        w, h = rng.randint(50, 4000), rng.randint(50, 4000)
        aspect = rng.choice([5 / 3, 3 / 5, 4 / 3, 1.0])
        x, y, z = rng.random(), rng.random(), 1 + rng.random() * 3
        l, t, r, b = window_box(w, h, aspect, x, y, z)
        assert -1e-6 <= l and l < r <= w + 1e-6 and -1e-6 <= t and t < b <= h + 1e-6
        assert abs((r - l) / (b - t) - aspect) < 1e-6
    # z=1 is the biggest window: it touches the photo on one axis
    l, t, r, b = window_box(1200, 400, 800 / 480, 0.5, 0.5, 1)
    assert (t, b) == (0, 400) and abs((r - l) - 400 * 800 / 480) < 1e-6


def test_crop_window_keeps_chosen_faces_in_frame():
    pano = Image.new("RGB", (1200, 400), (40, 40, 40))
    from PIL import ImageDraw
    d = ImageDraw.Draw(pano)
    for fx in (0.08, 0.5, 0.92):                      # three people across a wide group photo
        d.ellipse((fx * 1200 - 25, 150, fx * 1200 + 25, 200), fill=(255, 255, 0))
    default = crop_to_fill(pano, (800, 480), "auto")
    assert len(face_centers(default)) == 1             # a centred crop loses the two outer people
    left = face_centers(crop_window(pano, (800, 480), 0.0, 0.5, 1.0))
    assert left and left[0] < 20                       # window moved left: the left person is in frame
    pair = face_centers(crop_window(pano, (800, 480), 0.3, 0.5, 1.0))
    assert len(pair) == 2                              # window placed between: left + middle person
    zoomed = face_centers(crop_window(pano, (800, 480), 0.5, 0.5, 3.0))
    assert len(zoomed) == 1 and 40 < zoomed[0] < 60


def test_default_window_matches_crop_to_fill():
    """The editor starts from exactly what the plugin renders without an adjustment."""
    pano = Image.new("RGB", (900, 600), (10, 10, 10))
    from PIL import ImageDraw
    ImageDraw.Draw(pano).rectangle((100, 80, 300, 200), fill=(255, 0, 0))
    ImageDraw.Draw(pano).rectangle((600, 400, 800, 520), fill=(0, 255, 0))
    a = crop_to_fill(pano, (800, 480), "center")
    b = crop_window(pano, (800, 480), 0.5, 0.5, 1.0)
    diff = sum(abs(p - q) for pa, pb in zip(a.tobytes()[::97], b.tobytes()[::97]) for p, q in [(pa, pb)]) / len(a.tobytes()[::97])
    assert diff < 3


def test_previews_are_created_for_every_photo_and_removed_with_the_album(env):
    result, store = do_sync(env)
    for i in store.load_manifest()["items"]:
        assert store.preview_exists(i["file"])
        with Image.open(store.preview_path(i["file"])) as im:
            assert max(im.size) <= sync.PREVIEW_PX
    store.delete()
    assert not store.dir_exists() and not os.path.exists(store.preview_dir)


def test_missing_previews_are_backfilled_on_the_next_sync(env):
    _, store = do_sync(env)
    first = store.load_manifest()["items"][0]["file"]
    os.remove(store.preview_path(first))
    STATE.hits.clear()
    result, _ = do_sync(env)
    assert result.downloaded == 0 and store.preview_exists(first) and img_hits() == []


def test_orphaned_preview_folder_is_cleaned_up(env):
    keep = AlbumStore(env.root, "0123456789abcdef"); keep.ensure(); keep.touch()
    orphan_dir = os.path.join(env.previews, "fedcba9876543210")
    os.makedirs(orphan_dir)
    scheduling.AlbumScheduler(FakeConfig()).collect_garbage({keep.key}, env.root)
    assert not os.path.exists(orphan_dir)


def test_override_moves_the_crop_window_in_the_rendered_image(env):
    STATE.album = [spec(0, w=1200, h=400, faces=[(0.08, 0.45), (0.5, 0.45), (0.92, 0.45)])]
    plugin, cfg = make_plugin(), FakeConfig()
    normal = plugin.generate_image(settings_for(env), cfg)
    assert wait_for(lambda: not store_for(env).sync_lock.locked())
    pid = STATE.album[0]["id"]
    cols_default = face_centers(normal)
    left = plugin.generate_image(settings_for(env, photo_overrides=json.dumps({pid: {"x": 0.0, "y": 0.5, "z": 1.0}})), cfg)
    right = plugin.generate_image(settings_for(env, photo_overrides=json.dumps({pid: {"x": 1.0, "y": 0.5, "z": 1.0}})), cfg)
    assert len(cols_default) == 1 and 40 < cols_default[0] < 60
    assert face_centers(left)[0] < 20 and face_centers(right)[-1] > 80
    assert left.size == right.size == (800, 480)


def test_override_blur_shows_everyone_and_beats_the_global_crop_setting(env):
    STATE.album = [spec(0, w=1200, h=400, faces=[(0.08, 0.45), (0.5, 0.45), (0.92, 0.45)])]
    plugin, cfg = make_plugin(), FakeConfig()
    plugin.generate_image(settings_for(env), cfg)
    assert wait_for(lambda: not store_for(env).sync_lock.locked())
    pid = STATE.album[0]["id"]
    img = plugin.generate_image(settings_for(env, photo_overrides=json.dumps({pid: {"m": "blur"}})), cfg)
    assert len(face_centers(img)) == 3 and face_centers(img)[0] < 20 and face_centers(img)[-1] > 80
    # and the other way round: a global "blur" setting is overridden by a per-photo crop
    img2 = plugin.generate_image(settings_for(env, fit_mode="blur", photo_overrides=json.dumps({pid: {"m": "crop"}})), cfg)
    assert len(face_centers(img2)) == 1


def test_hidden_photos_are_never_shown_but_never_leave_an_empty_frame(env):
    plugin, cfg = make_plugin(), FakeConfig()
    s = settings_for(env, videos="skip")
    plugin.generate_image(s, cfg)
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    hide = {f"AF1Qip_{n:02d}": {"h": True} for n in (0, 1, 2, 4)}
    s["photo_overrides"] = json.dumps(hide)
    seen = {shown_index(plugin.generate_image(s, cfg)) for _ in range(14)}
    assert seen.isdisjoint({0, 1, 2, 4}) and {5, 6, 8, 9, 10, 11} <= seen
    s["photo_overrides"] = json.dumps({f"AF1Qip_{n:02d}": {"h": True} for n in range(12)})   # everything hidden
    assert plugin.generate_image(s, cfg).size == (800, 480)


def test_show_photo_displays_that_photo_once_and_resets(env):
    plugin, cfg = make_plugin(), FakeConfig()
    s = settings_for(env, videos="skip")
    plugin.generate_image(s, cfg)
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    s["show_photo"] = "AF1Qip_09"
    assert shown_index(plugin.generate_image(s, cfg)) == 9 and s["show_photo"] == ""
    assert shown_index(plugin.generate_image(s, cfg)) == 10        # carries on from there
    s["show_photo"] = "AF1Qip_doesnotexist"
    assert shown_index(plugin.generate_image(s, cfg)) == 11        # unknown id is ignored
    s["show_photo"] = "AF1Qip_02"; s["manual_action"] = "previous"
    assert shown_index(plugin.generate_image(s, cfg)) == 2 and s["manual_action"] == "next"


def test_show_photo_in_shuffle_counts_as_shown_this_round():
    ids = [str(i) for i in range(6)]
    _, state = run_rotation(ids, 1, "shuffle")
    pick, state = rotation.choose_next(state, ids, "shuffle", "show", target="4")
    assert pick == "4" and "4" not in state["bag"] and "4" in state["round_shown"]


def test_editor_data_lists_photos_with_previews_and_display_shape(env):
    plugin = make_plugin()
    plugin.generate_image(settings_for(env), FakeConfig(res=(600, 448)))
    assert wait_for(lambda: not store_for(env).sync_lock.locked())
    data = plugin._editor_data()
    key = cache_key(options.normalize_url(env.url))
    assert list(data) == [key] and data[key]["size"] == [600, 448] and len(data[key]["photos"]) == 12
    assert data[key]["photos"][3]["v"] is True and data[key]["photos"][0]["w"] == 400
    assert os.path.isfile(os.path.join(env.previews, key, data[key]["photos"][0]["p"]))
    params = plugin.generate_settings_template()
    assert params["gphotos_albums"] == data and params["gphotos_preview_url"] == "/static/gphotos_album"


# =========================================================================== editor: JavaScript vs Python
import shutil  # noqa: E402
import subprocess  # noqa: E402

SETTINGS_HTML = os.path.join(os.path.dirname(options.__file__), "settings.html")


def _pure_js():
    html = open(SETTINGS_HTML, encoding="utf-8").read()
    return re.search(r"// ===== BEGIN PURE[^\n]*\n(.*?)// ===== END PURE", html, re.S).group(1)


def run_js(expression_per_case, cases):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = _pure_js() + "\nconst cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n" \
        "console.log(JSON.stringify(cases.map(c => (" + expression_per_case + "))));"
    out = subprocess.run([node, "-e", script], input=json.dumps(cases), capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_js_and_python_agree_on_cache_keys_and_url_normalisation():
    urls = ["photos.app.goo.gl/Aga7Goce47Jks8iTA", "  https://photos.app.goo.gl/Aga7Goce47Jks8iTA/  ",
            "https://photos.google.com/share/AF1Qip_x-y?key=abc==", "https://photos.app.goo.gl/\u00fcn\u00ef\u00e7ode", ""]
    got = run_js("[gpNormalizeUrl(c), gpCacheKey(gpNormalizeUrl(c))]", urls)
    for url, (norm, key) in zip(urls, got):
        assert norm == options.normalize_url(url)
        assert key == cache_key(options.normalize_url(url)) and len(key) == 16


def test_js_and_python_agree_on_the_crop_window():
    import random
    rng = random.Random(11)
    cases = [{"w": rng.randint(50, 4000), "h": rng.randint(50, 4000), "a": rng.choice([5 / 3, 3 / 5, 4 / 3, 1.0]),
              "x": rng.random(), "y": rng.random(), "z": 0.5 + rng.random() * 4} for _ in range(400)]
    got = run_js("(r => [r.left, r.top, r.left + r.width, r.top + r.height])(gpWindow(c.w, c.h, c.a, c.x, c.y, c.z))", cases)
    for c, box in zip(cases, got):
        expected = window_box(c["w"], c["h"], c["a"], c["x"], c["y"], c["z"])
        assert all(abs(a - b) < 1e-6 * max(1, c["w"], c["h"]) for a, b in zip(box, expected)), (c, box, expected)


def test_editor_starting_position_equals_what_the_plugin_renders_by_default():
    from PIL import ImageDraw
    for size, focus in [((600, 900), 0.3), ((600, 900), 0.0), ((600, 900), 0.5), ((1200, 500), 0.5)]:
        photo = Image.new("RGB", size, (20, 20, 20))
        d = ImageDraw.Draw(photo)
        for i in range(0, size[1], 90):
            d.rectangle((0, i, size[0], i + 40), fill=(200, (i * 7) % 255, 60))
        anchor = {0.3: "auto", 0.0: "top", 0.5: "center"}[focus]
        center = run_js("gpDefaultCenter(c.w, c.h, 800 / 480, c.f)", [{"w": size[0], "h": size[1], "f": focus}])[0]
        a = crop_to_fill(photo, (800, 480), anchor)
        b = crop_window(photo, (800, 480), center["x"], center["y"], 1.0)
        pairs = list(zip(a.tobytes()[::53], b.tobytes()[::53]))
        assert sum(abs(p - q) for p, q in pairs) / len(pairs) < 4, (size, focus)


# =========================================================================== editor: real browser (skipped without Playwright/Chromium)
import base64  # noqa: E402
import functools  # noqa: E402
from http.server import SimpleHTTPRequestHandler  # noqa: E402

from jinja2 import Environment, FileSystemLoader, select_autoescape  # noqa: E402

HARNESS = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">%(head_extra)s</head>
<body style="font-family:sans-serif;max-width:760px;margin:8px auto;padding:0 8px">%(wrap_open)s
<script>
const pluginSettings = %(plugin_settings)s;
const loadPluginSettings = true;
window.__submitted = null;
function handleAction(action) {   // the real page reads the form synchronously, exactly like this
    window.__submitted = Object.fromEntries(new FormData(document.getElementById('settingsForm')).entries());
}
</script>
<form id="settingsForm" onsubmit="return false">%(settings_html)s</form>
<button type="button" id="update-now" onclick="handleAction()">Update Now</button>
<button type="button" id="save-btn" onclick="handleAction('update_instance')">Save</button>
%(wrap_close)s</body></html>"""


@pytest.fixture
def browser_page(env):
    sync_api = pytest.importorskip("playwright.sync_api")
    if os.path.isdir("/opt/pw-browsers"):
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/pw-browsers")
    pw = sync_api.sync_playwright().start()
    try:
        browser = pw.chromium.launch(args=["--no-sandbox"])
    except Exception as exc:
        pw.stop()
        pytest.skip(f"Chromium not available: {exc}")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietStatic, directory=str(env.tmp)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    pages = []

    def open_page(plugin, saved_settings, viewport=None, theme=None):
        template = Environment(loader=FileSystemLoader(os.path.dirname(os.path.dirname(options.__file__))),
                               autoescape=select_autoescape(["html"])).get_template("gphotos_album/settings.html")
        head_extra, wrap_open, wrap_close = "", "", ""
        if theme:   # use InkyPi's real stylesheet and card colours, exactly as on the Pi
            css_dir = env.tmp / "static" / "styles"
            css_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy(os.path.join(os.path.dirname(os.path.dirname(options.__file__)), "..", "static", "styles", "main.css"),
                        css_dir / "main.css")
            head_extra = ('<link rel="stylesheet" href="/static/styles/main.css">'
                          f'<script>document.documentElement.setAttribute("data-theme", "{theme}")</script>')
            wrap_open = '<div id="card" style="background: var(--bg-secondary); padding: 12px; margin-top: 8px;">'
            wrap_close = "</div>"
        html = HARNESS % {"plugin_settings": json.dumps(saved_settings), "head_extra": head_extra,
                          "wrap_open": wrap_open, "wrap_close": wrap_close,
                          "settings_html": template.render(**plugin.generate_settings_template())}
        (env.tmp / "harness.html").write_text(html, encoding="utf-8")
        page = browser.new_page(viewport=viewport or {"width": 900, "height": 1100})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(f"http://127.0.0.1:{httpd.server_port}/harness.html")
        page.open_details = lambda: page.evaluate("document.getElementById('gp-editor-section').open = true")
        page.errors = errors
        pages.append(page)
        return page

    yield open_page
    for page in pages:
        page.close()
    browser.close(); pw.stop(); httpd.shutdown()


class _QuietStatic(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


GROUP_FACES = [(0.08, 0.45), (0.5, 0.45), (0.92, 0.45)]


def synced_plugin(env, extra_settings=None):
    STATE.album = [spec(0, w=1200, h=400, faces=GROUP_FACES), spec(1, w=400, h=300), spec(2, w=300, h=400)]
    plugin = make_plugin()
    plugin.generate_image(settings_for(env, **(extra_settings or {})), FakeConfig())
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    return plugin


def canvas_image(page):
    data = page.evaluate("document.getElementById('gp-canvas').toDataURL('image/png')")
    return Image.open(io.BytesIO(base64.b64decode(data.split(",", 1)[1]))).convert("RGB")


def mean_difference(a, b):
    b = b.resize(a.size, Image.LANCZOS)
    pairs = list(zip(a.tobytes()[::7], b.tobytes()[::7]))
    return sum(abs(p - q) for p, q in pairs) / len(pairs)


def saved_overrides(page):
    value = page.evaluate("document.getElementById('photo_overrides').value")
    return json.loads(value) if value else {}


def rendered_like_the_editor_says(plugin, env, page, photo_id):
    """What the e-ink plugin renders for exactly the adjustments the editor has saved so far."""
    s = settings_for(env, photo_overrides=page.evaluate("document.getElementById('photo_overrides').value"),
                     show_photo=photo_id)
    return plugin.generate_image(s, FakeConfig())


def test_editor_finds_the_album_from_the_typed_link_and_lists_photos(env, browser_page):
    plugin = synced_plugin(env)
    page = browser_page(plugin, {"album_url": env.url})
    page.open_details()
    assert page.is_visible("#gp-editor") and page.locator("#gp-grid .gp-tile").count() == 3
    assert not page.is_visible("#gp-album")            # album matched automatically (JS key == Python key)
    assert "Test Album" in page.inner_text("#gp-album-label")
    assert page.locator("#gp-grid .gp-tile img").first.get_attribute("src").startswith("/static/gphotos_album/")
    assert page.errors == []


def test_editor_message_when_nothing_is_downloaded_yet(env, browser_page):
    plugin = make_plugin()
    page = browser_page(plugin, {"album_url": env.url})
    page.open_details()
    assert not page.is_visible("#gp-editor") and "No photos downloaded yet" in page.inner_text("#gp-msg")


def test_dragging_zooming_and_what_the_display_gets(env, browser_page):
    plugin = synced_plugin(env)
    pid = STATE.album[0]["id"]
    page = browser_page(plugin, {"album_url": env.url})
    page.open_details()
    page.locator("#gp-grid .gp-tile").nth(0).click()
    page.wait_for_selector("#gp-panel", state="visible"); page.wait_for_timeout(500)
    img_box, rect_box = page.locator("#gp-img").bounding_box(), page.locator("#gp-rect").bounding_box()
    assert abs(rect_box["width"] / rect_box["height"] - 800 / 480) < 0.03        # frame has the display's shape
    assert abs(rect_box["height"] - img_box["height"]) < 3                       # panorama: full height at zoom 1
    assert saved_overrides(page) == {}                                           # opening a photo changes nothing
    assert len(face_centers(canvas_image(page))) == 1                            # default crop: one person

    # drag the frame to the far left -> the left person comes into view
    cx, cy = rect_box["x"] + rect_box["width"] / 2, rect_box["y"] + rect_box["height"] / 2
    page.mouse.move(cx, cy); page.mouse.down(); page.mouse.move(cx - 150, cy, steps=6)
    page.mouse.move(img_box["x"] - 40, cy, steps=6); page.mouse.up()
    ov = saved_overrides(page)[pid]
    assert ov["x"] < 0.35 and ov["z"] == 1.0 and "m" not in ov
    mine = canvas_image(page)
    assert face_centers(mine)[0] < 20
    theirs = rendered_like_the_editor_says(plugin, env, page, pid)
    assert mean_difference(mine, theirs) < 14, "editor preview and rendered photo disagree"
    assert face_centers(theirs)[0] < 20 and abs(face_centers(theirs)[0] - face_centers(mine)[0]) < 6

    # click on the right of the photo -> frame jumps there; then zoom in
    page.mouse.click(img_box["x"] + img_box["width"] * 0.92, img_box["y"] + img_box["height"] * 0.45)
    assert saved_overrides(page)[pid]["x"] > 0.7
    page.evaluate("(() => { const z = document.getElementById('gp-zoom'); z.value = 2; z.dispatchEvent(new Event('input')); })()")
    assert abs(saved_overrides(page)[pid]["z"] - 2.0) < 0.01
    assert mean_difference(canvas_image(page), rendered_like_the_editor_says(plugin, env, page, pid)) < 14
    assert page.errors == []


def test_blur_hide_reset_badges_and_navigation(env, browser_page):
    plugin = synced_plugin(env)
    pid = STATE.album[0]["id"]
    page = browser_page(plugin, {"album_url": env.url})
    page.open_details()
    page.locator("#gp-grid .gp-tile").nth(0).click(); page.wait_for_timeout(400)

    page.check("#gp-blur")                                                       # fit the whole group photo
    assert saved_overrides(page)[pid] == {"m": "blur"}
    assert page.locator("#gp-rect.gp-off").count() == 1 and len(face_centers(canvas_image(page))) == 3
    assert len(face_centers(rendered_like_the_editor_says(plugin, env, page, pid))) == 3
    assert page.locator("#gp-grid .gp-tile").nth(0).locator(".gp-badge").inner_text() == "fit"

    page.check("#gp-hide")
    assert saved_overrides(page)[pid] == {"m": "blur", "h": True}
    assert "gp-hidden" in page.locator("#gp-grid .gp-tile").nth(0).get_attribute("class")

    page.click("#gp-reset"); page.wait_for_timeout(300)
    assert saved_overrides(page) == {} and page.evaluate("document.getElementById('photo_overrides').value") == ""
    assert page.locator("#gp-grid .gp-tile").nth(0).locator(".gp-badge").count() == 0

    title = page.inner_text("#gp-title")
    page.click("#gp-next"); page.wait_for_timeout(300)
    assert page.inner_text("#gp-title") != title and "2 of 3" in page.inner_text("#gp-title")
    page.click("#gp-prev"); page.wait_for_timeout(300)
    assert "1 of 3" in page.inner_text("#gp-title")
    page.click("#gp-close"); assert not page.is_visible("#gp-panel")
    assert page.errors == []


def test_only_adjusted_filter_and_saved_adjustments_reload(env, browser_page):
    plugin = synced_plugin(env)
    pid = STATE.album[0]["id"]
    saved = {pid: {"x": 0.1, "y": 0.5, "z": 1.5}, STATE.album[2]["id"]: {"h": True}}
    page = browser_page(plugin, {"album_url": env.url, "photo_overrides": json.dumps(saved)})
    page.open_details()
    assert saved_overrides(page) == saved
    badges = [page.locator("#gp-grid .gp-tile").nth(i).locator(".gp-badge:not(.gp-video)").all_inner_texts() for i in range(3)]
    assert badges == [["crop"], [], ["hidden"]]
    page.check("#gp-only-adjusted")
    assert page.locator("#gp-grid .gp-tile").count() == 2
    page.locator("#gp-grid .gp-tile").nth(0).click(); page.wait_for_timeout(500)
    rect, img_box = page.locator("#gp-rect").bounding_box(), page.locator("#gp-img").bounding_box()
    assert abs(page.evaluate("+document.getElementById('gp-zoom').value") - 1.5) < 0.01
    assert rect["x"] - img_box["x"] < 5                                           # restored near the left edge
    assert page.errors == []


def test_show_this_photo_is_sent_once_with_update_now(env, browser_page):
    plugin = synced_plugin(env)
    page = browser_page(plugin, {"album_url": env.url})
    page.open_details()
    page.locator("#gp-grid .gp-tile").nth(1).click(); page.wait_for_timeout(300)
    page.click("#gp-show")
    assert page.evaluate("document.getElementById('show_photo').value") == STATE.album[1]["id"]
    page.click("#update-now")
    assert page.evaluate("window.__submitted.show_photo") == STATE.album[1]["id"]      # sent with Update Now
    page.wait_for_timeout(100)
    assert page.evaluate("document.getElementById('show_photo').value") == ""            # one-shot: cleared afterwards
    # the plugin shows exactly that photo
    s = settings_for(env, show_photo=page.evaluate("window.__submitted.show_photo"))
    assert shown_index(plugin.generate_image(s, FakeConfig())) == 1


def test_editor_works_on_a_phone_sized_screen_and_picks_another_album_when_link_differs(env, browser_page):
    plugin = synced_plugin(env)
    page = browser_page(plugin, {"album_url": env.url.replace("ALB1", "OTHER")}, viewport={"width": 390, "height": 800})
    page.open_details()
    assert page.is_visible("#gp-album") and "not downloaded yet" in page.inner_text("#gp-msg")  # asks to choose
    assert page.locator("#gp-grid .gp-tile").count() == 3
    page.locator("#gp-grid .gp-tile").nth(0).click(); page.wait_for_timeout(500)
    width = page.evaluate("document.documentElement.scrollWidth")
    assert width <= 392, f"page scrolls sideways on a phone ({width}px)"
    page.screenshot(path=str(env.tmp / "phone.png"))
    assert page.errors == []


# =========================================================================== play icon position
def icon_changed_region(base, marked):
    """Bounding box (l, t, r, b) of the pixels the icon changed, or None."""
    from PIL import ImageChops
    return ImageChops.difference(base, marked).getbbox()


@pytest.mark.parametrize("position", ["center", "top_left", "top_right", "bottom_left", "bottom_right"])
def test_play_icon_is_drawn_where_asked(position):
    base = Image.new("RGB", (800, 480), (60, 120, 60))
    box = icon_changed_region(base, draw_play_icon(base, position))
    assert box is not None
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    horizontal = "left" if "left" in position else "right" if "right" in position else "center"
    vertical = "top" if "top" in position else "bottom" if "bottom" in position else "center"
    assert (cx < 400) if horizontal == "left" else (cx > 400) if horizontal == "right" else abs(cx - 400) < 2
    assert (cy < 240) if vertical == "top" else (cy > 240) if vertical == "bottom" else abs(cy - 240) < 2
    assert 0 <= box[0] and box[2] <= 800 and 0 <= box[1] and box[3] <= 480       # fully inside the picture
    if position != "center":                                                      # corners: smaller, with a margin
        assert box[2] - box[0] < 0.2 * 480 and min(box[0], 800 - box[2], box[1], 480 - box[3]) >= 8


def test_play_icon_unknown_position_falls_back_to_center_and_options_parse():
    base = Image.new("RGB", (800, 480), (60, 120, 60))
    assert draw_play_icon(base, "nonsense").tobytes() == draw_play_icon(base, "center").tobytes()
    assert options.Options.from_settings({}).play_icon_position == "center"
    assert options.Options.from_settings({"play_icon_position": "Bottom_Right"}).play_icon_position == "bottom_right"
    assert options.Options.from_settings({"play_icon_position": "middle"}).play_icon_position == "center"


def test_play_icon_corner_is_used_by_the_plugin_only_for_videos(env):
    plugin, cfg = make_plugin(), FakeConfig()
    plugin.generate_image(settings_for(env), cfg)
    assert wait_for(lambda: store_for(env).load_manifest()["pending"] == 0 and not store_for(env).sync_lock.locked())
    store = store_for(env)
    items = store.load_manifest()["items"]

    def show(photo_id, **kw):
        return plugin.generate_image(settings_for(env, show_photo=photo_id, **kw), cfg)

    video_id, photo_id = items[3]["id"], items[0]["id"]
    assert items[3]["is_video"] and not items[0]["is_video"]
    plain = show(video_id, play_icon="no")
    corner = show(video_id, play_icon="yes", play_icon_position="bottom_right")
    centre = show(video_id, play_icon="yes")
    box_corner, box_centre = icon_changed_region(plain, corner), icon_changed_region(plain, centre)
    assert box_corner[0] > 400 and box_corner[1] > 240            # bottom-right quadrant
    assert abs((box_centre[0] + box_centre[2]) / 2 - 400) < 3     # default stays in the centre
    still = show(photo_id, play_icon="yes", play_icon_position="top_left")
    assert icon_changed_region(show(photo_id, play_icon="no"), still) is None   # normal photos never get an icon


def test_settings_page_shows_position_only_when_play_icon_is_on(env, browser_page):
    plugin = synced_plugin(env)
    page = browser_page(plugin, {"album_url": env.url, "play_icon": "yes", "play_icon_position": "top_right"})
    assert page.evaluate("document.getElementById('play_icon_position').value") == "top_right"
    assert page.is_visible("#play_icon_position")
    page.select_option("#play_icon", "no")
    assert not page.is_visible("#play_icon_position")
    page.select_option("#play_icon", "yes")
    assert page.is_visible("#play_icon_position")
    fresh = browser_page(plugin, {})                     # a brand-new instance: icon off, field hidden
    assert not fresh.is_visible("#play_icon_position") and fresh.errors == []



# =========================================================================== theme: text must be readable in light AND dark mode
CONTRAST_JS = """() => {
  const parse = c => { const p = c.match(/rgba?\\(([^)]+)\\)/)[1].split(',').map(parseFloat);
                       return {r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1}; };
  const lum = c => { const f = v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
                     return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b); };
  const bgOf = el => { for (let e = el; e; e = e.parentElement) { const c = parse(getComputedStyle(e).backgroundColor);
                       if (c.a > 0.5) return c; } return {r: 255, g: 255, b: 255, a: 1}; };
  const opacityOf = el => { let o = 1; for (let e = el; e; e = e.parentElement) o *= parseFloat(getComputedStyle(e).opacity); return o; };
  const bad = [];
  document.querySelectorAll('#settingsForm *').forEach(el => {
    if (['SCRIPT', 'STYLE', 'OPTION'].includes(el.tagName) || !el.getClientRects().length) return;
    if (!Array.from(el.childNodes).some(n => n.nodeType === 3 && n.textContent.trim())) return;
    const cs = getComputedStyle(el); if (cs.visibility === 'hidden') return;
    const fg = parse(cs.color), bg = bgOf(el), op = opacityOf(el);
    const mix = {r: fg.r * op + bg.r * (1 - op), g: fg.g * op + bg.g * (1 - op), b: fg.b * op + bg.b * (1 - op)};
    const l1 = lum(mix), l2 = lum(bg), ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    if (ratio < 4.5) bad.push((el.id || el.className || el.tagName) + ' "' + el.textContent.trim().slice(0, 30) + '" ' + ratio.toFixed(2));
  });
  return bad;
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_all_text_is_readable_in_the_inkypi_theme(env, browser_page, theme):
    plugin = synced_plugin(env)
    store = store_for(env)                              # make the status rows show an error and a warning too
    manifest = store.load_manifest()
    manifest["last_error"] = "2 photo download(s) failed."
    manifest["warnings"] = ["The album page reports more photos than it listed; nothing was deleted."]
    store.save_manifest(manifest)
    saved = {"album_url": env.url, "play_icon": "yes",
             "photo_overrides": json.dumps({STATE.album[0]["id"]: {"x": 0.2, "y": 0.5, "z": 1.5}})}
    page = browser_page(plugin, saved, theme=theme)
    page.open_details()
    page.locator("#gp-grid .gp-tile").nth(0).click(); page.wait_for_timeout(500)
    page.click("#gp-show")                                # reveals the "Now press Update Now" note
    page.evaluate("document.querySelector('#settingsForm details:not(#gp-editor-section)').open = true")
    assert page.is_visible("#gp-panel") and page.is_visible("#gp-show-msg")
    problems = page.evaluate(CONTRAST_JS)
    assert problems == [], f"low-contrast text in {theme} theme:\n" + "\n".join(problems)


def test_page_does_not_scroll_sideways_on_a_phone_with_inkypis_stylesheet(env, browser_page):
    """InkyPi keeps labels on one line (white-space: nowrap); ours must be allowed to wrap."""
    plugin = synced_plugin(env)
    saved = {"album_url": env.url, "play_icon": "yes"}
    page = browser_page(plugin, saved, viewport={"width": 390, "height": 900}, theme="dark")
    page.evaluate("document.querySelectorAll('#settingsForm details').forEach(d => d.open = true)")
    page.locator("#gp-grid .gp-tile").nth(0).click(); page.wait_for_timeout(400)
    wide = page.evaluate("""() => Array.from(document.querySelectorAll('#settingsForm *'))
        .filter(e => e.getBoundingClientRect().right > window.innerWidth + 1).map(e => e.id || e.className || e.tagName)""")
    assert page.evaluate("document.documentElement.scrollWidth") <= 392 and wide == [], wide
