"""CheckinScan webhook receiver.

CheckinScan webhook support is unconfirmed; this endpoint simply forces an
immediate run of the CheckinScan poller (which is the authoritative path).
Protected by the same secret path segment as the Smoobu webhook.

POST /checkinscan/{secret}
"""
import json
import logging
import os

import boto3

from common import config

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

_lambda = boto3.client("lambda")
POLL_FN = os.environ.get("CHECKINSCAN_POLL_FN")


def _resp(status, msg):
    return {"statusCode": status, "body": json.dumps({"message": msg})}


def handler(event, context):
    secret = (event.get("pathParameters") or {}).get("secret")
    if secret != config.webhook_secret():
        log.warning("Rejected CheckinScan webhook: bad secret")
        return _resp(403, "forbidden")

    if POLL_FN:
        try:
            _lambda.invoke(FunctionName=POLL_FN, InvocationType="Event", Payload=b"{}")
            log.info("Triggered CheckinScan poll from webhook")
        except Exception:
            log.exception("Failed to trigger CheckinScan poll")
            return _resp(500, "trigger failed")
    return _resp(200, "ok")
