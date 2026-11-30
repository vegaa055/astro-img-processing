"""Start the app:  python -m app  [--port 8765] [--no-browser]"""

import argparse
import asyncio
import os
import warnings
import webbrowser

warnings.filterwarnings("ignore", message="Proactor event loop")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8765))
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser window")
    args = ap.parse_args()

    from app.server import make_app
    url = f"http://127.0.0.1:{args.port}"
    try:
        make_app(args.port).listen(args.port, address="127.0.0.1", max_buffer_size=64 * 1024**2)
    except OSError:
        raise SystemExit(f"Port {args.port} is in use. The app may already be running at {url}, "
                         "or pick another port with --port.")
    print(f"JWST image desk is running at {url}\nPress Ctrl+C in this window to stop it.", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    await asyncio.Event().wait()


try:
    asyncio.run(main())
except KeyboardInterrupt:
    pass
