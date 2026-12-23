"""Live score: lettura della fonte PDC e messaggio a ogni set."""
import asyncio
from types import SimpleNamespace as NS

import pytest
from telegram.error import BadRequest, TimedOut
from telegram.ext import Application

from pdc import handlers as h
from pdc import live, pdcapi

GROUP, ADMIN = -100, 7


def doc(mid, home, away, sh, sa, status="O"):
    i = lambda n: {"integerValue": str(n)}  # noqa: E731
    return {"name": f"projects/x/databases/(default)/documents/tournaments/10873/matches/{mid}",
            "fields": {"home": {"stringValue": home}, "away": {"stringValue": away}, "currentSet": i(sh + sa + 1),
                       "setScore": {"mapValue": {"fields": {"home": i(sh), "away": i(sa)}}},
                       "status": {"stringValue": status}}}


def M(mid, sh, sa, playing=True):
    return live.LiveMatch(mid, "Luke Woodhouse", "Man lok Leung", (sh, sa), playing)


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

    def tick(answer):
        async def fetch():
            if isinstance(answer, Exception):
                raise answer
            return answer
        monkeypatch.setattr(live, "fetch_live", fetch)
        before = len(bot.sent)
        asyncio.run(h.live_tick(ctx))
        return bot.sent[before:]
    return NS(tick=tick, bot=bot, ctx=ctx)


def test_tick_one_message_per_set(run):
    assert run.tick([M("1", 1, 0)]) == []  # prima lettura
    assert run.tick([M("1", 1, 0)]) == []
    (chat, text, kw), = run.tick([M("1", 1, 1)])
    assert chat == GROUP and "<b>1 - 1</b>" in text and "message_thread_id" not in kw  # topic generale
    assert run.tick(pdcapi.FetchError("giù")) == []
    (_, text, _), = run.tick([M("1", 3, 1)])  # ultimo set: un solo messaggio, con il vincitore
    assert "🏆 Vince <b>Luke Woodhouse" in text
    assert run.tick([M("1", 3, 1, False)]) == []


def test_tick_retries_and_warns_admin_once(run):
    run.tick([M("1", 0, 0)])
    run.bot.errors = [BadRequest("TOPIC_CLOSED"), BadRequest("TOPIC_CLOSED")]
    assert [c for c, *_ in run.tick([M("1", 1, 0)])] == [ADMIN]
    assert run.tick([M("1", 1, 0)]) == []
    assert [c for c, *_ in run.tick([M("1", 1, 0)])] == [GROUP]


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
