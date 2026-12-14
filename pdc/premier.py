"""Pick your Premier League: ognuno sceglie i 10 giocatori che secondo lui andranno in Premier League.

Qui ci sono solo i dati (primi 60 dell'Order of Merit) e i testi/tasti; i comandi sono in handlers.py.
"""
from __future__ import annotations

from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from . import photos

MAX_PICKS = 10
START = "pyp"  # deep link t.me/<bot>?start=pyp
BUTTON = "🎯 Fai le tue scelte"
COLS = 3

# PDC Order of Merit al 29/11/2026 (Wikipedia), primi 60 (+ EXTRA sotto): (posizione, nome). Pari merito al 38° posto.
RANKING: list[tuple[int, str]] = [
    (1, "Luke Littler"), (2, "Gian van Veen"), (3, "Gerwyn Price"), (4, "Luke Humphries"),
    (5, "Jonny Clayton"), (6, "Michael van Gerwen"), (7, "Ross Smith"), (8, "James Wade"),
    (9, "Nathan Aspinall"), (10, "Stephen Bunting"), (11, "Wessel Nijman"), (12, "Martin Schindler"),
    (13, "Josh Rock"), (14, "Ryan Searle"), (15, "Danny Noppert"), (16, "Chris Dobey"),
    (17, "Kevin Doets"), (18, "Gary Anderson"), (19, "Luke Woodhouse"), (20, "Jermaine Wattimena"),
    (21, "Krzysztof Ratajski"), (22, "Damon Heta"), (23, "Dirk van Duijvenbode"), (24, "Rob Cross"),
    (25, "Cameron Menzies"), (26, "Niels Zonneveld"), (27, "Ryan Joyce"), (28, "Andrew Gilding"),
    (29, "William O'Connor"), (30, "Niko Springer"), (31, "Daryl Gurney"), (32, "Joe Cullen"),
    (33, "Dave Chisnall"), (34, "Ricardo Pietreczko"), (35, "Mike De Decker"), (36, "Peter Wright"),
    (37, "Michael Smith"), (38, "Karel Sedláček"), (38, "Justin Hood"), (40, "Jeffrey de Graaf"),
    (41, "Sebastian Białecki"), (42, "Callan Rydz"), (43, "Gabriel Clemens"), (44, "Kim Huybrechts"),
    (45, "James Hurrell"), (46, "Ricky Evans"), (47, "Brendan Dolan"), (48, "Mickey Mansell"),
    (49, "Madars Razma"), (50, "Raymond van Barneveld"), (51, "Scott Williams"), (52, "Bradley Brooks"),
    (53, "Mensur Suljović"), (54, "Keane Barry"), (55, "Connor Scutt"), (56, "Alan Soutar"),
    (57, "Richard Veenstra"), (58, "Ritchie Edhouse"), (59, "Ian White"), (60, "Robert Owen"),
]
# Fuori dai primi 60 ma tra le opzioni (chiesti da Vittorio): in ordine ranking stanno in fondo, senza numero.
EXTRA: list[str] = ["Beau Greaves"]
NAMES = [n for _, n in RANKING] + EXTRA
RANK = {n: r for r, n in RANKING} | {n: 900 + i for i, n in enumerate(EXTRA)}

CAPTION = ("🏆 <b>PICK YOUR PREMIER LEAGUE</b>\n\n"
           f"Scegli i tuoi {MAX_PICKS} favoriti e pronostica chi andrà in Premier League.\n"
           "👇 Tocca il tasto: le scelte si fanno in privato con il bot.")


def _key(name: str) -> str:
    return photos.name_key(name)


KEYS = {_key(n): n for n in NAMES}


def surname(name: str) -> str:
    first, _, rest = name.partition(" ")
    return rest or first


def label(name: str) -> str:
    """Cognome; con cognomi uguali anche l'iniziale ('R. Smith')."""
    last = surname(name)
    if sum(1 for n in NAMES if surname(n) == last) > 1:
        return f"{name[0]}. {last}"
    return last


def ordered(sort: str) -> list[str]:
    """'r' = ordine del ranking, 'a' = alfabetico per cognome."""
    if sort == "a":
        return sorted(NAMES, key=lambda n: (_key(surname(n)), _key(n)))
    return list(NAMES)


def picker_text(picks: list[str], closed: bool = False) -> str:
    lines = ["🎯 <b>Fai le tue scelte</b>",
             f"Scegli i {MAX_PICKS} giocatori che secondo te andranno in Premier League.",
             "",
             f"Giocatori selezionati: <b>{len(picks)}/{MAX_PICKS}</b>"]
    if picks:
        lines.append("✅ " + ", ".join(escape(label(n)) for n in sorted(picks, key=lambda n: RANK.get(n, 999))))
    if closed:
        lines += ["", "🔒 Le scelte sono chiuse: non si possono più cambiare."]
    elif len(picks) >= MAX_PICKS:
        lines += ["", "👍 Hai scelto tutti e 10. Per cambiarne uno, toglilo e scegline un altro."]
    else:
        lines += ["", "Tocca un giocatore per sceglierlo, toccalo di nuovo per toglierlo."]
    return "\n".join(lines)


def picker_kb(picks: list[str], sort: str) -> InlineKeyboardMarkup:
    chosen = set(picks)
    btns = []
    for n in ordered(sort):
        txt = (f"{RANK[n]}. " if sort == "r" and n not in EXTRA else "") + label(n)
        btns.append(InlineKeyboardButton(("✅ " if n in chosen else "") + txt,
                                         callback_data=f"pyp:t:{_key(n)[:40]}:{sort}"))
    rows = [btns[i:i + COLS] for i in range(0, len(btns), COLS)]
    rows.append([InlineKeyboardButton(("• " if sort == "r" else "") + "🔢 Ordina per ranking", callback_data="pyp:o:r"),
                 InlineKeyboardButton(("• " if sort == "a" else "") + "🔤 Ordina alfabetico", callback_data="pyp:o:a")])
    return InlineKeyboardMarkup(rows)


def board_text(voters: int, counts: list[tuple[str, int]], closed: bool = False) -> str:
    """Messaggio nel topic che si aggiorna: votanti e giocatori più scelti (pari voti = stessa posizione)."""
    lines = ["🏆 <b>PICK YOUR PREMIER LEAGUE</b>",
             f"👥 Votanti: <b>{voters}</b>"]
    if closed:
        lines.append("🔒 Scelte chiuse")
    lines.append("")
    if not counts:
        lines.append("Ancora nessuna scelta: tocca il tasto e scegli i tuoi 10!")
        return "\n".join(lines)
    lines.append("<b>Scelte</b>")
    counts = sorted(counts, key=lambda c: (-c[1], RANK.get(c[0], 999)))
    pos, prev = 0, None
    for i, (name, n) in enumerate(counts, 1):
        if n != prev:
            pos, prev = i, n
        lines.append(f"{pos}) {escape(name)}: <b>{n}</b> " + ("voto" if n == 1 else "voti"))
    return "\n".join(lines)


__all__ = ["MAX_PICKS", "START", "BUTTON", "CAPTION", "RANKING", "NAMES", "KEYS", "label", "ordered",
           "picker_text", "picker_kb", "board_text"]
