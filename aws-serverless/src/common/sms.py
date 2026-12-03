"""SMS alerts via AWS SNS.

Recipients are stored in the config secret as a comma-separated list of
E.164 phone numbers, e.g. "+38640000001,+38640000002". No third-party
account or per-recipient activation needed - SNS sends straight to the
carrier. Cost is a few cents per message.
"""
import logging

import boto3

from . import config

log = logging.getLogger()

_sns = boto3.client("sns")

# Transactional => best delivery (vs. promotional, which carriers may drop).
_ATTRS = {
    "AWS.SNS.SMS.SMSType": {"DataType": "String", "StringValue": "Transactional"},
}


def send(text, recipients=None):
    """Send an SMS to every configured recipient.

    Returns True if at least one message was accepted by SNS.
    """
    recipients = recipients or config.sms_recipients()
    if not recipients:
        log.warning("No SMS recipients configured - cannot send SMS")
        return False

    any_ok = False
    for phone in recipients:
        try:
            _sns.publish(PhoneNumber=phone, Message=text, MessageAttributes=_ATTRS)
            any_ok = True
            log.info("SMS sent to %s", phone)
        except Exception:
            log.exception("SNS publish to %s raised", phone)
    return any_ok
