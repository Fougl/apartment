"""Backfill/refresh the reservations table from the Smoobu API.

The scheduled jobs (provisioning, check-in monitor, cleaning check) read
reservation state from DynamoDB. Webhooks keep it current going forward, but
reservations booked BEFORE the webhook was set up never generated one - so we
also pull the current window straight from Smoobu and upsert them.

upsert_reservation only writes the supplied fields, so this preserves the
per-reservation state flags (nukiPin, nukiAuthId, cebelcaDone, todayCheckin,
checkedIn, smoobuPinInserted).

Also reconciles the other direction: a reservation Smoobu now reports as
cancelled/gone, but which we still have stored as active, is purged the same
way the cancelReservation/deleteReservation webhook would. This matters
because that webhook is the ONLY other path that ever removes a reservation -
if it's ever missed, the stored row has no way back out and just keeps
getting (re-)provisioned (invoice + Nuki PIN) for a stay that no longer
exists. Confirmed live 2026-07-23: the webhook's secret had silently stopped
matching Smoobu's registered URL on 2026-07-01 (every call rejected as "bad
secret" for 3+ weeks) - new/updated reservations were invisibly rescued by
this same hourly sync, but cancellations had no equivalent rescue and leaked
as ghost bookings (one already invoiced + PIN'd before being caught).
"""
import logging
from datetime import date, timedelta

from unidecode import unidecode

from . import nuki, smoobu, store, timeutil

log = logging.getLogger()


def sync_upcoming(days_back=1, days_ahead=30):
    """Pull Smoobu reservations overlapping [today-days_back, today+days_ahead]
    into DynamoDB, then reconcile the same window's cancellations. Returns the
    number of reservations upserted."""
    today = timeutil.today_berlin()
    start = today - timedelta(days=days_back)
    end = today + timedelta(days=days_ahead)
    bookings = smoobu.get_reservations(params={
        "from": start.isoformat(),
        "to": end.isoformat(),
        "pageSize": 100,
    })
    by_id = {str(b["id"]): b for b in bookings if b.get("id")}

    synced = 0
    for b in bookings:
        rid = b.get("id")
        name = b.get("guest-name")
        if not rid or not name or b.get("is-blocked-booking") or b.get("type") == "cancellation":
            continue
        channel = b.get("channel")
        store.upsert_reservation(rid, {
            "guestName": unidecode(name),
            "firstName": b.get("firstname"),
            "lastName": b.get("lastname"),
            "arrival": b.get("arrival"),
            "departure": b.get("departure"),
            "price": b.get("price"),
            "channel": channel.get("name") if isinstance(channel, dict) else None,
        })
        synced += 1

    log.info("Synced %d Smoobu reservations into DynamoDB", synced)
    _reconcile_cancellations(by_id, start, end)
    return synced


def _reconcile_cancellations(by_id, start, end):
    """Purge any stored reservation whose STAY overlaps [start, end] but
    which Smoobu no longer shows as an active booking (either explicitly
    type=="cancellation", or missing entirely from the fetch - covers
    deleteReservation too). Matches Smoobu's own from/to overlap semantics
    (confirmed live: a booking is returned whenever arrival <= to AND
    departure >= from, not just when its arrival itself falls inside the
    range) - checking arrival alone would wrongly skip a reservation whose
    arrival has already passed but whose stay (and TTL retention) hasn't.
    A stay entirely outside this window is left alone; it gets checked once
    it naturally enters the window on a later run, well before its 2-day
    provisioning trigger.

    Purging is all-or-nothing per run and refuses to act on a fetch that
    looks degraded - see the sanity gate below."""
    in_window, doomed = 0, []
    for r in store.all_reservations():
        arrival, departure = r.get("arrival"), r.get("departure")
        if not arrival or not departure:
            continue
        try:
            arrival_date = date.fromisoformat(arrival[:10])
            departure_date = date.fromisoformat(departure[:10])
        except ValueError:
            continue
        if departure_date < start or arrival_date > end:
            continue
        in_window += 1
        b = by_id.get(str(r["reservationId"]))
        if b is not None and b.get("type") != "cancellation":
            continue  # still a live booking
        doomed.append(r)

    # Sanity gate. get_reservations() now raises instead of returning [] on an
    # API error, but a request can still succeed at the HTTP level and come
    # back empty or truncated, and this reconciler is the one place that turns
    # "absent from the fetch" into irreversible deletion (Nuki auth + Smoobu
    # placeholder + the row). Real cancellations trickle in one at a time, so
    # a run that wants to purge EVERY reservation in the window is far more
    # likely a bad fetch than a genuinely emptied calendar. Skip it and let
    # the next run - or the cancelReservation webhook, which is the primary
    # path anyway - do the work. Cost of a false skip: a stale row that TTLs
    # out. Cost of a false purge: a guest locked out mid-stay (2026-08-27).
    if len(doomed) > 1 and len(doomed) == in_window:
        log.error("Smoobu reported ALL %d in-window reservations as cancelled/"
                  "gone - treating as a bad fetch and skipping reconciliation",
                  in_window)
        return

    for r in doomed:
        log.warning("Reservation %s (%s) is cancelled/gone in Smoobu but was "
                    "still stored - purging", r["reservationId"], r.get("guestName"))
        purge_reservation(r["reservationId"], r)


def purge_reservation(reservation_id, record=None):
    """Remove every trace of a cancelled/gone reservation: the Nuki keypad
    auth, the Smoobu nukiPin placeholder, and the DynamoDB row itself.

    Shared by the webhook's cancelReservation/deleteReservation handler and
    _reconcile_cancellations() above - the only two places that ever learn a
    reservation is no longer real.
    """
    record = record if record is not None else store.get_reservation(reservation_id)

    if record and record.get("nukiPin"):
        auth_id = record.get("nukiAuthId")
        if not auth_id:
            # nukiAuthId can be missing if the lookup right after PIN creation
            # raced Nuki's API - fall back to matching by guest name + code.
            name = record.get("guestName") or ""
            pin = record.get("nukiPin")
            for a in (nuki.list_auths() or []):
                if a.get("name", "")[:20] == name[:20] and a.get("code") == pin:
                    auth_id = a["id"]
                    break
        if auth_id and nuki.delete_auth(auth_id):
            log.info("Deleted Nuki auth for cancelled reservation %s", reservation_id)
        elif not auth_id:
            log.warning("Could not find Nuki auth to delete for cancelled reservation %s (%s)",
                        reservation_id, record.get("guestName"))

    try:
        for ph in smoobu.get_custom_placeholders():
            if ph.get("key") == "nukiPin" and ph.get("foreignId") == int(reservation_id):
                smoobu.delete_placeholder(ph["id"])
                log.info("Deleted Smoobu placeholder %s for reservation %s", ph["id"], reservation_id)
    except Exception:
        log.exception("Failed cleaning Smoobu placeholders for %s", reservation_id)

    store.delete_reservation(reservation_id)
    log.info("Deleted reservation %s", reservation_id)
