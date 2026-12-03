"""Laundry pickup alerts.

Computes the NEXT laundry pickup (estimated worst-case + actual). The owner is
emailed when a date changes and on the pickup day. The laundry service (SMS +
email) only hears about a pickup within a week of it, by day - rules in
common/laundry_notify.py - and the owner is copied on every message she gets.
Triggered:
  * async by the Smoobu webhook on every reservation new/update/cancel,
  * daily by EventBridge just after midnight Berlin (the forecast rolls over),
  * daily at 08:00 Berlin (sends what was held back overnight).

Both forecasts come from laundry.simulate() (continuous inventory from the fixed
anchor); see common/laundry.py for the model.
"""
import logging
import os
from datetime import date, timedelta
from typing import NamedTuple

from common import (config, email_alert, laundry, laundry_notify, sms, smoobu,
                    store, timeutil)

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))


def _bookings_from(last_pickup):
    """Smoobu bookings relevant from last_pickup onward, normalised for laundry."""
    horizon = last_pickup + timedelta(days=laundry.HORIZON_DAYS)
    raw = smoobu.get_reservations(params={
        "departureFrom": last_pickup.isoformat(),
        "arrivalTo": horizon.isoformat(),
        "pageSize": 100,
    })
    out = []
    for b in raw:
        if b.get("is-blocked-booking") or b.get("type") == "cancellation":
            continue
        try:
            arrival = date.fromisoformat(b["arrival"])
            departure = date.fromisoformat(b["departure"])
        except Exception:
            continue
        guests = (b.get("adults") or 0) + (b.get("children") or 0)
        out.append({"arrival": arrival, "departure": departure, "guests": guests or 1})
    return out


def _line(label, r):
    if not r["pickup"]:
        return f"{label}: zalog dovolj za {laundry.HORIZON_DAYS} dni"
    return (f"{label}: prevzem {r['pickup'].isoformat()} po 16:00, "
            f"dostava {r['delivery'].isoformat()} do 11:00")


def _message(est, act, due=None):
    """Full-detail body - goes to email, which has no per-character cost.
    `due` = the forecast whose pickup is today (pickup-day reminder): its
    delivery and batch are the ones that apply, not the other forecast's."""
    src = due or (est if est["pickup"] else act)
    lines = []
    if due:
        lines.append(f"Prevzem perila DANES po 16:00 -> dostava "
                     f"{src['delivery'].isoformat()} do 11:00.")
    else:
        lines.append("Naslednji prevzem perila:")
    lines.append(_line("Ocenjeno", est))
    lines.append(_line("Dejansko (rezervirano)", act))
    if src["pickup"]:
        d = src["dirty"]
        lines.append(f"Za prevzem: {d['sheets']} rjuh, {d['duvets']} prevlek za odejo, "
                     f"{d['big_towels']} velikih + {d['small_towels']} malih brisač")
    return "\n".join(lines)


def _sms_text(est, act, due=None):
    """Short body - goes to SMS, which costs per segment. Just the two dates,
    day-month only (e.g. "17-07"), no per-item breakdown. `due` as in _message."""
    src = due or (est if est["pickup"] else act)
    if not src["pickup"]:
        return f"Perilo: zaloge OK za {laundry.HORIZON_DAYS}d"
    pickup_str = "DANES" if due else src["pickup"].strftime("%d-%m")
    return f"Perilo {pickup_str} : {src['delivery'].strftime('%d-%m')}"


class _Mail(NamedTuple):
    subject: str
    body: str


class _ServiceMessage(NamedTuple):
    decision: laundry_notify.Decision
    sms: str
    mail: _Mail


def _owner_update(est, act, today, signature, dry_run):
    """The owner's email for this run, or None. Claims the owner's dedup state
    (only reads it on a dry run). The owner gets every change, near or far."""
    today_iso = today.isoformat()
    is_pickup_day = today in (est["pickup"], act["pickup"])
    if dry_run:
        last, reminded = store.get_laundry_last_sent()
        changed = last != signature
        remind = not changed and is_pickup_day and reminded != today_iso
    else:
        # Atomically claimed, so a duplicate invocation for the same change -
        # e.g. a retried webhook - can't double-send.
        changed = store.claim_laundry_forecast(signature)
        remind = (not changed and is_pickup_day
                  and store.claim_laundry_reminder(signature, today_iso))
    if changed:
        return _Mail("Posodobitev napovedi perila", _message(est, act))
    if remind:
        due = est if est["pickup"] == today else act
        return _Mail("Prevzem perila danes", _message(est, act, due=due))
    return None


def _service_update(est, act, today, hour, dry_run):
    """The laundry service's message for this run, or None (rules in
    common/laundry_notify.py). Claims her told-state unless dry_run."""
    seen = laundry_notify.shown(est, act)
    told_key, reminded = store.get_laundry_service_told()
    decision = laundry_notify.decide(seen, told_key, reminded, today, hour)
    if decision is None:
        return None
    if not dry_run and not store.claim_laundry_service(
            told_key, reminded, decision.key, decision.reminded):
        return None  # another invocation already sent it
    if decision.action == "moved":
        old = laundry_notify.told_pickup(told_key)
        return _ServiceMessage(
            decision,
            f"Perilo: prevzem {old.strftime('%d-%m')} prestavljen, nov datum sledi",
            _Mail("Prevzem perila prestavljen",
                  f"Prevzem perila {old.isoformat()} je prestavljen.\n"
                  "Nov datum vam sporočimo teden dni pred prevzemom."))
    due = seen if seen["pickup"] == today else None
    subject = "Prevzem perila danes" if due else "Posodobitev napovedi perila"
    return _ServiceMessage(decision, _sms_text(est, act, due=due),
                           _Mail(subject, _message(est, act, due=due)))


def _dry_run_report(owner, service, today, hour):
    """Email ONLY the owner what each recipient would get at (today, hour)."""
    lines = [f"Laundry TEST for {today.isoformat()} at {hour}:00 Berlin.",
             "Nothing was sent to the laundry service and nothing was saved.", ""]
    if service:
        lines += [f"Laundry service ({service.decision.action}) would get:",
                  f"  SMS: {service.sms}",
                  f"  Email '{service.mail.subject}':", service.mail.body, ""]
    else:
        lines += ["Laundry service: nothing.", ""]
    if owner:
        lines += [f"You alone would get '{owner.subject}':", owner.body]
    else:
        lines.append("You alone: nothing.")
    body = "\n".join(lines)
    log.info("Laundry DRY RUN -> %s", body.replace("\n", " | "))
    email_alert.send("TEST perilo (samo zate)", body)
    return body


def handler(event, context):
    # Dry run: {"dryRun": true}, optionally "today": "YYYY-MM-DD" and "hour": N
    # to preview another moment. Computes everything, saves no state, sends no
    # SMS, and emails ONLY the owner what each recipient would get. The
    # schedules and the webhook send no such key, so it can't self-trigger.
    event = event or {}
    dry_run = bool(event.get("dryRun"))
    now = timeutil.berlin_now()
    today = date.fromisoformat(event["today"]) if dry_run and event.get("today") else now.date()
    hour = int(event["hour"]) if dry_run and "hour" in event else now.hour
    anchor = date.fromisoformat(store.get_laundry_anchor())

    # Both forecasts use the continuous-inventory sim from the fixed anchor.
    # Estimated fills open future days with worst-case bookings; actual doesn't.
    bookings = _bookings_from(anchor)
    rates = smoobu.get_rates(anchor, anchor + timedelta(days=laundry.HORIZON_DAYS))
    est = laundry.simulate(anchor, bookings, rates, today, worst_case=True)
    act = laundry.simulate(anchor, bookings, rates, today, worst_case=False)

    log.info(
        "Laundry forecast (anchor=%s today=%s): "
        "EST pickup=%s delivery=%s collect=%ssh | ACT pickup=%s delivery=%s collect=%ssh",
        anchor, today,
        est["pickup"], est["delivery"], est["dirty"]["sheets"],
        act["pickup"], act["delivery"], act["dirty"]["sheets"],
    )

    est_p = est["pickup"].isoformat() if est["pickup"] else "none"
    act_p = act["pickup"].isoformat() if act["pickup"] else "none"
    signature = f"{est_p}|{act_p}"
    owner = _owner_update(est, act, today, signature, dry_run)
    service = _service_update(est, act, today, hour, dry_run)
    result = {"ok": True, "estimated": est_p, "actual": act_p,
              "owner": owner.subject if owner else None,
              "service": service.decision.action if service else None}
    if dry_run:
        return {**result, "dryRun": True, "report": _dry_run_report(owner, service, today, hour)}

    if service:
        log.info("Laundry service %s -> %s", service.decision.action,
                 service.mail.body.replace("\n", " | "))
        sms.send(service.sms, recipients=config.laundry_sms_recipients())
        # The owner is on this email too, so he sees exactly what she got.
        email_alert.send(service.mail.subject, service.mail.body,
                         to=config.laundry_email_recipients())
    if owner and not (service and service.mail.body == owner.body):
        log.info("Laundry owner update -> %s", owner.body.replace("\n", " | "))
        email_alert.send(owner.subject + " (samo zate)", owner.body)
    if not owner and not service:
        log.info("Laundry: nothing to send (%s)", signature)
    return result
