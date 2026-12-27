"""Accesso al database Postgres (Neon) con asyncpg."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg

from . import scoring
from .scoring import NINE_DART_DEFAULT, RULES_CLASSIC

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


# Sondaggio extra "chi vince l'evento" (riga WINNER nell'elenco partite) e quanti punti vale indovinarlo.
WINNER_LABEL = "🏆 VINCE L'EVENTO"
WINNER_POINTS = 2

_MATCH_COLS = ("id, session_id, position, player1, player2, poll_id, poll_message_id, winner, score1, score2, "
               "options, kind, parent_id, starts_at")

# Domande extra collegate a una partita (+1 punto): tipo -> (emoji, nome breve, domanda del sondaggio, pareggio?)
EXTRA_KINDS: dict[str, tuple[str, str, str, bool]] = {
    "180": ("💯", "+180", "Chi fa più 180?", True),
    "avg": ("📈", "AVG + alto", "Chi ha l'AVG più alto?", False),
    "checkout": ("🔝", "Chiusura + alta", "Chi fa la chiusura più alta?", True),
}
DRAW_LABEL = "Pareggio"


def winner_options(pairs: list[tuple[str, str]]) -> list[str]:
    """Opzioni del sondaggio vincitore: i giocatori delle partite, in ordine e senza doppioni."""
    out: list[str] = []
    for p1, p2 in pairs:
        for p in (p1, p2):
            if p and p.casefold() not in {o.casefold() for o in out}:
                out.append(p)
    return out


@dataclass
class Match:
    id: int
    session_id: int
    position: int
    player1: str
    player2: str
    poll_id: str | None
    poll_message_id: int | None
    winner: int | None
    score1: int | None = None
    score2: int | None = None
    # Sondaggio "VINCE L'EVENTO": più opzioni (winner/choice = 1..N). None = partita normale a due.
    options: list[str] | None = None
    # Domanda extra collegata a una partita ("180", "avg", "checkout"). None = "chi vince".
    kind: str | None = None
    parent_id: int | None = None  # partita a cui si riferisce la domanda extra
    starts_at: datetime | None = None  # orario della partita (dal calendario PDC), se si sa

    @property
    def is_winner_poll(self) -> bool:
        return bool(self.options) and not self.kind

    @property
    def is_extra(self) -> bool:
        return bool(self.kind)

    def extra_title(self) -> str:
        """'💯 +180' per le domande extra."""
        emoji, short, _, _ = EXTRA_KINDS.get(self.kind or "", ("❓", self.kind or "", "", False))
        return f"{emoji} {short}"

    def label(self) -> str:
        if self.is_extra:
            return f"{self.extra_title()}: {self.options[0]} - {self.options[1]}"
        if self.options:
            return WINNER_LABEL
        return f"{self.player1} - {self.player2}"

    def option_name(self, n: int) -> str:
        """Nome dell'opzione n (1..N): giocatore 1/2 per le partite, opzione N per il sondaggio vincitore."""
        if self.options:
            return self.options[n - 1]
        return self.player1 if n == 1 else self.player2


@dataclass
class Event:
    id: int
    name: str
    created_by: int
    created_at: datetime
    ended_at: datetime | None
    rules: str = RULES_CLASSIC  # regolamento punti (vedi scoring.py)


@dataclass
class Phase:
    id: int
    event_id: int
    name: str
    sessions: int = 0  # giornate nella fase


@dataclass
class Session:
    id: int
    name: str
    starts_at: datetime
    created_by: int
    chat_id: int | None
    launched_at: datetime | None
    closed_at: datetime | None
    event_id: int | None = None
    nine_dart: int | None = None  # risposte giuste per il bonus 9 Dart (None = NINE_DART_DEFAULT)
    phase_id: int | None = None   # fase dell'evento (1° turno, 2° turno, ...)

    @property
    def nine_dart_target(self) -> int:
        return self.nine_dart or NINE_DART_DEFAULT


@dataclass
class FbOption:
    id: int
    position: int
    text: str


@dataclass
class FbQuestion:
    id: int
    pool_id: int
    position: int
    text: str
    options: list[FbOption]


@dataclass
class RankRow:
    user_id: int
    display: str
    points: int
    answered: int  # voti su partite che hanno già un risultato
    correct: int = 0  # risposte giuste (con il regolamento classico coincide con i punti, salvo VINCE L'EVENTO)
    score: scoring.Score | None = None  # dettaglio: bonus e punti per giornata


def clean_dsn(dsn: str) -> str:
    """Toglie i parametri che asyncpg non conosce (Neon aggiunge channel_binding=require)."""
    parts = urlsplit(dsn)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"]
    return urlunsplit(parts._replace(query=urlencode(query)))


def display_name(username: str | None, first: str | None, last: str | None, tag: bool = True) -> str:
    """Nome da mostrare: @username (tag) oppure username senza @ se l'utente ha disattivato il tag."""
    if username:
        return f"@{username}" if tag else username
    full = " ".join(p for p in (first, last) if p)
    return full or "?"


# Neon mette in pausa il database dopo 5 minuti senza query (piano gratuito: ore di calcolo limitate).
IDLE_CLOSE = 10  # secondi senza query dopo i quali una connessione viene chiusa
SEEN_TTL = 24 * 3600  # secondi: per quanto non si riscrive nel DB un utente già salvato e invariato


class _Pool:
    """Il pool di asyncpg, più `used`: True se il DB è stato usato dopo l'ultima lettura dei sondaggi aperti.

    Ogni modifica passa da qui, quindi finché `used` è False l'elenco in memoria è ancora valido."""

    def __init__(self, raw: asyncpg.Pool):
        self.raw = raw
        self.used = True

    @asynccontextmanager
    async def acquire(self):
        try:
            async with self.raw.acquire() as con:
                yield con
        finally:  # alla fine: solo adesso le modifiche sono salvate e visibili
            self.used = True

    async def execute(self, query: str, *args):
        async with self.acquire() as con:
            return await con.execute(query, *args)

    async def fetch(self, query: str, *args):
        async with self.acquire() as con:
            return await con.fetch(query, *args)

    async def fetchrow(self, query: str, *args):
        async with self.acquire() as con:
            return await con.fetchrow(query, *args)

    async def fetchval(self, query: str, *args):
        async with self.acquire() as con:
            return await con.fetchval(query, *args)

    async def close(self) -> None:
        await self.raw.close()


class DB:
    def __init__(self, pool: asyncpg.Pool, close_minutes_before: int = 5):
        self.pool = _Pool(pool)
        self.close_delta = timedelta(minutes=close_minutes_before)
        self._open_starts: list[datetime] = []  # inizio delle giornate con sondaggi aperti (vedi _open_polls)
        # utenti già salvati da questo processo: {id: (nomi, quando)} e {(chat, id): quando}
        self._seen_users: dict[int, tuple[tuple, float]] = {}
        self._seen_members: dict[tuple[int, int], float] = {}

    @classmethod
    async def connect(cls, dsn: str, close_minutes_before: int = 5) -> "DB":
        # statement_cache_size=0: compatibile anche con l'endpoint "pooler" (PgBouncer) di Neon.
        # min_size=0: nessuna connessione fissa. Si apre alla prima query e si chiude dopo IDLE_CLOSE secondi
        # di inattività (non a ogni query: un comando ne fa molte di fila e riaprirla ogni volta lo rallenterebbe).
        pool = await asyncpg.create_pool(clean_dsn(dsn), min_size=0, max_size=5, statement_cache_size=0,
                                         max_inactive_connection_lifetime=IDLE_CLOSE)
        db = cls(pool, close_minutes_before)
        async with db.pool.acquire() as con:
            await con.execute(SCHEMA)
        return db

    async def close(self) -> None:
        await self.pool.close()

    # ---------- utenti ----------

    async def upsert_user(self, user_id: int, username: str | None, first: str | None,
                          last: str | None, chat_id: int | None = None, status: str | None = None) -> None:
        """Salva l'utente (e la sua presenza nel gruppo). Se è già salvato e non è cambiato niente non tocca il DB:
        altrimenti ogni messaggio scritto nel gruppo lo sveglierebbe."""
        names, now = (username, first, last), monotonic()
        seen, seen_at = self._seen_users.get(user_id, (None, 0.0))
        if (status is None and seen == names and now - seen_at < SEEN_TTL
                and (chat_id is None or now - self._seen_members.get((chat_id, user_id), -SEEN_TTL) < SEEN_TTL)):
            return
        async with self.pool.acquire() as con:
            await con.execute(
                """INSERT INTO users (user_id, username, first_name, last_name)
                   VALUES ($1, $2, $3, $4)
                   ON CONFLICT (user_id) DO UPDATE
                   SET username = EXCLUDED.username, first_name = EXCLUDED.first_name,
                       last_name = EXCLUDED.last_name, updated_at = now()""",
                user_id, username, first, last,
            )
            if chat_id is not None:
                await con.execute(
                    """INSERT INTO group_members (chat_id, user_id, status) VALUES ($1, $2, COALESCE($3, 'member'))
                       ON CONFLICT (chat_id, user_id) DO UPDATE
                       SET last_seen = now(), status = COALESCE($3, group_members.status)""",
                    chat_id, user_id, status,
                )
        self._seen_users[user_id] = (names, now)
        if chat_id is not None:
            self._seen_members[chat_id, user_id] = now

    async def tag_enabled(self, user_id: int) -> bool:
        val = await self.pool.fetchval("SELECT tag_enabled FROM users WHERE user_id = $1", user_id)
        return True if val is None else val

    async def set_tag_enabled(self, user_id: int, enabled: bool) -> None:
        await self.pool.execute("UPDATE users SET tag_enabled = $2 WHERE user_id = $1", user_id, enabled)

    async def notify_polls(self, user_id: int) -> bool:
        return bool(await self.pool.fetchval("SELECT notify_polls FROM users WHERE user_id = $1", user_id))

    async def set_notify_polls(self, user_id: int, enabled: bool) -> None:
        await self.pool.execute("UPDATE users SET notify_polls = $2 WHERE user_id = $1", user_id, enabled)

    async def poll_notify_targets(self, chat_id: int) -> list[int]:
        """Chi ha attivato l'avviso sondaggi, tranne chi risulta uscito/rimosso da quel gruppo."""
        rows = await self.pool.fetch(
            """SELECT u.user_id FROM users u
               WHERE u.notify_polls AND NOT EXISTS (
                 SELECT 1 FROM group_members g WHERE g.chat_id = $1 AND g.user_id = u.user_id
                 AND g.status IN ('left', 'kicked'))
               ORDER BY u.user_id""", chat_id)
        return [r["user_id"] for r in rows]

    async def count_members(self, chat_id: int) -> int:
        return await self.pool.fetchval(
            "SELECT count(*) FROM group_members WHERE chat_id = $1 AND status NOT IN ('left', 'kicked')", chat_id)

    # ---------- quanti siamo ----------

    ABOUT_FIELDS = ("region", "play", "avg_band")

    async def set_about(self, user_id: int, field: str, value: str) -> None:
        assert field in self.ABOUT_FIELDS
        await self.pool.execute(
            f"""INSERT INTO about_me (user_id, {field}) VALUES ($1, $2)
                ON CONFLICT (user_id) DO UPDATE SET {field} = EXCLUDED.{field}, updated_at = now()""",
            user_id, value)

    async def get_about(self, user_id: int) -> dict[str, str | None]:
        row = await self.pool.fetchrow("SELECT region, play, avg_band FROM about_me WHERE user_id = $1", user_id)
        return {f: (row[f] if row else None) for f in self.ABOUT_FIELDS}

    async def about_stats(self) -> tuple[int, dict[str, list[tuple[str, int]]]]:
        """(persone con almeno una risposta, {campo: [(risposta, quanti), ...] dal più votato})."""
        total = await self.pool.fetchval(
            "SELECT count(*) FROM about_me WHERE region IS NOT NULL OR play IS NOT NULL OR avg_band IS NOT NULL")
        out = {}
        for f in self.ABOUT_FIELDS:
            rows = await self.pool.fetch(
                f"""SELECT {f} AS v, count(*) AS n FROM about_me WHERE {f} IS NOT NULL
                    GROUP BY {f} ORDER BY n DESC, {f}""")
            out[f] = [(r["v"], r["n"]) for r in rows]
        return total, out

    # ---------- eventi ----------

    _EV = "SELECT id, name, created_by, created_at, ended_at, rules FROM events"

    async def create_event(self, name: str, created_by: int) -> int:
        return await self.pool.fetchval(
            "INSERT INTO events (name, created_by) VALUES ($1, $2) RETURNING id", name, created_by)

    async def active_event(self) -> Event | None:
        row = await self.pool.fetchrow(self._EV + " WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1")
        return Event(**dict(row)) if row else None

    async def find_event(self, ref: str) -> Event | None:
        """Cerca per ID (anche '#3') o per nome (senza maiuscole; se ce ne sono più, il più recente)."""
        r = ref.strip()
        if r.lstrip("#").isdigit():
            row = await self.pool.fetchrow(self._EV + " WHERE id = $1", int(r.lstrip("#")))
            if row:
                return Event(**dict(row))
        row = await self.pool.fetchrow(self._EV + " WHERE lower(name) = lower($1) ORDER BY id DESC LIMIT 1", r)
        return Event(**dict(row)) if row else None

    async def latest_event(self) -> Event | None:
        """L'evento in corso, altrimenti l'ultimo chiuso."""
        row = await self.pool.fetchrow(self._EV + " ORDER BY (ended_at IS NULL) DESC, id DESC LIMIT 1")
        return Event(**dict(row)) if row else None

    async def end_event(self, event_id: int) -> None:
        await self.pool.execute("UPDATE events SET ended_at = now() WHERE id = $1 AND ended_at IS NULL", event_id)

    async def list_events(self, limit: int = 10) -> list[tuple[Event, int]]:
        rows = await self.pool.fetch(
            "SELECT e.id, e.name, e.created_by, e.created_at, e.ended_at, e.rules, count(s.id) AS n "
            "FROM events e LEFT JOIN sessions s ON s.event_id = e.id GROUP BY e.id ORDER BY e.id DESC LIMIT $1",
            limit)
        return [(Event(**{k: r[k] for k in ("id", "name", "created_by", "created_at", "ended_at", "rules")}), r["n"])
                for r in rows]

    async def get_setting(self, key: str) -> str | None:
        return await self.pool.fetchval("SELECT value FROM bot_settings WHERE key = $1", key)

    async def set_setting(self, key: str, value: str) -> None:
        await self.pool.execute(
            "INSERT INTO bot_settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value = $2",
            key, value)

    async def delete_setting(self, key: str) -> None:
        await self.pool.execute("DELETE FROM bot_settings WHERE key = $1", key)

    # ---------- Pick your Premier League ----------
    async def premier_picks(self, user_id: int) -> list[str]:
        rows = await self.pool.fetch("SELECT player FROM premier_picks WHERE user_id = $1 ORDER BY created_at",
                                     user_id)
        return [r["player"] for r in rows]

    async def toggle_premier_pick(self, user_id: int, player: str, max_picks: int) -> tuple[bool, list[str]]:
        """Toglie il giocatore se c'è, altrimenti lo aggiunge (se non sono già max_picks).
        Ritorna (fatto, scelte aggiornate): fatto=False = limite raggiunto."""
        async with self.pool.acquire() as con, con.transaction():
            await con.execute("SELECT pg_advisory_xact_lock(hashtext('premier_picks'), $1::int)",
                              user_id % 2_000_000_000)
            gone = await con.execute("DELETE FROM premier_picks WHERE user_id = $1 AND player = $2", user_id, player)
            done = True
            if gone == "DELETE 0":
                n = await con.fetchval("SELECT count(*) FROM premier_picks WHERE user_id = $1", user_id)
                if n >= max_picks:
                    done = False
                else:
                    await con.execute("INSERT INTO premier_picks (user_id, player) VALUES ($1, $2)", user_id, player)
            rows = await con.fetch("SELECT player FROM premier_picks WHERE user_id = $1 ORDER BY created_at", user_id)
        return done, [r["player"] for r in rows]

    async def premier_counts(self) -> tuple[int, list[tuple[str, int]]]:
        """(quante persone hanno scelto almeno un giocatore, [(giocatore, voti)])."""
        voters = await self.pool.fetchval("SELECT count(DISTINCT user_id) FROM premier_picks")
        rows = await self.pool.fetch("SELECT player, count(*) AS n FROM premier_picks GROUP BY player")
        return voters, [(r["player"], r["n"]) for r in rows]

    # ---------- foto giocatori ----------

    async def get_player_photo(self, name_key: str) -> bytes | None:
        row = await self.pool.fetchrow("SELECT image FROM player_photos WHERE name_key = $1", name_key)
        return bytes(row["image"]) if row else None

    async def set_player_photo(self, name_key: str, name: str, image: bytes) -> None:
        await self.pool.execute(
            "INSERT INTO player_photos (name_key, name, image) VALUES ($1, $2, $3) "
            "ON CONFLICT (name_key) DO UPDATE SET name = $2, image = $3, updated_at = now()",
            name_key, name, image)

    async def delete_player_photo(self, name_key: str) -> bool:
        return await self.pool.execute("DELETE FROM player_photos WHERE name_key = $1", name_key) != "DELETE 0"

    async def player_photo_names(self) -> dict[str, str]:
        """name_key -> nome, delle foto caricate dall'admin."""
        return {r["name_key"]: r["name"] for r in await self.pool.fetch("SELECT name_key, name FROM player_photos")}

    async def set_event_rules(self, event_id: int, rules: str) -> None:
        await self.pool.execute("UPDATE events SET rules = $2 WHERE id = $1", event_id, rules)

    async def set_nine_dart(self, session_id: int, target: int | None) -> None:
        await self.pool.execute("UPDATE sessions SET nine_dart = $2 WHERE id = $1", session_id, target)

    # ---------- fasi ----------

    _PH = ("SELECT p.id, p.event_id, p.name, (SELECT count(*) FROM sessions s WHERE s.phase_id = p.id) AS sessions "
           "FROM phases p")

    async def create_phase(self, event_id: int, name: str) -> int:
        return await self.pool.fetchval(
            "INSERT INTO phases (event_id, name) VALUES ($1, $2) RETURNING id", event_id, name)

    async def get_phase(self, phase_id: int) -> Phase | None:
        row = await self.pool.fetchrow(self._PH + " WHERE p.id = $1", phase_id)
        return Phase(**dict(row)) if row else None

    async def list_phases(self, event_id: int) -> list[Phase]:
        return [Phase(**dict(r)) for r in await self.pool.fetch(self._PH + " WHERE p.event_id = $1 ORDER BY p.id",
                                                                 event_id)]

    async def current_phase(self, event_id: int) -> Phase | None:
        """L'ultima fase aperta dell'evento: le nuove giornate vanno lì."""
        row = await self.pool.fetchrow(self._PH + " WHERE p.event_id = $1 ORDER BY p.id DESC LIMIT 1", event_id)
        return Phase(**dict(row)) if row else None

    async def set_session_phase(self, session_id: int, phase_id: int | None) -> None:
        await self.pool.execute("UPDATE sessions SET phase_id = $2 WHERE id = $1", session_id, phase_id)

    async def get_event(self, event_id: int) -> Event | None:
        row = await self.pool.fetchrow(self._EV + " WHERE id = $1", event_id)
        return Event(**dict(row)) if row else None

    async def set_session_event(self, session_id: int, event_id: int | None) -> None:
        """Cambia evento: la giornata va nella fase corrente del nuovo evento (o in nessuna)."""
        await self.pool.execute(
            "UPDATE sessions SET event_id = $2, phase_id = (SELECT max(id) FROM phases WHERE event_id = $2) "
            "WHERE id = $1", session_id, event_id)

    # ---------- sessioni ----------

    async def create_session(self, name: str, starts_at: datetime, created_by: int,
                             matches: list[tuple[str, str]], event_id: int | None = None,
                             winner_poll: bool = False, times: list[datetime] | None = None) -> int:
        """times: orario di ogni partita, nello stesso ordine di matches (facoltativo)."""
        async with self.pool.acquire() as con, con.transaction():
            sid = await con.fetchval(
                "INSERT INTO sessions (name, starts_at, created_by, event_id, phase_id) VALUES ($1, $2, $3, $4, "
                "(SELECT max(id) FROM phases WHERE event_id = $4)) RETURNING id",
                name, starts_at, created_by, event_id,
            )
            await con.executemany(
                "INSERT INTO matches (session_id, position, player1, player2, starts_at) VALUES ($1, $2, $3, $4, $5)",
                [(sid, i, p1, p2, times[i - 1] if times else None) for i, (p1, p2) in enumerate(matches, start=1)],
            )
            opts = winner_options(matches)
            if winner_poll and len(opts) >= 2:
                await con.execute(
                    "INSERT INTO matches (session_id, position, player1, player2, options) VALUES ($1, $2, $3, '', $4)",
                    sid, len(matches) + 1, WINNER_LABEL, opts[:10])
        return sid

    async def add_matches(self, session_id: int, name: str, matches: list[tuple[str, str]],
                          times: list[datetime]) -> None:
        """Aggiunge partite con orario in fondo a una giornata non ancora lanciata e ne aggiorna il nome."""
        async with self.pool.acquire() as con, con.transaction():
            last = await con.fetchval("SELECT COALESCE(max(position), 0) FROM matches WHERE session_id = $1 "
                                      "AND parent_id IS NULL", session_id)
            await con.executemany(
                "INSERT INTO matches (session_id, position, player1, player2, starts_at) VALUES ($1, $2, $3, $4, $5)",
                [(session_id, last + i, p1, p2, t) for i, ((p1, p2), t) in enumerate(zip(matches, times), start=1)])
            await con.execute("UPDATE sessions SET name = $2, starts_at = LEAST(starts_at, $3) WHERE id = $1",
                              session_id, name, min(times))

    async def set_match_times(self, times: dict[int, datetime]) -> None:
        async with self.pool.acquire() as con:
            await con.executemany("UPDATE matches SET starts_at = $2 WHERE id = $1", list(times.items()))

    async def add_winner_poll(self, session_id: int) -> tuple[Match | None, str]:
        """Aggiunge il sondaggio "VINCE L'EVENTO" a una sessione esistente (opzioni = i suoi giocatori)."""
        matches = await self.get_matches(session_id)
        if any(m.is_winner_poll for m in matches):
            return None, "exists"
        opts = winner_options([(m.player1, m.player2) for m in matches if not m.options])
        if len(opts) < 2:
            return None, "few"
        pos = max((m.position for m in matches if not m.is_extra), default=0) + 1
        mid = await self.pool.fetchval(
            "INSERT INTO matches (session_id, position, player1, player2, options) VALUES ($1, $2, $3, '', $4) "
            "RETURNING id", session_id, pos, WINNER_LABEL, opts[:10])
        return await self.get_match(mid), "ok"

    async def get_session(self, session_id: int) -> Session | None:
        row = await self.pool.fetchrow(
            "SELECT id, name, starts_at, created_by, chat_id, launched_at, closed_at, event_id, nine_dart, phase_id FROM sessions WHERE id = $1",
            session_id)
        return Session(**dict(row)) if row else None

    async def list_sessions(self, limit: int = 10, by_start: bool = False,
                            hidden: bool | None = None) -> list[Session]:
        """Ultime sessioni: per ID (creazione) o, con by_start, per orario di inizio (più recente prima).
        hidden: None = tutte, False = solo quelle visibili in /giornate, True = solo le nascoste."""
        order = "starts_at DESC, id DESC" if by_start else "id DESC"
        rows = await self.pool.fetch(
            "SELECT id, name, starts_at, created_by, chat_id, launched_at, closed_at, event_id, nine_dart, phase_id "
            f"FROM sessions WHERE ($2::bool IS NULL OR hidden = $2) ORDER BY {order} LIMIT $1", limit, hidden)
        return [Session(**dict(r)) for r in rows]

    async def toggle_session_hidden(self, session_id: int) -> bool | None:
        """Nasconde/mostra la giornata in /giornate. Restituisce il nuovo stato (None se non esiste)."""
        return await self.pool.fetchval(
            "UPDATE sessions SET hidden = NOT hidden WHERE id = $1 RETURNING hidden", session_id)

    async def hidden_sessions_count(self) -> int:
        return await self.pool.fetchval("SELECT count(*) FROM sessions WHERE hidden")

    async def latest_launched_session(self) -> Session | None:
        row = await self.pool.fetchrow(
            "SELECT id, name, starts_at, created_by, chat_id, launched_at, closed_at, event_id, nine_dart, phase_id FROM sessions "
            "WHERE launched_at IS NOT NULL ORDER BY launched_at DESC, id DESC LIMIT 1")
        return Session(**dict(row)) if row else None

    async def latest_session_for_chat(self, chat_id: int) -> Session | None:
        row = await self.pool.fetchrow(
            "SELECT id, name, starts_at, created_by, chat_id, launched_at, closed_at, event_id, nine_dart, phase_id FROM sessions "
            "WHERE chat_id = $1 ORDER BY launched_at DESC NULLS LAST, id DESC LIMIT 1", chat_id)
        return Session(**dict(row)) if row else None

    async def delete_session(self, session_id: int) -> bool:
        """Elimina la sessione con partite e voti (ON DELETE CASCADE)."""
        res = await self.pool.execute("DELETE FROM sessions WHERE id = $1", session_id)
        return res.endswith(" 1")

    async def session_stats(self, session_id: int) -> tuple[int, int]:
        """(partite, voti) della sessione."""
        row = await self.pool.fetchrow(
            "SELECT count(DISTINCT m.id) AS m, count(v.user_id) AS v FROM matches m "
            "LEFT JOIN votes v ON v.match_id = m.id WHERE m.session_id = $1", session_id)
        return row["m"], row["v"]

    async def event_stats(self, event_id: int) -> tuple[int, int, int]:
        """(sessioni, partite, voti) dell'evento."""
        row = await self.pool.fetchrow(
            "SELECT count(DISTINCT s.id) AS s, count(DISTINCT m.id) AS m, count(v.user_id) AS v "
            "FROM sessions s LEFT JOIN matches m ON m.session_id = s.id LEFT JOIN votes v ON v.match_id = m.id "
            "WHERE s.event_id = $1", event_id)
        return row["s"], row["m"], row["v"]

    async def event_dates(self, event_id: int) -> tuple[datetime | None, datetime | None]:
        """(inizio della prima sessione, inizio dell'ultima) dell'evento."""
        row = await self.pool.fetchrow(
            "SELECT min(starts_at) AS a, max(starts_at) AS b FROM sessions WHERE event_id = $1", event_id)
        return row["a"], row["b"]

    async def event_session_ids(self, event_id: int) -> list[int]:
        return [r["id"] for r in await self.pool.fetch("SELECT id FROM sessions WHERE event_id = $1", event_id)]

    async def delete_event(self, event_id: int, with_sessions: bool) -> bool:
        """Elimina l'evento. with_sessions=True elimina anche le sue sessioni (con partite e voti),
        altrimenti le sessioni restano senza evento."""
        async with self.pool.acquire() as con, con.transaction():
            if with_sessions:
                await con.execute("DELETE FROM sessions WHERE event_id = $1", event_id)
            res = await con.execute("DELETE FROM events WHERE id = $1", event_id)
        return res.endswith(" 1")

    async def delete_match(self, match_id: int) -> bool:
        """Elimina una partita (e i suoi voti) e rinumera le successive."""
        async with self.pool.acquire() as con, con.transaction():
            row = await con.fetchrow("DELETE FROM matches WHERE id = $1 RETURNING session_id, position", match_id)
            if row is None:
                return False
            # le domande extra della partita se ne vanno con lei (ON DELETE CASCADE)
            await self._renumber(con, row["session_id"])
        return True

    async def match_votes(self, match_id: int) -> int:
        return await self.pool.fetchval("SELECT count(*) FROM votes WHERE match_id = $1", match_id)

    async def match_family(self, match_id: int) -> list[Match]:
        """La partita e le sue domande extra (per una domanda extra o il sondaggio vincitore: solo lei)."""
        rows = await self.pool.fetch(
            f"SELECT {_MATCH_COLS} FROM matches WHERE id = $1 OR parent_id = $1 ORDER BY parent_id NULLS FIRST, kind",
            match_id)
        return [Match(**dict(r)) for r in rows]

    async def family_votes(self, match_id: int) -> int:
        """Voti della partita e delle sue domande extra."""
        return await self.pool.fetchval(
            "SELECT count(*) FROM votes v JOIN matches m ON m.id = v.match_id WHERE m.id = $1 OR m.parent_id = $1",
            match_id)

    async def delete_family_votes(self, match_id: int) -> int:
        """Cancella i voti della partita e delle sue domande extra (non contano più in classifica). Ritorna quanti."""
        return await self.pool.fetchval(
            "WITH d AS (DELETE FROM votes v USING matches m WHERE m.id = v.match_id "
            "AND (m.id = $1 OR m.parent_id = $1) RETURNING 1) SELECT count(*) FROM d", match_id)

    async def clear_poll(self, match_id: int) -> None:
        """Dimentica il sondaggio pubblicato (i voti che arrivano su quello vecchio non contano più)."""
        await self.pool.execute("UPDATE matches SET poll_id = NULL, poll_message_id = NULL WHERE id = $1", match_id)

    async def rename_match(self, match_id: int, player1: str, player2: str) -> tuple[str, str] | None:
        """Corregge i giocatori di una partita, anche nelle sue domande extra e nel sondaggio "VINCE L'EVENTO"
        della giornata (lì il nome vecchio viene sostituito al suo posto, così i voti restano sull'opzione giusta).
        Ritorna i nomi vecchi (None se la partita non c'è o non è una partita normale)."""
        async with self.pool.acquire() as con, con.transaction():
            row = await con.fetchrow("SELECT session_id, player1, player2, options, kind FROM matches WHERE id = $1 "
                                     "FOR UPDATE", match_id)
            if row is None or row["options"] or row["kind"]:
                return None
            old = (row["player1"], row["player2"])
            await con.execute("UPDATE matches SET player1 = $2, player2 = $3 WHERE id = $1", match_id, player1, player2)
            for ex in await con.fetch("SELECT id, options FROM matches WHERE parent_id = $1", match_id):
                opts = list(ex["options"] or [])
                await con.execute("UPDATE matches SET options = $2 WHERE id = $1", ex["id"],
                                  [player1, player2] + opts[2:])
            # Sondaggio vincitore: si sostituisce il nome solo se nessun'altra partita della giornata lo usa ancora.
            used = {p.casefold() for r in await con.fetch(
                "SELECT player1, player2 FROM matches WHERE session_id = $1 AND options IS NULL", row["session_id"])
                for p in (r["player1"], r["player2"])}
            for w in await con.fetch("SELECT id, options FROM matches WHERE session_id = $1 AND options IS NOT NULL "
                                     "AND kind IS NULL", row["session_id"]):
                opts = list(w["options"])
                for o, n in zip(old, (player1, player2)):
                    if o == n or o.casefold() in used:
                        continue
                    idx = next((i for i, x in enumerate(opts) if x.casefold() == o.casefold()), None)
                    if idx is not None and n.casefold() not in {x.casefold() for x in opts}:
                        opts[idx] = n
                if opts != list(w["options"]):
                    await con.execute("UPDATE matches SET options = $2 WHERE id = $1", w["id"], opts)
        return old

    async def last_group_chat(self) -> int | None:
        """Il gruppo dove mandare messaggi dal privato: quello dell'ultima sessione lanciata,
        altrimenti il gruppo in cui il bot ha visto attività più di recente (messaggi, voti, ingressi)."""
        return await self.pool.fetchval(
            """SELECT chat_id FROM (
                 (SELECT chat_id, 0 AS pri, launched_at AS at FROM sessions WHERE chat_id IS NOT NULL
                  ORDER BY launched_at DESC NULLS LAST, id DESC LIMIT 1)
                 UNION ALL
                 (SELECT chat_id, 1, max(last_seen) FROM group_members WHERE chat_id < 0
                  GROUP BY chat_id ORDER BY max(last_seen) DESC LIMIT 1)
               ) g ORDER BY pri LIMIT 1""")

    async def mark_launched(self, session_id: int, chat_id: int) -> None:
        await self.pool.execute(
            "UPDATE sessions SET chat_id = $2, launched_at = now() WHERE id = $1", session_id, chat_id)

    async def save_permissions(self, session_id: int, perms_json: str | None) -> None:
        await self.pool.execute("UPDATE sessions SET saved_permissions = $2::jsonb WHERE id = $1",
                                session_id, perms_json)

    async def get_saved_permissions(self, session_id: int) -> str | None:
        return await self.pool.fetchval("SELECT saved_permissions::text FROM sessions WHERE id = $1", session_id)

    async def last_saved_permissions(self, chat_id: int) -> str | None:
        return await self.pool.fetchval(
            "SELECT saved_permissions::text FROM sessions WHERE chat_id = $1 AND saved_permissions IS NOT NULL "
            "ORDER BY launched_at DESC LIMIT 1", chat_id)

    async def mark_closed(self, session_id: int) -> None:
        await self.pool.execute("UPDATE sessions SET closed_at = now() WHERE id = $1", session_id)

    async def set_session_start(self, session_id: int, starts_at: datetime) -> None:
        await self.pool.execute("UPDATE sessions SET starts_at = $2 WHERE id = $1", session_id, starts_at)

    async def delete_votes_after(self, session_id: int, cutoff: datetime) -> int:
        """Cancella i voti dati all'orario di chiusura o dopo. Ritorna quanti."""
        return await self.pool.fetchval(
            "WITH d AS (DELETE FROM votes v USING matches m WHERE m.id = v.match_id AND m.session_id = $1 "
            "AND v.voted_at >= $2 RETURNING 1) SELECT count(*) FROM d", session_id, cutoff)

    async def _open_polls(self) -> list[datetime]:
        """Orari d'inizio delle giornate lanciate con i sondaggi ancora aperti.

        I job ricorrenti lo chiedono di continuo, quindi sta in memoria: si rilegge dal DB solo se nel frattempo il
        bot lo ha usato (e quindi è comunque già sveglio). Così, a bot fermo, Neon può andare in pausa."""
        if self.pool.used:
            self.pool.used = False  # prima della lettura: una modifica fatta durante la query la fa ripetere
            try:
                rows = await self.pool.raw.fetch(
                    "SELECT starts_at FROM sessions WHERE launched_at IS NOT NULL AND closed_at IS NULL")
            except BaseException:
                self.pool.used = True
                raise
            self._open_starts = [r["starts_at"] for r in rows]
        return self._open_starts

    async def open_polls_count(self) -> int:
        """Sessioni lanciate con i sondaggi ancora aperti."""
        return len(await self._open_polls())

    async def sessions_to_close(self, now: datetime) -> list[Session]:
        """Sessioni lanciate, con sondaggi ancora aperti e orario di chiusura già passato."""
        if not any(start - self.close_delta <= now for start in await self._open_polls()):
            return []
        rows = await self.pool.fetch(
            "SELECT id, name, starts_at, created_by, chat_id, launched_at, closed_at, event_id, nine_dart, phase_id FROM sessions "
            "WHERE launched_at IS NOT NULL AND closed_at IS NULL AND starts_at - $2::interval <= $1",
            now, self.close_delta)
        return [Session(**dict(r)) for r in rows]

    # ---------- statistiche admin (/stats) ----------

    async def vote_breakdown(self, session_id: int) -> dict[int, dict[int, int]]:
        """Per ogni sondaggio della giornata: {scelta: voti}."""
        rows = await self.pool.fetch(
            "SELECT v.match_id, v.choice, count(*) AS n FROM votes v JOIN matches m ON m.id = v.match_id "
            "WHERE m.session_id = $1 GROUP BY v.match_id, v.choice", session_id)
        out: dict[int, dict[int, int]] = {}
        for r in rows:
            out.setdefault(r["match_id"], {})[r["choice"]] = r["n"]
        return out

    async def session_voter_stats(self, session_id: int) -> dict[str, int]:
        """Votanti della giornata: totali, chi ha votato tutti i sondaggi pubblicati, chi vota per la prima volta."""
        row = await self.pool.fetchrow(
            """WITH pv AS (SELECT v.user_id, count(*) AS n FROM votes v JOIN matches m ON m.id = v.match_id
                           WHERE m.session_id = $1 GROUP BY v.user_id),
                    polls AS (SELECT count(*) AS n FROM matches WHERE session_id = $1 AND poll_id IS NOT NULL)
               SELECT (SELECT count(*) FROM pv) AS voters,
                      (SELECT count(*) FROM pv, polls WHERE polls.n > 0 AND pv.n >= polls.n) AS all_polls,
                      (SELECT count(*) FROM pv WHERE NOT EXISTS (
                          SELECT 1 FROM votes v2 JOIN matches m2 ON m2.id = v2.match_id
                          JOIN sessions s2 ON s2.id = m2.session_id
                          WHERE v2.user_id = pv.user_id AND m2.session_id <> $1
                            AND s2.launched_at < (SELECT launched_at FROM sessions WHERE id = $1))) AS first_time""",
            session_id)
        return dict(row)

    async def previous_launched_session(self, session_id: int) -> Session | None:
        """La giornata lanciata subito prima di questa (per il confronto dei votanti)."""
        row = await self.pool.fetchrow(
            "SELECT id, name, starts_at, created_by, chat_id, launched_at, closed_at, event_id, nine_dart, phase_id "
            "FROM sessions WHERE launched_at IS NOT NULL AND launched_at < "
            "(SELECT launched_at FROM sessions WHERE id = $1) ORDER BY launched_at DESC, id DESC LIMIT 1", session_id)
        return Session(**dict(row)) if row else None

    async def session_voters(self, session_id: int) -> int:
        return await self.pool.fetchval(
            "SELECT count(DISTINCT v.user_id) FROM votes v JOIN matches m ON m.id = v.match_id "
            "WHERE m.session_id = $1", session_id)

    async def open_sessions(self) -> list[Session]:
        """Giornate lanciate con i sondaggi ancora aperti."""
        rows = await self.pool.fetch(
            "SELECT id, name, starts_at, created_by, chat_id, launched_at, closed_at, event_id, nine_dart, phase_id "
            "FROM sessions WHERE launched_at IS NOT NULL AND closed_at IS NULL ORDER BY starts_at, id")
        return [Session(**dict(r)) for r in rows]

    async def pending_sessions(self) -> list[tuple[Session, int, int]]:
        """Giornate non ancora lanciate: (giornata, sondaggi, di cui domande extra), dalla prima che inizia."""
        rows = await self.pool.fetch(
            "SELECT s.id, s.name, s.starts_at, s.created_by, s.chat_id, s.launched_at, s.closed_at, s.event_id, "
            "s.nine_dart, s.phase_id, count(m.id) AS polls, count(m.kind) AS extras "
            "FROM sessions s LEFT JOIN matches m ON m.session_id = s.id "
            "WHERE s.launched_at IS NULL GROUP BY s.id ORDER BY s.starts_at, s.id")
        out = []
        for r in rows:
            d = dict(r)
            polls, extras = d.pop("polls"), d.pop("extras")
            out.append((Session(**d), polls, extras))
        return out

    async def missing_results(self) -> list[tuple[int, str, int]]:
        """Giornate con sondaggi chiusi e risultati ancora da inserire: (id, nome, quanti mancano).
        Il sondaggio «vince l'evento» non conta: il risultato arriva solo a fine evento."""
        rows = await self.pool.fetch(
            "SELECT s.id, s.name, count(m.id) AS n FROM sessions s JOIN matches m ON m.session_id = s.id "
            "WHERE s.closed_at IS NOT NULL AND m.winner IS NULL AND (m.options IS NULL OR m.kind IS NOT NULL) "
            "GROUP BY s.id ORDER BY s.starts_at, s.id")
        return [(r["id"], r["name"], r["n"]) for r in rows]

    async def event_voter_stats(self, event_id: int) -> dict[str, int]:
        """Evento: giornate lanciate, votanti diversi, voti totali."""
        row = await self.pool.fetchrow(
            "SELECT (SELECT count(*) FROM sessions WHERE event_id = $1 AND launched_at IS NOT NULL) AS launched, "
            "count(DISTINCT v.user_id) AS voters, count(v.user_id) AS votes "
            "FROM votes v JOIN matches m ON m.id = v.match_id JOIN sessions s ON s.id = m.session_id "
            "WHERE s.event_id = $1", event_id)
        return dict(row)

    async def global_stats(self) -> dict[str, int]:
        """Numeri generali: utenti conosciuti, chi ha mai votato, voti totali, 🔔 attive, 🙈 senza tag."""
        row = await self.pool.fetchrow(
            "SELECT (SELECT count(*) FROM users) AS users, "
            "(SELECT count(DISTINCT user_id) FROM votes) AS voters, "
            "(SELECT count(*) FROM votes) AS votes, "
            "(SELECT count(*) FROM users WHERE notify_polls) AS notify, "
            "(SELECT count(*) FROM users WHERE NOT tag_enabled) AS no_tag")
        return dict(row)

    # ---------- tabellone ----------

    async def save_bracket(self, event_id: int, title: str | None, draw: list) -> None:
        await self.pool.execute(
            "INSERT INTO brackets (event_id, title, draw) VALUES ($1, $2, $3::jsonb) "
            "ON CONFLICT (event_id) DO UPDATE SET title = $2, draw = $3::jsonb, updated_at = now()",
            event_id, title, json.dumps(draw))

    async def get_bracket(self, event_id: int) -> tuple[str | None, list] | None:
        row = await self.pool.fetchrow("SELECT title, draw FROM brackets WHERE event_id = $1", event_id)
        return (row["title"], json.loads(row["draw"])) if row else None

    async def event_matches(self, event_id: int) -> list[Match]:
        rows = await self.pool.fetch(
            "SELECT m.id, m.session_id, m.position, m.player1, m.player2, m.poll_id, m.poll_message_id, m.winner, "
            "m.score1, m.score2, m.starts_at FROM matches m JOIN sessions s ON s.id = m.session_id "
            "WHERE s.event_id = $1 AND m.options IS NULL AND m.kind IS NULL ORDER BY s.starts_at, m.position", event_id)
        return [Match(**dict(r)) for r in rows]

    async def known_player_names(self, limit: int = 3000) -> list[str]:
        """Nomi dei giocatori già usati, dal più recente (partite) e poi quelli dei tabelloni."""
        rows = await self.pool.fetch(
            "SELECT m.player1, m.player2 FROM matches m JOIN sessions s ON s.id = m.session_id "
            "WHERE m.options IS NULL ORDER BY s.starts_at DESC, m.position LIMIT $1", limit)
        names = [n for r in rows for n in (r["player1"], r["player2"])]
        for r in await self.pool.fetch("SELECT draw FROM brackets ORDER BY updated_at DESC"):
            names += [p[1] for p in json.loads(r["draw"]) if isinstance(p, list) and len(p) > 1 and p[1]]
        return names

    async def sessions_between(self, start: datetime, end: datetime) -> list[Session]:
        rows = await self.pool.fetch(
            "SELECT id, name, starts_at, created_by, chat_id, launched_at, closed_at, event_id, nine_dart, phase_id FROM sessions "
            "WHERE starts_at BETWEEN $1 AND $2 ORDER BY starts_at, id", start, end)
        return [Session(**dict(r)) for r in rows]

    # ---------- partite ----------

    async def get_matches(self, session_id: int) -> list[Match]:
        rows = await self.pool.fetch(
            f"SELECT {', '.join('m.' + c.strip() for c in _MATCH_COLS.split(','))} FROM matches m "
            "LEFT JOIN matches p ON p.id = m.parent_id WHERE m.session_id = $1 "
            "ORDER BY COALESCE(p.position, m.position), m.parent_id NULLS FIRST, m.kind, m.id", session_id)
        return [Match(**dict(r)) for r in rows]

    # Le partite (e il sondaggio vincitore) hanno posizione 1..N; le domande extra non hanno un numero
    # loro: posizione EXTRA_BASE + id (solo per l'unicità) e in get_matches stanno dopo la loro partita.
    EXTRA_BASE = 1_000_000

    async def _renumber(self, con, session_id: int) -> None:
        """Rimette in fila 1..N le partite (dopo un'eliminazione). Le domande extra non si toccano."""
        await con.execute(
            """WITH o AS (
                 SELECT id, row_number() OVER (ORDER BY position) AS rn FROM matches
                 WHERE session_id = $1 AND parent_id IS NULL)
               UPDATE matches SET position = -o.rn FROM o WHERE matches.id = o.id""", session_id)
        await con.execute("UPDATE matches SET position = -position WHERE session_id = $1 AND position < 0",
                          session_id)

    async def set_extra(self, match_id: int, kind: str, on: bool) -> str:
        """Aggiunge/toglie una domanda extra a una partita. Esito: 'added', 'removed', 'launched', 'noop'."""
        m = await self.get_match(match_id)
        if m is None or m.options or kind not in EXTRA_KINDS:
            return "noop"
        async with self.pool.acquire() as con, con.transaction():
            cur = await con.fetchrow("SELECT id, poll_id FROM matches WHERE parent_id = $1 AND kind = $2",
                                     match_id, kind)
            if on and cur is None:
                opts = [m.player1, m.player2] + ([DRAW_LABEL] if EXTRA_KINDS[kind][3] else [])
                new_id = await con.fetchval(
                    "INSERT INTO matches (session_id, position, player1, player2, options, kind, parent_id) "
                    "VALUES ($1, -1, $2, '', $3, $4, $5) RETURNING id",
                    m.session_id, EXTRA_KINDS[kind][1], opts, kind, match_id)
                await con.execute("UPDATE matches SET position = $2 WHERE id = $1", new_id, self.EXTRA_BASE + new_id)
                result = "added"
            elif not on and cur is not None:
                if cur["poll_id"]:
                    return "launched"
                await con.execute("DELETE FROM matches WHERE id = $1", cur["id"])
                result = "removed"
            else:
                return "noop"
        return result

    async def get_match(self, match_id: int) -> Match | None:
        row = await self.pool.fetchrow(
            f"SELECT {_MATCH_COLS} FROM matches WHERE id = $1", match_id)
        return Match(**dict(row)) if row else None

    async def set_poll(self, match_id: int, poll_id: str, message_id: int) -> None:
        await self.pool.execute(
            "UPDATE matches SET poll_id = $2, poll_message_id = $3 WHERE id = $1", match_id, poll_id, message_id)

    async def total_votes(self, session_id: int) -> int:
        return await self.pool.fetchval(
            "SELECT count(*) FROM votes v JOIN matches m ON m.id = v.match_id WHERE m.session_id = $1", session_id)

    async def set_winner(self, match_id: int, winner: int | None,
                         score1: int | None = None, score2: int | None = None) -> None:
        """Salva il vincitore; il punteggio è facoltativo (senza, viene cancellato quello vecchio)."""
        await self.pool.execute("UPDATE matches SET winner = $2, score1 = $3, score2 = $4 WHERE id = $1",
                                match_id, winner, score1, score2)

    # ---------- voti ----------

    async def record_vote(self, poll_id: str, user_id: int, choice: int | None,
                          now: datetime) -> tuple[str, int | None]:
        """Registra (o cancella, se choice è None) un voto.

        Ritorna (esito, chat_id del gruppo); esito è 'ok', 'removed', 'unknown_poll' o 'too_late'. I voti arrivati dopo l'orario
        di chiusura vengono ignorati anche se Telegram non ha ancora chiuso il sondaggio
        (es. servizio addormentato su Render).
        """
        async with self.pool.acquire() as con:
            row = await con.fetchrow(
                "SELECT m.id, s.starts_at, s.chat_id FROM matches m JOIN sessions s ON s.id = m.session_id "
                "WHERE m.poll_id = $1", poll_id)
            if row is None:
                return "unknown_poll", None
            if now >= row["starts_at"] - self.close_delta:
                return "too_late", row["chat_id"]
            if choice is None:
                await con.execute("DELETE FROM votes WHERE match_id = $1 AND user_id = $2", row["id"], user_id)
                return "removed", row["chat_id"]
            await con.execute(
                """INSERT INTO votes (match_id, user_id, choice, voted_at) VALUES ($1, $2, $3, $4)
                   ON CONFLICT (match_id, user_id) DO UPDATE SET choice = EXCLUDED.choice, voted_at = EXCLUDED.voted_at""",
                row["id"], user_id, choice, now)
            return "ok", row["chat_id"]

    async def find_users(self, ref: str, limit: int = 10) -> list[tuple[int, str | None, str | None, str | None]]:
        """Utenti registrati per /aggiungi_voto: ID numerico, @username, oppure nome/cognome (parte del testo)."""
        ref = ref.strip().lstrip("@").strip()
        if not ref:
            return []
        cols = "SELECT user_id, username, first_name, last_name FROM users"
        if ref.lstrip("-").isdigit():
            rows = await self.pool.fetch(f"{cols} WHERE user_id = $1", int(ref))
        else:
            rows = await self.pool.fetch(f"{cols} WHERE lower(username) = lower($1)", ref)
            if not rows:
                rows = await self.pool.fetch(
                    f"{cols} WHERE concat_ws(' ', first_name, last_name) ILIKE '%' || $1 || '%' "
                    "OR username ILIKE '%' || $1 || '%' ORDER BY username NULLS LAST LIMIT $2", ref, limit)
        return [(r["user_id"], r["username"], r["first_name"], r["last_name"]) for r in rows]

    async def user_votes(self, user_id: int, match_ids: list[int]) -> dict[int, int]:
        """{match_id: scelta} dei voti dell'utente su quelle partite."""
        rows = await self.pool.fetch(
            "SELECT match_id, choice FROM votes WHERE user_id = $1 AND match_id = ANY($2::int[])", user_id, match_ids)
        return {r["match_id"]: r["choice"] for r in rows}

    async def sessions_awaiting_results(self) -> list[Session]:
        """Giornate lanciate con almeno un sondaggio pubblicato senza risultato (per /aggiungi_voto)."""
        rows = await self.pool.fetch(
            "SELECT id, name, starts_at, created_by, chat_id, launched_at, closed_at, event_id, nine_dart, phase_id "
            "FROM sessions s WHERE launched_at IS NOT NULL AND EXISTS (SELECT 1 FROM matches m WHERE "
            "m.session_id = s.id AND m.poll_id IS NOT NULL AND m.winner IS NULL) ORDER BY starts_at, id")
        return [Session(**dict(r)) for r in rows]

    async def launched_sessions(self, limit: int = 8) -> list[Session]:
        """Ultime giornate lanciate, dalla più recente (per /aggiungi_voto sulle partite già con risultato)."""
        rows = await self.pool.fetch(
            "SELECT id, name, starts_at, created_by, chat_id, launched_at, closed_at, event_id, nine_dart, phase_id "
            "FROM sessions WHERE launched_at IS NOT NULL ORDER BY starts_at DESC, id DESC LIMIT $1", limit)
        return [Session(**dict(r)) for r in rows]

    async def add_vote_for(self, match_id: int, user_id: int, choice: int, now: datetime) -> str:
        """Voto inserito dall'admin per conto di un utente (/aggiungi_voto). Esito: 'ok' o 'unknown'.
        Vale per ogni sondaggio pubblicato, anche chiuso e anche con il risultato già inserito: i punti si
        ricalcolano da soli (le classifiche si calcolano sempre dai voti). Se l'utente poi vota nel sondaggio
        ancora aperto, il suo voto lo sostituisce. L'orario del voto resta prima della chiusura, così una
        correzione dell'orario della giornata (/orario_sessione) non lo cancella come voto tardivo."""
        async with self.pool.acquire() as con:
            row = await con.fetchrow(
                "SELECT m.poll_id, s.starts_at FROM matches m JOIN sessions s ON s.id = m.session_id "
                "WHERE m.id = $1", match_id)
            if row is None or row["poll_id"] is None:
                return "unknown"
            voted_at = min(now, row["starts_at"] - self.close_delta - timedelta(seconds=1))
            await con.execute(
                """INSERT INTO votes (match_id, user_id, choice, voted_at) VALUES ($1, $2, $3, $4)
                   ON CONFLICT (match_id, user_id) DO UPDATE SET choice = EXCLUDED.choice, voted_at = EXCLUDED.voted_at""",
                match_id, user_id, choice, voted_at)
            return "ok"

    async def vote_counts(self, session_id: int) -> dict[int, int]:
        rows = await self.pool.fetch(
            "SELECT m.id, count(v.user_id) AS n FROM matches m LEFT JOIN votes v ON v.match_id = m.id "
            "WHERE m.session_id = $1 GROUP BY m.id", session_id)
        return {r["id"]: r["n"] for r in rows}

    # ---------- classifica ----------

    async def scores(self, *, session_id: int | None = None, chat_id: int | None = None,
                     event_id: int | None = None, phase_id: int | None = None) -> dict[int, scoring.Score]:
        """Punti per utente (vedi scoring.py) nel perimetro: giornata, fase, evento, gruppo o tutto."""
        where = ("($1::int IS NULL OR s.id = $1) AND ($2::bigint IS NULL OR s.chat_id = $2) "
                 "AND ($3::int IS NULL OR s.event_id = $3) AND ($4::int IS NULL OR s.phase_id = $4)")
        args = (session_id, chat_id, event_id, phase_id)
        sessions = [scoring.SessionInfo(r["id"], r["rules"], r["nine_dart"], r["complete"])
                    for r in await self.pool.fetch(
            "SELECT s.id, COALESCE(e.rules, $5) AS rules, s.nine_dart, "
            "EXISTS (SELECT 1 FROM matches x WHERE x.session_id = s.id) AND NOT EXISTS "
            "(SELECT 1 FROM matches x WHERE x.session_id = s.id AND x.winner IS NULL) AS complete "
            "FROM sessions s LEFT JOIN events e ON e.id = s.event_id WHERE " + where, *args, RULES_CLASSIC)]
        matches = [scoring.MatchInfo(r["id"], r["session_id"], r["winner"], r["multi"], r["kind"])
                   for r in await self.pool.fetch(
                       "SELECT m.id, m.session_id, m.winner, m.options IS NOT NULL AND m.kind IS NULL AS multi, m.kind "
                       "FROM matches m JOIN sessions s ON s.id = m.session_id WHERE " + where, *args)]
        votes = [(r["match_id"], r["user_id"], r["choice"]) for r in await self.pool.fetch(
            "SELECT v.match_id, v.user_id, v.choice FROM votes v JOIN matches m ON m.id = v.match_id "
            "JOIN sessions s ON s.id = m.session_id WHERE " + where, *args)]
        return scoring.compute(matches, sessions, votes, WINNER_POINTS)

    async def user_voted_sessions(self, user_id: int) -> list[Session]:
        """Giornate in cui l'utente ha votato almeno un sondaggio, dalla più vecchia alla più recente."""
        rows = await self.pool.fetch(
            "SELECT s.id, s.name, s.starts_at, s.created_by, s.chat_id, s.launched_at, s.closed_at, s.event_id, "
            "s.nine_dart, s.phase_id FROM sessions s WHERE EXISTS (SELECT 1 FROM votes v JOIN matches m "
            "ON m.id = v.match_id WHERE m.session_id = s.id AND v.user_id = $1) ORDER BY s.starts_at, s.id", user_id)
        return [Session(**dict(r)) for r in rows]

    async def user_session_votes(self, session_id: int, user_id: int) -> dict[int, int]:
        """Voti dell'utente nella giornata: id partita -> scelta."""
        rows = await self.pool.fetch(
            "SELECT v.match_id, v.choice FROM votes v JOIN matches m ON m.id = v.match_id "
            "WHERE m.session_id = $1 AND v.user_id = $2", session_id, user_id)
        return {r["match_id"]: r["choice"] for r in rows}

    async def ranking(self, *, session_id: int | None = None, chat_id: int | None = None, tag: bool = True,
                      event_id: int | None = None, phase_id: int | None = None) -> list[RankRow]:
        """Classifica di chi ha votato, dal più alto. Punti secondo il regolamento dell'evento (scoring.py).

        session_id -> solo quella giornata; event_id -> le giornate di quell'evento;
        chat_id -> tutte le giornate lanciate in quel gruppo; nessuno -> tutte.
        """
        scores = await self.scores(session_id=session_id, chat_id=chat_id, event_id=event_id, phase_id=phase_id)
        if not scores:
            return []
        users = await self.pool.fetch(
            "SELECT user_id, username, first_name, last_name, tag_enabled FROM users WHERE user_id = ANY($1)",
            list(scores))
        rows = []
        for u in users:
            sc = scores[u["user_id"]]
            rows.append(RankRow(u["user_id"], display_name(u["username"], u["first_name"], u["last_name"],
                                                           tag and u["tag_enabled"]),
                                sc.points, sc.answered, sc.correct, sc))
        sort_key = {u["user_id"]: (u["username"] or u["first_name"] or "").lower() for u in users}
        rows.sort(key=lambda r: (-r.points, sort_key[r.user_id]))
        return rows

    async def results_progress(self, *, session_id: int | None = None, chat_id: int | None = None,
                               event_id: int | None = None, phase_id: int | None = None) -> tuple[int, int]:
        """(partite con risultato, partite totali) nel perimetro della classifica."""
        row = await self.pool.fetchrow(
            """SELECT count(*) FILTER (WHERE m.winner IS NOT NULL) AS done, count(*) AS total
               FROM matches m JOIN sessions s ON s.id = m.session_id
               WHERE ($1::int IS NULL OR s.id = $1) AND ($2::bigint IS NULL OR s.chat_id = $2)
                 AND ($3::int IS NULL OR s.event_id = $3) AND ($4::int IS NULL OR s.phase_id = $4)
                 AND s.launched_at IS NOT NULL""",
            session_id, chat_id, event_id, phase_id)
        return row["done"], row["total"]

    # ---------- feedback ----------

    async def create_feedback(self, created_by: int, questions: list[tuple[str, list[str]]]) -> int:
        """Salva un pool di feedback: questions = [(testo domanda, [risposte])]. Ritorna l'ID."""
        async with self.pool.acquire() as con, con.transaction():
            pid = await con.fetchval("INSERT INTO feedback_pools (created_by) VALUES ($1) RETURNING id", created_by)
            for qpos, (text, options) in enumerate(questions, 1):
                qid = await con.fetchval(
                    "INSERT INTO feedback_questions (pool_id, position, text) VALUES ($1, $2, $3) RETURNING id",
                    pid, qpos, text)
                await con.executemany(
                    "INSERT INTO feedback_options (question_id, position, text) VALUES ($1, $2, $3)",
                    [(qid, opos, o) for opos, o in enumerate(options, 1)])
            return pid

    async def feedback_exists(self, pool_id: int) -> bool:
        return bool(await self.pool.fetchval("SELECT 1 FROM feedback_pools WHERE id = $1", pool_id))

    async def latest_feedback(self) -> int | None:
        return await self.pool.fetchval("SELECT max(id) FROM feedback_pools")

    async def list_feedbacks(self, limit: int = 15) -> list[tuple[int, int, int, datetime]]:
        """(id, n. domande, n. persone che hanno risposto, creato il), dal più recente."""
        rows = await self.pool.fetch(
            """SELECT p.id, p.created_at,
                      (SELECT count(*) FROM feedback_questions q WHERE q.pool_id = p.id) AS nq,
                      (SELECT count(DISTINCT a.user_id) FROM feedback_answers a
                         JOIN feedback_questions q ON q.id = a.question_id WHERE q.pool_id = p.id) AS nu
               FROM feedback_pools p ORDER BY p.id DESC LIMIT $1""", limit)
        return [(r["id"], r["nq"], r["nu"], r["created_at"]) for r in rows]

    async def feedback_questions(self, pool_id: int) -> list[FbQuestion]:
        rows = await self.pool.fetch(
            """SELECT q.id, q.position, q.text, o.id AS oid, o.position AS opos, o.text AS otext
               FROM feedback_questions q JOIN feedback_options o ON o.question_id = q.id
               WHERE q.pool_id = $1 ORDER BY q.position, o.position""", pool_id)
        out: dict[int, FbQuestion] = {}
        for r in rows:
            q = out.setdefault(r["id"], FbQuestion(r["id"], pool_id, r["position"], r["text"], []))
            q.options.append(FbOption(r["oid"], r["opos"], r["otext"]))
        return list(out.values())

    async def feedback_option(self, option_id: int) -> tuple[int, int] | None:
        """(question_id, pool_id) di una risposta."""
        row = await self.pool.fetchrow(
            "SELECT q.id, q.pool_id FROM feedback_options o JOIN feedback_questions q ON q.id = o.question_id "
            "WHERE o.id = $1", option_id)
        return (row["id"], row["pool_id"]) if row else None

    async def save_feedback_answer(self, question_id: int, user_id: int, option_id: int) -> None:
        await self.pool.execute(
            """INSERT INTO feedback_answers (question_id, user_id, option_id) VALUES ($1, $2, $3)
               ON CONFLICT (question_id, user_id) DO UPDATE
               SET option_id = EXCLUDED.option_id, answered_at = now()""",
            question_id, user_id, option_id)

    async def feedback_answered(self, pool_id: int, user_id: int) -> set[int]:
        """ID delle domande del pool a cui l'utente ha già risposto."""
        rows = await self.pool.fetch(
            "SELECT a.question_id FROM feedback_answers a JOIN feedback_questions q ON q.id = a.question_id "
            "WHERE q.pool_id = $1 AND a.user_id = $2", pool_id, user_id)
        return {r["question_id"] for r in rows}

    async def feedback_counts(self, pool_id: int) -> dict[int, int]:
        """Voti per ogni risposta (option_id -> n), comprese quelle a zero."""
        rows = await self.pool.fetch(
            """SELECT o.id, count(a.user_id) AS n
               FROM feedback_options o JOIN feedback_questions q ON q.id = o.question_id
               LEFT JOIN feedback_answers a ON a.option_id = o.id
               WHERE q.pool_id = $1 GROUP BY o.id""", pool_id)
        return {r["id"]: r["n"] for r in rows}

    async def feedback_respondents(self, pool_id: int) -> int:
        return await self.pool.fetchval(
            "SELECT count(DISTINCT a.user_id) FROM feedback_answers a "
            "JOIN feedback_questions q ON q.id = a.question_id WHERE q.pool_id = $1", pool_id)

    async def feedback_voters(self, question_id: int) -> dict[int, list[str]]:
        """option_id -> nomi di chi l'ha scelta (in ordine di risposta)."""
        rows = await self.pool.fetch(
            """SELECT a.option_id, u.username, u.first_name, u.last_name, u.tag_enabled
               FROM feedback_answers a JOIN users u ON u.user_id = a.user_id
               WHERE a.question_id = $1 ORDER BY a.answered_at""", question_id)
        out: dict[int, list[str]] = {}
        for r in rows:
            out.setdefault(r["option_id"], []).append(display_name(r["username"], r["first_name"], r["last_name"],
                                                                    r["tag_enabled"]))
        return out

    # ------------------------------------------------------------ suggerimenti

    async def add_suggestion(self, user_id: int, text: str) -> int:
        return await self.pool.fetchval(
            "INSERT INTO suggestions (user_id, text) VALUES ($1, $2) RETURNING id", user_id, text)

    async def list_suggestions(self) -> list[tuple[str, list[tuple[datetime, str]]]]:
        """Suggerimenti raggruppati per persona: [(nome, [(quando, testo), ...]), ...],
        prima chi ha scritto per ultimo; dentro, in ordine di arrivo."""
        rows = await self.pool.fetch(
            """SELECT s.user_id, s.text, s.created_at, u.username, u.first_name, u.last_name,
                      max(s.created_at) OVER (PARTITION BY s.user_id) AS last_at
               FROM suggestions s JOIN users u ON u.user_id = s.user_id
               ORDER BY last_at DESC, s.user_id, s.created_at""")
        out: dict[int, tuple[str, list[tuple[datetime, str]]]] = {}
        for r in rows:
            full = " ".join(x for x in (r["first_name"], r["last_name"]) if x)
            name = f"{full} (@{r['username']})" if full and r["username"] else display_name(
                r["username"], r["first_name"], r["last_name"])
            out.setdefault(r["user_id"], (name, []))[1].append((r["created_at"], r["text"]))
        return list(out.values())
