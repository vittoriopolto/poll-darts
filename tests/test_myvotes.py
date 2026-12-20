from datetime import datetime, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from pdc import myvotes, scoring
from pdc.db import Match

TZ = ZoneInfo("Europe/Rome")
S = NS(id=9, name="Giornata 9", starts_at=datetime(2026, 12, 19, 13, 0, tzinfo=timezone.utc))


def M(id, p1, p2, winner=None, s1=None, s2=None, kind=None, parent=None, options=None):
    return Match(id, 9, id, p1, p2, None, None, winner, s1, s2, options, kind, parent)


MATCHES = [
    M(1, "🏴 Littler", "Kist", 1, 3, 0),
    M(10, "", "", 1, kind="180", parent=1, options=["Littler", "Kist", "Pareggio"]),
    M(2, "Wade", "Woodhouse", 2, 1, 3),
    M(3, "Clayton", "Menzies", 2, 2, 3),
    M(11, "", "", 2, kind="avg", parent=3, options=["Clayton", "Menzies"]),
    M(4, "Humphries", "Doets"),
    M(5, "Price", "Searle", 0),
    M(6, "Aspinall", "Smith"),
    M(12, "", "", None, kind="checkout", parent=6, options=["Aspinall", "Smith", "Pareggio"]),
    M(7, "Van Gerwen", "Cross"),  # non votata: non compare
]
VOTES = {1: 1, 10: 1, 2: 1, 3: 2, 11: 1, 4: 1, 5: 2, 12: 3}


def test_testo_giornate():
    sc = scoring.Score(sensitivo=[3], by_session={9: 9})
    t = myvotes.text("Mondiale", S, MATCHES, VOTES, scoring.RULES_DAYS, sc, TZ, 2)
    lines = t.split("\n")
    assert lines[0] == "🗳 <b>I miei voti – Mondiale</b>"
    assert lines[1] == "📅 <b>Giornata 9 – sab 19/12</b>"
    assert "[ +3 ] <b>Littler</b> 3 vs 0 Kist" in lines
    assert "      [ +1 ] 💯 +180: <b>Littler</b>" in lines
    assert "[ 0 ] <b>Wade</b> 1 vs 3 Woodhouse" in lines
    assert "[ +5 🧙‍♂️ ] Clayton 2 vs 3 <b>Menzies</b>" in lines
    assert "      [ 0 ] 📈 AVG + alto: <b>Clayton</b>" in lines
    assert "[ x ] <b>Humphries</b> vs Doets" in lines
    assert "[ 🚫 ] Price vs <b>Searle</b>" in lines
    assert "[ – ] Aspinall vs Smith" in lines  # resta solo per la sua extra votata
    assert "      [ x ] 🔝 Chiusura + alta: <b>Pareggio</b>" in lines
    assert "Cross" not in t
    assert "<b>Totale giornata: 9 pt</b> (3 giuste su 5)" in lines
    assert "9 Dart" not in t


def test_classico_e_nine_dart():
    sc = scoring.Score(nine_dart=[9], by_session={9: 7})
    t = myvotes.text(None, S, MATCHES[:2], {1: 1, 10: 2}, scoring.RULES_CLASSIC, sc, TZ, 2)
    assert t.startswith("🗳 <b>I miei voti</b>")
    assert "[ +1 ] <b>Littler</b> 3 vs 0 Kist" in t
    assert "🎯 9 Dart +5" in t


def test_senza_risultati():
    t = myvotes.text("X", S, [M(4, "A", "B")], {4: 2}, scoring.RULES_DAYS, None, TZ, 2)
    assert "[ x ] A vs <b>B</b>" in t
    assert "(nessun risultato ancora)" in t
