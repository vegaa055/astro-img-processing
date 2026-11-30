"""The local web server. Only listens on this computer (127.0.0.1)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import threading
import traceback
import uuid
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import tornado.web
from astropy.io import fits
from PIL import Image

import jwst_tools as jt
from app import mast, store
from app.jobs import Jobs
from app.store import UserError

STATIC = Path(__file__).parent / "static"
MAX_UPLOAD = 60 * 1024**3
I2D = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*_i2d\.fits")

jobs = Jobs()
render_pool = ThreadPoolExecutor(2)
search_pool = ThreadPoolExecutor(2)
disk_pool = ThreadPoolExecutor(2)


async def in_pool(pool, fn, *args):
    return await asyncio.get_running_loop().run_in_executor(pool, fn, *args)


# --- rendering ---------------------------------------------------------------

_preview_cache: OrderedDict[tuple, dict] = OrderedDict()
_level_cache: OrderedDict[tuple, tuple] = OrderedDict()
_cache_lock = threading.Lock()


def load_build(ds_id: str, detail: str) -> tuple[Path, dict]:
    d = store.build_dir(ds_id, detail)
    info = store.read_json(d / "build.json")
    if not info:
        raise UserError("Build this image first.")
    return d, info


def load_previews(d: Path, info: dict) -> dict[str, np.ndarray]:
    key = (str(d), info["built"])
    with _cache_lock:
        if key in _preview_cache:
            _preview_cache.move_to_end(key)
            return _preview_cache[key]
    with np.load(d / "preview.npz") as z:
        arrays = {f: z[f] for f in info["filters"]}
    with _cache_lock:
        _preview_cache[key] = arrays
        while len(_preview_cache) > 2:
            _preview_cache.popitem(last=False)
    return arrays


def get_levels(d: Path, info: dict, previews: dict, look: dict, filters: list[str]) -> dict:
    levels = {}
    for f in filters:
        key = (str(d), info["built"], f, look["black"], look["white"], look["asinh"])
        with _cache_lock:
            hit = _level_cache.get(key)
        if hit is None:
            hit = jt.measure_levels(previews[f], look["black"], look["white"], look["asinh"])
            with _cache_lock:
                _level_cache[key] = hit
                while len(_level_cache) > 400:
                    _level_cache.popitem(last=False)
        levels[f] = hit
    return levels


def to_jpeg(rgb: np.ndarray, quality: int) -> bytes:
    buf = io.BytesIO()
    Image.fromarray((np.flipud(rgb) * 255 + 0.5).astype(np.uint8)).save(buf, "JPEG", quality=quality,
                                                                        subsampling=0)
    return buf.getvalue()


def render(body: dict) -> tuple[bytes, str]:
    """Returns (JPEG, \"x y w h\" of the area it covers, in mosaic pixels from the top-left)."""
    d, info = load_build(body.get("dataset"), body.get("detail"))
    look = store.clean_look(body.get("look"), info["filters"])
    on = [f for f in info["filters"] if look["channels"][f]["on"]]
    if not on:
        raise UserError("Turn on at least one filter.")
    previews = load_previews(d, info)
    levels = get_levels(d, info, previews, look, on)
    kwargs = store.compose_kwargs(look)
    region = body.get("region")
    if not region:
        rgb = jt.compose(((f, previews[f]) for f in on), levels, **kwargs)
        step = info["preview_step"]
        h, w = rgb.shape[0] * step, rgb.shape[1] * step
        return to_jpeg(rgb, 92), f"0 {info['height'] - h} {w} {h}"

    # A zoomed-in crop, straight from the full mosaic. x, y, w, h are in mosaic
    # pixels from the top-left of the picture; FITS rows count from the bottom.
    W, H = info["width"], info["height"]
    try:
        x, y, w, h = (int(region[k]) for k in "xywh")
    except (TypeError, KeyError, ValueError):
        raise UserError("That area isn't readable.")
    x0, x1 = max(0, x), min(W, x + w)
    row0, row1 = max(0, H - (y + h)), min(H, H - y)
    if x1 <= x0 or row1 <= row0 or (x1 - x0) * (row1 - row0) > 16e6:
        raise UserError("That area is outside the image or too large.")
    pad = 64  # so star cores cut by the crop edge still get filled
    px0, px1 = max(0, x0 - pad), min(W, x1 + pad)
    pr0, pr1 = max(0, row0 - pad), min(H, row1 + pad)
    k = max(1, int(np.ceil(max(x1 - x0, row1 - row0) / 1800)))

    def crops():
        for f in on:
            with fits.open(d / f"mosaic_{f}.fits") as hdul:
                img = np.array(hdul[0].section[pr0:pr1, px0:px1], dtype=np.float32)
            img = jt.fill_small_holes(img)[row0 - pr0:row1 - pr0, x0 - px0:x1 - px0]
            yield f, (jt.block_average(img, k) if k > 1 else img)

    rgb = jt.compose(crops(), levels, **kwargs)
    if k > 1:  # drop the NaN padding block_average adds past the crop
        rgb = rgb[:(row1 - row0) // k or 1, :(x1 - x0) // k or 1]
    h, w = rgb.shape[0] * k, rgb.shape[1] * k
    return to_jpeg(rgb, 92), f"{x0} {H - row0 - h} {w} {h}"


# --- datasets ----------------------------------------------------------------

def describe(ds_id: str, folder: Path) -> dict:
    files = store.dataset_files(folder)
    good = [f for f in files if not f["error"]]
    targets = sorted({f["target"] for f in good if f["target"]})
    builds = {}
    for detail in store.DETAIL:
        info = store.read_json(store.build_dir(ds_id, detail) / "build.json")
        if info:
            builds[detail] = info
    names = store.read_json(store.build_root(ds_id) / "name.json", {})
    default = ", ".join(targets[:2]) or folder.name
    newest = max(builds.values(), key=lambda b: b["built"]) if builds else None
    filters = newest["filters"] if newest else sorted({f["filter"] for f in good}, key=jt.filter_wavelength)
    return {
        "id": ds_id, "name": names.get("name") or default, "folder": ds_id,
        "filters": sorted({f["filter"] for f in good}, key=jt.filter_wavelength),
        "wavelengths": {f["filter"]: jt.filter_wavelength(f["filter"]) for f in good},
        "size": sum(f["size"] for f in files), "files": files, "builds": builds,
        "look": store.clean_look(store.read_json(store.build_root(ds_id) / "look.json"), filters),
        "default_look": store.clean_look(None, filters),
    }


def all_datasets() -> list[dict]:
    found = [describe(i, p) for i, p in store.find_datasets().items()]
    return sorted(found, key=lambda d: (d["name"].lower(), d["id"]))


# --- HTTP --------------------------------------------------------------------

class Base(tornado.web.RequestHandler):
    def prepare(self):
        # Only answer to this computer's own names, so a web page elsewhere
        # can't reach the app by pointing a domain at 127.0.0.1.
        port = self.application.settings["port"]
        if self.request.host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            raise tornado.web.HTTPError(403)
        # Other sites can't set this header without permission we never give.
        if self.request.method != "GET" and self.request.headers.get("X-JWST-App") != "1":
            raise tornado.web.HTTPError(403)

    def set_default_headers(self):
        self.set_header("Cache-Control", "no-store")
        self.set_header("X-Content-Type-Options", "nosniff")
        self.set_header("Content-Security-Policy",
                        "default-src 'self'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; "
                        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")

    def body(self) -> dict:
        try:
            value = json.loads(self.request.body or b"{}")
        except ValueError:
            raise UserError("The request wasn't readable.")
        if not isinstance(value, dict):
            raise UserError("The request wasn't readable.")
        return value

    def write_error(self, status_code, **kwargs):
        err = (kwargs.get("exc_info") or (None, None, None))[1]
        if isinstance(err, UserError):
            self.set_status(400)
            self.finish({"error": str(err)})
        else:
            self.finish({"error": f"Something went wrong ({status_code}). Details are in the app's window."})

    def log_exception(self, typ, value, tb):
        if not isinstance(value, (UserError, tornado.web.HTTPError)):
            traceback.print_exception(typ, value, tb)


def str_list(body: dict, key: str) -> list[str]:
    value = body.get(key)
    return [str(v) for v in value[:500]] if isinstance(value, list) else []


class DatasetsHandler(Base):
    async def get(self):
        self.write({"datasets": await in_pool(disk_pool, all_datasets)})


class PlanHandler(Base):
    async def post(self):
        b = self.body()
        folder = store.dataset_dir(b.get("dataset"))
        self.write(await in_pool(disk_pool, store.plan, folder, str_list(b, "files")))


class NameHandler(Base):
    def post(self):
        b = self.body()
        store.dataset_dir(b.get("dataset"))
        name = " ".join(str(b.get("name", "")).split())[:80]
        store.write_json(store.build_root(b["dataset"]) / "name.json", {"name": name})
        self.write({"ok": True})


class LookHandler(Base):
    def post(self):
        b = self.body()
        _, info = load_build(b.get("dataset"), b.get("detail"))
        store.write_json(store.build_root(b["dataset"]) / "look.json",
                         store.clean_look(b.get("look"), info["filters"]))
        self.write({"ok": True})


class RenderHandler(Base):
    async def post(self):
        data, area = await in_pool(render_pool, render, self.body())
        self.set_header("X-Area", area)
        self.set_header("Content-Type", "image/jpeg")
        self.write(data)


class BuildHandler(Base):
    def post(self):
        b = self.body()
        ds = b.get("dataset")
        folder = store.dataset_dir(ds)
        if b.get("detail") not in store.DETAIL:
            raise UserError("Unknown detail level.")
        files = [f.path.name for f in store.pick_files(folder, str_list(b, "files"))]
        if jobs.building(ds):
            raise UserError("This dataset is already being built.")
        self.write(jobs.add("build", f"Build {b.get('name') or ds}",
                            {"dataset": ds, "files": files, "detail": b["detail"]}))


class ExportHandler(Base):
    def post(self):
        b = self.body()
        load_build(b.get("dataset"), b.get("detail"))
        name = str(b.get("name") or "image")
        self.write(jobs.add("export", f"Export {name}", {
            "dataset": b["dataset"], "detail": b["detail"], "look": b.get("look"), "name": name}))

    def get(self):
        ds, name = self.get_argument("dataset"), self.get_argument("file")
        store.dataset_dir(ds)
        folder = store.build_root(ds) / "exports"
        path = folder / name
        if path.parent != folder or path.suffix != ".png" or not path.is_file():
            raise tornado.web.HTTPError(404)
        self.set_header("Content-Type", "image/png")
        self.set_header("Content-Disposition", f'attachment; filename="{store.slugify(path.stem)}.png"')
        self.set_header("Content-Length", str(path.stat().st_size))
        self._path = path
        return self._stream()

    async def _stream(self):
        with open(self._path, "rb") as fh:
            while chunk := fh.read(1 << 20):
                self.write(chunk)
                await self.flush()


class JobsHandler(Base):
    def get(self):
        self.write({"jobs": jobs.list()})

    def post(self):
        b = self.body()
        {"cancel": jobs.cancel, "dismiss": jobs.dismiss}[
            "cancel" if b.get("action") == "cancel" else "dismiss"](int(b.get("id", 0)))
        self.write({"jobs": jobs.list()})


class SearchHandler(Base):
    async def post(self):
        b = self.body()
        groups = await in_pool(search_pool, mast.search, str(b.get("target", "")), b.get("radius", 3))
        have = {f["name"] for d in await in_pool(disk_pool, all_datasets) for f in d["files"] if not f["error"]}
        for g in groups:
            for f in g["files"]:
                f["have"] = f["filename"] in have
        self.write({"groups": groups})


class SizesHandler(Base):
    async def post(self):
        uris = str_list(self.body(), "uris")
        self.write({"sizes": await in_pool(search_pool, mast.sizes, uris)})


class DownloadHandler(Base):
    async def post(self):
        b = self.body()
        uris = str_list(b, "uris")
        if not uris:
            raise UserError("Choose at least one file.")
        # Sizes come from MAST, not the browser: the download is checked against them
        sizes = await in_pool(search_pool, mast.sizes, uris)
        missing = [u for u in uris if not sizes.get(u)]
        if missing:
            raise UserError("MAST didn't report a size for some files. Try again in a moment.")
        items = [{"uri": u, "filename": u.rsplit("/", 1)[1], "size": sizes[u]} for u in uris]
        folder = store.slugify(str(b.get("folder") or "download"))
        self.write(jobs.add("download", f"Download {b.get('title') or folder}",
                            {"folder": folder, "items": items}))


@tornado.web.stream_request_body
class UploadHandler(Base):
    """Receives one .fits or .zip file, streamed straight to disk."""

    def initialize(self):
        self.tmp = self.fh = None

    def prepare(self):
        super().prepare()
        if self.request.method != "PUT":
            return
        self.request.connection.set_max_body_size(MAX_UPLOAD)
        self.name = Path(self.get_query_argument("name").replace("\\", "/")).name
        self.dest = store.DATA / store.slugify(self.get_query_argument("folder"))
        if not (I2D.fullmatch(self.name) or self.name.lower().endswith(".zip")):
            raise UserError("Only *_i2d.fits files, or a MAST .zip that contains them, can be added.")
        size = int(self.request.headers.get("Content-Length") or 0)
        store.DATA.mkdir(parents=True, exist_ok=True)
        if size > shutil.disk_usage(store.DATA).free - 2e9:
            raise UserError("Not enough disk space for this file.")
        self.tmp = store.DATA / f".upload-{uuid.uuid4().hex}"
        self.fh = open(self.tmp, "wb")

    async def data_received(self, chunk):
        if self.fh:
            await in_pool(disk_pool, self.fh.write, chunk)

    async def put(self):
        self.fh.close()
        expected = int(self.request.headers.get("Content-Length") or -1)
        if expected >= 0 and self.tmp.stat().st_size != expected:
            raise UserError(f"{self.name} arrived incomplete. Add it again.")
        added = await in_pool(disk_pool, self._store)
        self.write({"added": added})

    def _store(self) -> list[str]:
        if not self.name.lower().endswith(".zip"):
            self._place(self.tmp, self.name)
            return [self.name]
        added = []
        try:
            with zipfile.ZipFile(self.tmp) as z:
                # Base names only, so an archive can't write outside the folder
                members = [(m, Path(m.filename.replace("\\", "/")).name) for m in z.infolist() if not m.is_dir()]
                members = [(m, n) for m, n in members if I2D.fullmatch(n)]
                if sum(m.file_size for m, _ in members) > shutil.disk_usage(store.DATA).free - 2e9:
                    raise UserError("Not enough disk space to unpack this zip.")
                for m, n in members:
                    out = store.DATA / f".upload-{uuid.uuid4().hex}"
                    try:
                        with z.open(m) as src, open(out, "wb") as dst:
                            shutil.copyfileobj(src, dst, 1 << 20)
                        self._place(out, n)
                        added.append(n)
                    finally:
                        out.unlink(missing_ok=True)
        except zipfile.BadZipFile:
            raise UserError(f"{self.name} isn't a readable zip file.")
        if not added:
            raise UserError(f"{self.name} has no *_i2d.fits files in it.")
        return added

    def _place(self, tmp: Path, name: str) -> None:
        info = store.file_info(tmp)
        if info["error"]:
            raise UserError(f"{name}: {info['error']}")
        self.dest.mkdir(parents=True, exist_ok=True)
        target = self.dest / name
        if target.exists():
            if target.stat().st_size == tmp.stat().st_size:
                return  # already have it
            raise UserError(f"A different {name} is already in {self.dest.name}. Use another dataset name.")
        os.replace(tmp, target)

    def _cleanup(self):
        if self.fh:
            self.fh.close()
        if self.tmp:
            try:
                self.tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def on_finish(self):
        self._cleanup()

    def on_connection_close(self):
        self._cleanup()


class PageHandler(Base):
    TYPES = {".html": "text/html", ".css": "text/css", ".js": "text/javascript"}

    def get(self, name=""):
        path = STATIC / (name or "index.html")
        if path.parent != STATIC or path.suffix not in self.TYPES or not path.is_file():
            raise tornado.web.HTTPError(404)
        self.set_header("Content-Type", self.TYPES[path.suffix] + "; charset=utf-8")
        self.write(path.read_bytes())


def make_app(port: int) -> tornado.web.Application:
    return tornado.web.Application([
        (r"/api/datasets", DatasetsHandler), (r"/api/plan", PlanHandler), (r"/api/name", NameHandler),
        (r"/api/look", LookHandler), (r"/api/render", RenderHandler), (r"/api/build", BuildHandler),
        (r"/api/export", ExportHandler), (r"/api/jobs", JobsHandler), (r"/api/search", SearchHandler),
        (r"/api/sizes", SizesHandler), (r"/api/download", DownloadHandler), (r"/api/upload", UploadHandler),
        (r"/([a-z]*\.?[a-z]*)", PageHandler),
    ], port=port)
