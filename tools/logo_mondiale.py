"""Crea assets/logo-mondiale.jpg dal logo classico: colori del Mondiale (verde/giallo) e scritta DAZN180.

Uso: python tools/logo_mondiale.py   (rigenera il file; il bot lo usa con /tema mondiale)
"""
import colorsys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ASSETS = Path(__file__).resolve().parent.parent / "assets"
SRC, DST = ASSETS / "logo.jpg", ASSETS / "logo-mondiale.jpg"
TITLE_FONT = ASSETS / "fonts" / "LiberationSans-BoldItalic.ttf"
YELLOW, GREEN, WHITE = (255, 236, 0), (60, 170, 60), (240, 240, 240)
WORD, NUM = "DAZN", "180"

# colori: rosso -> giallo, blu -> verde (stesso tono di luce, così bagliore e sfumature restano)
im = Image.open(SRC).convert("RGB")
px = im.load()
W, H = im.size
for y in range(H):
    for x in range(W):
        r, g, b = px[x, y]
        h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        if s < 0.35 or v < 0.08:
            continue
        deg = h * 360
        if deg < 25 or deg > 335:          # rossi
            nh = 55 / 360
        elif 195 < deg <= 265:             # blu
            nh = 120 / 360
        elif 265 < deg <= 335:             # viola (dove i due bagliori si toccano): sfuma tra verde e giallo
            nh = (120 - (deg - 265) / 70 * 65) / 360
        else:
            continue
        nr, ng, nb = colorsys.hsv_to_rgb(nh, s, v)
        px[x, y] = (int(nr * 255), int(ng * 255), int(nb * 255))

# fascia centrale: copro "PDC180" e scrivo DAZN180 (DAZN bianco, 180 giallo, corsivo come l'originale)
d = ImageDraw.Draw(im)
top, bottom, left, right = 276, 389, 32, 606
d.rectangle((left, top, right, bottom), fill=(8, 8, 8))
size = 150
while True:
    f = ImageFont.truetype(str(TITLE_FONT), size)
    tw = d.textlength(WORD, font=f) + d.textlength(NUM, font=f)
    if tw <= right - left - 30 or size < 60:
        break
    size -= 2
asc, desc = f.getmetrics()
x0 = (left + right - tw) / 2
y0 = (top + bottom) / 2 - (asc + desc) / 2 + desc / 3
shadow = Image.new("L", im.size, 0)
sd = ImageDraw.Draw(shadow)
sd.text((x0 + 4, y0 + 4), WORD + NUM, font=f, fill=200)
shadow = shadow.filter(ImageFilter.GaussianBlur(4))
im.paste((0, 0, 0), (0, 0), shadow)
d = ImageDraw.Draw(im)
d.text((x0, y0), WORD, font=f, fill=WHITE)
d.text((x0 + d.textlength(WORD, font=f), y0), NUM, font=f, fill=YELLOW)
im.save(DST, quality=92)
print("scritto", DST)
