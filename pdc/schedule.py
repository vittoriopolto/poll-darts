"""Calendario di un torneo dal sito PDC: giornate da creare con l'orario di ogni partita e date del tabellone.

È lo stesso indirizzo dei risultati (pdcapi.TOURNAMENTS_URL). Gli orari PDC sono in UTC e a partita iniziata
diventano l'ora vera di inizio. Finché l'ordine di gioco non è uscito, la PDC dà a tutte le partite di un turno lo
stesso giorno e la stessa ora: quell'ora (e a volte anche il giorno) è provvisoria, vedi Slot.timed. In quel caso i
giorni del turno si leggono dal programma scritto nella pagina del torneo ("Wednesday December 30 … Round Four x3").
"""
from __future__ import annotations

import logging
import re
import urllib.parse
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from html import unescape
from zoneinfo import ZoneInfo

from . import live, pdcapi
from .bracket import round_names
from .livescore import same_player_score

log = logging.getLogger(__name__)

PAGES_URL = "https://pages.cms.web.gc.pdcservices.co.uk/v2/"
DAYS = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]
MONTHS = ["GEN", "FEB", "MAR", "APR", "MAG", "GIU", "LUG", "AGO", "SET", "OTT", "NOV", "DIC"]


@dataclass(frozen=True)
class Slot:
    """Una partita del calendario."""
    round: int      # 0 = primo turno
    size: int       # partite del turno (il tabellone si abbina da qui)
    round_name: str  # "3° Turno", "Ottavi"
    player1: str    # "🇳🇱 Kevin Doets", "" se non si sa ancora
    player2: str
    at: datetime    # UTC
    timed: bool     # False = ora provvisoria (ordine di gioco non ancora uscito)
    to_play: bool   # non ancora iniziata per la PDC
    span: tuple[date, date] | None = None  # se l'ora è provvisoria: primo e ultimo giorno del turno dal programma

    @property
    def known(self) -> bool:
        return bool(self.player1 and self.player2)

    @property
    def ready(self) -> bool:
        """Si può mettere in una giornata: giocatori e orario definitivi."""
        return self.known and self.timed and self.to_play


def _player(p: dict | None) -> str:
    name = pdcapi._name(p)
    return f"{live.flag((p or {}).get('countryCode'))} {name}".strip() if name else ""


def _start(f: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(f"{f['startDate']}T{f['startTime'][:8]}").replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return None


def parse_schedule(data: dict) -> list[Slot]:
    """Tutte le partite del torneo in ordine di orario."""
    stages = [st.get("fixtures") or [] for st in
              ((data or {}).get("data") or {}).get("attributes", {}).get("stages") or []]
    stages = sorted((st for st in stages if st), key=len, reverse=True)
    out = []
    for r, (fixtures, name) in enumerate(zip(stages, round_names(len(stages)))):
        starts = [_start(f) for f in fixtures]
        for f, at in zip(fixtures, starts):
            if at is not None:
                out.append(Slot(r, len(fixtures), name.title(), _player(f.get("participant1")),
                                _player(f.get("participant2")), at, starts.count(at) == 1,
                                f.get("status") == "Fixture"))
    return sorted(out, key=lambda s: s.at)


_EN_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_EN_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
              "november", "december"]
_DAY_LINE = re.compile(rf"\b({'|'.join(_EN_DAYS)}) ({'|'.join(_EN_MONTHS)}) (\d{{1,2}})\b")
_ORDINALS = [("one", "first"), ("two", "second"), ("three", "third"), ("four", "fourth"), ("five", "fifth")]
_LAST_ROUNDS = ["final", "semi-finals?", "quarter-finals?"]  # dalla fine


def _strings(x) -> list[str]:
    if isinstance(x, str):
        return [x]
    return [s for v in (x.values() if isinstance(x, dict) else x if isinstance(x, list) else ()) for s in _strings(v)]


def parse_program(page: dict, start: date, end: date, rounds: int) -> dict[int, tuple[date, date]]:
    """Primo e ultimo giorno di ogni turno (0 = primo) dal programma nella pagina del torneo.

    Nella pagina ci può essere anche il programma dell'anno prima: vale solo un giorno della settimana giusto."""
    patterns = {rounds - 1 - i: p for i, p in enumerate(_LAST_ROUNDS)}
    patterns |= {i: f"round {n}|{o} round" for i, (n, o) in enumerate(_ORDINALS) if i < rounds - 3}
    out: dict[int, tuple[date, date]] = {}
    for text in _strings(page):
        day = None
        for line in re.split(r"<br\s*/?>|</p>|\n", text):
            line = unescape(re.sub(r"<[^>]+>", "", line)).lower().strip()
            m = _DAY_LINE.search(line)
            if m:
                day = None
                for year in {start.year, end.year}:
                    try:
                        d = date(year, _EN_MONTHS.index(m[2]) + 1, int(m[3]))
                    except ValueError:
                        continue
                    if start <= d <= end and d.weekday() == _EN_DAYS.index(m[1]):
                        day = d
                continue
            # "Round Three x1, Round Four x2", "3x Fourth Round": tutta la riga, così non si prendono i turni delle
            # sezioni sotto il programma ("Round Four - Best of Seven Sets", montepremi)
            for part in line.split(",") if day else ():
                name = re.sub(r"^\d+ ?x | x ?\d+$", "", re.sub(r" - tbc$", "", part.strip()))
                for r, p in patterns.items():
                    if re.fullmatch(p, name):
                        a, b = out.get(r, (day, day))
                        out[r] = (min(a, day), max(b, day))
    return out


async def fetch(tournament: str | None = None) -> list[Slot]:
    data = await pdcapi._fetch(f"{pdcapi.TOURNAMENTS_URL}/{tournament or live.TOURNAMENT}")
    slots = parse_schedule(data)
    if all(s.timed for s in slots):
        return slots
    try:
        info = data["data"]["attributes"]
        path = urllib.parse.urlencode({"fullPath": info["informationPage"].strip("/")})
        spans = parse_program(await pdcapi._fetch(f"{PAGES_URL}?{path}"), date.fromisoformat(info["startDate"]),
                              date.fromisoformat(info["endDate"]), max(s.round for s in slots) + 1)
    except (pdcapi.FetchError, KeyError, TypeError, ValueError, AttributeError) as e:
        log.warning("programma PDC non leggibile: %s", e)  # restano i giorni del calendario
        return slots
    return [s if s.timed else replace(s, span=spans.get(s.round)) for s in slots]


def play_day(at: datetime, tz: ZoneInfo) -> date:
    """Giorno di gioco: una partita che inizia dopo mezzanotte fa ancora parte della sera prima."""
    return (at.astimezone(tz) - timedelta(hours=5)).date()


def day_numbers(slots: list[Slot], tz: ZoneInfo) -> dict[date, int]:
    """Numero di giornata di ogni giorno di gioco del torneo (Mondiale: 11/12 = 1, 27/12 = 14)."""
    return {d: n for n, d in enumerate(sorted({play_day(s.at, tz) for s in slots}), start=1)}


def day_title(slots: list[Slot], day: date, number: int) -> str:
    """'3° Turno · Giornata 14 · Domenica 27/12' (due turni nello stesso giorno: '3° Turno + Ottavi')."""
    rounds = " + ".join(dict.fromkeys(s.round_name for s in sorted(slots, key=lambda s: s.round)))
    return f"{rounds} · Giornata {number} · {DAYS[day.weekday()]} {day:%d/%m}"


def pair_score(a1: str, a2: str, b1: str, b2: str) -> int:
    """Quanto due partite sono la stessa (0 = no), anche con i giocatori invertiti."""
    return max(min(same_player_score(a1, b1), same_player_score(a2, b2)),
               min(same_player_score(a1, b2), same_player_score(a2, b1)))


def find_slot(p1: str, p2: str, slots: list[Slot]) -> Slot | None:
    """La partita del calendario tra questi due giocatori."""
    best, found = 0, None
    for s in slots:
        score = pair_score(p1, p2, s.player1, s.player2) if s.known else 0
        if score > best:
            best, found = score, s
    return found


def _range(slots: list[Slot], next_day: date | None, tz: ZoneInfo) -> str:
    days = [d for s in slots for d in (s.span or (play_day(s.at, tz),))]
    a, b = min(days), max(days)
    if len(slots) == 1 and slots[0].timed:  # finale
        return f"{a.day} {MONTHS[a.month - 1]} · {slots[0].at.astimezone(tz):%H:%M}"
    if a == b:
        # Tutto il turno sullo stesso giorno ma senza orari, e il turno dopo è lontano: probabilmente durerà di più.
        open_end = not all(s.timed or s.span for s in slots) and next_day is not None and next_day - a > timedelta(days=1)
        return ("DAL " if open_end else "") + f"{a.day} {MONTHS[a.month - 1]}"
    if a.month == b.month:
        return f"{a.day}-{b.day} {MONTHS[a.month - 1]}"
    return f"{a.day} {MONTHS[a.month - 1]} - {b.day} {MONTHS[b.month - 1]}"


def set_bracket_dates(rounds: list, slots: list[Slot], tz: ZoneInfo) -> list[str]:
    """Scrive data e ora (BMatch.when) sulle partite da giocare e ritorna le date di ogni turno ('27-29 DIC').

    [] se il calendario è di un altro torneo: almeno metà delle partite del 1° turno devono combaciare."""
    by_round = [[s for s in slots if s.size == len(r)] for r in rounds]
    first = [m for m in rounds[0] if m.p1 and m.p2]
    if not all(by_round) or 2 * sum(find_slot(m.p1.name, m.p2.name, by_round[0]) is not None for m in first) < len(first):
        return []
    for ms, ss in zip(rounds, by_round):
        for m in ms:
            if m.winner is None and m.p1 and m.p2 and (s := find_slot(m.p1.name, m.p2.name, ss)):
                at = s.at.astimezone(tz)
                if s.timed or not s.span or s.span[0] == s.span[1]:  # giorno ancora incerto: niente data
                    m.when = f"{DAYS[at.weekday()][:3]} {at.day}/{at.month}" + (f" · {at:%H:%M}" if s.timed else "")
    starts = [min(play_day(s.at, tz) for s in ss) for ss in by_round] + [None]
    return [_range(ss, starts[i + 1], tz) for i, ss in enumerate(by_round)]
