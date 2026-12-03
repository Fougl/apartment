"""CheckinScan poller - port of checkinscan_data.py's main loop.

CheckinScan webhook availability is unconfirmed, so this scheduled poll is the
reliable path (the /checkinscan webhook just triggers this same function).

Per run:
  1. get_bookings/delete_bookings - page CheckinScan reservations, delete the
     closed/no-checkin ones, keep the open ones in a transient dict.
  2. insert_to_smoobu - publish each open booking's checkin URL as the
     ``checkinscan`` Smoobu custom placeholder (matched by guest name).
  3. insert_to_eturizem - for bookings whose check-in is complete and whose
     stay starts within 7 days, fetch guests and file the AJPES report.

State that must survive between runs lives in Smoobu placeholders (idempotent
upsert) and the eTurizem guest de-dup table - no reservation rows needed here.
"""
import logging
import os
import time
from datetime import datetime, timedelta

import requests

from common import config, eturizem, smoobu, store

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

SCAN_BASE = "https://api.checkinscan.com"
RATE_SLEEP = float(os.environ.get("CHECKINSCAN_RATE_SLEEP", "2"))


def handler(event, context):
    future = {}
    _get_bookings(future)
    _insert_to_smoobu(future)
    _insert_to_eturizem(future)
    return {"ok": True, "open_bookings": len(future)}


# ---- 1) fetch + cleanup --------------------------------------------------

def _delete_bookings(url, future):
    try:
        resp = requests.get(url, headers=config.checkinscan_header(), timeout=30)
        time.sleep(RATE_SLEEP)
        if not resp.ok:
            log.error("CheckinScan GET %s -> %s", url, resp.status_code)
            return {}
        data = resp.json()
        for b in data.get("hydra:member", []):
            desc = b.get("description")
            status = b.get("status") or ""
            if "Open" not in status and not b.get("checkin"):
                requests.delete(
                    f"{SCAN_BASE}/api/v1/reservations/{b['id']}",
                    headers=config.checkinscan_header(), timeout=30,
                )
                time.sleep(RATE_SLEEP)
                log.info("Deleted CheckinScan booking %s (status %s)", desc, status)
                future.pop(desc, None)
            elif "Open" not in status:
                future.pop(desc, None)
            else:
                future.setdefault(desc, {}).update({
                    "status": status,
                    "checkin": b.get("checkin"),
                    "urlCheckin": b.get("urlCheckin"),
                    "startDate": b.get("startDate"),
                    "endDate": b.get("endDate"),
                })
        return data
    except Exception:
        log.exception("Error in _delete_bookings(%s)", url)
        return {}


def _get_bookings(future):
    page = _delete_bookings(f"{SCAN_BASE}/api/v1/reservations", future)
    while page and page.get("hydra:view", {}).get("@id") != page["hydra:view"].get("hydra:last"):
        next_url = SCAN_BASE + page["hydra:view"]["hydra:next"]
        page = _delete_bookings(next_url, future)


# ---- 2) Smoobu checkinscan placeholder -----------------------------------

def _insert_to_smoobu(future):
    try:
        placeholders = smoobu.get_custom_placeholders()
        all_future_links = [v["urlCheckin"] for v in future.values() if v.get("urlCheckin")]
        all_entries = []
        for x in placeholders:
            if x.get("key") == "checkinscan" and all_future_links and x["defaultValue"] not in all_future_links:
                log.info("Deleting obsolete checkinscan placeholder %s", x["defaultValue"])
                smoobu.delete_placeholder(x["id"])
            elif x.get("key") == "checkinscan":
                all_entries.append(x["defaultValue"])

        bookings = smoobu.get_reservations()
        name_map = {b["guest-name"][:25]: b["id"] for b in bookings if b.get("guest-name")}

        for name, vals in future.items():
            if name in name_map:
                link = vals.get("urlCheckin")
                if link and link not in all_entries:
                    log.info("Inserting checkinscan placeholder %s for reservation %s",
                             link, name_map[name])
                    smoobu.create_placeholder("checkinscan", link, name_map[name])
    except Exception:
        log.exception("Error in _insert_to_smoobu()")


# ---- 3) eTurizem reporting -----------------------------------------------

def _insert_to_eturizem(future):
    try:
        today = datetime.today().date()
        for name, vals in future.items():
            if not vals.get("checkin"):
                continue
            try:
                start = datetime.fromisoformat(vals["startDate"]).date()
            except Exception:
                continue
            if start > today + timedelta(days=7):
                continue

            # Skip if we already filed eTurizem for this reservation — avoids
            # re-fetching CheckinScan /guests on every poll cycle once done.
            records = store.find_by_guest_name(name)
            record = records[0] if records else None
            if record and record.get("eturizemDone"):
                log.info("eTurizem already done for %s, skipping", name)
                continue

            time.sleep(RATE_SLEEP)
            url = f"{SCAN_BASE}{vals['checkin']}/guests"
            resp = requests.get(url, headers=config.checkinscan_header(), timeout=30)
            if not resp.ok:
                log.info("eTurizem guests GET %s -> %s", url, resp.status_code)
                continue

            guests = resp.json().get("hydra:member", [])
            cas_prihoda = vals["startDate"][:19]
            cas_odhoda = vals["endDate"][:19]
            for i, guest in enumerate(guests):
                eturizem.report_guest(guest, cas_prihoda, cas_odhoda)
                if i == 1:  # original reports at most 2 guests
                    break

            if record and guests:
                store.set_flag(record["reservationId"], eturizemDone=True)
                log.info("eTurizem filed and flagged done for %s", name)
    except Exception:
        log.exception("Error in _insert_to_eturizem()")
