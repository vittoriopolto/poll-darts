"""Risultati delle partite PDC da TheSportsDB (API pubblica, chiamata solo su richiesta dell'admin).

TheSportsDB pubblica un "evento" per ogni giornata di torneo (es. "Players Championship Finals Day 1")
con tutti i risultati nel campo di testo strResult, una partita per riga:

    Rob Owen 6-5 Tom Bissell
    Jeffrey de Graaf v Gian van Veen      <- non ancora giocata

Qui si scaricano le giornate, si leggono le righe con il punteggio e si abbinano alle partite della
sessione confrontando i nomi dei giocatori (cognome, nome o iniziale).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date

log = logging.getLogger(__name__)

API_KEY = os.environ.get("THESPORTSDB_KEY", "123")  # "123" = chiave gratuita pubblica
PDC_LEAGUE_ID = "4554"
BASE_URL = "https://www.thesportsdb.com/api/v1/json"
TIMEOUT = 10

RESULT_RE = re.compile(r"^\s*(.+?)\s+(\d{1,2})\s*[-–]\s*(\d{1,2})\s+(.+?)\s*$")


@dataclass(frozen=True)
class Found:
    """Risultato trovato per una partita: vincitore (1/2) e punti nell'ordine della partita."""
    winner: int
    score1: int
    score2: int
    source: str  # riga originale, per mostrarla all'admin


class FetchError(Exception):
    """TheSportsDB non raggiungibile o risposta non valida."""


# Lettere che NFKD non scompone (Białecki, Mølgaard, Đorđević…): le traslitteriamo a mano.
_TRANSLIT = str.maketrans({"ł": "l", "Ł": "L", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D", "ß": "ss",
                           "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ı": "i", "þ": "th", "ð": "d"})


def _tokens(name: str) -> list[str]:
    """'🏴 Gary O'Connor' -> ['gary', 'oconnor'] (niente accenti, bandiere, punteggiatura)."""
    s = name.translate(_TRANSLIT)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub(r"['’`]", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return s.split()


def name_score(ours: str, theirs: str) -> int:
    """Quanto il nome salvato nel bot corrisponde a quello di TheSportsDB.

    2 = tutte le parole combaciano (le iniziali valgono per il nome: 'Bissell T.' = 'Tom Bissell');
    1 = combacia solo il cognome (l'ultima parola che non è un'iniziale); 0 = diverso.
    """
    a, b = _tokens(ours), _tokens(theirs)
    if not a or not b:
        return 0

    def covers(xs: list[str], ys: list[str]) -> bool:
        return all(t in ys or (len(t) == 1 and any(y.startswith(t) for y in ys)) for t in xs)

    if covers(a, b) or covers(b, a):  # 'Ross Smith' = 'Smith R.' in entrambe le direzioni
        return 2
    words = [t for t in a if len(t) >= 2]
    if words and words[-1] in b:
        return 1
    return 0


def same_player_score(ours: str, theirs: str) -> int:
    """Come name_score, ma 0 se combacia solo il cognome e i nomi sono diversi (Ross Smith / Michael Smith).

    Bastano iniziali uguali: 'Dave Chisnall' = 'David Chisnall'."""
    score = name_score(ours, theirs)
    if score == 1:
        a, b = _tokens(ours), _tokens(theirs)
        rest_a, rest_b = [t for t in a if t not in b], [t for t in b if t not in a]
        if rest_a and rest_b and not {t[0] for t in rest_a} & {t[0] for t in rest_b}:
            return 0
    return score


def parse_results(text: str) -> list[tuple[str, int, int, str, str]]:
    """Righe 'Nome A 6-4 Nome B' -> (nome_a, punti_a, punti_b, nome_b, riga)."""
    out = []
    for line in (text or "").splitlines():
        m = RESULT_RE.match(line)
        if not m:
            continue
        a, sa, sb, b = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
        if sa == sb:
            continue
        out.append((a, sa, sb, b, line.strip()))
    return out


FINISHED = {"finale", "final", "finished", "ft", "terminata", "terminato", "fine", "dopo rigori"}


def _int(line: str) -> int | None:
    line = line.strip()
    return int(line) if line.isdigit() and len(line) <= 2 else None


def parse_diretta(text: str) -> tuple[list[tuple[str, int, int, str, str]], int]:
    """Testo copiato da diretta.it/Flashscore, a blocchi:

        Finale
        Greaves B.
        Kist C.
        6
        3
        11 L

    Ritorna (risultati come parse_results, numero di partite saltate perché non finite).
    Se nel testo non c'è nessuna riga di stato si prendono tutti i blocchi nome/nome/punti/punti.
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    has_status = any(ln.lower() in FINISHED for ln in lines)
    out, skipped = [], 0
    i = 0
    while i + 3 < len(lines):
        a, b, sa, sb = lines[i], lines[i + 1], _int(lines[i + 2]), _int(lines[i + 3])
        if _int(a) is None and _int(b) is None and sa is not None and sb is not None \
                and any(ch.isalpha() for ch in a + b):
            prev = lines[i - 1].lower() if i else ""
            if sa != sb and (not has_status or prev in FINISHED):
                out.append((a, sa, sb, b, f"{a} {sa}-{sb} {b}"))
            else:
                skipped += 1
            i += 4
            continue
        i += 1
    return out, skipped


def match_results(matches, results) -> dict[int, Found]:
    """Abbina i risultati alle partite (oggetti con id, player1, player2). Ritorna {match_id: Found}.

    Una partita viene abbinata solo se entrambi i giocatori combaciano e il risultato è uno solo:
    nel dubbio non si indovina, l'admin lo mette a mano.
    """
    found: dict[int, Found] = {}
    for m in matches:
        best, cands = 0, []
        for a, sa, sb, b, line in results:
            straight = min(same_player_score(m.player1, a), same_player_score(m.player2, b))
            swapped = min(same_player_score(m.player1, b), same_player_score(m.player2, a))
            if straight >= swapped:
                score, s1, s2 = straight, sa, sb
            else:
                score, s1, s2 = swapped, sb, sa
            if score == 0:
                continue
            if score > best:
                best, cands = score, [(s1, s2, line)]
            elif score == best and (s1, s2, line) not in cands:
                cands.append((s1, s2, line))
        if len({(s1, s2) for s1, s2, _ in cands}) == 1:
            s1, s2, line = cands[0]
            found[m.id] = Found(1 if s1 > s2 else 2, s1, s2, line)
    return found


def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "poll-darts-bot/1.0"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # noqa: S310 (URL fisso https)
        return json.loads(r.read().decode("utf-8"))


async def fetch_day(day: date) -> list[str]:
    """Testi strResult degli eventi PDC di quel giorno."""
    q = urllib.parse.urlencode({"d": day.isoformat(), "l": PDC_LEAGUE_ID})
    url = f"{BASE_URL}/{API_KEY}/eventsday.php?{q}"
    try:
        data = await asyncio.to_thread(_get_json, url)
    except Exception as e:  # rete, timeout, JSON non valido
        log.warning("TheSportsDB %s: %s", day, e)
        raise FetchError(str(e)) from e
    events = (data or {}).get("events") or []
    return [ev.get("strResult") or "" for ev in events if isinstance(ev, dict)]


async def find_results(matches, days: list[date]) -> dict[int, Found]:
    """Scarica i risultati dei giorni indicati e li abbina alle partite."""
    texts: list[str] = []
    errors = 0
    for day in dict.fromkeys(days):
        try:
            texts += await fetch_day(day)
        except FetchError:
            errors += 1
    if errors and errors == len(set(days)):
        raise FetchError("TheSportsDB non risponde")
    results = [r for t in texts for r in parse_results(t)]
    return match_results(matches, results)
