"""Calendario di un torneo dal sito PDC: giornate da creare con l'orario di ogni partita e date del tabellone.

È lo stesso indirizzo dei risultati (pdcapi.TOURNAMENTS_URL). Gli orari PDC sono in UTC e a partita iniziata
diventano l'ora vera di inizio. Finché l'ordine di gioco non è uscito, la PDC dà a tutte le partite di un turno lo
stesso giorno e la stessa ora: quell'ora (e a volte anche il giorno) è provvisoria, vedi Slot.timed.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import live, pdcapi
from .bracket import round_names
from .livescore import name_score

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


async def fetch(tournament: str | None = None) -> list[Slot]:
    return parse_schedule(await pdcapi._fetch(f"{pdcapi.TOURNAMENTS_URL}/{tournament or live.TOURNAMENT}"))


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
    return max(min(name_score(a1, b1), name_score(a2, b2)), min(name_score(a1, b2), name_score(a2, b1)))


def find_slot(p1: str, p2: str, slots: list[Slot]) -> Slot | None:
    """La partita del calendario tra questi due giocatori."""
    best, found = 0, None
    for s in slots:
        score = pair_score(p1, p2, s.player1, s.player2) if s.known else 0
        if score > best:
            best, found = score, s
    return found


def _range(slots: list[Slot], next_day: date | None, tz: ZoneInfo) -> str:
    days = [play_day(s.at, tz) for s in slots]
    a, b = min(days), max(days)
    if len(slots) == 1 and slots[0].timed:  # finale
        return f"{a.day} {MONTHS[a.month - 1]} · {slots[0].at.astimezone(tz):%H:%M}"
    if a == b:
        # Tutto il turno sullo stesso giorno ma senza orari, e il turno dopo è lontano: probabilmente durerà di più.
        open_end = not all(s.timed for s in slots) and next_day is not None and next_day - a > timedelta(days=1)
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
                m.when = f"{DAYS[at.weekday()][:3]} {at.day}/{at.month}" + (f" · {at:%H:%M}" if s.timed else "")
    starts = [min(play_day(s.at, tz) for s in ss) for ss in by_round] + [None]
    return [_range(ss, starts[i + 1], tz) for i, ss in enumerate(by_round)]
