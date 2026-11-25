"""Small helpers for working with JWST imaging FITS files.

Typical flow:
    files = catalog("MAST_.../JWST")         # what do I have?
    mosaics = build_mosaics(files)            # one sky-aligned image per filter
    rgb = make_rgb(mosaics)                   # stretch + stack into colour
    save_png(rgb, "output/color.png")
"""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass
from pathlib import Path

import astropy.units as u
import numpy as np
from astropy.io import fits
from astropy.stats import sigma_clipped_stats
from astropy.visualization import AsinhStretch, ManualInterval
from astropy.wcs import WCS
from reproject import reproject_interp
from reproject.mosaicking import find_optimal_celestial_wcs, reproject_and_coadd

# JWST headers trigger harmless "I fixed a date/observatory keyword" notices,
# and NaN border pixels trigger sigma-clipping notices. Hide both.
warnings.filterwarnings("ignore", category=fits.verify.VerifyWarning)
warnings.filterwarnings("ignore", message=".*'(datfix|obsfix)' made the change.*")
warnings.filterwarnings("ignore", message="Input data contains invalid values")

# Approximate pivot wavelengths (microns) for common JWST filters, used to
# order filters blue -> red. Unknown filters fall back to the number in the
# filter name (e.g. F444W -> 4.44).
PIVOT_UM = {
    "F070W": 0.70, "F090W": 0.90, "F115W": 1.15, "F150W": 1.50, "F200W": 1.99,
    "F140M": 1.40, "F162M": 1.63, "F182M": 1.85, "F210M": 2.09,
    "F277W": 2.76, "F356W": 3.57, "F444W": 4.40, "F335M": 3.36, "F360M": 3.62,
    "F410M": 4.08, "F430M": 4.28, "F460M": 4.63, "F480M": 4.82,
    "F560W": 5.6, "F770W": 7.7, "F1000W": 10.0, "F1130W": 11.3, "F1280W": 12.8,
    "F1500W": 15.0, "F1800W": 18.0, "F2100W": 21.0, "F2550W": 25.5,
}


def filter_wavelength(name: str) -> float:
    if name in PIVOT_UM:
        return PIVOT_UM[name]
    m = re.match(r"F(\d+)", name)
    if not m:
        return float("inf")
    return int(m.group(1)) / 100


@dataclass
class JwstFile:
    path: Path
    product: str      # i2d, cal, crf, ...
    instrument: str
    detector: str
    filter: str
    pupil: str
    target: str
    exptime: float

    @property
    def wavelength(self) -> float:
        return filter_wavelength(self.filter)


def effective_filter(header) -> str:
    """The filter that actually sets the bandpass.

    NIRCam long-wave narrow-band filters (F405N, F466N, F470N) sit in the
    PUPIL wheel, behind a wide filter (F444W) in the FILTER wheel. Their
    headers say FILTER=F444W, so use the narrow PUPIL filter when present.
    """
    filt = str(header.get("FILTER", ""))
    pupil = str(header.get("PUPIL", ""))
    return pupil if re.fullmatch(r"F\d+N", pupil) else filt


def catalog(folder: str | Path, product: str | None = None) -> list[JwstFile]:
    """Read the primary header of every FITS file in ``folder``.

    ``product`` filters by file suffix, e.g. "i2d", "cal" or "crf".
    """
    out = []
    for path in sorted(Path(folder).glob("*.fits")):
        kind = path.stem.rsplit("_", 1)[-1]
        if product and kind != product:
            continue
        h = fits.getheader(path, 0)
        out.append(JwstFile(
            path=path, product=kind,
            instrument=h.get("INSTRUME", ""), detector=h.get("DETECTOR", ""),
            filter=effective_filter(h), pupil=h.get("PUPIL", ""),
            target=h.get("TARGPROP", ""), exptime=h.get("EFFEXPTM", np.nan),
        ))
    return out


def print_catalog(files: list[JwstFile]) -> None:
    print(f"{'file':<52} {'type':<5} {'detector':<9} {'filter':<7} {'exp (s)':>8}")
    for f in files:
        print(f"{f.path.name:<52} {f.product:<5} {f.detector:<9} {f.filter:<7} {f.exptime:>8.1f}")


def load_sci(path: str | Path) -> tuple[np.ndarray, WCS, fits.Header]:
    """Return (image, wcs, header) from the SCI extension."""
    with fits.open(path) as hdul:
        hdr = hdul["SCI"].header
        data = hdul["SCI"].data.astype(np.float32)
    return data, WCS(hdr), hdr


def subtract_background(data: np.ndarray) -> np.ndarray:
    """Remove a flat sky level (sigma-clipped median) so detectors line up."""
    _, median, _ = sigma_clipped_stats(data, sigma=3.0, maxiters=5)
    return data - median


def build_mosaics(files: list[JwstFile], pixel_scale_arcsec: float | None = None,
                  subtract_sky: bool = True, block_size: tuple[int, int] = (2048, 2048),
                  ) -> dict[str, tuple[np.ndarray, WCS]]:
    """Combine every file of each filter onto ONE shared sky grid.

    All filters end up with the same shape and WCS, so they can be stacked
    straight into an RGB image. ``pixel_scale_arcsec`` sets the output
    resolution (NIRCam short-wave native is ~0.031", long-wave ~0.063");
    by default the finest input resolution is used.

    Memory-friendly: the output grid is planned from the headers alone, each
    filter's images are loaded only while that filter is processed, and the
    reprojection runs in ``block_size`` tiles instead of all at once.
    """
    # 1. Plan the shared grid from header info only (shape + WCS)
    footprints = []
    for f in files:
        hdr = fits.getheader(f.path, "SCI")
        footprints.append(((hdr["NAXIS2"], hdr["NAXIS1"]), WCS(hdr)))
    resolution = pixel_scale_arcsec * u.arcsec if pixel_scale_arcsec else None
    out_wcs, shape = find_optimal_celestial_wcs(footprints, resolution=resolution)

    # Reproject in tiles; skip the round-trip coordinate check (halves the work)
    # (a named function, not functools.partial: reproject logs the function's __name__)
    def tiled_interp(*args, **kwargs):
        kwargs.update(block_size=block_size, roundtrip_coords=False)
        return reproject_interp(*args, **kwargs)

    # 2. One filter at a time: load, reproject, let the inputs go
    mosaics = {}
    for filt in sorted({f.filter for f in files}, key=filter_wavelength):
        group = []
        for f in files:
            if f.filter != filt:
                continue
            data, wcs, _ = load_sci(f.path)
            if subtract_sky:
                data = subtract_background(data)
            group.append((data, wcs))
        if len(group) == 1:
            img, footprint = tiled_interp(group[0], out_wcs, shape_out=shape)
        else:
            img, footprint = reproject_and_coadd(group, out_wcs, shape_out=shape,
                                                 reproject_function=tiled_interp)
        del group
        img = img.astype(np.float32)
        img[footprint == 0] = np.nan  # areas no detector covered
        del footprint
        mosaics[filt] = (img, out_wcs)
    return mosaics


def save_fits(image: np.ndarray, wcs: WCS, path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    fits.PrimaryHDU(image, header=wcs.to_header()).writeto(path, overwrite=True)


def stretch(image: np.ndarray, low_pct: float = 1.0, high_pct: float = 99.8,
            a: float = 0.05) -> np.ndarray:
    """Scale an image to 0..1 for display.

    low_pct / high_pct: percentiles mapped to black / white.
    a: asinh softening. Smaller = more aggressive brightening of faint stuff.
    """
    vmin, vmax = np.nanpercentile(image, [low_pct, high_pct])
    scaled = ManualInterval(vmin, vmax)(image, clip=True)
    out = AsinhStretch(a=a)(scaled, clip=True)  # NaN (no data) stays NaN
    return out.astype(np.float32, copy=False)


def fill_small_holes(image: np.ndarray, max_area: int = 2500) -> np.ndarray:
    """Fill small NaN islands, e.g. saturated star cores, for nicer pictures.

    The pipeline marks saturated pixels as NaN, so bright stars get black
    centres. Each NaN island smaller than ``max_area`` pixels is filled with the
    brightest value on its rim. Big NaN areas (detector gaps, image edges) are
    left alone. Cosmetic only: don't measure fluxes on the filled image.
    """
    from scipy import ndimage

    out = image.copy()
    labels, n = ndimage.label(np.isnan(image))
    if n == 0:
        return out
    areas = ndimage.sum_labels(np.ones_like(labels), labels, index=np.arange(1, n + 1))
    rim_source = np.nan_to_num(image, nan=-np.inf)
    neighbour_max = ndimage.maximum_filter(rim_source, size=3)
    for lab, slc in enumerate(ndimage.find_objects(labels), start=1):
        if areas[lab - 1] > max_area:
            continue
        # grow the slice by 2 px so the rim is included
        sl = tuple(slice(max(s.start - 2, 0), s.stop + 2) for s in slc)
        hole = labels[sl] == lab
        rim = ndimage.binary_dilation(hole) & ~hole & ~np.isnan(image[sl])
        if rim.any():
            out[sl][hole] = image[sl][rim].max()
        else:
            out[sl][hole] = neighbour_max[sl][hole]
    return out


def neutralize_background(chan: np.ndarray, level: float = 0.04) -> np.ndarray:
    """Shift a stretched channel so its empty sky sits at ``level``.

    Each filter has a different noise level, so after stretching their skies
    land at different brightnesses and the background gets a colour cast.
    Pinning every channel's sky to the same value makes it neutral.
    """
    _, sky, _ = sigma_clipped_stats(chan, sigma=3.0, maxiters=5)
    return np.clip((chan - sky) / (1 - sky) * (1 - level) + level, 0, 1)


def make_rgb(mosaics: dict[str, tuple[np.ndarray, WCS]], neutral_sky: bool = True,
             require_all: bool = True, fill_cores: bool = True, palette: str = "hue",
             **stretch_kwargs) -> np.ndarray:
    """Map filters to colours by wavelength (shortest = blue, longest = red).

    With 3+ filters, ``palette="hue"`` gives each filter its own colour from
    blue to red (how JWST press images are usually made); ``palette="groups"``
    averages them into three blue/green/red groups. With only two filters,
    green is the average of blue and red (a common trick for 2-filter data).
    ``require_all`` blacks out areas that not every filter covers (e.g. the
    gaps between NIRCam's short-wave detectors), instead of showing them in
    one false colour.
    """
    filters = sorted(mosaics, key=filter_wavelength)
    images = [mosaics[f][0] for f in filters]
    if fill_cores:
        images = [fill_small_holes(im) for im in images]
    chans = [stretch(im, **stretch_kwargs) for im in images]
    if neutral_sky:
        chans = [neutralize_background(c) for c in chans]
    missing = np.any([np.isnan(c) for c in chans], axis=0)
    chans = [np.nan_to_num(c, nan=0.0) for c in chans]

    n = len(chans)
    if n == 1:
        rgb = np.dstack([chans[0]] * 3)
    elif n == 2:
        b, r = chans
        rgb = np.dstack([r, (r + b) / 2, b])
    elif palette == "groups":
        # split the filters into three wavelength groups and average each
        groups = np.array_split(np.arange(n), 3)
        b, g, r = (np.mean([chans[i] for i in idx], axis=0) for idx in groups)
        rgb = np.dstack([r, g, b])
    else:
        # "hue": give each filter its own colour, spaced evenly from blue
        # (240 deg) to red (0 deg), then add them up. A pixel that's equally
        # bright in every filter comes out white.
        import colorsys
        hues = np.linspace(240, 0, n) / 360
        colours = np.array([colorsys.hsv_to_rgb(h, 1, 1) for h in hues])  # (n, 3)
        rgb = np.zeros(chans[0].shape + (3,), dtype=np.float32)
        for chan, colour in zip(chans, colours):
            rgb += chan[..., None] * colour
        rgb /= colours.sum(axis=0)  # keep white white
        rgb = np.clip(rgb, 0, 1)
    if require_all:
        rgb[missing] = 0
    return rgb


def save_png(image: np.ndarray, path: str | Path) -> None:
    """Save a 0..1 grayscale or RGB array. NaN (no data) is written as black."""
    import matplotlib.pyplot as plt
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    image = np.nan_to_num(image, nan=0.0)
    # FITS rows run bottom-up; flip so north is up like in ds9/MAST previews
    plt.imsave(path, np.flipud(image), cmap="gray" if image.ndim == 2 else None)
