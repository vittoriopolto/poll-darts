"""Calendario PDC: orari, giornate da creare e date del tabellone (dati veri del Mondiale, 24/12/2026)."""
import asyncio
import copy
import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from pdc import bracket, handlers as h, images, schedule
from pdc.config import Config
from pdc.db import DB
from test_flow import ADMIN, DSN, FakeBot, make_cb, make_ctx, make_update

REAL_FETCH = schedule.fetch  # prima che conftest la sostituisca
TZ = ZoneInfo("Europe/Rome")
DATA = json.loads((Path(__file__).parent / "data" / "pdc_calendario.json").read_text())
NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)


def with_last16(data):
    """Come sarà il 29/12: due ottavi della sera con giocatori e orario definitivi."""
    data = copy.deepcopy(data)
    fx = next(st["fixtures"] for st in data["data"]["attributes"]["stages"] if len(st["fixtures"]) == 8)
    for f, a, b, t in ((fx[0], "Littler", "Doets", "20:45:00"), (fx[1], "Greaves", "Cross", "22:15:00")):
        f.update(startTime=t, participant1={"firstName": "X", "lastName": a, "countryCode": "GB-ENG"},
                 participant2={"firstName": "Y", "lastName": b, "countryCode": "NL"})
    return data


def test_parse_schedule():
    slots = schedule.parse_schedule(DATA)
    assert len(slots) == 127
    ready = [s for s in slots if s.ready]
    assert len(ready) == 16 and {s.round_name for s in ready} == {"3° Turno"}
    first = ready[0]
    assert first.player1 == "🇨🇿 Adam Gawlas" and f"{first.at.astimezone(TZ):%d/%m %H:%M}" == "27/12 13:45"
    # ottavi: tutti alla stessa ora, ordine di gioco non ancora uscito
    assert not any(s.timed for s in slots if s.round_name == "Ottavi")
    numbers = schedule.day_numbers(slots, TZ)
    assert (numbers[date(2026, 12, 11)], numbers[date(2026, 12, 23)], numbers[date(2026, 12, 27)]) == (1, 13, 14)
    assert schedule.parse_schedule({}) == []


def test_after_midnight_is_same_day():
    assert schedule.play_day(datetime(2026, 12, 27, 23, 30, tzinfo=timezone.utc), TZ) == date(2026, 12, 27)


PAGE = {"data": [{"attributes": {"content": [{"text": (
    "<p><strong>Tuesday December 29</strong><br>Afternoon Session (1230 GMT)<br>Round Three x3<br>A v B</p>"
    "<p>Evening Session (1900 GMT)<br>Round Three x1, Round Four x2<br>Round Four x2 - TBC</p>"
    "<p><strong>Wednesday December 30</strong><br>Round Four x3</p><p><strong>Friday January 1</strong><br>"
    "Quarter-Finals x2</p><p><strong>Saturday January 2 (1930 GMT)</strong><br>Semi-Finals</p>"
    "<p><strong>Sunday January 3 (2000 GMT)</strong><br>Final</p><p>Format<br>Round Four - Best of Seven Sets<br>"
    "Quarter-Finals - Best of Nine Sets</p>")},
    {"text": "<p>Sunday December 28<br>3x Fourth Round</p>"}]}}]}  # programma dell'anno prima: da ignorare


def test_program_from_page(monkeypatch):
    """Gli ottavi nel calendario sono tutti il 29: il programma della pagina dice 29 e 30."""
    start, end = date(2026, 12, 11), date(2027, 1, 3)
    spans = schedule.parse_program(PAGE, start, end, 7)
    assert spans == {2: (date(2026, 12, 29), date(2026, 12, 29)), 3: (date(2026, 12, 29), date(2026, 12, 30)),
                     4: (date(2027, 1, 1),) * 2, 5: (date(2027, 1, 2),) * 2, 6: (date(2027, 1, 3),) * 2}
    data = copy.deepcopy(DATA)
    data["data"]["attributes"] |= {"informationPage": "/tournaments/x", "startDate": "2026-12-11",
                                   "endDate": "2027-01-03"}

    async def get(url):
        return PAGE if url.startswith(schedule.PAGES_URL) else data
    monkeypatch.setattr(schedule.pdcapi, "_fetch", get)
    slots = asyncio.run(REAL_FETCH())
    dates = schedule.set_bracket_dates(real_bracket(), slots, TZ)
    assert dates == ["11-19 DIC", "20-23 DIC", "27-29 DIC", "29-30 DIC", "1 GEN", "2 GEN", "3 GEN · 21:00"]


def real_bracket():
    """Tabellone vero ricostruito dal calendario: 1° e 2° turno giocati."""
    stages = {len(st["fixtures"]): st["fixtures"] for st in DATA["data"]["attributes"]["stages"]}
    name = lambda p: f"{p['firstName']} {p['lastName']}"  # noqa: E731
    pairs = {n: [(name(f["participant1"]), name(f["participant2"])) for f in stages[n]] for n in (64, 32, 16)}

    def before(player, n):
        return next(p for p in pairs[n] if player in p)
    order = [p for m in pairs[16] for p in m]
    order = [p for x in order for p in before(x, 32)]
    lines = [" - ".join(before(x, 64)) for x in order]
    played = [NS(player1=name(f["participant1"]), player2=name(f["participant2"]), score1=f["participant1Score"],
                 score2=f["participant2Score"], winner=1 if f["participant1Score"] > f["participant2Score"] else 2)
              for n in (64, 32) for f in stages[n]]
    return bracket.build_rounds(bracket.parse_draw("\n".join(lines))[1], played)


def test_bracket_dates():
    slots = schedule.parse_schedule(DATA)
    rounds = real_bracket()
    dates = schedule.set_bracket_dates(rounds, slots, TZ)
    assert dates == ["11-19 DIC", "20-23 DIC", "27-29 DIC", "DAL 29 DIC", "1 GEN", "2 GEN", "3 GEN · 21:00"]
    assert rounds[2][0].when == "Dom 27/12 · 23:15"          # Littler - Williams
    assert all(m.when for m in rounds[2])
    assert not any(m.when for i in (0, 1, 3) for m in rounds[i])  # già giocate o senza giocatori
    for light in (False, True):
        a = 1 if light else 0
        png = images.bracket_image("Mondiale", "T", rounds[a:], bracket.round_names(7)[a:], "x", light, dates[a:])
        assert png[:4] == b"\x89PNG"
    # calendario di un altro torneo: niente date
    other = bracket.build_rounds(bracket.parse_draw("\n".join(f"Tizio{i} - Caio{i}" for i in range(64)))[1], [])
    assert schedule.set_bracket_dates(other, slots, TZ) == []


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL non impostato")
def test_create_days(monkeypatch):
    asyncio.run(_create_days(monkeypatch))


async def _create_days(monkeypatch):
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    await con.close()
    calendar = {"data": DATA}

    async def fetch(*_):
        return schedule.parse_schedule(calendar["data"])
    monkeypatch.setattr(schedule, "fetch", fetch)
    monkeypatch.setattr(h, "now_utc", lambda: NOW)
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None, port=0,
                 webhook_secret="s", close_minutes_before=5, cover_title="T", mute_mode="invio")
    d = await DB.connect(DSN, 5)
    bot = FakeBot()
    ctx = make_ctx(bot, cfg, d)

    async def command():
        n = len(bot.calls)
        await h.cmd_pdc_days(make_update()[0], ctx)
        return bot.calls[n:]

    async def press(data):
        n = len(bot.calls)
        upd, edits = make_cb(data)
        await h.cb_pdc_days(upd, ctx)
        return edits, bot.calls[n:]

    upd, rep = make_update()
    await h.cmd_pdc_days(upd, ctx)
    assert "Nessun evento in corso" in rep[0]
    ev = await d.create_event("Mondiale", ADMIN)
    phase = await d.create_phase(ev, "Fase 3")

    (_, a, kw), = await command()
    assert "3° Turno · Giornata 14 · Domenica 27/12" in a[1] and "13:45 · 🇨🇿 Adam Gawlas - " in a[1]
    assert "⏳ Ottavi, Quarti, Semifinali, Finale" in a[1] and "<b>Fase 3</b>" in a[1]
    assert [r[0].callback_data for r in kw["reply_markup"].inline_keyboard] == [
        "gp:all", "gp:2026-12-27", "gp:2026-12-28", "gp:2026-12-29", "gp:x"]

    # un giorno solo: poi ripropone gli altri due; un doppio tocco non duplica
    edits, calls = await press("gp:2026-12-27")
    assert "giornate salvate: 1" in edits[0] and "/lancia_sondaggi 1" in calls[0][1][1]
    assert "Giornata 15" in calls[1][1][1] and "Giornata 14" not in calls[1][1][1]
    assert "già nel bot" in (await press("gp:2026-12-27"))[0][0]
    s = await d.get_session(1)
    assert (s.name, s.event_id, s.phase_id) == ("3° Turno · Giornata 14 · Domenica 27/12", ev, phase)
    ms = await d.get_matches(1)
    assert len(ms) == 6 and ms[0].starts_at == s.starts_at and ms == sorted(ms, key=lambda m: m.starts_at)
    text = await h._matches_text(ctx, s)
    assert "Gawlas" in text.splitlines()[4] and text.splitlines()[4].endswith(" · 13:45")

    await press("gp:all")
    assert [len(await d.get_matches(i)) for i in (1, 2, 3)] == [6, 6, 4]
    assert "Nessuna partita nuova" in (await command())[0][1][1]

    # escono due ottavi del 29 e cambia un orario del 27
    calendar["data"] = with_last16(DATA)
    r32 = next(st["fixtures"] for st in calendar["data"]["data"]["attributes"]["stages"] if len(st["fixtures"]) == 16)
    next(f for f in r32 if f["participant1"]["lastName"] == "Gawlas")["startTime"] = "12:50:00.000000"
    (_, a, _), = await command()
    assert "da aggiungere alla giornata #3" in a[1] and "Orari aggiornati nelle giornate che ci sono già: 1" in a[1]
    assert (await d.get_matches(1))[0].starts_at == datetime(2026, 12, 27, 12, 50, tzinfo=timezone.utc)
    await press("gp:2026-12-29")
    s = await d.get_session(3)
    assert s.name == "3° Turno + Ottavi · Giornata 16 · Martedì 29/12" and s.starts_at.hour == 12
    assert [m.position for m in await d.get_matches(3)] == [1, 2, 3, 4, 5, 6]
    await d.close()
