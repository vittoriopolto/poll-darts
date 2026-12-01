"""Calcolo dei punti della classifica.

Due regolamenti, scelti per evento (events.rules):

- "classico" (eventi fino alle PC Finals 2026): +1 per ogni vincitore indovinato,
  +WINNER_POINTS per il sondaggio "VINCE L'EVENTO".
- "giornate" (dal Mondiale 2026/27): +3 per ogni "chi vince", +1 per ogni domanda extra
  (+180, AVG più alto, chiusura più alta), +WINNER_POINTS per "VINCE L'EVENTO", più i bonus:
    🧙‍♂️ Sensitivo  +2 se indovini un vincitore votato da meno del 25% di chi ha votato quella partita
    🎯 9 Dart       +5 se in una giornata fai almeno N risposte giuste (N per giornata, di solito 9)

Le giornate fuori da un evento seguono il regolamento classico.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

RULES_CLASSIC = "classico"
RULES_DAYS = "giornate"
RULES = (RULES_CLASSIC, RULES_DAYS)

WIN_POINTS = 3          # "chi vince" col regolamento a giornate
EXTRA_POINTS = 1        # domanda extra (+180, AVG, chiusura)
SENSITIVO_POINTS = 2
SENSITIVO_SHARE = 0.25  # vincitore votato da meno del 25% dei votanti
NINE_DART_POINTS = 5
NINE_DART_DEFAULT = 9   # risposte giuste in una giornata per il bonus 9 Dart


@dataclass
class MatchInfo:
    id: int
    session_id: int
    winner: int | None      # None = da inserire, 0 = non disputata/annullata, 1..N = opzione giusta
    multi: bool = False     # sondaggio "VINCE L'EVENTO" (più opzioni)
    kind: str | None = None  # None = chi vince; altrimenti domanda extra ("180", "avg", "checkout")


@dataclass
class SessionInfo:
    id: int
    rules: str = RULES_CLASSIC
    nine_dart: int | None = None  # None = NINE_DART_DEFAULT
    complete: bool = False        # tutti i risultati inseriti: la giornata assegna le medaglie

    @property
    def nine_dart_target(self) -> int:
        return self.nine_dart or NINE_DART_DEFAULT


@dataclass
class Score:
    points: int = 0
    correct: int = 0      # risposte giuste
    answered: int = 0     # voti dati su domande con un risultato
    sensitivo: list[int] = field(default_factory=list)  # ID delle partite con bonus Sensitivo
    nine_dart: list[int] = field(default_factory=list)  # ID delle giornate con bonus 9 Dart
    by_session: dict[int, int] = field(default_factory=dict)  # punti per giornata
    medals: list[int] = field(default_factory=lambda: [0, 0, 0])  # 🥇🥈🥉 vinte nelle giornate concluse


def question_points(m: MatchInfo, rules: str, winner_points: int) -> int:
    if m.multi:
        return winner_points
    if rules == RULES_DAYS:
        return EXTRA_POINTS if m.kind else WIN_POINTS
    return 1


def compute(matches: list[MatchInfo], sessions: list[SessionInfo],
            votes: list[tuple[int, int, int]], winner_points: int) -> dict[int, Score]:
    """Punti per utente. votes = [(match_id, user_id, scelta)], tutti i voti delle partite in matches."""
    by_id = {m.id: m for m in matches}
    sess = {s.id: s for s in sessions}
    voters: dict[int, int] = defaultdict(int)       # match -> votanti
    pickers: dict[tuple[int, int], int] = defaultdict(int)  # (match, scelta) -> votanti
    for mid, _uid, choice in votes:
        voters[mid] += 1
        pickers[(mid, choice)] += 1

    scores: dict[int, Score] = defaultdict(Score)
    right_in_session: dict[tuple[int, int], int] = defaultdict(int)  # (utente, giornata) -> giuste
    for mid, uid, choice in votes:
        m = by_id.get(mid)
        if m is None:
            continue
        sc = scores[uid]
        if not m.winner or m.winner < 1:
            continue
        sc.answered += 1
        if choice != m.winner:
            continue
        s = sess.get(m.session_id) or SessionInfo(m.session_id)
        pts = question_points(m, s.rules, winner_points)
        sc.correct += 1
        right_in_session[(uid, m.session_id)] += 1
        if (s.rules == RULES_DAYS and not m.multi and not m.kind
                and pickers[(mid, choice)] < SENSITIVO_SHARE * voters[mid]):
            pts += SENSITIVO_POINTS
            sc.sensitivo.append(mid)
        sc.points += pts
        sc.by_session[m.session_id] = sc.by_session.get(m.session_id, 0) + pts

    for (uid, sid), right in right_in_session.items():
        s = sess.get(sid)
        if s and s.rules == RULES_DAYS and right >= s.nine_dart_target:
            sc = scores[uid]
            sc.points += NINE_DART_POINTS
            sc.nine_dart.append(sid)
            sc.by_session[sid] = sc.by_session.get(sid, 0) + NINE_DART_POINTS

    # Medaglie di giornata (solo regolamento a giornate, solo giornate con tutti i risultati):
    # i primi 3 punteggi diversi; a pari punti stessa medaglia. Chi ha 0 punti non prende niente.
    for s in sessions:
        if s.rules != RULES_DAYS or not s.complete:
            continue
        top = sorted({sc.by_session[s.id] for sc in scores.values() if sc.by_session.get(s.id, 0) > 0},
                     reverse=True)[:3]
        for sc in scores.values():
            p = sc.by_session.get(s.id, 0)
            if p > 0 and p in top:
                sc.medals[top.index(p)] += 1
    return dict(scores)
