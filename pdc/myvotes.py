"""/miei_voti: i voti dati da un utente in una giornata, con i punti presi su ogni partita.

    🗳 I miei voti – Mondiale
    📅 Giornata 9 – sab 19/12

    [ +3 ] <b>Littler</b> 3 vs 0 Kist
          [ +1 ] 💯 +180: <b>Littler</b>
    [ 0 ] <b>Wade</b> 1 vs 3 Woodhouse
    [ +5 🧙‍♂️ ] Clayton 2 vs 3 <b>Menzies</b>
    [ x ] <b>Humphries</b> vs Doets

    Totale giornata: 9 pt (3 giuste su 4)

[ x ] = risultato da inserire, [ 0 ] = voto sbagliato, [ 🚫 ] = annullata, [ – ] = non votata
(compare solo se hai votato una sua domanda extra). In grassetto il giocatore votato.
"""
from __future__ import annotations

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from . import scoring

GIORNI = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]
INDENT = "      "


def _name(player: str) -> str:
    """Nome senza la bandiera iniziale ('🏴 Gary Anderson' -> 'Gary Anderson'), per righe corte."""
    tok, _, rest = player.strip().partition(" ")
    if rest and not any(ch.isalnum() for ch in tok):
        return rest.strip()
    return player.strip()


def match_points(m, choice: int, rules: str, score: scoring.Score | None, winner_points: int) -> int:
    """Punti presi con quel voto (0 se sbagliato). m ha winner >= 1."""
    if choice != m.winner:
        return 0
    info = scoring.MatchInfo(m.id, m.session_id, m.winner, bool(m.options) and not m.kind, m.kind)
    pts = scoring.question_points(info, rules, winner_points)
    if score and m.id in score.sensitivo:
        pts += scoring.SENSITIVO_POINTS
    return pts


def _tag(m, choice: int | None, rules: str, score: scoring.Score | None, winner_points: int) -> str:
    if choice is None:
        return "[ – ]"
    if m.winner is None:
        return "[ x ]"
    if m.winner == 0:
        return "[ 🚫 ]"
    pts = match_points(m, choice, rules, score, winner_points)
    if not pts:
        return "[ 0 ]"
    wizard = " 🧙‍♂️" if score and m.id in score.sensitivo else ""
    return f"[ +{pts}{wizard} ]"


def _body(m, choice: int | None) -> str:
    """Testo della riga, con in grassetto l'opzione votata."""
    def opt(n: int) -> str:
        return escape(_name(m.option_name(n)))

    if m.kind:
        return f"{m.extra_title()}: <b>{opt(choice)}</b>" if choice else m.extra_title()
    if m.options:
        label = "🏆 Vince l'evento"
        return f"{label}: <b>{opt(choice)}</b>" if choice else label
    n1, n2 = opt(1), opt(2)
    if choice == 1:
        n1 = f"<b>{n1}</b>"
    elif choice == 2:
        n2 = f"<b>{n2}</b>"
    if m.winner in (1, 2) and m.score1 is not None and m.score2 is not None:
        return f"{n1} {m.score1} vs {m.score2} {n2}"
    return f"{n1} vs {n2}"


def text(event_name: str | None, session, matches: list, votes: dict[int, int], rules: str,
         score: scoring.Score | None, tz: ZoneInfo, winner_points: int) -> str:
    """Messaggio di /miei_voti per una giornata (HTML). votes = id partita -> scelta dell'utente."""
    voted_parents = {m.parent_id for m in matches if m.kind and m.id in votes}
    lines = []
    for m in matches:
        choice = votes.get(m.id)
        if choice is None and not (not m.kind and m.id in voted_parents):
            continue  # non votata (la partita resta solo se hai votato una sua domanda extra)
        line = f"{_tag(m, choice, rules, score, winner_points)} {_body(m, choice)}"
        lines.append(INDENT + line if m.kind else line)

    d: datetime = session.starts_at.astimezone(tz)
    head = "🗳 <b>I miei voti" + (f" – {escape(event_name)}" if event_name else "") + "</b>"
    out = [head, f"📅 <b>{escape(session.name)} – {GIORNI[d.weekday()]} {d:%d/%m}</b>", ""]
    out += lines or ["Nessun voto in questa giornata."]

    total = score.by_session.get(session.id, 0) if score else 0
    with_result = [m for m in matches if m.id in votes and m.winner]
    right = sum(1 for m in with_result if votes[m.id] == m.winner)
    out.append("")
    if with_result:
        out.append(f"<b>Totale giornata: {total} pt</b> ({right} giuste su {len(with_result)})")
    else:
        out.append("<b>Totale giornata: 0 pt</b> (nessun risultato ancora)")
    if score and session.id in score.nine_dart:
        out.append(f"🎯 9 Dart +{scoring.NINE_DART_POINTS}")
    return "\n".join(out)
