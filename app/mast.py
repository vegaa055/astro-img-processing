"""Search MAST, the public JWST archive."""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor

import requests

import jwst_tools as jt
from app.store import UserError, slugify

BASE = os.environ.get("JWST_APP_MAST_URL", "https://mast.stsci.edu/api/v0.1/Download/file")
URI = re.compile(r"mast:JWST/product/[A-Za-z0-9._-]+_i2d\.fits")
_sizes: dict[str, int] = {}


def _filter_name(text: str) -> str:
    """'F444W;F405N' means the narrow filter sits on top of the wide one."""
    parts = [p for p in text.upper().split(";") if p and p != "CLEAR"]
    narrow = [p for p in parts if re.fullmatch(r"F\d+N", p)]
    return (narrow or parts or [text])[0]


def search(target: str, radius) -> list[dict]:
    """Combined (Level 3) public NIRCam and MIRI images near a target, grouped by observation."""
    target = " ".join(target.split())[:100]
    if not target:
        raise UserError("Type a target name, like NGC 3132 or M 16.")
    try:
        radius = min(max(float(radius), 0.5), 30)
    except (TypeError, ValueError):
        radius = 3.0

    from astroquery.exceptions import ResolverError
    from astroquery.mast import Observations
    try:
        rows = Observations.query_criteria(
            objectname=target, radius=f"{radius / 60:.5f} deg", obs_collection="JWST", calib_level=3,
            dataproduct_type="image", dataRights="PUBLIC", instrument_name=["NIRCAM/IMAGE", "MIRI/IMAGE"])
    except ResolverError:
        raise UserError(f"MAST doesn't recognise “{target}”. Try a catalogue name like NGC 3132, "
                        "or coordinates like 151.755 -40.436.")
    except (requests.RequestException, TimeoutError):
        raise UserError("Couldn't reach MAST. Check your connection and search again.")

    groups: dict[str, dict] = {}
    for r in rows:
        uri, obs_id = str(r["dataURL"]), str(r["obs_id"])
        if not URI.fullmatch(uri):
            continue
        key = "_".join(obs_id.split("_")[:3])  # program-observation, target, instrument
        g = groups.setdefault(key, {
            "key": key, "target": str(r["target_name"]), "program": str(r["proposal_id"]),
            "title": str(r["obs_title"]), "instrument": str(r["instrument_name"]).split("/")[0],
            "folder": slugify(f"{r['target_name']}_{key}"), "files": {}})
        name = _filter_name(str(r["filters"]))
        g["files"][uri] = {"uri": uri, "filename": uri.rsplit("/", 1)[1], "filter": name,
                           "wavelength": jt.filter_wavelength(name), "exptime": float(r["t_exptime"] or 0)}
    out = []
    for g in groups.values():
        g["files"] = sorted(g["files"].values(), key=lambda f: (f["wavelength"], f["filename"]))
        out.append(g)
    out.sort(key=lambda g: (-len({f["filter"] for f in g["files"]}), g["key"]))
    return out[:100]


def _size(uri: str) -> int | None:
    if uri in _sizes:
        return _sizes[uri]
    try:
        r = requests.head(BASE, params={"uri": uri}, allow_redirects=True, timeout=30)
        size = int(r.headers.get("Content-Length") or 0) if r.ok else 0
    except (requests.RequestException, ValueError):
        return None
    if size:
        _sizes[uri] = size
    return size or None


def sizes(uris: list[str]) -> dict[str, int | None]:
    """File sizes as MAST reports them, without downloading anything."""
    if any(not URI.fullmatch(u) for u in uris):
        raise UserError("That isn't a JWST image file.")
    with ThreadPoolExecutor(6) as pool:
        return dict(zip(uris, pool.map(_size, uris)))
