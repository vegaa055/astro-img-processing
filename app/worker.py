"""Runs one job in its own process and reports progress as JSON lines.

A separate process means a job can be cancelled cleanly, and running out of
memory can't take the server down.

    python -m app.worker <build|export|download>   (job spec as JSON on stdin)
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

import numpy as np

_out = sys.stdout


def report(progress: float, message: str) -> None:
    print(json.dumps({"progress": round(progress, 4), "message": message}), file=_out, flush=True)


def build(spec: dict) -> dict:
    import jwst_tools as jt
    from app import store

    folder = store.dataset_dir(spec["dataset"])
    files = store.pick_files(folder, spec["files"])
    detail = spec["detail"]
    final = store.build_dir(spec["dataset"], detail)
    tmp = store.unfinished_dir(spec["dataset"], detail)
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)

    _, shape, native = jt.plan_grid(files)
    if store.too_spread_out(files, shape, native):
        raise store.UserError("These files cover places too far apart on the sky for one image. "
                              "Choose files from a single target.")
    scale = native * store.DETAIL[detail]
    filters = sorted({f.filter for f in files}, key=jt.filter_wavelength)
    n = len(filters)
    previews = {}
    k = out_shape = None
    report(0.01, f"Combining {filters[0]} (1 of {n})")
    for i, (filt, img, wcs) in enumerate(jt.iter_mosaics(files, scale)):
        report((i + 0.7) / n, f"Saving {filt}")
        jt.save_fits(img, wcs, tmp / f"mosaic_{filt}.fits")
        out_shape = img.shape
        k = max(1, -(-max(out_shape) // store.PREVIEW_SIZE))
        previews[filt] = jt.block_average(jt.fill_small_holes(img), k)
        if i + 1 < n:
            report((i + 1) / n, f"Combining {filters[i + 1]} ({i + 2} of {n})")
    np.savez(tmp / "preview.npz", **previews)
    store.write_json(tmp / "build.json", {
        "filters": filters, "files": sorted(f.path.name for f in files),
        "width": int(out_shape[1]), "height": int(out_shape[0]), "preview_step": int(k),
        "scale": scale, "built": time.time(),
    })

    # Swap the finished build in. Windows refuses while a file is being read,
    # so give a preview request a moment to finish.
    for attempt in range(20):
        try:
            if final.exists():
                shutil.rmtree(final)
            os.replace(tmp, final)
            break
        except OSError:
            if attempt == 19:
                raise
            time.sleep(0.3)
    return {"detail": detail}


def export(spec: dict) -> dict:
    import jwst_tools as jt
    from astropy.io import fits
    from PIL import Image
    from app import store

    d = store.build_dir(spec["dataset"], spec["detail"])
    info = store.read_json(d / "build.json")
    if not info:
        raise store.UserError("Build this image first.")
    look = store.clean_look(spec["look"], info["filters"])
    on = [f for f in info["filters"] if look["channels"][f]["on"]]
    if not on:
        raise store.UserError("Turn on at least one filter.")
    with np.load(d / "preview.npz") as z:
        levels = {f: jt.measure_levels(z[f], look["black"], look["white"], look["asinh"]) for f in on}

    def channels():
        for i, f in enumerate(on):
            report(i / (len(on) + 1), f"Adding {f} ({i + 1} of {len(on)})")
            img = fits.getdata(d / f"mosaic_{f}.fits").astype(np.float32)
            yield f, jt.fill_small_holes(img)

    rgb = jt.compose(channels(), levels, **store.compose_kwargs(look))
    report(len(on) / (len(on) + 1), "Writing PNG")
    name = f"{store.slugify(spec['name'])}_{spec['detail']}_{time.strftime('%Y%m%d-%H%M%S')}.png"
    out = store.build_root(spec["dataset"]) / "exports" / name
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".part")
    Image.fromarray((np.flipud(rgb) * 255 + 0.5).astype(np.uint8)).save(tmp, format="PNG")
    os.replace(tmp, out)
    return {"file": name, "path": str(out)}


def download(spec: dict) -> dict:
    import requests
    from app import store

    base = os.environ.get("JWST_APP_MAST_URL", "https://mast.stsci.edu/api/v0.1/Download/file")
    dest = store.DATA / spec["folder"]
    dest.mkdir(parents=True, exist_ok=True)
    items = spec["items"]
    total = sum(i["size"] for i in items)
    if total > shutil.disk_usage(dest).free - 2e9:
        raise store.UserError(f"Not enough disk space: these files need {total / 1e9:.1f} GB "
                              "and 2 GB has to stay free.")
    done = 0
    last = 0.0
    for n, item in enumerate(items, 1):
        path = dest / item["filename"]
        if path.exists() and path.stat().st_size == item["size"]:
            done += item["size"]
            continue
        part = path.with_name(path.name + ".part")
        for attempt in range(3):
            have = part.stat().st_size if part.exists() else 0
            if have > item["size"]:
                part.unlink()
                have = 0
            if have == item["size"]:
                break
            try:
                headers = {"Range": f"bytes={have}-"} if have else {}
                with requests.get(base, params={"uri": item["uri"]}, headers=headers,
                                  stream=True, timeout=60) as r:
                    r.raise_for_status()
                    if have and r.status_code != 206:  # server ignored the range: start over
                        have = 0
                    with open(part, "ab" if have else "wb") as fh:
                        for chunk in r.iter_content(1 << 20):
                            fh.write(chunk)
                            have += len(chunk)
                            if time.time() - last > 0.4:
                                last = time.time()
                                report(min((done + have) / max(total, 1), 1),
                                       f"File {n} of {len(items)}, {(done + have) / 1e6:,.0f} of "
                                       f"{total / 1e6:,.0f} MB")
                if have == item["size"]:
                    break
            except requests.RequestException:
                if attempt == 2:
                    raise store.UserError(f"The connection to MAST dropped while getting {item['filename']}. "
                                          "Download it again to pick up where it stopped.")
                time.sleep(2)
        if part.stat().st_size != item["size"]:
            part.unlink(missing_ok=True)
            raise store.UserError(f"{item['filename']} arrived incomplete. Download it again.")
        os.replace(part, path)
        done += item["size"]
    return {"dataset": dest.relative_to(store.ROOT).as_posix()}


def main() -> None:
    # Keep stray prints and library chatter out of the progress stream
    sys.stdout = sys.stderr
    spec = json.loads(sys.stdin.read())
    from app import store
    try:
        result = {"build": build, "export": export, "download": download}[sys.argv[1]](spec)
        print(json.dumps({"result": result}), file=_out, flush=True)
    except store.UserError as e:
        print(json.dumps({"error": str(e)}), file=_out, flush=True)
    except MemoryError:
        print(json.dumps({"error": "Ran out of memory. Close other programs or choose a lower detail."}),
              file=_out, flush=True)


if __name__ == "__main__":
    main()
