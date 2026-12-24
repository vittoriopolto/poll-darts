"""Generazione immagini (copertina sondaggi e classifica) con Pillow, nello stile del logo PDC180."""
from __future__ import annotations

import io
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from .scoring import NINE_DART_POINTS, SENSITIVO_POINTS

ASSETS = Path(__file__).resolve().parent.parent / "assets"
FONT_REG = ASSETS / "fonts" / "DejaVuSans.ttf"
FONT_BOLD = ASSETS / "fonts" / "DejaVuSans-Bold.ttf"
FONT_TITLE = ASSETS / "fonts" / "LiberationSans-BoldItalic.ttf"  # corsivo grassetto come la scritta del logo
LOGO = ASSETS / "logo.jpg"
# logo per tema (se manca si usa quello classico). logo-mondiale.jpg si rigenera con tools/logo_mondiale.py
LOGOS = {"classico": LOGO, "mondiale": ASSETS / "logo-mondiale.jpg"}
# Se esiste assets/cover.png (o .jpg) viene usata quella al posto della copertina generata.
CUSTOM_COVERS = [ASSETS / "cover.png", ASSETS / "cover.jpg"]

# Temi. "classico" = palette del logo: nero, rosso "180", blu del bagliore, beige del bersaglio.
# "mondiale" = verde/giallo come il tabellone del Mondiale. I nomi restano quelli del classico:
# RED = accento principale (barre, titolo, tasti, 1° posto), BLUE = secondo accento (2° posto).
THEMES: dict[str, dict[str, tuple[int, int, int]]] = {
    "classico": {
        "BG": (8, 8, 10), "PANEL": (20, 20, 24), "PANEL_ALT": (28, 28, 33),
        "RED": (235, 22, 15), "BLUE": (30, 75, 235), "CREAM": (230, 215, 180), "MUTED": (150, 150, 160),
        "LIGHT2": (120, 150, 255),  # secondo accento leggibile su fondo scuro
        "GLOW1": (120, 10, 6), "GLOW2": (10, 30, 120),
    },
    "mondiale": {
        "BG": (6, 14, 8), "PANEL": (18, 28, 20), "PANEL_ALT": (25, 37, 27),
        "RED": (255, 236, 0), "BLUE": (60, 170, 60), "CREAM": (235, 240, 200), "MUTED": (150, 165, 150),
        "LIGHT2": (110, 205, 110),
        "GLOW1": (20, 90, 25), "GLOW2": (95, 85, 0),
    },
}
THEME = "classico"
BG = PANEL = PANEL_ALT = RED = BLUE = CREAM = MUTED = LIGHT2 = GLOW1 = GLOW2 = (0, 0, 0)
WHITE = (245, 245, 245)
GREEN = (30, 150, 60)


def set_theme(name: str) -> str:
    """Cambia i colori di tutte le immagini. Ritorna il tema attivo (sconosciuto = classico)."""
    global THEME
    THEME = name if name in THEMES else "classico"
    globals().update(THEMES[THEME])
    return THEME


set_theme("classico")


def _brand(title: str) -> str:
    """Nel tema Mondiale la scritta del logo è DAZN180: "PDC180 POLL" -> "DAZN180 POLL"."""
    return title.replace("PDC180", "DAZN180") if THEME == "mondiale" else title


def _on(col: tuple[int, int, int]) -> tuple[int, int, int]:
    """Colore del testo sopra un colore pieno: scuro sui colori chiari (giallo, beige), bianco sugli altri."""
    r, g, b = col
    return BG if 0.299 * r + 0.587 * g + 0.114 * b > 150 else WHITE

MEDAL_COLORS = ((240, 195, 40), (195, 200, 210), (200, 125, 60))  # oro, argento, bronzo


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_BOLD if bold else FONT_REG), size)


def _title_font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_TITLE), size)


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _fit(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int) -> str:
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


def _shrink(draw: ImageDraw.ImageDraw, text: str, size: int, max_w: int, maker=None,
            min_size: int = 28) -> ImageFont.FreeTypeFont:
    """Riduce il font finché il testo entra in max_w."""
    maker = maker or (lambda s: _font(s, True))
    while size > min_size and draw.textlength(text, font=maker(size)) > max_w:
        size -= 2
    return maker(size)


def _background(w: int, h: int) -> Image.Image:
    """Nero con bagliore rosso a sinistra e blu a destra, come il logo."""
    img = Image.new("RGB", (w, h), BG)
    glow = Image.new("RGB", (w, h), BG)
    g = ImageDraw.Draw(glow)
    r = int(max(w, h) * 0.45)
    g.ellipse((-r, h // 2 - r, r, h // 2 + r), fill=GLOW1)
    g.ellipse((w - r, h // 2 - r, w + r, h // 2 + r), fill=GLOW2)
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(w, h) // 6))
    return Image.blend(img, glow, 0.85)


def _logo(size: int) -> Image.Image | None:
    """Logo del tema attivo, ritagliato a cerchio con bordo sfumato."""
    path = LOGOS.get(THEME, LOGO)
    return _logo_file(path if path.exists() else LOGO, size)


@lru_cache(maxsize=16)
def _logo_file(path: Path, size: int) -> Image.Image | None:
    if not path.exists():
        return None
    logo = Image.open(path).convert("RGB").resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    m = int(size * 0.02)
    ImageDraw.Draw(mask).ellipse((m, m, size - m, size - m), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(radius=max(1, size // 120)))
    out = logo.convert("RGBA")
    out.putalpha(mask)
    return out


def _paste_logo(img: Image.Image, cx: int, cy: int, size: int) -> None:
    logo = _logo(size)
    if logo is not None:
        img.paste(logo, (cx - size // 2, cy - size // 2), logo)


def cover_image(title: str, session_name: str, lines: list[str]) -> bytes:
    """Copertina dei sondaggi. lines: righe di testo sotto il nome giornata."""
    for p in CUSTOM_COVERS:
        if p.exists():
            return p.read_bytes()
    title = _brand(title)
    W, H = 1280, 720
    img = _background(W, H)
    _paste_logo(img, 1040, 360, 440)
    d = ImageDraw.Draw(img)

    x, tx, max_w = 70, 112, 700
    d.rectangle((x, 110, x + 10, 610), fill=RED)
    # titolo: prima parola bianca, il resto rosso (come "PDC" bianco + "180" rosso)
    big = _shrink(d, title, 104, max_w, _title_font)
    first, _, rest = title.partition(" ")
    d.text((tx, 120), first, font=big, fill=WHITE)
    if rest:
        d.text((tx + d.textlength(first + " ", font=big), 120), rest, font=big, fill=RED)
    med = _shrink(d, session_name, 54, max_w)
    d.text((tx, 262), _fit(d, session_name, med, max_w), font=med, fill=WHITE)
    small = _font(32)
    y = 340
    for i, line in enumerate(lines[:4]):
        d.text((tx, y), _fit(d, line, small, max_w), font=small, fill=CREAM if i == 0 else MUTED)
        y += 46
    tag = _font(28, bold=True)
    label = "VOTA QUI SOTTO ↓"
    tw = d.textlength(label, font=tag)
    d.rounded_rectangle((tx, 540, tx + tw + 50, 600), radius=12, fill=RED)
    d.text((tx + 25, 553), label, font=tag, fill=_on(RED))
    return _png(img)


SENSITIVO_COLOR = (165, 105, 235)


def _icon_sensitivo(d: ImageDraw.ImageDraw, cx: float, cy: float, r: float) -> None:
    """Sfera di cristallo viola con riflesso e base (bonus Sensitivo)."""
    d.rounded_rectangle((cx - r * 0.8, cy + r * 0.55, cx + r * 0.8, cy + r * 1.0), radius=3, fill=(150, 110, 60))
    d.ellipse((cx - r, cy - r * 1.05, cx + r, cy + r * 0.85), fill=SENSITIVO_COLOR)
    d.ellipse((cx - r * 0.55, cy - r * 0.75, cx - r * 0.1, cy - r * 0.3), fill=(230, 210, 255))


def _icon_nine_dart(d: ImageDraw.ImageDraw, cx: float, cy: float, r: float) -> None:
    """Bersaglio con anelli verde/crema/rosso (bonus 9 Darter)."""
    for k, col in ((1.0, (20, 20, 20)), (0.85, (0, 140, 70)), (0.65, (235, 225, 190)), (0.45, (210, 30, 30)),
                   (0.22, (0, 140, 70)), (0.1, (210, 30, 30))):
        d.ellipse((cx - r * k, cy - r * k, cx + r * k, cy + r * k), fill=col)


def ranking_image(title: str, subtitle: str, rows: list[tuple[int, str, int, int]], footer: str = "",
                  bonus: bool = False) -> bytes:
    """rows: (posizione, nome, punti, partite con risultato votate[, risposte giuste[, medaglie[, sensitivi,
    nine_dart]]]).

    La % è risposte giuste / votate (senza il 5° valore si usano i punti, come una volta).
    medaglie = [ori, argenti, bronzi] dei podi di giornata: dischetti col numero accanto al nome.
    bonus=True: due colonne in più (sfera = Sensitivo, bersaglio = 9 Darter) e la legenda in fondo."""
    W = 1060 if bonus else 960
    head_h, row_h = 225, 64
    foot_h = 110 if bonus else 70
    n = max(len(rows), 1)
    H = head_h + n * row_h + foot_h
    img = _background(W, H)
    _paste_logo(img, W - 108, 100, 170)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, 8), fill=RED)
    tf = _shrink(d, title, 58, W - 300, _title_font)
    d.text((50, 40), title, font=tf, fill=WHITE)
    d.text((50, 118), _fit(d, subtitle, _font(26), W - 300), font=_font(26), fill=CREAM)
    hf = _font(20, True)
    for label, cx in (("PUNTI", W - 190), ("%", W - 82)):
        d.text((cx - d.textlength(label, font=hf) / 2, head_h - 30), label, font=hf, fill=MUTED)
    sens_x, nine_x = W - 345, W - 275  # colonne bonus
    if bonus:
        _icon_sensitivo(d, sens_x, head_h - 19, 12)
        _icon_nine_dart(d, nine_x, head_h - 19, 12)

    # podio con i colori del logo: rosso, blu, beige
    podium = {1: RED, 2: BLUE, 3: CREAM}
    name_f, pos_f, pts_f, sm_f = _font(32, True), _font(28, True), _font(36, True), _font(26)
    bonus_f = _font(28, True)
    if not rows:
        d.text((50, head_h + 14), "Nessun voto ancora.", font=_font(30), fill=MUTED)
    for i, (pos, name, pts, answered, *rest) in enumerate(rows):
        right = rest[0] if rest else pts
        medals = rest[1] if len(rest) > 1 and rest[1] else [0, 0, 0]
        sens = rest[2] if len(rest) > 2 else 0
        nine = rest[3] if len(rest) > 3 else 0
        y = head_h + i * row_h
        d.rectangle((30, y + 4, W - 30, y + row_h - 4), fill=PANEL if i % 2 == 0 else PANEL_ALT)
        col = podium.get(pos)
        if col:
            d.rectangle((30, y + 4, 36, y + row_h - 4), fill=col)
            d.ellipse((48, y + 12, 88, y + 52), fill=col)
            ptxt = str(pos)
            pw = d.textlength(ptxt, font=pos_f)
            d.text((68 - pw / 2, y + 16), ptxt, font=pos_f, fill=_on(col))
        else:
            d.text((52, y + 16), f"{pos}.", font=pos_f, fill=MUTED)
        # medaglie a destra del nome, allineate prima delle colonne bonus (o di PUNTI)
        mx = sens_x - 40 if bonus else W - 250
        md_f = _font(20, True)
        for n, mcol in reversed(list(zip(medals, MEDAL_COLORS))):
            if not n:
                continue
            label = str(n)
            lw = d.textlength(label, font=md_f)
            mx -= 34
            d.ellipse((mx, y + 16, mx + 32, y + 48), fill=mcol)
            d.ellipse((mx + 3, y + 19, mx + 29, y + 45), outline=tuple(max(0, c - 60) for c in mcol), width=2)
            d.text((mx + 16 - lw / 2, y + 20), label, font=md_f, fill=(25, 20, 10))
            mx -= 4
        if bonus:
            for cx, v in ((sens_x, sens), (nine_x, nine)):
                s = str(v) if v else "·"
                d.text((cx - d.textlength(s, font=bonus_f) / 2, y + 15), s, font=bonus_f,
                       fill=WHITE if v else MUTED)
        d.text((115, y + 13), _fit(d, name, name_f, mx - 125), font=name_f, fill=WHITE)
        ps = str(pts)
        pw = d.textlength(ps, font=pts_f)
        d.text((W - 190 - pw / 2, y + 10), ps, font=pts_f, fill=col or WHITE)
        pc = f"{(right * 200 + answered) // (2 * answered)}%" if answered else "–"
        cw = d.textlength(pc, font=sm_f)
        d.text((W - 82 - cw / 2, y + 17), pc, font=sm_f, fill=CREAM)
    fy = H - foot_h + 22
    if bonus:  # legenda: sfera = Sensitivo, bersaglio = 9 Darter, dischetto = podi di giornata
        ly, lf, x = H - foot_h + 18, _font(22), 50
        legend = [(_icon_sensitivo, f"Sensitivo (+{SENSITIVO_POINTS})"),
                  (_icon_nine_dart, f"9 Darter (+{NINE_DART_POINTS})")]
        if any(len(r) > 5 and r[5] and any(r[5]) for r in rows):
            legend.append((None, "podi di giornata"))
        for icon, text in legend:
            if icon:
                icon(d, x + 12, ly + 13, 11)
            else:
                d.ellipse((x + 1, ly + 2, x + 23, ly + 24), fill=MEDAL_COLORS[0])
            x += 32
            d.text((x, ly), text, font=lf, fill=CREAM)
            x += d.textlength(text, font=lf) + 30
        fy = ly + 42
    if footer:
        d.text((50, fy), _fit(d, footer, _font(22), W - 100), font=_font(22), fill=MUTED)
    return _png(img)


def feedback_image(title: str) -> bytes:
    """Immagine piccola per /consigli: invito a dare feedback con freccia verso il bottone."""
    title = _brand(title)
    W, H = 900, 420
    img = _background(W, H)
    _paste_logo(img, 755, 200, 250)
    d = ImageDraw.Draw(img)
    x, tx, max_w = 50, 84, 520
    d.rectangle((x, 60, x + 8, 300), fill=RED)
    # titolo come la copertina: prima parola bianca, il resto rosso
    big = _shrink(d, title, 64, max_w, _title_font)
    first, _, rest = title.partition(" ")
    d.text((tx, 58), first, font=big, fill=WHITE)
    if rest:
        d.text((tx + d.textlength(first + " ", font=big), 58), rest, font=big, fill=RED)
    head = "DAMMI QUALCHE FEEDBACK"
    d.text((tx, 152), head, font=_shrink(d, head, 36, max_w), fill=WHITE)
    d.text((tx, 196), "sul poll game: bastano pochi click", font=_font(24), fill=CREAM)
    d.text((tx, 234), "i tuoi consigli ci aiutano a migliorarlo", font=_font(21), fill=MUTED)
    # etichetta "RISPONDI QUI SOTTO" con freccia verso il basso
    tag = _font(30, bold=True)
    label = "RISPONDI QUI SOTTO"
    tw = d.textlength(label, font=tag)
    y0, y1 = 300, 364
    d.rounded_rectangle((tx, y0, tx + tw + 130, y1), radius=14, fill=RED)
    d.text((tx + 28, y0 + 14), label, font=tag, fill=_on(RED))
    ax = tx + tw + 78
    d.rectangle((ax - 7, y0 + 12, ax + 7, y0 + 34), fill=_on(RED))
    d.polygon([(ax - 20, y0 + 32), (ax + 20, y0 + 32), (ax, y0 + 54)], fill=_on(RED))
    return _png(img)


# ---------------------------------------------------------------- tabellone

_FR, _FW, _FB = (200, 16, 46), (250, 250, 250), (0, 56, 168)
_FG, _FY, _FK, _FO = (0, 135, 70), (255, 205, 0), (20, 20, 20), (255, 136, 62)
# bandiere a strisce: (orientamento, colori, pesi)
_STRIPES = {
    "NED": ("h", [(174, 28, 40), _FW, (33, 70, 139)]), "GER": ("h", [_FK, (221, 0, 0), _FY]),
    "AUT": ("h", [_FR, _FW, _FR]), "POL": ("h", [_FW, (220, 20, 60)]),
    "LTU": ("h", [(253, 185, 19), (0, 106, 68), (193, 39, 45)]),
    "ESP": ("h", [(170, 21, 27), (241, 191, 0), (241, 191, 0), (170, 21, 27)]),
    "HUN": ("h", [(206, 41, 57), _FW, (71, 112, 80)]), "LAT": ("h", [(158, 48, 57), _FW, (158, 48, 57)]),
    "IRL": ("v", [(22, 155, 98), _FW, _FO]), "BEL": ("v", [_FK, (253, 218, 36), (239, 51, 64)]),
    "ITA": ("v", [(0, 146, 70), _FW, (206, 43, 55)]), "FRA": ("v", [(0, 85, 164), _FW, (239, 65, 53)]),
    "POR": ("v", [(0, 102, 0), (255, 0, 0), (255, 0, 0)]), "CAN": ("v", [_FR, _FW, _FW, _FR]),
}
# bandiere a croce: (sfondo, croce, spostamento verso sinistra)
_CROSSES = {
    "ENG": (_FW, (206, 17, 36), 0), "NIR": (_FW, (206, 17, 36), 0), "SWE": ((0, 106, 167), (254, 204, 0), 3),
    "FIN": (_FW, (0, 47, 108), 3), "DEN": ((200, 16, 46), _FW, 3), "NOR": ((186, 12, 47), (0, 32, 91), 3),
    "SUI": ((218, 41, 28), _FW, 0),
}


def _hstripes(d, x, y, w, h, cols, weights=None):
    weights = weights or [1] * len(cols)
    t, yy = sum(weights), y
    for c, wt in zip(cols, weights):
        d.rectangle((x, yy, x + w, yy + h * wt / t), fill=c)
        yy += h * wt / t


def _flag_phi(d, x, y, w, h):
    _hstripes(d, x, y, w, h, [(0, 56, 168), (206, 17, 38)])
    d.polygon([(x, y), (x + w * 0.45, y + h / 2), (x, y + h)], fill=_FW)
    d.ellipse((x + 3, y + h / 2 - 2, x + 7, y + h / 2 + 2), fill=(252, 209, 22))


def _flag_chn(d, x, y, w, h):
    d.rectangle((x, y, x + w, y + h), fill=(222, 41, 16))
    d.ellipse((x + 3, y + 3, x + 9, y + 9), fill=(255, 222, 0))


def _flag_hkg(d, x, y, w, h):
    d.rectangle((x, y, x + w, y + h), fill=(222, 41, 16))
    r = h * 0.28
    d.ellipse((x + w / 2 - r, y + h / 2 - r, x + w / 2 + r, y + h / 2 + r), fill=_FW)


def _flag_ken(d, x, y, w, h):
    _hstripes(d, x, y, w, h, [_FK, _FW, (187, 0, 0), _FW, (0, 102, 0)], [3, 1, 3, 1, 3])


def _flag_rsa(d, x, y, w, h):
    _hstripes(d, x, y, w, h, [(224, 60, 49), _FW, (0, 119, 73), _FW, (0, 20, 137)], [3, 1, 3, 1, 3])
    d.polygon([(x, y), (x + w * 0.4, y + h / 2), (x, y + h)], fill=_FK)


def _flag_ind(d, x, y, w, h):
    _hstripes(d, x, y, w, h, [(255, 153, 51), _FW, (19, 136, 8)])
    d.ellipse((x + w / 2 - 3, y + h / 2 - 3, x + w / 2 + 3, y + h / 2 + 3), outline=(0, 0, 128))


def _flag_tur(d, x, y, w, h):
    red = (227, 10, 23)
    d.rectangle((x, y, x + w, y + h), fill=red)
    d.ellipse((x + w * 0.22, y + h * 0.22, x + w * 0.22 + h * 0.56, y + h * 0.78), fill=_FW)
    d.ellipse((x + w * 0.29, y + h * 0.28, x + w * 0.29 + h * 0.45, y + h * 0.73), fill=red)
    d.regular_polygon((x + w * 0.66, y + h / 2, h * 0.14), 5, fill=_FW)


def _flag_mac(d, x, y, w, h):
    d.rectangle((x, y, x + w, y + h), fill=(0, 120, 94))
    d.ellipse((x + w / 2 - h * 0.25, y + h * 0.3, x + w / 2 + h * 0.25, y + h * 0.8), fill=_FW)
    d.ellipse((x + w / 2 - 1.5, y + h * 0.12, x + w / 2 + 1.5, y + h * 0.12 + 3), fill=(255, 222, 0))


def _flag_arg(d, x, y, w, h):
    _hstripes(d, x, y, w, h, [(116, 172, 223), _FW, (116, 172, 223)])
    d.ellipse((x + w / 2 - 2.5, y + h / 2 - 2.5, x + w / 2 + 2.5, y + h / 2 + 2.5), fill=(246, 180, 14))


# bandiere con un disegno proprio (nazioni del Mondiale)
_OTHER_FLAGS = {"PHI": _flag_phi, "CHN": _flag_chn, "HKG": _flag_hkg, "KEN": _flag_ken, "RSA": _flag_rsa,
                "IND": _flag_ind, "TUR": _flag_tur, "MAC": _flag_mac, "ARG": _flag_arg}


def _flag(d: ImageDraw.ImageDraw, x: float, y: float, code: str | None, w: int = 26, h: int = 18) -> None:
    box = (x, y, x + w, y + h)
    k = w / 26  # i dettagli sono disegnati per la misura base 26x18
    if code in _STRIPES:
        ori, cols = _STRIPES[code]
        n = len(cols)
        for i, c in enumerate(cols):
            if ori == "h":
                d.rectangle((x, y + h * i / n, x + w, y + h * (i + 1) / n), fill=c)
            else:
                d.rectangle((x + w * i / n, y, x + w * (i + 1) / n, y + h), fill=c)
    elif code in _CROSSES:
        bg, fg, off = _CROSSES[code]
        d.rectangle(box, fill=bg)
        cx = x + w / 2 - off * k
        d.rectangle((cx - 2 * k, y, cx + 2 * k, y + h), fill=fg)
        d.rectangle((x, y + h / 2 - 2 * k, x + w, y + h / 2 + 2 * k), fill=fg)
    elif code == "SCO":
        d.rectangle(box, fill=(0, 94, 184))
        d.line((x, y, x + w, y + h), fill=_FW, width=round(4 * k))
        d.line((x, y + h, x + w, y), fill=_FW, width=round(4 * k))
    elif code == "WAL":
        d.rectangle((x, y, x + w, y + h / 2), fill=_FW)
        d.rectangle((x, y + h / 2, x + w, y + h), fill=(0, 177, 64))
        d.ellipse((x + w / 2 - 6 * k, y + h / 2 - 5 * k, x + w / 2 + 6 * k, y + h / 2 + 5 * k), fill=_FR)
    elif code == "CZE":
        d.rectangle((x, y, x + w, y + h / 2), fill=_FW)
        d.rectangle((x, y + h / 2, x + w, y + h), fill=(215, 20, 26))
        d.polygon([(x, y), (x + w / 2, y + h / 2), (x, y + h)], fill=(17, 69, 126))
    elif code in ("AUS", "NZL", "GBR"):
        d.rectangle(box, fill=(1, 33, 105))
        if code == "GBR":
            d.line((x, y, x + w, y + h), fill=_FW, width=round(4 * k))
            d.line((x, y + h, x + w, y), fill=_FW, width=round(4 * k))
            d.rectangle((x + w / 2 - 3 * k, y, x + w / 2 + 3 * k, y + h), fill=_FR)
            d.rectangle((x, y + h / 2 - 3 * k, x + w, y + h / 2 + 3 * k), fill=_FR)
        else:
            for px, py in ((8, 14), (19, 5), (22, 12), (17, 15)):
                d.ellipse((x + (px - 2) * k, y + (py - 2) * k, x + (px + 2) * k, y + (py + 2) * k),
                          fill=_FW if code == "AUS" else _FR)
            d.rectangle((x, y, x + 11 * k, y + 7 * k), fill=_FR)
    elif code == "JPN":
        d.rectangle(box, fill=_FW)
        d.ellipse((x + w / 2 - 5 * k, y + h / 2 - 5 * k, x + w / 2 + 5 * k, y + h / 2 + 5 * k), fill=(188, 0, 45))
    elif code == "USA":
        for i in range(7):
            d.rectangle((x, y + h * i / 7, x + w, y + h * (i + 1) / 7), fill=_FR if i % 2 == 0 else _FW)
        d.rectangle((x, y, x + 12 * k, y + 10 * k), fill=(60, 59, 110))
    elif code in _OTHER_FLAGS:
        _OTHER_FLAGS[code](d, x, y, w, h)
    else:  # nazione sconosciuta: la sigla in un riquadro grigio
        d.rectangle(box, fill=(60, 60, 68))
        f = _font(round(10 * k), True)
        t = (code or "")[:3]
        d.text((x + (w - d.textlength(t, font=f)) / 2, y + 3 * k), t, font=f, fill=WHITE)
    d.rectangle(box, outline=(0, 0, 0), width=1)


def _short_name(name: str, d: ImageDraw.ImageDraw, font, max_w: int) -> str:
    """Nei turni dopo il primo basta il cognome ('Michael van Gerwen' -> 'van Gerwen' -> 'v. Gerwen')."""
    first, _, rest = name.partition(" ")
    short = rest or first
    if d.textlength(short, font=font) > max_w:
        short = short.replace("van ", "v. ").replace("de ", "d. ")
    return short


def bracket_image(title: str, subtitle: str, rounds: list, names: list[str], updated: str = "",
                  light: bool = False, dates: list[str] | None = None) -> bytes:
    """Tabellone a eliminazione diretta (fino a 64 partite nel 1° turno, come il Mondiale): metà sinistra
    (primo accento del tema) e destra (secondo), finale al centro.

    rounds: lista di turni (dal primo alla finale) di oggetti con p1, p2 (giocatori con name, seed, nat o
    None), s1, s2, winner; names: nomi dei turni nello stesso ordine.
    dates: date di ogni turno, scritte sotto il nome ('27-29 DIC'); data e ora della partita (m.when) stanno sopra
    la casella.
    light: tabellone corto (rounds parte dal turno in corso): caselle e scritte più grandi, solo cognomi."""
    n_side = len(rounds) - 1  # colonne per lato (la finale sta al centro)
    per_side = max(len(rounds[0]) // 2, 1)
    z = 1.45 if light else 1  # ingrandimento di caselle e scritte

    def px(n: float) -> int:
        return round(n * z)

    M, GAP, ROW = 30, 22, px(30)
    BOX = 2 * ROW + 2
    COL_R1, COL = (310, 240) if light else (300, 188)
    if light:
        STEP = 112 if per_side > 8 else 138
    else:
        STEP = 84 if per_side > 1 else 120
    seeds = any(p and p.seed for m in rounds[0] for p in (m.p1, m.p2))
    side_w = COL_R1 + (n_side - 1) * COL + n_side * GAP
    W = max(2 * M + 2 * side_w + (320 if light else 240), 1600)
    final_w = W - 2 * M - 2 * side_w - 2 * GAP
    TOP = 330 + (px(34) + (20 if light else 0) if dates else 0)
    H = TOP + (per_side - 1) * STEP + BOX + 100 + (px(140) if per_side <= 2 else 0)

    img = _background(W, H)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, 8), fill=RED)
    d.rectangle((0, H - 8, W, H), fill=BLUE)
    _paste_logo(img, 150, 150, 230)
    # titolo: prima parola bianca, il resto rosso (come la copertina)
    max_tw = W - 2 * 320
    tf = _shrink(d, title.upper(), 84, max_tw, _title_font)
    first, _, rest = title.upper().partition(" ")
    tw = d.textlength(title.upper(), font=tf)
    tx = (W - tw) / 2
    d.text((tx, 52), first, font=tf, fill=WHITE)
    if rest:
        d.text((tx + d.textlength(first + " ", font=tf), 52), rest, font=tf, fill=RED)
    sf = _shrink(d, subtitle, 34, max_tw)
    d.text(((W - d.textlength(subtitle, font=sf)) / 2, 160), subtitle, font=sf, fill=CREAM)
    if updated:
        uf = _font(24)
        d.text(((W - d.textlength(updated, font=uf)) / 2, 212), updated, font=uf, fill=MUTED)

    def col_x(side: int, r: int) -> tuple[int, int]:
        off = 0 if r == 0 else COL_R1 + GAP + (r - 1) * (COL + GAP)
        w = COL_R1 if r == 0 else COL
        return (M + off, w) if side == 0 else (W - M - off - w, w)

    lf = _font(px(22), True)
    df = _font(px(18), True)
    wf = _font(round(15 * (1.2 if light else 1)), True)  # data e ora: devono stare tra una casella e l'altra
    for side in (0, 1):
        for r in range(n_side):
            x, w = col_x(side, r)
            lab = names[r]
            d.text((x + (w - d.textlength(lab, font=lf)) / 2, TOP - px(84 if dates else 50)), lab, font=lf,
                   fill=RED if side == 0 else LIGHT2)
            if dates:
                d.text((x + (w - d.textlength(dates[r], font=df)) / 2, TOP - px(55)), dates[r], font=df, fill=CREAM)

    line_c = (70, 70, 80)

    def draw_box(x, w, cy, m, side, full):
        y0 = cy - BOX / 2
        acc = RED if side == 0 else BLUE
        played = m is not None and m.winner in (1, 2)
        players = (m.p1, m.p2) if m is not None else (None, None)
        if m is not None and m.when and m is not final:
            d.text((x + 2, y0 - 3), m.when, font=wf, fill=CREAM, anchor="ld")
        scores = (m.s1, m.s2) if m is not None else (None, None)
        has_score = played and scores[0] is not None and scores[1] is not None
        for i in range(2):
            y = y0 + i * (ROW + 2)
            d.rectangle((x, y, x + w, y + ROW), fill=PANEL if i == 0 else PANEL_ALT)
            p = players[i]
            if p is None:
                continue
            win = played and m.winner == i + 1
            lose = played and not win
            if win:
                d.rectangle((x, y, x + px(5), y + ROW), fill=acc)
            tx = x + px(10)
            if full and seeds:
                if p.seed:
                    sf_ = _font(px(14), True)
                    st = str(p.seed)
                    d.text((tx + px(22) - d.textlength(st, font=sf_), y + px(8)), st, font=sf_, fill=MUTED)
                tx += px(28)
            if p.nat:
                _flag(d, tx, y + px(6), p.nat, px(26), px(18))
                tx += px(34 if full else 33)
            fs = px(17 if full else 16)
            nf = _font(fs) if lose else _font(fs, True)
            sc_w = px(34 if has_score else 6)
            room = x + w - sc_w - tx - 4
            name = p.name
            if not full or light:
                name = _short_name(name, d, nf, room)
            elif d.textlength(name, font=nf) > room and " " in name:
                f0, _, r0 = name.partition(" ")
                name = f"{f0[0]}. {r0}"
            dy = 0
            while light and fs > px(12) and d.textlength(name, font=nf) > room:  # cognome lungo: più piccolo, non tagliato
                fs, dy = fs - 1, dy + 0.5
                nf = _font(fs) if lose else _font(fs, True)
            d.text((tx, y + px(5 if full else 6) + dy), _fit(d, name, nf, room), font=nf, fill=MUTED if lose else WHITE)
            if has_score:
                s = str(scores[i])
                scf = _font(px(20), True)
                bx = x + w - px(30)
                d.rectangle((bx, y, x + w, y + ROW), fill=acc if win else (40, 40, 46))
                d.text((bx + px(15) - d.textlength(s, font=scf) / 2, y + px(3)), s, font=scf, fill=WHITE if win else MUTED)

    def link(side, r, cy_a, cy_b, cy_next, hi_a, hi_b):
        x, w = col_x(side, r)
        acc = RED if side == 0 else BLUE
        if side == 0:
            ex, mx, nx = x + w, x + w + GAP / 2, x + w + GAP
        else:
            ex, mx, nx = x, x - GAP / 2, x - GAP
        for cy, hi in ((cy_a, hi_a), (cy_b, hi_b)):
            c = acc if hi else line_c
            d.line((ex, cy, mx, cy), fill=c, width=3)
            d.line((mx, cy, mx, cy_next), fill=c, width=3)
        d.line((mx, cy_next, nx, cy_next), fill=acc if (hi_a or hi_b) else line_c, width=3)

    final = rounds[-1][0]
    fx0 = M + side_w + GAP
    fx1 = fx0 + final_w
    fcy = TOP + BOX / 2 + (per_side - 1) * STEP / 2
    for side in (0, 1):
        centers = [TOP + BOX / 2 + i * STEP for i in range(per_side)]
        for r in range(n_side):
            ms = rounds[r][side * len(rounds[r]) // 2:(side + 1) * len(rounds[r]) // 2]
            x, w = col_x(side, r)
            if r > 0:
                prev = rounds[r - 1][side * len(rounds[r - 1]) // 2:(side + 1) * len(rounds[r - 1]) // 2]
                new_c = [(centers[2 * i] + centers[2 * i + 1]) / 2 for i in range(len(centers) // 2)]
                for i, ncy in enumerate(new_c):
                    link(side, r - 1, centers[2 * i], centers[2 * i + 1], ncy,
                         prev[2 * i].winner is not None, prev[2 * i + 1].winner is not None)
                centers = new_c
            for m, cy in zip(ms, centers):
                draw_box(x, w, cy, m, side, r == 0)
        x, w = col_x(side, n_side - 1)
        semi = rounds[n_side - 1][side] if n_side >= 1 else None
        hi = semi is not None and semi.winner is not None
        c = (RED if side == 0 else BLUE) if hi else line_c
        if side == 0:
            d.line((x + w, fcy, fx0, fcy), fill=c, width=3)
        else:
            d.line((x, fcy, fx1, fcy), fill=c, width=3)

    # finale al centro, più larga
    ff = _title_font(px(40))
    lab = names[-1]
    d.text((fx0 + (final_w - d.textlength(lab, font=ff)) / 2, fcy - px(134 if dates else 110)), lab, font=ff, fill=CREAM)
    if dates:
        d.text((fx0 + (final_w - d.textlength(dates[-1], font=df)) / 2, fcy - px(74)), dates[-1], font=df, fill=CREAM)
    d.rectangle((fx0, fcy - BOX / 2 - 4, fx1, fcy + BOX / 2 + 4), outline=CREAM, width=2)
    draw_box(fx0 + 4, final_w - 8, fcy, final, 0, False)
    champ = final.winner_player() if final.winner in (1, 2) else None
    cf = _font(px(20), True)
    cl = "CAMPIONE"
    d.text((fx0 + (final_w - d.textlength(cl, font=cf)) / 2, fcy + px(70)), cl, font=cf, fill=MUTED)
    d.rounded_rectangle((fx0, fcy + px(104), fx1, fcy + px(150)), radius=10, fill=RED if champ else None,
                        outline=CREAM, width=2)
    ct = champ.name if champ else "?"
    ctf = _font(px(24), True)
    ct = _fit(d, ct, ctf, final_w - 20)
    d.text((fx0 + (final_w - d.textlength(ct, font=ctf)) / 2, fcy + px(112)), ct, font=ctf,
           fill=WHITE if champ else CREAM)

    foot = _brand("PDC180 POLL") + " · " + ("numeri = teste di serie · " if seeds else "") + "in evidenza chi passa il turno"
    d.text((M, H - 58), foot, font=_font(22), fill=MUTED)
    return _png(img)


def podium_image(event_name: str, dates: str, steps: list[list[tuple[str, int]]], footer: str = "") -> bytes:
    """Classifica finale di un evento come podio, nel formato della copertina (1280x720).

    steps: fino a 3 gradini (1°, 2°, 3°), ognuno con le persone a pari merito come (nome, punti).
    Il 1° sta al centro, il 2° a sinistra, il 3° a destra."""
    W, H = 1280, 720
    img = _background(W, H)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, 8), fill=RED)
    _paste_logo(img, W - 115, 115, 180)

    # titolo centrato: "CLASSIFICA" bianco, "FINALE" rosso (come "PDC" + "180")
    title = "CLASSIFICA FINALE"
    max_tw = W - 2 * 240
    tf = _shrink(d, title, 76, max_tw, _title_font)
    first, _, rest = title.partition(" ")
    tx = (W - d.textlength(title, font=tf)) / 2
    d.text((tx, 30), first, font=tf, fill=WHITE)
    d.text((tx + d.textlength(first + " ", font=tf), 30), rest, font=tf, fill=RED)
    ef = _shrink(d, event_name, 46, max_tw)
    en = _fit(d, event_name, ef, max_tw)
    d.text(((W - d.textlength(en, font=ef)) / 2, 128), en, font=ef, fill=WHITE)
    df = _font(28)
    d.text(((W - d.textlength(dates, font=df)) / 2, 190), dates, font=df, fill=CREAM)

    # gradini: (indice in steps, x0, larghezza, altezza, colore)
    base = H - 40
    blocks = [(1, 150, 320, 150, BLUE), (0, 480, 320, 215, RED), (2, 810, 320, 105, CREAM)]
    for idx, x0, bw, bh, col in blocks:
        top = base - bh
        d.rectangle((x0, top, x0 + bw, base), fill=col)
        d.rectangle((x0, top, x0 + bw, top + 6), fill=WHITE if col != CREAM else (250, 240, 215))
        nf = _title_font(96 if idx == 0 else 76)
        num = f"{idx + 1}°"
        nw = d.textlength(num, font=nf)
        d.text((x0 + (bw - nw) / 2, top + (bh - (96 if idx == 0 else 76)) / 2 - 12), num, font=nf,
               fill=_on(col))
        people = steps[idx] if idx < len(steps) else []
        if not people:
            continue
        # sopra il gradino: i punti, e sopra ancora i nomi (più di uno = pari merito)
        pts = people[0][1]
        pf = _font(26, True)
        pl = f"{pts} punt{'o' if pts == 1 else 'i'}"
        y = top - 42
        d.text((x0 + (bw - d.textlength(pl, font=pf)) / 2, y), pl, font=pf, fill=col if col != BLUE else LIGHT2)
        shown = people[:4]
        extra = len(people) - len(shown)
        if extra:
            shown = people[:3]
            extra = len(people) - 3
        size = 44 if len(shown) == 1 else 34 if len(shown) == 2 else 28
        maxw = bw + 20
        lines = [n for n, _ in shown] + ([f"+{extra} altri"] if extra else [])
        fonts = [_shrink(d, n, size, maxw, min_size=20) for n in lines]
        fonts = [min(fonts, key=lambda f: f.size)] * len(lines)  # stessa grandezza per tutti
        lh = fonts[0].size + 10
        y -= 8 + lh * len(lines)
        for i, (name, f) in enumerate(zip(lines, fonts)):
            name = _fit(d, name, f, maxw)
            fill = MUTED if extra and i == len(lines) - 1 else WHITE
            d.text((x0 + (bw - d.textlength(name, font=f)) / 2, y + i * lh), name, font=f, fill=fill)
    if footer:
        ff = _font(20)
        d.text(((W - d.textlength(footer, font=ff)) / 2, H - 32), footer, font=ff, fill=MUTED)
    return _png(img)


def chunks(rows: list, size: int = 30) -> list[list]:
    """Una classifica lunga viene divisa in più immagini: prima quante ne servono (max `size` righe
    l'una), poi le righe distribuite in modo equo (es. 80 righe → 3 immagini da 27, 27, 26)."""
    if not rows:
        return [[]]
    n = -(-len(rows) // size)  # immagini necessarie
    base, extra = divmod(len(rows), n)
    out, start = [], 0
    for i in range(n):
        end = start + base + (1 if i < extra else 0)
        out.append(rows[start:end])
        start = end
    return out




def about_image() -> bytes:
    """/quantisiamo: invito "Quanti siamo?" con le tre domande (regione, soft/steel, AVG) e freccia verso il tasto."""
    W, H = 1080, 1080
    img = _background(W, H)
    _paste_logo(img, W - 150, 150, 220)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, 10), fill=RED)
    tx = 80
    d.rectangle((50, 80, 60, 300), fill=RED)
    big = _title_font(110)
    d.text((tx, 70), "QUANTI", font=big, fill=WHITE)
    d.text((tx, 180), "SIAMO?", font=big, fill=RED)
    d.text((tx, 320), "Aiutaci a capire chi c'è nel gruppo", font=_font(36, True), fill=WHITE)
    d.text((tx, 372), "3 domande veloci, in privato col bot", font=_font(28), fill=CREAM)

    def pin(cx, cy, c):
        d.ellipse((cx - 30, cy - 46, cx + 30, cy + 14), fill=c)
        d.polygon([(cx - 26, cy - 6), (cx + 26, cy - 6), (cx, cy + 44)], fill=c)
        d.ellipse((cx - 12, cy - 28, cx + 12, cy - 4), fill=PANEL)

    def board(cx, cy, c):
        for r, col in ((46, c), (34, WHITE), (22, c), (10, WHITE)):
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col)

    def bars(cx, cy, c):
        for i, h in enumerate((30, 55, 80)):
            x = cx - 45 + i * 33
            d.rectangle((x, cy + 40 - h, x + 24, cy + 40), fill=c)

    cards = [(pin, RED, "REGIONE", "da dove giochi"),
             (board, BLUE, "SOFT / STEEL", "che freccette tiri"),
             (bars, CREAM, "AVG", "la tua media")]
    cw, gap, y0, y1 = 290, 25, 470, 790
    x = (W - 3 * cw - 2 * gap) // 2
    for icon, col, label, sub in cards:
        d.rounded_rectangle((x, y0, x + cw, y1), radius=22, fill=PANEL, outline=col, width=4)
        icon(x + cw // 2, y0 + 100, col)
        lf = _shrink(d, label, 40, cw - 30)
        d.text((x + cw / 2 - d.textlength(label, font=lf) / 2, y0 + 185), label, font=lf, fill=WHITE)
        sf = _font(24)
        d.text((x + cw / 2 - d.textlength(sub, font=sf) / 2, y0 + 245), sub, font=sf, fill=MUTED)
        x += cw + gap

    tag = _font(40, bold=True)
    label = "TOCCA IL TASTO QUI SOTTO"
    tw = d.textlength(label, font=tag)
    bx = (W - tw - 130) / 2
    by0, by1 = 860, 945
    d.rounded_rectangle((bx, by0, bx + tw + 130, by1), radius=18, fill=RED)
    d.text((bx + 30, by0 + 20), label, font=tag, fill=_on(RED))
    ax = bx + tw + 80
    d.rectangle((ax - 8, by0 + 16, ax + 8, by0 + 44), fill=_on(RED))
    d.polygon([(ax - 24, by0 + 42), (ax + 24, by0 + 42), (ax, by0 + 70)], fill=_on(RED))
    note = "le risposte servono solo per le statistiche del gruppo"
    nf = _font(22)
    d.text((W / 2 - d.textlength(note, font=nf) / 2, 980), note, font=nf, fill=MUTED)
    return _png(img)



# ---------------------------------------------------------------- partita "A vs B" (prima di ogni sondaggio)

FONT_VS = ASSETS / "fonts" / "Inter-BlackItalic.otf"


def _vs_font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_VS if FONT_VS.exists() else FONT_TITLE), size)


def _silhouette(h: int) -> Image.Image:
    """Sagoma grigia al posto della foto che manca."""
    w = int(h * 0.8)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    col = (150, 160, 150, 170) if THEME == "mondiale" else (150, 150, 165, 170)
    r = int(h * 0.17)
    d.ellipse((w / 2 - r, h * 0.12, w / 2 + r, h * 0.12 + 2 * r), fill=col)
    d.rounded_rectangle((w * 0.08, h * 0.52, w * 0.92, h * 1.2), radius=int(w * 0.3), fill=col)
    return img


def _player_pic(data: bytes | None, h: int, max_w: int) -> Image.Image:
    """Foto scontornata ridimensionata; una foto con sfondo diventa un riquadro con angoli tondi."""
    if not data:
        return _silhouette(h)
    try:
        pic = Image.open(io.BytesIO(data)).convert("RGBA")
    except Exception:  # noqa: BLE001
        return _silhouette(h)
    box = pic.getchannel("A").getbbox()
    if not box:
        return _silhouette(h)
    pic = pic.crop(box)
    cutout = pic.getchannel("A").getextrema()[0] < 250
    if not cutout:  # foto normale: riquadro più piccolo, con bordo
        side = int(h * 0.78)
        pw, ph = pic.size
        s = max(side / pw, side / ph)
        pic = pic.resize((max(1, int(pw * s)), max(1, int(ph * s))), Image.LANCZOS)
        left, top = (pic.width - side) // 2, max(0, (pic.height - side) // 4)
        pic = pic.crop((left, top, left + side, top + side))
        mask = Image.new("L", (side, side), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, side - 1, side - 1), radius=side // 10, fill=255)
        pic.putalpha(mask)
        framed = Image.new("RGBA", (side + 12, side + 12), (0, 0, 0, 0))
        ImageDraw.Draw(framed).rounded_rectangle((0, 0, side + 11, side + 11), radius=side // 10 + 6, fill=RED + (255,))
        framed.paste(pic, (6, 6), pic)
        framed.info["framed"] = True  # foto con sfondo: va centrata, non appoggiata sulla fascia
        return framed
    if pic.width / pic.height > 0.85:  # primo piano (solo spalle e testa): più piccolo, come le foto PDC a mezzo busto
        h = int(h * 0.78)
    s = min(h / pic.height, max_w / pic.width)
    return pic.resize((max(1, int(pic.width * s)), max(1, int(pic.height * s))), Image.LANCZOS)


def vs_image(top: str, p1: tuple[str, str | None, bytes | None], p2: tuple[str, str | None, bytes | None]) -> bytes:
    """Immagine semplice della partita: giocatore A a sinistra, VS, giocatore B a destra.

    top = riga in alto (es. "VEN 11 DICEMBRE · 1° TURNO"); p1/p2 = (nome, codice nazione, foto o None)."""
    w, h = 1280, 720
    img = Image.new("RGB", (w, h), BG)
    grad = Image.linear_gradient("L").rotate(90, expand=True).resize((w, h))
    left, right = (Image.new("RGB", (w, h), GLOW1), Image.new("RGB", (w, h), GLOW2))
    img = Image.composite(right, left, grad)
    bar_h = 84
    for (name, nat, data), cx in ((p1, 300), (p2, w - 300)):
        pic = _player_pic(data, 520, 540)
        framed = pic.info.get("framed")
        y = (h - bar_h - pic.height) // 2 + 40 if framed else h - bar_h - pic.height
        img.paste(pic, (cx - pic.width // 2, y), pic)
    d = ImageDraw.Draw(img)
    d.rectangle((0, h - bar_h, w, h), fill=BG)
    d.rectangle((0, h - bar_h - 4, w, h - bar_h), fill=RED)
    for (name, nat, _), cx in ((p1, 300), (p2, w - 300)):
        fw, fh = 52, 36
        f = _vs_font(46)
        t = name.upper()
        while f.size > 24 and d.textlength(t, font=f) > 560 - fw - 16:
            f = _vs_font(f.size - 2)
        tw = d.textlength(t, font=f)
        tot = (fw + 16 + tw) if nat else tw
        x0 = cx - tot / 2
        if nat:
            small = Image.new("RGB", (26, 18))
            _flag(ImageDraw.Draw(small), 0, 0, nat)  # le bandiere sono disegnate a 26x18
            img.paste(small.resize((fw, fh), Image.LANCZOS), (int(x0), h - bar_h // 2 - fh // 2))
            x0 += fw + 16
        d.text((x0, h - bar_h // 2), t, font=f, fill=WHITE, anchor="lm")
    if top:
        ft = _shrink(d, top.upper(), 34, w - 120, min_size=20)
        d.text((w // 2, 52), top.upper(), font=ft, fill=WHITE, anchor="mm")
    fv = _vs_font(190)
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).text((w // 2 + 6, h // 2 + 6), "VS", font=fv, fill=(0, 0, 0, 200), anchor="mm")
    shadow = shadow.filter(ImageFilter.GaussianBlur(8))
    img.paste(shadow, (0, 0), shadow)
    d.text((w // 2, h // 2), "VS", font=fv, fill=RED, anchor="mm", stroke_width=4, stroke_fill=BG)
    return _png(img)


# ---------------------------------------------------------------- Pick your Premier League (immagine fissa, rossa)

PREMIER_FRONT = (("peterwright", 120, 500), ("stephenbunting", 1160, 500), ("jonnyclayton", 300, 550),
                 ("nathanaspinall", 980, 550), ("gerwynprice", 460, 600), ("gianvanveen", 820, 600),
                 ("lukelittler", 640, 650))  # (foto, centro x, altezza): Littler al centro e davanti
PREMIER_BACK = ("lukehumphries", "michaelvangerwen", "rosssmith", "jameswade", "joshrock", "ryansearle",
                "chrisdobey", "garyanderson", "damonheta", "joecullen", "michaelsmith", "dannynoppert")


@lru_cache(maxsize=1)
def premier_image() -> bytes:
    """Copertina rossa del topic "Pick your Premier League": giocatori davanti, altri sfumati dietro,
    scritta grande e loghi PDC180 / DAZN180. Sempre rossa, qualunque sia il /tema."""
    from .photos import DIR

    w, h = 1280, 800
    dark, red = (10, 4, 5), (235, 22, 15)

    def pic(key: str, ph: int) -> Image.Image | None:
        path = DIR / f"{key}.webp"
        if not path.exists():
            return None
        im = Image.open(path).convert("RGBA")
        im = im.crop(im.getchannel("A").getbbox())
        return im.resize((max(1, int(im.width * ph / im.height)), ph), Image.LANCZOS)

    img = Image.new("RGB", (w, h), dark)
    glow = Image.new("RGB", (w // 4, h // 4), dark)
    g = ImageDraw.Draw(glow)
    g.ellipse((w / 8 - 180, -120, w / 8 + 180, 160), fill=(150, 10, 8))
    g.ellipse((-80, 60, 120, 260), fill=(90, 6, 5))
    g.ellipse((w / 4 - 120, 60, w / 4 + 80, 260), fill=(90, 6, 5))
    glow = glow.filter(ImageFilter.GaussianBlur(28)).resize((w, h), Image.BILINEAR)
    img = Image.blend(img, glow, 0.9)
    rays = Image.new("L", (w, h), 0)
    r = ImageDraw.Draw(rays)
    for x0 in (-200, 150, 500, 780, 1130, 1480):  # fasci di luce dall'alto, come sul palco
        top = w / 2 + (x0 - w / 2) * 0.15
        r.polygon([(top, -10), (top + 30, -10), (x0 + 110, h), (x0 - 60, h)], fill=38)
    rays = rays.filter(ImageFilter.GaussianBlur(18))
    img = Image.composite(Image.new("RGB", (w, h), (255, 90, 80)), img, rays)

    # gente di sfondo: altri giocatori in rosso scuro, un po' sfocati
    back = [p for p in (pic(k, 470) for k in PREMIER_BACK) if p is not None]
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    for i, p in enumerate(back):
        cx = int(60 + i * (w - 120) / max(1, len(back) - 1))
        layer.paste(p, (cx - p.width // 2, 130), p)
    tinted = ImageOps.colorize(ImageOps.grayscale(layer.convert("RGB")), black=(20, 2, 3), white=(190, 70, 60))
    img.paste(tinted.filter(ImageFilter.GaussianBlur(2.5)), (0, 0),
              layer.getchannel("A").point(lambda v: int(v * 0.75)))

    base = h - 120
    for key, cx, ph in PREMIER_FRONT:
        p = pic(key, ph)
        if p is None:
            continue
        shadow = p.getchannel("A").point(lambda v: int(v * 0.7)).filter(ImageFilter.GaussianBlur(10))
        img.paste((0, 0, 0), (cx - p.width // 2 + 10, base - ph + 6), shadow)
        img.paste(p, (cx - p.width // 2, base - ph), p)

    img.paste(Image.new("RGB", (w, 260), dark), (0, h - 260), Image.linear_gradient("L").resize((w, 260)))
    d = ImageDraw.Draw(img)
    d.text((w / 2, h - 158), "PICK YOUR", font=_vs_font(64), fill=WHITE, anchor="mm", stroke_width=3,
           stroke_fill=dark)
    f2 = _shrink(d, "PREMIER LEAGUE", 120, w - 80, maker=_vs_font)
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).text((w / 2 + 6, h - 66), "PREMIER LEAGUE", font=f2, fill=(0, 0, 0, 220), anchor="mm")
    shadow = shadow.filter(ImageFilter.GaussianBlur(7))
    img.paste(shadow, (0, 0), shadow)
    d.text((w / 2, h - 72), "PREMIER LEAGUE", font=f2, fill=red, anchor="mm", stroke_width=4, stroke_fill=WHITE)
    d.rectangle((0, h - 8, w, h), fill=red)
    for path, cx in ((LOGO, 95), (LOGOS["mondiale"], w - 95)):
        logo = _logo_file(path, 160)
        if logo is not None:
            img.paste(logo, (cx - 80, 18), logo)
    return _png(img)


__all__ = ["set_theme", "THEMES", "cover_image", "ranking_image", "podium_image", "feedback_image", "bracket_image", "about_image", "vs_image", "premier_image", "chunks"]
