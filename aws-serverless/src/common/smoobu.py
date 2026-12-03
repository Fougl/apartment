"""Smoobu API helpers (reservations + custom placeholders + rates).

Authenticates with HMAC-SHA256 signed requests (see
https://docs.smoobu.com/#hmac-authentication) - the legacy Api-Key header
sunsets 2026-09-25.
"""
import json
import logging
import os
from urllib.parse import urlencode

import requests

from . import config

log = logging.getLogger()

BASE = "https://login.smoobu.com"
APARTMENT_ID = os.environ.get("SMOOBU_APARTMENT_ID", "1162321")


def _query_string(params):
    """Percent-encoded, key-sorted query string - used both for signing and
    the actual request so the two can never drift apart. Smoobu's signature
    verification requires standard percent-encoding (e.g. "apartments[]"
    must be sent as "apartments%5B%5D", not literal brackets)."""
    if not params:
        return ""
    return urlencode(sorted(params.items()))


def _get(path, params=None):
    query_string = _query_string(params)
    headers = config.smoobu_signed_headers("GET", path, query_string=query_string)
    return requests.get(f"{BASE}{path}", headers=headers, params=query_string, timeout=30)


def _delete(path):
    headers = config.smoobu_signed_headers("DELETE", path)
    return requests.delete(f"{BASE}{path}", headers=headers, timeout=30)


def _post(path, payload):
    body = json.dumps(payload)
    headers = config.smoobu_signed_headers("POST", path, body=body)
    headers["Content-Type"] = "application/json"
    return requests.post(f"{BASE}{path}", headers=headers, data=body, timeout=30)


class SmoobuError(RuntimeError):
    """A Smoobu call failed - the answer is UNKNOWN, not empty."""


def get_reservations(params=None):
    """Fetch bookings, or RAISE if Smoobu could not answer.

    Deliberately not "return [] on error": callers treat the result as the
    full truth about what is booked, and an empty list is a meaningful answer
    (nothing booked), so a failed request must not be able to impersonate one.
    Confirmed live 2026-08-27: Smoobu sat behind a Cloudflare outage serving
    522/503/525 for ~7 minutes, this returned [], and sync's cancellation
    reconciler read that as "every reservation was cancelled" and purged ten
    of them - deleting the door PIN of a guest who was still in the apartment
    two days before his checkout.
    """
    resp = _get("/api/reservations", params)
    if not resp.ok:
        raise SmoobuError(f"reservations fetch failed: HTTP {resp.status_code}")
    return resp.json().get("bookings", [])


def get_reservations_for_month(year, month):
    """Return all bookings that overlap the given month (any night falls within it)."""
    from datetime import date, timedelta
    month_start = date(year, month, 1)
    month_end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return get_reservations(params={
        "departureFrom": month_start.isoformat(),
        "arrivalTo": (month_end - timedelta(days=1)).isoformat(),
        "pageSize": 100,
    })


def get_rates(start_date, end_date):
    """Return {date_obj: min_length_of_stay} for the apartment over a window.

    Smoobu's /rates gives per-date {price, min_length_of_stay, available}.
    """
    from datetime import date as _date
    resp = _get("/api/rates", params={
        "apartments[]": APARTMENT_ID,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
    })
    if not resp.ok:
        log.warning("Smoobu rates fetch returned %s", resp.status_code)
        return {}
    inner = resp.json().get("data", {}).get(str(APARTMENT_ID), {})
    out = {}
    for d, vals in inner.items():
        try:
            out[_date.fromisoformat(d)] = int(vals.get("min_length_of_stay") or 2)
        except Exception:
            continue
    return out


def get_custom_placeholders():
    resp = _get("/api/custom-placeholders")
    if not resp.ok:
        log.error("Smoobu custom-placeholders fetch failed: %s", resp.status_code)
        return []
    return resp.json().get("customPlaceholders", [])


def delete_placeholder(placeholder_id):
    resp = _delete(f"/api/custom-placeholders/{placeholder_id}")
    return resp.ok


def create_placeholder(key, default_value, foreign_id, type_=1):
    payload = {
        "key": key,
        "defaultValue": default_value,
        "type": type_,
        "foreignId": foreign_id,
    }
    resp = _post("/api/custom-placeholders", payload)
    if not resp.ok:
        log.error("Smoobu placeholder create failed (%s): %s", resp.status_code, resp.text[:200])
    return resp.ok


def upsert_placeholder(key, default_value, foreign_id):
    """Delete any existing placeholder of ``key`` for this reservation, then add."""
    for ph in get_custom_placeholders():
        if ph.get("key") == key and ph.get("foreignId") == foreign_id:
            log.info("Deleting existing %s placeholder %s for reservation %s",
                     key, ph["id"], foreign_id)
            delete_placeholder(ph["id"])
    return create_placeholder(key, default_value, foreign_id)
