"""Smoobu webhook receiver.

Smoobu POSTs JSON like:
    {"action": "newReservation", "user": 123, "data": { ...reservation... }}

actions: newReservation, updateReservation, cancelReservation, deleteReservation

Smoobu sends no signature, so the endpoint is protected by a secret path
segment (POST /smoobu/{secret}) that must match the generated webhook_secret.
"""
import json
import logging
import os

import boto3
from unidecode import unidecode

from common import config, store, sync

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

_lambda = boto3.client("lambda")
PROVISIONING_FN = os.environ.get("PROVISIONING_FN")
LAUNDRY_FN = os.environ.get("LAUNDRY_FN")

NEW_ACTIONS = {"newReservation", "updateReservation"}
CANCEL_ACTIONS = {"cancelReservation", "deleteReservation"}


def _resp(status, msg):
    return {"statusCode": status, "body": json.dumps({"message": msg})}


def _invoke_laundry():
    """Recompute the laundry pickup forecast (async) after a reservation change."""
    if not LAUNDRY_FN:
        return
    try:
        _lambda.invoke(FunctionName=LAUNDRY_FN, InvocationType="Event", Payload=b"{}")
    except Exception:
        log.exception("Failed to async-invoke laundry forecast")


def handler(event, context):
    # 1) Validate the secret path segment.
    secret = (event.get("pathParameters") or {}).get("secret")
    if secret != config.webhook_secret():
        log.warning("Rejected Smoobu webhook: bad secret")
        return _resp(403, "forbidden")

    # 2) Parse the body.
    try:
        body = json.loads(event.get("body") or "{}")
    except Exception:
        return _resp(400, "invalid json")

    action = body.get("action")
    data = body.get("data") or {}
    reservation_id = data.get("id")
    if not reservation_id:
        log.info("Webhook with no reservation id (action=%s) - ignoring", action)
        return _resp(200, "ignored")

    log.info("Smoobu webhook: action=%s reservation=%s", action, reservation_id)

    if action in CANCEL_ACTIONS:
        _handle_cancel(reservation_id)
        _invoke_laundry()
        return _resp(200, "cancelled")

    if action in NEW_ACTIONS:
        _handle_upsert(reservation_id, data)
        _invoke_laundry()
        return _resp(200, "ok")

    log.info("Unhandled Smoobu action: %s", action)
    return _resp(200, "ignored")


def _handle_upsert(reservation_id, data):
    name = data.get("guest-name")
    if not name:
        log.info("Reservation %s has no guest-name - storing minimal record", reservation_id)
    fields = {
        "guestName": unidecode(name) if name else None,
        "firstName": data.get("firstname"),
        "lastName": data.get("lastname"),
        "arrival": data.get("arrival"),
        "departure": data.get("departure"),
        "price": data.get("price"),
        "channel": (data.get("channel") or {}).get("name") if isinstance(data.get("channel"), dict) else None,
    }
    store.upsert_reservation(reservation_id, fields)
    log.info("Upserted reservation %s (%s)", reservation_id, fields.get("guestName"))

    # Kick off immediate provisioning (PIN/invoice/placeholder) for this one.
    if PROVISIONING_FN:
        try:
            _lambda.invoke(
                FunctionName=PROVISIONING_FN,
                InvocationType="Event",
                Payload=json.dumps({"reservationId": str(reservation_id)}).encode(),
            )
        except Exception:
            log.exception("Failed to async-invoke provisioning for %s", reservation_id)


def _handle_cancel(reservation_id):
    sync.purge_reservation(reservation_id)
