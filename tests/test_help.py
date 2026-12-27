"""/help: nessun comando dimenticato e testi entro i limiti di Telegram."""
import asyncio
import re
from html import unescape
from types import SimpleNamespace

from telegram.constants import ChatType
from telegram.ext import CommandHandler, ConversationHandler

from pdc import handlers as h
from pdc import helptext

ADMIN, PLAYER, GROUP = 1, 2, -100


def commands(text):
    return set(re.findall(r"(?<![\w<])/([a-z_]+)", text))


def registered():
    """I comandi registrati dal bot, un insieme di nomi equivalenti per ogni handler."""
    found = []
    app = SimpleNamespace(add_handler=lambda handler, group=0: found.append(handler), add_error_handler=lambda *_: None,
                          job_queue=SimpleNamespace(run_repeating=lambda *_, **__: None))
    h.setup(app)
    for x in list(found):
        if isinstance(x, ConversationHandler):
            found += x.entry_points + x.fallbacks
    return [x.commands for x in found if isinstance(x, CommandHandler)]


def test_every_command_is_listed():
    listed = commands(helptext.overview())
    handlers = registered()
    assert len(handlers) > 50
    assert [sorted(c) for c in handlers if not c & listed] == []
    assert listed <= set().union(*handlers)  # niente comandi inesistenti


def test_telegram_limits():
    pages = [helptext.overview(), helptext.everyone()] + [helptext.group_page(g) for g in helptext.GROUPS]
    for text in pages:
        plain = unescape(re.sub(r"<[^>]+>", "", text))
        assert len(plain.encode("utf-16-le")) // 2 <= 4096
        # Telegram ignora la formattazione oltre 100 entità (tag + comandi)
        assert len(re.findall(r"<[a-z]+>", text)) + len(commands(text)) <= 100


def make(user_id, chat_id, data=None):
    out = []

    async def send(text, **kw):
        out.append((text, kw.get("reply_markup")))

    async def answer(*_, **__):
        pass

    msg = SimpleNamespace(reply_text=send, sender_chat=None)
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=user_id), effective_message=msg,
                          effective_chat=SimpleNamespace(
                              id=chat_id, type=ChatType.PRIVATE if chat_id > 0 else ChatType.SUPERGROUP),
                          callback_query=SimpleNamespace(data=data, answer=answer, edit_message_text=send))
    bot_data = {"cfg": SimpleNamespace(admin_ids={ADMIN})}
    return upd, SimpleNamespace(application=SimpleNamespace(bot_data=bot_data), args=[]), out


def test_who_sees_what():
    upd, ctx, out = make(ADMIN, ADMIN)
    asyncio.run(h.send_help(upd, ctx))
    text, kb = out[0]
    assert "/crea_giornata" in text
    keys = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert keys == [f"hp:{g.key}" for g in helptext.GROUPS]

    for user, chat in ((PLAYER, PLAYER), (PLAYER, GROUP), (ADMIN, GROUP)):
        upd, ctx, out = make(user, chat)
        asyncio.run(h.send_help(upd, ctx))
        text, kb = out[0]
        assert "/miei_voti" in text and "/crea_giornata" not in text and kb is None


def test_group_buttons():
    upd, ctx, out = make(ADMIN, ADMIN, "hp:ri")
    asyncio.run(h.cb_help(upd, ctx))
    assert "Risultati e live" in out[0][0] and out[0][1].inline_keyboard[0][0].callback_data == "hp:all"
    upd, ctx, out = make(ADMIN, ADMIN, "hp:all")
    asyncio.run(h.cb_help(upd, ctx))
    assert out[0][0] == helptext.overview()
    upd, ctx, out = make(PLAYER, PLAYER, "hp:ri")
    asyncio.run(h.cb_help(upd, ctx))
    assert out == []
