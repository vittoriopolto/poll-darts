"""Versione del codice in esecuzione: il commit git, letto una volta sola all'avvio.

Va letto all'avvio e non quando arriva /version: se sul server i file sono già aggiornati ma il bot non è stato
riavviato, il commit su disco non è quello che sta girando."""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Version:
    commit: str | None          # hash corto, None se non si riesce a sapere
    title: str = ""             # prima riga del messaggio di commit
    date: datetime | None = None


def read_version(root: Path = ROOT) -> Version:
    # safe.directory: il bot può girare con un utente diverso dal proprietario della cartella
    cmd = ["git", "-c", f"safe.directory={root}", "-C", str(root), "log", "-1", "--format=%H%n%cI%n%s"]
    try:
        out = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=10, check=True).stdout
        commit, date, title = out.rstrip("\n").split("\n", 2)
        return Version(commit[:7], title, datetime.fromisoformat(date))
    except (OSError, subprocess.SubprocessError, ValueError):
        # niente git o niente cartella .git (es. Docker): commit passato dall'ambiente, se c'è
        commit = os.environ.get("GIT_COMMIT") or os.environ.get("RENDER_GIT_COMMIT")
        return Version(commit[:7] if commit else None)


CURRENT = read_version()
STARTED_AT = datetime.now(timezone.utc)
