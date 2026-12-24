"""Sending email, when the operator gives an SMTP relay ([mail]: host, port, user,
password_file, from): confirming a recovery address, and sending reset links to it. With none,
nothing is sent: addresses are only shown to the server's admins, with requests for help.

The password: --mail-password-file, or COULOMB_MAIL_PASSWORD in the environment.
Plain smtplib (STARTTLS on 587, TLS on 465), each message on a thread of its own, so a page
never waits on the relay; failures are logged and counted (metrics "mail.failed")."""
from __future__ import annotations

import logging
import smtplib
import ssl
import threading
from email.message import EmailMessage

log = logging.getLogger("coulomb.mail")


class Mailer:
    def __init__(self, host: str, sender: str, port: int = 587, user: str | None = None,
                 password: str | None = None):
        self.host, self.port, self.sender, self.user, self.password = host, port, sender, user, password
        self.sent: list[EmailMessage] | None = None  # (tests: kept here instead of sent)

    def send(self, to: str, subject: str, body: str) -> None:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.sender, to, subject
        msg.set_content(body)
        if self.sent is not None:
            self.sent.append(msg)
            return
        threading.Thread(target=self._send, args=(msg,), daemon=True).start()

    def _send(self, msg: EmailMessage) -> None:
        from coulomb import metrics

        try:
            ctx = ssl.create_default_context()
            if self.port == 465:
                conn = smtplib.SMTP_SSL(self.host, self.port, context=ctx, timeout=30)
            else:
                conn = smtplib.SMTP(self.host, self.port, timeout=30)
                conn.starttls(context=ctx)
            with conn:
                if self.user:
                    conn.login(self.user, self.password or "")
                conn.send_message(msg)
        except (OSError, smtplib.SMTPException) as e:
            metrics.count("mail.failed")
            log.warning("mail to %s not sent: %s", msg["To"], e)


def from_config(host: str | None, sender: str | None, port: int = 587, user: str | None = None,
                password_file: str | None = None) -> Mailer | None:
    if not host or not sender:
        return None
    import os

    password = os.environ.get("COULOMB_MAIL_PASSWORD")  # (or a file)
    if password_file:
        from pathlib import Path

        password = Path(password_file).read_text().strip()
    return Mailer(host, sender, port, user, password)
