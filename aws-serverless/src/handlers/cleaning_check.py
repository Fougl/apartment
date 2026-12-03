"""Cleaning check.

Ports check_cleaning(). Fires once at 14:05 Berlin. If today is a checkout day
and the cleaner's keypad entry ("Cistilni (Keypad)") is not in the Nuki log,
EMAIL the owner and the cleaning lady (the same email, every time - owner,
2026-12-03) and SMS the cleaning lady (texts to Slovenian numbers don't deliver
while the account is in the SNS SMS sandbox, hence the email).

The text lives here, not in a CloudFormation parameter: the parameter version
went stale silently, because CloudFormation keeps the value stored at the last
deploy and ignores a changed template Default. The env var is still honoured as
a break-glass override.
"""
import logging
import os
from datetime import datetime, timezone

from common import config, email_alert, nuki, sms, store, sync, timeutil
from unidecode import unidecode

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

CLEANER_LOG_NAME = "Cistilni (Keypad)"
ALERT_TEXT = os.environ.get(
    "CLEANING_ALERT_TEXT",
    "Today is check in to apartment on Streliška 3, it is 2pm but the cleaner "
    "still didn't enter the apartment")


SUBJECT = "Cleaning not done - Streliska 3"


def _alert():
    """Owner and cleaning lady get the alert by email; she also gets an SMS."""
    mailed = email_alert.send(SUBJECT, ALERT_TEXT, to=config.cleaning_email_recipients())
    texted = sms.send(ALERT_TEXT, recipients=config.cleaning_sms_recipients())
    return mailed or texted


def handler(event, context):
    # Manual smoke test - {"simulateAlert": true}. Emails ONLY the owner (owner
    # rule: no test messages to the cleaning lady), SMSes only numbers passed
    # in {"recipients": [...]}, and reports who the real alert would reach.
    # The EventBridge schedule sends no such key, so it can't self-trigger.
    event = event or {}
    if event.get("simulateAlert"):
        sms_to = event.get("recipients") or []
        log.warning("SIMULATED cleaning alert -> email owner only, SMS %s", sms_to)
        mailed = email_alert.send(SUBJECT + " (TEST)", ALERT_TEXT)
        texted = sms.send(ALERT_TEXT, recipients=sms_to) if sms_to else False
        return {"ok": True, "simulated": True, "emailed_owner": mailed,
                "sms_to": sms_to, "texted": texted,
                "real_email_to": config.cleaning_email_recipients(),
                "real_sms_to": config.cleaning_sms_recipients()}

    try:
        sync.sync_upcoming()
    except Exception:
        log.exception("Smoobu sync failed")

    today = timeutil.today_berlin()
    checkouts_today = [
        r for r in store.all_reservations()
        if r.get("departure") and timeutil.parse_date(r["departure"]) == today
    ]
    if not checkouts_today:
        return {"ok": True, "checkouts_today": 0}

    # Nuki logs since midnight UTC today.
    today_utc = datetime.now(timezone.utc).date()
    entries = nuki.get_logs(f"{today_utc.isoformat()}T00:00:00Z", limit=50) or []
    log_names = {unidecode(e.get("name", "")) for e in entries}

    if CLEANER_LOG_NAME in log_names:
        log.info("Cleaning service entered via keypad - no alert needed")
        return {"ok": True, "cleaned": True}

    log.info("Cleaner did not enter by 14:00 - emailing owner + cleaning lady, SMS cleaning lady")
    return {"ok": True, "cleaned": False, "alert_sent": _alert()}
