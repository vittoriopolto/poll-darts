"""Il bot non deve tenere sveglio il database (Neon va in pausa dopo 5 minuti senza query).

Richiede TEST_DATABASE_URL (viene svuotato!). Senza, il test viene saltato.
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest

from pdc import db as dbmod
from pdc.db import DB

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL non impostato")

GROUP = -100


async def _fresh(con) -> DB:
    await con.execute("DROP TABLE IF EXISTS premier_picks, bot_settings, about_me, phases, suggestions, "
                      "brackets, feedback_answers, feedback_options, feedback_questions, feedback_pools, votes, "
                      "matches, sessions, events, group_members, users CASCADE")
    return await DB.connect(DSN, 5)


class _SpyPool:
    """Sta davanti al pool vero: segna ogni richiesta al database e, se `broken`, la fa fallire."""

    def __init__(self, raw):
        self._raw, self.calls, self.broken = raw, [], False

    def __getattr__(self, name):
        if name in ("acquire", "fetch"):
            self.calls.append(name)
            if self.broken:
                raise OSError("database irraggiungibile")
        return getattr(self._raw, name)


def _spy(database: DB) -> list:
    database.pool.raw = _SpyPool(database.pool.raw)
    return database.pool.raw.calls


def _run(scenario):
    async def main():
        import asyncpg
        con = await asyncpg.connect(DSN)
        database = await _fresh(con)
        try:
            await scenario(con, database)
        finally:
            await database.close()
            await con.close()
    asyncio.run(main())


def test_connessione_chiusa_quando_non_serve(monkeypatch):
    monkeypatch.setattr(dbmod, "IDLE_CLOSE", 0.3)

    async def scenario(con, database):
        others = "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() " \
                 "AND backend_type = 'client backend'"
        await database.get_setting("theme")
        assert await con.fetchval(others) == 1
        await asyncio.sleep(1)
        assert await con.fetchval(others) == 0
        assert await database.get_setting("theme") is None  # si riapre da sola
    _run(scenario)


def test_job_ricorrenti_non_interrogano_il_db():
    async def scenario(con, database):
        now = datetime.now(timezone.utc)
        start = now + timedelta(hours=2)
        assert await database.sessions_to_close(now) == []
        calls = _spy(database)
        for _ in range(20):
            assert await database.sessions_to_close(now) == [] and await database.open_polls_count() == 0
        assert calls == []

        # lancio: il giro successivo se ne accorge, poi di nuovo silenzio
        sid = await database.create_session("G1", start, 1, [("A", "B")])
        await database.mark_launched(sid, GROUP)
        assert await database.open_polls_count() == 1
        calls.clear()
        for _ in range(20):
            assert await database.sessions_to_close(start - timedelta(minutes=6)) == []
        assert calls == []

        # orario spostato in avanti: vale il nuovo; alla chiusura la giornata esce
        await database.set_session_start(sid, start + timedelta(hours=1))
        assert await database.sessions_to_close(start) == []
        due = start + timedelta(minutes=55)
        assert [s.id for s in await database.sessions_to_close(due)] == [sid]

        # riavvio del bot con una chiusura saltata: viene recuperata
        other = await DB.connect(DSN, 5)
        assert [s.id for s in await other.sessions_to_close(due)] == [sid]
        await other.close()

        await database.mark_closed(sid)
        assert await database.sessions_to_close(due) == [] and await database.open_polls_count() == 0
        calls.clear()
        assert await database.sessions_to_close(due) == [] and calls == []
    _run(scenario)


def test_lettura_fallita_si_ripete():
    async def scenario(con, database):
        sid = await database.create_session("G1", datetime.now(timezone.utc), 1, [("A", "B")])
        await database.mark_launched(sid, GROUP)
        _spy(database)
        database.pool.raw.broken = True
        with pytest.raises(OSError):
            await database.open_polls_count()
        database.pool.raw.broken = False
        assert await database.open_polls_count() == 1
    _run(scenario)


def test_messaggi_nel_gruppo_scrivono_solo_se_cambia_qualcosa():
    async def scenario(con, database):
        await database.upsert_user(7, "anna", "Anna", None, GROUP)
        calls = _spy(database)
        for _ in range(5):
            await database.upsert_user(7, "anna", "Anna", None, GROUP)
            await database.upsert_user(7, "anna", "Anna", None)
        assert calls == []
        await database.upsert_user(7, "anna2", "Anna", None, GROUP)  # nome cambiato
        assert await con.fetchval("SELECT username FROM users WHERE user_id = 7") == "anna2"
        await database.upsert_user(7, "anna2", "Anna", None, GROUP, "left")  # uscita: sempre salvata
        assert await con.fetchval("SELECT status FROM group_members WHERE user_id = 7") == "left"
        await database.upsert_user(7, "anna2", "Anna", None, -200)  # altro gruppo
        assert await con.fetchval("SELECT count(*) FROM group_members WHERE user_id = 7") == 2
    _run(scenario)
