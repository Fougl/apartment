"""Full-detail alert emails via AWS SES.

SMS costs per segment and is kept short; email is ~$0.0001/message with no
length pressure, so the full detail that used to be crammed into SMS (both
Estimated/Actual lines, the collect breakdown) goes here instead.
"""
import logging

import boto3

from . import config

log = logging.getLogger()

_ses = boto3.client("sesv2")

# Every alert subject gets this prefix so ONE Gmail filter
# (subject:"Apartment:" -> never spam) covers all alert types.
SUBJECT_PREFIX = "Apartment: "


def send(subject, body, to=None):
    """Send a plain-text alert email. Returns True if SES accepted it.

    Sender is always the single verified alert_email identity. `to` overrides
    the recipient list (e.g. laundry adds the laundry lady's inbox); defaults
    to just the owner's alert_email.
    """
    address = config.alert_email()
    recipients = to if to is not None else ([address] if address else [])
    if not address or not recipients:
        log.warning("No alert_email configured - cannot send email")
        return False
    try:
        _ses.send_email(
            FromEmailAddress=address,
            Destination={"ToAddresses": recipients},
            Content={"Simple": {
                "Subject": {"Data": SUBJECT_PREFIX + subject},
                "Body": {"Text": {"Data": body}},
            }},
        )
        log.info("Alert email sent to %s", ", ".join(recipients))
        return True
    except Exception:
        log.exception("SES send_email to %s raised", ", ".join(recipients))
        return False
