"""Risultati e statistiche delle partite dal sito ufficiale PDC (pdc.tv), chiamati solo su richiesta dell'admin.

Due indirizzi pubblici (gli stessi che usa pdc.tv):

* tornei:  https://tournaments.darts.web.gc.pdcservices.co.uk/v2/?from=AAAA-MM-GG  (tornei in corso o futuri)
           https://tournaments.darts.web.gc.pdcservices.co.uk/v2/<torneo>          (stages -> fixtures con
           stato 'Fixture'/'Live'/'Result', punteggi e vincitore)
* partita: https://fixtures.darts.web.gc.pdcservices.co.uk/v2/<partita>/timeline  (fixtureMeta: media,
           180, chiusura più alta… per ogni giocatore; dal 19/12/2026 è sempre vuota)
* scheda Firestore della partita, la fonte della pagina pdc.tv/matches/<partita> (stats.home/away:
           average3Darts, scores180s, highestCheckout): si usa quando la timeline non ha le statistiche

Le partite PDC si abbinano a quelle del bot confrontando i nomi, come per TheSportsDB (livescore.py).
"""
from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date

from . import livescore

log = logging.getLogger(__name__)

TOURNAMENTS_URL = "https://tournaments.darts.web.gc.pdcservices.co.uk/v2"
FIXTURES_URL = "https://fixtures.darts.web.gc.pdcservices.co.uk/v2"
FIRESTORE_MATCH_URL = ("https://firestore.googleapis.com/v1/projects/professional-darts-corporation/databases/(default)"
                       "/documents/tournaments/{}/matches/{}")
TIMEOUT = 10


class FetchError(Exception):
    """Sito PDC non raggiungibile o risposta non valida."""


@dataclass(frozen=True)
class Fixture:
    """Partita finita sul sito PDC (punti e vincitore nell'ordine PDC: giocatore 1 / 2)."""
    id: str
    player1: str
    player2: str
    score1: int
    score2: int
    tournament: str = ""  # id del torneo PDC (serve per le statistiche dal database Firestore)

    @property
    def line(self) -> str:
        return f"{self.player1} {self.score1}-{self.score2} {self.player2}"


@dataclass(frozen=True)
class Stats:
    """Statistiche di una partita, nell'ordine PDC (giocatore 1 / 2)."""
    avg: tuple[float, float]
    n180: tuple[int, int]
    checkout: tuple[int, int]


def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "poll-darts-bot/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # noqa: S310 (URL fisso https)
        return json.loads(r.read().decode("utf-8"))


async def _fetch(url: str) -> dict:
    try:
        return await asyncio.to_thread(_get_json, url)
    except Exception as e:  # rete, timeout, JSON non valido
        log.warning("PDC %s: %s", url, e)
        raise FetchError(str(e)) from e


def _name(p: dict | None) -> str:
    p = p or {}
    return f"{p.get('firstName') or ''} {p.get('lastName') or ''}".strip()


def parse_tournament(data: dict) -> list[Fixture]:
    """Partite finite ('Result') di un torneo, con entrambi i giocatori e un vincitore."""
    out = []
    attrs = ((data or {}).get("data") or {}).get("attributes", {})
    tid = str(attrs.get("tournamentID") or ((data or {}).get("data") or {}).get("id") or "")
    stages = attrs.get("stages") or []
    for st in stages:
        for f in st.get("fixtures") or []:
            if f.get("status") != "Result":
                continue
            p1, p2 = _name(f.get("participant1")), _name(f.get("participant2"))
            s1, s2 = f.get("participant1Score"), f.get("participant2Score")
            if not p1 or not p2 or not isinstance(s1, int) or not isinstance(s2, int) or s1 == s2:
                continue
            out.append(Fixture(str(f.get("fixtureID")), p1, p2, s1, s2, tid))
    return out


def parse_stats(data: dict) -> Stats | None:
    """Statistiche dalla timeline di una partita; None se la PDC non le ha ancora pubblicate."""
    meta = ((data or {}).get("data") or {}).get("attributes", {}).get("fixtureMeta") or {}
    a, b = meta.get("participant1Data"), meta.get("participant2Data")
    if not a or not b:
        return None
    try:
        return Stats(avg=(float(a["threeDartAverage"]), float(b["threeDartAverage"])),
                     n180=(int(a["score180"]), int(b["score180"])),
                     checkout=(int(a.get("highestCheckout") or 0), int(b.get("highestCheckout") or 0)))
    except (KeyError, TypeError, ValueError):
        return None


async def tournaments_on(days: list[date]) -> list[str]:
    """Id dei tornei PDC in corso in quei giorni."""
    first = min(days)
    q = urllib.parse.urlencode({"page.size": 50, "from": first.isoformat(), "to": max(days).isoformat()})
    data = await _fetch(f"{TOURNAMENTS_URL}/?{q}")
    out = []
    for t in (data or {}).get("data") or []:
        a = t.get("attributes") or {}
        try:
            start, end = date.fromisoformat(a["startDate"]), date.fromisoformat(a["endDate"])
        except (KeyError, TypeError, ValueError):
            continue
        if any(start <= d <= end for d in days):
            out.append(str(t.get("id")))
    return out


async def finished_fixtures(days: list[date]) -> list[Fixture]:
    """Partite finite dei tornei PDC in corso in quei giorni."""
    ids = await tournaments_on(days)
    out: list[Fixture] = []
    for tid in ids:
        out += parse_tournament(await _fetch(f"{TOURNAMENTS_URL}/{tid}"))
    return out


def parse_firestore_stats(data: dict, fixture: Fixture) -> Stats | None:
    """Statistiche dalla scheda Firestore della partita (quella che mostra pdc.tv/matches/<id>).

    'home'/'away' sono i nomi dei giocatori: si abbinano a giocatore 1/2 della PDC per nome."""
    from .live import _value  # stesso formato Firestore del live score
    try:
        f = {k: _value(v) for k, v in (data or {})["fields"].items()}
        st = f["stats"]
        h, a = st["home"], st["away"]
        home = (float(h["average3Darts"]), int(h["scores180s"]), int(h.get("highestCheckout") or 0))
        away = (float(a["average3Darts"]), int(a["scores180s"]), int(a.get("highestCheckout") or 0))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    straight = min(livescore.name_score(fixture.player1, str(f.get("home") or "")),
                   livescore.name_score(fixture.player2, str(f.get("away") or "")))
    swapped = min(livescore.name_score(fixture.player1, str(f.get("away") or "")),
                  livescore.name_score(fixture.player2, str(f.get("home") or "")))
    if swapped > straight:
        home, away = away, home
    return Stats(avg=(home[0], away[0]), n180=(home[1], away[1]), checkout=(home[2], away[2]))


async def fetch_stats(fixture: Fixture) -> Stats | None:
    """Statistiche di una partita PDC: prima dal sito PDC, poi (se lì mancano, come dal 19/12/2026) dal database
    Firestore che usa la pagina pdc.tv/matches/<id>. None se non ci sono o se non risponde nessuno."""
    fid = urllib.parse.quote(fixture.id)
    try:
        st = parse_stats(await _fetch(f"{FIXTURES_URL}/{fid}/timeline"))
        if st is not None:
            return st
    except FetchError:
        pass
    if not fixture.tournament:
        return None
    try:
        return parse_firestore_stats(
            await _fetch(FIRESTORE_MATCH_URL.format(urllib.parse.quote(fixture.tournament), fid)), fixture)
    except FetchError:
        return None


def match_fixtures(matches, fixtures: list[Fixture]) -> dict[int, tuple[Fixture, livescore.Found, bool]]:
    """Abbina le partite del bot (id, player1, player2) a quelle PDC.

    Ritorna {match_id: (partita PDC, risultato nell'ordine del bot, True se l'ordine dei giocatori è invertito)}.
    """
    by_line = {f.line: f for f in fixtures}
    rows = [(f.player1, f.score1, f.score2, f.player2, f.line) for f in fixtures]
    out = {}
    for mid, found in livescore.match_results(matches, rows).items():
        fx = by_line[found.source]
        out[mid] = (fx, found, (found.score1, found.score2) != (fx.score1, fx.score2))
    return out


def extra_answer(kind: str, stats: Stats, swapped: bool, has_draw: bool) -> int | None:
    """Risposta giusta di una domanda extra (1 = giocatore 1 del bot, 2 = giocatore 2, 3 = Pareggio).

    None se non si può decidere (es. AVG identica, che non prevede il pareggio)."""
    pair = {"180": stats.n180, "avg": stats.avg, "checkout": stats.checkout}.get(kind)
    if pair is None:
        return None
    a, b = (pair[1], pair[0]) if swapped else pair
    if a == b:
        return 3 if has_draw else None
    return 1 if a > b else 2
