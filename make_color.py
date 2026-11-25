"""Turn a folder of JWST i2d FITS files into a colour PNG.

Usage:
    python make_color.py MAST_2026-11-25T1029/JWST
    python make_color.py MAST_2026-11-25T1029/JWST --scale 0.063 --out output/preview.png
"""

import argparse
import time
from pathlib import Path

import jwst_tools as jt


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", help="folder containing *_i2d.fits files")
    ap.add_argument("--product", default="i2d", help="file type to use (default: i2d)")
    ap.add_argument("--scale", type=float, default=None,
                    help="output pixel scale in arcsec (bigger = smaller, faster image)")
    ap.add_argument("--out", default="output/color.png")
    ap.add_argument("--low", type=float, default=1.0, help="black-point percentile")
    ap.add_argument("--high", type=float, default=99.8, help="white-point percentile")
    ap.add_argument("--asinh", type=float, default=0.05, help="asinh softening (smaller = brighter faint detail)")
    ap.add_argument("--palette", choices=["hue", "groups"], default="hue",
                    help="3+ filters: one hue per filter, or average into 3 groups")
    args = ap.parse_args()

    files = jt.catalog(args.folder, product=args.product)
    if not files:
        raise SystemExit(f"No *_{args.product}.fits files in {args.folder}")
    jt.print_catalog(files)

    t = time.time()
    print("\nBuilding mosaics...")
    mosaics = jt.build_mosaics(files, pixel_scale_arcsec=args.scale)
    out = Path(args.out)
    for filt, (img, wcs) in mosaics.items():
        jt.save_fits(img, wcs, out.parent / f"mosaic_{filt}.fits")
        jt.save_png(jt.stretch(jt.fill_small_holes(img), args.low, args.high, args.asinh), out.parent / f"mosaic_{filt}.png")
        print(f"  {filt}: {img.shape[1]} x {img.shape[0]} px")

    rgb = jt.make_rgb(mosaics, low_pct=args.low, high_pct=args.high, a=args.asinh,
                      palette=args.palette)
    jt.save_png(rgb, out)
    print(f"Wrote {out} and per-filter mosaics in {out.parent}/ ({time.time() - t:.0f}s)")


if __name__ == "__main__":
    main()
