"""Read a public Google Photos shared album (unofficial, no API key).

The share page embeds the whole album as JSON inside AF_initDataCallback
blocks. Each item looks like:
    ["AF1Qip...", ["https://lh3.googleusercontent.com/pw/...", w, h], ts, ...]
Videos carry an extra dict key (VIDEO_KEY) somewhere inside the item.
Everything Google-format-specific lives in this file so it is easy to fix if
Google changes the page.
"""
import json
import logging
import re
from dataclasses import dataclass, field
from typing import List, Optional

import requests

logger = logging.getLogger(__name__)

IMAGE_HOST_PREFIX = "https://lh3.googleusercontent.com/"
VIDEO_KEY = "76647426"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
REQUEST_HEADERS = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}


class AlbumFetchError(RuntimeError):
    """Raised with a message that is safe to show in the UI (never contains the album key)."""


@dataclass
class AlbumItem:
    id: str
    base_url: str
    width: Optional[int] = None
    height: Optional[int] = None
    timestamp: Optional[float] = None
    is_video: bool = False
    keys: List[str] = field(default_factory=list)


@dataclass
class AlbumListing:
    album_id: str
    title: str
    items: List[AlbumItem]
    partial: bool = False  # True if the page signals that more items exist


def get_session():
    try:
        from utils.http_client import get_http_session
        return get_http_session()
    except Exception:  # running outside InkyPi (tests)
        return requests.Session()


def image_url(base_url: str, px: int, is_video: bool) -> str:
    """Size-suffixed download URL. '-no' removes Google's play-button overlay on videos."""
    return f"{base_url}=w{px}-h{px}" + ("-no" if is_video else "")


def _is_item(node) -> bool:
    return (
        isinstance(node, list)
        and len(node) >= 2
        and isinstance(node[0], str)
        and node[0].startswith("AF1Q")
        and isinstance(node[1], list)
        and bool(node[1])
        and isinstance(node[1][0], str)
        and node[1][0].startswith(IMAGE_HOST_PREFIX)
    )


def _find_item_lists(node, path=()):
    if isinstance(node, list):
        if any(_is_item(c) for c in node):
            yield path, node
            return
        for i, child in enumerate(node):
            yield from _find_item_lists(child, path + (i,))
    elif isinstance(node, dict):
        for k, child in node.items():
            yield from _find_item_lists(child, path + (k,))


def _collect_keys(node, acc):
    if isinstance(node, dict):
        for k, v in node.items():
            acc.add(str(k))
            _collect_keys(v, acc)
    elif isinstance(node, list):
        for v in node:
            _collect_keys(v, acc)


def _parse_item(node) -> AlbumItem:
    keys = set()
    _collect_keys(node, keys)
    image = node[1]
    return AlbumItem(
        id=node[0],
        base_url=image[0].split("=", 1)[0],
        width=image[1] if len(image) > 1 and isinstance(image[1], int) else None,
        height=image[2] if len(image) > 2 and isinstance(image[2], int) else None,
        timestamp=node[2] if len(node) > 2 and isinstance(node[2], (int, float)) else None,
        is_video=VIDEO_KEY in keys,
        keys=sorted(keys),
    )


def _data_blocks(html: str):
    pattern = re.compile(
        r"AF_initDataCallback\(\{key:\s*'(ds:\d+)'.*?data:(.*?),\s*sideChannel:\s*\{\}\}\);",
        re.DOTALL,
    )
    for match in pattern.finditer(html):
        try:
            yield json.loads(match.group(2))
        except json.JSONDecodeError:
            continue


def _get_path(root, path):
    cur = root
    for p in path:
        cur = cur[p]
    return cur


def parse_album_html(html: str, final_url: str = "") -> AlbumListing:
    """Pure parser (no network) so it can be unit-tested."""
    best_nodes, best_partial = [], False
    for data in _data_blocks(html):
        for path, lst in _find_item_lists(data):
            nodes = [n for n in lst if _is_item(n)]
            if len(nodes) > len(best_nodes):
                best_nodes = nodes
                # The slot right after the item list holds a continuation
                # token when the album has more items than the page contains.
                partial = False
                if path and isinstance(path[-1], int):
                    parent = _get_path(data, path[:-1])
                    nxt = path[-1] + 1
                    if isinstance(parent, list) and nxt < len(parent):
                        token = parent[nxt]
                        partial = isinstance(token, str) and len(token) >= 20
                best_partial = partial
    if not best_nodes:
        raise AlbumFetchError(
            "No photos found. Check that the link is a shared album that anyone with "
            "the link can view."
        )
    seen, items = set(), []
    for node in best_nodes:
        if node[0] not in seen:
            seen.add(node[0])
            items.append(_parse_item(node))
    title_match = re.search(r"<title>(.*?)</title>", html, re.S)
    title = (title_match.group(1).strip() if title_match else "").replace(" - Google Photos", "")
    id_match = re.search(r"/share/([\w\-]+)", final_url or "")
    return AlbumListing(
        album_id=id_match.group(1) if id_match else "",
        title=title,
        items=items,
        partial=best_partial,
    )


def fetch_album(url: str, session=None, timeout: int = 30) -> AlbumListing:
    session = session or get_session()
    try:
        response = session.get(url, headers=REQUEST_HEADERS, timeout=timeout, allow_redirects=True)
    except requests.RequestException as exc:
        # Do not include str(exc): it contains the URL, which carries the album key.
        raise AlbumFetchError(f"Could not reach Google Photos ({type(exc).__name__}).") from None
    final_url = str(response.url)
    if "accounts.google.com" in final_url:
        raise AlbumFetchError("This album is not shared publicly (Google asked for sign-in).")
    if response.status_code == 404:
        raise AlbumFetchError("Album not found. The link may have been deleted or unshared.")
    if response.status_code != 200:
        raise AlbumFetchError(f"Google Photos returned HTTP {response.status_code}.")
    return parse_album_html(response.text, final_url)
