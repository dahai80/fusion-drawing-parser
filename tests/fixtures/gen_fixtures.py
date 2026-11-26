# Regenerate the sample-drawing fixtures (PRD NFR-8.5: standard frame + hand-drawn degraded).

# Run:  python tests/fixtures/gen_fixtures.py
# Outputs tests/fixtures/standard_frame.png and tests/fixtures/handdrawn_degraded.png.
# Committed on purpose — tests consume the binaries, this script documents their origin.
import random
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).parent
W, H = 1600, 1130  # ~A3 landscape at low dpi


def draw_standard() -> Image.Image:
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)
    # outer frame + inner margin (standard frame)
    d.rectangle([20, 20, W - 20, H - 20], outline=0, width=4)
    d.rectangle([60, 60, W - 60, H - 60], outline=0, width=2)
    # title bar bottom-right
    tb = [W - 560, H - 200, W - 60, H - 60]
    d.rectangle(tb, outline=0, width=2)
    for i in range(1, 4):
        d.line([tb[0], tb[1] + i * 35, tb[2], tb[1] + i * 35], fill=0, width=1)
    d.line([tb[0] + 250, tb[1], tb[0] + 250, tb[3]], fill=0, width=1)
    d.text((tb[0] + 10, tb[1] + 8), "PROJECT: DEMO BUILDING", fill=0)
    d.text((tb[0] + 10, tb[1] + 43), "DWG NO: S-102", fill=0)
    d.text((tb[0] + 10, tb[1] + 78), "VERSION: A", fill=0)
    # material table top-right
    tbl = [W - 560, 100, W - 60, 380]
    d.rectangle(tbl, outline=0, width=2)
    for i in range(1, 5):
        d.line([tbl[0], tbl[1] + i * 56, tbl[2], tbl[1] + i * 56], fill=0, width=1)
    d.line([tbl[0] + 120, tbl[1], tbl[0] + 120, tbl[3]], fill=0, width=1)
    d.text((tbl[0] + 10, tbl[1] + 10), "MARK", fill=0)
    d.text((tbl[0] + 200, tbl[1] + 10), "SECTION", fill=0)
    # drawing content: beam schematic + dimension text
    d.line([120, 500, 900, 500], fill=0, width=3)
    d.line([120, 470, 120, 530], fill=0, width=3)
    d.line([900, 470, 900, 530], fill=0, width=3)
    d.text((400, 450), "BEAM KL-5 300x600", fill=0)
    d.text((400, 550), "STIRRUP 8@100/200(2)", fill=0)
    return img


def draw_handdrawn() -> Image.Image:
    rng = random.Random(42)  # noqa: S311 - fixture image noise, not crypto
    img = Image.new("L", (W, H), 250)
    d = ImageDraw.Draw(img)
    # wobbly, non-standard strokes — no frame, no title bar, no table grid
    x = 100
    while x < W - 100:
        nx = min(x + rng.randint(40, 120), W - 100)
        d.line([x, 400 + rng.randint(-12, 12), nx, 400 + rng.randint(-12, 12)], fill=60, width=2)
        x = nx
    for _ in range(14):
        cx, cy = rng.randint(150, W - 150), rng.randint(150, H - 150)
        for _ in range(3):
            dx, dy = rng.randint(-80, 80), rng.randint(-60, 60)
            d.line([cx, cy, cx + dx, cy + dy], fill=rng.randint(30, 90), width=rng.randint(1, 3))
    d.text((300, 300), "hand note ?? x600", fill=40)
    d.text((600, 700), "KL-5 3OOxGOO", fill=50)  # degraded digits on purpose
    # speckle noise
    px = img.load()
    for _ in range(3000):
        px[rng.randint(0, W - 1), rng.randint(0, H - 1)] = rng.randint(0, 120)
    return img


if __name__ == "__main__":
    draw_standard().save(OUT / "standard_frame.png")
    draw_handdrawn().save(OUT / "handdrawn_degraded.png")
    print(f"wrote {OUT / 'standard_frame.png'} and {OUT / 'handdrawn_degraded.png'}")
