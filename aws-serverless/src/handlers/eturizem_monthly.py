"""Monthly eTurizem report - runs at 00:01 Berlin on the 1st of each month.

Fetches Smoobu reservations for the previous month, counts nights sold,
and submits the knjigaGostovMesecnoPorocilo report to AJPES via SOAP.
"""
import calendar
import logging
import os
from datetime import date

from common import eturizem, smoobu, store, timeutil

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))


def handler(event, context):
    today = timeutil.today_berlin()

    # Report for the previous month.
    if today.month == 1:
        year, month = today.year - 1, 12
    else:
        year, month = today.year, today.month - 1

    open_days = calendar.monthrange(year, month)[1]
    month_start = date(year, month, 1)
    month_end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)

    bookings = smoobu.get_reservations_for_month(year, month)
    log.info("Fetched %d Smoobu bookings overlapping %d-%02d", len(bookings), year, month)

    nights_sold = 0
    for b in bookings:
        try:
            arrival = date.fromisoformat(b["arrival"])
            departure = date.fromisoformat(b["departure"])
        except Exception:
            continue
        overlap = (min(departure, month_end) - max(arrival, month_start)).days
        if overlap > 0:
            nights_sold += overlap

    log.info("Nights sold in %d-%02d: %d / open days: %d", year, month, nights_sold, open_days)

    if not store.claim_monthly_report(year, month):
        log.info("Monthly report for %d-%02d already submitted, skipping", year, month)
        return {"ok": True, "skipped": True, "year": year, "month": month}

    success = eturizem.report_monthly(year, month, nights_sold, open_days)
    if not success:
        store.unclaim_monthly_report(year, month)
    return {"ok": success, "year": year, "month": month, "nights_sold": nights_sold}
