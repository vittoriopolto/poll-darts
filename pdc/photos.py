"""Foto dei giocatori per l'immagine "A vs B" dei sondaggi.

Due fonti, abbinate per nome normalizzato (name_key):
- assets/giocatori/<name_key>.webp: foto ufficiali PDC scontornate, già nel repository (index.json = nomi);
- tabella player_photos: foto caricate dall'admin con /profile_pics, che vincono su quelle del repository.
"""
from __future__ import annotations

import io
import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

from PIL import Image

from .livescore import name_score

DIR = Path(__file__).resolve().parent.parent / "assets" / "giocatori"
MAX_H = 800  # altezza massima salvata: l'immagine VS ne usa ~520


def name_key(name: str) -> str:
    """'Sebastian Białecki' -> 'sebastianbialecki'."""
    s = name.replace("ł", "l").replace("Ł", "L").replace("ø", "o").replace("Ø", "O")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    return re.sub(r"[^a-z0-9]", "", s)


@lru_cache(maxsize=1)
def bundled() -> dict[str, str]:
    """name_key -> nome, delle foto nel repository."""
    idx = DIR / "index.json"
    if not idx.exists():
        return {}
    return {k: v for k, v in json.loads(idx.read_text("utf-8")).items() if (DIR / f"{k}.webp").exists()}


def bundled_bytes(key: str) -> bytes | None:
    p = DIR / f"{key}.webp"
    return p.read_bytes() if key in bundled() and p.exists() else None


def resolve(name: str, available: dict[str, str]) -> str | None:
    """name_key della foto per un nome scritto in una partita ('Littler', 'L. Littler', 'Luke Littler').

    Prima il nome esatto, poi tutte le parole che combaciano, infine il solo cognome se è di uno solo."""
    k = name_key(name)
    if k in available:
        return k
    best = {2: [], 1: []}
    for key, full in available.items():
        s = name_score(name, full)
        if s:
            best[s].append(key)
    if len(best[2]) == 1:
        return best[2][0]
    if not best[2] and len(best[1]) == 1:
        return best[1][0]
    return None


def prepare(data: bytes) -> bytes:
    """Foto mandata dall'admin -> WEBP pronto da salvare: ritagliata sulla parte non trasparente e
    rimpicciolita. Solleva ValueError se non è un'immagine."""
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as e:  # noqa: BLE001 (qualsiasi formato non leggibile)
        raise ValueError("non è un'immagine che riesco ad aprire") from e
    img = img.convert("RGBA")
    box = img.getchannel("A").getbbox()
    if box:
        img = img.crop(box)
    if img.height > MAX_H:
        img = img.resize((max(1, round(img.width * MAX_H / img.height)), MAX_H), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=88, method=4)
    return buf.getvalue()


__all__ = ["name_key", "bundled", "bundled_bytes", "resolve", "prepare", "DIR"]
