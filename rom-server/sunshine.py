"""SlothOS — Sunshine REST proxy client.

Talks to the LizardByte Sunshine host (self-signed HTTPS + HTTP basic auth)
and exposes only what the device-facing endpoints in server.py need:

    ping()              — is the Sunshine REST API reachable?
    fetch_apps()        — normalised app list with on-disk cover paths
    fetch_cover(app_id) — re-encoded PNG bytes of an app's cover image

Credentials live ONLY on Lappy. Two layers, first hit wins:
  1. config.yaml sunshine.{username,password} (plaintext, recommended)
  2. sunshine.conf flat `key = value` file at conf_path
Sunshine v0.21+ stores the web password SSHA-hashed in sunshine.conf, so
option 1 is the supported path; option 2 only works if the user has a
conf with plaintext creds (rare).
"""
from __future__ import annotations

import asyncio
import io
import re
from pathlib import Path
from typing import Optional, Tuple

import httpx

# Sixty-second cap matches the device-side pairing polling window.
REQUEST_TIMEOUT = 10.0


class SunshineConfig:
    """Parsed sunshine section from config.yaml + lazily-read sunshine.conf."""

    def __init__(self, section: dict) -> None:
        self.base_url: str = section.get("base_url", "https://localhost:47990").rstrip("/")
        self.conf_path: Optional[Path] = None
        p = section.get("conf_path")
        if p:
            self.conf_path = Path(p).expanduser()
        self.cover_cache_dir = Path(
            section.get("cover_cache_dir", "/var/cache/slothos-roms/sunshine-covers")
        )
        # Where Sunshine keeps bundled cover assets (desktop.png, steam.png).
        # Bare image-path values resolve here.
        self.assets_dir = Path(section.get("assets_dir", "/usr/share/sunshine"))
        # Plaintext creds. Two layers, first hit wins:
        #   1. config.yaml sunshine.username / sunshine.password (plaintext)
        #   2. config.yaml sunshine.secret_file → file containing the password
        #      (mode 0600, NOT tracked in git). Username defaults to "sunshine".
        # conf_path parsing is left as a last-ditch fallback but modern Sunshine
        # stores the password SSHA-hashed in sunshine_state.json, not sunshine.conf.
        self.username: Optional[str] = section.get("username")
        self.password: Optional[str] = section.get("password")
        self.secret_file: Optional[Path] = None
        sf = section.get("secret_file")
        if sf:
            self.secret_file = Path(sf).expanduser()
        self.cover_cache_dir.mkdir(parents=True, exist_ok=True)

    def _read_conf(self) -> dict:
        if self.conf_path is None or not self.conf_path.is_file():
            return {}
        out: dict = {}
        # Flat INI-ish key = value lines; Sunshine writes its conf this way.
        pat = re.compile(r"^\s*([A-Za-z0-9_]+)\s*=\s*(.*?)\s*$")
        try:
            for line in self.conf_path.read_text(encoding="utf-8", errors="replace").splitlines():
                m = pat.match(line)
                if m:
                    val = m.group(2).strip().strip('"').strip("'")
                    out[m.group(1).lower()] = val
        except OSError:
            pass
        return out

    def creds(self) -> Tuple[Optional[str], Optional[str]]:
        """Returns (username, password).

        Resolution order:
          1. config.yaml sunshine.{username,password} (both must be set)
          2. config.yaml sunshine.secret_file (password from file,
             username defaults to "sunshine")
          3. sunshine.conf flat file (rarely useful — hashed in modern Sunshine)
        """
        if self.username and self.password:
            return self.username, self.password
        if self.secret_file and self.secret_file.is_file():
            try:
                pw = self.secret_file.read_text(encoding="utf-8").strip("\n")
            except OSError:
                pw = ""
            return self.username or "sunshine", pw
        conf = self._read_conf()
        u = self.username or conf.get("username")
        p = self.password or conf.get("password")
        return u, p


class SunshineClient:
    def __init__(self, cfg: SunshineConfig) -> None:
        self.cfg = cfg
        u, p = cfg.creds()
        self._auth = httpx.BasicAuth(u, p) if (u and p) else None
        # Self-signed: Sunshine serves its own cert. Verify=False is fine here
        # because we only ever talk to localhost on the same host.
        self._client = httpx.AsyncClient(
            base_url=cfg.base_url,
            auth=self._auth,
            verify=False,
            timeout=REQUEST_TIMEOUT,
            follow_redirects=True,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def ping(self) -> bool:
        """Cheap reachability probe — GET /api/apps root returns 200/401/etc."""
        try:
            r = await self._client.get("/api/apps")
            return r.status_code == 200
        except httpx.HTTPError:
            return False

    async def fetch_apps(self) -> list[dict]:
        """Returns normalised list: [{id, name, cover_path, description}].

        Sunshine's GET /api/apps returns {"apps": [{"name":...,
        "image-path":..., "detached":[...], "prep-cmd":[...]}, ...]}.
        Numeric `id` is NOT a Sunshine field — apps are keyed by name in
        apps.json. We fall back to the name as the identifier so the device
        can build stable cover URLs.
        """
        r = await self._client.get("/api/apps")
        r.raise_for_status()
        data = r.json()
        raw = data.get("apps") or []
        out: list[dict] = []
        for entry in raw:
            name = entry.get("name") or ""
            # Sunshine has no numeric id; use name. Empty name → skip.
            if not name:
                continue
            app_id = entry.get("id")
            if app_id is None:
                app_id = name
            # image-path is an absolute filesystem path on Lappy, OR a bare
            # filename resolved relative to sunshine's working dir. Normalise
            # bare names (e.g. "desktop.png") to the config dir.
            cover_path = entry.get("image-path") or ""
            out.append({
                "id": app_id,
                "name": name,
                "cover_path": cover_path,
                "description": " ".join(entry.get("detached") or []) or "",
            })
        return out

    async def fetch_cover_bytes(self, app_id: str) -> Optional[bytes]:
        """Resolve the app's image-path and re-encode to PNG.

        Returns PNG bytes, or None when the app has no cover / cover missing
        on disk / decode fails. PNG re-encode keeps device code byte-identical
        to the ROM boxart path (Image.load_png_from_buffer).

        Matches by either numeric id or app name (case-sensitive).
        """
        apps = await self.fetch_apps()
        path_str = ""
        for a in apps:
            if str(a.get("id")) == str(app_id) or a.get("name") == app_id:
                path_str = a.get("cover_path") or ""
                break
        if not path_str:
            return None
        cover = Path(path_str).expanduser()
        # Resolution order for non-existent paths:
        #   1. literal path (already absolute or relative to cwd)
        #   2. <config_dir>/<path>  (sunshine config dir)
        #   3. <assets_dir>/<path>  (bundled covers like desktop.png, steam.png)
        if not cover.is_file():
            candidates = []
            if self.cfg.conf_path is not None:
                candidates.append(self.cfg.conf_path.parent / path_str)
            candidates.append(self.cfg.assets_dir / path_str)
            for c in candidates:
                if c.is_file():
                    cover = c
                    break
        if not cover.is_file():
            return None
        raw = cover.read_bytes()
        return _reencode_png(raw)


def _reencode_png(raw: bytes) -> Optional[bytes]:
    """Re-encode arbitrary image bytes to PNG via PIL; fall back to passthrough.

    PIL is already pulled in by boxart.py. If unavailable we pass raw bytes
    through and hope they're already PNG (device will fail decode gracefully).
    """
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        return raw if _looks_like_png(raw) else None
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
        buf = io.BytesIO()
        # RGBA keeps transparency (Sunshine covers may have alpha).
        img = img.convert("RGBA")
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return raw if _looks_like_png(raw) else None


def _looks_like_png(b: bytes) -> bool:
    return b[:8] == b"\x89PNG\r\n\x1a\n"
