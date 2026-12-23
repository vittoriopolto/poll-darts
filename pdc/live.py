"""Punteggi in diretta delle partite PDC, dalla stessa fonte usata da pdc.tv (database Firestore pubblico).

Una sola GET restituisce tutte le partite del torneo iniziate o finite. Non è un'API documentata: può cambiare
senza preavviso, quindi le partite che non si riescono a leggere vengono saltate.

Nomi scritti bene e nazionalità arrivano dal calendario del torneo (pdcapi.TOURNAMENTS_URL), con lo stesso ID partita.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from html import escape

from . import pdcapi

log = logging.getLogger(__name__)

TOURNAMENT = os.environ.get("LIVE_TOURNAMENT", "10873")  # 10873 = Mondiale 2026/27
INTERVAL = int(os.environ.get("LIVE_POLL_SECONDS", "60"))
LIVE_URL = ("https://firestore.googleapis.com/v1/projects/professional-darts-corporation/databases/(default)"
            "/documents/tournaments/{}/matches?pageSize=300")

Score = tuple[int, int]
Names = dict[str, tuple[str, str]]  # ID partita -> ("Luke Littler 🏴", "🇳🇱 Christian Kist")


@dataclass(frozen=True)
class LiveMatch:
    id: str
    home: str
    away: str
    sets: Score
    playing: bool


def _value(v: dict):
    """Valore Firestore senza involucro: {"integerValue": "3"} -> 3, {"mapValue": {"fields": …}} -> dict."""
    if "mapValue" in v:
        return {k: _value(x) for k, x in (v["mapValue"].get("fields") or {}).items()}
    if "integerValue" in v:
        return int(v["integerValue"])
    return next(iter(v.values()), None)


def parse_live(data: dict) -> list[LiveMatch]:
    out = []
    for doc in (data or {}).get("documents") or []:
        try:
            f = {k: _value(v) for k, v in doc["fields"].items()}
            sets = f["setScore"]
            out.append(LiveMatch(doc["name"].rsplit("/", 1)[-1], f["home"], f["away"],
                                 (int(sets["home"]), int(sets["away"])), f["status"] == "O"))
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            log.warning("partita live non leggibile: %s (%r)", doc.get("name"), e)
    return out


def flag(code: str | None) -> str:
    """Codice nazione PDC -> bandiera emoji: 'NL' -> 🇳🇱, 'GB-ENG' -> 🏴󠁧󠁢󠁥󠁮󠁧󠁿 ('' se manca)."""
    code = (code or "").upper()
    if code == "GB-NIR":  # l'Irlanda del Nord non ha una bandiera emoji
        code = "GB"
    letters = code.replace("-", "")
    if not (letters.isascii() and letters.isalpha()):
        return ""
    if len(code) == 2:
        return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)
    if code in ("GB-ENG", "GB-SCT", "GB-WLS"):
        return "\U0001F3F4" + "".join(chr(0xE0000 + ord(c)) for c in letters.lower()) + "\U000E007F"
    return ""


def parse_names(data: dict) -> Names:
    out = {}
    for st in ((data or {}).get("data") or {}).get("attributes", {}).get("stages") or []:
        for f in st.get("fixtures") or []:
            p1, p2 = f.get("participant1") or {}, f.get("participant2") or {}
            n1, n2 = pdcapi._name(p1), pdcapi._name(p2)
            if n1 and n2:
                out[str(f.get("fixtureID"))] = (f"{n1} {flag(p1.get('countryCode'))}".strip(),
                                                f"{flag(p2.get('countryCode'))} {n2}".strip())
    return out


async def fetch_live() -> list[LiveMatch]:
    return parse_live(await pdcapi._fetch(LIVE_URL.format(TOURNAMENT)))


async def fetch_names() -> Names:
    return parse_names(await pdcapi._fetch(f"{pdcapi.TOURNAMENTS_URL}/{TOURNAMENT}"))


def new_sets(seen: dict[str, Score], matches: list[LiveMatch]) -> list[LiveMatch]:
    """Partite in cui è stato vinto almeno un set dall'ultima lettura.

    Se la PDC corregge un punteggio all'indietro, `seen` viene riallineato senza annunciare niente."""
    out = []
    for m in matches:
        old = seen.get(m.id, (0, 0))
        if sum(m.sets) > sum(old):
            out.append(m)
        elif m.sets != old:
            seen[m.id] = m.sets
    return out


def line(m: LiveMatch, names: Names) -> str:
    home, away = names.get(m.id, (m.home, m.away))
    return f"{escape(home)} <b>{m.sets[0]} - {m.sets[1]}</b> {escape(away)}"


def message(m: LiveMatch, names: Names) -> str:
    return f"🟢 <b>Live score</b>\n{line(m, names)}"
