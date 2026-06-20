"""SlothOS ROMs — FastAPI server (Phase 3.0, LAN-only EmulatorJS backend)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import sys
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import httpx
import yaml
from fastapi import (
    FastAPI,
    HTTPException,
    Path as FPath,
    Query,
    Request,
    UploadFile,
    File,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import aiofiles

# Config paths (override via env slothos_config)
HERE = Path(__file__).resolve().parent
CONFIG_PATH = Path(__import__("os").environ.get("SLOTHOS_CONFIG", HERE / "config.yaml"))


def load_config() -> dict:
    with CONFIG_PATH.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


CFG = load_config()
ROMS_DIR = Path(CFG["roms_dir"])
DB_PATH = Path(CFG["catalog_db"])
BOXART_DIR = Path(CFG["boxart_cache_dir"])
SAVES_DIR = Path(CFG["saves_dir"])
EMUJS_DIR = Path(CFG["emujs_bundle_dir"])
EMUJS_V3_DIR = Path(CFG.get("emujs_v3_bundle_dir", "/opt/slothos-roms/emujs-3.1.5"))
NETPLAY_URL = CFG.get("netplay", {}).get("url", "")
CORES_PATH = HERE / CFG.get("cores_config", "cores.yaml")

with CORES_PATH.open("r", encoding="utf-8") as fh:
    CORES = yaml.safe_load(fh)

# Ensure runtime dirs exist
for p in (ROMS_DIR, DB_PATH.parent, BOXART_DIR, SAVES_DIR):
    p.mkdir(parents=True, exist_ok=True)

import scanner as scanner_mod  # noqa: E402
import search as search_mod  # noqa: E402
from sunshine import SunshineClient, SunshineConfig  # noqa: E402

HTTP_CLIENT: Optional[httpx.AsyncClient] = None

# Phase 3.7 — Moonlight proxy. Single shared client lives for the process;
# credentials read once at startup from config.yaml + sunshine.conf.
SUNSHINE: Optional[SunshineClient] = None
if CFG.get("sunshine"):
    SUNSHINE = SunshineClient(SunshineConfig(CFG["sunshine"]))


def db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


# ---------- Phase 3.3 catalog snapshot cache ----------
# In-memory cache of the compact JSON payload + ETag/Last-Modified.
# Invalidated whenever /api/scan or /api/embed mutates the DB.
_catalog_cache: dict = {"body": b"", "etag": "", "last_modified": "", "hash": ""}


def _invalidate_catalog_cache() -> None:
    _catalog_cache["body"] = b""
    _catalog_cache["etag"] = ""
    _catalog_cache["last_modified"] = ""
    _catalog_cache["hash"] = ""


def _build_catalog_snapshot() -> bytes:
    """Build compact catalog JSON.

    Fields: id,title,system,filename,file_ext,file_size,boxart_status,description.
    `description` is null when never backfilled. Bumps payload ~1 MB for ~1236
    described ROMs but removes the need for per-ROM GETs from the device UI.
    """
    conn = db_conn()
    rows = conn.execute(
        "SELECT id, title, system, filename, file_ext, file_size, boxart_status, description "
        "FROM roms ORDER BY title"
    ).fetchall()
    conn.close()
    items = [
        {
            "id": r["id"],
            "title": r["title"],
            "system": r["system"],
            "filename": r["filename"],
            "file_ext": r["file_ext"],
            "file_size": r["file_size"],
            "boxart_status": r["boxart_status"],
            "description": r["description"],
        }
        for r in rows
    ]
    return json.dumps(items, separators=(",", ":")).encode("utf-8")


def _get_catalog_body() -> tuple[bytes, str, str]:
    """Returns (body_bytes, etag, last_modified). Rebuilds if cache empty."""
    if _catalog_cache["body"]:
        return (
            _catalog_cache["body"],
            _catalog_cache["etag"],
            _catalog_cache["last_modified"],
        )
    body = _build_catalog_snapshot()
    h = hashlib.sha256(body).hexdigest()
    conn = db_conn()
    row = conn.execute(
        "SELECT MAX(created_at) AS m FROM roms"
    ).fetchone()
    conn.close()
    last_mod = (row["m"] if row and row["m"] else "1970-01-01T00:00:00Z")
    _catalog_cache["body"] = body
    _catalog_cache["hash"] = h
    _catalog_cache["etag"] = f'"{h[:16]}"'
    _catalog_cache["last_modified"] = last_mod
    return body, _catalog_cache["etag"], _catalog_cache["last_modified"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    global HTTP_CLIENT
    HTTP_CLIENT = httpx.AsyncClient(follow_redirects=True)
    # initial DB init
    scanner_mod.init_db(DB_PATH)
    yield
    await HTTP_CLIENT.aclose()
    HTTP_CLIENT = None
    if SUNSHINE is not None:
        await SUNSHINE.aclose()


app = FastAPI(title="SlothOS ROMs", version="0.1.0", lifespan=lifespan)
templates = Jinja2Templates(directory=str(HERE / "templates"))


@app.middleware("http")
async def coop_coep_middleware(request: Request, call_next):
    """Inject COOP/COEP headers on /play/* and /static/emujs/* for SharedArrayBuffer.

    v4 paths (/play/, /static/emujs/) get the full COEP treatment for threaded WASM.
    v3 paths (/play-v3/, /static/emujs-3.1.5/) are excluded so cross-origin socket.io
    to the netplay server on :8445 isn't blocked by CORP.
    """
    resp: Response = await call_next(request)
    path = request.url.path
    # match /play/ but NOT /play-v3/
    v4_play = path.startswith("/play/") or path == "/play"
    v4_static = path.startswith("/static/emujs/")
    if v4_play or v4_static:
        resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        resp.headers["Cross-Origin-Embedder-Policy"] = "require-corp"
        resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    return resp


# ---------- API ----------

@app.get("/api/health")
async def health():
    return {"ok": True}


@app.post("/api/scan")
async def api_scan():
    """Re-scan ROM directory and rebuild catalog. FTS5 stays in sync via triggers."""
    result = await asyncio.to_thread(
        scanner_mod.scan, ROMS_DIR, DB_PATH, CORES_PATH
    )
    _invalidate_catalog_cache()
    return result


# ---------- Phase 3.3 catalog snapshot + search ----------


@app.get("/api/catalog.json")
async def api_catalog_json(request: Request):
    """Compact catalog snapshot for offline-first browsing on the device."""
    body, etag, last_mod = await asyncio.to_thread(_get_catalog_body)
    if_none_match = request.headers.get("if-none-match")
    if if_none_match and if_none_match == etag:
        return Response(status_code=304, headers={"ETag": etag})
    return Response(
        content=body,
        media_type="application/json",
        headers={
            "ETag": etag,
            "Last-Modified": last_mod,
            "Cache-Control": "no-cache",
        },
    )


@app.head("/api/catalog.json")
async def api_catalog_json_head(request: Request):
    """Cheap poll — device sends If-None-Match and reads 304 / ETag."""
    _, etag, last_mod = await asyncio.to_thread(_get_catalog_body)
    if_none_match = request.headers.get("if-none-match")
    if if_none_match and if_none_match == etag:
        return Response(status_code=304, headers={"ETag": etag})
    body_size = len(_catalog_cache["body"])
    return Response(
        status_code=200,
        headers={
            "ETag": etag,
            "Last-Modified": last_mod,
            "Content-Length": str(body_size),
            "Cache-Control": "no-cache",
        },
    )


@app.get("/api/catalog.db")
async def api_catalog_db():
    """Raw SQLite snapshot (uses sqlite3 backup API to avoid half-written WAL)."""
    tmp = tempfile.NamedTemporaryFile(
        prefix="slothos-catalog-", suffix=".db", delete=False
    )
    tmp.close()
    tmp_path = Path(tmp.name)

    def _backup():
        src = sqlite3.connect(str(DB_PATH))
        try:
            dst = sqlite3.connect(str(tmp_path))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()

    await asyncio.to_thread(_backup)
    return FileResponse(
        str(tmp_path),
        media_type="application/x-sqlite3",
        filename="catalog.db",
    )


@app.post("/api/search")
async def api_search(payload: dict):
    """BM25 search over ROM titles (+ descriptions when backfilled).

    Body: {"query": str, "system": Optional[str], "limit": int=20}.
    Runs entirely inside SQLite FTS5 — no external service dependency.
    """
    query = (payload or {}).get("query", "").strip()
    if not query:
        raise HTTPException(400, "query is required")
    system = (payload or {}).get("system")
    if system == "":
        system = None
    limit_raw = (payload or {}).get("limit", 20)
    try:
        limit = max(1, min(100, int(limit_raw)))
    except (TypeError, ValueError):
        limit = 20

    t0 = time.perf_counter()
    items = await asyncio.to_thread(
        lambda: search_mod.bm25_search(DB_PATH, query, system=system, limit=limit)
    )
    took_ms = int((time.perf_counter() - t0) * 1000)
    return {"items": items, "took_ms": took_ms}


def _row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "system": row["system"],
        "filename": row["filename"],
        "file_ext": row["file_ext"],
        "file_size": row["file_size"],
        "crc32": row["crc32"],
        "boxart_status": row["boxart_status"],
        "boxart_url": f"/boxart/{row['system']}/{row['title']}",
        "play_url": f"/play/{row['id']}",
    }


@app.get("/api/library")
async def library(
    system: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    clauses, params = [], []
    if system and system in CORES:
        clauses.append("system = ?")
        params.append(system)
    if q:
        clauses.append("title LIKE ?")
        params.append(f"%{q}%")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT * FROM roms{where} ORDER BY title LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    conn = db_conn()
    rows = conn.execute(sql, params).fetchall()
    total = conn.execute(
        f"SELECT COUNT(*) FROM roms{where}", params[:-2]
    ).fetchone()[0] if clauses else conn.execute("SELECT COUNT(*) FROM roms").fetchone()[0]
    conn.close()
    return {
        "total": total,
        "items": [_row_to_dict(r) for r in rows],
        "limit": limit,
        "offset": offset,
    }


@app.get("/api/library/{rom_id}")
async def library_one(rom_id: int = FPath(..., ge=1)):
    conn = db_conn()
    row = conn.execute("SELECT * FROM roms WHERE id=?", (rom_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "ROM not found")
    return _row_to_dict(row)


@app.api_route("/roms/{system}/{filename:path}", methods=["GET", "HEAD"])
async def serve_rom(system: str, filename: str):
    if system not in CORES:
        raise HTTPException(404, "Unknown system")
    # prevent traversal
    safe_name = Path(filename).name
    rom_path = (ROMS_DIR / system / safe_name).resolve()
    try:
        rom_path.relative_to(ROMS_DIR.resolve())
    except ValueError:
        raise HTTPException(400, "Bad path")
    if not rom_path.is_file():
        raise HTTPException(404, "ROM not found")
    return FileResponse(str(rom_path), filename=safe_name)


@app.get("/boxart/{system}/{title:path}")
async def serve_boxart(system: str, title: str):
    if system not in CORES:
        raise HTTPException(404, "Unknown system")
    repo = CORES[system].get("thumbnails_repo", "")
    from boxart import fetch_and_cache
    assert HTTP_CLIENT is not None
    png, status = await fetch_and_cache(title, system, repo, BOXART_DIR, HTTP_CLIENT)
    # update catalog status asynchronously (best-effort)
    try:
        conn = db_conn()
        conn.execute(
            "UPDATE roms SET boxart_status=? WHERE system=? AND title=?",
            (status, system, title),
        )
        conn.commit()
        conn.close()
    except sqlite3.Error:
        pass
    return Response(content=png, media_type="image/png")


@app.get("/play/{rom_id}", response_class=HTMLResponse)
async def play(request: Request, rom_id: int = FPath(..., ge=1)):
    conn = db_conn()
    row = conn.execute("SELECT * FROM roms WHERE id=?", (rom_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "ROM not found")
    sys_cfg = CORES.get(row["system"], {})
    # device_id via cookie (best-effort); default to anonymous
    device_id = request.cookies.get("slothos_device") or "anon"
    return templates.TemplateResponse(
        request,
        "play.html",
        {
            "title": row["title"],
            "system": row["system"],
            "filename": row["filename"],
            "rom_id": row["id"],
            "ejs_core": sys_cfg.get("ejs_core", row["system"]),
            "device_id": device_id,
        },
    )


@app.get("/play-v3/{rom_id}", response_class=HTMLResponse)
async def play_v3(request: Request, rom_id: int = FPath(..., ge=1)):
    """v3.1.5 bundle + self-hosted netplay. Spike path — v4 stays default."""
    conn = db_conn()
    row = conn.execute("SELECT * FROM roms WHERE id=?", (rom_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "ROM not found")
    sys_cfg = CORES.get(row["system"], {})
    device_id = request.cookies.get("slothos_device") or "anon"
    return templates.TemplateResponse(
        request,
        "play_v3.html",
        {
            "title": row["title"],
            "system": row["system"],
            "filename": row["filename"],
            "rom_id": row["id"],
            "ejs_core": sys_cfg.get("ejs_core", row["system"]),
            "device_id": device_id,
            "netplay_url": NETPLAY_URL,
        },
    )


@app.get("/api/saves/{device_id}/{rom_id}")
async def saves_get(device_id: str, rom_id: int):
    safe_device = Path(device_id).name  # prevent traversal
    save_path = SAVES_DIR / safe_device / f"{rom_id}.state"
    if not save_path.is_file():
        # EmulatorJS expects 200/204 when no save exists, not 404 — return empty
        return Response(b"", media_type="application/octet-stream", status_code=204)
    return FileResponse(str(save_path), media_type="application/octet-stream")


@app.put("/api/saves/{device_id}/{rom_id}")
async def saves_put(device_id: str, rom_id: int, file: UploadFile = File(...)):
    safe_device = Path(device_id).name
    save_dir = SAVES_DIR / safe_device
    save_dir.mkdir(parents=True, exist_ok=True)
    save_path = save_dir / f"{rom_id}.state"
    # 16 MB cap
    size = 0
    async with aiofiles.open(str(save_path), "wb") as out:
        while chunk := await file.read(1 << 16):
            size += len(chunk)
            if size > 16 * (1 << 20):
                await out.close()
                save_path.unlink(missing_ok=True)
                raise HTTPException(413, "Save state too large (>16MB)")
            await out.write(chunk)
    return {"ok": True, "size": size}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html", {"systems": list(CORES.keys())})


# ---------- Phase 3.7 — Moonlight / Sunshine proxy ----------
#
# Three endpoints the device uses instead of talking to Sunshine directly.
# Sunshine serves self-signed HTTPS + basic auth on :47990; the device would
# otherwise need TLSOptions.client_unsafe() + creds on the SD card. Proxying
# through the existing :8444 plain-HTTP ROM server removes both.

@app.get("/api/moonlight/status")
async def moonlight_status():
    """Health-check used by the device wizard's Step 2.

    Returns sunshine_reachable + app_count so the wizard can show "N apps
    available" without a second round-trip.
    """
    if SUNSHINE is None:
        return {"sunshine_reachable": False, "app_count": 0, "configured": False}
    reachable = await SUNSHINE.ping()
    count = 0
    if reachable:
        try:
            apps = await SUNSHINE.fetch_apps()
            count = len(apps)
        except httpx.HTTPError:
            count = 0
    return {"sunshine_reachable": reachable, "app_count": count, "configured": True}


@app.get("/api/moonlight/apps")
async def moonlight_apps():
    """Proxy to Sunshine GET /api/apps with image paths rewritten to cover URLs.

    The device only consumes {id, name, cover_url, description}. We strip
    cover_path (Lappy-local FS path) and replace it with a relative URL the
    device can fetch via the same plain-HTTP server.
    """
    if SUNSHINE is None:
        raise HTTPException(503, "Sunshine not configured on server")
    try:
        apps = await SUNSHINE.fetch_apps()
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Sunshine upstream error: {exc}")
    items = [
        {
            "id": a.get("id"),
            "name": a.get("name") or "",
            "cover_url": f"/api/moonlight/cover/{a.get('id')}" if a.get("id") is not None else "",
            "description": a.get("description") or "",
        }
        for a in apps
    ]
    return {"items": items}


@app.get("/api/moonlight/cover/{app_id}")
async def moonlight_cover(app_id: str = FPath(...)):
    """Re-encode an app's cover image to PNG and serve it.

    Mirrors /boxart/{system}/{title} — same media_type, same device-side
    decode path (Image.load_png_from_buffer). 404 when the app has no cover
    configured or the file is missing on disk.
    """
    if SUNSHINE is None:
        raise HTTPException(503, "Sunshine not configured on server")
    png = await SUNSHINE.fetch_cover_bytes(app_id)
    if png is None:
        raise HTTPException(404, "No cover for app")
    return Response(content=png, media_type="image/png")


@app.get("/static/moonlight-setup.md", response_class=Response)
async def moonlight_setup_md():
    """Device-readable fix steps for the broken-binary state.

    Wizard Step 1 prints a pointer to this URL when /usr/bin/moonlight fails
    to load its shared libs.
    """
    md = HERE / "templates" / "moonlight-setup.md"
    if not md.is_file():
        raise HTTPException(404, "moonlight-setup.md missing on server")
    return Response(
        content=md.read_bytes(),
        media_type="text/markdown; charset=utf-8",
    )


# ---------- Phase C: pen-test recon proxies (CVE + Shodan) ----------
# These endpoints proxy requests to upstream recon APIs so the device's
# cve_lookup / shodan_query tools get compact responses without holding
# API keys or doing JSON parsing on the H700. Both reuse HTTP_CLIENT from
# lifespan(). circl.lu responses get a 5s in-memory cache; Shodan always
# revalidates because the per-IP query cost is metered.
#
# Upstream migrated 2026-06-20: cve.circl.lu/api/search/<q> was retired
# (the host replaced it with a Vulnerability-Lookup SPA returning HTML).
# New endpoint is vulnerability.circl.lu/api/vulnerability/fulltext?q=<q>
# which returns CVE-RECORD 5.1 JSON inside {"metadata":..., "data":[...]}.

_CVE_UPSTREAM = CFG.get("cve", {}).get(
    "upstream_url", "https://vulnerability.circl.lu/api/vulnerability/fulltext"
)
_SHODAN_CFG = CFG.get("shodan", {}) or {}

# Simple in-memory cache: {(q_lower): (timestamp, payload)}. circl.lu is a
# free, no-key API and rate-limits; 5 seconds of cache absorbs repeat
# queries within a single user turn.
_cve_cache: dict = {}
_CVE_CACHE_TTL = 5.0


def _load_shodan_key() -> str:
    """Read the Shodan API key from the configured secret_file. Empty if unset."""
    secret_path = _SHODAN_CFG.get("secret_file") or ""
    if not secret_path:
        return ""
    p = Path(secret_path)
    if not p.is_file():
        return ""
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _vl_record_to_hit(item: dict) -> dict:
    """Normalize a CVE-RECORD 5.1 (Vulnerability-Lookup) or legacy circl.lu
    dict into the compact {id, cvss, summary} shape the device expects."""
    # CVE-RECORD: cveMetadata.cveId
    cve_meta = item.get("cveMetadata") if isinstance(item.get("cveMetadata"), dict) else {}
    cid = cve_meta.get("cveId") or item.get("id") or ""

    # Description: containers.cna.descriptions[0].value (CVE-RECORD)
    desc = item.get("summary") or ""  # legacy
    if not desc:
        cna = (item.get("containers") or {}).get("cna") or {}
        descs = cna.get("descriptions") or []
        if descs and isinstance(descs[0], dict):
            desc = descs[0].get("value") or ""
    desc = (desc or "").strip().split("\n", 1)[0][:300]

    # CVSS: pick the highest baseScore from cna.metrics[*].cvssV{2,3_0,3_1,4_0}.baseScore
    cvss = item.get("cvss")  # legacy
    if not isinstance(cvss, (int, float)):
        cvss = None
        cna = (item.get("containers") or {}).get("cna") or {}
        for m in cna.get("metrics") or []:
            if not isinstance(m, dict):
                continue
            for vk in ("cvssV4_0", "cvssV3_1", "cvssV3_0", "cvssV2"):
                v = m.get(vk) or {}
                bs = v.get("baseScore") if isinstance(v, dict) else None
                if isinstance(bs, (int, float)) and (cvss is None or bs > cvss):
                    cvss = bs

    return {"id": cid, "cvss": cvss, "summary": desc}


@app.get("/api/cve")
async def cve_search(q: str = Query(..., min_length=1, max_length=128)):
    """Proxy to Vulnerability-Lookup (vulnerability.circl.lu/api/vulnerability/fulltext).
    Returns compact {q, hits:[{id, cvss, summary}]}."""
    import urllib.parse as _up
    qlow = q.strip().lower()
    now = time.time()
    cached = _cve_cache.get(qlow)
    if cached and (now - cached[0]) < _CVE_CACHE_TTL:
        return cached[1]

    if HTTP_CLIENT is None:
        raise HTTPException(503, "HTTP client not initialised")

    # VL fulltext takes ?q=<q>&per_page=N as query params, NOT a path segment.
    upstream = _CVE_UPSTREAM.rstrip("/") + "?q=" + _up.quote(q.strip()) + "&per_page=20"
    try:
        resp = await HTTP_CLIENT.get(upstream, timeout=15.0)
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"cve upstream error: {exc}")

    if resp.status_code == 429:
        raise HTTPException(429, "cve upstream rate-limited; try again in a moment")
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, f"cve upstream HTTP {resp.status_code}")

    try:
        raw = resp.json()
    except ValueError:
        raise HTTPException(502, "cve upstream returned non-JSON")

    # VL shape: {"metadata":..., "data":[<CVE-RECORD>]}. Defensive: also accept
    # legacy list-of-records from the old circl.lu API just in case.
    records = []
    if isinstance(raw, dict) and isinstance(raw.get("data"), list):
        records = raw["data"]
    elif isinstance(raw, list):
        records = raw

    hits = [_vl_record_to_hit(it) for it in records[:20] if isinstance(it, dict)]
    payload = {"q": q.strip(), "hits": hits}
    _cve_cache[qlow] = (now, payload)
    return payload


@app.get("/api/shodan")
async def shodan_lookup(target: str = Query(..., min_length=1, max_length=128)):
    """Proxy to api.shodan.io/shodan/host/<target>. Holds the API key.

    Returns {ip, org, os, ports:[{port, transport, service, product}], vulns:[...]}.
    HTTP 502 if Shodan returns non-200; preserves Shodan's status in the body.
    """
    import urllib.parse as _up
    api_key = _load_shodan_key()
    if not api_key:
        raise HTTPException(503, "Shodan API key not configured (server-side)")

    if HTTP_CLIENT is None:
        raise HTTPException(503, "HTTP client not initialised")

    url = (
        "https://api.shodan.io/shodan/host/"
        + _up.quote(target.strip())
        + "?key=" + api_key
    )
    try:
        resp = await HTTP_CLIENT.get(url, timeout=15.0)
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"shodan upstream error: {exc}")

    if resp.status_code != 200:
        return JSONResponse(
            status_code=502,
            content={
                "target": target.strip(),
                "upstream_status": resp.status_code,
                "detail": resp.text[:300],
            },
        )

    try:
        raw = resp.json()
    except ValueError:
        raise HTTPException(502, "shodan upstream returned non-JSON")

    if not isinstance(raw, dict):
        return {"target": target.strip(), "raw": raw}

    services = {}
    port_set = set()
    for d in raw.get("data") or []:
        if not isinstance(d, dict):
            continue
        port = d.get("port")
        transport = d.get("transport") or "?"
        if port is None:
            continue
        key = (port, transport)
        port_set.add(key)
        services[key] = {
            "port": port,
            "transport": transport,
            "service": d.get("_shodan", {}).get("module") or d.get("product") or "?",
            "product": " ".join(
                str(s) for s in [
                    d.get("product"), d.get("version"), d.get("cpe23")
                ] if s
            ).strip(),
        }
    # Fall back to the simple numeric `ports` list if there was no `data`.
    ports_out: list = list(services.values())
    if not ports_out:
        for p in (raw.get("ports") or [])[:30]:
            if isinstance(p, dict):
                ports_out.append(p)
            else:
                ports_out.append({"port": p, "transport": "?", "service": "?", "product": ""})

    vulns = raw.get("vulns") or []
    if isinstance(vulns, dict):
        vuln_list = list(vulns.keys())[:10]
    else:
        vuln_list = [str(v) for v in vulns[:10]]

    return {
        "ip": raw.get("ip_str") or target.strip(),
        "org": raw.get("org") or "",
        "os": raw.get("os") or "",
        "ports": ports_out[:30],
        "vulns": vuln_list,
    }


# ---------- Static mount (EmulatorJS bundle) ----------

if EMUJS_DIR.is_dir():
    app.mount(
        "/static/emujs",
        StaticFiles(directory=str(EMUJS_DIR)),
        name="emujs",
    )
else:
    @app.get("/static/emujs/{path:path}")
    async def emujs_missing(path: str):
        raise HTTPException(
            503,
            "EmulatorJS bundle not installed. Run scripts/fetch-emujs.sh on Lappy.",
        )


if EMUJS_V3_DIR.is_dir():
    app.mount(
        "/static/emujs-3.1.5",
        StaticFiles(directory=str(EMUJS_V3_DIR)),
        name="emujs-v3",
    )


if __name__ == "__main__":
    import uvicorn

    host = CFG.get("host", "0.0.0.0")
    port = int(CFG.get("port", 8444))
    uvicorn.run("server:app", host=host, port=port, reload="--reload" in sys.argv)
