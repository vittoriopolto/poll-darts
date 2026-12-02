"""Crea il logo Mondiale dal logo classico: colori verde/giallo e scritta DAZN180.

Uso: python tools/logo_mondiale.py [font.ttf] [uscita.jpg] [skew]
Senza argomenti scrive assets/logo-mondiale.jpg (usato dal bot con /tema mondiale).
skew = inclinazione della scritta (0.2 = corsivo; 0 se il font è già corsivo).
"""
import colorsys
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ASSETS = Path(__file__).resolve().parent.parent / "assets"
SRC = ASSETS / "logo.jpg"
FONT = Path(sys.argv[1]) if len(sys.argv) > 1 else ASSETS / "fonts" / "Inter-BlackItalic.otf"  # scelto da Vittorio (proposta C)
DST = Path(sys.argv[2]) if len(sys.argv) > 2 else ASSETS / "logo-mondiale.jpg"
SKEW = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0  # Inter Black Italic è già corsivo
WORD, NUM = "DAZN", "180"
SS = 3  # disegno la scritta 3 volte più grande e poi riduco (bordi puliti)


def recolor(im: Image.Image) -> None:
    """Rosso -> giallo, blu -> verde, viola (dove i bagliori si toccano) -> sfumato."""
    px = im.load()
    W, H = im.size
    for y in range(H):
        for x in range(W):
            r, g, b = px[x, y]
            h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
            if s < 0.35 or v < 0.08:
                continue
            deg = h * 360
            if deg < 25 or deg > 335:
                nh = 55
            elif 195 < deg <= 265:
                nh = 120
            elif 265 < deg <= 335:
                nh = 120 - (deg - 265) / 70 * 65
            else:
                continue
            nr, ng, nb = colorsys.hsv_to_rgb(nh / 360, s, v)
            px[x, y] = (int(nr * 255), int(ng * 255), int(nb * 255))


def gradient(w: int, h: int, top: tuple, mid: tuple, bottom: tuple) -> Image.Image:
    g = Image.new("RGB", (1, h))
    for y in range(h):
        t = y / max(1, h - 1)
        a, b, k = (top, mid, t * 2) if t < 0.5 else (mid, bottom, (t - 0.5) * 2)
        g.putpixel((0, y), tuple(int(a[i] + (b[i] - a[i]) * k) for i in range(3)))
    return g.resize((w, h))


def text_layer(font_path: Path, box_w: int, box_h: int) -> Image.Image:
    """Scritta DAZN (argento) + 180 (giallo) con contorno scuro, inclinata, su sfondo trasparente."""
    size = box_h * SS
    while True:
        f = ImageFont.truetype(str(font_path), size)
        d = ImageDraw.Draw(Image.new("L", (1, 1)))
        bw = d.textbbox((0, 0), WORD, font=f)
        bn = d.textbbox((0, 0), NUM, font=f)
        gap = size * 0.02
        tw = (bw[2] - bw[0]) + gap + (bn[2] - bn[0]) + SKEW * size
        th = max(bw[3], bn[3]) - min(bw[1], bn[1])
        if (tw <= box_w * SS and th <= box_h * SS * 0.92) or size < 20:
            break
        size -= 3
    stroke = max(2, size // 28)
    W, H = int(tw + 4 * stroke + SKEW * th), int(th + 4 * stroke)
    top = min(bw[1], bn[1])
    xw, xn = 2 * stroke - bw[0], 2 * stroke + (bw[2] - bw[0]) + gap - bn[0]
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    for word, x, cols in ((WORD, xw, ((255, 255, 255), (215, 218, 222), (150, 155, 160))),
                          (NUM, xn, ((255, 245, 120), (255, 222, 0), (205, 150, 0)))):
        m = Image.new("L", (W, H), 0)
        ImageDraw.Draw(m).text((x, 2 * stroke - top), word, font=f, fill=255)
        o = Image.new("L", (W, H), 0)
        ImageDraw.Draw(o).text((x, 2 * stroke - top), word, font=f, fill=255, stroke_width=stroke)
        layer.paste((10, 10, 10, 255), (0, 0), o)
        layer.paste(gradient(W, H, *cols), (0, 0), m)
    if SKEW:  # corsivo: inclino verso destra
        layer = layer.transform((W, H), Image.AFFINE, (1, SKEW, -SKEW * H, 0, 1, 0), Image.BICUBIC)
    return layer.resize((W // SS, H // SS), Image.LANCZOS)


def make(font_path: Path, dst: Path) -> None:
    im = Image.open(SRC).convert("RGB")
    recolor(im)
    d = ImageDraw.Draw(im)
    top, bottom, left, right = 276, 389, 32, 606  # fascia nera tra le due righe
    d.rectangle((left, top, right, bottom), fill=(8, 8, 8))
    layer = text_layer(font_path, right - left - 30, bottom - top)
    x = (left + right - layer.width) // 2
    y = (top + bottom - layer.height) // 2
    shadow = Image.new("L", im.size, 0)
    shadow.paste(layer.split()[3], (x + 4, y + 4))
    im.paste((0, 0, 0), (0, 0), shadow.filter(ImageFilter.GaussianBlur(4)))
    im.paste(layer, (x, y), layer)
    im.save(dst, quality=93)
    print("scritto", dst)


if __name__ == "__main__":
    make(FONT, DST)
