"""Box art lazy-fetcher with libretro-thumbnails cache and Pillow placeholder.

FIX (2026-06-18):
  1. GitHub repo names use underscores not spaces
     ("Nintendo_-_Super_Nintendo_Entertainment_System" not
      "Nintendo - Super Nintendo Entertainment System").
  2. urllib.parse.quote() was encoding parentheses to %28%29, but
     raw.githubusercontent.com only accepts literal parentheses. Fixed
     with safe="()'.
  3. Tries multiple region suffixes since DB titles are cleaned
     ("ActRaiser") but libretro files include regions ("ActRaiser (USA).png").
"""
from __future__ import annotations

import asyncio
import logging
import urllib.parse
from pathlib import Path
from typing import Optional

import httpx
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger("boxart")

THUMB_BASE = "https://raw.githubusercontent.com/libretro-thumbnails/{repo}/master/Named_Boxarts/{name}.png"
PLACEHOLDER_BG = (40, 30, 60)
PLACEHOLDER_FG = (220, 200, 255)

# Region suffixes to try, in priority order. Most US collection ROMs match (USA).
REGION_SUFFIXES = [
    "",               # exact title (some files have no region)
    " (USA)",
    " (USA) (En)",
    " (Europe)",
    " (World)",
    " (Japan)",
    " (Japan) (En)",
]

# Characters that raw.githubusercontent.com accepts literally in paths.
# Parentheses MUST NOT be percent-encoded or the URL 404s.
URL_SAFE_CHARS = "()*-._!:'/"


def _safe_title(title: str) -> str:
    return "".join(c for c in title if c.isalnum() or c in (" ", "-", "_", ".", "!", "'")).strip() or "unknown"


def _normalize_repo_name(repo: str) -> str:
    """Convert cores.yaml repo name to GitHub repo name.

    cores.yaml uses spaces: "Nintendo - Super Nintendo Entertainment System"
    GitHub repos use underscores: "Nintendo_-_Super_Nintendo_Entertainment_System"
    """
    return repo.replace(" ", "_")


def _encode_url(name: str) -> str:
    """URL-encode a path segment, keeping parentheses literal.

    raw.githubusercontent.com returns 404 for %28/%29 -- it needs ( and ).
    """
    return urllib.parse.quote(name, safe=URL_SAFE_CHARS)


def placeholder_png(title: str, system: str) -> bytes:
    img = Image.new("RGB", (256, 256), PLACEHOLDER_BG)
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 18)
        small = ImageFont.truetype("DejaVuSans.ttf", 12)
    except OSError:
        font = ImageFont.load_default()
        small = font
    draw.text((10, 10), system.upper(), fill=PLACEHOLDER_FG, font=small)
    # word wrap title
    max_w = 236
    line, y = "", 110
    words = title.split()
    for w in words:
        trial = (line + " " + w).strip()
        if draw.textlength(trial, font=font) <= max_w:
            line = trial
        else:
            draw.text((10, y), line, fill=PLACEHOLDER_FG, font=font)
            y += 24
            line = w
    if line:
        draw.text((10, y), line, fill=PLACEHOLDER_FG, font=font)
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def _try_fetch(
    title_with_region: str,
    repo: str,
    client: httpx.AsyncClient,
) -> Optional[bytes]:
    """Try to fetch a single URL. Return PNG bytes or None."""
    url = THUMB_BASE.format(
        repo=_encode_url(repo),
        name=_encode_url(title_with_region),
    )
    try:
        resp = await client.get(url, timeout=10.0, follow_redirects=True)
        if resp.status_code == 200 and resp.content[:4] == b"\x89PNG":
            return resp.content
    except (httpx.RequestError, httpx.HTTPError) as e:
        logger.debug("Fetch error for %s: %s", url, e)
    return None


async def fetch_and_cache(
    title: str,
    system: str,
    thumb_repo: str,
    cache_dir: Path,
    client: httpx.AsyncClient,
) -> tuple[bytes, str]:
    """Return (png_bytes, status) where status is 'cached'|'missing'.

    Tries multiple region suffixes to match libretro-thumbnails naming.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    safe = _safe_title(title)
    cache_file = cache_dir / system / f"{safe}.png"

    # Return from cache if exists AND it's real art (not a placeholder).
    # Placeholders are ~2-6KB; real art is 30KB+. Re-fetch placeholders.
    if cache_file.exists():
        size = cache_file.stat().st_size
        if size > 15000:
            return cache_file.read_bytes(), "cached"
        # Small file -- likely placeholder. Delete and re-fetch.
        logger.info("Re-fetching %s (cached file only %d bytes)", cache_file, size)
        cache_file.unlink()

    cache_file.parent.mkdir(parents=True, exist_ok=True)

    # Fix: normalize repo name (spaces to underscores)
    repo = _normalize_repo_name(thumb_repo)

    # Try multiple region suffixes
    for suffix in REGION_SUFFIXES:
        candidate = f"{title}{suffix}"
        png = await _try_fetch(candidate, repo, client)
        if png:
            cache_file.write_bytes(png)
            logger.info("Fetched boxart for %s [%s] (%d bytes)",
                        candidate, system, len(png))
            return png, "cached"

    # All attempts failed -- placeholder
    logger.warning("No boxart found for %s [%s] (tried %d variants)",
                   title, system, len(REGION_SUFFIXES))
    png = placeholder_png(title, system)
    cache_file.write_bytes(png)
    return png, "missing"
