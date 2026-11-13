"""Outgoing email over SMTP (digest, password reset). Configure with the CAMPUSREC_SMTP_* variables.

When CAMPUSREC_MAIL_OUTBOX is set to a directory, messages are written there as .eml files
instead of being sent, so you can read what would go out while developing.
"""
from __future__ import annotations

import logging
import os
import re
import smtplib
import time
from email.message import EmailMessage
from pathlib import Path

from . import config

log = logging.getLogger(__name__)


class MailNotConfigured(RuntimeError):
    pass


def configured() -> bool:
    return bool(config.SMTP_HOST or os.environ.get("CAMPUSREC_MAIL_OUTBOX"))


def send_email(to: str, subject: str, html: str, text: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config.SMTP_FROM
    msg["To"] = to
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")

    outbox = os.environ.get("CAMPUSREC_MAIL_OUTBOX")
    if outbox:
        path = Path(outbox)
        path.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^a-z0-9]+", "-", to.lower())[:40]
        (path / f"{int(time.time() * 1000)}-{safe}.eml").write_bytes(msg.as_bytes())
        log.info("mail to %s written to outbox %s", to, path)
        return
    if not config.SMTP_HOST:
        raise MailNotConfigured("Email sending is not configured (set CAMPUSREC_SMTP_HOST)")

    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as smtp:
        if config.SMTP_STARTTLS:
            smtp.starttls()
        if config.SMTP_USER:
            smtp.login(config.SMTP_USER, config.SMTP_PASSWORD)
        smtp.send_message(msg)
