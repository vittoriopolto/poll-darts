"""Live score: lettura della fonte PDC e messaggio a ogni set."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from telegram.error import BadRequest, TimedOut
from telegram.ext import Application

from pdc import handlers as h
from pdc import live, pdcapi
from pdc.db import Match, Session

GROUP, ADMIN = -100, 7


def doc(mid, home, away, sh, sa, status="O"):
    i = lambda n: {"integerValue": str(n)}  # noqa: E731
    return {"name": f"projects/x/databases/(default)/documents/tournaments/10873/matches/{mid}",
            "fields": {"home": {"stringValue": home}, "away": {"stringValue": away}, "currentSet": i(sh + sa + 1),
                       "setScore": {"mapValue": {"fields": {"home": i(sh), "away": i(sa)}}},
                       "status": {"stringValue": status}}}


def M(mid, sh, sa, playing=True, stats=None):
    return live.LiveMatch(mid, "Luke Woodhouse", "Man lok Leung", (sh, sa), playing, stats)


CALENDAR = {"data": {"attributes": {"stages": [{"numberOfSets": 5, "fixtures": [
    {"fixtureID": "1", "participant1": {"firstName": "Luke", "lastName": "Woodhouse", "countryCode": "GB-ENG"},
     "participant2": {"firstName": "Man Lok", "lastName": "Leung", "countryCode": "HK"}},
    {"fixtureID": "2", "participant1": None, "participant2": None}]}]}}}


def test_parse_live_skips_broken():
    data = {"documents": [doc(1, "A", "B", 2, 1), {"name": "x/2", "fields": {}}, doc(3, "C", "D", 0, 3, "C")]}
    assert live.parse_live(data) == [live.LiveMatch("1", "A", "B", (2, 1), True),
                                     live.LiveMatch("3", "C", "D", (0, 3), False)]
    assert live.parse_live({}) == []


def test_flag():
    assert live.flag("NL") == "🇳🇱"
    assert live.flag("GB-ENG") == "🏴󠁧󠁢󠁥󠁮󠁧󠁿"
    assert live.flag("GB-NIR") == "🇬🇧"
    assert live.flag(None) == live.flag("??") == ""


def test_message():
    names = live.parse_names(CALENDAR)
    assert live.message(M("1", 1, 0), names) == (
        "🟢 <b>Live score</b>\nLuke Woodhouse 🏴󠁧󠁢󠁥󠁮󠁧󠁿 <b>1 - 0</b> 🇭🇰 Man Lok Leung")
    assert "Woodhouse <b>1 - 0</b> Man lok" in live.message(M("1", 1, 0), {})  # senza calendario


def test_message_winner():
    names = live.parse_names(CALENDAR)
    # al terzo set su 5 è finita, anche se la PDC non l'ha ancora chiusa
    assert live.message(M("1", 1, 3), names) == (
        "🏁 <b>Partita finita</b>\nLuke Woodhouse 🏴󠁧󠁢󠁥󠁮󠁧󠁿 <b>1 - 3</b> 🇭🇰 Man Lok Leung\n🏆 Vince <b>🇭🇰 Man Lok Leung</b>")
    final = {"1": live.Info("A", "B", 7)}  # finale: servono 7 set
    assert live.winner(M("1", 6, 3), final) is None and live.winner(M("1", 7, 3), final) == "A"
    assert live.winner(M("1", 2, 1, False), names) is None  # ritiro
    # senza calendario decide lo stato PDC
    assert live.winner(M("1", 3, 1), {}) is None and live.winner(M("1", 3, 1, False), {}) == "Luke Woodhouse"


def test_new_sets():
    seen = {"1": (1, 0), "2": (2, 1)}
    # "2" corretta all'indietro: riallineata senza annuncio; "3" mai vista: 0-0 di partenza
    got = live.new_sets(seen, [M("1", 1, 1), M("2", 1, 1), M("3", 0, 0), M("4", 1, 0)])
    assert [m.id for m in got] == ["1", "4"] and seen["2"] == (1, 1)


NOW = datetime.now(timezone.utc)


class GamesDB:
    """Giornate finte: #1 di oggi (giocatori invertiti rispetto alla PDC), #2 non lanciata, #3 vecchia."""

    def __init__(self):
        self.sessions = [Session(i, f"G{i}", NOW - timedelta(hours=h), 7, GROUP, la, None, None)
                         for i, h, la in ((1, 2, NOW), (2, 2, None), (3, 24 * 9, NOW))]
        self.matches = {i: [Match(i * 10, i, 1, "🇭🇰 Leung M.", "🏴 Luke Woodhouse", "p", 1, None),
                            Match(i * 10 + 1, i, 2, "Heta", "Chisnall", "p", 1, None)] for i in (1, 2, 3)}
        self.saved = []

    async def list_sessions(self, *a, **kw):
        return self.sessions

    async def get_session(self, sid):
        return self.sessions[sid - 1]

    async def get_matches(self, sid):
        return self.matches[sid]

    async def set_winner(self, mid, w, s1=None, s2=None):
        self.saved.append((mid, w, s1, s2))
        m = next(m for ms in self.matches.values() for m in ms if m.id == mid)
        m.winner, m.score1, m.score2 = w, s1, s2


class Bot:
    def __init__(self):
        self.sent, self.errors = [], []

    async def send_message(self, chat, text, **kw):
        if chat == GROUP and self.errors:
            raise self.errors.pop(0)
        self.sent.append((chat, text, kw))


@pytest.fixture
def run(monkeypatch):
    """tick(risposta) = un giro del job; la risposta è l'elenco di partite o un'eccezione."""
    bot, data = Bot(), {"live_seen": None}
    ctx = NS(bot=bot, application=NS(bot_data=data), job=NS(data=(GROUP, ADMIN), removed=False))

    async def names():
        return live.parse_names(CALENDAR)
    monkeypatch.setattr(live, "fetch_names", names)
    data["db"] = GamesDB()
    waits = []

    async def sleep(seconds):  # niente attese vere: si annota cosa era già successo
        waits.append((seconds, len(bot.sent), list(data["db"].saved)))
        if waits_hook:
            waits_hook.pop()()
    waits_hook = []
    monkeypatch.setattr(h, "asyncio", NS(sleep=sleep))

    def tick(answer):
        async def fetch():
            if isinstance(answer, Exception):
                raise answer
            return answer
        monkeypatch.setattr(live, "fetch_live", fetch)
        before = len(bot.sent)
        asyncio.run(h.live_tick(ctx))
        return bot.sent[before:]
    return NS(tick=tick, bot=bot, ctx=ctx, games=data["db"], waits=waits, during_wait=waits_hook)


def test_tick_one_message_per_set(run):
    assert run.tick([M("1", 1, 0)]) == []  # prima lettura
    assert run.tick([M("1", 1, 0)]) == []
    (chat, text, kw), = run.tick([M("1", 1, 1)])
    assert chat == GROUP and "<b>1 - 1</b>" in text and "message_thread_id" not in kw  # topic generale
    assert run.tick(pdcapi.FetchError("giù")) == []
    private, (chat, text, _) = run.tick([M("1", 3, 1)])  # ultimo set: un messaggio nel gruppo, con il vincitore
    assert chat == GROUP and "🏆 Vince <b>Luke Woodhouse" in text
    assert private[0] == ADMIN and "Risultato salvato in <b>#1 G1" in private[1]
    assert run.games.saved == [(10, 2, 1, 3)]  # solo la giornata di oggi, nell'ordine dei giocatori del bot
    assert run.tick([M("1", 3, 1, False)]) == []


def test_result_saved_before_the_wait_and_message_after(run):
    run.tick([M("1", 2, 0), M("5", 0, 0)])
    assert run.waits == []  # nessuna novità, nessuna attesa
    sent = run.tick([M("1", 3, 0), M("5", 1, 0)])
    # una sola attesa di 30 secondi: prima il salvataggio e l'avviso in privato, dopo i due messaggi nel gruppo
    assert run.waits == [(30, 1, [(10, 2, 0, 3)])]
    assert [c for c, *_ in sent] == [ADMIN, GROUP, GROUP]


def add_extras(games):
    """Domande extra sulla partita 1 della giornata #1: nel bot Leung è il giocatore 1, per la PDC è il 2."""
    opts = {"180": ["Leung", "Woodhouse", "Pareggio"], "avg": ["Leung", "Woodhouse"],
            "checkout": ["Leung", "Woodhouse", "Pareggio"]}
    games.matches[1][1:1] = [Match(100 + i, 1, 1_000_100 + i, "Leung", "Woodhouse", "p", 1, None, options=o, kind=k,
                                   parent_id=10) for i, (k, o) in enumerate(opts.items())]


STATS = pdcapi.Stats(avg=(95.5, 90.1), n180=(3, 5), checkout=(120, 120))


def test_extras_saved_when_stats_are_final(run):
    add_extras(run.games)
    run.games.matches[1][-1].winner = 1  # resta solo la partita che sta finendo
    partial = pdcapi.Stats(avg=(95.5, 90.1), n180=(3, 4), checkout=(120, 80))
    run.tick([M("1", 2, 1, stats=partial)])
    sent = run.tick([M("1", 3, 1, stats=partial)])
    assert run.games.saved == [(10, 2, 1, 3)] and "extra le salvo tra" in sent[0][1]
    assert run.tick([M("1", 3, 1, True, partial)]) == []   # non ancora chiusa dalla PDC
    assert run.tick([M("1", 3, 1, False, partial)]) == []  # chiusa, prima lettura
    assert run.tick([M("1", 3, 1, False, STATS)]) == []    # cambiate: si aspetta ancora
    extras, summary = run.tick([M("1", 3, 1, False, STATS)])
    # +180 a Leung (1), AVG a Woodhouse (2), chiusura pari (3)
    assert run.games.saved[1:] == [(100, 1, None, None), (101, 2, None, None), (102, 3, None, None)]
    assert extras[0] == ADMIN and "💾 Extra salvate" in extras[1] and "(5-3)" in extras[1]
    assert "Fatto!" in summary[1]
    assert run.tick([M("1", 3, 1, False, STATS)]) == []


def test_extras_with_result_already_there_and_avg_tie(run):
    add_extras(run.games)
    run.games.matches[1][0].winner = 2
    run.games.matches[1][1].winner = 2  # +180 già inserita a mano
    tie = pdcapi.Stats(avg=(90.0, 90.0), n180=(3, 5), checkout=(120, 60))
    run.tick([M("1", 2, 1)])
    run.tick([M("1", 3, 1, False, tie)])
    (_, text, _), = run.tick([M("1", 3, 1, False, tie)])
    assert run.games.saved == [(102, 2, None, None)] and "decidi tu" in text and "180" not in text


def test_extras_give_up(run, monkeypatch):
    add_extras(run.games)
    run.tick([M("1", 2, 1)])
    run.tick([M("1", 3, 1, False)])
    assert run.tick([M("1", 3, 1, False)]) == []  # senza statistiche
    monkeypatch.setattr(h, "now_utc", lambda: NOW + timedelta(minutes=20))
    (_, text, _), = run.tick([M("1", 3, 1, False)])
    assert "/leggi_risultati" in text and len(run.games.saved) == 1
    assert run.tick([M("1", 3, 1, False, STATS)]) == []


def test_parse_live_stats():
    data = json.loads((Path(__file__).parent / "data" / "pdc_firestore_518635.json").read_text())
    m, = live.parse_live({"documents": [data]})
    assert m.stats and m.stats.avg[0] > 50


def test_stop_during_the_wait(run):
    run.tick([M("1", 0, 0)])
    run.during_wait.append(lambda: setattr(run.ctx.job, "removed", True))
    assert run.tick([M("1", 1, 0)]) == []


def test_tick_retries_and_warns_admin_once(run):
    run.tick([M("1", 0, 0)])
    run.bot.errors = [BadRequest("TOPIC_CLOSED"), BadRequest("TOPIC_CLOSED")]
    assert [c for c, *_ in run.tick([M("1", 1, 0)])] == [ADMIN]
    assert run.tick([M("1", 1, 0)]) == []
    assert [c for c, *_ in run.tick([M("1", 1, 0)])] == [GROUP]


def test_result_already_there_is_kept(run):
    run.tick([M("1", 2, 0)])
    run.games.matches[1][0].winner = 1
    assert [c for c, *_ in run.tick([M("1", 3, 0)])] == [GROUP] and run.games.saved == []


def test_result_saved_once_and_session_complete(run):
    run.tick([M("1", 2, 0)])
    run.games.matches[1][1].winner = 1
    run.bot.errors = [BadRequest("TOPIC_CLOSED")]
    texts = [t for _, t, _ in run.tick([M("1", 3, 0)])]
    assert "salvato" in texts[0] and "Fatto! Tutte le 2 partite" in texts[1] and "non inviato" in texts[2]
    assert [c for c, *_ in run.tick([M("1", 3, 0)])] == [GROUP] and len(run.games.saved) == 1


def test_result_unknown_match_or_db_down(run):
    run.tick([M("1", 2, 0), M("5", 0, 0)])
    run.games.matches[1] = []
    assert "non la trovo" in run.tick([M("1", 3, 0)])[0][1]
    run.games.list_sessions = None  # database giù: il gruppo riceve comunque il messaggio
    warn, group = run.tick([M("1", 3, 0), M("5", 3, 0, False)])
    assert "/leggi_risultati" in warn[1] and group[0] == GROUP


def test_tick_timeout_is_not_repeated(run):
    run.tick([M("1", 0, 0)])
    run.bot.errors = [TimedOut()]
    assert run.tick([M("1", 1, 0)]) == run.tick([M("1", 1, 0)]) == []


class FakeDB:
    def __init__(self):
        self.s = {}

    async def get_setting(self, k):
        return self.s.get(k)

    async def set_setting(self, k, v):
        self.s[k] = v

    async def delete_setting(self, k):
        self.s.pop(k, None)

    async def last_group_chat(self):
        return GROUP


def test_start_resume_stop(monkeypatch, run):
    def new_app():
        app = Application.builder().token("1:x").build()
        app.bot_data.update(db=d, cfg=NS(admin_ids={ADMIN}))
        return app

    async def fetch():
        return [M("1", 1, 0), M("9", 3, 0, False)]
    monkeypatch.setattr(live, "fetch_live", fetch)
    d, replies = FakeDB(), []

    async def reply_text(text, **kw):
        replies.append(text)

    def command(app, func, uid=ADMIN):
        upd = NS(effective_user=NS(id=uid), effective_chat=NS(type="private", id=uid),
                 effective_message=NS(reply_text=reply_text, sender_chat=None))
        asyncio.run(func(upd, NS(application=app, bot=run.bot, args=[])))

    app = new_app()
    command(app, h.cmd_start_poll, uid=99)  # non admin
    assert not replies and not d.s
    command(app, h.cmd_start_poll)
    command(app, h.cmd_start_poll)  # due volte: resta un solo job
    assert "Luke Woodhouse 🏴󠁧󠁢󠁥󠁮󠁧󠁿 <b>1 - 0</b>" in replies[-1] and "3 - 0" not in replies[-1]
    active = [j for j in app.job_queue.get_jobs_by_name(h.LIVE_JOB) if not j.removed]
    assert len(active) == 1 and active[0].data == (GROUP, ADMIN)

    app2 = new_app()  # riavvio del bot
    asyncio.run(h.resume_live(app2))
    assert len(app2.job_queue.get_jobs_by_name(h.LIVE_JOB)) == 1 and app2.bot_data["live_seen"] is None
    command(app2, h.cmd_stop_poll)
    assert "spento" in replies[-1] and not d.s
    asyncio.run(h.resume_live(app := new_app()))
    assert not app.job_queue.get_jobs_by_name(h.LIVE_JOB)
