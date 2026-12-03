"""Find Booking.com's monthly commission invoices in the owner's Gmail.

Booking.com mails one invoice a month, around the 3rd, from noreply@booking.com
with the subject "Booking.com Invoice <number>" and the PDF attached as
invoice-<number>.pdf. The invoice covers the PREVIOUS month: the accountant's own
file names say so (the mail of 3 Feb 2026 is filed as "Booking 01 2026").

Read over IMAP with a Google app password: gmail_address / gmail_app_password in
the config secret, put there by scripts/gmail-secret-from-bitwarden.ps1.
"""
import email
import imaplib
import re
from dataclasses import dataclass
from datetime import datetime
from email.message import Message
from email.utils import parsedate_to_datetime

from . import timeutil

IMAP_HOST = "imap.gmail.com"
_PDF_NAME = re.compile(r"^invoice-(\d+)\.pdf$", re.IGNORECASE)


@dataclass(frozen=True)
class Invoice:
    number: str
    filename: str
    pdf: bytes
    received: datetime  # timezone-aware, Berlin

    @property
    def period(self) -> tuple[int, int]:
        """(year, month) this invoice covers: the month before it arrived."""
        return timeutil.previous_month(self.received.date())


def fetch(address: str, app_password: str, query: str) -> list[Invoice]:
    """Every invoice PDF in the mails matching the Gmail search `query`, oldest first."""
    imap = imaplib.IMAP4_SSL(IMAP_HOST)
    try:
        imap.login(address, app_password)
        _select_all_mail(imap)
        typ, data = imap.uid("SEARCH", "X-GM-RAW", _quote(query))
        _check(typ, data, "search")
        invoices = []
        for uid in data[0].split():
            typ, msg_data = imap.uid("FETCH", uid, "(BODY.PEEK[])")
            _check(typ, msg_data, f"fetch {uid!r}")
            invoices += invoices_in(email.message_from_bytes(msg_data[0][1]))
        return invoices
    finally:
        imap.logout()


def invoices_in(msg: Message) -> list[Invoice]:
    """The invoice-<number>.pdf attachments of one mail (other attachments ignored)."""
    received = parsedate_to_datetime(msg["Date"]).astimezone(timeutil.BERLIN)
    found = []
    for part in msg.walk():
        match = _PDF_NAME.match(part.get_filename() or "")
        if match:
            found.append(Invoice(match.group(1), part.get_filename(),
                                 part.get_payload(decode=True), received))
    return found


def _select_all_mail(imap: imaplib.IMAP4_SSL) -> None:
    # The folder flagged \All, not its name: "[Gmail]/All Mail" is translated
    # when the Gmail language changes. All Mail also holds archived mail.
    typ, folders = imap.list()
    _check(typ, folders, "list")
    for line in folders:
        flags, _, name = line.decode().partition(' "/" ')
        if "\\All" in flags.strip("()").split():
            typ, data = imap.select(name, readonly=True)
            _check(typ, data, f"select {name}")
            return
    raise RuntimeError("Gmail lists no \\All folder - cannot search all mail")


def _quote(query: str) -> str:
    return '"' + query.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _check(typ: str, data, what: str) -> None:
    if typ != "OK":
        raise RuntimeError(f"Gmail IMAP {what} failed: {typ} {data!r}")
