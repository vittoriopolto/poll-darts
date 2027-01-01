"""Comandi e gestori del bot."""
from __future__ import annotations

import asyncio
import dataclasses
import io
import itertools
import json
import re
import logging
import time
import warnings
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html import escape
from html import unescape as html_unescape

from telegram import (ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update)
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TelegramError, TimedOut
from telegram.ext import (Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler,
                          ContextTypes, ConversationHandler, MessageHandler, PollAnswerHandler, filters)

from telegram.warnings import PTBUserWarning

from . import (bracket, helptext, images, live, livescore, mailer, myvotes, ocr, pdcapi, photos, premier, schedule,
               scoring, version)
from .config import Config
from .db import (DB, DRAW_LABEL, EXTRA_KINDS, WINNER_LABEL, WINNER_POINTS, Event, Match, Phase, Session,
                 display_name, winner_options)
from .parsing import ParseError, competition_positions, fmt_dt, parse_matches, parse_start, split_winner

log = logging.getLogger(__name__)

# Secondi di attesa per ogni send_poll (default della libreria: 5): evita i "Timed out" quando Telegram è lento.
POLL_TIMEOUT = 30

# Utente fittizio con cui Telegram mostra gli admin anonimi nei gruppi.
GROUP_ANONYMOUS_BOT = 1087968824

ASK_NAME, ASK_MATCHES, ASK_START, ASK_CONFIRM = range(4)
BR_DRAW = 20


# ---------------------------------------------------------------- utilità

def cfg(ctx: ContextTypes.DEFAULT_TYPE) -> Config:
    return ctx.application.bot_data["cfg"]


def db(ctx: ContextTypes.DEFAULT_TYPE) -> DB:
    return ctx.application.bot_data["db"]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def is_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if user is None:
        return False
    if user.id in cfg(ctx).admin_ids:
        return True
    # Admin anonimo del gruppo: Telegram nasconde chi è, ci fidiamo perché solo gli admin possono farlo.
    msg = update.effective_message
    return (user.id == GROUP_ANONYMOUS_BOT and msg is not None and msg.sender_chat is not None
            and msg.sender_chat.id == update.effective_chat.id)


def close_time(s: Session, c: Config) -> datetime:
    return s.starts_at - timedelta(minutes=c.close_minutes_before)


async def reply(update: Update, text: str, **kw):
    return await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML,
                                                     disable_web_page_preview=True, **kw)


# ---------------------------------------------------------------- topic del gruppo (forum)
# Nei gruppi con i topic il bot pubblica i contenuti del gioco (copertina, sondaggi, chiusura, classifiche,
# partite, tabellone, podio) nel topic impostato con /topic_sondaggi, di solito chiuso agli utenti.

def _poll_topic_key(chat_id: int) -> str:
    return f"poll_topic:{chat_id}"


async def poll_topic(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int | None) -> int | None:
    """message_thread_id del topic sondaggi del gruppo, None se non impostato (o chat privata)."""
    if chat_id is None or chat_id > 0:
        return None
    value = await db(ctx).get_setting(_poll_topic_key(chat_id))
    return int(value) if value and value.isdigit() else None


def _matches_topic_key(chat_id: int) -> str:
    return f"matches_topic:{chat_id}"


async def matches_kw(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int | None) -> dict:
    """Argomenti extra per gli aggiornamenti partite (/partite, tabellone) nel gruppo: topic di /topic_partite,
    altrimenti quello dei sondaggi."""
    if chat_id is not None and chat_id < 0:
        value = await db(ctx).get_setting(_matches_topic_key(chat_id))
        if value and value.isdigit():
            return {"message_thread_id": int(value)}
    return await game_kw(ctx, chat_id)


def _ranking_topic_key(chat_id: int) -> str:
    return f"ranking_topic:{chat_id}"


async def ranking_kw(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int | None) -> dict:
    """Argomenti extra per le classifiche e il podio pubblicati dall'admin nel gruppo: topic di /topic_ranking,
    altrimenti quello dei sondaggi."""
    if chat_id is not None and chat_id < 0:
        value = await db(ctx).get_setting(_ranking_topic_key(chat_id))
        if value and value.isdigit():
            return {"message_thread_id": int(value)}
    return await game_kw(ctx, chat_id)


def _wdc_topic_key(chat_id: int) -> str:
    return f"wdc_topic:{chat_id}"


def _wdc_msgs_key(chat_id: int) -> str:
    return f"wdc_msgs:{chat_id}"


async def wdc_topic(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int | None) -> int | None:
    """Topic "Ranking WDC" (/topic_ranking_wdc) dove sta la classifica generale dell'evento, None se non c'è."""
    if chat_id is None or chat_id > 0:
        return None
    value = await db(ctx).get_setting(_wdc_topic_key(chat_id))
    return int(value) if value and value.isdigit() else None


async def game_kw(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int | None) -> dict:
    """Argomenti extra per mandare un contenuto del gioco nel topic sondaggi (vuoti se non c'è)."""
    tid = await poll_topic(ctx, chat_id)
    return {"message_thread_id": tid} if tid else {}


def here_kw(update: Update) -> dict:
    """Argomenti extra per rispondere nello stesso topic in cui è stato scritto il comando."""
    m = update.effective_message
    if m is not None and getattr(m, "is_topic_message", False) and getattr(m, "message_thread_id", None):
        return {"message_thread_id": m.message_thread_id}
    return {}


def send_error_hint(e: TelegramError) -> str:
    """Spiegazione (con il testo di Telegram) di un invio al gruppo fallito, da mostrare all'admin."""
    raw = str(e)
    low = raw.lower()
    if isinstance(e, ChatMigrated):
        hint = f"il gruppo è stato convertito in supergruppo e ha un nuovo ID ({e.new_chat_id}): il bot usa ancora il vecchio."
    elif "topic_closed" in low or "topic closed" in low:
        hint = ("il topic sondaggi è chiuso e il bot non può scriverci. In Telegram: gruppo → Amministratori → bot → "
                "attiva «Gestisci topic».")
    elif "thread not found" in low or "topic_deleted" in low or "topic deleted" in low:
        hint = "il topic sondaggi non esiste più: riscrivi /topic_sondaggi dentro il topic giusto."
    elif "not enough rights" in low or "chat_write_forbidden" in low or isinstance(e, Forbidden):
        hint = "il bot non ha il permesso di scrivere lì: deve essere admin del gruppo."
    else:
        hint = ""
    return f"\nTelegram: {raw}" + (f"\n👉 {hint}" if hint else "")


def parse_session_arg(ctx: ContextTypes.DEFAULT_TYPE) -> int | None:
    if not ctx.args:
        return None
    try:
        return int(ctx.args[0].lstrip("#"))
    except ValueError:
        return None


async def register_user(ctx: ContextTypes.DEFAULT_TYPE, user, chat_id: int | None = None,
                        status: str | None = None) -> None:
    if user is None or user.is_bot:
        return
    try:
        await db(ctx).upsert_user(user.id, user.username, user.first_name, user.last_name, chat_id, status)
    except Exception:  # la registrazione non deve mai bloccare il resto
        log.exception("upsert_user fallito")


# ---------------------------------------------------------------- impostazioni utente

def _settings_text(tag: bool, notify: bool) -> str:
    stato = "✅ attivo" if tag else "🛑 disattivo"
    spiega = ("in classifica compari con la @ e ricevi la notifica del tag" if tag
              else "in classifica compari col nome senza @, nessuna notifica")
    n_stato = "🔔 attive" if notify else "🔕 disattive"
    n_spiega = ("quando escono i sondaggi ti scrivo qui in privato, anche se hai il gruppo silenziato" if notify
                else "quando escono i sondaggi non ti scrivo in privato")
    return (f"⚙️ <b>Impostazioni</b>\n\nStato tag: <b>{stato}</b>\n<i>({spiega})</i>\n\n"
            f"Notifiche sondaggi: <b>{n_stato}</b>\n<i>({n_spiega})</i>")


def _settings_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Start Tag", callback_data="tag:on"),
                                  InlineKeyboardButton("🛑 Stop Tag", callback_data="tag:off")],
                                 [InlineKeyboardButton("🔔 Attiva notifiche", callback_data="ntf:on"),
                                  InlineKeyboardButton("🔕 Disattiva notifiche", callback_data="ntf:off")]])


async def cmd_settings(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type != ChatType.PRIVATE:
        await reply(update, f"Scrivimi in privato: <a href=\"{_deep_link(ctx, 'impostazioni')}\">/impostazioni</a>")
        return
    await register_user(ctx, update.effective_user)
    d, uid = db(ctx), update.effective_user.id
    await reply(update, _settings_text(await d.tag_enabled(uid), await d.notify_polls(uid)),
                reply_markup=_settings_kb())


async def cb_settings(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    user = update.effective_user
    await register_user(ctx, user)
    d = db(ctx)
    kind, _, val = q.data.partition(":")
    if kind == "ntf":
        await d.set_notify_polls(user.id, val == "on")
    else:
        await d.set_tag_enabled(user.id, val == "on")
    await ctx.bot.send_message(update.effective_chat.id,
                               _settings_text(await d.tag_enabled(user.id), await d.notify_polls(user.id)),
                               parse_mode=ParseMode.HTML, reply_markup=_settings_kb())


# ---------------------------------------------------------------- avviso sondaggi in privato

NOTIFY_PAUSE = 0.05  # ~20 messaggi al secondo: sotto il limite di Telegram (30/s)


async def _group_message_link(bot, chat_id: int, message_id: int | None) -> str | None:
    """Link che apre il gruppo su quel messaggio (solo supergruppi; i gruppi base non hanno link)."""
    username = None
    try:
        username = getattr(await bot.get_chat(chat_id), "username", None)
    except TelegramError:
        pass
    if username:
        return f"https://t.me/{username}" + (f"/{message_id}" if message_id else "")
    sid = str(chat_id)
    if sid.startswith("-100") and message_id:
        return f"https://t.me/c/{sid[4:]}/{message_id}"
    return None


async def notify_poll_launch(ctx: ContextTypes.DEFAULT_TYPE, s: Session, chat_id: int) -> tuple[int, int]:
    """Scrive in privato a chi ha attivato 🔔 in /impostazioni. Ritorna (inviati, non riusciti).

    Chi ha bloccato il bot (Forbidden) viene tolto dagli avvisi, così non ci si riprova ogni volta."""
    c, d = cfg(ctx), db(ctx)
    targets = await d.poll_notify_targets(chat_id)
    if not targets:
        return 0, 0
    matches = await d.get_matches(s.id)
    first = min((m.poll_message_id for m in matches if m.poll_message_id), default=None)
    link = await _group_message_link(ctx.bot, chat_id, first)
    event = await d.get_event(s.event_id) if s.event_id else None
    closes = close_time(s, c)
    text = ("🔔 <b>Sondaggi pubblicati!</b>\n\n"
            f"🎯 <b>{escape(s.name)}</b>" + (f" · {escape(event.name)}" if event else "") + "\n"
            f"⏰ Voti aperti fino alle <b>{closes.astimezone(c.tz):%H:%M}</b>\n\n"
            + ("Tocca il tasto qui sotto per andare a votare nel gruppo." if link
               else "Apri il gruppo per votare.")
            + "\n\n<i>Per non ricevere più questi avvisi: /impostazioni</i>")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗳️ Vai a votare", url=link)]]) if link else None
    sent = failed = 0
    for uid in targets:
        for attempt in range(2):
            try:
                await ctx.bot.send_message(uid, text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                           disable_web_page_preview=True)
                sent += 1
            except RetryAfter as e:
                if attempt == 0:
                    wait = e.retry_after
                    await asyncio.sleep(wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait))
                    continue
                failed += 1
            except Forbidden:  # ha bloccato il bot o non ha mai aperto la chat
                failed += 1
                await d.set_notify_polls(uid, False)
            except TelegramError as e:
                log.warning("avviso sondaggi a %s non inviato: %s", uid, e)
                failed += 1
            break
        await asyncio.sleep(NOTIFY_PAUSE)
    return sent, failed


def _notify_report(sent: int, failed: int) -> str:
    if not sent and not failed:
        return "🔔 Avvisi in privato: nessuno ha attivato le notifiche sondaggi."
    return (f"🔔 Avvisi in privato: {sent} inviati"
            + (f", {failed} non riusciti (chi ha bloccato il bot non li riceverà più)" if failed else "") + ".")


async def cmd_notify(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/notifica [id]: rimanda a mano l'avviso in privato (default: l'ultima giornata lanciata)."""
    if not is_admin(update, ctx):
        return
    if update.effective_chat.type != ChatType.PRIVATE:
        await reply(update, "Questo comando va usato in privato col bot.")
        return
    d = db(ctx)
    sid = parse_session_arg(ctx)
    s = await d.get_session(sid) if sid else await d.latest_launched_session()
    if not s:
        await reply(update, "Uso: /notifica [<i>id_giornata</i>] (senza id: l'ultima giornata lanciata)")
        return
    if not s.launched_at or not s.chat_id:
        await reply(update, f"La giornata #{s.id} non è ancora stata lanciata: "
                            f"nel gruppo usa <code>/lancia_sondaggi {s.id}</code> (l'avviso parte da solo).")
        return
    await reply(update, f"⏳ Mando l'avviso della giornata #{s.id} {escape(s.name)}…")
    sent, failed = await notify_poll_launch(ctx, s, s.chat_id)
    await reply(update, _notify_report(sent, failed))


# ---------------------------------------------------------------- statistiche admin (/stats)

def _short_dt(dt: datetime, tz) -> str:
    """'ven 11/12 20:15' (senza anno, per /stats)."""
    giorni = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]
    d = dt.astimezone(tz)
    return f"{giorni[d.weekday()]} {d:%d/%m %H:%M}"


def _pct_split(m: Match, counts: dict[int, int], top: int = 4) -> str:
    """Percentuali nell'ordine delle opzioni: '36% – 64%' (extra: '37% – 63% · pari 0%').
    Sondaggio vincitore: 'Littler 40% · Humphries 20% · altri 30%' (solo i primi)."""
    total = sum(counts.values())
    if not total:
        return ""
    pct = lambda c: f"{round(c * 100 / total)}%"
    if m.is_winner_poll:
        items = sorted(((m.option_name(i), counts.get(i, 0)) for i in range(1, len(m.options) + 1)),
                       key=lambda it: -it[1])
        items = [it for it in items if it[1]]
        rest = sum(c for _, c in items[top:])
        items = items[:top] + ([("altri", rest)] if rest else [])
        return " · ".join(f"{escape(_split_flag(name)[1])} {pct(c)}" for name, c in items)
    out = f"{pct(counts.get(1, 0))} – {pct(counts.get(2, 0))}"
    if m.options and len(m.options) > 2:
        out += f" · pari {pct(counts.get(3, 0))}"
    return out


def _poll_stats_lines(m: Match, counts: dict[int, int]) -> list[str]:
    """Righe di un sondaggio in /stats: titolo della partita in grassetto, poi voti e percentuali."""
    n = sum(counts.values())
    votes = f"{n} vot{'o' if n == 1 else 'i'}" + (" ⚠️" if not n else "")
    split = _pct_split(m, counts)
    if m.is_extra:
        return [f"{m.extra_title()} · {votes}" + (f" · {split}" if split else "")]
    if m.is_winner_poll:
        lines = [f"<b>{m.position}. {escape(WINNER_LABEL)}</b>", f"🗳 {votes}"]
        return lines + ([split] if split else [])
    title = f"{escape(_split_flag(m.player1)[1])} - {escape(_split_flag(m.player2)[1])}"
    return [f"<b>{m.position}. {title}</b>", f"🗳 {votes}" + (f" · {split}" if split else "")]


def _split_chunks(text: str, limit: int = 3800) -> list[str]:
    out, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    out.append(cur)
    return out


async def stats_text(ctx: ContextTypes.DEFAULT_TYPE, session_id: int | None = None) -> str:
    """Testo di /stats: ultima giornata lanciata (o quella indicata), giornate da lanciare, evento, generale."""
    c = cfg(ctx)
    d = db(ctx)
    out = ["📊 <b>STATISTICHE</b>"]
    s = await d.get_session(session_id) if session_id else await d.latest_launched_session()
    if session_id and not s:
        return f"Giornata #{session_id} non trovata (vedi /giornate)."
    if s:
        matches = await d.get_matches(s.id)
        published = [m for m in matches if m.poll_id]
        missing = len(matches) - len(published)
        out += ["", f"📅 <b>Giornata #{s.id}</b>", escape(s.name), f"⏰ Inizio: {_short_dt(s.starts_at, c.tz)}"]
        if not s.launched_at:
            out.append(f"📝 Non ancora lanciata · {len(matches)} sondaggi pronti")
        elif s.closed_at:
            out.append(f"🔒 <b>{len(published)} sondaggi chiusi</b> ({_short_dt(s.closed_at, c.tz)})")
        else:
            out.append(f"🟢 <b>{len(published)} sondaggi aperti</b>")
            out.append(f"⏳ Chiudono: {_short_dt(close_time(s, c), c.tz)}")
        if s.launched_at and missing:
            out.append(f"⚠️ {missing} non pubblicat{'o' if missing == 1 else 'i'}: nel gruppo "
                       f"<code>/lancia_sondaggi {s.id} mancanti</code>")
        if s.launched_at:
            vs = await d.session_voter_stats(s.id)
            out += ["", f"👥 <b>Votanti: {vs['voters']}</b>"]
            prev = await d.previous_launched_session(s.id)
            if prev:
                pv = await d.session_voters(prev.id)
                diff = vs["voters"] - pv
                out.append(f"• {'+' if diff > 0 else ''}{diff} rispetto alla #{prev.id} ({pv})")
            if published:
                out.append(f"• {vs['all_polls']} hanno votato tutti i {len(published)} sondaggi")
            out.append(f"• {vs['first_time']} al primo voto in assoluto")
            if s.chat_id:
                members = await d.count_members(s.chat_id)
                if members:
                    out.append(f"• {round(vs['voters'] * 100 / members)}% dei {members} membri visti dal bot")
            breakdown = await d.vote_breakdown(s.id)
            if published:
                out += ["", "🗳 <b>Voti per sondaggio</b>"]
                for m in published:
                    if not m.is_extra:
                        out.append("")
                    out += _poll_stats_lines(m, breakdown.get(m.id, {}))
    else:
        out += ["", "Nessuna giornata lanciata finora."]

    others = [o for o in await d.open_sessions() if not s or o.id != s.id]
    if others:
        out += ["", "🟢 <b>Altre giornate aperte</b>"]
        out += [f"• #{o.id} · chiudono {_short_dt(close_time(o, c), c.tz)}" for o in others]

    pending = await d.pending_sessions()
    out.append("")
    if pending:
        n_polls = sum(p for _, p, _ in pending)
        n_extra = sum(e for _, _, e in pending)
        out.append(f"📝 <b>Da lanciare: {len(pending)} giornat{'a' if len(pending) == 1 else 'e'}</b>")
        out.append(f"{n_polls} sondaggi" + (f", di cui {n_extra} extra" if n_extra else ""))
        for ps, polls, extras in pending[:10]:
            out.append(f"• #{ps.id} · {_short_dt(ps.starts_at, c.tz)} · {polls} sondaggi"
                       + (f" ({extras} extra)" if extras else ""))
        if len(pending) > 10:
            out.append(f"… e altre {len(pending) - 10} (vedi /giornate)")
    else:
        out.append("📝 <b>Da lanciare</b>: nessuna giornata. Creane una con /crea_giornata")

    todo = await d.missing_results()
    if todo:
        out += ["", "✏️ <b>Risultati da inserire</b>"]
        out += [f"• #{sid}: {n} – <code>/risultati_giornata {sid}</code>" for sid, name, n in todo[:10]]

    ev = await d.active_event()
    if ev:
        es = await d.event_voter_stats(ev.id)
        out += ["", f"🏆 <b>{escape(ev.name)}</b>",
                f"• {es['launched']} giornat{'a' if es['launched'] == 1 else 'e'} lanciat{'a' if es['launched'] == 1 else 'e'}",
                f"• {es['voters']} votanti diversi",
                f"• {es['votes']} voti"]

    g = await d.global_stats()
    out += ["", "🌍 <b>In generale</b>",
            f"• {g['users']} utenti conosciuti dal bot",
            f"• {g['voters']} hanno votato almeno una volta",
            f"• {g['votes']} voti in totale",
            f"• 🔔 {g['notify']} con le notifiche sondaggi",
            f"• {g['no_tag']} senza tag @ in classifica"]
    return "\n".join(out)


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/stats [id_giornata] (admin): statistiche in privato. Se scritto nel gruppo, il comando sparisce
    e le statistiche arrivano in privato."""
    if not is_admin(update, ctx):
        return
    text = await stats_text(ctx, parse_session_arg(ctx))
    if update.effective_chat.type == ChatType.PRIVATE:
        for chunk in _split_chunks(text):
            await reply(update, chunk)
        return
    try:
        await update.effective_message.delete()
    except TelegramError:
        pass
    user = update.effective_user
    if user is None or user.id == GROUP_ANONYMOUS_BOT:
        return
    try:
        for chunk in _split_chunks(text):
            await ctx.bot.send_message(user.id, chunk, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except TelegramError:
        log.info("/stats: impossibile scrivere in privato a %s", user.id)


def _today_index(sessions: list[Session], tz) -> int:
    """Giornata di "oggi" in /miei_voti: l'ultima che inizia entro la fine di oggi (la prima se sono tutte future)."""
    today = datetime.now(tz).date()
    past = [i for i, s in enumerate(sessions) if s.starts_at.astimezone(tz).date() <= today]
    return past[-1] if past else 0


async def _my_votes_page(ctx: ContextTypes.DEFAULT_TYPE, user_id: int,
                         session_id: int | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    """Testo + tasti ◀️ 📅 Oggi ▶️ di /miei_voti: la giornata richiesta o quella di oggi
    (se oggi non hai votato, l'ultima giornata passata in cui hai votato)."""
    d = db(ctx)
    tz = cfg(ctx).tz
    sessions = await d.user_voted_sessions(user_id)
    if not sessions:
        return "Non hai ancora votato nessun sondaggio. 🎯", None
    today = _today_index(sessions, tz)
    idx = next((i for i, s in enumerate(sessions) if s.id == session_id), today)
    s = sessions[idx]
    ev = await d.get_event(s.event_id) if s.event_id else None
    rules = ev.rules if ev else scoring.RULES_CLASSIC
    score = (await d.scores(session_id=s.id)).get(user_id)
    text = myvotes.text(ev.name if ev else None, s, await d.get_matches(s.id), await d.user_session_votes(s.id, user_id),
                        rules, score, tz, WINNER_POINTS)
    if len(sessions) == 1:
        return text, None
    row = []
    if idx > 0:
        row.append(InlineKeyboardButton("◀️ Prima", callback_data=f"mv:{sessions[idx - 1].id}"))
    row.append(InlineKeyboardButton(f"{idx + 1}/{len(sessions)}", callback_data="mv:x"))
    if idx < len(sessions) - 1:
        row.append(InlineKeyboardButton("Dopo ▶️", callback_data=f"mv:{sessions[idx + 1].id}"))
    rows = [row]
    if idx != today:
        rows.append([InlineKeyboardButton("📅 Oggi", callback_data=f"mv:{sessions[today].id}")])
    return text, InlineKeyboardMarkup(rows)


async def cmd_my_votes(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/miei_voti: i tuoi voti giornata per giornata, con i punti presi su ogni partita. Va in privato:
    se scritto nel gruppo, il comando sparisce e la risposta arriva in privato."""
    user = update.effective_user
    if user is None or user.id == GROUP_ANONYMOUS_BOT:
        return
    await register_user(ctx, user)
    text, kb = await _my_votes_page(ctx, user.id)
    if update.effective_chat.type == ChatType.PRIVATE:
        await reply(update, text, reply_markup=kb)
        return
    try:
        await update.effective_message.delete()
    except TelegramError:
        pass
    try:
        await ctx.bot.send_message(user.id, text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except TelegramError:
        log.info("/miei_voti: impossibile scrivere in privato a %s", user.id)


async def cb_my_votes(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tasti ◀️ ▶️ di /miei_voti: mv:<id_giornata> (mv:x = contatore, non fa niente)."""
    q = update.callback_query
    arg = q.data.split(":")[1]
    await q.answer()
    if arg == "x":
        return
    text, kb = await _my_votes_page(ctx, update.effective_user.id, int(arg))
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest:
        pass  # messaggio uguale


# ---------------------------------------------------------------- comandi base

def _help_menu_kb() -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(g.title, callback_data=f"hp:{g.key}") for g in helptext.GROUPS]
    return InlineKeyboardMarkup([btns[i:i + 2] for i in range(0, len(btns), 2)])


async def send_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/help: in privato l'admin riceve tutti i comandi con un tasto per gruppo; gli altri, e chiunque nel gruppo,
    solo i comandi per tutti."""
    if not is_admin(update, ctx):
        await reply(update, helptext.everyone())
    elif update.effective_chat.type != ChatType.PRIVATE:
        await reply(update, helptext.everyone() + "\n\n👮 I comandi admin sono in /help in privato con il bot.")
    else:
        await reply(update, helptext.overview(), reply_markup=_help_menu_kb())


async def cb_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tasti di /help: hp:<gruppo> apre le spiegazioni, hp:all torna all'elenco completo."""
    q = update.callback_query
    await q.answer()
    if not is_admin(update, ctx):
        return
    group = helptext.BY_KEY.get(q.data.split(":")[1])
    if group:
        text = helptext.group_page(group)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Tutti i comandi", callback_data="hp:all")]])
    else:
        text, kb = helptext.overview(), _help_menu_kb()
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
    except BadRequest:
        pass  # messaggio uguale


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await register_user(ctx, update.effective_user)
    # Deep link dai bottoni: /start fb_ID (rispondi al feedback), /start fbd_ID_N (dettaglio, admin).
    arg = ctx.args[0] if ctx.args else ""
    if update.effective_chat.type == ChatType.PRIVATE and arg == "impostazioni":
        await cmd_settings(update, ctx)
        return
    if update.effective_chat.type == ChatType.PRIVATE and arg == SUGGEST_START:
        await start_suggestion(update, ctx)
        return
    if (update.effective_chat.type == ChatType.PRIVATE and arg.startswith("rp_") and arg[3:].isdigit()
            and is_admin(update, ctx)):
        ctx.args = [arg[3:]]
        await cmd_match_result(update, ctx)
        return
    if (update.effective_chat.type == ChatType.PRIVATE and arg.startswith("ex_") and arg[3:].isdigit()
            and is_admin(update, ctx)):
        ctx.args = [arg[3:]]
        await cmd_extras(update, ctx)
        return
    if (update.effective_chat.type == ChatType.PRIVATE and arg.startswith("cr_") and arg[3:].isdigit()
            and is_admin(update, ctx)):
        ctx.args = [arg[3:]]
        await cmd_search_results(update, ctx)
        return
    if (update.effective_chat.type == ChatType.PRIVATE and arg.startswith("pdc_") and arg[4:].isdigit()
            and is_admin(update, ctx)):
        ctx.args = [arg[4:]]
        await cmd_pdc_results(update, ctx)
        return
    if update.effective_chat.type == ChatType.PRIVATE and arg == premier.START:
        await start_premier(update, ctx)
        return
    if update.effective_chat.type == ChatType.PRIVATE and arg == ABOUT_START:
        await start_about(update, ctx)
        return
    if update.effective_chat.type == ChatType.PRIVATE and arg.startswith("fb"):
        kind, _, rest = arg.partition("_")
        nums = rest.split("_")
        if kind == "fb" and rest.isdigit():
            await start_feedback(update, ctx, int(rest))
            return
        if kind == "fbd" and len(nums) == 2 and all(n.isdigit() for n in nums) and is_admin(update, ctx):
            await send_feedback_detail(update, ctx, int(nums[0]), int(nums[1]))
            return
    await send_help(update, ctx)


async def cmd_theme(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/tema [mondiale|classico]: colori di tutte le immagini (copertina, classifiche, podio, tabellone...)."""
    if not is_admin(update, ctx):
        return
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg in images.THEMES:
        images.set_theme(arg)
        await db(ctx).set_setting("theme", arg)
        await reply(update, f"🎨 Tema immagini: <b>{arg}</b>. Vale da subito per tutte le immagini nuove.")
        return
    await reply(update, f"🎨 Tema immagini attuale: <b>{images.THEME}</b>\n"
                        f"Per cambiarlo: <code>/tema mondiale</code> (verde/giallo) oppure <code>/tema classico</code> "
                        f"(rosso/blu del logo).")


async def cmd_ping(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/ping: risponde pong con due tasti.

    «🏓 Pong?» chiede al bot se è sveglio; «🌐 Apri sito» apre l'indirizzo /health su Render. Il tasto link lo apre
    Telegram, non il bot: funziona anche quando il bot dorme, quindi basta ritrovare un vecchio messaggio di /ping
    per svegliarlo senza entrare in Render."""
    rows = [[InlineKeyboardButton("🏓 Pong?", callback_data="ping:pong")]]
    url = cfg(ctx).public_url
    if url:
        rows[0].append(InlineKeyboardButton("🌐 Apri sito", url=url.rstrip("/") + "/health"))
    await reply(update, "🏓 pong", reply_markup=InlineKeyboardMarkup(rows))


async def cb_ping(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tasto «🏓 Pong?» di /ping: se il bot risponde è sveglio."""
    await update.callback_query.answer("🏓 pong: sono sveglio!", show_alert=True)


async def cmd_version(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/version: il commit GitHub in esecuzione, per controllare se un rilascio è online."""
    v, tz = version.CURRENT, cfg(ctx).tz
    lines = [f"🔖 Versione online: <code>{v.commit}</code>" if v.commit else "🔖 Versione online: sconosciuta"]
    if v.title:
        lines.append(f"📝 {escape(v.title)}")
    if v.date:
        lines.append(f"📅 Commit del {v.date.astimezone(tz):%d/%m/%Y %H:%M}")
    lines.append(f"🚀 Bot acceso dal {version.STARTED_AT.astimezone(tz):%d/%m/%Y %H:%M}")
    await reply(update, "\n".join(lines))


async def cmd_my_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    await reply(update, f"Il tuo ID è <code>{u.id}</code>. Chat: <code>{update.effective_chat.id}</code>")


# ---------------------------------------------------------------- step 1: /crea_giornata

async def new_session_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not is_admin(update, ctx):
        await reply(update, "Solo gli admin possono creare giornate.")
        return ConversationHandler.END
    ctx.user_data["new"] = {}
    await reply(update, "🆕 Nuova giornata.\n\n1/3 – Come si chiama? (es. <i>Mercoledì pomeriggio</i>)\n\n"
                        "/annulla per uscire.")
    return ASK_NAME


async def new_session_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    name = update.message.text.strip()
    if not name or len(name) > 120:
        await reply(update, "Nome non valido (max 120 caratteri). Riprova.")
        return ASK_NAME
    ctx.user_data["new"]["name"] = name
    if ctx.user_data["new"].get("draft") is not None:  # partite già lette dagli screenshot
        await _send_draft(ctx, update.effective_chat.id, ctx.user_data)
        return ASK_MATCHES
    await reply(update, "2/3 – Mandami le partite, <b>una per riga</b>, nel formato\n"
                        "<code>GIOCATORE 1 - GIOCATORE 2</code>\n\nEsempio:\n"
                        "<code>Rossi - Bianchi\nVerdi - Neri</code>\n\n"
                        "📷 Oppure mandami gli screenshot delle partite da diretta.it (anche più di uno).")
    return ASK_MATCHES


async def new_session_matches(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    data = ctx.user_data["new"]
    if data.get("draft") is not None:  # elenco da screenshot: il testo corregge o aggiunge partite
        return await _draft_text_input(update, ctx)
    text, winner = split_winner(update.message.text)
    try:
        matches = parse_matches(text)
    except ParseError as e:
        await reply(update, f"⚠️ {escape(str(e))}\n\nRimanda l'elenco completo.")
        return ASK_MATCHES
    ctx.user_data["new"]["matches"] = matches
    ctx.user_data["new"]["winner"] = winner
    tz = cfg(ctx).tz
    await reply(update, f"Ok, {len(matches)} partite.\n\n3/3 – A che ora inizia la giornata?\n"
                        f"Esempi: <code>25/11/2026 15:30</code>, <code>domani 15:30</code>, <code>15:30</code>\n"
                        f"(fuso orario {tz.key}; i sondaggi si chiudono {cfg(ctx).close_minutes_before} "
                        f"minuti prima)")
    return ASK_START


async def new_session_time(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    return await _session_summary(update, ctx, update.message.text)


async def new_session_time_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Bottone con l'orario della prima partita letto dagli screenshot."""
    q = update.callback_query
    await q.answer()
    await q.edit_message_reply_markup(None)
    return await _session_summary(update, ctx, q.data.split(":", 1)[1])


async def _session_summary(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str) -> int:
    c = cfg(ctx)
    try:
        start = parse_start(text, c.tz)
    except ParseError as e:
        await reply(update, f"⚠️ {escape(str(e))}")
        return ASK_START
    data = ctx.user_data["new"]
    data["start"] = start.isoformat()
    lines = "\n".join(f"{i}. {escape(p1)} - {escape(p2)}" for i, (p1, p2) in enumerate(data["matches"], 1))
    if data.get("winner"):
        opts = winner_options(data["matches"])
        lines += (f"\n{len(data['matches']) + 1}. <b>{escape(WINNER_LABEL)}</b> ({WINNER_POINTS} punti): "
                  + ", ".join(escape(o) for o in opts[:10]))
    warn = ""
    if start - timedelta(minutes=c.close_minutes_before) <= datetime.now(c.tz):
        warn = "\n\n⚠️ Attenzione: l'orario di chiusura dei sondaggi è già passato."
    ev = await db(ctx).active_event()
    data["event_id"] = ev.id if ev else None
    ev_line = (f"Evento: <b>#{ev.id} {escape(ev.name)}</b>\n" if ev
               else "Evento: nessuno (apri un evento con /start_event)\n")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Salva", callback_data="new:save"),
                                InlineKeyboardButton("❌ Annulla", callback_data="new:cancel")]])
    await reply(update, f"<b>{escape(data['name'])}</b>\n{ev_line}Inizio: {fmt_dt(start, c.tz)}\n"
                        f"Chiusura sondaggi: {fmt_dt(start - timedelta(minutes=c.close_minutes_before), c.tz)}\n\n"
                        f"{lines}{warn}\n\nSalvo?", reply_markup=kb)
    return ASK_CONFIRM


async def new_session_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    data = ctx.user_data.pop("new", None)
    if q.data != "new:save" or not data:
        await q.edit_message_text("Creazione annullata.")
        return ConversationHandler.END
    start = datetime.fromisoformat(data["start"])
    sid = await db(ctx).create_session(data["name"], start, update.effective_user.id, data["matches"],
                                       data.get("event_id"), winner_poll=bool(data.get("winner")))
    saved = await db(ctx).get_session(sid)
    ph = await db(ctx).get_phase(saved.phase_id) if saved and saved.phase_id else None
    phase = f"Fase: <b>{escape(ph.name)}</b>\n" if ph else ""
    await q.edit_message_text(
        f"✅ Giornata salvata.\n\nID giornata: <b>{sid}</b>\n{phase}\n"
        f"Prima di lanciare puoi aggiungere le domande extra (tasto qui sotto o <code>/extra {sid}</code>).\n"
        f"Nel gruppo lancia: <code>/lancia_sondaggi {sid}</code>", parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[extras_button(sid)]]))
    return ConversationHandler.END


async def new_session_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data.pop("new", None)
    await reply(update, "Creazione annullata.")
    return ConversationHandler.END


# ---------------------------------------------------------------- /giornate_pdc: giornate dal calendario PDC

@dataclass
class _PdcDay:
    """Un giorno di gioco con partite che mancano nel bot."""
    day: date
    title: str
    new: list[schedule.Slot]
    session: Session | None = None  # giornata di quel giorno non ancora lanciata: le partite si aggiungono lì


async def _pdc_days(ctx: ContextTypes.DEFAULT_TYPE, ev: Event) -> tuple[list[_PdcDay], list[str], int]:
    """(giorni da creare, turni di cui manca ancora qualcosa, orari aggiornati nelle giornate che ci sono già)."""
    d, tz = db(ctx), cfg(ctx).tz
    slots = await schedule.fetch()
    numbers = schedule.day_numbers(slots, tz)
    in_bot: dict[schedule.Slot, Match] = {}
    for m in await d.event_matches(ev.id):
        slot = schedule.find_slot(m.player1, m.player2, slots)
        if slot:
            in_bot[slot] = m
    changed = {m.id: s.at for s, m in in_bot.items() if s.ready and m.winner is None and m.starts_at != s.at}
    if changed:
        await d.set_match_times(changed)
    days = []
    now = now_utc()
    for day, number in numbers.items():
        todays = [s for s in slots if schedule.play_day(s.at, tz) == day]
        new = [s for s in todays if s.ready and s.at > now and s not in in_bot]
        if not new:
            continue
        session = None
        for sid in sorted({in_bot[s].session_id for s in todays if s in in_bot}):
            s = await d.get_session(sid)
            if s and not s.launched_at:
                session = s
        there = [s for s in todays if session and s in in_bot and in_bot[s].session_id == session.id]
        title = schedule.day_title(there + new, day, number)
        if session and session.name != schedule.day_title(there, day, number):
            title = session.name  # nome scelto a mano: resta quello
        days.append(_PdcDay(day, title, new, session))
    waiting = list(dict.fromkeys(s.round_name for s in slots if s.to_play and not s.ready and s not in in_bot))
    return days, waiting, len(changed)


async def _send_pdc_days(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, ev: Event) -> None:
    """Anteprima delle giornate da creare, con un tasto per giorno."""
    tz = cfg(ctx).tz
    try:
        days, waiting, changed = await _pdc_days(ctx, ev)
    except pdcapi.FetchError:
        await ctx.bot.send_message(chat_id, "⚠️ Il sito PDC non risponde: riprova tra poco.")
        return
    blocks, rows = [f"📅 <b>Calendario PDC</b> · {escape(ev.name)}"], []
    for x in days:
        lines = "\n".join(f"{s.at.astimezone(tz):%H:%M} · {escape(s.player1)} - {escape(s.player2)}" for s in x.new)
        where = f"\n➕ da aggiungere alla giornata #{x.session.id}" if x.session else ""
        blocks.append(f"<b>{escape(x.title)}</b>{where}\n{lines}")
        label = f"➕ Aggiungi a #{x.session.id}" if x.session else "✅ Crea"
        rows.append([InlineKeyboardButton(f"{label} · {schedule.DAYS[x.day.weekday()][:3]} {x.day:%d/%m} ({len(x.new)})",
                                          callback_data=f"gp:{x.day.isoformat()}")])
    if not days:
        blocks.append("Nessuna partita nuova da aggiungere: quelle già in programma sono tutte nel bot.")
    if changed:
        blocks.append(f"🕐 Orari aggiornati nelle giornate che ci sono già: {changed}")
    if waiting:
        blocks.append(f"⏳ {', '.join(waiting)}: giocatori o orari non ancora usciti. Rilancia /giornate_pdc quando escono.")
    if days:
        ph = await db(ctx).current_phase(ev.id)
        blocks.append(f"🗂 Le giornate nuove vanno nella fase <b>{escape(ph.name) if ph else 'nessuna'}</b>. "
                      "Se inizia una fase nuova, aprila prima con /fase <i>nome</i>.")
        if len(days) > 1:
            rows.insert(0, [InlineKeyboardButton(f"✅ Crea tutte ({len(days)} giornate)", callback_data="gp:all")])
        rows.append([InlineKeyboardButton("❌ Annulla", callback_data="gp:x")])
    texts = _chunks(blocks)
    for i, text in enumerate(texts, 1):
        await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML,
                                   reply_markup=InlineKeyboardMarkup(rows) if rows and i == len(texts) else None)


async def cmd_pdc_days(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/giornate_pdc (admin, in privato): propone le giornate del calendario PDC che mancano, una per giorno."""
    if not is_admin(update, ctx):
        return
    ev = await db(ctx).active_event()
    if not ev:
        await reply(update, "Nessun evento in corso: aprine uno con /start_event.")
        return
    await _send_pdc_days(ctx, update.effective_chat.id, ev)


async def cb_pdc_days(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tasti di /giornate_pdc: gp:<giorno>, gp:all, gp:x. Rilegge il calendario, quindi un doppio tocco non duplica."""
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    arg = q.data.split(":")[1]
    await q.answer()
    if arg == "x":
        await q.edit_message_text("Ok, nessuna giornata creata.")
        return
    d = db(ctx)
    ev = await d.active_event()
    if not ev:
        await q.edit_message_text("Nessun evento in corso.")
        return
    try:
        days, _, _ = await _pdc_days(ctx, ev)
    except pdcapi.FetchError:
        await ctx.bot.send_message(q.message.chat.id, "⚠️ Il sito PDC non risponde: riprova tra poco.")
        return
    done = []
    for x in days:
        if arg not in ("all", x.day.isoformat()):
            continue
        pairs, times = [(s.player1, s.player2) for s in x.new], [s.at for s in x.new]
        if x.session:
            sid = x.session.id
            await d.add_matches(sid, x.title, pairs, times)
        else:
            sid = await d.create_session(x.title, times[0], update.effective_user.id, pairs, ev.id, times=times)
        done.append((sid, f"✅ <b>#{sid} {escape(x.title)}</b>: {len(pairs)} partite"
                          f"{' aggiunte' if x.session else ', inizio ' + fmt_dt(times[0], cfg(ctx).tz)}\n"
                          f"Nel gruppo lancia: <code>/lancia_sondaggi {sid}</code>"))
    if not done:
        await q.edit_message_text("Queste partite sono già nel bot. Rilancia /giornate_pdc per l'elenco aggiornato.")
        return
    await q.edit_message_text(f"📅 Dal calendario PDC, giornate salvate: {len(done)}")
    for sid, text in done:  # un messaggio ciascuna: il tasto delle domande extra lo sostituisce
        await ctx.bot.send_message(q.message.chat.id, text, parse_mode=ParseMode.HTML,
                                   reply_markup=InlineKeyboardMarkup([[extras_button(sid)]]))
    if len(done) < len(days):
        await _send_pdc_days(ctx, q.message.chat.id, ev)


def _chunks(blocks: list[str], limit: int = 3800) -> list[str]:
    """Unisce i blocchi in messaggi sotto il limite di Telegram (4096 caratteri)."""
    out, cur = [], ""
    for blk in blocks:
        if cur and len(cur) + len(blk) + 2 > limit:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{blk}" if cur else blk
    if cur:
        out.append(cur)
    return out


def _sessions_kb(sessions: list[Session], hidden: bool) -> InlineKeyboardMarkup:
    """Sotto l'elenco /giornate: per ogni giornata 👀 nascondi/mostra e 🔀 sposta di fase (se è in un evento)."""
    rows = []
    for s in sessions:
        row = [InlineKeyboardButton(f"{'👀 Mostra' if hidden else '👀 Nascondi'} #{s.id}", callback_data=f"gv:{s.id}")]
        if s.event_id:
            row.append(InlineKeyboardButton(f"🔀 Fase #{s.id}", callback_data=f"gf:{s.id}"))
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def cmd_sessions(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/giornate: elenco delle giornate visibili. /giornate nascoste: solo quelle nascoste col tasto 👀."""
    if not is_admin(update, ctx):
        return
    c = cfg(ctx)
    d = db(ctx)
    hidden = bool(ctx.args) and ctx.args[0].lower().startswith(("nascost", "hidden"))
    sessions = await d.list_sessions(15, by_start=True, hidden=hidden)
    n_hidden = 0 if hidden else await d.hidden_sessions_count()
    if not sessions:
        if hidden:
            await reply(update, "Nessuna giornata nascosta.")
        elif n_hidden:
            await reply(update, f"Tutte le giornate sono nascoste ({n_hidden}): /giornate nascoste per rivederle.")
        else:
            await reply(update, "Nessuna giornata. Creane una con /crea_giornata")
        return
    phase_names: dict[int, str] = {}
    blocks = []
    for s in sessions:
        matches = await d.get_matches(s.id)
        done = sum(m.winner is not None for m in matches)
        state = ("🔒 chiusa" if s.closed_at else "🟢 sondaggi aperti") if s.launched_at else "📝 da lanciare"
        if s.phase_id and s.phase_id not in phase_names:
            ph = await d.get_phase(s.phase_id)
            phase_names[s.phase_id] = ph.name if ph else f"#{s.phase_id}"
        ev = (f" · evento #{s.event_id}" if s.event_id else "") + (
            f" · fase {escape(phase_names[s.phase_id])}" if s.phase_id else "")
        search = (f' · <a href="{_deep_link(ctx, f"pdc_{s.id}")}">🎯 Risultati PDC</a>'
                  f' · <a href="{_deep_link(ctx, f"cr_{s.id}")}">🔎 Cerca risultati</a>'
                  if matches and done < len(matches) else "")
        if not s.launched_at:
            search += f' · <a href="{_deep_link(ctx, f"ex_{s.id}")}">✏️ Domande extra</a>'

        lines = [f"<b>#{s.id}</b> {escape(s.name)} – {fmt_dt(s.starts_at, c.tz)}",
                 f"    {state} · risultati {done}/{len(matches)}{ev}{search}"]
        for m in matches:
            indent = "          " if m.is_extra else "    "
            lines.append(f'{indent}<a href="{_deep_link(ctx, f"rp_{m.id}")}">✏️{m.id}</a> {match_line(m)}')
        blocks.append(("\n".join(lines), s))
    if hidden:
        footer = "🙈 <b>Giornate nascoste</b>: tocca 👀 per rimetterle in /giornate."
    else:
        footer = ("Tocca ✏️ accanto a una partita per dare o correggere il risultato "
                  "(oppure <code>/risultato_partita ID</code>). "
                  "Tocca 🎯 per leggere dal sito PDC i risultati mancanti, domande extra comprese "
                  "(🔎 li cerca su TheSportsDB).\n"
                  "Sotto: 👀 nasconde la giornata da questo elenco, 🔀 la sposta in un'altra fase.")
        if n_hidden:
            footer += f"\n🙈 Giornate nascoste: {n_hidden} · /giornate nascoste per rivederle."
    # Messaggi sotto il limite di Telegram; ognuno ha i tasti delle sue giornate.
    chunks: list[tuple[str, list[Session]]] = []
    cur, cur_s = "", []
    for blk, s in blocks:
        if cur and len(cur) + len(blk) + 2 > 3800:
            chunks.append((cur, cur_s))
            cur, cur_s = "", []
        cur = f"{cur}\n\n{blk}" if cur else blk
        cur_s.append(s)
    chunks.append((cur, cur_s))
    if len(chunks[-1][0]) + len(footer) + 2 > 3800:
        chunks.append(("", []))
    text, ss = chunks[-1]
    chunks[-1] = (f"{text}\n\n{footer}" if text else footer, ss)
    for text, ss in chunks:
        await reply(update, text, reply_markup=_sessions_kb(ss, hidden) if ss else None)


async def cb_session_hide(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tasto 👀/🙈 di /giornate: nasconde o mostra la giornata nell'elenco (classifiche e risultati invariati)."""
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    sid = int(q.data.split(":")[1])
    hidden = await db(ctx).toggle_session_hidden(sid)
    if hidden is None:
        await q.answer("Giornata non trovata", show_alert=True)
        return
    await q.answer(f"Giornata #{sid} " + ("nascosta da /giornate" if hidden else "di nuovo visibile in /giornate"))
    kb = q.message.reply_markup
    if kb:
        label = f"{'👀 Mostra' if hidden else '👀 Nascondi'} #{sid}"
        rows = [[InlineKeyboardButton(label, callback_data=b.callback_data) if b.callback_data == q.data else b
                 for b in row] for row in kb.inline_keyboard]
        try:
            await q.edit_message_reply_markup(InlineKeyboardMarkup(rows))
        except TelegramError:
            pass


async def _phase_picker(d, s: Session) -> tuple[str, InlineKeyboardMarkup | None]:
    """Testo + tasti per scegliere la fase in cui spostare la giornata."""
    if not s.event_id:
        return (f"La giornata #{s.id} non è in un evento: prima mettila in un evento con /giornata_evento.", None)
    phases = await d.list_phases(s.event_id)
    if not phases:
        return ("Questo evento non ha fasi: aprine una con /fase <i>nome</i>.", None)
    now = next((p.name for p in phases if p.id == s.phase_id), None)
    rows = [[InlineKeyboardButton(("✅ " if p.id == s.phase_id else "") + p.name, callback_data=f"gf:{s.id}:{p.id}")]
            for p in phases]
    rows.append([InlineKeyboardButton("Nessuna fase", callback_data=f"gf:{s.id}:0"),
                 InlineKeyboardButton("Annulla", callback_data="gf:x")])
    return (f"🔀 Sposta la giornata <b>#{s.id} {escape(s.name)}</b>\n"
            f"Ora: <b>{escape(now) if now else 'nessuna fase'}</b>. In quale fase la metto?",
            InlineKeyboardMarkup(rows))


async def _move_session_phase(d, s: Session, phase_id: int | None) -> str:
    """Sposta la giornata di fase e restituisce il messaggio di conferma (o l'errore)."""
    if phase_id is None:
        await d.set_session_phase(s.id, None)
        return f"Giornata <b>#{s.id} {escape(s.name)}</b> tolta dalla fase."
    ph = await d.get_phase(phase_id)
    if not ph:
        return "Fase non trovata."
    if ph.event_id != s.event_id:
        return "Quella fase è di un altro evento: prima sposta la giornata con /giornata_evento."
    await d.set_session_phase(s.id, ph.id)
    return (f"Giornata <b>#{s.id} {escape(s.name)}</b> → fase <b>{escape(ph.name)}</b>.\n"
            f"Classifica e medaglie della fase si aggiornano da sole: <code>/ranking_fase {ph.id}</code>")


async def cb_session_phase(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tasto 🔀 di /giornate: gf:<id> mostra le fasi, gf:<id>:<id_fase|0> sposta, gf:x annulla."""
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    d = db(ctx)
    parts = q.data.split(":")
    if parts[1] == "x":
        await q.answer()
        await q.edit_message_text("Ok, nessuno spostamento.")
        return
    s = await d.get_session(int(parts[1]))
    if not s:
        await q.answer("Giornata non trovata", show_alert=True)
        return
    await q.answer()
    if len(parts) == 2:
        text, kb = await _phase_picker(d, s)
        await ctx.bot.send_message(q.message.chat.id, text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    pid = int(parts[2])
    await q.edit_message_text(await _move_session_phase(d, s, pid or None), parse_mode=ParseMode.HTML)


async def _matches_text(ctx: ContextTypes.DEFAULT_TYPE, s: Session, extras: bool = True) -> str:
    """extras=False (versione per il gruppo): senza le righe delle domande extra."""
    d = db(ctx)
    ev = await d.get_event(s.event_id) if s.event_id else None
    matches = await d.get_matches(s.id)
    shown = [m for m in matches if extras or not m.is_extra]
    tz = cfg(ctx).tz
    lines = "\n".join(("      " if m.is_extra else "") + match_line(m)
                      + (f" · {m.starts_at.astimezone(tz):%H:%M}" if m.starts_at and m.winner is None else "")
                      for m in shown) or "Nessuna partita."
    summary = await _day_summary(ctx, s, matches) if ev and ev.rules == scoring.RULES_DAYS else ""
    return (f"🏆 {escape(ev.name) if ev else 'Nessun evento'}\n"
            f"📁 {escape(s.name)}\n"
            f"⏰ {fmt_dt(s.starts_at, cfg(ctx).tz)}\n\n{lines}{summary}")


async def _day_summary(ctx: ContextTypes.DEFAULT_TYPE, s: Session, matches: list[Match]) -> str:
    """In fondo a /partite (regolamento a giornate): TOP 3 di Giornata e bonus, nomi senza @.
    Accanto ai punti le risposte giuste / domande che hanno già il risultato (annullate escluse).

    Compare appena c'è almeno un risultato; finché ne mancano è "provvisoria"."""
    if not any(m.winner for m in matches):
        return ""
    rows = await db(ctx).ranking(session_id=s.id, tag=False)
    steps = podium_steps(rows)
    if not steps:
        return ""
    partial = " (provvisoria)" if any(m.winner is None for m in matches) else ""
    questions = sum(1 for m in matches if m.winner)  # domande che hanno già il risultato (annullate escluse)
    out = ["", "", f"<b>TOP 3 di Giornata</b>{partial}"]
    for medal, step in zip("🥇🥈🥉", steps):
        out += [f"{medal} {escape(r.display)} - {r.points}pt - {r.correct}/{questions}" for r in step]
    bonus = []
    for r in rows:
        n = len(r.score.sensitivo) if r.score else 0
        if n:
            bonus.append(f"🧙‍♂️ Sensitivo: {escape(r.display)}" + (f" ×{n}" if n > 1 else ""))
    bonus += [f"🎯 9 Dart: {escape(r.display)}" for r in rows if r.score and r.score.nine_dart]
    if bonus:
        out += ["", "<b>Bonus</b>"] + bonus
    return "\n".join(out)


async def _matches_target_group(ctx: ContextTypes.DEFAULT_TYPE, s: Session) -> int | None:
    """Gruppo in cui mandare l'elenco: quello della giornata, altrimenti quello dell'ultima giornata lanciata."""
    return s.chat_id or await db(ctx).last_group_chat()


async def cmd_matches(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/partite <id_giornata>: evento, giornata, orario e l'elenco delle partite, in testo.

    In privato mostra l'elenco e chiede con un bottone se mandarlo nel gruppo; nel gruppo cancella
    il comando e manda l'elenco come messaggio a sé (non come risposta)."""
    if not is_admin(update, ctx):
        return
    chat = update.effective_chat
    sid = parse_session_arg(ctx)
    s = await db(ctx).get_session(sid) if sid else None
    if not s:
        await reply(update, "Uso: /partite <i>id_giornata</i> (vedi /giornate)")
        return
    if chat.type != ChatType.PRIVATE:
        try:
            await update.effective_message.delete()
        except TelegramError:
            pass
        await ctx.bot.send_message(chat.id, await _matches_text(ctx, s, extras=False), parse_mode=ParseMode.HTML,
                                   disable_web_page_preview=True, **await matches_kw(ctx, chat.id))
        return
    text = await _matches_text(ctx, s)
    await reply(update, text, reply_markup=None if s.launched_at else InlineKeyboardMarkup([[extras_button(s.id)]]))
    if await _matches_target_group(ctx, s) is None:
        await reply(update, "Nessun gruppo conosciuto: lancia <code>/partite</code> direttamente nel gruppo.")
        return
    if s.event_id and await db(ctx).get_bracket(s.event_id):
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏆 FULL", callback_data=f"ptb:{s.id}:y"),
                                    InlineKeyboardButton("🔎 LIGHT", callback_data=f"ptb:{s.id}:light"),
                                    InlineKeyboardButton("NO", callback_data=f"ptb:{s.id}:n")]])
        await reply(update, "Aggiorno il tabellone?", reply_markup=kb)
        return
    await reply(update, "Le mando nel gruppo?", reply_markup=_matches_group_kb(s.id, False))


def _matches_group_kb(session_id: int, with_bracket: bool, light: bool = False) -> InlineKeyboardMarkup:
    """light: il tabellone scelto è quello LIGHT, e va mandato così anche nel gruppo (":light" nei bottoni)."""
    end = ":light" if light else ""
    if not with_bracket:
        return InlineKeyboardMarkup([[InlineKeyboardButton("📣 Sì, manda nel gruppo", callback_data=f"ptg:{session_id}"),
                                      InlineKeyboardButton("No", callback_data="ptg:no")]])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📣 Elenco + tabellone", callback_data=f"ptg:{session_id}:lb{end}")],
        [InlineKeyboardButton("📋 Solo elenco", callback_data=f"ptg:{session_id}:l{end}"),
         InlineKeyboardButton("🏆 Solo tabellone", callback_data=f"ptg:{session_id}:b{end}")],
        [InlineKeyboardButton("No", callback_data="ptg:no")],
    ])


async def cb_matches_bracket(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Dopo /partite in privato: "Aggiorno il tabellone?" FULL (y) o LIGHT -> anteprima immagine; poi chiede se
    mandare nel gruppo."""
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    _, sid, ans = q.data.split(":")
    s = await db(ctx).get_session(int(sid))
    if not s:
        await q.answer()
        await q.edit_message_text("Giornata non trovata.")
        return
    chat_id = q.message.chat.id
    with_bracket = False
    light = ans == "light"
    if ans in ("y", "light"):
        await q.answer("Preparo il tabellone…")
        await q.edit_message_text("🏆 Tabellone aggiornato:")
        made = await _bracket_png(ctx, s.event_id, light) if s.event_id else None
        if made:
            png, caption = made
            await ctx.bot.send_photo(chat_id, png, caption=caption, parse_mode=ParseMode.HTML)
            with_bracket = True
            emails = await _bracket_emails(ctx)
            if emails:
                n = len(emails)
                end = ":light" if light else ""
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("📧 Sì, manda", callback_data=f"pml:{s.id}:y{end}"),
                    InlineKeyboardButton("No", callback_data=f"pml:{s.id}:n{end}")]])
                await ctx.bot.send_message(
                    chat_id, f"📧 Lo mando anche per mail? ({n} indirizz{'o' if n == 1 else 'i'}, vedi /aggiungi_mail)",
                    reply_markup=kb)
                return
        else:
            await ctx.bot.send_message(chat_id, "Nessun tabellone per questo evento (vedi /tabellone_imposta).")
    else:
        await q.answer()
        await q.edit_message_text("Ok, tabellone non aggiornato.")
    await ctx.bot.send_message(chat_id, "Le mando nel gruppo?", reply_markup=_matches_group_kb(s.id, with_bracket, light))


async def cb_matches_bracket_mail(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Dopo il tabellone aggiornato: "Lo mando anche per mail?" sì -> email con l'immagine; poi la domanda del gruppo."""
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    _, sid, ans, *rest = q.data.split(":")
    light = "light" in rest
    s = await db(ctx).get_session(int(sid))
    if not s:
        await q.answer()
        await q.edit_message_text("Giornata non trovata.")
        return
    chat_id = q.message.chat.id
    if ans == "y":
        await q.answer("Mando la mail…")
        await q.edit_message_text("📧 " + await _send_bracket_mail(ctx, s.event_id, light))
    else:
        await q.answer()
        await q.edit_message_text("Ok, niente mail.")
    await ctx.bot.send_message(chat_id, "Le mando nel gruppo?", reply_markup=_matches_group_kb(s.id, True, light))


async def _bracket_emails(ctx: ContextTypes.DEFAULT_TYPE) -> list[str]:
    return mailer.parse_saved(await db(ctx).get_setting(mailer.SETTING_KEY))


async def _send_bracket_mail(ctx: ContextTypes.DEFAULT_TYPE, event_id: int | None, light: bool = False) -> str:
    """Manda per mail l'immagine del tabellone agli indirizzi di /aggiungi_mail. Ritorna l'esito da mostrare."""
    emails = await _bracket_emails(ctx)
    if not emails:
        return "Nessun indirizzo: aggiungili con /aggiungi_mail."
    made = await _bracket_png(ctx, event_id, light) if event_id else None
    if not made:
        return "Nessun tabellone per questo evento."
    png, caption = made
    m = re.search(r"<b>(.*?)</b>", caption)
    title = (html_unescape(m.group(1)) if m else "") or "Tabellone"
    when = datetime.now(cfg(ctx).tz)
    html = (f"<p>Ciao!</p><p>In allegato il tabellone aggiornato di <b>{escape(title)}</b> "
            f"({when:%d/%m/%Y %H:%M}).</p><p>{escape(cfg(ctx).cover_title)}</p>")
    fname = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-").lower() or "tabellone"
    try:
        await mailer.send_image(emails, f"Tabellone aggiornato · {title}", html, png,
                                f"tabellone-{fname}-{when:%Y%m%d-%H%M}.png")
    except mailer.MailError as e:
        log.warning("tabellone non inviato per mail: %s", e)
        return f"⚠️ Mail non mandata: {escape(str(e))}"
    return f"Tabellone mandato per mail a {len(emails)} indirizz{'o' if len(emails) == 1 else 'i'}."


def _mail_list_view(emails: list[str]) -> tuple[str, InlineKeyboardMarkup | None]:
    if not emails:
        text = "📧 Nessun indirizzo salvato per il tabellone."
    else:
        text = "📧 <b>Il tabellone aggiornato va per mail a:</b>\n" + "\n".join(
            f"{i}. {escape(e)}" for i, e in enumerate(emails, 1))
        text += "\n\nTocca 🗑 per togliere un indirizzo."
    text += "\n\nPer aggiungerne: <code>/aggiungi_mail nome@esempio.it</code> (anche più di uno, separati da spazio)"
    if not mailer.configured():
        text += ("\n\n⚠️ Invio non ancora attivo: su Render mancano <code>BREVO_API_KEY</code> e "
                 "<code>MAIL_FROM</code>.")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"🗑 {e}", callback_data=f"mla:del:{i}")]
                               for i, e in enumerate(emails)]) if emails else None
    return text, kb


async def cmd_add_mail(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/aggiungi_mail [indirizzi]: indirizzi a cui mandare il tabellone aggiornato; senza argomenti li elenca."""
    if not is_admin(update, ctx):
        return
    if update.effective_chat.type != ChatType.PRIVATE:
        try:
            await update.effective_message.delete()
        except TelegramError:
            pass
        return
    emails = await _bracket_emails(ctx)
    raw = " ".join(ctx.args)
    if not raw:
        text, kb = _mail_list_view(emails)
        await reply(update, text, reply_markup=kb)
        return
    ok, bad = mailer.split_addresses(raw)
    added = [e for e in ok if e not in emails]
    emails += added
    if added:
        await db(ctx).set_setting(mailer.SETTING_KEY, "\n".join(emails))
    head = []
    if added:
        head.append("✅ Aggiunt" + ("o: " if len(added) == 1 else "i: ") + ", ".join(escape(e) for e in added))
    if len(ok) > len(added):
        head.append("Già in elenco: " + ", ".join(escape(e) for e in ok if e not in added))
    if bad:
        head.append("⚠️ Non sembrano indirizzi email: " + ", ".join(escape(b) for b in bad))
    text, kb = _mail_list_view(emails)
    await reply(update, "\n".join(head) + "\n\n" + text, reply_markup=kb)


async def cb_mail_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    parts = q.data.split(":")
    emails = await _bracket_emails(ctx)
    if len(parts) == 3 and parts[1] == "del" and parts[2].isdigit() and int(parts[2]) < len(emails):
        gone = emails.pop(int(parts[2]))
        if emails:
            await db(ctx).set_setting(mailer.SETTING_KEY, "\n".join(emails))
        else:
            await db(ctx).delete_setting(mailer.SETTING_KEY)
        await q.answer(f"Tolto {gone}")
    else:
        await q.answer()
    text, kb = _mail_list_view(emails)
    await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cb_matches_to_group(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    parts = q.data.split(":")
    arg = parts[1]
    what = parts[2] if len(parts) > 2 else "l"  # l = elenco, b = tabellone, lb = tutti e due
    light = "light" in parts[3:]
    s = await db(ctx).get_session(int(arg)) if arg.isdigit() else None
    if not s:
        await q.answer()
        await q.edit_message_text("Ok, non le mando.")
        return
    group = await _matches_target_group(ctx, s)
    if group is None:
        await q.answer("Nessun gruppo conosciuto", show_alert=True)
        return
    await q.answer("Mando…")
    sent = []
    topic = await matches_kw(ctx, group)
    try:
        if "l" in what:
            await ctx.bot.send_message(group, await _matches_text(ctx, s, extras=False), parse_mode=ParseMode.HTML,
                                       disable_web_page_preview=True, **topic)
            sent.append("Elenco partite")
        if "b" in what and s.event_id:
            made = await _bracket_png(ctx, s.event_id, light)
            if made:
                await ctx.bot.send_photo(group, made[0], caption=made[1], parse_mode=ParseMode.HTML, **topic)
                sent.append("tabellone" if sent else "Tabellone")
    except TelegramError as e:
        log.warning("elenco partite/tabellone non inviato al gruppo %s: %s", group, e)
        await q.edit_message_text("⚠️ Non sono riuscito a mandarle nel gruppo." + send_error_hint(e))
        return
    await q.edit_message_text(f"📣 {' e '.join(sent) or 'Niente'} mandato nel gruppo.")


# ---------------------------------------------------------------- tabellone

async def _bracket_png(ctx: ContextTypes.DEFAULT_TYPE, event_id: int,
                       light: bool = False) -> tuple[bytes, str] | None:
    """Immagine del tabellone dell'evento con i risultati salvati, e la didascalia. None se non c'è tabellone.

    light: solo dal turno in corso in poi (vedi bracket.light_start), con caselle e scritte più grandi."""
    d = db(ctx)
    saved = await d.get_bracket(event_id)
    if not saved:
        return None
    title, draw = saved
    ev = await d.get_event(event_id)
    players = [bracket.Player.from_json(p) for p in draw]
    rounds = bracket.build_rounds(players, await d.event_matches(event_id))
    done, total = bracket.progress(rounds)
    ev_name = ev.name if ev else ""
    title = title or ev_name or "Tabellone"
    subtitle = f"TABELLONE · {ev_name}" if ev_name and ev_name.casefold() != title.casefold() else "TABELLONE"
    updated = f"aggiornato {datetime.now(cfg(ctx).tz):%d/%m %H:%M} · risultati {done}/{total}"
    names = bracket.round_names(len(rounds))
    try:
        dates = schedule.set_bracket_dates(rounds, await schedule.fetch(), cfg(ctx).tz)
    except pdcapi.FetchError:  # sito PDC giù: tabellone senza date
        dates = []
    if light:
        start = bracket.light_start(rounds)
        rounds, names, dates = rounds[start:], names[start:], dates[start:]
    png = await asyncio.to_thread(images.bracket_image, title, subtitle, rounds, names, updated, light, dates)
    return png, f"🏆 <b>{escape(title)}</b> · tabellone ({done}/{total} risultati)"


async def _bracket_event(ctx: ContextTypes.DEFAULT_TYPE, ref: str) -> Event | None:
    d = db(ctx)
    if ref:
        return await d.find_event(ref)
    return await d.active_event() or await d.latest_event()


def _command_body(update: Update) -> tuple[str, str]:
    """'/tabellone_imposta 3\nriga1\nriga2' -> ('3', 'riga1\nriga2')."""
    text = (update.effective_message.text or "")
    first, _, rest = text.partition("\n")
    arg = first.split(maxsplit=1)[1].strip() if len(first.split(maxsplit=1)) > 1 else ""
    return arg, rest.strip()


DRAW_HELP = ("Incolla le partite del <b>1° turno</b> nell'ordine del tabellone (dall'alto in basso), una per riga:\n"
             "<code>1 Wessel Nijman NED - 64 Henry Coates ENG</code>\n"
             "Testa di serie e nazione (sigla o bandiera 🇳🇱) sono facoltative: va bene anche "
             "<code>Nijman - Coates</code>.\n"
             "Facoltativa una prima riga <code>Titolo: Players Championship Finals</code> "
             "(altrimenti uso il nome dell'evento).\n"
             "Servono 2, 4, 8, 16, 32 o 64 partite. I risultati li prendo dalle partite delle giornate dell'evento, "
             "abbinandole per nome.")


async def bracket_set_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not _private_admin(update, ctx):
        return ConversationHandler.END
    arg, body = _command_body(update)
    ev = await _bracket_event(ctx, arg)
    if not ev:
        await reply(update, "Nessun evento trovato: apri un evento con /start_event (o indica ID o nome).")
        return ConversationHandler.END
    ctx.user_data["bracket_event"] = ev.id
    if body:
        return await _bracket_save(update, ctx, body)
    await reply(update, f"🏆 Tabellone dell'evento <b>#{ev.id} {escape(ev.name)}</b>.\n\n{DRAW_HELP}\n\n/annulla per uscire.")
    return BR_DRAW


async def bracket_set_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    return await _bracket_save(update, ctx, update.message.text)


async def _bracket_save(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str) -> int:
    try:
        title, players = bracket.parse_draw(text)
    except ParseError as e:
        await reply(update, f"⚠️ {escape(str(e))}\n\nRimanda l'elenco completo (o /annulla).")
        return BR_DRAW
    eid = ctx.user_data.pop("bracket_event", None)
    if eid is None:
        return ConversationHandler.END
    await db(ctx).save_bracket(eid, title, [p.to_json() for p in players])
    await reply(update, f"✅ Tabellone salvato: {len(players) // 2} partite del 1° turno. Ecco l'anteprima:")
    await _send_bracket_preview(ctx, update.effective_chat.id, eid)
    return ConversationHandler.END


async def bracket_set_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data.pop("bracket_event", None)
    await reply(update, "Ok, tabellone non salvato.")
    return ConversationHandler.END


async def _send_bracket_preview(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, event_id: int) -> None:
    made = await _bracket_png(ctx, event_id)
    if not made:
        await ctx.bot.send_message(chat_id, "Nessun tabellone per questo evento: crealo con /tabellone_imposta.")
        return
    await ctx.bot.send_photo(chat_id, made[0], caption=made[1], parse_mode=ParseMode.HTML)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📣 Sì, manda nel gruppo", callback_data=f"tbg:{event_id}"),
                                InlineKeyboardButton("No", callback_data="tbg:no")]])
    await ctx.bot.send_message(chat_id, "Lo mando nel gruppo?", reply_markup=kb)


async def cmd_bracket(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/tabellone [evento]: in privato anteprima + bottone per il gruppo; nel gruppo lo pubblica subito."""
    if not is_admin(update, ctx):
        return
    chat = update.effective_chat
    ev = await _bracket_event(ctx, " ".join(ctx.args))
    if not ev:
        await reply(update, "Nessun evento trovato.")
        return
    if chat.type == ChatType.PRIVATE:
        await _send_bracket_preview(ctx, chat.id, ev.id)
        return
    try:
        await update.effective_message.delete()
    except TelegramError:
        pass
    made = await _bracket_png(ctx, ev.id)
    if made:
        await ctx.bot.send_photo(chat.id, made[0], caption=made[1], parse_mode=ParseMode.HTML,
                                 **await matches_kw(ctx, chat.id))


async def cb_bracket_to_group(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    arg = q.data.split(":")[1]
    if not arg.isdigit():
        await q.answer()
        await q.edit_message_text("Ok, non lo mando.")
        return
    eid = int(arg)
    d = db(ctx)
    sids = await d.event_session_ids(eid)
    group = None
    for sid in reversed(sids):
        s = await d.get_session(sid)
        if s and s.chat_id:
            group = s.chat_id
            break
    group = group or await d.last_group_chat()
    if group is None:
        await q.answer("Nessun gruppo conosciuto", show_alert=True)
        return
    await q.answer("Mando…")
    made = await _bracket_png(ctx, eid)
    try:
        if made:
            await ctx.bot.send_photo(group, made[0], caption=made[1], parse_mode=ParseMode.HTML,
                                     **await matches_kw(ctx, group))
    except TelegramError as e:
        log.warning("tabellone non inviato al gruppo %s: %s", group, e)
        await q.edit_message_text("⚠️ Non sono riuscito a mandarlo nel gruppo." + send_error_hint(e))
        return
    await q.edit_message_text("📣 Tabellone mandato nel gruppo.")


def _private_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    return is_admin(update, ctx) and update.effective_chat.type == ChatType.PRIVATE


async def _stop_open_polls(ctx: ContextTypes.DEFAULT_TYPE, s: Session, matches: list[Match]) -> int:
    """Chiude su Telegram i sondaggi ancora aperti di una giornata che sta per essere eliminata."""
    if not s.chat_id or s.closed_at:
        return 0
    n = 0
    for m in matches:
        if m.poll_message_id:
            try:
                await ctx.bot.stop_poll(s.chat_id, m.poll_message_id)
                n += 1
            except TelegramError:
                pass
    return n


NO_KB = InlineKeyboardButton("❌ Annulla", callback_data="delx")


async def cmd_delete_session(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _private_admin(update, ctx):
        return
    sid = parse_session_arg(ctx)
    s = await db(ctx).get_session(sid) if sid else None
    if not s:
        await reply(update, "Uso: /delete_session <i>id</i> (vedi /giornate)")
        return
    n_matches, n_votes = await db(ctx).session_stats(sid)
    extra = ""
    if s.launched_at and not s.closed_at:
        extra = "\nI sondaggi ancora aperti nel gruppo verranno chiusi."
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Sì, elimina", callback_data=f"dels:{sid}"), NO_KB]])
    await reply(update, f"Eliminare la giornata <b>#{sid} {escape(s.name)}</b>?\n"
                        f"Verranno cancellate {n_matches} partite e {n_votes} voti, e spariranno dalle classifiche."
                        f"{extra}\nI messaggi già pubblicati nel gruppo restano.", reply_markup=kb)


async def cmd_delete_event(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _private_admin(update, ctx):
        return
    d = db(ctx)
    ref = " ".join(ctx.args).strip()
    ev = await d.find_event(ref) if ref else None
    if not ev:
        await reply(update, "Uso: /delete_event <i>id o nome</i> (vedi /eventi)")
        return
    n_s, n_m, n_v = await d.event_stats(ev.id)
    rows = [[InlineKeyboardButton(f"🗑 Evento + {n_s} giornate", callback_data=f"dele:{ev.id}:all")]] if n_s else []
    rows.append([InlineKeyboardButton("🗑 Solo l'evento" + (" (le giornate restano)" if n_s else ""),
                                      callback_data=f"dele:{ev.id}:only")])
    rows.append([NO_KB])
    await reply(update, f"Eliminare l'evento <b>#{ev.id} {escape(ev.name)}</b>?\n"
                        f"Contiene {n_s} giornate, {n_m} partite e {n_v} voti.\n\n"
                        f"• <b>Evento + giornate</b>: cancella tutto, voti compresi.\n"
                        f"• <b>Solo l'evento</b>: le giornate restano (senza evento) e contano ancora "
                        f"nella classifica globale.", reply_markup=InlineKeyboardMarkup(rows))


async def cmd_delete_match(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/delete_match id_giornata [numero_partita]: senza numero mostra le partite come bottoni."""
    if not _private_admin(update, ctx):
        return
    d = db(ctx)
    sid = parse_session_arg(ctx)
    s = await d.get_session(sid) if sid else None
    if not s:
        await reply(update, "Uso: /delete_match <i>id_giornata</i> [<i>numero partita</i>]")
        return
    matches = await d.get_matches(sid)
    if len(ctx.args) > 1 and ctx.args[1].isdigit():
        m = next((m for m in matches if m.position == int(ctx.args[1])), None)
        if not m:
            await reply(update, f"La giornata #{sid} non ha una partita {escape(ctx.args[1])}.")
            return
        await _confirm_match_delete(ctx, update.effective_chat.id, m, s)
        return
    if not matches:
        await reply(update, "Questa giornata non ha partite.")
        return
    kb = [[InlineKeyboardButton(f"{_num(m)}{m.label()}", callback_data=f"delm:{m.id}:ask")] for m in matches]
    kb.append([NO_KB])
    await reply(update, f"Quale partita della giornata <b>#{sid} {escape(s.name)}</b> vuoi eliminare?",
                reply_markup=InlineKeyboardMarkup(kb))


async def _confirm_match_delete(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, m: Match, s: Session,
                                edit=None) -> None:
    n_votes = await db(ctx).match_votes(m.id)
    poll = "\nIl suo sondaggio nel gruppo verrà chiuso." if (m.poll_message_id and not s.closed_at) else ""
    text = (f"Eliminare la partita <b>{_num(m)}{escape(m.label())}</b> (giornata #{s.id})?\n"
            f"Verranno cancellati i suoi {n_votes} voti e i punti relativi. Le partite successive vengono "
            f"rinumerate.{poll}")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Sì, elimina", callback_data=f"delm:{m.id}:yes"), NO_KB]])
    if edit:
        await edit(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    else:
        await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cb_delete(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    await q.answer()
    d = db(ctx)
    kind, *rest = q.data.split(":")
    if kind == "delx":
        await q.edit_message_text("Ok, non elimino nulla.")
        return

    if kind == "dels":
        s = await d.get_session(int(rest[0]))
        if not s:
            await q.edit_message_text("Giornata non trovata (già eliminata?).")
            return
        stopped = await _stop_open_polls(ctx, s, await d.get_matches(s.id))
        await d.delete_session(s.id)
        await q.edit_message_text(f"🗑 Giornata #{s.id} {s.name} eliminata."
                                  + (f" Chiusi {stopped} sondaggi." if stopped else ""))
        return

    if kind == "dele":
        ev = await d.get_event(int(rest[0]))
        if not ev:
            await q.edit_message_text("Evento non trovato (già eliminato?).")
            return
        with_sessions = rest[1] == "all"
        stopped = 0
        if with_sessions:
            for sid in await d.event_session_ids(ev.id):
                s = await d.get_session(sid)
                stopped += await _stop_open_polls(ctx, s, await d.get_matches(sid))
        await d.delete_event(ev.id, with_sessions)
        await q.edit_message_text(f"🗑 Evento #{ev.id} {ev.name} eliminato"
                                  + (" con tutte le sue giornate." if with_sessions else "; le giornate restano.")
                                  + (f" Chiusi {stopped} sondaggi." if stopped else ""))
        return

    if kind == "delm":
        m = await d.get_match(int(rest[0]))
        if not m:
            await q.edit_message_text("Partita non trovata (già eliminata?).")
            return
        s = await d.get_session(m.session_id)
        if rest[1] == "ask":
            await _confirm_match_delete(ctx, q.message.chat.id, m, s, edit=q.edit_message_text)
            return
        await _stop_open_polls(ctx, s, [m])
        await d.delete_match(m.id)
        await q.edit_message_text(f"🗑 Partita {m.label()} eliminata dalla giornata #{s.id}.")


# ---------------------------------------------------------------- /modifica_partita, /escludi_partita

def _can_relaunch(s: Session, c: Config) -> bool:
    """Si può ripubblicare un sondaggio solo se la giornata è stata lanciata e i voti sono ancora aperti."""
    return bool(s.launched_at and s.chat_id and not s.closed_at
                and (close_time(s, c) - now_utc()).total_seconds() >= 15)


async def cmd_edit_match(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/modifica_partita <id_partita> <Giocatore 1 - Giocatore 2>: corregge i nomi, la partita resta in programma."""
    if not _private_admin(update, ctx):
        return
    c, d = cfg(ctx), db(ctx)
    mid = parse_session_arg(ctx)
    m = await d.get_match(mid) if mid else None
    if not m:
        await reply(update, "Uso: /modifica_partita <i>id_partita</i> <i>Giocatore 1 - Giocatore 2</i>\n"
                            "(gli ID delle partite sono in /giornate)")
        return
    if m.options:
        what = "una domanda extra" if m.is_extra else "il sondaggio «vince l'evento»"
        await reply(update, f"La #{m.id} è {what}: si aggiorna da sola correggendo la partita a cui si riferisce.")
        return
    s = await d.get_session(m.session_id)
    names = " ".join(ctx.args[1:]).strip()
    if not names:
        await reply(update, f"✏️ Partita #{m.id} (giornata #{s.id} {escape(s.name)}):\n"
                            f"<b>{_num(m)}{escape(m.label())}</b>\n\n"
                            f"Copia, correggi il nome e rimandalo:\n"
                            f"<code>/modifica_partita {m.id} {escape(m.player1)} - {escape(m.player2)}</code>")
        return
    try:
        (p1, p2), *more = parse_matches(names)
        if more:
            raise ParseError("Una partita sola, sulla stessa riga del comando.")
    except ParseError as e:
        await reply(update, f"⚠️ {escape(str(e))}\nFormato: <code>/modifica_partita {m.id} Giocatore 1 - Giocatore 2</code>")
        return
    if (p1, p2) == (m.player1, m.player2):
        await reply(update, "I nomi sono già questi: non cambio nulla.")
        return
    old = await d.rename_match(m.id, p1, p2)
    family = await d.match_family(m.id)
    n_extra = len(family) - 1
    lines = [f"✏️ Partita #{m.id} corretta (giornata #{s.id} {escape(s.name)}):",
             f"prima: {escape(old[0])} - {escape(old[1])}",
             f"ora: <b>{_num(m)}{escape(p1)} - {escape(p2)}</b>"]
    if n_extra:
        lines.append(f"Aggiornate anche le sue {n_extra} domande extra.")
    published = [x for x in family if x.poll_id]
    if not s.launched_at or not published:
        lines.append("Il sondaggio non è ancora pubblicato: uscirà con i nomi giusti.")
        await reply(update, "\n".join(lines))
        return
    if not _can_relaunch(s, c):
        lines.append("I sondaggi della giornata sono già chiusi: non si può rilanciare. "
                     f"Se i voti non devono contare: <code>/escludi_partita {m.id}</code>")
        await reply(update, "\n".join(lines))
        return
    n_votes = await d.family_votes(m.id)
    lines.append(f"\n🔁 Vuoi rilanciare il sondaggio nel gruppo con i nomi giusti?\n"
                 f"Il vecchio sondaggio viene tolto e i suoi <b>{n_votes}</b> voti cancellati"
                 + (f" (anche quelli delle {n_extra} domande extra, che vengono ripubblicate)" if n_extra else "")
                 + ": chi aveva votato deve rivotare.\nCon «No» resta tutto com'è.")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔁 Sì, rilancia", callback_data=f"mp:{m.id}:yes"),
                                InlineKeyboardButton("No", callback_data=f"mp:{m.id}:no")]])
    await reply(update, "\n".join(lines), reply_markup=kb)


async def cb_edit_match(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    await q.answer()
    c, d = cfg(ctx), db(ctx)
    _, mid, answer = q.data.split(":")
    m = await d.get_match(int(mid))
    if answer == "no" or m is None:
        await q.edit_message_text("Ok, nessun rilancio: i nomi sono corretti, il sondaggio nel gruppo resta quello di "
                                  "prima." if m else "Partita non trovata (eliminata?).")
        return
    s = await d.get_session(m.session_id)
    if not _can_relaunch(s, c):
        await q.edit_message_text("⚠️ I sondaggi della giornata sono già chiusi: non si può più rilanciare. "
                                  f"Se i voti non devono contare: /escludi_partita {m.id}")
        return
    family = await d.match_family(m.id)
    deleted = await d.delete_family_votes(m.id)
    closes = close_time(s, c)
    ok, failed = 0, []
    for x in family:
        if x.poll_message_id:  # il vecchio sondaggio sparisce dal gruppo (se è già stato cancellato, pazienza)
            try:
                await ctx.bot.delete_message(s.chat_id, x.poll_message_id)
            except TelegramError:
                try:
                    await ctx.bot.stop_poll(s.chat_id, x.poll_message_id)
                except TelegramError:
                    pass
        await d.clear_poll(x.id)
        try:
            await _send_match_poll(ctx, s.chat_id, x, closes)
            ok += 1
        except TelegramError as e:
            log.exception("rilancio sondaggio fallito")
            failed.append(f"{_num(x)}{x.label()}: {e}")
    text = (f"🔁 Sondaggio rilanciato nel gruppo: {ok}/{len(family)} pubblicati, {deleted} voti vecchi cancellati.\n"
            f"Chiusura alle {fmt_dt(closes, c.tz)}.")
    if failed:
        text += ("\n⚠️ Errori:\n" + "\n".join(failed)
                 + f"\nSe un sondaggio compare lo stesso nel gruppo, cancellalo; poi nel gruppo: "
                   f"/lancia_sondaggi {s.id} mancanti")
    await q.edit_message_text(text)


async def cmd_exclude_match(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/escludi_partita <id_partita>: cancella i voti della partita, che così non conta in classifica."""
    if not _private_admin(update, ctx):
        return
    d = db(ctx)
    mid = parse_session_arg(ctx)
    m = await d.get_match(mid) if mid else None
    if not m:
        await reply(update, "Uso: /escludi_partita <i>id_partita</i> (gli ID delle partite sono in /giornate)")
        return
    s = await d.get_session(m.session_id)
    family = await d.match_family(m.id)
    n_votes = await d.family_votes(m.id)
    extra = (f" e delle sue {len(family) - 1} domande extra" if len(family) > 1 else "")
    poll = ("\nIl sondaggio nel gruppo viene chiuso, così non arrivano altri voti."
            if s.launched_at and not s.closed_at and any(x.poll_message_id for x in family) else "")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Sì, escludi", callback_data=f"esc:{m.id}"), NO_KB]])
    await reply(update, f"Escludere dal conteggio <b>{_num(m)}{escape(m.label())}</b> (giornata #{s.id} "
                        f"{escape(s.name)})?\nVerranno cancellati i <b>{n_votes}</b> voti della partita{extra}: "
                        f"nessuno prende punti da lì. La partita resta nel programma.{poll}", reply_markup=kb)


async def cb_exclude_match(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    await q.answer()
    d = db(ctx)
    m = await d.get_match(int(q.data.split(":")[1]))
    if m is None:
        await q.edit_message_text("Partita non trovata (eliminata?).")
        return
    s = await d.get_session(m.session_id)
    family = await d.match_family(m.id)
    stopped = await _stop_open_polls(ctx, s, family)
    n = await d.delete_family_votes(m.id)
    await q.edit_message_text(f"🚫 {_num(m)}{m.label()} esclusa dal conteggio: cancellati {n} voti."
                              + (" Sondaggio chiuso nel gruppo." if stopped else ""))


# ---------------------------------------------------------------- /aggiungi_voto
# L'admin vota per conto di un utente (es. si è dimenticato): il voto non compare nel sondaggio di Telegram,
# ma conta per punti, classifiche e bonus come gli altri. Prima schermata: partite col sondaggio pubblicato
# (anche chiuso) senza risultato. Con «📂 Partite con risultato» si sceglie una giornata già lanciata e si vota
# anche su partite col risultato inserito: i punti si ricalcolano da soli.
# callback_data: av:<uid> (elenco), av:<uid>:g (giornate), av:<uid>:s:<sid> (partite della giornata),
# av:<uid>:m:<mid> (scelta), av:<uid>:v:<mid>:<n> (salva), av:<uid>:end

ADD_VOTE_USAGE = ("Uso: /aggiungi_voto <i>@username</i> (oppure l'ID numerico o il nome).\n"
                  "Poi tocchi la partita e il giocatore votato, una partita dopo l'altra.")


def _user_name(row: tuple) -> str:
    return display_name(row[1], row[2], row[3])


def _btn_text(text: str, limit: int = 60) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


async def _open_vote_matches(ctx: ContextTypes.DEFAULT_TYPE) -> list[tuple[Session, list[Match]]]:
    """Giornate lanciate e i loro sondaggi pubblicati senza risultato (anche a sondaggio chiuso)."""
    d = db(ctx)
    out = []
    for s in await d.sessions_awaiting_results():
        ms = [m for m in await d.get_matches(s.id) if m.poll_id and m.winner is None]
        if ms:
            out.append((s, ms))
    return out


async def _vote_user_name(ctx: ContextTypes.DEFAULT_TYPE, uid: int) -> str | None:
    users = await db(ctx).find_users(str(uid))
    return escape(_user_name(users[0])) if users else None


def _session_state(s: Session, c: Config) -> str:
    if s.closed_at or now_utc() >= close_time(s, c):
        return "sondaggi chiusi"
    return f"sondaggi aperti fino alle {close_time(s, c).astimezone(c.tz):%H:%M}"


def _vote_btn(uid: int, m: Match, voted: dict[int, int]) -> list[InlineKeyboardButton]:
    mark = "✅" if m.id in voted else "▫️"
    res = " 🏁" if m.winner is not None else ""
    return [InlineKeyboardButton(_btn_text(f"{mark} {_num(m)}{m.label()}{res}"), callback_data=f"av:{uid}:m:{m.id}")]


def _back_cb(uid: int, m: Match) -> str:
    """Dove tornare dopo un voto: partite senza risultato → elenco iniziale, altrimenti la sua giornata."""
    return f"av:{uid}" if m.winner is None else f"av:{uid}:s:{m.session_id}"


async def _add_vote_menu(ctx: ContextTypes.DEFAULT_TYPE, uid: int, head: str = "") -> tuple[str, InlineKeyboardMarkup | None]:
    d, c = db(ctx), cfg(ctx)
    name = await _vote_user_name(ctx, uid)
    if name is None:
        return "Utente non trovato.", None
    groups = await _open_vote_matches(ctx)
    lines = [head] if head else []
    lines.append(f"🗳 Voti per conto di <b>{name}</b>")
    rows = []
    if not groups:
        lines.append("\nNessuna partita senza risultato. Per votare su partite che hanno già il risultato "
                     "tocca 📂 Partite con risultato.")
    else:
        voted = await d.user_votes(uid, [m.id for _, ms in groups for m in ms])
        for s, ms in groups:
            lines.append(f"📁 #{s.id} {escape(s.name)} – {_session_state(s, c)}")
            rows += [_vote_btn(uid, m, voted) for m in ms]
        lines.append("\nTocca una partita e poi il giocatore votato. ✅ = ha già un voto.")
    rows.append([InlineKeyboardButton("📂 Partite con risultato", callback_data=f"av:{uid}:g")])
    rows.append([InlineKeyboardButton("🏁 Fine", callback_data=f"av:{uid}:end")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _add_vote_sessions(ctx: ContextTypes.DEFAULT_TYPE, uid: int) -> tuple[str, InlineKeyboardMarkup]:
    c = cfg(ctx)
    name = await _vote_user_name(ctx, uid) or str(uid)
    rows = [[InlineKeyboardButton(_btn_text(f"📁 #{s.id} {s.name} · {s.starts_at.astimezone(c.tz):%d/%m}"),
                                  callback_data=f"av:{uid}:s:{s.id}")] for s in await db(ctx).launched_sessions()]
    rows.append([InlineKeyboardButton("↩️ Indietro", callback_data=f"av:{uid}")])
    text = (f"🗳 Voti per conto di <b>{name}</b>\nScegli la giornata (ultime lanciate). Si può votare anche sulle "
            "partite che hanno già il risultato: punti e classifiche si ricalcolano da soli.")
    return text, InlineKeyboardMarkup(rows)


async def _add_vote_session(ctx: ContextTypes.DEFAULT_TYPE, uid: int, sid: int,
                            head: str = "") -> tuple[str, InlineKeyboardMarkup]:
    d, c = db(ctx), cfg(ctx)
    name = await _vote_user_name(ctx, uid) or str(uid)
    s = await d.get_session(sid)
    ms = [m for m in await d.get_matches(sid) if m.poll_id] if s else []
    lines = [head] if head else []
    lines.append(f"🗳 Voti per conto di <b>{name}</b>")
    rows = []
    if not ms:
        lines.append("\nQuesta giornata non ha sondaggi pubblicati.")
    else:
        voted = await d.user_votes(uid, [m.id for m in ms])
        lines.append(f"📁 #{s.id} {escape(s.name)} – {_session_state(s, c)}")
        lines.append("\nTocca una partita e poi il giocatore votato. ✅ = ha già un voto, 🏁 = risultato inserito.")
        rows = [_vote_btn(uid, m, voted) for m in ms]
    rows.append([InlineKeyboardButton("↩️ Giornate", callback_data=f"av:{uid}:g"),
                 InlineKeyboardButton("🏁 Fine", callback_data=f"av:{uid}:end")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _add_vote_back(ctx: ContextTypes.DEFAULT_TYPE, uid: int, m: Match, head: str):
    if m.winner is None:
        return await _add_vote_menu(ctx, uid, head)
    return await _add_vote_session(ctx, uid, m.session_id, head)


async def cmd_add_vote(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/aggiungi_voto @username: inserisce voti a nome di un utente, a bottoni."""
    if not is_admin(update, ctx):
        return
    if update.effective_chat.type != ChatType.PRIVATE:
        await reply(update, "Usa /aggiungi_voto in privato con il bot.")
        return
    ref = " ".join(ctx.args or [])
    if not ref.strip():
        await reply(update, ADD_VOTE_USAGE)
        return
    users = await db(ctx).find_users(ref)
    if not users:
        await reply(update, f"Non trovo <b>{escape(ref)}</b> tra gli utenti registrati.\n"
                            "Il bot conosce una persona solo dopo che ha votato almeno un sondaggio o scritto nel "
                            "gruppo (anche un semplice messaggio va bene). Prova anche con l'ID numerico (/mio_id).")
        return
    if len(users) > 1:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(_btn_text(f"{_user_name(u)} ({u[0]})"),
                                                         callback_data=f"av:{u[0]}")] for u in users])
        await reply(update, f"Ho trovato più utenti per <b>{escape(ref)}</b>: chi è?", reply_markup=kb)
        return
    text, kb = await _add_vote_menu(ctx, users[0][0])
    await reply(update, text, reply_markup=kb)


async def cb_add_vote(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    await q.answer()
    d = db(ctx)
    parts = q.data.split(":")
    uid = int(parts[1])
    action = parts[2] if len(parts) > 2 else ""

    async def show(text, kb):
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    if action == "end":
        groups = await _open_vote_matches(ctx)
        name = await _vote_user_name(ctx, uid) or str(uid)
        matches = [m for _, ms in groups for m in ms]
        voted = await d.user_votes(uid, [m.id for m in matches])
        lines = [f"🏁 Fatto. Voti di <b>{name}</b> sulle partite senza risultato: {len(voted)}/{len(matches)}"]
        lines += [f"• {escape(_num(m) + m.label())} → <b>{escape(m.option_name(voted[m.id]))}</b>"
                  for m in matches if m.id in voted]
        await q.edit_message_text("\n".join(lines), parse_mode=ParseMode.HTML)
        return

    if action == "g":
        await show(*await _add_vote_sessions(ctx, uid))
        return

    if action == "s":
        await show(*await _add_vote_session(ctx, uid, int(parts[3])))
        return

    if action in ("m", "v"):
        m = await d.get_match(int(parts[3]))
        if m is None or not m.poll_id:
            await show(*await _add_vote_menu(ctx, uid, "⛔ Quella partita non c'è più (o non ha il sondaggio): "
                                                       "voto non salvato.\n"))
            return
        n_opts = len(m.options) if m.options else 2
        if action == "v":
            choice = int(parts[4])
            if not 1 <= choice <= n_opts:
                return
            res = await d.add_vote_for(m.id, uid, choice, now_utc())
            if res != "ok":
                await show(*await _add_vote_menu(ctx, uid, "⛔ Quella partita non c'è più: voto non salvato.\n"))
                return
            head = f"✅ Salvato: {escape(_num(m) + m.label())} → <b>{escape(m.option_name(choice))}</b>"
            if m.winner is not None:
                head += " (punti ricalcolati)"
            await show(*await _add_vote_back(ctx, uid, m, head + "\n"))
            return
        name = await _vote_user_name(ctx, uid) or str(uid)
        prev = (await d.user_votes(uid, [m.id])).get(m.id)
        text = f"🗳 <b>{escape(_num(m) + m.label())}</b>\nChi ha votato <b>{name}</b>?"
        if m.winner:
            text += (f"\n\n🏁 Risultato già inserito: <b>{escape(m.option_name(m.winner))}</b>. "
                     "Il voto conta subito e i punti si ricalcolano.")
        elif m.winner == 0:
            text += "\n\n🏁 Partita segnata come non disputata: il voto non porta punti."
        if prev:
            text += (f"\n\n⚠️ Ha già votato <b>{escape(m.option_name(prev))}</b>: "
                     "toccando un nome il voto viene sovrascritto.")
        rows = [[InlineKeyboardButton(_btn_text(("✅ " if prev == i else "") + m.option_name(i)),
                                      callback_data=f"av:{uid}:v:{m.id}:{i}")] for i in range(1, n_opts + 1)]
        rows.append([InlineKeyboardButton("↩️ Indietro", callback_data=_back_cb(uid, m))])
        await show(text, InlineKeyboardMarkup(rows))
        return

    await show(*await _add_vote_menu(ctx, uid))


# ---------------------------------------------------------------- mute / smute

async def mute_group(bot, chat_id: int) -> tuple[str | None, str | None]:
    """Muta il gruppo. Ritorna (permessi precedenti in JSON, errore)."""
    try:
        chat = await bot.get_chat(chat_id)
        prev = chat.permissions.to_json() if chat.permissions else None
        await bot.set_chat_permissions(chat_id, ChatPermissions.no_permissions())
        return prev, None
    except TelegramError as e:
        return None, str(e)


async def unmute_group(bot, chat_id: int, saved_json: str | None) -> str | None:
    try:
        if saved_json:
            perms = ChatPermissions.de_json(json.loads(saved_json), bot)
        else:
            perms = ChatPermissions(can_send_messages=True, can_send_audios=True, can_send_documents=True,
                                    can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
                                    can_send_voice_notes=True, can_send_polls=True,
                                    can_send_other_messages=True, can_add_web_page_previews=True)
        await bot.set_chat_permissions(chat_id, perms)
        return None
    except TelegramError as e:
        return str(e)


async def cmd_mute(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type == ChatType.PRIVATE or not is_admin(update, ctx):
        return
    _, err = await mute_group(ctx.bot, update.effective_chat.id)
    await reply(update, f"⚠️ Non riesco a mutare il gruppo: {escape(err)}" if err else "🔇 Gruppo mutato.")


async def cmd_unmute(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type == ChatType.PRIVATE or not is_admin(update, ctx):
        return
    saved = await db(ctx).last_saved_permissions(update.effective_chat.id)
    err = await unmute_group(ctx.bot, update.effective_chat.id, saved)
    await reply(update, f"⚠️ Non riesco a smutare il gruppo: {escape(err)}" if err else "🔊 Gruppo riaperto.")


async def _topic_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE, *, cmd: str, key: str, label: str,
                         what: str, off_text: str, set_extra: str = "") -> None:
    """Imposta (scritto DENTRO un topic), toglie (argomento no) o mostra il topic di un tipo di contenuto."""
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await reply(update, f"Scrivi /{cmd} nel gruppo, <b>dentro il topic</b> che vuoi usare.")
        return
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    arg = ctx.args[0].lower() if ctx.args else ""
    here = here_kw(update).get("message_thread_id")
    current = await d.get_setting(key)
    if arg in ("no", "off", "generale"):
        await d.delete_setting(key)
        text = f"✅ Topic {label} tolto: {off_text}"
    elif here:
        await d.set_setting(key, str(here))
        text = (f"✅ Topic {label} impostato: da ora {what} vanno in <b>questo topic</b>.\n{set_extra}"
                f"Per toglierlo: <code>/{cmd} no</code>")
    else:
        text = ((f"📌 Topic {label} attuale: n. {current}." if current else f"📌 Nessun topic {label} impostato.")
                + f"\nPer sceglierlo scrivi <code>/{cmd}</code> <b>dentro il topic</b>; "
                  f"<code>/{cmd} no</code> per toglierlo.")
    try:  # il comando sparisce dal gruppo, la conferma arriva in privato
        await update.effective_message.delete()
    except TelegramError:
        pass
    try:
        await ctx.bot.send_message(update.effective_user.id, text, parse_mode=ParseMode.HTML)
    except (Forbidden, BadRequest):  # admin anonimo o chat privata mai aperta col bot
        await ctx.bot.send_message(chat.id, text, parse_mode=ParseMode.HTML, **here_kw(update))


async def cmd_poll_topic(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/topic_sondaggi (admin, nel gruppo con i topic): copertina, sondaggi, chiusura, classifiche e podio
    (e partite/tabellone se non c'è /topic_partite) vanno nel topic in cui è scritto. Con il topic niente mute."""
    await _topic_command(
        update, ctx, cmd="topic_sondaggi", key=_poll_topic_key(update.effective_chat.id), label="sondaggi",
        what="copertina, sondaggi, messaggio di chiusura, classifiche e podio",
        off_text="da ora sondaggi e classifiche vanno nel topic generale (e durante l'invio il gruppo viene "
                 "di nuovo mutato).",
        set_extra="Il gruppo non viene più mutato durante l'invio: chiudi il topic agli utenti da Telegram.\n")


async def cmd_matches_topic(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/topic_partite (admin, nel gruppo con i topic): /partite e tabellone mandati nel gruppo vanno nel topic
    in cui è scritto. Senza, vanno nel topic sondaggi (o nel generale)."""
    await _topic_command(
        update, ctx, cmd="topic_partite", key=_matches_topic_key(update.effective_chat.id), label="partite",
        what="gli aggiornamenti partite (/partite con i risultati) e il tabellone",
        off_text="da ora partite e tabellone vanno nel topic sondaggi (o nel generale se non c'è).")


async def cmd_ranking_topic(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/topic_ranking (admin, nel gruppo con i topic): classifiche e podio pubblicati dall'admin vanno nel topic
    in cui è scritto. Senza, vanno nel topic sondaggi (o nel generale)."""
    await _topic_command(
        update, ctx, cmd="topic_ranking", key=_ranking_topic_key(update.effective_chat.id), label="ranking",
        what="le classifiche (/ranking, /ranking_giornata, /ranking_fase, /ranking_evento) e il podio "
             "(/classifica_finale)",
        off_text="da ora classifiche e podio vanno nel topic sondaggi (o nel generale se non c'è).")


async def cmd_wdc_topic(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/topic_ranking_wdc (admin, nel gruppo con i topic): la classifica generale dell'evento va nel topic in cui
    è scritto e viene rimpiazzata (vecchio messaggio cancellato) a ogni /ranking_fase mandata nel gruppo."""
    await _topic_command(
        update, ctx, cmd="topic_ranking_wdc", key=_wdc_topic_key(update.effective_chat.id), label="Ranking WDC",
        what="la <b>classifica generale</b> dell'evento (/ranking_evento)",
        off_text="da ora la classifica generale va nel topic ranking come le altre e non si aggiorna più da sola.",
        set_extra="Ogni volta che mandi nel gruppo la classifica di fase, qui cancello la classifica generale "
                  "precedente e mando quella nuova (con immagine, senza tag).\n")


# ---------------------------------------------------------------- step 2: /lancia_sondaggi

async def cmd_launch(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await reply(update, "Questo comando va lanciato nel gruppo.")
        return
    if not is_admin(update, ctx):
        return
    c, d = cfg(ctx), db(ctx)
    sid = parse_session_arg(ctx)
    s = await d.get_session(sid) if sid else None
    if not s:
        await reply(update, "Uso: /lancia_sondaggi <i>id_giornata</i>")
        return
    mode = ctx.args[1].lower() if len(ctx.args) > 1 else ""
    force, missing_only = mode == "forza", mode == "mancanti"
    if missing_only and not s.launched_at:
        await reply(update, f"La giornata #{sid} non è ancora stata lanciata: "
                            f"usa <code>/lancia_sondaggi {sid}</code>")
        return
    if s.launched_at and not (force or missing_only):
        await reply(update, f"La giornata #{sid} è già stata lanciata.\n"
                            f"Solo i sondaggi non pubblicati: <code>/lancia_sondaggi {sid} mancanti</code>\n"
                            f"Tutto da capo: <code>/lancia_sondaggi {sid} forza</code>")
        return
    closes = close_time(s, c)
    seconds_left = (closes - now_utc()).total_seconds()
    if seconds_left < 15:
        await reply(update, f"I sondaggi di questa giornata si sarebbero dovuti chiudere alle "
                            f"{fmt_dt(closes, c.tz)}: troppo tardi per lanciarli.")
        return
    matches = await d.get_matches(sid)
    if missing_only:
        matches = [m for m in matches if not m.poll_id]
        if not matches:
            await reply(update, f"Giornata #{sid}: tutti i sondaggi risultano già pubblicati. ✅")
            return

    # Il comando stesso sparisce (serve il permesso di cancellare, altrimenti pazienza).
    try:
        await update.effective_message.delete()
    except TelegramError:
        pass

    topic = await game_kw(ctx, chat.id)
    prev_perms = mute_err = None
    if not missing_only:  # per pochi sondaggi mancanti non si muta (e non si toccano i permessi salvati)
        # Con il topic sondaggi (chiuso agli utenti) non si muta: muterebbe anche il topic generale.
        if not topic:
            prev_perms, mute_err = await mute_group(ctx.bot, chat.id)
            if prev_perms:
                await d.save_permissions(sid, prev_perms)
        await d.mark_launched(sid, chat.id)

        event = await d.get_event(s.event_id) if s.event_id else None
        n_games = sum(not m.options for m in matches)
        n_extra = sum(m.is_extra for m in matches)
        lines = ([event.name] if event else []) + [f"Inizio: {fmt_dt(s.starts_at, c.tz)}",
                 f"Voti aperti fino alle {closes.astimezone(c.tz):%H:%M}",
                 f"{n_games} partite · chi vince?" + (f" + {n_extra} extra" if n_extra else "")]
        days = event is not None and event.rules == scoring.RULES_DAYS
        if days:
            rules_txt = (f"Vota il vincitore di ogni partita qui sotto: ogni pronostico giusto vale "
                         f"<b>+{scoring.WIN_POINTS} punti</b>"
                         + (f", ogni domanda extra <b>+{scoring.EXTRA_POINTS}</b>" if n_extra else "") + ".\n"
                         f"🧙‍♂️ Sensitivo +{scoring.SENSITIVO_POINTS} se indovini chi ha votato meno del "
                         f"{int(scoring.SENSITIVO_SHARE * 100)}% · 🎯 9 Dart +{scoring.NINE_DART_POINTS} con "
                         f"almeno {s.nine_dart_target} risposte giuste.\n")
        else:
            rules_txt = "Vota il vincitore di ogni partita qui sotto: ogni pronostico giusto vale <b>+1 punto</b>.\n"
        # Niente comandi nel messaggio: nel gruppo la gente ci cliccherebbe sopra.
        caption = (f"🎯 <b>{escape(c.cover_title)}</b> – {escape(s.name)}"
                   + (f" · {escape(event.name)}" if event else "") + "\n\n"
                   + rules_txt
                   + (f"🏆 Chi vince l'evento vale <b>+{WINNER_POINTS} punti</b>.\n" if any(m.is_winner_poll for m in matches)
                      else "") +
                   f"I sondaggi si chiudono alle <b>{closes.astimezone(c.tz):%H:%M}</b>.")
        try:
            await ctx.bot.send_photo(chat.id, images.cover_image(c.cover_title, s.name, lines),
                                     caption=caption, parse_mode=ParseMode.HTML, **topic)
        except TelegramError as e:
            log.warning("copertina non inviata: %s", e)
            await ctx.bot.send_message(chat.id, caption, parse_mode=ParseMode.HTML, **topic)

    failed, timed_out, last_err = [], False, None
    vs_top = await _vs_top(ctx, s)
    for m in matches:
        if not m.options and not m.is_extra:
            await _send_vs_image(ctx, chat.id, m, vs_top, topic)
        try:
            await _send_match_poll(ctx, chat.id, m, closes)
        except TelegramError as e:
            # Niente nuovo tentativo automatico: con un timeout il sondaggio può essere comparso
            # lo stesso, e riprovare lo duplicherebbe.
            log.exception("send_poll fallito")
            timed_out = timed_out or isinstance(e, TimedOut)
            last_err = e
            failed.append(f"{_num(m)}{m.label()}: {e}")

    if c.mute_mode != "chiusura" and prev_perms is not None:
        err = await unmute_group(ctx.bot, chat.id, prev_perms)
        if err:
            mute_err = f"smute fallito: {err}"

    # Avviso in privato a chi l'ha chiesto (solo al lancio vero, non per i mancanti).
    notify_line = None
    if not missing_only and len(failed) < len(matches):
        try:
            notify_line = _notify_report(*await notify_poll_launch(ctx, s, chat.id))
        except Exception:
            log.exception("avvisi sondaggi falliti")
            notify_line = f"⚠️ Avvisi in privato non partiti: riprova in privato con /notifica {sid}"

    # Report privato all'admin che ha lanciato
    what = "sondaggi mancanti" if missing_only else "sondaggi"
    report = [f"✅ Giornata #{sid}: {len(matches) - len(failed)}/{len(matches)} {what} pubblicati.",
              f"Chiusura automatica alle {fmt_dt(closes, c.tz)}."]
    if notify_line:
        report.append(notify_line)
    if mute_err:
        report.append(f"⚠️ Mute: {mute_err}\n(Il bot deve essere admin con il permesso 'Limitare utenti'.)")
    if failed:
        report.append("⚠️ Errori:\n" + "\n".join(failed))
        if last_err is not None and "👉" in send_error_hint(last_err):
            report.append(send_error_hint(last_err).split("\n👉 ", 1)[1])
        fix = []
        if timed_out:
            fix.append("«Timed out» = Telegram non ha risposto in tempo: il sondaggio potrebbe essere "
                       "comparso lo stesso nel gruppo, ma il bot non lo conosce e i suoi voti NON verrebbero "
                       "contati. Se lo vedi nel gruppo, cancellalo.")
        fix.append(f"Poi, nel gruppo, ripubblica solo quelli mancanti: /lancia_sondaggi {sid} mancanti")
        report.append("\n" + "\n".join(fix))
    try:
        await ctx.bot.send_message(update.effective_user.id, "\n".join(report))
    except (Forbidden, BadRequest):  # admin anonimo o chat privata mai aperta col bot
        if failed or mute_err:
            await ctx.bot.send_message(chat.id, "\n".join(report), **here_kw(update))


async def _send_match_poll(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, m: Match, closes: datetime) -> None:
    """Pubblica il sondaggio di una partita e lo collega nel DB. Gli errori di Telegram passano al chiamante."""
    kw = {}
    # Telegram accetta close_date solo tra 5 e 600 secondi nel futuro: oltre ci pensa il job.
    secs = (closes - now_utc()).total_seconds()
    if 5 <= secs <= 600:
        kw["close_date"] = closes
    kw.update(await game_kw(ctx, chat_id))
    msg = await ctx.bot.send_poll(
        chat_id,
        question=_poll_question(m),
        options=list(m.options) if m.options else [m.player1, m.player2],
        is_anonymous=False,           # indispensabile per sapere CHI ha votato
        allows_multiple_answers=False,
        read_timeout=POLL_TIMEOUT, write_timeout=POLL_TIMEOUT, connect_timeout=POLL_TIMEOUT,
        **kw,
    )
    await db(ctx).set_poll(m.id, msg.poll.id, msg.message_id)


# ---------------------------------------------------------------- voti

async def on_poll_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    pa = update.poll_answer
    user = pa.user
    if user is None:  # voto "come canale/gruppo" (voter_chat): non associabile a una persona
        return
    choice = pa.option_ids[0] + 1 if pa.option_ids else None
    await register_user(ctx, user)
    status, chat_id = await db(ctx).record_vote(pa.poll_id, user.id, choice, now_utc())
    if chat_id is not None:
        await register_user(ctx, user, chat_id)
    log.info("voto %s user=%s choice=%s -> %s", pa.poll_id, user.id, choice, status)


KEEP_AWAKE_EVERY = 600  # secondi: Render Free addormenta il servizio dopo 15 minuti senza richieste


def _ping(url: str) -> None:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "poll-darts-keepalive"})
    with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 (URL del servizio stesso)
        r.read()


async def keep_awake(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Job ricorrente: finché ci sono sondaggi aperti, il bot chiama il proprio /health dall'indirizzo pubblico.

    Su Render Free il servizio si addormenta dopo 15 minuti senza richieste e, mentre dorme, non può chiudere
    i sondaggi all'orario giusto né mandare il messaggio di chiusura. Con questo ping resta sveglio solo dal
    lancio dei sondaggi alla loro chiusura."""
    c = cfg(ctx)
    if not c.public_url:
        return
    try:
        if not await db(ctx).open_polls_count():
            return
        await asyncio.to_thread(_ping, c.public_url.rstrip("/") + "/health")
    except Exception as e:  # il ping non deve mai far danni
        log.warning("keep_awake: %s", e)


async def close_due_polls(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Job ricorrente: chiude i sondaggi delle giornate il cui orario di chiusura è passato.

    È tutto nel database (orario di inizio, closed_at): dopo un riavvio o un risveglio recupera da solo le
    chiusure saltate. Gli orari restano in memoria (DB._open_polls): se non c'è niente da chiudere il giro non
    interroga il database, che così può andare in pausa."""
    for s in await db(ctx).sessions_to_close(now_utc()):
        await _close_session(ctx, s)


async def _close_session(ctx: ContextTypes.DEFAULT_TYPE, s: Session, manual: bool = False) -> None:
    """Ferma i sondaggi di una giornata, la segna chiusa e lo annuncia nel gruppo."""
    c, d = cfg(ctx), db(ctx)
    for m in await d.get_matches(s.id):
        if m.poll_message_id:
            try:
                await ctx.bot.stop_poll(s.chat_id, m.poll_message_id)
            except BadRequest as e:  # già chiuso (es. via close_date) o messaggio cancellato
                log.info("stop_poll %s: %s", m.id, e)
            except TelegramError:
                log.exception("stop_poll fallito")
    await d.mark_closed(s.id)
    if c.mute_mode == "chiusura":
        await unmute_group(ctx.bot, s.chat_id, await d.get_saved_permissions(s.id))
    n = await d.total_votes(s.id)
    due = close_time(s, c)
    late = ""
    if not manual and now_utc() - due > timedelta(minutes=2):  # il bot era fermo (es. Render addormentato)
        late = (f"\n(Chiusura prevista alle {due.astimezone(c.tz):%H:%M}: i voti arrivati dopo "
                f"quell'ora non contano.)")
    try:
        await ctx.bot.send_message(
            s.chat_id, f"🔒 Sondaggi di <b>{escape(s.name)}</b> chiusi. Voti registrati: {n}.\n"
                       f"Buon divertimento! 🎯{late}", parse_mode=ParseMode.HTML, **await game_kw(ctx, s.chat_id))
    except TelegramError:
        log.exception("messaggio di chiusura fallito")


def _poll_question(m: Match) -> str:
    """Domanda corta: i nomi sono già nell'immagine VS sopra e nelle risposte."""
    if m.is_extra:
        q = EXTRA_KINDS[m.kind][2] if m.kind in EXTRA_KINDS else m.player1
        return f"{EXTRA_KINDS.get(m.kind, ('❓',))[0]} {q}"
    if m.options:
        return "🏆 Chi vince l'evento?"
    return "🎯 Chi vince la partita?"


# ---------------------------------------------------------------- domande extra (+180, AVG, chiusura)

def _extras_list(s: Session, matches: list[Match]) -> tuple[str, InlineKeyboardMarkup]:
    """Elenco partite con un tasto ciascuna: si tocca una partita per aggiungere/togliere le domande extra."""
    extras: dict[int, list[str]] = {}
    for m in matches:
        if m.is_extra and m.parent_id:
            extras.setdefault(m.parent_id, []).append(EXTRA_KINDS.get(m.kind, ("❓",))[0])
    rows = [[InlineKeyboardButton(f"✏️ {m.position}. {m.player1} - {m.player2} {''.join(extras.get(m.id, []))}".strip(),
                                  callback_data=f"ex:m:{m.id}")]
            for m in matches if not m.options]
    rows.append([InlineKeyboardButton("✅ Fatto", callback_data=f"ex:ok:{s.id}")])
    n = sum(m.is_extra for m in matches)
    text = (f"✏️ <b>Domande extra</b> · {escape(s.name)} (#{s.id})\n"
            f"Tocca una partita per aggiungere +180, AVG + alto o Chiusura + alta "
            f"(+{scoring.EXTRA_POINTS} punto ciascuna).\nDomande extra ora: <b>{n}</b>")
    return text, InlineKeyboardMarkup(rows)


def _extras_menu(m: Match, have: set[str]) -> tuple[str, InlineKeyboardMarkup]:
    rows = [[InlineKeyboardButton(f"{'✅' if k in have else '➕'} {emoji} {short}" + (" (con pareggio)" if draw else ""),
                                  callback_data=f"ex:t:{m.id}:{k}")]
            for k, (emoji, short, _q, draw) in EXTRA_KINDS.items()]
    rows.append([InlineKeyboardButton("⬅️ Elenco partite", callback_data=f"ex:l:{m.session_id}")])
    text = (f"✏️ <b>{escape(m.player1)} - {escape(m.player2)}</b>\n"
            f"Tocca per aggiungere (➕) o togliere (✅) una domanda extra.")
    return text, InlineKeyboardMarkup(rows)


def extras_button(session_id: int) -> InlineKeyboardButton:
    return InlineKeyboardButton("✏️ Domande extra (+180, AVG, chiusura)", callback_data=f"ex:l:{session_id}")


async def cmd_extras(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/extra <id_giornata>: in privato, aggiunge/toglie le domande extra alle partite."""
    if not _private_admin(update, ctx):
        return
    sid = parse_session_arg(ctx)
    s = await db(ctx).get_session(sid) if sid else None
    if not s:
        await reply(update, "Uso: /extra <i>id_giornata</i> (vedi /giornate)")
        return
    text, kb = _extras_list(s, await db(ctx).get_matches(s.id))
    await reply(update, text, reply_markup=kb)


async def cb_extras(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    d = db(ctx)
    parts = q.data.split(":")
    action = parts[1]
    if action in ("l", "ok"):
        s = await d.get_session(int(parts[2]))
        if not s:
            await q.answer("Giornata non trovata", show_alert=True)
            return
        await q.answer()
        matches = await d.get_matches(s.id)
        if action == "ok":
            n = sum(m.is_extra for m in matches)
            more = (f"Sondaggi già lanciati: per quelle nuove nel gruppo <code>/lancia_sondaggi {s.id} mancanti</code>"
                    if s.launched_at else f"Nel gruppo lancia: <code>/lancia_sondaggi {s.id}</code>")
            await q.edit_message_text(f"✅ {escape(s.name)}: {n} domande extra.\n{more}", parse_mode=ParseMode.HTML)
            return
        text, kb = _extras_list(s, matches)
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    m = await d.get_match(int(parts[2]))
    if m is None or m.options:
        await q.answer("Partita non trovata", show_alert=True)
        return
    if action == "t":
        kind = parts[3]
        have = {x.kind for x in await d.get_matches(m.session_id) if x.parent_id == m.id}
        res = await d.set_extra(m.id, kind, kind not in have)
        if res == "launched":
            await q.answer("Sondaggio già pubblicato: non si può togliere (si può eliminare con /delete_match)",
                           show_alert=True)
            return
        await q.answer({"added": "Aggiunta", "removed": "Tolta"}.get(res, ""))
    else:
        await q.answer()
    have = {x.kind for x in await d.get_matches(m.session_id) if x.parent_id == m.id}
    text, kb = _extras_menu(m, have)
    await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


# ---------------------------------------------------------------- step 3: /risultati_giornata

def _result_keyboard(m: Match, mode: str) -> InlineKeyboardMarkup:
    if m.is_extra:  # domanda extra: i due giocatori (+ pareggio), niente punteggio né ricerca
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(("🤝 " if o == DRAW_LABEL else "👉 ") + o, callback_data=f"r:{mode}:{m.id}:{i}")]
             for i, o in enumerate(m.options, 1)]
            + [[InlineKeyboardButton("🚫 Annullata", callback_data=f"r:{mode}:{m.id}:0"),
                InlineKeyboardButton("❌ Annulla" if mode == "s" else "⏸ Giornata non conclusa",
                                     callback_data=f"r:{mode}:{m.id}:stop")]])
    if m.options:  # sondaggio "VINCE L'EVENTO": un bottone per giocatore, niente punteggio né ricerca
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"🏆 {o}", callback_data=f"r:{mode}:{m.id}:{i}")]
             for i, o in enumerate(m.options, 1)]
            + [[InlineKeyboardButton("🚫 Annullato", callback_data=f"r:{mode}:{m.id}:0"),
                InlineKeyboardButton("❌ Annulla" if mode == "s" else "⏸ Giornata non conclusa",
                                     callback_data=f"r:{mode}:{m.id}:stop")]])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🏆 {m.player1}", callback_data=f"r:{mode}:{m.id}:1")],
        [InlineKeyboardButton(f"🏆 {m.player2}", callback_data=f"r:{mode}:{m.id}:2")],
        [InlineKeyboardButton("🚫 Non disputata", callback_data=f"r:{mode}:{m.id}:0"),
         InlineKeyboardButton("❌ Annulla" if mode == "s" else "⏸ Giornata non conclusa",
                              callback_data=f"r:{mode}:{m.id}:stop")],
        [InlineKeyboardButton("🔎 Cerca risultato", callback_data=f"lr:{mode}:{m.id}")],
    ])


def _split_flag(name: str) -> tuple[str, str]:
    """'🏴 Gary Anderson' -> ('🏴', 'Gary Anderson'): la bandiera è la prima parola senza lettere/cifre."""
    tok, _, rest = name.strip().partition(" ")
    if rest and not any(ch.isalnum() for ch in tok):
        return tok, rest.strip()
    return "", name.strip()


def _num(m: Match) -> str:
    """'3. ' per partite e sondaggio vincitore; vuoto per le domande extra (non hanno un numero)."""
    return "" if m.is_extra else f"{m.position}. "


def match_line(m: Match) -> str:
    """Riga di una partita per /partite e /giornate (HTML).

    ✓ 1. <b>Menzies</b> 🏴 <b>3</b> - 2 🇦🇹 Suljovic   (giocata: vincitore e suo punteggio in grassetto)
    ○ 1. Menzies 🏴 - 🇦🇹 Suljovic                     (da giocare)
    """
    if m.is_extra:  # senza numero, va rientrata sotto la sua partita: 💯 +180 · 💯 +180: <b>Littler</b>
        if m.winner is None:
            return m.extra_title()
        if m.winner == 0:
            return f"{m.extra_title()}: annullata"
        return f"{m.extra_title()}: <b>{escape(m.option_name(m.winner))}</b>"
    if m.options:
        names = [f"<b>{escape(o)}</b>" if m.winner == i else escape(o) for i, o in enumerate(m.options, 1)]
        icon = {None: "○", 0: "🚫"}.get(m.winner, "✓")
        return f"{icon} {m.position}. {escape(WINNER_LABEL)}: {', '.join(names)}"
    f1, n1 = _split_flag(m.player1)
    f2, n2 = _split_flag(m.player2)
    n1, n2 = escape(n1), escape(n2)
    if m.winner == 1:
        n1 = f"<b>{n1}</b>"
    elif m.winner == 2:
        n2 = f"<b>{n2}</b>"
    left = f"{n1} {f1}".strip()
    right = f"{f2} {n2}".strip()
    if m.winner in (1, 2) and m.score1 is not None and m.score2 is not None:
        s1, s2 = str(m.score1), str(m.score2)
        if m.winner == 1:
            s1 = f"<b>{s1}</b>"
        else:
            s2 = f"<b>{s2}</b>"
        mid = f" {s1} - {s2} "
    else:
        mid = " - "
    icon = {None: "○", 0: "🚫"}.get(m.winner, "✓")
    tail = " (non disputata)" if m.winner == 0 else ""
    return f"{icon} {m.position}. {left}{mid}{right}{tail}"


def _winner_text(m: Match) -> str:
    if m.options:
        return {None: "—", 0: "annullato"}.get(m.winner) or m.option_name(m.winner)
    name = {None: "—", 0: "non disputata", 1: m.player1, 2: m.player2}[m.winner]
    if m.winner in (1, 2) and m.score1 is not None and m.score2 is not None:
        name += f" ({m.score1}-{m.score2})"
    return name


async def _ask_next(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, session_id: int, mode: str,
                    after_position: int) -> None:
    d = db(ctx)
    matches = await d.get_matches(session_id)
    if mode == "a":  # la successiva nell'ordine dell'elenco (le domande extra stanno dopo la loro partita)
        pos = [m.position for m in matches]
        if after_position in pos:
            i = pos.index(after_position) + 1
            nxt = matches[i] if i < len(matches) else None
        else:
            nxt = next((m for m in matches if m.position > after_position), None)
    else:
        nxt = next((m for m in matches if m.winner is None), None)
    if nxt is None:
        missing = [m for m in matches if m.winner is None]
        if missing:
            await ctx.bot.send_message(chat_id, f"Mancano ancora {len(missing)} risultati: "
                                                f"/risultati_giornata {session_id}")
            return
        s = await d.get_session(session_id)
        summary = "\n".join(("      " if m.is_extra else f"{m.position}. ") + f"{escape(m.label())} → "
                            f"<b>{escape(_winner_text(m))}</b>" for m in matches)
        kb = None
        if s and s.chat_id:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("📣 Pubblica classifica nel gruppo",
                                                             callback_data=f"pub:{session_id}")]])
        await ctx.bot.send_message(
            chat_id, f"🎯 Fatto! Tutte le {sum(not m.is_extra for m in matches)} partite della giornata #{session_id} "
                     f"hanno un risultato.\n\n{summary}", parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    cur = "" if nxt.winner is None else f"\n(attuale: {escape(_winner_text(nxt))})"
    if nxt.is_extra:
        ask = EXTRA_KINDS[nxt.kind][2] if nxt.kind in EXTRA_KINDS else "Risposta giusta?"
        await ctx.bot.send_message(
            chat_id, f"Domanda extra\n<b>{escape(nxt.label())}</b>\n\n{escape(ask)}{cur}",
            parse_mode=ParseMode.HTML, reply_markup=_result_keyboard(nxt, mode))
        return
    msg = await ctx.bot.send_message(
        chat_id, f"Partita {nxt.position}/{sum(not m.is_extra for m in matches)}\n<b>{escape(nxt.label())}</b>\n\n"
                 f"Chi ha vinto?{cur}"
                 f"{'' if nxt.options else SCORE_HINT}", parse_mode=ParseMode.HTML,
        reply_markup=_result_keyboard(nxt, mode))
    if not nxt.options:
        _await_score(ctx, nxt.id, mode, msg)


async def cmd_results(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update, ctx):
        return
    if update.effective_chat.type != ChatType.PRIVATE:
        await reply(update, "Inserisci i risultati in privato con il bot.")
        return
    sid = parse_session_arg(ctx)
    s = await db(ctx).get_session(sid) if sid else None
    if not s:
        await reply(update, "Uso: /risultati_giornata <i>id</i> [tutte]\nVedi /giornate")
        return
    mode = "a" if len(ctx.args) > 1 and ctx.args[1].lower() in ("tutte", "tutti", "all") else "m"
    matches = await db(ctx).get_matches(sid)
    done = sum(m.winner is not None for m in matches)
    note = ""
    if close_time(s, cfg(ctx)) > now_utc():
        note = "\n⚠️ I sondaggi di questa giornata sono ancora aperti."
    await reply(update, f"📋 <b>{escape(s.name)}</b> – risultati inseriti {done}/{len(matches)}.{note}")
    await _ask_next(ctx, update.effective_chat.id, sid, mode, 0)


async def cmd_match_result(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/risultato_partita <id_partita>: dà o corregge il risultato di una sola partita."""
    if not is_admin(update, ctx):
        return
    if update.effective_chat.type != ChatType.PRIVATE:
        await reply(update, "Inserisci i risultati in privato con il bot.")
        return
    mid = parse_session_arg(ctx)
    m = await db(ctx).get_match(mid) if mid else None
    if not m:
        await reply(update, "Uso: /risultato_partita <i>id_partita</i> (gli ID sono in /giornate)")
        return
    s = await db(ctx).get_session(m.session_id)
    cur = "" if m.winner is None else f"\n(attuale: {escape(_winner_text(m))})"
    msg = await reply(update, f"📋 {escape(s.name) if s else ''} · {'domanda extra' if m.is_extra else f'partita {m.position}'}\n<b>{escape(m.label())}</b>\n\n"
                              f"Chi ha vinto?{cur}{SCORE_HINT}", reply_markup=_result_keyboard(m, "s"))
    _await_score(ctx, m.id, "s", msg)


SCORE_HINT = ("\n\nTocca il vincitore (poi ti chiedo i punti), oppure scrivi i punti: "
              "<code>2 3</code> = giocatore 1, spazio, giocatore 2.")
SCORE_RE = re.compile(r"^\s*(\d{1,2})(?:\s*[-–:]\s*|\s+)(\d{1,2})\s*$")
KEYCAPS = ["0️⃣", "1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣"]


def _points_kb(prefix: str, values: list[int], skip: str | None) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(KEYCAPS[v], callback_data=f"{prefix}:{v}") for v in values]
    rows = [btns[i:i + 5] for i in range(0, len(btns), 5)]
    if skip:
        rows.append([InlineKeyboardButton("⏭ Senza punteggio", callback_data=skip)])
    return InlineKeyboardMarkup(rows)


async def _result_saved(ctx: ContextTypes.DEFAULT_TYPE, q, m: Match, mode: str) -> None:
    """Risultato completo: aggiorna il messaggio e, se serve, passa alla partita successiva."""
    if (ctx.user_data.get("score_for") or {}).get("match_id") == m.id:
        ctx.user_data.pop("score_for", None)
    await q.edit_message_text(f"✅ {_num(m)}{escape(m.label())} → <b>{escape(_winner_text(m))}</b>",
                              parse_mode=ParseMode.HTML)
    if mode != "s":
        await _ask_next(ctx, q.message.chat.id, m.session_id, mode, m.position)


async def cb_points(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tasti dei punti: pw:mode:match:winner:N (punti vincitore), pl:mode:match:winner:wp:N (punti perdente)."""
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    parts = q.data.split(":")
    kind, mode, mid, w = parts[0], parts[1], int(parts[2]), int(parts[3])
    d = db(ctx)
    m = await d.get_match(mid)
    if m is None or w not in (1, 2):
        await q.answer("Partita non trovata")
        return
    await q.answer()
    winner_name, loser_name = (m.player1, m.player2) if w == 1 else (m.player2, m.player1)
    if kind == "pw" and parts[4] == "skip":
        m.winner, m.score1, m.score2 = w, None, None
        await _result_saved(ctx, q, m, mode)
        return
    if kind == "pw":
        wp = int(parts[4])
        await q.edit_message_text(
            f"{_num(m)}{escape(m.label())}\n🏆 <b>{escape(winner_name)}</b> {wp}\n\n"
            f"Punti di <b>{escape(loser_name)}</b>?", parse_mode=ParseMode.HTML,
            reply_markup=_points_kb(f"pl:{mode}:{mid}:{w}:{wp}", list(range(wp)), None))
        return
    wp, lp = int(parts[4]), int(parts[5])
    s1, s2 = (wp, lp) if w == 1 else (lp, wp)
    await d.set_winner(m.id, w, s1, s2)
    m.winner, m.score1, m.score2 = w, s1, s2
    await _result_saved(ctx, q, m, mode)


def _await_score(ctx: ContextTypes.DEFAULT_TYPE, match_id: int, mode: str, msg) -> None:
    """Ricorda la partita a cui l'admin può rispondere scrivendo il punteggio."""
    ctx.user_data["score_for"] = {"match_id": match_id, "mode": mode,
                                  "message_id": getattr(msg, "message_id", None)}


async def on_score_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """In privato: '6-4' scritto dopo la domanda 'Chi ha vinto?' salva vincitore e punteggio."""
    msg = update.effective_message
    if await _suggest_compose_text(update, ctx):
        return
    if await on_suggestion_text(update, ctx):
        return
    if await _fix_typed(update, ctx):
        return
    if msg and msg.text and msg.text.count("\n") >= 3 and is_admin(update, ctx):
        if await on_pasted_results(update, ctx):
            return
    pending = ctx.user_data.get("score_for")
    if not pending or not msg or not msg.text or not is_admin(update, ctx):
        return
    mt = SCORE_RE.match(msg.text)
    if not mt:
        return
    s1, s2 = int(mt.group(1)), int(mt.group(2))
    if s1 == s2:
        await reply(update, "Pareggio non valido: scrivi i punti con un vincitore, es. <code>2 3</code>.")
        return
    d = db(ctx)
    m = await d.get_match(pending["match_id"])
    if m is None:
        ctx.user_data.pop("score_for", None)
        return
    ctx.user_data.pop("score_for", None)
    winner = 1 if s1 > s2 else 2
    await d.set_winner(m.id, winner, s1, s2)
    m.winner, m.score1, m.score2 = winner, s1, s2
    done = f"✅ {_num(m)}{escape(m.label())} → <b>{escape(_winner_text(m))}</b>"
    chat_id = update.effective_chat.id
    if pending.get("message_id"):
        try:
            await ctx.bot.edit_message_text(done, chat_id=chat_id, message_id=pending["message_id"],
                                            parse_mode=ParseMode.HTML)
        except TelegramError:
            await reply(update, done)
    else:
        await reply(update, done)
    if pending["mode"] != "s":
        await _ask_next(ctx, chat_id, m.session_id, pending["mode"], m.position)


async def cb_result(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    _, mode, match_id, value = q.data.split(":")
    if value in ("0", "stop") and (ctx.user_data.get("score_for") or {}).get("match_id") == int(match_id):
        ctx.user_data.pop("score_for", None)
    d = db(ctx)
    m = await d.get_match(int(match_id))
    if m is None:
        await q.answer("Partita non trovata")
        return
    if value == "stop" and mode == "s":
        await q.answer()
        await q.edit_message_text(f"Nessuna modifica a {escape(m.label())}.")
        return
    if value == "stop":
        await q.answer("Ok, mi fermo qui")
        await q.edit_message_text(
            f"⏸ Giornata non conclusa: riprendi quando vuoi con /risultati_giornata {m.session_id}")
        return
    await q.answer()
    w = int(value)
    await d.set_winner(m.id, w)  # il vincitore vale subito; i punti si aggiungono con i tasti
    m.winner, m.score1, m.score2 = w, None, None
    if w == 0 or m.options:
        await _result_saved(ctx, q, m, mode)
        return
    winner_name = m.player1 if w == 1 else m.player2
    await q.edit_message_text(
        f"{_num(m)}{escape(m.label())}\n🏆 <b>{escape(winner_name)}</b>\n\n"
        f"Punti di <b>{escape(winner_name)}</b>?", parse_mode=ParseMode.HTML,
        reply_markup=_points_kb(f"pw:{mode}:{m.id}:{w}", list(range(1, 10)), f"pw:{mode}:{m.id}:{w}:skip"))


async def cb_publish(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    sid = int(q.data.split(":")[1])
    s = await db(ctx).get_session(sid)
    if not s or not s.chat_id:
        await q.answer("Giornata mai lanciata in un gruppo", show_alert=True)
        return
    await q.answer()
    await q.edit_message_reply_markup(None)
    await ask_ranking_options(ctx, q.message.chat.id, "s", s.id, **here_kw(update))


# ---------------------------------------------------------------- cerca risultati (TheSportsDB)

LOOKUP_FAIL = "TheSportsDB non risponde, riprova tra poco o inserisci il risultato a mano."


def _lookup_days(s: Session, c: Config) -> list:
    """Giorni in cui cercare: quello della giornata (UTC e ora locale, se diversi)."""
    return list(dict.fromkeys([s.starts_at.astimezone(timezone.utc).date(), s.starts_at.astimezone(c.tz).date()]))


def _found_text(m: Match, f: livescore.Found) -> str:
    return match_line(dataclasses.replace(m, winner=f.winner, score1=f.score1, score2=f.score2))


async def cb_lookup_match(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tasto 🔎 Cerca risultato sotto 'Chi ha vinto?': lr:mode:match."""
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    _, mode, mid = q.data.split(":")
    d = db(ctx)
    m = await d.get_match(int(mid))
    s = await d.get_session(m.session_id) if m else None
    if not m or not s:
        await q.answer("Partita non trovata")
        return
    try:
        found = (await livescore.find_results([m], _lookup_days(s, cfg(ctx)))).get(m.id)
    except livescore.FetchError:
        await q.answer(LOOKUP_FAIL, show_alert=True)
        return
    if not found:
        await q.answer("Risultato non trovato su TheSportsDB (forse non è ancora finita): mettilo a mano "
                       "oppure incolla qui in chat i risultati copiati da diretta.it.", show_alert=True)
        return
    await q.answer()
    await q.edit_message_text(
        f"🔎 Trovato su TheSportsDB:\n<i>{escape(found.source)}</i>\n\n{_found_text(m, found)}\n\nLo salvo?",
        parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Salva", callback_data=f"lok:{mode}:{m.id}:{found.winner}:{found.score1}:{found.score2}"),
            InlineKeyboardButton("✏️ A mano", callback_data=f"lno:{mode}:{m.id}"),
        ]]))


async def cb_lookup_match_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """lok:mode:match:w:s1:s2 salva il risultato trovato; lno:mode:match torna ai tasti manuali."""
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    parts = q.data.split(":")
    kind, mode, mid = parts[0], parts[1], int(parts[2])
    d = db(ctx)
    m = await d.get_match(mid)
    if m is None:
        await q.answer("Partita non trovata")
        return
    await q.answer()
    if kind == "lno":
        msg = await q.edit_message_text(
            f"{m.position}. <b>{escape(m.label())}</b>\n\nChi ha vinto?{SCORE_HINT}",
            parse_mode=ParseMode.HTML, reply_markup=_result_keyboard(m, mode))
        _await_score(ctx, m.id, mode, msg)
        return
    w, s1, s2 = int(parts[3]), int(parts[4]), int(parts[5])
    await d.set_winner(m.id, w, s1, s2)
    m.winner, m.score1, m.score2 = w, s1, s2
    await _result_saved(ctx, q, m, mode)


async def cmd_search_results(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/cerca_risultati <id_giornata>: cerca i risultati mancanti e li propone tutti insieme."""
    if not is_admin(update, ctx):
        return
    if update.effective_chat.type != ChatType.PRIVATE:
        await reply(update, "Cerca i risultati in privato con il bot.")
        return
    sid = parse_session_arg(ctx)
    d = db(ctx)
    s = await d.get_session(sid) if sid else None
    if not s:
        await reply(update, "Uso: /cerca_risultati <i>id_giornata</i>\nVedi /giornate")
        return
    missing = [m for m in await d.get_matches(s.id) if m.winner is None and not m.options]
    if not missing:
        await reply(update, f"Tutte le partite di <b>{escape(s.name)}</b> hanno già un risultato.")
        return
    try:
        found = await livescore.find_results(missing, _lookup_days(s, cfg(ctx)))
    except livescore.FetchError:
        await reply(update, f"{LOOKUP_FAIL}\n\n{PASTE_HINT}")
        return
    lines = [_found_text(m, found[m.id]) if m.id in found else f"{match_line(m)}  <i>(non trovata)</i>"
             for m in missing]
    head = f"🔎 <b>{escape(s.name)}</b> – trovati {len(found)}/{len(missing)} risultati mancanti\n\n"
    if not found:
        await reply(update, head + "\n".join(lines) + "\n\nForse non sono ancora finite: riprova più tardi "
                    f"o inseriscili a mano con /risultati_giornata {s.id}\n\n{PASTE_HINT}")
        return
    ctx.user_data.setdefault("lookup", {})[s.id] = {m_id: [f.winner, f.score1, f.score2] for m_id, f in found.items()}
    await reply(update, head + "\n".join(lines) + "\n\nSalvo quelli trovati?", reply_markup=InlineKeyboardMarkup([[
        InlineKeyboardButton(f"✅ Salva {len(found)}", callback_data=f"lsok:{s.id}"),
        InlineKeyboardButton("❌ Annulla", callback_data=f"lsno:{s.id}"),
    ]]))


async def cb_lookup_session_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    kind, sid = q.data.split(":")
    sid = int(sid)
    pending = (ctx.user_data.get("lookup") or {}).pop(sid, None)
    await q.answer()
    if kind == "lsno" or not pending:
        await q.edit_message_reply_markup(None)
        await ctx.bot.send_message(q.message.chat.id, "Nessun risultato salvato." if kind == "lsno"
                                   else f"Ricerca scaduta: rifai /cerca_risultati {sid}")
        return
    d = db(ctx)
    saved = 0
    for m in await d.get_matches(sid):
        r = pending.get(m.id) or pending.get(str(m.id))
        if r and m.winner is None:  # nel frattempo non è stato messo a mano
            await d.set_winner(m.id, *r)
            saved += 1
    await q.edit_message_reply_markup(None)
    await ctx.bot.send_message(q.message.chat.id, f"✅ Salvati {saved} risultati.")
    await _ask_next(ctx, q.message.chat.id, sid, "m", 0)


# ---------------------------------------------------------------- risultati dal sito PDC

PDC_FAIL = "Il sito PDC non risponde, riprova tra poco o inserisci i risultati a mano."


def _pdc_extra_line(x: Match, answer: int | None, stats: pdcapi.Stats | None) -> str:
    if stats is None:
        return f"      {x.extra_title()}  <i>⏳ statistiche PDC non ancora pubblicate</i>"
    if answer is None:
        return f"      {x.extra_title()}  <i>pari, decidi tu</i>"
    return "      " + match_line(dataclasses.replace(x, winner=answer))


def _pdc_stats_hint(kind: str, stats: pdcapi.Stats, swapped: bool) -> str:
    """'(7-2)', '(97.73-86.42)'… nell'ordine dei giocatori del bot."""
    pair = {"180": stats.n180, "avg": stats.avg, "checkout": stats.checkout}[kind]
    a, b = (pair[1], pair[0]) if swapped else pair
    fmt = (lambda v: f"{v:.2f}") if kind == "avg" else str
    return f" ({fmt(a)}-{fmt(b)})"


def _pdc_session_block(s: Session, matches: list[Match], linked: dict, stats: dict) -> tuple[str, dict, int]:
    """Riepilogo di una giornata letto dal sito PDC: (testo, {match_id: [vincitore, p1, p2]} da salvare,
    numero di extra in attesa delle statistiche)."""
    games = [m for m in matches if not m.options]
    extras = [m for m in matches if m.is_extra]
    pending: dict[int, list] = {}
    lines, n_wait = [], 0
    for g in games:
        hit = linked.get(g.id)
        if g.winner is not None:
            lines.append(match_line(g))
        elif hit:
            found = hit[1]
            pending[g.id] = [found.winner, found.score1, found.score2]
            lines.append(_found_text(g, found) + " 🆕")
        else:
            lines.append(f"{match_line(g)}  <i>(non ancora finita)</i>")
        for x in (x for x in extras if x.parent_id == g.id):
            if x.winner is not None:
                lines.append("      " + match_line(x))
                continue
            if not hit:
                lines.append(f"      {x.extra_title()}")
                continue
            st = stats.get(g.id)
            ans = pdcapi.extra_answer(x.kind, st, hit[2], len(x.options or []) > 2) if st else None
            line = _pdc_extra_line(x, ans, st)
            if st is None:
                n_wait += 1
            elif ans is not None:
                pending[x.id] = [ans, None, None]
                line += _pdc_stats_hint(x.kind, st, hit[2]) + " 🆕"
            lines.append(line)
    return f"🎯 <b>#{s.id} {escape(s.name)}</b>\n" + "\n".join(lines), pending, n_wait


def _missing_any(matches: list[Match]) -> bool:
    return any(m.winner is None and (m.is_extra or not m.options) for m in matches)


async def cmd_pdc_results(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/leggi_risultati [id_giornata]: legge dal sito PDC i risultati mancanti (domande extra comprese)
    delle giornate con i sondaggi lanciati, o solo di quella indicata."""
    if not is_admin(update, ctx):
        return
    if update.effective_chat.type != ChatType.PRIVATE:
        await reply(update, "Leggi i risultati in privato con il bot.")
        return
    d = db(ctx)
    if ctx.args:
        sid = parse_session_arg(ctx)
        s = await d.get_session(sid) if sid else None
        if not s:
            await reply(update, "Uso: /leggi_risultati (giornate lanciate) oppure /leggi_risultati <i>id_giornata</i>")
            return
        sessions = [s]
    else:
        now = now_utc()
        sessions = [s for s in await d.list_sessions(30, by_start=True) if s.launched_at and s.starts_at <= now]
    todo = []
    for s in sorted(sessions, key=lambda s: s.starts_at):
        matches = await d.get_matches(s.id)
        if _missing_any(matches):
            todo.append((s, matches))
    if not todo:
        await reply(update, "Tutte le giornate lanciate hanno già i risultati. 👌" if not ctx.args else
                    f"Tutte le partite di <b>{escape(sessions[0].name)}</b> hanno già un risultato.")
        return
    days = list(dict.fromkeys(day for s, _ in todo for day in _lookup_days(s, cfg(ctx))))
    try:
        fixtures = await pdcapi.finished_fixtures(days)
    except pdcapi.FetchError:
        await reply(update, PDC_FAIL)
        return
    blocks, pending, n_wait = [], {}, 0
    for s, matches in todo:
        linked = pdcapi.match_fixtures([m for m in matches if not m.options], fixtures)
        # statistiche solo per le partite con domande extra ancora senza risposta
        need = list({x.parent_id for x in matches if x.is_extra and x.winner is None and x.parent_id in linked})
        stats = dict(zip(need, await asyncio.gather(*(pdcapi.fetch_stats(linked[i][0]) for i in need))))
        text, p, w = _pdc_session_block(s, matches, linked, stats)
        blocks.append(text)
        pending.update(p)
        n_wait += w
    head = "📡 <b>Risultati dal sito PDC</b>\n\n" + "\n\n".join(blocks)
    if n_wait:
        head += ("\n\n⏳ La PDC pubblica le statistiche anche qualche ora dopo la fine: "
                 "per le extra in attesa rilancia più tardi /leggi_risultati o mettile a mano.")
    if not pending:
        await reply(update, head + "\n\nNiente di nuovo da salvare.")
        return
    key = next(_pdc_keys)
    ctx.user_data["pdc"] = {"key": key, "sessions": [s.id for s, _ in todo], "results": pending}
    n_x = sum(1 for s, ms in todo for m in ms if m.id in pending and m.is_extra)
    what = f"{len(pending) - n_x} risultati" + (f" e {n_x} extra" if n_x else "")
    await reply(update, head + f"\n\nSalvo i 🆕 ({what})?", reply_markup=InlineKeyboardMarkup([[
        InlineKeyboardButton(f"✅ Salva {len(pending)}", callback_data=f"pdok:{key}"),
        InlineKeyboardButton("❌ Annulla", callback_data=f"pdno:{key}"),
    ]]))


_pdc_keys = itertools.count(1)


async def cb_pdc_results_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    kind, key = q.data.split(":")
    data = ctx.user_data.get("pdc")
    if data and str(data.get("key")) == key:
        ctx.user_data.pop("pdc", None)
    else:
        data = None
    await q.answer()
    await q.edit_message_reply_markup(None)
    if kind == "pdno" or not data:
        await ctx.bot.send_message(q.message.chat.id, "Nessun risultato salvato." if kind == "pdno"
                                   else "Lettura scaduta: rifai /leggi_risultati")
        return
    d = db(ctx)
    results = data["results"]
    saved = 0
    for sid in data["sessions"]:
        for m in await d.get_matches(sid):
            r = results.get(m.id) or results.get(str(m.id))
            if r and m.winner is None:  # nel frattempo non è stato messo a mano
                await d.set_winner(m.id, *r)
                saved += 1
    await ctx.bot.send_message(q.message.chat.id, f"✅ Salvati {saved} risultati.")
    for sid in data["sessions"]:
        if not _missing_any(await d.get_matches(sid)):
            await _ask_next(ctx, q.message.chat.id, sid, "m", 0)  # giornata completa: riepilogo e 📣 Pubblica


# ---------------------------------------------------------------- incolla risultati (diretta.it)

PASTE_HINT = ("📋 Oppure copia i risultati da diretta.it (sezione Risultati del torneo) "
              "e incollali qui in chat: il bot li abbina da solo alle partite.")


async def on_pasted_results(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """Testo incollato in privato dall'admin: se contiene risultati, li abbina alle partite senza risultato
    delle giornate recenti e propone ✅ Salva. Ritorna False se il testo non sembra un elenco di risultati."""
    results, skipped = livescore.parse_diretta(update.effective_message.text)
    if not results:
        return False
    await _offer_results(ctx, ctx.user_data, lambda t, **kw: reply(update, t, **kw), results, skipped)
    return True


async def _offer_results(ctx: ContextTypes.DEFAULT_TYPE, user_data: dict, send, results, skipped: int,
                         icon: str = "📋") -> None:
    """Abbina i risultati letti alle partite delle giornate recenti: propone ✅ Salva per quelle senza
    risultato, dice quali erano già inseriti e segnala quelli salvati diversamente."""
    d = db(ctx)
    now = now_utc()
    sessions = [s for s in await d.list_sessions(20, by_start=True)
                if now - timedelta(days=4) <= s.starts_at <= now + timedelta(days=1)]
    all_matches = [m for s in sessions for m in await d.get_matches(s.id) if not m.options]
    missing = [m for m in all_matches if m.winner is None]
    found = livescore.match_results(missing, results)
    used = {f.source for f in found.values()}
    rest = [r for r in results if r[4] not in used]
    saved = [m for m in all_matches if m.winner in (1, 2)]
    again = livescore.match_results(saved, rest)
    same, diff = [], []
    for m in saved:
        f = again.get(m.id)
        if f is None:
            continue
        scores_known = m.score1 is not None and m.score2 is not None
        if f.winner == m.winner and (not scores_known or (f.score1, f.score2) == (m.score1, m.score2)):
            same.append(m)
        else:
            diff.append((m, f))
    note = f"\n({skipped} partite non ancora finite, saltate)" if skipped else ""

    def label(m: Match, s1: int, s2: int) -> str:
        n1, n2 = _split_flag(m.player1)[1], _split_flag(m.player2)[1]
        return f"{escape(n1)} {s1} - {s2} {escape(n2)}"

    by_source: dict[str, str] = {}
    for m in missing:
        if m.id in found:
            f = found[m.id]
            by_source[f.source] = f"{label(m, f.score1, f.score2)} 🆕 da salvare"
    for m in same:
        f = again[m.id]
        by_source[f.source] = f"{label(m, f.score1, f.score2)} 🟢 confermato"
    for m, f in diff:
        saved_txt = escape(_winner_text(m))
        by_source[f.source] = (f"{label(m, f.score1, f.score2)} ⚠️ diverso (salvato: {saved_txt}) → "
                               f"<code>/risultato_partita {m.id}</code>")
    lines = []
    for a_, sa, sb, b_, line in results:
        lines.append(by_source.get(line) or f"{escape(a_)} {sa} - {sb} {escape(b_)} ⚪ non è nelle giornate")
    head = f"{icon} Letti {len(results)} risultati:\n\n" + "\n".join(lines) + note
    if not found:
        if not same and not diff:
            head += "\n\nNessuno corrisponde a una partita delle giornate di questi giorni: controlla con /giornate."
        elif not diff and len(same) == len(results):
            head += "\n\n✅ Sono già tutti inseriti."
        await send(head)
        return
    user_data["paste"] = {m_id: [f.winner, f.score1, f.score2] for m_id, f in found.items()}
    await send(head + f"\n\nSalvo i {len(found)} 🆕?", reply_markup=InlineKeyboardMarkup([[
        InlineKeyboardButton(f"✅ Salva {len(found)}", callback_data="lpok"),
        InlineKeyboardButton("❌ Annulla", callback_data="lpno")]]))


async def cb_paste_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    pending = ctx.user_data.pop("paste", None)
    await q.answer()
    await q.edit_message_reply_markup(None)
    if q.data == "lpno" or not pending:
        await ctx.bot.send_message(q.message.chat.id, "Nessun risultato salvato." if q.data == "lpno"
                                   else "Testo scaduto: incollalo di nuovo.")
        return
    d = db(ctx)
    saved, sessions = 0, []
    for mid, r in pending.items():
        m = await d.get_match(int(mid))
        if m and m.winner is None:  # nel frattempo non è stato messo a mano
            await d.set_winner(m.id, *r)
            saved += 1
            if m.session_id not in sessions:
                sessions.append(m.session_id)
    await ctx.bot.send_message(q.message.chat.id, f"✅ Salvati {saved} risultati.")
    for sid in sessions:
        left = sum(m.winner is None for m in await d.get_matches(sid))
        if left == 0:
            await _ask_next(ctx, q.message.chat.id, sid, "m", 0)  # tutte fatte: propone di pubblicare
        else:
            await ctx.bot.send_message(q.message.chat.id, f"Giornata #{sid}: mancano ancora {left} risultati "
                                                          f"(/risultati_giornata {sid}).")


# ---------------------------------------------------------------- immagine "A vs B" e foto giocatori

MESI = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre",
        "ottobre", "novembre", "dicembre"]
GIORNI = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]


async def _vs_top(ctx: ContextTypes.DEFAULT_TYPE, s: Session) -> str:
    """Riga in alto dell'immagine VS: data (senza ora) e nome della fase. Es. "VEN 11 DICEMBRE · 1° TURNO"."""
    when = s.starts_at.astimezone(cfg(ctx).tz)
    top = f"{GIORNI[when.weekday()]} {when.day} {MESI[when.month - 1]}"
    phase = await db(ctx).get_phase(s.phase_id) if s.phase_id else None
    if phase:
        top += f" · {phase.name}"
    return top


async def _photo_names(ctx: ContextTypes.DEFAULT_TYPE) -> tuple[dict[str, str], dict[str, str]]:
    """(foto caricate dall'admin, tutte le foto disponibili): name_key -> nome."""
    uploaded = await db(ctx).player_photo_names()
    return uploaded, {**photos.bundled(), **uploaded}


async def _player_photo(ctx: ContextTypes.DEFAULT_TYPE, name: str,
                        names: tuple[dict[str, str], dict[str, str]] | None = None) -> bytes | None:
    uploaded, available = names or await _photo_names(ctx)
    key = photos.resolve(name, available)
    if key is None:
        return None
    if key in uploaded:
        return await db(ctx).get_player_photo(key)
    return photos.bundled_bytes(key)


async def _bracket_nats(ctx: ContextTypes.DEFAULT_TYPE, event_id: int | None) -> list[bracket.Player]:
    got = await db(ctx).get_bracket(event_id) if event_id else None
    return [bracket.Player.from_json(p) for p in got[1]] if got else []


async def _send_vs_image(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, m: Match, top: str, topic: dict) -> None:
    """Immagine giocatore A vs giocatore B prima del sondaggio. Se qualcosa va storto si va avanti senza."""
    try:
        names = await _photo_names(ctx)
        sides = []
        draw = None
        for raw in (m.player1, m.player2):
            p = bracket.parse_player(raw)
            if p.nat is None:  # bandiera presa dal tabellone dell'evento, se c'è
                if draw is None:
                    s = await db(ctx).get_session(m.session_id)
                    draw = await _bracket_nats(ctx, s.event_id if s else None)
                best = max(draw, key=lambda q: livescore.name_score(p.name, q.name), default=None)
                if best is not None and livescore.name_score(p.name, best.name) == 2:
                    p.nat = best.nat
            sides.append((p.name, p.nat, await _player_photo(ctx, p.name, names)))
        png = await asyncio.to_thread(images.vs_image, top, sides[0], sides[1])
        await ctx.bot.send_photo(chat_id, png, **topic)
    except Exception:  # noqa: BLE001 (l'immagine non deve mai bloccare il sondaggio)
        log.exception("immagine VS non inviata per la partita %s", m.id)


PICS_COLS = 3
PICS_PER_PAGE = 66  # Telegram accetta al massimo 100 tasti per messaggio


def _sort_key(name: str) -> tuple[str, str]:
    first, _, rest = name.partition(" ")
    return photos.name_key(rest or first), photos.name_key(first)


def _short_label(name: str, all_names: list[str]) -> str:
    """Cognome sul tasto; con cognomi uguali anche l'iniziale ('R. Smith')."""
    first, _, rest = name.partition(" ")
    last = rest or first
    if rest and sum(1 for n in all_names if (n.partition(" ")[2] or n) == last) > 1:
        return f"{first[0]}. {last}"
    return last


async def _pics_players(ctx: ContextTypes.DEFAULT_TYPE) -> tuple[Event | None, list[str]]:
    """Giocatori del tabellone dell'evento in corso (o dell'ultimo), in ordine alfabetico per cognome."""
    ev = await _bracket_event(ctx, "")
    players = await _bracket_nats(ctx, ev.id if ev else None)
    names = sorted({p.name for p in players}, key=_sort_key)
    return ev, names


async def _pics_list(ctx: ContextTypes.DEFAULT_TYPE, page: int = 0) -> tuple[str, InlineKeyboardMarkup | None]:
    ev, names = await _pics_players(ctx)
    if not names:
        return ("📷 Nessun giocatore: prima imposta il tabellone dell'evento con /tabellone_imposta, "
                "poi qui trovi i suoi giocatori."), None
    _, available = await _photo_names(ctx)
    have = {n for n in names if photos.resolve(n, available)}
    pages = max(1, -(-len(names) // PICS_PER_PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = names[page * PICS_PER_PAGE:(page + 1) * PICS_PER_PAGE]
    btns = [InlineKeyboardButton(f"{'✅' if n in have else '❌'} {_short_label(n, names)}",
                                 callback_data=f"pp:s:{photos.name_key(n)[:50]}") for n in chunk]
    rows = [btns[i:i + PICS_COLS] for i in range(0, len(btns), PICS_COLS)]
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀️ Indietro", callback_data=f"pp:l:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data=f"pp:l:{page}"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton("Avanti ▶️", callback_data=f"pp:l:{page + 1}"))
        rows.append(nav)
    text = (f"📷 <b>Foto giocatori</b>" + (f" · {escape(ev.name)}" if ev else "") + "\n"
            f"✅ con foto: <b>{len(have)}</b> · ❌ senza: <b>{len(names) - len(have)}</b>\n\n"
            "Tocca un giocatore per caricare (o cambiare) la sua foto. Senza foto nell'immagine VS "
            "c'è una sagoma.")
    return text, InlineKeyboardMarkup(rows)


async def cmd_profile_pics(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update, ctx):
        return
    ctx.user_data.pop("pic_for", None)
    text, kb = await _pics_list(ctx)
    await reply(update, text, reply_markup=kb)


async def cmd_download_pics(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tutte le foto dei giocatori in uno zip: caricate/ = quelle mandate con /profile_pics, repository/ = le altre."""
    if not is_admin(update, ctx):
        return
    uploaded = await db(ctx).player_photo_names()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:  # i webp sono già compressi
        for key in sorted(uploaded):
            data = await db(ctx).get_player_photo(key)
            if data:
                z.writestr(f"caricate/{key}.webp", data)
        for key in sorted(photos.bundled()):
            if key not in uploaded and (data := photos.bundled_bytes(key)):
                z.writestr(f"repository/{key}.webp", data)
        names = {**photos.bundled(), **uploaded}
        z.writestr("nomi.json", json.dumps(dict(sorted(names.items())), ensure_ascii=False, indent=1))
    await ctx.bot.send_document(
        update.effective_chat.id, buf.getvalue(), filename="foto-giocatori.zip",
        caption=f"📦 {len(names)} foto: {len(uploaded)} caricate da te, {len(names) - len(uploaded)} del repository.")


async def cb_profile_pics(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo per gli admin.", show_alert=True)
        return
    await q.answer()
    _, action, arg = q.data.split(":", 2)
    if action == "l":
        ctx.user_data.pop("pic_for", None)
        text, kb = await _pics_list(ctx, int(arg))
        try:
            await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except BadRequest:  # stesso testo (tasto della pagina corrente) o messaggio con foto
            await ctx.bot.send_message(q.message.chat.id, text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    _, names = await _pics_players(ctx)
    name = next((n for n in names if photos.name_key(n)[:50] == arg), None)
    if name is None:
        await ctx.bot.send_message(q.message.chat.id, "Giocatore non trovato: riapri /profile_pics.")
        return
    key = photos.name_key(name)
    if action == "x":
        await db(ctx).delete_player_photo(key)
        ctx.user_data.pop("pic_for", None)
        await ctx.bot.send_message(q.message.chat.id, f"🗑 Tolta la foto caricata per <b>{escape(name)}</b>.",
                                   parse_mode=ParseMode.HTML,
                                   reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                       "↩️ Elenco giocatori", callback_data="pp:l:0")]]))
        return
    # action == "s": scelta del giocatore
    ctx.user_data["pic_for"] = {"key": key, "name": name, "t": time.time()}
    uploaded, available = await _photo_names(ctx)
    current = await _player_photo(ctx, name, (uploaded, available))
    rows = [[InlineKeyboardButton("↩️ Elenco giocatori", callback_data="pp:l:0")]]
    if key in uploaded:
        rows.insert(0, [InlineKeyboardButton("🗑 Togli la foto caricata", callback_data=f"pp:x:{key[:50]}")])
    kb = InlineKeyboardMarkup(rows)
    ask = ("Mandami la foto adesso. Meglio <b>come file</b> e scontornata (PNG con sfondo trasparente): "
           "come foto normale Telegram toglie la trasparenza e la metto in un riquadro.")
    if current:
        await ctx.bot.send_photo(q.message.chat.id, current, parse_mode=ParseMode.HTML, reply_markup=kb,
                                 caption=f"📷 <b>{escape(name)}</b>: questa è la foto attuale.\n"
                                         f"Per cambiarla mandamene un'altra. {ask}")
    else:
        await ctx.bot.send_message(q.message.chat.id, f"📷 Carica foto di <b>{escape(name)}</b>.\n{ask}",
                                   parse_mode=ParseMode.HTML, reply_markup=kb)


PIC_WAIT = 900  # secondi: dopo aver toccato un giocatore, la foto va mandata entro 15 minuti


async def _save_profile_pic(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """Se l'admin ha appena scelto un giocatore in /profile_pics, la foto è la sua. True = gestita."""
    target = ctx.user_data.get("pic_for")
    if not target or time.time() - target.get("t", 0) > PIC_WAIT:
        ctx.user_data.pop("pic_for", None)
        return False
    ctx.user_data.pop("pic_for", None)
    data = await _photo_bytes(update)
    if data is None:
        return False
    try:
        img = await asyncio.to_thread(photos.prepare, data)
    except ValueError as e:
        await reply(update, f"⚠️ {escape(str(e))}. Riprova da /profile_pics.")
        return True
    await db(ctx).set_player_photo(target["key"], target["name"], img)
    await reply(update, f"✅ Foto di <b>{escape(target['name'])}</b> salvata.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Elenco giocatori",
                                                                         callback_data="pp:l:0")]]))
    return True


# ---------------------------------------------------------------- screenshot di diretta.it (OCR)

SHOT_WINDOW = 600        # secondi: le foto mandate entro 10 minuti si sommano
SHOT_DEBOUNCE = 2.5      # secondi di attesa dopo l'ultima foto (album) prima di rispondere


async def _photo_bytes(update: Update) -> bytes | None:
    msg = update.effective_message
    if msg.photo:
        f = await msg.photo[-1].get_file()
    elif msg.document and (msg.document.mime_type or "").startswith("image/"):
        f = await msg.document.get_file()
    else:
        return None
    return bytes(await f.download_as_bytearray())


async def _ocr_photo(update: Update) -> list[ocr.ShotMatch] | None:
    data = await _photo_bytes(update)
    if data is None:
        return None
    try:
        return await ocr.read_image(data)
    except ocr.OcrError as e:
        log.warning("OCR: %s", e)
        await reply(update, f"⚠️ Non riesco a leggere la foto: {escape(str(e))}")
        return None


def _later(ctx: ContextTypes.DEFAULT_TYPE, update: Update, callback) -> bool:
    """Rimanda la risposta di qualche secondo (le foto di un album arrivano una alla volta).
    Ritorna False se non c'è la job queue: allora si risponde subito."""
    jq = getattr(ctx, "job_queue", None)
    if jq is None:
        return False
    uid = update.effective_user.id
    name = f"shots:{uid}"
    for job in jq.get_jobs_by_name(name):
        job.schedule_removal()
    jq.run_once(callback, SHOT_DEBOUNCE, chat_id=update.effective_chat.id, user_id=uid, name=name)
    return True


async def _known_names(ctx: ContextTypes.DEFAULT_TYPE) -> list[str]:
    return ocr.order_known(await db(ctx).known_player_names())


async def _recent_matches(ctx: ContextTypes.DEFAULT_TYPE) -> list[tuple[Match, Session]]:
    """Partite delle giornate da 2 giorni fa a fra 3 giorni: servono per dire "già presente"."""
    d = db(ctx)
    now = now_utc()
    out = []
    for s in await d.sessions_between(now - timedelta(days=2), now + timedelta(days=3)):
        out += [(m, s) for m in await d.get_matches(s.id) if not m.options]
    return out


def _resolve_pair(p1: str, p2: str, known: list[str], time_: str | None = None) -> dict:
    r1, r2 = ocr.resolve_name(p1, known), ocr.resolve_name(p2, known)
    return {"p1": r1.name, "p2": r2.name, "st1": r1.status, "st2": r2.status, "h1": r1.hint, "h2": r2.hint,
            "r1": r1.read, "r2": r2.read, "time": time_}


def _present(item: dict, existing: list[tuple[Match, Session]]) -> Session | None:
    """Giornata che ha già questa partita (provando anche i nomi suggeriti per quelli incerti)."""
    def names(k: str) -> list[str]:
        out = [item[f"p{k}"]]
        if item.get(f"st{k}") == "unsure" and item.get(f"h{k}"):
            out.append(item[f"h{k}"])
        return out
    for m, s in existing:
        for a in names("1"):
            for b in names("2"):
                if ocr.same_match(a, b, m.player1, m.player2):
                    return s
    return None


def _draft_name(name: str, status: str, hint: str | None) -> str:
    if status == "new":
        return f"{escape(name)} <i>(nuovo)</i>"
    if status == "unsure":
        return f"{escape(name)} <i>(forse {escape(hint or '?')})</i>"
    return escape(name)


def _draft_line(i: int, it: dict) -> str:
    icon = "✅" if it["st1"] == it["st2"] == "ok" else "⚠️"
    t = f" · {it['time']}" if it.get("time") else ""
    return (f"{i}. {icon} {_draft_name(it['p1'], it['st1'], it.get('h1'))} - "
            f"{_draft_name(it['p2'], it['st2'], it.get('h2'))}{t}")


def _draft_message(data: dict) -> tuple[str, InlineKeyboardMarkup]:
    draft = data.get("draft") or []
    lines = [_draft_line(i, it) for i, it in enumerate(draft, 1)]
    head = f"2/3 – <b>{escape(data.get('name', ''))}</b>: {len(draft)} partite"
    body = "\n".join(lines) if lines else "<i>(nessuna partita)</i>"
    present = data.get("present") or []
    extra = ""
    if present:
        extra = (f"\n\n📌 Già nelle giornate, non aggiunte ({len(present)}):\n"
                 + "\n".join(f"• {escape(p)}" for p in present))
    help_ = ("\n\n✅ = nomi già conosciuti dal bot · ⚠️ = nome nuovo o incerto: controllalo.\n"
             "Tocca ✏️ per scegliere il nome giusto (letto, suggerito o scritto a mano) o ignorare la partita, "
             "🗑 per toglierla subito. Puoi mandare altre foto o scrivere altre "
             "partite (<code>GIOCATORE 1 - GIOCATORE 2</code>, una per riga).")
    rows, row = [], []
    for i in range(1, len(draft) + 1):
        row += [InlineKeyboardButton(f"✏️ {i}", callback_data=f"fx:d:{i}:0:m"),
                InlineKeyboardButton(f"🗑 {i}", callback_data=f"nd:d:{i}")]
        if len(row) == 8:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    last = [InlineKeyboardButton("❌ Annulla", callback_data="nd:x")]
    if draft:
        last.insert(0, InlineKeyboardButton(f"➡️ Avanti ({len(draft)})", callback_data="nd:ok"))
    rows.append(last)
    return f"{head}\n\n{body}{extra}{help_}", InlineKeyboardMarkup(rows)


async def _send_draft(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_data: dict) -> None:
    data = user_data.get("new")
    if not data or data.get("draft") is None:
        return
    text, kb = _draft_message(data)
    await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _job_send_draft(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_draft(ctx, ctx.job.chat_id, ctx.user_data)


def _add_to_draft(data: dict, items: list[dict], existing: list[tuple[Match, Session]]) -> None:
    draft = data.setdefault("draft", [])
    present = data.setdefault("present", [])
    for it in items:
        if any(ocr.same_match(it["p1"], it["p2"], o["p1"], o["p2"]) for o in draft):
            continue  # doppione (screenshot che si sovrappongono)
        s = _present(it, existing)
        if s is not None:
            label = f"{it['p1']} - {it['p2']} (#{s.id} {s.name})"
            if label not in present:
                present.append(label)
            continue
        draft.append(it)


async def new_session_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Screenshot mandato al punto 2 di /crea_giornata: le partite lette entrano nell'elenco."""
    found = await _ocr_photo(update)
    if found is None:
        return ASK_MATCHES
    data = ctx.user_data["new"]
    known = await _known_names(ctx)
    items = [_resolve_pair(m.p1, m.p2, known, m.time) for m in found]
    _add_to_draft(data, items, await _recent_matches(ctx))
    if not _later(ctx, update, _job_send_draft):
        await _send_draft(ctx, update.effective_chat.id, ctx.user_data)
    return ASK_MATCHES


async def _draft_text_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Testo scritto mentre c'è l'elenco da screenshot: nome scritto a mano (dopo ✏️) o partite in più."""
    if await _fix_typed(update, ctx):
        return ASK_MATCHES
    data = ctx.user_data["new"]
    text, winner = split_winner(update.message.text)
    if winner:
        data["winner"] = True
        if not text.strip():
            await reply(update, f"🏆 Ok: aggiungo anche il sondaggio <b>{escape(WINNER_LABEL)}</b> "
                                f"con i giocatori dell'elenco.")
            return ASK_MATCHES
    try:
        typed = parse_matches(text)
    except ParseError as e:
        await reply(update, f"⚠️ {escape(str(e))}")
        return ASK_MATCHES
    known = await _known_names(ctx)
    items = [_resolve_pair(p1, p2, known) for p1, p2 in typed]
    draft = data["draft"]
    for it in items:
        if not any(ocr.same_match(it["p1"], it["p2"], o["p1"], o["p2"]) for o in draft):
            draft.append(it)
    await _send_draft(ctx, update.effective_chat.id, ctx.user_data)
    return ASK_MATCHES


async def new_session_draft_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    data = ctx.user_data.get("new")
    if not data or data.get("draft") is None:
        await q.answer("Elenco scaduto", show_alert=True)
        return ConversationHandler.END
    parts = q.data.split(":")
    action = parts[1]
    draft = data["draft"]
    if action == "d":
        idx = int(parts[2]) - 1
        if not 0 <= idx < len(draft):
            await q.answer("Partita non trovata")
            return ASK_MATCHES
        del draft[idx]
        ctx.user_data.pop("fix_typing", None)
        await q.answer("Tolta")
        text, kb = _draft_message(data)
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return ASK_MATCHES
    if action == "x":
        await q.answer()
        ctx.user_data.pop("new", None)
        await q.edit_message_reply_markup(None)
        await reply(update, "Creazione annullata.")
        return ConversationHandler.END
    # avanti
    if not draft:
        await q.answer("Nessuna partita", show_alert=True)
        return ASK_MATCHES
    await q.answer()
    await q.edit_message_reply_markup(None)
    data["matches"] = [(it["p1"], it["p2"]) for it in draft]
    ctx.user_data.pop("fix_typing", None)
    c = cfg(ctx)
    times = sorted(it["time"] for it in draft if it.get("time"))
    kb = None
    if times:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"⏰ {times[0]} (prima partita)",
                                                         callback_data=f"nt:{times[0]}")]])
    await reply(update, f"Ok, {len(draft)} partite.\n\n3/3 – A che ora inizia la giornata?\n"
                        f"Esempi: <code>25/11/2026 15:30</code>, <code>domani 15:30</code>, <code>15:30</code>\n"
                        f"(fuso orario {c.tz.key}; i sondaggi si chiudono {c.close_minutes_before} minuti prima)",
                reply_markup=kb)
    return ASK_START


async def new_session_from_shots(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Bottone «Crea giornata» sotto il resoconto degli screenshot."""
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return ConversationHandler.END
    drafts = ctx.user_data.pop("shot_new", None)
    await q.answer()
    await q.edit_message_reply_markup(None)
    if not drafts:
        await reply(update, "Elenco scaduto: rimanda gli screenshot.")
        return ConversationHandler.END
    ctx.user_data["new"] = {"draft": drafts, "present": []}
    ctx.user_data.pop("fix_typing", None)
    await reply(update, f"🆕 Nuova giornata con {len(drafts)} partite.\n\n1/3 – Come si chiama? "
                        "(es. <i>Sabato pomeriggio</i>)\n\n/annulla per uscire.")
    return ASK_NAME


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Screenshot mandato in privato dall'admin (fuori da /crea_giornata): risultati da salvare oppure
    partite da giocare (dice quali sono già in una giornata e propone di creare le altre)."""
    if not is_admin(update, ctx):
        return
    if await _save_profile_pic(update, ctx):
        return
    found = await _ocr_photo(update)
    if found is None:
        return
    buf = ctx.user_data.get("shots")
    now = time.time()
    if not buf or now - buf.get("t", 0) > SHOT_WINDOW:
        buf = {"items": [], "n": 0}
    buf["t"] = now
    buf["n"] += 1
    buf["items"] += [dataclasses.asdict(m) for m in found]
    ctx.user_data["shots"] = buf
    if not _later(ctx, update, _job_shots_report):
        await _shots_report(ctx, update.effective_chat.id, ctx.user_data)


async def _job_shots_report(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _shots_report(ctx, ctx.job.chat_id, ctx.user_data)


async def _shots_report(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_data: dict) -> None:
    buf = user_data.get("shots") or {}
    items = ocr.dedupe([ocr.ShotMatch(**d) for d in buf.get("items", [])])
    n = buf.get("n", 1)
    photos = "nella foto" if n == 1 else f"nelle {n} foto"

    async def send(text: str, **kw):
        return await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, **kw)

    if not items:
        await send(f"📷 Non ho trovato partite {photos}. Serve uno screenshot dell'elenco partite di diretta.it "
                   "(righe «Cognome I.»); le partite tagliate sul bordo le salto.")
        return
    done = [m for m in items if m.finished]
    todo = [m for m in items if not m.finished]
    if done:
        results = [(m.p1, m.s1, m.s2, m.p2, f"{m.p1} {m.s1}-{m.s2} {m.p2}") for m in done]
        await _offer_results(ctx, user_data, send, results, 0, icon="📷")
    if not todo:
        return
    known = await _known_names(ctx)
    existing = await _recent_matches(ctx)
    present, new = [], []
    for m in todo:
        it = _resolve_pair(m.p1, m.p2, known, m.time)
        s = _present(it, existing)
        (present if s else new).append((it, s))
    lines = [f"📷 Ho letto {len(todo)} partite da giocare {photos}."]
    if present:
        lines.append(f"\n📌 Già presenti ({len(present)}):")
        lines += [f"• {escape(it['p1'])} - {escape(it['p2'])} → #{s.id} {escape(s.name)}" for it, s in present]
    kb = None
    if new:
        user_data["shot_new"] = [it for it, _ in new]
        text, kb = _shot_list(user_data)
        lines.append("\n" + text)
    else:
        user_data.pop("shot_new", None)
        lines.append("\n✅ Ci sono già tutte, non serve creare niente.")
    await send("\n".join(lines), reply_markup=kb)


def _shot_list(user_data: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    """Partite lette dagli screenshot e non ancora in una giornata, con ✏️ per ognuna e 🆕 Crea giornata."""
    items = user_data.get("shot_new") or []
    if not items:
        return "Nessuna partita da creare.", None
    lines = [f"🆕 Non ancora in una giornata ({len(items)}):"]
    lines += [_draft_line(i, it) for i, it in enumerate(items, 1)]
    if any(not (it["st1"] == it["st2"] == "ok") for it in items):
        lines.append("\nTocca ✏️ N per scegliere il nome giusto o ignorare la partita.")
    rows, row = [], []
    for i in range(1, len(items) + 1):
        row.append(InlineKeyboardButton(f"✏️ {i}", callback_data=f"fx:s:{i}:0:m"))
        if len(row) == 8:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(f"🆕 Crea giornata con queste {len(items)}", callback_data="shot:new")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _fix_items(user_data: dict, where: str) -> list[dict] | None:
    if where == "s":
        return user_data.get("shot_new")
    data = user_data.get("new") or {}
    return data.get("draft")


def _list_view(user_data: dict, where: str) -> tuple[str, InlineKeyboardMarkup | None]:
    if where == "s":
        return _shot_list(user_data)
    return _draft_message(user_data.get("new") or {})


def _fix_menu(it: dict, where: str, i: int) -> tuple[str, InlineKeyboardMarkup]:
    """Scelte per una partita: per ogni giocatore nome letto / suggerito / scritto a mano; ignora la partita."""
    lines = [f"✏️ <b>Partita {i}</b>: {escape(it['p1'])} - {escape(it['p2'])}"]
    rows = []
    for k in ("1", "2"):
        name, st, read, hint = it[f"p{k}"], it[f"st{k}"], it.get(f"r{k}") or it[f"p{k}"], it.get(f"h{k}")
        desc = {"ok": "✅ riconosciuto", "new": "⚠️ nome nuovo", "unsure": "⚠️ incerto"}[st]
        extra = f" (letto «{escape(read)}»)" if read != name else ""
        if hint:
            extra += f", forse <b>{escape(hint)}</b>"
        lines.append(f"Giocatore {k}: {escape(name)} – {desc}{extra}")
        row = []
        if hint:
            row.append(InlineKeyboardButton(f"✅ {hint}", callback_data=f"fx:{where}:{i}:{k}:h"))
        if st != "ok" or read != name:
            row.append(InlineKeyboardButton(f"📝 {read}", callback_data=f"fx:{where}:{i}:{k}:r"))
        row.append(InlineKeyboardButton(f"⌨️ Scrivi G{k}", callback_data=f"fx:{where}:{i}:{k}:t"))
        rows.append(row)
    lines.append("\n✅ = usa il suggerito · 📝 = usa quello letto · ⌨️ = scrivilo a mano")
    rows.append([InlineKeyboardButton("🗑 Ignora partita", callback_data=f"fx:{where}:{i}:0:x"),
                 InlineKeyboardButton("↩️ Torna all'elenco", callback_data=f"fx:{where}:{i}:0:b")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _after_fix(ctx: ContextTypes.DEFAULT_TYPE, user_data: dict, where: str, idx: int) -> str:
    """Dopo una correzione: se ora la partita è già in una giornata la toglie (e lo dice)."""
    items = _fix_items(user_data, where)
    it = items[idx]
    s = _present(it, await _recent_matches(ctx))
    if s is None:
        return ""
    del items[idx]
    label = f"{it['p1']} - {it['p2']} (#{s.id} {s.name})"
    if where == "d":
        present = user_data["new"].setdefault("present", [])
        if label not in present:
            present.append(label)
    return f"📌 {escape(it['p1'])} - {escape(it['p2'])} è già nella giornata #{s.id} {escape(s.name)}: tolta.\n\n"


async def cb_fix(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Tasti ✏️ sulle partite lette dagli screenshot (resoconto o elenco di /crea_giornata)."""
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    _, where, num, slot, act = q.data.split(":")
    items = _fix_items(ctx.user_data, where)
    idx = int(num) - 1
    if not items or not 0 <= idx < len(items):
        await q.answer("Elenco scaduto o partita non trovata", show_alert=True)
        return
    it = items[idx]
    if act == "m":
        await q.answer()
        text, kb = _fix_menu(it, where, idx + 1)
        await reply(update, text, reply_markup=kb)
        return
    if act in ("b", "x"):
        note = ""
        if act == "x":
            del items[idx]
            note = f"🗑 Ignorata: {escape(it['p1'])} - {escape(it['p2'])}\n\n"
        ctx.user_data.pop("fix_typing", None)
        await q.answer()
        text, kb = _list_view(ctx.user_data, where)
        await q.edit_message_text(note + text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    if act == "t":
        await q.answer()
        ctx.user_data["fix_typing"] = {"where": where, "idx": idx, "slot": slot}
        await reply(update, f"⌨️ Scrivi il nome del giocatore {slot} (ora: <code>{escape(it['p' + slot])}</code>).")
        return
    # h = suggerito, r = letto
    if act == "h" and it.get(f"h{slot}"):
        it[f"p{slot}"] = it[f"h{slot}"]
    elif act == "r":
        it[f"p{slot}"] = it.get(f"r{slot}") or it[f"p{slot}"]
    it[f"st{slot}"], it[f"h{slot}"] = "ok", None
    await q.answer("Fatto")
    note = await _after_fix(ctx, ctx.user_data, where, idx)
    if note or it["st1"] == it["st2"] == "ok":
        text, kb = _list_view(ctx.user_data, where)
        await q.edit_message_text(note + text, parse_mode=ParseMode.HTML, reply_markup=kb)
    else:
        text, kb = _fix_menu(it, where, idx + 1)
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _fix_typed(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """Nome scritto a mano dopo ⌨️: lo abbina ai giocatori salvati (se lo riconosce usa il nome salvato)."""
    pending = ctx.user_data.get("fix_typing")
    if not pending or not is_admin(update, ctx):
        return False
    text = (update.effective_message.text or "").strip()
    if not text or "\n" in text or len(text) > 100:
        await reply(update, "Scrivi un solo nome (max 100 caratteri).")
        return True
    ctx.user_data.pop("fix_typing", None)
    where, idx, slot = pending["where"], pending["idx"], pending["slot"]
    items = _fix_items(ctx.user_data, where)
    if not items or not 0 <= idx < len(items):
        await reply(update, "Elenco scaduto.")
        return True
    it = items[idx]
    r = ocr.resolve_name(text, await _known_names(ctx))
    it[f"p{slot}"] = r.name if r.status == "ok" else text
    it[f"st{slot}"], it[f"h{slot}"], it[f"r{slot}"] = "ok", None, text
    note = await _after_fix(ctx, ctx.user_data, where, idx)
    msg, kb = _list_view(ctx.user_data, where)
    await reply(update, note + msg, reply_markup=kb)
    return True


# ---------------------------------------------------------------- step 4: classifiche

def pct(points: int, answered: int) -> int | None:
    """% di pronostici giusti sui voti dati a partite con risultato (intero arrotondato)."""
    return (points * 200 + answered) // (2 * answered) if answered else None  # arrotonda 0,5 per eccesso


def _rank_line(p: int, name: str, pts: int, answered: int, right: int | None = None) -> str:
    """right = risposte giuste (None = come i punti)."""
    right = pts if right is None else right
    pc = pct(right, answered)
    return f"{p}. {escape(name)} – <b>{pts}</b> ({right}/{answered}" + (f", {pc}%)" if pc is not None else ")")


def pop_txt_flag(ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """Toglie 'txt' dagli argomenti del comando e dice se c'era."""
    args = list(ctx.args or [])
    found = any(a.lower() in ("txt", "testo") for a in args)
    ctx.args = [a for a in args if a.lower() not in ("txt", "testo")]
    return found


def medals_text(medals: list[int] | None) -> str:
    """🥇4 🥈3 🥉5 (podi di giornata). Vuoto se nessuna."""
    if not medals:
        return ""
    return " ".join(f"{m}{n}" for m, n in zip("🥇🥈🥉", medals) if n)


def extras_line(medals: list[int] | None, sensitivo: int = 0, nine_dart: int = 0) -> str:
    """Fine riga della classifica in testo: 🥇2 🥈1 · 🧙‍♂️3 · 🎯1 (vuota se non c'è niente)."""
    parts = [medals_text(medals)] + ([f"🧙‍♂️{sensitivo}"] if sensitivo else []) \
        + ([f"🎯{nine_dart}"] if nine_dart else [])
    return " · ".join(p for p in parts if p)


async def send_ranking(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, *, session: Session | None = None,
                       event: Event | None = None, phase: Phase | None = None, scope_chat: int | None = None,
                       text_only: bool = False, tag: bool = True, thread_id: int | None = None) -> list[int]:
    """thread_id: topic del gruppo in cui mandarla (None = generale o chat senza topic).
    Ritorna gli id dei messaggi mandati (per cancellarli quando la classifica viene rimpiazzata).

    tag=False: nomi senza @ (nessuna notifica), per le versioni _txt dei comandi.

    Classifiche di fase ed evento: accanto al nome le medaglie vinte nelle giornate concluse.
    Col regolamento a giornate anche i bonus Sensitivo e 9 Darter (colonne nell'immagine, in fondo alla riga nel testo)."""
    c, d = cfg(ctx), db(ctx)
    with_medals = False
    rules_ev = None  # evento da cui prendere il regolamento (bonus solo con "giornate")
    if phase:
        ev = await d.get_event(phase.event_id)
        rows = await d.ranking(phase_id=phase.id, tag=tag)
        done, total = await d.results_progress(phase_id=phase.id)
        title = "Classifica fase"
        subtitle = f"{phase.name}" + (f" · {ev.name}" if ev else "") + f" · risultati {done}/{total}"
        with_medals, rules_ev = True, ev
    elif event:
        rows = await d.ranking(event_id=event.id, tag=tag)
        done, total = await d.results_progress(event_id=event.id)
        state = "in corso" if event.ended_at is None else "concluso"
        title, subtitle = "Classifica evento", f"{event.name} ({state}) · risultati {done}/{total}"
        with_medals, rules_ev = True, event
    elif session:
        rows = await d.ranking(session_id=session.id, tag=tag)
        done, total = await d.results_progress(session_id=session.id)
        title, subtitle = "Classifica giornata", f"{session.name} · risultati {done}/{total}"
        rules_ev = await d.get_event(session.event_id) if session.event_id else None
    else:
        rows = await d.ranking(chat_id=scope_chat, tag=tag)
        done, total = await d.results_progress(chat_id=scope_chat)
        title, subtitle = "Classifica globale", f"Tutti gli eventi · risultati {done}/{total}"

    def n_bonus(r) -> tuple[int, int]:
        return (len(r.score.sensitivo), len(r.score.nine_dart)) if r.score else (0, 0)

    bonus = (rules_ev is not None and rules_ev.rules == scoring.RULES_DAYS) or any(any(n_bonus(r)) for r in rows)
    pos = competition_positions([r.points for r in rows])
    table = [(p, r.display, r.points, r.answered, r.correct,
              (r.score.medals if r.score and with_medals else None), *n_bonus(r)) for p, r in zip(pos, rows)]
    extras = [extras_line(row[5], *(row[6:] if bonus else (0, 0))) for row in table]
    footer = f"Aggiornata {datetime.now(c.tz):%d/%m %H:%M}"
    head = f"🏆 <b>{escape(title)}</b>\n{escape(subtitle)}\n" + ("🧙‍♂️ Sensitivo · 🎯 9 Darter\n" if bonus else "") + "\n"
    topic = {"message_thread_id": thread_id} if thread_id else {}
    sent: list[int] = []

    def keep(*msgs) -> None:
        sent.extend(m.message_id for m in msgs if getattr(m, "message_id", None))

    async def send_text(intro: str = head) -> None:
        # fase ed evento: riga corta "1. Nome – 27 - 🥇1 · 🎯1"; giornata e globale con (giuste/votate, %)
        lines = [(f"{row[0]}. {escape(row[1])} – <b>{row[2]}</b>" if with_medals else _rank_line(*row[:5]))
                 + (f" - {x}" if x else "") for row, x in zip(table, extras)] \
            or ["Nessun voto ancora."]
        chunk = intro
        for line in lines:  # i messaggi Telegram hanno un limite di 4096 caratteri
            if chunk and len(chunk) + len(line) > 3900:
                keep(await ctx.bot.send_message(chat_id, chunk, parse_mode=ParseMode.HTML, **topic))
                chunk = ""
            chunk += line + "\n"
        keep(await ctx.bot.send_message(chat_id, chunk, parse_mode=ParseMode.HTML, **topic))

    if text_only:
        await send_text()
        return sent
    # Le immagini vanno insieme (album) con didascalia solo l'intro; poi un messaggio con la classifica intera.
    intro = head.rstrip()
    try:
        pages = images.chunks(table, 30)
        pngs = [images.ranking_image(title if len(pages) == 1 else f"{title} ({i + 1}/{len(pages)})",
                                     subtitle, page, footer, bonus=bonus) for i, page in enumerate(pages)]
        if len(pngs) == 1:
            keep(await ctx.bot.send_photo(chat_id, pngs[0], caption=intro, parse_mode=ParseMode.HTML, **topic))
        else:
            for start in range(0, len(pngs), 10):  # un album Telegram contiene al massimo 10 foto
                keep(*(await ctx.bot.send_media_group(chat_id, [
                    InputMediaPhoto(png, caption=intro if start + j == 0 else None, parse_mode=ParseMode.HTML)
                    for j, png in enumerate(pngs[start:start + 10])], **topic) or ()))
    except TelegramError:
        log.exception("invio immagine classifica fallito, ripiego sul testo")
        await send_text()
        return sent
    await send_text("")
    return sent


async def replace_general_ranking(ctx: ContextTypes.DEFAULT_TYPE, group: int, event: Event, *,
                                  text_only: bool = False, tag: bool = False) -> str | None:
    """Topic Ranking WDC: cancella la classifica generale (evento) mandata l'ultima volta e manda quella nuova.
    Ritorna None se il topic non è impostato, altrimenti una riga per l'admin."""
    tid = await wdc_topic(ctx, group)
    if tid is None:
        return None
    d = db(ctx)
    old = [int(x) for x in ((await d.get_setting(_wdc_msgs_key(group))) or "").split(",") if x.isdigit()]
    not_deleted = 0
    for mid in old:
        try:
            await ctx.bot.delete_message(group, mid)
        except TelegramError as e:  # già cancellato a mano, oppure manca il permesso "Elimina messaggi"
            log.warning("classifica generale %s/%s non cancellata: %s", group, mid, e)
            not_deleted += 1
    ids = await send_ranking(ctx, group, event=event, text_only=text_only, tag=tag, thread_id=tid)
    await d.set_setting(_wdc_msgs_key(group), ",".join(map(str, ids)))
    note = "🔄 Classifica generale aggiornata nel topic Ranking WDC."
    if not_deleted:
        note += (f"\n⚠️ {not_deleted} messaggi della classifica precedente non cancellati (già tolti a mano, "
                 "oppure al bot manca il permesso «Elimina messaggi»).")
    return note


def _is_txt_command(update: Update) -> bool:
    """/ranking_txt, /ranking_giornata_txt, /ranking_evento_txt: solo testo e nessun tag."""
    text = (update.effective_message.text or "") if update.effective_message else ""
    cmd = text.split(maxsplit=1)[0].split("@")[0].lower() if text else ""
    return cmd.endswith("_txt")


# Flusso admin per pubblicare una classifica. Lo stato sta tutto nel callback_data, così
# sopravvive ai riavvii del server: rk:<tipo g|s|e>:<id>[:<immagine 0|1>[:<tag 0|1>[:go]]]
# Il tipo "g" (globale) nel gruppo è limitato al gruppo stesso, dal privato comprende tutto.

def _yes_no_kb(base: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Sì", callback_data=f"{base}:1"),
                                  InlineKeyboardButton("❌ No", callback_data=f"{base}:0")],
                                 [InlineKeyboardButton("Annulla", callback_data="rk:x")]])


async def ask_ranking_options(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, kind: str, ref_id: int, **kw) -> None:
    """Domanda 1 del flusso admin: immagine sì/no."""
    await ctx.bot.send_message(chat_id, "📊 Classifica pronta.\n\n<b>1/2</b> Metto l'immagine?",
                               parse_mode=ParseMode.HTML, reply_markup=_yes_no_kb(f"rk:{kind}:{ref_id}"), **kw)


async def _start_ranking_flow(update: Update, ctx: ContextTypes.DEFAULT_TYPE, kind: str, ref_id: int) -> None:
    chat = update.effective_chat
    if chat.type != ChatType.PRIVATE:
        try:  # nel gruppo resta solo la domanda (e poi la classifica)
            await update.effective_message.delete()
        except TelegramError:
            pass
    await ask_ranking_options(ctx, chat.id, kind, ref_id, **here_kw(update))


async def _ranking_target(ctx: ContextTypes.DEFAULT_TYPE, kind: str, ref_id: int) -> dict | None:
    """Argomenti per send_ranking, None se la giornata/evento non esiste più."""
    d = db(ctx)
    if kind == "s":
        s = await d.get_session(ref_id)
        return {"session": s} if s else None
    if kind == "e":
        ev = await d.get_event(ref_id)
        return {"event": ev} if ev else None
    if kind == "f":
        ph = await d.get_phase(ref_id)
        return {"phase": ph} if ph else None
    return {}


async def _ranking_group(ctx: ContextTypes.DEFAULT_TYPE, target: dict) -> int | None:
    s = target.get("session")
    return (s.chat_id if s else None) or await db(ctx).last_group_chat()


async def _publish_ranking(ctx: ContextTypes.DEFAULT_TYPE, group: int, kind: str, opts: dict,
                           scope_chat: int | None = None) -> str | None:
    """Pubblica nel gruppo la classifica scelta dall'admin.
    Evento, con il topic Ranking WDC impostato: rimpiazza la classifica generale in quel topic.
    Fase: dopo la classifica di fase rimpiazza da sola la classifica generale (immagini, niente tag).
    Ritorna una riga per l'admin sulla classifica generale (None se non c'entra)."""
    if kind == "e":
        note = await replace_general_ranking(ctx, group, opts["event"], text_only=opts["text_only"], tag=opts["tag"])
        if note is not None:
            return note
    await send_ranking(ctx, group, scope_chat=scope_chat,
                       thread_id=(await ranking_kw(ctx, group)).get("message_thread_id"), **opts)
    if kind == "f":
        ev = await db(ctx).get_event(opts["phase"].event_id)
        if ev:
            try:
                return await replace_general_ranking(ctx, group, ev)
            except TelegramError as e:
                log.warning("classifica generale non aggiornata nel gruppo %s: %s", group, e)
                return "⚠️ Classifica generale non aggiornata nel topic Ranking WDC." + send_error_hint(e)
    return None


async def cb_ranking(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    parts = q.data.split(":")
    if parts[1] == "x":
        await q.answer()
        await q.edit_message_text("Ok, classifica annullata.")
        return
    kind, ref_id, rest = parts[1], int(parts[2]), parts[3:]
    base = ":".join(parts[:3])
    if len(rest) == 1:  # risposta alla domanda 1 → domanda 2
        await q.answer()
        img = "🖼 con immagine" if rest[0] == "1" else "📝 solo testo"
        await q.edit_message_text(f"📊 Classifica {img}.\n\n<b>2/2</b> Taggo le persone?",
                                  parse_mode=ParseMode.HTML, reply_markup=_yes_no_kb(f"{base}:{rest[0]}"))
        return
    image, tag = rest[0] == "1", rest[1] == "1"
    go = len(rest) > 2 and rest[2] == "go"
    target = await _ranking_target(ctx, kind, ref_id)
    if target is None:
        await q.answer("Giornata, fase o evento non trovato", show_alert=True)
        return
    chat_id = q.message.chat.id
    private = getattr(q.message.chat, "type", ChatType.PRIVATE) == ChatType.PRIVATE
    opts = dict(text_only=not image, tag=tag, **target)
    if not private:  # già nel gruppo: niente anteprima, pubblico subito
        await q.answer("Pubblico…")
        try:
            await q.message.delete()
        except (TelegramError, AttributeError):
            await q.edit_message_text("📣 Classifica pubblicata.")
        await _publish_ranking(ctx, chat_id, kind, opts, scope_chat=chat_id if kind == "g" else None)
        return
    group = await _ranking_group(ctx, target)
    if go:
        if group is None:
            await q.answer("Nessun gruppo conosciuto", show_alert=True)
            return
        await q.answer("Mando…")
        try:
            note = await _publish_ranking(ctx, group, kind, opts)
        except TelegramError as e:
            log.warning("classifica non inviata al gruppo %s: %s", group, e)
            await q.edit_message_text("⚠️ Non sono riuscito a mandarla nel gruppo." + send_error_hint(e))
            return
        await q.edit_message_text("📣 Classifica mandata nel gruppo." + (f"\n{note}" if note else ""))
        return
    # domanda 3: anteprima qui in privato, poi Manda sul gruppo / Annulla
    await q.answer()
    what = ("🖼 immagine" if image else "📝 solo testo") + " · " + ("🏷 con tag" if tag else "senza tag")
    await q.edit_message_text(f"👀 Anteprima ({what}):")
    await send_ranking(ctx, chat_id, **opts)
    if group is None:
        await ctx.bot.send_message(chat_id, "Nessun gruppo conosciuto: lancia il comando direttamente nel gruppo.")
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📣 Manda sul gruppo", callback_data=f"{q.data}:go"),
                                InlineKeyboardButton("Annulla", callback_data="rk:x")]])
    await ctx.bot.send_message(chat_id, "Mando questa classifica sul gruppo?", reply_markup=kb)


async def cmd_ranking(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if is_admin(update, ctx):
        await _start_ranking_flow(update, ctx, "g", 0)
        return
    # Nel gruppo: tutte le giornate lanciate in quel gruppo. In privato: tutte le giornate.
    scope = None if chat.type == ChatType.PRIVATE else chat.id
    notag = _is_txt_command(update)
    await send_ranking(ctx, chat.id, scope_chat=scope, text_only=pop_txt_flag(ctx) or notag, tag=not notag, thread_id=here_kw(update).get("message_thread_id"))


async def cmd_ranking_session(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    notag = _is_txt_command(update)
    text_only = pop_txt_flag(ctx) or notag
    sid = parse_session_arg(ctx)
    d = db(ctx)
    if sid:
        s = await d.get_session(sid)
    elif chat.type != ChatType.PRIVATE:
        s = await d.latest_session_for_chat(chat.id)
    else:
        ss = await d.list_sessions(1)
        s = ss[0] if ss else None
    if not s:
        await reply(update, "Giornata non trovata. Uso: /ranking_giornata [<i>id</i>]")
        return
    if is_admin(update, ctx):
        await _start_ranking_flow(update, ctx, "s", s.id)
        return
    await send_ranking(ctx, chat.id, session=s, text_only=text_only, tag=not notag, thread_id=here_kw(update).get("message_thread_id"))


async def cmd_ranking_event(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    d = db(ctx)
    notag = _is_txt_command(update)
    text_only = pop_txt_flag(ctx) or notag
    ref = " ".join(ctx.args).strip()
    ev = await d.find_event(ref) if ref else await d.latest_event()
    if not ev:
        await reply(update, "Evento non trovato. Uso: /ranking_evento [<i>id o nome</i>]")
        return
    if is_admin(update, ctx):
        await _start_ranking_flow(update, ctx, "e", ev.id)
        return
    await send_ranking(ctx, update.effective_chat.id, event=ev, text_only=text_only, tag=not notag, thread_id=here_kw(update).get("message_thread_id"))


async def cmd_ranking_phase(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/ranking_fase [id]: classifica di una fase (default: la fase corrente dell'evento in corso o dell'ultimo)."""
    d = db(ctx)
    notag = _is_txt_command(update)
    text_only = pop_txt_flag(ctx) or notag
    arg = (ctx.args[0].lstrip("#") if ctx.args else "")
    if arg.isdigit():
        ph = await d.get_phase(int(arg))
    else:
        ev = await d.latest_event()
        ph = await d.current_phase(ev.id) if ev else None
    if not ph:
        await reply(update, "Fase non trovata. Uso: /ranking_fase [<i>id</i>] (vedi /fase)")
        return
    if is_admin(update, ctx):
        await _start_ranking_flow(update, ctx, "f", ph.id)
        return
    await send_ranking(ctx, update.effective_chat.id, phase=ph, text_only=text_only, tag=not notag, thread_id=here_kw(update).get("message_thread_id"))


# ---------------------------------------------------------------- fasi

async def cmd_phase(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/fase <nome>: apre una nuova fase nell'evento in corso. Senza nome: elenco delle fasi."""
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    ev = await d.active_event()
    if not ev:
        await reply(update, "Nessun evento in corso: aprine uno con /start_event <i>nome</i>")
        return
    name = " ".join(ctx.args or []).strip()
    if len(name) > 80:
        await reply(update, "Nome troppo lungo (max 80 caratteri).")
        return
    if name:
        pid = await d.create_phase(ev.id, name)
        await reply(update, f"🚩 Fase aperta: <b>{escape(name)}</b> (ID fase <b>{pid}</b>) in "
                            f"<b>{escape(ev.name)}</b>.\nLe giornate create da ora finiscono qui.\n"
                            f"Classifica: <code>/ranking_fase {pid}</code>")
        return
    phases = await d.list_phases(ev.id)
    if not phases:
        await reply(update, f"Nessuna fase in <b>{escape(ev.name)}</b>. Aprine una con /fase <i>nome</i> "
                            f"(es. <code>/fase 1° turno</code>).")
        return
    lines = [f"<b>Fasi di {escape(ev.name)}</b>"]
    for i, ph in enumerate(phases):
        now = " ← corrente" if i == len(phases) - 1 else ""
        lines.append(f"<b>#{ph.id}</b> {escape(ph.name)} · {ph.sessions} {'giornata' if ph.sessions == 1 else 'giornate'}{now}")
    lines.append("\nNuova fase: /fase <i>nome</i> · spostare una giornata: /giornata_fase <i>id</i> <i>id_fase</i>")
    await reply(update, "\n".join(lines))


async def cmd_session_phase(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/giornata_fase <id_giornata> [<id_fase|nessuna>]: sposta una giornata in un'altra fase.
    Solo con l'ID della giornata mostra le fasi come tasti."""
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    args = [a.lstrip("#") for a in ctx.args or []]
    usage = ("Uso: /giornata_fase <i>id_giornata</i> (scegli la fase coi tasti) oppure "
             "/giornata_fase <i>id_giornata</i> <i>id_fase</i>|nessuna. Anche col tasto 🔀 in /giornate.")
    s = await d.get_session(int(args[0])) if len(args) in (1, 2) and args[0].isdigit() else None
    if not s:
        await reply(update, usage)
        return
    if len(args) == 1:
        text, kb = await _phase_picker(d, s)
        await reply(update, text, reply_markup=kb)
        return
    if args[1].lower() in ("nessuna", "nessuno", "0", "-"):
        await reply(update, await _move_session_phase(d, s, None))
        return
    if not args[1].isdigit():
        await reply(update, "Fase non trovata. " + usage)
        return
    await reply(update, await _move_session_phase(d, s, int(args[1])))


# ---------------------------------------------------------------- classifica finale (podio)

def podium_steps(rows: list, n: int = 3) -> list[list]:
    """I primi n gradini del podio: ogni gradino = chi ha lo stesso punteggio (pari merito insieme).
    Chi ha 0 punti non sale sul podio. Es. punti [14,14,14,12,11,11,9] -> [[14,14,14],[12],[11,11]]."""
    steps: list[list] = []
    for r in rows:
        if r.points <= 0:
            break
        if steps and steps[-1][0].points == r.points:
            steps[-1].append(r)
        elif len(steps) < n:
            steps.append([r])
        else:
            break
    return steps


def _event_dates_label(start: datetime | None, end: datetime | None, tz) -> str:
    if start is None:
        return ""
    a, b = start.astimezone(tz), (end or start).astimezone(tz)
    return f"{a:%d/%m/%Y}" if a.date() == b.date() else f"{a:%d/%m/%Y} – {b:%d/%m/%Y}"


async def send_final_ranking(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, ev: Event, **kw) -> None:
    """Immagine del podio (1° al centro, 2° a sinistra, 3° a destra) + didascalia con i nomi."""
    c, d = cfg(ctx), db(ctx)
    plain = await d.ranking(event_id=ev.id, tag=False)
    tagged = {r.user_id: r.display for r in await d.ranking(event_id=ev.id, tag=True)}
    start, end = await d.event_dates(ev.id)
    if start is None:
        start, end = ev.created_at, ev.ended_at
    dates = _event_dates_label(start, end, c.tz)
    steps = podium_steps(plain)
    done, total = await d.results_progress(event_id=ev.id)
    footer = f"{c.cover_title} · {len(plain)} partecipanti · risultati {done}/{total}"
    png = await asyncio.to_thread(images.podium_image, ev.name, dates,
                                  [[(r.display, r.points) for r in st] for st in steps], footer)
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"🏆 <b>Classifica finale</b> · {escape(ev.name)}" + (f"\n📅 {dates}" if dates else ""), ""]
    for i, st in enumerate(steps):
        names = ", ".join(escape(tagged.get(r.user_id, r.display)) for r in st)
        lines.append(f"{medals[i]} {names} – <b>{st[0].points}</b> punti")
    if not steps:
        lines.append("Nessun punto ancora.")
    await ctx.bot.send_photo(chat_id, png, caption="\n".join(lines), parse_mode=ParseMode.HTML, **kw)


async def cmd_final_ranking(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/classifica_finale [id o nome evento]: podio dell'evento (default: quello in corso o l'ultimo).
    Admin in privato: anteprima + bottone per mandarla nel gruppo. Nel gruppo: pubblicata subito."""
    d = db(ctx)
    ref = " ".join(ctx.args or []).strip()
    ev = await d.find_event(ref) if ref else await d.latest_event()
    if not ev:
        await reply(update, "Evento non trovato. Uso: /classifica_finale [<i>id o nome evento</i>]")
        return
    chat = update.effective_chat
    if chat.type != ChatType.PRIVATE:
        if is_admin(update, ctx):  # l'admin la pubblica nel topic ranking (o sondaggi), se c'è
            try:
                await update.effective_message.delete()
            except TelegramError:
                pass
            await send_final_ranking(ctx, chat.id, ev, **await ranking_kw(ctx, chat.id))
        else:
            await send_final_ranking(ctx, chat.id, ev, **here_kw(update))
        return
    await send_final_ranking(ctx, chat.id, ev)
    if not is_admin(update, ctx):
        return
    if await d.last_group_chat() is None:
        await reply(update, "Nessun gruppo conosciuto: lancia il comando direttamente nel gruppo.")
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📣 Manda sul gruppo", callback_data=f"fin:{ev.id}"),
                                InlineKeyboardButton("Annulla", callback_data="fin:x")]])
    await ctx.bot.send_message(chat.id, "Mando questa classifica finale sul gruppo?", reply_markup=kb)


async def cb_final_ranking(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    arg = q.data.split(":", 1)[1]
    if arg == "x":
        await q.answer()
        await q.edit_message_text("Ok, annullata.")
        return
    ev = await db(ctx).get_event(int(arg))
    group = await db(ctx).last_group_chat()
    if ev is None or group is None:
        await q.answer("Evento o gruppo non trovato", show_alert=True)
        return
    await q.answer("Mando…")
    try:
        await send_final_ranking(ctx, group, ev, **await ranking_kw(ctx, group))
    except TelegramError as e:
        log.warning("classifica finale non inviata al gruppo %s: %s", group, e)
        await q.edit_message_text("⚠️ Non sono riuscito a mandarla nel gruppo." + send_error_hint(e))
        return
    await q.edit_message_text("📣 Classifica finale mandata nel gruppo.")


# ---------------------------------------------------------------- eventi

async def cmd_start_event(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    name = " ".join(ctx.args).strip()
    if not name or len(name) > 120:
        await reply(update, "Uso: /start_event <i>nome evento</i> (max 120 caratteri)")
        return
    active = await d.active_event()
    if active:
        await reply(update, f"C'è già un evento in corso: <b>#{active.id} {escape(active.name)}</b>.\n"
                            f"Chiudilo prima con <code>/end_event {active.id}</code>")
        return
    eid = await d.create_event(name, update.effective_user.id)
    await reply(update, f"🏁 Evento aperto: <b>{escape(name)}</b>\nID evento: <b>{eid}</b>\n"
                        f"Regolamento: <b>giornate</b> (vittoria {scoring.WIN_POINTS} pt, extra "
                        f"{scoring.EXTRA_POINTS} pt, bonus Sensitivo e 9 Dart). Per il vecchio: "
                        f"<code>/regole_evento {eid} classico</code>\n\n"
                        f"Le giornate create da ora con /crea_giornata faranno parte di questo evento.\n"
                        f"Classifica: <code>/ranking_evento {eid}</code> · chiusura: <code>/end_event {eid}</code>")


async def cmd_end_event(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    ref = " ".join(ctx.args).strip()
    ev = await d.find_event(ref) if ref else await d.active_event()
    if not ev:
        await reply(update, "Evento non trovato. Uso: /end_event [<i>id o nome</i>] (vedi /eventi)")
        return
    if ev.ended_at:
        await reply(update, f"L'evento <b>#{ev.id} {escape(ev.name)}</b> era già chiuso.")
        return
    await d.end_event(ev.id)
    done, total = await d.results_progress(event_id=ev.id)
    miss = f"\n⚠️ Mancano ancora {total - done} risultati: si possono inserire anche ora." if done < total else ""
    await reply(update, f"🏁 Evento <b>#{ev.id} {escape(ev.name)}</b> chiuso.\n"
                        f"Classifica: <code>/ranking_evento {ev.id}</code> · podio: "
                        f"<code>/classifica_finale {ev.id}</code>{miss}")


async def cmd_events(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update, ctx):
        return
    c = cfg(ctx)
    events = await db(ctx).list_events(15)
    if not events:
        await reply(update, "Nessun evento. Aprine uno con /start_event <i>nome</i>")
        return
    out = []
    for ev, n in events:
        state = "🟢 in corso" if ev.ended_at is None else f"🏁 chiuso il {ev.ended_at.astimezone(c.tz):%d/%m}"
        out.append(f"<b>#{ev.id}</b> {escape(ev.name)} – {state} · {n} giornate · regole {ev.rules}")
    await reply(update, "\n".join(out))


async def cmd_event_rules(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/regole_evento [<id o nome>] [giornate|classico]: mostra o cambia il regolamento punti di un evento."""
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    args = list(ctx.args or [])
    rules = args.pop().lower() if args and args[-1].lower() in scoring.RULES else None
    ref = " ".join(args).strip()
    ev = await d.find_event(ref) if ref else await d.latest_event()
    if not ev:
        await reply(update, "Evento non trovato. Uso: /regole_evento [<i>id o nome</i>] giornate|classico")
        return
    if rules:
        await d.set_event_rules(ev.id, rules)
        ev.rules = rules
    detail = (f"vittoria {scoring.WIN_POINTS} pt, domanda extra {scoring.EXTRA_POINTS} pt, "
              f"🧙‍♂️ Sensitivo +{scoring.SENSITIVO_POINTS} (vincitore votato da meno del "
              f"{int(scoring.SENSITIVO_SHARE * 100)}%), 🎯 9 Dart +{scoring.NINE_DART_POINTS} "
              f"(soglia per giornata: /nine_dart)"
              if ev.rules == scoring.RULES_DAYS else "1 punto per ogni vincitore indovinato")
    await reply(update, f"Evento <b>#{ev.id} {escape(ev.name)}</b>: regolamento <b>{ev.rules}</b>\n{detail}\n"
                        f"🏆 Vince l'evento: {WINNER_POINTS} pt"
                        + ("" if rules else "\n\nPer cambiarlo: <code>/regole_evento "
                           f"{ev.id} giornate</code> oppure <code>classico</code>"))


async def cmd_nine_dart(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/nine_dart <id_giornata> [N]: risposte giuste che servono per il bonus 9 Dart in quella giornata."""
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    args = [a.lstrip("#") for a in ctx.args or []]
    usage = "Uso: /nine_dart <i>id_giornata</i> <i>N</i> (es. <code>/nine_dart 12 10</code>; di base 9)"
    s = await d.get_session(int(args[0])) if args and args[0].isdigit() else None
    if not s:
        await reply(update, usage)
        return
    if len(args) > 1:
        if not args[1].isdigit() or not 1 <= int(args[1]) <= 99:
            await reply(update, usage)
            return
        n = int(args[1])
        await d.set_nine_dart(s.id, None if n == scoring.NINE_DART_DEFAULT else n)
        s.nine_dart = n
    await reply(update, f"🎯 9 Dart in <b>#{s.id} {escape(s.name)}</b>: almeno <b>{s.nine_dart_target}</b> "
                        f"risposte giuste per +{scoring.NINE_DART_POINTS} punti.")


async def cmd_session_event(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/giornata_evento <id_giornata> <id_evento|nessuno>: corregge l'evento di una giornata."""
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    usage = "Uso: /giornata_evento <i>id_giornata</i> <i>id_evento</i> (oppure <i>nessuno</i>)"
    if len(ctx.args) < 2 or not ctx.args[0].lstrip("#").isdigit():
        await reply(update, usage)
        return
    s = await d.get_session(int(ctx.args[0].lstrip("#")))
    if not s:
        await reply(update, "Giornata non trovata.")
        return
    ref = " ".join(ctx.args[1:]).strip()
    if ref.lower() in ("nessuno", "none", "0", "-"):
        await d.set_session_event(s.id, None)
        await reply(update, f"Giornata #{s.id} tolta dall'evento.")
        return
    ev = await d.find_event(ref)
    if not ev:
        await reply(update, "Evento non trovato. " + usage)
        return
    await d.set_session_event(s.id, ev.id)
    await reply(update, f"Giornata <b>#{s.id} {escape(s.name)}</b> → evento <b>#{ev.id} {escape(ev.name)}</b>.")


async def cmd_add_winner(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/aggiungi_winner <id_giornata>: sondaggio "VINCE L'EVENTO" con i giocatori della giornata."""
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    sid = parse_session_arg(ctx)
    s = await d.get_session(sid) if sid else None
    if not s:
        await reply(update, "Uso: /aggiungi_winner <i>id_giornata</i> (gli ID sono in /giornate)")
        return
    m, status = await d.add_winner_poll(s.id)
    if status == "exists":
        await reply(update, f"La giornata #{s.id} ha già il sondaggio <b>{escape(WINNER_LABEL)}</b>.")
        return
    if m is None:
        await reply(update, f"La giornata #{s.id} non ha abbastanza giocatori per il sondaggio vincitore.")
        return
    launch = (f"È già lanciata: nel gruppo pubblica solo questo con <code>/lancia_sondaggi {s.id} mancanti</code>"
              if s.launched_at else f"Nel gruppo lancia: <code>/lancia_sondaggi {s.id}</code>")
    await reply(update, f"🏆 Aggiunto a <b>{escape(s.name)}</b> ({WINNER_POINTS} punti):\n{match_line(m)}\n\n{launch}")


async def cmd_close_polls(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/chiudi_sondaggi <id>: chiude subito i sondaggi di una giornata e lo annuncia nel gruppo."""
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    sid = parse_session_arg(ctx)
    s = await d.get_session(sid) if sid else None
    if not s:
        await reply(update, "Uso: /chiudi_sondaggi <i>id_giornata</i>")
        return
    if not s.launched_at:
        await reply(update, f"La giornata #{s.id} non è ancora stata lanciata: non ci sono sondaggi da chiudere.")
        return
    if s.closed_at:
        await reply(update, f"I sondaggi della giornata #{s.id} sono già chiusi.")
        return
    await _close_session(ctx, s, manual=True)
    await reply(update, f"🔒 Sondaggi di <b>#{s.id} {escape(s.name)}</b> chiusi, con il messaggio nel gruppo.\n"
                        f"Se andavano chiusi prima e vuoi togliere i voti arrivati dopo, usa "
                        f"<code>/orario_giornata {s.id} gg/mm hh:mm</code> con l'orario di inizio giusto.")


async def cmd_session_time(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/orario_giornata <id> <orario>: corregge l'orario di inizio (e quindi di chiusura dei sondaggi).

    Se la nuova chiusura è già passata: toglie i voti arrivati dopo e chiude subito i sondaggi."""
    if not is_admin(update, ctx):
        return
    c, d = cfg(ctx), db(ctx)
    usage = ("Uso: /orario_giornata <i>id</i> <i>orario</i>\nEsempi: <code>/orario_giornata 6 28/11 14:00</code>, "
             "<code>/orario_giornata 6 oggi 14:00</code>")
    if len(ctx.args) < 2 or not ctx.args[0].lstrip("#").isdigit():
        await reply(update, usage)
        return
    s = await d.get_session(int(ctx.args[0].lstrip("#")))
    if not s:
        await reply(update, "Giornata non trovata.")
        return
    try:
        start = parse_start(" ".join(ctx.args[1:]), c.tz)
    except ParseError as e:
        await reply(update, f"⚠️ {escape(str(e))}\n\n{usage}")
        return
    await d.set_session_start(s.id, start)
    closes = start - timedelta(minutes=c.close_minutes_before)
    lines = [f"⏰ Giornata <b>#{s.id} {escape(s.name)}</b>: inizio {fmt_dt(start, c.tz)}, "
             f"chiusura sondaggi {fmt_dt(closes, c.tz)}."]
    if closes <= now_utc():
        removed = await d.delete_votes_after(s.id, closes)
        if removed:
            lines.append(f"🗑 Tolti {removed} voti arrivati dopo la chiusura.")
        if s.launched_at and not s.closed_at:
            await _close_session(ctx, await d.get_session(s.id))
            lines.append("🔒 Sondaggi chiusi ora, con il messaggio nel gruppo.")
    elif s.closed_at:
        lines.append("⚠️ I sondaggi di questa giornata erano già chiusi: Telegram non permette di riaprirli.")
    await reply(update, "\n".join(lines))


# ---------------------------------------------------------------- feedback (/crea_feedback, /consigli)

FB_QUESTION, FB_OPTION, FB_MORE = range(10, 13)
FB_STOP_WORDS = {"stop", "stop feedback", "fine", "basta"}


def _fb_stop_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop feedback", callback_data="fbw:stop")]])


def _fb_more_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("➕ Aggiungi risposta", callback_data="fbw:add"),
                                  InlineKeyboardButton("✅ Fine domanda", callback_data="fbw:endq")]])


async def fb_new_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not is_admin(update, ctx):
        await reply(update, "Solo gli admin possono creare feedback.")
        return ConversationHandler.END
    ctx.user_data["fb"] = {"questions": [], "current": None}
    await reply(update, "📝 <b>Nuovo feedback</b>\n\nScrivi il testo della <b>domanda 1</b>.\n\n"
                        "/annulla per uscire senza salvare.", reply_markup=_fb_stop_kb())
    return FB_QUESTION


async def fb_new_question(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if text.lower() in FB_STOP_WORDS:
        return await _fb_finish(update, ctx, edit=None)
    if not text or len(text) > 300:
        await reply(update, "Domanda non valida (max 300 caratteri). Riprova.", reply_markup=_fb_stop_kb())
        return FB_QUESTION
    data = ctx.user_data["fb"]
    data["current"] = {"text": text, "options": []}
    await reply(update, f"Domanda {len(data['questions']) + 1}: <b>{escape(text)}</b>\n\n"
                        f"Scrivi la <b>prima risposta</b>.")
    return FB_OPTION


async def fb_new_option(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    cur = ctx.user_data["fb"]["current"]
    # una risposta diventa il testo di un bottone: Telegram ne taglia la lunghezza, teniamola corta
    if not text or len(text) > 60:
        await reply(update, "Risposta non valida (max 60 caratteri). Riprova.")
        return FB_OPTION
    if len(cur["options"]) >= 10:
        await reply(update, "Massimo 10 risposte per domanda: premi <b>Fine domanda</b>.", reply_markup=_fb_more_kb())
        return FB_MORE
    cur["options"].append(text)
    lines = "\n".join(f"{i}. {escape(o)}" for i, o in enumerate(cur["options"], 1))
    await reply(update, f"<b>{escape(cur['text'])}</b>\n{lines}", reply_markup=_fb_more_kb())
    return FB_MORE


async def fb_new_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    data = ctx.user_data.get("fb")
    if not data:
        await q.answer()
        await q.edit_message_reply_markup(None)
        return ConversationHandler.END
    action = q.data.split(":")[1]
    if action == "stop":
        await q.answer()
        return await _fb_finish(update, ctx, edit=q.edit_message_text)
    cur = data["current"]
    if action == "add":
        await q.answer()
        await q.edit_message_reply_markup(None)
        await ctx.bot.send_message(update.effective_chat.id, f"Scrivi la risposta {len(cur['options']) + 1}.")
        return FB_OPTION
    # fine domanda
    if len(cur["options"]) < 2:
        await q.answer("Servono almeno 2 risposte.", show_alert=True)
        return FB_MORE
    await q.answer()
    await q.edit_message_reply_markup(None)
    data["questions"].append(cur)
    data["current"] = None
    n = len(data["questions"]) + 1
    await ctx.bot.send_message(update.effective_chat.id,
                               f"✅ Domanda {n - 1} salvata.\n\nScrivi il testo della <b>domanda {n}</b>, "
                               f"oppure premi <b>Stop feedback</b> per finire.",
                               parse_mode=ParseMode.HTML, reply_markup=_fb_stop_kb())
    return FB_QUESTION


async def _fb_finish(update: Update, ctx: ContextTypes.DEFAULT_TYPE, edit) -> int:
    data = ctx.user_data.pop("fb", None) or {"questions": []}
    questions = data["questions"]
    if not questions:
        text = "Feedback annullato: nessuna domanda inserita."
    else:
        pid = await db(ctx).create_feedback(update.effective_user.id,
                                            [(qq["text"], qq["options"]) for qq in questions])
        lines = "\n".join(f"{i}. {escape(qq['text'])} ({len(qq['options'])} risposte)"
                          for i, qq in enumerate(questions, 1))
        text = (f"✅ Feedback salvato.\n\nID feedback: <b>{pid}</b>\n\n{lines}\n\n"
                f"Nel gruppo lancia: <code>/consigli {pid}</code>\n"
                f"Risultati: <code>/risultati_feedback {pid}</code>")
    if edit:
        await edit(text, parse_mode=ParseMode.HTML)
    else:
        await reply(update, text)
    return ConversationHandler.END


async def fb_new_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data.pop("fb", None)
    await reply(update, "Creazione feedback annullata.")
    return ConversationHandler.END


def _deep_link(ctx: ContextTypes.DEFAULT_TYPE, payload: str) -> str:
    return f"https://t.me/{ctx.bot.username}?start={payload}"


async def cmd_consigli(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/consigli [ID]: nel gruppo pubblica l'invito con il bottone che apre le domande in privato."""
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await reply(update, "Questo comando va lanciato nel gruppo: <code>/consigli ID</code>")
        return
    if not is_admin(update, ctx):
        return
    d = db(ctx)
    pid = parse_session_arg(ctx)
    if pid is None and not ctx.args:
        pid = await d.latest_feedback()
    if not pid or not await d.feedback_exists(pid):
        await reply(update, "Uso: /consigli <i>id_feedback</i> (crealo in privato con /crea_feedback)")
        return
    try:
        await update.effective_message.delete()
    except TelegramError:
        pass
    caption = ("💬 <b>Dammi qualche feedback sul poll game!</b>\n\n"
               "Rispondi qui sotto 👇 Le domande arrivano in privato, bastano pochi click.")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🎯 Dai qualche consiglio sui sondaggi",
                                                     url=_deep_link(ctx, f"fb_{pid}"))]])
    try:
        await ctx.bot.send_photo(chat.id, images.feedback_image(cfg(ctx).cover_title), caption=caption,
                                 parse_mode=ParseMode.HTML, reply_markup=kb)
    except TelegramError as e:
        log.warning("immagine feedback non inviata: %s", e)
        await ctx.bot.send_message(chat.id, caption, parse_mode=ParseMode.HTML, reply_markup=kb)


# ---------------------------------------------------------------- suggerimenti

SUGGEST_START = "suggerimenti"  # deep link t.me/<bot>?start=suggerimenti
SUGGEST_BUTTON = "💡 Scrivi un suggerimento"  # testo del tasto proposto di default

async def start_suggestion(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Arrivo dal tasto nel gruppo (o /suggerimento): il prossimo messaggio è il suggerimento."""
    ctx.user_data["suggest"] = True
    await reply(update, "💡 <b>Scrivimi qui i tuoi suggerimenti</b> per migliorare il gruppo e i sondaggi.\n\n"
                        "Manda un messaggio di testo: lo leggerà l'admin.")


async def on_suggestion_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """In privato: salva il suggerimento e lo manda subito agli admin.
    Vale dopo il tasto/comando; per chi non è admin anche qualsiasi testo scritto al bot."""
    msg = update.effective_message
    if not msg or not msg.text:
        return False
    if not ctx.user_data.pop("suggest", False) and is_admin(update, ctx):
        return False
    text = msg.text.strip()[:3500]
    if not text:
        return False
    user = update.effective_user
    await register_user(ctx, user)
    await db(ctx).add_suggestion(user.id, text)
    full = " ".join(p for p in (user.first_name, user.last_name) if p)
    who = escape(f"{full} (@{user.username})" if full and user.username
                 else (f"@{user.username}" if user.username else full or str(user.id)))
    note = f"💡 <b>Nuovo suggerimento</b> da {who}\n\n{escape(text)}\n\n<i>Tutti: /suggerimenti</i>"
    for admin_id in cfg(ctx).admin_ids:
        try:
            await ctx.bot.send_message(admin_id, note, parse_mode=ParseMode.HTML)
        except TelegramError as e:  # l'admin non ha mai avviato il bot in privato
            log.warning("suggerimento non inoltrato a %s: %s", admin_id, e)
    await reply(update, "🙏 Grazie! Il tuo suggerimento è arrivato.\n\n"
                        "Se vuoi aggiungere altro, scrivi pure un altro messaggio.")
    return True


def _suggestions_messages(groups: list[tuple[str, list[tuple[datetime, str]]]], tz) -> list[str]:
    """Riepilogo in uno o più messaggi (max ~4000 caratteri), senza spezzare una persona se possibile."""
    n = sum(len(items) for _, items in groups)
    head = f"💡 <b>Suggerimenti ricevuti</b>: {n} da {len(groups)} " + ("persona" if len(groups) == 1 else "persone")
    blocks = []
    for name, items in groups:
        lines = [f"👤 <b>{escape(name)}</b>"]
        lines += [f"• <i>{when.astimezone(tz):%d/%m %H:%M}</i> – {escape(text)}" for when, text in items]
        blocks.append("\n".join(lines))
    out, cur = [], head
    for b in blocks:
        if len(cur) + len(b) + 2 > 4000:
            out.append(cur)
            cur = b[:4000]
        else:
            cur += "\n\n" + b
    out.append(cur)
    return out


async def cmd_suggestions(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/suggerimenti: l'admin in privato sceglie tra «Messaggio» (post per il gruppo con il tasto che apre
    il bot) e «Risposte» (suggerimenti ricevuti). Chi non è admin, in privato, scrive un suggerimento."""
    chat = update.effective_chat
    if chat.type != ChatType.PRIVATE:
        if is_admin(update, ctx):
            await reply(update, "Lancia /suggerimenti in privato con il bot.")
        return
    if not is_admin(update, ctx):
        await start_suggestion(update, ctx)
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✍️ Messaggio", callback_data="sg:msg"),
                                InlineKeyboardButton("📋 Risposte", callback_data="sg:list")]])
    await reply(update, "💡 <b>Suggerimenti</b>\n\n✍️ <b>Messaggio</b>: prepara il post per il gruppo con il tasto "
                        "che apre il bot\n📋 <b>Risposte</b>: i suggerimenti ricevuti", reply_markup=kb)


async def _send_suggestions_list(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    groups = await db(ctx).list_suggestions()
    if not groups:
        await ctx.bot.send_message(chat_id, "💡 Nessun suggerimento ricevuto per ora.")
        return
    for text in _suggestions_messages(groups, cfg(ctx).tz):
        await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)


def _suggest_post_kb(ctx: ContextTypes.DEFAULT_TYPE, button: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(button, url=_deep_link(ctx, SUGGEST_START))]])


async def _suggest_preview(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    post = ctx.user_data["sg_post"]
    post["step"] = "ready"
    await ctx.bot.send_message(chat_id, post["text"], parse_mode=ParseMode.HTML,
                               reply_markup=_suggest_post_kb(ctx, post["button"]))
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📣 Manda nel gruppo", callback_data="sg:go")],
                               [InlineKeyboardButton("✏️ Rifai", callback_data="sg:msg"),
                                InlineKeyboardButton("❌ Annulla", callback_data="sg:no")]])
    await ctx.bot.send_message(chat_id, "👆 Anteprima. La mando nel gruppo?", reply_markup=kb)


async def cb_suggestions(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    what = q.data.split(":")[1]
    chat_id = q.message.chat.id
    await q.answer()
    if what == "list":
        await _send_suggestions_list(ctx, chat_id)
    elif what == "msg":
        ctx.user_data["sg_post"] = {"step": "text"}
        await ctx.bot.send_message(chat_id, "✍️ Scrivimi il <b>testo del messaggio</b> per il gruppo "
                                            "(grassetto, corsivo ed emoji restano come li scrivi).",
                                   parse_mode=ParseMode.HTML,
                                   reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                       "❌ Annulla", callback_data="sg:no")]]))
    elif what == "btn":
        post = ctx.user_data.get("sg_post")
        if not post or post.get("step") != "button":
            return
        post["button"] = SUGGEST_BUTTON
        await _suggest_preview(ctx, chat_id)
    elif what == "go":
        post = ctx.user_data.get("sg_post")
        if not post or post.get("step") != "ready":
            await q.edit_message_text("Anteprima scaduta: rilancia /suggerimenti.")
            return
        group = await db(ctx).last_group_chat()
        if group is None:
            await q.edit_message_text("⚠️ Non conosco ancora il gruppo: lancia prima dei sondaggi lì.")
            return
        try:
            await ctx.bot.send_message(group, post["text"], parse_mode=ParseMode.HTML,
                                       reply_markup=_suggest_post_kb(ctx, post["button"]))
        except TelegramError as e:
            log.warning("messaggio suggerimenti non inviato al gruppo %s: %s", group, e)
            await q.edit_message_text("⚠️ Non sono riuscito a mandarlo nel gruppo." + send_error_hint(e))
            return
        ctx.user_data.pop("sg_post", None)
        await q.edit_message_text("📣 Mandato nel gruppo. Ogni suggerimento ti arriverà qui in privato.")
    else:
        ctx.user_data.pop("sg_post", None)
        await q.edit_message_text("Ok, non lo mando.")


async def _suggest_compose_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """Admin che sta preparando il messaggio per il gruppo: testo del post e poi del tasto."""
    post = ctx.user_data.get("sg_post")
    msg = update.effective_message
    if not post or post.get("step") not in ("text", "button") or not msg or not msg.text:
        return False
    if not is_admin(update, ctx):
        return False
    if post["step"] == "text":
        post["text"] = getattr(msg, "text_html", None) or escape(msg.text)
        post["step"] = "button"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"Usa «{SUGGEST_BUTTON}»", callback_data="sg:btn")]])
        await reply(update, "🔘 Ora scrivimi il <b>testo del bottone</b>, oppure tocca qui sotto.", reply_markup=kb)
        return True
    button = msg.text.strip()
    if not button or len(button) > 60:
        await reply(update, "Testo del bottone non valido (max 60 caratteri). Riprova.")
        return True
    post["button"] = button
    await _suggest_preview(ctx, update.effective_chat.id)
    return True

async def _fb_send_next(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, pool_id: int,
                        after: int = 0, redo: bool = False) -> None:
    """Manda la prossima domanda: in modalità redo quella dopo la posizione `after`,
    altrimenti la prima a cui l'utente non ha ancora risposto."""
    d = db(ctx)
    questions = await d.feedback_questions(pool_id)
    if redo:
        nxt = next((q for q in questions if q.position > after), None)
    else:
        done = await d.feedback_answered(pool_id, user_id)
        nxt = next((q for q in questions if q.id not in done), None)
    if nxt is None:
        await ctx.bot.send_message(chat_id, "🙏 Grazie! Le tue risposte sono state salvate.")
        return
    mode = "r" if redo else "n"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(o.text, callback_data=f"fba:{o.id}:{mode}")]
                               for o in nxt.options])
    await ctx.bot.send_message(chat_id, f"Domanda {nxt.position}/{len(questions)}\n\n<b>{escape(nxt.text)}</b>",
                               parse_mode=ParseMode.HTML, reply_markup=kb)


async def start_feedback(update: Update, ctx: ContextTypes.DEFAULT_TYPE, pool_id: int) -> None:
    """Arrivo dal bottone nel gruppo (/start fb_ID): parte il questionario in privato."""
    d = db(ctx)
    user = update.effective_user
    if not await d.feedback_exists(pool_id):
        await reply(update, "Questo feedback non esiste più.")
        return
    questions = await d.feedback_questions(pool_id)
    done = await d.feedback_answered(pool_id, user.id)
    if questions and all(q.id in done for q in questions):
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔁 Cambia le risposte", callback_data=f"fbr:{pool_id}")]])
        await reply(update, "Hai già risposto a tutte le domande, grazie! 🎯", reply_markup=kb)
        return
    n = len(questions)
    await reply(update, f"🎯 Grazie per il tuo aiuto! {'È una domanda' if n == 1 else f'Sono {n} domande'}: "
                        f"rispondi con i bottoni.")
    await _fb_send_next(ctx, update.effective_chat.id, user.id, pool_id)


async def cb_feedback_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    _, oid, mode = q.data.split(":")
    d = db(ctx)
    found = await d.feedback_option(int(oid))
    if not found:
        await q.answer("Questo feedback non esiste più.", show_alert=True)
        return
    qid, pool_id = found
    await q.answer()
    user = update.effective_user
    await register_user(ctx, user)
    await d.save_feedback_answer(qid, user.id, int(oid))
    questions = await d.feedback_questions(pool_id)
    this = next(x for x in questions if x.id == qid)
    chosen = next(o.text for o in this.options if o.id == int(oid))
    try:
        await q.edit_message_text(f"Domanda {this.position}/{len(questions)}\n\n<b>{escape(this.text)}</b>\n"
                                  f"✅ {escape(chosen)}", parse_mode=ParseMode.HTML)
    except BadRequest:  # stesso testo (doppio click): niente da cambiare
        pass
    await _fb_send_next(ctx, update.effective_chat.id, user.id, pool_id, after=this.position, redo=mode == "r")


async def cb_feedback_redo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    pool_id = int(q.data.split(":")[1])
    await q.edit_message_reply_markup(None)
    if not await db(ctx).feedback_exists(pool_id):
        await ctx.bot.send_message(update.effective_chat.id, "Questo feedback non esiste più.")
        return
    await _fb_send_next(ctx, update.effective_chat.id, update.effective_user.id, pool_id, redo=True)


def _votes(n: int) -> str:
    return f"{n} voto" if n == 1 else f"{n} voti"


async def cmd_feedback_results(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/risultati_feedback [ID] [N]: senza ID elenco, con ID percentuali, con N chi ha votato cosa."""
    if not _private_admin(update, ctx):
        return
    d = db(ctx)
    args = [a.lstrip("#") for a in ctx.args]
    if not args:
        pools = await d.list_feedbacks()
        if not pools:
            await reply(update, "Nessun feedback. Creane uno con /crea_feedback")
            return
        lines = [f"<b>#{pid}</b> – {nq} domande · {nu} persone hanno risposto · "
                 f"{created.astimezone(cfg(ctx).tz):%d/%m/%Y}" for pid, nq, nu, created in pools]
        await reply(update, "📋 <b>Feedback</b>\n\n" + "\n".join(lines)
                    + "\n\nDettaglio: <code>/risultati_feedback ID</code>")
        return
    if not all(a.isdigit() for a in args[:2]):
        await reply(update, "Uso: /risultati_feedback <i>id</i> [<i>numero domanda</i>]")
        return
    pid = int(args[0])
    if len(args) > 1:
        await send_feedback_detail(update, ctx, pid, int(args[1]))
        return
    if not await d.feedback_exists(pid):
        await reply(update, f"Il feedback #{pid} non esiste.")
        return
    questions = await d.feedback_questions(pid)
    counts = await d.feedback_counts(pid)
    people = await d.feedback_respondents(pid)
    out = [f"📊 <b>Feedback #{pid}</b> – {people} {'persona ha' if people == 1 else 'persone hanno'} risposto"]
    for q in questions:
        tot = sum(counts.get(o.id, 0) for o in q.options)
        link = f'<a href="{_deep_link(ctx, f"fbd_{pid}_{q.position}")}">🔎 dettaglio</a>'
        out.append(f"\n<b>{q.position}. {escape(q.text)}</b>  {link}")
        for o in q.options:
            n = counts.get(o.id, 0)
            p = round(n * 100 / tot) if tot else 0
            out.append(f"<code>{p:>3}%</code> · {_votes(n)} – {escape(o.text)}")
    await reply(update, "\n".join(out))


async def send_feedback_detail(update: Update, ctx: ContextTypes.DEFAULT_TYPE, pool_id: int, pos: int) -> None:
    d = db(ctx)
    questions = await d.feedback_questions(pool_id)
    q = next((x for x in questions if x.position == pos), None)
    if q is None:
        await reply(update, f"Il feedback #{pool_id} non ha una domanda {pos}." if questions
                    else f"Il feedback #{pool_id} non esiste.")
        return
    voters = await d.feedback_voters(q.id)
    tot = sum(len(v) for v in voters.values())
    out = [f"🔎 <b>Feedback #{pool_id} – domanda {q.position}</b>\n<b>{escape(q.text)}</b>"]
    for o in q.options:
        names = voters.get(o.id, [])
        p = round(len(names) * 100 / tot) if tot else 0
        out.append(f"\n<b>{escape(o.text)}</b> – {p}% · {_votes(len(names))}\n"
                   + (escape(", ".join(names)) if names else "–"))
    await reply(update, "\n".join(out))


# ---------------------------------------------------------------- quanti siamo (/quantisiamo, /stats_chisiamo)

ABOUT_START = "chisiamo"  # deep link t.me/<bot>?start=chisiamo
ABOUT_BUTTON = "🎯 Parlaci di te"
REGIONS = ["Abruzzo", "Basilicata", "Calabria", "Campania", "Emilia-Romagna", "Friuli-Venezia Giulia", "Lazio",
           "Liguria", "Lombardia", "Marche", "Molise", "Piemonte", "Puglia", "Sardegna", "Sicilia", "Toscana",
           "Trentino-Alto Adige", "Umbria", "Valle d'Aosta", "Veneto", "Estero"]
_REGION_SHORT = {"Friuli-Venezia Giulia": "Friuli V.G.", "Trentino-Alto Adige": "Trentino A.A.",
                 "Emilia-Romagna": "Emilia-Rom.", "Estero": "🌍 Estero"}
PLAY_OPTIONS = ["Soft", "Steel", "Soft + Steel", "Non gioco"]
AVG_BANDS = ["<35", "35-45", "45-55", "55-65", "65-75", "+75"]
# (campo nel DB, chiave callback, emoji, etichetta riepilogo, domanda, risposte, bottoni per riga)
ABOUT_QUESTIONS = [
    ("region", "r", "📍", "Regione", "📍 <b>Di che regione sei?</b>", REGIONS, 3),
    ("play", "p", "🎯", "Giochi a", "🎯 <b>Giochi a:</b>", PLAY_OPTIONS, 2),
    ("avg_band", "a", "📊", "AVG", "📊 <b>Qual è il tuo AVG?</b>", AVG_BANDS, 3),
]
ABOUT_CAPTION = ("🎯 <b>Quanti siamo?</b>\n\n"
                 "Rispondi a 3 domande veloci, ci vogliono 10 secondi 👇")


def _about_summary(ans: dict) -> str:
    lines = ["🎯 <b>QUANTI SIAMO?</b>", ""]
    for field, _, emoji, label, *_ in ABOUT_QUESTIONS:
        val = ans.get(field)
        lines.append(f"{emoji} {label}: <b>{escape(val)}</b> ✅" if val else f"{emoji} {label}: ⏳")
    return "\n".join(lines)


def _about_question_kb(i: int) -> InlineKeyboardMarkup:
    _, key, _, _, _, options, per_row = ABOUT_QUESTIONS[i]
    buttons = [InlineKeyboardButton(_REGION_SHORT.get(o, o), callback_data=f"cs:{key}:{j}")
               for j, o in enumerate(options)]
    return InlineKeyboardMarkup([buttons[k:k + per_row] for k in range(0, len(buttons), per_row)])


async def start_about(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Arrivo dal tasto nel gruppo (o /chisiamo): riepilogo e prima domanda, sempre dall'inizio
    così chi ha già risposto può cambiare le risposte."""
    user = update.effective_user
    await register_user(ctx, user)
    ans = await db(ctx).get_about(user.id)
    await reply(update, _about_summary(ans) + "\n\n" + ABOUT_QUESTIONS[0][4], reply_markup=_about_question_kb(0))


async def cb_about_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """cs:<r|p|a>:<indice>: salva la risposta, aggiorna il riepilogo e passa alla domanda dopo."""
    q = update.callback_query
    _, key, idx = q.data.split(":")
    i = next((n for n, qq in enumerate(ABOUT_QUESTIONS) if qq[1] == key), None)
    if i is None or not idx.isdigit() or int(idx) >= len(ABOUT_QUESTIONS[i][5]):
        await q.answer()
        return
    field, options = ABOUT_QUESTIONS[i][0], ABOUT_QUESTIONS[i][5]
    user = update.effective_user
    await register_user(ctx, user)
    await db(ctx).set_about(user.id, field, options[int(idx)])
    await q.answer("Salvato ✅")
    ans = await db(ctx).get_about(user.id)
    if i + 1 < len(ABOUT_QUESTIONS):
        text, kb = _about_summary(ans) + "\n\n" + ABOUT_QUESTIONS[i + 1][4], _about_question_kb(i + 1)
    else:
        text, kb = (_about_summary(ans) + "\n\n🙏 <b>Grazie!</b> ✅ Le tue risposte sono salvate.\n"
                    "Puoi cambiarle quando vuoi ritoccando il tasto nel gruppo (o con /chisiamo)."), None
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except TelegramError:  # messaggio troppo vecchio o identico: mandane uno nuovo
        await ctx.bot.send_message(update.effective_chat.id, text, parse_mode=ParseMode.HTML, reply_markup=kb)


def _about_post_kb(ctx: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(ABOUT_BUTTON, url=_deep_link(ctx, ABOUT_START))]])


async def _send_about_post(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    try:
        await ctx.bot.send_photo(chat_id, images.about_image(), caption=ABOUT_CAPTION,
                                 parse_mode=ParseMode.HTML, reply_markup=_about_post_kb(ctx))
    except TelegramError as e:
        log.warning("immagine quanti siamo non inviata: %s", e)
        await ctx.bot.send_message(chat_id, ABOUT_CAPTION, parse_mode=ParseMode.HTML,
                                   reply_markup=_about_post_kb(ctx))


async def cmd_about_post(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/quantisiamo: in privato (admin) anteprima del post + 📣 Manda nel gruppo; nel gruppo lo pubblica subito.
    Chi non è admin, in privato, risponde alle domande."""
    chat = update.effective_chat
    if chat.type != ChatType.PRIVATE:
        if not is_admin(update, ctx):
            return
        try:
            await update.effective_message.delete()
        except TelegramError:
            pass
        await _send_about_post(ctx, chat.id)
        return
    if not is_admin(update, ctx):
        await start_about(update, ctx)
        return
    await _send_about_post(ctx, chat.id)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📣 Manda nel gruppo", callback_data="qs:go"),
                                InlineKeyboardButton("❌ Annulla", callback_data="qs:no")]])
    await reply(update, "👆 Anteprima. La mando nel gruppo?", reply_markup=kb)


async def cb_about_post(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update, ctx):
        await q.answer("Solo admin", show_alert=True)
        return
    await q.answer()
    if q.data != "qs:go":
        await q.edit_message_text("Ok, non lo mando.")
        return
    group = await db(ctx).last_group_chat()
    if group is None:
        await q.edit_message_text("⚠️ Non conosco ancora il gruppo: lancia prima dei sondaggi lì.")
        return
    try:
        await _send_about_post(ctx, group)
    except TelegramError as e:
        log.warning("post quanti siamo non inviato al gruppo %s: %s", group, e)
        await q.edit_message_text("⚠️ Non sono riuscito a mandarlo nel gruppo." + send_error_hint(e))
        return
    await q.edit_message_text("📣 Mandato nel gruppo. Le percentuali con /stats_chisiamo.")


def _about_stats_text(total: int, stats: dict[str, list[tuple[str, int]]]) -> str:
    out = [f"📊 <b>CHI SIAMO</b>, {total} " + ("risposta" if total == 1 else "risposte")]
    for field, _, emoji, label, *_ in ABOUT_QUESTIONS:
        rows = stats.get(field) or []
        n = sum(c for _, c in rows)
        out.append(f"\n{emoji} <b>{label}</b>")
        if not rows:
            out.append("–")
        for value, c in rows:
            out.append(f"{escape(value)} {round(c * 100 / n)}% ({c})")
    return "\n".join(out)


async def cmd_about_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/stats_chisiamo (admin, in privato): percentuali delle risposte di /quantisiamo."""
    if not is_admin(update, ctx):
        return
    if update.effective_chat.type != ChatType.PRIVATE:
        await reply(update, "Lancia /stats_chisiamo in privato con il bot.")
        return
    total, stats = await db(ctx).about_stats()
    if not total:
        await reply(update, "📊 Nessuna risposta a «Quanti siamo?» per ora. Pubblica il post con /quantisiamo.")
        return
    await reply(update, _about_stats_text(total, stats))


# ---------------------------------------------------------------- Pick your Premier League

PYP_BOARD = "pyp:board"    # "chat_id:message_id" del messaggio con i voti, nel topic
PYP_CLOSED = "pyp:closed"  # presente = scelte chiuse
PYP_DEBOUNCE = 3           # secondi: tante scelte di fila = un solo aggiornamento del messaggio nel topic


def _premier_kb(ctx: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(premier.BUTTON, url=_deep_link(ctx, premier.START))]])


async def _premier_board(ctx: ContextTypes.DEFAULT_TYPE) -> str:
    d = db(ctx)
    voters, counts = await d.premier_counts()
    return premier.board_text(voters, counts, closed=bool(await d.get_setting(PYP_CLOSED)))


async def _premier_refresh(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Aggiorna il messaggio con i voti nel topic (se è stato pubblicato)."""
    where = await db(ctx).get_setting(PYP_BOARD)
    if not where:
        return
    chat_id, _, msg_id = where.partition(":")
    try:
        await ctx.bot.edit_message_text(await _premier_board(ctx), chat_id=int(chat_id), message_id=int(msg_id),
                                        parse_mode=ParseMode.HTML, reply_markup=_premier_kb(ctx))
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("messaggio Pick your Premier League non aggiornato: %s", e)
    except TelegramError as e:
        log.warning("messaggio Pick your Premier League non aggiornato: %s", e)


async def _premier_refresh_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _premier_refresh(ctx)


async def _premier_refresh_soon(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Telegram limita le modifiche ai messaggi nei gruppi: le scelte fatte entro pochi secondi diventano
    un solo aggiornamento. Senza job queue (test) aggiorna subito."""
    jq = getattr(ctx, "job_queue", None)
    if jq is None:
        await _premier_refresh(ctx)
        return
    if not jq.get_jobs_by_name("pyp_board"):
        jq.run_once(_premier_refresh_job, PYP_DEBOUNCE, name="pyp_board")


async def start_premier(update: Update, ctx: ContextTypes.DEFAULT_TYPE, sort: str = "a") -> None:
    """In privato: elenco dei giocatori a tasti, con le scelte già fatte."""
    user = update.effective_user
    await register_user(ctx, user)
    picks = await db(ctx).premier_picks(user.id)
    closed = bool(await db(ctx).get_setting(PYP_CLOSED))
    await reply(update, premier.picker_text(picks, closed), reply_markup=premier.picker_kb(picks, sort))


async def cmd_premier(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/pick_premier (admin) nel gruppo, dentro il topic: pubblica l'immagine con il tasto e sotto il messaggio
    con i voti, che si aggiorna da solo. /pick_premier chiudi | apri: blocca o riapre le scelte.
    In privato: chi non è admin fa le sue scelte; l'admin vede l'anteprima."""
    chat = update.effective_chat
    admin = is_admin(update, ctx)
    arg = ctx.args[0].lower() if ctx.args else ""
    if admin and arg in ("chiudi", "apri"):
        if arg == "chiudi":
            await db(ctx).set_setting(PYP_CLOSED, "1")
        else:
            await db(ctx).delete_setting(PYP_CLOSED)
        await _premier_refresh(ctx)
        text = ("🔒 Scelte di Pick your Premier League <b>chiuse</b>: nessuno può più cambiarle."
                if arg == "chiudi" else "🔓 Scelte di Pick your Premier League <b>riaperte</b>.")
        if chat.type != ChatType.PRIVATE:
            try:
                await update.effective_message.delete()
            except TelegramError:
                pass
            try:
                await ctx.bot.send_message(update.effective_user.id, text, parse_mode=ParseMode.HTML)
            except (Forbidden, BadRequest):
                await ctx.bot.send_message(chat.id, text, parse_mode=ParseMode.HTML, **here_kw(update))
        else:
            await reply(update, text)
        return
    if chat.type == ChatType.PRIVATE:
        if not admin:
            await start_premier(update, ctx)
            return
        await ctx.bot.send_photo(chat.id, images.premier_image(), caption=premier.CAPTION,
                                 parse_mode=ParseMode.HTML, reply_markup=_premier_kb(ctx))
        await reply(update, await _premier_board(ctx), reply_markup=_premier_kb(ctx))
        await reply(update, "👆 Anteprima. Per pubblicarlo scrivi /pick_premier nel gruppo, <b>dentro il topic</b> "
                            "«Pick your Premier League»: lì metto l'immagine e sotto il messaggio con i voti, "
                            "che si aggiorna da solo.\n"
                            "<code>/pick_premier chiudi</code> blocca le scelte, <code>/pick_premier apri</code> "
                            "le riapre.")
        return
    if not admin:
        return
    try:
        await update.effective_message.delete()
    except TelegramError:
        pass
    kw = here_kw(update)
    try:
        await ctx.bot.send_photo(chat.id, images.premier_image(), caption=premier.CAPTION,
                                 parse_mode=ParseMode.HTML, reply_markup=_premier_kb(ctx), **kw)
        board = await ctx.bot.send_message(chat.id, await _premier_board(ctx), parse_mode=ParseMode.HTML,
                                           reply_markup=_premier_kb(ctx), **kw)
    except TelegramError as e:
        log.warning("Pick your Premier League non pubblicato: %s", e)
        try:
            await ctx.bot.send_message(update.effective_user.id, "⚠️ Non sono riuscito a pubblicare Pick your "
                                       "Premier League." + send_error_hint(e), parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
        return
    await db(ctx).set_setting(PYP_BOARD, f"{chat.id}:{board.message_id}")
    try:
        await ctx.bot.send_message(update.effective_user.id,
                                   "✅ Pick your Premier League pubblicato. Il messaggio con i voti si aggiorna da "
                                   "solo a ogni scelta (al massimo ogni pochi secondi).", parse_mode=ParseMode.HTML)
    except TelegramError:
        pass


async def cb_premier(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """pyp:t:<giocatore>:<ordine> sceglie/toglie; pyp:o:<r|a> cambia ordine."""
    q = update.callback_query
    parts = q.data.split(":")
    user = update.effective_user
    d = db(ctx)
    if parts[1] == "o" and len(parts) == 3:
        await q.answer()
        picks = await d.premier_picks(user.id)
        closed = bool(await d.get_setting(PYP_CLOSED))
        try:
            await q.edit_message_text(premier.picker_text(picks, closed), parse_mode=ParseMode.HTML,
                                      reply_markup=premier.picker_kb(picks, parts[2]))
        except BadRequest:  # già in quell'ordine
            pass
        return
    if parts[1] != "t" or len(parts) != 4 or parts[2] not in {k[:40] for k in premier.KEYS}:
        await q.answer()
        return
    if await d.get_setting(PYP_CLOSED):
        await q.answer("🔒 Le scelte sono chiuse: non si possono più cambiare.", show_alert=True)
        return
    name = next(n for k, n in premier.KEYS.items() if k[:40] == parts[2])
    await register_user(ctx, user)
    done, picks = await d.toggle_premier_pick(user.id, name, premier.MAX_PICKS)
    if not done:
        await q.answer(f"Hai già scelto {premier.MAX_PICKS} giocatori! Togline uno per sceglierne un altro.",
                       show_alert=True)
        return
    await q.answer(("✅ " if name in picks else "❌ Tolto: ") + name + f" ({len(picks)}/{premier.MAX_PICKS})")
    try:
        await q.edit_message_text(premier.picker_text(picks), parse_mode=ParseMode.HTML,
                                  reply_markup=premier.picker_kb(picks, parts[3]))
    except TelegramError:
        pass
    await _premier_refresh_soon(ctx)


# ---------------------------------------------------------------- registro membri

async def on_group_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if msg is None:
        return
    await register_user(ctx, update.effective_user, update.effective_chat.id)
    for u in msg.new_chat_members or []:
        await register_user(ctx, u, update.effective_chat.id, "member")
    if msg.left_chat_member:
        await register_user(ctx, msg.left_chat_member, update.effective_chat.id, "left")


async def on_chat_member(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cm = update.chat_member
    status = cm.new_chat_member.status
    st = "left" if status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED) else "member"
    await register_user(ctx, cm.new_chat_member.user, cm.chat.id, st)


async def cmd_members(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Quanti utenti del gruppo il bot conosce (e quanti ne dichiara Telegram)."""
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE or not is_admin(update, ctx):
        return
    known = await db(ctx).count_members(chat.id)
    try:
        total = await ctx.bot.get_chat_member_count(chat.id)
        # Gli admin si possono leggere tutti: li registriamo subito.
        for a in await ctx.bot.get_chat_administrators(chat.id):
            await register_user(ctx, a.user, chat.id, "member")
        known = await db(ctx).count_members(chat.id)
    except TelegramError:
        total = "?"
    await reply(update, f"👥 Utenti conosciuti dal bot: {known} su {total} membri.\n"
                        "Gli altri vengono registrati automaticamente appena votano o scrivono.")


# ---------------------------------------------------------------- errori

async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Errore gestendo un update", exc_info=ctx.error)


# ---------------------------------------------------------------- registrazione

# ---------------------------------------------------------------- live score nel gruppo
# /start_poll legge i punteggi PDC ogni live.INTERVAL secondi; a ogni set vinto salva l'eventuale
# risultato finale, aspetta live.SEND_DELAY secondi e scrive nel topic generale.
# Il giro a vuoto non usa mai il database (che deve poter andare in pausa): lo stato sta in bot_data. Nel DB si
# salvano solo i risultati delle partite finite e che è acceso, per ripartire da solo dopo un riavvio del bot.

LIVE_KEY = "live_poll"  # bot_settings: "<chat del gruppo>:<admin da avvisare>"
LIVE_JOB = "live_poll"


async def _live_names(ctx: ContextTypes.DEFAULT_TYPE, matches: list[live.LiveMatch]) -> live.Names:
    """Nomi e bandiere, scaricati solo se manca una delle partite; senza calendario restano i nomi della fonte live."""
    names = ctx.application.bot_data.setdefault("live_names", {})
    if any(m.id not in names for m in matches):
        try:
            names.update(await live.fetch_names())
        except pdcapi.FetchError:
            pass
    return names


LIVE_SAVE_WINDOW = timedelta(hours=36)  # giornate in cui cercare la partita appena finita


LIVE_EXTRAS_WAIT = timedelta(minutes=15)  # oltre, le statistiche si leggono a mano con /leggi_risultati


async def _live_games(ctx: ContextTypes.DEFAULT_TYPE, fixture: pdcapi.Fixture) -> list[tuple]:
    """La partita PDC nelle giornate lanciate di questi giorni: [(giornata, partita, risultato, ordine invertito)]."""
    d, now, out = db(ctx), now_utc(), []
    for s in await d.list_sessions(30, by_start=True):
        if not s.launched_at or not now - LIVE_SAVE_WINDOW <= s.starts_at <= now:
            continue
        games = {g.id: g for g in await d.get_matches(s.id) if not g.options}
        for mid, (_, found, swapped) in pdcapi.match_fixtures(list(games.values()), [fixture]).items():
            out.append((s, games[mid], found, swapped))
    return out


async def _open_extras(ctx: ContextTypes.DEFAULT_TYPE, s: Session, game: Match) -> list[Match]:
    """Domande extra della partita ancora senza risposta."""
    return [x for x in await db(ctx).get_matches(s.id) if x.is_extra and x.parent_id == game.id and x.winner is None]


async def _live_session_done(ctx: ContextTypes.DEFAULT_TYPE, s: Session, admin: int) -> None:
    if not _missing_any(await db(ctx).get_matches(s.id)):
        await _ask_next(ctx, admin, s.id, "m", 0)  # giornata completa: riepilogo e 📣 Pubblica


async def _save_live_result(ctx: ContextTypes.DEFAULT_TYPE, fixture: pdcapi.Fixture, admin: int) -> bool:
    """Partita finita: salva vincitore e set come /risultati_giornata e avvisa l'admin in privato.

    Un risultato già inserito non si tocca. Ritorna True se restano domande extra da salvare (_save_live_extras)."""
    games = await _live_games(ctx, fixture)
    if not games:
        await ctx.bot.send_message(admin, f"⚠️ {escape(fixture.line)}: partita finita, ma non la trovo nelle "
                                          "giornate lanciate, quindi non ho salvato il risultato.",
                                   parse_mode=ParseMode.HTML)
        return False
    waiting = False
    for s, game, found, _ in games:
        extras = bool(await _open_extras(ctx, s, game))
        waiting = waiting or extras
        if game.winner is None:
            await db(ctx).set_winner(game.id, found.winner, found.score1, found.score2)
            await ctx.bot.send_message(
                admin, f"💾 Risultato salvato in <b>#{s.id} {escape(s.name)}</b>\n{_found_text(game, found)}"
                       + ("\n\n⏳ Le domande extra le salvo tra un paio di minuti, con le statistiche definitive."
                          if extras else ""), parse_mode=ParseMode.HTML)
            await _live_session_done(ctx, s, admin)
    return waiting


async def _save_live_extras(ctx: ContextTypes.DEFAULT_TYPE, fixture: pdcapi.Fixture, stats: pdcapi.Stats,
                            admin: int) -> None:
    """Statistiche definitive: salva le risposte delle domande extra (quelle già inserite non si toccano)."""
    for s, game, _, swapped in await _live_games(ctx, fixture):
        lines, saved = [], False
        for x in await _open_extras(ctx, s, game):
            answer = pdcapi.extra_answer(x.kind, stats, swapped, len(x.options or []) > 2)
            if answer is not None:
                await db(ctx).set_winner(x.id, answer)
                saved = True
            lines.append(_pdc_extra_line(x, answer, stats).strip() + _pdc_stats_hint(x.kind, stats, swapped))
        if not lines:
            continue
        head = "💾 Extra salvate" if saved else "⚠️ Extra da decidere"
        await ctx.bot.send_message(admin, f"{head} in <b>#{s.id} {escape(s.name)}</b>\n{escape(game.label())}\n"
                                   + "\n".join(lines), parse_mode=ParseMode.HTML)
        if saved:
            await _live_session_done(ctx, s, admin)


async def _live_warn(ctx: ContextTypes.DEFAULT_TYPE, admin: int, text: str) -> None:
    try:
        await ctx.bot.send_message(admin, text, parse_mode=ParseMode.HTML)
    except TelegramError:
        pass


async def _live_extras(ctx: ContextTypes.DEFAULT_TYPE, matches: list[live.LiveMatch], admin: int) -> None:
    """Partite finite in attesa delle extra: si salvano quando la PDC ha chiuso la partita e le statistiche sono
    uguali in due letture di fila (subito dopo l'ultimo leg potrebbero mancare gli ultimi tiri)."""
    waiting = ctx.application.bot_data.setdefault("live_extras", {})  # ID partita -> [Fixture, statistiche, scadenza]
    for m in matches:
        if m.id not in waiting:
            continue
        fixture, last, until = waiting[m.id]
        now_stats = None if m.playing else m.stats
        if now_stats is not None and now_stats == last:
            del waiting[m.id]
            try:
                await _save_live_extras(ctx, fixture, now_stats, admin)
            except Exception:
                log.exception("live score %s: salvataggio delle extra", m.id)
                await _live_warn(ctx, admin, "⚠️ Live score: problema nel salvare le domande extra, "
                                             "controlla con /leggi_risultati")
        elif now_utc() > until:
            del waiting[m.id]
            await _live_warn(ctx, admin, f"⚠️ {escape(fixture.line)}: statistiche PDC non definitive, le domande "
                                         "extra non sono salvate. Riprova più tardi con /leggi_risultati")
        else:
            waiting[m.id][1] = now_stats


async def live_tick(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    group, admin = ctx.job.data
    data = ctx.application.bot_data
    try:
        matches = await live.fetch_live()
    except pdcapi.FetchError:  # già nel log: si riprova al prossimo giro
        return
    seen = data.get("live_seen")
    if seen is None:  # prima lettura: i set già giocati non si annunciano
        data["live_seen"] = {m.id: m.sets for m in matches}
        return
    await _live_extras(ctx, matches, admin)
    news = live.new_sets(seen, matches)
    if not news:
        return
    names = await _live_names(ctx, news)
    saved = data.setdefault("live_saved", set())  # se l'invio nel gruppo si ripete, il risultato no
    for m in news:
        if live.winner(m, names) and m.id not in saved:
            saved.add(m.id)
            try:
                who = live.info(m, names)
                fixture = pdcapi.Fixture(m.id, who.home, who.away, *m.sets)
                if await _save_live_result(ctx, fixture, admin):
                    data.setdefault("live_extras", {})[m.id] = [fixture, None if m.playing else m.stats,
                                                                now_utc() + LIVE_EXTRAS_WAIT]
            except Exception:  # il messaggio nel gruppo esce comunque
                log.exception("live score %s: salvataggio del risultato", m.id)
                await _live_warn(ctx, admin, "⚠️ Live score: problema nel salvare un risultato, "
                                             "controlla con /leggi_risultati")
    await asyncio.sleep(live.SEND_DELAY)  # una sola attesa anche con più partite: il giro resta sotto il minuto
    for m in news:
        if ctx.job.removed:  # /stop_poll arrivato nel frattempo
            return
        try:
            await ctx.bot.send_message(group, live.message(m, names), parse_mode=ParseMode.HTML)
        except TimedOut:  # di solito Telegram l'ha pubblicato lo stesso: riprovare farebbe un doppione
            log.warning("live score %s: timeout di Telegram", m.id)
        except TelegramError as e:  # non segnato come visto: si riprova al prossimo giro
            log.warning("live score %s non inviato: %s", m.id, e)
            if not data.get("live_error_told"):
                data["live_error_told"] = True
                try:
                    await ctx.bot.send_message(admin, "⚠️ Live score non inviato nel gruppo, continuo a riprovare."
                                               + escape(send_error_hint(e)), parse_mode=ParseMode.HTML)
                except TelegramError:
                    pass
            continue
        data["live_error_told"] = False
        seen[m.id] = m.sets


def _stop_live_jobs(app: Application) -> bool:
    jobs = app.job_queue.get_jobs_by_name(LIVE_JOB)
    for j in jobs:
        j.schedule_removal()
    return bool(jobs)


def _start_live_job(app: Application, group: int, admin: int, seen: dict | None) -> None:
    _stop_live_jobs(app)
    app.bot_data["live_seen"] = seen
    app.bot_data["live_error_told"] = False
    app.job_queue.run_repeating(live_tick, interval=live.INTERVAL, first=live.INTERVAL if seen is not None else 1,
                                name=LIVE_JOB, data=(group, admin))


async def resume_live(app: Application) -> None:
    """All'avvio del bot: riaccende il live score se era acceso."""
    value = await app.bot_data["db"].get_setting(LIVE_KEY)
    if value:
        group, _, admin = value.partition(":")
        _start_live_job(app, int(group), int(admin), None)


async def _live_reply(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """Risposta all'admin: in privato; se il comando è nel gruppo lo cancella e scrive in privato."""
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await reply(update, text)
        return
    try:
        await update.effective_message.delete()
    except TelegramError:
        pass
    try:
        await ctx.bot.send_message(update.effective_user.id, text, parse_mode=ParseMode.HTML)
    except (Forbidden, BadRequest):  # admin anonimo o chat privata mai aperta col bot
        await ctx.bot.send_message(chat.id, text, parse_mode=ParseMode.HTML, **here_kw(update))


async def cmd_start_poll(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/start_poll (admin): da ora a ogni set vinto il bot scrive il punteggio nel topic generale del gruppo."""
    if not is_admin(update, ctx):
        return
    chat = update.effective_chat
    group = await db(ctx).last_group_chat() if chat.type == ChatType.PRIVATE else chat.id
    if group is None:
        await _live_reply(update, ctx, "Nessun gruppo conosciuto: scrivi <code>/start_poll</code> nel gruppo.")
        return
    try:
        matches = await live.fetch_live()
    except pdcapi.FetchError:
        await _live_reply(update, ctx, "⚠️ I punteggi live PDC non rispondono: live score non avviato, "
                                       "riprova tra poco.")
        return
    admin = update.effective_user.id
    await db(ctx).set_setting(LIVE_KEY, f"{group}:{admin}")
    _start_live_job(ctx.application, group, admin, {m.id: m.sets for m in matches})
    playing = [m for m in matches if m.playing]
    names = await _live_names(ctx, playing)
    now = "\n".join(live.line(m, names) for m in playing) or "nessuna partita"
    await _live_reply(update, ctx, f"🟢 <b>Live score acceso</b>: leggo i punteggi ogni {live.INTERVAL} secondi e a "
                                   f"ogni set scrivo nella chat generale del gruppo.\n\nIn corso adesso:\n{now}\n\n"
                                   "Per spegnerlo: /stop_poll")


async def cmd_stop_poll(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/stop_poll (admin): spegne il live score."""
    if not is_admin(update, ctx):
        return
    was_on = _stop_live_jobs(ctx.application)
    ctx.application.bot_data.pop("live_extras", None)
    await db(ctx).delete_setting(LIVE_KEY)
    await _live_reply(update, ctx, "🔴 <b>Live score spento</b>." if was_on else "Il live score era già spento.")


def setup(app: Application) -> None:
    private = filters.ChatType.PRIVATE
    # Il bottone "Salva" è nell'ultimo messaggio della conversazione: per_message non serve.
    warnings.filterwarnings("ignore", message="If 'per_message=False'", category=PTBUserWarning)
    conv = ConversationHandler(
        entry_points=[CommandHandler(["crea_giornata", "crea_sessione"], new_session_start, filters=private),
                      CallbackQueryHandler(new_session_from_shots, pattern=r"^shot:new$")],
        states={
            ASK_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, new_session_name)],
            ASK_MATCHES: [MessageHandler(filters.TEXT & ~filters.COMMAND, new_session_matches),
                          MessageHandler(filters.PHOTO | filters.Document.IMAGE, new_session_photo),
                          CallbackQueryHandler(new_session_draft_cb, pattern=r"^nd:")],
            ASK_START: [MessageHandler(filters.TEXT & ~filters.COMMAND, new_session_time),
                        CallbackQueryHandler(new_session_time_cb, pattern=r"^nt:")],
            ASK_CONFIRM: [CallbackQueryHandler(new_session_confirm, pattern=r"^new:")],
        },
        fallbacks=[CommandHandler("annulla", new_session_cancel)],
        conversation_timeout=timedelta(minutes=30),
    )
    app.add_handler(conv)
    fb_conv = ConversationHandler(
        entry_points=[CommandHandler("crea_feedback", fb_new_start, filters=private)],
        states={
            FB_QUESTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, fb_new_question),
                          CallbackQueryHandler(fb_new_button, pattern=r"^fbw:stop")],
            FB_OPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, fb_new_option)],
            # se invece di premere un bottone scrive un'altra risposta, la aggiungiamo
            FB_MORE: [MessageHandler(filters.TEXT & ~filters.COMMAND, fb_new_option),
                      CallbackQueryHandler(fb_new_button, pattern=r"^fbw:(add|endq)")],
        },
        fallbacks=[CommandHandler("annulla", fb_new_cancel)],
        conversation_timeout=timedelta(minutes=30),
    )
    app.add_handler(fb_conv)
    br_conv = ConversationHandler(
        entry_points=[CommandHandler("tabellone_imposta", bracket_set_start, filters=private)],
        states={BR_DRAW: [MessageHandler(filters.TEXT & ~filters.COMMAND, bracket_set_text)]},
        fallbacks=[CommandHandler("annulla", bracket_set_cancel)],
        conversation_timeout=timedelta(minutes=30),
    )
    app.add_handler(br_conv)
    app.add_handler(CommandHandler("tabellone", cmd_bracket))
    app.add_handler(CallbackQueryHandler(cb_bracket_to_group, pattern=r"^tbg:"))
    app.add_handler(CallbackQueryHandler(cb_matches_bracket, pattern=r"^ptb:"))
    app.add_handler(CallbackQueryHandler(cb_matches_bracket_mail, pattern=r"^pml:"))
    app.add_handler(CommandHandler("aggiungi_mail", cmd_add_mail))
    app.add_handler(CallbackQueryHandler(cb_mail_list, pattern=r"^mla:"))
    app.add_handler(CommandHandler("consigli", cmd_consigli))
    app.add_handler(CommandHandler("suggerimenti", cmd_suggestions))
    app.add_handler(CommandHandler("suggerimento", start_suggestion, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(cb_suggestions, pattern=r"^sg:"))
    app.add_handler(CommandHandler("risultati_feedback", cmd_feedback_results))
    app.add_handler(CallbackQueryHandler(cb_feedback_answer, pattern=r"^fba:"))
    app.add_handler(CallbackQueryHandler(cb_feedback_redo, pattern=r"^fbr:"))
    app.add_handler(CommandHandler(["start", "help", "aiuto"], cmd_start))
    app.add_handler(CallbackQueryHandler(cb_help, pattern=r"^hp:"))
    app.add_handler(CommandHandler("mio_id", cmd_my_id))
    app.add_handler(CommandHandler("ping", cmd_ping))
    app.add_handler(CommandHandler("version", cmd_version))
    app.add_handler(CallbackQueryHandler(cb_ping, pattern=r"^ping:pong$"))
    app.add_handler(CommandHandler("tema", cmd_theme))
    app.add_handler(CommandHandler("profile_pics", cmd_profile_pics, filters=private))
    app.add_handler(CallbackQueryHandler(cb_profile_pics, pattern=r"^pp:[lsx]:"))
    app.add_handler(CommandHandler("scarica_foto", cmd_download_pics, filters=private))
    app.add_handler(CommandHandler(["impostazioni", "settings"], cmd_settings))
    app.add_handler(CallbackQueryHandler(cb_settings, pattern=r"^(tag|ntf):(on|off)$"))
    app.add_handler(CommandHandler("notifica", cmd_notify))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("miei_voti", cmd_my_votes))
    app.add_handler(CallbackQueryHandler(cb_my_votes, pattern=r"^mv:"))
    app.add_handler(CommandHandler(["giornate", "sessioni"], cmd_sessions))
    app.add_handler(CallbackQueryHandler(cb_session_hide, pattern=r"^gv:\d+$"))
    app.add_handler(CallbackQueryHandler(cb_session_phase, pattern=r"^gf:"))
    app.add_handler(CommandHandler("partite", cmd_matches))
    app.add_handler(CommandHandler(["delete_session", "elimina_giornata", "elimina_sessione"], cmd_delete_session))
    app.add_handler(CommandHandler("delete_event", cmd_delete_event))
    app.add_handler(CommandHandler("delete_match", cmd_delete_match))
    app.add_handler(CommandHandler("modifica_partita", cmd_edit_match))
    app.add_handler(CallbackQueryHandler(cb_edit_match, pattern=r"^mp:\d+:(yes|no)$"))
    app.add_handler(CommandHandler("escludi_partita", cmd_exclude_match))
    app.add_handler(CallbackQueryHandler(cb_exclude_match, pattern=r"^esc:\d+$"))
    app.add_handler(CommandHandler("aggiungi_voto", cmd_add_vote))
    app.add_handler(CallbackQueryHandler(cb_add_vote, pattern=r"^av:-?\d+(:|$)"))
    app.add_handler(CommandHandler("lancia_sondaggi", cmd_launch))
    app.add_handler(CommandHandler("muta", cmd_mute))
    app.add_handler(CommandHandler("smuta", cmd_unmute))
    app.add_handler(CommandHandler("topic_sondaggi", cmd_poll_topic))
    app.add_handler(CommandHandler("topic_partite", cmd_matches_topic))
    app.add_handler(CommandHandler("topic_ranking", cmd_ranking_topic))
    app.add_handler(CommandHandler("topic_ranking_wdc", cmd_wdc_topic))
    app.add_handler(CommandHandler("membri", cmd_members))
    app.add_handler(CommandHandler(["risultati_giornata", "risultati_sessione"], cmd_results))
    app.add_handler(CommandHandler("risultato_partita", cmd_match_result))
    app.add_handler(CommandHandler(["ranking", "ranking_txt"], cmd_ranking))
    app.add_handler(CommandHandler(["ranking_giornata", "ranking_giornata_txt", "ranking_sessione", "ranking_sessione_txt"],
                                   cmd_ranking_session))
    app.add_handler(CommandHandler(["ranking_evento", "ranking_evento_txt"], cmd_ranking_event))
    app.add_handler(CommandHandler("classifica_finale", cmd_final_ranking))
    app.add_handler(CommandHandler("start_event", cmd_start_event))
    app.add_handler(CommandHandler("end_event", cmd_end_event))
    app.add_handler(CommandHandler("eventi", cmd_events))
    app.add_handler(CommandHandler("regole_evento", cmd_event_rules))
    app.add_handler(CommandHandler("fase", cmd_phase))
    app.add_handler(CommandHandler("extra", cmd_extras))
    app.add_handler(CallbackQueryHandler(cb_extras, pattern=r"^ex:"))
    app.add_handler(CommandHandler("giornata_fase", cmd_session_phase))
    app.add_handler(CommandHandler(["ranking_fase", "ranking_fase_txt"], cmd_ranking_phase))
    app.add_handler(CommandHandler("nine_dart", cmd_nine_dart))
    app.add_handler(CommandHandler(["giornata_evento", "sessione_evento"], cmd_session_event))
    app.add_handler(CommandHandler(["orario_giornata", "orario_sessione"], cmd_session_time))
    app.add_handler(CommandHandler("chiudi_sondaggi", cmd_close_polls))
    app.add_handler(CommandHandler("aggiungi_winner", cmd_add_winner))
    app.add_handler(CallbackQueryHandler(cb_result, pattern=r"^r:"))
    app.add_handler(CallbackQueryHandler(cb_points, pattern=r"^p[wl]:"))
    app.add_handler(CommandHandler("giornate_pdc", cmd_pdc_days, filters=private))
    app.add_handler(CallbackQueryHandler(cb_pdc_days, pattern=r"^gp:"))
    app.add_handler(CommandHandler("cerca_risultati", cmd_search_results))
    app.add_handler(CommandHandler("leggi_risultati", cmd_pdc_results))
    app.add_handler(CommandHandler("start_poll", cmd_start_poll))
    app.add_handler(CommandHandler("stop_poll", cmd_stop_poll))
    app.add_handler(CallbackQueryHandler(cb_pdc_results_answer, pattern=r"^pd(ok|no):"))
    app.add_handler(CallbackQueryHandler(cb_lookup_match, pattern=r"^lr:"))
    app.add_handler(CallbackQueryHandler(cb_lookup_match_answer, pattern=r"^l(ok|no):"))
    app.add_handler(CallbackQueryHandler(cb_lookup_session_answer, pattern=r"^ls(ok|no):"))
    app.add_handler(CallbackQueryHandler(cb_paste_answer, pattern=r"^lp(ok|no)$"))
    app.add_handler(CallbackQueryHandler(cb_fix, pattern=r"^fx:"))
    app.add_handler(CallbackQueryHandler(cb_publish, pattern=r"^pub:"))
    app.add_handler(CallbackQueryHandler(cb_ranking, pattern=r"^rk:"))
    app.add_handler(CallbackQueryHandler(cb_final_ranking, pattern=r"^fin:"))
    app.add_handler(CallbackQueryHandler(cb_matches_to_group, pattern=r"^ptg:"))
    app.add_handler(CallbackQueryHandler(cb_delete, pattern=r"^del[xsem]"))
    app.add_handler(CommandHandler("pick_premier", cmd_premier))
    app.add_handler(CallbackQueryHandler(cb_premier, pattern=r"^pyp:"))
    app.add_handler(CommandHandler("quantisiamo", cmd_about_post))
    app.add_handler(CommandHandler("chisiamo", start_about, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("stats_chisiamo", cmd_about_stats))
    app.add_handler(CallbackQueryHandler(cb_about_answer, pattern=r"^cs:"))
    app.add_handler(CallbackQueryHandler(cb_about_post, pattern=r"^qs:"))
    app.add_handler(PollAnswerHandler(on_poll_answer))
    app.add_handler(ChatMemberHandler(on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    # gruppo separato: registra chi scrive anche quando un comando ha già gestito il messaggio
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, on_score_text))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & (filters.PHOTO | filters.Document.IMAGE), on_photo))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, on_group_message), group=1)
    app.add_error_handler(on_error)
    app.job_queue.run_repeating(close_due_polls, interval=30, first=5, name="close_due_polls")
    app.job_queue.run_repeating(keep_awake, interval=KEEP_AWAKE_EVERY, first=60, name="keep_awake")


BOT_COMMANDS_PRIVATE = [
    ("help", "Tutti i comandi, divisi per gruppi"),
    ("start_event", "Apri un evento: /start_event nome"),
    ("end_event", "Chiudi l'evento in corso"),
    ("eventi", "Elenco eventi"),
    ("extra", "Domande extra di una giornata: /extra id"),
    ("fase", "Apri una fase: /fase 1° turno (senza nome: elenco)"),
    ("giornata_fase", "Sposta giornata di fase: /giornata_fase id"),
    ("tema", "Colori immagini: /tema mondiale|classico"),
    ("profile_pics", "Foto dei giocatori per l'immagine VS"),
    ("scarica_foto", "Tutte le foto dei giocatori in uno zip"),
    ("regole_evento", "Regolamento punti: /regole_evento id giornate|classico"),
    ("nine_dart", "Soglia bonus 9 Dart: /nine_dart id_giornata N"),
    ("stats", "Statistiche: sondaggi, votanti, giornate pronte"),
    ("aggiungi_voto", "Vota per conto di un utente: /aggiungi_voto @username"),
    ("crea_giornata", "Crea una giornata di sondaggi"),
    ("giornate_pdc", "Crea le giornate con gli orari dal calendario PDC"),
    ("notifica", "Rimanda l'avviso sondaggi in privato: /notifica id"),
    ("giornate", "Elenco giornate (/giornate nascoste per le nascoste)"),
    ("orario_giornata", "Correggi orario: /orario_giornata id 28/11 14:00"),
    ("chiudi_sondaggi", "Chiudi subito i sondaggi: /chiudi_sondaggi id"),
    ("partite", "Elenco partite di una giornata: /partite id"),
    ("tabellone", "Immagine del tabellone dell'evento"),
    ("tabellone_imposta", "Accoppiamenti del 1° turno del tabellone"),
    ("aggiungi_mail", "Email a cui mandare il tabellone aggiornato"),
    ("risultati_giornata", "Inserisci i risultati: /risultati_giornata id"),
    ("risultato_partita", "Risultato di una partita: /risultato_partita id"),
    ("start_poll", "Live score nel gruppo a ogni set"),
    ("stop_poll", "Spegni il live score"),
    ("aggiungi_winner", "Sondaggio vince l'evento: /aggiungi_winner id"),
    ("ranking", "Classifica globale"),
    ("ranking_evento", "Classifica di un evento"),
    ("ranking_fase", "Classifica di una fase"),
    ("ranking_giornata", "Classifica di una giornata"),
    ("classifica_finale", "Podio finale di un evento"),
    ("quantisiamo", "Post «Quanti siamo?» per il gruppo"),
    ("stats_chisiamo", "Percentuali di «Quanti siamo?»"),
    ("crea_feedback", "Crea un feedback (domande e risposte)"),
    ("risultati_feedback", "Risultati feedback: /risultati_feedback id [n]"),
    ("miei_voti", "I tuoi voti e i punti presi, giornata per giornata"),
    ("impostazioni", "Tag in classifica e notifiche sondaggi"),
    ("suggerimento", "Scrivi un suggerimento"),
    ("suggerimenti", "Suggerimenti ricevuti (admin)"),
    ("annulla", "Annulla la creazione in corso"),
    ("ping", "Sveglia il bot (risponde pong)"),
    ("version", "Versione del bot online"),
]
BOT_COMMANDS_GROUP = [
    ("help", "Elenco dei comandi"),
    ("ranking", "Classifica globale"),
    ("ranking_evento", "Classifica dell'evento in corso"),
    ("ranking_fase", "Classifica della fase in corso"),
    ("ranking_giornata", "Classifica dell'ultima giornata"),
    ("classifica_finale", "Podio finale dell'evento"),
    ("ranking_txt", "Classifica globale in testo, senza tag"),
    ("ranking_evento_txt", "Classifica evento in testo, senza tag"),
    ("ranking_giornata_txt", "Classifica giornata in testo, senza tag"),
]

__all__ = ["setup", "BOT_COMMANDS_PRIVATE", "BOT_COMMANDS_GROUP"]
