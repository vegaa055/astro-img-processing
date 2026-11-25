"""Download JWST Level 3 (combined, gap-filled) NIRCam images from MAST.

Usage:
    python download_target.py --program 2733 --target NGC-3132 --list
    python download_target.py --program 2733 --target NGC-3132 --filters F090W F212N F356W

Files land in data/<target>/ as *_i2d.fits. Run with --list first to see what's
available and how big it is.
"""

import argparse
from pathlib import Path

from astroquery.mast import Observations


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--program", required=True, help="JWST proposal ID, e.g. 2733")
    ap.add_argument("--target", required=True, help="target name as MAST lists it, e.g. NGC-3132")
    ap.add_argument("--filters", nargs="*", help="only these filters (default: all)")
    ap.add_argument("--list", action="store_true", help="show files and sizes, download nothing")
    ap.add_argument("--out", default="data")
    args = ap.parse_args()

    obs = Observations.query_criteria(
        obs_collection="JWST", instrument_name="NIRCAM/IMAGE", calib_level=3,
        proposal_id=args.program, target_name=args.target, dataRights="PUBLIC",
    )
    if args.filters:
        wanted = {f.upper() for f in args.filters}
        obs = obs[[bool(wanted & set(str(f).upper().split(";"))) for f in obs["filters"]]]
    if len(obs) == 0:
        raise SystemExit("No matching observations.")

    prods = Observations.get_product_list(obs)
    prods = Observations.filter_products(prods, productSubGroupDescription="I2D", calib_level=[3])
    prods.sort("productFilename")

    total = sum(int(s) for s in prods["size"])
    for r in prods:
        print(f"  {r['productFilename']:60s} {int(r['size']) / 1e6:8.0f} MB")
    print(f"  {len(prods)} files, {total / 1e9:.2f} GB total")
    if args.list:
        return

    dest = Path(args.out) / args.target
    dest.mkdir(parents=True, exist_ok=True)
    Observations.download_products(prods, download_dir=str(dest), flat=True)
    print(f"Saved to {dest}")


if __name__ == "__main__":
    main()
