"""Pick your Premier League: post nel topic, scelte in privato (max 10), messaggio con i voti che si aggiorna."""
import asyncio

import pytest

from pdc import handlers as h
from pdc import images, premier
from pdc.config import Config
from pdc.db import DB
from tests.test_flow import ADMIN, DSN, GROUP, PLAYER, TZ, FakeBot, make_cb, make_ctx, make_update


def buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


def test_lista_e_testi():
    assert len(premier.RANKING) == 60 and len(set(premier.NAMES)) == 61 and len(premier.KEYS) == 61
    assert premier.ordered("r")[-1] == "Beau Greaves" and "Beau Greaves" in premier.ordered("a")
    assert premier.label("Ross Smith") == "R. Smith" and premier.label("Michael van Gerwen") == "van Gerwen"
    alpha = premier.ordered("a")
    assert alpha[0] == "Gary Anderson" and premier.ordered("r")[0] == "Luke Littler"
    kb = premier.picker_kb(["Luke Littler"], "r")
    b = buttons(kb)
    assert len(b) == 63 and b[-3].text == "Greaves" and b[0].text == "✅ 1. Littler" and b[1].text == "2. van Veen"
    assert all(len(x.callback_data.encode()) <= 64 for x in b)
    assert "0/10" in premier.picker_text([])
    t = premier.board_text(4, [("Gian van Veen", 6), ("Luke Littler", 10), ("Luke Humphries", 6), ("Rob Cross", 1)])
    assert t.index("1) Luke Littler: <b>10</b> voti") < t.index("2) Gian van Veen") < t.index("2) Luke Humphries")
    assert "4) Rob Cross: <b>1</b> voto" in t and "Votanti: <b>4</b>" in t
    assert len(premier.board_text(200, [(n, 199) for n in premier.NAMES])) < 4096


def test_immagine():
    png = images.premier_image()
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and png[16:24] == (1280).to_bytes(4, "big") + (800).to_bytes(4, "big")


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL non impostato")
def test_flusso():
    async def scenario():
        import asyncpg
        con = await asyncpg.connect(DSN)
        await con.execute("DROP TABLE IF EXISTS premier_picks, bot_settings, about_me, phases, suggestions, "
                          "brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, "
                          "matches, sessions, events, group_members, users CASCADE")
        await con.close()
        cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                     port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL",
                     mute_mode="invio")
        database = await DB.connect(DSN, 5)
        bot = FakeBot()
        ctx = make_ctx(bot, cfg, database)

        # admin nel gruppo, dentro il topic: immagine con tasto + messaggio voti, salvato
        upd, _ = make_update(chat_id=GROUP, chat_type="supergroup")
        upd.effective_message.is_topic_message = True
        upd.effective_message.message_thread_id = 77
        await h.cmd_premier(upd, ctx)
        photo, board = bot.calls[0], bot.calls[1]
        assert photo[0] == "photo" and photo[1] == (GROUP,) and photo[2]["message_thread_id"] == 77
        assert buttons(photo[2]["reply_markup"])[0].url == "https://t.me/pdc_test_bot?start=pyp"
        assert board[0] == "msg" and "Votanti: <b>0</b>" in board[1][1] and board[2]["message_thread_id"] == 77
        where = await database.get_setting(h.PYP_BOARD)
        assert where.startswith(f"{GROUP}:")

        # un non admin nel gruppo non pubblica nulla
        n = len(bot.calls)
        upd, _ = make_update(user_id=PLAYER, chat_id=GROUP, chat_type="supergroup")
        await h.cmd_premier(upd, ctx)
        assert len(bot.calls) == n

        # il giocatore apre il deep link: 0/10 e i 60 giocatori in ordine alfabetico
        mk = []
        upd, rep = make_update(user_id=PLAYER, chat_id=PLAYER, markups=mk)
        await h.cmd_start(upd, make_ctx(bot, cfg, database, ["pyp"]))
        assert "0/10" in rep[0] and buttons(mk[0])[0].text == "Anderson"

        answers = []

        def cb(data, user=PLAYER):
            upd, edits = make_cb(data, chat_id=user, user_id=user)

            async def answer(text=None, show_alert=False):
                answers.append((text, show_alert))
            upd.callback_query.answer = answer
            return upd, edits

        for name in premier.NAMES[:10]:
            upd, edits = cb(f"pyp:t:{premier.photos.name_key(name)[:40]}:a")
            await h.cb_premier(upd, ctx)
        assert "10/10" in edits[0] and "✅" in edits[0]
        assert bot.calls[-1][0] == "edit" and "Votanti: <b>1</b>" in bot.calls[-1][1][0]
        assert "1) Luke Littler: <b>1</b> voto" in bot.calls[-1][1][0]
        # l'11° no: popup
        upd, edits = cb(f"pyp:t:{premier.photos.name_key(premier.NAMES[20])}:a")
        await h.cb_premier(upd, ctx)
        assert answers[-1][1] is True and "10" in answers[-1][0] and not edits
        assert len(await database.premier_picks(PLAYER)) == 10
        # toglierne uno e cambiare ordine
        upd, edits = cb("pyp:t:lukelittler:r")
        await h.cb_premier(upd, ctx)
        assert "9/10" in edits[0] and "Luke Littler" not in bot.calls[-1][1][0]
        upd, edits = cb("pyp:o:r")
        await h.cb_premier(upd, ctx)
        assert "9/10" in edits[0]

        # un secondo votante
        await database.upsert_user(ADMIN, "a", "A", None)
        upd, edits = cb("pyp:t:gianvanveen:a", user=ADMIN)
        await h.cb_premier(upd, ctx)
        text = bot.calls[-1][1][0]
        assert "Votanti: <b>2</b>" in text and "1) Gian van Veen: <b>2</b> voti" in text

        # chiuse: niente più cambi
        upd, _ = make_update(chat_id=ADMIN)
        await h.cmd_premier(upd, make_ctx(bot, cfg, database, ["chiudi"]))
        upd, edits = cb("pyp:t:robcross:a")
        await h.cb_premier(upd, ctx)
        assert "chiuse" in answers[-1][0] and not edits and len(await database.premier_picks(PLAYER)) == 9
        await database.pool.close()

    asyncio.run(scenario())
