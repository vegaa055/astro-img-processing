# astro-img-processing

Turn James Webb Space Telescope (JWST) FITS files into colour images, using a
local web app, the command line, or a notebook.

![The app showing the Southern Ring Nebula, with tone settings on the right and a strip of filters placed by wavelength below](docs/app.jpg)

## Set up

You need [Python](https://www.python.org/downloads/) 3.12 or newer and
[Git](https://git-scm.com/downloads). Allow several GB of free disk space: one
target is often 1–3 GB, and some are close to 20 GB.

**Windows (PowerShell)**

```powershell
git clone https://github.com/vegaa055/astro-img-processing.git
cd astro-img-processing
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

**macOS and Linux** (not tested yet)

```bash
git clone https://github.com/vegaa055/astro-img-processing.git
cd astro-img-processing
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## Start the app

On Windows, double-click `Start app.bat`. On any system, run this from the
project folder:

```powershell
.\.venv\Scripts\python.exe -m app
```

```bash
.venv/bin/python -m app
```

Your browser opens at <http://127.0.0.1:8765>. The app only accepts connections
from your own computer. To stop it, press Ctrl+C in its window. Add
`--port 9000` to use a different port.

## Make your first image

1. Choose **Add data** and search for `NGC 3132` (the Southern Ring Nebula).
   Searching usually takes about 30 seconds.
2. On the NIRCam result, choose **Check sizes**, then **Download**. All six
   filters come to 2.5 GB. For a smaller start, pick three filters.
3. When the download finishes, open the dataset, choose a detail level, and
   choose **Build image**.
4. Adjust the look. Drag a filter's bar to make it stronger or weaker, click its
   name to turn it off, or click its colour to change it. Scroll on the image to
   zoom in.
5. Choose **Export PNG**.

| Detail | NGC 3132 image size | Estimated memory |
|---|---|---|
| Quick look | 1599 × 1602 | 1.2 GB |
| Half resolution | 3198 × 3204 | 1.6 GB |
| Full resolution | 6396 × 6409 | 3.5 GB |

### Use files you already have

The app reads `*_i2d.fits` images, which are calibrated and aligned to the sky.
You can:

- drop files, a MAST folder, or a MAST zip into **Add data**, or
- put a folder of them in `data/`, or a folder whose name starts with `MAST_` in
  the project folder. The app finds them on its own.

For the best results use combined (Level 3) files, with names like
`jw02733-o001_t001_nircam_clear-f090w_i2d.fits`. They merge several exposures.
If an observation didn't shift the telescope enough between exposures, you will
still see black gaps between detectors.

## Where things are saved

| Folder | Contents |
|---|---|
| `data/` | Downloaded and added FITS files |
| `output/app/` | The app's mosaics, settings and exported PNGs, one folder per dataset, and `app.log` |
| `output/` | Results from the command line |

Git ignores these folders, so images don't end up in the repository.

## Command line

Run these with the environment's Python, as above.

```
python download_target.py --program 2733 --target NGC-3132 --list
python download_target.py --program 2733 --target NGC-3132 --filters F090W F212N F356W
python make_color.py data/NGC-3132 --scale 0.063 --out output/ngc3132/color.png
```

`--list` shows files and sizes without downloading. `--scale` is the output pixel
size in arcseconds; leave it out for full resolution. Set `--out` for each
target, because the default `output/color.png` is overwritten every time. Add
`--help` to either script for all options.

## Notebook

[01_getting_started.ipynb](01_getting_started.ipynb) explains FITS files,
stretching, mosaics and colour step by step. You can read it on GitHub with its
plots. To run it, start JupyterLab and point `DATA` at your own folder; a few
cells also name specific files to change:

```
python -m jupyter lab 01_getting_started.ipynb
```

## Good to know

- **Colours represent wavelength.** JWST sees infrared light, so the shortest
  wavelength is shown as blue and the longest as red.
- **Pictures are for looking at.** Saturated star centres are filled in and
  brightness is stretched. Measure from the original FITS files instead.
- **Moving targets leave trails.** When JWST tracks an asteroid or planet, the
  background stars streak.

## Troubleshooting

| Problem | Try |
|---|---|
| "Port 8765 is in use" | The app may already be open at <http://127.0.0.1:8765>. Otherwise add `--port 9000`. |
| "Ran out of memory" | Close other programs or choose a lower detail level. |
| A download stops partway | Download it again. It picks up where it stopped. |
| A package won't install | Use a slightly older Python, such as 3.13. New Python releases can be ahead of some packages. |
| A job stops unexpectedly | Look at the end of `output/app/app.log`. |

## Credits

JWST data come from the [MAST archive](https://mast.stsci.edu/) at the Space
Telescope Science Institute. Image in the screenshot: NASA, ESA, CSA, STScI
(program 2733), processed with this project. Built with
[Astropy](https://www.astropy.org/),
[astroquery](https://astroquery.readthedocs.io/) and
[reproject](https://reproject.readthedocs.io/).
