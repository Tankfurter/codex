"""Make the small icons in app/static/img from the originals in assets/. Run after changing the artwork.

Needs Pillow, numpy and scipy (system Python is fine; the app itself doesn't use them)."""
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "app" / "static" / "img"


def clean(path: Path) -> Image.Image:
    """Drop the specks that background removal left around the medallion, and crop to it."""
    im = Image.open(path).convert("RGBA")
    px = np.array(im)
    solid = ndimage.binary_opening(px[..., 3] > 128, iterations=4)  # cuts thin bridges to the debris
    labels, n = ndimage.label(solid)
    biggest = 1 + int(np.argmax(ndimage.sum(solid, labels, range(1, n + 1))))
    body = ndimage.binary_fill_holes(ndimage.binary_dilation(labels == biggest, iterations=6))
    px[..., 3] = np.where(body, px[..., 3], 0)
    im = Image.fromarray(px)
    im = im.crop(im.getchannel("A").point(lambda a: 255 * (a > 40)).getbbox())
    side = max(im.size)
    square = Image.new("RGBA", (side, side))
    square.paste(im, ((side - im.width) // 2, (side - im.height) // 2))
    return square


def save(im: Image.Image, size: int, name: str) -> None:
    im.resize((size, size), Image.LANCZOS).save(OUT / name, optimize=True)


if __name__ == "__main__":
    basic, detailed = clean(ROOT / "assets" / "codex-basic.png"), clean(ROOT / "assets" / "codex-detailed.png")
    for s in (32, 192):
        save(basic, s, f"icon-{s}.png")
    phone = Image.new("RGBA", basic.size, "#fcfcfb")  # iPhones paint transparent icons black
    phone.alpha_composite(basic)
    save(phone, 180, "apple-touch-icon.png")
    save(detailed, 160, "logo.png")
