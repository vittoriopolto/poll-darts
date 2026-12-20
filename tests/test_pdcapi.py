import asyncio
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace as NS

from pdc import pdcapi

DATA = Path(__file__).parent / "data"  # risposte vere del sito PDC (Mondiale 2026/27), accorciate


def load(name):
    return json.loads((DATA / name).read_text())


def M(i, p1, p2):
    return NS(id=i, player1=p1, player2=p2)


def test_parse_tournament_only_finished():
    fx = pdcapi.parse_tournament(load("pdc_torneo.json"))
    assert {f.line for f in fx} == {"Luke Littler 3-0 Christian Kist", "Niels Zonneveld 3-0 Gary Mawson",
                                    "Cor Dekker 3-1 Ian White"}
    assert all(f.id.isdigit() for f in fx)


def test_parse_stats():
    st = pdcapi.parse_stats(load("pdc_timeline_518554.json"))
    assert st.avg == (97.73, 86.42) and st.n180 == (7, 2) and st.checkout == (106, 85)
    assert pdcapi.parse_stats(load("pdc_timeline_518578.json")) is None  # non ancora pubblicate


def test_match_fixtures_swapped_order():
    fx = pdcapi.parse_tournament(load("pdc_torneo.json"))
    got = pdcapi.match_fixtures([M(1, "🇬🇧 Mawson G.", "🇳🇱 Niels Zonneveld"), M(2, "🏴 Luke Littler", "Kist"),
                                 M(3, "Gerwyn Price", "Kist")], fx)
    f, found, swapped = got[1]
    assert f.id == "518554" and swapped and (found.winner, found.score1, found.score2) == (2, 0, 3)
    assert not got[2][2] and got[2][1].winner == 1
    assert 3 not in got


def test_extra_answer():
    st = pdcapi.Stats(avg=(97.73, 86.42), n180=(7, 2), checkout=(85, 85))
    assert pdcapi.extra_answer("180", st, False, True) == 1
    assert pdcapi.extra_answer("180", st, True, True) == 2  # giocatori invertiti nel bot
    assert pdcapi.extra_answer("avg", st, True, False) == 2
    assert pdcapi.extra_answer("checkout", st, False, True) == 3  # pari = Pareggio
    st2 = pdcapi.Stats(avg=(90.0, 90.0), n180=(1, 1), checkout=(1, 2))
    assert pdcapi.extra_answer("avg", st2, False, False) is None  # niente pareggio per l'AVG


def test_tournaments_on(monkeypatch):
    urls = []

    async def fake(url):
        urls.append(url)
        return {"data": [{"id": "10873", "attributes": {"startDate": "2026-12-11", "endDate": "2027-01-03"}},
                         {"id": "10959", "attributes": {"startDate": "2027-01-04", "endDate": "2027-01-10"}}]}
    monkeypatch.setattr(pdcapi, "_fetch", fake)
    assert asyncio.run(pdcapi.tournaments_on([date(2026, 12, 20)])) == ["10873"]
    assert "from=2026-12-20" in urls[0]
