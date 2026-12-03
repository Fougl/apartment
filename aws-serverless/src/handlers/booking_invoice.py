"""Booking.com invoice -> the accountant's Dropbox. The 4th to the 7th, 12:00 Berlin.

Booking.com mails the invoice around the 3rd (once 00:34 on the 4th). The runs
after the 4th are the retry (owner, 2026-12-03): when the 4th failed or the mail
came late, the next day files it; otherwise they find nothing new and do nothing.
An invoice later than that is filed by the next month's runs (the search reaches
back 45 days).

Reads the recent Booking.com invoice mails from the owner's Gmail (search in
BOOKING_INVOICE_QUERY) and puts every invoice PDF that is not yet in the
accountant's "received invoices" folder (common/accountant.json, one per year)
there, under Booking's own file name.

"Already there" = a file in that folder whose name holds the invoice number, so
the accountant's renames ("PR14 invoice-1663778568.pdf") and hand uploads both
count, and the job keeps no state of its own.

Emails the owner for each upload, on the last run day (BOOKING_INVOICE_WARN_DAY)
when last month's invoice has still not come, and on any failure (then
re-raises, so the run shows as failed).

Test hook: {"dryRun": true} reports what it would upload; uploads and sends nothing.
"""
import logging
import os
import traceback

from common import accountant, booking_invoice, config, dropbox, email_alert, timeutil

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

FIX_LOGIN = (
    "If the error says the Gmail login failed, the app password stopped working "
    "(a Google password change deletes it). Make a new one, put it in the Bitwarden "
    "item apartment/gmail and run aws-serverless/scripts/gmail-secret-from-bitwarden.ps1 -Apply."
)


def handler(event, context):
    dry_run = bool((event or {}).get("dryRun"))
    try:
        return _run(dry_run)
    except Exception:
        log.exception("Booking.com invoice job failed")
        if not dry_run:
            email_alert.send("Booking.com invoice job FAILED",
                             f"{traceback.format_exc()}\n{FIX_LOGIN}")
        raise


def _run(dry_run):
    invoices = booking_invoice.fetch(config.require("gmail_address"),
                                     config.require("gmail_app_password"),
                                     os.environ["BOOKING_INVOICE_QUERY"])
    log.info("Booking.com invoices in Gmail: %s", [i.number for i in invoices])
    listings = {}
    uploaded, already_there = [], []
    for inv in invoices:
        year, month = inv.period
        folder = accountant.received_invoices_folder(year)
        if folder not in listings:
            listings[folder] = dropbox.list_names(folder)
        if any(inv.number in name for name in listings[folder]):
            already_there.append(inv.number)
            continue
        path = f"{folder}/{inv.filename}"
        uploaded.append(path)
        if dry_run:
            log.info("DRY RUN - would upload %s", path)
            continue
        dropbox.upload_file(inv.pdf, path)
        listings[folder].append(inv.filename)
        email_alert.send(
            f"Booking.com invoice {month:02d}/{year} is in the accountant's Dropbox",
            f"Booking.com invoice {inv.number} for {month:02d}/{year} "
            f"(mail of {inv.received:%d.%m.%Y}) was put in the accountant's Dropbox:\n"
            f"{path}\n\nNothing to do.")
    missing = _missing_last_month(invoices, dry_run)
    log.info("Uploaded: %s | already there: %s | missing warning: %s",
             uploaded, already_there, missing)
    return {"ok": True, "dryRun": dry_run, "uploaded": uploaded,
            "alreadyThere": already_there, "missingWarned": missing}


def _missing_last_month(invoices, dry_run):
    """On the last run day, warn the owner if no invoice for last month has come."""
    today = timeutil.today_berlin()
    if today.day != int(os.environ["BOOKING_INVOICE_WARN_DAY"]):
        return False
    # An invoice arriving today would cover last month - the one now due.
    year, month = timeutil.previous_month(today)
    if any(inv.period == (year, month) for inv in invoices):
        return False
    if not dry_run:
        email_alert.send(
            f"No Booking.com invoice for {month:02d}/{year} yet",
            f"Booking.com usually mails its invoice around the 3rd; none for "
            f"{month:02d}/{year} is in Gmail yet.\n"
            f"That is normal if no Booking.com guest stayed that month. If it comes later, "
            f"next month's run files it. Or download it now from the Booking.com extranet "
            f"(Finance > Invoices) and put it in:\n{accountant.received_invoices_folder(year)}")
    return True
