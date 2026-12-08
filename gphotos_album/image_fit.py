"""Fitting photos to the display: crop-to-fill (default), blurred padding, play icon."""
import math

from PIL import Image, ImageDraw, ImageFilter

_VERTICAL_FOCUS = {"center": 0.5, "top": 0.0}


def _focus_y(src_size, anchor):
    if anchor in _VERTICAL_FOCUS:
        return _VERTICAL_FOCUS[anchor]
    # "auto": centre landscape photos; for portrait photos bias toward the top,
    # where faces usually are (cheap heuristic, no face detection).
    w, h = src_size
    return 0.5 if w >= h else 0.3


def crop_to_fill(img: Image.Image, size, anchor="auto") -> Image.Image:
    tw, th = size
    img = img.convert("RGB")
    w, h = img.size
    scale = max(tw / w, th / h)
    nw, nh = max(tw, math.ceil(w * scale)), max(th, math.ceil(h * scale))
    resized = img.resize((nw, nh), Image.LANCZOS)
    left = round((nw - tw) * 0.5)
    top = round((nh - th) * _focus_y((w, h), anchor))
    return resized.crop((left, top, left + tw, top + th))


def window_box(w, h, aspect, x, y, z=1.0):
    """The source-pixel box (left, top, right, bottom) shown on a display of the given aspect ratio.

    z = 1 is the largest window of that shape that fits inside the photo (what
    "crop to fill" shows); z > 1 zooms in. (x, y) is the window centre as a
    fraction of the photo; the window is moved as needed to stay inside it.
    The settings page uses the identical formula to draw its preview.
    """
    z = max(1.0, min(4.0, float(z)))
    if w / h > aspect:
        base_w, base_h = h * aspect, float(h)
    else:
        base_w, base_h = float(w), w / aspect
    win_w, win_h = base_w / z, base_h / z
    left = max(0.0, min(w - win_w, x * w - win_w / 2))
    top = max(0.0, min(h - win_h, y * h - win_h / 2))
    return left, top, left + win_w, top + win_h


def crop_window(img: Image.Image, size, x, y, z=1.0) -> Image.Image:
    """Show a chosen window of the photo (centre x/y, zoom z) at exactly the display size."""
    tw, th = size
    img = img.convert("RGB")
    box = window_box(img.width, img.height, tw / th, x, y, z)
    return img.resize((tw, th), Image.LANCZOS, box=box)


def pad_blur(img: Image.Image, size) -> Image.Image:
    """Whole photo centred over a blurred, cropped copy of itself."""
    tw, th = size
    img = img.convert("RGB")
    background = crop_to_fill(img, size, "center").filter(
        ImageFilter.GaussianBlur(radius=max(tw, th) / 50)
    )
    w, h = img.size
    scale = min(tw / w, th / h)
    fitted = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    background.paste(fitted, ((tw - fitted.width) // 2, (th - fitted.height) // 2))
    return background


PLAY_ICON_POSITIONS = ("center", "top_left", "top_right", "bottom_left", "bottom_right")


def draw_play_icon(img: Image.Image, position: str = "center") -> Image.Image:
    """High-contrast play icon (survives e-ink dithering), drawn at 4x and downsampled.

    Centred it is large and obvious; in a corner it is smaller so it hides less of the photo.
    """
    if position not in PLAY_ICON_POSITIONS:
        position = "center"
    img = img.convert("RGB")
    short_side = min(img.size)
    diameter = max(24, round(short_side * (0.22 if position == "center" else 0.14)))
    big = diameter * 4
    tile = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(tile)
    ring = big // 14
    d.ellipse((0, 0, big - 1, big - 1), fill=(0, 0, 0, 255))
    d.ellipse((ring, ring, big - 1 - ring, big - 1 - ring), fill=(255, 255, 255, 255))
    cx, cy, r = big / 2, big / 2, big * 0.22
    d.polygon([(cx - r * 0.7, cy - r * 1.1), (cx - r * 0.7, cy + r * 1.1), (cx + r * 1.2, cy)],
              fill=(0, 0, 0, 255))
    tile = tile.resize((diameter, diameter), Image.LANCZOS)
    margin = round(short_side * 0.03)
    left = {"center": (img.width - diameter) // 2, "top_left": margin, "bottom_left": margin}.get(
        position, img.width - diameter - margin)
    top = {"center": (img.height - diameter) // 2, "top_left": margin, "top_right": margin}.get(
        position, img.height - diameter - margin)
    out = img.copy()
    out.paste(tile, (left, top), tile)
    return out


def fit_image(img: Image.Image, size, mode="crop", anchor="auto") -> Image.Image:
    if mode == "blur":
        return pad_blur(img, size)
    return crop_to_fill(img, size, anchor)  # "crop" and "skip_portrait" both crop


def is_wrong_orientation(width, height, size) -> bool:
    """True for a portrait photo on a landscape display (or the reverse)."""
    if not width or not height:
        return False
    display_landscape = size[0] >= size[1]
    return (width < height) if display_landscape else (width > height)
