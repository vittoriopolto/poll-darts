"""/version: commit letto da git, con ripiego sulle variabili d'ambiente."""
import asyncio
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from pdc import handlers as h
from pdc import version


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def test_read_version_from_git(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "Titolo più bello\n\nresto del messaggio")
    v = version.read_version(tmp_path)
    assert v.commit == git(tmp_path, "rev-parse", "HEAD")[:7]
    assert v.title == "Titolo più bello"
    assert v.date is not None


def test_read_version_without_git(tmp_path, monkeypatch):
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    assert version.read_version(tmp_path) == version.Version(None)
    monkeypatch.setenv("RENDER_GIT_COMMIT", "0123456789abcdef")
    assert version.read_version(tmp_path).commit == "0123456"


def run_command(monkeypatch, v):
    replies = []

    async def reply_text(text, **kw):
        replies.append(text)
    monkeypatch.setattr(version, "CURRENT", v)
    monkeypatch.setattr(version, "STARTED_AT", datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc))
    ctx = NS(application=NS(bot_data={"cfg": NS(tz=ZoneInfo("Europe/Rome"))}))
    asyncio.run(h.cmd_version(NS(effective_message=NS(reply_text=reply_text)), ctx))
    return replies


def test_cmd_version(monkeypatch):
    v = version.Version("abc1234", "Voti <b> & punti", datetime(2026, 12, 22, 11, 30, tzinfo=timezone.utc))
    assert run_command(monkeypatch, v) == [
        "🔖 Versione online: <code>abc1234</code>\n📝 Voti &lt;b&gt; &amp; punti\n"
        "📅 Commit del 22/12/2026 12:30\n🚀 Bot acceso dal 22/12/2026 13:00"]


def test_cmd_version_unknown(monkeypatch):
    assert run_command(monkeypatch, version.Version(None)) == [
        "🔖 Versione online: sconosciuta\n🚀 Bot acceso dal 22/12/2026 13:00"]
