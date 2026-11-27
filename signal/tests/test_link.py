import io
import random

from PIL import Image

from link import render


def test_render_reads_back_every_module():
    n, m, border = 25, 6, 4
    rnd = random.Random(1)
    grid = [[rnd.random() < 0.5 for _ in range(n)] for _ in range(n)]
    for r in range(7):            # the top-left finder: a solid 7-module top row
        for c in range(7):
            grid[r][c] = r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4)
    size = (n + 2 * border) * m
    img = Image.new("L", (size, size), 255)
    for r in range(n):
        for c in range(n):
            if grid[r][c]:
                img.paste(0, ((c + border) * m, (r + border) * m, (c + border + 1) * m, (r + border + 1) * m))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    lines = render(buf.getvalue()).split("\n")
    padded = [[False] * (n + 4)] * 2 + [[False] * 2 + row + [False] * 2 for row in grid] + [[False] * (n + 4)] * 3
    for i, line in enumerate(lines):
        for j, ch in enumerate(line):
            top, bot = padded[2 * i][j], padded[2 * i + 1][j]
            assert ch == {(False, False): "█", (False, True): "▀", (True, False): "▄", (True, True): " "}[(top, bot)]
