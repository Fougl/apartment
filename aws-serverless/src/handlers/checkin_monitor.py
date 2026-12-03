"""Check-in detection.

Ports populate_checkin_queue() + update_checkins_from_nuki_logs(). The in-memory
deque is replaced by per-reservation flags in DynamoDB:

  * todayCheckin - the CM (camera) has been activated for this arrival,
  * checkedIn    - the guest's keypad entry was seen, CM deactivated.

Runs every 5 min during 08:00-22:00 Berlin (see template). CM is only armed
from 10:00 Berlin onwards, matching the original.

Fallback: the keypad entry can go missing even when the guest uses the PIN -
Nuki's cloud log has been observed silently dropping entries that the lock
itself recorded (2026-07-13: app showed "Sharon Di Vito (Entry Code) 14:55",
cloud log never got it). Guests may also arrive after midnight, so CM stays
armed overnight; the next morning we first give a late keypad entry one more
chance, then force CM off at FALLBACK_HOUR (~2h before checkout, and safely
before 10:00 when the day's next arrival re-arms CM).

CM state is never assumed from an accepted API call - it is read back from the
Opener and re-asserted on every run until the guest is in. See nuki.set_cm()
and _ensure_cm_armed() for the 2026-08-01 lockout that motivated this.
"""
import logging
import os
from datetime import timedelta

from common import email_alert, nuki, store, sync, timeutil
from unidecode import unidecode

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

# Berlin hour on the morning AFTER arrival when an undetected check-in stops
# holding CM open. Must stay < 10 (the arming gate for the next arrival).
FALLBACK_HOUR = 9

# Alert + all-clear pairs allowed per stay. An Opener that flaps (offline ->
# back -> offline) would otherwise mail a pair every 5 minutes; after this many
# the faults are only logged.
MAX_CM_ALERTS = 3


def handler(event, context):
    # Safe email-only test hook (no lock/CM/DynamoDB side effects). The
    # EventBridge schedule sends no such key, so it can never self-trigger.
    event = event or {}
    if event.get("simulateAlert"):
        ok = email_alert.send(
            "Check-in not detected",
            "TEST alert: no keypad check-in was detected since yesterday. "
            "Continuous Mode was switched off by the morning fallback.")
        return {"ok": True, "simulated": True, "email_sent": ok}

    # Read-only probe of what the Opener actually reports, for verifying the
    # CM state mapping live without waiting for an arrival. No side effects.
    if event.get("cmStatus"):
        state, server_state = nuki.get_state(nuki.CM_ID)
        return {"ok": True, "serverState": server_state,
                "mode": (state or {}).get("mode"),
                "modeContinuous": nuki.MODE_CONTINUOUS,
                "cmActive": nuki.cm_is_active()}

    now = timeutil.berlin_now()
    ten_am = now.replace(hour=10, minute=0, second=0, microsecond=0)

    if now >= ten_am:
        # Keep the table current (bookings made before the webhook existed).
        try:
            sync.sync_upcoming()
        except Exception:
            log.exception("Smoobu sync failed")

    today = timeutil.today_berlin()
    records = store.all_reservations()

    # Yesterday's arrivals whose keypad entry was never seen: CM was left on
    # for them overnight (late check-ins happen after midnight).
    pending = [
        r for r in records
        if r.get("arrival")
        and timeutil.parse_date(r["arrival"]) == today - timedelta(days=1)
        and r.get("todayCheckin") and not r.get("checkedIn")
    ]

    arrivals_today = [
        r for r in records
        if r.get("arrival") and timeutil.parse_date(r["arrival"]) == today
        and not r.get("checkedIn")
    ] if now >= ten_am else []

    if not pending and not arrivals_today:
        return {"ok": True, "arrivals_today": 0, "pending_from_yesterday": 0}

    # While an armed guest is still undetected, nudge the lock to sync once
    # an hour so the auth usage counters (second signal below) stay fresh.
    armed_undetected = [r for r in pending + arrivals_today if r.get("todayCheckin")]
    if armed_undetected and now.minute < 5:
        nuki.sync()             # door: keep the auth usage counters fresh
        nuki.sync(nuki.CM_ID)   # opener: keep the CM state we read back fresh

    log_names = _fetch_log_names(now)
    auth_uses = _fetch_auth_uses()

    for record in pending:
        try:
            _process_pending(record, log_names, auth_uses, now)
        except Exception:
            log.exception("Fallback processing failed for %s", record.get("reservationId"))
    for record in arrivals_today:
        try:
            _process(record, log_names, auth_uses)
        except Exception:
            log.exception("Check-in processing failed for %s", record.get("reservationId"))
    return {"ok": True, "arrivals_today": len(arrivals_today),
            "pending_from_yesterday": len(pending)}


def _fetch_log_names(now):
    # Original window: 10:00 Berlin two days ago, expressed as UTC ...Z.
    from_dt = (now.replace(hour=10, minute=0, second=0, microsecond=0) - timedelta(days=2))
    from_z = from_dt.astimezone(timeutil.GMT).replace(tzinfo=None).isoformat() + "Z"
    entries = nuki.get_logs(from_z, limit=50) or []
    return {unidecode(e.get("name", "")) for e in entries}


def _fetch_auth_uses():
    """Map keypad code -> lockCount from Nuki's live auth list.

    Second check-in signal: Nuki's cloud log can lose the keypad entry
    itself, but the auth's usage counter still arrives via device sync
    (observed live 2026-07-13: log entry gone forever, lockCount 0 -> 1).
    Keyed by code, not auth id - ids change when a lost PIN is recreated.
    """
    return {a["code"]: a.get("lockCount", 0)
            for a in (nuki.list_auths() or []) if a.get("code")}


def _pin_used(record, auth_uses):
    pin = record.get("nukiPin")
    return pin is not None and auth_uses.get(int(pin), 0) > 0


def _entered(record, name, log_names, auth_uses):
    """Has this guest's keypad code been used? Log entry OR the code's usage
    counter - the cloud log alone is not a complete record."""
    return name[:20] + " (Keypad)" in log_names or _pin_used(record, auth_uses)


def _process(record, log_names, auth_uses):
    name = unidecode(record.get("guestName") or "")

    # Once armed, watch for the guest's keypad entry; that ends CM's job.
    if record.get("todayCheckin") and _entered(record, name, log_names, auth_uses):
        log.info("Guest %s checked in via keypad", name)
        _disarm(record, name)
        return

    _ensure_cm_armed(record, name)


def _process_pending(record, log_names, auth_uses, now):
    """Arrival was yesterday, keypad entry never detected, CM still armed."""
    name = unidecode(record.get("guestName") or "")

    # A late (after-midnight) keypad entry still counts - the log window
    # reaches back two days.
    if _entered(record, name, log_names, auth_uses):
        log.info("Guest %s checked in late via keypad", name)
        _disarm(record, name)
        return

    # Morning fallback: either the guest is long inside and the entry was
    # never seen (lossy Nuki cloud log, open door during cleaning, ...) or
    # they never showed up - in both cases CM must not stay armed into the
    # next arrival's window.
    if now.hour >= FALLBACK_HOUR:
        log.warning("No keypad check-in ever detected for %s - forcing CM off", name)
        if _disarm(record, name, cmFallback=True):
            email_alert.send(
                "Check-in not detected",
                f"{name}: no keypad check-in was detected since yesterday. "
                "Continuous Mode was switched off by the morning fallback.")
        return

    # Still before the fallback hour and still undetected - the guest may yet
    # walk in, so hold CM on exactly as the arrival day does.
    _ensure_cm_armed(record, name)


def _ensure_cm_armed(record, name):
    """Make sure the Opener really is in continuous mode - re-checked EVERY run.

    The original armed once and trusted the 204 that Nuki's action endpoint
    returns. On 2026-08-01 that lost a guest: the activate was accepted by the
    cloud at 10:00 Berlin but never reached the Opener, and since todayCheckin
    was already set nothing ever retried. Both of his doorbell rings recorded
    activeCm=false and he was locked out of the building until the mode was
    switched on by hand ~4.5h later.

    Re-asserting costs a single GET on the runs where CM is already on, and
    self-heals a dropped command within 5 minutes instead of never.
    """
    reservation_id = record["reservationId"]

    # Own the arrival as soon as arming begins, so the overnight fallback
    # still disarms it even while the Opener is misbehaving.
    if not record.get("todayCheckin"):
        store.set_flag(reservation_id, todayCheckin=True)
        record["todayCheckin"] = True

    if nuki.cm_is_active():
        # Also the path where the mode was switched on BY HAND in the app -
        # that resolves an open alert just as well as a set_cm() we drove
        # ourselves, so the all-clear belongs here too.
        _cm_armed_ok(record, name)
        return

    if nuki.set_cm(True):
        log.info("CM activated for %s", name)
        _cm_armed_ok(record, name)
        return

    log.error("Could not confirm CM active for %s - guest may be locked out", name)
    _alert_once(
        record, "Continuous Mode not active - action needed",
        f"{name} arrives today, but the Opener would not confirm Continuous "
        f"Mode (Nuki accepted the command; the device never applied it). The "
        f"guest may be unable to get into the building - please switch "
        f"Continuous Mode on in the Nuki app.")


def _disarm(record, name, **extra_flags):
    """Take the Opener back out of continuous mode, verified.

    Verified for the same reason arming is, and this direction matters more: a
    deactivate that quietly fails leaves the building's front door opening for
    anyone who rings, indefinitely. checkedIn is only set once the Opener has
    confirmed, so an unconfirmed disarm is retried on the next run.
    """
    if nuki.set_cm(False):
        store.set_flag(record["reservationId"], checkedIn=True, **extra_flags)
        log.info("CM deactivated for %s", name)
        _clear_alert(
            record,
            "Continuous Mode off again - no action needed",
            f"Continuous Mode is now confirmed OFF after {name} checked in "
            f"(checked {timeutil.berlin_now():%Y-%m-%d %H:%M} Berlin).\n\n"
            f"The earlier alert is resolved - the building door no longer "
            f"opens for anyone who rings. Nothing to do.")
        return True

    log.error("Could not confirm CM off for %s - will retry next run", name)
    _alert_once(
        record, "Continuous Mode stuck on - action needed",
        f"Continuous Mode could not be switched off after {name} checked in. "
        f"The building door may open for anyone ringing - please switch "
        f"Continuous Mode off in the Nuki app.")
    return False


def _cm_armed_ok(record, name):
    """All-clear for an open CM alert once the Opener confirms it is armed."""
    _clear_alert(
        record,
        "Continuous Mode active again - no action needed",
        f"Continuous Mode is now confirmed ON for {name} "
        f"(checked {timeutil.berlin_now():%Y-%m-%d %H:%M} Berlin).\n\n"
        f"The earlier alert is resolved - the guest can get into the building, "
        f"so there is nothing to do. If you already switched it on by hand in "
        f"the Nuki app, this confirms it took.")


def _alert_once(record, subject, body):
    """Email at most one CM alert per open fault - this handler re-runs every
    5 minutes, and an Opener that stays broken must not become a mail flood.

    _clear_alert() re-arms this when the fault resolves, so a LATER fault on
    the same stay can alert again; MAX_CM_ALERTS bounds how many times, so a
    flapping Opener cannot mail an alert/all-clear pair every 5 minutes."""
    if record.get("cmAlerted"):
        return
    count = int(record.get("cmAlertCount") or 0) + 1
    if count > MAX_CM_ALERTS:
        log.error("CM alert suppressed (%d already sent this stay): %s",
                  MAX_CM_ALERTS, subject)
        return
    store.set_flag(record["reservationId"], cmAlerted=True, cmAlertCount=count)
    record["cmAlerted"] = True
    record["cmAlertCount"] = count
    if count == MAX_CM_ALERTS:
        body += ("\n\nThis is the last automatic Continuous Mode notification "
                 "for this guest - further faults today are only logged.")
    email_alert.send(subject, body)


def _clear_alert(record, subject, body):
    """Close an open CM alert: re-arm the one-shot AND send the all-clear.

    Without the mail the alert was the last thing you ever heard. Both live
    failures so far self-healed on the very next 5-minute run (2026-08-21
    15:15 -> 15:20 Tanja Jovanovic, 2026-08-24 08:00 -> 08:05 Johanna
    Hauptmann) and nothing said so - the only way to find out was opening the
    Nuki app. Sends nothing when no alert is open, so the happy path is silent.
    """
    if not record.get("cmAlerted"):
        return
    store.set_flag(record["reservationId"], cmAlerted=False)
    record["cmAlerted"] = False
    email_alert.send(subject, body)
