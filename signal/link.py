"""Link this server to your Signal account, from the server's terminal.

    docker compose up -d signal-cli
    docker compose run --rm signal python link.py

Prints a QR code here; scan it in Signal on your phone (Settings > Linked
devices > Link new device). Your phone stays the main device. Run it on the
server only: whoever scans this code gets your account on this server.
"""

import io
import os
import sys

import requests
from PIL import Image

API = os.environ.get("SIGNAL_API", "http://127.0.0.1:8080")


def render(png: bytes) -> str:
    """The QR image as terminal text, two modules per character row."""
    img = Image.open(io.BytesIO(png)).convert("L")
    w, h = img.size
    px = img.load()
    dark = lambda x, y: px[x, y] < 128
    # Module size: the top-left finder pattern is 7 modules of dark in a row.
    y0 = next(y for y in range(h) if any(dark(x, y) for x in range(w)))
    x0 = next(x for x in range(w) if dark(x, y0))
    run = 0
    while x0 + run < w and dark(x0 + run, y0):
        run += 1
    m = run / 7
    n = round((w - 2 * x0) / m)
    grid = [[dark(int(x0 + (c + 0.5) * m), int(y0 + (r + 0.5) * m)) for c in range(n)] for r in range(n)]
    grid = [[False] * (n + 4)] * 2 + [[False] * 2 + row + [False] * 2 for row in grid] + [[False] * (n + 4)] * 3
    # Light modules print as blocks, so the code shows on a dark terminal.
    chars = {(False, False): "█", (False, True): "▀", (True, False): "▄", (True, True): " "}
    return "\n".join("".join(chars[(top[i], bot[i])] for i in range(n + 4))
                     for top, bot in zip(grid[0::2], grid[1::2]))


def main() -> None:
    resp = requests.get(f"{API}/v1/qrcodelink", params={"device_name": "messaging-console"}, timeout=30)
    if resp.headers.get("content-type", "").startswith("application/json"):
        sys.exit(f"signal-cli refused: {resp.json().get('error', resp.text)}")
    resp.raise_for_status()
    print(render(resp.content))
    print("\nScan this in Signal: Settings > Linked devices > Link new device.")
    print("The code changes each time; run this again if it expires.")


if __name__ == "__main__":
    main()
