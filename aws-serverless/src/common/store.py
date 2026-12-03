"""DynamoDB access layer.

Replaces the in-memory ``future_bookings`` defaultdicts from both scripts and
the SQLite ``guest.db`` used for eTurizem de-duplication.

Tables (names come from env vars set in template.yaml):
  * RESERVATIONS_TABLE - one item per reservation, PK ``reservationId`` (str).
        GSI ``GuestNameIndex`` on ``guestKey`` for name-based lookups.
  * GUESTS_TABLE       - eTurizem de-dup, PK ``guestKey`` = "ime#pri#casPrihoda".
  * COUNTERS_TABLE     - atomic counters, PK ``name`` (e.g. "eturizem_zst").
"""
import logging
import os
import time
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from unidecode import unidecode

log = logging.getLogger()

_dynamo = boto3.resource("dynamodb")
_reservations = _dynamo.Table(os.environ["RESERVATIONS_TABLE"])
_guests = _dynamo.Table(os.environ.get("GUESTS_TABLE", "apartment-guests"))
_counters = _dynamo.Table(os.environ.get("COUNTERS_TABLE", "apartment-counters"))

# Keep a reservation around for two weeks past departure, then auto-expire.
_TTL_DAYS_AFTER_DEPARTURE = 14


def guest_key(name):
    """Normalised, channel-agnostic key used for name<->reservation matching."""
    return unidecode(name or "").strip()[:25]


def _clean(value):
    """DynamoDB rejects floats and empty strings; coerce them."""
    if isinstance(value, float):
        return Decimal(str(value))
    if value == "":
        return None
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if _clean(v) is not None}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


# ---- reservations --------------------------------------------------------

def get_reservation(reservation_id):
    resp = _reservations.get_item(Key={"reservationId": str(reservation_id)})
    return resp.get("Item")


def find_by_guest_name(name):
    """Return reservations whose guestKey matches the given name."""
    resp = _reservations.query(
        IndexName="GuestNameIndex",
        KeyConditionExpression=Key("guestKey").eq(guest_key(name)),
    )
    return resp.get("Items", [])


def all_reservations():
    items, kwargs = [], {}
    while True:
        resp = _reservations.scan(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def upsert_reservation(reservation_id, fields):
    """Create or merge a reservation. Only provided fields are written."""
    reservation_id = str(reservation_id)
    fields = {k: _clean(v) for k, v in fields.items()}
    fields = {k: v for k, v in fields.items() if v is not None}
    if not fields:
        return
    if "guestName" in fields:
        fields["guestKey"] = guest_key(fields["guestName"])
    if "departure" in fields:
        fields["ttl"] = _ttl_for(fields["departure"])

    names = {f"#k{i}": k for i, k in enumerate(fields)}
    values = {f":v{i}": v for i, (k, v) in enumerate(fields.items())}
    set_expr = ", ".join(f"{nk} = :v{i}" for i, nk in enumerate(names))
    _reservations.update_item(
        Key={"reservationId": reservation_id},
        UpdateExpression=f"SET {set_expr}",
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def set_flag(reservation_id, **flags):
    """Convenience for setting a few attributes (flags, pins, etc.)."""
    upsert_reservation(reservation_id, flags)


def remove_attrs(reservation_id, *attr_names):
    names = {f"#k{i}": k for i, k in enumerate(attr_names)}
    remove_expr = ", ".join(names)
    _reservations.update_item(
        Key={"reservationId": str(reservation_id)},
        UpdateExpression=f"REMOVE {remove_expr}",
        ExpressionAttributeNames=names,
    )


def delete_reservation(reservation_id):
    _reservations.delete_item(Key={"reservationId": str(reservation_id)})


def _ttl_for(departure_yyyy_mm_dd):
    try:
        from datetime import datetime, timedelta
        d = datetime.strptime(departure_yyyy_mm_dd[:10], "%Y-%m-%d")
        return int((d + timedelta(days=_TTL_DAYS_AFTER_DEPARTURE)).timestamp())
    except Exception:
        return int(time.time()) + 60 * 60 * 24 * 60


# ---- eTurizem guest de-duplication ---------------------------------------

def guest_seen_before(ime, pri, cas_prihoda):
    """Atomically record a guest report. Returns True if it's NEW (first time)."""
    key = f"{ime}#{pri}#{cas_prihoda}"
    try:
        _guests.put_item(
            Item={"guestKey": key},
            ConditionExpression="attribute_not_exists(guestKey)",
        )
        return True  # newly inserted -> proceed with report
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False  # already reported
        raise


def forget_guest(ime, pri, cas_prihoda):
    """Undo guest_seen_before when the eTurizem report ends up failing."""
    _guests.delete_item(Key={"guestKey": f"{ime}#{pri}#{cas_prihoda}"})


# ---- monthly report de-duplication ---------------------------------------

def claim_monthly_report(year, month):
    """Atomically claim the monthly report slot. Returns True if first submission."""
    try:
        _counters.put_item(
            Item={"name": f"monthly_{year}_{month:02d}", "value": 1},
            ConditionExpression="attribute_not_exists(#n)",
            ExpressionAttributeNames={"#n": "name"},
        )
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def unclaim_monthly_report(year, month):
    """Undo claim_monthly_report when the submission failed (allow retry)."""
    _counters.delete_item(Key={"name": f"monthly_{year}_{month:02d}"})


# ---- laundry state -------------------------------------------------------

def get_laundry_last_pickup(default="2026-06-27"):
    item = _counters.get_item(Key={"name": "laundry_last_pickup"}).get("Item")
    return item["dateValue"] if item and "dateValue" in item else default


def set_laundry_last_pickup(date_str):
    _counters.put_item(Item={"name": "laundry_last_pickup", "dateValue": date_str})


def get_laundry_anchor(default="2026-06-27"):
    """The last laundry PICKUP date - the baseline the continuous simulation
    replays forward from (it is passed straight in as `last_pickup`).

    Semantics that matter operationally: everything checking out ON/BEFORE this
    date is treated as ALREADY collected; everything checking out AFTER it is
    still dirty and awaits the next computed pickup. So this is the *pickup*
    date, NOT the delivery date - using a delivery date pushes the schedule one
    turnover forward and drops the batch that was outstanding at the pickup.

    Normally fixed and never auto-advanced (the sim recomputes the ideal
    schedule each run). But when real pickups diverge from that ideal schedule -
    e.g. the laundry service improvises around a vacation - set this to the
    ACTUAL last pickup date to resync (done 2026-07-24: 06-27 -> 07-21)."""
    item = _counters.get_item(Key={"name": "laundry_anchor"}).get("Item")
    return item["dateValue"] if item and "dateValue" in item else default


def set_laundry_anchor(date_str):
    _counters.put_item(Item={"name": "laundry_anchor", "dateValue": date_str})


def claim_laundry_forecast(signature):
    """Atomically claim sending the given forecast signature.

    Returns True if this call is the first to claim it (should send), False
    if another invocation already claimed/sent it - a conditional write, not
    a read-then-write, so two invocations racing on the same change can't
    both send (e.g. a retried Smoobu webhook)."""
    try:
        _counters.update_item(
            Key={"name": "laundry_last_sent"},
            UpdateExpression="SET dateValue = :sig REMOVE remindedDate",
            ConditionExpression="attribute_not_exists(dateValue) OR dateValue <> :sig",
            ExpressionAttributeValues={":sig": signature},
        )
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def claim_laundry_reminder(signature, today_iso):
    """Atomically claim today's pickup-day reminder for the given (unchanged)
    signature. Returns True if this invocation should send the reminder."""
    try:
        _counters.update_item(
            Key={"name": "laundry_last_sent"},
            UpdateExpression="SET dateValue = :sig, remindedDate = :today",
            ConditionExpression=(
                "dateValue = :sig AND "
                "(attribute_not_exists(remindedDate) OR remindedDate <> :today)"
            ),
            ExpressionAttributeValues={":sig": signature, ":today": today_iso},
        )
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def get_laundry_last_sent():
    """The owner's laundry dedup state: (signature, remindedDate), None if unset."""
    item = _counters.get_item(Key={"name": "laundry_last_sent"},
                              ConsistentRead=True).get("Item") or {}
    return item.get("dateValue"), item.get("remindedDate")


def get_laundry_service_told():
    """What the laundry service was last told (see common/laundry_notify.py):
    ('pickup|delivery' or 'none', remindedDate) - (None, None) if never."""
    item = _counters.get_item(Key={"name": "laundry_service_told"},
                              ConsistentRead=True).get("Item") or {}
    return item.get("dateValue"), item.get("remindedDate")


def claim_laundry_service(old_key, old_reminded, new_key, new_reminded):
    """Atomically move the laundry service's told-state from old to new.

    Returns True if this call made the change (should send). Conditional on the
    state still being what the caller read, so two invocations racing on the
    same change (e.g. a retried webhook) can't both send."""
    cond, values = [], {":new": new_key}
    if old_key is None:
        cond.append("attribute_not_exists(dateValue)")
    else:
        cond.append("dateValue = :old")
        values[":old"] = old_key
    if old_reminded is None:
        cond.append("attribute_not_exists(remindedDate)")
    else:
        cond.append("remindedDate = :oldr")
        values[":oldr"] = old_reminded
    if new_reminded is None:
        update = "SET dateValue = :new REMOVE remindedDate"
    else:
        update = "SET dateValue = :new, remindedDate = :r"
        values[":r"] = new_reminded
    try:
        _counters.update_item(
            Key={"name": "laundry_service_told"},
            UpdateExpression=update,
            ConditionExpression=" AND ".join(cond),
            ExpressionAttributeValues=values,
        )
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


# ---- atomic counter (eTurizem zst sequence) ------------------------------

def next_counter(name, start):
    """Atomically increment and return a counter, seeding it with ``start``."""
    # Seed once if missing.
    try:
        _counters.put_item(
            Item={"name": name, "value": int(start) - 1},
            ConditionExpression="attribute_not_exists(#n)",
            ExpressionAttributeNames={"#n": "name"},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
    resp = _counters.update_item(
        Key={"name": name},
        UpdateExpression="ADD #v :one",
        ExpressionAttributeNames={"#v": "value"},
        ExpressionAttributeValues={":one": 1},
        ReturnValues="UPDATED_NEW",
    )
    return int(resp["Attributes"]["value"])
