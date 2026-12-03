"""Provisioning worker.

Ports create_nuki_pin() + the upload_to_cebelca() trigger + insert_pin_to_smoobu()
from smoobu_data_new.py.

For each reservation from 2 days before arrival until its PIN expires
(departure 12:00 Berlin - so an in-house guest stays covered):
  1. create + fiscalize the Cebelca invoice (PDF archived to S3),
  2. create (or recover) the Nuki keypad PIN,
  3. publish the PIN to Smoobu as the ``nukiPin`` custom placeholder.

Invoked two ways:
  * async by the Smoobu webhook with {"reservationId": "..."} -> just that one,
  * hourly by EventBridge with no reservationId -> all upcoming + cleanup.
"""
import logging
import os
import random
import time
from datetime import datetime

from common import cebelca, config, email_alert, nuki, smoobu, store, sync, timeutil

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

ARRIVAL_WINDOW_DAYS = 2


def handler(event, context):
    event = event or {}
    # Safe email-only test hook (no Nuki/Cebelca/DynamoDB side effects).
    if event.get("simulateAlert"):
        ok = email_alert.send(
            "Nuki PIN problem - action needed",
            "TEST alert: Nuki lost the door PIN for a guest and recreating it "
            "failed - please create the code manually in the Nuki app.")
        return {"ok": True, "simulated": True, "email_sent": ok}
    reservation_id = event.get("reservationId")

    if reservation_id:
        record = store.get_reservation(reservation_id)
        if record:
            _provision(record)
        return {"ok": True, "scope": "single", "reservationId": reservation_id}

    # Scheduled run: sync from Smoobu first (catch bookings made before the
    # webhook existed), then provision everything upcoming, then clean up.
    try:
        sync.sync_upcoming()
    except Exception:
        log.exception("Smoobu sync failed")
    records = store.all_reservations()
    for record in records:
        try:
            _provision(record)
        except Exception:
            log.exception("Provisioning failed for %s", record.get("reservationId"))
    try:
        _cleanup(records)
    except Exception:
        log.exception("Cleanup failed")
    return {"ok": True, "scope": "all", "count": len(records)}


def _provision(record):
    reservation_id = record["reservationId"]
    name = record.get("guestName")
    arrival = record.get("arrival")
    departure = record.get("departure")
    price = record.get("price")

    if not (name and arrival and departure):
        return
    if not timeutil.needs_provisioning(arrival, departure, ARRIVAL_WINDOW_DAYS):
        return

    log.info("Provisioning reservation %s (%s, arrival %s)", reservation_id, name, arrival)

    # 1) Cebelca invoice (+ PDF archive/Dropbox push, retried independently
    # below if it fails - a Dropbox hiccup shouldn't be a permanent miss).
    if not record.get("cebelcaDone") and price is not None:
        result = cebelca.upload_invoice(name, arrival, float(price))
        if result is not None:
            updates = {"cebelcaDone": True}
            if result["docnum"] is not None:
                updates["cebelcaInvoiceId"] = result["invoiceId"]
                updates["cebelcaDocnum"] = result["docnum"]
                updates["cebelcaYear"] = result["year"]
                if cebelca.archive_pdf(result["invoiceId"], result["docnum"], result["year"]):
                    updates["dropboxDone"] = True
            store.set_flag(reservation_id, **updates)
    elif (record.get("cebelcaDone") and record.get("cebelcaDocnum")
          and not record.get("dropboxDone")):
        # Invoice was created but the PDF push failed last time - retry.
        if cebelca.archive_pdf(record["cebelcaInvoiceId"], record["cebelcaDocnum"],
                                record["cebelcaYear"]):
            store.set_flag(reservation_id, dropboxDone=True)

    # 2) Nuki PIN. Even when a PIN is stored, re-verify it against Nuki's
    # live auth list every run (v1 behaviour): Nuki has been observed
    # silently dropping API-created keypad codes that were still pending
    # their sync to the lock, so a stored PIN is no proof the code exists.
    if not record.get("nukiPin"):
        _ensure_pin(record)
        record = store.get_reservation(reservation_id) or record
    else:
        _heal_missing_pin(record)

    # 3) Smoobu placeholder.
    if record.get("nukiPin") and not record.get("smoobuPinInserted"):
        if smoobu.upsert_placeholder("nukiPin", int(record["nukiPin"]), int(reservation_id)):
            store.set_flag(reservation_id, smoobuPinInserted=True)
            log.info("Published nukiPin placeholder for reservation %s", reservation_id)


def _ensure_pin(record):
    reservation_id = record["reservationId"]
    name = record["guestName"]
    auths = nuki.list_auths() or []

    # Recover an existing keypad code for this guest if Nuki already has one.
    for a in auths:
        if a.get("name", "")[:20] == name[:20] and a.get("code"):
            store.set_flag(reservation_id, nukiPin=a["code"], nukiAuthId=a["id"])
            log.info("Recovered existing Nuki PIN for %s", name)
            return

    pin = int("".join(str(random.randint(1, 9)) for _ in range(6)))
    allowed_from, allowed_until, _, _ = timeutil.nuki_window(record["arrival"], record["departure"])

    if not nuki.create_pin(name, allowed_from, allowed_until, pin):
        return

    auth_id = _resolve_auth_id(name, pin)
    if not auth_id:
        # Never confirmed the auth actually exists on Nuki's side - do NOT
        # store the PIN. Leaving nukiPin unset means the next hourly
        # provisioning run calls _ensure_pin() again, which re-checks Nuki's
        # live auth list from scratch (the recovery loop above) instead of
        # trusting a possibly-nonexistent PIN forever.
        log.warning("Created Nuki PIN %s for %s but could not resolve its auth id - "
                    "not storing it, will retry next run", pin, name)
        return
    # Push the code down to the lock right away - without this it stays
    # "only in Nuki Web" until the next natural device sync (observed to lag
    # for days, during which the pending code can be dropped entirely).
    nuki.sync()
    store.set_flag(reservation_id, nukiPin=pin, nukiAuthId=auth_id)
    log.info("Created Nuki PIN %s for %s", pin, name)


def _resolve_auth_id(name, pin):
    # Nuki's create call returns no body and is processed asynchronously - the
    # new auth can take up to ~20s to show up in the list, confirmed by live
    # testing. Retry for longer than that before giving up.
    for attempt in range(7):
        if attempt:
            time.sleep(3)
        for a in (nuki.list_auths() or []):
            if a.get("name", "")[:20] == name[:20] and a.get("code") == pin:
                return a["id"]
    return None


def _heal_missing_pin(record):
    """Recreate the keypad code if Nuki lost it after we stored it.

    Reuses the stored code so the PIN already published to Smoobu (and
    possibly already messaged to the guest) stays valid.
    """
    auths = nuki.list_auths()
    if auths is None:
        return
    pin = int(record["nukiPin"])
    if any(a.get("code") == pin for a in auths):
        return
    name = record["guestName"]
    log.warning("Nuki lost the keypad code for %s - recreating PIN %s", name, pin)
    allowed_from, allowed_until, _, _ = timeutil.nuki_window(record["arrival"], record["departure"])
    if not nuki.create_pin(name, allowed_from, allowed_until, pin):
        email_alert.send(
            "Nuki PIN problem - action needed",
            f"Nuki lost the door PIN for {name} and recreating it failed - "
            f"please create code {pin} manually in the Nuki app.")
        return
    auth_id = _resolve_auth_id(name, pin)
    nuki.sync()
    if auth_id:
        store.set_flag(record["reservationId"], nukiAuthId=auth_id)
    email_alert.send(
        "Nuki PIN recreated",
        f"Nuki had lost the door PIN for {name} (arrival {record['arrival']}) - "
        f"recreated code {pin} and synced it to the lock.")


def _cleanup(records):
    """Delete expired Nuki PINs (+ their reservations) and stale placeholders."""
    auths = nuki.list_auths() or []
    res_by_name = {(r.get("guestName") or "")[:20]: r for r in records}
    future_ids = {int(r["reservationId"]) for r in records}
    now = timeutil.berlin_now()

    for a in auths:
        until_raw = a.get("allowedUntilDate")
        if not until_raw:
            continue
        try:
            until = datetime.strptime(until_raw, "%Y-%m-%dT%H:%M:%S.%fZ")
            until = timeutil.GMT.localize(until).astimezone(timeutil.BERLIN)
        except Exception:
            continue
        if now > until:
            log.info("Deleting expired Nuki PIN for %s", a.get("name"))
            nuki.delete_auth(a["id"])
            r = res_by_name.get((a.get("name") or "")[:20])
            if r:
                store.delete_reservation(r["reservationId"])

    for ph in smoobu.get_custom_placeholders():
        if ph.get("key") == "nukiPin" and ph.get("foreignId") not in future_ids:
            log.info("Deleting stale nukiPin placeholder %s (reservation %s)",
                     ph["id"], ph.get("foreignId"))
            smoobu.delete_placeholder(ph["id"])
