"""Test end-to-end dei comandi con un bot Telegram finto e un Postgres vero.

Richiede TEST_DATABASE_URL (viene svuotato!). Senza, il test viene saltato.
"""
import asyncio
import dataclasses
import itertools
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from telegram import ChatPermissions
from telegram.error import Forbidden, TimedOut

from pdc import handlers as h
from pdc.config import Config
from pdc.db import DB

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL non impostato")

ADMIN, GROUP = 111, -1001
PLAYER = 222  # non admin
TZ = ZoneInfo("Europe/Rome")


class FakeBot:
    username = "pdc_test_bot"

    def __init__(self):
        self.calls = []
        self.vs = []
        self.ids = itertools.count(1000)
        self.photo_ids = itertools.count(500)  # a parte, per non spostare gli id dei sondaggi
        self.perms = ChatPermissions(can_send_messages=True, can_send_polls=True)

    def _log(self, name, *a, **kw):
        self.calls.append((name, a, kw))

    async def get_chat(self, chat_id):
        return NS(permissions=self.perms)

    async def set_chat_permissions(self, chat_id, perms, **kw):
        self._log("perms", chat_id, perms.can_send_messages)

    async def send_photo(self, chat_id, photo, **kw):
        assert photo[:8] == b"\x89PNG\r\n\x1a\n"
        # immagine "A vs B" prima di ogni sondaggio: 1280x720 senza didascalia
        vs = "caption" not in kw and photo[16:24] == (1280).to_bytes(4, "big") + (720).to_bytes(4, "big")
        if vs:  # a parte, per non spostare gli indici delle altre chiamate
            self.vs.append((chat_id, kw))
        else:
            self._log("photo", chat_id, **kw)
        return NS(message_id=next(self.photo_ids))

    async def send_document(self, chat_id, document, **kw):
        self._log("document", chat_id, document, **kw)

    async def send_media_group(self, chat_id, media, **kw):
        assert 2 <= len(media) <= 10 and all(m.media.input_file_content[:8] == b"\x89PNG\r\n\x1a\n" for m in media)
        self._log("album", chat_id, [m.caption for m in media])

    async def send_poll(self, chat_id, question, options, **kw):
        n = next(self.ids)
        self._log("poll", chat_id, question, options, **kw)
        return NS(poll=NS(id=f"poll{n}"), message_id=n)

    async def send_message(self, chat_id, text, **kw):
        self._log("msg", chat_id, text, **kw)
        return NS(message_id=next(self.ids))

    async def edit_message_text(self, text, **kw):
        self._log("edit", text, **kw)

    async def stop_poll(self, chat_id, message_id, **kw):
        self._log("stop", chat_id, message_id)

    async def delete_message(self, chat_id, message_id, **kw):
        self._log("delete", chat_id, message_id)


def make_ctx(bot, cfg, database, args=()):
    return NS(application=NS(bot_data={"cfg": cfg, "db": database}), bot=bot, args=list(args), user_data={})


def make_update(user_id=ADMIN, chat_id=ADMIN, chat_type="private", text="", markups=None):
    replies = []

    async def reply_text(t, **kw):
        replies.append(t)
        if markups is not None:
            markups.append(kw.get("reply_markup"))

    async def delete():
        pass

    msg = NS(text=text, reply_text=reply_text, delete=delete, sender_chat=None, chat=NS(id=chat_id))
    user = NS(id=user_id, username=f"u{user_id}", first_name="Nome", last_name=None, is_bot=False)
    return NS(effective_user=user, effective_chat=NS(id=chat_id, type=chat_type), effective_message=msg,
              message=msg, callback_query=None, poll_answer=None), replies


def make_cb(data, chat_id=ADMIN, user_id=ADMIN, chat_type="private"):
    edits = []

    async def answer(*a, **kw):
        pass

    async def edit_message_text(t, **kw):
        edits.append(t)

    async def edit_message_reply_markup(*a, **kw):
        pass

    async def delete_msg():
        edits.append("<deleted>")

    upd, _ = make_update(user_id=user_id, chat_id=chat_id)
    upd.callback_query = NS(data=data, answer=answer, edit_message_text=edit_message_text,
                            edit_message_reply_markup=edit_message_reply_markup,
                            message=NS(chat=NS(id=chat_id, type=chat_type), delete=delete_msg))
    return upd, edits


def vote(poll_id, user_id, option_ids):
    user = NS(id=user_id, username=f"player{user_id}", first_name="P", last_name=None, is_bot=False)
    return NS(poll_answer=NS(poll_id=poll_id, user=user, option_ids=option_ids))


async def scenario():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()

    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()

    # --- step 0: /start_event
    upd, rep = make_update()
    await h.cmd_start_event(upd, make_ctx(bot, cfg, database, ["Open", "di", "Natale"]))
    assert "ID evento: <b>1</b>" in rep[0]
    await database.set_event_rules(1, "classico")  # qui si prova il punteggio classico (+1 a partita)
    upd, rep = make_update()
    await h.cmd_start_event(upd, make_ctx(bot, cfg, database, ["Altro"]))
    assert "già un evento in corso" in rep[0]

    # --- step 1: /crea_giornata
    ctx = make_ctx(bot, cfg, database)
    upd, rep = make_update()
    assert await h.new_session_start(upd, ctx) == h.ASK_NAME
    upd, rep = make_update(text="Mercoledì pomeriggio")
    assert await h.new_session_name(upd, ctx) == h.ASK_MATCHES
    upd, rep = make_update(text="Rossi - Bianchi\nVerdi - Neri\nGialli vs Blu")
    assert await h.new_session_matches(upd, ctx) == h.ASK_START
    start = datetime.now(TZ) + timedelta(hours=2)
    upd, rep = make_update(text=start.strftime("%d/%m/%Y %H:%M"))
    assert await h.new_session_time(upd, ctx) == h.ASK_CONFIRM
    upd, edits = make_cb("new:save")
    await h.new_session_confirm(upd, ctx)
    assert "ID giornata: <b>1</b>" in edits[0]
    assert (await database.get_session(1)).event_id == 1

    # --- /partite: evento, giornata, orario, elenco
    upd, rep = make_update()
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, ["1"]))
    assert rep[0].startswith("🏆 Open di Natale\n📁 Mercoledì pomeriggio\n⏰ ")
    assert rep[0].endswith("\n\n○ 1. Rossi - Bianchi\n○ 2. Verdi - Neri\n○ 3. Gialli - Blu"), rep[0]
    assert "Nessun gruppo conosciuto" in rep[1]            # giornata mai lanciata, nessun gruppo noto
    # nessuna giornata lanciata, ma il bot ha visto qualcuno scrivere nel gruppo: usa quel gruppo
    await database.upsert_user(777, "u777", "Nome", None, GROUP, "left")  # "left": non conta tra i membri
    assert await database.last_group_chat() == GROUP
    upd, rep = make_update()
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, ["1"]))
    assert rep[1] == "Le mando nel gruppo?"
    upd, rep = make_update()
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, ["99"]))
    assert "Uso: /partite" in rep[0]
    upd, rep = make_update(user_id=999, chat_id=999)
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, ["1"]))
    assert rep == []

    # non admin non può creare
    upd, rep = make_update(user_id=999, chat_id=999)
    assert await h.new_session_start(upd, make_ctx(bot, cfg, database)) == -1

    # --- step 2: /lancia_sondaggi 1 nel gruppo
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, ["1"]))
    kinds = [c[0] for c in bot.calls]
    assert kinds == ["perms", "photo", "poll", "poll", "poll", "perms", "msg"], kinds
    assert len(bot.vs) == 3  # un'immagine "A vs B" prima di ogni sondaggio
    assert bot.calls[0][1] == (GROUP, False) and bot.calls[5][1] == (GROUP, True)  # mute e smute
    polls = [c for c in bot.calls if c[0] == "poll"]
    assert all(p[2]["is_anonymous"] is False for p in polls)
    assert all("close_date" not in p[2] for p in polls)  # chiusura > 10 min: la gestisce il job
    assert polls[0][1][2] == ["Rossi", "Bianchi"]
    assert polls[0][1][1] == "🎯 Chi vince la partita?"        # domanda corta: i nomi sono nelle risposte
    photo = next(c for c in bot.calls if c[0] == "photo")
    assert "/ranking" not in photo[2]["caption"]               # niente comandi cliccabili

    # rilancio bloccato
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, ["1"]))
    assert "già stata lanciata" in rep[0] and "/lancia_sondaggi 1 mancanti" in rep[0]

    # sondaggio andato in timeout (non salvato): "mancanti" ripubblica solo quello, senza copertina né mute
    first = (await database.get_matches(1))[0]
    async with database.pool.acquire() as conn:
        await conn.execute("UPDATE matches SET poll_id = NULL, poll_message_id = NULL WHERE id = $1", first.id)
    real_send_poll = bot.send_poll

    async def timing_out(*a, **kw):
        raise TimedOut()
    bot.send_poll = timing_out
    n = len(bot.calls)
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, ["1", "mancanti"]))
    report = bot.calls[-1][1][1]
    assert "0/1 sondaggi mancanti" in report and "cancellalo" in report and "/lancia_sondaggi 1 mancanti" in report
    bot.send_poll = real_send_poll
    n = len(bot.calls)
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, ["1", "mancanti"]))
    assert [c[0] for c in bot.calls[n:]] == ["poll", "msg"], bot.calls[n:]
    assert bot.calls[n][1][1:3] == ("🎯 Chi vince la partita?", ["Rossi", "Bianchi"])
    assert "1/1 sondaggi mancanti" in bot.calls[n + 1][1][1]
    assert all(m.poll_id for m in await database.get_matches(1))
    # niente più da ripubblicare
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, ["1", "mancanti"]))
    assert "già pubblicati" in rep[0]
    await database.set_poll(first.id, first.poll_id, first.poll_message_id)  # i voti sotto usano gli id originali

    # --- /partite dopo il lancio: in privato bottone per mandarle nel gruppo
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, ["1"]))
    assert rep[1] == "Le mando nel gruppo?"
    assert [b.callback_data for b in markups[1].inline_keyboard[0]] == ["ptg:1", "ptg:no"]
    n = len(bot.calls)
    upd, edits = make_cb("ptg:no")
    await h.cb_matches_to_group(upd, make_ctx(bot, cfg, database))
    assert len(bot.calls) == n and "non le mando" in edits[0]
    upd, edits = make_cb("ptg:1")
    await h.cb_matches_to_group(upd, make_ctx(bot, cfg, database))
    assert bot.calls[-1][0] == "msg" and bot.calls[-1][1][0] == GROUP
    assert bot.calls[-1][1][1].startswith("🏆 Open di Natale") and "mandato nel gruppo" in edits[0]
    # nel gruppo: comando cancellato, elenco come messaggio a sé (non risposta)
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    deleted = []
    async def _del():
        deleted.append(True)
    upd.effective_message.delete = _del
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, ["1"]))
    assert rep == [] and deleted == [True]
    assert bot.calls[-1][0] == "msg" and bot.calls[-1][1][0] == GROUP and "reply_to_message_id" not in bot.calls[-1][2]

    # --- voti: poll1000 = Rossi-Bianchi, poll1001 = Verdi-Neri, poll1002 = Gialli-Blu
    ctx = make_ctx(bot, cfg, database)
    for uid, choices in {1: [0, 0, 0], 2: [1, 0, 1], 3: [0, 1, 1]}.items():
        for i, c in enumerate(choices):
            await h.on_poll_answer(vote(f"poll{1000 + i}", uid, [c]), ctx)
    await h.on_poll_answer(vote("poll1000", 3, []), ctx)      # utente 3 ritira il voto
    await h.on_poll_answer(vote("poll1000", 3, [1]), ctx)     # ...e rivota Bianchi
    assert await database.total_votes(1) == 9
    assert await database.count_members(GROUP) == 3            # registrati votando

    # --- step 3: risultati, con interruzione "giornata non conclusa"
    bot.calls.clear()
    upd, rep = make_update()
    await h.cmd_results(upd, make_ctx(bot, cfg, database, ["1"]))
    assert "0/3" in rep[0]
    m1, m2, m3 = await database.get_matches(1)
    upd, edits = make_cb(f"r:m:{m1.id}:1")                      # vince Rossi...
    await h.cb_result(upd, ctx)
    assert "Punti di <b>Rossi</b>?" in edits[0]
    upd, edits = make_cb(f"pw:m:{m1.id}:1:3")                   # ...con 3 punti...
    await h.cb_points(upd, ctx)
    assert "Punti di <b>Bianchi</b>?" in edits[0]
    upd, edits = make_cb(f"pl:m:{m1.id}:1:3:1")                 # ...contro 1
    await h.cb_points(upd, ctx)
    assert "Rossi (3-1)" in edits[0] and "Verdi - Neri" in bot.calls[-1][1][1]   # e passa alla 2
    upd, edits = make_cb(f"r:m:{m2.id}:stop")
    await h.cb_result(upd, ctx)
    assert "non conclusa" in edits[0]

    # classifica a metà: solo partita 1 conta
    rows = await database.ranking(session_id=1)
    assert {r.display: r.points for r in rows} == {"@player1": 1, "@player2": 0, "@player3": 0}

    # ripresa: riparte dalla partita 2
    bot.calls.clear()
    upd, rep = make_update()
    await h.cmd_results(upd, make_ctx(bot, cfg, database, ["1"]))
    assert "1/3" in rep[0]
    assert "Verdi - Neri" in bot.calls[-1][1][1]
    await h.cb_result(make_cb(f"r:m:{m2.id}:1")[0], ctx)        # vince Verdi
    await h.cb_points(make_cb(f"pw:m:{m2.id}:1:skip")[0], ctx)  # senza punteggio
    bot.calls.clear()
    await h.cb_result(make_cb(f"r:m:{m3.id}:2")[0], ctx)        # vince Blu: perdente = giocatore 1
    assert bot.calls == []
    await h.cb_points(make_cb(f"pw:m:{m3.id}:2:3")[0], ctx)
    await h.cb_points(make_cb(f"pl:m:{m3.id}:2:3:2")[0], ctx)   # Gialli 2 - 3 Blu
    assert "Tutte le 3 partite" in bot.calls[-1][1][1]
    m3 = await database.get_match(m3.id)
    assert (m3.winner, m3.score1, m3.score2) == (2, 2, 3)
    assert h._points_kb("pl:m:1:1:3", list(range(3)), None).inline_keyboard[0][0].text == "0️⃣"

    # /giornate: riga di stato + partite con ID e vincitore
    upd, rep = make_update()
    await h.cmd_sessions(upd, make_ctx(bot, cfg, database))
    assert "risultati 3/3" in rep[0]
    assert f'start=rp_{m1.id}">✏️{m1.id}</a> ✓ 1. <b>Rossi</b> <b>3</b> - 1 Bianchi' in rep[0]
    assert f'✏️{m2.id}</a> ✓ 2. <b>Verdi</b> - Neri' in rep[0]
    assert f'✏️{m3.id}</a> ✓ 3. Gialli 2 - <b>3</b> <b>Blu</b>' in rep[0]
    # un click su ✏️ = /start rp_ID: apre il risultato di quella partita
    upd, rep = make_update()
    await h.cmd_start(upd, make_ctx(bot, cfg, database, [f"rp_{m2.id}"]))
    assert "Verdi - Neri" in rep[0] and "Chi ha vinto?" in rep[0]
    assert len(h._chunks(["x" * 1500] * 5)) == 3                # messaggi lunghi spezzati

    # /risultato_partita: correggo solo la partita 3, senza rifare il giro
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_match_result(upd, make_ctx(bot, cfg, database, [str(m3.id)]))
    assert "Gialli - Blu" in rep[0] and "(attuale: Blu (2-3))" in rep[0]
    assert markups[0].inline_keyboard[2][1].text == "❌ Annulla"
    upd, edits = make_cb(f"r:s:{m3.id}:stop")
    await h.cb_result(upd, ctx)
    assert "Nessuna modifica" in edits[0] and (await database.get_match(m3.id)).winner == 2
    bot.calls.clear()
    upd, edits = make_cb(f"r:s:{m3.id}:1")
    await h.cb_result(upd, ctx)
    assert "Punti di <b>Gialli</b>" in edits[0] and (await database.get_match(m3.id)).winner == 1
    upd, edits = make_cb(f"pw:s:{m3.id}:1:skip")
    await h.cb_points(upd, ctx)
    assert "→ <b>Gialli</b>" in edits[0] and bot.calls == []    # nessuna domanda successiva
    await h.cb_result(make_cb(f"r:s:{m3.id}:2")[0], ctx)        # rimetto Blu

    # punteggio scritto a mano: "2-6" -> vince Blu 6-2
    sctx = make_ctx(bot, cfg, database, [str(m3.id)])
    upd, rep = make_update()
    await h.cmd_match_result(upd, sctx)
    assert "scrivi i punti" in rep[0]
    upd, rep = make_update(text="3-3")
    await h.on_score_text(upd, sctx)
    assert "Pareggio" in rep[0]
    upd, rep = make_update(text="ciao")
    await h.on_score_text(upd, sctx)
    assert rep == []                                            # testo qualsiasi: ignorato
    upd, rep = make_update(text="2 6")                          # giocatore 1, spazio, giocatore 2
    await h.on_score_text(upd, sctx)
    assert "Blu (2-6)" in rep[0]
    m3 = await database.get_match(m3.id)
    assert (m3.winner, m3.score1, m3.score2) == (2, 2, 6)
    upd, rep = make_update(text="6-0")
    await h.on_score_text(upd, sctx)
    assert rep == [] and (await database.get_match(m3.id)).score1 == 2   # niente più in attesa
    upd, rep = make_update()
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, ["1"]))
    assert "✓ 3. Gialli 2 - <b>6</b> <b>Blu</b>" in rep[0]
    # bandiere: quella del giocatore 1 va dopo il nome, vicino al punteggio
    from pdc.db import Match
    mm = Match(1, 1, 15, "🏴 Cameron Menzies", "🇦🇹 Mensur Suljovic", None, None, 1, 3, 2)
    assert h.match_line(mm) == "✓ 15. <b>Cameron Menzies</b> 🏴 <b>3</b> - 2 🇦🇹 Mensur Suljovic"
    mm.winner, mm.score1, mm.score2 = None, None, None
    assert h.match_line(mm) == "○ 15. Cameron Menzies 🏴 - 🇦🇹 Mensur Suljovic"
    mm.winner = 0
    assert h.match_line(mm).startswith("🚫 15.")
    # il bottone cancella il punteggio vecchio
    await h.cb_result(make_cb(f"r:s:{m3.id}:2")[0], ctx)
    assert (await database.get_match(m3.id)).score1 is None
    upd, rep = make_update()
    await h.cmd_match_result(upd, make_ctx(bot, cfg, database, ["9999"]))
    assert "Uso: /risultato_partita" in rep[0]

    # --- step 4: classifica
    rows = await database.ranking(session_id=1)
    pts = {r.display: r.points for r in rows}
    # u1: R,V,G -> 2 ; u2: B,V,B -> 2 ; u3: B,N,B -> 1
    assert pts == {"@player1": 2, "@player2": 2, "@player3": 1}
    assert rows[2].display == "@player3"
    bot.calls.clear()
    upd, rep = make_update(user_id=PLAYER, chat_id=GROUP, chat_type="supergroup")
    await h.cmd_ranking_session(upd, make_ctx(bot, cfg, database, []))
    await h.cmd_ranking(upd, make_ctx(bot, cfg, database, []))
    # immagine con didascalia solo l'intro, poi la classifica intera in un messaggio
    assert [c[0] for c in bot.calls] == ["photo", "msg", "photo", "msg"]
    cap = bot.calls[0][2]["caption"]
    assert cap.startswith("🏆 <b>Classifica giornata</b>") and "player" not in cap
    assert "1. @player1 – <b>2</b> (2/3, 67%)" in bot.calls[1][1][1]
    assert "2. @player3 – <b>1</b> (1/3, 33%)" in bot.calls[1][1][1] and "🏆" not in bot.calls[1][1][1]
    # più immagini: un unico album, didascalia (intro) solo sulla prima, poi il testo completo
    bot.calls.clear()
    orig_chunks = h.images.chunks
    h.images.chunks = lambda rows, size=30: [[r] for r in rows]
    try:
        await h.cmd_ranking_session(upd, make_ctx(bot, cfg, database, []))
    finally:
        h.images.chunks = orig_chunks
    assert [c[0] for c in bot.calls] == ["album", "msg"]
    caps = bot.calls[0][1][1]
    assert len(caps) == 3 and caps[0].startswith("🏆") and caps[1:] == [None, None]
    assert all(f"@player{i}" in bot.calls[1][1][1] for i in (1, 2, 3))
    # versione solo testo
    bot.calls.clear()
    await h.cmd_ranking_session(upd, make_ctx(bot, cfg, database, ["1", "txt"]))
    await h.cmd_ranking(upd, make_ctx(bot, cfg, database, ["TXT"]))
    assert [c[0] for c in bot.calls] == ["msg", "msg"]
    assert "Classifica giornata" in bot.calls[0][1][1] and "(2/3, 67%)" in bot.calls[0][1][1]
    # comandi _txt: solo testo e nomi senza @
    for cmd, fn, args in (("/ranking_giornata_txt 1", h.cmd_ranking_session, ["1"]),
                          ("/ranking_txt", h.cmd_ranking, []),
                          ("/ranking_evento_txt@pdc_test_bot", h.cmd_ranking_event, [])):
        bot.calls.clear()
        upd, _ = make_update(user_id=PLAYER, chat_id=GROUP, chat_type="supergroup", text=cmd)
        await fn(upd, make_ctx(bot, cfg, database, args))
        assert [c[0] for c in bot.calls] == ["msg"], cmd
        assert "1. player1 – <b>2</b>" in bot.calls[0][1][1] and "@" not in bot.calls[0][1][1], cmd

    # admin: domande immagine / tag / anteprima, per tutti i comandi ranking
    def kb_data(call):
        return [b.callback_data for row in call[2]["reply_markup"].inline_keyboard for b in row]

    ctx = make_ctx(bot, cfg, database)
    for fn, args, base in ((h.cmd_ranking, [], "rk:g:0"), (h.cmd_ranking_session, ["1"], "rk:s:1"),
                           (h.cmd_ranking_event, [], "rk:e:1")):
        bot.calls.clear()
        upd, rep = make_update(text="/ranking_txt")  # anche le varianti _txt passano dalle domande
        await fn(upd, make_ctx(bot, cfg, database, args))
        assert [c[0] for c in bot.calls] == ["msg"] and "Metto l'immagine?" in bot.calls[0][1][1]
        assert kb_data(bot.calls[0]) == [f"{base}:1", f"{base}:0", "rk:x"]
    # privato: sì immagine, no tag → anteprima in privato, poi Manda sul gruppo
    bot.calls.clear()
    upd, edits = make_cb("rk:s:1:1")
    await h.cb_ranking(upd, ctx)
    assert "Taggo le persone?" in edits[0]
    upd, edits = make_cb("rk:s:1:1:0")
    await h.cb_ranking(upd, ctx)
    assert "Anteprima" in edits[0]
    assert [(c[0], c[1][0]) for c in bot.calls] == [("photo", ADMIN), ("msg", ADMIN), ("msg", ADMIN)]
    assert "1. player1 – <b>2</b>" in bot.calls[1][1][1] and "@" not in bot.calls[1][1][1]
    assert kb_data(bot.calls[2]) == ["rk:s:1:1:0:go", "rk:x"]
    bot.calls.clear()
    upd, edits = make_cb("rk:s:1:1:0:go")
    await h.cb_ranking(upd, ctx)
    assert [(c[0], c[1][0]) for c in bot.calls] == [("photo", GROUP), ("msg", GROUP)]
    assert "mandata nel gruppo" in edits[0]
    # privato: annulla
    bot.calls.clear()
    upd, edits = make_cb("rk:x")
    await h.cb_ranking(upd, ctx)
    assert bot.calls == [] and "annullata" in edits[0]
    # nel gruppo: niente anteprima, pubblica subito (testo con tag)
    bot.calls.clear()
    upd, edits = make_cb("rk:g:0:0:1", chat_id=GROUP, chat_type="supergroup")
    await h.cb_ranking(upd, ctx)
    assert edits == ["<deleted>"] and [(c[0], c[1][0]) for c in bot.calls] == [("msg", GROUP)]
    assert "1. @player1 – <b>2</b>" in bot.calls[0][1][1]
    # i bottoni sono solo per l'admin
    bot.calls.clear()
    upd, edits = make_cb("rk:g:0:0:1", chat_id=GROUP, user_id=PLAYER, chat_type="supergroup")
    await h.cb_ranking(upd, ctx)
    assert bot.calls == [] and edits == []

    # --- sondaggi aperti: il bot si tiene sveglio chiamando il proprio /health
    pings = []
    import pdc.handlers as hmod
    real_ping = hmod._ping
    hmod._ping = pings.append
    cfg_pub = dataclasses.replace(cfg, public_url="https://bot.example/")
    await h.keep_awake(make_ctx(bot, cfg_pub, database))
    await h.keep_awake(make_ctx(bot, cfg, database))  # senza URL pubblico (polling): niente
    assert pings == ["https://bot.example/health"]

    # --- chiusura: voti oltre l'orario ignorati, job chiude i sondaggi
    await database.pool.execute("UPDATE sessions SET starts_at = now() + interval '4 minutes'")
    st, _ = await database.record_vote("poll1000", 4, 1, datetime.now(timezone.utc))
    assert st == "too_late"
    bot.calls.clear()
    await h.close_due_polls(make_ctx(bot, cfg, database))
    assert [c[0] for c in bot.calls] == ["stop", "stop", "stop", "msg"]
    bot.calls.clear()
    await h.close_due_polls(make_ctx(bot, cfg, database))
    assert bot.calls == []  # non richiude due volte
    await h.keep_awake(make_ctx(bot, cfg_pub, database))
    assert len(pings) == 1  # sondaggi chiusi: niente più ping
    hmod._ping = real_ping

    # classifica: chi ha disattivato il tag compare senza @
    names = [r.display for r in await database.ranking()]
    voter = next(n for n in names if n.startswith("@"))
    uid = int(voter.lstrip("@player"))
    await database.set_tag_enabled(uid, False)
    names2 = [r.display for r in await database.ranking()]
    assert voter[1:] in names2 and voter not in names2
    bot.calls.clear()
    upd, rep = make_update(user_id=PLAYER, chat_id=PLAYER)
    await h.cmd_ranking(upd, make_ctx(bot, cfg, database, ["txt"]))
    txt = (bot.calls[0][1][1] if bot.calls else "") + "".join(rep)
    assert f" {voter[1:]}" in txt and voter not in txt
    await database.set_tag_enabled(uid, True)

    # --- eventi: classifica evento, chiusura, giornata fuori evento
    assert {r.display: r.points for r in await database.ranking(event_id=1)} == pts
    bot.calls.clear()
    upd, rep = make_update(user_id=PLAYER, chat_id=GROUP, chat_type="supergroup")
    await h.cmd_ranking_event(upd, make_ctx(bot, cfg, database, ["open", "di", "natale"]))
    assert "Classifica evento" in bot.calls[0][2]["caption"] and "in corso" in bot.calls[0][2]["caption"]
    bot.calls.clear()
    await h.cmd_ranking_event(upd, make_ctx(bot, cfg, database, ["open", "di", "natale", "txt"]))
    assert bot.calls[0][0] == "msg" and "Open di Natale" in bot.calls[0][1][1]
    upd, rep = make_update()
    await h.cmd_end_event(upd, make_ctx(bot, cfg, database, []))
    assert "chiuso" in rep[0]
    upd, rep = make_update()
    await h.cmd_end_event(upd, make_ctx(bot, cfg, database, ["1"]))
    assert "già chiuso" in rep[0]
    sid2 = await database.create_session("Extra", start, ADMIN, [("A", "B")], None)
    assert (await database.get_session(sid2)).event_id is None
    assert await database.results_progress(event_id=1) == (3, 3)
    upd, rep = make_update()
    await h.cmd_session_event(upd, make_ctx(bot, cfg, database, [str(sid2), "Open di Natale"]))
    assert (await database.get_session(sid2)).event_id == 1
    upd, rep = make_update()
    await h.cmd_events(upd, make_ctx(bot, cfg, database, []))
    assert "2 giornate" in rep[0]

    # /giornate: dalla più recente alla più vecchia per orario di inizio
    ss = await database.list_sessions(15, by_start=True)
    assert len(ss) > 1 and [x.starts_at for x in ss] == sorted((x.starts_at for x in ss), reverse=True)

    # --- eliminazioni
    sid3 = await database.create_session("Da tagliare", start, ADMIN, [("A", "B"), ("C", "D"), ("E", "F")], 1)
    ctx = make_ctx(bot, cfg, database)
    upd, rep = make_update()
    await h.cmd_delete_match(upd, make_ctx(bot, cfg, database, [str(sid3), "2"]))
    ma, mc, me = await database.get_matches(sid3)
    await h.cb_delete(make_cb(f"delm:{mc.id}:yes")[0], ctx)
    assert [(m.position, m.label()) for m in await database.get_matches(sid3)] == [(1, "A - B"), (2, "E - F")]
    upd, edits = make_cb("delx")
    await h.cb_delete(upd, ctx)
    assert "non elimino" in edits[0]
    # giornata: chiede conferma, poi elimina
    upd, rep = make_update()
    await h.cmd_delete_session(upd, make_ctx(bot, cfg, database, [str(sid3)]))
    assert "2 partite e 0 voti" in rep[0]
    await h.cb_delete(make_cb(f"dels:{sid3}")[0], ctx)
    assert await database.get_session(sid3) is None
    # evento "solo evento": le giornate restano senza evento
    upd, rep = make_update()
    await h.cmd_delete_event(upd, make_ctx(bot, cfg, database, ["1"]))
    assert "Contiene 2 giornate" in rep[0]
    await h.cb_delete(make_cb("dele:1:only")[0], ctx)
    assert await database.get_event(1) is None and (await database.get_session(1)).event_id is None
    # evento "+ giornate": cancella anche voti
    eid = await database.create_event("Tmp", ADMIN)
    await database.set_session_event(1, eid)
    await h.cb_delete(make_cb(f"dele:{eid}:all")[0], ctx)
    assert await database.get_session(1) is None and await database.ranking() == []
    # non admin
    upd, rep = make_update(user_id=999, chat_id=999)
    await h.cmd_delete_session(upd, make_ctx(bot, cfg, database, [str(sid2)]))
    assert rep == [] and await database.get_session(sid2) is not None

    await feedback_scenario(bot, cfg, database)
    await database.close()


def buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


async def feedback_scenario(bot, cfg, database):
    U1, U2 = 501, 502
    ctx = make_ctx(bot, cfg, database)

    async def say(text, state_fn):
        upd, rep = make_update(text=text)
        return await state_fn(upd, ctx), rep

    # --- /crea_feedback: domanda 1 con 3 risposte, domanda 2 con 2, poi stop
    upd, rep = make_update()
    assert await h.fb_new_start(upd, ctx) == h.FB_QUESTION and "domanda 1" in rep[0]
    st, rep = await say("Ti piace il gioco?", h.fb_new_question)
    assert st == h.FB_OPTION
    st, rep = await say("Sì", h.fb_new_option)
    assert st == h.FB_MORE
    # fine domanda con una sola risposta: rifiutato
    upd, _ = make_cb("fbw:endq")
    assert await h.fb_new_button(upd, ctx) == h.FB_MORE
    upd, _ = make_cb("fbw:add")
    assert await h.fb_new_button(upd, ctx) == h.FB_OPTION
    await say("No", h.fb_new_option)
    await say("Così così", h.fb_new_option)  # scritta senza premere "aggiungi"
    upd, _ = make_cb("fbw:endq")
    assert await h.fb_new_button(upd, ctx) == h.FB_QUESTION
    await say("Orario sondaggi?", h.fb_new_question)
    await say("Va bene", h.fb_new_option)
    await say("Prima", h.fb_new_option)
    await h.fb_new_button(make_cb("fbw:endq")[0], ctx)
    upd, edits = make_cb("fbw:stop")
    assert await h.fb_new_button(upd, ctx) == h.ConversationHandler.END
    assert "ID feedback: <b>1</b>" in edits[0]
    qs = await database.feedback_questions(1)
    assert [(q.text, [o.text for o in q.options]) for q in qs] == [
        ("Ti piace il gioco?", ["Sì", "No", "Così così"]), ("Orario sondaggi?", ["Va bene", "Prima"])]

    # --- /consigli nel gruppo (senza ID = l'ultimo): immagine + bottone con deep link
    bot.calls.clear()
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_consigli(upd, make_ctx(bot, cfg, database, []))
    name, a, kw = bot.calls[0]
    assert name == "photo" and "Rispondi qui sotto" in kw["caption"]
    btn = buttons(kw["reply_markup"])[0]
    assert btn.url == "https://t.me/pdc_test_bot?start=fb_1"
    # non admin: niente
    bot.calls.clear()
    upd, rep = make_update(user_id=U1, chat_id=GROUP, chat_type="supergroup")
    await h.cmd_consigli(upd, make_ctx(bot, cfg, database, ["1"]))
    assert bot.calls == []

    # --- U1 clicca: /start fb_1 in privato, risponde alle 2 domande
    async def answer(user, qtext, opt):
        msg = next(c for c in reversed(bot.calls) if c[0] == "msg" and c[1][0] == user)
        assert qtext in msg[1][1], msg
        b = next(b for b in buttons(msg[2]["reply_markup"]) if b.text == opt)
        await h.cb_feedback_answer(make_cb(b.callback_data, chat_id=user, user_id=user)[0], ctx)

    bot.calls.clear()
    upd, rep = make_update(user_id=U1, chat_id=U1)
    await h.cmd_start(upd, make_ctx(bot, cfg, database, ["fb_1"]))
    assert "Sono 2 domande" in rep[0]
    await answer(U1, "Ti piace il gioco?", "Sì")
    await answer(U1, "Domanda 2/2", "Prima")
    assert "Grazie" in bot.calls[-1][1][1]
    # U2 risponde solo alla prima, poi riprende dalla seconda
    upd, rep = make_update(user_id=U2, chat_id=U2)
    await h.cmd_start(upd, make_ctx(bot, cfg, database, ["fb_1"]))
    await answer(U2, "Ti piace il gioco?", "No")
    upd, rep = make_update(user_id=U2, chat_id=U2)
    await h.cmd_start(upd, make_ctx(bot, cfg, database, ["fb_1"]))
    await answer(U2, "Orario sondaggi?", "Prima")
    # U1 ha già finito: gli offre di cambiare; cambia la prima risposta in "No"
    mk = []
    upd, rep = make_update(user_id=U1, chat_id=U1, markups=mk)
    await h.cmd_start(upd, make_ctx(bot, cfg, database, ["fb_1"]))
    assert "già risposto" in rep[0]
    await h.cb_feedback_redo(make_cb(buttons(mk[0])[0].callback_data, chat_id=U1, user_id=U1)[0], ctx)
    await answer(U1, "Domanda 1/2", "No")
    await answer(U1, "Domanda 2/2", "Prima")

    # --- /risultati_feedback
    upd, rep = make_update()
    await h.cmd_feedback_results(upd, make_ctx(bot, cfg, database, []))
    assert "#1</b> – 2 domande · 2 persone" in rep[0]
    upd, rep = make_update()
    await h.cmd_feedback_results(upd, make_ctx(bot, cfg, database, ["1"]))
    r = rep[0]
    assert "2 persone hanno risposto" in r
    assert "<code>  0%</code> · 0 voti – Sì" in r and "<code>100%</code> · 2 voti – No" in r
    assert "<code>100%</code> · 2 voti – Prima" in r
    assert "start=fbd_1_2" in r
    upd, rep = make_update()
    await h.cmd_feedback_results(upd, make_ctx(bot, cfg, database, ["1", "2"]))
    assert "@u502, @u501" in rep[0] and "<b>Va bene</b> – 0% · 0 voti\n–" in rep[0]
    # il link "dettaglio" apre /start fbd_1_1 (solo admin)
    upd, rep = make_update()
    await h.cmd_start(upd, make_ctx(bot, cfg, database, ["fbd_1_1"]))
    assert "domanda 1" in rep[0] and "<b>No</b> – 100% · 2 voti" in rep[0]
    upd, rep = make_update(user_id=U1, chat_id=U1)
    await h.cmd_start(upd, make_ctx(bot, cfg, database, ["fbd_1_1"]))
    assert "Bot sondaggi" in rep[0]

    # --- /impostazioni: stop/start tag
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_settings(upd, make_ctx(bot, cfg, database))
    assert "start=impostazioni" in rep[0]
    mk = []
    upd, rep = make_update(user_id=U1, chat_id=U1, markups=mk)
    await h.cmd_settings(upd, make_ctx(bot, cfg, database))
    assert "Stato tag: <b>✅ attivo</b>" in rep[0]
    assert [b.callback_data for b in mk[0].inline_keyboard[0]] == ["tag:on", "tag:off"]
    bot.calls.clear()
    await h.cb_settings(make_cb("tag:off", chat_id=U1, user_id=U1)[0], make_ctx(bot, cfg, database))
    assert "Stato tag: <b>🛑 disattivo</b>" in bot.calls[-1][1][1]
    assert not await database.tag_enabled(U1)
    upd, rep = make_update()
    await h.cmd_feedback_results(upd, make_ctx(bot, cfg, database, ["1", "2"]))
    assert "@u502, u501" in rep[0]
    await h.cb_settings(make_cb("tag:on", chat_id=U1, user_id=U1)[0], make_ctx(bot, cfg, database))
    assert "Stato tag: <b>✅ attivo</b>" in bot.calls[-1][1][1]
    assert await database.tag_enabled(U1)
    # notifiche sondaggi: di base spente, stessa logica dei tasti del tag
    assert "Notifiche sondaggi: <b>🔕 disattive</b>" in bot.calls[-1][1][1]
    assert [b.callback_data for b in mk[0].inline_keyboard[1]] == ["ntf:on", "ntf:off"]
    await h.cb_settings(make_cb("ntf:on", chat_id=U1, user_id=U1)[0], make_ctx(bot, cfg, database))
    assert "Notifiche sondaggi: <b>🔔 attive</b>" in bot.calls[-1][1][1]
    assert "Stato tag: <b>✅ attivo</b>" in bot.calls[-1][1][1]  # il tag non cambia
    assert await database.notify_polls(U1) and await database.tag_enabled(U1)
    await h.cb_settings(make_cb("ntf:off", chat_id=U1, user_id=U1)[0], make_ctx(bot, cfg, database))
    assert not await database.notify_polls(U1)



def test_full_flow():
    asyncio.run(scenario())


async def scenario_lookup(monkeypatch):
    import asyncpg
    from pdc import livescore
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    days = []

    async def fake_day(day):
        days.append(day)
        return ["Rob Owen 6-5 Tom Bissell\nKevin Doets 6-1 Ritchie Edhouse\nRoss Smith v Michael Smith"]
    monkeypatch.setattr(livescore, "fetch_day", fake_day)

    start = datetime.now(TZ).replace(microsecond=0) - timedelta(hours=1)
    sid = await database.create_session("PC Finals", start, ADMIN,
                                        [("Bissell T.", "Owen R."), ("Doets", "Edhouse"), ("Ross Smith", "Michael Smith")])
    m1, m2, m3 = await database.get_matches(sid)

    # /giornate: link 🔎 per la giornata con risultati mancanti
    upd, rep = make_update()
    await h.cmd_sessions(upd, make_ctx(bot, cfg, database))
    assert f'start=cr_{sid}">🔎 Cerca risultati</a>' in rep[0]

    # singola partita: tasto 🔎 sotto Chi ha vinto?
    mk = []
    upd, rep = make_update(markups=mk)
    await h.cmd_match_result(upd, make_ctx(bot, cfg, database, [str(m1.id)]))
    assert mk[0].inline_keyboard[-1][0].callback_data == f"lr:s:{m1.id}"
    ctx = make_ctx(bot, cfg, database)
    upd, edits = make_cb(f"lr:s:{m1.id}")
    await h.cb_lookup_match(upd, ctx)
    assert "Rob Owen 6-5 Tom Bissell" in edits[0] and "<b>6</b>" in edits[0]
    assert days == [start.astimezone(timezone.utc).date()]
    upd, edits = make_cb(f"lok:s:{m1.id}:2:5:6")
    await h.cb_lookup_match_answer(upd, ctx)
    m = await database.get_match(m1.id)
    assert (m.winner, m.score1, m.score2) == (2, 5, 6)

    # partita non ancora giocata: nessuna modifica
    upd, edits = make_cb(f"lr:s:{m3.id}")
    await h.cb_lookup_match(upd, ctx)
    assert edits == [] and (await database.get_match(m3.id)).winner is None

    # giornata: /start cr_ID → riepilogo, poi Salva
    upd, rep = make_update()
    await h.cmd_start(upd, ctx_s := make_ctx(bot, cfg, database, [f"cr_{sid}"]))
    assert "trovati 1/2" in rep[0] and "(non trovata)" in rep[0]
    bot.calls.clear()
    upd, _ = make_cb(f"lsok:{sid}")
    await h.cb_lookup_session_answer(upd, ctx_s)
    m = await database.get_match(m2.id)
    assert (m.winner, m.score1, m.score2) == (1, 6, 1)
    texts = [c[1][1] for c in bot.calls if c[0] == "msg"]
    assert "Salvati 1" in texts[0] and "Chi ha vinto?" in texts[-1] and "Ross Smith" in texts[-1]

    # TheSportsDB giù
    async def down(day):
        raise livescore.FetchError("x")
    monkeypatch.setattr(livescore, "fetch_day", down)
    upd, rep = make_update()
    await h.cmd_search_results(upd, make_ctx(bot, cfg, database, [str(sid)]))
    assert "non risponde" in rep[0]
    assert "incollali qui in chat" in rep[0]
    monkeypatch.setattr(livescore, "fetch_day", fake_day)

    # incolla da diretta.it: il testo in privato viene abbinato alle partite mancanti
    upd, rep = make_update(text="Finale\nSmith R.\nSmith M.\n3\n6\n11 L\n\nFinale\nRossi A.\nBianchi B.\n6\n0\n11 L")
    await h.on_score_text(upd, ctx_p := make_ctx(bot, cfg, database))
    assert "Letti 2 risultati" in rep[0] and "Ross Smith 3 - 6 Michael Smith 🆕 da salvare" in rep[0], rep[0]
    assert "Rossi A. 6 - 0 Bianchi B. ⚪ non è nelle giornate" in rep[0] and "Salvo i 1 🆕?" in rep[0]
    bot.calls.clear()
    upd, _ = make_cb("lpok")
    await h.cb_paste_answer(upd, ctx_p)
    m = await database.get_match(m3.id)
    assert (m.winner, m.score1, m.score2) == (2, 3, 6)
    texts = [c[1][1] for c in bot.calls if c[0] == "msg"]
    assert "Salvati 1" in texts[0] and "Fatto!" in texts[-1]
    upd, rep = make_update(text="ciao\ncome\nva\noggi?")
    await h.on_score_text(upd, make_ctx(bot, cfg, database))
    assert rep == []

    await database.close()


async def scenario_pdc(monkeypatch):
    import json
    from pathlib import Path
    import asyncpg
    from pdc import pdcapi
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    data = Path(__file__).parent / "data"
    urls = []

    async def fake_fetch(url):
        urls.append(url)
        if url.startswith(pdcapi.TOURNAMENTS_URL + "/?"):
            return {"data": [{"id": "10873", "attributes": {"startDate": "2000-01-01", "endDate": "2100-01-01"}}]}
        if url == pdcapi.TOURNAMENTS_URL + "/10873":
            return json.loads((data / "pdc_torneo.json").read_text())
        if "firestore" in url:  # scheda della partita non ancora nel database
            raise pdcapi.FetchError("404")
        fid = url.split("/")[-2]
        return json.loads((data / f"pdc_timeline_{fid}.json").read_text())
    monkeypatch.setattr(pdcapi, "_fetch", fake_fetch)

    start = datetime.now(TZ).replace(microsecond=0) - timedelta(hours=3)
    sid = await database.create_session("Mondiale G10", start, ADMIN,
                                        [("🏴 Christian Kist", "🏴 Luke Littler"), ("Zonneveld", "Mawson"),
                                         ("Cor Dekker", "Ian White"), ("Gerwyn Price", "Rob Cross")])
    m1, m2, m3, m4 = await database.get_matches(sid)
    for k in ("180", "avg", "checkout"):
        await database.set_extra(m1.id, k, True)
    await database.set_extra(m3.id, "180", True)
    other = await database.create_session("Da lanciare", start, ADMIN, [("Luke Littler", "Christian Kist")])
    # solo le giornate lanciate
    await con_exec("UPDATE sessions SET launched_at = now() WHERE id = $1", sid)

    upd, rep = make_update()
    await h.cmd_sessions(upd, make_ctx(bot, cfg, database))
    assert f'start=pdc_{sid}">🎯 Risultati PDC</a>' in rep[0]

    mk = []
    upd, rep = make_update(markups=mk)
    await h.cmd_pdc_results(upd, ctx := make_ctx(bot, cfg, database))
    t = rep[0]
    assert f"#{sid} Mondiale G10" in t and "Da lanciare" not in t, t
    assert "(3-6) 🆕" in t and "(91.75-102.10) 🆕" in t and "(72-89) 🆕" in t, t
    assert "statistiche PDC non ancora pubblicate" in t and "(non ancora finita)" in t
    assert "Salvo i 🆕 (3 risultati e 3 extra)?" in t, t
    assert not any("518554" in u for u in urls)  # niente statistiche senza domande extra
    bot.calls.clear()
    upd, _ = make_cb(mk[0].inline_keyboard[0][0].callback_data)
    await h.cb_pdc_results_answer(upd, ctx)
    ms = {m.id: m for m in await database.get_matches(sid)}
    assert (ms[m1.id].winner, ms[m1.id].score1, ms[m1.id].score2) == (2, 0, 3)
    assert (ms[m2.id].winner, ms[m3.id].winner, ms[m4.id].winner) == (1, 1, None)
    assert [m.winner for m in ms.values() if m.parent_id == m1.id] == [2, 2, 2]
    assert [m.winner for m in ms.values() if m.parent_id == m3.id] == [None]
    assert "Salvati 6" in bot.calls[0][1][1]
    assert (await database.get_matches(other))[0].winner is None

    # già salvati: niente di nuovo
    upd, rep = make_update()
    await h.cmd_pdc_results(upd, make_ctx(bot, cfg, database))
    assert "Niente di nuovo da salvare" in rep[0]
    await database.close()


async def con_exec(sql, *args):
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute(sql, *args)
    await con.close()


def test_pdc_results(monkeypatch):
    asyncio.run(scenario_pdc(monkeypatch))


def test_lookup_flow(monkeypatch):
    asyncio.run(scenario_lookup(monkeypatch))


async def scenario_bracket():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    eid = await database.create_event("PC Finals 2026", ADMIN)
    start = datetime.now(TZ).replace(microsecond=0) - timedelta(hours=1)
    sid = await database.create_session("Venerdì", start, ADMIN,
                                        [("🇳🇱 Nijman", "Coates"), ("Clemens", "Chisnall"), ("Manby", "Schindler")],
                                        event_id=eid)
    await database.mark_launched(sid, GROUP)
    m1, m2, m3 = await database.get_matches(sid)
    await database.set_winner(m2.id, 1, 6, 4)
    await database.set_winner(m3.id, 2, 4, 6)

    # /partite senza tabellone: domanda solita
    upd, rep = make_update()
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, [str(sid)]))
    assert rep[-1] == "Le mando nel gruppo?"

    # /tabellone_imposta con il testo nello stesso messaggio
    draw = ("/tabellone_imposta\nTitolo: Players Championship Finals\n"
            "1 Wessel Nijman NED - 64 Henry Coates ENG\n32 Gabriel Clemens 🇩🇪 - 33 Dave Chisnall\n"
            "16 Charlie Manby - 49 Martin Schindler GER\n17 Cameron Menzies SCO - 48 Mensur Suljović AUT")
    ctx = make_ctx(bot, cfg, database)
    upd, rep = make_update(text=draw)
    assert await h.bracket_set_start(upd, ctx) == -1
    assert "4 partite del 1° turno" in rep[0]
    assert bot.calls[-2][0] == "photo" and "Players Championship Finals" in bot.calls[-2][2]["caption"]
    assert "2/7 risultati" in bot.calls[-2][2]["caption"]
    title, saved = await database.get_bracket(eid)
    assert title == "Players Championship Finals" and saved[2] == [32, "Gabriel Clemens", "GER"]

    # in due passi, con errore
    ctx = make_ctx(bot, cfg, database)
    upd, rep = make_update(text="/tabellone_imposta")
    assert await h.bracket_set_start(upd, ctx) == h.BR_DRAW
    upd, rep = make_update(text="A - B\nC - D\nE - F")
    assert await h.bracket_set_text(upd, ctx) == h.BR_DRAW and "2, 4, 8" in rep[0]
    upd, rep = make_update()
    assert await h.bracket_set_cancel(upd, ctx) == -1
    assert (await database.get_bracket(eid))[1] == saved

    # /partite con tabellone: Aggiorno? sì -> anteprima, poi elenco + tabellone nel gruppo
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, [str(sid)]))
    assert rep[-1] == "Aggiorno il tabellone?"
    assert [b.callback_data for b in markups[-1].inline_keyboard[0]] == [
        f"ptb:{sid}:y", f"ptb:{sid}:light", f"ptb:{sid}:n"]
    bot.calls.clear()
    upd, edits = make_cb(f"ptb:{sid}:y")
    await h.cb_matches_bracket(upd, make_ctx(bot, cfg, database))
    assert [c[0] for c in bot.calls] == ["photo", "msg"] and bot.calls[0][1][0] == ADMIN
    kb = bot.calls[1][2]["reply_markup"].inline_keyboard
    assert kb[0][0].callback_data == f"ptg:{sid}:lb"
    bot.calls.clear()
    upd, edits = make_cb(f"ptg:{sid}:lb")
    await h.cb_matches_to_group(upd, make_ctx(bot, cfg, database))
    assert [(c[0], c[1][0]) for c in bot.calls] == [("msg", GROUP), ("photo", GROUP)]
    assert "Elenco partite e tabellone mandato" in edits[0]
    bot.calls.clear()
    upd, edits = make_cb(f"ptg:{sid}:b")
    await h.cb_matches_to_group(upd, make_ctx(bot, cfg, database))
    assert [c[0] for c in bot.calls] == ["photo"] and "Tabellone mandato" in edits[0]
    # LIGHT: la scelta resta fino all'invio nel gruppo e alla mail
    made, orig_png = [], h.images.bracket_image

    def spy_png(title, subtitle, rounds, names, updated="", light=False, dates=None):
        made.append(light)
        return orig_png(title, subtitle, rounds, names, updated, light, dates)
    h.images.bracket_image = spy_png
    orig_send, h.mailer.send_image = h.mailer.send_image, AsyncMock()
    try:
        bot.calls.clear()
        upd, edits = make_cb(f"ptb:{sid}:light")
        await h.cb_matches_bracket(upd, make_ctx(bot, cfg, database))
        assert [c[0] for c in bot.calls] == ["photo", "msg"]
        kb = bot.calls[1][2]["reply_markup"].inline_keyboard
        assert [b.callback_data for row in kb for b in row] == [
            f"ptg:{sid}:lb:light", f"ptg:{sid}:l:light", f"ptg:{sid}:b:light", "ptg:no"]
        upd, edits = make_cb(f"ptg:{sid}:b:light")
        await h.cb_matches_to_group(upd, make_ctx(bot, cfg, database))
        assert "Tabellone mandato" in edits[0]
        await database.set_setting("bracket_emails", "a@x.it")
        bot.calls.clear()
        upd, edits = make_cb(f"ptb:{sid}:light")
        await h.cb_matches_bracket(upd, make_ctx(bot, cfg, database))
        assert [b.callback_data for b in bot.calls[1][2]["reply_markup"].inline_keyboard[0]] == [
            f"pml:{sid}:y:light", f"pml:{sid}:n:light"]
        bot.calls.clear()
        upd, edits = make_cb(f"pml:{sid}:y:light")
        await h.cb_matches_bracket_mail(upd, make_ctx(bot, cfg, database))
        assert bot.calls[0][2]["reply_markup"].inline_keyboard[0][0].callback_data == f"ptg:{sid}:lb:light"
        assert made == [True] * 4
    finally:
        h.images.bracket_image, h.mailer.send_image = orig_png, orig_send
        await database.delete_setting("bracket_emails")
    # /aggiungi_mail: aggiunge, scarta i non validi, poi "Lo mando anche per mail?" dopo il tabellone
    upd, rep = make_update()
    await h.cmd_add_mail(upd, make_ctx(bot, cfg, database, ["a@x.it,", "B@Y.com", "boh", "a@x.it"]))
    assert "a@x.it, b@y.com" in rep[-1] and "boh" in rep[-1]
    assert await database.get_setting("bracket_emails") == "a@x.it\nb@y.com"
    sent_mail = []

    async def fake_send(to, subject, html, png, filename):
        sent_mail.append((to, subject, filename))
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
    orig_send, h.mailer.send_image = h.mailer.send_image, fake_send
    try:
        bot.calls.clear()
        upd, edits = make_cb(f"ptb:{sid}:y")
        await h.cb_matches_bracket(upd, make_ctx(bot, cfg, database))
        assert [c[0] for c in bot.calls] == ["photo", "msg"] and "per mail" in bot.calls[1][1][1]
        assert [b.callback_data for b in bot.calls[1][2]["reply_markup"].inline_keyboard[0]] == [
            f"pml:{sid}:y", f"pml:{sid}:n"]
        bot.calls.clear()
        upd, edits = make_cb(f"pml:{sid}:y")
        await h.cb_matches_bracket_mail(upd, make_ctx(bot, cfg, database))
        assert sent_mail and sent_mail[0][0] == ["a@x.it", "b@y.com"] and "2 indirizzi" in edits[0]
        assert bot.calls[0][2]["reply_markup"].inline_keyboard[0][0].callback_data == f"ptg:{sid}:lb"
        bot.calls.clear()
        upd, edits = make_cb(f"pml:{sid}:n")
        await h.cb_matches_bracket_mail(upd, make_ctx(bot, cfg, database))
        assert len(sent_mail) == 1 and edits[0] == "Ok, niente mail." and [c[0] for c in bot.calls] == ["msg"]
    finally:
        h.mailer.send_image = orig_send
    # 🗑 toglie gli indirizzi
    for _ in range(2):
        upd, edits = make_cb("mla:del:0")
        await h.cb_mail_list(upd, make_ctx(bot, cfg, database))
    assert await database.get_setting("bracket_emails") is None and "Nessun indirizzo" in edits[-1]

    # No -> domanda solita senza tabellone
    bot.calls.clear()
    upd, edits = make_cb(f"ptb:{sid}:n")
    await h.cb_matches_bracket(upd, make_ctx(bot, cfg, database))
    assert [c[0] for c in bot.calls] == ["msg"]
    assert [b.callback_data for b in bot.calls[0][2]["reply_markup"].inline_keyboard[0]] == [f"ptg:{sid}", "ptg:no"]

    # /tabellone in privato e bottone per il gruppo
    bot.calls.clear()
    upd, rep = make_update()
    await h.cmd_bracket(upd, make_ctx(bot, cfg, database))
    assert [c[0] for c in bot.calls] == ["photo", "msg"]
    bot.calls.clear()
    upd, edits = make_cb(f"tbg:{eid}")
    await h.cb_bracket_to_group(upd, make_ctx(bot, cfg, database))
    assert bot.calls[-1][0] == "photo" and bot.calls[-1][1][0] == GROUP and "mandato" in edits[0]
    await database.close()


def test_bracket_flow():
    asyncio.run(scenario_bracket())


def make_cb_replies(data):
    """Come make_cb, ma raccoglie anche i messaggi mandati in risposta (reply_text)."""
    upd, edits = make_cb(data)
    replies = []

    async def reply_text(t, **kw):
        replies.append(t)
    upd.effective_message.reply_text = reply_text
    return upd, replies


async def scenario_shots(monkeypatch):
    """Screenshot di diretta.it: partite già presenti, nuove (crea giornata con modifica/cancella) e risultati."""
    import asyncpg
    from pdc import ocr
    from pdc.ocr import ShotMatch
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    old = datetime.now(TZ) - timedelta(days=20)
    await database.create_session("1° turno vecchio", old, ADMIN,
                                  [("Sebastian Białecki", "Jermaine Wattimena"), ("Kim Huybrechts", "Ryan Joyce")])
    start = datetime.now(TZ).replace(microsecond=0) + timedelta(hours=1)
    sid = await database.create_session("2° turno", start, ADMIN,
                                        [("Bradley Brooks", "Kim Huybrechts"), ("Michael Smith", "Niels Zonneveld")])

    shots = [[ShotMatch("Brooks B.", "Hi Huybrechts K.", time="14:00"), ShotMatch("Smith M.", "Zonneveld N.", time="14:00"),
              ShotMatch("Bialecki S.", "Rock J.", time="14:30")],
             # secondo screenshot sovrapposto: la partita di Białecki c'è di nuovo
             [ShotMatch("Bialecki S.", "Rock J.", time="14:30"), ShotMatch("Pietreczko R.", "Joyce R.", time="15:00")]]
    reads = iter(shots)

    async def fake_bytes(update):
        return b"png"

    async def fake_read(data):
        return next(reads)
    monkeypatch.setattr(h, "_photo_bytes", fake_bytes)
    monkeypatch.setattr(ocr, "read_image", fake_read)

    ctx = make_ctx(bot, cfg, database)
    upd, _ = make_update()
    await h.on_photo(upd, ctx)
    upd, _ = make_update()
    await h.on_photo(upd, ctx)
    report = bot.calls[-1][1][1]
    assert "Ho letto 4 partite da giocare nelle 2 foto" in report, report
    assert "Già presenti (2)" in report and f"#{sid} 2° turno" in report
    assert "Non ancora in una giornata (2)" in report
    assert "Sebastian Białecki - Rock J. <i>(nuovo)</i>" in report  # nome salvato + giocatore nuovo
    assert "Pietreczko R. <i>(nuovo)</i> - Ryan Joyce" in report
    kb = bot.calls[-1][2]["reply_markup"].inline_keyboard
    assert [b.callback_data for b in kb[0]] == ["fx:s:1:0:m", "fx:s:2:0:m"] and kb[-1][0].callback_data == "shot:new"
    # ✏️ sulla 2 del resoconto: Joyce R. era già riconosciuto, Pietreczko è nuovo: lo ignoro e poi torno
    upd, rep = make_cb_replies("fx:s:1:0:m")
    await h.cb_fix(upd, ctx)
    assert "Partita 1" in rep[0] and "Sebastian Białecki" in rep[0]
    # una partita con nome incerto: scelgo il suggerito e diventa "già presente"
    ctx.user_data["shot_new"].append({"p1": "Smith J.", "p2": "Zonneveld N.", "st1": "unsure", "st2": "unsure",
                                      "h1": "Michael Smith", "h2": "Niels Zonneveld", "r1": "Smith J.",
                                      "r2": "Zonneveld N.", "time": None})
    upd, edits = make_cb("fx:s:3:2:r")  # giocatore 2: tengo "Zonneveld N." come letto
    await h.cb_fix(upd, ctx)
    # col suggerito del giocatore 1 (Michael Smith) la partita è già nella giornata: tolta
    assert f"è già nella giornata #{sid}" in edits[-1] and "(2)" in edits[-1]
    assert len(ctx.user_data["shot_new"]) == 2
    ctx.user_data["shot_new"].append({"p1": "Price G.", "p2": "Smith J.", "st1": "new", "st2": "unsure",
                                      "h1": None, "h2": "Michael Smith", "r1": "Price G.", "r2": "Smith J.",
                                      "time": None})
    upd, rep = make_cb_replies("fx:s:3:0:m")
    await h.cb_fix(upd, ctx)
    kb = h._fix_menu(ctx.user_data["shot_new"][2], "s", 3)[1].inline_keyboard
    assert [b.text for b in kb[0]] == ["📝 Price G.", "⌨️ Scrivi G1"]
    assert [b.text for b in kb[1]] == ["✅ Michael Smith", "📝 Smith J.", "⌨️ Scrivi G2"]
    upd, edits = make_cb("fx:s:3:2:h")
    await h.cb_fix(upd, ctx)
    assert "Partita 3" in edits[-1] and "Michael Smith" in edits[-1]  # resta il menu: Price è nuovo
    upd, edits = make_cb("fx:s:3:0:x")
    await h.cb_fix(upd, ctx)
    assert "Ignorata: Price G. - Michael Smith" in edits[-1] and len(ctx.user_data["shot_new"]) == 2

    # crea la giornata con le nuove
    upd, _ = make_cb("shot:new")
    assert await h.new_session_from_shots(upd, ctx) == h.ASK_NAME
    upd, _ = make_update(text="Sabato sera")
    assert await h.new_session_name(upd, ctx) == h.ASK_MATCHES
    draft = bot.calls[-1][1][1]
    assert "1. ⚠️ Sebastian Białecki - Rock J." in draft and "· 14:30" in draft and "2. ⚠️ Pietreczko" in draft
    # ✏️ sulla 2: menu con le scelte, poi scrivo a mano il giocatore 1
    upd, rep = make_cb_replies("fx:d:2:0:m")
    await h.cb_fix(upd, ctx)
    assert "Partita 2" in rep[0] and "⚠️ nome nuovo" in rep[0]
    upd, rep = make_cb_replies("fx:d:2:1:t")
    await h.cb_fix(upd, ctx)
    assert "Scrivi il nome del giocatore 1" in rep[0]
    upd, rep = make_update(text="Ricardo Pietreczko")
    assert await h.new_session_matches(upd, ctx) == h.ASK_MATCHES
    assert "2. ✅ Ricardo Pietreczko - Ryan Joyce · 15:00" in rep[0], rep[0]
    upd, edits = make_cb("nd:d:1")
    assert await h.new_session_draft_cb(upd, ctx) == h.ASK_MATCHES
    assert "1. ✅ Ricardo Pietreczko" in edits[0] and "Białecki" not in edits[0]
    # una partita scritta a mano si aggiunge all'elenco (i nomi conosciuti diventano quelli salvati)
    upd, rep = make_update(text="Smith M. - Wattimena J.")
    await h.new_session_matches(upd, ctx)
    assert "2. ✅ Michael Smith - Jermaine Wattimena" in bot.calls[-1][1][1]
    upd, rep = make_cb("nd:ok")
    assert await h.new_session_draft_cb(upd, ctx) == h.ASK_START
    upd, _ = make_cb("nt:15:00")
    assert await h.new_session_time_cb(upd, ctx) == h.ASK_CONFIRM
    upd, edits = make_cb("new:save")
    await h.new_session_confirm(upd, ctx)
    new_sid = sid + 1
    assert f"ID giornata: <b>{new_sid}</b>" in edits[0]
    ms = await database.get_matches(new_sid)
    assert [(m.player1, m.player2) for m in ms] == [("Ricardo Pietreczko", "Ryan Joyce"),
                                                   ("Michael Smith", "Jermaine Wattimena")]
    s = await database.get_session(new_sid)
    assert s.starts_at.astimezone(TZ).strftime("%H:%M") == "15:00"

    # dentro /crea_giornata: foto al punto 2, le partite già presenti non entrano
    reads = iter([[ShotMatch("Brooks B.", "Huybrechts K."), ShotMatch("Price G.", "Cross R.")]])
    ctx2 = make_ctx(bot, cfg, database)
    upd, _ = make_update()
    await h.new_session_start(upd, ctx2)
    upd, _ = make_update(text="Prova")
    await h.new_session_name(upd, ctx2)
    upd, _ = make_update()
    assert await h.new_session_photo(upd, ctx2) == h.ASK_MATCHES
    txt = bot.calls[-1][1][1]
    assert "1. ⚠️ Price G. <i>(nuovo)</i> - Cross R. <i>(nuovo)</i>" in txt
    assert "Già nelle giornate, non aggiunte (1)" in txt and "Bradley Brooks - Kim Huybrechts" in txt

    # screenshot con partite finite: risultati da salvare
    reads = iter([[ShotMatch("Brooks B.", "Huybrechts K.", 4, 6), ShotMatch("Zonneveld N.", "Smith M.", 6, 2),
                   ShotMatch("Labanauskas D.", "van Gerwen M.", 6, 5)]])
    ctx3 = make_ctx(bot, cfg, database)
    upd, _ = make_update()
    await h.on_photo(upd, ctx3)
    txt = bot.calls[-1][1][1]
    assert "Letti 3 risultati" in txt and "Bradley Brooks 4 - 6 Kim Huybrechts 🆕 da salvare" in txt, txt
    assert "Michael Smith 2 - 6 Niels Zonneveld 🆕" in txt and "⚪ non è nelle giornate" in txt
    upd, _ = make_cb("lpok")
    await h.cb_paste_answer(upd, ctx3)
    a, b = await database.get_matches(sid)
    assert (a.winner, a.score1, a.score2) == (2, 4, 6) and (b.winner, b.score1, b.score2) == (2, 2, 6)
    # stessa foto di nuovo: già inseriti; un risultato letto diverso da quello salvato viene segnalato
    reads = iter([[ShotMatch("Brooks B.", "Huybrechts K.", 4, 6), ShotMatch("Smith M.", "Zonneveld N.", 6, 3)]])
    upd, _ = make_update()
    await h.on_photo(upd, make_ctx(bot, cfg, database))
    txt = bot.calls[-1][1][1]
    assert "Bradley Brooks 4 - 6 Kim Huybrechts 🟢 confermato" in txt, txt
    assert "Michael Smith 6 - 3 Niels Zonneveld ⚠️ diverso (salvato: Niels Zonneveld (2-6))" in txt
    assert f"/risultato_partita {b.id}" in txt and "Salva" not in str(bot.calls[-1][2])
    reads = iter([[ShotMatch("Brooks B.", "Huybrechts K.", 4, 6)]])
    upd, _ = make_update()
    await h.on_photo(upd, make_ctx(bot, cfg, database))
    assert "🟢 confermato" in bot.calls[-1][1][1] and "Sono già tutti inseriti" in bot.calls[-1][1][1]

    # di nuovo le stesse partite da giocare: ci sono già tutte
    reads = iter([[ShotMatch("Brooks B.", "Huybrechts K.", time="14:00")]])
    ctx4 = make_ctx(bot, cfg, database)
    upd, _ = make_update()
    await h.on_photo(upd, ctx4)
    assert "Ci sono già tutte" in bot.calls[-1][1][1]
    await database.close()


def test_shots_flow(monkeypatch):
    asyncio.run(scenario_shots(monkeypatch))


async def scenario_session_time():
    """/orario_giornata: giornata creata col giorno sbagliato (chiusura domani) corretta a partite iniziate."""
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    sid = await database.create_session("Sabato", datetime.now(TZ) + timedelta(days=1), ADMIN, [("A", "B"), ("C", "D")])
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, [str(sid)]))
    m1, m2 = await database.get_matches(sid)
    now = datetime.now(timezone.utc)
    await database.upsert_user(5, "u5", "N", None, GROUP, None)
    await database.upsert_user(6, "u6", "N", None, GROUP, None)
    assert (await database.record_vote(m1.poll_id, 5, 1, now - timedelta(hours=2)))[0] == "ok"   # prima dell'inizio
    assert (await database.record_vote(m2.poll_id, 6, 2, now - timedelta(minutes=10)))[0] == "ok"  # a partite iniziate
    start = (datetime.now(TZ) - timedelta(minutes=30)).strftime("%d/%m %H:%M")
    bot.calls.clear()
    upd, rep = make_update()
    await h.cmd_session_time(upd, make_ctx(bot, cfg, database, [str(sid)] + start.split()))
    assert "Tolti 1 voti" in rep[0] and "Sondaggi chiusi ora" in rep[0], rep[0]
    assert [c[0] for c in bot.calls] == ["stop", "stop", "msg"]
    assert "Chiusura prevista alle" in bot.calls[-1][1][1]
    assert await database.total_votes(sid) == 1
    upd, rep = make_update()
    await h.cmd_session_time(upd, make_ctx(bot, cfg, database, [str(sid), "boh"]))
    assert "Formato orario" in rep[0]
    upd, rep = make_update()
    await h.cmd_close_polls(upd, make_ctx(bot, cfg, database, [str(sid)]))
    assert "già chiusi" in rep[0]
    sid2 = await database.create_session("Domenica", datetime.now(TZ) + timedelta(days=1), ADMIN, [("E", "F")])
    upd, rep = make_update()
    await h.cmd_close_polls(upd, make_ctx(bot, cfg, database, [str(sid2)]))
    assert "non è ancora stata lanciata" in rep[0]
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, [str(sid2)]))
    bot.calls.clear()
    upd, rep = make_update()
    await h.cmd_close_polls(upd, make_ctx(bot, cfg, database, [str(sid2)]))
    assert "chiusi, con il messaggio nel gruppo" in rep[0]
    assert [c[0] for c in bot.calls] == ["stop", "msg"] and "Chiusura prevista" not in bot.calls[-1][1][1]
    assert (await database.get_session(sid2)).closed_at is not None
    await database.close()


def test_session_time():
    asyncio.run(scenario_session_time())


async def scenario_winner():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()

    # riga WINNER nell'elenco: sondaggio in più con i 4 giocatori
    ctx = make_ctx(bot, cfg, database)
    upd, rep = make_update()
    await h.new_session_start(upd, ctx)
    await h.new_session_name(make_update(text="Semifinali")[0], ctx)
    upd, rep = make_update(text="Littler - Humphries\nWINNER\nVan Gerwen - Price")
    assert await h.new_session_matches(upd, ctx) == h.ASK_START
    start = datetime.now(TZ) + timedelta(hours=2)
    upd, rep = make_update(text=start.strftime("%d/%m/%Y %H:%M"))
    await h.new_session_time(upd, ctx)
    assert "VINCE L" in rep[0] and "Littler, Humphries, Van Gerwen, Price" in rep[0]
    upd, edits = make_cb("new:save")
    await h.new_session_confirm(upd, ctx)
    ms = await database.get_matches(1)
    assert [m.options for m in ms] == [None, None, ["Littler", "Humphries", "Van Gerwen", "Price"]]

    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, ["1"]))
    polls = [c for c in bot.calls if c[0] == "poll"]
    assert polls[2][1][1] == "🏆 Chi vince l'evento?"
    assert polls[2][1][2] == ["Littler", "Humphries", "Van Gerwen", "Price"]
    wpoll = (await database.get_matches(1))[2].poll_id

    # voti: 222 dice Van Gerwen (opzione 3), 333 dice Price (4)
    await h.on_poll_answer(vote(wpoll, 222, [2]), make_ctx(bot, cfg, database))
    await h.on_poll_answer(vote(wpoll, 333, [3]), make_ctx(bot, cfg, database))

    # risultato: 4 bottoni, nessun punteggio; vince Van Gerwen
    wm = (await database.get_matches(1))[2]
    kb = h._result_keyboard(wm, "s")
    assert [r[0].text for r in kb.inline_keyboard[:4]] == ["🏆 Littler", "🏆 Humphries", "🏆 Van Gerwen", "🏆 Price"]
    upd, edits = make_cb(f"r:s:{wm.id}:3")
    await h.cb_result(upd, make_ctx(bot, cfg, database))
    assert "Van Gerwen" in edits[-1] and "Punti" not in edits[-1], edits
    rk = {r.user_id: r.points for r in await database.ranking(session_id=1)}
    assert rk == {222: h.WINNER_POINTS, 333: 0}
    assert "<b>Van Gerwen</b>" in h.match_line(await database.get_match(wm.id))

    # /aggiungi_winner su giornata già lanciata (es. creata da screenshot) + lancio dei mancanti
    sid2 = await database.create_session("Da screenshot", datetime.now(TZ) + timedelta(hours=3), ADMIN,
                                         [("A", "B"), ("C", "D")])
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, [str(sid2)]))
    upd, rep = make_update()
    await h.cmd_add_winner(upd, make_ctx(bot, cfg, database, [str(sid2)]))
    assert "mancanti" in rep[0], rep
    upd, rep = make_update()
    await h.cmd_add_winner(upd, make_ctx(bot, cfg, database, [str(sid2)]))
    assert "già" in rep[0]
    n = len(bot.calls)
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, [str(sid2), "mancanti"]))
    new_polls = [c for c in bot.calls[n:] if c[0] == "poll"]
    assert len(new_polls) == 1 and new_polls[0][1][2] == ["A", "B", "C", "D"]
    await database.close()


def test_winner_flow():
    asyncio.run(scenario_winner())


async def scenario_final():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    eid = await database.create_event("Finals 2026", ADMIN)
    d1, d2 = datetime(2026, 11, 27, 13, 0, tzinfo=TZ), datetime(2026, 11, 29, 20, 0, tzinfo=TZ)
    s1 = await database.create_session("Giorno 1", d1, ADMIN, [("A", "B"), ("C", "D")], event_id=eid)
    s2 = await database.create_session("Giorno 3", d2, ADMIN, [("E", "F")], event_id=eid)
    await database.mark_launched(s1, GROUP)
    ms = await database.get_matches(s1) + await database.get_matches(s2)
    for i, m in enumerate(ms):
        await database.set_poll(m.id, f"p{i}", 10 + i)
        await database.set_winner(m.id, 1)
    early = d1 - timedelta(days=1)
    # 1 e 2 a pari merito con 3 punti, 3 con 2, 4 e 5 con 1, 6 con 0
    for uid, right in ((1, 3), (2, 3), (3, 2), (4, 1), (5, 1), (6, 0)):
        await database.upsert_user(uid, f"user{uid}", "N", None)
        for i in range(3):
            await database.record_vote(f"p{i}", uid, 1 if i < right else 2, early)

    steps = h.podium_steps(await database.ranking(event_id=eid))
    assert [[r.user_id for r in st] for st in steps] == [[1, 2], [3], [4, 5]]
    assert h._event_dates_label(*(await database.event_dates(eid)), TZ) == "27/11/2026 – 29/11/2026"

    # admin in privato: anteprima + bottone; poi il bottone la manda nel gruppo
    upd, rep = make_update()
    await h.cmd_final_ranking(upd, make_ctx(bot, cfg, database, []))
    photo = [c for c in bot.calls if c[0] == "photo"][-1]
    assert photo[1][0] == ADMIN
    cap = photo[2]["caption"]
    assert "Finals 2026" in cap and "🥇 @user1, @user2" in cap and "🥈 @user3" in cap and "🥉 @user4, @user5" in cap
    assert bot.calls[-1][0] == "msg" and "gruppo" in bot.calls[-1][1][1]
    upd, edits = make_cb(f"fin:{eid}")
    await h.cb_final_ranking(upd, make_ctx(bot, cfg, database))
    assert [c for c in bot.calls if c[0] == "photo"][-1][1][0] == GROUP and "mandata" in edits[-1]

    # nel gruppo, anche non admin, per nome evento
    n = len(bot.calls)
    upd, rep = make_update(user_id=PLAYER, chat_id=GROUP, chat_type="supergroup")
    await h.cmd_final_ranking(upd, make_ctx(bot, cfg, database, ["finals", "2026"]))
    assert [c[0] for c in bot.calls[n:]] == ["photo"]
    upd, edits = make_cb(f"fin:{eid}", user_id=PLAYER)
    await h.cb_final_ranking(upd, make_ctx(bot, cfg, database))
    assert not edits
    await database.close()


def test_final_ranking_flow():
    asyncio.run(scenario_final())


async def scenario_suggestions():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()

    # /suggerimenti in privato: due scelte
    upd, rep = make_update(text="/suggerimenti", markups=(mk := []))
    await h.cmd_suggestions(upd, make_ctx(bot, cfg, database))
    assert [b.callback_data for b in mk[0].inline_keyboard[0]] == ["sg:msg", "sg:list"]
    # nel gruppo non pubblica niente
    n = len(bot.calls)
    upd, rep = make_update(chat_id=GROUP, chat_type="group", text="/suggerimenti")
    await h.cmd_suggestions(upd, make_ctx(bot, cfg, database))
    assert len(bot.calls) == n and "in privato" in rep[0]
    # Risposte, ancora vuote
    actx = make_ctx(bot, cfg, database)
    upd, _ = make_cb("sg:list")
    await h.cb_suggestions(upd, actx)
    assert "Nessun suggerimento" in bot.calls[-1][1][1]

    # Messaggio: testo, bottone, anteprima, manda nel gruppo
    await database.upsert_user(PLAYER, "p", "P", None, chat_id=GROUP)  # il bot conosce il gruppo
    upd, _ = make_cb("sg:msg")
    await h.cb_suggestions(upd, actx)
    assert "testo del messaggio" in bot.calls[-1][1][1]
    upd, rep = make_update(text="🙏 Grazie a tutti! <ciao>")
    await h.on_score_text(upd, actx)
    assert "testo del bottone" in rep[0]
    upd, rep = make_update(text="💬 Dimmi la tua")
    await h.on_score_text(upd, actx)
    (n1, (c1, t1), k1), (n2, (c2, t2), k2) = bot.calls[-2:]
    assert c1 == ADMIN and t1 == "🙏 Grazie a tutti! &lt;ciao&gt;"
    btn = k1["reply_markup"].inline_keyboard[0][0]
    assert btn.text == "💬 Dimmi la tua" and btn.url == "https://t.me/pdc_test_bot?start=suggerimenti"
    assert "Anteprima" in t2
    # Rifai con il bottone di default
    upd, _ = make_cb("sg:msg")
    await h.cb_suggestions(upd, actx)
    upd, rep = make_update(text="Secondo testo")
    await h.on_score_text(upd, actx)
    upd, _ = make_cb("sg:btn")
    await h.cb_suggestions(upd, actx)
    assert bot.calls[-2][2]["reply_markup"].inline_keyboard[0][0].text == h.SUGGEST_BUTTON
    upd, edits = make_cb("sg:go")
    await h.cb_suggestions(upd, actx)
    name, (chat, text), kw = bot.calls[-1]
    assert chat == GROUP and text == "Secondo testo" and "Mandato nel gruppo" in edits[0]
    assert kw["reply_markup"].inline_keyboard[0][0].url.endswith("?start=suggerimenti")
    assert "sg_post" not in actx.user_data
    # Annulla
    upd, _ = make_cb("sg:msg")
    await h.cb_suggestions(upd, actx)
    upd, edits = make_cb("sg:no")
    await h.cb_suggestions(upd, actx)
    assert "non lo mando" in edits[0] and "sg_post" not in actx.user_data

    # il giocatore apre il bot dal tasto: /start suggerimenti
    pctx = make_ctx(bot, cfg, database, ["suggerimenti"])
    upd, rep = make_update(user_id=PLAYER, chat_id=PLAYER)
    await h.cmd_start(upd, pctx)
    assert "Scrivimi qui i tuoi suggerimenti" in rep[0] and pctx.user_data["suggest"]
    upd, rep = make_update(user_id=PLAYER, chat_id=PLAYER, text="Più sondaggi sul <Mondiale>")
    await h.on_score_text(upd, pctx)
    assert "Grazie" in rep[0] and "suggest" not in pctx.user_data
    name, (chat, text), _ = bot.calls[-1]
    assert name == "msg" and chat == ADMIN and "Nuovo suggerimento" in text and "@u222" in text
    assert "Più sondaggi sul &lt;Mondiale&gt;" in text
    # un secondo messaggio (senza ripremere il tasto) vale ancora come suggerimento
    upd, rep = make_update(user_id=PLAYER, chat_id=PLAYER, text="E una classifica mensile")
    await h.on_score_text(upd, pctx)
    assert "Grazie" in rep[0]
    # un altro utente
    upd, rep = make_update(user_id=333, chat_id=333, text="Tutto ok!")
    await h.on_score_text(upd, make_ctx(bot, cfg, database))
    assert "Grazie" in rep[0]

    # l'admin che scrive testo normale non manda suggerimenti...
    actx = make_ctx(bot, cfg, database)
    n = len(bot.calls)
    upd, rep = make_update(text="ciao")
    await h.on_score_text(upd, actx)
    assert rep == [] and len(bot.calls) == n
    # ...ma con /suggerimento sì
    upd, rep = make_update(text="/suggerimento")
    await h.start_suggestion(upd, actx)
    upd, rep = make_update(text="Prova admin")
    await h.on_score_text(upd, actx)
    assert "Grazie" in rep[0]

    # riepilogo unico, raggruppato per persona (chi ha scritto per ultimo in cima)
    upd, _ = make_cb("sg:list")
    await h.cb_suggestions(upd, make_ctx(bot, cfg, database))
    name, (chat, out), _ = bot.calls[-1]
    assert chat == ADMIN
    assert "4 da 3 persone" in out
    assert out.index("@u111") < out.index("@u333") < out.index("@u222")
    assert out.index("Più sondaggi") < out.index("classifica mensile")
    assert out.count("👤") == 3

    # tanti suggerimenti: più messaggi sotto il limite di Telegram
    msgs = h._suggestions_messages([(f"utente{i}", [(datetime.now(timezone.utc), "x" * 900)]) for i in range(10)], TZ)
    assert len(msgs) > 1 and all(len(m) <= 4096 for m in msgs)
    await database.pool.close()


def test_suggestions_flow():
    asyncio.run(scenario_suggestions())


async def scenario_days():
    """Regolamento a giornate: punti 3, Sensitivo, 9 Dart con soglia per giornata, TOP 3 in /partite."""
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    old = await database.create_event("PC Finals", ADMIN)
    # un evento creato prima dell'aggiornamento resta classico: lo simuliamo
    await database.set_event_rules(old, "classico")
    await database.end_event(old)
    upd, rep = make_update()
    await h.cmd_start_event(upd, make_ctx(bot, cfg, database, ["Mondiale"]))
    eid = (await database.active_event()).id
    assert (await database.get_event(eid)).rules == "giornate" and "Regolamento: <b>giornate</b>" in rep[0]

    d1 = datetime.now(TZ) + timedelta(hours=2)
    sid = await database.create_session("Giornata 1", d1, ADMIN, [("A", "B"), ("C", "D"), ("E", "F")], event_id=eid)
    ms = await database.get_matches(sid)
    for i, m in enumerate(ms):
        await database.set_poll(m.id, f"q{i}", 10 + i)
    early = d1 - timedelta(hours=1)
    # 5 votanti. Partita 1 la vince B, votato solo da 1 (20%) -> Sensitivo per 1
    picks = {1: (2, 1, 1), 2: (1, 1, 1), 3: (1, 1, 2), 4: (1, 2, 2), 5: (1, 2, 2)}
    for uid, ch in picks.items():
        await database.upsert_user(uid, f"user{uid}", "N", None)
        for i, c in enumerate(ch):
            await database.record_vote(f"q{i}", uid, c, early)
    await database.set_winner(ms[0].id, 2)
    await database.set_winner(ms[1].id, 1)

    upd, rep = make_update()
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, [str(sid)]))
    text = rep[0]
    assert "<b>TOP 3 di Giornata</b> (provvisoria)" in text
    assert "🥇 user1 - 8pt - 2/2" in text          # 3 + 2 Sensitivo + 3
    assert "🥈 user2 - 3pt - 1/2\n🥈 user3 - 3pt - 1/2" in text
    assert "🧙‍♂️ Sensitivo: user1" in text and "9 Dart" not in text

    # soglia 9 Dart a 2 per questa giornata: user1 la prende (2 giuste), nessun altro
    upd, rep = make_update()
    await h.cmd_nine_dart(upd, make_ctx(bot, cfg, database, [str(sid), "2"]))
    assert "almeno <b>2</b>" in rep[0]
    await database.set_winner(ms[2].id, 1)
    upd, rep = make_update()
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, [str(sid)]))
    text = rep[0]
    assert "provvisoria" not in text
    # user1: 3+2+3+3+5 = 16; user2: 3+3+5 = 11
    assert "🥇 user1 - 16pt - 3/3" in text and "🥈 user2 - 11pt - 2/3" in text
    assert "🎯 9 Dart: user1" in text and "🎯 9 Dart: user2" in text
    rows = {r.user_id: r for r in await database.ranking(event_id=eid)}
    assert (rows[1].points, rows[1].correct, rows[1].answered) == (16, 3, 3)

    # classifica evento: in testo seconda riga con medaglie e bonus, legenda in testa; immagine con le colonne
    ev = await database.get_event(eid)
    bot.calls.clear()
    await h.send_ranking(make_ctx(bot, cfg, database), GROUP, event=ev, text_only=True)
    text = bot.calls[-1][1][1]
    assert "🧙‍♂️ Sensitivo · 🎯 9 Darter" in text
    assert "1. @user1 – <b>16</b> - 🥇1 · 🧙‍♂️1 · 🎯1\n" in text, text
    assert "2. @user2 – <b>11</b> - 🥈1 · 🎯1\n" in text, text
    bot.calls.clear()
    await h.send_ranking(make_ctx(bot, cfg, database), GROUP, event=ev)
    assert bot.calls[0][0] == "photo"

    # /regole_evento: torna al classico e i punti diventano 1 a partita
    upd, rep = make_update()
    await h.cmd_event_rules(upd, make_ctx(bot, cfg, database, [str(eid), "classico"]))
    assert "regolamento <b>classico</b>" in rep[0]
    assert {r.user_id: r.points for r in await database.ranking(event_id=eid)}[1] == 3
    upd, rep = make_update()
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, [str(sid)]))
    assert "TOP 3" not in rep[0]
    await database.close()


def test_days_rules():
    asyncio.run(scenario_days())


async def scenario_phases():
    """Fasi: /fase, giornate assegnate alla fase corrente, classifica di fase ed evento con le medaglie."""
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    upd, rep = make_update()
    await h.cmd_phase(upd, make_ctx(bot, cfg, database, ["1°", "turno"]))
    assert "Nessun evento in corso" in rep[0]
    eid = await database.create_event("Mondiale", ADMIN)
    upd, rep = make_update()
    await h.cmd_phase(upd, make_ctx(bot, cfg, database, ["1°", "turno"]))
    assert "Fase aperta: <b>1° turno</b>" in rep[0]
    f1 = (await database.current_phase(eid)).id

    d0 = datetime.now(TZ) + timedelta(hours=2)
    s1 = await database.create_session("G1", d0, ADMIN, [("A", "B")], event_id=eid)
    s2 = await database.create_session("G2", d0, ADMIN, [("C", "D")], event_id=eid)
    upd, rep = make_update()
    await h.cmd_phase(upd, make_ctx(bot, cfg, database, ["2°", "turno"]))
    f2 = (await database.current_phase(eid)).id
    s3 = await database.create_session("G3", d0, ADMIN, [("E", "F")], event_id=eid)
    assert [(await database.get_session(x)).phase_id for x in (s1, s2, s3)] == [f1, f1, f2]

    early = d0 - timedelta(hours=1)
    # G1: 1 oro, 2 argento (0 pt -> niente). G2: 2 oro. G3 (fase 2): 1 oro
    plan = {s1: {1: 1, 2: 2}, s2: {1: 2, 2: 1}, s3: {1: 1, 2: 2}}
    for k, (sid, picks) in enumerate(plan.items()):
        m = (await database.get_matches(sid))[0]
        await database.set_poll(m.id, f"f{k}", 50 + k)
        for uid, c in picks.items():
            await database.upsert_user(uid, f"user{uid}", "N", None)
            await database.record_vote(f"f{k}", uid, c, early)
        await database.set_winner(m.id, 1)

    upd, rep = make_update(user_id=PLAYER, chat_id=GROUP, chat_type="supergroup")
    bot.calls.clear()
    await h.cmd_ranking_phase(upd, make_ctx(bot, cfg, database, [str(f1), "txt"]))
    text = bot.calls[-1][1][1]
    assert "1° turno" in text and "@user1 – <b>3</b> - 🥇1\n" in text and "@user2 – <b>3</b> - 🥇1\n" in text

    bot.calls.clear()
    await h.cmd_ranking_event(upd, make_ctx(bot, cfg, database, ["txt"]))
    text = bot.calls[-1][1][1]
    assert "@user1 – <b>6</b> - 🥇2" in text and "@user2 – <b>3</b> - 🥇1" in text

    # Ranking WDC: /topic_ranking_wdc nel topic; ogni classifica di fase mandata nel gruppo rimpiazza
    # la classifica generale (evento) in quel topic: cancella la vecchia, manda la nuova con immagine e senza tag
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    upd.effective_message.is_topic_message, upd.effective_message.message_thread_id = True, 77
    await h.cmd_wdc_topic(upd, make_ctx(bot, cfg, database))
    assert await database.get_setting(f"wdc_topic:{GROUP}") == "77"
    ctx = make_ctx(bot, cfg, database)
    sent_ids = []
    for round_ in range(2):
        bot.calls.clear()
        upd, edits = make_cb(f"rk:f:{f1}:1:1", chat_id=GROUP, chat_type="supergroup")
        await h.cb_ranking(upd, ctx)
        kinds = [(c[0], c[2].get("message_thread_id")) for c in bot.calls if c[0] != "delete"]
        assert kinds == [("photo", None), ("msg", None), ("photo", 77), ("msg", 77)], kinds
        assert "Classifica fase" in bot.calls[0][2]["caption"] and "Classifica evento" in bot.calls[-2][2]["caption"]
        assert "@user1" in bot.calls[1][1][1] and "@" not in bot.calls[-1][1][1]  # generale senza tag
        assert [c[1][1] for c in bot.calls if c[0] == "delete"] == sent_ids
        sent_ids = [int(x) for x in (await database.get_setting(f"wdc_msgs:{GROUP}")).split(",")]
        assert len(sent_ids) == 2
    # /ranking_evento dall'admin va nel topic WDC e rimpiazza anch'essa
    bot.calls.clear()
    upd, edits = make_cb("rk:e:%d:0:0" % eid, chat_id=GROUP, chat_type="supergroup")
    await h.cb_ranking(upd, ctx)
    assert [c[1][1] for c in bot.calls if c[0] == "delete"] == sent_ids
    assert [(c[0], c[2].get("message_thread_id")) for c in bot.calls if c[0] != "delete"] == [("msg", 77)]
    # senza topic WDC la classifica di fase non tocca la generale
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup", text="/topic_ranking_wdc no")
    await h.cmd_wdc_topic(upd, make_ctx(bot, cfg, database, ["no"]))
    bot.calls.clear()
    upd, edits = make_cb(f"rk:f:{f1}:0:0", chat_id=GROUP, chat_type="supergroup")
    await h.cb_ranking(upd, ctx)
    assert [c[0] for c in bot.calls] == ["msg"] and "Classifica fase" in bot.calls[0][1][1]

    # /fase senza nome: elenco; /giornata_fase sposta G3 nella fase 1
    upd, rep = make_update()
    await h.cmd_phase(upd, make_ctx(bot, cfg, database, []))
    assert "1° turno · 2 giornate" in rep[0] and "2° turno · 1 giornata ← corrente" in rep[0]
    upd, rep = make_update()
    await h.cmd_session_phase(upd, make_ctx(bot, cfg, database, [str(s3), str(f1)]))
    assert "→ fase <b>1° turno</b>" in rep[0]
    rows = {r.user_id: r.score.medals for r in await database.ranking(phase_id=f1)}
    assert rows[1] == [2, 0, 0]

    # /giornata_fase con solo l'ID: tasti con le fasi; il tasto sposta e le medaglie seguono
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_session_phase(upd, make_ctx(bot, cfg, database, [str(s3)]))
    assert "Ora: <b>1° turno</b>" in rep[0]
    assert [b.callback_data for row in markups[0].inline_keyboard for b in row] == [
        f"gf:{s3}:{f1}", f"gf:{s3}:{f2}", f"gf:{s3}:0", "gf:x"]
    upd, edits = make_cb(f"gf:{s3}:{f2}")
    await h.cb_session_phase(upd, make_ctx(bot, cfg, database))
    assert "→ fase <b>2° turno</b>" in edits[0]
    assert {r.user_id: r.score.medals for r in await database.ranking(phase_id=f1)}[1] == [1, 0, 0]
    assert {r.user_id: r.score.medals for r in await database.ranking(phase_id=f2)}[1] == [1, 0, 0]
    # tasto 🔀 da /giornate: manda le fasi in un nuovo messaggio
    bot.calls.clear()
    upd, edits = make_cb(f"gf:{s1}")
    await h.cb_session_phase(upd, make_ctx(bot, cfg, database))
    assert "Sposta la giornata <b>#%d G1</b>" % s1 in bot.calls[-1][1][1]

    # /giornate: tasti 👀 e 🔀; nascondi G2 -> sparisce dall'elenco e compare in /giornate nascoste
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_sessions(upd, make_ctx(bot, cfg, database))
    datas = [b.callback_data for row in markups[0].inline_keyboard for b in row]
    assert f"gv:{s2}" in datas and f"gf:{s2}" in datas and "fase 1° turno" in rep[0]
    upd, edits = make_cb(f"gv:{s2}")
    upd.callback_query.message.reply_markup = markups[0]
    new_kb = []

    async def edit_kb(kb, **kw):
        new_kb.append(kb)
    upd.callback_query.edit_message_reply_markup = edit_kb
    await h.cb_session_hide(upd, make_ctx(bot, cfg, database))
    assert any(b.text == f"👀 Mostra #{s2}" for row in new_kb[0].inline_keyboard for b in row)
    upd, rep = make_update()
    await h.cmd_sessions(upd, make_ctx(bot, cfg, database))
    assert f"#{s2}</b>" not in rep[0] and f"#{s1}</b>" in rep[0] and "Giornate nascoste: 1" in rep[-1]
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_sessions(upd, make_ctx(bot, cfg, database, ["nascoste"]))
    assert f"#{s2}</b>" in rep[0] and f"#{s1}</b>" not in rep[0]
    assert markups[0].inline_keyboard[0][0].text == f"👀 Mostra #{s2}"
    upd, edits = make_cb(f"gv:{s2}")
    upd.callback_query.message.reply_markup = None
    await h.cb_session_hide(upd, make_ctx(bot, cfg, database))
    assert len(await database.list_sessions(15, hidden=False)) == 3
    await database.close()


def test_phases():
    asyncio.run(scenario_phases())


async def scenario_extras():
    """Domande extra: ✏️ su una partita, sondaggi in ordine dopo la partita, risultato con pareggio, +1 punto."""
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    eid = await database.create_event("Mondiale", ADMIN)
    start = datetime.now(TZ) + timedelta(hours=2)
    sid = await database.create_session("G1", start, ADMIN, [("Littler", "Humphries"), ("Price", "Smith")],
                                        event_id=eid, winner_poll=True)
    m1, m2, _w = await database.get_matches(sid)
    ctx = make_ctx(bot, cfg, database)

    # /extra: elenco con un tasto per partita (non per il sondaggio vincitore)
    upd, rep = make_update()
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_extras(upd, make_ctx(bot, cfg, database, [str(sid)]))
    assert "Domande extra ora: <b>0</b>" in rep[0]
    buttons = [b.callback_data for row in markups[0].inline_keyboard for b in row]
    assert buttons == [f"ex:m:{m1.id}", f"ex:m:{m2.id}", f"ex:ok:{sid}"]

    upd, edits = make_cb(f"ex:t:{m2.id}:180")
    await h.cb_extras(upd, ctx)
    upd, edits = make_cb(f"ex:t:{m1.id}:checkout")
    await h.cb_extras(upd, ctx)
    upd, edits = make_cb(f"ex:t:{m1.id}:avg")
    await h.cb_extras(upd, ctx)
    upd, edits = make_cb(f"ex:t:{m1.id}:avg")   # di nuovo: la toglie
    await h.cb_extras(upd, ctx)
    ms = await database.get_matches(sid)
    assert [m.label() for m in ms] == [
        "Littler - Humphries", "🔝 Chiusura + alta: Littler - Humphries",
        "Price - Smith", "💯 +180: Price - Smith", h.WINNER_LABEL]
    assert [m.position for m in ms if not m.is_extra] == [1, 2, 3]
    assert ms[1].options == ["Littler", "Humphries", "Pareggio"]

    # lancio: copertina col regolamento a giornate, sondaggi in ordine
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, [str(sid)]))
    cover = [c for c in bot.calls if c[0] == "photo"][-1][2]["caption"]
    assert "+3 punti" in cover and "domanda extra <b>+1</b>" in cover and "9 Dart" in cover
    polls = [c[1][1:3] for c in bot.calls if c[0] == "poll"]
    assert polls[1] == ("🔝 Chi fa la chiusura più alta?", ["Littler", "Humphries", "Pareggio"])
    assert polls[3] == ("💯 Chi fa più 180?", ["Price", "Smith", "Pareggio"])

    # una volta lanciata, la domanda non si toglie
    upd, edits = make_cb(f"ex:t:{m1.id}:checkout")
    await h.cb_extras(upd, ctx)
    assert any(m.kind == "checkout" for m in await database.get_matches(sid))

    ms = await database.get_matches(sid)
    early = start - timedelta(hours=1)
    await database.upsert_user(5, "user5", "N", None)
    for m, c in zip(ms, (1, 3, 1, 1, 1)):
        await database.record_vote(m.poll_id, 5, c, early)

    # risultati: la domanda extra ha i tasti dei giocatori + pareggio, niente punti
    kb = h._result_keyboard(ms[1], "s")
    assert [r[0].text for r in kb.inline_keyboard[:3]] == ["👉 Littler", "👉 Humphries", "🤝 Pareggio"]
    for m, w in zip(ms, (1, 3, 2, 2, 1)):
        upd, edits = make_cb(f"r:s:{m.id}:{w}")
        await h.cb_result(upd, ctx)
        if m.options:
            assert "Punti" not in edits[-1]
    rows = {r.user_id: r for r in await database.ranking(session_id=sid)}
    # Littler (3) + chiusura pari (1) + Littler vince l'evento (2); Price perde, 180 sbagliato
    assert rows[5].points == 3 + 1 + h.WINNER_POINTS
    line = h.match_line((await database.get_matches(sid))[1])
    assert line == "🔝 Chiusura + alta: <b>Pareggio</b>"
    assert h.match_line((await database.get_matches(sid))[3]) == "💯 +180: <b>Smith</b>"
    upd, rep = make_update()
    await h.cmd_matches(upd, make_ctx(bot, cfg, database, [str(sid)]))
    assert ("✓ 1. <b>Littler</b> - Humphries\n      🔝 Chiusura + alta: <b>Pareggio</b>\n"
            "✓ 2. Price - <b>Smith</b>\n      💯 +180: <b>Smith</b>\n✓ 3.") in rep[0]

    # eliminare la partita elimina anche la sua domanda extra e rinumera
    await database.delete_match(m1.id)
    assert [(m.position, m.label()) for m in await database.get_matches(sid)][:3:2] == [
        (1, "Price - Smith"), (2, h.WINNER_LABEL)]
    assert (await database.get_matches(sid))[1].label() == "💯 +180: Price - Smith"
    await database.close()


def test_extras():
    asyncio.run(scenario_extras())


def test_ping():
    # con indirizzo pubblico: tasti «🏓 Pong?» e «🌐 Apri sito» (link a /health, funziona anche col bot addormentato)
    markups = []
    upd, rep = make_update(markups=markups)
    asyncio.run(h.cmd_ping(upd, make_ctx(FakeBot(), NS(public_url="https://bot.example/"), None)))
    assert rep == ["🏓 pong"]
    buttons = markups[0].inline_keyboard[0]
    assert [(b.text, b.callback_data, b.url) for b in buttons] == [
        ("🏓 Pong?", "ping:pong", None), ("🌐 Apri sito", None, "https://bot.example/health")]
    # senza indirizzo pubblico (polling): solo «🏓 Pong?»
    markups.clear()
    upd, rep = make_update(markups=markups)
    asyncio.run(h.cmd_ping(upd, make_ctx(FakeBot(), NS(public_url=""), None)))
    assert [b.text for b in markups[0].inline_keyboard[0]] == ["🏓 Pong?"]
    # il tasto «🏓 Pong?» risponde con un avviso
    answers = []

    async def answer(text=None, **kw):
        answers.append(text)
    upd = NS(callback_query=NS(answer=answer))
    asyncio.run(h.cb_ping(upd, make_ctx(FakeBot(), None, None)))
    assert answers == ["🏓 pong: sono sveglio!"]


async def scenario_theme():
    import asyncpg
    from pdc import images
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings CASCADE")
    await con.close()
    database = await DB.connect(DSN, 5)
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    upd, rep = make_update()
    await h.cmd_theme(upd, make_ctx(FakeBot(), cfg, database, ["mondiale"]))
    assert "<b>mondiale</b>" in rep[0] and images.RED == images.THEMES["mondiale"]["RED"]
    assert await database.get_setting("theme") == "mondiale"
    png = images.ranking_image("T", "s", [(1, "A", 10, 4, 3, [2, 1, 0]), (2, "B", 5, 4, 2, None)])
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    await h.cmd_theme(upd, make_ctx(FakeBot(), cfg, database, ["classico"]))
    assert images.RED == images.THEMES["classico"]["RED"]
    await database.close()


def test_theme():
    asyncio.run(scenario_theme())


async def scenario_poll_notify():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    h.NOTIFY_PAUSE = 0
    SUPER = -1001234567890
    ON, LEFT, BLOCKED, OFF = 601, 602, 603, 604

    # chi attiva 🔔 da /impostazioni
    for uid in (ON, LEFT, BLOCKED, OFF):
        await database.upsert_user(uid, f"u{uid}", "Nome", None, SUPER, "left" if uid == LEFT else None)
        if uid != OFF:
            await h.cb_settings(make_cb("ntf:on", chat_id=uid, user_id=uid)[0], make_ctx(bot, cfg, database))
    assert await database.poll_notify_targets(SUPER) == [ON, BLOCKED]

    # /notifica prima del lancio
    upd, rep = make_update()
    await h.cmd_notify(upd, make_ctx(bot, cfg, database))
    assert "Uso: /notifica" in rep[0]

    ctx = make_ctx(bot, cfg, database)
    await h.new_session_start(make_update()[0], ctx)
    await h.new_session_name(make_update(text="Giorno 1")[0], ctx)
    await h.new_session_matches(make_update(text="Rossi - Bianchi\nVerdi - Neri")[0], ctx)
    start = datetime.now(TZ) + timedelta(hours=2)
    await h.new_session_time(make_update(text=start.strftime("%d/%m/%Y %H:%M"))[0], ctx)
    await h.new_session_confirm(make_cb("new:save")[0], ctx)
    upd, rep = make_update()
    await h.cmd_notify(upd, make_ctx(bot, cfg, database, ["1"]))
    assert "non è ancora stata lanciata" in rep[0]

    real_send = bot.send_message

    async def send_message(chat_id, text, **kw):
        if chat_id == BLOCKED:
            raise Forbidden("bot was blocked by the user")
        return await real_send(chat_id, text, **kw)
    bot.send_message = send_message

    bot.calls.clear()
    upd, rep = make_update(chat_id=SUPER, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, ["1"]))
    msgs = [c for c in bot.calls if c[0] == "msg"]
    assert [m[1][0] for m in msgs] == [ON, ADMIN], msgs     # avviso solo a chi ha 🔔, poi report all'admin
    text, kw = msgs[0][1][1], msgs[0][2]
    assert "Sondaggi pubblicati" in text and "Giorno 1" in text and "/impostazioni" in text
    first_poll = min(m.poll_message_id for m in await database.get_matches(1))
    btn = kw["reply_markup"].inline_keyboard[0][0]
    assert btn.url == f"https://t.me/c/1234567890/{first_poll}"
    assert "1 inviati, 1 non riusciti" in msgs[1][1][1]
    assert not await database.notify_polls(BLOCKED)         # chi ha bloccato il bot esce dagli avvisi

    # /notifica in privato: rimanda l'avviso (default: ultima giornata lanciata)
    bot.calls.clear()
    upd, rep = make_update()
    await h.cmd_notify(upd, make_ctx(bot, cfg, database))
    assert [c[1][0] for c in bot.calls if c[0] == "msg"] == [ON]
    assert "1 inviati" in rep[-1] and "non riusciti" not in rep[-1]
    # nel gruppo o da non admin: niente
    upd, rep = make_update(user_id=ON, chat_id=ON)
    await h.cmd_notify(upd, make_ctx(bot, cfg, database))
    assert rep == []
    await database.close()


def test_poll_notify():
    asyncio.run(scenario_poll_notify())


async def scenario_edit_exclude():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    sid = await database.create_session("Giorno 1", datetime.now(TZ) + timedelta(hours=3), ADMIN,
                                        [("Littler", "Humprhies"), ("Price", "Wade")], winner_poll=True)
    m1, m2, wm = await database.get_matches(sid)
    assert (await database.set_extra(m1.id, "180", True)) == "added"

    # prima del lancio: corregge e basta, niente domanda di rilancio
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_edit_match(upd, make_ctx(bot, cfg, database, [str(m1.id)]))
    assert f"/modifica_partita {m1.id} Littler - Humprhies" in rep[0]
    upd, rep = make_update(markups=markups)
    await h.cmd_edit_match(upd, make_ctx(bot, cfg, database, [str(m1.id), "Littler", "-", "Humphries"]))
    assert "ora: <b>1. Littler - Humphries</b>" in rep[0] and "non è ancora pubblicato" in rep[0], rep
    assert markups[-1] is None
    fam = await database.match_family(m1.id)
    assert fam[0].player2 == "Humphries" and fam[1].options == ["Littler", "Humphries", "Pareggio"]
    assert (await database.get_match(wm.id)).options == ["Littler", "Humphries", "Price", "Wade"]
    upd, rep = make_update()
    await h.cmd_edit_match(upd, make_ctx(bot, cfg, database, [str(wm.id), "A", "-", "B"]))
    assert "vince l'evento" in rep[0]

    # lancio e voti
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, [str(sid)]))
    m1, ex, m2, wm = await database.get_matches(sid)
    for u in (222, 333):
        await h.on_poll_answer(vote(m1.poll_id, u, [0]), make_ctx(bot, cfg, database))
        await h.on_poll_answer(vote(ex.poll_id, u, [1]), make_ctx(bot, cfg, database))
        await h.on_poll_answer(vote(m2.poll_id, u, [1]), make_ctx(bot, cfg, database))
        await h.on_poll_answer(vote(wm.poll_id, u, [1]), make_ctx(bot, cfg, database))

    # giocatore sbagliato: Wade -> Clayton, il sondaggio è nel gruppo e chiede se rilanciare
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_edit_match(upd, make_ctx(bot, cfg, database, [str(m2.id), "Price - Clayton"]))
    assert "rilanciare" in rep[0] and "<b>2</b> voti" in rep[0], rep
    assert [b.callback_data for b in markups[-1].inline_keyboard[0]] == [f"mp:{m2.id}:yes", f"mp:{m2.id}:no"]
    assert (await database.get_match(wm.id)).options == ["Littler", "Humphries", "Price", "Clayton"]
    # «No»: tutto resta com'è
    upd, edits = make_cb(f"mp:{m2.id}:no")
    await h.cb_edit_match(upd, make_ctx(bot, cfg, database))
    assert "nessun rilancio" in edits[0] and await database.match_votes(m2.id) == 2
    # «Sì»: vecchio sondaggio cancellato, voti cancellati, nuovo sondaggio con i nomi giusti
    n = len(bot.calls)
    upd, edits = make_cb(f"mp:{m2.id}:yes")
    await h.cb_edit_match(upd, make_ctx(bot, cfg, database))
    assert "1/1 pubblicati, 2 voti vecchi cancellati" in edits[0], edits
    new = bot.calls[n:]
    assert ("delete", (GROUP, m2.poll_message_id), {}) in new
    assert [c[1][1:3] for c in new if c[0] == "poll"] == [("🎯 Chi vince la partita?", ["Price", "Clayton"])]
    m2b = await database.get_match(m2.id)
    assert m2b.poll_id and m2b.poll_id != m2.poll_id and await database.match_votes(m2.id) == 0
    st, _ = await database.record_vote(m2.poll_id, 222, 1, datetime.now(timezone.utc))
    assert st == "unknown_poll"  # i voti sul vecchio sondaggio non contano più
    await h.on_poll_answer(vote(m2b.poll_id, 222, [1]), make_ctx(bot, cfg, database))
    assert await database.match_votes(m2.id) == 1

    # rilancio di una partita con domanda extra: escono entrambe
    await h.cmd_edit_match(make_update()[0], make_ctx(bot, cfg, database, [str(m1.id), "Littler - Van Gerwen"]))
    n = len(bot.calls)
    upd, edits = make_cb(f"mp:{m1.id}:yes")
    await h.cb_edit_match(upd, make_ctx(bot, cfg, database))
    assert "2/2 pubblicati, 4 voti vecchi cancellati" in edits[0], edits
    assert [c[1][1] for c in bot.calls[n:] if c[0] == "poll"] == ["🎯 Chi vince la partita?", "💯 Chi fa più 180?"]

    # /escludi_partita: conferma, poi voti cancellati e sondaggio chiuso; la partita resta
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_exclude_match(upd, make_ctx(bot, cfg, database, [str(wm.id)]))
    assert "<b>2</b> voti" in rep[0] and "resta nel programma" in rep[0], rep
    assert markups[-1].inline_keyboard[0][0].callback_data == f"esc:{wm.id}"
    n = len(bot.calls)
    upd, edits = make_cb(f"esc:{wm.id}")
    await h.cb_exclude_match(upd, make_ctx(bot, cfg, database))
    assert "cancellati 2 voti" in edits[0] and "chiuso" in edits[0], edits
    assert bot.calls[n][0] == "stop"
    assert await database.match_votes(wm.id) == 0 and await database.get_match(wm.id) is not None

    # dopo la chiusura: niente rilancio, suggerisce /escludi_partita
    await database.mark_closed(sid)
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_edit_match(upd, make_ctx(bot, cfg, database, [str(m2.id), "Price - Wade"]))
    assert "già chiusi" in rep[0] and f"/escludi_partita {m2.id}" in rep[0] and markups[-1] is None
    await database.close()


def test_edit_exclude():
    asyncio.run(scenario_edit_exclude())


async def scenario_poll_topic():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    TOPIC = 77

    def in_topic(upd, tid=TOPIC):
        upd.effective_message.is_topic_message = True
        upd.effective_message.message_thread_id = tid
        return upd

    # nel generale senza topic impostato: solo istruzioni (in privato all'admin)
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_poll_topic(upd, make_ctx(bot, cfg, database))
    assert bot.calls[-1][1][0] == ADMIN and "Nessun topic" in bot.calls[-1][1][1]
    # un non admin non può impostarlo
    upd, _ = make_update(user_id=PLAYER, chat_id=GROUP, chat_type="supergroup")
    await h.cmd_poll_topic(in_topic(upd), make_ctx(bot, cfg, database))
    assert await h.poll_topic(make_ctx(bot, cfg, database), GROUP) is None
    # l'admin lo scrive dentro il topic POLL GAME
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_poll_topic(in_topic(upd), make_ctx(bot, cfg, database))
    assert "questo topic" in bot.calls[-1][1][1]
    assert await h.poll_topic(make_ctx(bot, cfg, database), GROUP) == TOPIC

    eid = await database.create_event("Mondiale", ADMIN)
    start = datetime.now(TZ) + timedelta(hours=2)
    sid = await database.create_session("Giorno 1", start, ADMIN, [("A", "B"), ("C", "D")], event_id=eid)

    # /lancia_sondaggi scritto nel generale: niente mute, copertina e sondaggi nel topic
    n = len(bot.calls)
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, [str(sid)]))
    calls = bot.calls[n:]
    assert [c[0] for c in calls] == ["photo", "poll", "poll", "msg"], calls
    assert all(c[2].get("message_thread_id") == TOPIC for c in calls[:3])
    assert calls[3][1][0] == ADMIN  # report in privato

    # classifica pubblicata dall'admin dal privato: nel topic; un utente nel generale la riceve lì
    n = len(bot.calls)
    upd, edits = make_cb(f"rk:s:{sid}:0:0:go")
    await h.cb_ranking(upd, make_ctx(bot, cfg, database))
    assert "mandata" in edits[-1]
    assert all(c[1][0] == GROUP and c[2].get("message_thread_id") == TOPIC for c in bot.calls[n:])
    n = len(bot.calls)
    upd, _ = make_update(user_id=PLAYER, chat_id=GROUP, chat_type="supergroup")
    await h.cmd_ranking_session(upd, make_ctx(bot, cfg, database, [str(sid), "txt"]))
    assert bot.calls[n:] and all("message_thread_id" not in c[2] for c in bot.calls[n:])

    # chiusura: messaggio nel topic
    n = len(bot.calls)
    await h._close_session(make_ctx(bot, cfg, database), await database.get_session(sid), manual=True)
    closing = [c for c in bot.calls[n:] if c[0] == "msg"]
    assert "chiusi" in closing[-1][1][1] and closing[-1][2]["message_thread_id"] == TOPIC

    # /topic_sondaggi no: si torna al generale, con il mute
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_poll_topic(upd, make_ctx(bot, cfg, database, ["no"]))
    assert await h.poll_topic(make_ctx(bot, cfg, database), GROUP) is None
    sid2 = await database.create_session("Giorno 2", start, ADMIN, [("E", "F")], event_id=eid)
    n = len(bot.calls)
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, [str(sid2)]))
    assert [c[0] for c in bot.calls[n:]] == ["perms", "photo", "poll", "perms", "msg"]
    assert all("message_thread_id" not in c[2] for c in bot.calls[n:])

    # /topic_partite: /partite nel gruppo va nel suo topic, senza le domande extra (in privato restano)
    sid3 = await database.create_session("Giorno 3", start, ADMIN, [("G", "H")], event_id=eid)
    m3 = (await database.get_matches(sid3))[0]
    assert await database.set_extra(m3.id, "180", True) == "added"
    private_text = await h._matches_text(make_ctx(bot, cfg, database), await database.get_session(sid3))
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_poll_topic(in_topic(upd), make_ctx(bot, cfg, database))
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_matches_topic(in_topic(upd, 88), make_ctx(bot, cfg, database))
    assert "partite" in bot.calls[-1][1][1] and bot.calls[-1][1][0] == ADMIN
    upd, edits = make_cb(f"ptg:{sid3}")
    await h.cb_matches_to_group(upd, make_ctx(bot, cfg, database))
    sent = bot.calls[-1]
    assert sent[0] == "msg" and sent[1][0] == GROUP and sent[2]["message_thread_id"] == 88, sent
    assert "G" in sent[1][1] and sent[1][1] != private_text and len(sent[1][1]) < len(private_text)
    # tolto /topic_partite si torna al topic sondaggi
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_matches_topic(upd, make_ctx(bot, cfg, database, ["no"]))
    upd, edits = make_cb(f"ptg:{sid3}")
    await h.cb_matches_to_group(upd, make_ctx(bot, cfg, database))
    assert bot.calls[-1][2]["message_thread_id"] == TOPIC

    # /topic_ranking: classifiche e podio pubblicati dall'admin vanno nel suo topic
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_ranking_topic(in_topic(upd, 99), make_ctx(bot, cfg, database))
    assert "classifiche" in bot.calls[-1][1][1] and bot.calls[-1][1][0] == ADMIN
    n = len(bot.calls)
    upd, edits = make_cb(f"rk:s:{sid}:0:0:go")
    await h.cb_ranking(upd, make_ctx(bot, cfg, database))
    assert bot.calls[n:] and all(c[1][0] == GROUP and c[2].get("message_thread_id") == 99 for c in bot.calls[n:])
    n = len(bot.calls)
    upd, edits = make_cb(f"fin:{eid}")
    await h.cb_final_ranking(upd, make_ctx(bot, cfg, database))
    assert bot.calls[n:] and all(c[2].get("message_thread_id") == 99 for c in bot.calls[n:])
    # /partite resta nel suo topic
    upd, edits = make_cb(f"ptg:{sid3}")
    await h.cb_matches_to_group(upd, make_ctx(bot, cfg, database))
    assert bot.calls[-1][2]["message_thread_id"] == TOPIC
    # tolto /topic_ranking si torna al topic sondaggi
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_ranking_topic(upd, make_ctx(bot, cfg, database, ["no"]))
    n = len(bot.calls)
    upd, edits = make_cb(f"rk:s:{sid}:0:0:go")
    await h.cb_ranking(upd, make_ctx(bot, cfg, database))
    assert all(c[2].get("message_thread_id") == TOPIC for c in bot.calls[n:])
    await database.close()


def test_poll_topic():
    asyncio.run(scenario_poll_topic())


async def scenario_stats():
    """/stats: sondaggi aperti/chiusi e votanti dell'ultima giornata, voti per sondaggio, giornate da lanciare."""
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    ctx = make_ctx(bot, cfg, database)

    # niente giornate
    upd, rep = make_update()
    await h.cmd_stats(upd, ctx)
    assert "Nessuna giornata lanciata" in rep[0] and "nessuna giornata" in rep[0]

    eid = await database.create_event("Mondiale", ADMIN)
    start = datetime.now(TZ) + timedelta(hours=2)
    s1 = await database.create_session("G1", start - timedelta(hours=1), ADMIN, [("Littler", "Humphries")], event_id=eid)
    s2 = await database.create_session("G2", start, ADMIN, [("Price", "Smith"), ("Wade", "Aspinall")], event_id=eid)
    s3 = await database.create_session("G3", start + timedelta(days=1), ADMIN, [("A", "B"), ("C", "D")], event_id=eid)
    for sid in (s1, s2):
        upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
        await h.cmd_launch(upd, make_ctx(bot, cfg, database, [str(sid)]))
    (g1,) = await database.get_matches(s1)
    m1, m2 = await database.get_matches(s2)
    early = datetime.now(timezone.utc)
    for u in (5, 6, 7):
        await database.upsert_user(u, f"user{u}", "N", None)
    await database.record_vote(g1.poll_id, 5, 1, early)
    await database.record_vote(m1.poll_id, 5, 1, early)
    await database.record_vote(m2.poll_id, 5, 2, early)
    await database.record_vote(m1.poll_id, 6, 1, early)
    await database.record_vote(m1.poll_id, 7, 2, early)
    await database.mark_closed(s1)

    # nel gruppo: il comando sparisce e la risposta arriva in privato
    bot.calls.clear()
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_stats(upd, ctx)
    assert rep == [] and [c[1][0] for c in bot.calls if c[0] == "msg"] == [ADMIN]
    # non admin: niente
    upd, rep = make_update(user_id=PLAYER)
    await h.cmd_stats(upd, ctx)
    assert rep == []

    upd, rep = make_update()
    await h.cmd_stats(upd, ctx)
    t = rep[0]
    assert f"Giornata #{s2}</b>\nG2" in t and "🟢 <b>2 sondaggi aperti</b>" in t
    assert f"Votanti: 3</b>\n• +2 rispetto alla #{s1} (1)" in t
    assert "• 1 hanno votato tutti i 2 sondaggi" in t
    assert "• 2 al primo voto in assoluto" in t
    assert "<b>1. Price - Smith</b>\n🗳 3 voti · 67% – 33%" in t
    assert "<b>2. Wade - Aspinall</b>\n🗳 1 voto · 0% – 100%" in t
    assert "Da lanciare: 1 giornata</b>\n2 sondaggi" in t and f"• #{s3} · " in t
    assert f"• #{s1}: 1" in t  # risultato da inserire nella giornata chiusa
    assert "🏆 <b>Mondiale</b>\n• 2 giornate lanciate\n• 3 votanti diversi\n• 5 voti" in t

    # /stats ID: giornata chiusa
    upd, rep = make_update()
    await h.cmd_stats(upd, make_ctx(bot, cfg, database, [str(s1)]))
    assert "🔒 <b>1 sondaggi chiusi</b>" in rep[0] and "Votanti: 1</b>" in rep[0]
    assert f"• #{s2} · chiudono" in rep[0]  # l'altra giornata aperta
    await database.close()


def test_stats():
    asyncio.run(scenario_stats())


async def scenario_add_vote():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    sid = await database.create_session("Sera", datetime.now(TZ) + timedelta(hours=3), ADMIN,
                                        [("Littler", "Humphries"), ("Price", "Wade")], winner_poll=True)
    upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_launch(upd, make_ctx(bot, cfg, database, [str(sid)]))
    m1, m2, wm = await database.get_matches(sid)
    await h.on_poll_answer(vote(m1.poll_id, 222, [0]), make_ctx(bot, cfg, database))  # player222 conosciuto
    await database.upsert_user(444, "mario_r", "Mario", "Rossi", GROUP)

    # non admin: niente
    upd, rep = make_update(user_id=999, chat_id=999)
    await h.cmd_add_vote(upd, make_ctx(bot, cfg, database, ["@mario_r"]))
    assert rep == []
    # nel gruppo: rimanda al privato
    upd, rep = make_update(chat_id=GROUP, chat_type="supergroup")
    await h.cmd_add_vote(upd, make_ctx(bot, cfg, database, ["@mario_r"]))
    assert "in privato" in rep[0]
    # utente sconosciuto
    upd, rep = make_update()
    await h.cmd_add_vote(upd, make_ctx(bot, cfg, database, ["@nessuno"]))
    assert "Non trovo" in rep[0] and "registrati" in rep[0]

    # @username (maiuscole indifferenti): elenco partite aperte
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_add_vote(upd, make_ctx(bot, cfg, database, ["@Mario_R"]))
    assert "@mario_r" in rep[0] and "Sera" in rep[0], rep
    kb = markups[-1].inline_keyboard
    assert [r[0].callback_data for r in kb] == [f"av:444:m:{m1.id}", f"av:444:m:{m2.id}", f"av:444:m:{wm.id}", "av:444:g", "av:444:end"]
    assert kb[0][0].text.startswith("▫️ 1. Littler - Humphries")

    # tocca la partita → bottoni giocatori → voto salvato
    upd, edits = make_cb(f"av:444:m:{m1.id}")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert "Chi ha votato" in edits[0] and "Ha già votato" not in edits[0]
    upd, edits = make_cb(f"av:444:v:{m1.id}:2")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert "Salvato" in edits[0] and "Humphries" in edits[0], edits
    assert await database.user_votes(444, [m1.id]) == {m1.id: 2}
    # sondaggio vincitore: opzione 4
    upd, edits = make_cb(f"av:444:v:{wm.id}:4")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert "Wade" in edits[0]
    # opzione fuori range: ignorata
    upd, edits = make_cb(f"av:444:v:{m2.id}:3")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert edits == [] and await database.user_votes(444, [m2.id]) == {}

    # già votato: avviso sovrascrittura, poi sovrascrive
    upd, edits = make_cb(f"av:444:m:{m1.id}")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert "Ha già votato <b>Humphries</b>" in edits[0]
    upd, edits = make_cb(f"av:444:v:{m1.id}:1")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert await database.user_votes(444, [m1.id]) == {m1.id: 1}

    # sondaggi chiusi (chiusura anticipata) ma partite senza risultato: si può ancora votare
    await database.mark_closed(sid)
    upd, edits = make_cb(f"av:444:v:{m2.id}:1")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert "Salvato" in edits[0] and "sondaggi chiusi" in edits[0], edits
    assert await database.user_votes(444, [m2.id]) == {m2.id: 1}

    # con il risultato inserito la partita esce dall'elenco iniziale; conta in classifica
    await database.set_winner(m1.id, 1)
    rows = await database.ranking(session_id=sid)
    assert any(r.user_id == 444 and r.points > 0 for r in rows), rows
    before = next(r.points for r in rows if r.user_id == 444)
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_add_vote(upd, make_ctx(bot, cfg, database, ["444"]))
    assert [r[0].callback_data for r in markups[-1].inline_keyboard] == [
        f"av:444:m:{m2.id}", f"av:444:m:{wm.id}", "av:444:g", "av:444:end"]

    # 📂 Partite con risultato → giornata → partita col risultato: voto cambiato, punti ricalcolati
    upd, edits = make_cb("av:444:g")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert "Scegli la giornata" in edits[0]
    upd, edits = make_cb(f"av:444:s:{sid}")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert "🏁 = risultato inserito" in edits[0], edits
    upd, edits = make_cb(f"av:444:m:{m1.id}")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert "Risultato già inserito: <b>Littler</b>" in edits[0], edits
    upd, edits = make_cb(f"av:444:v:{m1.id}:2")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert "punti ricalcolati" in edits[0] and "risultato inserito" in edits[0], edits
    assert await database.user_votes(444, [m1.id]) == {m1.id: 2}
    after = next((r.points for r in await database.ranking(session_id=sid) if r.user_id == 444), 0)
    assert after < before, (before, after)
    # il voto aggiunto resta prima della chiusura: una correzione d'orario non lo cancella
    async with database.pool.acquire() as con:
        va = await con.fetchval("SELECT voted_at FROM votes WHERE match_id = $1 AND user_id = 444", m1.id)
    s1 = await database.get_session(sid)
    assert va < s1.starts_at - timedelta(minutes=5)

    # Fine: riepilogo
    upd, edits = make_cb("av:444:end")
    await h.cb_add_vote(upd, make_ctx(bot, cfg, database))
    assert "2/2" in edits[0] and "Price" in edits[0], edits

    # per nome, più risultati → scelta
    await database.upsert_user(555, None, "Mario", "Bianchi", GROUP)
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_add_vote(upd, make_ctx(bot, cfg, database, ["mario"]))
    assert "più utenti" in rep[0]
    assert sorted(r[0].callback_data for r in markups[-1].inline_keyboard) == ["av:444", "av:555"]

    # tutti i risultati inseriti: elenco vuoto, resta 📂 Partite con risultato
    await database.set_winner(m2.id, 1)
    await database.set_winner(wm.id, 1)
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_add_vote(upd, make_ctx(bot, cfg, database, ["@mario_r"]))
    assert "Nessuna partita senza risultato" in rep[0], rep
    assert [r[0].callback_data for r in markups[-1].inline_keyboard] == ["av:444:g", "av:444:end"]
    await database.close()


def test_add_vote():
    asyncio.run(scenario_add_vote())


async def scenario_profile_pics():
    import asyncpg
    import io
    from PIL import Image
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS player_photos, bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    ctx = make_ctx(bot, cfg, database)

    # senza tabellone: niente elenco
    markups = []
    upd, rep = make_update(markups=markups)
    await h.cmd_profile_pics(upd, ctx)
    assert "/tabellone_imposta" in rep[0] and markups[0] is None

    ev = await database.create_event("Mondiale test", ADMIN)
    await database.save_bracket(ev, None, [[1, "Zeno Rossi", "ITA"], [None, "Anna Bianchi", "NED"],
                                           [2, "Ugo Smith", "ENG"], [None, "Ivo Smith", "SCO"]])
    upd, rep = make_update(markups=markups)
    await h.cmd_profile_pics(upd, ctx)
    assert "con foto: <b>0</b>" in rep[0] and "senza: <b>4</b>" in rep[0]
    labels = [b.text for row in markups[-1].inline_keyboard for b in row]
    assert labels == ["❌ Bianchi", "❌ Rossi", "❌ I. Smith", "❌ U. Smith"], labels  # per cognome

    # tocco un giocatore -> chiede la foto
    upd, _ = make_cb("pp:s:zenorossi")
    await h.cb_profile_pics(upd, ctx)
    assert "Carica foto di <b>Zeno Rossi</b>" in bot.calls[-1][1][1]

    # mando la foto come file (PNG trasparente)
    pic = Image.new("RGBA", (300, 400), (0, 0, 0, 0))
    pic.paste((200, 30, 30, 255), (50, 20, 250, 400))
    buf = io.BytesIO()
    pic.save(buf, format="PNG")
    data = buf.getvalue()

    async def get_file():
        async def download_as_bytearray():
            return bytearray(data)
        return NS(download_as_bytearray=download_as_bytearray)

    upd, rep = make_update()
    upd.effective_message.photo = None
    upd.effective_message.document = NS(mime_type="image/png", get_file=get_file)
    await h.on_photo(upd, ctx)
    assert "Foto di <b>Zeno Rossi</b> salvata" in rep[0], rep
    saved = await database.get_player_photo("zenorossi")
    assert Image.open(io.BytesIO(saved)).size == (200, 380)  # ritagliata sulla parte non trasparente
    assert "pic_for" not in ctx.user_data

    upd, rep = make_update(markups=markups)
    await h.cmd_profile_pics(upd, ctx)
    assert "con foto: <b>1</b>" in rep[0]
    assert "✅ Rossi" in [b.text for row in markups[-1].inline_keyboard for b in row]
    # nella partita basta il cognome; Smith è di due giocatori -> nessuna foto
    assert await h._player_photo(ctx, "Rossi") == saved
    assert await h._player_photo(ctx, "Smith") is None

    # immagine VS: bandiera dal tabellone, foto dal DB
    s = await database.create_session("G1", datetime(2026, 12, 11, 20, 0, tzinfo=TZ), ADMIN,
                                      [("Rossi", "Anna Bianchi")], ev)
    m = (await database.get_matches(s))[0]
    assert await h._vs_top(ctx, await database.get_session(s)) == "ven 11 dicembre"
    await h._send_vs_image(ctx, GROUP, m, "ven 11 dicembre", {})
    assert len(bot.vs) == 1

    # zip con tutte le foto: la caricata in caricate/, le altre del repository
    import zipfile
    upd, _ = make_update()
    await h.cmd_download_pics(upd, ctx)
    name, (chat, doc), kw = bot.calls[-1]
    assert name == "document" and kw["filename"] == "foto-giocatori.zip"
    z = zipfile.ZipFile(io.BytesIO(doc))
    assert z.read("caricate/zenorossi.webp") == saved
    assert len([n for n in z.namelist() if n.startswith("repository/")]) == len(h.photos.bundled())
    assert "1 caricate da te" in kw["caption"]

    # tolgo la foto caricata
    upd, _ = make_cb("pp:x:zenorossi")
    await h.cb_profile_pics(upd, ctx)
    assert "Tolta la foto" in bot.calls[-1][1][1]
    assert await database.get_player_photo("zenorossi") is None

    # una foto mandata senza aver scelto un giocatore torna all'OCR (qui: nessuna scelta in corso)
    assert await h._save_profile_pic(upd, ctx) is False
    await database.close()


def test_profile_pics():
    asyncio.run(scenario_profile_pics())


async def scenario_my_votes():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS bot_settings, phases, suggestions, brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()

    # mai votato
    upd, rep = make_update(user_id=PLAYER, chat_id=PLAYER)
    await h.cmd_my_votes(upd, make_ctx(bot, cfg, database))
    assert "Non hai ancora votato" in rep[0]

    ev = await database.create_event("Mondiale", ADMIN)  # nuovo evento: regolamento a giornate
    day = datetime(2026, 12, 19, 14, 0, tzinfo=TZ)
    s1 = await database.create_session("Giornata 1", day, ADMIN, [("Littler", "Kist"), ("Wade", "Woodhouse")], event_id=ev)
    s2 = await database.create_session("Giornata 2", day + timedelta(days=1), ADMIN, [("Price", "Searle")], event_id=ev)
    m1, m2 = await database.get_matches(s1)
    assert await database.set_extra(m1.id, "180", True) == "added"
    x1 = next(m for m in await database.get_matches(s1) if m.kind)
    (m3,) = await database.get_matches(s2)
    s3 = await database.create_session("Futura", datetime(2099, 1, 1, 14, 0, tzinfo=TZ), ADMIN, [("A", "B")], event_id=ev)
    (m4,) = await database.get_matches(s3)
    for uid in (PLAYER, 301, 302, 303, 304):
        await database.upsert_user(uid, f"u{uid}", "N", None, GROUP)
    con = await asyncpg.connect(DSN)
    # Wade vince: lo vota solo PLAYER (1 su 5 < 25%) → Sensitivo
    rows = [(m1.id, PLAYER, 1), (x1.id, PLAYER, 1), (m2.id, PLAYER, 1), (m3.id, PLAYER, 2), (m4.id, PLAYER, 1)]
    rows += [(m2.id, u, 2) for u in (301, 302, 303, 304)] + [(m1.id, 301, 2)]
    await con.executemany("INSERT INTO votes (match_id, user_id, choice) VALUES ($1, $2, $3)", rows)
    await con.close()
    await database.set_winner(m1.id, 1, 3, 0)
    await database.set_winner(x1.id, 2)
    await database.set_winner(m2.id, 1, 3, 1)

    # giornata di oggi (l'ultima non futura): Giornata 2, senza risultati; tasti per le altre, niente 📅 Oggi
    markups = []
    upd, rep = make_update(user_id=PLAYER, chat_id=PLAYER, markups=markups)
    await h.cmd_my_votes(upd, make_ctx(bot, cfg, database))
    assert "Giornata 2" in rep[0] and "[ x ] Price vs <b>Searle</b>" in rep[0], rep
    kb = markups[0].inline_keyboard
    assert len(kb) == 1 and [b.callback_data for b in kb[0]] == [f"mv:{s1}", "mv:x", f"mv:{s3}"]
    assert kb[0][1].text == "2/3"

    upd, edits = make_cb(f"mv:{s1}", chat_id=PLAYER, user_id=PLAYER)
    await h.cb_my_votes(upd, make_ctx(bot, cfg, database))
    t = edits[0]
    assert "🗳 <b>I miei voti – Mondiale</b>" in t and "📅 <b>Giornata 1 – sab 19/12</b>" in t, t
    assert "[ +3 ] <b>Littler</b> 3 vs 0 Kist" in t
    assert "      [ 0 ] 💯 +180: <b>Littler</b>" in t
    assert "[ +5 🧙‍♂️ ] <b>Wade</b> 3 vs 1 Woodhouse" in t
    assert "<b>Totale giornata: 8 pt</b> (2 giuste su 3)" in t, t
    # su un'altra giornata compare 📅 Oggi, che riporta alla Giornata 2
    _, kb = await h._my_votes_page(make_ctx(bot, cfg, database), PLAYER, s1)
    rows = kb.inline_keyboard
    assert [b.callback_data for b in rows[0]] == ["mv:x", f"mv:{s2}"]
    assert rows[1][0].text == "📅 Oggi" and rows[1][0].callback_data == f"mv:{s2}"

    # nel gruppo: il comando sparisce e la risposta arriva in privato
    upd, rep = make_update(user_id=PLAYER, chat_id=GROUP, chat_type="supergroup")
    await h.cmd_my_votes(upd, make_ctx(bot, cfg, database))
    assert rep == []
    assert bot.calls[-1][0] == "msg" and bot.calls[-1][1][0] == PLAYER and "Giornata 2" in bot.calls[-1][1][1], bot.calls[-1]
    await database.close()


def test_my_votes():
    asyncio.run(scenario_my_votes())
