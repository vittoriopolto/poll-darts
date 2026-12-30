from types import SimpleNamespace as NS

import pytest

from pdc import bracket, images
from pdc.parsing import ParseError


def test_parse_player():
    p = bracket.parse_player("1 Wessel Nijman NED")
    assert (p.seed, p.name, p.nat) == (1, "Wessel Nijman", "NED")
    p = bracket.parse_player("(12) 🇮🇪 William O'Connor")
    assert (p.seed, p.name, p.nat) == (12, "William O'Connor", "IRL")
    p = bracket.parse_player("🏴󠁧󠁢󠁳󠁣󠁴󠁿 Gary Anderson")
    assert (p.seed, p.name, p.nat) == (None, "Gary Anderson", "SCO")
    p = bracket.parse_player("Nijman")
    assert (p.seed, p.name, p.nat) == (None, "Nijman", None)
    p = bracket.parse_player("Jeffrey de Graaf SWE")
    assert p.name == "Jeffrey de Graaf" and p.nat == "SWE"


def test_parse_draw_errors():
    with pytest.raises(ParseError):
        bracket.parse_draw("A - B\nC - D\nE - F")
    with pytest.raises(ParseError):
        bracket.parse_draw("solo una riga senza separatore")
    title, players = bracket.parse_draw("Titolo: Test\n1) A - B\n2) C - D")
    assert title == "Test" and [p.name for p in players] == ["A", "B", "C", "D"]


def test_build_rounds_and_image():
    _, players = bracket.parse_draw("Ross Smith - Michael Smith\nNijman - Coates\nClemens - Chisnall\nManby - Schindler")
    ms = [NS(player1="Smith M.", player2="Smith R.", winner=1, score1=6, score2=3),
          NS(player1="🇳🇱 Nijman", player2="Coates", winner=1, score1=6, score2=2),
          NS(player1="Schindler", player2="Manby", winner=1, score1=6, score2=4),
          NS(player1="Nijman", player2="Michael Smith", winner=2, score1=1, score2=6),
          NS(player1="Clemens", player2="Chisnall", winner=None, score1=None, score2=None)]
    rounds = bracket.build_rounds(players, ms)
    r1 = rounds[0]
    assert (r1[0].winner, r1[0].s1, r1[0].s2) == (2, 3, 6)       # invertito: vince Michael Smith
    assert (r1[1].winner, r1[2].winner, r1[3].winner) == (1, None, 2)
    assert rounds[1][0].p1.name == "Michael Smith" and rounds[1][0].winner == 1
    assert rounds[1][1].p1 is None and rounds[1][1].p2.name == "Schindler"
    assert bracket.progress(rounds) == (4, 7)
    assert bracket.round_names(6) == ["1° TURNO", "2° TURNO", "OTTAVI", "QUARTI", "SEMIFINALI", "FINALE"]
    png = images.bracket_image("Players Championship Finals", "TABELLONE", rounds, bracket.round_names(3), "x")
    assert png[:8] == b"\x89PNG\r\n\x1a\n"


def test_special_letters_match():
    _, players = bracket.parse_draw("Sebastian Białecki POL - Gerwyn Price WAL\nA - B")
    ms = [NS(player1="🇵🇱 Bialecki", player2="Price", winner=1, score1=6, score2=4)]
    rounds = bracket.build_rounds(players, ms)
    assert (rounds[0][0].winner, rounds[0][0].s1) == (1, 6)


def test_world_championship_128_players():
    """Mondiale: 64 partite del 1° turno (128 giocatori), nomi invertiti e bandiere nel nome, tema verde/giallo."""
    lines = ["Titolo: Mondiale"]
    for i in range(64):
        lines.append(f"{i + 1} Giocatore{i}a Alfa TUR - Giocatore{i}b Beta MAC")
    title, players = bracket.parse_draw("\n".join(lines))
    assert title == "Mondiale" and len(players) == 128
    ms = [NS(player1="Alfa Giocatore0a", player2="🇲🇴 Giocatore0b Beta", winner=1, score1=3, score2=1)]
    rounds = bracket.build_rounds(players, ms)
    assert len(rounds) == 7 and rounds[0][0].winner == 1
    assert bracket.round_names(7)[:4] == ["1° TURNO", "2° TURNO", "3° TURNO", "OTTAVI"]
    assert bracket.parse_player("🇹🇷 Kaya Baysal").nat == "TUR"
    images.set_theme("mondiale")
    try:
        png = images.bracket_image(title, "TABELLONE", rounds, bracket.round_names(7))
    finally:
        images.set_theme("classico")
    assert png[:4] == b"\x89PNG"


def test_light_start():
    """LIGHT: dal turno in corso, ma sempre almeno 8 partite per lato."""
    _, players = bracket.parse_draw("\n".join(f"Tizio{i:02d}a - Tizio{i:02d}b" for i in range(64)))
    ms = []

    def play_round(r, skip=0):
        for bm in bracket.build_rounds(players, ms)[r][skip:]:
            ms.append(NS(player1=bm.p1.name, player2=bm.p2.name, winner=1, score1=3, score2=0))

    def start():
        return bracket.light_start(bracket.build_rounds(players, ms))
    assert start() == 0                      # 1° turno da giocare
    play_round(0, skip=1)
    assert start() == 0                      # manca ancora una partita
    ms.append(NS(player1="Tizio00a", player2="Tizio00b", winner=1, score1=3, score2=0))
    assert start() == 1                      # si gioca il 2° turno: il 1° sparisce
    for r in range(1, 7):
        play_round(r)
        assert start() == 2                  # dal 3° turno alla finale: 8 partite per lato
    rounds = bracket.build_rounds(players, ms)
    assert bracket.current_round(rounds) == 6 and len(rounds[2]) == 16
    png = images.bracket_image("Mondiale", "TABELLONE", rounds[2:], bracket.round_names(7)[2:], light=True)
    assert png[:4] == b"\x89PNG"


def test_light_start_missing_old_result_and_small_draw():
    _, players = bracket.parse_draw("\n".join(f"Tizio{i:02d}a - Tizio{i:02d}b" for i in range(32)))
    rounds = bracket.build_rounds(players, [])
    for bm in rounds[0][1:]:
        bm.winner = 1
    rounds[1][5].winner = 1                  # il 2° turno è già iniziato: un risultato mancante non lo blocca
    assert bracket.current_round(rounds) == 1 and bracket.light_start(rounds) == 1
    small = bracket.build_rounds(players[:16], [])
    small[0][0].winner = 1
    assert bracket.light_start(small) == 0   # 4 partite per lato: sempre tutto


def test_same_surname_does_not_reuse_old_result():
    """Mondiale 2026/27: Anderson-Michael Smith del 2° turno non vale come Anderson-Ross Smith dei quarti."""
    _, players = bracket.parse_draw("Gary Anderson - Jurjen van der Velde\nMichael Smith - Brody Klinge\n"
                                    "Ross Smith - Rob Owen\nDave Chisnall - Lisa Ashton")
    ms = [NS(player1="Gary Anderson", player2="Jurjen van der Velde", winner=1, score1=3, score2=0),
          NS(player1="Michael Smith", player2="Brody Klinge", winner=1, score1=3, score2=0),
          NS(player1="Ross Smith", player2="Rob Owen", winner=1, score1=3, score2=0),
          NS(player1="David Chisnall", player2="Lisa Ashton", winner=1, score1=3, score2=0),
          NS(player1="Gary Anderson", player2="Michael Smith", winner=1, score1=3, score2=0),
          NS(player1="Ross Smith", player2="Dave Chisnall", winner=1, score1=3, score2=1)]
    final = bracket.build_rounds(players, ms)[-1][0]
    assert (final.p1.name, final.p2.name, final.winner) == ("Gary Anderson", "Ross Smith", None)
