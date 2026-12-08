#!/usr/bin/env python3
"""
Phase 1 spike: inspect a public Google Photos shared album.

Answers the open questions for the InkyPi plugin:
  1. How many items does the share page expose?
  2. Do the /photo/<ID> page IDs pair with the lh3 image URLs?
  3. Are IDs stable between fetches (needed for incremental sync)?
  4. Do size suffixes (=wW-hH) return resized images?
  5. Is there any marker that identifies videos?
  6. Is there any sign of pagination ("load more")?

Usage:
  python3 spike_gphotos.py "https://photos.app.goo.gl/XXXX"
  python3 spike_gphotos.py URL --download 3 --size 1600
  python3 spike_gphotos.py URL --out ./spike_out      # run twice to compare IDs

Requires: requests  (Pillow optional, used to report downloaded image sizes)
"""

import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import requests

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
LH3 = "https://lh3.googleusercontent.com/"
# Unverified candidate: some scrapers report this key inside video items.
CANDIDATE_VIDEO_KEY = "76647426"


def mask_url(url: str) -> str:
    """Hide the album access key so output is safe to paste/share."""
    return re.sub(r"(key=)[^&]+", r"\1***", url)


def fetch(url: str, timeout: int = 30) -> requests.Response:
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                     timeout=timeout, allow_redirects=True)
    r.raise_for_status()
    return r


def base_of(lh3_url: str) -> str:
    """Strip the size suffix (=w600-h315-p-k etc.) from an lh3 URL."""
    return lh3_url.split("=", 1)[0]


def extract_data_blocks(html: str):
    """Parse AF_initDataCallback({key:'dsN', ..., data:[...], sideChannel:{}}) payloads."""
    blocks = {}
    pattern = re.compile(
        r"AF_initDataCallback\(\{key:\s*'(ds:\d+)'.*?data:(.*?),\s*sideChannel:\s*\{\}\}\);",
        re.DOTALL,
    )
    for m in pattern.finditer(html):
        key, raw = m.group(1), m.group(2)
        try:
            blocks[key] = json.loads(raw)
        except json.JSONDecodeError:
            blocks[key] = None  # present but not parseable
    return blocks


def walk_items(node):
    """Yield lists shaped like [ 'AF1Qip...', ['https://lh3...', w, h, ...], ts, ... ]."""
    if isinstance(node, list):
        if (
            len(node) >= 2
            and isinstance(node[0], str)
            and node[0].startswith("AF1Q")
            and isinstance(node[1], list)
            and node[1]
            and isinstance(node[1][0], str)
            and node[1][0].startswith(LH3)
        ):
            yield node
            return
        for child in node:
            yield from walk_items(child)
    elif isinstance(node, dict):
        for child in node.values():
            yield from walk_items(child)


def collect_dict_keys(node, acc):
    if isinstance(node, dict):
        for k, v in node.items():
            acc.add(str(k))
            collect_dict_keys(v, acc)
    elif isinstance(node, list):
        for v in node:
            collect_dict_keys(v, acc)


def collect_strings(node, acc):
    if isinstance(node, str):
        acc.append(node)
    elif isinstance(node, list):
        for v in node:
            collect_strings(v, acc)
    elif isinstance(node, dict):
        for v in node.values():
            collect_strings(v, acc)


def parse_item(node):
    media_id = node[0]
    img = node[1]
    keys = set()
    collect_dict_keys(node, keys)
    strings = []
    collect_strings(node[2:], strings)
    hints = [s for s in strings if re.search(r"video|=m\d+|=dv", s, re.I)][:3]
    return {
        "id": media_id,
        "base_url": base_of(img[0]),
        "width": img[1] if len(img) > 1 and isinstance(img[1], int) else None,
        "height": img[2] if len(img) > 2 and isinstance(img[2], int) else None,
        "timestamp_raw": node[2] if len(node) > 2 and isinstance(node[2], (int, float)) else None,
        "dict_keys": sorted(keys),
        "video_candidate": CANDIDATE_VIDEO_KEY in keys,
        "video_string_hints": hints,
    }


def is_item(n):
    return (
        isinstance(n, list) and len(n) >= 2 and isinstance(n[0], str) and n[0].startswith("AF1Q")
        and isinstance(n[1], list) and n[1] and isinstance(n[1][0], str) and n[1][0].startswith(LH3)
    )


def short(v):
    """Compact, key-safe description of a value (long strings are truncated)."""
    if v is None:
        return "null"
    if isinstance(v, (int, float, bool)):
        return repr(v)
    if isinstance(v, str):
        return repr(v) if len(v) <= 14 else f'"{v[:8]}..." (str len={len(v)})'
    if isinstance(v, list):
        n_items = sum(1 for c in v if is_item(c))
        extra = f", {n_items} album items" if n_items else ""
        return f"list(len={len(v)}{extra})"
    if isinstance(v, dict):
        return f"dict(keys={list(v)[:6]})"
    return type(v).__name__


def find_item_lists(node, path=()):
    """Yield (path, list) for every list that directly contains album items."""
    if isinstance(node, list):
        if any(is_item(c) for c in node):
            yield path, node
            return
        for i, c in enumerate(node):
            yield from find_item_lists(c, path + (i,))
    elif isinstance(node, dict):
        for k, c in node.items():
            yield from find_item_lists(c, path + (k,))


def get_path(root, path):
    cur = root
    for p in path:
        cur = cur[p]
    return cur


def long_strings(node, path=()):
    if isinstance(node, str):
        if len(node) >= 40 and not node.startswith(("AF1Q", "http")):
            yield path, node
    elif isinstance(node, list):
        for i, c in enumerate(node):
            yield from long_strings(c, path + (i,))
    elif isinstance(node, dict):
        for k, c in node.items():
            yield from long_strings(c, path + (k,))


def probe_blocks(blocks):
    """Show where album items live and what sits next to them (paging tokens, counts)."""
    for key, data in blocks.items():
        if data is None:
            continue
        print(f"\n  --- block {key} ---")
        print(f"  root: {short(data)}")
        lists = list(find_item_lists(data))
        for path, lst in lists:
            print(f"  items list at path {list(path)}: {len(lst)} items")
            if path:
                parent = get_path(data, path[:-1])
                print(f"  siblings of that list (container at path {list(path[:-1])}):")
                seq = parent.items() if isinstance(parent, dict) else enumerate(parent)
                for idx, val in seq:
                    marker = "  <== item list" if idx == path[-1] else ""
                    print(f"    [{idx}] {short(val)}{marker}")
        cands = list(long_strings(data))
        print(f"  long opaque strings (possible continuation tokens): {len(cands)}")
        for path, val in cands[:8]:
            print(f"    at {list(path)}: {short(val)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url", help="Google Photos share link")
    ap.add_argument("--out", default="spike_out", help="Output directory (default: spike_out)")
    ap.add_argument("--download", type=int, default=0, help="Download first N images as a size test")
    ap.add_argument("--size", type=int, default=1600, help="Size suffix for test downloads (default 1600)")
    ap.add_argument("--probe", action="store_true", help="Show page structure around the item list (paging tokens, counts)")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    print(f"[1] Fetching share page ...")
    t0 = time.time()
    resp = fetch(args.url)
    html = resp.text
    print(f"    final URL : {mask_url(resp.url)}")
    print(f"    status    : {resp.status_code}, {len(html):,} bytes, {time.time() - t0:.1f}s")
    (out / "page.html").write_text(html, encoding="utf-8")
    print(f"    saved raw HTML -> {out / 'page.html'} (contains your album key; don't share it)")

    title = re.search(r"<title>(.*?)</title>", html, re.S)
    print(f"    title     : {title.group(1).strip() if title else '(none)'}")

    # --- Source A: /photo/<ID> links (what the rendered page lists)
    href_ids = list(dict.fromkeys(re.findall(r"/photo/(AF1Q[\w\-]+)", html)))
    print(f"\n[2] IDs from /photo/ links in HTML: {len(href_ids)}")

    # --- Source B: embedded AF_initDataCallback JSON
    blocks = extract_data_blocks(html)
    print(f"    AF_initDataCallback blocks: {', '.join(blocks) or 'none'}")
    for k, v in blocks.items():
        size = len(json.dumps(v)) if v is not None else 0
        print(f"      {k}: {'parsed' if v is not None else 'UNPARSEABLE'} ({size:,} chars)")

    items = []
    seen = set()
    for key, data in blocks.items():
        if data is None:
            continue
        for node in walk_items(data):
            if node[0] not in seen:
                seen.add(node[0])
                items.append(parse_item(node))
    print(f"    Items with ID + lh3 URL from embedded data: {len(items)}")

    # --- Source C: fallback regex of raw lh3 base URLs
    raw_bases = list(dict.fromkeys(re.findall(r"https://lh3\.googleusercontent\.com/pw/[\w\-]+", html)))
    print(f"    Distinct lh3 /pw/ base URLs by regex: {len(raw_bases)}")

    # --- Pairing check
    data_ids = {i["id"] for i in items}
    overlap = data_ids & set(href_ids)
    print("\n[3] Pairing check (page ID <-> image URL)")
    print(f"    /photo/ IDs found in embedded data: {len(overlap)} of {len(href_ids)}")
    if href_ids and len(overlap) < len(href_ids):
        print("    WARNING: some page IDs have no matching image URL in embedded data.")
    if not items and raw_bases:
        print("    Embedded-data parsing found nothing; regex fallback has URLs but no ID pairing.")

    # --- Pagination hints
    print("\n[4] Pagination hints")
    if len(items) == 0:
        print("    No items parsed; cannot assess.")
    else:
        print(f"    Page exposes {len(items)} items. Compare with the count in the Google Photos app.")
        print("    If the app shows more, the page is truncated (pagination needed).")
    cont = re.findall(r"\"([A-Za-z0-9_\-]{60,})\"", html)
    print(f"    Long opaque tokens in HTML (possible continuation tokens): {len(set(cont))}")

    if args.probe:
        print("\n[4b] Structure probe")
        probe_blocks(blocks)

    # --- Video markers
    print("\n[5] Video detection")
    vids = [i for i in items if i["video_candidate"] or i["video_string_hints"]]
    all_keys = {}
    for i in items:
        for k in i["dict_keys"]:
            all_keys[k] = all_keys.get(k, 0) + 1
    print(f"    Items flagged as video candidates: {len(vids)} of {len(items)}")
    if all_keys:
        print("    Dict keys seen inside items (key: item count):")
        for k, c in sorted(all_keys.items(), key=lambda kv: -kv[1]):
            print(f"      {k}: {c}")
        print("    A key present on only SOME items is a likely video/other-type marker.")
    else:
        print("    No dict keys inside items.")

    # --- ID stability vs previous run
    report_path = out / "report.json"
    if report_path.exists():
        try:
            prev = json.loads(report_path.read_text())
            prev_ids = [i["id"] for i in prev.get("items", [])]
            cur_ids = [i["id"] for i in items]
            print("\n[6] Stability vs previous run")
            print(f"    previous: {len(prev_ids)} items, current: {len(cur_ids)} items")
            print(f"    same IDs: {set(prev_ids) == set(cur_ids)}, same order: {prev_ids == cur_ids}")
            pb = {i['id']: i['base_url'] for i in prev.get("items", [])}
            changed = sum(1 for i in items if i["id"] in pb and pb[i["id"]] != i["base_url"])
            print(f"    image base URLs changed for {changed} items")
        except Exception as e:  # noqa: BLE001
            print(f"\n[6] Could not compare with previous report: {e}")
    else:
        print("\n[6] Stability: run the script again later with the same --out to compare.")

    report = {
        "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "final_url_masked": mask_url(resp.url),
        "href_id_count": len(href_ids),
        "item_count": len(items),
        "items": items,
    }
    report_path.write_text(json.dumps(report, indent=2))
    print(f"\nReport saved -> {report_path}")

    # --- Download / size-suffix test
    if args.download and items:
        print(f"\n[7] Size-suffix download test (first {args.download}, =w{args.size}-h{args.size})")
        try:
            from PIL import Image  # optional
            import io
        except ImportError:
            Image = None
        for it in items[: args.download]:
            url = f"{it['base_url']}=w{args.size}-h{args.size}"
            t1 = time.time()
            r = requests.get(url, headers={"User-Agent": UA}, timeout=60)
            ok = r.status_code == 200
            dims = ""
            if ok and Image:
                try:
                    dims = "x".join(map(str, Image.open(io.BytesIO(r.content)).size))
                except Exception:  # noqa: BLE001
                    dims = "unreadable"
            fname = out / f"test_{it['id'][-8:]}.jpg"
            if ok:
                fname.write_bytes(r.content)
            print(f"    {it['id'][-10:]}  original={it['width']}x{it['height']}  "
                  f"-> HTTP {r.status_code}, {len(r.content)/1024:.0f} KB, "
                  f"size={dims or 'n/a'}, {time.time() - t1:.1f}s")
    elif args.download:
        print("\n[7] Nothing to download (no items parsed).")

    print("\nDone. Please send me the console output (not page.html, which holds your album key).")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except requests.RequestException as exc:
        print(f"Network error: {exc}", file=sys.stderr)
        sys.exit(2)
