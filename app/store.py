"""Where things live on disk, and the rules for what counts as a dataset."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from astropy.io import fits
from astropy.wcs import WCS

import jwst_tools as jt

ROOT = Path(os.environ.get("JWST_APP_ROOT") or Path(__file__).resolve().parent.parent).resolve()
DATA = ROOT / "data"
BUILDS = ROOT / "output" / "app"
PREVIEW_SIZE = 1400  # longest side of the preview, in pixels

# detail level -> how many times coarser than the sharpest input
DETAIL = {"quick": 4, "half": 2, "full": 1}

DEFAULT_LOOK = {
    "black": 1.0, "white": 99.8, "asinh": 0.05, "saturation": 1.0,
    "neutral_sky": True, "require_all": True, "channels": {},
}


class UserError(Exception):
    """A problem to show to the person as-is."""


def slugify(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._") or "dataset"


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def find_datasets() -> dict[str, Path]:
    """Every folder in data/ or a MAST_* download that directly holds i2d files."""
    tops = [DATA] + sorted(ROOT.glob("MAST_*"))
    found = {}
    for top in tops:
        if not top.is_dir():
            continue
        for p in sorted(top.rglob("*_i2d.fits")):
            found[p.parent.relative_to(ROOT).as_posix()] = p.parent
    return found


def dataset_dir(ds_id: str) -> Path:
    folder = find_datasets().get(ds_id)
    if folder is None:
        raise UserError("That dataset is no longer on disk.")
    return folder


def build_root(ds_id: str) -> Path:
    # the hash keeps e.g. "a/b" and "a-b" from sharing a folder
    return BUILDS / f"{slugify(ds_id)}-{hashlib.sha1(ds_id.encode()).hexdigest()[:6]}"


def build_dir(ds_id: str, detail: str) -> Path:
    if detail not in DETAIL:
        raise UserError("Unknown detail level.")
    return build_root(ds_id) / detail


def unfinished_dir(ds_id: str, detail: str) -> Path:
    return build_root(ds_id) / f".{detail}.building"


_file_cache: dict[tuple, dict] = {}


def file_info(path: Path) -> dict:
    """Header summary of one i2d file (cached until the file changes)."""
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    if key not in _file_cache:
        try:
            h = fits.getheader(path, 0)
            sci = fits.getheader(path, "SCI")
            wcs = WCS(sci)
            centre = wcs.pixel_to_world(sci["NAXIS1"] / 2, sci["NAXIS2"] / 2)
            info = {
                "filter": jt.effective_filter(h), "instrument": str(h.get("INSTRUME", "")),
                "detector": str(h.get("DETECTOR", "")), "target": str(h.get("TARGPROP", "")),
                "date": str(h.get("DATE-OBS", "")), "exptime": float(h.get("EFFEXPTM") or 0),
                "program": str(h.get("PROGRAM", "")), "width": sci["NAXIS1"], "height": sci["NAXIS2"],
                "scale": jt.pixel_scale(wcs), "ra": float(centre.icrs.ra.deg),
                "dec": float(centre.icrs.dec.deg), "error": None,
            }
            if not info["filter"]:
                info["error"] = "The header doesn't name a filter."
        except Exception as e:  # unreadable or half-copied file: report it, don't hide the rest
            info = {"filter": "", "error": f"Can't read this file ({type(e).__name__})."}
        _file_cache[key] = info
    return {"name": path.name, "size": st.st_size, **_file_cache[key]}


def dataset_files(folder: Path) -> list[dict]:
    return [file_info(p) for p in sorted(folder.glob("*_i2d.fits"))]


def pick_files(folder: Path, names: list[str]) -> list[jt.JwstFile]:
    """Catalog entries for the chosen file names (must be in this folder)."""
    wanted = set(names)
    files = []
    for p in sorted(folder.glob("*_i2d.fits")):
        if p.name not in wanted:
            continue
        info = file_info(p)
        if info["error"]:
            raise UserError(f"{p.name}: {info['error']}")
        files.append(jt.JwstFile(path=p, product="i2d", instrument=info["instrument"],
                                 detector=info["detector"], filter=info["filter"], pupil="",
                                 target=info["target"], exptime=info["exptime"]))
    if not files:
        raise UserError("Choose at least one file.")
    return files


def too_spread_out(files: list[jt.JwstFile], shape: tuple[int, int], native: float) -> bool:
    """True if the files are so far apart that the image would be mostly empty (or huge)."""
    grid = shape[0] * shape[1] * native**2
    covered = sum(i["width"] * i["height"] * i["scale"] ** 2 for i in (file_info(f.path) for f in files))
    return grid > 20 * covered or shape[0] * shape[1] > 400e6


def plan(folder: Path, names: list[str]) -> dict:
    """Output size per detail level, so the choice can be made before building."""
    files = pick_files(folder, names)
    _, (h, w), native = jt.plan_grid(files)
    levels = {}
    for detail, k in DETAIL.items():
        hh, ww = h // k, w // k
        levels[detail] = {
            "width": ww, "height": hh, "scale": native * k,
            # working memory: coadd keeps several 64-bit copies of the grid
            "memory": 1e9 + hh * ww * 60,
            "disk": hh * ww * 4 * len({f.filter for f in files}),
        }
    return {"levels": levels, "too_big": too_spread_out(files, (h, w), native)}


def clean_look(look, filters: list[str]) -> dict:
    """Fill in defaults and clamp everything, whatever the browser sent."""
    look = look if isinstance(look, dict) else {}

    def num(src, key, lo, hi, default):
        try:
            v = float(src.get(key, default))
        except (TypeError, ValueError):
            return default
        return min(max(v, lo), hi) if v == v else default

    d = DEFAULT_LOOK
    out = {
        "black": num(look, "black", 0, 60, d["black"]),
        "white": num(look, "white", 61, 100, d["white"]),
        "asinh": num(look, "asinh", 0.001, 1, d["asinh"]),
        "saturation": num(look, "saturation", 0, 3, d["saturation"]),
        "neutral_sky": bool(look.get("neutral_sky", True)),
        "require_all": bool(look.get("require_all", True)),
        "channels": {},
    }
    colours = jt.default_colours(filters)
    chans = look.get("channels") if isinstance(look.get("channels"), dict) else {}
    for f in filters:
        c = chans.get(f) if isinstance(chans.get(f), dict) else {}
        colour = str(c.get("colour", ""))
        out["channels"][f] = {
            "colour": colour if re.fullmatch(r"#[0-9a-fA-F]{6}", colour) else colours[f],
            "strength": num(c, "strength", 0, 2, 1.0),
            "on": bool(c.get("on", True)),
        }
    return out


def compose_kwargs(look: dict) -> dict:
    return {
        "colours": {f: c["colour"] for f, c in look["channels"].items()},
        "strengths": {f: c["strength"] for f, c in look["channels"].items()},
        "a": look["asinh"], "neutral_sky": look["neutral_sky"],
        "require_all": look["require_all"], "saturation": look["saturation"],
    }
