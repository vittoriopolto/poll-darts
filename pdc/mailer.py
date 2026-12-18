"""Invio email (tabellone in allegato) con l'API HTTP di Brevo.

Render Free blocca le porte SMTP in uscita (25, 465, 587), quindi niente Gmail/SMTP: si usa l'API HTTPS
di Brevo (piano gratuito: 300 email al giorno). Servono due variabili d'ambiente:

    BREVO_API_KEY   chiave API (Brevo > SMTP & API > API Keys)
    MAIL_FROM       mittente verificato su Brevo (Senders), es. la propria Gmail

Facoltativa MAIL_FROM_NAME (nome del mittente, default "PDC180 POLL").
Gli indirizzi a cui mandare il tabellone si salvano dal bot con /aggiungi_mail (tabella bot_settings).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

API_URL = "https://api.brevo.com/v3/smtp/email"
TIMEOUT = 20
SETTING_KEY = "bracket_emails"  # indirizzi in bot_settings, uno per riga

EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}$")


class MailError(Exception):
    pass


def configured() -> bool:
    return bool(os.environ.get("BREVO_API_KEY") and os.environ.get("MAIL_FROM"))


def split_addresses(text: str) -> tuple[list[str], list[str]]:
    """Testo con indirizzi separati da spazi, virgole, punto e virgola o a capo -> (validi, non validi).
    I validi sono in minuscolo e senza doppioni, nell'ordine scritto."""
    ok: list[str] = []
    bad: list[str] = []
    for tok in re.split(r"[\s,;]+", text.strip()):
        tok = tok.strip("<>()[]\"'")
        if not tok:
            continue
        if EMAIL_RE.match(tok):
            if tok.lower() not in ok:
                ok.append(tok.lower())
        else:
            bad.append(tok)
    return ok, bad


def parse_saved(raw: str | None) -> list[str]:
    return [x for x in (raw or "").split("\n") if x]


def _post(payload: dict) -> None:
    req = urllib.request.Request(
        API_URL, data=json.dumps(payload).encode(), method="POST",
        headers={"api-key": os.environ["BREVO_API_KEY"], "accept": "application/json",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            r.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        try:
            body = json.loads(body).get("message", body)
        except ValueError:
            pass
        raise MailError(f"Brevo {e.code}: {body}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise MailError(f"connessione a Brevo fallita: {e}") from e


async def send_image(to: list[str], subject: str, html: str, png: bytes, filename: str) -> None:
    """Manda la stessa email con l'immagine allegata a tutti gli indirizzi (in Ccn: non si vedono tra loro)."""
    if not configured():
        raise MailError("mancano BREVO_API_KEY e/o MAIL_FROM nelle variabili d'ambiente di Render")
    if not to:
        raise MailError("nessun indirizzo")
    sender = os.environ["MAIL_FROM"].strip()
    payload = {
        "sender": {"email": sender, "name": os.environ.get("MAIL_FROM_NAME") or "PDC180 POLL"},
        "to": [{"email": sender}],
        "bcc": [{"email": a} for a in to if a != sender.lower()],
        "subject": subject,
        "htmlContent": html,
        "attachment": [{"name": filename, "content": base64.b64encode(png).decode()}],
    }
    if not payload["bcc"]:
        del payload["bcc"]
    await asyncio.to_thread(_post, payload)
