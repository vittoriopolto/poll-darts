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
    assert all(f.id.isdigit() and f.tournament == "10873" for f in fx)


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


def test_firestore_stats_by_name():
    data = load("pdc_firestore_518635.json")  # Soutar 1-5 Joyce, 1/1/2027: timeline PDC vuota, stats solo qui
    fx = pdcapi.Fixture("518635", "Alan Soutar", "Ryan Joyce", 1, 5, "10873")
    st = pdcapi.parse_firestore_stats(data, fx)
    assert st.avg == (91.67, 95.55) and st.n180 == (2, 8) and st.checkout == (96, 116)
    inv = pdcapi.parse_firestore_stats(data, pdcapi.Fixture("518635", "Ryan Joyce", "Alan Soutar", 5, 1, "10873"))
    assert inv.n180 == (8, 2)
    assert pdcapi.parse_firestore_stats({"fields": {"home": {"stringValue": "A"}}}, fx) is None


def test_fetch_stats_falls_back_to_firestore(monkeypatch):
    urls = []

    async def fake(url):
        urls.append(url)
        if url.endswith("/timeline"):
            return load("pdc_timeline_518578.json")  # fixtureMeta null
        return load("pdc_firestore_518635.json")
    monkeypatch.setattr(pdcapi, "_fetch", fake)
    fx = pdcapi.Fixture("518635", "Alan Soutar", "Ryan Joyce", 1, 5, "10873")
    assert asyncio.run(pdcapi.fetch_stats(fx)).n180 == (2, 8)
    assert urls[1].endswith("/documents/tournaments/10873/matches/518635")
    # con le stats nella timeline il database non si legge
    urls.clear()
    monkeypatch.setattr(pdcapi, "_fetch", lambda url: _ret(urls, url, load("pdc_timeline_518554.json")))
    assert asyncio.run(pdcapi.fetch_stats(fx)).n180 == (7, 2) and len(urls) == 1


async def _ret(urls, url, value):
    urls.append(url)
    return value
