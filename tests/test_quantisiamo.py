"""/quantisiamo, domande in privato e /stats_chisiamo (Postgres vero, come test_flow)."""
import asyncio

import pytest

from pdc import handlers as h
from pdc.config import Config
from pdc.db import DB
from tests.test_flow import ADMIN, DSN, GROUP, PLAYER, TZ, FakeBot, make_cb, make_ctx, make_update

pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL non impostato")


def buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


async def scenario():
    import asyncpg
    con = await asyncpg.connect(DSN)
    await con.execute("DROP TABLE IF EXISTS about_me, brackets, feedback_answers, feedback_options, "
                      "feedback_questions, feedback_pools, votes, matches, sessions, events, group_members, "
                      "users CASCADE")
    await con.close()
    cfg = Config(bot_token="1:x", database_url=DSN, admin_ids=frozenset({ADMIN}), tz=TZ, public_url=None,
                 port=0, webhook_secret="s", close_minutes_before=5, cover_title="PDC180 POLL", mute_mode="invio")
    database = await DB.connect(DSN, 5)
    bot = FakeBot()
    ctx = make_ctx(bot, cfg, database)

    # admin in privato: anteprima (foto con il tasto deep link) + conferma
    mk = []
    upd, rep = make_update(markups=mk)
    await h.cmd_about_post(upd, ctx)
    name, a, kw = bot.calls[-1]
    assert name == "photo" and a == (ADMIN,) and "Quanti siamo" in kw["caption"]
    assert buttons(kw["reply_markup"])[0].url == "https://t.me/pdc_test_bot?start=chisiamo"
    assert "Anteprima" in rep[0] and [b.callback_data for b in buttons(mk[0])] == ["qs:go", "qs:no"]

    # 📣 Manda nel gruppo: il gruppo è quello visto più di recente
    await database.upsert_user(PLAYER, "p", "P", None, GROUP)
    upd, edits = make_cb("qs:go")
    await h.cb_about_post(upd, ctx)
    assert bot.calls[-1][0] == "photo" and bot.calls[-1][1] == (GROUP,) and "Mandato" in edits[0]
    # un non admin non può
    upd, edits = make_cb("qs:go", chat_id=PLAYER, user_id=PLAYER)
    n = len(bot.calls)
    await h.cb_about_post(upd, ctx)
    assert len(bot.calls) == n

    # nessuna risposta ancora
    upd, rep = make_update()
    await h.cmd_about_stats(upd, ctx)
    assert "Nessuna risposta" in rep[0]

    # il giocatore apre il deep link: riepilogo tutto ⏳ e domanda regione
    mk = []
    upd, rep = make_update(user_id=PLAYER, chat_id=PLAYER, markups=mk)
    await h.cmd_start(upd, make_ctx(bot, cfg, database, ["chisiamo"]))
    assert rep[0].count("⏳") == 3 and "Di che regione" in rep[0]
    regions = buttons(mk[0])
    assert len(regions) == 21 and regions[-1].text == "🌍 Estero"
    lomb = next(b for b in regions if b.text == "Lombardia")

    upd, edits = make_cb(lomb.callback_data, chat_id=PLAYER, user_id=PLAYER)
    await h.cb_about_answer(upd, ctx)
    assert "Regione: <b>Lombardia</b> ✅" in edits[0] and edits[0].count("⏳") == 2 and "Giochi a:</b>" in edits[0]
    upd, edits = make_cb("cs:p:2", chat_id=PLAYER, user_id=PLAYER)
    await h.cb_about_answer(upd, ctx)
    assert "Soft + Steel" in edits[0] and edits[0].count("⏳") == 1 and "AVG?" in edits[0]
    upd, edits = make_cb("cs:a:4", chat_id=PLAYER, user_id=PLAYER)
    await h.cb_about_answer(upd, ctx)
    assert "65-75" in edits[0] and "⏳" not in edits[0] and "Grazie" in edits[0]
    # indice fuori range ignorato
    upd, edits = make_cb("cs:a:99", chat_id=PLAYER, user_id=PLAYER)
    await h.cb_about_answer(upd, ctx)
    assert edits == []

    # secondo utente, solo regione; poi il primo cambia regione (conta una volta sola)
    other = 333
    await h.cb_about_answer(make_cb("cs:r:" + str(h.REGIONS.index("Veneto")), chat_id=other, user_id=other)[0], ctx)
    await h.cb_about_answer(make_cb("cs:r:" + str(h.REGIONS.index("Veneto")), chat_id=PLAYER, user_id=PLAYER)[0], ctx)

    upd, rep = make_update()
    await h.cmd_about_stats(upd, ctx)
    text = rep[0]
    assert "2 risposte" in text and "Veneto 100% (2)" in text and "Lombardia" not in text
    assert "Soft + Steel 100% (1)" in text and "65-75 100% (1)" in text
    # non admin: niente
    upd, rep = make_update(user_id=PLAYER, chat_id=PLAYER)
    await h.cmd_about_stats(upd, ctx)
    assert rep == []
    await database.close()


def test_about_flow():
    asyncio.run(scenario())


def test_about_image():
    from pdc import images
    assert images.about_image()[:8] == b"\x89PNG\r\n\x1a\n"
